# LectureMate 功能测试用例

> 日期：2026-10-25；源码基线：`6f01e02f6888bf1774647b05316b860ef805e970`。
> 状态：当前回归索引；2026-10-29 在 `e40d551` 上增量核对 AG-12、AG-17、AG-18 的工具、提案及测试定义，本轮未执行这些业务测试。
> 2026-10-30 基于 `0e711b5` 的本轮修复更新 UI-03；新增 Chromium 用例使用模拟麦克风及 HTTP ASR，不代表实体设备或真实服务验收。
> 2026-10-31 基于 `df792bb` 的本轮修改增量更新 UI-03 的单按钮分发、取消文件与连续录音用例。
> 2026-11-21 基于 `45ce1bc` 的本轮修改新增 NOTE-13 课件截图预览用例。
> 2026-11-22 基于 `79ef136` 增量核对 NOTE-13 的缩放、拖拽、复位和响应式断言。
> 2026-11-30 基于 `a8be828` 的本轮修改更新 LOOK-07 和 TASK-02 的整学期选择、分批与重试用例。
> 2026-12-01 基于 `7ee34cd` 的增量修改更新 LOOK-03 和 LOOK-04 的笔记生成与课件发布断言。
> 2026-12-03 基于 `bc4af71` 的本轮修改更新 LOOK-07 的提纲响应校验与自动重试断言。
> 2026-12-19 基于本轮修改更新 LOOK-03/04/05/06 与 TASK-03 的处理阶段重试、运行恢复点、课件超时、并行分支及发布断言；受控数据与真实服务分开标注，真实 Bcut 未运行。
> 2026-12-15 基于 `f97184f` 的本轮修复新增 AG-07 的课程问答流程用例。
> 2026-12-15 基于 `b0633a8` 的后续修复补强课堂指称取材与补充标注用例，并同步 01 功能清单。
> 运行前遵守 [测试隔离流程](02_TEST_WORKFLOW.md)。本文件是回归清单，**不是全部用例本次通过的报告**。

## 1. 阅读约定

- 默认前置：隔离目录、合成用户 A/B、合成普通笔记 N1/N2；涉及 Look 时使用受控账号/课次及合法 manifest 夹具；除“真实服务”用例外，不调用真实 LLM/ASR/Look/keyring。
- `自动化（Mock）` 表示真实业务代码搭配受控外部边界；`自动化（Node VM）` 不等于真实浏览器；`自动化（Chromium）` 表示真实浏览器但不自动代表真实服务。
- 每条给出前置、步骤、预期、类型和已检查的断言位置。覆盖“部分”必须保留未覆盖项；未写本次执行结果的条目均待按计划执行。
- 路径均相对仓库根；测试路径后的 `::` 表示查找符号提示，不是 pytest 执行命令。例如运行版本一致性模块使用 `python -m unittest tests.test_note_consistency -v`。

## 2. 身份与配置

### AUTH-01 注册、登录、退出
- 前置：新用户；步骤：注册→登录→读取 me→退出→再访问受保护 API。
- 预期：密码不明文返回，登录后有本人身份，退出后拒绝访问。
- 类型：自动化（Mock，部分）+手动；覆盖：`tests/test_csrf_protection.py` 的退出 token 与登录/注册 CSRF 例外断言；注册→登录→me 完整身份链未确认独立自动化覆盖，需手动执行。`test_stage0.py` 直接注入 session，不能证明登录链；**并发注册没有事务安全覆盖**，见 OPS-03。

### AUTH-02 未登录页面与 API
- 前置：无 session；步骤：访问笔记页、课程页、音频/任务等受保护 API。
- 预期：页面转登录，API 401；不会读取用户业务数据。
- 类型：自动化（Mock，部分）+手动；覆盖：`tests/test_look_service.py::test_look_api_requires_a_lecturemate_session`、`tests/test_agent_voice_input.py` 和 `tests/test_artifact_routes.py` 的未登录请求断言；页面重定向及全部 API 的逐一断言未确认，需手动补查。健康检查例外不应被当作数据接口。

### AUTH-03 CSRF、跨用户与资源路径隔离
- 前置：A/B 及各自文件；步骤：A 请求 B 的 Note/任务/文件；尝试越界路径；关闭测试自动补头，用缺失/错误 token、外域 Origin 发写请求。
- 预期：按接口契约返回 401/403/404；合法本人请求通过；无外来内容泄漏。
- 类型：自动化（Mock）；覆盖：`tests/test_csrf_protection.py`、`tests/test_artifact_routes.py`、`tests/test_processing_task_service.py`；符号链接测试在 Windows 权限不足可能 Skip，不能计为通过。

### CFG-01 同济账号生命周期
- 前置条件为受控 IAM 与凭据存储。绑定账号并设为默认，重新认证后解绑，尝试访问原课程链接。先用错误密码绑定，再用正确密码绑定同一账号，重新打开原课程。
- 解绑后账号从列表移除，凭据和会话清除，原链接无课程访问权限。错误密码使账号维持解绑状态。认证成功后应复用旧账号 ID，在原课程中看到已有笔记。接口响应不含密码。
- 类型：自动化（Mock）+真实服务；覆盖：`tests/test_tongji_account_service.py`、`tests/test_tongji_account_routes.py`、`tests/test_agent_feature_integration.py::test_unbound_course_is_not_searchable_readable_or_navigable`；真实 IAM 撤权待单独验证。

### CFG-02 账号/凭据失效
- 前置：无账号、需重认证、模拟 keyring 不可用；步骤：读取课程/绑定/重新认证。
- 预期：明确错误或账号管理入口，不伪装为空课程、不暴露密码。
- 类型：自动化（Mock）+手动；覆盖：`tests/test_tongji_account_service.py`、`tests/test_tongji_account_ui.py` 的账号状态断言；真实系统凭据故障未人为制造。

### CFG-03 模型设置隔离与安全 URL
- 前置：A/B 及假的凭据存储；步骤：保存/读取设置，测试临时 Key；提交 HTTP、私网、带用户信息/query 的 URL。
- 预期：不回传 Key、不写入 JSON、不串用户；非法地址拒绝；临时测试 Key 不持久化。
- 类型：自动化（Mock）+手动；覆盖：`tests/test_llm_settings_service.py`、`tests/test_llm_settings_routes.py`、`tests/test_llm_provider.py` 的 JSON、参数、URL/DNS/redirect 断言；query/fragment 拒绝已核对源码，未确认专门自动化断言，需补手动负测。
- 2026-12-03 基于 `2415824` 核对同济校园网地址。`tests/test_llm_provider.py` 覆盖精确域名、HTTPS 443 和已确认的两个内部地址，以及额外私网记录、相似域名、IP 直连和其他协议或端口的拒绝。当前网络用真实传输匿名请求 `/v1/models` 已到达服务并收到 403 认证响应。带本人 Key 的模型列表、聊天和函数调用需另行验证。

### CFG-04 模型配置读取失败与 Chat Completions 兼容性

- 同济认证诊断（2026-12-05，基于 `157215b`）。模拟两种 403 响应，核对缺失和未知 Key 的提示能区分，并且任意上游错误文本不会回传。覆盖 `tests/test_llm_settings_routes.py::test_tongji_auth_errors_distinguish_missing_and_unknown_keys`。

- 模拟配置读取故障后发 Agent query，预期返回 503 `LLM_CONFIG_UNAVAILABLE`。
- 在模型设置页用当前地址、Key 和模型 ID 点击「测试连接」。有效文本回复应显示兼容性已验证。模拟 HTTP 200 但缺少聊天回复、Key 被拒绝，应显示未能验证并提示原因。改动地址或模型后，旧状态应清除。函数调用测试见 CFG-06。
- 2026-12-03 基于 `665b27f` 增量核对。受控覆盖见 `tests/test_agent_llm_config_failure.py`、`tests/test_llm_provider.py`、`tests/test_llm_settings_routes.py` 和 `tests/test_llm_settings_service.py`。真实服务需单独验收。

### CFG-05 获取模型列表并选择

- 2026-12-05 基于 `ce8f6f9` 核对模型服务商选项。选择 `Tongji` 后应自动填入同济 API 地址，模型栏留空供获取或手填。保存后刷新应仍选中 `Tongji`。原有 OpenAI 配置在页面中显示为 `Custom`，保留原地址和模型。

- 前置为登录账号和提供 `/models` 的受控服务。在模型设置页填地址和 Key，模型字段留空，点击「获取模型」。在同一个模型栏的下拉建议中选择模型，保存后刷新页面核对。用方向键和 Enter 验证键盘选择，用空列表和不支持列表的响应验证手动输入。
- 预期为页面只显示一个模型栏。获取成功后在栏下展开建议，输入时筛选模型 ID。选中后收起建议并填入同一栏，由用户点击「保存」后才持久化。地址变更后需要输入该地址的 Key，旧建议随地址或 Key 变更清除。函数调用能力按 CFG-06 单独验证。
- 2026-12-03 基于 `d956d59` 增量核对。接口、凭据和请求路径断言见 `tests/test_llm_settings_routes.py`、`tests/test_llm_settings_service.py` 和 `tests/test_llm_provider.py`，上游使用受控响应。
- 2026-12-03 基于 `aa44776` 增量核对单模型栏交互，使用 Chromium 和受控模型列表。

### CFG-06 函数调用兼容性

- 在模型设置页填写当前地址、Key 和模型 ID，点击「测试函数调用」。模拟模型返回符合要求的函数名和参数，再在最终回复给出该函数的合成验证码。预期页面显示已验证函数调用，设置仍由「保存」操作持久化。
- 模拟只回复文本、返回其他函数或未从结果取得验证码，预期显示失败。使用获授权的真实服务时，Voice Agent 的搜索和打开笔记等业务能力仍需实际操作验证。
- 2026-12-03 基于 `faf34f7` 增量核对。`tests/test_llm_settings_routes.py` 覆盖两轮请求、失败分支、登录和 CSRF，上游返回受控。

## 3. 音频

### AUD-01 上传与规范化
- 前置：短合法 WAV、空文件、非法扩展名、超限文件；步骤：上传并核对规范化文件与返回引用。
- 预期：16 kHz/单声道/PCM WAV、owner 目录；上传不触发 ASR；错误不残留错误引用。默认 300 秒的文件可通过时长校验，301 秒被拒绝。请求体上限为 20 MiB。
- 类型：自动化（Mock/本机 FFmpeg/Chromium）；覆盖：`tests/test_audio_service.py` 的音频规范化、`tests/test_audio_routes.py` 的上传、`tests/test_local_recording_browser.py` 的文件时长校验。

### AUD-02 转写已有音频与时长限制
- 前置：Stage2 WAV 引用和假转写服务；步骤：转写，另传异用户/无效路径/超时长音频。
- 预期：准确的 Stage2 文件进入转写，返回 TXT/SRT 及时间片；拒绝越权/超限，不重复取回放。
- 类型：自动化（Mock）+真实服务；覆盖：`tests/test_transcribe_integration.py` 的输入路径、产物、限制断言；真实 Bcut 的识别质量另测。

### AUD-03 助手音频后台保存与去重
- 前置：当前页已上传音频，假 ASR/LLM；步骤：说“保存”→轮询→重复保存/刷新后保存。
- 预期：同任务/同 Note，不自动分类；completed 后才给可读 Note；页面引用不能由模型自填路径替代。
- 类型：自动化（Mock）+自动化（Chromium）；覆盖：`tests/test_agent_audio.py`、`tests/test_agent_audio_save_intent.py`、`tests/test_agent_audio_browser.py` 的状态、Note 数量、导航断言。

### AUD-04 音频失败和恢复
- 前置：ASR/metadata/落盘分别受控失败；步骤：首次保存→明确重试；模拟任务进程态丢失。
- 预期：失败状态可诊断；转写已完成时重试不再 ASR；重启遗留 interrupted，不自动重复建 Note；journal 写失败不启动工作线程。
- 类型：自动化（Mock）；覆盖：`tests/test_agent_audio.py` 的重复 Note、保留转写、interrupted 及写失败断言。旧一键保存的默认标题降级与助手严格 metadata 要求不同。

### AUD-05 录音识别、取消与实体设备
- 前置：模拟 MediaRecorder/ASR；真实设备另授权；步骤：录音→识别→检查输入框→主动发送；取消/迟到结果/空语音/拒绝权限。
- 预期：助手默认在 295 秒自动停录，后端接受不超过 300 秒且符合上传大小限制的录音。识别只填框、不执行；取消后旧响应无效；临时音频成功失败均清理；设备拒权有可理解反馈。
- 类型：自动化（Mock/Node VM/Chromium）+手动真实设备；覆盖：`tests/test_agent_voice_input.py` 的五分钟录音和临时文件清理、`tests/test_agent_note_navigation_browser.py` 的模拟自动停录与草稿回填、`tests/agent_audio.test.js` 的普通转写与音频引用。实体麦克风需单独验证。
- 真实服务记录（2026-12-01，`720ac28`）：通过隔离 Flask 客户端以文件触发学习助手转写，验证 Bcut 短样本及接口返回字段。实体麦克风和真人复习对话仍待验收。
- 2026-12-06 隔离录音页已准备。实体麦克风、本人原话与识别草稿的对照待真人录音完成后核验。

### AUD-06 安全清理未引用音频
- 前置：共享引用、活跃任务、重试断点和未引用文件；步骤：预览→取消；再次预览→新增引用→确认；另注入非法 JSON。
- 预期：预览先于删除；确认重验，不删共享/活跃/新增引用文件；无效存储拒绝清理。
- 类型：自动化（Mock/Node VM）；覆盖：`tests/test_audio_routes.py`、`tests/audio_cleanup_ui.test.js`；跨进程锁见 `tests/test_audio_cleanup_concurrency.py`，本次不运行该多进程组。

## 4. Look 整理

### LOOK-01 课程、学期与缓存
- 前置：受控课程和缓存；步骤：读取课程→筛学期→保存选择→刷新；令远程刷新失败。
- 预期：仅可见课程，缓存读不远程重复请求；服务缓存/页面静默刷新失败保留快照，课程列表手动强刷失败显示错误；没有任意本地课程 CRUD 入口。
- 类型：自动化（Mock）+手动/真实服务；覆盖：`tests/test_look_service.py`、`tests/test_look_cache_service.py` 的缓存与隔离断言；UI 完整人工流程需另测。

### LOOK-02 课次加载、日期与网络降级
- 前置：课次含真实日期/无日期、缓存命中/未命中；步骤：打开课程并刷新，模拟某请求失败。
- 预期：月内节次与日期分开；不猜“最近”；已有行保留；初始渲染不调用动态重型结果扫描。
- 类型：自动化（Mock/Node VM）；覆盖：`tests/test_look_service.py`、`tests/test_navigation_templates.py::test_look_bootstrap_reads_only_metadata_cache_not_dynamic_snapshots`、`tests/look_course_polling.test.js`。另 `tests/test_navigation_templates.py::test_look_course_cache_hit_and_miss_render_in_desktop_and_mobile_browser` 覆盖 Chromium 缓存命中/未命中布局，不代表本例所有错误场景均有浏览器覆盖。

### LOOK-03 课次后台生成与发布
- 前置：合法课次、假 ASR/LLM；步骤：process→观察阶段→读任务、manifest、Note 与产物；并发再启动同课次。
- 预期：活跃任务去重；只有完整有效 generation 发布；旧结果不因新失败消失。
- 类型：自动化（Mock）；覆盖：`tests/test_lecture_processing_service.py`、`tests/test_lecture_pipeline.py`、`tests/test_lecture_pipeline_parallel.py`、`tests/test_processing_task_service.py`、`tests/test_lecture_failure_recovery.py`。
- 2026-12-19 受控并发断言：课件下载与音频提取/转写重叠；慢课件超过等待预算时笔记/分析仍成功，状态为 `timed_out`，线程结束后不向正式 `slides/` 补写；通知与正文并行，概览等待正文完成。覆盖 `tests/test_lecture_pipeline_parallel.py`。
- 受控耗时对比（相同 mock 延迟：回放 0.05s、音频提取 0.15s、ASR 0.15s、课件 0.4s、正文 0.2s、概览 0.2s、通知 0.2s；各 3 次取中位数）：改动前 `fe3d1f5`「开始处理→转写文件落盘」约 0.370s、「开始处理→Note 同步（受控替身）且 manifest 发布完成」约 1.415s；改动后分别约 0.371s 和 0.810s。正常转写路径未测得提速；发布时间缩短来自课件与转写重叠、通知与正文并行及概览等待正文。以上为受控 mock 数据，不是真实服务耗时。
- 正文生成约束（Mock）。模型输入只有时间线和转写，提示词要求省略按时间查阅课件的提示并保留知识内容。覆盖 `tests/test_note_detail_markdown_rendering.py::test_lecture_note_prompt_omits_slide_reference_hints`。
- 正文请求超时（受控 HTTP 传输）。核对课次笔记正文读取超时为 75 秒，连接、写入、连接池和笔记改写读取超时仍为 30 秒。正文请求不覆盖服务端的思考设置。覆盖 `tests/test_llm_provider.py::test_lecture_notes_extend_only_the_model_read_timeout`。

