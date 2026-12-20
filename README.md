# WeChatBridge

面向 Windows 桌面微信（4.2.1.53）的轻量 OneBot v11 反向 WebSocket 桥接器。原生适配 AstrBot，全程零进程内存注入，自带开箱即用的本地 Web 控制台。

[![CI](https://github.com/slimelu/astrbot-wechat-pc-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/slimelu/astrbot-wechat-pc-bridge/actions/workflows/ci.yml) [![Release](https://img.shields.io/github/v/release/slimelu/astrbot-wechat-pc-bridge)](https://github.com/slimelu/astrbot-wechat-pc-bridge/releases) ![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB) ![WeChat PC](https://img.shields.io/badge/WeChat_PC-4.2.1.53-07C160) ![OneBot](https://img.shields.io/badge/OneBot-v11-0EA5E9) [![License: MIT](https://img.shields.io/badge/License-MIT-22C55E.svg)](LICENSE)

> [!IMPORTANT]
> - **零内存注入**：桥接进程在桌面微信所在的交互式 Windows 会话中独立运行，通过 Windows UI Automation 与窗口消息完成收发，不挂钩 `Weixin.exe`、不注入 DLL、不读写无关进程内存。
> - **自备数据库授权**：本仓库仅提供协议桥接、只读快照解析与窗口自动化能力，**不包含任何提取微信数据库密钥的逆向工具**。启用实时读信前，需在当前 Windows 账户下自行备好获授权的密钥状态（如 `state/account-keys.dpapi`）；未配置密钥时仍可正常使用离线向导、本地控制台与窗口诊断。
> - **合规与研究边界**：本项目仅供个人学习与桌面无障碍技术研究，严禁用于批量群发、商业营销或任何违反平台服务协议的场景。

---

## 功能亮点

### 1. 全类型入站消息解析
- **基础与互动事件**：完整上报私聊/群聊文本、群内 `@` 提及、引用回复、拍一拍、消息撤回与表情包；入站游标自动落盘，重启后无缝续读（首次扫描自动跳过既有会话表的陈旧历史，运行中新建会话表从首条消息起读）。
- **高清图片与音视频**：支持微信 V2 `.dat` 图片解码，优先通过本机 FFmpeg 将 `wxgf` 高清原图转为 PNG（转换失败自动回退已落盘缩略图）；支持从 `media_0.db` 等媒体分库提取 `SILK` 语音并转为 `WAV`，视频优先复用本地已下载文件。
- **卡片、文档与群爬楼**：支持解包网页分享与视频号卡片；自动提取已下载附件（`49/6`）正文，覆盖纯文本、DOCX、XLSX 及含文本层的 PDF；支持 `wx_get_group_history` 动作按授权群回溯近期上下文。

### 2. 前台零打扰出站投递
- **文字投递**：实测 Windows 微信 4.2.1.53。单行文字通过独立聊天小窗后台发送。多行文字在桌面空闲、输入框可验证且剪贴板可完整恢复时粘贴保留换行。桌面忙、剪贴板占用或 UIA 业务树为空时降级为 PostMessage，行间用两个空格连接。开始粘贴后遇中断或提交结果不明不会重发。
- **排版与链接保护**：保留可点击的 `HTTP(S)` 链接，自动展开 `[标题](网址)`、保护链接内的 `@` 字符并脱敏敏感查询参数；长文本智能分段不截断网址，自动将 GFM 表格转为微信易读的纯文本排版。
- **桌面空闲发图门禁**：发图与恢复独立小窗均受空闲门禁保护，综合检测 `SHQueryUserNotificationState`、键鼠与手柄输入、系统音频及全屏前台应用——全屏游戏或正在操作电脑时绝不抢焦点、不污染剪贴板；主动要图（`dsh_requested_image`）遇锁屏或忙碌时会自动改发文字提示。所有出站动作共用单把异步锁串行排队并按会话限速。

### 3. 本地可视化控制台（`127.0.0.1:23200`）
内置零外链的桌面级单页控制台（支持浅色/深色主题切换），一屏完成环境自检、微信号扫描绑定、联系人搜索、群白名单与独立小窗在线核验，以及收发延迟流水和脱敏日志查看。

![运行总览（浅色）](docs/screenshots/overview-light.png)

![白名单与独立窗（深色）](docs/screenshots/whitelist-dark.png)

---

## 快速上手

需在已登录桌面微信的 Windows 会话下使用 **Python 3.11+**。

### 1. 安装依赖

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 2. 初始化配置（二选一）

**方式 A：通过本地 Web 控制台向导（推荐）**

首次没有 `config.json` 时直接启动桥接器即可进入引导模式：

```powershell
& (Resolve-Path .\.venv\Scripts\python.exe).Path (Resolve-Path .\bridge.py).Path
```

在浏览器打开 `http://127.0.0.1:23200/`，用当前 Windows 用户打开 `data/dashboard_token` 复制本机管理令牌登录：
1. 在 **账号与配置管理** 点击「扫描本机」，选择已登录的微信账号完成绑定，设置反向 WebSocket 地址和令牌。
2. 保存并重启微信桥，在 **会话与窗口映射** 搜索并放行联系人或群聊，双击微信会话弹出独立小窗。初次指定主人可使用下方离线向导。
3. 在 **总览与健康诊断** 运行只读体检。若流水提示 `wx_media_unconfirmed`，请先人工核对是否送达，避免重复发送。

**方式 B：命令行离线生成**

将下方示例中的微信号与 OneBot 编号替换为实际值，基于 `config.example.json` 生成配置：

```powershell
.\.venv\Scripts\python.exe configure.py --bot-wxid wxid_example_1 --owner-wxid wxid_example_2 --bot-self-id 1001 --owner-id 1002
```

> 可选参数：`--contacts-db <文件>` 用于核验只读快照中的联系人，`--identity-db <文件>` 用于关联既有身份映射库；未部署鉴权 vault 时向导会自动生成随机令牌，请与 AstrBot 接收端配置保持一致。

### 3. 准备密钥状态并启动

确保当前 Windows 账户下的授权状态（如 `state/account-keys.dpapi`）就绪后启动服务：

```powershell
& (Resolve-Path .\.venv\Scripts\python.exe).Path (Resolve-Path .\bridge.py).Path
```

在仓库根目录用上述命令启动，确保命令行包含脚本绝对路径。停止时运行 `& (Resolve-Path .\Stop-WeChatBridge.cmd).Path`。只匹配当前会话和本目录脚本的绝对路径，找不到目标会提示并退出。先通知正常退出，等待 8 秒后仅停止仍在运行的目标进程。

媒体提交后无法确认时返回非零状态和 `wx_media_unconfirmed`。请人工核对，不要重放整条消息。`data.segments` 按实际发送计划从 0 编号，分别列出已发、未确认和未发的位置。

运行日志默认保存在 `data/logs/bridge.log`，控制台默认监听 `http://127.0.0.1:23200/`。已部署的实例升级时会自动保留原有的 `config.json` 与消息游标。

---

## 控制台与配置进阶说明

### 控制台使用与安全机制
- **双令牌隔离与本机鉴权**：控制台登录令牌（`data/dashboard_token`，ACL 仅授权当前 Windows 用户）与 OneBot `Access Token` 完全独立，切勿将令牌写入命令行历史或公开日志。浏览器登录会话有效期 8 小时，重启进程后自动失效。除本机探活接口 `GET /api/health` 外，其余接口均校验令牌或 `HttpOnly; SameSite=Strict` Cookie，写请求额外强制核验精确 `Origin`、`X-WeChatBridge-Action: 1` 请求头与 JSON 正文。
- **热更新与重启边界**：保存设置前会自动备份单文件 `config.json.bak` 并原子替换。增减授权群、静态私聊白名单、发图空闲阈值、最小间隔及普通回复避让开关均**即时热生效**（留空 Access Token 会自动保留原密钥）；切换绑定微信号、调整固定身份映射、为新群指定自定义编号或修改 WebSocket 连接参数则需**重启进程**后生效。
- **授权与账号隔离**：切换绑定微信号会清空原账号授权，身份映射与消息游标均按账号隔离。私聊权限优先级为：**主人 > 动态屏蔽 > 静态私聊白名单 / 动态审批**；移除群白名单后仍保留 SQLite 内的历史群号映射，方便后续重新开启。顶栏支持一键暂停发图和语音 15 分钟。配置写入须携带读取时的 `revision`，冲突返回 409。只有显式使用 `?demo=1` 才会进入只读演示。

### 可选环境与路径配置

相对路径均以桥接器根目录为基准；也可通过环境变量 `WECHAT_BRIDGE_DATA_DIR` 覆盖默认的 `data` 目录（媒体密钥 `media_keys.dpapi` 始终存放在数据目录下）：

| 配置项 / 环境变量 | 默认值与用途说明 |
| --- | --- |
| `xwechat_files_dir` | 自定义微信数据根目录，供账号扫描与多目录部署使用。 |
| `dependency_dirs` | 默认按序查找数据目录下的 `deps`、`ui-runtime/deps`；设为空列表 `[]` 则仅使用当前 Python 环境的包。 |
| `state_dir` / `WECHAT_BRIDGE_STATE_DIR` | 默认 `data/state`，存放账户授权状态及可选的 `identity-map.sqlite3`、`vault.dpapi`。 |
| `media_python` / `WECHAT_BRIDGE_MEDIA_PYTHON` | 指定媒体处理解释器（默认当前解释器）。语音转码需 `pysilk`，PDF 需 `pypdf`，XLSX 需 `openpyxl`，`wxgf` 转换需本机 FFmpeg 或 `imageio-ffmpeg`。 |
| `status_js_path` | 状态快照输出路径，默认 `data/wechat-status.js`。 |
| `probe_title` | 配合 `probe_uia.py --title` 指定目标聊天窗口标题，用于独立窗口与 UIA 控件诊断。 |

---

## 代码结构速览

| 模块 | 职责说明 |
| --- | --- |
| `bridge.py` | 主进程入口：反向 WebSocket 会话维护、入站轮询上报、OneBot 动作分发与串行出站队列 |
| `onebot_protocol.py` / `onebot_text.py` | OneBot v11 消息段组装、目标解析，以及链接保护、参数脱敏、表格转换与长文分段 |
| `wx_reader.py` / `wx_history.py` | 消息分库轮询、游标持久化、引用/撤回/拍一拍解析及授权群历史消息回溯 |
| `wx_sender.py` / `wx_desktop.py` / `wx_windows.py` | 聊天窗口定位、`PostMessageW` 无焦点发字、桌面空闲门禁、安全图片粘贴与剪贴板恢复、DPI 校验 |
| `wx_media.py` / `wx_voice.py` / `wx_document.py` | V2 `.dat` 与 `wxgf` 图片解码、`SILK` 语音转 `WAV`、视频定位及本地文档正文提取 |
| `wx_crypto/` | SQLite / WAL 只读快照消费、本地授权状态读取，以及消息正文、卡片与群 `@` 元数据解析 |
| `dashboard.py` / `dashboard_*.py` / `dashboard.html` | `:23200` 本地 Web 控制台路由、Cookie/Origin 鉴权、配置热更新及零外链前端单页 |
| `id_map.py` / `configure.py` / `wx_files.py` | 微信 ID 与 OneBot 数字编号映射、命令行初始化向导及本地文件原子写入 |
| `runtime.py` / `status_exporter.py` / `probe_uia.py` | 数据目录初始化、单实例锁、运行状态快照导出与微信 UIA 控件诊断工具 |
| `tests/` | 公开净室回归测试集 |

---

## 运行单测

```powershell
$env:WECHAT_BRIDGE_DATA_DIR = Join-Path $env:TEMP ("wxbridge-tests-" + [guid]::NewGuid())
New-Item -ItemType Directory -Force -Path "$env:WECHAT_BRIDGE_DATA_DIR/tmp" | Out-Null
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = "1"
.\.venv\Scripts\python.exe -B -m pytest -p pytest_asyncio.plugin -p no:cacheprovider --basetemp "$env:WECHAT_BRIDGE_DATA_DIR/pytest"
```
