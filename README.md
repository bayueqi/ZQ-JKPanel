# ZQ-JKPanel

单文件 Cloudflare Workers 应用，一个 Worker 同时承担 VLESS / Trojan 节点隧道、订阅分发与 Web 管理面板。

![界面](src/界面.png)

## 能力

| 项目 | 说明 |
|---|---|
| 节点协议 | VLESS、Trojan，可单独输出或同时输出 |
| 传输层 | WebSocket、XHTTP、gRPC，可多选并存 |
| 入站组合 | 优选IP/域名 × ProxyIP 决定直连与回退；入口地址 × 其它代理决定代理侧节点 |
| 上游代理 | socks5 / http / https / sstp / turn，支持多条 |
| 订阅格式 | 按 UA 识别 Clash、Sing-Box、Surge、Loon、Quantumult X，非原生格式交由 subconverter 转换 |
| 加密 | ECH，可自定义 SNI 与 DoH 解析地址 |
| 动态上游 | 列表内 `http(s)://` 条目按订阅源处理，结果即时并入本次响应，不写入存储 |
| 鉴权 | 密码登录，`panel_auth` 签名 Cookie，路径与参数混淆 |

## 部署

### 方式一：一键部署（Windows）

`tools/JKPanel` 是配套的一键部署工具，由 GitHub Actions 在 `windows-latest` 上打包成单个 exe，运行机器不需要 Node、Python 或 wrangler。

1. 打开 [Releases](../../releases) 下载最新版本的 `JKPanel.exe`；也可从 Actions 的 `JKPanel-windows-x64` artifact 获取
2. 将 exe 置于独立目录后双击运行。程序在 `127.0.0.1:8790` 启动本地服务，并自动打开页面
3. 点击「登录 Cloudflare」。工具启动独立浏览器窗口（复用系统 Edge 或 Chrome，配置隔离在工具目录内），登录、验证码与二次验证均在该窗口内完成，账号密码不经过工具
4. 返回工具页面，在转盘上点击「部署」，依次选择账号、域名与部署方式
5. 点击「开始部署」，过程与日志显示在「日志」扇区，结束后给出可访问地址

两种方式的区别：

| 方式 | 域名 | 说明 |
|---|---|---|
| Workers | 必须绑定自定义域名 | Worker 的 `workers.dev` 默认域名不能用于节点 |
| Pages | 可用 `<项目名>.pages.dev` | 不绑域名也能直接访问，适合先验证链路 |

鉴权通过面板自身的接口创建临时 API Token（仅 `Workers Scripts`、`Workers KV`、`Pages`、`Zone`、`DNS` 权限），用完立即撤销，不在磁盘上保留长期凭据。

工具行为：

- 数据保存在 exe 同级的 `data/` 目录：浏览器登录态、`_worker.js` 缓存、部署记录。目录不可写时退回 `%LOCALAPPDATA%\JKPanel\data`
- 「管理」只列 Worker 与 Pages 两类资源，识别依据是资源设置中是否含名为 `JKPanel` 的 KV 绑定；本地部署记录与名称前缀仅作兜底，资源改名后仍可识别
- 支持改绑域名、删除资源，删除立即生效
- 部署页的「检查更新」比对 `_worker.js` 的 sha256，与仓库主线一致时不重复下载

> exe 未做代码签名，首次运行时可能被 SmartScreen 拦截，点「更多信息」→「仍要运行」即可。

### 方式二：手动部署

1. 登录 Cloudflare 控制台
2. 左侧进入 **Workers 和 Pages**
3. 点击 **创建应用程序** → 选择 **创建 Worker**
4. 输入 Worker 名称并创建
5. 进入在线编辑器：
   - 删除默认模板代码
   - 打开本仓库的 `_worker.js`，复制全部内容
   - 粘贴到 Cloudflare 在线编辑器中
6. 点击右上角 **保存并部署**
7. 创建 KV 命名空间：
   - 左侧进入 **存储和数据库**，点击 **KV**
   - 点击 **创建命名空间**，名称建议：`JKPanel`
8. 在 Worker 详情页绑定 KV：
   - 打开 Worker → **设置** → **变量** → **KV 命名空间绑定** → **添加绑定**
   - 变量名称：`JKPanel`
   - 选择刚创建的 KV 命名空间
   - 点击 **保存**
