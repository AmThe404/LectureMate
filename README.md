# LectureMate 智能课程整理系统

这是一个基于 Flask + HTML/CSS/JavaScript 的语音笔记项目，使用 JSON 文件做轻量级数据存储。项目支持 Web 端使用，也提供 Electron 桌面端打包方案。

文档入口：[学习、技术参考、运行测试与历史记录](docs/README.md)。初次了解项目，建议先读[整体架构](docs/project-guide/04_ARCHITECTURE.md)，再读[功能清单](docs/project-guide/01_FEATURES.md)。

## 主要功能

- 用户注册、登录和会话管理
- 本地音频上传与来源文件保存；当前首页提供音频入口
- Look 回放和本地音频统一经 BcutASR 转写，生成 TXT 与 SRT
- 新建、编辑、搜索、删除笔记
- 文件夹管理与未分类普通笔记的自动分类
- 通过可配置的 OpenAI-compatible LLM 生成标题、摘要、标签和润色内容
- 支持 TXT、PDF、DOCX 导出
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
voice-recognition-project/
├── app.py                    # Flask 应用入口
├── run_backend.py            # 桌面版后端启动入口
├── routes/                   # 页面和 API 路由
├── services/                 # 业务逻辑、语音识别、AI、导出等服务
├── utils/                    # 配置、响应、文件处理等工具
├── templates/                # 页面模板
├── static/                   # 前端样式和脚本
├── data/                     # 本地 JSON 数据
├── uploads/                  # 上传音频目录
├── exports/                  # 导出文件目录
├── desktop/                  # Electron 桌面端
├── runtime/                  # 桌面运行时配置和 FFmpeg
└── scripts/                  # 打包脚本
```

## 本地运行

1. 创建并激活虚拟环境：

```powershell
python -m venv venv
.\venv\Scripts\Activate.ps1
```

2. 安装依赖：

```powershell
pip install -r requirements.txt
```

3. 复制配置文件并填写密钥：

```powershell
Copy-Item .env.example .env
```

常用配置包括：

- `LLM_PROVIDER`、`LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY`：headless 模型配置
- `FFMPEG_BINARY`：FFmpeg 可执行文件路径
- `APP_PORT`：服务端口，默认 `8000`（桌面后端 `run_backend.py` 默认 `5123`）

4. 启动 Web 服务：

```powershell
python run_backend.py
```

访问：

```text
http://127.0.0.1:5123
```

当前 JSON 数据存储仅支持单个后端进程。应用会在业务数据目录创建独占锁；如果该目录已被其他 LectureMate 后端占用，启动将失败。不要使用 Gunicorn/uWSGI 多 Worker，也不要同时启动多个共享同一数据目录的后端。开发 Debug Reload 只允许 serving child 持有 Worker 和数据目录锁。

Agent 会将问题、对话历史、相关笔记正文和工具结果发送到当前配置的 LLM 服务；语音输入会将临时音频发送到固定的 HTTPS Bcut 服务。不要配置不受信任的模型地址。自定义 LLM 地址必须使用 HTTPS、不能携带用户名/密码、查询参数或片段，也不能指向本机、内网或云元数据地址；如确需明文 HTTP，必须显式设置 `LLM_ALLOW_INSECURE_HTTP=true` 并自行承担风险。

## 测试

项目使用 Python 标准库 `unittest`。测试会将运行时 JSON、上传和输出文件隔离到临时目录，不访问同济 Look、真实 Bcut 或真实 LLM 服务。

```powershell
python scripts/run_tests.py
```

`tests/test_audio_service.py` 会调用本机 FFmpeg；运行完整测试前需确保 `FFMPEG_BINARY` 或系统 `ffmpeg` 可用。真实 Bcut 转写、Look 登录和 LLM 调用属于手工集成验证，不在自动化测试中执行。

## 网页版 Look 录像保存

网页端使用「LectureMate Look 助手」读取同一个 Edge 配置中的 Look 回放。第一次使用，在地址栏打开 `edge://extensions`，开启「开发人员模式」，点「加载解压缩的扩展」，选择 [desktop/look-extension](desktop/look-extension)，再刷新 LectureMate 和 Look 标签页。

