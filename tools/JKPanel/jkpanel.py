# -*- coding: utf-8 -*-
"""JKPanel —— Cloudflare Workers / Pages 一键部署与资源管理。

单文件运行（PyInstaller 打包后不依赖 Node 或任何第三方库）。
浏览器复用系统自带 Edge/Chrome，通过 CDP 读取登录态并调用面板接口。
"""

import base64
import hashlib
import http.client
import json
import mimetypes
import os
import re
import secrets
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP = "JKPanel"
VERSION = "1.0.1"
HOST = "127.0.0.1"
PORT = int(os.environ.get("PORT", "8790"))
DEBUG_PORT = int(os.environ.get("DEBUG_PORT", "9333"))
_PORT = [DEBUG_PORT]  # 运行时实际使用的调试端口，复用失败时切到备用端口

SCRIPT_URL = "https://raw.githubusercontent.com/bayueqi/ZQ-JKPanel/refs/heads/main/_worker.js"
CF_API = "https://api.cloudflare.com/client/v4"


# --------------------------------------------------------------------------
# 路径与数据
# --------------------------------------------------------------------------

def app_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def bundle_dir() -> str:
    return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


def writable(path: str) -> bool:
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".w")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("1")
        os.remove(probe)
        return True
    except Exception:
        return False


HOME = os.environ.get("JK_HOME") or os.path.join(app_dir(), "data")
if not writable(HOME):
    HOME = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), APP, "data")
    os.makedirs(HOME, exist_ok=True)

PROFILE_DIR = os.path.join(HOME, "browser-profile")


def _build_id() -> str:
    """用程序文件的时间戳区分同一版本号下的不同构建。"""
    p = sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__)
    try:
        return "%d" % int(os.path.getmtime(p))
    except Exception:
        return ""


BUILD = _build_id()
CACHE_FILE = os.path.join(HOME, "_worker.js")
META_FILE = os.path.join(HOME, "worker.json")
STATE_FILE = os.path.join(HOME, "state.json")
TOKEN_FILE = os.path.join(HOME, "pending_tokens.json")

BROWSERS = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]

# --------------------------------------------------------------------------
# 日志
# --------------------------------------------------------------------------

LOGS = []
LOG_SEQ = 0
LOG_LOCK = threading.Lock()


def log(level: str, msg: str):
    global LOG_SEQ
    with LOG_LOCK:
        LOG_SEQ += 1
        seq = LOG_SEQ
        LOGS.append({"seq": seq, "level": level, "msg": msg, "at": int(time.time() * 1000)})
        if len(LOGS) > 800:
            del LOGS[:200]
        line = "%s [%s] %s" % (time.strftime("%H:%M:%S"), level, msg)
        try:
            with open(os.path.join(HOME, "jkpanel.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def say(text: str = ""):
    """窗口模式（无控制台）下 stdout 为 None，不能直接 print。"""
    try:
        print(text, flush=True)
    except Exception:
        pass


# --------------------------------------------------------------------------
# 状态文件
# --------------------------------------------------------------------------

STATE_LOCK = threading.Lock()


def read_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            s = json.load(f)
        return {"last": s.get("last"), "deployments": s.get("deployments") or []}
    except Exception:
        return {"last": None, "deployments": []}


def write_state(state: dict):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


RES_LOCK = threading.Lock()
RES_CACHE = {"key": None, "at": 0.0, "data": None}


def res_invalidate():
    with RES_LOCK:
        RES_CACHE.update({"key": None, "at": 0.0, "data": None})


def remember(entry: dict):
    res_invalidate()
    with STATE_LOCK:
        s = read_state()
        s["deployments"] = [entry] + [
            d for d in s["deployments"] if not (d.get("name") == entry["name"] and d.get("target") == entry["target"])
        ]
        s["deployments"] = s["deployments"][:20]
        s["last"] = {"accountId": entry.get("accountId"), "zoneId": entry.get("zoneId"), "target": entry.get("target")}
        write_state(s)


# --------------------------------------------------------------------------
# 脚本缓存
# --------------------------------------------------------------------------

def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def read_meta() -> dict:
    try:
        with open(META_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def read_cache():
    if not os.path.exists(CACHE_FILE):
        return None
    with open(CACHE_FILE, "rb") as f:
        buf = f.read()
    meta = read_meta()
    return {
        "buf": buf,
        "sha": meta.get("sha") or sha256(buf),
        "size": len(buf),
        "at": meta.get("at") or int(os.path.getmtime(CACHE_FILE) * 1000),
        "source": "cache",
    }


# 有些机器把 HTTP_PROXY 指向 PAC 脚本地址（如 127.0.0.1:56673），urllib 默认
# opener 会把它当普通代理，请求发不出去只能等超时。这里先直连，直连不通再回落
# 到系统代理，两种情况都能覆盖。
#
# 另外 raw.githubusercontent.com 同时有 AAAA 记录，本机 IPv6 不通时
# socket.create_connection 会逐个 IPv6 地址等满超时（实测 4 条 × 8 秒），
# 表现就是「请求卡住然后报不可达」。所以连接一律只解析 IPv4。
class _V4HTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        last = None
        for af, socktype, proto, _name, sa in socket.getaddrinfo(
            self.host, self.port, socket.AF_INET, socket.SOCK_STREAM
        ):
            sock = None
            try:
                sock = socket.socket(af, socktype, proto)
                sock.settimeout(self.timeout)
                sock.connect(sa)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except Exception as e:
                last = e
                if sock:
                    sock.close()
        raise last or OSError("无法连接 %s" % self.host)


class _V4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_V4HTTPSConnection, req, context=self._context)


_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}), _V4HTTPSHandler())
_SYSTEM = urllib.request.build_opener(_V4HTTPSHandler())


def http_get_bytes(url: str, timeout=30) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "JKPanel/%s" % VERSION, "Cache-Control": "no-cache"})
    try:
        with _DIRECT.open(req, timeout=min(timeout, 8)) as r:
            return r.read()
    except Exception as direct:
        try:
            with _SYSTEM.open(req, timeout=timeout) as r:
                return r.read()
        except Exception as proxied:
            raise RuntimeError(
                "直连失败（%s: %s）；系统代理失败（%s: %s）"
                % (type(direct).__name__, direct, type(proxied).__name__, proxied)
            )


# 只取实时源。CDN（jsDelivr / gcore / fastly）对分支引用有小时级缓存，
# 拿它的内容判「是否最新」会把改动说成旧的，所以不挂任何缓存源。
SCRIPT_SOURCES = [
    ("github", SCRIPT_URL, True),
]

SCRIPT_LOCK = threading.Lock()
PENDING = {}


def valid_script(buf: bytes) -> bool:
    if len(buf) < 5000:
        return False
    text = buf.decode("utf-8", "replace")
    return ("export default" in text) or ("addEventListener" in text)


def fetch_fresh(deadline=8.0):
    """只请求实时源，返回 (buf, 源名)。

    这里只要求 HTTP 成功，不校验脚本本身是否可用：远端被改成空文件或
    半截内容时，同样算一次「远端内容变了」，交给 check_update 判断，
    再由下载侧决定这份内容能不能覆盖本地缓存。
    """
    box = []
    errs = []
    lock = threading.Lock()
    ts = []

    def work(name, url):
        try:
            buf = http_get_bytes(url, timeout=deadline)
            with lock:
                box.append((name, buf))
        except Exception as e:
            with lock:
                errs.append("%s → %s" % (name, e))

    for name, url, fresh in SCRIPT_SOURCES:
        if not fresh:
            continue
        t = threading.Thread(target=work, args=(name, url), daemon=True)
        t.start()
        ts.append(t)

    end = time.monotonic() + deadline
    while time.monotonic() < end:
        with lock:
            if box:
                name, buf = box[0]
                return buf, name
        if all(not t.is_alive() for t in ts):
            break
        time.sleep(0.05)
    with lock:
        if box:
            name, buf = box[0]
            return buf, name
        detail = "；".join(errs)
    raise RuntimeError("实时源均不可达，无法确认是否有更新" + ("（%s）" % detail if detail else ""))


