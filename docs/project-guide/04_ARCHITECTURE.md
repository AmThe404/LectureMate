# LectureMate 系统架构

> 日期：2026-10-25；源码基线：`6f01e02f6888bf1774647b05316b860ef805e970`。
> 状态：当前架构参考；2026-10-29 在 `e40d551` 上增量核对 Agent 集合身份、处理准入与确认链，其他章节沿用原核对范围；未重新执行业务验收。
> 2026-11-30 基于 `a8be828` 的本轮修改核对 Look 课程提纲的后台批次、持久化和恢复边界。
> 2026-12-19 基于本轮修改核对 Look 课次处理的分阶段重试、运行恢复点、课件超时与课内有限并发；未重新执行真实 Bcut 或完整课程转写。
> 本文从当前代码解释模块协作。设计理由中标注“推断”的内容是对实现取舍的分析，不是补写历史 ADR。功能范围见 [01](01_FEATURES.md)，具体机制见 [05](05_TECHNICAL_DETAILS.md)。

## 1. 先建立整体认识

LectureMate 是一个以本机/小规模使用为中心的 Flask 单体应用。页面、API、业务编排和后台线程运行于同一个后端进程，界面由 Jinja 模板和原生 JavaScript 构成。Electron 启动打包后端并打开该界面。核心数据存 JSON，较大的音频、转写、课件和课程生成结果存文件。