在本机 `/look` 页搜索课程，点「在 Look 官网搜索」进入官方课次并开始播放；LectureMate 和 Look 回放页会显示 MP4 识别结果。扩展的本机页面注入覆盖任意端口，默认 `127.0.0.1:5123` 也可用。有录像保存许可时，点「保存已获许可的 MP4…」，在扩展页选位置并保存。完成后可用「打开本地文件」回看。 [验收步骤](docs/project-guide/03_TEST_CASES.md#look-11-网页版识别和保存-look-mp4)

## 桌面端运行与打包

桌面端代码位于 `desktop/`。后端打包脚本位于 `scripts/build_backend.ps1`，Electron 打包配置在 `desktop/package.json`。

在桌面端的「同济 Look」中搜索课程名，点「在 Look 官网搜索」打开独立 Look 窗口并登录官网；主窗口打开的其他 Look 页面也进入这个窗口。开始播放有权观看的回放后，窗口标题显示 MP4 识别结果，同一视频的分段响应会归并。有录像保存许可时，使用窗口菜单「Look → 保存已获许可的 MP4…」；Chromium 下载中断时会在同一会话重试完整下载。 [桌面验收步骤](docs/project-guide/03_TEST_CASES.md#look-10-桌面端识别和保存-look-mp4)

大致流程：

```powershell
.\scripts\build_backend.ps1
cd desktop
npm ci
npm run build
```

构建前需已安装后端 [requirements.txt](requirements.txt) 中的依赖和 PyInstaller，并准备 `runtime/ffmpeg/ffmpeg.exe`。配置与资源路径以 [desktop/package.json](desktop/package.json)、[后端打包脚本](scripts/build_backend.ps1) 为准；不要将真实密钥写入打包配置。

构建产物：

- `build/backend/`：PyInstaller 后端，安装时复制到 `resources\backend`。
- `dist/智能语音笔记系统 Setup 1.0.0.exe`：NSIS 安装包，可选择安装目录。
- `dist/win-unpacked/`：免安装目录，用于对照排查资源缺失。

安装、启动与退出：

1. 运行安装包按向导安装，从开始菜单或桌面快捷方式启动。
2. 桌面端只允许一个实例；重复启动会唤醒已有窗口，不会启动第二个后端。
3. 关闭主窗口即退出应用，同时结束后端及其子进程（例如 FFmpeg）。

配置、数据与日志位置：

| 内容 | 路径 |
| --- | --- |
| 用户配置（模型地址与 Key 等） | `%APPDATA%\VoiceNoteApp\config.json` |
| 笔记、任务、账号与 Look 缓存 | `%APPDATA%\VoiceNoteApp\data\` |
| 上传、生成与导出产物 | `%APPDATA%\VoiceNoteApp\uploads`、`outputs`、`exports` |
| 课堂处理诊断 | `%APPDATA%\VoiceNoteApp\logs\lecture-processing.log` |
| 桌面端与后端启动日志 | Electron userData 的 `logs\backend.log`（默认 `%APPDATA%\智能语音笔记系统\logs`） |

源码模式仍以仓库目录为数据根，避免与安装版数据混用。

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

- `.env` 中包含真实密钥，不要提交到仓库。
- `uploads/`、`exports/`、`logs/`、`build/`、`dist/` 等目录多为运行或打包产物。
- 桌面端打包时需要确认 `runtime/ffmpeg/ffmpeg.exe` 可用。
- 本项目使用 JSON 文件保存数据，适合课程项目、演示和小规模使用。
- 助手会话在进程内存中，重启后不保留；模型历史按容量裁剪，没有固定十轮上限。任务入队不等于笔记生成完成。
- 当前 Provider 会拒绝超限或明确未完成的工具模式回答；不提供流式输出或自动长文分段。具体限制以[技术机制](docs/project-guide/05_TECHNICAL_DETAILS.md)为准。

## 历史快照：V1 冻结记录

以下保留冻结版本的能力、限制和验收数字，不作为当前实现或当前测试结果。当前合同以[文档导航](docs/README.md)列出的主文档为准；历史通过数不代表后续提交已经全量验收。

- 冻结基线：`43943209d5a2169e45277795f42501debef0fa8d`；版本标签为 `v1.0.0`。
- 核心能力：用户与会话管理、Look 课程/课次及回放同步、音频转写和课程笔记、笔记与文件夹管理、课堂分析/通知和 ZIP 导出。
- Agent 只读查询当前用户可访问的课程、课次、笔记、分析和任务；支持的写操作为移动笔记、重试失败任务、重新生成 Look 笔记、逻辑删除 Look 笔记。写操作先展示提案，须由用户明确确认。
- 查询支持课次真实时间筛选、排序、数量及分页，笔记可按相关性或更新时间排序。回答遵循用户指定的范围与格式；表格正常保留，普通查询不再强制套用列表模板。参数、容量与导航安全约束见 [学习助手的搜索、阅读与打开](docs/project-guide/05_TECHNICAL_DETAILS.md#22-搜索阅读与打开为什么分开)。
- 验收证据：Python `unittest` 553 项通过、4 项跳过；JavaScript 104 项通过；GitHub Actions `Tests / unittest` 通过。Chromium 隔离浏览器测试覆盖桌面和 390px 视口、Agent 提案恢复及课程/笔记页面交互；自动化使用合成数据和受控服务，不调用真实 LLM、Look 或 ASR。
- 运行限制：JSON 存储只支持单个后端进程；Agent 对话在进程内存中，服务重启后不保留。任务已接受或入队不代表处理完成，应以任务和笔记结果为准。超长 Agent 回答会截断，不提供自动分段或流式输出。
- 运维注意：运行时 `data/`、上传和生成文件不纳入当前 Git 树，须由运行环境负责备份。旧提交历史仍包含已接受保留的历史数据；仓库访问权限仍需按既定策略管理。真实外部服务、实体麦克风及不同设备组合不属于自动化验收范围。
- 回归命令：`python scripts/run_tests.py` 和 `node --test tests/*.test.js`。真实 Look、Bcut 与 LLM 集成应在获授权的隔离环境中单独验收。
