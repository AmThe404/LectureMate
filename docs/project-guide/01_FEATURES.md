# LectureMate 当前功能清单

> 审计日期：2026-10-25（Asia/Shanghai）。源码基线：`6f01e02f6888bf1774647b05316b860ef805e970`。
> 状态：当前功能参考。2026-10-29 在源码基线 `e40d551` 上增量核对 Agent 集合查询、处理提案及历史资料引用；其余内容沿用上述基线，不代表重新执行全量验收。文档提交可用 `git log -1 -- docs/project-guide` 查询。
> 2026-10-30 基于 `0e711b5` 的本轮修复增量核对首页录音/文件转写入口与文本编辑；Chromium 使用模拟麦克风和 ASR，未验证实体设备或真实 Bcut。
> 2026-10-31 基于 `df792bb` 的本轮修改将首页录音/文件转写合并为单个声波按钮；仅增量核对该入口及相关测试。
> 2026-11-01 基于 `8daf91c` 的本轮修改增量核对 Agent 内容来源、章节位置及编辑预览；自动化使用隔离笔记，真实 LLM 未验收。
> 2026-11-20 基于 `053a809` 静态核对页面与学习助手的能力分工，调整本页结构。
> 2026-11-21 基于 `45ce1bc` 的本轮修改增量补充笔记详情课件截图预览。
> 2026-11-22 基于 `79ef136` 增量核对课件预览的缩放、拖拽和工具栏操作。
> 2026-11-30 基于 `a8be828` 的本轮修改核对 Look 整学期提纲的全选、分批保存与重试。
> 2026-12-03 基于 `c909e5a` 增量核对自定义模型设置、测试入口及同济校园网接入说明。
> 2026-12-08 基于本轮修改增量核对「同济 Look」页的应用内课程搜索、选课外教学班目录与应用内回放；真实 Look 账号未在本轮验收。
> 2026-12-13 基于当前源码增量核对学习助手新增的全校课程发现（学期、全校教学班搜索、关注课程查询，均为只读）、课程候选上下文与多轮教学班定位；真实 Look 会话与真实模型对话未在本轮验收。

学习顺序：[架构](04_ARCHITECTURE.md) → 本功能清单 → [技术机制](05_TECHNICAL_DETAILS.md)；开发验收再看[测试流程](02_TEST_WORKFLOW.md) / [用例](03_TEST_CASES.md)。其他材料的地位见[统一导航](../README.md)。

## 1. 如何理解状态