桌面端另有一个独立的 Look 官网窗口。主窗口把 Look HTTPS 页面交给这个窗口；Electron 主进程在该窗口会话中按 URL 后缀和响应类型识别已播放课次的 MP4，并把同一媒体的 `206` 分段归并。用户选择保存时优先交给 Chromium 下载，下载项中断时在同一会话改用完整 GET 回退。独立会话让应用能观察播放器响应，也需要在窗口内完成 Look 登录。录像由用户选定本地路径，现有 Flask 回放、音轨提取和笔记流水线各自处理原有业务。此段按 2026-12-09 本轮修改核对。 [桌面录像合同](05_TECHNICAL_DETAILS.md#67-桌面端识别和保存-look-录像)

网页版借助一个本地浏览器扩展观察 Look 标签页，沿用用户在 Edge 中的 Look 会话。扩展是共享媒体识别核心的维护位置：桌面 Look 窗口直接复用扩展的 `media.js`，网页端和桌面端只保留各自的网络监听与保存适配。扩展在 Look 主机下观察 `media` 响应，与桌面端共用 URL/响应类型识别、分段及播放器状态判断。扩展把识别摘要显示在本机课程页，在自己的保存页处理完整下载和本地文件权限。Flask 仍负责课程页和笔记业务。此段按 2026-12-09 本轮修改核对，网页端面板已在默认 5123 端口的真实 Chromium 中复验。 [网页录像合同](05_TECHNICAL_DETAILS.md#68-网页版识别和保存-look-录像)

系统有两条整理主线：本地音频创建普通笔记；Look 回放创建有课次来源和发布产物的课程笔记。学习助手在这两条主线之上调用既有受控服务，没有另外建立一套课程数据库或通用 Agent 框架。

```mermaid
flowchart TB
  User[用户] --> Web[浏览器或 Electron 窗口]
  Web --> UI[Jinja 模板与原生 JavaScript]
  UI --> API[Flask 页面与 API Blueprints]
  API --> Guard[Session / CSRF / 资源归属检查]
  Guard --> Notes[Note / Folder / Search / Export]
  Guard --> Look[Look 账号与课程编排]
  Guard --> Agent[Voice Agent 与确认动作]
  Guard --> Audio[本地音频与短录音处理]
  Look --> Tasks[ProcessingTask 与单课程 Worker]
  Tasks --> Pipeline[LectureProcessing / Pipeline]
  Agent --> Notes
  Agent --> Look
  Agent --> Tasks
  Agent --> AudioJobs[AgentAudioStore 与独立执行槽]
  AudioJobs --> Audio
  AudioJobs --> Notes
  Pipeline --> Media[FFmpeg / Bcut 转写 / Slides]
  Audio --> Media
  Agent --> LLM[LLM Service / Compatible Provider]
  Notes --> LLM
  Pipeline --> LLM
  Look --> IAM[IAM / Look 外部服务]
  Media --> Remote[Bcut / Look 媒体与课件]
  LLM --> Model[用户配置的模型服务]
  Notes --> Store[JSON 原子写与文件产物]
  Pipeline --> Store
  Tasks --> Store
  Agent --> Store
  AudioJobs --> Store
  Look --> Keys[系统 keyring]
  LLM --> Keys
```

图中是逻辑调用边界，不是独立部署的服务。Agent 会话、Look 会话和队列仍是进程内对象；JSON 中存在任务记录不代表队列也已持久化。

源码入口：[app.py](../../app.py)、[run_backend.py](../../run_backend.py)、[desktop/main.js](../../desktop/main.js)。`create_app` 注册路由、检查数据根进程锁、启动 Worker；顶层 `app = create_app()` 使导入应用也可能有本地副作用。

## 2. 各层负责什么

| 层 | 职责与关键源码 | 边界 |
| --- | --- | --- |
| UI | `templates/`、`static/js/main.js`、`look*.js`、`note_detail.js`、`agent_panel.js`、`task_center.js` | 用户状态、展示、请求、草稿保护；不是权限裁决层 |
| API / 页面 | `routes/`、`app.py` | 登录、请求形状、CSRF、HTTP 状态、响应/下载；部分较长流程仍在 Look 路由中编排 |
| 业务服务 | `services/note_service.py`、`folder_service.py`、`agent_*`、`lecture_*` | Note 不变量、工具授权、任务状态、课次发布和补偿恢复 |
| 外部适配 | `look_service.py`、`audio_service.py`、`bcut_asr_service.py`、`services/llm/` | IAM/Look、FFmpeg 子进程、Bcut 协议、OpenAI-compatible Chat Completions |
| 存储及配置 | `storage_service.py`、`artifact_service.py`、`utils/config.py` | 单文件原子替换、owner 路径、运行目录、配置加载；无数据库事务 |
| 本机凭据 | `tongji_account_service.py`、`llm_settings_service.py` | keyring 保存密码/Key，JSON 仅保存元数据和引用；凭据库是独立依赖 |

学习源码建议沿业务链读，不必先读完整大文件：页面事件 → route → 调用的 service → 最终存储和断言。以 `tests/test_lecture_failure_recovery.py` 为例，测试把旧发布结果、新失败 attempt 和重试联系起来，比单看目录更容易理解边界。

## 3. 核心数据关系

```mermaid
flowchart LR
  Owner[本地用户] --> Note[Note]
  Owner --> Folder[Folder]
  Folder --> Note
  Owner --> Account[绑定的同济账号元数据]
  Account --> Course[外部课程和缓存]
  Course --> Lecture[外部课次和缓存]
  Lecture --> Source[owner/account/course/lecture 身份]
  Source --> Task[ProcessingTask 控制记录]
  Source --> Manifest[manifest.json]
  Manifest --> Attempt[latest_attempt]
  Manifest --> Active[active_result]
  Attempt --> Stage[staging/run_id]
  Active --> Generation[generations/run_id]
  Active --> Note
  Note --> Artifacts[转写/时间线/音频/课件引用]
  Generation --> Artifacts
```

普通 Note 的正文直接存在 JSON。Look Note 还通过 `source` 对应唯一课次身份，通过 manifest 指向当前成功 generation；读 Note 时会检验有效发布投影，不只是相信缓存的 `note_id`。文件不是任意绝对路径，按用户根目录校验。

`Task` 表示“正在尝试做什么”；`latest_attempt` 表示“最近一次尝试到了哪里”；`active_result` 表示“当前可供读取的成功结果”。三者分开，使新尝试失败后仍能使用旧成功笔记，而不是让一个 failed 状态覆盖所有历史结果。

实现位置：[note_service.py](../../services/note_service.py) 的 `_active_look_projection`、`create_or_update_look_note`，[lecture_manifest_service.py](../../services/lecture_manifest_service.py)，[lecture_processing_service.py](../../services/lecture_processing_service.py)。

## 4. 三条主要业务流

### 4.1 本地音频 → 普通笔记

1. 首页上传调用 `/api/audio/upload`，FFmpeg 规范化并保留本人 WAV；此时还没有转写或 Note。
2. 用户提交调用 `/api/transcribe/existing`，Bcut 产出 TXT/SRT/JSON，前端收到文字与引用。
3. 用户编辑并保存，或明确要求助手保存；助手路径由 `AgentAudioStore` 后台转写、生成标题标签并创建 Note。
4. Note 保存实际正文与文件引用，详情/搜索/分类复用普通笔记服务。删除和清理都先检查引用与文件锁。

后台音频日志有独立执行槽，不是课程 Worker 的同一个队列。两条线可能同时执行；不能把“单课程 Worker”解释为整个后端始终只运行一项 ASR。

源码：[transcribe_service.py](../../services/transcribe_service.py)、[agent_audio_service.py](../../services/agent_audio_service.py)、[one_click_note_service.py](../../services/one_click_note_service.py)。

### 4.2 Look 课次 → 发布课程笔记

```mermaid
sequenceDiagram
  participant UI as 课次页面
  participant API as Look 路由
  participant Task as TaskStore与Worker
  participant Proc as LectureProcessing
  participant Pipe as LecturePipeline
  participant Disk as JSON与产物目录
  UI->>API: POST process / regenerate / reprocess
  API->>API: 校验账号、课次和冲突
  API->>Task: 持久化任务并入队
  API-->>UI: 202 / task_id
  Task->>Proc: 按来源执行任务
  Proc->>Disk: 建立 attempt / staging
  Proc->>Pipe: 输入恢复或回放转写、生成分析
  Pipe-->>Proc: 产物和分支状态
  alt 产物完整且可发布
    Proc->>Disk: staging 提升为 generation
    Proc->>Disk: 同步 Note 后发布 active_result
    Proc-->>Task: 已发布结果
    Task->>Disk: completed
  else 失败或仅部分完成
    Proc->>Disk: 保存 attempt 和 checkpoint
    Proc-->>Task: 带阶段的错误
    Task->>Disk: failed，旧 active_result 保留
  end
  UI->>API: 读取任务和课次结果
  API-->>UI: 当前 Note 与真实状态
```

图展示需要入队的分支；`process` 发现已有有效完成结果可直接 200 返回，并非每次都建任务。课程 Worker 负责调度和错误隔离；`LectureProcessingService` 负责同课次互斥、暂存/发布及恢复；`LecturePipeline` 负责产物生成顺序与分析分支。`LecturePipeline` 在单节课内做有限并发：回放地址解析后启动课件下载，与音频提取/转写重叠；转写和时间线就绪后，笔记正文与基于原始转写的课堂通知并行，课堂概览仍等正文完成后再启动；课件在发布前按等待预算汇合，超时记录 `timed_out` 且不阻塞核心结果发布。Bcut 获取回放、音频提取、上传、建任务和轮询分别记录阶段耗时，并在同一运行内保存已校验音频与远端 `task_id` 恢复点，因此重试同一次运行不必重复提取或上传。完整恢复规则见 [05](05_TECHNICAL_DETAILS.md#5-后台任务与课次恢复)。

每个用户的 Look 账号与课程对应一份只读提纲 Note。课程页负责选课次和显示任务阶段，独立阅读路由复用笔记详情模板与 Markdown 渲染器。Worker 将与来源 Note 版本绑定的提取检查点单独保存，便于失败后复用已完成的批次。提纲正文、证据、覆盖和任务回执随 Note 一起原子发布，使课程生成期间可继续阅读上一版，并支持任务服务在重启时补齐完成状态。提纲和课次整理共享同一队列。 [课程复习提纲合同](05_TECHNICAL_DETAILS.md#64-跨课次复习提纲)

### 4.3 学习助手 → 受控服务

`agent_panel.js` 提交文字及当前页面上下文，路由先验证 Note、选区或音频对象，再读取会话历史。确定性的历史讲解保存/编辑可以直接进入对应处理器；其余由 Tool Calling 循环理解和选工具。

模型提供的是工具名称与参数建议。服务端校验白名单和资源归属，查询既有服务后把结果交还模型；不能运行模型任意 Python、SQL、路径或 URL。最终导航来自已验证资源，不从模型 Markdown 提取可执行业务地址。

受控变更采用“提案 → 用户点击确认 → 重新校验 → 执行 → 持久回执”，具体类型统一见 [05 的工具清单](05_TECHNICAL_DETAILS.md#2-voice-agent-工具循环和执行边界)。首次处理和从头处理在提案/确认时经过 `lecture_processing_admission.processing_preflight`，确认后复用现有 TaskService/Worker；课程任务已入队与笔记已发布须分别判断。分类和明确的音频保存请求有直接执行规则。分类直接执行后，编辑页只同步服务端文件夹与新修订号；若正文、标题等已变化，或用户已在本地改选文件夹、基准修订号在刷新期间变化、目标文件夹未出现在刷新结果中，则保留草稿并交由保存冲突流程处理，不自动覆盖未保存正文。UI 断网时先核对服务端结果，不能把“没收到响应”当成“肯定没写入”。

集合状态查询与单课次导航/写入分开：`list_lecture_note_statuses` 按经过验证的历史集合或课程范围读取 Note、manifest 和任务，不触发课程结果恢复写入。ConversationStore 另存有界课次身份快照，权限及笔记状态每次重查；旧单焦点不能替代用户选择的集合。数量、字段与错误语义见 [05](05_TECHNICAL_DETAILS.md)。

核实课堂细节时，学习助手从有权访问的单节课读取已发布的带时间戳转写。服务端检索相关片段，再交给模型组织回答，因此无需读取整份转写到模型上下文，也无需启动课堂处理 Worker。 [课堂原始转写检索](05_TECHNICAL_DETAILS.md#24-课堂原始转写检索)

## 5. 存储、运行与外部依赖

### 5.1 数据根与持久性

源码模式数据根默认仓库，打包模式默认用户 `VoiceNoteApp` 目录，可通过配置改动。`utils/config.py` 先加载 `.env`，再合并 bundle/package/user JSON 并写回环境，随后计算路径；绝对路径配置不受数据根约束。测试必须在导入前隔离，并核对覆盖项。课堂处理诊断固定写入数据根的 `logs/lecture-processing.log`；桌面端另把自己的后端 stdout/stderr 写到 Electron userData 的 `logs/backend.log`，两者互不覆盖，安装与排障步骤见根 README。

| 数据 | 保存方式 | 重启后的含义 |
| --- | --- | --- |
| 用户、Note、文件夹、账号/模型元数据 | 各 JSON 文件 | 保留，但不自动校验一切跨文件关系 |
| 课程任务、Agent 动作、音频任务 | JSON 日志/控制记录 | 保留；中断任务需重试或对账，不自动完成 |
| generation / transcript / slides | 用户目录文件 | 由 manifest 和 owner 验证后读取 |
| 同济密码、模型 Key | 系统 keyring | 依赖当前系统凭据服务；不随 JSON 自动备份 |
| Agent 对话、临时结果、Look 会话、工作队列 | 进程内存 | 重启丢失或需重新建立 |
| 编辑草稿/会话 ID | 浏览器 sessionStorage 等局部状态 | 受浏览器会话和用户键约束，不等于服务器持久聊天 |

### 5.2 并发模型

`process_guard` 保证同数据根仅一个后端写进程，业务 `RLock`、课次四元组锁、文件锁负责进程内协作。课程 Worker 串行；音频任务独立串行执行槽；请求线程仍可能并发。不能部署多个共享目录的 Gunicorn/uWSGI Worker。

单个课次内部允许有限并发：课件下载使用独立工作目录和后台线程，只有等待预算内完成才提交到正式 `slides/`；模型调用由课次内信号量限制（`LECTURE_MODEL_CONCURRENCY`，默认 2），笔记正文、通知和概览分支各自原子写入分支状态，避免互相覆盖。Look 会话的请求和 cookie 更新由请求锁保护，登录恢复仍复用账号服务锁。并行分支异常时取消未提交课件任务并等待模型分支收尾，不创建多课次 Worker。依据：[lecture_pipeline.py](../../services/lecture_pipeline.py)、[look_service.py](../../services/look_service.py)、[processing_task_service.py](../../services/processing_task_service.py)。

JSON 写入同目录临时文件、fsync、replace，解决半文件问题；业务层仍要用版本/锁解决“先读后写”的丢更新。多文件一致性通过发布顺序和补偿实现，不具备关系数据库的统一事务。已发现注册读改写未加同等业务锁，属于待验证风险，见 OPS-03。

### 5.3 外部依赖与失败域

- IAM/Look：课程发现、授权、媒体及课件地址。账号有效不代表每节课都有可播放资源。
- FFmpeg：本地进程做音频转换/提取，受独立超时和路径约束。
- Bcut：远端转写并轮询；当前不提供本地离线 ASR。
- LLM：可配置 OpenAI-compatible Chat Completions；文本生成与 Tool Calling 能力依赖实际服务。
- keyring：本机凭据依赖，元数据目录正常不代表密钥可读。
- 前端 CDN：Markdown、清洗和数学渲染部分依赖 pinned CDN；业务可用与渲染资源可用须分别验证。

## 6. 为什么这样划分，以及代价

1. **沿用 Flask 单体与 JSON**。代码和 [项目指令](../../AGENTS.md) 均强调在现有项目上维持清晰主流程；推断其价值是减少部署和课程演示成本。代价是单实例、全表 JSON 读写和有限的事务/检索能力，不能据此推定适合大规模多租户部署。
2. **把外部能力放适配层**。`services/llm/` 将模型连接与 `llm/business.py` 的业务提示分开，Audio/Bcut/Look 同样可注入测试替身。代价是兼容协议并不保证各家模型语义与工具能力相同，仍需真实样本。
3. **任务记录与结果发布分离**。Task/attempt/active_result 的职责由恢复代码和断言直接体现，目的是失败保留旧结果并可局部继续。代价是状态多处投影，需要明确“当前结果”和“最近尝试”而不能只看一个缓存字段。
4. **内容生成与写入分离**。临时结果、预览、版本和正文不同；ActionStore 把确认、快照及回执放服务器。代价是会话临时结果过期后可能无法继续应用，成功回执虽持久也不构成永久聊天档案。

   2026-11-01 基于 `8daf91c` 的编辑增量：`agent_note_edit_prepare` 分别解析内容来源和 Markdown 目标位置，复用 `note_rewrite_target` 的章节结构以及现有预览/ActionStore 保存路径。这样“这段代码”不会被当作目标正文选区，章节追加也不会丢失章节范围。代价是来源或位置不明确时需要澄清，生成全新章节须先提供完整草稿；不增加第二套保存逻辑。精确合同见[技术机制第 4 节](05_TECHNICAL_DETAILS.md#4-生成预览确认与实际保存)。
5. **权限在执行点重查**。UI 和历史用于定位，具体服务校验当前 owner/账号/产物；防止旧链接或模型参数绕过权限。代价是多个入口有重复校验，调用链较长，回归必须覆盖权限变化。

## 7. 当前限制与改进方向

这些是边界和建议，**本任务没有实现修复或新设计**：

- 单进程 JSON 不支持横向扩展；如果出现明确规模需求，再评估数据库事务/索引和持久队列，当前不提前增加兼容层。
- `routes/look_routes.py`、`services/voice_agent_service.py`、`static/js/main.js` 同时承载多段流程，学习成本较高；后续改动可沿现有业务边界逐步拆分，不因文档任务重构。
- 两种重型执行槽可彼此并行；若实际资源冲突，再以测量证据决定统一资源调度，当前不承诺全局单任务。
- Agent 预算检查不能硬取消所有同步 I/O；浏览器超时后需要核对结果。会话/队列重启语义、unknown 动作和日志必须保持可见。
- owner 检查不等于角色/RBAC、审计平台或生产备份体系；真实凭据不可用、长期负载、设备兼容性尚无本次验收。
- 用户注册存在业务读改写锁缺口的源码风险；尚未复现，不能宣称全部并发写入一致安全。PDF/DOCX 视觉质量、真实 ASR/麦克风、桌面包均需单独验收。

架构图只表达当前依赖；未来改变模块所有权、状态机、存储根或发布顺序时更新本文及相应 [测试用例](03_TEST_CASES.md)，不必重新生成全部文档。