### LOOK-04 regenerate 复用已发布输入
- 前置：有效 active_result、转写/时间线/可选课件；步骤：请求 regenerate，再测试输入缺失/变更/笔记已删除。
- 预期：不调回放/ASR；缺失或身份变化拒绝；生成失败保留旧发布结果，不暗中复活删除状态。
- 类型：自动化（Mock）；覆盖：`tests/test_processing_task_service.py::test_regenerate_requires_published_inputs_and_does_not_restore_deleted_note`、`tests/test_agent_regeneration.py`、`tests/test_lecture_processing_service.py`。
- 有课件时，检查生成器实参为转写和时间线，同时核对新发布结果中的截图文件和索引记录。覆盖 `tests/test_lecture_processing_service.py::test_regenerate_seeds_only_inputs_runs_llm_and_preserves_old_generation`。

### LOOK-05 reprocess 重跑与失败
- 前置：已有成功结果；步骤：确认重新处理→受控回放/ASR→故障→重试。
- 预期：operation 保留，新运行从回放开始；重试同一次失败运行优先复用已校验音频或远端 `task_id`，不重复提取/上传/建任务；新结果未成功不覆盖旧 generation/Note。显式发起新的主动重新处理仍创建新运行，不继承旧恢复点。
- 类型：自动化（Mock）+真实服务；覆盖：`tests/test_lecture_pipeline.py`、`tests/test_lecture_failure_recovery.py` 的 operation、ASR 错误及旧结果断言、`tests/test_bcut_asr_service.py` 的阶段重试/未知提交/恢复断言、`tests/test_lecture_processing_service.py::test_reprocess_retry_reuses_same_run_recovery_but_active_reprocess_starts_fresh`、`tests/test_lecture_recovery_integration.py`；真实全链与真实 Bcut 上传本次未执行。

### LOOK-06 课堂概览、通知与分支失败
- 前置：合成 notes/带 segment IDs 的转写；步骤：提取概览和通知，注入空通知、坏 schema、证据不符、单分支失败。
- 预期：合法空通知保留为空；无证据不能编作业/日期；通知与正文并行且各自成功结果可复用，失败状态不冒充成功，分支写入互不覆盖。
- 类型：自动化（Mock）+真实服务内容评估；覆盖：`tests/test_lecture_analysis_service.py`、`tests/test_lecture_analysis_business.py`、`tests/test_lecture_pipeline.py`、`tests/test_lecture_pipeline_parallel.py`；规则验证不能代替真实语义评阅。

### LOOK-07 生成跨课次复习提纲

- 打开已发布提纲，点击「导出」，核对 Markdown 文件名、提纲标题、课程名、正文与来源笔记列表，确认条目引用编号和来源状态与页面一致。无已发布提纲时，导出按钮应禁用。
- 课程页状态缓存：首次进入时延迟提纲读取，确认课次状态留空且页面无加载提示；响应后显示「缺笔记」「可加入」等状态。再次打开同一教学班时，确认已知状态先显示，最新响应返回后更新；切换账号或教学班时核对状态独立。
- 分别打开有提纲和无提纲的课程，核对「查看提纲」在两种情况下均可见，无提纲时禁用。两种情况下均显示确认过的课次计数。延迟后台响应并重新打开课程，核对查看按钮、生成或更新文案和计数先按缓存显示；首次无缓存时计数留空。

- 2026-12-06，基于 `413db5d` 验收独立阅读与目录精简。使用隔离 Note 库、受控 Look 和模型，在 390 像素 Chromium 用键盘从课程页打开「查看提纲」，刷新读回，返回原课程，并按编号打开原笔记。覆盖归纳中、失败和中断时的旧版读取、重试后读回新版、来源更新提示与失效链接。接口验证登录与账号权限，核对提纲随 Note 持久化，以及正常笔记发布后继续可读。归纳测试覆盖同名合并、来源去重、超长条目、多行与公式输出的拒绝及无效证据 ID。
- 真实模型内容验收复用线性代数 B 七节冻结 Markdown 与提取检查点，在隔离数据中绑定样本笔记版本，走 POST、Worker 和 GET。读回版本 1，共 4 个主题、22 条。实际「行列式」下有「定义与排列」「基本性质」「按行列展开」「行列变换与化三角」「常见特殊行列式」「代数余子式求和」。逐条核对正文为目录名称，具体判据、公式和例题见来源。此轮使用复用检查点的真实归纳和受控 Look 元数据。
- 2026-12-15，基于 `da55a23` 加当前修改：修正本用例的过期断言。`c566620` 起课程页在提纲任务完成后隐藏进度条，原断言仍等待“提纲任务已完成 · 已完成 2/2 批”。现改为等待进度区清空并以“已纳入 8 节”确认发布完成；`python -m unittest tests.test_course_review_outline` 36 项通过，含“失败 → 中断 → 重试恢复”的浏览器用例。

以下记录对应此前的提纲版本与注明的验收基线。

- 2026-12-05，基于 `3babcad` 修复官方 `deepseek-flash` 的默认截断。先只关闭提取的思考模式，四节提取均以 `stop` 完成，默认归纳触发客户端读超时。同一归纳输入的两次诊断仅延长客户端等待，服务均返回 `length`，8,192 输出 token 中推理分别占 8,192 和 7,923。两次都保留检查点，GET 仍为版本 0。
- 分别对两阶段启用选项后，从空隔离数据根使用四节计算机视觉原笔记和 Look 快照，经正常 POST、Worker 和 GET 发布版本 1。请求参数由产品代码生成。四次提取及一次归纳均以 `stop` 完成。第 36 行单独入库，Chromium 启用补显时显示一条且出处可打开，刷新无重复，关闭开关后正文可读。受控回归检查两阶段实际请求参数、其他端点和通用调用的隔离，以及截断时的检查点和发布保护。
- `python -m unittest tests.test_course_review_outline tests.test_processing_task_service tests.test_llm_provider -v` 通过 74 项。

- 2026-12-05，基于 `45e43c1` 验收坐标单位的常规提取。空隔离数据根使用计算机视觉四节原笔记及 Look 快照，经 POST、Worker 和 GET 生成版本 1，未导入实验检查点。第 36 行有独立请求片段 ID，模型未选择该片段，后端仍确定性写入并发布该证据。正文的平行轴和倾斜轴两组换算均引用匹配公式，390 像素 Chromium 默认补显一次，刷新无重复，出处链接可打开原笔记，关闭开关后同一正文仍可读。
- 真实模型使用已配置的 `deepseek-flash`。服务默认思考模式在首课耗尽 4,096 token，返回 `length`，未落盘。完整验收仅在隔离请求关闭思考后通过，执行四次提取和一次归纳，保持原输出上限。此轮检验常规提取至页面，下面的旧回包验收检验独立证据已存在时的读端行为。
- Python 提纲与后台任务回归通过 62 项，含独立切段、重复与歧义位置、公式和多步骤例题保留、同版本检查点复用。

- 2026-12-05，基于 `75c89b0` 做坐标单位补显的受控课程页验收。用计算机视觉四份冻结回包与四节已发布笔记，开启 `LOOK_REVIEW_COORDINATE_UNITS=1` 后通过正常 GET 和 390 像素 Chromium 页面读回。四份均在首次匹配的坐标转换旁显示一次，独立来源可打开对应课次的原笔记，提示标注第 36 行。刷新无重复，笔记版本变化后补显消失，已发布正文及其引用和版本继续可读。受控反例覆盖只有一条等式、相似符号对应不同对象及正文已有同义单位。匹配规则回归还覆盖来源归属、精确摘录的唯一性和两个变体去重。
- 单独核对同版本的常规提取检查点及现行切段。已保存带条件的换算公式，第 36 行被切在四行片段内，常规检查点未提供独立单位定义。四份受控回放使用实验补提证据，回放期间模型调用为零。该结论覆盖本课程的冻结笔记，实时 Look 与常规生成的跨课程覆盖留待单独验证。
- 本轮 Python 提纲与后台任务回归通过 60 项，`node --test tests/look_course_polling.test.js` 通过 47 项。

- 2026-12-05，基于 `b6d5211` 的上线前验收通过实时 Look TLS、令牌、课程与课次读取。线性代数 B 七节样本全部可选，隔离 POST 返回 202，Worker 发布后 GET 读回版本 1。同一冻结归纳输入复跑三次，四阶两步均保留，附加五阶歧义均未进入正文，全部内容标准通过 1/3。

- 2026-12-05，基于 `8d30cdd` 补验归纳提示。复用相同 7 节的 5＋2 检查点，三个独立任务各归纳一次。最终样本经 GET 读回版本 1，7 段冻结例题和关键条件继续通过，补齐乘积求逆的前提。附加五阶例仍有行列指代歧义，其他运行也观察到例题覆盖波动。指定 Python 回归 67 项通过。本次使用 Look 快照，实时 TLS 和登录沿用既有记录。

- 2026-12-05，基于 `16edbf6` 复验线性代数 B。用冻结检查点确认原文例题可进入归纳请求，单独重提秩和参数系统两节。最终通过课程 POST 与 Worker 复用 7 节有效检查点，走 5＋2 批次，调用真实模型一次归纳，GET 读回版本 1。逐条回查的 7 段例题、三条方阵行列式性质、同阶条件、展开路径和参数系统判据均通过。扩查的乘积求逆前提和附加五阶例题的行列指代仍有缺口。本轮使用 Look 快照，实时 TLS 与登录未复验。
- 程序回归 `python -m unittest tests.test_course_review_outline tests.test_processing_task_service tests.test_llm_provider -v` 共通过 67 项。新增断言核对例题定位摘录进入归纳、通用秩判据与方阵判据分开，以及请求短编号还原为稳定证据 ID。

