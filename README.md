# WeChatBridge

面向 Windows 微信 PC 4.2.x 的轻量 OneBot v11 反向 WebSocket 桥接器。桥接进程独立运行在微信已登录的交互式 Windows 会话，读取本地数据库快照并向 AstrBot 上报事件，通过 Windows 窗口接口处理回复，全程零进程内存注入。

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
| `probe_uia.py` | 微信窗口和 UIA 控件诊断 |
| `tests/` | 公开回归测试 |

## 配置与启动

1. 在已登录微信的 Windows 会话中准备 Python 3.11+，并安装依赖。
   ```powershell
   py -3 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install aiohttp comtypes cryptography Pillow uiautomation zstandard pytest pytest-asyncio
   ```
2. 将本人有权使用的状态文件放在 `./data/state`。DPAPI 状态由运行桥接器的同一 Windows 用户在本机准备。读取数据库快照需要 `account-keys.dpapi`。语音转码和 PDF 提取分别需要 `pysilk` 和 `pypdf`。
3. 将 [config.example.json](config.example.json) 复制为本地 `config.json`，填写实际账号和白名单，并与 AstrBot 反向 WS 适配器的地址和鉴权设置保持一致。以下均为占位值，其他参数沿用示例文件。

4. 在微信已登录的 Windows 会话运行 `.\.venv\Scripts\python.exe bridge.py`。日志保存在 `./data/logs`。

可用 `media_python` 或 `WECHAT_BRIDGE_MEDIA_PYTHON` 指定媒体解释器。用 `status_js_path` 指定状态导出路径，省略时关闭状态导出。本地 `config.local.json` 可补充 `bot_nickname` 和 `id_map_start_id`，以主配置为准。ID 起点只影响空映射库。

专属看板默认关闭。在 `config.json` 设置 `"dashboard": {"enabled": true, "port": 23200}` 并重启桥接后，可手动访问 `http://127.0.0.1:23200/`。看板显示连接、解密、会话窗口、发图门禁及最近 20 条脱敏流水。暂停发图持续 15 分钟，恢复默认门禁会立即清除手动暂停，仍遵守锁屏与桌面空闲检查。

## 单测

```powershell
$env:WECHAT_BRIDGE_DATA_DIR = Join-Path $env:TEMP ("wxbridge-tests-" + [guid]::NewGuid())
New-Item -ItemType Directory -Force -Path "$env:WECHAT_BRIDGE_DATA_DIR/tmp" | Out-Null
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = "1"
.\.venv\Scripts\python.exe -B -m pytest -p pytest_asyncio.plugin -p no:cacheprovider --basetemp "$env:WECHAT_BRIDGE_DATA_DIR/pytest"
```

## 使用说明

本项目仅供个人学习与无障碍技术研究，严禁用于批量群发、商业灰产或违反平台协议的用途。
