# WeChatBridge

面向 Windows 微信 PC 4.2.x 的零内存注入 OneBot v11 反向 WebSocket 桥接器，原生适配 AstrBot，内置本地 Web 控制台。

[![CI](https://github.com/slimelu/astrbot-wechat-pc-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/slimelu/astrbot-wechat-pc-bridge/actions/workflows/ci.yml) [![Release](https://img.shields.io/github/v/release/slimelu/astrbot-wechat-pc-bridge)](https://github.com/slimelu/astrbot-wechat-pc-bridge/releases) ![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB) ![WeChat PC](https://img.shields.io/badge/WeChat_PC-4.2.x-07C160) ![OneBot](https://img.shields.io/badge/OneBot-v11-0EA5E9) [![License: MIT](https://img.shields.io/badge/License-MIT-22C55E.svg)](LICENSE)

> [!IMPORTANT]
> - **零进程内存注入**。桥接器独立运行于微信已登录的交互式 Windows 会话，出站通过 Windows UI Automation 与 `PostMessageW` 窗口接口投递，配合桌面空闲门禁避让前台操作，全程不向 `Weixin.exe` 注入 DLL 或修改进程内存。
> - **不含数据库密钥逆向工具**。本仓库提供协议桥接、只读快照消费和窗口自动化，不含提取微信数据库密钥的逆向工具或脚本。实时读信需要运行桥的 Windows 用户自行准备本机获授权的账户状态，例如 `state/account-keys.dpapi`。未准备密钥时仍可使用离线配置向导、本地控制台和窗口诊断。
> - **合规用途**。本项目仅供个人学习与桌面无障碍技术研究，严禁用于批量群发、商业灰产或违反平台服务协议的用途。

## 本地控制台

![运行总览（浅色）](docs/screenshots/overview-light.png)

![白名单与独立窗（深色）](docs/screenshots/whitelist-dark.png)

在开启看板的微信桥上打开 `http://127.0.0.1:23200/`。首次登录使用运行桥的 Windows 用户读取 `data/dashboard_token`，文件只授权当前用户。控制台管理令牌与 OneBot 的 Access Token 各自独立。会话持续八小时，重启桥会使会话失效。

1. **账号绑定**。在官方电脑微信登录，点击「扫描账号」，查看三个数据库的读取与已有授权匹配结果，选择目录绑定。已有桥可在配置的 `xwechat_files_dir` 指定自定义数据根。首次没有配置时运行 `python bridge.py` 即可打开配置模式。在此绑定账号、设置主人与连接参数，然后重启桥。切换微信号会清空配置中的授权，映射库与游标按账号隔离。已有部署沿用原账号数据库。
2. **联系人与授权**。搜索当前账号可读快照里的昵称、备注或 ID。无快照时直接填写微信 ID。主人需填写 OneBot 编号，群可使用自动分配或显式编号。静态私聊许可与动态审批分别显示。主人优先，动态屏蔽优先于静态私聊许可。移除静态许可后，原有动态批准仍然有效。移除群授权后保留 SQLite 中的历史编号。独立窗只读核验，可手动在官方客户端打开。
3. **连接与防打扰**。留空 Access Token 会保留已有值。多页并发编辑时，请刷新至最新配置再保存。保存先写单文件 `config.json.bak`，再原子替换配置。授权群、静态私聊、发图空闲阈值、最小间隔和额外的普通回复避让即时更新。账号、固定身份映射、连接地址和连接令牌需重启。新群指定自定义编号时会等待重启再放行。首次生成的 OneBot 令牌可在表单中替换为接收端的值。
4. **运行总览**。查看连接、游标、环境体检、近期流水和日志。日志仅返回固定事件描述，可按级别筛选。暂停发图的期限为 15 分钟。没有本机授权的分片会显示未匹配。

本机检查可读取 `GET /api/health`。其他接口需要 `X-WeChatBridge-Token`，或浏览器登录后的 HttpOnly、SameSite=Strict Cookie 与页面会话凭据。写请求同时需要精确匹配的 Origin、`X-WeChatBridge-Action: 1` 和 JSON 正文。不要把两个令牌写入命令行历史或普通日志。

## 入站

- 上报文本、群内提及、引用、拍一拍、撤回和表情。图片支持微信 V2 `.dat` 解码，视频优先使用已下载的本地文件。
- `wxgf` 高清原图可由本机 FFmpeg 解码为 PNG，转换失败时直接尝试已落盘的缩略图。
- 从 `media_0.db` 等媒体分库提取 SILK，并转为 WAV 供语音处理。
- 解包网页分享与视频号卡片。对类型 `49/6` 的已下载文档提取文本，支持常见纯文本格式、DOCX、XLSX 和含文本层的 PDF。
- 响应 `wx_get_group_history`，按授权群和消息范围回溯上下文，供爬楼使用。入站游标落盘，重启后接续读取。

## 出站

- 文字优先通过 UI Automation 写入输入框并触发发送。适配的独立聊天窗可用 `PostMessageW` 无焦点发送，锁屏时也可送达。发送前核对目标窗口和草稿。
- 保留可点击的 HTTP(S) 链接，展开 `[标题](网址)`，保护网址内的 `@`，脱敏敏感查询参数。长文切分避开完整链接，GFM 表格转换为微信可读的纯文本。
- 发图及缺失独立聊天窗的恢复受桌面空闲门禁约束。门禁结合 `SHQueryUserNotificationState`、键鼠与手柄活动、音频及前台窗口状态。处理带 `dsh_requested_image` 的主动要图回复时，遇锁屏或桌面忙碌会改发暂缓文字提示。
- 出站共用一把异步锁串行处理，按会话限速，并检查回复时效。失败原因记录在日志中。

## 模块

| 文件 | 职责 |
| --- | --- |
| `bridge.py` | 反向 WS 会话、入站轮询与事件上报、OneBot 动作分发、回复队列 |
| `onebot_protocol.py` | OneBot 消息段、动作目标、投递计划和应答 |
| `onebot_text.py` | 链接处理、敏感参数脱敏、表格转换和文字切分 |
| `wx_reader.py` | 微信消息读取、入站游标、引用、撤回及拍一拍解析 |
| `wx_sender.py` | 目标会话窗口定位、后台发文字、窗口恢复与发送节流 |
| `wx_desktop.py` | 桌面空闲检测、受门禁约束的图片粘贴和剪贴板恢复 |
| `wx_windows.py` | 窗口校验和 DPI 上下文 |
| `wx_media.py` | 图片解码、表情与视频定位、图片下载与媒体缓存 |
| `wx_voice.py` | 定位语音记录并将 SILK 转为 WAV |
| `wx_document.py` | 定位已下载的附件并提取文本 |
| `wx_history.py` | 群历史回溯和引用文档定位 |
| `wx_files.py` | 本地文件原子写入 |
| `wx_crypto/sqlcipher_snapshot.py`、`reader_snapshot.py` | 数据库及 WAL 快照、读取所需的本地授权状态 |
| `wx_crypto/message_content.py`、`app_metadata.py`、`mention_metadata.py` | 微信消息解码、卡片及附件元数据、提及解析 |
| `id_map.py`、`configure.py` | 微信标识映射和桥接配置初始化 |
| `runtime.py`、`status_exporter.py` | 本地运行目录、实例锁、日志与状态导出 |
| `dashboard.py` | 本地 HTTP 控制台与 API 路由 |
| `dashboard_auth.py` | 控制台令牌、浏览器会话及写请求鉴权 |
| `dashboard_config.py` | 控制台配置读写、校验和保存 |
| `dashboard_data.py` | 控制台账号、联系人、授权及状态数据 |
| `dashboard.html` | 本地控制台页面及交互 |
| `probe_uia.py` | 微信窗口和 UIA 控件诊断 |
| `tests/` | 公开回归测试 |

## 首次配置与启动

在已登录微信的 Windows 会话中使用 Python 3.11 或以上版本。进入桥目录，执行以下命令。将示例中的机器人和主人标识替换为自己的实际值。

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe configure.py --bot-wxid wxid_example_1 --owner-wxid wxid_example_2 --bot-self-id 1001 --owner-id 1002
```

向导使用 `config.example.json` 生成独占创建的 `config.json`。显式填写主人即可离线生成配置。可用 `--contacts-db 文件` 校验本机只读 SQLite 快照中的 `contact.username`。有既有身份映射时，向导会按机器人账号、用户类型和联系人交叉匹配主人。可通过 `--identity-db 文件` 指定映射库。未部署鉴权 vault 时生成随机令牌。将反向 WebSocket 接收端的地址、令牌与配置对齐。

启动实时读信前，应由运行桥的 Windows 用户准备获授权的账户状态，包括 `state/account-keys.dpapi`。离线向导只生成配置。将允许的群写入 `allowed_groups`，随后运行 `.\.venv\Scripts\python.exe bridge.py`。日志在 `data/logs/bridge.log`，状态面板可在配置中启用，默认端口为 23200。

| 配置项 | 默认与用途 |
| --- | --- |
| `dependency_dirs` | 默认按顺序查找数据目录内的 `deps`、`ui-runtime/deps`。可列出本机依赖目录，空列表只使用解释器安装的包。 |
| `state_dir` | 默认使用数据目录下的 `state`，存放账户授权状态、可选的 `identity-map.sqlite3` 和 `vault.dpapi`。首次运行可用环境变量 `WECHAT_BRIDGE_STATE_DIR` 指定。 |
| `media_python` | 指定媒体解释器，也支持 `WECHAT_BRIDGE_MEDIA_PYTHON`。默认使用当前解释器。语音解码需 `pysilk`，PDF 提取需 `pypdf`，XLSX 提取需 `openpyxl`，wxgf 转换需 FFmpeg 可执行文件或该解释器中的 `imageio-ffmpeg`。 |
| `status_js_path` | 状态快照默认写入数据目录下的 `wechat-status.js`。可指定宿主看板的输出文件。 |

窗口诊断可用 `probe_uia.py --title` 指定标题，或在本地配置保存 `probe_title`。相对配置路径以桥目录为基准。`WECHAT_BRIDGE_DATA_DIR` 可覆盖默认的 `data` 目录，媒体密钥文件 `media_keys.dpapi` 仍放在数据目录下。已有部署保留自身的 `config.json` 和游标。每个消息分库首次扫描时跳过已有表的历史消息，之后新建的会话表从首条读取。已保存的游标优先。

## 单测

```powershell
$env:WECHAT_BRIDGE_DATA_DIR = Join-Path $env:TEMP ("wxbridge-tests-" + [guid]::NewGuid())
New-Item -ItemType Directory -Force -Path "$env:WECHAT_BRIDGE_DATA_DIR/tmp" | Out-Null
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = "1"
.\.venv\Scripts\python.exe -B -m pytest -p pytest_asyncio.plugin -p no:cacheprovider --basetemp "$env:WECHAT_BRIDGE_DATA_DIR/pytest"
```