- 通过课程入口选择待提取的课次，后台每 5 节按授课顺序分批，再归纳整门课。验证 202 入队、缺笔记不送模型、证据绑定当前课程与笔记版本、合并要点保留多个来源。登录、CSRF、课程及账号权限、重复提交和入队失败回滚沿用原入口验证。
- 更新来源笔记后检查旧提纲状态，再重新选入。有效空提取应撤回旧证据，仍有效的证据可用于同一轮归纳。全课证据为空时发布空提纲。抽取格式错误、归纳失败、超输入预算、缺失或无效引用、笔记变化和课程版本冲突均拒绝发布。重试复用与已发布笔记版本匹配的提取结果。
- 2026-12-04，第二版第 3 步以 `2cd664e` 为开发基线。选 7 份模拟笔记，核对实际提取顺序和 5+2 分批。第二批中断或检查点写入失败时，已完成数维持 1/2，上一版仍可读。重试复用第一批，只重新提取第二批并发布一次。
- 两批完成后的归纳失败保留提取检查点。重试笔记未变化的任务时只调用归纳模型。另用单批模拟归纳超出输入预算，验证重试复用已保存的提取结果。模拟提纲落盘后、任务状态写入前重启，任务补齐为完成，模型调用次数与版本号不再增加。
- 归纳时变更本轮撤回证据所依据的笔记，任务列出对应课次并拒绝发布。重试只重提变化课次，空结果撤回旧证据。课程提纲版本冲突时保留已发布版本，任务列出需重新选择的课次。核对模型调用次数、重跑批次、发布次数、版本号和读回结果。`python -m unittest tests.test_course_review_outline tests.test_processing_task_service -v` 共通过 52 项，含已有的单批 Chromium 回归。
- 2026-12-04，第二版第 4 步以 `1f74fd3` 为基线。本地 Chromium 使用模拟 Look、模拟模型和隔离数据，提交 7 节走 5＋2 两批。课程页和任务中心均显示提取及归纳阶段。刷新、归纳失败及模拟中断时上一版仍可读，重试只重做归纳，刷新后显示新正文及覆盖。
- 在 390 像素窄屏用空格和回车操作出处展开。核对一条要点的两节课分别显示原文、例题和易错点，来源更新时提示需重新纳入，发布后读回新版出处并打开原笔记。来源不可用时保留摘录与提示，笔记链接隐藏。
- 程序回归中，`python -m unittest tests.test_course_review_outline tests.test_processing_task_service -v` 通过 52 项，`node --test tests/look_course_polling.test.js tests/task_center_ui.test.js` 通过 70 项。
- 2026-12-04，基于 `46208f1` 修复真实提取阻塞。指定 Python 组合回归 66 项通过，含片段 ID 范围、改写拒绝和服务端截断保护。线性代数 B 7 节使用真实笔记、真实模型与 Look 快照，通过课程 POST 和 Worker 完成两批及一次全课归纳，GET 读回版本 1。三条方阵行列式性质和展开路径通过人工核对，部分冻结例题、条件和正文精简仍有缺口。
- 上一轮真实课程内容验收受阻。线性代数 B 的实时 Look 路径遇到不可选课次、TLS 和会话令牌错误。用本地真实 Look 元数据快照筛出 7 节、计划 5＋2，隔离后经课程入口送项目配置的 `deepseek-chat`。首次提取摘录校验失败。重新提交和重试共 4 次提取，每次输入为 14,068 或 15,125 字节，模型共耗时 46.758 秒。第二节两次返回不完整结果，0/2 批落盘，归纳未运行，隔离提纲仍为版本 0。跨批重复、条件、例题复盘及正文引用的语义核对待完成。
- 以下为第二版第 2 步的内容与页面基线。受控模型用例固定「转置不变」合并样例和两种乘积结论的适用条件。Chromium 从两节课生成提纲，刷新后加入第三节，核对归纳失败时旧稿仍可读、手动重试后读回新版本，以及来源链接打开原笔记。
- 2026-12-04，第二版第 2 步基于 `1827a0e` 的增量验证。`python -m unittest tests.test_course_review_outline -v` 通过 18 项，`python -m unittest tests.test_processing_task_service tests.test_llm_provider -v` 通过 41 项，`node --test tests/look_course_polling.test.js tests/task_center_ui.test.js` 通过 70 项。使用模拟 Look、模拟模型和隔离笔记数据，浏览器链路在本地 Chromium 运行。
- 冻结内容基准为线性代数 B 第三轮人工审校后的归属表及正文。用 5 份冻结笔记、17 条证据作模型回放，映射正文到本轮证据 ID，确认 9 个主题、28 条正文、37 次引用可读回，17 条证据均可解析到对应课次和 Note，7 段原笔记例题均可回查。逐项核对 P12–P14 的转置不变、整阵数乘和同阶方阵乘积各主讲一次，P15–P18 从余子式、补符号、按行列展开连到选零最多的行列及造零降阶；列展开仍以文字说明。核对 P05、P08、P16、P18、P19、P23、P27 在原笔记可找到对应数值、操作或模板。
- 上述回放证明程序可处理这份已审校的候选结果。第 4 步的独立验收见本用例上方。 [当前实现合同](05_TECHNICAL_DETAILS.md#64-跨课次复习提纲)
- 第一版历史验证，2026-12-01 的源码基线为 `720ac28`，182 项相关 Python 回归与 150 项 JavaScript 测试通过。提纲生成使用受控 Look、模型和隔离数据。

### LOOK-08 在应用内观看课堂回放

- 前置：使用包含有回放和无回放课次的 Look 课程。打开课程页，确认有回放的课次可以点击「观看回放」，无回放的课次在同一操作位显示灰色、不可点击的「观看回放」。进入可用回放后播放、暂停、跳到中后段，再返回课程页。单独访问带 `?t=90.5` 的回放页，核对加载完成后停在 90.5 秒。
- 切换账号或用另一用户访问原链接，核对回放始终按链接中的账号取流。未登录、未拥有该账号、失去课程权限、课次下架时均无法取得媒体地址。模拟媒体请求失败，点击「重试」获取新地址并恢复位置。遇到 HLS 时可打开 Look 官网。
- 字幕：在一节已发布转写的真实课次打开「课堂字幕」，核对开头、中段、后段与老师发言对齐；检查默认关闭、开关、暂停、拖动和带 `?t=` 直接打开后显示对应字幕。无已发布转写或字幕请求失败时，应只提示字幕不可用，视频仍可播放。网页版与 Electron 分别验收，记录是否使用正式桌面包。
- 通知回看：对照同课次笔记，核对标题、摘要与已有的截止时间。分类标签仅在回放页可见。确认通知来自链接所指账号、课程和课次。
- 点两个通知的录像时间，确认在同页跳至发言前 3 秒（最早为 0 秒），原有播放/暂停与字幕开关状态不变。用一节真实课确认到达标注位置后能听到老师原话。缺失时间只显示正文，录像时间不当作截止时间。无已发布笔记、空列表或通知失败时，原视频应继续播放。
- 课件同步：桌面和 390px 窄屏均按视频、课件、课堂通知的顺序单列显示。选有课件的真实回放，对照开头、中段、后段的录像画面和已发布快照，连续播放跨过至少两次换页。拖动、带 `?t=` 打开及点击通知都应显示不晚于当前位置的最近快照。回到首张之前应提示「课件尚未出现」，此时可以点「下一页」浏览。无已发布快照时检查空状态。
- 手动翻阅：用「上一页」和「下一页」沿课件索引浏览，检查页码与首尾按钮。继续播放、拖动进度条或点击通知时，课件应停在选中的页。点「回到视频进度」后显示录像此刻对应的快照，并随之后的播放继续切换。验证没有可靠时间的快照仍可手动查看，全部无可靠时间时从第一页开始手动浏览。
- 自动化覆盖：`tests/test_slide_service.py`、`tests/look_replay_slides.test.js`、`tests/test_look_replay_captions.py`（已发布字幕、通知、课件的读取、身份隔离、与笔记 API 一致）、`tests/test_look_service.py` 的 `test_replay_*`、`tests/look_course_polling.test.js`、`tests/look_replay.test.js` 和 `tests/notification_display.test.js`。实现边界见[课堂原视频回放](05_TECHNICAL_DETAILS.md#65-课堂原视频回放)。

### LOOK-09 查找选课外的课程

- 用包含当前课次和已不再列出的课次笔记的教学班验证课程页。当前课次的笔记从该行打开，其余已发布笔记从「未列出的课次笔记」打开。已删除笔记应从该区消失，切换账号后只能看到该账号的笔记。异步状态响应晚于课次列表的分支由 `tests/look_course_polling.test.js` 覆盖。
- 学期缓存：首次打开时请求学期列表；成功加载后，在缓存有效期内刷新，应直接显示学期选项且不发起学期列表请求。切换到无缓存的账号或缓存过期后刷新，应重新加载学期。提交搜索时仍须通过服务端的实时学期校验。
- 2026-12-12 布局核对：搜索按钮与三个筛选控件在桌面宽度同行，结果不显示列头，教师和教学班 ID 合并为「教师 · ID」。标题沿用现有课程行字号，查看课次使用主按钮，关注和取消关注使用普通按钮。320、768、1024、1440px 下表单和列表无横向溢出。
- 前置：LectureMate 已登录并绑定当前同济账号。在「同济 Look」输入课程名后提交，结果应出现在当前页面，不打开新标签页或 Look 窗口。进入页面时先读取当前账号可用的学期，学期下拉不提供「全部学期」，默认选中最新学期；每次搜索必须选定一个学期，未加载完成时提交应提示等待而不是发起无学期请求。每个教学班单独一条结果：同一门课同一老师在不同学期或不同教学班都不会合并，结果标题显示教学班总数，每条显示课程名、老师、教学班稳定标识（`course_id`）和班名（如有）；切换学期后只显示所选学期；教师缺失不与其他班合并。空白课程名不发请求并给出提示。
- 用教师、学期筛选后重新搜索，翻到第 2 页，核对教学班不重复、不丢失（同一教学班即使落在不同上游页也只出现一次；某页结果全部不可进入课次目录时仍继续读后续页）。切换学期后应使用上一次已提交的课程名和教师从第 1 页重搜，且只显示所选学期；快速连续提交两个不同课程名时，较慢的旧响应不得覆盖最新结果。无结果、请求失败、未绑定账号和需要重新认证分别显示对应提示；认证问题提供同济账号管理入口。上游页数或读取时间超过读取上限时，分页标签显示已读页范围，状态提示说明「已读取 N 页」，而不是把不完整结果当成完整结果。若所选学期已不在当前账号的学期列表中，页面应提示并改为最新可用学期、从第 1 页重搜；旧链接或书签携带学期代码时先映射到当前 id，不视为失效；学期列表首次读取失败时，再次提交应重试读取。
- 2026-12-12 会话内保留搜索：搜索后点「查看课次」进入教学班，再用「← 返回课程列表」或浏览器返回 `/look` 时，表单应仍是原课程名、教师和学期，结果仍是离开前那一页（含页码与提示），页面回到原滚动位置，且恢复本身不请求 `/api/look/search/courses`；刷新 `/look` 同样恢复。页面先读取学期列表确认当前 Look 账号再显示缓存结果：学期列表未返回、读取失败或新账号没有可用学期时，不得出现上一个账号的结果行；切换账号后再打开 `/look`，应提示已清空上次搜索结果，已输入条件仍可用于重新搜索；快照中的学期已不可用时改为最新学期从第 1 页重搜。把课程名删空后，结果和分页清空，快照删除，地址栏的 `title`/`teacher`/`term`/`page` 被移除，再返回或刷新都不恢复；教师输入保持不变。后端重启后（页面 `data-look-runtime` 变化）旧快照不再恢复。带 `title` 参数的链接优先于已保存的搜索。
- 每条搜索结果的「查看课次」直接打开 `/look/courses/<course_id>?account=<account_id>`；同一老师同一课程的不同教学班分别成行，正常流程不再进入分组页，也没有展开操作。旧 `/look/search/groups/<group_key>?title=&teacher=&term=&snapshot=&page=` 仅作为旧地址保留，打开后仍按学期分组显示每个教学班的课次，教学班标题显示课程编号和稳定 ID（示例格式为「教学班 A001（ID 90001）」），课次包括日期、节次和回放状态（可回放、暂未提供录像、回放生成中、回放状态待确认）。旧分组页不请求任何回放地址；单个教学班读取失败只在该班下提示并可「刷新课次」重试，其他班仍可浏览。教学班超过一页时显示「加载更多教学班」，加载后已显示的班级不消失且不重复。切换同济账号或超过有效期后打开旧分组链接应提示链接失效并要求重新搜索：已列出的班级被清空，「刷新课次」和「加载更多」停用，只保留「返回重新搜索」，且不会再向同一链接发请求。搜索回放默认开启；把 `LOOK_SEARCH_REPLAY_ENABLED` 设为 `false` 后，分组页和共享课次页都不显示「观看回放」，只提示「搜索回放待授权开放」。
- 2026-12-10 共用课次页与关注：直接进入 `/look/courses/<course_id>` 后，搜索来源与「我的课程」共用同一课次列表和五个操作位（观看回放、查看笔记、删除/恢复笔记、重新生成笔记、开始/重新处理）。未选教学班由后端用 Look 搜索目录实时解析；观看回放遵守 `LOOK_SEARCH_REPLAY_ENABLED`，课外处理遵守独立的 `LOOK_SEARCH_PROCESSING_ENABLED`（默认开启，测试固定关闭以验证拒绝）。关闭处理开关时，网页处理/重新处理、回放转 WAV、重试和后台执行也会重新拒绝；查看、恢复和重新生成已有笔记仍可用，课程提纲可基于该账号已有课堂笔记读取和生成。2026-12-12 搜索结果行点「关注」后，核对「关注课程」数量、教师、学期与教学班 ID，在关注区取消后确认搜索行恢复「关注」。关注操作集中在课程列表页；`/look` 的「关注课程」区只显示当前账号的关注，空列表不占位，取消关注不删除已有笔记。在「我的笔记 → 课堂笔记」中，笔记按 `account_id + course_id` 分组，显示课程名与教学班稳定 ID，同名不同班不合并，并提供带原账号的「查看教学班」回链；账号不属于当前用户时页面拒绝打开。
- 自动化覆盖（2026-12-12）：`tests/test_look_follow_service.py`（关注按用户和账号隔离、重复关注保留首次时间并刷新元数据、非法 ID 拒绝）、`tests/test_look_search.py` 的共用页/关注/权限用例（搜索结果按教学班直达、学期列表按最新排序、单学期搜索与跨学期隔离、缺少或失效学期拒绝、搜索来源课次目录返回 `source=search`、共用页不显示关注入口、课外处理开关独立于回放开关（默认开启，用例固定关闭以验证拒绝）、课程列表不可读时拒绝处理、重试和 worker 重新检查处理权限、搜索来源可读取同账号笔记提纲、回放资源固定页面账号、提纲读取使用缓存而提交/worker 实时核验、带账号页面与课次/结果读取、关注列表增删与非法 JSON）、`tests/look_search.test.js`（无「全部学期」、默认最新学期、每个教学班独立结果、同课同师不同班分开、没有分组页或展开按钮、账号切换重载学期、学期消失改最新、旧链接学期代码映射、失效学期回第 1 页并提示、学期列表迟到响应、首次加载失败重试、从教学班返回恢复已保存搜索页且不重新请求、删空课程名删除快照、跨账号快照不恢复、快照学期失效回第 1 页、链接优先于快照、账号确认前不显示缓存结果、删空课程名清除结果与快照、清空后移除地址参数、重启后不恢复快照）、`tests/look_course_polling.test.js`（搜索来源课次页保留笔记、回放和提纲操作）、`tests/note_course_grouping.test.js`（课堂笔记按账号与教学班分组、回链携带原账号、混合列表保持平铺）。
- 点某课次的「观看回放」才请求该课次回放（默认开启；发布开关关闭时返回 `LOOK_SEARCH_REPLAY_DISABLED`，不读取课次目录、不解析媒体）。开启后解析媒体地址；2026-12-09 起暂时移除 403 选听设计，不再读取 `study-auth` 或返回 `LOOK_ENROLL_REQUIRED`（403）选听响应，受限课次不再返回「需要申请选听」，取不到媒体地址时返回 `LOOK_REPLAY_UNAVAILABLE`（409）「暂无可用回放」。返回后「← 返回课程课次」应回到同一课程组、同一快照和同一筛选条件；从共享课次页打开的回放应回到 `/look/courses/<course_id>?account=<account_id>`，并让播放器资源请求也使用同一账号；从课程组「← 返回课程搜索」应回到 `/look` 并恢复原课程名、教师、学期和页码，自动重跑同一次搜索；若原学期已不在返回的选项里，则改为最新可用学期从第 1 页重搜。未选教学班也应能读到目录；上游元数据不足时显示「回放状态待确认」，该类课次当前不提供应用内观看入口，需在 Look 官网确认。
- 样本一使用一门有可播放 HTTPS MP4 回放的授权课程。在 LectureMate 内播放、暂停并拖动，确认这些操作正常完成。
- 样本二使用一节当前账号无法观看的课次。确认页面按媒体解析结果提示暂无可用回放。2026-12-09 的 403 分支暂时移除了旧「需要申请选听」提示，待权限设计重新确定后复核。
- 搜索来源的回放页不应渲染字幕、课件和课堂通知；遇到 HLS 显示格式提示并保留官方入口。媒体签名和 Cookie 不得出现在页面提示或日志中。
- 2026-12-09 真实会话验收（当日源码，Edge/Playwright 无头浏览器，390px 以上视口）。教师与学期筛选后，同一教师的多个教学班分别显示，所选班的课次和节次可读。一个受限课次返回 LOOK_ENROLL_REQUIRED，页面提供 Look 官网入口，未发起媒体请求。另一个可访问课次返回 HTTPS MP4 和 HTTP 206，播放、暂停及拖动成功。教师筛选结果包含近似姓名，应用按上游结果展示。该轮记录的 LOOK_ENROLL_REQUIRED 行为已于同日暂时移除。
- 自动化覆盖：`tests/test_look_search.py`（搜索结果归一、学期列表按最新排序、学期 id/代码分离、单学期约束与跨学期隔离、缺少或失效学期拒绝、跨上游页去重、过滤空页继续读取、同名不同老师与缺教师独立成行、名称空白归一、按教学班分页、读取页数上限与时间预算、身份读取共用预算、响应体超时按超时保留已读页、连接拒绝仍按请求失败处理、读取超时保留已读页、首屏超时仍报错、筛选参数、快照按用户/账号绑定与过期、整批写入不超上限、超出容量的整批被拒绝且旧快照仍可读、旧快照分组逐页读取与单班失败隔离、教学班分页与 `has_more`、目录页时间预算与超时停读、过期或跨账号分组链接拒绝、跨组快照拒绝、登录失效向上传递、无归属教学班目录、单个教学班搜索页同样受发布开关约束、回放发布开关关闭/开启、媒体 URL 控制字符校验、解析失败不按归属推断、后备接口业务失败不交付媒体、分组页与回放返回链接；旧 `study-auth` 权限拒绝、`LOOK_ENROLL_REQUIRED` 与选听入口用例已随 403 分支清理，待重新设计时补充）、`tests/look_search.test.js`（空白输入、无「全部学期」、默认最新学期、每个教学班独立结果、分页、过滤空页仍可翻页、重新认证反馈、旧响应丢弃、空结果与失败、账号切换重载学期、学期消失改最新、筛选沿用已提交条件、从链接恢复搜索、旧链接学期代码映射、恢复的学期失效时回第 1 页并提示、学期列表迟到响应、首次加载失败重试、截断结果不误报无结果）、`tests/look_search_group.test.js`（学期与教学班分组、回放链接携带快照条件、单班失败隔离、空课次提示、过期分组、过期后清空目录且不再重试、返回重新搜索沿用已提交筛选与页码、加载更多遇到过期快照时清空目录、重新认证入口、刷新重读、截断提示、加载更多教学班、加载更多未读到班级时的说明、回放发布开关关闭时不出入口、未确认回放状态文案）、`tests/look_course_polling.test.js`（搜索教学班目录在开关关闭时不渲染回放入口且保留状态文案，「我的课程」回放不受影响）、`tests/test_navigation_templates.py::test_look_search_renders_results_in_the_current_page`（受控 Chromium 页面内教学班结果、空白输入不发请求、默认最新学期、搜索请求携带学期、筛选参数）、`::test_look_search_group_page_lists_classes_without_loading_replays`（受控 Chromium 目录页零回放请求、快照参数、默认开关下只渲染入口不请求媒体）、`::test_an_expired_catalog_returns_to_the_filtered_search`（受控 Chromium：首屏后「加载更多」返回 410 时清空班级并停用控件，点击「返回重新搜索」回到带原筛选与页码的搜索页，并确认按原条件重新发起搜索、不携带旧令牌、不再请求旧快照）、`::test_clicking_a_lecture_requests_only_that_replay`（开关打开后点击课次只请求该课次回放；实际点击「← 返回课程课次」并刷新仍按同一快照读取，点击「← 返回课程搜索」恢复原课程名、教师、学期与页码）、`tests/look_search_classes.test.js`（结果行显示教学班 ID、学期下拉显示短名称、没有「全部学期」）、`tests/look_replay.test.js` 的 `media_type` 用例（响应类型优先于 URL 后缀、未知格式保留官方入口）、`tests/test_look_search.py` 的媒体类型探测与默认开关用例（探测只发往 Look 源站的主机与端口且不跟随重定向、错误响应不决定格式、无后缀地址让位于备用接口的媒体文件、无后缀媒体地址仅用于搜索回放、探测未确认格式时接口返回可重试的 409）。实现边界见[Look 课程搜索与选课外教学班](05_TECHNICAL_DETAILS.md#66-look-课程搜索与选课外教学班)。
- 真实 Look 搜索、教师/学期筛选、教学班目录和回放权限已于 2026-12-09 用有效会话验收，结果见上；其中 403 选听分支随后暂时移除，相关旧用例已清理。仍待：真实 HLS 样本、权限设计重新确定后的受限课次复验、打包 Electron 默认配置，以及 Look/IAM 的 CAS 登录端点偶发无响应（本轮等待后恢复）。同日定向验证：Look 相关 Node 套件 113 项、Python 套件 142 项（含 38 个子测试）通过（该轮早于 403 分支移除）；真实闭环使用 Edge/Playwright 无头浏览器，不等同于安装包验收。

### LOOK-10 桌面端识别和保存 Look MP4

- 在桌面 Look 窗口用授权官网会话打开一节有 HTTPS MP4 回放的课程。播放后核对窗口显示已识别 MP4、媒体时长、HTTP 206 和响应次数。拖动并观察新增分段响应归入同一段视频。
- 用有保存许可的 MP4 或支持 Range 的受控视频从同一入口播放。选「Look → 保存已获许可的 MP4…」，完成后选「打开本地文件」。核对完整时长和跳转。保存发起独立的完整请求；Chromium 下载项中断时在同一会话重试完整 GET，若完整响应、文件头或字节数校验失败，目标位置没有新文件。
- 打开显示「申请选听」的课次，确认 Look 保留原申请入口，窗口不把预览或受限媒体当成可保存录像。自动化覆盖见 `tests/look_desktop_media.test.js`。
- 2026-12-09 开发态 Electron 31.7.7 真实 Look 捕获。播放后窗口显示已识别 MP4、时长和 HTTP 206。拖动后同一媒体归并为 2 次响应，返回 video/mp4 和 Content-Range。该课次的录像保存许可尚未确认，本轮没有保存录像。
- 2026-12-09 受控完整保存：用支持 Range 的 12 秒 MP4 走同一窗口和菜单，先归并起点 0 和 65536 的两次 `206`，再保存为 `outputs/look-capture-acceptance/look-replay-verified-2026-12-09.mp4`。文件 460089 字节，SHA-256 与源文件一致；FFprobe 为 12.000 秒 H.264/AAC；本地播放跳转到 8.885 秒并播放 217 帧。该轮 Chromium 下载项在当前执行环境被中断，保存由同会话完整 GET 回退完成。执行环境为开发态 Electron，使用独立 userData 并关闭 Chromium 沙箱和 GPU；安装包默认配置仍未复验。
- 2026-12-09 受限页面：受控「申请选听」页仍显示申请文案，窗口不识别、保存提示先播放有权观看的课次；真实受限样本本轮未复现（当前账号查询到的样本返回可播放地址），回放路由的 `LOOK_ENROLL_REQUIRED` 与官方入口当时由既有测试覆盖（该 403 分支已于同日暂时移除，见 [05 §6.6](05_TECHNICAL_DETAILS.md#66-look-课程搜索与选课外教学班)）。

### LOOK-11 网页版识别和保存 Look MP4

- 在 Edge 加载 `desktop/look-extension` 并刷新本机 `/look` 页。确认显示「扩展已连接」，通过原搜索入口打开 Look 正式回放。播放后，核对两页显示的课次、MP4、时长及 `206` 响应次数。
- 从 LectureMate 点击「保存已获许可的 MP4…」，在扩展页选本地位置。核对保存另起完整请求、文件时长与播放和跳转。若服务器只返回一个分段，确认没有把分段提交到本地文件。
- 分别核对「申请选听」、两个同时可保存的回放页和扩展未加载时的行为。多个课次时由用户从对应回放页发起。课程列表页已移除网页录像面板，扩展的识别与保存入口位于 Look 官方回放页。 [网页端实现](05_TECHNICAL_DETAILS.md#68-网页版识别和保存-look-录像)
- 2026-12-09 真实浏览器捕获。Playwright Chromium 加载扩展，使用应用已绑定的 Look 会话打开可播放课程。面板显示 MP4、时长和 HTTP 206，拖动后同一媒体的响应计数从 2 增至 3。扩展会话存储记录了分段状态和总大小，未报告冲突。本轮未重新执行网页版保存对话框，保存页行为沿用既有受控验收。

## 5. 笔记

### NOTE-01 普通笔记 CRUD
- 前置：合成 N1；步骤：打开新建页→保存→读详情→修改→删除。
- 预期：打开页面不预创建；创建/修改/删除符合状态码及持久化；无外用户 Note。
- 类型：自动化（Mock）+手动；覆盖：`tests/test_stage0.py::test_existing_pages_and_note_crud_search_remain_available`、`tests/test_navigation_templates.py`。

### NOTE-02 搜索、筛选、排序
- 前置：普通/Look、不同文件夹和更新时间；步骤：关键词搜索、来源/文件夹筛选、切排序。
- 预期：匹配集合和顺序正确，不夹外用户或撤权课程，不自动导航。
- 类型：自动化（Mock）+手动；覆盖：`tests/test_agent_feature_integration.py::test_global_search_covers_both_types_and_filters` 证明服务端混合搜索；列表 UI 组合筛选仍需人工核对，不能据该断言推定全覆盖。

### NOTE-03 编辑与建议
- 前置：已保存 Note 和未保存草稿；步骤：改标题正文，生成标题/标签建议→取消/应用→保存。
- 预期：取消不改草稿；分类或建议不覆盖未保存正文；成功保存回读一致。
- 类型：自动化（Mock/Chromium）+手动；覆盖：`tests/test_editor_consistency_browser.py` 的冲突草稿与重复保存断言、`tests/test_agent_features_browser.py` 的分类不改正文、编辑页分类后草稿/文件夹持久性、分类前手动选目录、刷新目录期间改选及目标文件夹缺失时不被覆盖断言、`tests/test_one_click_note_service.py` 的生成/降级；标题建议完整 UI 人工流程为部分覆盖。

### NOTE-04 条件写与并发冲突
- 前置：同一 Note 的旧 ETag、两篇独立 Note；步骤：缺 If-Match 写；双标签旧版本写；两线程写同篇/异篇；冲突后恢复草稿。
- 预期：缺版本 428、旧版本 409；同篇一成功一冲突、异篇均保留；草稿不丢，重新保存使用新 ETag。
- 类型：自动化（Mock/Chromium）；覆盖：`tests/test_note_consistency.py` 的明确关闭 auto_revision 专项及线程断言、`tests/test_editor_consistency_browser.py` 保存序列 `[409,409,200,200]`。

### NOTE-05 改写版本与长度边界
- 前置：正文及历史版本；步骤：改写→保存版本→替换/恢复；输入 5000/5001 个 Unicode 字符。
- 预期：历史全文保留，恢复走条件写；超限在模型前拒绝，emoji 按字符契约处理。
- 类型：自动化（Mock）；覆盖：`tests/test_rewrite_limits.py`、`tests/test_note_service.py`、`tests/test_agent_local_rewrite.py`；版本保存原文或结果文本（可为局部片段），不是完整 Git 式分支系统。

### NOTE-06 普通删除、共享文件与恢复
- 前置：两 Note 共用音频；步骤：删除第一篇/最后一篇；分别注入 JSON 写失败和文件删除失败，再恢复。
- 预期：仍被引用不删文件；JSON 失败不先删；清理失败保留 intent，后续恢复不伤其他文件；转写锁占用时拒绝。
- 类型：自动化（Mock）；覆盖：`tests/test_manual_note_deletion.py` 的共享引用、写失败、intent 和锁断言。

### NOTE-07 Look 逻辑删除与恢复
- 前置：有效发布课程笔记。先验证删除、再次删除和恢复，再尝试处理中删除、旧快照恢复及异用户恢复。对独立测试副本移除笔记记录，保留有效发布产物，再从课程页恢复。
- 预期：逻辑删除保留产物和 tombstone，重复请求幂等，身份、删除令牌或任务冲突时拒绝。记录缺失时课程页优先提供恢复，并阻止重新生成。恢复沿用原笔记 ID，不启动生成流程。
- 类型：自动化（Mock/Node VM）；覆盖：`tests/test_note_service.py`、`tests/test_look_note_lifecycle.py`、`tests/test_look_note_delete_coordination.py`、`tests/look_course_polling.test.js`。

### NOTE-08 文件夹 CRUD 与分类归属
- 前置：A/B 文件夹及普通/课程 Note；步骤：新建/重命名/删除目录、分类普通 Note，提交外来目录 ID。
- 预期：用户隔离、无悬空外来引用；自动分类不处理课程或已分类项。
- 类型：自动化（Mock，部分）+手动；覆盖：`tests/test_note_service.py`、`tests/test_agent_classification.py` 的目录归属及分类约束；未确认文件夹 CRUD 完整独立自动化覆盖，创建/重命名/删除菜单需手动执行。

### NOTE-09 TXT/PDF/DOCX 导出
- 前置：已保存 Note、含未保存草稿的新 Note；步骤：编辑器分别导出三格式。
- 预期：新 Note TXT 可导出，PDF/DOCX 要求先保存；已存文档导出不得声称包含未保存草稿。
- 类型：自动化（Mock，部分）+手动；覆盖：`tests/test_note_course_export.py` 的 `NoteFileExportTests.test_same_title_same_second_exports_are_isolated_across_users` 使用假的 PDF/DOCX 字节验证返回与文件隔离/清理，不能证明格式正确。编辑器三格式交互、新 Note TXT 和草稿规则已核对 `static/js/main.js:exportNoteFile`，需手动验收；课程 ZIP 按钮测试不能替代本例。**PDF/DOCX 分页、字体和公式质量没有完整自动视觉验收**。

### NOTE-10 课程详情与数学渲染
- 前置：合成课程 Note、长表格、矩阵/行内数学、缺音频；步骤：打开详情/幻灯片，切桌面/390px，阻断渲染资源；转写另调用 `GET /api/notes/<id>/transcript`，当前详情页无展开入口。
- 预期：Markdown 安全渲染、公式和表格可读，失败显示可理解反馈；音频丢失不显示虚假可用；返回入口与来源一致。
- 在同一段课堂笔记中写入 `0~1` 和 `0~100`，核对两个范围完整显示。另写 `~~文字~~` 验证删除线。
- 独立公式紧跟正文且内部有单独一行等号时，分别用 `$$...$$` 和 `[...]` 验证公式完整渲染。其余 Markdown 标题正常显示，公式前的段落仍可定位到原文。
- 类型：自动化（Node VM/Chromium）；覆盖：`tests/test_markdown_math_browser.py`、`tests/test_note_detail_browser.py`、`tests/note_detail_navigation.test.js`；渲染 CDN 不可用时 Skip 不算通过。

### NOTE-11 课程 ZIP 内容与权限
- 前置：active_result 及核心文件；步骤：下载解 ZIP；分别删除单产物、移除发布记录、换用户、改身份。
- 预期：核心文件非空/JSON 可解，含可用课件；缺发布 409、缺产物 410、其他用户拒绝；不调用 pipeline、不改 Note/manifest。
- 类型：自动化（Mock）+自动化（Chromium）；覆盖：`tests/test_note_course_export.py` 真实 ZIP 内容断言；`test_note_detail_browser.py` 只证明点击/文件名，其模拟 ZIP 不能替代内容验收。

### NOTE-12 重点标记下线
- 前置：带旧 `key_sentences` 的 Note；步骤：读取、编辑、改写、恢复、课次重新生成、移动、导出，并发送“把这段标黄”“取消高亮”；再发送“讲解我选中的内容”“概括这篇笔记的重点”。
- 预期：旧字段不进入笔记模型、API 响应、列表或导出；旧记录仍可读取和编辑，更新后的目标记录不再保存旧字段；下线请求提示功能已下线且不修改笔记，不转成保存等其他副作用；选区讲解和笔记概括继续走当前链路；旧标注差异不影响 revision、并发版本校验和 Look 回滚判断。
- 类型：自动化（Mock/Node VM/Chromium）；覆盖：`tests/test_highlight_retirement.py`、`tests/test_highlight_retirement_browser.py`；选区与概括链路另见 `tests/test_agent_local_rewrite.py`、`tests/test_note_explanation.py`、`tests/note_selection.test.js`。

### NOTE-13 课件截图放大预览

- 准备包含横图、竖图和缺失图片的合成课程笔记。滚动到截图网格，打开任意截图，使用按钮或方向键切换，再分别用关闭按钮、Esc 和遮罩退出。另检查只有一张截图的笔记。
- 大图居中并等比适应视口，序号随切换更新。首尾停止，图片加载失败时仍可翻页和关闭。关闭后保留笔记正文及滚动位置，焦点回到打开预览的缩略图。
- 在图内偏离中心的位置滚动鼠标，检查指针下的图像位置及 50%～500% 边界。用按钮和双击缩放，放大后拖到遮罩处松手，确认图片停在可操作范围，预览保持打开且序号未变。重置或切换图片后恢复 100% 并居中，放大时按 Esc 仍恢复原页面状态。
- Chromium 使用受控图片响应，在 320、768、1024 和 1440 像素宽度检查横图与竖图的适屏显示，并在缩窄视口后确认工具栏及翻页按钮完整可见。用例见 [`test_slide_preview_navigation_errors_and_page_state`](../../tests/test_note_detail_browser.py)。

## 6. 学习助手

### AG-01 输入、提交与录音转文字
- 打开空白对话，核对笔记图案、标题和纯文本示例，以及输入框和录音入口的布局。
- 在桌面和窄屏开始录音，核对停止图标原位出现，输入框和发送按钮位置固定。检查计时、取消入口、转写反馈，以及停止后草稿可编辑。
- 前置：助手抽屉；步骤：文字 Enter、Shift+Enter、空/超长输入、录音识别后取消或主动发送。
- 预期：只主动发送才 query；文本上限为 6000 字符；取消和旧响应不执行。超过旧 2000 字符限制的有效转写草稿可发送，后续提问复用同一会话。
- 类型：自动化（Mock/Node VM/Chromium，部分）+手动；覆盖：`tests/test_agent_voice_input.py` 的长草稿和后续对话、`tests/test_voice_agent.py::test_call_cap_and_input_limit` 的超限、`tests/agent_lifecycle.test.js` 的迟到响应保护，以及 `tests/test_agent_note_navigation_browser.py` 的录音草稿编辑。Enter/Shift+Enter 交互与真实设备另行验证。

### AG-02 普通知识、能力咨询与副作用边界
- 前置：当前页可有 Note/音频；步骤：问知识/自带材料/能力介绍，以及“不要保存”“引用‘保存’一词”。
- 预期：允许无资源工具的知识回答；介绍/否定/引号内容不触发分类、音频入队或提案；不虚构资源事实。
- 类型：自动化（Mock）+真实服务；覆盖：`tests/test_agent_safety_contract.py`、`tests/test_agent_reply_recovery.py`、`tests/test_agent_query_intent.py`；真实模型措辞泛化需抽样。
- 帮助回答增量（2026-11-01，基于 `8941ddd` 的本轮修改）：`tests/test_agent_help.py` 验证宽泛问题及多轮追问的简短分类、显式详细介绍、单主题相关性、问候/致谢无固定自我介绍、非法参数拒绝、无工具依据的确认政策纠正；七类确认说明与 ActionStore 注册一致，逐项确认不重复其他操作，分类/音频/临时处理/只读操作不虚构二次确认。`tests/test_voice_agent.py` 另验证会话 API 的回答、空提案/链接/导航及帮助与真实查询混合。均为受控模型返回，不证明真实模型的语义选题成功率；当前帮助合同见 [技术机制 05](05_TECHNICAL_DETAILS.md#21-从一句话到受控工具)。

### AG-03 课程课次日期、数量与分页
- 前置：过去/未来/无可靠日期课次及同名课程；步骤：查最近 N 次、未来 N 次、全部及下一页，歧义后明确选择。
- 预期：按真实时间排序后截取，数量不扩大，total/selection_total 区分；缺时间不猜“最新”，同名不自行选择。
- 类型：自动化（Mock）；覆盖：`tests/test_agent_query_intent.py`、`tests/test_agent_lecture_continuity.py`、`tests/test_agent_safety_contract.py`。

### AG-04 笔记全库搜索与阅读分离
- 前置：普通/课程 Note、当前页面不同；步骤：查全库关键词→只要标题/最新排序→要求阅读。
- 预期：当前页不擅自缩范围；search 不读全文、不导航；阅读才调 get_note_detail，超长内容可分段。
- 类型：自动化（Mock）；覆盖：`tests/test_agent_feature_integration.py`、`tests/test_agent_query_intent.py`、`tests/test_agent_note_navigation.py`。

### AG-05 多轮课次连续性
- 前置：唯一已查询课次及多候选列表；步骤：“最近一节课”→“有笔记吗”→“打开它”；另明确第二节后续问。
- 预期：owner/account/course/lecture 身份连续，多候选必须消歧，不能把列表末项当焦点；实时调用时重验权限。
- 类型：自动化（Mock）+真实服务；覆盖：`tests/test_agent_lecture_continuity.py` 的真实 query/store 三轮和选序号断言；历史真实样本不是本次执行结果。

### AG-06 笔记候选、导航与草稿
- 前置：单候选/多候选/部分候选，编辑器脏草稿；步骤：搜索→“打开这篇/第二篇”→导航，撤销资源权限再试。
- 预期：不私自重搜缩窄歧义，部分列表不推定唯一；导航由受控 URL 生成，当前草稿可阻止；撤权拒绝。
- 类型：自动化（Mock/Chromium）；覆盖：`tests/test_agent_note_navigation.py`、`tests/test_agent_note_navigation_browser.py`、`tests/test_agent_reliability_browser.py`。

### AG-07 概括、正文内搜索、讲解
- 前置：明确 Note/选区；步骤：概括、搜正文词、详细讲解和追问例子；模拟坏摘要。
- 预期：默认不改正文；讲解保留上下文，空待办不凭空补；生成失败不拿摘录冒充完整概括。
- 类型：自动化（Mock/Chromium）+真实服务；覆盖：`tests/test_agent_note_processing.py`、`tests/test_agent_reply_recovery.py`、`tests/test_note_explanation.py`、`tests/test_agent_learning_browser.py`。
- 2026-11-01 基于 `8e39e67` 的增量：`tests/test_agent_section_teaching.py` 经真实 query 路由验证“阅读当前笔记第四部分→根据知识点编写示例代码并详细讲解→不修改笔记”的原句、重复章节引用、承接性“这一段”、第四章与唯一标题、缺失/重名/不一致范围、待编辑状态及越权当前页；仅 Mock 文本模型，断言生成服务收到准确章节正文和完整问题，原始 Note、预览与提案均不变。`tests/test_agent_rewrite_apply_browser.py::test_current_chapter_example_teaching_has_no_edit_preview_or_write` 验证 Chromium 实际传入当前笔记 ID、展示结果且不出现应用预览；模型回答受控。当前基线未复现原句的同样报错，上述可复现分支已修复；旧运行进程及真实模型仍需单独核对。

- 2026-12-15 基于 `f97184f` 的修复增量：`tests/test_agent_course_qa_flow.py` 经真实 query 路由用一门 Look 课堂笔记串起 Phase 3 的五类问题（按这节课的讲法解释概念、公式何时成立、换一个例子、去掉刚才的条件、老师有没有讲过特例）。修复前「按这节课的讲法，解释一下…」不含旧 `general_question` 排除词，被 `handle_note_request` 确定性分支劫持为讲解问题文本本身，笔记正文从未参与；修复后此类课堂指称问题回到模型流程，断言 `get_note_detail` 工具结果携带真实笔记正文与其中写明的成立条件，后续追问的请求包含此前的问题与回答，转写检索未命中时回答为服务端「未找到」诚实话术且不声称老师讲过。仅 Mock 模型；真实模型回答质量与实际麦克风语音流程待单独验收。

- 2026-12-15 基于 `b0633a8` 的修复增量：复现并修复「按这节课的讲法解释」被 `_plain_public_reply` 当作免工具普通交流放行的问题——模型不读笔记直接给通用解释也曾被接受。此类课堂指称现在纳入资源指称，未读取材料时走既有 `required` 补选强制取材（`GroundingRecordingClient` 断言第二次请求 `tool_choice=required`）；`_KNOWLEDGE_GUIDE` 增加「区分课堂材料与补充的通用知识、补充须明确标注」合同，用例断言该提示存在且材料不足场景的回答明确说明「这节课的材料里没有展开」。同批修正测试中的内积示例（单位向量方向例、标准正交基表述），并新增单次会话内五轮连续线程的只读与诚实性断言（无写提案、正文不变）。仍仅 Mock 模型；真实模型回答质量与实际麦克风语音流程待单独验收。

- AG-07 的章节讲解还覆盖“不要改写整篇笔记或替换第二段”：这些被禁止的修改范围不算额外阅读目标；实际改写中的章节加选区仍视作多范围，不能借讲解规则放宽编辑边界。

### AG-08 全文与局部改写预览
- 前置：含重复段落/嵌套标题/emoji/真实选区的 Note；步骤：改第二段/最后一段/指定章节/选区；传模糊范围或超限文本。
- 预期：只生成目标范围预览，不自动写；其余文字不变；重复标题/失效选区/超限明确拒绝。
- Look 详情页在包含 emoji 的段落里划选第二处重复文字，核对助手请求对应第二处。再验证整段加粗、含行内公式的完整段落和相邻段落选区。局部格式选区及跨列表选区应显示提示并清空助手选区。Chromium 覆盖见 `tests/test_markdown_math_browser.py::test_detail_selection_targets_saved_markdown_by_position`。
- 类型：自动化（Mock/Chromium）；覆盖：`tests/test_agent_local_rewrite.py`、`tests/test_note_rewrite_target.py`、`tests/test_agent_rewrite_diff_browser.py`。

### AG-09 应用改写与版本冲突
- 前置：预览 result_id；步骤：点击应用两次，回读；另一标签页修改后应用旧预览；注入落盘失败。
- 预期：一次写入、保留版本；旧预览 409 不覆盖新正文；失败不部分提交；成功后可读回执。
- 类型：自动化（Mock/Chromium）；覆盖：`tests/test_agent_rewrite_apply.py`、`tests/test_agent_rewrite_apply_browser.py`、`tests/test_agent_action_reliability.py`。

### AG-10 直接分类与范围
- 前置：未分类普通、已分类普通、课程、外用户 Note；步骤：当前篇/明确标题/全部未分类分别分类；在模型返回期间编辑、删除，另注入部分写失败。
- 预期：只改 eligible 集合、不出确认卡；版本变化项跳过并报告；重试仅剩余项，不用“全部”引号扩大范围。
- 类型：自动化（Mock/Chromium）；覆盖：`tests/test_agent_classification.py`、`tests/test_agent_safety_contract.py`、`tests/test_agent_features_browser.py` 的零卡片/零确认请求及计数刷新断言。

### AG-11 历史回答保存、追加/插入/替换
- 前置：两次完整讲解及指定章节；步骤：保存第二次讲解→预览→追加/插到第三段/替换第六节→确认；另换用户/会话/来源账号。
- 预期：复用准确完整回答、不重新生成；只写明确位置一次；范围歧义或跨身份拒绝，旧历史不带有效应用按钮。
- 类型：自动化（Mock/Chromium）；覆盖：`tests/test_agent_history_edits.py`、`tests/test_agent_edit_actions.py`、`tests/test_agent_learning_browser.py`、`tests/test_agent_action_history_browser.py`。
- 2026-11-01 基于 `8daf91c` 的本轮修改增量覆盖：`tests/test_agent_note_edit_prepare.py` 验证两条原始问题、多代码块澄清/指定代码块原样复制、当前输入、第四章/第四部分/唯一标题、同级章节编号不混入子标题、章节内部开头/末尾、章节/段落前后、新增 Markdown 章节、未知/重名目标、模型猜测来源/位置拒绝、空章节、全文与局部改写保留、预览/取消/幂等应用/保存失败重试/冲突/跨用户跨会话以及工具循环→apply API→读回。`tests/test_agent_rewrite_apply_browser.py::test_code_reference_appends_inside_section_only_after_apply` 在真实 Chromium 发送两条原句并点击应用，验证持久化位置、其他章节不变及双击一次写入；生成回答受控，不代表真实 LLM 选题质量。合同见 [技术机制第 4 节](05_TECHNICAL_DETAILS.md#4-生成预览确认与实际保存)。

### AG-12 动作提案与取消

- 编辑反馈增量用例（2026-11-02）：`test_agent_rewrite_apply_browser.py` 的 `test_edit_modes_share_one_preview_and_feedback_across_turns_and_reload`、`test_cancel_preview_then_new_edit_does_not_reuse_old_state`、`test_explicit_save_uses_preview_controls_for_apply_and_cancel` 覆盖四类正文编辑、原位单条反馈、取消后连续编辑、双击与刷新后回执归位；同文件已有失败重试、丢失响应先查状态和过期/冲突覆盖。`test_agent_action_history_browser.py` 将成功消息计数扩大至整个面板。`test_agent_history_edits.py::test_append_target_survives_source_clarification`、`test_agent_note_edit_prepare.py::test_explanation_append_uses_section_end_including_subsections` 覆盖来源澄清保留位置和讲解后章节追加。Chromium/Flask/临时存储为真实执行，模型输出及故障注入受控；不代表真实 LLM 验收。
- 前置：笔记、目标文件夹、失败任务或明确选定的可处理课次；步骤：分别请求技术机制所列提案（含首次/从头处理），观察提案→取消；再创建并点击确认。
- 预期：提案不提前执行，确认重验快照；取消不写；重试/生成仅表示入队，不能宣称已生成。
- 类型：自动化（Mock）；覆盖：`tests/test_agent_note_move.py`、`tests/test_agent_task_retry.py`、`tests/test_agent_regeneration.py`、`tests/test_agent_actions.py`、`tests/test_agent_note_processing.py`、`tests/test_agent_lecture_processing.py`。具体处理准入见 AG-18。

### AG-13 动作确认权限、并发及未知结果
- 前置：pending action；步骤：异 owner/conversation/token、篡改 body/query、超期确认；8 线程重复确认；故障注入丢回执。
- 预期：越权/篡改/超期拒绝；只执行一次；可对账则返回成功，否则 unknown 禁止盲目重放；无关慢动作不锁住全部用户。
- 类型：自动化（Mock/线程/跨进程）；覆盖：`tests/test_agent_actions.py`、`tests/test_agent_action_locking.py`、`tests/test_agent_action_reliability.py`；跨进程用例应单独按资源规则执行。

### AG-14 会话容量与历史恢复
- 前置：可注入时钟、30 轮对话和工具配对；步骤：持续查询、闲置过期、用户超会话数量、忙时重复 query、替换内存 store。
- 预期：完整轮次裁剪、有截断提示、不猜旧引用；busy 409；运行期间闲置过期仍有提示；已成功动作回执可独立核对。
- 类型：自动化（Mock/Node VM）；覆盖：`tests/test_agent_conversations.py::test_thirty_turns_continue_after_pruning_with_tool_pairs_intact`、`tests/test_agent_visible_history.py`、`tests/test_agent_conversation_bounds.py`、`tests/test_agent_action_reliability.py`。
- 重启用例（Chromium + 隔离 Flask）：保留原标签页缓存，替换内存会话存储后重新加载。预期清除旧会话缓存及关联操作 ID，打开空白问答并能直接发送新问题，期间无旧会话恢复请求和失效提示。首次加载也清理缺少启动标识的旧缓存和导航标记。见 `tests/test_agent_rewrite_apply_browser.py` 的 `test_restart_discards_chat_without_restoring_old_session`、`test_first_load_discards_legacy_agent_cache`。

### AG-15 网络错误、迟到响应与安全恢复
- 前置：慢 query/confirm/status；步骤：请求中切新会话/关面板→旧响应到达；让 query 超时但动作已执行；恢复历史。
- 预期：旧响应不能复活旧卡/token；先核对 revision/动作结果，不盲重发写操作；容量失败后已生成结果/提案保留。
- 类型：自动化（Node VM/Mock/Chromium）；覆盖：`tests/agent_lifecycle.test.js`、`tests/test_agent_request_recovery.py`、`tests/test_agent_reply_recovery.py`、`tests/test_agent_reliability_browser.py`。

- 状态展示增量（2026-11-02，基于 `8b32508`）：`tests/test_agent_status_display.py` 和 `tests/test_agent_visible_history.py` 验证结果事件的鉴权/CSRF/归属、幂等更新、容量、busy 和 query revision 不变及不进入模型历史；`tests/agent_lifecycle.test.js` 验证结果消息去重、确认/取消单份卡片、恢复后旧错误清除、临时槽位独立结束、迟到恢复与会话隔离、识别仅填草稿。`tests/test_agent_status_display_browser.py` 在 Chromium + 隔离 Flask 中验证失败/取消结果刷新恢复、后续普通编辑、1440px/390px 布局、滚动和纯文本安全展示；模型/语音边界受控，不证明真实麦克风或外部服务。

### AG-16 模型坏响应、限流和预算
- 前置：假 Provider/时钟；步骤：未知工具、错误 JSON/重复 call ID、显式 length、超长回答、连续工具、过期预算、同 IP/用户过量请求。
- 预期：受控错误，不执行任意函数；未完成不冒充成功；75 秒预算到期不再启动新调用；429/Retry-After；不声称工具能硬取消。
- 类型：自动化（Mock）；覆盖：`tests/test_llm_provider.py`、`tests/test_agent_rate_limiter.py`、`tests/test_agent_request_recovery.py`、`tests/test_voice_agent.py`、`tests/test_agent_reply_integrity.py`。

### AG-17 课次集合查询、分页与诊断
- 前置：合成已列课次集合、单焦点、跨页候选和持久 Note/manifest/任务；步骤：查询“其中哪些有笔记”、多个序号/范围、整门课与续页；注入 manifest/模型/预算错误。
- 预期：保留真实选择范围，不按单焦点覆盖；空数组为空集；Note 存在/有效发布/正文非空分别判断；失败与未查不能报告成无笔记或已查全；越界、歧义、跨账号拒绝；响应 request_id 可关联脱敏诊断。
- 类型：自动化（Mock/Chromium，测试定义核查，本轮未运行）；覆盖：`tests/test_agent_lecture_collections.py` 的多序号、25 项单次状态、81 项续页、unknown 与 partial 范围用例；`tests/test_agent_collection_diagnostics.py` 的预算/协议错误及日志脱敏断言。

### AG-18 首次/从头处理准入与确认入队
- 前置：无发布结果、已有发布结果、failed/interrupted/queued/running、失效账号和无回放等合成状态；步骤：process/reprocess 提案→自然语言回应→取消/过期/点击确认；注入 Worker/入队/回执错误。
- 预期：仅点击合法卡片才执行；首次处理不能冒充 regenerate，失败任务提示原 retry，不自动升级重新 ASR；取消/过期无任务；并发确认不重复入队，入队回执不冒充生成完成，回执写失败提示核对；真实 Worker 发布 Note/manifest 的合成链路保持一致。
- 类型：自动化（Mock/真实本地 Worker/Chromium，外部依赖合成，本轮未运行）；覆盖：`tests/test_agent_lecture_processing.py`、`tests/test_agent_lecture_processing_pipeline.py`、`tests/test_agent_lecture_processing_browser.py`。

### AG-19 用原始转写核实课堂细节

- 前置：已发布的 Look 课次包含带时间戳的转写，生成笔记省略了实验报告补交时间。步骤：在该笔记页或选定课次后问「老师有说实验报告可以补交吗？」；再在笔记页问「回放 74 到 79 秒这段时间老师讲了什么？」或「笔记里没写清楚，老师当时在课上是怎么解释补交的？」。
- 预期：检索命中时返回原文和回放时间，支持跨转写分段匹配。按时间读取只返回窗口内分段，默认 5 分钟，单次上限 10 分钟；结果按完整工具结果的序列化大小控制，超预算时整段截断并给出 `covered_until_seconds` 与整数秒 `next_start_seconds`，不因结果过大整批失败。明确的「读取 0 到 10 分钟的原始转写」和随后的「继续读取。」由服务端直接返回一页原文（带时间戳、覆盖范围、总时长和下一步提示），不调用模型，因此不会出现“轮数已达上限”或“当前对话内容过长”。同一对话内继续读取时，服务端按保存的分段游标从第一条未返回分段继续，不重复不跳过；游标只在该页被交付后保存，预算重试、结果被替换、轮数或上下文失败、请求被拒绝都不推进位置，重试从同一段开始。历史超出模型请求上限时按完整轮次裁剪，并只把本轮较早、已交付的转写页替换为省略提示，不会留下孤立工具调用。原范围读完后再继续返回空分段并说明已读取完毕。请求范围超过 10 分钟上限时，续读接着读请求范围内剩下的时间（如「0 到 20 分钟」先读 0–10、再读 10–20），不会在提示可继续后立刻报告已读完。单条分段本身超出预算时返回空分段并说明该段无法一次读取，不标记为已覆盖，下次续读重试同一位置。笔记切换或转写重新发布后不带范围续读会要求重新指定时间范围（`TRANSCRIPT_RANGE_REQUIRED`），不静默从头读取。当前笔记的读取按笔记、账号和发布记录校验后直接读本地产物，Look 不可达时仍能返回窗口或命中片段；指定其他课次才需要 Look 在线，其失败在回答中报告 `LOOK_TIMEOUT` 等上游码并提示这次没有读取到内容，账号未绑定或需重新认证沿用账号错误码；这些失败不推进读取位置，提示里不带“网络连接异常”，重试可直接进行且不会重复展示已读分段。问句要求整节课主线或整体讲解时，先用课堂概览组织主题、再核对少量原话，回答区分笔记概括与已核验片段；概览和通知工具对当前笔记可以不传课程和课次，没有当前笔记又不指定课次时要求明确目标，不会自行挑一个课次。只读转写问答在工具调用或轮数用尽时仍返回已核验片段和时间并说明未读取部分，不推进读取位置，片段来自不同课次时分别标注，非转写查询保留 `AGENT_CALL_LIMIT`/`AGENT_ROUND_LIMIT`。问句（如“老师有没有说过……”）仍走模型检索，回答引用原话。时间段超出转写长度时返回空窗口，与“转写不可用”区分；读取只作用于当前 Look 笔记，改指其他课次会被参数校验拒绝。关键词未命中只说明在可检索片段中未找到。目标歧义、跨账号或发布结果缺失时不返回转写，也不创建任务。
- 类型：自动化（模拟模型与 Look，含本地 Worker 发布到 Agent 查询的闭环）。覆盖 `tests/test_agent_lecture_transcript.py`、`tests/test_lecture_transcript_window.py`、`tests/test_agent_lecture_processing_pipeline.py`。
- 使用实际课程回放核对原话和时间，参照 [S11 人工对话步骤](../voice_agent/TEST_GUIDE.md#s11-用原始转写核实课堂细节)。

### AG-20 全校课程发现（只读）

- 前置：绑定的 Look 账号可用，存在多个学期、同名课程和同一教师的多个教学班，关注列表含本账号记录。步骤：问「可以搜索哪些学期？」；问「全校有哪些线性代数教学班？」；「只看张老师的」；「第二个」；「我关注过它吗？」；指定学年季节；问「全校有哪些我没选的线性代数教学班？」；「下一页」「上一页」；问「我关注了哪些课程？」；「下一页」；问「接下来帮我查一下高等数学」；问「张老师这学期开了哪些课？」；在其他页面切换 Look 账号后问「第二个」。
- 预期：学期只来自当前账号可用列表，默认最新学期并在回答中说明；用户明确学年季节时使用该学期，模型传入其他学期被拒绝，未知学期返回 `LOOK_SEARCH_TERM_INVALID`，「上学期」等返回 `LOOK_SEARCH_TERM_AMBIGUOUS` 并先澄清；缺少课程名时要求补充，不编造课程或教师列表；教学班按 `id` 独立成行，同一教师的多个教学班不合并；全校、关注、学期问题分别要求对应工具成功执行，只查已选课程不能充当全校结果；未选课程由服务端读取已选课程后作差集，只发起一次 Look 聚合，匹配集过大时说明可能不完整；课程查询成功后回答末尾由服务端追加带序号的教学班列表（最多 10 条），保存的候选与该列表一致，序号、教学班 ID 或唯一教师选择由服务端核对，越界返回 `COURSE_SELECTION_RANGE`，多个序号返回 `COURSE_SELECTION_AMBIGUOUS`，否定表达或其他资源追问不建立课程选择；只有纯选择轮次才返回服务端确认句，选中后再问课程内容等问题保留模型回答；「下一页」「上一页」只在整句就是翻页时继承原课程名、教师、学期、未选条件和分页位置，模型重传其他条件被忽略，切换来源返回 `COURSE_PAGE_SOURCE_MISMATCH`，第一页或最后一页直接提示而不重复查询，模型未实际读取该页时不会声称已翻页且候选保持不变；关注列表翻页继承关键词和 limit，第一页与末页同样直接提示；「接下来帮我查一下高等数学」按新查询执行，不继承旧条件；已选教学班在后续追问中继承，并按教学班 ID 精确查询关注状态（「第二个我关注过吗」按第二个教学班查询；「这个教学班在我的关注列表里吗」仍是单班查询，只有「我关注了哪些课程」这类明确列表表达才查账号列表，复数「它们」指该列表），单班关注目标在请求开始时固定，工具参数、返回证据和最终回答共用该身份，没有已验证教学班时直接澄清且不读取关注列表（原候选保持不变，账号切换或失效时优先提示账号变化），模型自行提供的 ID 不被采用；关注结论始终以工具返回且教学班 ID、账号一致的结果为准，缺少有效证据时说明暂时无法确认而不采用模型结论；复合问题中教师等可验证字段由服务端依据已验证实体作答（字段缺失时说明未提供），模型自行给出相反关注结论或引用其他教学班时只报告已核验结论并要求单独追问；关注判定逐个检查承载关注词的分句，笔记或任务等其他资源分句只跳过自身，不会挡住后面的课程关注问题，取消关注等写操作和笔记收藏不属于课程关注问题；精确关注查询只作证据、不参与候选竞争，工具调用顺序不影响展示与保存的候选；先确定关注结论再追加候选列表，读取了但没有展示的列表既不替换候选也不改变焦点；切换账号后旧候选被显式清除且不会由历史恢复；关注列表区分「没有关注」和「关键词无匹配」，关注不代表已选或拥有权限；选课外课次经既有 Look 课程解析读取（不以已选或关注作为额外前置条件），但本阶段不播放回放、不创建关注或处理提案；已有 `search_courses` 的“我的课程/授课教师”行为不变。
- 类型：自动化（模拟模型、Look 与关注记录，含真实查询 API 多轮链路与 `ConversationStore` 生命周期）。覆盖 `tests/test_agent_school_courses.py`（78 项）和 `tests/test_agent_course_discovery_flow.py`（86 项，经 `POST /api/voice-agent/query` 驱动完整请求路径，含账号切换、模型失败、分页条件继承与边界、来源锁定、翻页真实执行、重试与重复读取、轮数/工具/上下文预算耗尽（含读取该页之后才耗尽）、读取该页后失败、超时或中断均不提交、关注范围与证据校验、无目标澄清与候选保持、畸形证据、目标漂移、工具顺序无关的交付一致、未展示列表不改动来源与分页、跨资源读取后候选与选择同时结束（含同 ID 重新出现、工具正反两种顺序、空结果、个人列表）、跨资源读取失败保持候选与选择、跨资源重置后交付失败仍保持原上下文、跨资源成功读取与工具成功证据（展示候选与保存候选一致、模型相反结论被丢弃、下一轮不复活旧选择）、纯选择判定与确定性回答），2026-12-13 运行通过。
- 真实 Look 会话和真实模型对话验收尚未执行；学期可用性、真实搜索结果与路由成功率需在具备有效会话时单独验收，Mock 结果不代表真实模型对所有问法的路由成功率。学年季节到 Look 学期代码的换算依赖五码学年代码约定（前端 `look_lecture_presentation.js` 同一规则），标签不含季节时以代码匹配为准，匹配失败会拒绝而不是猜测。

## 7. 任务与完整操作链

### TASK-01 状态、阶段与当前结果
- 前置：课程/本地音频任务；步骤：列表/详情查询到完成；删除或恢复其 Note 后刷新。
- 预期：按 owner 汇总，显示真实阶段；历史 note_id 与 current_note_id 分开，缺失笔记不显示假成功入口。
- 类型：自动化（Mock/Node VM）；覆盖：`tests/test_processing_task_service.py` 的完成任务动态 Note 断言、`tests/test_audio_task_center.py`、`tests/task_center_ui.test.js`。

### TASK-02 去重、重试及入队失败
- 前置：failed/interrupted 课程任务；步骤：同课次重复创建、并发重试、入队/写日志失败、资源被撤销。
- 预期：同来源一个活跃任务，保留 task ID/operation，attempt/run 是否复用由 manifest 校验决定；并发只入队一次；失败回滚/未入队不伪报成功；账号失效拒绝。
- 提纲任务按课程去重，重试沿用原任务 ID、课次顺序和仍有效的提取检查点。重启时根据发布回执补齐已发布任务。详见 LOOK-07。
- 类型：自动化（Mock）；覆盖：`tests/test_processing_task_service.py` 的并发一次、回滚整记录、写失败不入队、所有权及资源验证断言。
- 2026-12-21 延迟重试状态（Mock）：新增 `waiting_retry` 活跃状态，保存 `next_at`、重试计数、token 与远端任务绑定；仍参与去重、删除保留与恢复，重启时 `recover_interrupted()` 不把它标为 interrupted，且不能手动重试或删除（`WaitingRetryStateTests` 的 `test_defer_for_retry_parks_task_and_keeps_active_dedup`、`test_claim_waiting_retry_requires_due_time_and_token`、`test_recover_interrupted_leaves_waiting_retry_alone`、`test_waiting_retry_cannot_be_retried_or_deleted`）。`DeferredRetry` 释放 Worker 线程，到期后以同一 ProcessingTask ID 恢复（`test_deferred_retry_releases_thread_and_resumes_same_task`）。普通队列持续非空时不抢占正在执行的任务，但在该任务结束后、领取下一普通任务之前优先认领已到期重试（假时钟，`test_due_retry_is_claimed_before_next_queued_task_without_preemption`）。若普通任务已从队列取出时才遇到到期重试或扫描/认领失败退避，该任务保留为待执行项，退避结束后优先认领到期重试，普通任务随后恰好执行一次、不会被 `task_done()` 丢弃（假时钟只在 `queue.get()` 时推进到期，覆盖认领、扫描失败、认领失败及退避后重试；`test_held_ordinary_task_runs_after_due_retry_and_is_never_dropped`）。取出后首次扫描抛出 `OSError` 时，到期状态未知，队列项不会被按“无到期任务”释放：Worker 退避后重扫并先认领到期重试，再执行该普通任务一次，每个队列项恰好 `task_done()` 一次，测试结束时显式停止 Worker（`test_scan_failure_at_dequeue_keeps_held_item_and_claims_due_retry_first`）。失效队列项（重复入队已完成任务、任务已不存在）恰好调用一次 `task_done()` 且不阻塞后续任务（`test_stale_queue_item_is_released_once_and_does_not_block_later_tasks`）。等待扫描或到期认领单次抛出 `OSError` 时记录 `task_scan_failed` 并有界退避（≤30 秒），Worker 不退出，普通任务与到期任务仍被处理，测试结束时显式 `stop()`（`test_scan_failure_is_logged_backed_off_and_worker_keeps_draining`）。空队列时扫描失败后无需入队即可在退避到期后自行认领到期任务（`test_scan_failure_on_empty_queue_recovers_without_enqueue`）；`claim_waiting_retry()` 单次 `OSError` 后记录日志并退避，期间仍消费普通任务，随后继续认领到期任务（`test_claim_failure_is_logged_backed_off_and_both_task_kinds_continue`）；启动时已存在的到期任务优先于已入队的普通任务认领，并沿用原 ProcessingTask ID 与远端绑定（`test_due_retry_persisted_before_start_is_claimed_before_queued_task`）。Worker 停止不使用哨兵，只设置停止标记并唤醒有限队列等待（停止标记、唤醒与非阻塞出队共用同一把锁，空队列为可唤醒的有限等待）：空闲停止不写入队列且 `join_idle()` 立即返回，同一 Worker 重启后正常消费、结算新任务（`test_stop_from_idle_settles_nothing_and_restart_consumes_new_tasks`）；停止信号之后、线程退出之前入队的任务保持排队且未结算，重启后按 FIFO 执行且 `join_idle()` 成功（`test_enqueue_after_stop_signal_before_exit_stays_queued_and_runs_fifo_on_restart`）；持有普通任务且处于扫描退避、队列另有三项积压时停止，只结算已取出的那一项一次且不执行它，积压保持原顺序与未结算计数，重启后按序消费积压及新入队任务，全部结算后 `join_idle()` 成功（`test_stop_while_holding_item_in_backoff_settles_only_held_item_and_keeps_backlog`）。本轮未执行真实 ASR 或真实课程转写。
- 2026-12-15，基于 `da55a23` 加当前修改：处理任务的准入失败按原因保留错误码。`LookAuthError` 与 `ReauthRequiredError` 返回 `LOOK_AUTH_REQUIRED`（“同济 Look 登录已失效，请重新登录后重试”），`TongjiAccountError` 保留自身 code 与可执行提示（例如“尚未绑定同济账号，请先前往同济账号管理”），不再统一折叠为 `LOOK_REQUEST_FAILED`。`tests/test_lecture_failure_recovery.py::test_admission_failure_reports_its_own_code` 增加三类断言；安装包内受控复验确认账号解绑后重试返回明确原因且任务不卡住。
- 2026-12-21 Bcut HTTP 412 自动恢复（Mock，假时钟）：`tests/test_bcut_asr_service.py` 验证仅已保存 `task_id` 的结果查询把 412 归为 `ASR_ACCESS_RESTRICTED`（上传会话/分片/提交/建任务 412 不进入）；`tests/test_lecture_failure_recovery.py::AccessRestrictedDeferralTests` 验证 10/20/30 秒三次自动重试、第四次 412 失败、`Retry-After` 延长与超预算结束、恢复沿用原任务/运行/远端 `task_id`、旧笔记成功发布前不变。本轮补充：`test_412_manual_verification_boolean_flag_stops_end_to_end` 覆盖正文文本与 `captcha_required=true` 等布尔标记的人工验证经完整 Worker 调用链保留 `ASR_ACCESS_RESTRICTED_VERIFICATION` 并停止自动重试（`test_manual_verification_boolean_flag_is_flagged` 覆盖客户端解析）；`test_412_poll_state_persists_across_process_exit_after_pending_or_network_error` 覆盖普通处理中响应/临时网络错误后进程退出，原截止时间与已消耗次数经 `record_poll_state` 写盘，重启后按剩余次数继续、到期零查询；`test_progressive_step_uses_the_original_polling_start_after_resume` 覆盖恢复后按原轮询起始时间选择 5/10/20 秒档（不重新从 5 秒档开始）；`test_412_conflicting_recovery_record_fails_closed`、`test_412_missing_or_damaged_staging_record_fails_closed` 覆盖私有恢复记录从 `.staging/<run_id>/recovery.json` 读取，缺失/损坏/绑定冲突拒绝自动恢复；`tests/test_processing_task_service.py` 覆盖普通队列持续非空时到期重试优先认领、一次存储读失败后退避且 Worker 不退出并继续处理普通与到期任务（测试显式 `stop()`）。首次挂起交接（Mock，假时钟/屏障）：`test_412_first_suspend_handover_read_failure_after_lock_release_writes_once` 在解锁之后、Worker 处理 `DeferredRetry` 信号之前注入课次页任务表 `OSError` 读取失败，断言等待记录在锁内只写一次且带 token、Worker 不补写、manifest 保持 `processing` 不写 `interrupted`；`test_412_first_suspend_window_read_keeps_manifest_processing` 与 `test_412_first_suspend_read_with_task_list_failure_never_writes_interrupted` 覆盖锁内读取。认领后重启（Mock，假时钟）：`test_412_claimed_then_restart_open_page_and_retry_resumes_original_task` 覆盖 Worker 认领到期重试后进程退出，重启 `recover_interrupted()` 的缓存刷新使用自身任务服务（不误用默认任务表），打开课次页再从任务中心重试仍沿用同一 ProcessingTask ID、`run_id` 与远端 `task_id`，不重新上传或建任务；`test_412_orphaned_processing_attempt_with_empty_task_table_is_marked_interrupted` 覆盖无运行锁且任务表确认无主时才把响应与 manifest 标为 `interrupted`。未执行真实 ASR、真实上传或真实课程转写。
- 2026-12-22 转写成功后的恢复边界（Mock，假时钟/隔离 Mock）：`tests/test_lecture_failure_recovery.py::test_412_checkpoint_exit_before_promotion_first_retry_completes` 覆盖 generation 提升前退出——Worker 认领后查询远端任务成功、转写检查点写盘，进程在残留 `waiting_retry` 清理前退出；重启 `recover_interrupted()` 标记 interrupted 并保留残留等待记录，任务中心第一次重试经 `_waiting_recovery_point` 校验 staging 转写检查点后从转写后阶段继续并完成，沿用原 run_id 与 Note ID，不新增回放获取、FFmpeg 提取、上传、建任务或结果查询（远端只查询原有两次）。`test_412_exit_after_promotion_before_publish_first_retry_completes` 覆盖提升后、正式发布前退出——残留 `waiting_retry` 已在检查点边界由 `clear_waiting_retry` 清除，重启后第一次重试直接发布已提升 generation，沿用原 run_id 与 Note ID，发布前旧笔记保持可读，无任何 ASR 调用。`test_412_promoted_generation_with_residual_waiting_record_publishes_without_asr` 覆盖残留等待记录仍在时的已提升运行：认领被拒绝时保留残留等待记录和旧发布结果；认领通过后先清理等待记录再发布，不重跑流水线、不做 ASR 查询。 `test_412_checkpoint_recovery_clears_waiting_record_before_publish_exit` 覆盖从本地检查点继续时清除残留等待记录，随后再退出仍可沿用原 run_id 与 Note ID 发布。`test_412_checkpoint_exit_after_clear_task_center_retry_completes_from_staging` 覆盖残留等待记录已在检查点边界清除、进程在提升前退出的窗口：重启后任务不带等待记录，任务中心第一次重试经 `_verified_transcript_checkpoint` 直接从 staging 转写检查点继续并完成，沿用原 run_id 与 Note ID，不新增回放获取、FFmpeg 提取、上传、建任务或结果查询。`test_412_promoted_recovery_point_damaged_or_foreign_fails_closed` 覆盖已提升恢复点缺失校验的拒绝路径：残留等待记录仍在时，已提升 generation 的转写身份绑定冲突（等字节改写）或产物字节数损坏均按 `ASR_RECOVERY_CONFLICT` 拒绝——即使认领通过也不清除等待记录、不发布、不重跑流水线，旧笔记保持可读。本轮补充：`test_412_checkpoint_damaged_after_clear_task_center_retry_fails_closed`、`test_412_checkpoint_missing_after_clear_task_center_retry_fails_closed` 与 `test_412_checkpoint_binding_conflict_after_clear_fails_closed` 覆盖残留等待记录已在检查点边界清除（attempt 持久化 `checkpoint_commitment` 标记）后的同 run 重试——staging 转写检查点损坏、recovery.json 缺失或转写身份绑定冲突时，经任务中心路由与重启 Worker 的第一次重试在课次锁内按 `ASR_RECOVERY_CONFLICT` 拒绝：不发起回放获取、FFmpeg 提取、上传、建任务或结果查询（远端只保留原有两次查询），不发布，manifest 保持原 partial 状态，旧笔记仍可读；`test_task_retry_after_equal_size_transcript_corruption_republishes_verified_content` 同时确认普通 partial 运行（从未进入延迟等待）不受该标记约束，损坏检查点仍丢弃后重新转写并发布校验通过的内容。未执行真实 ASR、真实上传或真实课程转写。
- 2026-12-22 承诺与清理顺序修正（Mock，假时钟/隔离 Mock）：转写检查点边界改为先在 attempt 持久化 `checkpoint_commitment`、再经 `on_waiting_retry_pending` 钩子确认残留等待记录并由 `clear_waiting_retry` 清除，两次写入之间退出时等待记录仍在，重启后仍按同一延迟恢复认领继续。`tests/test_lecture_failure_recovery.py` 新增 `test_412_exit_between_commitment_and_clear_task_center_retry_fails_closed`（任务中心重试注入清理前退出，随后损坏检查点被拒绝）、`test_412_exit_between_commitment_and_clear_restarted_worker_retry_fails_closed`（重启 Worker 再次注入两次写入之间的退出）、`test_412_exit_between_commitment_and_clear_binding_conflict_fails_closed`（转写身份绑定冲突）与 `test_412_promoted_generation_retry_with_failed_claim_fails_closed`（提升后、发布前退出，认领已被改绑）：经任务中心路由与重启 Worker 的重试在课次锁内经恢复点校验或 `verify_task_claim`（`claim_holds`：任务 `running` 且绑定同一用户、账号、课次、操作与 run_id）按 `ASR_RECOVERY_CONFLICT` 拒绝——已提升产物不会被无认领任务直接发布，同 run 检查点继续与同 run partial/note_sync 产物发布前同样校验认领；不发起回放获取、FFmpeg 提取、上传、建任务或结果查询（远端只保留原有两次查询），不发布，旧笔记仍可读。未执行真实 ASR、真实上传或真实课程转写。
- 2026-12-22 认领绑定缺失即拒绝（Mock，假时钟/隔离 Mock）：`tests/test_lecture_failure_recovery.py` 新增 `test_412_waiting_claim_with_missing_run_binding_fails_closed`（重启 Worker 的到期认领恢复前，任务记录缺少 run_id 绑定视为认领缺失，按 `ASR_RECOVERY_CONFLICT` 拒绝，等待记录不清、不新建 run、不发起回放获取、FFmpeg 提取、上传、建任务或结果查询，旧笔记仍可读）、`test_412_committed_retry_operation_binding_conflict_fails_closed_before_attempt`（任务中心重试已承诺 run 时，attempt 记录的操作与任务不一致，在课次锁内、`create_attempt` 之前拒绝——`create_attempt` 未被调用，不新建 run、不调用远端、不发布，manifest 保持原 partial，旧笔记仍可读）与 `test_412_committed_retry_run_binding_conflict_fails_closed_before_attempt`（重试已入队、Worker 认领前 manifest 最新 attempt 换成其他批次，重启 Worker 在锁内、`create_attempt` 之前拒绝，不新建第三个 run、不调用远端、不发布，旧笔记仍可读）；等待分支的恢复现在还要求持久化等待记录携带 token 并绑定同一 run；`test_412_waiting_record_without_token_fails_closed_on_due_claim` 覆盖重启 Worker 到期认领时持久化等待记录缺少 token：视为认领缺失按 `ASR_RECOVERY_CONFLICT` 拒绝，不清等待记录、不新建 run、不调用远端、不发布，旧笔记仍可读。未执行真实 ASR、真实上传或真实课程转写。 本轮补充（发布前认领）：`test_412_parked_record_without_run_or_operation_fails_closed` 覆盖挂起记录缺少 run_id 或 operation 时重启 Worker 的到期认领按 `ASR_RECOVERY_CONFLICT` 拒绝——不清等待、不新建 run、不调用 ASR、不发布，旧笔记可读；`test_412_poll_budget_only_record_is_not_a_parked_resume` 覆盖仅含轮询预算的记录与挂起记录区分，保留原预算并完成恢复；`test_412_waiting_resume_claim_token_must_match_persisted_record` 覆盖重启保留 `waiting_retry`，Worker 到期认领后快照的 `claim_token` 与持久化记录不一致时拒绝恢复；`test_412_committed_retry_missing_task_run_binding_fails_closed_before_attempt` 与 `test_412_committed_retry_with_empty_run_binding_fails_closed_before_attempt` 覆盖无等待的已承诺恢复在任务缺少或为空 run 绑定时于 `create_attempt` 之前拒绝，不新建 run、不发布，旧笔记可读。未执行真实 ASR、真实上传或真实课程转写。
- 第 5 轮发布前回归（Mock，假时钟/隔离数据）。`test_412_waiting_claim_with_missing_run_binding_fails_closed` 由 Worker 到期认领，`test_412_committed_retry_without_run_binding_never_creates_a_run` 复用检查点清理后的退出夹具，由中断状态人工重试入队，并在 Worker 启动前移除持久化 run_id。`test_412_poll_budget_only_record_conflicting_run_fails_closed` 注入绑定其他 run 的无 token 轮询预算，经真实队列执行。三者均返回 `ASR_RECOVERY_CONFLICT`，保持原 manifest 和旧笔记可读，未创建 attempt、调用远端或发布，已有等待记录保留。`test_retry_before_first_run_binding_can_start_reprocess` 验证无 attempt 的课次首次重试仍可创建 run 并发布。未执行真实 ASR、FFmpeg 或上传。

### TASK-03 中断、checkpoint 与发布恢复
- 前置：旧 active_result、新失败 attempt；步骤：模拟重启/LLM坏响应/ASR失败/notes或Note写失败→重试。
- 预期：旧 queued/running 变 interrupted、不自动跑；旧成功产物不丢；note_sync 重试不重复 LLM；已提升 generation 校验失败时拒绝发布并保留旧结果；错误在 task/manifest/cache 一致。
- 类型：自动化（Mock）；覆盖：`tests/test_lecture_failure_recovery.py`、`tests/test_processing_task_service.py`、`tests/test_lecture_manifest_service.py`、`tests/test_lecture_recovery_integration.py`；真实进程崩溃压力非本次范围。
- 2026-12-19 恢复点断言（Mock）：FFmpeg 校验后保存音频恢复点，拿到 Bcut `task_id` 后立即保存并关联运行；转写文件落盘后先保存可校验的转写检查点，再清除音频和远端任务；正文状态单独写入 `notes_status.json`，不再改写 `transcript.json`，确保检查点字节数稳定；读取时优先 `notes_status.json`，sidecar 缺失时才回退旧 `transcript.json` 的 `notes_status` 字段；重新生成复制旧转写输入时会剥离旧正文状态，避免继承上一次完成状态；重启/任务重试优先复用已校验转写检查点（不再提取、上传或创建任务），其次轮询原 `task_id`（只上传一次、只建任务一次），再次复用已校验音频（不重新提取），最后才重新获取回放；轮询临时断网继续查同一任务；建任务超时记为提交未知且不自动重复创建；分片失败有界重跑整次上传。临时音频在转写完成后删除，可重试失败期间保留，发布提升、新运行取代旧 staging 以及移除失败终态任务记录时回收（存在其他活动或同运行任务引用时保留，已发布产物不受影响）。覆盖 `tests/test_bcut_asr_service.py`、`tests/test_lecture_recovery_integration.py`（含转写落盘后、manifest 检查点登记前中断并重启复用转写的用例）。
- 2026-12-19 补充故障模拟断言（Mock）：拿到 `task_id` 后损坏/空字幕只查询原任务，不再上传或建任务（`test_damaged_result_after_task_id_never_reuploads_or_recreates_task`）；建任务明确拒绝（403/429）清除提交意图且修正后可重试（`test_create_task_rejection_clears_submission_intent_and_retry_can_submit`）；远端 `state=-1` 按 `ASR_REMOTE_FAILED` 失败并清除失效任务 ID（`test_remote_terminal_failure_clears_task_and_allows_new_task_on_retry`）；音频记录时长与探测值不符时不复用（`test_audio_recovery_duration_mismatch_is_not_reused`）；普通 `process` 遇到带未解决恢复摘要的失败运行会复用原运行（`test_ordinary_process_reuses_failed_attempt_with_pending_recovery`、`test_ordinary_process_after_unknown_submission_reuses_failed_run_without_new_task`）；恢复文件缺失或损坏时从 manifest 摘要恢复且不重复建任务（`test_retry_with_missing_or_damaged_recovery_uses_manifest_summary_without_new_task`、`test_retry_with_damaged_recovery_after_task_created_polls_original_task`），无摘要或 `run_id` 不符时按 `RECOVERY_RECORD_INVALID` 拒绝（`test_damaged_recovery_without_manifest_summary_fails_closed`）；转写检查点损坏、身份不符、缺少字幕或同字节数内容替换均拒绝复用并在重新转写前清除旧时间线/正文/分析（`test_invalid_transcript_checkpoint_discards_stale_timeline_notes_and_analysis`）；课件超时工作目录位于运行目录之外（staging 根下 `.slides_work_<uuid>`），真实 generation 提升后不发布私有文件且后台清理成功（`test_slides_timeout_work_dir_is_not_published_by_generation_promotion`）；旧产物清理失败时在 ASR 前终止且不替换已发布结果（`test_stale_artifact_cleanup_failure_aborts_before_asr`、`test_stale_artifact_cleanup_failure_keeps_published_result`）；恢复文件缺失且 manifest 摘要缺 `run_id` 或不匹配时按 `RECOVERY_RECORD_INVALID` 拒绝且不建任务（`test_missing_recovery_with_manifest_summary_missing_run_id_fails_closed`）；路由/任务中心流程中，显式 `reprocess` 提交未知后，原任务重试与普通 `process` 均复用原运行且不新增 Bcut 建任务，只有新发起的显式 `reprocess` 可新建任务（`test_ordinary_process_and_task_retry_after_unknown_reprocess_submission_never_resubmit`、`test_ordinary_process_reuses_failed_reprocess_run_with_pending_recovery`）；遗留 `processing` 的显式 `reprocess` 运行在服务重启转为 `interrupted` 后，若提交中/未知或已有远端任务，普通 `process` 复用原运行（提交中/未知不获取回放、不上传、不建任务，已有任务只查询原任务）；仅有音频摘要的中断 `reprocess` 不跨操作复用；新发起的显式 `reprocess` 仍可新建任务（`test_ordinary_process_reuses_interrupted_reprocess_submission`、`test_ordinary_process_reuses_interrupted_reprocess_remote_submission`）。
- 2026-12-20 第二轮 Review 修复断言（Mock）：跨操作恢复后进入 `partial`/模型失败，再携带原 `retry_run_id` 重试继续使用同一运行，不重新提取、上传或建任务（`test_cross_operation_recovery_then_llm_failure_retry_reuses_run_without_asr`、`test_ordinary_process_task_retry_continues_reprocess_run_after_partial`）；恢复记录 `submitted` 缺远端任务但 manifest 可确认原任务时继续查询，未知提交状态字段丢失或任务 ID 冲突时按 `RECOVERY_RECORD_INVALID` 拒绝且不新建任务（`test_partial_recovery_records_fail_closed_or_confirm_original_task`），较新的私有转写检查点不被旧 manifest 远端摘要覆盖（`test_private_transcript_checkpoint_wins_over_older_manifest_remote_summary`），私有转写文件失效时先清除检查点并恢复 manifest 原任务，不重新获取回放或建任务（`test_invalid_private_transcript_keeps_manifest_remote_task`）；删除共享运行的旧失败任务时，其他 `queued`/`running` 任务（含尚未登记 `run_id`）或同 `run_id` 任务仍引用音频则保留，最后引用移除后才回收（`test_deleting_shared_run_task_preserves_audio_until_last_reference_is_removed`、`test_deleting_unshared_failed_task_removes_its_audio`）；Look HTTP 400/403/404/422 按永久错误直接返回且不进入回放退避，408 按超时、425/429/5xx 仍按原次数与退避重试，Bcut 回放刷新同样不重试永久错误（`test_http_client_errors_are_permanent_but_transient_errors_remain_retryable`、`test_replay_permanent_http_errors_fail_once_without_backoff`、`test_replay_transient_http_errors_keep_bounded_backoff`、`test_replay_refresh_permanent_look_error_is_not_retried`）。本轮未执行真实 ASR、真实课程转写或 Chromium 浏览器验收。
- 2026-12-20 第三轮 Review 修复断言（Mock）：私有转写检查点 sha256 校验失败后不再回退到 manifest 的路径/字节数记录，先删除失效转写及下游产物再清除检查点并重新转写（`test_failed_private_transcript_checkpoint_never_falls_back_to_manifest_sizes`）；任务中心对等字节内容损坏的转写重试时重新执行 ASR 并建任务，最终时间线与正式笔记一致且不含损坏内容（`test_task_retry_after_equal_size_transcript_corruption_republishes_verified_content`）；存在旧发布版本时，跨操作恢复到 `partial` 的普通任务经任务中心重试沿用原运行、不新增音频提取或 Bcut 建任务，发布前旧笔记保持可读且最终不产生重复 Note（`test_task_retry_after_cross_operation_partial_reuses_run_and_keeps_published_note`）。本轮未执行真实 ASR、真实课程转写或 Chromium 浏览器验收。
- 2026-12-20 第四轮 Review 修复断言（Mock）：`note_sync` 快速恢复在已提升 generation 上校验转写摘要，等字节内容损坏、截断或私有恢复记录不可解析时按 `GENERATION_ARTIFACTS_DAMAGED` 失败，保留旧 `active_result`、旧笔记与损坏目录，不创建同运行 staging、不重新执行 ASR/LLM，重复重试结果一致（`test_note_sync_partial_rejects_damaged_promoted_generation_without_rerunning_pipeline`、`test_task_retry_after_note_sync_failure_rejects_damaged_promoted_generation`）；产物与摘要一致的已提升 generation 仍直接发布（`test_note_sync_partial_publishes_promoted_generation_verified_by_transcript_summary`）。本轮未执行真实 ASR、真实课程转写或 Chromium 浏览器验收。
- 2026-12-20 第四轮 Review 补丁断言（Mock）：转写检查点通过后的失败处理在 attempt 中保留已校验转写摘要，`note_sync` 失败后私有恢复记录缺失时用 manifest 摘要继续强校验，等字节损坏仍按 `GENERATION_ARTIFACTS_DAMAGED` 拒绝发布（`test_note_sync_partial_rejects_damaged_promoted_generation_without_rerunning_pipeline` 的 `missing_recovery` 子用例、`test_task_retry_after_note_sync_failure_rejects_damaged_promoted_generation`）；generation 路径被普通文件占用时同样拒绝且不重跑流水线（`test_note_sync_partial_rejects_occupied_generation_path_without_rerunning_pipeline`）；首次 `note_sync` 失败时转写已等字节损坏、`transcript.json` 被截断或私有恢复记录损坏，失败处理仍保持 `partial / note_sync`、保留原产物记录与 manifest 摘要，删除私有恢复记录后重试仍按 `GENERATION_ARTIFACTS_DAMAGED` 拒绝（`test_note_sync_failure_keeps_transcript_digest_after_promoted_damage` 的 `transcript_bytes`、`transcript_metadata`、`private_recovery` 子用例）。本轮未执行真实 ASR、真实课程转写或 Chromium 浏览器验收。
- 2026-12-20 第五轮 Review 修复断言（Mock）：`note_sync` 快速恢复在提交发布前按正式读取合同校验已提升 generation 的正文与分析，分析 JSON 不可解析、非法 UTF-8、非对象、`status` 非字符串、可解析但不满足成功合同，以及正文全空白或非法 UTF-8 时按 `GENERATION_ARTIFACTS_DAMAGED` 拒绝发布，保留旧 `active_result`、旧笔记与摘要，不创建同运行 staging、不重复提取音频或创建远端任务（`test_note_sync_partial_rejects_damaged_promoted_generation_without_rerunning_pipeline`、`test_task_retry_after_note_sync_failure_rejects_damaged_notes_and_analysis`）；正文与分析满足发布合同的已提升 generation 仍可直接发布（`test_note_sync_partial_publishes_promoted_generation_verified_by_transcript_summary`、`test_note_sync_partial_reuses_promoted_generation_without_rerunning_pipeline`）。本轮未执行真实 ASR、真实课程转写或 Chromium 浏览器验收。
- 2026-12-20 第六轮 Review 修复断言（Mock）：课次结果读取 `_llm_result_status()` 对 `status`、`overview_status`、`notifications_status` 先确认字符串再判断集合，非字符串值不再抛 `TypeError`；主 `status` 损坏时课次状态仍可读（按 `not_started` 展示）且主动重新处理可入队（`test_damaged_analysis_status_keeps_lecture_state_readable_and_reprocess_enqueueable`）；`overview_status` 或 `notifications_status` 显式非字符串时展示为 `not_started`（字段缺失时保留原内容推断），发布仍成功，任务中心状态与 manifest/active_result 一致报告 `completed`（`test_damaged_overview_status_publishes_and_reports_completed_task`、`test_damaged_notifications_status_publishes_and_reports_completed_task`）；单元级断言见 `tests/test_look_service.py::test_llm_result_status_treats_non_string_status_fields_as_incomplete`。本轮未执行真实 ASR、真实课程转写或 Chromium 浏览器验收。
- 发布失败仍保留旧 active_result，重试不创建重复笔记：既有 `tests/test_lecture_failure_recovery.py::test_note_store_failure_retries_publication_without_repeating_llm`、`tests/test_lecture_processing_service.py` 的发布/note_sync 断言，以及本次恢复集成测试。发布中断时笔记摘要列表同样不暴露未提交结果（首次发布隐藏新条目，重新发布保留旧摘要、旧分析标志及旧标题/课程展示字段），摘要只使用 active generation 的正文和分析，缺失或无效时不回退 Note 原始生成字段；覆盖 `tests/test_look_note_lifecycle.py::test_first_publication_crash_after_note_sync_hides_note_from_summaries`、`test_termination_before_manifest_commit_never_exposes_new_note`、`test_new_run_after_interrupted_replacement_keeps_committed_display`、`test_user_title_edit_during_interrupted_replacement_is_not_hidden`（显式携带 `If-Match`，核对详情与列表标题）、`test_successful_replacement_publishes_new_title_and_course_metadata`、`test_legacy_interrupted_pending_display_masks_unpublished_metadata`、`test_new_run_materializes_legacy_pending_display_before_overwriting_attempt`、`test_cached_restore_does_not_rewrite_active_generation_display`、`test_cached_restore_without_committed_display_ignores_live_metadata`、`test_regenerate_refreshes_note_source_from_current_look_lecture`（提交前详情/摘要保持旧值，提交后名称、日期、日期来源和课次标签同步切换）与 `test_summary_requires_active_generation_analysis`。
- 2026-12-15，基于 `da55a23` 加当前修改：`recover_interrupted()` 现在把残留进度替换为“上次处理已中断，可重试”（`percent=None`，保留已完成的 `detail`），避免任务中心显示“处理已中断 · 正在准备处理”。新增 `tests/test_processing_task_service.py::test_recovery_replaces_stale_progress_with_retry_hint`。安装包内受控复验：停止应用后写入 `running` 任务，重启后 `/api/tasks` 返回 `interrupted` 与该提示；任务中心渲染由 `tests/task_center_ui.test.js` 覆盖，未在安装包界面实际点击重试。
- 2026-12-16：产物一致性由 `tests/test_course_review_outline.py::test_interrupted_second_batch_resumes_from_first_batch_checkpoint` 覆盖：第二批归纳时模拟进程退出，旧提纲保持不变且发布调用为 0；用新 `ProcessingTaskService` 执行恢复，再经 `/retry` 由 Worker 复用第一批检查点完成，断言只发布一次、提纲版本从 1 升到 2、7 节全部纳入。边界：模型与 Look 均为受控替身，不是真实进程被杀。

### TASK-04 移除记录与取消边界
- 前置：A/B 各终态/活跃任务；步骤：单条移除、批量清空、试删活跃任务。
- 预期：只移除本人终态控制记录，不删 Note/产物；批量保留可重试失败任务；无运行中取消接口。
- 类型：自动化（Mock）；覆盖：`tests/test_processing_task_service.py::test_deletes_only_owned_terminal_records_without_touching_artifacts` / `test_bulk_clear_removes_only_completed_and_cancelled_for_owner`、`tests/test_audio_task_center.py`。

### TASK-05 轮询生命周期与错误
- 前置：fake timer/fetch；步骤：queued→running→terminal，模拟隐藏/显示、401/403、5xx/断网及慢响应。
- 预期：活跃约 2 秒刷新、终态停止、隐藏暂停、鉴权停止；网络失败保留结果；课次页共享 TaskCenter 事件。
- 类型：自动化（Node VM）；覆盖：`tests/task_center_ui.test.js`、`tests/task_center_error.test.js`、`tests/look_course_polling.test.js`；真实多标签长时间负载待验收。
- 2026-12-22 `waiting_retry` 前端（Node VM，假时钟）：`tests/task_center_ui.test.js` 的 `test("a waiting_retry task keeps polling, shows its countdown and next attempt, and offers no manual retry")` 断言任务中心把 `waiting_retry` 视为活跃态并继续每 2 秒轮询、状态行显示「等待转写服务恢复」、详情显示「进度已保存，无需重新上传音频 · 第 1/3 次 · 20 秒后自动重试」，不渲染重试/移除/清除已结束任务按钮；`tests/look_course_polling.test.js` 新增两条：课次行在 `waiting_retry` 时阻止处理入口、旧笔记链接仍可读，并显示「… · 第 2/3 次 · 10 秒后自动重试」，1 秒本地计时器推进假时钟后变为「6 秒后自动重试」且不发起结果请求，旧笔记链接节点与操作区保持不变（倒计时只就地更新等待文案，键盘焦点不丢失），任务完成后隐藏并停止计时器；提纲任务的进度与按钮同样保持忙碌、不显示「重试提纲任务」，计时器推进后进度文本就地递减且不发起请求；`tests/look_lecture_presentation.test.js` 覆盖 `waitingRetryText`/`retryAttempt`/`retryCountdown` 的文案与边界。本机执行 `node --test tests/*.test.js` 通过 235 项（含以上 4 个目标文件共 99 项）。未启动本地 ASR、未上传真实音频、未运行真实课程转写。

### FLOW-01 本地音频到可管理普通笔记
- 前置：隔离用户、短合成音频；步骤：上传→转写→编辑→保存→搜索→改写预览→应用→导出→安全删除。
- 预期：owner 与音频引用全程一致，保存回读相同，搜索可命中，改写版本保留，导出及回收符合引用。
- 类型：手动/真实服务；覆盖：AUD/NOTE/AG 对应自动化分段覆盖；**没有一个已确认覆盖所有真实服务的端到端自动脚本**。真实 ASR 本次未执行。

### FLOW-02 Look 到学习与恢复
- 前置：获授权账号/短课次；步骤：课次 process→任务完成→详情/分析/通知→助手问答→导 ZIP→逻辑删除→恢复；另 Mock 中途失败重试。
- 预期：四元身份一致，active_result/Note/分析可回读；通知有证据；旧结果保留，恢复不重新 ASR。
- 类型：自动化（Mock，分段）+手动真实服务；覆盖：`tests/test_lecture_failure_recovery.py`、`tests/test_note_course_export.py`、`tests/test_agent_lecture_continuity.py`；真实 Look+ASR+LLM 全链未在本次验证。

## 8. 运行、显示与已知覆盖缺口

### UI-01 响应式与键盘
- 前置：Chromium 桌面/390px；步骤：打开助手、Tab/Shift+Tab/Escape、切尺寸、展开长表格/公式/动作卡。
- 预期：焦点约束和关闭返回合理，按钮可用，横向内容可控，无 pageerror。
- 类型：自动化（Chromium）+手动；覆盖：`tests/test_agent_accessibility_browser.py`、`tests/test_markdown_math_browser.py`；物理手机/屏幕阅读器未全面验收。

### UI-02 编辑器与详情导航
- 前置：课程入口与笔记入口、干净/脏编辑器；步骤：返回、编辑、保存后助手导航。
- 预期：返回正确来源，脏草稿阻止丢失，初始化完成才允许相关交互。
- 类型：自动化（Chromium/Node VM）；覆盖：`tests/test_note_detail_browser.py`、`tests/test_agent_reliability_browser.py`、`tests/note_detail_navigation.test.js`。

### UI-03 首页录音与文件转写入口
- 前置：生产模板/JS/CSS、隔离 Chromium、模拟麦克风与 ASR；步骤：无文件点击黑色声波→再次点击停止→自动转写→直接编辑；选择文件后点击同一按钮转写；取消文件后再录音，完成录音后再录音；检查权限等待、拒绝、录音/转写失败、重复点击/提交、离页和 320/768/1024/1440px 布局。
- 预期：上传栏只有一个声波操作按钮，依据实际文件选择分发，不把保留的录音引用当成已选择文件；文件分支不请求麦克风；结果回填且可编辑；忙碌期间禁止冲突操作、文本暂时只读；失败保留已有文字；选择新文件清空文字前可取消；录音不调用 Note/Agent 接口。已有个性化弹层隐藏状态不在本条覆盖范围。
- 类型：自动化（Chromium，麦克风和 API 受控）；覆盖：`tests/test_local_recording_browser.py`。真实麦克风授权、音质、FFmpeg 格式转换和 Bcut 成功率待实机验证。

### OPS-01 数据根与单进程锁
- 前置：临时目录；步骤：不同配置加载、同数据根启动第二后端、debug reloader 父子角色。
- 预期：配置优先级明确、同根第二进程拒绝，只有 serving child 启动 Worker。
- 类型：自动化（Mock/跨进程）；覆盖：`tests/test_config.py`、`tests/test_process_guard.py`、`tests/test_processing_task_service.py::test_debug_reloader_starts_worker_only_in_serving_child`；本次不跑跨进程组。

### OPS-02 Electron 包启动和退出
- 前置：构建好的测试包、空闲端口、测试目录；步骤：启动→健康检查→页面→退出，另测试缺后端/端口占用。
- 预期：安装后在 Windows 已安装应用和快捷方式中显示 `LectureMate`，打开同一 Flask 应用，退出时终止本包子进程，故障可见。
- 类型：手动（安装包受控）；覆盖：`desktop/main.js`、`scripts/build_backend.ps1`、`desktop/package.json`。
- 同济账号绑定使用安装包内的无头 Chromium，在没有 Playwright 用户缓存或自定义路径的环境中也应能进入认证流程。源码版缺少浏览器时，绑定和重新认证返回 `503 look_browser_unavailable` 并提示安装运行时。`tests/test_tongji_account_routes.py::test_browser_launch_failure_reports_service_unavailable` 覆盖错误响应与原账号状态保留。[安装包验收](02_TEST_WORKFLOW.md#64-安装包验收)
- 2026-12-15，基于 `da55a23` 加当前修改，用仓库流程重建 `dist\智能语音笔记系统 Setup 1.0.0.exe` 并安装到独立目录。启动后 `GET /api/health` 返回 200，`resources\backend`、`resources\ffmpeg`、`resources\config.bundle.json` 齐全，Electron userData 的 `logs\backend.log` 与数据根的 `logs\lecture-processing.log` 均生成。注册测试用户并创建笔记后关闭主窗口，应用与 `backend.exe` 全部结束、端口释放；重新启动后同一笔记仍可读。受控验证使用 `--no-sandbox` 与 `--user-data-dir`，因此不能证明默认 userData 的桌面启动。
- 2026-12-15 Phase 4.1（同一提交线）：`health` 增加 `pid`，桌面端要求健康响应的 `pid` 等于本次 `backend.exe` 进程号；启动前用连接探测检查端口。受控复验：占用 5123 后启动安装包，未启动后端、未打开窗口，应用退出，`backend.log` 记录“端口 5123 已被占用…”；释放端口后正常启动，`health.pid` 与实际 `backend.exe` 进程号一致。运行期后端意外退出会提示退出码并退出应用（提示文案未在交互桌面确认）。
- 2026-12-15 修复：`desktop/main.js` 增加单实例锁、后端工作目录固定为可写 userData、后端 stdout/stderr 写入 `logs\backend.log`、Windows 用 `taskkill /T /F` 结束进程树（含 5 秒超时与失败回退）、启动早期退出直接报告退出码与日志路径；`run_backend.py` 配置处理诊断，安装包才会写 `logs\lecture-processing.log`。
- 2026-12-16：就绪探测抽到 `desktop/backend_probe.js`，每次探测只完成一次（请求超时由 destroy 统一触发重试，成功/失败后清理计时器）。`tests/desktop_backend_probe.test.js` 覆盖：PID 匹配即通过、PID 不符拒绝、503 后重试成功、后端已退出立即失败、响应挂起时按总超时失败且重试次数有界。安装包复验：端口冲突仍未启动后端、未开窗口且日志留痕；正常启动 `health.pid` 匹配；关闭后应用与后端进程为 0。
- 覆盖：`tests/desktop_startup_guard.test.js`、`tests/desktop_backend_probe.test.js`、`tests/test_stage0.py::test_health_reports_the_serving_process_for_desktop_identity`。
- 未完成：当前代理会话的受限令牌无法在 `%APPDATA%` 下创建子目录，Electron 默认 userData 启动被环境阻断，验证改用 `--no-sandbox`、`--user-data-dir` 与隔离数据根完成；覆盖安装、真实桌面双击启动、实体麦克风与真实 Look 账号的主流程仍待人工验收。清理检查时没有运行中的 FFmpeg，因此“FFmpeg 子进程随应用结束”仅由 `taskkill /T` 的实现和正常退出观察支撑，未单独复验。

### OPS-03 注册并发与非事务边界（待验证）
- 前置：独立临时用户存储；步骤：受控同步两次注册读改写，核对重复用户名和两个独立用户是否都保留。
- 预期：业务应拒绝重复且不丢另一用户；当前 `auth_service.register_user` 没有包住读改写的业务锁，不能承诺此结果。
- 类型：待补自动化/手动隔离实验；覆盖：**未确认有此专项断言，本次未复现**。记录为源码风险，不扩展本任务修复。

### OPS-04 处理诊断日志与错误反馈
- 前置：隔离数据根、可写与不可写的日志目录；步骤：启动桌面后端入口检查 `logs\lecture-processing.log`，模拟日志目录不可写，触发登录过期与账号未绑定。
- 预期：`run_backend.py` 与 `app.py` 都写入 `diagnostics_ready`；日志目录不可写时退回终端输出且不阻止启动；`LOOK_AUTH_REQUIRED`、`no_bound_account` 等错误保留可执行提示。
- 类型：自动化（Mock/跨进程）；覆盖：`tests/test_processing_diagnostics.py` 的 `test_run_backend_startup_configures_diagnostic_log_for_packaged_entry`、`test_unwritable_diagnostic_log_falls_back_to_terminal`、`test_expired_look_login_is_reauth_action`，`tests/test_lecture_failure_recovery.py::test_admission_failure_reports_its_own_code`，以及 `tests/test_look_note_lifecycle.py::test_regeneration_with_expired_login_asks_for_reauth`（重新生成分支）。安装包内受控复验确认 PyInstaller 后端写出 `logs\lecture-processing.log`，并可用 `backend.log` 定位启动失败。

## 9. 维护

新增功能按模块追加稳定编号，不重排旧编号。删除功能保留“下线”断言或说明。每次只更新受影响用例的步骤、预期和实际覆盖；断言被修改、移除或改 Mock 边界时，同步撤回不再成立的覆盖结论。执行结果放 [测试流程的记录格式](02_TEST_WORKFLOW.md#7-结果记录与门槛) 指定位置。