def save_cache(buf: bytes, source: str) -> dict:
    with open(CACHE_FILE, "wb") as f:
        f.write(buf)
    meta = {"sha": sha256(buf), "size": len(buf), "at": int(time.time() * 1000), "source": source, "url": SCRIPT_URL}
    with open(META_FILE, "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)
    return {"buf": buf, "sha": meta["sha"], "size": len(buf), "at": meta["at"], "source": source}


def take_pending():
    """检查更新时已经把脚本拉下来了，直接复用，避免再下一次。"""
    with SCRIPT_LOCK:
        p = dict(PENDING)
        PENDING.clear()
    return p or None


def download_script() -> dict:
    """拉取远端脚本并写入缓存。内容不可用时保留原缓存，只报错不覆盖。"""
    p = take_pending()
    if p:
        buf, source = p.get("buf") or b"", p.get("source") or "remote"
    else:
        buf, source = fetch_fresh()
    if not valid_script(buf):
        raise RuntimeError("远端脚本内容无效（%d 字节），未覆盖本地缓存" % len(buf))
    return save_cache(buf, source)


def get_script(refresh=False) -> dict:
    if not refresh:
        c = read_cache()
        if c:
            return c
    return download_script()


def check_update() -> dict:
    cache = read_cache()
    t0 = time.monotonic()
    buf, source = fetch_fresh()
    remote = {"sha": sha256(buf), "size": len(buf), "source": source, "valid": valid_script(buf)}
    has = (not cache) or cache["sha"] != remote["sha"]
    if has:
        with SCRIPT_LOCK:
            PENDING.clear()
            PENDING.update({"buf": buf, "sha": remote["sha"], "size": remote["size"], "source": source})
    return {
        "remote": remote,
        "current": {"sha": cache["sha"], "size": cache["size"], "at": cache["at"]} if cache else None,
        "hasUpdate": has,
        "ms": int((time.monotonic() - t0) * 1000),
    }



# --------------------------------------------------------------------------
# 最小 WebSocket 客户端（CDP 用）
# --------------------------------------------------------------------------

class WSError(Exception):
    pass


class WS:
    def __init__(self):
        self.sock = None
        self.buf = b""
        self.next_id = 0

    def connect(self, url: str, timeout=10):
        m = re.match(r"ws://([^/:]+):(\d+)(/.+)$", url)
        if not m:
            raise WSError("无法解析 ws 地址: %s" % url)
        host, port, path = m.group(1), int(m.group(2)), m.group(3)
        sock = socket.create_connection((host, port), timeout)
        sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            "GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (path, host, port, key)
        )
        sock.sendall(req.encode())
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                raise WSError("握手时连接被关闭")
            data += chunk
        head, rest = data.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise WSError("握手失败: %s" % head.split(b"\r\n")[0][:80])
        self.sock = sock
        self.buf = rest

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
        self.sock = None
        self.buf = b""

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise WSError("连接已断开")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _frame(self, opcode: int, payload: bytes):
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack("!H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack("!Q", n)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_text(self, text: str):
        if not self.sock:
            raise WSError("未连接")
        self._frame(0x1, text.encode("utf-8"))

    def recv_text(self, timeout=25) -> str:
        self.sock.settimeout(timeout)
        chunks = []
        while True:
            b1, b2 = self._read(2)
            fin = b1 & 0x80
            opcode = b1 & 0x0F
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._read(8))[0]
            masked = b2 & 0x80
            mask = self._read(4) if masked else b""
            payload = self._read(ln)
            if masked:
                payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))

            if opcode == 0x8:
                raise WSError("连接已关闭")
            if opcode == 0x9:
                self._frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            chunks.append(payload)
            if fin:
                return b"".join(chunks).decode("utf-8", "replace")

    def call(self, method: str, params=None, timeout=25):
        self.next_id += 1
        mid = self.next_id
        self.send_text(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while True:
            remain = deadline - time.time()
            if remain <= 0:
                raise WSError("CDP 调用超时: %s" % method)
            msg = json.loads(self.recv_text(timeout=remain))
            if msg.get("id") != mid:
                continue
            if "error" in msg:
                raise WSError(msg["error"].get("message") or json.dumps(msg["error"]))
            return msg.get("result") or {}


# --------------------------------------------------------------------------
# 浏览器与页面
# --------------------------------------------------------------------------

def find_browser():
    for p in BROWSERS:
        if os.path.exists(p):
            return p
    return None


def cdp_version():
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/json/version" % _PORT[0], timeout=2) as r:
            return json.load(r).get("webSocketDebuggerUrl")
    except Exception:
        return None


def cdp_call(path, method="GET", timeout=6):
    """访问本机调试端口，非 JSON 响应按空字典返回。"""
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (_PORT[0], path), method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
    if not body:
        return {}
    try:
        return json.loads(body.decode("utf-8", "replace"))
    except Exception:
        return {}


def instance_info(port):
    """该端口上跑的是不是 JKPanel，是则返回 health。"""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/health" % port, timeout=2) as r:
            j = json.load(r)
        return j if j.get("app") == APP else None
    except Exception:
        return None


class Page:
    """维持一条到页面标签的 CDP 连接，断了自动重连。"""

    def __init__(self):
        self.ws = None
        self.lock = threading.Lock()

    def _page_ws(self) -> str:
        with urllib.request.urlopen("http://127.0.0.1:%d/json/list" % _PORT[0], timeout=6) as r:
            targets = json.load(r)
        # 面板界面自己的标签绝不能拿来注入：wait_dashboard 会把它导航到 Cloudflare，
        # 表现就是「先打开软件，然后被强制跳走」。
        ui = "http://127.0.0.1:%d" % PORT
        pages = [t for t in targets if t.get("type") == "page"]
        page = next((t for t in pages if "dash.cloudflare.com" in (t.get("url") or "")), None)
        if not page:
            page = next((t for t in pages if not (t.get("url") or "").startswith(ui)), None)
        if page:
            return page["webSocketDebuggerUrl"]
        # 没有可用的注入标签（只剩界面本身或扩展的 service worker）：新开一个空标签
        req = urllib.request.Request(
            "http://127.0.0.1:%d/json/new?about:blank" % _PORT[0], method="PUT"
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as r:
                page = json.load(r) or {}
        except Exception as e:
            raise WSError("没有可用的页面标签，且新建标签失败：%s" % e)
        ws = page.get("webSocketDebuggerUrl")
        if not ws:
            raise WSError("没有可用的页面标签")
        return ws

    def connect(self):
        self.close()
        self.ws = WS()
        self.ws.connect(self._page_ws(), timeout=15)

    def close(self):
        if self.ws:
            self.ws.close()
            self.ws = None

    def eval(self, expr: str, timeout=25):
        with self.lock:
            for attempt in range(2):
                try:
                    if not self.ws:
                        self.connect()
                    res = self.ws.call(
                        "Runtime.evaluate",
                        {"expression": expr, "awaitPromise": True, "returnByValue": True, "userGesture": True},
                        timeout=timeout,
                    )
                    break
                except Exception:
                    self.close()
                    if attempt == 1:
                        raise
            if res.get("exceptionDetails"):
                d = res["exceptionDetails"]
                desc = (d.get("exception") or {}).get("description") or d.get("text") or "页面脚本抛错"
                raise RuntimeError(desc)
            return (res.get("result") or {}).get("value")

    def navigate(self, url: str):
        with self.lock:
            if not self.ws:
                self.connect()
            try:
                self.ws.call("Page.navigate", {"url": url}, timeout=15)
            except Exception:
                self.close()

    def wait_dashboard(self, seconds=15):
        deadline = time.time() + seconds
        navigated = False
        while time.time() < deadline:
            try:
                href = self.eval("location.href", timeout=8)
                if isinstance(href, str) and href.startswith("https://dash.cloudflare.com"):
                    return
            except Exception:
                pass
            if not navigated:
                self.navigate("https://dash.cloudflare.com/")
                navigated = True
            time.sleep(0.8)
        raise RuntimeError("浏览器没有停在 Cloudflare 面板页")


PAGE = Page()
BROWSER_PROC = None


def launch_browser():
    global BROWSER_PROC
    if cdp_version():
        try:
            PAGE.connect()
            log("info", "复用已打开的调试窗口")
            return
        except Exception as e:
            PAGE.close()
            log("warn", "已有调试窗口无法接管（%s），改用备用端口另起一个" % e)
            _PORT[0] = DEBUG_PORT + 1 if _PORT[0] == DEBUG_PORT else DEBUG_PORT
    exe = find_browser()
    if not exe:
        raise RuntimeError("没有找到 Edge 或 Chrome")
    os.makedirs(PROFILE_DIR, exist_ok=True)
    log("info", "启动 %s" % os.path.basename(exe))
    BROWSER_PROC = subprocess.Popen(
        [
            exe,
            "--remote-debugging-port=%d" % _PORT[0],
            "--user-data-dir=%s" % PROFILE_DIR,
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=msEdgeFirstRunExperience,msEdgeSidebarV2",
            "--window-size=1280,940",
            "https://dash.cloudflare.com/",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(80):
        time.sleep(0.5)
        if cdp_version():
            break
    else:
        raise RuntimeError("浏览器调试端口未就绪，可能被安全软件拦截")
    for _ in range(20):
        try:
            PAGE.connect()
            return
        except Exception:
            time.sleep(0.4)
    raise RuntimeError("无法接管浏览器页面")


# --------------------------------------------------------------------------
# 面板内调用（cookie 身份）
# --------------------------------------------------------------------------

CF_HELPER = r"""
const cf = async (p, method, body) => {
  const opts = { method: method || "GET", credentials: "include", headers: {} };
  if (body !== undefined) {
    opts.headers["content-type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  let r;
  try {
    r = await fetch("/api/v4" + p, Object.assign({ signal: AbortSignal.timeout(15000) }, opts));
  } catch (e) {
    return { status: -1, json: null, raw: "请求超时或被拦截: " + e.message };
  }
  if (r.status === 401 || r.status === 403) {
    let tok = "";
    const m = document.cookie.match(/(?:^|;\s*)csrf_token=([^;]+)/);
    if (m) tok = decodeURIComponent(m[1]);
    if (!tok) {
      const meta = document.querySelector('meta[name="csrf-token"]');
      if (meta && meta.content) tok = meta.content;
    }
    if (tok) {
      opts.headers["x-csrf-token"] = tok;
      try {
        r = await fetch("/api/v4" + p, Object.assign({ signal: AbortSignal.timeout(15000) }, opts));
      } catch (e) {
        return { status: -1, json: null, raw: "请求超时或被拦截: " + e.message };
      }
    }
  }
  const text = await r.text();
  let json = null;
  try { json = JSON.parse(text); } catch (e) {}
  return { status: r.status, json: json, raw: json ? "" : text.slice(0, 400) };
};
"""


def page_call(body: str):
    expr = "(async () => {%s\n%s\n})()" % (CF_HELPER, body)
    out = PAGE.eval(expr, timeout=40)
    if not isinstance(out, str):
        raise RuntimeError("面板返回了非预期结果")
    data = json.loads(out)
    if isinstance(data, dict) and data.get("__err"):
        raise RuntimeError(data["__err"])
    if isinstance(data, dict) and "data" in data:
        return data["data"]
    return data


_SWEPT = False


def read_session():
    PAGE.wait_dashboard()
    res = page_call(
        """
        const acc = await cf("/accounts?per_page=50");
        if (acc.status !== 200) return JSON.stringify({ loggedIn: false, status: acc.status, raw: acc.raw });
        const accounts = (acc.json.result || []).map(a => ({ id: a.id, name: a.name }));
        const zonesByAccount = {};
        for (const a of accounts) {
          const z = await cf("/zones?per_page=100&account.id=" + a.id);
          zonesByAccount[a.id] = (z.status === 200 ? (z.json.result || []) : []).map(x => ({ id: x.id, name: x.name, status: x.status }));
        }
        return JSON.stringify({ loggedIn: true, accounts: accounts, zones: zonesByAccount });
        """
    )
    # 登录态可用时顺手清一次历史遗留的临时 Token，每次启动只扫一次
    if isinstance(res, dict) and res.get("loggedIn"):
        global _SWEPT
        with STATE_LOCK:
            run, _SWEPT = (not _SWEPT), True
        if run:
            try:
                sweep_tokens()
            except Exception:
                pass
    return res


# --------------------------------------------------------------------------
# Cloudflare API（Bearer）
# --------------------------------------------------------------------------

class ApiError(Exception):
    def __init__(self, msg, status=0, code=0):
        super().__init__(msg)
        self.status = status
        self.code = code


def cf_api(token: str, method: str, path: str, body=None, form=None, timeout=90):
    """调用 Cloudflare API。

    新建的 Token 有 1~3 秒边缘传播延迟，这段时间 verify 可能已经通过，
    但业务接口仍返回 401 / code 10000，所以统一在这里退避重试。
    """
    delay = 0.8
    for attempt in range(4):
        try:
            return _cf_api(token, method, path, body, form, timeout)
        except ApiError as e:
            if (e.status == 401 or e.code == 10000) and attempt < 3:
                time.sleep(delay)
                delay = min(delay * 1.7, 3.0)
                continue
            raise


def _cf_api(token: str, method: str, path: str, body=None, form=None, timeout=90):
    url = CF_API + path
    headers = {"Authorization": "Bearer " + token, "User-Agent": "JKPanel/%s" % VERSION}
    data = None
    if form is not None:
        data, ctype = form
        headers["Content-Type"] = ctype
    elif body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            text = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        try:
            j = json.loads(text)
        except Exception:
            raise ApiError(text[:300] or "HTTP %d" % e.code, e.code)
        errs = j.get("errors") or []
        msg = "; ".join(x.get("message", "") for x in errs) or "HTTP %d" % e.code
        raise ApiError(msg, e.code, (errs[0].get("code") if errs else 0))
    except urllib.error.URLError as e:
        raise ApiError("网络错误: %s" % e.reason)

    if not text.strip():
        return None
    try:
        j = json.loads(text)
    except Exception:
        return None
    if isinstance(j, dict) and j.get("success") is False:
        errs = j.get("errors") or []
        msg = "; ".join(x.get("message", "") for x in errs) or "请求失败"
        raise ApiError(msg, 0, (errs[0].get("code") if errs else 0))
    return j.get("result") if isinstance(j, dict) else j


def cf_api_retry(token, method, path, body=None, form=None):
    return cf_api(token, method, path, body, form)


def multipart(fields: dict, files: dict):
    boundary = "----JKPanel" + secrets.token_hex(8)
    out = bytearray()
    for k, v in fields.items():
        out += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, k, v)).encode("utf-8")
    for k, (filename, content, ctype) in files.items():
        out += (
            "--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\nContent-Type: %s\r\n\r\n"
            % (boundary, k, filename, ctype)
        ).encode("utf-8")
        out += content + b"\r\n"
    out += ("--%s--\r\n" % boundary).encode("utf-8")
    return bytes(out), "multipart/form-data; boundary=%s" % boundary


def match_group(groups, names):
    norm = lambda s: re.sub(r"\s+", " ", str(s or "").lower().replace(":", " ").replace("_", " ")).strip()
    for want in names:
        for g in groups:
            if norm(g.get("name")) == want:
                return g
    for want in names:
        for g in groups:
            if want in norm(g.get("name")):
                return g
    return None


def create_token(account_id: str, zone_id: str, target: str, need_dns: bool) -> dict:
    groups = page_call(
        """
        const g = await cf("/user/tokens/permission_groups?per_page=200");
        if (g.status !== 200) return JSON.stringify({ __err: "读取权限组失败 HTTP " + g.status });
        return JSON.stringify({ data: ((g.json && g.json.result) || []).map(x => ({ id: x.id, name: x.name })) });
        """
    )

    kv = ["workers kv storage write", "workers kv storage edit"]
    if target == "pages":
        need = [["pages write", "pages edit"], kv]
    else:
        need = [["workers scripts write", "workers scripts edit"], kv]

    # 权限组要作用在对应资源上：没有指定 Zone 时申请 Zone 级权限会被拒
    if zone_id:
        need.append(["zone read"])
        # 绑定自定义域名要落在所选 Zone 的 DNS 上
        if need_dns:
            need.append(["dns write", "dns edit"])

    picked = []
    for names in need:
        hit = match_group(groups, names)
        if not hit:
            log("warn", "权限组 %s 未找到，跳过" % names[0])
        else:
            picked.append(hit["id"])
            log("info", "权限组 %s" % hit["name"])
    if not picked:
        raise RuntimeError("没有匹配到任何权限组，无法建 Token")

    resources = {"com.cloudflare.api.account.%s" % account_id: "*"}
    if zone_id:
        resources["com.cloudflare.api.account.zone.%s" % zone_id] = "*"

    body = {
        "name": "jkpanel-" + time.strftime("%Y%m%d%H%M"),
        "policies": [
            {"effect": "allow", "resources": resources, "permission_groups": [{"id": i} for i in picked]}
        ],
        "condition": {},
    }
    res = page_call(
        """
        const r = await cf("/user/tokens", "POST", %s);
        if (r.status !== 200) return JSON.stringify({ __err: "建 Token 失败 HTTP " + r.status + " " + (r.raw || JSON.stringify(r.json && r.json.errors)) });
        return JSON.stringify({ data: { value: r.json.result.value, id: r.json.result.id } });
        """
        % json.dumps(body)
    )
    return res


def wait_token(token: str):
    started = time.time()
    for _ in range(15):
        try:
            req = urllib.request.Request(CF_API + "/user/tokens/verify", headers={"Authorization": "Bearer " + token})
            with urllib.request.urlopen(req, timeout=8) as r:
                if r.status == 200:
                    waited = time.time() - started
                    if waited > 0.7:
                        log("ok", "Token 已生效（等待 %.1fs）" % waited)
                    return
        except Exception:
            pass
        time.sleep(0.7)
    log("warn", "Token 生效检测超时，继续尝试")


def temp_token(account_id: str, zone_id, target: str, need_dns=False) -> dict:
    """临时凭据，用完即撤销，避免账号里堆一堆 jkpanel- 开头的 Token。"""
    t = create_token(account_id, zone_id, target, need_dns)
    wait_token(t["value"])
    return t


def read_pending_tokens() -> list:
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            return [x for x in json.load(f) if isinstance(x, str)]
    except Exception:
        return []


def write_pending_tokens(items: list):
    try:
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump(items[:100], f, indent=2)
    except Exception:
        pass


def revoke_token(token: str, token_id: str) -> bool:
    """撤销临时 Token。

    临时 Token 只带 Workers/Pages/KV/DNS 权限，没有「User API Tokens」权限，
    拿它删自己一定是 403——原来就是这么静默失败的。改用创建它的面板会话来删。
    """
    if not token_id:
        return True

    js = (
        'const r = await cf("/user/tokens/%s", "DELETE");\n'
        'if (r.status !== 200) return JSON.stringify({ __err: "HTTP " + r.status });\n'
        'return JSON.stringify({ data: true });' % token_id
    )
    try:
        page_call(js)
        log("info", "已撤销临时 Token")
        return True
    except Exception as e:
        log("warn", "会话撤销失败（%s），改用 Token 自身" % e)

    try:
        cf_api(token, "DELETE", "/user/tokens/" + token_id)
        log("info", "已撤销临时 Token")
        return True
    except Exception as e:
        log("warn", "临时 Token %s 未撤销，已记入待清理（%s）" % (token_id, e))
        with STATE_LOCK:
            pend = read_pending_tokens()
            if token_id not in pend:
                write_pending_tokens([token_id] + pend)
        return False


def sweep_tokens() -> int:
    """清掉本工具建的临时 Token（名字固定为 jkpanel-年月日时分秒）。"""
    try:
        items = page_call(
            """
            const r = await cf("/user/tokens?per_page=100");
            if (r.status !== 200) return JSON.stringify({ data: [] });
            return JSON.stringify({ data: ((r.json && r.json.result) || []).map(x => ({ id: x.id, name: x.name })) });
            """
        ) or []
    except Exception:
        return 0

    pend = read_pending_tokens()
    killed, gone = 0, []
    for t in items:
        tid = t.get("id")
        name = t.get("name") or ""
        ours = bool(re.match(r"^jkpanel-\d{12}$", name))
        if not (tid in pend or ours):
            continue
        try:
            page_call(
                'const r = await cf("/user/tokens/%s", "DELETE");\n'
                'if (r.status !== 200) return JSON.stringify({ __err: "HTTP " + r.status });\n'
                'return JSON.stringify({ data: true });' % tid
            )
            killed += 1
            gone.append(tid)
        except Exception:
            pass

    left = [x for x in pend if x not in gone and any(t.get("id") == x for t in items)]
    if left != pend:
        write_pending_tokens(left)
    if killed:
        log("ok", "清理遗留 Token %d 个" % killed)
    return killed


def ensure_namespace(token: str, account_id: str, title="JKPanel") -> str:
    items = cf_api(token, "GET", "/accounts/%s/storage/kv/namespaces?per_page=100" % account_id) or []
    for n in items:
        if n.get("title") == title:
            log("info", "复用 KV 命名空间 %s" % title)
            return n["id"]
    created = cf_api(token, "POST", "/accounts/%s/storage/kv/namespaces" % account_id, {"title": title})
    log("ok", "已创建 KV 命名空间 %s" % title)
    return created["id"]


# --------------------------------------------------------------------------
# 部署
# --------------------------------------------------------------------------

BUSY = threading.Lock()


def deploy(opts: dict) -> dict:
    target = opts.get("target") or "workers"
    account_id = opts["accountId"]
    zone_id = opts["zoneId"]
    hostname = (opts.get("hostname") or "").strip().lower()
    name = (opts.get("scriptName") or "jkpanel").strip()
    # 部署阶段不再写面板密码，沿用 _worker.js 的默认值；需要时在「管理」里改
    password = ""
    manual = opts.get("manualToken") or ""
    need_domain = bool(hostname)

    log("info", "目标：%s" % ("Cloudflare Pages" if target == "pages" else "Cloudflare Workers"))
    script = get_script(refresh=bool(opts.get("refreshScript")))
    log("info", "脚本 %s · %d KB%s" % (script["sha"][:8], script["size"] // 1024, "（缓存）" if script["source"] == "cache" else ""))

    token = manual
    token_id = None
    if not token:
        log("info", "创建 API Token")
        created = create_token(account_id, zone_id, target, need_domain)
        token = created["value"]
        token_id = created["id"]
        log("ok", "Token %s" % token_id)
    else:
        log("info", "使用手动填入的 Token")
    wait_token(token)

    ns_id = ensure_namespace(token, account_id)
    result = {"ok": True, "target": target, "name": name, "hostname": hostname}
    try:
        if target == "pages":
            project = ensure_pages_project(token, account_id, name, ns_id, password)
            upload_pages(token, account_id, project["name"], script["buf"])
            if need_domain:
                bind_pages_domain(token, account_id, zone_id, project["name"], hostname, project["subdomain"])
                result["url"] = "https://" + hostname
            else:
                result["url"] = "https://" + project["subdomain"]
            result["name"] = project["name"]
            result["pagesDev"] = project["subdomain"]
        else:
            upload_worker(token, account_id, name, script["buf"], worker_metadata(ns_id, password))
            bind_worker_domain(token, account_id, zone_id, hostname, name)
            result["url"] = "https://" + hostname
    finally:
        # 自动建的 Token 用完就撤，不留残渣；手动填的 Token 不动
        if token_id:
            revoke_token(token, token_id)
            token_id = None

    result["script"] = {"sha": script["sha"], "size": script["size"]}
    log("ok", "部署完成 → %s" % result["url"])
    remember(
        {
            "target": target,
            "name": result["name"],
            "accountId": account_id,
            "zoneId": zone_id,
            "hostname": hostname,
            "url": result["url"],
            "sha": script["sha"],
            "at": int(time.time() * 1000),
        }
    )
    return result


def worker_metadata(ns_id: str, password: str = None, bindings=None) -> dict:
    if bindings is None:
        bindings = [{"type": "kv_namespace", "name": "JKPanel", "namespace_id": ns_id}]
        if password:
            bindings.append({"type": "plain_text", "name": "PASSWORD", "text": password})
    return {
        "main_module": "_worker.js",
        "compatibility_date": time.strftime("%Y-%m-%d"),
        "bindings": bindings,
        "observability": {"enabled": True},
    }


def upload_worker(token, account_id, name, code: bytes, metadata: dict):
    form = multipart(
        {"metadata": json.dumps(metadata)},
        {"_worker.js": ("_worker.js", code, "application/javascript+module")},
    )
    cf_api_retry(token, "PUT", "/accounts/%s/workers/scripts/%s" % (account_id, name), form=form)
    log("ok", "已上传脚本 %s（%d KB）" % (name, len(code) // 1024))


def bind_worker_domain(token, account_id, zone_id, hostname, name):
    try:
        cf_api(token, "PUT", "/accounts/%s/workers/domains" % account_id,
               {"zone_id": zone_id, "hostname": hostname, "service": name, "environment": "production"})
        log("ok", "已绑定域名 %s" % hostname)
    except ApiError as e:
        if "already" in e.message.lower() or "exist" in e.message.lower() or e.status == 409:
            items = cf_api(token, "GET", "/accounts/%s/workers/domains?zone_id=%s" % (account_id, zone_id)) or []
            hit = next((d for d in items if d.get("hostname") == hostname), None)
            if hit and hit.get("service") == name:
                log("info", "%s 已绑在本 Worker 上" % hostname)
                return
            raise RuntimeError("%s 已被 %s 占用" % (hostname, hit.get("service") if hit else "其他 Worker"))
        raise


def pages_name(s: str) -> str:
    s = re.sub(r"[^a-z0-9-]", "-", (s or "").lower())
    s = re.sub(r"-+", "-", s).strip("-")
    return s[:58]


def ensure_pages_project(token, account_id, project_name, ns_id, password) -> dict:
    name = pages_name(project_name)
    if not name:
        raise RuntimeError("Pages 项目名只能是小写字母、数字、连字符")
    project = None
    try:
        project = cf_api(token, "POST", "/accounts/%s/pages/projects" % account_id, {"name": name, "production_branch": "main"})
        log("ok", "已创建 Pages 项目 %s" % name)
    except ApiError as e:
        if e.code == 8000007 or "already" in e.message.lower():
            project = cf_api(token, "GET", "/accounts/%s/pages/projects/%s" % (account_id, name))
            log("info", "复用 Pages 项目 %s" % name)
        else:
            raise

    cf_api(token, "PATCH", "/accounts/%s/pages/projects/%s" % (account_id, name),
           {"deployment_configs": pages_configs(project, ns_id, password)})
    log("ok", "已写入项目绑定：KV")
    return {"name": name, "subdomain": (project or {}).get("subdomain") or (name + ".pages.dev")}


def pages_configs(project, ns_id=None, password=None) -> dict:
    """production 与 preview 两份配置都要写，且 KV 绑定的 fail_open 必须一致。

    Pages 接口的校验是：同一个 KV 绑定在两个环境里的 fail_open 值相同。
    只提交 production 时 preview 仍是空配置，会直接报
    "You must set the 'fail_open' property value equal for production and preview environments."
    """
    dep = (project or {}).get("deployment_configs") or {}
    today = time.strftime("%Y-%m-%d")
    prod = clean_pages_config(dep.get("production") or {})
    prev = clean_pages_config(dep.get("preview") or {})

    # 两个环境取并集后写同一份绑定，连 fail_open 也补齐，避免再被校验拦下
    kv = dict(prev.get("kv_namespaces") or {})
    kv.update(prod.get("kv_namespaces") or {})
    for k, v in list(kv.items()):
        if isinstance(v, dict) and "fail_open" not in v:
            kv[k] = dict(v, fail_open=False)
    nid = ns_id or (kv.get("JKPanel") or {}).get("namespace_id")
    if nid:
        kv["JKPanel"] = {"namespace_id": nid, "fail_open": False}

    out = {}
    for env, cfg in (("production", prod), ("preview", prev)):
        cfg["compatibility_date"] = today
        if kv:
            cfg["kv_namespaces"] = dict(kv)
        if password:
            cfg.setdefault("env_vars", {})["PASSWORD"] = {"value": password}
        out[env] = cfg
    return out


def clean_pages_config(cfg: dict) -> dict:
    """去掉只读字段与 secret 变量，避免 PATCH 被拒。"""
    out = {}
    for k, v in (cfg or {}).items():
        if k in ("id", "created_on", "modified_on"):
            continue
        out[k] = v
    env = out.get("env_vars") or {}
    out["env_vars"] = {k: v for k, v in env.items() if not (isinstance(v, dict) and v.get("type") == "secret_text")}
    return out


def upload_pages(token, account_id, project, code: bytes):
    form = multipart(
        {"branch": "main", "manifest": "{}", "commit_message": "JKPanel deploy"},
        {"_worker.js": ("_worker.js", code, "application/javascript+module")},
    )
    cf_api_retry(token, "POST", "/accounts/%s/pages/projects/%s/deployments" % (account_id, project), form=form)
    log("ok", "已上传 _worker.js（%d KB）" % (len(code) // 1024))


def bind_pages_domain(token, account_id, zone_id, project, hostname, subdomain):
    try:
        cf_api(token, "POST", "/accounts/%s/pages/projects/%s/domains" % (account_id, project), {"name": hostname})
        log("ok", "已挂域名 %s" % hostname)
    except ApiError as e:
        if e.code == 8000017 or "already" in e.message.lower() or "exist" in e.message.lower():
            log("info", "%s 已在项目域名列表" % hostname)
        else:
            raise

    target = subdomain or (project + ".pages.dev")
    items = cf_api(token, "GET", "/zones/%s/dns_records?name=%s" % (zone_id, urllib.parse.quote(hostname))) or []
    hit = next((r for r in items if r.get("name") == hostname), None)
    if hit:
        if hit.get("type") == "CNAME" and str(hit.get("content", "")).lower() == target.lower():
            log("info", "解析已存在 CNAME → %s" % target)
        else:
            log("warn", "已有 %s 记录指向 %s，请手动改成 CNAME → %s" % (hit.get("type"), hit.get("content"), target))
        return
    cf_api(token, "POST", "/zones/%s/dns_records" % zone_id,
           {"type": "CNAME", "name": hostname, "content": target, "proxied": True, "ttl": 1})
    log("ok", "已建 CNAME %s → %s" % (hostname, target))


# --------------------------------------------------------------------------
# 资源管理
# --------------------------------------------------------------------------

def our_by(kind: str, name: str, deps) -> bool:
    """本地部署记录或名称前缀命中，作为指纹缺失时的兜底。"""
    if (name or "").lower().startswith("jkpanel"):
        return True
    for d in deps:
        if d.get("target") != kind:
            continue
        if d.get("name") == name or d.get("id") == name:
            return True
    return False


def list_resources(account_id: str) -> dict:
    """只返回 JKPanel 自己创建的 Worker 与 Pages。

    判定顺序：
    1. 脚本 / 项目设置里带名为 JKPanel 的 KV 绑定，资源改名后依然认得
    2. 本地 state.json 的部署记录
    3. 名称以 jkpanel 开头
    """
    deps = read_state()["deployments"]

    data = page_call(
        """
        const A = "%s";
        const hasJk = (binds) => {
          if (!binds) return false;
          const hitOne = (x) => !!x && (x.name === "JKPanel" || x.binding === "JKPanel");
          if (Array.isArray(binds)) return binds.some(hitOne);
          return Object.keys(binds).some((k) => k === "JKPanel") || Object.values(binds).some(hitOne);
        };

        const out = { workers: [], pages: [] };

        // 三个列表接口互不依赖，并发拿，省掉串行等待
        const [d, w, p] = await Promise.all([
          cf("/accounts/" + A + "/workers/domains"),
          cf("/accounts/" + A + "/workers/scripts"),
          cf("/accounts/" + A + "/pages/projects"),
        ]);

        const dBy = {};
        if (d.status === 200) (d.json.result || []).forEach((x) => {
          (dBy[x.service] = dBy[x.service] || []).push({ id: x.id, hostname: x.hostname, zone_id: x.zone_id });
        });

        const scripts = w.status === 200 ? (w.json.result || []) : [];
        out.workers = await Promise.all(scripts.map(async (s) => {
          const st = await cf("/accounts/" + A + "/workers/scripts/" + encodeURIComponent(s.id) + "/settings");
          const bindings = st.status === 200 ? (st.json.result || {}).bindings : null;
          return {
            name: s.id, created: s.created_on, modified: s.modified_on,
            domains: dBy[s.id] || [], fp: hasJk(bindings),
          };
        }));

        const projects = p.status === 200 ? (p.json.result || []) : [];
        out.pages = await Promise.all(projects.map(async (x) => {
          let hit = false, seen = false;
          const cfg = x.deployment_configs;
          if (cfg) {
            Object.keys(cfg).forEach((k) => {
              if ((cfg[k] || {}).kv_namespaces) {
                seen = true;
                if (hasJk(cfg[k].kv_namespaces)) hit = true;
              }
            });
          }
          if (!seen) {
            const one = await cf("/accounts/" + A + "/pages/projects/" + encodeURIComponent(x.name));
            const c2 = one.status === 200 ? ((one.json.result || {}).deployment_configs || {}) : {};
            Object.keys(c2).forEach((k) => { if (hasJk((c2[k] || {}).kv_namespaces)) hit = true; });
          }
          // 项目对象里的 domains 只有部分域名（在初始化的不在里面），
          // 我们自己的项目才额外查一次完整域名表
          let domains = x.domains || [];
          if (hit) {
            const dd = await cf("/accounts/" + A + "/pages/projects/" + encodeURIComponent(x.name) + "/domains");
            if (dd.status === 200) {
              domains = ((dd.json.result || []).map((y) => ({ name: y.name, status: y.status })));
            }
          }
          return { name: x.name, subdomain: x.subdomain, created: x.created_on, domains: domains, fp: hit };
        }));

        return JSON.stringify({ data: out });
        """
        % account_id
    )

    workers = [w for w in data["workers"] if w.get("fp") or our_by("workers", w["name"], deps)]
    pages = [p for p in data["pages"] if p.get("fp") or our_by("pages", p["name"], deps)]

    for w in workers:
        w["mine"] = True
        w["kind"] = "worker"
    for p in pages:
        p["mine"] = True
        p["kind"] = "pages"
        p["domains"] = [
            x for x in p["domains"]
            if not (x.get("name") if isinstance(x, dict) else x).endswith(".pages.dev")
        ]

    return {"workers": workers, "pages": pages, "deployments": deps}


def delete_resource(body: dict):
    kind = body.get("kind")
    account_id = body.get("accountId")
    name = body.get("name")
    if kind == "worker":
        page_call(
            """
            const d = await cf("/accounts/%s/workers/domains");
            for (const x of ((d.status === 200 ? d.json.result : []) || []).filter(x => x.service === %s)) {
              await cf("/accounts/%s/workers/domains/" + x.id, "DELETE");
            }
            const r = await cf("/accounts/%s/workers/scripts/%s?force=true", "DELETE");
            if (r.status !== 200) return JSON.stringify({ __err: "删除 Worker 失败 HTTP " + r.status + " " + (r.raw || "") });
            return JSON.stringify({ data: { ok: true } });
            """
            % (account_id, json.dumps(name), account_id, account_id, name)
        )
    elif kind == "pages":
        page_call(
            """
            const r = await cf("/accounts/%s/pages/projects/%s", "DELETE");
            if (r.status !== 200) return JSON.stringify({ __err: "删除 Pages 失败 HTTP " + r.status + " " + (r.raw || "") });
            return JSON.stringify({ data: { ok: true } });
            """
            % (account_id, name)
        )
    elif kind == "token":
        page_call(
            """
            const r = await cf("/user/tokens/%s", "DELETE");
            if (r.status !== 200) return JSON.stringify({ __err: "删除 Token 失败 HTTP " + r.status });
            return JSON.stringify({ data: { ok: true } });
            """
            % name
        )
    elif kind == "kv":
        page_call(
            """
            const r = await cf("/accounts/%s/storage/kv/namespaces/%s", "DELETE");
            if (r.status !== 200) return JSON.stringify({ __err: "删除 KV 失败 HTTP " + r.status });
            return JSON.stringify({ data: { ok: true } });
            """
            % (account_id, name)
        )
    else:
        raise RuntimeError("未知资源类型")

    with STATE_LOCK:
        s = read_state()
        target = "pages" if kind == "pages" else "workers"
        s["deployments"] = [d for d in s["deployments"] if not (d.get("target") == target and d.get("name") == body.get("name"))]
        write_state(s)


def refresh_deploy(body: dict) -> dict:
    target = body.get("target")
    account_id = body["accountId"]
    name = body["name"]
    password = body.get("password")

    script = get_script(refresh=True)
    log("info", "更新 %s → 脚本 %s（%d KB）" % (name, script["sha"][:8], script["size"] // 1024))

    tmp = temp_token(account_id, None, target, False)
    token = tmp["value"]
    try:
        if target == "pages":
            project = cf_api(token, "GET", "/accounts/%s/pages/projects/%s" % (account_id, name))
            cf_api(token, "PATCH", "/accounts/%s/pages/projects/%s" % (account_id, name),
                   {"deployment_configs": pages_configs(project, None, password)})
            upload_pages(token, account_id, name, script["buf"])
            log("ok", "已更新 Pages 项目 %s" % name)
        else:
            settings = page_call(
                """
                const r = await cf("/accounts/%s/workers/scripts/%s/settings");
                if (r.status !== 200) return JSON.stringify({ __err: "读取 Worker 设置失败 HTTP " + r.status });
                return JSON.stringify({ data: { bindings: r.json.result.bindings || [] } });
                """
                % (account_id, name)
            )
            bindings = [b for b in (settings.get("bindings") or []) if b.get("type") != "secret_text"]
            if password:
                bindings = [b for b in bindings if not (b.get("type") == "plain_text" and b.get("name") == "PASSWORD")]
                bindings.append({"type": "plain_text", "name": "PASSWORD", "text": password})
            if not any(b.get("type") == "kv_namespace" and b.get("name") == "JKPanel" for b in bindings):
                log("warn", "没有找到 JKPanel 的 KV 绑定")
            upload_worker(token, account_id, name, script["buf"], worker_metadata("", None, bindings))
            log("ok", "已更新 Worker %s（域名绑定不变）" % name)
    finally:
        revoke_token(token, tmp["id"])

    return {"ok": True, "script": {"sha": script["sha"], "size": script["size"]}}


def set_worker_domain(body: dict) -> dict:
    account_id = body["accountId"]
    zone_id = body.get("zoneId")
    name = body["name"]
    hostname = (body.get("hostname") or "").strip().lower()
    action = body.get("action") or "replace"

    tmp = temp_token(account_id, zone_id, "workers", True)
    token = tmp["value"]
    try:
        items = cf_api(token, "GET", "/accounts/%s/workers/domains" % account_id) or []
        mine = [d for d in items if d.get("service") == name]

        if action == "remove":
            hit = [d for d in mine if d.get("hostname") == hostname]
            if not hit:
                raise RuntimeError("没有绑定 %s" % hostname)
            for d in hit:
                cf_api(token, "DELETE", "/accounts/%s/workers/domains/%s" % (account_id, d["id"]))
                log("ok", "已解绑 %s" % d.get("hostname"))
        else:
            if action != "add":
                for d in mine:
                    cf_api(token, "DELETE", "/accounts/%s/workers/domains/%s" % (account_id, d["id"]))
                    log("info", "已解绑 %s" % d.get("hostname"))
            if hostname:
                if not zone_id:
                    raise RuntimeError("缺少域名对应的 zone")
                if not any(d.get("hostname") == hostname for d in mine):
                    bind_worker_domain(token, account_id, zone_id, hostname, name)
    finally:
        revoke_token(token, tmp["id"])

    if action == "replace":
        with STATE_LOCK:
            s = read_state()
            for d in s["deployments"]:
                if d.get("target") == "workers" and d.get("name") == name:
                    d["hostname"] = hostname
                    d["url"] = ("https://" + hostname) if hostname else d.get("url")
            write_state(s)

    return {"ok": True, "hostname": hostname, "action": action}


def set_pages_domain(body: dict) -> dict:
    account_id = body["accountId"]
    zone_id = body.get("zoneId")
    name = body["name"]
    hostname = (body.get("hostname") or "").strip().lower()
    action = body.get("action") or "add"

    tmp = temp_token(account_id, zone_id, "pages", bool(hostname))
    token = tmp["value"]
    try:
        if action == "remove":
            cf_api(token, "DELETE", "/accounts/%s/pages/projects/%s/domains/%s" % (account_id, name, hostname))
            log("ok", "已移除域名 %s" % hostname)
        else:
            if not hostname:
                raise RuntimeError("请填写域名")
            if not zone_id:
                raise RuntimeError("缺少域名对应的 zone")
            project = cf_api(token, "GET", "/accounts/%s/pages/projects/%s" % (account_id, name)) or {}
            bind_pages_domain(token, account_id, zone_id, name, hostname, project.get("subdomain"))
    finally:
        revoke_token(token, tmp["id"])

    if action != "remove":
        with STATE_LOCK:
            s = read_state()
            for d in s["deployments"]:
                if d.get("target") == "pages" and d.get("name") == name:
                    d["hostname"] = hostname
                    d["url"] = "https://" + hostname
            write_state(s)

    return {"ok": True}


# --------------------------------------------------------------------------
# HTTP 服务
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "JKPanel/" + VERSION

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body, ctype="application/json; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _json(self, code: int, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        try:
            path = self.path.split("?")[0]
            query = {}
            if "?" in self.path:
                for part in self.path.split("?", 1)[1].split("&"):
                    if "=" in part:
                        k, v = part.split("=", 1)
                        query[urllib.parse.unquote(k)] = urllib.parse.unquote(v)

            if path in ("/", "/index.html"):
                with open(os.path.join(bundle_dir(), "ui.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")

            if path == "/api/health":
                browser = find_browser()
                cache = read_cache()
                return self._json(200, {
                    "app": APP,
                    "version": VERSION,
                    "build": BUILD,
                    "browser": os.path.basename(browser) if browser else None,
                    "script": {"sha": cache["sha"], "size": cache["size"], "at": cache["at"]} if cache else None,
                    "home": HOME,
                    "port": PORT,
                })

            if path == "/api/script/check":
                try:
                    return self._json(200, check_update())
                except Exception as e:
                    cache = read_cache()
                    return self._json(200, {
                        "error": str(e),
                        "current": {"sha": cache["sha"], "size": cache["size"], "at": cache["at"]} if cache else None,
                    })

            if path == "/api/state":
                return self._json(200, read_state())

            if path == "/api/session":
                if not PAGE.ws:
                    try:
                        if not cdp_version():
                            return self._json(200, {"loggedIn": False, "reason": "browser-not-started"})
                        PAGE.connect()
                    except Exception as e:
                        return self._json(200, {"loggedIn": False, "reason": str(e)})
                try:
                    return self._json(200, read_session())
                except Exception as e:
                    PAGE.close()
                    return self._json(200, {"loggedIn": False, "reason": str(e)})

            if path == "/api/logs":
                since = int(query.get("since") or 0)
                with LOG_LOCK:
                    items = [x for x in LOGS if x["seq"] > since]
                    last = LOG_SEQ
                return self._json(200, {"logs": items, "last": last})

            if path == "/api/resources":
                account_id = query.get("accountId")
                if not account_id:
                    return self._json(400, {"ok": False, "error": "缺少账号"})
                try:
                    data = list_resources(account_id)
                    return self._json(200, dict(ok=True, **data))
                except Exception as e:
                    return self._json(500, {"ok": False, "error": str(e)})

            return self._send(404, "404", "text/plain; charset=utf-8")
        except Exception as e:
            return self._json(500, {"ok": False, "error": str(e)})

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            if path == "/api/browser":
                launch_browser()
                return self._json(200, {"ok": True})

            if path == "/api/script/download":
                try:
                    s = get_script(refresh=True)
                except Exception as e:
                    log("error", "获取脚本失败：%s" % e)
                    return self._json(200, {"ok": False, "error": str(e)})
                log("ok", "脚本已就绪 %s（%d KB，源 %s）" % (s["sha"][:8], s["size"] // 1024, s.get("source") or "cache"))
                return self._json(200, {"ok": True, "script": {"sha": s["sha"], "size": s["size"], "at": s["at"]}})

            body = self._body()

            if path == "/api/deploy":
                if BUSY.locked():
                    return self._json(409, {"ok": False, "error": "有任务在执行"})
                target = "pages" if body.get("target") == "pages" else "workers"
                hostname = (body.get("hostname") or "").strip()
                if not body.get("accountId") or not body.get("zoneId"):
                    return self._json(400, {"ok": False, "error": "缺少账号或域名"})
                if target == "workers" and not hostname:
                    return self._json(400, {"ok": False, "error": "Workers 必须填写主机名"})
                with BUSY:
                    log("info", "---------- 开始部署 ----------")
                    try:
                        out = deploy(body)
                        log("info", "---------- 部署结束 ----------")
                        return self._json(200, out)
                    except Exception as e:
                        log("error", "部署中断：%s" % e)
                        return self._json(500, {"ok": False, "error": str(e)})

            if path == "/api/delete":
                if BUSY.locked():
                    return self._json(409, {"ok": False, "error": "有任务在执行"})
                with BUSY:
                    log("info", "删除 %s %s" % (body.get("kind"), body.get("name") or body.get("id")))
                    try:
                        delete_resource(body)
                        log("ok", "已删除 %s" % (body.get("name") or body.get("id")))
                        return self._json(200, {"ok": True})
                    except Exception as e:
                        log("error", "删除失败：%s" % e)
                        return self._json(500, {"ok": False, "error": str(e)})

            if path == "/api/refresh":
                if BUSY.locked():
                    return self._json(409, {"ok": False, "error": "有任务在执行"})
                with BUSY:
                    try:
                        return self._json(200, refresh_deploy(body))
                    except Exception as e:
                        log("error", "更新失败：%s" % e)
                        return self._json(500, {"ok": False, "error": str(e)})

            if path == "/api/worker/domain":
                if BUSY.locked():
                    return self._json(409, {"ok": False, "error": "有任务在执行"})
                with BUSY:
                    try:
                        return self._json(200, set_worker_domain(body))
                    except Exception as e:
                        log("error", "改动域名失败：%s" % e)
                        return self._json(500, {"ok": False, "error": str(e)})

            if path == "/api/pages/domain":
                if BUSY.locked():
                    return self._json(409, {"ok": False, "error": "有任务在执行"})
                with BUSY:
                    try:
                        return self._json(200, set_pages_domain(body))
                    except Exception as e:
                        log("error", "改动域名失败：%s" % e)
                        return self._json(500, {"ok": False, "error": str(e)})

            return self._send(404, "404", "text/plain; charset=utf-8")
        except Exception as e:
            return self._json(500, {"ok": False, "error": str(e)})


def open_ui(port=None):
    global BROWSER_PROC
    port = port or PORT
    ui = "http://127.0.0.1:%d" % port
    if cdp_version():
        try:
            # 已经有界面标签就激活它，不要越开越多
            for t in cdp_call("/json/list"):
                if t.get("type") == "page" and (t.get("url") or "").rstrip("/") == ui:
                    cdp_call("/json/activate/%s" % t.get("id"))
                    return
            tab = cdp_call("/json/new?%s" % ui, "PUT", 8)
            if tab.get("id"):
                cdp_call("/json/activate/%s" % tab["id"])
            return
        except Exception:
            pass
    try:
        exe = find_browser()
        if exe:
            os.makedirs(PROFILE_DIR, exist_ok=True)
            BROWSER_PROC = subprocess.Popen(
                [
                    exe,
                    "--remote-debugging-port=%d" % _PORT[0],
                    "--user-data-dir=%s" % PROFILE_DIR,
                    "--remote-allow-origins=*",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-features=msEdgeFirstRunExperience,msEdgeSidebarV2",
                    "--new-window",
                    "--window-size=1280,940",
                    ui,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
    except Exception:
        pass
    try:
        webbrowser.open(ui)
    except Exception:
        pass


def _pid_alive(pid):
    if os.name != "nt":
        return True
    try:
        import ctypes

        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong(0)
        k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return code.value == 259  # STILL_ACTIVE
    except Exception:
        return False


def shutdown_browser(budget=3.0):
    """关掉由本程序启动的浏览器实例。

    只认 launch_browser() / open_ui() 自己 Popen 出来的那一份，它的
    user-data-dir 在工具目录下，与用户的日常浏览器互不相干。复用已有调试
    实例、或走 webbrowser.open 兜底的情况下 BROWSER_PROC 为空，这里直接
    不动手，避免把用户正在用的窗口一起关掉。
    """
    proc = BROWSER_PROC
    if proc is None or proc.poll() is not None:
        return
    pid = proc.pid
    t0 = time.monotonic()
    try:
        info = json.loads(
            urllib.request.urlopen(
                "http://127.0.0.1:%d/json/version" % _PORT[0], timeout=1.2
            ).read()
        )
        ws = WS()
        ws.connect(info.get("webSocketDebuggerUrl") or "", timeout=1.2)
        try:
            ws.call("Browser.close", {}, timeout=1.0)
        finally:
            try:
                ws.close()
            except Exception:
                pass
    except Exception:
        pass
    # 给它一点时间自己收尾（Cookie 落盘要靠这一步），没退再按进程号收
    while time.monotonic() - t0 < budget:
        if not _pid_alive(pid):
            return
        time.sleep(0.15)
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        )
    except Exception:
        pass


_CONSOLE_HOOKS = []


def hook_console_close():
    """控制台窗口被关闭时，立刻结束本进程。

    PyInstaller 的单文件程序由引导进程和业务进程两层组成，两层都挂在同一个
    控制台上，各自收到 CTRL_CLOSE_EVENT。默认处理会走正常退出流程，本地服务
    还在处理请求时可能被拖住，表现为窗口没了、进程还在。这里直接退，不留尾巴。
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        try:
            kernel32.SetConsoleTitleW("%s %s" % (APP, VERSION))
        except Exception:
            pass

        proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def on_event(evt):
            # 2 关闭窗口 / 5 注销 / 6 关机：先关掉自己拉起的浏览器，再结束进程
            if evt in (2, 5, 6):
                try:
                    shutdown_browser()
                except Exception:
                    pass
                os._exit(0)
            # Ctrl+C、Ctrl+Break 交回默认处理，保持中断可用
            return False

        handler = proto(on_event)
        _CONSOLE_HOOKS.append(handler)
        if not kernel32.SetConsoleCtrlHandler(handler, True):
            _CONSOLE_HOOKS.pop()
    except Exception:
        pass


def main():
    hook_console_close()
    global PORT
    port = PORT
    server = None
    for _ in range(8):
        try:
            server = ThreadingHTTPServer((HOST, port), Handler)
            PORT = port
            break
        except OSError:
            info = instance_info(port) or {}
            if info.get("version") == VERSION and info.get("build") == BUILD:
                # 同一份构建已在跑，只把界面叫到前面，本进程退出
                say("  已在运行：http://127.0.0.1:%d" % port)
                if not os.environ.get("NO_OPEN"):
                    open_ui(port)
                time.sleep(2)
                return
            log("warn", "端口 %d 上是另一份实例（%s/%s），改用 %d"
                % (port, info.get("version") or "未知", info.get("build") or "旧构建", port + 1))
            port += 1
    if server is None:
        return

    server.daemon_threads = True

    say("")
    say("  %s %s" % (APP, VERSION))
    say("  http://127.0.0.1:%d" % PORT)
    say("  数据目录 %s" % HOME)
    say("")

    log("info", "服务已启动 http://127.0.0.1:%d" % PORT)
    if not os.environ.get("NO_OPEN"):
        threading.Timer(1.0, lambda: open_ui(PORT)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
