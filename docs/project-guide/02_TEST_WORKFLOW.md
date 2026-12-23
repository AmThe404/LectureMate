# LectureMate 标准测试流程

> 本文回答三个问题：**怎么测、测完能说什么、什么不能算通过**。测什么（前置条件、预期、失败场景）由[用例目录 03](03_TEST_CASES.md)维护，两者不重复。
>
> 结构整理：2026-11-23，源码基线 `c58d7c0`。当轮仅静态核对命令、模块与路径存在性，**未执行测试套件**；本文保留的唯一一次实际执行记录见[第 8 节](#8-附2026-10-25-文档建设轮的执行记录历史快照)。以下命令均在仓库根目录用 PowerShell 执行。

---

## 0. 快速上手

### 0.1 三条铁律

1. **"通过"是分层的**：Mock 通过只能写"受控自动化通过"，不能写成"真实 LLM/ASR 通过"。
2. **弱证据不算完成**：HTTP 200、任务入队、按钮存在、测试文件存在，任何一项单独都不构成功能完成证据。
3. **Skip 不是通过**：跳过必须写明原因；不得删断言、跳测试或放宽生产限制来"变绿"。

### 0.2 我该看哪一节

| 你改了什么 | 先读 | 至少要跑 |
| --- | --- | --- |
| 后端业务逻辑（存储、笔记、任务、Agent、配置、凭据） | §2 → §3 | §3 对应组 + `git diff --check` |
| 前端 JS（`static/js/`） | §2 → §3 | 对应 Python 组 + 全部 `*.test.js` |
| 页面、模板、样式、公式渲染 | §2 → §5 | §5 对应浏览器用例 |
| 准备合并或冻结版本 | §4 | 完整 Python + JS + 人工核对用例 |
| 要接真实模型、Look、ASR、麦克风 | §6（**需单独授权**） | 隔离实例 + 对应人工验收 |

### 0.3 最小操作序列

1. `git status --short` 和 `git rev-parse HEAD`，记录现场，不碰无关改动。
2. 确认没有指向正式目录的配置覆盖（§2.3）。
3. 按改动挑组跑（§3）。
4. 涉及前端再跑 JS 或浏览器用例（§3、§5）。
5. 按 §7 模板写结论；有失败先归类再动手改。

### 0.4 五个常见错误

- 直接 `python tests/test_xxx.py`：绕过了 `tests/__init__.py` 的临时目录初始化，可能写到真实数据。
- 以为 `TESTING=True` 就隔离了：`app.py` 一被导入就建密钥、加进程锁、起 Worker。
- 用"清空 `data/`"来重置测试：本流程明确禁止。
- 把 Mock 结果写成"真实服务通过"。
- 把多个重叠测试组的数量相加，当作独立覆盖率。

---

## 1. 测试层次与"通过"的含义

| 层次 | 实际验证 | 不能证明 |
| --- | --- | --- |
| Python unittest / Mock | 真实服务代码、Flask test client、临时 JSON，替换 LLM/ASR/Look/凭据边界 | 模型理解和生成质量、外部登录或真实转写 |
| Node `node:test` | 生产 JavaScript 在 VM、模拟 DOM/fetch/timer 下的状态及交互 | 浏览器布局、实体麦克风、真实网络 |
| Python Playwright | Chromium 中生产页面、交互及布局；多数 API/模型受控 | 所有外部服务真实可用、真实设备表现 |
| 真实服务人工验收 | 指定账号、模型、音频及浏览器的实际链路 | 所有措辞、设备、课程和长期负载均稳定 |

一个用例可以分层覆盖，但**必须分层记录**，不能把某一层的结论挪到另一层。

---

## 2. 跑之前：环境与数据保护

### 2.1 记录现场

```powershell
python --version
node --version
Get-Command ffmpeg
git status --short
git rev-parse HEAD
```

以上探测不导入应用。使用现有虚拟环境即可（本文核对时为 Python 3.13.5、Node 24.16.0）；有 `venv` 时把下文 `python` 换成 `.\venv\Scripts\python.exe`，不要重建环境。CI 的版本配置见[工作流](../../.github/workflows/tests.yml)。

依赖见 [requirements.txt](../../requirements.txt)（Flask、Playwright、OpenAI SDK、PDF/DOCX、keyring 等）。文档或 Mock 验收**不需要**安装 Torch/FunASR，也不要重新下载 ASR 模型；确实缺依赖时先记录环境缺口，再按任务需要补最小范围。

完整套件需要 FFmpeg（系统 PATH 或 `FFMPEG_BINARY`）。Chromium 只在确实做浏览器验收且获准时安装一次 `python -m playwright install chromium`，不要每轮重装。

### 2.2 为什么必须"先隔离，后导入 app"

`app.py` 在**模块导入时**就创建应用：生成密钥、获取数据目录进程锁、按条件启动任务 Worker。因此：

- 只设置 Flask `TESTING=True` 不提供任何数据隔离。
- `scripts/run_tests.py` 会建立临时用户目录；`tests/__init__.py` 也会先建临时目录。
- 定向 unittest **必须带 `tests.` 包名前缀**（如 `python -m unittest tests.test_storage_service`），否则绕过初始化。不要直接执行某个测试文件，也不要裸跑 `unittest discover -s tests`。自定义 runner 应先导入 `tests`，再导入业务模块。若 `utils.config` 已加载，或解析后的运行时路径落在临时目录之外，测试包会在加载用例前终止。写盘用例应为被测服务显式绑定临时文件。

### 2.3 配置覆盖陷阱

`utils/config.py` 的加载顺序是 **bundle → package（`APP_ROOT/config.json`）→ user（`USER_DATA_DIR/config.json`）**，后者覆盖前者，且合并后的值会写入环境变量；同时它还会读取仓库 `.env`。

后果：`DATA_FILE` 等键若被写成**绝对路径**，会直接绕过数据根，指向正式目录。测试包初始化会校验笔记、账号、任务、缓存、上传和产物等运行时路径。启动测试服务或手工脚本时也要核对实际路径，`VOICE_NOTE_USER_DATA_DIR` 仅改变默认数据根。

### 2.4 资源与进程纪律

- 正式数据、账号、笔记禁止用来构造破坏性测试。项目历史数据虽可舍弃，本流程仍默认保护现有文件：**不得**清空 `data/`、`uploads/`、`outputs/` 或凭据库来"重置测试"。
- 同一时刻只跑一个 Python 测试进程；结束后关掉自己创建的测试服务、Worker、Chromium。
- 不要停止用户已经在跑的服务。真实 ASR/FFmpeg 长任务不与其他高资源工作并跑。
- 后端主入口是 unittest，**不要把 pytest 收集结果与标准流程混用**。桌面 `package.json` 只有 `start`/`build`，没有 `npm test` 或 lint 命令。

---

## 3. 日常增量回归

按改动挑组，涉及前端再跑 JS，最后检查差异。组之间有重叠，**不要把数量相加当作独立覆盖**。

```powershell
# 持久化、版本冲突、删除
python -m unittest tests.test_storage_service tests.test_note_consistency tests.test_manual_note_deletion -v

# 学习助手：会话、意图安全、资源隔离及请求恢复
python -m unittest tests.test_agent_conversations tests.test_agent_feature_integration tests.test_agent_safety_contract tests.test_agent_request_recovery -v

# 课程任务：状态、故障恢复、manifest 发布
python -m unittest tests.test_processing_task_service tests.test_lecture_failure_recovery tests.test_lecture_manifest_service -v

# 跨批复习提纲：出处展开、提取检查点与发布恢复
python -m unittest tests.test_course_review_outline tests.test_processing_task_service -v
node --test tests/look_course_polling.test.js tests/task_center_ui.test.js

# 身份、配置与凭据边界
python -m unittest tests.test_csrf_protection tests.test_llm_settings_service tests.test_llm_provider tests.test_tongji_account_service -v

# JS 全套；显式展开文件名适用于 PowerShell
$jsTests = (Get-ChildItem tests -Filter '*.test.js').FullName
node --test $jsTests

git diff --check
```

按需追加的组：

- 音频清理：`tests.test_audio_routes`、`tests.test_manual_note_deletion`
- 改写范围与历史：`tests.test_note_rewrite_target`、`tests.test_agent_local_rewrite`、`tests.test_agent_history_edits`、`tests.test_agent_rewrite_apply`

以上模块均存在，但未在结构整理轮全部运行。增量"通过"的门槛见 §7。

---

## 4. 重大修改与版本冻结

1. 固定源码 commit、依赖版本、OS、FFmpeg/Chromium 状态，并确认数据隔离。
2. Python 与 JS **串行**完整运行，保存完整输出和退出码：

```powershell
python scripts/run_tests.py
$jsTests = (Get-ChildItem tests -Filter '*.test.js').FullName
node --test $jsTests
```

3. 人工核对[用例目录](03_TEST_CASES.md)中的 FLOW、真实服务、设备及未覆盖项，不以自动化替代全部验收。
4. 失败先归类：业务回归、原有失败、环境/依赖故障分别记录。
5. 存在未解释的失败或关键 Skip 时，版本**不能**标为"完整通过"，只能给出明确的部分范围通过结论。

**资源例外**：全套会顺序调用短音频 FFmpeg，并包含验证进程锁的子 Python 进程、线程并发和 Chromium；它不执行完整课程的真实 ASR/LLM。如果场景严格到"不能同时存在多个 Python"，改跑定向集合并标记"多进程/浏览器未验收"。CI 会自动安装 FFmpeg 和 Chromium，**不等于**本机已经具备。

**`scripts/run_tests.py` 的保护边界**：它只对 `data/notes.json`、`data/folders.json` 做前后哈希比对，**不是**所有文件或凭据的安全检查器。文档建设轮额外比对了全部 22 个现有 `data/**/*.json`；完整验收需按实际配置核对真正的数据根，不要把两文件保护写成全盘保护。

---

## 5. 浏览器与显示验证

无需先启动真实后端：测试自身通过 Flask client 或受控路由提供页面。

```powershell
python -m unittest tests.test_editor_consistency_browser tests.test_agent_reliability_browser tests.test_agent_accessibility_browser -v
python -m unittest tests.test_agent_learning_browser tests.test_agent_rewrite_apply_browser tests.test_note_detail_browser -v
python -m unittest tests.test_markdown_math_browser -v
```

以上命令为源码核对结果；文档建设轮与结构整理轮均未执行业务浏览器用例（见第 8 节）。

重点是这些**人工判读**项，Node VM 通过不能替代：桌面与 390px 视口、键盘焦点与 Escape、长表格与公式、草稿阻止导航、冲突恢复、应用按钮去重、历史卡片无旧应用按钮、console/pageerror。

**渲染资源来源**：`test_markdown_math_browser.py` 读取固定版本的 marked/DOMPurify/KaTeX 的 JS/CSS/字体，默认从 jsDelivr 下载，因此**不是完全离线**。可设置 `LECTUREMATE_RENDER_ASSETS` 指向已有缓存，目录内须包含源码列出的 `marked@15.0.12/...`、`dompurify@3.2.4/...`、`katex@0.16.22/...` 相对路径及 CSS 引用的字体。缺资源会 Skip，**不得**伪造空文件让它通过。其余浏览器用例大多阻断 CDN 或使用受控渲染，不能证明真实数学库加载成功。

---

## 6. 真实环境验证（默认不执行，需单独授权）

### 6.1 启动隔离实例

用新的 PowerShell 窗口和全新临时目录；结束后只清理自己确认过的临时目录。不要复用或清空用户数据目录——关掉窗口，环境变量即丢弃。

```powershell
$guideWorkspace = Join-Path $env:TEMP ('LectureMate-guide-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $guideWorkspace | Out-Null
$env:VOICE_NOTE_USE_APPDATA = 'true'
$env:VOICE_NOTE_USER_DATA_DIR = $guideWorkspace
$env:DATA_FILE = 'data/notes.json'
$env:USERS_FILE = 'data/users.json'
$env:FOLDERS_FILE = 'data/folders.json'
$env:TONGJI_ACCOUNTS_FILE = 'data/tongji_accounts.json'
$env:LLM_SETTINGS_FILE = 'data/llm_settings.json'
$env:PROCESSING_TASKS_FILE = 'data/processing_tasks.json'
$env:UPLOAD_FOLDER = 'uploads'
$env:AUDIO_OUTPUT_FOLDER = 'outputs'
$env:EXPORTS_FOLDER = 'exports'
$env:LOOK_CACHE_FOLDER = 'data/look_cache'
$env:APP_PORT = '5124'
python run_backend.py
```

前提：端口空闲，且已按 §2.3 排除配置覆盖。2026-11-23 核对：`runtime/config.bundle.json` 只含 LLM 供应商配置，仓库根目录没有 `config.json`；若本机之后新增了 `config.json`，先确认它不含绝对路径或端口，再启动——发现冲突时先解决隔离，**不要靠启动试探**。浏览器打开 `http://127.0.0.1:5124`，新建测试用户，放入合成笔记。不要复制正式凭据元数据，也不要读取他人 Key。

### 6.2 各外部依赖的验收边界

- **LLM**：确认测试账号与费用预算，在模型设置页填写测试 Key 和模型 ID。点击「测试连接」验证文本生成，点击「测试函数调用」验证模型能发起调用并读取合成返回值，后者最多发出两次模型请求。随后执行「知识问答 → 搜索 → 打开 → 概括 → 改写预览 → 应用 → 回读正文」，核对实际工具调用与内容。用合成资料检查幻觉、否定请求、多候选消歧、空响应、超时及服务拒绝。测试记录应隐藏 Key 和原始会话 Cookie。
- **Look**：用已授权测试账号绑定，核对当前账号的课程、学期、课次、回放权限；切换账号或撤销权限后，旧链接不得继续读。真实刷新属外部请求，有速率和会话过期风险。只读课程验证与课堂处理分开签收。
- **Bcut / 音频**：必须另行允许真实转写和音频对外发送。只用 5–10 秒短合成音频、串行一次，核对 WAV、TXT、SRT、时间单位、落 Note 及重试去重；不用整节课程，不重新下载本地模型。失败路径已由 Mock 覆盖，无需破坏真实服务来制造故障。
- **课程完整链**：仅在明确要求真实全链路时，选择已授权的短课次；检查任务 `completed`、manifest `active_result`、Note、分析、ZIP，并保留各分支状态。合成产物能验证发布机制，不能证明真实课程语义质量。
- **复习提纲**。课程页发布后，通过键盘打开「查看提纲」，刷新阅读页并核对主题与条目，按编号打开原笔记，再用「返回」回到课次列表。来源更新时可重新纳入，失效来源显示提示。课程页和任务中心显示提取与归纳阶段，失败或中断后可重试。内容验收使用隔离数据，从超过 5 节已发布笔记及 Look 快照提交课程任务，可复用与样本版本对应的提取检查点。检查实际发布的 Markdown 是否按主题归并同类条目，正文只列必要的知识点和题型名称，判据、提示、公式、推导、步骤及例题可从来源笔记查看。超预算或服务失败时核对检查点和上一版发布状态。 [LOOK-07](03_TEST_CASES.md#look-07-生成跨课次复习提纲)
- **实体麦克风 / 桌面包**：实际点击允许与拒绝权限、停录与取消、空语音、重录和提交，识别结果应只填入输入框。桌面另需验证打包后端存在、健康检查、端口冲突提示、退出清理，步骤见 §6.4。CI 的 Chromium 不代表实体麦克风或已安装的 Electron 包通过。

### 6.3 收尾

Ctrl+C 停止自己启动的后端并关闭浏览器，核对无残留测试进程。如需清除独立新用户的 Key，只清该测试身份；**不要**对现有账号做批量解绑或删 Key。

### 6.4 安装包验收

在目标 Windows 机器上用当前源码重新构建，不要复用旧 `dist`：

```powershell
.\scripts\build_backend.ps1
cd desktop
npm ci
npm run build
```

1. **安装**：运行 `dist\LectureMate-Setup-1.0.0-Chromium.exe`。确认安装向导、Windows 已安装应用以及开始菜单和桌面快捷方式显示 `LectureMate`。机器上若还有旧测试版，先在「应用和功能」卸载；NSIS 静默安装可加 `/S /D=<目录>`，前提是 `%TEMP%` 可写。
2. **启动**：从开始菜单启动，等待 `GET /api/health` 返回 200，并确认响应中的 `pid` 等于本次 `backend.exe` 的进程号；确认 `resources\backend\backend.exe`、`resources\ffmpeg\ffmpeg.exe`、`resources\config.bundle.json` 存在，数据目录与 `logs\lecture-processing.log` 已创建。
   同济认证在没有 Playwright 用户缓存、也未设置 `PLAYWRIGHT_BROWSERS_PATH` 的 Windows 测试用户下验收。安装包中的浏览器应位于 `resources\backend\_internal\playwright\driver\package\.local-browsers`，账号绑定应能走到同济 IAM。最终绑定与课程读取使用测试者自己的同济账号验收。
3. **端口冲突**：先用任意程序监听 5123 再启动应用，应用应直接提示端口被占用并退出，不启动后端、不打开窗口，`backend.log` 记录同一原因；关闭占用方后可正常启动。
4. **数据回读**：注册测试用户、建一条笔记，关闭应用后重新打开，同一笔记仍可读取。写入验证只用测试身份，不用正式账号。
5. **退出**：关闭主窗口，确认应用进程、`backend.exe` 及其 FFmpeg 子进程全部结束，端口 5123 释放。
6. **中断恢复**：停止应用后，在隔离数据根的 `data\processing_tasks.json` 写入一条 `running` 任务再启动；任务应变为 `interrupted`，提示“上次处理已中断，可重试”，任务中心提供重试。重试若因账号解绑被拒绝，应给出明确原因且不卡住。
7. **错误反馈**：断网或错误 Key 触发 `LLM_TIMEOUT`/`LLM_AUTH_FAILED`，登录过期触发 `LOOK_AUTH_REQUIRED`；界面应说明原因和下一步（重试、重新登录或检查配置）。
8. **真实课程与语音**：按 §6.2 的边界，用真实 Look 账号处理课次、打开笔记和整学期提纲，并用实体麦克风完成“语音提问 → 修正草稿 → 发送 → 回答 → 语音追问”。这一项不能由 Mock 或 CI 代替。

边界：受控步骤可用隔离数据根和 `--user-data-dir` 运行，但报告必须区分“安装包受控验证”和“真实账号/麦克风验收”。无交互桌面或受限令牌的终端可能无法直接启动 Electron，应从正常桌面会话启动，且不要给正式快捷方式添加 `--no-sandbox`。


---

## 7. 结果记录与门槛

记录可直接写进任务报告或现有验收文档，无需新建框架：

```text
日期/执行者：
源码 commit / OS / Python / Node / 浏览器 / FFmpeg：
隔离目录与数据保护检查（不写凭据）：
用例编号 / 测试层次 / Mock 边界：
实际命令、退出码、总数/通过/失败/错误/跳过及原因：
手工操作、目标、预期、实际、回读/截图证据：
故障归类、未确认项、是否满足本次范围：
测试进程清理与业务数据前后核对：
```

门槛：

- **增量通过**：选定回归零失败/错误，副作用与限制符合预期，修改范围干净。
- **版本冻结**：在增量基础上，还需完整套件、关键交互及所需的真实服务验收。
- 只有 Mock 通过时，写"受控自动化通过"，不能写"真实 LLM/ASR 通过"。

权限、并发、网络、恢复等专项对应用例：AUTH-03、NOTE-04、TASK-02/03、AG-13/15/16、OPS-03。

---

## 8. 附：2026-10-25 文档建设轮的执行记录（历史快照）

以下数字只代表该日期、该基线的**一次**执行结果，不是当前仓库状态，也不能与其他轮次相加。

- 环境：Windows，Python 3.13.5（现有 `venv`）、Node 24.16.0。
- Python 为下列单进程代表集合，**96 项通过，0 失败/错误/跳过**（14.029 秒）。个别日志中的故障栈来自测试主动注入，以最终 unittest 结果为准。

```powershell
.\venv\Scripts\python.exe -m unittest tests.test_config tests.test_storage_service tests.test_csrf_protection tests.test_note_consistency tests.test_agent_conversations tests.test_agent_request_recovery tests.test_agent_feature_integration tests.test_agent_safety_contract tests.test_lecture_failure_recovery tests.test_processing_task_service tests.test_llm_settings_service tests.test_llm_provider -v
$jsTests = (Get-ChildItem tests -Filter '*.test.js').FullName
node --test $jsTests
```

- Node 全套 **135 项通过，0 失败/跳过**。
- 该轮**未**运行：完整 Python discovery、业务 Chromium 用例、FFmpeg、真实 LLM/Look/Bcut、麦克风及桌面包。
- Python 测试前后 `data/**/*.json` 的 22 个现有文件 SHA-256 一致；未读取或打印凭据值；未修改业务源码、配置、用户数据或历史文档。
- 文档检查包括相对链接与源码路径存在性、CASE 唯一性与交叉引用、测试符号、Markdown 围栏和 `git diff --check`。6 张图经 Mermaid 11.4.1 实际解析通过（仅临时加载固定版本静态脚本，在独立 Chromium 空白页解析，不导入业务应用、不跑业务浏览器测试）；浏览器已关闭，未新增项目依赖。
- 2026-10-25 验收中的文字 DeepSeek + 只读 Look 样本及历史测试数字，该轮仅审阅，**不计入**上述实测结果。

---

**维护规则**：只在受影响的测试入口、前置条件或门槛变化时更新本文，不要求每次重新执行所有层次。第 8 节属于历史记录，保留原日期与基线，不随新结果改写。