- **已实现**：存在可达的业务实现，不等于所有真实服务、设备均已验证。
- **部分实现**：有实现但入口或能力存在明确缺口。
- **未实现**：当前路由、工具或页面未提供此项能力；不表示已安排开发。
- **已下线**：主动撤除能力；保留历史字段不代表仍可操作。
- 自动化覆盖及步骤见[测试用例](03_TEST_CASES.md)，文档建设时的实测范围见[验证记录](02_TEST_WORKFLOW.md#8-附2026-10-25-文档建设轮的执行记录历史快照)。

以下表格用源码相对仓库根目录的路径作为定位提示；同一模块的公共限制写在表后，避免重复。

历史记录中的本地 FunASR、分类确认、黄色高亮和固定十轮限制适用于当时版本。2026-10-25 的真实环境样本覆盖文字 DeepSeek 和只读 Look，未覆盖 Bcut、真实音频保存及实体麦克风。

## 2. 账号、应用设置与运行

| 功能 / 操作 | 状态与边界 | 主要实现 | 用例 |
| --- | --- | --- | --- |
| 注册、登录、退出、读取本人信息 | 已实现；本地用户与 Flask session，无角色管理界面 | `routes/auth_routes.py`、`services/auth_service.py` | AUTH-01、AUTH-02 |
| 页面及 API 访问控制 | 已实现；未登录页面跳转，受保护 API 返回 401；资源按用户校验 | `routes/pages.py`、`services/auth_service.py`、`services/artifact_service.py` | AUTH-02、AUTH-03 |
| 同济账号绑定、设当前账号、重新认证、解绑 | 解绑后从账号管理移除并停止该账号的课程访问。用同一 LectureMate 用户重新绑定同一同济账号，认证成功后即可从原课程查看已有笔记 | `routes/look_routes.py`、`services/tongji_account_service.py`、`static/js/tongji_accounts.js` | CFG-01、CFG-02 |
| LLM 设置、连接测试及函数调用测试 | 页面提供 DeepSeek、Qwen、Tongji 和 Custom。可按当前地址和 Key 获取模型并选择，也可手动填写模型 ID。用户配置读取失败时会报错 | `routes/llm_settings_routes.py`、`services/llm_settings_service.py`、`static/js/settings_llm.js` | CFG-03 至 CFG-06 |
| Web 启动、健康检查 | 已实现；仅单后端进程共享一个数据根；默认绑定 loopback | `app.py`、`run_backend.py`、`services/process_guard.py` | OPS-01 |
| Electron 桌面壳与 Windows 打包 | 已实现；复用 Flask 页面，依赖预构建后端和 FFmpeg。2026-12-09 以开发态 Electron 验证 Look 捕获与受控保存，未打包安装包或复验安装包 | `desktop/main.js`、`desktop/package.json`、`scripts/build_backend.ps1` | OPS-02 |
| 主题、字体、字号设置入口 | 部分实现；脚本保留，当前设置弹层隐藏且无导航开关 | `static/js/main.js`、`templates/components/navbar.html` | UI-03 |

绑定同济账号会访问 IAM。凭据库故障和外部网络限制都可能影响账号绑定或模型连接。

### 配置自定义模型 API

1. 打开「模型设置」（`/settings/llm`）。使用同济人工智能服务平台时，选择 `Tongji`，页面会填入 `https://agi.tongji.edu.cn/v1`。使用其他自定义来源时，选择 `Custom`，填写服务商给出的 API Base URL。再填写该地址对应的 API Key。 [同济大学平台说明](https://nic.tongji.edu.cn/fwzn/kyfw/rgznfwpt.htm)
2. 点击「获取模型」，从模型栏下方的建议中选择。也可以直接在同一栏填写服务商提供的模型 ID。
3. 点击「测试连接」验证 Chat Completions 文本生成。如果要使用 Voice Agent，再点击「测试函数调用」，验证模型能发起测试函数调用并读取返回值。
4. 点击「保存」应用当前配置。两个测试都可以在保存前运行。换了 API 地址时，请填写新地址对应的 Key。

如果同济平台提示「未收到 API Key」或「找不到这个 API Key」，请使用同济人工智能服务平台签发的完整密钥核对「获取模型」。获取模型无需填模型 ID，可以先确认 Key 能否通过认证。

同济官方域名在本次排查的网络中解析到校内地址。修复前，LectureMate 的私网检查在发送请求前拦截了这些地址。修复后，LectureMate 可通过 HTTPS 访问该域名此次确认的两个校内地址。匿名请求已收到同济的认证响应，带本人 Key 的模型列表、文本生成和工具调用仍需在页面中验证。 [地址校验细节](05_TECHNICAL_DETAILS.md#62-模型连接与协议) · [访问验证](03_TEST_CASES.md#cfg-03-模型设置隔离与安全-url)

## 3. 本地音频采集与转写

| 功能 / 操作 | 状态与边界 | 主要实现 | 用例 |
| --- | --- | --- | --- |
| 首页选择音频并上传、保留规范化 WAV | 已实现；上传不等于转写或创建笔记 | `templates/index.html`、`static/js/main.js`、`routes/audio_routes.py`、`services/transcribe_service.py` | AUD-01 |
| 点击提交转写、查看文字、编辑为普通笔记 | 已实现；已有音频引用经 Bcut 转写，TXT/SRT/JSON 产物与 Note 分开存放 | `routes/transcribe_routes.py`、`services/bcut_asr_service.py`、`services/transcribe_service.py` | AUD-02、FLOW-01 |
| 首页录音/文件转写按钮 | 单个黑色声波按钮：未选择文件时开始/结束录音并自动转写，已选择文件时直接转写该文件；结果回填当前可编辑文本栏，不自动创建笔记 | `templates/index.html`、`static/js/main.js` | UI-03 |
| 未引用音频清理预览与确认 | 已实现；确认时重新核对引用，保护活跃任务、重试断点及共享文件 | `routes/audio_routes.py`、`services/audio_cleanup_service.py`、`services/audio_file_lock.py` | AUD-06 |

首页本地音频与学习助手录音共用每次请求 20 MiB、音频默认 5 分钟的限制。两者都使用远端 Bcut 转写。配置与适用范围见[音频输入输出合同](05_TECHNICAL_DETAILS.md#61-asr-输入输出合同)。

## 4. Look 课程浏览与课次整理

| 功能 / 操作 | 状态与边界 | 主要实现 | 用例 |
| --- | --- | --- | --- |
| 浏览当前账号课程、学期筛选、保存学期、手动刷新 | 已实现；来自授权 Look 资源，不是任意课程 CRUD | `routes/look_routes.py`、`services/look_cache_service.py`、`static/js/look.js` | LOOK-01 |
| 查找选课外的课程（搜索课程 → 浏览课次 → 观看回放） | 搜索、课次浏览和应用内回放均已实现。在同济 Look 页输入课程名，可在当前页按教师筛选并翻页查看结果；每次搜索必须选定一个学期，学期下拉不提供「全部学期」，进入页面时默认选中当前账号可用的最新学期。每个教学班单独一条结果，同一老师同一课程的不同学期或不同教学班都不会合并；结果标题显示教学班总数，每条显示课程名、老师、教学班稳定标识（`course_id`）和班名（如有）。「查看课次」直接打开带本次搜索账号的 `/look/courses/<course_id>?account=<account_id>`；正常流程不再提供进入分组页的主按钮。旧 `/look/search/groups/<group_key>` 地址仅保留兼容，不再由搜索结果生成。本次运行期间保留最近一次搜索的条件、页码、结果和滚动位置，从课次页返回或刷新 `/look` 时先确认当前 Look 账号再恢复且不重新请求 Look；切换账号或后端重启后不恢复，删空课程名会清空结果、快照和地址参数，保留教师输入 | `templates/look.html`、`templates/look_search_group.html`、`static/js/look.js`、`static/js/look_search_group.js`、`services/look_group_snapshot_service.py`、`routes/look_routes.py` | LOOK-09 |
| 在应用内观看选课外教学班的回放 | 已实现并默认开启；`LOOK_SEARCH_REPLAY_ENABLED=false` 可关闭，分组目录和单个教学班搜索目录都遵守同一开关（关闭时只显示回放状态和官网提示）。点击「观看回放」后解析媒体地址；2026-12-09 起暂时移除 403 选听设计，不再读取 `study-auth` 或返回 `LOOK_ENROLL_REQUIRED` 选听响应，受限课次不再显示「需要申请选听」，而是按媒体解析结果播放或提示暂无可用回放。复用课堂播放器播放 HTTPS MP4，可播放、暂停和拖动；后端结合 URL 路径和响应类型区分 MP4 与 HLS，HLS 提示格式限制并保留 Look 官方入口。搜索来源的回放页不显示该课次的字幕、课件和课堂通知。该权限分支待重新设计 | `templates/look_replay.html`、`static/js/look_replay.js`、`static/js/look_course.js`、`routes/look_routes.py`、`services/look_service.py`、`utils/config.py` | LOOK-09 |
| 查看 Look 已不再列出的课次笔记 | 教学班页面的「未列出的课次笔记」可打开当前账号在该班已发布的笔记 | `templates/look_course.html`、`static/js/look_course.js`、`routes/look_routes.py` | LOOK-09 |
| 从选课外教学班回到课次、处理并找回成果 | 已实现。每条搜索结果直接进入对应的 `/look/courses/<course_id>`；课次页与「我的课程」共用同一课次列表和五个操作位（观看回放、查看笔记、删除/恢复笔记、重新生成笔记、开始/重新处理）。服务端先按当前账号的实时课程列表判断是否已选，未选时用 Look 搜索目录读取同一教学班；观看回放遵守 `LOOK_SEARCH_REPLAY_ENABLED`，课外处理使用独立的 `LOOK_SEARCH_PROCESSING_ENABLED`（默认开启，可关闭以禁止课外处理），关闭时网页、重试、回放转 WAV 和后台执行都会拒绝课外处理，但查看、恢复和重新生成已有笔记仍可用。课程提纲可基于该账号已有的课堂笔记生成，不要求重新获取回放；课程列表不可读时仍拒绝确认来源。课程列表页的搜索结果行可关注或取消关注，`/look` 的「关注课程」区只列当前账号的关注；关注只保存导航元数据，不授予权限，取消关注不删除笔记。已发布课堂笔记统一在「我的笔记 → 课堂笔记」，按账号与教学班 ID 分组，同名不同班不合并；从笔记回到教学班时地址带原 Look 账号，账号不属于当前用户时拒绝打开 | `templates/look_course.html`、`templates/look.html`、`templates/notes.html`、`static/js/look_course.js`、`static/js/look.js`、`static/js/main.js`、`routes/look_routes.py`、`services/look_follow_service.py`、`services/lecture_processing_admission.py`、`services/course_review_service.py` | LOOK-09 |
| 识别和保存已获许可的 Look 录像（桌面端） | 已实现。主窗口打开的 Look HTTPS 页面进入独立可观察窗口；正式回放开始后按 MP4 后缀、响应类型和 `206` 范围识别并归并同一媒体，窗口标题显示时长与响应次数。通过「Look → 保存已获许可的 MP4…」选择位置；Chromium 下载中断时同一会话完整 GET 回退。完成后可打开文件 | `desktop/look_window.js`、`desktop/look_download.js`、`desktop/look-extension/media.js` | LOOK-10 |
| 识别和保存已获许可的 Look 录像（网页版） | 在 Edge 加载 LectureMate Look 助手。播放 Look 正式回放后，课程页和 Look 回放页都可查看 MP4 并进入保存页，完成后可打开文件 | `templates/look.html`、`desktop/look-extension/` | LOOK-11 |
| 进入课程课次页、读取回放资源和已有结果 | 已实现；缓存先显示，后台更新；网络失败保留已有行并提示 | `routes/pages.py`、`routes/look_routes.py`、`static/js/look_course.js` | LOOK-02 |
| 在应用内观看课堂原视频及字幕 | 在课程课次页，有回放时可点击「观看回放」并播放、暂停、拖动；无回放时该操作位显示灰色禁用按钮。已发布转写的课次可开关「课堂字幕」，没有字幕或加载失败不影响视频。视频失败时可重试或前往 Look 官网。网页版和 Electron 共用回放页 | `static/js/look_course.js`、`templates/look_replay.html`、`static/js/look_replay.js`、`routes/look_routes.py` | LOOK-08 |
| 从回放页查看课堂通知并定位原话 | 已发布笔记的课堂通知显示在播放器下方，与笔记详情共用卡片。录像时间与截止时间分开；点录像时间会在当前播放器回退 3 秒定位，不切换播放状态 | `templates/look_replay.html`、`static/js/notification_presentation.js`、`routes/look_routes.py` | LOOK-08 |
| 回放中查看课件 | 视频、课件、课堂通知从上到下排列。课件默认跟随视频，点「上一页」或「下一页」可独立翻阅全部已发布快照，再点「回到视频进度」恢复同步 | `templates/look_replay.html`、`static/js/look_replay_slides.js`、`routes/look_routes.py` | LOOK-08 |
| 开始处理一节课 | 已实现；后台单课程 Worker，回放→压缩音频→Bcut 转写→时间线/幻灯片→笔记/分析→发布 | `services/lecture_pipeline.py`、`services/lecture_processing_service.py` | LOOK-03、FLOW-02 |
| 重新生成笔记 | 已实现；复用验证过的已发布转写/时间线，不重新请求 ASR；需满足产物及权限条件 | `routes/look_routes.py:regeneration_preflight`、`services/lecture_processing_service.py` | LOOK-04 |
| 重新处理课程 | 已实现；`reprocess` 重新获取回放并转写，成本高；页面要求确认 | `routes/look_routes.py:queue_explicit_lecture_operation`、`services/lecture_pipeline.py` | LOOK-05 |
| 课堂概览、知识重点、重要通知 | 已实现；通知依赖转写证据，分析分支可局部失败，失败不能伪装为空通知 | `services/lecture_analysis_service.py`、`services/lecture_pipeline.py`、`static/js/notification_presentation.js` | LOOK-06 |
| 建立和更新课程复习提纲 | 选择课次后，后台每 5 节分批提取，再汇总课程有效证据。课次列表表头将「查看提纲」和覆盖统计放在生成或更新按钮后面。独立阅读页支持按主题浏览、按编号打开原笔记，以及将当前提纲和来源列表导出为 Markdown。课程页和任务中心显示提取与归纳阶段，生成期间仍可看上一版，失败后可继续 | `services/course_review_service.py`、`static/js/look_course.js` | LOOK-07、TASK-02 |
| 删除与恢复 Look 笔记 | 已实现；逻辑删除保留课程产物。记录已删除或缺失且发布结果通过校验时，课程页可按原 ID 恢复笔记 | `services/note_service.py:delete_look_note` / `restore_look_note`、`routes/look_routes.py` | NOTE-07 |
| 本地新建/修改/删除课程、任意课次调度 | 未实现；当前仅操作可访问的 Look 课程及其整理结果 | `routes/look_routes.py`、`templates/look.html` | LOOK-01 |

幻灯片失败可记录为 `failed`，无幻灯片为 `skipped_no_slides`；两者都不能被描述成已下载完整课件。任务 completed、笔记有效、分析分支状态、外部服务可用性是不同判断维度。

## 5. 笔记管理与导出

| 功能 / 操作 | 状态与边界 | 主要实现 | 用例 |
| --- | --- | --- | --- |
| 新建普通笔记、列表、详情、搜索、来源及文件夹筛选、排序 | 已实现；新建页面不会预创建空 Note；普通/Look 两类可全库搜索 | `routes/note_routes.py`、`services/search_service.py`、`static/js/main.js` | NOTE-01、NOTE-02 |
| 标题、正文、标签、文件夹编辑及模型建议 | 已实现；建议应用/取消由用户选择；ETag/If-Match 防止旧草稿覆盖 | `services/note_service.py`、`routes/note_routes.py`、`templates/edit.html` | NOTE-03、NOTE-04 |
| 笔记概括、改写及版本管理 | 已实现。概括和改写由学习助手或笔记 API 提供；改写结果可先查看，可保存版本或替换正文，支持恢复历史版本 | `services/agent_note_service.py`、`services/rewrite_service.py`、`static/js/agent_panel.js` | NOTE-05 |
| 普通笔记删除及文件回收 | 已实现；考虑共享引用，文件清理失败有删除意图恢复机制 | `services/note_service.py:delete_manual_note` / `recover_manual_note_deletions` | NOTE-06 |
| 文件夹增删改与普通笔记分类 | 已实现。页面支持管理文件夹和自动分类，自动分类只处理未分类普通笔记 | `routes/folder_routes.py`、`routes/note_routes.py`、`services/auto_classify_service.py` | NOTE-08 |
| 普通笔记 TXT / PDF / DOCX 导出 | 已实现；新建未保存可导出 TXT；PDF/DOCX 基于已保存 Note，不包含未保存草稿 | `services/export_service.py`、`static/js/main.js:exportNoteFile` | NOTE-09 |
| 课程详情、Markdown/数学、音频/幻灯片、ZIP；转写按需 API | 已实现。课堂笔记正文按原样显示单个 `~`，删除线使用 `~~文字~~`。详情页无原始转写展开入口，可通过 API 读取转写。ZIP 根据实际产物打包，按钮测试仅验证下载入口 | `static/js/note_detail.js`、`static/js/markdown_math.js`、`routes/note_routes.py` | NOTE-10、NOTE-11 |
| 课件截图放大预览 | 已实现。课堂笔记详情支持等比适屏、缩放、拖拽和键盘翻页 | `templates/note_detail.html`、`static/js/note_detail.js` | [NOTE-13](03_TEST_CASES.md#note-13-课件截图放大预览) |
| 重点标记、黄色高亮、关键句管理 | 已下线；旧标注字段已从 Note 模型、API 和写入流程移除，历史记录读取时忽略，编辑/改写/恢复等正常更新不再保留；不渲染、不导出 | `services/note_service.py`、`services/voice_agent_service.py` | NOTE-12 |

### 使用课件预览

- 点击「幻灯片」网格中的任意截图。图片以保持宽高比的最大适屏尺寸打开，底部显示「当前张数 / 总张数」。
- 在图片上向上滚动放大、向下滚动缩小，尽量保持指针下的图像位置。右上角工具栏提供 `−`、`+`、缩放比例、重置和关闭，缩放范围为适屏尺寸的 50%～500%。
- 放大后按住图片拖拽可以查看不同区域。双击可快速放大到 200%，已放大时双击恢复 100%。点击重置或切换图片也会恢复 100% 并居中。
- 点击圆形箭头或按 `←` / `→` 翻页，首尾停止。点击 `×`、按 `Esc` 或点击遮罩空白区域关闭，页面保留原有滚动位置，焦点回到打开预览的缩略图。

## 6. 后台任务与任务中心

| 功能 / 操作 | 状态与边界 | 主要实现 | 用例 |
| --- | --- | --- | --- |
| 全局查看任务、阶段、错误、完成笔记入口 | 已实现；汇总课程任务和助手音频任务，进度可无百分比 | `routes/task_routes.py`、`services/processing_task_service.py`、`services/agent_audio_service.py` | TASK-01 |
| 失败/中断重试、去重、重启中断识别 | 已实现；课程任务使用同一任务记录重入队；检查账号、manifest 和资源 | `services/processing_task_service.py`、`services/processing_task_runtime.py` | TASK-02、TASK-03 |
| 移除终态记录、批量清空安全终态 | 已实现；不删除笔记或产物；课程批量清空 completed/cancelled，保留 failed/interrupted 供重试 | `routes/task_routes.py`、`static/js/task_center.js` | TASK-04 |
| 活跃任务页面轮询 | 已实现；约 2 秒，隐藏页面暂停，鉴权失败停止；课次页复用任务更新事件。`waiting_retry`（412 延迟恢复）视为活跃态：继续轮询并显示倒计时与下一次自动重试序号，不提供重复重试入口 | `static/js/task_center.js`、`static/js/look_course.js`、`static/js/look_lecture_presentation.js` | TASK-05 |
| 用户主动取消正在处理的重型任务 | 未实现；状态集合虽含 cancelled，API 无运行中取消接口 | `routes/task_routes.py` | TASK-04 |

## 7. 学习助手（Voice Agent）

从全局导航打开学习助手。助手为课程查询、音频保存、笔记管理和任务处理提供对话入口，按操作调用页面共用的业务服务或路由函数，并在对话中处理范围澄清、预览和确认。

空白对话显示欢迎标题和一句提问示例。

在笔记页打开学习助手，可用文字或录音询问当前笔记、章节或选中的段落。录音转写后先回填输入框，检查并发送后才进入对话。 [章节讲解与对话上下文](05_TECHNICAL_DETAILS.md#3-对话历史上下文与临时结果)

录音时，话筒原位切换为停止图标。输入框上方显示录音计时和「取消」，停止后显示转写状态。

### 通过对话查询和操作

| 功能 / 操作 | 状态与边界 | 主要实现 | 用例 |
| --- | --- | --- | --- |
| 查询课程、课次、笔记、文件夹和课程任务 | 已实现。`search_courses` 只查当前账号已选课程，支持按条件搜索笔记和课次、查询任务列表及详情。课次支持日期、排序、数量和分页，缺少真实时间时无法判定全局最新 | `services/voice_agent_service.py:TOOLS` / `_execute` | AG-03、AG-04、AG-12、TASK-01 |
| 搜索全校开设的选课外教学班、可用学期和关注课程 | 已实现（只读）。按课程名搜索同济 Look 全校教学班，可按教师筛选并翻页；每次只查一个学期，用户说明学年季节时使用该学期，未指定时使用最新可用学期并在回答中说明，「这学期」「上学期」等无法对应具体学期的表达先澄清，只给年份时要求选择季节；教学班按 `id` 独立展示，同名课程和同一教师的多个班都不合并；用户要求未选课程时由服务端读取已选课程并作差集，匹配集超过 50 条时说明可能不完整。查询成功后服务端在回答后追加带序号的教学班列表（最多 10 条），保存的候选与该列表一致；只问数量或教师时不追加列表，也不建立候选。用户按序号、教学班 ID 或唯一教师选择时由服务端核对并立即保存焦点，只有纯选择轮次才由服务端返回确认句；「下一页」「上一页」只在整句就是翻页时继承上一轮的课程名、教师、学期、未选条件和分页位置，翻页来源与当前列表不符或已到第一页/最后一页时直接提示，模型没有真正读取该页时不会假装翻页。关注状态按教学班 ID 精确查询（包括「第二个我关注过吗」「这个教学班在我的关注列表里吗」「我收藏过它吗」「我关注了吗」这类本轮明确选择或已选教学班的省略追问），单班目标在请求开始时固定且工具参数、返回证据、最终回答共用该身份，没有已验证教学班时直接澄清且不读取账号关注列表，账号切换或失效时优先提示账号变化；关注结论由工具结果决定，教学班 ID、账号或证据类型不一致时说明暂时无法确认；教师等可验证字段由服务端作答（缺失时说明未提供），模型给出相反结论时只报告已核验结论；关注判定逐个检查承载关注词的分句，取消关注等写操作和笔记收藏不属于课程关注问题；精确关注查询只作证据、不参与候选竞争，工具调用顺序不影响交付与保存的候选；先确定关注结论再追加候选列表，读取了但没有展示的列表既不替换候选，也不改变来源、筛选条件、分页位置或焦点；笔记等其他资源读取成功时同时结束候选的展示、保存和可继承的教学班选择，读取失败则都保持不变，之后只有真正展示的新列表才能重新建立候选且不恢复已结束的选择；关注列表每页 10 条，翻页继承关键词和数量上限，同一页只读一次。切换 Look 账号或模型最终回复失败时不提交新候选，账号失效优先清除且不会由历史恢复。本阶段不查询选课外课次、不播放回放、不创建关注或处理提案 | `services/agent_course_discovery.py`、`services/voice_agent_service.py:TOOLS` / `_execute`、`services/look_service.py:search_teaching_classes`、`services/look_follow_service.py:list_follows`、`services/agent_conversation_service.py:course_context` | AG-20 |
| 查询之前列出的课次集合或整门课哪些有有效笔记正文 | 已实现。逐页核查集合，区分无笔记、未查和查询失败 | `services/voice_agent_service.py:_lecture_status_page`、`services/agent_conversation_service.py` | AG-17 |
| 核实一节课上是否提过某件事，或读取某段时间的原始转写 | 已实现。打开当前 Look 笔记或指定课次，检索已发布的原始转写；也可按回放时间窗口读取当前笔记对应课次的转写，单次默认 5 分钟、最多 10 分钟，按完整工具结果与模型请求双重预算截断。明确的时间范围读取和随后的「继续读取。」由服务端直接返回一页原文，同一对话内用服务端保存的分段游标续读（只在该页被交付后推进；笔记或转写变化后需重新指定范围）。未命中只代表关键词未找到，未读取的时间段不能当作已读 | `services/voice_agent_service.py:_execute`、`services/lecture_transcript_search.py:transcript_window`、`services/agent_conversation_service.py` | AG-19 |
| 保存当前页面音频 | 已实现。明确请求后直接入队，复用转写和一键保存流程，生成标题和标签后新建普通笔记，等待任务完成后可打开 | `services/agent_audio_service.py`、`services/agent_page_context.py` | AUD-03、AUD-04 |
| 自动分类、移动笔记 | 已实现。明确分类请求直接执行，范围限未分类普通笔记。移动到指定文件夹须确认 | `services/agent_classification_service.py`、`services/agent_action_service.py` | AG-10、AG-12、AG-13 |
| 首次处理、从头处理、重新生成、重试失败课程任务、逻辑删除 Look 笔记 | 已实现。点击确认后调用既有业务逻辑，任务入队后可查进度。重新生成复用现有转写，从头处理会重新转写 | `services/agent_action_service.py`、`services/lecture_processing_admission.py` | AG-12、AG-13、AG-18 |

### 对话与笔记协作

| 功能 / 操作 | 状态与边界 | 主要实现 | 用例 |
| --- | --- | --- | --- |
| 文字或语音问答、普通知识与自带材料解释 | 已实现。录音默认在 4 分 55 秒自动停止，识别后填入草稿，由用户主动发送。每条消息最多 6000 字符。涉及项目内资源的回答以工具查询为依据；「按这节课的讲法解释」等课堂指称问题必须读取课堂材料作答，材料不足时说明缺口并明确标注补充的通用知识 | `services/voice_agent_service.py`、`static/js/agent_panel.js`、`services/agent_voice_input_service.py` | AG-01、AG-02、AUD-05 |
| 多轮指代、候选消歧、打开笔记或课次 | 已实现。根据对话确定目标，搜索和打开分两步。导航前校验权限，未保存草稿可阻止跳转 | `services/agent_conversation_service.py`、`services/agent_resource_links.py`、`services/voice_agent_service.py` | AG-05、AG-06 |
| 概括、正文内搜索、讲解、举例与局部改写 | 已实现。可按整篇、选区、段落或章节处理，范围不明确时先澄清，生成内容先在对话中展示 | `services/agent_note_service.py`、`services/note_explanation_service.py`、`services/note_rewrite_target.py` | AG-07、AG-08 |
| 引用输入、先前回答或代码块，预览并保存处理结果 | 已实现。支持替换、插入、追加及新增 Markdown 章节。先确认内容来源和写入位置，用户点击应用或确认后才写入，保存时校验权限和版本 | `services/agent_note_edit_prepare.py`、`services/agent_note_edit_service.py`、`services/agent_action_service.py` | AG-09、AG-11、AG-12、AG-13 |
| 历史恢复、新建会话、迟到响应与错误恢复 | 已实现。同一次运行可恢复问答，退出应用后会话结束，重启后从空白问答开始 | `services/agent_conversation_service.py`、`static/js/agent_panel.js` | AG-14、AG-15 |
| 流式回答、永久聊天档案、任意系统命令、通用自主任务调度 | 未实现。助手使用受控工具 | `routes/voice_agent_routes.py`、`services/voice_agent_service.py` | AG-14、AG-16 |

工具清单、确认规则及失败语义见[技术机制第 2 节](05_TECHNICAL_DETAILS.md#2-voice-agent-工具循环和执行边界)和[第 4 节](05_TECHNICAL_DETAILS.md#4-生成预览确认与实际保存)。