9. 绑定自定义域名（注意：不能使用 workers 默认域名）
10. 访问该域名，面板与节点由同一个 Worker 提供

## 配置参考

### 基础配置

| 配置项 | 说明 |
|---|---|
| 密码 | 面板登录凭据，未设置时使用默认值 `admin`，部署后应立即修改 |
| UUID | 节点凭据，同时作为订阅地址的鉴权参数。首次部署自动随机生成，可在面板重新生成 |
| 协议类型 | VLESS / Trojan，至少选择一项 |
| 传输类型 | WebSocket / XHTTP / gRPC，至少选择一项，可多选。节点名格式 `协议-传输 备注`，协议取 `V` 或 `T`，传输取 `W` / `X` / `G`，例如 `V-G 香港`。XHTTP 要求 mihomo 1.19.22 以上或新版 Xray；gRPC 要求 Worker 部署在 Cloudflare 并开启 gRPC（网络 → gRPC）。Sing-Box 订阅不含 XHTTP，Surge / Loon / Quantumult X 订阅仅含 WebSocket |
| gRPC 模式 | `gun` 单流（默认），`multi` 多连接复用一条 HTTP/2。`mode` 参数仅 Xray 系客户端读取，mihomo 侧固定单流 |
| gRPC UA | 覆盖 gRPC 客户端 User-Agent，可通过「获取当前 UA」填入本机浏览器标识。Clash 订阅写入 `grpc-opts.grpc-user-agent`，其余格式不含此项 |
| 订阅转换服务 | subconverter 服务根地址（ZQ-SubApi 即该层），留空使用内置默认；可用环境变量 `SUBCONVERTER_BASE` 指定 |
| 订阅转换配置 | ACL4SSR 规则预设，或自填 `.ini` 地址，仅对 Clash 订阅生效；选择「不使用」时采用服务端默认规则 |
| ECH | 加密 SNI 以绕过 DNS 污染，「高级」中可修改 SNI 与 DoH 地址 |

### 节点配置

| 列表 | 说明 |
|---|---|
| 优选IP/域名 | 客户端入口，填 IP 或域名，可带端口：`162.159.198.1:8443`、`store.ubi.com:443`、`[IPv6]:端口`，可加备注 |
| ProxyIP | 中转地址，支持多条。每条「优选IP × ProxyIP」生成一个直连失败后回退 ProxyIP 的节点；留空则仅生成直连节点 |
| 入口地址 | 客户端入口，填 IP 或域名，可带端口，留空使用本项目域名。每组「入口地址 × 其它代理」生成一组节点 |
| 其它代理 | 上游代理，支持多条，备注即节点名。格式 `[协议://]user:pass@host:port`，省略协议按 socks5 |
| 全局开关 | 开启时仅走其它代理；关闭时优先直连，失败后回退其它代理 |
| 订阅源协议 | 勾选 socks5 / http / https / sstp / turn，决定其它代理类订阅源采纳哪些协议类型，至少保留一项 |

## 构建

推送到 `main` 或打 `v*` 标签时，`.github/workflows/build.yml` 自动执行：

- 在 `windows-latest` 上安装 Python 3.13 与 PyInstaller
- 单文件打包 `tools/JKPanel/jkpanel.py`，内嵌 `ui.html`，图标取 `tools/JKPanel/icon/JKPanel.ico`
- 产物上传为 `JKPanel-windows-x64` artifact；标签构建额外发布到 Releases

本地复现同样的产物：

```bash
cd tools/JKPanel
pyinstaller --noconfirm --clean --onefile --windowed \
  --name JKPanel --icon icon/JKPanel.ico \
  --add-data "ui.html;." --optimize 2 \
  --upx-dir .tools/upx \
  --exclude-module tkinter --exclude-module unittest \
  jkpanel.py
```

输出在 `tools/JKPanel/dist/JKPanel.exe`，约 7.3 MB。完整参数（全部排除项与 UPX 版本）以 `.github/workflows/build.yml` 为准；不提供 `--upx-dir` 时产物约 9 MB。程序只依赖 Python 标准库，无第三方运行时依赖。
