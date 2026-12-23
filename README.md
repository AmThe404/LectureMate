# LectureMate 智能课程整理系统

LectureMate 面向大学课堂，把同济 Look 回放和本地录音整理成可搜索、编辑和导出的笔记。可以从多节课的笔记生成复习提纲，或用学习助手按课程材料提问和追问。项目提供本地 Web 端和 Windows Electron 桌面构建。

[项目概览](docs/PROJECT_OVERVIEW.md) · [功能清单](docs/project-guide/01_FEATURES.md) · [文档导航](docs/README.md)

## V2 候选状态

本仓库从经过数据审查的 V2 源码快照开始。后续修复从主分支开新分支，验证后提交。账号、笔记和运行配置由各自的环境初始化。

当前可按下面的步骤运行源码或构建 Windows 安装包。默认 Windows 环境的安装与启动、真实 Look、实体麦克风和界面重试仍待验收。[发布条件](docs/plans/release-roadmap.md)

## 主要功能

- 用户注册、登录和会话管理
- 本地音频上传与来源文件保存；当前首页提供音频入口
- Look 回放和本地音频统一经 BcutASR 转写，生成 TXT 与 SRT
- 新建、编辑、搜索、删除笔记
- 文件夹管理与未分类普通笔记的自动分类
- 通过可配置的 OpenAI-compatible LLM 生成标题、摘要、标签和润色内容
- 普通笔记可导出 TXT、PDF 和 DOCX
- Look 课程可汇总多节课的笔记生成复习提纲，按来源回到原笔记，并导出 Markdown
- Look 课程与课次浏览、后台处理、课程笔记、课堂概览、证据通知及 ZIP 导出
- 学习助手支持查询、讲解、改写预览与受控操作；课程处理须确认，分类和明确保存当前音频有直接执行规则，见[工具与确认合同](docs/project-guide/05_TECHNICAL_DETAILS.md#2-voice-agent-工具循环和执行边界)

## 技术栈

- 后端：Flask
- 前端：HTML、CSS、JavaScript
- 桌面端：Electron
- 数据存储：JSON 文件
- 音频处理：FFmpeg
- AI 服务：DeepSeek 默认，兼容 Qwen、OpenAI 与自定义 OpenAI-compatible 服务

## 项目结构

```text
LectureMate/
├── app.py                    # Flask 应用入口
├── run_backend.py            # 桌面版后端启动入口
├── routes/                   # 页面和 API 路由
├── services/                 # 业务逻辑、语音识别、AI、导出等服务
├── utils/                    # 配置、响应、文件处理等工具
├── templates/                # 页面模板
├── static/                   # 前端样式和脚本
├── desktop/                  # Electron 桌面端和 Look 扩展
├── runtime/                  # 桌面运行配置模板
├── scripts/                  # 测试和打包脚本
├── tests/                    # Python、JavaScript 和浏览器测试
└── docs/                     # 使用、架构和测试文档
```

## 本地运行

在仓库根目录打开 PowerShell。下面以 Windows 为例，CI 使用 Python 3.13。

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt

if (-not (Test-Path .env)) {
    Copy-Item .env.example .env
}

.\venv\Scripts\python.exe run_backend.py
```

打开 [http://127.0.0.1:5123](http://127.0.0.1:5123) 后注册本地账号。需要转写或处理音频时，将 FFmpeg 加入系统 PATH，或在 `.env` 中设置 `FFMPEG_BINARY`。需要使用学习助手时，在应用的「模型设置」中填写供应商、模型和 API Key，并测试连接。无界面场景可用 `.env` 中的 `LLM_PROVIDER`、`LLM_BASE_URL`、`LLM_MODEL` 和 `LLM_API_KEY`。[模型配置说明](docs/project-guide/01_FEATURES.md#配置自定义模型-api)

源码版首次绑定同济账号前，在同一个虚拟环境里安装无头 Chromium。升级 Playwright 后，如果它要求新版浏览器，再运行一次。

```powershell
.\venv\Scripts\python.exe -m playwright install chromium --only-shell
```

`run_backend.py` 默认监听回环地址的 5123 端口，可通过 `APP_PORT` 修改。每份 JSON 数据目录只能由一个后端进程使用。开发和测试使用独立数据目录，具体设置见[测试隔离流程](docs/project-guide/02_TEST_WORKFLOW.md)。

使用学习助手时，问题、有关对话、相关笔记和工具结果会发送到当前配置的模型服务。语音输入会把临时音频发送到 Bcut 转写服务。[模型连接与地址校验](docs/project-guide/05_TECHNICAL_DETAILS.md#62-模型连接与协议)

## 测试

在仓库根目录依次运行 Python 和 JavaScript 测试。JavaScript 测试使用 Node.js，CI 使用 Node.js 24。

```powershell
.\venv\Scripts\python.exe scripts/run_tests.py
$jsTests = (Get-ChildItem tests -Filter '*.test.js').FullName
node --test $jsTests
```

自动化将业务数据放在临时目录，对 Look、Bcut 和模型接口使用受控边界。完整套件需要 FFmpeg 和 Chromium。带真实账号、外部服务、安装包和设备的场景另行验收。[测试流程](docs/project-guide/02_TEST_WORKFLOW.md)

## 网页版 Look 录像保存

网页端使用「LectureMate Look 助手」读取同一个 Edge 配置中的 Look 回放。第一次使用，在地址栏打开 `edge://extensions`，开启「开发人员模式」，点「加载解压缩的扩展」，选择 [desktop/look-extension](desktop/look-extension)，再刷新 LectureMate 和 Look 标签页。

在本机 `/look` 页搜索课程，点「在 Look 官网搜索」进入官方课次并开始播放；LectureMate 和 Look 回放页会显示 MP4 识别结果。扩展的本机页面注入覆盖任意端口，默认 `127.0.0.1:5123` 也可用。有录像保存许可时，点「保存已获许可的 MP4…」，在扩展页选位置并保存。完成后可用「打开本地文件」回看。 [验收步骤](docs/project-guide/03_TEST_CASES.md#look-11-网页版识别和保存-look-mp4)

## 桌面端运行与打包

桌面端代码位于 `desktop/`。后端打包脚本位于 `scripts/build_backend.ps1`，Electron 打包配置在 `desktop/package.json`。

在桌面端的「同济 Look」中搜索课程名，点「在 Look 官网搜索」打开独立 Look 窗口并登录官网；主窗口打开的其他 Look 页面也进入这个窗口。开始播放有权观看的回放后，窗口标题显示 MP4 识别结果，同一视频的分段响应会归并。有录像保存许可时，使用窗口菜单「Look → 保存已获许可的 MP4…」；Chromium 下载中断时会在同一会话重试完整下载。 [桌面验收步骤](docs/project-guide/03_TEST_CASES.md#look-10-桌面端识别和保存-look-mp4)

安装后端依赖和 PyInstaller，准备 `runtime/ffmpeg/ffmpeg.exe` 后，在仓库根目录运行：

```powershell
.\scripts\build_backend.ps1
cd desktop
npm ci
npm run build
```

后端构建使用 Python 环境中 Playwright 对应的无头 Chromium，优先复用构建用户已有的缓存。桌面安装包随附该运行时，用户安装后可直接开始同济认证。Electron 构建使用 [desktop/package.json](desktop/package.json) 中的版本和资源配置。将真实密钥放在应用的模型设置或本地环境变量中。

构建产物：

- `build/backend/`：PyInstaller 后端及同济认证浏览器，安装时复制到 `resources\backend`。
- `dist/LectureMate-Setup-<版本>-Chromium.exe`：Windows NSIS 安装包，可选择安装目录。Windows 已安装应用和快捷方式显示为 `LectureMate`。
- `dist/win-unpacked/`：免安装目录，用于对照排查资源缺失。

安装、启动与退出：

1. 运行安装包按向导安装，从开始菜单或桌面快捷方式启动。
2. 桌面端只允许一个实例；重复启动会唤醒已有窗口，不会启动第二个后端。
3. 关闭主窗口即退出应用，同时结束后端及其子进程（例如 FFmpeg）。

配置、数据与日志位置：

| 内容 | 路径 |
| --- | --- |
| 本机配置覆盖 | `%APPDATA%\VoiceNoteApp\config.json` |
| 笔记、任务、账号与 Look 缓存 | `%APPDATA%\VoiceNoteApp\data\` |
| 上传、生成与导出产物 | `%APPDATA%\VoiceNoteApp\uploads`、`outputs`、`exports` |
| 课堂处理诊断 | `%APPDATA%\VoiceNoteApp\logs\lecture-processing.log` |
| 桌面端与后端启动日志 | Electron userData 的 `logs\backend.log`（默认 `%APPDATA%\voice-note-app\logs`） |

在「模型设置」中保存的 API Key 和同济账户密码使用系统凭据库。源码模式默认以仓库目录为数据根，安装版使用上表中的用户目录。

常见故障：

- 覆盖安装旧测试包失败（安装程序退出码 2 或安装程序无响应）：先用「设置 → 应用」正常卸载旧版，再运行新安装包。不要手动删除安装目录后继续安装，注册表残留会让安装程序停在旧卸载步骤；用户数据在 `%APPDATA%\VoiceNoteApp`，正常卸载不删除该目录，升级前仍建议备份。
- 启动提示“端口 5123 已被占用”：应用会先探测端口，不会连接已有后端，也不会打开窗口。关闭占用端口的程序（例如另一个 LectureMate 后端）后重试。
- 启动提示“后端服务启动超时”或“后端服务已退出”：按提示打开 `backend.log` 查看 traceback，启动失败原因也会追加到该文件。常见原因是数据目录不可写或 `resources\backend\backend.exe` 缺失。
- 运行中提示“后端服务已退出”：后端异常退出后应用会说明退出码并退出，按提示重启应用；详细原因在 `backend.log`。
- 课堂处理失败：任务中心显示错误消息与可执行提示，错误码与堆栈在 `logs\lecture-processing.log`，按任务编号检索；同济登录失效会提示重新登录，未绑定账号会提示先绑定。
- 在无交互桌面或受限令牌的终端里直接运行 Electron 可能因 Chromium 沙箱初始化失败而无窗口退出，请从资源管理器或开始菜单启动；不要为绕过限制给正式快捷方式添加 `--no-sandbox`。

桌面包与实体设备需单独验收，见[测试流程](docs/project-guide/02_TEST_WORKFLOW.md#64-安装包验收)。


## 主要接口

| 功能 | 路径 |
| --- | --- |
| 健康检查 | `GET /api/health` |
| 注册/登录/退出 | `/api/auth/*` |
| 本地音频上传 | `POST /api/audio/upload` |
| 旧 ASR 状态 | `GET /api/speech/providers`（阶段 0 返回已停用） |
| 笔记增删改查 | `/api/notes`、`/api/notes/<id>` |
| 笔记搜索 | `GET /api/notes/search?q=关键词` |
| 文件夹管理 | `/api/folders` |

## 注意事项

- 重点标记功能已完整下线。旧版「一句话处理当前笔记」悬浮弹窗及其 `/api/commands/*` 接口已移除，保存、搜索、概括、分类、改写由学习助手和笔记页面承接。Agent 与编辑器不再提供黄色高亮。旧标注字段已从笔记模型、API 和写入流程移除，历史记录中的残留字段在读取时忽略，正常业务更新按当前模型落盘且不批量清理未更新记录，详情、列表和导出不展示旧标注。验收步骤见 [NOTE-12](docs/project-guide/03_TEST_CASES.md#note-12-重点标记下线)。

- `.env`、`data/`、上传、导出、日志和构建产物属于本地运行环境。源码仓库保留 `.env.example` 供初始化配置。
- 本项目使用 JSON 文件保存数据，适合课程项目、演示和小规模使用。
- 助手会话在进程内存中，重启后不保留；模型历史按容量裁剪，没有固定十轮上限。任务入队不等于笔记生成完成。
- 当前 Provider 会拒绝超限或明确未完成的工具模式回答；不提供流式输出或自动长文分段。具体限制以[技术机制](docs/project-guide/05_TECHNICAL_DETAILS.md)为准。
