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

## 部署步骤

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
| 密码 | 面板登录凭据，默认 `admin`，部署后应立即修改 |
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
