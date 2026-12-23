# LectureMate 核心技术实现

> 日期：2026-10-25；源码基线：`6f01e02f6888bf1774647b05316b860ef805e970`。
> 状态：当前技术参考；工具清单、集合身份、诊断及处理提案在 2026-10-29 对照 `e40d551` 增量核对，其余机制沿用原基线；本轮仅静态核查，历史执行结果不更新。
> 2026-11-30 基于 `a8be828` 的本轮修改核对整学期提纲的入队、分批保存和恢复合同。
> 2026-11-30 基于 `729bd4c` 的本轮修改核对本地音频、学习助手录音和对话文本的限额。
> 2026-12-01 基于 `7ee34cd` 的增量修改核对 Look 笔记正文的生成输入和课件发布。
> 2026-12-03 基于 `bc4af71` 的本轮修改核对 §6.4 的提纲响应校验和自动重试。
> 2026-12-06 基于 `691c66d` 的增量修改核对 §6.5 的课堂字幕合同。
> 2026-12-06 基于 `5973d96` 的增量修改核对 §6.5 的课堂通知回看合同。
> 2026-12-06 基于 `7f7b438` 的增量修改核对 §6.5 的回放课件同步合同。
> 2026-12-07 基于 `0f2d005` 的增量修改核对 §6.5 的课件翻阅与恢复跟随合同。
> 2026-12-13 基于当前源码增量核对 §2 的课程发现工具（`list_course_terms`、`search_school_courses`、`list_followed_courses`）、意图路由、会话内课程候选上下文与学期守卫；其余机制沿用上述基线，真实 Look 会话未在本轮验收。
> 本文解释代码已经采用的机制。设计理由如无历史决策记录，均作为从实现得到的分析；不将“可支持”写成“实测通过”。整体关系先看 [架构](04_ARCHITECTURE.md)。

## 1. 数据模型、正文版本与文件

### 1.1 为什么 Note 不直接塞入所有课程产物

`services/note_service.py:normalize_note` 把普通/课程笔记统一成 Note：

| 字段组 | 作用 |
| --- | --- |
| `id`、`user_id`、`username` | 本地对象身份和所有者 |
| `title`、`content`、`tags`、`folder_id` | 标题、当前正文和分类 |
| `source_type`、`source` | manual / look / course_review。课堂笔记包含账号、课程和课次，课程提纲包含账号和课程 |
| `title_origin`、`content_origin` | 区分生成与用户修改，防止后续同步覆盖用户修改 |
| `analysis`、`artifacts`、`audio_filename` | 结构化分析和转写/时间线/课件/音频引用 |
| `rewrite_versions`、`rewritten_content` | 原文或处理结果的完整文本记录；局部结果可能只是片段，不是 delta 或 Git 分支 |
| `note_state`、删除令牌、时间戳 | active/deleted 与安全恢复依据 |

大的转写、图片、音频不重复塞到列表 JSON，详情按需读取。Look Note 的有效正文/分析来自当前发布 generation 的投影；`_active_look_projection` 会核对 manifest 和产物身份。无效课程记录可暂时不可见，普通 Note 更新仍需保留其底层原始记录，不能因为列表过滤就覆盖掉它们。

旧标注字段 `key_sentences` 已从 Note 模型和业务写入流程移除：`normalize_note` 不解析或输出该字段，API 响应与导出不包含旧标注；编辑、改写、恢复、移动、Look 同步/回滚等目标记录更新按当前模型落盘。读取旧记录时忽略残留字段，不做批量迁移或清理。

### 1.2 版本冲突怎样阻止旧草稿覆盖

`note_revision` 对 normalized Note 的稳定 JSON 做 SHA-256，运行时通过 ETag / revision 暴露；**不在标准 Note JSON 增加持久 revision 字段**。旧标注字段不在 normalized Note 中，其差异不影响 revision、并发冲突判断或 Look 回滚比较；版本校验仍沿用现有规则。更新/删除已有 Note 及相应改写、分类等条件写接口必须带 `If-Match`：缺失或无效为 428，版本变化为 409。新建、后台发布和 Agent 内部快照提交有各自契约，不是一切写入都要求此 HTTP 头。

`commit_note_changes` 的顺序是：持 Note 变更锁 → 重新读存储 → 检查 owner 和 revision → 只替换目标 Note → 原子写。长 LLM 计算在锁外，提交时重新验证，避免模型等待阻塞全部编辑。更改正文时保留原文版本，Look 用户编辑标记为 `user_modified`。

编辑器冲突时保留草稿，可先保存本会话草稿、加载最新版本再恢复；恢复不绕过条件写。`create_or_update_look_note` 同步时保留用户标题与用户修改正文，分析/产物可以跟随有效 generation 更新。因此“重新生成成功”不必然意味着覆盖用户编辑正文。

依据：[note_service.py](../../services/note_service.py)、[note_routes.py](../../routes/note_routes.py)、`static/js/main.js:withNoteRevision`；断言：NOTE-04、`tests/test_note_consistency.py`。

### 1.3 单文件安全与删除恢复

`storage_service.atomic_write_bytes` 在目标同目录建临时文件，flush/fsync 后 `os.replace`。写失败保留旧文件并清理临时文件；这解决文件写一半的问题，不会自动锁住每个业务“读→改→写”。

普通笔记删除协调 Note 引用、文件身份、`audio_file_lock` 与删除意图 journal：先确认可提交，再回收不再引用文件；失败由 `recover_manual_note_deletions` 继续恢复。它在请求前钩子调用，所以 GET 也可能触发存储初始化/清理，不能用 GET 等同“无本地副作用”。Look 删除则保留 tombstone 和课程产物，恢复受 manifest、令牌、课次锁及活跃任务约束；逻辑删除不等于销毁 owner 可访问的全部旧文件。

文件访问经 `artifact_service.owned_artifact_path` 校验用户目录与越界，不能信任模型或客户端任意路径。无跨文件事务，发布及删除靠专门恢复协议；详见第 5 节。

## 2. Voice Agent 工具循环和执行边界

### 2.1 从一句话到受控工具

`POST /api/voice-agent/query` 接收 `text`、`conversation_id`、`note_context`、`page_context`。文字为 1–6000 字符。先验证当前 Note、选区及音频归属，再向 ConversationStore 申请该会话执行权。

`run_voice_agent` 先处理已下线指令和可确定的历史讲解引用/编辑、明确当前音频保存等路径；并非每句指令都必须先让模型猜工具。常规路径向 OpenAI-compatible Provider 发送系统规则、上海当前时间、压缩历史、用户输入和已经验证的页面摘要。

```mermaid
sequenceDiagram
  participant UI as 助手面板
  participant Route as query路由
  participant Store as ConversationStore
  participant Agent as run_voice_agent
  participant LLM as 模型
  participant Service as 受控业务服务
  UI->>Route: text / conversation / page context
  Route->>Route: 登录、CSRF、限流、上下文校验
  Route->>Store: begin，设置 busy
  Store-->>Agent: 有界历史
  loop 有预算的模型与工具轮次
    Agent->>LLM: messages 与白名单 tools
    LLM-->>Agent: 文本或 function calls
    Agent->>Agent: 参数、意图与权限校验
    Agent->>Service: 查询、直接执行或建立提案
    Service-->>Agent: 真实结果或错误
  end
  Agent-->>Route: 回答、当轮记录和受控资源
  Route->>Store: finish，保存历史并释放 busy
  Route-->>UI: answer / navigation / previews / actions
```

`TOOLS` 当前共 **29 项**（2026-12-13 按本轮源码核对；本轮新增 3 项只读课程发现工具），以下是当前工具清单的主维护位置，不是可任意扩展的动态函数执行器。短录音识别、历史回答编辑、预览 apply 和提案 confirm/cancel 是额外 API/分支，不计作模型工具。

- 帮助：`get_assistant_help`；回答合同见下述“帮助回答”。
- 课程/笔记/任务/文件夹读取与导航：`search_courses`、`list_course_terms`、`search_school_courses`、`list_followed_courses`、`list_lectures`、`get_lecture_status`、`list_lecture_note_statuses`、`search_notes`、`get_note_detail`、`open_note`、`get_lecture_overview`、`get_lecture_notifications`、`search_lecture_transcript`、`read_lecture_transcript_window`、`list_tasks`、`get_task_detail`、`list_folders`。
- 处理或直接执行：`classify_notes`、`audio_note`、`process_note`；只准备编辑预览：`prepare_note_edit`。
- 只建提案（七类，与 ActionStore handler 注册一致）：`save_note_result`、`move_note_to_folder`、`retry_failed_task`、`process_lecture`、`reprocess_lecture`、`regenerate_lecture_note`、`delete_look_note`。

精确参数以 `voice_agent_service.py:TOOLS` 和 `_validate` 为准；`process_note.operation` 为 summarize/search/classify/rewrite/explain，`save_note_result.mode` 为 append/insert/version/replace，必须引用会话真实结果，insert 的锚点及方式与预览绑定。旧下线记录或 `docs/voice_agent/tools.md` 中的完整枚举只对应其历史基线，不能替代本节。

**帮助回答**（2026-11-01，基于 `8941ddd` 本轮增量修改核对，仅覆盖帮助工具、提示词和回答后处理）：

`get_assistant_help` 保持只读，不读取用户资源、不创建提案，返回 `{introduction:string}`。`topic` 默认 `capabilities`，提供简短分类介绍；只有用户明确要求详细或完整功能介绍才传 `detail:true`（严格布尔值，只展开 capabilities）。具体帮助使用 `courses/notes/tasks/organization/audio/limitations`，身份使用 `identity`；`greeting/acknowledgement` 简短回应，不重复自我介绍。原有 `clarify_*` 目标澄清主题保留。

确认问题使用 `topic:confirmations`，可传 `operation` 限定单项：七类提案工具名称，或 `classify_notes/audio_note/process_note/read_only`。省略时说明七类确认操作及直接执行的例外，不附带完整功能介绍。实际确认与权限边界仍由第 4 节及 ActionStore 控制，帮助文本不授权执行。

纯帮助轮次最终采用该主题的服务端文本，避免模型扩充未实现能力；与实际查询混合时，仍保留业务工具结果回答路径。无工具依据的功能或确认规则回答进入既有受限工具纠正流程，不能用自由文本虚构确认政策。不截断业务回答，也不更改写操作的授权规则。主题选择和详细程度由模型依据当前用户语义选择；Mock 回归不代表真实模型对所有问法的路由成功率。

| 新增工具 | 参数与结果合同 | 行为边界 |
| --- | --- | --- |
| `list_lecture_note_statuses` | 必填 course_id；可选 account_id、scope=previous/course、lecture_ids（最多 200 个合法 ID，空数组为空集）、limit、offset；返回 lectures 及 total/selection_total/offset/next_offset/query_key 等分页字段，调度层另记录 scope_total | 查询历史已列集合或整门课；每页最多 50 且按反馈大小缩页；不返回正文、不触发处理；next_offset 非空时须续页，未查全不能声称完整 |
| `process_lecture` | 必填 account_id/course_id/lecture_id；返回 action | 针对无 Note/发布结果的首次处理；失败/中断任务优先检查原任务 retry，活跃任务不重复建立；只有确认后才入队 |
| `reprocess_lecture` | 必填 account_id/course_id/lecture_id；返回 action | 从头获取回放并重新 ASR 的高开销操作；用户须明确要求并点击确认，不能作为 regenerate 失败的自动替代 |
| `list_course_terms` | 无参数；返回 account_id、terms[{id,label,code}]、default_term、total、truncated | 只读当前账号可用学期；按 Look 返回顺序，最新学期在前作为默认；没有可用学期时返回 `LOOK_SEARCH_TERM_REQUIRED` |
| `search_school_courses` | 必填 title（≤60 字符且含字母或数字）；可选 teacher（≤60）、term、page（1–100）、enrollment=all/not_enrolled；返回 account_id、source=look_catalog、term{id,label,code}、term_defaulted、courses[{id,name,teacher,class_name,semester}]、page/per_page/matched_total/upstream_total/scanned_pages/has_more/truncated/filtered_incomplete | 复用 Look `search_teaching_classes`；每次只查一个学期，term 接受学期 ID 或代码，省略时用最新学期并标记 term_defaulted；用户文本明确学年季节时由服务端换算学期并拒绝不一致的 term，无法确定（如「上学期」）返回 `LOOK_SEARCH_TERM_AMBIGUOUS`，未知学期返回 `LOOK_SEARCH_TERM_INVALID`；教学班按 id 独立成行；用户文本要求未选/选课外课程时服务端强制 `enrollment=not_enrolled`，先读取完整已选课程再作差集，只发起一次 Look 聚合，匹配集超过 50 条或上游截断时返回 `filtered_incomplete`；只读，不返回回放、笔记或处理权限 |
| `list_followed_courses` | 可选 query、course_id、limit、offset；返回 courses[{id,name,teacher,class_name,semester}]、followed_total、matched_total、total、selection_total、offset、next_offset、truncated；传 course_id 时返回 followed 布尔值、course_id 和该教学班记录 | 只读当前用户当前账号的关注记录，query 匹配课程名或教师；`followed_total` 与 `matched_total` 区分「没有关注」和「关键词无匹配」；按教学班 ID 精确查询关注状态，不按课程名称推断；关注只表示导航收藏，不代表已选课程或拥有回放、笔记、处理权限 |

2026-12-13 按本轮源码核对（覆盖课程发现工具、意图路由、候选展示与生命周期、学期守卫）：三种来源统一返回 `id/name/teacher/class_name/semester`；`search_courses` 仍只查已选课程，全校开设或旁听课程走 `search_school_courses`，关注课程走 `list_followed_courses`。回答证据按查询范围收紧：全校、关注、学期问题分别要求对应的查询工具成功执行；明确课程事实（含数量、教师、是否关注）不允许走普通交流路径。未选课程由服务端执行差集，不再要求模型重复查询已选课程。课程查询成功后由服务端在回答后追加带序号的教学班列表（最多 10 条），保存的候选与该列表严格一致；只问数量或教师时不追加列表，也不建立候选。按序号、教学班 ID、唯一课程名或唯一教师选择时由服务端核对：序号越界返回 `COURSE_SELECTION_RANGE`，多个或无法解析的序号返回 `COURSE_SELECTION_AMBIGUOUS`；选择成功即写入焦点，只有整句就是选择的轮次才由服务端返回「已选中《课程》，教师，教学班 ID」，选中后再问课程内容等问题保留模型回答。会话内 `course_context` 只由 `ConversationStore` 提供，不再根据历史工具结果恢复；状态优先级为「账号失效/切换 > 纯统计问题保留旧列表 > 交付成功才替换 > 失败不提交」：账号失效即使本轮是数量问题也会清除，模型最终失败时既不展示新列表也不提交。已选教学班的 `focus` 在后续追问中继承，服务端强制使用该教学班 ID 查询关注状态（本轮明确选择同样生效，「第二个我关注过吗」按第二个教学班查询）；关注意图分三类：出现「它/这门/这个教学班/该教学班/第N个」等单班指代时按该教学班查询，只有明确的账号列表表达（哪些、所有、列出、我的关注）才不传 `course_id`（复数「它们」指该列表，不算单班指代），其余整句只问关注与否的也按当前教学班处理；判定逐个检查承载关注词的分句：笔记、任务等其他资源分句和取消关注等写操作只跳过自身，既不会让同一请求里的课程关注问题失效，也不会被前面的无关分句挡住；「关注和选课有什么区别」这类概念问题、分句内的笔记收藏都不强制查询。单班关注目标在请求开始时固定一次（本轮选择或继承焦点 + 已验证账号），工具参数、返回证据和最终回答共用该身份，同一轮后续读取不会移动它；没有已验证教学班时直接澄清，本轮既不读取账号关注列表也不执行其他课程读取，已有候选和焦点保持不变，账号已切换或失效时优先返回账号变化提示，模型自行提供的 ID 会被剥离，不能成为业务身份。精确关注查询只充当回答证据，不参与候选列表竞争：无论它在全校搜索之前还是之后执行，展示的都还是那次搜索的列表。最终回答先确定关注或选择结论，再由服务端追加候选列表，并由交付结果决定保存内容：打印给用户的列表与保存的候选严格一致，读取了但没有展示的列表既不替换候选，也不改变来源、筛选条件、分页位置或焦点（本轮明确选择只更新焦点，且必须有用户仍看得到的列表才生效，不能凭未展示的读取建立候选），因此被回答替换掉、没有展示的列表不会进入下一轮选择。读取笔记、任务等其他资源成功时同时结束课程候选列表的展示、保存和可继承的教学班选择，读取失败则三者都保持不变；同一轮之后再有课程读取，只有真正展示给用户的新列表才能重新建立候选，且不会恢复已结束的选择，空结果或未展示的读取也不能撤销这次结束，本轮已固定的关注查询身份不受影响；关注结论只来自工具证据：`ok` 必须为 `true`、`followed` 必须为布尔值、返回的 `course_id`/`account_id`/课程实体 ID 都必须与固定目标一致，纯列表读取不能充当单班证据；没有有效证据时返回「暂时无法确认…关注状态」，不回退到模型猜测。纯关注状态问题由 `followed` 生成回答；复合问题中教师、课程名等可验证字段由服务端依据已验证实体作答（记录里没有该字段时说明未提供，不采用模型给出的值），其余内容仅在措辞不含关注/收藏/订阅、也不含其他教学班 ID 时保留，否则只给出已核验结论并请用户单独再问；「收藏」是关注的自然语言别名，同样要求本轮关注查询证据。关注列表每页 10 条并给出 `next_offset`；只有整句就是「下一页/上一页」时才继承上一轮条件（单独的「继续」不算翻页），全校课程继承课程名、教师、学期、未选条件和页码，关注列表继承关键词和 `limit`，模型重传的课程名、学期或关键词一律忽略，翻页来源与当前列表不符返回 `COURSE_PAGE_SOURCE_MISMATCH`，第一页和最后一页直接提示而不重复查询；翻页轮次只能执行该列表的读取，同一页只读一次（重复调用复用已读结果，不再查询 Look），模型未成功读取时不会声称已翻页，当前候选保持不变，轮数预算耗尽但未读到该页时同样不提交新候选，读取该页之后才失败、超时或最终交付失败的轮次也不提交，保存的来源、筛选条件、页码、候选与焦点整体保持失败前的状态；「接下来帮我查一下高等数学」这类复合表达按新查询处理，不继承旧条件。「这学期」「上学期」返回 `LOOK_SEARCH_TERM_AMBIGUOUS` 先澄清；只给自然年份时按「该年秋季 + 该年春季」换算候选，多于一个即澄清。上下文只保存定位身份，权限、回放和笔记状态仍须重新查询。选课外课次读取复用既有 Look 课程解析（已选走账号课程列表、仅目录可见走搜索详情，不以已选或关注作为额外前置条件），回放、关注/取消关注和课外处理仍不在本阶段，见[功能清单](01_FEATURES.md#7-学习助手voice-agent)。课程发现的归一化、学期解析、未选过滤、候选展示与选择集中在 `services/agent_course_discovery.py`；真实 API 多轮链路见 `tests/test_agent_course_discovery_flow.py`。

集合每项含 id/title/note_id/note_status/has_content/note_validity_verified/processing_status/query_status。`has_content` 只在有效发布且持久化正文非空时为 true；Task completed 不能替代 Note。读取失败时 query_status=failed、error_code=LECTURE_STATUS_UNAVAILABLE、状态 unknown、has_content=null，不能报告为“无笔记”；失败及未查范围需要单独说明。

`_validate` 拒绝未知名称、多余参数、错误类型/枚举/范围/日期/ID；`_execute` 再查当前 owner、账号和资源。模型文本中的“已保存”不是业务凭据，实际副作用以服务结果为准。缺少资源事实依据可进行受限工具纠正；纠正路径过滤写提案和分类工具。未知/失败工具不应被无关成功结果抹去，同目标纠正成功才可消除对应失败。

源码：[voice_agent_service.py](../../services/voice_agent_service.py)、[voice_agent_routes.py](../../routes/voice_agent_routes.py)；用例 AG-02～AG-06、AG-16。

### 2.2 搜索、阅读与打开为什么分开

搜索返回候选及 ID，不代表用户要导航；`get_note_detail` 才读取正文，`open_note` 只检查并返回导航元信息。服务端保存候选顺序和筛选依据，多个候选不能由模型悄悄再缩小成第一篇；不完整列表也不能当作唯一命中。

**课程候选的交付合同（I01–I06，S13-23～S13-30 的判定依据）**

1. **I01 交付即存储**：追加给用户的页码、序号就是保存的 `course_context`；模型读过的页若没有打印，不得改写候选。
2. **I02 查询身份**：同一查询的后续页只作为回答证据（计数、总数），不替换已交付页；用户明确换成另一个查询时开启新列表。交付的列表来源由**用户措辞**决定（`requested_list_source`：全校/教学班列表 vs 关注列表），因此同一轮里模型顺带读取的另一种列表不会顶掉用户要的那份，工具调用顺序不影响结果；该来源的新查询即使没有结果，也不得复用更早的列表。**首次查询只交付第 1 页**：模型在同一轮里读了第 2 页，也只是回答证据，不能变成用户看到的列表（第 1 页缺失时不交付任何列表）；第 1 页即使晚于第 2 页读取，也优先交付。`page` 与 `offset` 两种分页共用同一套位置判定（`page_position`）：`0` 是合法起始位置，缺失才是未知，因此关注列表 `offset=0` 与全校课程 `page=1` 都算首页。
3. **I03 序号即目标**：用户看到的第 N 项就是下一轮「第 N 个」实际查询的教学班；越界报 `COURSE_SELECTION_RANGE`，多序号报 `COURSE_SELECTION_AMBIGUOUS`。同一回答只允许存在一份可选择列表：模型自写的同批教学班表格会被服务端移除，知识/笔记类表格保留。
4. **I04 焦点来源可信**：焦点只来自唯一查询或用户明确选择（`selection_basis=explicit_selection`），且只在仍被列出的候选中存活。
5. **I05 跨资源生命周期**：成功读取其他资源后**焦点**结束；**候选列表**按第 8 条判定（用户点名的列表不受同轮助手读取影响）；失败读取保留原候选；已结束的列表不得被同一轮后续读取复活。
6. **I06 服务端拥有事实**：关注状态、教师、课程名、教学班 ID 只由已验证数据作答；模型文本不得矛盾，也不得重述未验证事实；关注与知识同句混写时按保守降级处理（宁可请用户单独再问，也不输出矛盾结论）。同句混写时只保留**转折之后、且不含关注词、未验证事实或资源状态（回放/权限/笔记/作业/任务/已选/关注/收藏/访问）的连续解释片段**；只清理**短的、点名教学班/课程的孤立残句**（如「教学班 79672）」），正常的编号行（「1）矩阵初等变换」）和成句内容一律不动。
7. **子请求不得丢失**：用户在一个请求里同时问了另一类资源（如「顺便查一下我的笔记」）且工具已答复时，该结果必须出现在最终回答里。模型漏写或被上面的守卫删掉时，服务端用**已验证的计数**补一句（`note_delivery_line`）：计数只取搜索报告的总数（`matched_total`/`total`），页长、被截断、被省略或 `budget_short` 的结果一律不推断；关键词取该次工具调用自己的 `query` 参数（`query_key` 是内部指纹，绝不展示）；读取失败如实说「没有完成」。**与已验证总数矛盾的句子会被移除**（错的「共 N 篇」、有结果却说没找到、零结果却说找到），再由可信摘要补位，绝不把两个数字并排给用户。该补充幂等，交付列表前后各执行一次。
8. **用户点名的列表不因同轮助手读取而消失**：`candidates_from_turn` 只在 `requested` 为空时让另一类资源的成功读取结束列表；`next_context` 先看本轮**实际打印**的页，再考虑 `ended`。修订后的 I05 语义是：**焦点**在资源切换时结束，**候选列表**只按「用户是否点名 + 本轮是否实际打印」决定，两者不再用同一个条件。

课次焦点只有在唯一查询或用户明确选择后建立，保存 account/course/lecture 三元身份，避免“第二节”续问漂移到列表最后一节。日期排序使用可靠真实时间，月内课次序号不能代替日期；部分时间未知时不承诺全局最新。

“其中/这些课次”绑定之前实际展示的集合；连续同查询分页会合并候选。多序号/范围由 `_lecture_ordinals` 解析并去重，歧义、越界或不支持的范围不能退化成首个目标，也不能授权单篇自动导航。集合查询不使用单课次焦点改写全部目标，逐页读取时保留原查询范围计数；断言索引见 AG-17。

`agent_resource_links.links_from_turn` 从成功工具结果生成受控链接（最多 8 个）；业务导航入口再次核验权限。前端导航前检查编辑器草稿；工具 open 成功只代表获准提供导航，不代表浏览器已经到达目标页面。

### 2.3 有界执行的取舍

| 预算 | 当前默认值 / 含义 |
| --- | --- |
| 常规模型轮次 | 5；分页可扩展，循环硬边界 15 |
| 总工具调用 | 10 |
| 当前消息序列化上下文 / 单工具结果 | 24000 / 8000 字符 |
| Agent 循环请求预算 | 75 秒，模型调用前和工具执行前检查 |
| 单次模型请求 | 最多 30 秒且不超剩余预算；Agent SDK `max_retries=0` |
| Provider 回答限制 | 工具模式文本超过 100000 字符拒绝；显式未完成响应拒绝 |

这些是应用限制，不是 token 上限，也不是 75 秒内强制杀死任意工具 I/O。同步 Look/文件/其他工具有自身等待路径，前端 query 约 90 秒超时后仍需恢复状态核对。没有流式生成或自动长文分段返回；完整回答不会随意截断后当作成功。

超限时的处理顺序（`run_voice_agent`）：先让**同一条列表**中已被后续页取代的中间页离开（`_blank_superseded_results`：同工具、同账号/课程/筛选/查询，且位置严格靠后；首页锚点、最新页和失败结果永不替换，失败读取也不能成为替换其他页的依据，参数无法解析的读取不参与），再按整轮丢弃最早历史（最新一轮历史保留），最后才缩短刚读到的分页结果——只有带 `offset` 游标的列表（课次、笔记）允许缩短，`next_offset` 指向第一条未见行；**一行也放不下时返回空页并保留本页游标（`budget_short=true`，提示「本轮无法读取，请缩小查询范围」而非重试本页），绝不推进到未见行之后**；按页号分页的全校课程保持自然页，不会凭空造出 offset。只有这些都不够时才返回 `CONTEXT_LIMIT`。课次集合身份随每页到达即时累积（`g.agent_lecture_context`），因此丢弃旧页不会让「这些课次」失去集合依据。

query 路由的 `_trace_query` 生成关联 ID，响应头为 `X-Agent-Request-ID`，字典形状的 data 同时含 request_id；日志可关联模型轮次、工具调用和耗时。次数/轮次耗尽分别为 `AGENT_CALL_LIMIT` / `AGENT_ROUND_LIMIT`，软期限为 `AGENT_TIMEOUT`；工具、模型连接/协议等错误仍按各自错误码处理，不把未知异常正文直接展示给用户。集合中断可保留已查/未查/失败范围；这不等于所有普通读取都有完整部分结果恢复。

### 2.4 课堂原始转写检索

2026-11-30 按 `e2027c3` 核对转写检索工具、课次定位和返回结果。

`search_lecture_transcript` 一次检索一节 Look 课，`query` 为最多 80 字符的关键词或短语。在当前课堂笔记页可省略标识，显式指定目标时同时传 `course_id` 和 `lecture_id`，`account_id` 可选。课次有歧义时先请用户选择。

服务端校验 Look 账号、课程和课次的访问权限，核对笔记对应的已发布结果，再通过 `load_note_transcript` 读取带时间戳的分段。匹配可跨分段并忽略少量标点和空白。工具最多返回 8 个命中片段，每段包含 `text`、`start_seconds` 和 `end_seconds`，时间相对于回放开头。还有其他命中时 `truncated` 为真。检索只读，复用已有转写产物。

模型可以换关键词再查。回答应引用片段原文和回放时间，发言人无法辨认时说明情况。关键词未命中只说明已检索的片段中没找到，转写不可用时直接反馈无法核实。人工检查步骤见 [S11](../voice_agent/TEST_GUIDE.md#s11-用原始转写核实课堂细节)。

2026-12-10 增补按时间窗口读取（基于本轮改动，未重新验收本节其他内容）。`read_lecture_transcript_window` 只作用于当前 Look 课堂笔记对应课次，参数只有 `start_seconds` 和 `end_seconds`，不接受课程、课次或文件路径；试图改指其他课次会被参数校验拒绝。默认读取开头 300 秒，单次窗口最多 600 秒。

单次返回按**完整工具结果**的序列化大小控制，不只看正文：正文预算约 6000 字符，服务层先测出 `note_id`、账号/课程/课次和 `focus_lecture` 等外层字段的实际大小，再把剩余预算交给窗口载荷（另留 200 字符给提示字段），因此整个结果始终低于 8000 字符上限。超预算时按整段丢弃末尾分段，而不是让整次读取因 `RESULT_TOO_LARGE` 失败；此时 `truncated` 为真，`covered_until_seconds` 是实际返回的最后一段时间，`window_capped` 标记窗口被截到 600 秒上限。

2026-12-10 增补本地读取边界（基于本轮改动，未重新验收本节其他内容）。当前页面已明确是哪条 Look 笔记时，`search_lecture_transcript` 和 `read_lecture_transcript_window` 不再调用 Look 目录接口：服务端确认笔记属于当前用户、Look 账号仍归属该用户，并用 `outputs/users/<user>/...` 下与笔记、账号、课程、课次一致的 manifest 身份校验、核对 `active_result.note_id` 等于该笔记后，直接读取已发布的转写产物。任一校验不符仍返回 `LECTURE_TRANSCRIPT_UNAVAILABLE`，没有当前 Look 笔记时返回 `LECTURE_TRANSCRIPT_TARGET_REQUIRED`。模型回传的账号、课程、课次与当前笔记一致时同样走本地读取；指向其他课次仍走原有 Look 在线校验。因此按时间窗口读取、关键词检索和基于原话的问答都不会被 Look 登录或目录查询拖慢。

2026-12-10 增补整节课提问与额度耗尽（基于本轮改动，未重新验收本节其他内容）。问句要求整节课的主线、重点或整体讲解时，系统提示要求模型先用 `get_lecture_overview` 依据已发布笔记组织主题，再从不同时间段核对少量原话，并区分笔记概括与已核验片段；`get_lecture_overview`、`get_lecture_notifications` 与转写工具一样，在当前笔记上按本地发布记录校验后读取，不依赖 Look 在线。这两个工具的必填参数为空，当前笔记对应课次可以不传任何 ID；没有当前 Look 笔记又不传课程和课次时返回 `LECTURE_TARGET_REQUIRED`，不会自行挑一个课次；带 ID 时仍走原有归属校验，且工具循环不会把不带 ID 的调用改绑到另一个课次。工具调用或轮数预算耗尽时，只读转写问答不会丢弃已核验内容：先在不提供工具的情况下请求一次总结，失败则直接返回已读取片段（带回放时间和未读取说明），且本轮不推进保存的读取位置；留存片段各自带课次，来自不同课次时分别标注而不合并成一节课；非转写查询仍返回原有的 `AGENT_CALL_LIMIT` / `AGENT_ROUND_LIMIT`。

`next_start_seconds` 是整数秒，取第一条未返回分段开始时间的向下取整；它只用于向用户说明读到哪里。真正的续读位置是服务端保存的**分段游标**：会话记录里保存当前笔记、已发布转写指纹、原读取范围、游标、该范围是否已读完和已覆盖时间，工具结果本身不含游标。同一笔记上再次调用（不带范围或重复原范围）即按游标从第一条未返回分段继续，不重复也不跳过；指定新的时间范围则重新定位。游标只在该页**确实被交付**后保存：预算裁剪、结果被替换、轮数/上下文失败或请求被拒绝都不会推进位置，因此重试或下次续读仍从同一段开始。笔记切换或转写重新发布（指纹变化）后，若请求又不带范围，则返回 `TRANSCRIPT_RANGE_REQUIRED` 要求重新指定范围，而不是静默从头读取；不带范围的首次读取仍按默认开头 300 秒。原范围读完后再次要求继续，返回空分段并说明“该时间范围已读取完毕”。若单条分段本身就超出预算，返回空 `segments`、`covered_until_seconds` 等于窗口起点（不标记已覆盖）、`next_start_seconds` 指向该段，并用 `unread_segment` 给出该段的时间范围和字符数，提示中说明该段无法一次读取，避免自动跳过；游标停在该段，下次续读重试同一位置。结果字段包括 `segments`、`start_seconds`、`end_seconds`、`covered_until_seconds`、`duration_seconds`、`text_characters`、`truncated`、`window_capped`、`next_start_seconds`，续读页另带 `resumed_from_seconds`。

**上游失败与读取位置**：指定其他课次时仍需实时核对当前账号对课程和课次的访问权；模型在工具循环里遇到 Look 失败会按上游分类报告 `LOOK_TIMEOUT`、`LOOK_REQUEST_FAILED`、`LOOK_AUTH_REQUIRED`、`LOOK_REPLAY_UNAVAILABLE`、`LOOK_INVALID_DATA`，提示不再统一成“业务查询失败”，也不显示为“当前网络连接异常”。账号相关失败沿用 `account_error_response`（未绑定 409、需重新认证 401 等）。这类可判定失败在本轮交付任何内容之前发生，前端把它们视为可直接重试，不再先查一遍上一条请求。读取位置只在本轮回复确实交付后保存：`run_voice_agent` 抛错时路由把会话里的转写位置写回本轮进入时的值（没有历史位置则清空），所以超时、上下文超限、轮数超限或请求被拒绝都不会让下次「继续读取。」跳过没展示的分段。若回复已保存而浏览器没收到，前端仍走原有的结果核对流程恢复那一页，不会重复读取。

请求的范围超过单次 10 分钟上限时，第一页只读到上限，但保存的位置会滑到用户请求范围剩下的部分（例如「0 到 20 分钟」首页读 0–10，续读读 10–20），不会在提示“可读后面的内容”之后立刻报告已读完；只有整段请求范围都交付后才标记为已读完，之后的续读才返回空页和完成说明。

**逐页读取由服务端直接完成**：明确的「读取这节课 0 到 10 分钟的原始转写」这类请求，以及紧接其后的「继续读取。」，不调用模型。`run_voice_agent` 解析回放时间范围（`0 到 10 分钟`、`20 到 22 分钟`、`74 到 79 秒`、`mm:ss` 范围或单个分钟/秒数），用同一个窗口与预算逻辑取一页，直接返回带时间戳的原文和续读提示（含已覆盖时间、总时长、下一步可读位置）；没有保存位置时要求先指定范围。因此一次请求就是一页，长课堂不会耗尽工具轮次，也不会出现“轮数已达上限”。问句（“老师有没有说过……”“这段时间讲了什么”）、涉及其他资源的请求、以及不带时间范围的读取仍走模型工具链路，由模型检索或澄清；这些路径保留轮数、调用次数和 24,000 字符上下文限制。

同一对话内连续读取还要同时满足模型请求的 24,000 字符上限：读取前按当前消息估算本次工具结果可用额度（同时不超过单结果 8,000），结果嵌入消息后再实测一次，超出则减少本页分段（重试仍从同一游标开始）。请求仍超出时先按**完整轮次**丢弃最旧历史（用户消息连同它之后的助手/工具消息一起丢弃，不会留下孤立工具调用），再只把本轮较早、已交付过的转写页替换为省略提示，保留系统指令、本轮问题和工具调用配对；两者都不会移动续读位置，所以历史被裁剪不丢进度。其他工具的上下文行为不变。

实测 2026-12-10 的 `760da4b6` 课次（40,887 字符 / 1,056 段）：服务端直读 `0–600` 秒返回 81 段（约 3.2 千字符正文、7,767 字符工具结果，游标 81），同对话「继续读取。」返回 26 段（1,185 字符）后读完整段范围，再继续返回空页并说明已读取完毕；三次请求的模型调用次数为 0，逐页拼接与原始分段序列完全一致（107/107，无重复无跳过）。全部 97 个 10 分钟窗口最大约 7.8 千字符，无一个超过 8000；额度压到 4000/2500 字符时分别返回 29/17 段并保留游标。同一笔记上把对话堆到会话历史上限（约 1.34 万字符）后走模型链路续读，最长的模型请求约 2.0 万字符；一轮内连续读 5 页时按完整轮次裁剪历史并把较早页替换为省略提示，请求仍在 2.4 万以内（`tests/test_agent_lecture_transcript.py` 的路由级用例对每次出站请求与每个工具结果做尺寸断言，并断言轮数失败后不保存游标）。

时间段超出转写长度时返回空 `segments` 并附提示；若空结果来自预算裁剪，提示改为建议缩小时间范围，与“该时间段没有分段”区分。两种情况都不返回 `LECTURE_TRANSCRIPT_UNAVAILABLE`（无发布结果、发布记录不匹配或转写不可读）。没有当前 Look 笔记时返回 `LECTURE_TRANSCRIPT_TARGET_REQUIRED`。读取复用同一套账号、课程、课次和已发布结果校验，只读，不触发转写或任务；回答只依据已读取的时间段，不能把未读取部分当作已读。

## 3. 对话历史、上下文与临时结果

需要区分以下状态，避免把“刷新恢复”误解成永久聊天：

| 状态 | 保存及边界 | 用途 |
| --- | --- | --- |
| 模型历史 | 内存，序列化约 15000 字符，按完整轮次裁剪 | 保持 assistant/tool 配对及资源指代 |
| UI 可见历史 | 内存，100 条 / 100000 序列化字符，普通对话按完整轮次、操作事件按单条裁剪 | 刷新恢复、显示裁剪提示与 revision |
| 课次身份引用快照 | 内存，最多 200 候选 / 20000 JSON 字符；仅身份、标题及范围元数据 | 模型历史裁剪后定位集合；超限标不可用，不缓存权限和笔记状态 |
| 临时处理结果与回答引用 | 每会话 note_results 最多 10；reply references 最多 20 / 合计 100000 文本字符 | 准确复用讲解、改写预览和待保存结果 |
| 动作 journal | `data/agent_actions.json` | 确认执行、重复请求回执与故障对账 |

ConversationStore owner 绑定，闲置 1800 秒过期，每用户最多 10 个会话；超限淘汰最旧非 busy 会话。同会话并发 query 返回 409；finally finish 释放 busy，出错后仍可再问。当前没有固定“第 11 轮就拒绝”的规则，已检查 30 轮裁剪继续的断言，但这不代表无限上下文。

工具正文在历史中压缩为 ID、状态和有限候选，裁剪后注入不可猜测旧资源的提示。临时编辑澄清约 600 秒。

2026-12-08 基于 `3618c0a` 和本次改动核对学习助手的问答会话。桌面应用退出时销毁窗口并停止后端，窗口内草稿和内存会话随之释放。页面携带当前 ConversationStore 的启动标识。读取 sessionStorage 前，若标识缺失或变化，先清除属于学习助手的会话 ID、关联操作 ID 和自动打开面板的导航标记，再从空白问答开始。同一次运行中，收起面板保留当前会话和草稿，页面导航和刷新仍按已有会话 ID 恢复。运行期间的闲置过期沿用已有提示。

`agent_note_edit_service` 解析“第二次讲解”“刚才例子”等引用，使用保留的完整回答，不重新请求模型生成旧回答。段落/章节/选区由 `note_rewrite_target` 确定；选区 text/start/end 必须与当前正文一致。定位不唯一、标题重复、来源账号变化时澄清或拒绝，不做模糊全局 replace。

2026-12-01 基于 `6732bbe` 和本次改动核对 Look 详情页选区。渲染器记录可核对的顶层正文段落在保存原文中的范围。普通正文可按字符划选，含加粗、链接或行内公式的正文需选完整段落。相邻段落之间只有空白时可跨段选择。标题、列表、表格、独立公式和无法对应原文的渲染内容不提交选区。请求发送原文及 Unicode 字符偏移，服务端用当前保存的正文校验。

章节讲解增量核对（2026-11-01，基于 `8e39e67` 的本轮修复，仅核对该路径）：前端 note_context.note_id 经权限验证后作为当前笔记目标；明确的讲解请求直接复用 `process_note(operation=explain)` 读取持久正文并解析章节，将该章节及子章节原文、用户完整问题交给讲解服务。生成示例代码和解释只在对话展示，不生成编辑预览或保存提案。新讲解请求先清除待编辑澄清，不能被“不要修改”消费成取消回复。同一章节的重复引用去重；讲解中的“这一段”在有明确章节时承接该章节，不要求正文选区。唯一标题支持引号或原样标题；编号与标题指向不同范围、实际多目标、明确选区与章节混用仍澄清，缺失/同名章节保留具体原因。实际改写的多范围与选区限制保持不变。受控回归验证原文和生成指令传递，不代表真实 LLM 的代码质量验收。

讲解范围解析会忽略“不要改写整篇笔记/替换第二段”等被否定的修改范围；完整原始问题仍原样传给生成服务，禁止写入的要求不会丢失。

改写输入默认限制 5000 个 Unicode 字符，可由 `REWRITE_MAX_CHARACTERS` 调整（`services/rewrite_limits.py`）；当前 Agent 处理结果中，rewrite/summarize 最多 6000 字符、explain 最多 20000 字符，空或超长结果拒绝。这些与模型 token 额度、Provider 整体回答上限是不同边界。

前端 `agent_panel.js` 用会话世代、请求版本和 visible revision 避免切新会话后迟到响应复活旧卡片。网络失败不盲重做写入，恢复历史后也不会使旧预览按钮重新可执行。

状态展示增量合同（2026-11-02，基于 `8b32508` 的本轮修改，仅核对本节相关路径）：普通对话仍为 user/assistant；系统结果用 `role=operation`，复用消息 article 和“操作结果”标签，以 textContent 展示，不加入模型 turns、回答引用或工具调用，也不增加 `visible_revision`（它仍只计 query 完成轮次）。查询失败/结果核对、录音取消/设备错误/识别完成与失败、无 action 的预览取消等作为结果保存；确认、取消、应用结果优先由消息区已有操作卡/预览承载，不再向输入栏上方重复回显。关联 action 的失败详情与卡片合并，权威状态恢复后移除过期的不确定提示。

`POST /api/voice-agent/conversations/<conversation_id>/events` 只写当前用户的内存可见历史：接受 event_id（1–100 个字母/数字/下划线/连字符）、content（最多 4000 字符，空串表示清除展示）、可选 action_id、uncertain 布尔值和非负整数 query_revision。action_id 必须属于同用户同会话；沿用全局登录、同源与 CSRF 检查。相同 event_id 原位更新，客户端按 ID 串行保存，恢复按 ID 去重；不同事件互不覆盖。它不是工具、执行接口或可信业务完成凭据；业务结果仍以 action/task 为准。不确定 query 事件携带原 query revision，刷新后仍先核对结果，revision 增加时更新原事件而非重复发送。

过程状态在其操作期间展示：思考占位仍在消息区，确认/应用过程在对应卡片，语音和恢复过程拥有独立的临时栏槽位；结束只清理自己的槽位，重叠恢复由版本号拦截旧响应。编辑保护、权限/格式校验、恢复失败、会话失效及旧会话删除失败等即时提示 6 秒清除，关闭/新建清除临时栏。无有效会话、登录失效或网络完全不可用时，系统结果只能留在当前页；成功写入后才保证可由现有内存会话恢复。仍无跨服务重启的持久聊天；音频任务继续复用任务中心轮询回流，不新增另一份完成消息。

依据：[agent_conversation_service.py](../../services/agent_conversation_service.py)、[agent_note_edit_service.py](../../services/agent_note_edit_service.py)、[note_rewrite_target.py](../../services/note_rewrite_target.py)、`tests/agent_lifecycle.test.js`；用例 AG-11、AG-14、AG-15。

## 4. 生成、预览、确认与实际保存

笔记编辑增量核对：2026-11-01，基于 `8daf91c` 的本轮修改；仅覆盖以下准备工具、位置解析及相关受控测试，不代表全文重新验收。

`prepare_note_edit` 将来源、目标和方式分开：必填 `source=input/reply/code`、`mode=append/insert/replace`；可选 note_id、text、message_id、code_index、scope=note/section/paragraph/selection、section_title/section_index/paragraph_index、position=before/after/start/end。input 的 text 必须是本次消息中的原文（不 trim）；reply/code 只取当前 owner+conversation 的可引用回答，模型给出的消息 ID 或代码块编号不能替代用户选择。代码围栏、缩进和换行原样复制，多代码块、来源不唯一或代码未闭合时澄清。需要生成全新章节内容时先给出草稿，再引用完整草稿准备编辑；不允许模型冒充用户原文。

目标由 `agent_note_edit_prepare.edit_location` 和 `note_rewrite_target.section_bounds` 解析，不接受模型字符偏移。支持“第四部分/第四章/第三节”、唯一标题、段落前后、章节内部开头/末尾与章节之前/之后。主章节编号只在同级主标题内匹配；单独文档标题下按下一层主章节定位，子标题编号不混入主章节计数。章节内部末尾包含子章节，新增同级 Markdown 章节使用目标章节之后；章节内部新增标题须低于目标层级。重复标题/编号、未知章节及不明确位置均拒绝，不降级成整篇追加。原有局部改写仍使用保守正文/章节/选区合同。

整篇 append 固定写文档末尾；限定章节的追加归一为 insert，保存零宽插入锚点。prepare_note_edit 只返回 result_id、note_id、text、edit_mode、target_label、saved=false、message，并填充既有 rewrite_previews；常见代码引用/当前输入由确定性分支直接处理，完整调用入口仍向模型开放。位置澄清保留已选来源，取消、过期、切换笔记或原文变化使待编辑失效。实际写入全部复用 prepare_edit → “应用” → SaveNoteResultAction，不新增存储路径。

展示与位置增量核对（2026-11-02，本轮局部修复）：插入、整篇追加、章节内追加、替换及改写统一在回复内展示目标笔记、位置和完整内容，再由“应用”确认。显式 save_note_result 的正文编辑提案绑定同一预览按钮，复用其 confirm/cancel；普通预览复用 result apply，未创建提案时取消只关闭本页预览。成功后折叠预览正文，原位显示一条成功状态，不再同时填充底部成功提示或新增独立卡片。取消、失败及无法确认结果各保留相应状态；无法确认时先查状态，不盲目再次写入。概括保存及仅保存改写版本仍使用各自已有提案语义。

可见会话消息记录 edit_result_ids，重新打开页面时将对应操作回执放回原回复中；历史恢复仍不恢复可执行的预览按钮，需要重新生成。该关联只用于展示，不授权写入，也不迁移已有记录。讲解后限定章节追加同样使用 edit_location；历史回答在补充来源的多轮澄清中保留已解析位置指令，避免退化成整篇追加。

### 4.1 并非所有写入都走同一条路

- 概括、讲解、搜索、改写默认只产生临时结果。
- 明确分类请求直接调用分类服务，只处理 eligible 普通笔记；模型推荐在锁外，逐笔提交时重验版本和文件夹。批量部分成功分别报告，不是全批事务。
- 明确保存当前音频直接创建/复用后台任务，不另建确认卡。
- 首次处理、从头处理、移动、课程任务重试、重新生成、Look 删除、保存处理结果通过 ActionStore 提案确认。
- 预览上的“应用”本身就是用户确认动作，内部复用保存契约；replace/insert/append/version 是保存处理器能力，不等于公开工具 schema 允许任意提交正文或 mode。

### 4.2 ActionStore 如何避免重复副作用

动作绑定 owner + conversation + 已解析 params + snapshot；pending 600 秒、每用户最多 5 条，成功等结果按 86400 秒保留窗口管理。确认路由拒绝请求 body/query 参数，只从 URL action_id 和已存提案执行；需要全局 CSRF、`X-Agent-CSRF`、`X-Agent-Conversation-ID` 及同源检查。

首次/从头处理的 `ProcessLectureAction` 在提案时记录账号、课程/课次、回放、任务、manifest 和 Note；新卡片显示课程/课次、开销与“确认开始处理”。自然语言“需要/好的/开始吧”不会执行 pending Action。确认调用既有 `enqueue_lecture_processing_task`，TaskService 在锁内防重，之后复用原单课程 Worker。取消/过期不入队；Worker 不可用、入队失败或已入队但回执写入失败分别反馈，后者须先核对任务中心，不能盲目再建任务。相关准入与完整受控流水线断言见 AG-18。

确认先持久 claim，再比较当前资源快照，业务写入时再次验证。相同 action 并发等待同一执行，成功后返回同一回执；慢业务执行不持整个 journal 全局锁。若进程中断，handler 尝试用业务标记 reconcile：能证明已写则返回成功，不能证明为 unknown，禁止自动重放。

```mermaid
stateDiagram-v2
  [*] --> pending
  pending --> cancelled: 用户取消
  pending --> expired: 超时
  pending --> executing: 确认并持久 claim
  executing --> succeeded: 完成并保存回执
  executing --> failed: 明确失败
  executing --> unknown: 中断且效果待核对
  unknown --> succeeded: 对账确认已执行
```

这是对关键状态的简化图；异常重试可否继续由具体 handler 判定，不能靠前端改状态。`apply_rewrite` 优先查询已成功的持久回执，再查临时 draft，使预览淘汰或会话内存消失后，已成功的重复应用仍不重复写。**未成功且临时结果已丢失**则不保证可恢复。

保存根据 Note fingerprint、准确目标片段和来源引用检查新旧一致。正文变化与原版本一起提交；不能拿 stale selection 覆盖他人或另一标签页的新编辑。

依据：[agent_action_service.py](../../services/agent_action_service.py)、[agent_classification_service.py](../../services/agent_classification_service.py)、[agent_note_service.py](../../services/agent_note_service.py)；用例 AG-09～AG-13。

## 5. 后台任务与课次恢复

### 5.1 任务控制面不是产物本身

ProcessingTask 保存所属用户、来源、操作、状态、进度、时间和脱敏错误。课次处理按 Look 账号、课程和课次去重，提纲任务按 Look 账号和课程去重。两者共用一个后台线程和队列，每个任务失败后队列继续处理下一项。

```mermaid
stateDiagram-v2
  [*] --> queued
  queued --> running: Worker 取任务
  running --> completed: 结果发布成功
  running --> failed: 阶段失败
  running --> waiting_retry: 已有远端 task_id 的 412 延迟恢复
  waiting_retry --> running: 到期后 Worker 认领（同一任务记录）
  waiting_retry --> cancelled: 取消
  queued --> interrupted: 服务重启识别
  running --> interrupted: 服务重启识别
  failed --> queued: 资源校验后明确重试
  interrupted --> queued: 资源校验后明确重试
```

此图省略状态机允许但无用户运行中取消入口的 cancelled。启动时通过提纲发布回执补齐已发布任务的完成状态，其余旧 queued/running 标 interrupted，由用户明确重试；waiting_retry 任务视为仍活跃（去重、保留音频、恢复都不释放），重启后保持等待并按原 `next_at` 继续。课次处理重试校验当前账号、课次、manifest 和任务指纹，沿用原任务 ID 和操作，并根据 manifest 决定复用或新建处理批次。提纲任务的发布与重试见 [6.4](#64-跨课次复习提纲)。任务记录先落盘再入队，入队失败后回滚。已入队但回执落盘失败时，先核对实际任务状态再决定是否重试。

首次挂起时，流水线在仍持有课次运行锁期间通过 `record_waiting_retry` 一次性写入带 token 的完整 `waiting_retry` 状态（`status=waiting_retry`、`waiting_retry` 记录含 token、`next_at`、重试计数与远端任务绑定、进度和阶段），释放锁时任务已是 `waiting_retry`，不再出现“锁已释放但任务仍是 running 且无等待记录”的空窗；Worker 处理 `DeferredRetry` 时只唤醒调度、不补写等待记录（无交付钩子的调用方除外，此时由 Worker 单次写入）。因此解锁之后、Worker 处理信号之前，课次页读取即使任务列表读取失败（`OSError`）也只会把归属视为未知，不会把 manifest 误写为 `interrupted`；等待记录只写一次且 token 不变（`test_412_first_suspend_handover_read_failure_after_lock_release_writes_once`）。waiting_retry 只由 `DeferredRetry` 信号写入：调用方（Look 课次处理）仅在已保存 Bcut `task_id` 的结果查询收到 HTTP 412 且自动重试未用尽时抛出该信号，任务记录保存 `next_at`、重试计数、token 和远端任务绑定，Worker 线程随即释放继续处理其他任务；判定与重试预算规则见后续 412 恢复说明。单个 Worker 在队列等待超时（上限 0.5 秒）、启动时、每个任务结束后以及领取下一普通任务之前，都会扫描并认领到期任务；不抢占正在执行的任务，因此持续积压的普通队列不会把到期重试拖过轮询预算。已从队列取出的普通任务在认领/执行到期重试期间保持待执行，重试完成（或退避到期）后按原顺序执行一次，不会在认领重试后丢失：等待期间 Worker 以有界等待（≤0.5 秒，不忙转）复查，退避结束即优先认领到期重试，不会被队列中先出队的普通任务抢先执行；确认队列项已不存在或不再可运行（如重复入队已完成任务）时恰好调用一次 `task_done()` 并继续处理后续任务，不会一直持有该队列项。等待扫描或到期认领遇到可恢复的存储读异常时记录 `task_scan_failed` 并采用有界指数退避（0.5 秒起，最多 30 秒）；扫描失败表示到期状态未知，不会把已取出的普通任务当作“无到期任务”放行或释放，该队列项保持待执行，经有界退避后重新扫描并优先认领到期任务，随后普通任务恰好执行一次。队列等待超时始终是有限值，因此即使普通队列为空，退避到期后也会自行唤醒并认领到期任务；Worker 线程不退出，普通任务仍可继续消费。停止不使用哨兵：`stop()` 只设置停止标记并唤醒有限的队列等待（≤0.5 秒），不向队列写入任何项；停止标记、唤醒条件与非阻塞出队共用同一把锁，空队列用可唤醒的有限等待，因此停止信号之后、线程退出之前入队的任务保持排队且未结算，不会在退出时丢失。Worker 退出时只结算停止前已经从队列取出的那一项一次（若为空闲等待则为零项），仍在队列中的积压保持原 FIFO 顺序与未结算计数，不会被消费或重排；同一 Worker 重启后按序消费积压及新入队任务，全部结算后 `join_idle()` 成功返回（`test_enqueue_after_stop_signal_before_exit_stays_queued_and_runs_fifo_on_restart`）。

任务中心统一展示课次处理、课程提纲和本地音频。课次处理及本地音频已完成时，接口根据当前笔记状态返回可用链接。提纲任务按结构化阶段显示提取或全课归纳，以及批次进度和未纳入课次数。完成后的批次进度合并到状态行，例如「已完成 2/2 批」，避免重复显示完成状态。清除任务只移除控制记录，已保存的笔记和提纲可继续读取。活跃轮询由 `task_center.js` 统一提供，课程页订阅同一份快照。2026-12-22 增量核对（`waiting_retry` 前端）：`waiting_retry`（412 延迟恢复）视为活跃态，任务中心与课次页均继续轮询并阻止重复处理入口，不提供手动重试或移除按钮（只有 `failed`/`interrupted` 才出现重试）；任务中心状态行显示「等待转写服务恢复」，详情显示「第 n/3 次 · N 秒后自动重试」（倒计时按 `waiting_retry.next_at` 与本地时间计算）；课次页行内与提纲任务进度同样显示倒计时与下一次自动重试序号，并由课次页自己的 1 秒本地计时器重绘（只就地更新倒计时文案，不重建操作区或行内「查看笔记」链接，不发起任务请求，任务轮询仍只由 `task_center.js` 拥有），没有 `waiting_retry` 任务时停止计时器。文案由 `look_lecture_presentation.js` 的 `waitingRetryText`/`retryAttempt`/`retryCountdown` 提供。

依据：[processing_task_service.py](../../services/processing_task_service.py)、[processing_task_runtime.py](../../services/processing_task_runtime.py)、[task_routes.py](../../routes/task_routes.py)；用例 TASK-01～TASK-05。

### 5.2 课程 generation 发布协议

本节的笔记缺失恢复、重新生成条件与运行恢复点于 2026-12-20 基于本轮修改增量核对；2026-12-19 核对结论与早期 `7216f53` 结论仍适用于原覆盖范围，真实服务未在本轮重新验收。

1. 使用 owner/account/course/lecture 四元组非阻塞锁，拒绝同课次重复处理。
2. manifest 中建立 latest_attempt；新产物写 `staging/<run_id>`，失败阶段保留 checkpoint。同一运行还在 `staging/<run_id>/recovery.json` 原子保存身份、`run_id`、已校验临时音频（路径/字节数/时长）、Bcut `task_id` 和转写检查点（三个转写文件的路径、字节数与 sha256），并同步摘要到 attempt；恢复文件不保存签名地址或凭据。音频时长需与探测值一致（容差 0.5 秒）才复用。恢复记录校验要求 `submitted` 必须带有效远端 `task_id`，且 `remote_task` 与提交状态一致；私有恢复文件可解析时仍与 manifest 摘要交叉核对：摘要记录未决提交时，能从摘要确认原 `task_id` 就复用查询，私有记录已含文件校验通过的转写检查点则保留较新的私有检查点，未通过文件校验的检查点先清除再由摘要确认原任务，其余冲突或关键字段缺失按 `RECOVERY_RECORD_INVALID` 拒绝。恢复文件缺失或不可解析时只允许用 manifest 中同运行、同身份的摘要恢复，且该摘要必须能确认远端任务/未决提交或已完成的转写检查点；否则按 `RECOVERY_RECORD_INVALID` 拒绝，不静默进入重新上传和建任务路径。转写文件落盘后先提交转写检查点并清除音频/远端任务，再删除临时音频，避免该窗口重启后重新提取或上传。正文状态独立写入 `notes_status.json`，`transcript.json` 在转写完成后保持不可变；读取时优先 `notes_status.json`，sidecar 缺失时才回退旧 `transcript.json` 字段，重新生成复制输入时剥离旧正文状态。生成标题和课程展示字段随 generation 写入 `lecture_display.json`，并在 manifest `active_result` 提交 `display`；未提交时详情与摘要继续使用已提交 `active_result` 的展示字段，用户自定义标题优先从 Note 读取。旧版中断记录仅在 `active_result` 缺少 `display` 时回退 `latest_attempt.pending_display`；新运行覆盖 attempt 前先把该旧快照固化到 `active_result.display`。缓存命中或补建缺失 Note 不改写已发布 generation 的 `lecture_display.json`，恢复字段只取已提交展示快照；旧记录既无快照又无 Note 时仅用课次 ID 作为默认标题，不采用本次查询到的实时课程元数据，展示刷新只随新 generation 的发布提交。
3. 核验相对路径、文件存在和字节数，以及 transcript 身份；课件索引与图片也校验。发布前清理临时音频，提升后移除 generation 中的 `temp/`；被新运行取代的旧 staging 临时音频和删除失败终态任务记录时的对应临时音频也回收；删除任务前核对同所有者、同课次的其他任务，仍有 `queued`/`running` 任务（即使尚未登记 `run_id`）或其他任务引用同一 `run_id` 时保留临时音频，仅在无其他引用时回收，已发布产物不随控制记录删除。
4. 提升到 `generations/<run_id>`，同步 Note，再更新 manifest 的 active_result。笔记列表与文件夹计数对 Look 摘要复用详情的 active_result/generation 投影，未提交结果不会提前出现在摘要中；active generation 的正文或分析缺失、无效时摘要不回退 Note 原始生成字段。
5. 发布失败保留旧 active_result；Note 已改但 manifest 发布失败时按预期快照条件回滚，避免回滚覆盖用户随后编辑。

校验不是所有产物的内容签名。多文件操作仍可能失败，需要恢复路径，不具备统一数据库事务；`note_sync` 阶段失败时，若 `generations/<run_id>` 已存在，重试前先校验产物路径/字节数、身份，以及该运行的转写摘要（优先取私有恢复记录，私有记录缺失时回退 manifest 中同身份、同 `run_id` 的摘要；存在摘要时按与流水线一致的 sha256、可解析性与字幕校验）；全部通过才复用已提升 generation 直接重试同步，不再跑 LLM。提升成功后的发布阶段失败一律保持 `partial / note_sync`、原产物记录和已有转写摘要（即使转写文件已等字节损坏、截断、不可解析，或私有恢复记录已损坏，也不清除 manifest 已有摘要；重试仍走已提升 generation 校验并按 `GENERATION_ARTIFACTS_DAMAGED` 拒绝），不因检查点校验失败降级为 `failed` 或清空产物记录；提升前仍在暂存阶段的失败按暂存检查点处理，摘要无法匹配时清除摘要以便重新转写，避免 `note_sync` 失败后只依赖私有恢复文件。已提升 generation 校验失败（等字节内容损坏、截断、私有恢复记录不可解析，或 generation 路径被非目录占用）按 `GENERATION_ARTIFACTS_DAMAGED` 终止本次重试：保留旧 `active_result` 和损坏目录，不创建同运行 staging，也不重新提取音频或建任务，需用户主动重新处理以获得新运行 ID；generation 尚不存在（提升前失败）时仍按暂存检查点恢复。重试同一次运行（包括失败的 `reprocess` 任务）优先复用已校验转写检查点，其次复用原远端 `task_id` 轮询，再次复用已校验音频，最后才重新获取回放并提取；转写检查点统一校验文件字节数、sha256（恢复点提供时）、`transcript.json` 可解析、身份与有效字幕片段，校验失败并重新执行 ASR 前会删除旧时间线、正文状态、正文和分析，删除失败（如文件被占用）时终止本次运行、不调用 ASR 也不提升 generation，避免新旧转写混用。私有转写检查点明确校验失败时不再回退到 manifest 的路径/字节数记录：先删除失效转写及其下游产物再持久化清除检查点，随后有可信远端任务时继续查询原任务，否则重新获取回放并转写（仅适用于尚未提升的运行；已提升 generation 校验失败不再回退重转，见上）；没有私有检查点的合法场景（如 `regenerate` 复制的已发布输入）仍按 manifest 字节数校验。`process` 发现已完成有效结果可直接重投影；遇到 `failed` 但仍有未解决恢复摘要（提交中/未知、远端任务、音频或转写）时复用原运行；`process` 自身处于 `processing`/`partial`/`interrupted` 或失败的运行按原运行恢复；`interrupted` 的显式 `reprocess` 仅在远端提交状态未决（`submitting`/`unknown` 或已保存远端任务）时跨操作复用，仅有音频摘要的其他中断 `reprocess` 仍新建运行。普通 `process` 任务绑定到原 `reprocess` 运行后，携带该 `retry_run_id` 的显式重试（包括后续进入 `partial`、模型失败等状态）继续使用同一运行，不重新提取或建任务；存在旧发布结果时，任务中心只放行已绑定当前 `latest_attempt` 中可恢复（`processing`/`partial`/`interrupted`/`failed`）`reprocess` 运行的普通任务重试，其他普通重复处理、过期任务、已删除笔记和身份不匹配仍拒绝；新发起的显式 `reprocess` 才从回放开始。复用时不创建新运行或重复建任务；即使复用运行本身是显式 `reprocess`，普通 `process`（含任务中心重试）也保留其 operation；摘要为 `submitting`/`unknown` 时不获取回放；`regenerate` 只使用已发布转写/时间线/课件输入。

| operation | 输入策略 | 代价与限制 |
| --- | --- | --- |
| process | 复用有效已完成结果或可验证 checkpoint/运行恢复点 | 不保证每次重跑全部步骤 |
| regenerate | 用原笔记记录关联已发布转写、时间线和课件，建立新生成尝试 | 不重新运行 ASR。输入不完整或身份变化时拒绝。缺笔记记录且已发布结果通过恢复校验时，课程页优先提供“恢复笔记” |
| reprocess | 新运行重新获取回放并转写；重试同一失败运行可使用其音频/`task_id` 恢复点 | 有网络、ASR 和 LLM 成本，不当作普通安全刷新 |

Pipeline 在单节课内做有限并发：回放地址解析后启动课件下载并与音频提取/转写重叠；转写和时间线就绪后，通知分支（基于原始转写）与笔记正文并行，课堂概览等正文完成后再启动；模型分支由 `LECTURE_MODEL_CONCURRENCY`（默认 2）限制并发。各分支成功/失败结果在锁内合并并原子写入 `lecture_analysis.json`，保留另一分支的成功结果。课件只在 `LECTURE_SLIDES_WAIT_SECONDS` 预算内完成后才提交正式 `slides/`；超时记录 `timed_out`，后台线程继续写入运行目录之外的私有工作目录（staging 根下 `.slides_work_<uuid>`）并在结束后清理，不随 generation 提升而移动，也不会在发布后补写正式目录。LLM 完成要求 notes 与 analysis 成功；课件失败、无课件或超时另记状态，可继续生成与发布。时间线由 SRT 生成，不应把它描述成模型对整节课的精确语义分段。

阶段耗时通过 `stage_timing` 诊断事件分别记录回放获取、音频提取、Bcut 上传、建任务、远端等待、课件、正文/概览/通知和发布；诊断只含阶段名与秒数，不含 URL 或凭据。

笔记正文的生成输入为课堂转写和时间线。提示词要求省略按时间提示查阅课件的语句，并保留相应知识讲解。课件截图和索引随课次结果发布，供笔记详情预览及打包导出。生成规则在 [business.py](../../services/llm/business.py) 的 `generate_lecture_notes` 中维护。

依据：[lecture_processing_service.py](../../services/lecture_processing_service.py)、[lecture_manifest_service.py](../../services/lecture_manifest_service.py)、[lecture_recovery_service.py](../../services/lecture_recovery_service.py)、[lecture_pipeline.py](../../services/lecture_pipeline.py)、`routes/look_routes.py:process_processing_task`；失败与并发断言：`tests/test_lecture_failure_recovery.py`、`tests/test_lecture_pipeline_parallel.py`、`tests/test_lecture_recovery_integration.py`。

### 5.3 音频后台任务为何独立

`AgentAudioStore` 用独立 journal、每任务线程和共享 `Semaphore(1)` 执行槽；每用户最多 2 个 active 音频任务。uploaded→queued→transcribing→saving→completed，失败/进程态丢失为 failed/interrupted，需明确重试。

已完成转写持久保留，metadata 或 Note 保存失败后不重新 ASR；`reserved_note_id` / `create_note(creation_id=...)` 使创建后丢回执的重试不再创建第二篇。助手音频 `require_metadata=True`，标题标签失败会保留转写并失败；普通 one-click 保存允许默认标题并返回 metadata 警告，两者不可混写。

它与 Look Worker 各自串行，不保证两者互斥。由此可以解释为什么 UI 统一显示任务，而底层调度和恢复规则仍不同。依据：[agent_audio_service.py](../../services/agent_audio_service.py)、[one_click_note_service.py](../../services/one_click_note_service.py)；用例 AUD-03/04。

## 6. ASR、LLM 与课堂分析

### 6.1 ASR 输入输出合同

首页录音/文件转写（2026-10-31 基于 `df792bb` 的本轮修改增量核对）：黑色声波 `voiceButton` 经原有 MediaRecorder 链路采集，停止后将 multipart `audio` 提交 `/api/transcribe`，回填 `data.transcript` 至当前文本栏，不创建 Note。上传栏只有一个黑色声波操作按钮：`handleComposerAction()` 在实际 `audioInput.files[0]` 存在时调用原文件转写流程，否则调用原开始/停止录音流程；按钮提示随选择和录音状态更新。已保留音频引用不等于当前选择文件，录音完成后可继续再次录音。文件选择仍经 `/api/audio/upload` 保留 WAV，文件转写使用 `/api/transcribe/existing`（无已有引用时用 `/api/transcribe`）；上传和重新输入操作保持原有行为。入口在等待权限、录音、停止和转写时互斥，权限等待/停止也防重复触发；页面离开后不启动录音或回填迟到结果。现有文字在录音启动或转写失败时保留，忙碌期间文本只读，结束后可编辑；选择新文件仍清空旧文字，但非空时先提示，用户可取消。主动开始新的转写成功后用新结果替换旧文字。“编辑为笔记”和原保存操作读取编辑后的文本。此合同与 Agent 短录音填入对话框的流程独立；受控浏览器覆盖见 UI-03，真实设备/Bcut 未在本轮验收。

AudioService 使用 FFmpeg 将本地上传规范化为 16 kHz/单声道/PCM WAV；BcutTranscriptionService 调用 `process_local_mp3` 在提交前另转临时 MP3。Look 主 pipeline 则直接通过 `process_replay_mp3` 提取临时压缩音频，不先保存一份课程 WAV。Bcut 固定 HTTPS 服务接受上传/建任务/轮询后，业务生成 `transcript.txt`、`.srt`、`.json`。返回片段中的毫秒在 API 需要时转成秒。

`transcript.json` 的 `duration` 是 ASR 最后一条有效语句的结束毫秒数，不是媒体时长；音频的独立媒体时长由 `AudioService.probe_media_duration`（FFmpeg 读取容器头）探测后写入 `audio_duration_seconds`。识别结束时间远短于音频时长时判定转写不完整：音频不足 60 秒不校验（合法短素材），达到 60 秒且识别覆盖不足 50% 时按 `ASR_COVERAGE_INCOMPLETE` 失败并纳入 Bcut 有界重试，避免把部分识别当作完整转写进入笔记生成。覆盖率判定依赖可探测时长，探测失败时跳过校验并保留原行为。音频提取与媒体探测的诊断经由 `services.audio_service` logger 写入同一持久日志。

Bcut 阶段于 2026-12-19 基于本轮修改增量核对：获取回放、FFmpeg 提取、上传会话/分片/提交、建任务和远端轮询作为可识别阶段并分别记录耗时。短暂网络错误、超时、408/425/429/5xx 使用有界退避；权限失效（401/403）、参数错误和明确永久失败及时返回。回放地址过期时通过回放提供方重新获取地址后重试提取；音频提取有独立有界重试（`AUDIO_EXTRACT_RETRIES`）。单个请求有超时（`BCUT_ASR_REQUEST_TIMEOUT_SECONDS`），上传会话创建有请求次数上限（`BCUT_ASR_REQUEST_ATTEMPTS`），远端轮询同时受 `BCUT_ASR_POLL_LIMIT`、`BCUT_ASR_MAX_WAIT_SECONDS` 和轮询退避上限约束。已拿到 `task_id` 后的临时查询失败继续轮询同一 `task_id`；字幕解析失败会保留原 `task_id` 并返回错误，后续重试再查询该任务，不在本次调用中继续轮询，也不重新上传或创建任务；分片 PUT 未确认协议可安全重试，失败不原地重传单片，只在有界次数内重新开始整次上传；提交（complete）也不原地重试。建任务前原子记录提交意图，拿到 `task_id` 后立即保存；建任务超时或未收到 `task_id` 记为 `ASR_TASK_SUBMISSION_UNKNOWN`，不自动重复创建，需先核对或发起新的主动重新处理。建任务收到 400/401/403/404/422/429 等明确拒绝时清除提交意图，修正后可重试；远端返回 `state=-1/5` 时按 `ASR_REMOTE_FAILED` 失败并清除失效 `task_id`，保留音频供重试创建新任务或提示重新处理。`BCUT_ASR_RETRIES` 默认 2，其他阶段配置见 `utils/config.py`；不能把所有网络错误描述成无限自动重试。后台任务重试前的准入复查（`require_processing_access`）失败时返回准入自身的错误码，Look 会话失效归入 `LOOK_REQUEST_FAILED`，不再统一显示为「课堂处理出现异常」。回放请求按 HTTP 状态分类：400/403/404/422 等明确客户端错误按永久错误直接返回，不进入回放重试退避；408 按超时，425/429/5xx 等仍按有界退避重试。Bcut 轮询的次数和总等待预算只约束远端轮询，不是整个处理流程的截止时间；回放、提取、上传等阶段仍由各自请求超时和尝试次数限制。

2026-12-21 增量核对（HTTP 412 自动恢复与渐进轮询）：仅在已持久化远端 `task_id`、正在查询转写结果时收到的 HTTP 412 归类为独立错误 `ASR_ACCESS_RESTRICTED`，不加入通用 HTTP 重试集合，也不适用于上传会话创建、分片上传、提交、建任务、Look 登录/权限或 LLM 请求。Look 课次处理由 `routes.look_routes._defer_access_restricted` 判定：按 10/20/30 秒三次自动重试（首次查询不计入），连续第四次 412 按 `ASR_ACCESS_RESTRICTED` 失败并保留有效恢复点；`Retry-After`（秒数或 HTTP 日期）等明确服务端等待比本地延迟更长时遵守，超出总等待预算则直接结束。上游明确要求人工验证（正文文本标记，或 `captcha_required=true` 等明确布尔标记）时设置专用错误 `ASR_ACCESS_RESTRICTED_VERIFICATION` 并停止自动重试；该错误码与提示同时写在异常自身，整条调用链（pipeline、processing service、Worker）都保留专用码，不被普通 `ASR_ACCESS_RESTRICTED` 覆盖。重试预算、下一次允许执行时间、原轮询起始时间（`poll_started_at`）、原截止时间与远端任务绑定持久化在任务记录 `waiting_retry` 中；结果轮询预算（`deadline_at`、`poll_attempts`、`poll_limit`、`poll_started_at`）由 `BcutASRClient._poll_task` 通过 `on_poll_state` 上报并经 `ProcessingTaskService.record_poll_state` 写盘，普通处理中响应、临时网络错误或 412 后进程直接退出也不丢失已消耗次数与原截止时间，重启后按剩余次数继续、到期后不再发送查询。恢复沿用原 `run_id` 与远端 `task_id`，不重新获取回放、执行 FFmpeg、上传、建任务或新建运行。首次安排挂起与到期恢复使用同一套校验：私有恢复记录从运行 staging 目录 `.staging/<run_id>/recovery.json` 读取（`services.lecture_recovery_service.read_staging_recovery`），文件缺失、损坏或绑定冲突时直接拒绝自动恢复。正常结果轮询改为渐进间隔（前 30 秒 5 秒、30 秒至 2 分钟 10 秒、2 分钟后 20 秒，`BCUT_ASR_POLL_INTERVAL_SECONDS` 默认 20，`.env.example` 同步为 20 以启用文档所述行为），档位按原轮询起始时间选择，挂起恢复后继续使用 10/20 秒档而非重新从 5 秒档开始。`ProcessingTaskWorker` 以 `waiting_retry` 挂起并释放单工作线程，在启动时、每个任务结束后、领取下一普通任务前以及空队列有限等待超时后扫描并优先认领到期任务（不抢占正在执行的任务）；等待扫描或到期认领的存储读异常记录 `task_scan_failed` 并有界退避（≤30 秒），Worker 不退出，普通任务与到期任务仍被处理。`recover_interrupted()` 刷新课次缓存时向 `lecture_result_payload_for_output` 传入当前任务服务（`task_service`），不误用运行时默认任务表；已认领后进程退出被标记 `interrupted` 的任务保留 `waiting_retry` 记录，打开课次页后再从任务中心重试仍沿用同一 ProcessingTask ID、`run_id` 与远端 `task_id`，仅在任务表确认无主时才写 `interrupted`。

2026-12-22 增量核对（转写成功后的三个恢复边界）：转写检查点成功持久化、generation 提升和正式发布是逐级收紧的恢复边界。转写检查点成功持久化（Bcut 结果写盘、私有恢复记录更新为「含 `transcript`、无远端 `task_id`」）即结束远端等待：`record_recovery` 在该边界先经 `on_waiting_retry_pending` 钩子确认残留等待记录、在 attempt 上持久化 `checkpoint_commitment`，再调用 `on_waiting_retry_cleared` 钩子由 `ProcessingTaskService.clear_waiting_retry` 在保持任务 `running` 的同时清除任务记录上的残留 `waiting_retry`（已认领的延迟恢复记录或本轮轮询预算），此后进程退出、重启并把任务标记 `interrupted` 时，任务中心第一次重试不再携带等待记录，直接从 staging 转写检查点继续并完成。若进程在检查点写盘与等待记录清理之间退出（任务仍残留 `waiting_retry`），恢复时先在课次锁内核对同一用户、账号、课次、run_id 与操作的有效恢复点（`LectureProcessingService._waiting_recovery_point`）：staging 转写检查点文件仍通过校验的从转写后阶段继续；已提升（staging 已被消费、generation 存在且产物校验通过）的运行直接进入发布阶段并沿用原 run_id 与 Note ID，发布前旧笔记保持可读。两条本地恢复路径都在课次锁内校验持久化任务认领——任务记录必须处于 `running` 且绑定同一用户、账号、课次、操作与 run_id（`allow_waiting_resume`/`claim_holds`：记录缺少 run_id 绑定视为认领缺失，按同一冲突拒绝，不匹配任何 run；Worker 快照中的 `claim_token` 须与持久化记录一致。挂起恢复还要求快照与持久化等待记录的 `token`、`run_id`、`operation` 和 `remote_task_id` 齐全且逐项一致。只含轮询预算的记录沿用原预算，若另带冲突的 run_id 则拒绝）；认领通过后先持久化 `checkpoint_commitment` 再清除残留等待记录，清除后可从本地检查点继续。直接发布已提升 generation 或同 run 的 partial/note_sync 产物前，仍经 `verify_task_claim` 校验认领，认领失效按 `ASR_RECOVERY_CONFLICT` 拒绝——不发布、不重跑流水线，旧发布结果与旧笔记保持不变。检查点边界先在 attempt 上持久化 `checkpoint_commitment` 标记、再清除等待记录：两次写入之间退出时等待记录仍在，重启后仍按同一延迟恢复认领继续并在锁内校验恢复点；只有确实是挂起在远端任务上的延迟等待记录（带 token）才算结束远端等待，仅含本轮轮询预算的记录不算。此后同一 run 的重试即使不再携带等待记录（例如重启后任务中心第一次重试），也必须在课次锁内先经 `_waiting_recovery_point` 校验本地恢复点：staging 转写检查点或已提升 generation 校验通过的按原阶段继续；检查点缺失、损坏或绑定冲突时按 `ASR_RECOVERY_CONFLICT` 拒绝——不重跑流水线，不重新获取回放、提取音频、上传、建任务或查询已完成的远端转写，也不发布，旧笔记保持可读。普通 partial 运行（从未进入延迟等待）不受该标记约束，其损坏检查点仍按原合同丢弃后重新转写。任务中心已入队的重试若对应尚未完成的 `checkpoint_commitment`，即使任务的 run_id 字段丢失，也按已承诺恢复拒绝空绑定。绑定到特定 run 的重试遇到未完成 attempt（`processing`/`partial`/`interrupted`/`failed`）时，在课次锁内、中断旧 attempt、清除等待或 `create_attempt` 之前，先核对任务绑定的 run 与操作同 manifest 记录的 attempt 一致（普通 `process` 可继续其 `reprocess` 运行）并经 `verify_task_claim` 校验认领。绑定冲突按 `ASR_RECOVERY_CONFLICT` 拒绝，任务标为 `failed` 并保留已有等待记录。拒绝发生在新建 run、远端调用和发布之前，旧笔记保持可读。已完成 attempt 的同 run 重试继续按原流程决定复用或新建。首次尚未分配 run_id 且通过任务准入检查的重试继续按正常流程执行。恢复期间不新增回放获取、FFmpeg 提取、上传、建任务或结果查询。缺失、损坏或绑定冲突的恢复点仍按 `ASR_RECOVERY_CONFLICT` 拒绝；仍处于远端查询阶段（staging 记录仍含远端 `task_id`）时，维持原校验：原 `task_id` 必须与等待记录一致，轮询预算沿用原截止时间与已消耗次数，10/20/30 秒三次自动重试与 Worker 调度不变。

临时压缩音频仅在 FFmpeg 成功并校验后写入运行恢复点；转写产物写完后删除临时音频并清空恢复字段，可重试失败期间保留供同一运行恢复。首页本地音频和学习助手录音共用 `MAX_AUDIO_DURATION_SECONDS`（默认 300 秒，设为 0 关闭时长校验及助手的自动停录）。两条链路按规范化 WAV 校验时长。Flask 请求体上限为 20 MiB，包含 multipart 开销。Look 回放通过课程处理流水线提取音轨，使用独立入口。

学习助手默认在 295 秒自动停止录音，给服务端时长校验留 5 秒余量。浏览器最多等待转写响应 5 分钟。录音在独立临时目录中处理，结束后清理，响应只含转写文字。转写草稿和问答输入共用 `MAX_AGENT_INPUT_CHARACTERS`（6000 字符）。真实 Bcut 验收需获得发送测试音频的授权。

依据：[audio_service.py](../../services/audio_service.py)、[bcut_asr_service.py](../../services/bcut_asr_service.py)、[transcribe_service.py](../../services/transcribe_service.py)、[agent_voice_input_service.py](../../services/agent_voice_input_service.py)。

### 6.2 模型连接与协议

`get_llm_service` 在登录请求中读取该用户设置；后台通过 `background_llm_connection` 的 ContextVar 绑定启动者连接，退出时 reset，避免跨用户串 Key。没有请求上下文时才走 headless 环境配置；用户配置读取失败返回 `LLM_CONFIG_UNAVAILABLE`，不会静默回退。

Provider 使用 OpenAI SDK 的 **Chat Completions**，非 Responses、非流式。业务提示和 JSON 解析位于 `services/llm/business.py` 等业务模块。JSON 可解析不等于 schema 或事实正确；tool calls 还核对对象形状、唯一 call ID、function 类型和 finish_reason，明确 length/不完整不能当成功。

2026-12-06 基于 `91b5836` 的增量修改将课次笔记正文请求的读取超时设为 75 秒，以容纳长转写的生成等待。75 秒是等待下一段响应数据的上限，连接、写入和连接池等待仍为 30 秒。正文请求继续使用当前模型和服务端的思考设置。其他文本生成沿用默认读取超时，模型设置测试和 Agent 继续使用各自的超时预算。 [课次笔记生成](../../services/llm/business.py) · [模型传输](../../services/llm/openai_compatible_provider.py)

模型 URL 保存时检查 HTTPS、无用户信息/query/fragment、禁止常见本机/私网地址。传输时检查 DNS 结果并关闭重定向。内置 HTTPS 主机对 `198.18.0.0/15` DNS 代理映射有明确例外，HTTP 另有显式环境开关。API Key 由系统 keyring 保存，模型设置 JSON 无明文 Key。

2026-12-03 基于 `2415824` 核对同济校园网访问。传输仅允许该精确域名通过 HTTPS 443 联系此次确认的两个校内地址 `10.67.0.251`、`10.67.0.252`，HTTPS 仍校验证书。该域名若还解析出其他内部地址，请求会被拦截。 [同济大学平台说明](https://nic.tongji.edu.cn/fwzn/kyfw/rgznfwpt.htm)

2026-12-05 基于 `157215b` 核对同济认证诊断。网关在缺失 Key 和未知 Bearer Key 时均返回 403，但响应内容不同。设置接口仅把该域名的两条已知认证响应映射为固定提示，用于模型列表、文本测试和函数调用测试。其他认证响应使用通用提示。

2026-12-03 基于 `d956d59` 增量核对模型列表。`POST /api/settings/llm/models` 要求登录和 CSRF，接收当前表单的 `base_url` 和可选 `api_key`。后端复用 URL 与传输校验，向该地址的 `/models` 发起 GET，将可填写的模型 ID 去重后返回 `data.models`。留空 Key 时，仅当规范化后的地址等于该用户已保存的地址才使用凭据库。查询期间使用的 Key 和选中的模型由「保存」操作持久化。模型列表仅用于选择，Voice Agent 的 Tool Calling 能力需单独验证。服务未提供列表时仍可手填模型 ID。

2026-12-03 基于 `665b27f` 核对连接验证。`POST /api/settings/llm/test` 用当前地址和模型 ID 向 `/chat/completions` 发送固定测试消息。收到有效的文本回复后返回 `data.chat_completions_compatible: true`。认证、超时和响应格式故障会提示兼容性未能验证，具体原因见响应的 `data.reason`。请求只使用表单中的 Key 或与已保存地址匹配的凭据，无需保存表单即可测试。

2026-12-03 基于 `faf34f7` 核对 `POST /api/settings/llm/test-tools`。接口要求登录和 CSRF，共用连接测试的表单配置、凭据和地址校验。第一轮发送单个测试函数声明，要求模型返回匹配的函数名和参数。第二轮用同一 `tool_call_id` 发送生成的验证码，验证模型能在最终文本中返回该值。通过时返回 `data.tool_calling_compatible: true`，失败原因见 `data.reason`。两轮均按 Voice Agent 的 `tool_choice=auto` 请求。测试仅处理合成数据，真实业务工具另做场景验收。

依据：[llm_service.py](../../services/llm/llm_service.py)、[openai_compatible_provider.py](../../services/llm/openai_compatible_provider.py)、[llm_settings_service.py](../../services/llm_settings_service.py)。

### 6.3 为什么课堂概览与通知分开

概览由生成的 notes 提炼学习重点；通知需回到 transcript 证据，不能只根据模型笔记推断作业或截止时间。`lecture_analysis_service.py` 对约 12000 字符块提取 local events，规范化、过滤证据，再聚合主题和合并通知。概览分支（`build_class_overview`）严格使用 `{topics}` 合同：已知冗余根字段 `summary` 由 Python 确定性剔除；其余格式错误按草稿是否带有可恢复内容选择一次有界恢复（有内容时格式修复一次，空内容时基于完整 notes 重新生成一次），恢复结果仍按严格 topics 校验，最多一次额外模型调用；质量问题（空字段、重复标题、超 8 主题、超长）直接失败，不做质量重写。通知分支维持既有分块与全局合并阶段的有界修复规则，两分支预算互不占用。合法空通知保留为空，失败则显示失败，不用空列表伪装。

两个分支分别记录成功/失败，重试复用成功分支，减少无意义重复模型调用。代价是需要更复杂的状态表达；segment ID/规则校验能阻止部分编造，无法保证真实语义绝对准确。真实课程仍需核对原文与通知证据。

依据：[lecture_analysis_service.py](../../services/lecture_analysis_service.py)、[lecture_pipeline.py](../../services/lecture_pipeline.py)、[notification_presentation.js](../../static/js/notification_presentation.js)；用例 LOOK-06。

### 6.4 跨课次复习提纲

课程课次页按用户、Look 账号和教学班缓存提纲版本、是否有提纲，以及课次 ID、纳入状态和笔记来源状态。页面先用缓存恢复「生成复习提纲」或「更新课程提纲」、查看按钮、课次计数与逐课状态，再在后台读取最新状态。无提纲时查看按钮禁用，仍显示已确认的计数；无缓存且尚未读到结果时留空统计和逐课状态。选择课次和提交提纲仍以本次读取结果为准。

2026-12-05，以 `16edbf6` 为开发基线，复验例题保留、提取边界和条件表达，并在 `8d30cdd` 后补验公式各自的前提和例题操作指代。提取截断与预算定位见 2026-12-04 的独立验收。第 4 步的课程页出处、阶段显示与任务恢复沿用 `1f74fd3` 的验收基线。验证范围见 [LOOK-07](03_TEST_CASES.md#look-07-生成跨课次复习提纲)。 `b6d5211` 的上线前验收记录了实时接入和冻结输入下的内容波动。

2026-12-06，以 `413db5d` 为开发基线局部核对阅读入口、Note 存储和归纳输出。课程页通过 `GET /api/look/accounts/<account_id>/courses/<course_id>/review-outline` 读取版本和课次覆盖。GET 校验登录、账号和课程归属，并设置 `Cache-Control: no-store`。有已发布版本时返回 `outline_url` 和 `outline`（标题、课程名、Markdown 正文）。响应还包含 `topics`、按 ID 索引的 `evidence` 和覆盖 `lectures`。

「查看提纲」进入 `/look/accounts/<account_id>/courses/<course_id>/review-outline`，独立阅读页沿用 `note_detail.html`、`note_detail.js` 的请求和状态反馈以及 `markdown_math.js` 的正文渲染。条目末尾的编号对应 `lectures.source_number`。来源列表链接到现有笔记详情，来源笔记更新时提示重新纳入，笔记不可用时显示课次和状态。阅读页可以刷新，也可直接返回对应的课程。

「导出」在当前页读到非空正文后可用。浏览器使用已加载的标题、课程名、Markdown 正文和按编号排列的来源笔记名称及状态生成 UTF-8 `.md` 文件，文件名包含课程名和提纲标题。导出使用当前阅读版本，从页面直接发起下载。

自 `45e43c1` 基线增量起，常规提取使用同一规则识别能唯一定位的单行坐标单位定义。原 Markdown 片段完整保留，定义另有绑定课程、课次、Note ID 和版本的片段 ID。同笔记的相同坐标对与单位只取第一处可唯一定位的定义。提取响应校验通过后，后端确定性保留该行证据，模型未选中也会随批写入检查点及发布记录，再按普通证据进入归纳。该证据可参与确定复习条目与来源。判据与公式等详细内容由来源笔记提供。

同路径的 POST 接收 `revision` 和不同的 `lecture_ids`。通过 CSRF、课次归属和笔记准入后返回 202 与 `course_review` 任务。全无已发布笔记时返回 422。活跃任务的相同选择返回原任务，改选课次返回 409。入队时按已知日期和上课时间确定课次顺序，未标日期的课次沿用 Look 返回顺序。Worker 沿用任务的有序课次清单，每 5 节划为一批。

Worker 逐节读取已发布的 Note 正文和可用课堂概览。每条证据保存稳定 ID、课程与课次、Note ID 及版本、知识点、原文摘录，以及材料中存在的条件、公式、步骤、例题和易错点。后端按 Markdown 段落及带粗体标签的列表项切分笔记原文，单个片段最多 900 字符，片段 ID 绑定当前课程、课次与 Note 版本。提取输入额外标记含例题措辞的候选片段 ID，提示保留具体输入、符号、操作及对照结果。通用判据和有附加前提的捷径分开提取。模型只返回原文、例题和易错点的片段 ID，正文内容由后端从当前片段取回。原文字段回填、无效或其他课次及版本的片段 ID 均拒绝提取。课堂概览用于理解上下文。模型响应被截断时当前批次不写检查点。每批提取成功时，把课次、Note ID 与版本和证据一起原子写入课程的提取检查点，写入成功后才报告批次完成。有效空数组也写入检查点，发布后撤回该课次的旧证据并显示「已检查 · 无复习要点」。重试复用匹配当前笔记版本的已发布或已检查结果，继续处理没有检查点或版本已变化的课次。当前批次尚未写入的结果随批次重跑。

归纳合并本次提取与仍匹配当前已发布笔记的存量证据。存在有效证据时请求一次全课归纳，请求仅投影知识点、条件与请求内短编号。模型按课程主题输出知识点和题型名称，合并语义重复项并汇集出处。后端校验主题和条目的单行长度（最多 32 字符）、常见公式及句子标记，并合并同主题的同名项，校验短编号后还原为稳定证据 ID。无有效证据时可直接发布空提纲。应用按系统提示与 JSON 输入的 UTF-8 字节数估算输入 token，另计 256 token 消息余量。默认预算为 32,768，DeepSeek 官方 HTTPS 端点的 `deepseek-chat` / `deepseek-flash` 在全课归纳时适用 49,152。归纳失败或超预算时保留检查点与上一版。笔记版本匹配时，重试可直接进入归纳。

在同一用户、Look 账号和课程内，已发布提纲以 `source_type=course_review` 保存到 Note 数据文件，沿用 Note 的规范化、写锁和原子写入。正文存入 `content`，主题、证据、发布版本和任务回执存入同一条记录的 `review`。课程接口提供这类记录的只读访问。普通笔记写入保留现有提纲。提取检查点仍在 `data/course_reviews/`，独立的旧测试提纲按未发布处理，可从当前已发布笔记生成。发布前持有课次发布锁和 Note 写锁，复核提纲版本、证据归属及本轮使用或撤回证据所依据的 Note ID 与版本。冲突时保留已发布版本，并在 `error.lecture_ids` 标出需重新纳入的课次。

自 `3babcad` 基线后的修复起，提纲的结构化提取与全课归纳各自请求关闭思考。仅当服务商为 `deepseek`、模型为 `deepseek-flash`、基础地址为 `https://api.deepseek.com` 或其 `/v1` 路径时，才通过 SDK 的 `extra_body` 发送 `{"thinking":{"type":"disabled"}}`。两阶段分别使用原有的 4,096 和 8,192 输出上限。模型设置、普通生成和工具调用沿用各自的请求参数。提取截断时当前批不落盘；归纳截断时保留已完成的检查点和上一版。 [DeepSeek 思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)

正文、有效证据、课次覆盖、递增版本号与发布任务 ID 一起原子写入。课程页在提取和归纳期间仍可读上一版。重启时，后台任务服务用同一任务的发布回执补齐完成状态。其余未结束的任务标记中断，用户可手动重试。在补齐状态时无需重新调用模型或再发布提纲。Worker 以 `extracting_review` 与 `synthesizing_review` 上报阶段，分别显示「提取课次要点」与「归纳整门课」。课程页和任务中心继续订阅同一轮询。课程页成功读取提纲信息后隐藏发布情况提示（包括暂无已发布提纲、空提纲），在任务完成后隐藏任务进度提示，生成中与失败、中断时继续显示进度或重试入口。从 `progress.detail` 读取已完成批次。失败或中断保留阶段与上一版提纲，成功发布后以新版本更新正文和覆盖。 [生成服务](../../services/course_review_service.py) · [后台任务服务](../../services/processing_task_service.py)

### 6.5 课堂原视频回放

课程页使用当前课次列表对应的 `account_id` 生成 `/look/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/replay`。回放页接受可选的 `?t=秒数`。时间从视频开头起算，超出时长或格式无效时从头开始。播放器加载元数据后定位，由用户启动播放。

回放页每次进入或点击「重试」时调用同路径加 `/api` 前缀的 GET 接口。接口校验 LectureMate 登录、Look 账号所有权、当前课程归属和课次可见性，检查回放可用性后按本次请求解析 HTTPS 媒体地址。成功返回 `data.url`、`course_name` 和 `lecture_title`，响应标记 `Cache-Control: no-store`。Look 会话留在后端。权限丢失、课次不可用和 Look 登录失效沿用现有接口错误码。按当前账号取回放的已有接口使用相同的访问校验。

原生 `<video>` 直接读取 MP4，离开页面时暂停并释放媒体请求。遇到通用播放错误，可重新取地址以恢复到最后记录的位置。HLS 等格式走「去 Look 观看」，该链接指向该课次的官方播放页（`livingroom` 带 `course_id`、`sub_id` 和 `tenant_code`），在 Electron 中使用系统浏览器打开。直连依赖上游媒体支持浏览器分段读取，本流程不经 Flask 转发视频。 [回放路由](../../routes/look_routes.py) · [播放逻辑](../../static/js/look_replay.js) · [LOOK-08](03_TEST_CASES.md#look-08-在应用内观看课堂回放)

初级版字幕由同源 GET `/api/look/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/captions.vtt` 提供。它重新核对与回放相同的登录、账号、课程、可见课次及回放权限，再用 `read_published_look_notes` 读取校验过的当前发布结果，由 `load_note_transcript` 提供视频起点相对时间（秒）和文本。临时结果、已删除笔记和其他身份的转写不作为字幕来源。成功返回 UTF-8 `text/vtt` 和 `Cache-Control: no-store`；没有可用分段时返回合法的空 WebVTT。转换保留 0 秒，输出毫秒精度，并把转写文本作为纯文本编码。

播放器使用原生 `<track>`，默认关闭显示，可用「课堂字幕」开关。原生视频时钟处理播放、暂停、拖动和 `?t=` 定位。缺少发布分段或字幕轨加载失败时仅提示字幕状态，不改变原 MP4 直连。初级版不包含转写列表、点击跳转、高亮、自动跟随或章节导航。 [字幕编码](../../services/replay_caption_service.py)

课堂通知通过同课次 GET `/api/look/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/notifications` 单独读取，沿用字幕的回放权限和已发布 Note 投影；返回通知卡片字段（标题、摘要、分类、截止时间、可用的 `source_time.start`），不返回证据正文。笔记详情和回放页共用卡片渲染器，分类标签由回放页开启。回放页仅为已发布证据提供的有限非负时间显示回看入口（含 0 秒），不把历史通知的 `timestamp` 当作已校验时间。没有发布结果或通知时返回空列表；接口错误仅改变通知区状态。

录像时间和截止时间独立显示。点击录像时间，在当前路由通过原生媒体 `currentTime` 定位到 `max(0, start - 3)`；元数据尚未加载时暂存目标位置。跳转不调用 `play()` 或 `pause()`，沿用当前字幕轨。 [通知卡片](../../static/js/notification_presentation.js) · [LOOK-08](03_TEST_CASES.md#look-08-在应用内观看课堂回放)

课件由同课次 GET `/api/look/accounts/<account_id>/courses/<course_id>/lectures/<lecture_id>/slides` 独立加载，并使用与字幕、通知相同的权限和已发布 Note 投影。接口按笔记课件索引顺序返回每张快照的序号、录像秒数和用户目录下的同源 `/outputs/` 链接。时间不可靠时返回 `time: null`。`empty` 表示无快照，`untimed` 表示快照均无可靠时间，`ready` 表示至少有一张带可靠时间的快照。

索引通过 `timestamp` 和 `timestamp_valid` 记录采集时间。历史索引里未标明有效性的 0 秒须由同课次 Look 元数据确认同一张图确实标为 0 秒。跟随模式按时间排序，从 MP4 时长内查找最近且不晚于 `currentTime` 的快照，首张之前显示「课件尚未出现」。翻页进入手动模式，按索引顺序查看快照，包含无可靠时间或超出 MP4 时长的快照。全部无可靠时间时直接从第一页手动浏览。「回到视频进度」按当下的视频时间恢复跟随。翻页和恢复跟随只改变课件区，课件请求及单图加载失败也只在课件区显示。 [索引与时间](../../services/slide_service.py) · [回放课件视图](../../static/js/look_replay_slides.js) · [LOOK-08](03_TEST_CASES.md#look-08-在应用内观看课堂回放)

### 6.6 Look 课程搜索与选课外教学班

同济账号绑定、重新认证和会话续期由 Flask 后端启动 Playwright 无头 Chromium 完成。源码运行使用当前用户安装的 Playwright 浏览器，Windows 安装包由后端构建脚本捆绑同版本浏览器。应用通过 `look_browser_unavailable` 报告浏览器启动失败，已有账号的认证状态和凭据保持原值。 [安装与构建](../../README.md#本地运行) · [账号认证用例](03_TEST_CASES.md#ops-02-electron-包启动和退出)

账号元数据保存在 `data/tongji_accounts.json`，密码保存在系统凭据库。解绑清除该账号的密码、内存会话和 Look 缓存，保留元数据中的账号 ID 并将 `auth_status` 置为 `unbound`。账号列表、默认账号选择和按 ID 授权只接受已绑定账号。绑定时使用本地用户 ID 与标准化的同济用户名查找绑定记录。重新通过 IAM 认证并保存凭据后，原账号 ID 恢复可用，使笔记、课次产物和课程提纲继续按原 ID 读取。 [账号服务](../../services/tongji_account_service.py) · [账号生命周期用例](03_TEST_CASES.md#cfg-01-同济账号生命周期)

2026-12-12 按本轮源码核对。前端只使用本仓库后端，不再把课程名交给 Look 页面处理。上游路径来自 Look 官网搜索页的前端脚本：`GET /pptnote/v1/searchlist`，参数为当前账号的 `tenant_id`、`user_id`、`user_name`，加上 `title`、`realname`、`term`、`page`、`per_page` 和 `tenant_code`；学期下拉来自 `GET /courseapi/index.php/v2/schedule/search-term`（参数 `tenant`）。`search-term` 返回的 `id`（如 `39`）是 `searchlist` 的学期过滤值，`term_name`（如 `20261`）是搜索结果里的学期代码；应用以 `id` 作为下拉值和 `term` 参数，用 `term_name` 作为分组、成员学期和可读标签的依据，并按可识别的学期代码从新到旧排列，默认选中最新一项，不提供「全部学期」。官网搜索页使用同一个接口，但只排除 `recommend`；本应用进一步只保留 `multi` 或未标类型的教学班，因此应用结果集是官网搜索的子集，属于产品范围选择。2026-12-09 用有效会话核对真实响应：`title` 是课程名，`subject_title` 是命中的课次标签（示例格式为「某日第 1–2 节」），`course_id` 是稳定教学班标识，`term_name` 是学期代码；课程编号只在课次详情 `course_code` 中返回，搜索行没有。教师筛选 `realname` 由 Look 做模糊匹配，一次搜索可返回多位姓名近似的教师，应用不能把它当成精确过滤；页面按返回结果显示，不做二次猜测。

`GET /api/look/search/terms` 由后端按当前绑定账号读取可用学期。`GET /api/look/search/courses?title=&teacher=&term=&page=` 必须带一个该账号可用的学期 id，缺少或失效时分别返回 `LOOK_SEARCH_TERM_REQUIRED` / `LOOK_SEARCH_TERM_INVALID`（400），不会退回跨学期查询。路由用学期列表把 id 解析成 `term_name` 代码后交给搜索，搜索把匹配到的教学班按每个 `course_id` 一条返回；同一课程同一老师的不同学期或不同教学班都分别成行，不按课程/老师合并。只保留与该学期代码一致的成员（上游若返回其他学期则丢弃，缺少学期字段时按该学期代码归属；比较使用 `term_name`/term 代码而不是筛选用的 `term_id`，并在按 course_id 去重前过滤，避免异学期行先出现挡住同学期行）。每个结果都是可通过 `course_id` 进入课次目录的教学班（类型为 `multi` 或未标类型、课程名非空），`recommend`、单次讲座等类型和 `course_id` 为 `null` 的条目被丢弃。上游按教学班分页，同一门课的多个班可能落在不同页，因此后端先读取有界数量的上游页再逐条返回：页数上限为 `SEARCH_AGGREGATE_MAX_PAGES`，整次读取还有 `SEARCH_AGGREGATE_TIME_BUDGET`（20 秒）预算。该预算用于「是否再发起一次读取」以及每次读取的超时上限，覆盖同一预算内的身份读取和搜索读取，因此不保证响应在 20 秒内完成：连接超时或响应体读取卡住按超时处理（Requests 会把响应体读取超时包装成连接错误，需按异常链识别），而连接被拒绝、域名解析失败属于普通请求失败，不会被当作可保留已读页的超时。某次上游读取超时且此前已读到页时，已读结果照常返回并把 `truncated` 置为真；第 1 页就超时才作为请求失败返回，因为此时没有可展示的结果。是否继续翻页只看 Look 返回的总数和每页行数，某页的行全部被过滤时仍会继续读下一页，避免首屏误报无结果；触到任一上限时在响应里标记 `truncated`，由页面提示缩小条件，空结果也不会被写成「没有找到」。课程名和教师先折叠连续空白再输出；缺少教师的教学班仍按各自 `course_id` 独立成行。响应顶层 `classes` 为当前页教学班数组；每个结果包含 `id`（Look 的稳定 `course_id`）、课程名、老师、`class_name`、`semester` 和 `term`；真实搜索行没有班名，因此 `class_name` 通常为空，页面用 `id` 区分同一老师的不同班次。分页单位是教学班，`total` 为教学班数，`upstream_total`/`scanned_pages` 保留上游统计；响应顶层同时带 `term`（学期 id）和 `term_code`（学期代码）。空白课程名、超长条件、缺少学期、非数字学期、非当前账号可选学期和非法分页在服务层或路由层直接拒绝。学期列表在搜索前读取并用于校验；读取失败时搜索失败，不退回跨学期查询。

2026-12-12 按 `templates/look.html`、`static/js/look.js` 核对搜索与关注展示。课程页复用原有标题字号、输入控件与按钮样式，搜索按钮与课程名、教师、学期控件同行。搜索结果显示「课程名／教师 · 教学班 ID／查看课次、关注」，关注区按课程名、教师、学期与教学班 ID、操作排列。结果标题显示教学班总数，扫描截断时注明「仅已读页」。每个教学班一条，包含课程名、老师和教学班 `id`；同一老师的不同班次直接分成多行。进入 `/look` 时，服务端按当前用户和活跃 Look 账号读取学期缓存。有效缓存随 HTML 提供，页面直接填入选项；缓存缺失、过期、为空或账号需要重新认证时请求 `/api/look/search/terms`。学期接口和课程搜索的实时学期读取成功后均更新磁盘缓存，沿用 `LOOK_COURSE_CACHE_TTL`（默认 900 秒）。学期下拉不提供「全部学期」，默认选中服务端排序后的最新学期；提交时必须带一个学期，加载中或列表为空时提示而不发起搜索；首次读取失败后再次提交会重试读取学期。每条结果的「查看课次」直接指向带本次搜索账号的 `/look/courses/<course_id>?account=<account_id>`；不再渲染分组页链接。直接链接固定产生结果的账号，避免在另一个标签页切换账号后打开别的班。正常搜索流程不再进入分组页，也没有展开操作。请求带递增序号，新的搜索会中止上一次请求并忽略迟到的响应，快速连续搜索不会回退到旧结果。翻页和学期切换都沿用当前结果对应的已提交课程名、教师和学期，不读取尚未提交的输入。响应带本次搜索的 `account_id`，账号变化时重新读取新账号的学期并从第 1 页重搜；教学班链接和关注请求均绑定产生结果的账号。搜索行和关注区按教学班 ID 同步按钮状态，同一班在请求完成前禁止重复操作。关注成功后使用服务端返回的课程信息更新列表和计数，取消最后一个关注后隐藏关注区。若本次请求仍带旧学期或非首页，丢弃该结果并按原提交的课程名和教师从第 1 页重新搜索。同账号下若选中学期不再出现在返回的非空选项里，同样丢弃该结果并改为最新可用学期从第 1 页重搜；学期列表为空时禁用搜索并提示。学期列表请求带代次保护，旧账号迟到的响应不能覆盖新账号的选项或已完成搜索。空白输入、无结果、请求失败和需要重新登录分别有独立提示；未绑定或需要重新认证时给出账号管理入口。旧 `/look/search/groups/<group_key>` 地址仍保留兼容，其「查看课次」链接带上已提交的课程名、教师、学期、页码和产生结果的快照令牌 `snapshot`；正常搜索结果不再生成该链接，也不依赖分组快照。从课程组返回或刷新 `/look?title=&teacher=&term=&page=` 时，页面按这些参数回填表单并自动重跑同一次搜索，学期下拉在选项到达后回显同一学期；旧链接或书签携带 `term_name` 代码时先映射到对应 id。若该学期不可用，提示已改为最新学期并从第 1 页重搜。本次运行期间，页面还把最近一次已提交的搜索（课程名、教师、学期、页码、当前页结果和滚动位置）写入标签页级 `sessionStorage`：从教学班页返回或刷新 `/look` 时，按页面提供的缓存或学期接口响应确认当前账号和所选学期，再按快照回显同一页；账号未确认或学期列表读取失败时不显示缓存结果。带 `title` 的链接地址优先于快照。快照绑定产生它的 Look 账号，账号变化时丢弃结果并提示「已清空上次的搜索结果」（保留已输入条件供重新搜索），快照中的学期已不可用时改为最新学期从第 1 页重搜。删空课程名会中止在途请求、清空结果与分页、删除快照，并用 `history.replaceState` 去掉地址中的 `title`/`teacher`/`term`/`page`，避免刷新后又按旧链接重搜。快照带页面的运行标识（`data-look-runtime`，取自进程级 `conversation_store.runtime_id`），后端重启后旧快照直接丢弃；快照只存在当前标签页，关闭标签页即失效，服务端不保存。

正常搜索结果不再进入分组页：每条结果直接进入 `/look/courses/<course_id>`；旧 `/look/search/groups/<group_key>?title=&teacher=&term=&snapshot=&page=` 仅保留兼容。`group_key` 由学期、课程名和教师决定，因此旧链接仍靠 `snapshot` 绑定产生它的那次搜索；新搜索不再写入快照，旧分组页只对已有进程内快照有效，默认保留 10 分钟、最多 200 条。`GET /api/look/search/groups/<group_key>` 先按当前用户和账号取出快照，再逐页读取成员教学班的课次目录，因此「加载更多」沿用同一批班级和同一顺序，不会因为重新搜索而重复或漏掉班级；快照缺失、过期、属于其他用户或账号、或 `group_key` 与快照不符时统一返回 `LOOK_GROUP_EXPIRED`（410）并要求重新搜索，且不会先读 Look；页面把 410 当作终态，清空已加载班级并停用「加载更多」和「刷新课次」，只保留「返回重新搜索」；该链接复用页面顶部返回链接的地址，因此仍带回已提交的课程名、教师、学期和页码。旧分组页的批次若超过快照容量（正常每页远低于上限），该批不写入且不淘汰旧快照，旧分组页对应的入口不渲染分组链接，改为提示重新搜索（目录接口只能按令牌取班级，空令牌的链接必然被拒绝）；正常搜索结果不受影响。成员教学班按 `SEARCH_GROUP_CLASS_PAGE_SIZE`（8 个）分页读取：响应带 `class_total`、`offset` 和 `has_more`，页面在还有剩余时显示「加载更多教学班」并保留已加载的班级；整页读取还有 `SEARCH_CATALOG_TIME_BUDGET`（20 秒）预算，每次教学班读取以剩余预算作为请求超时，预算用尽或某班超时后停止读取该页，已读班级照常返回，超时的班级在该班下提示，未读班级仍通过 `has_more` 和「加载更多」继续读取，不会因超时被静默丢弃。上游扫描未完成时用 `truncated` 单独提示「搜索结果不完整」。页面按学期分组，每个教学班标题显示课次详情里的课程编号和稳定 ID（如「教学班 A001（ID 90001）」；详情读取失败时只显示 ID），并列出日期、节次和回放状态；标题链接和回放请求固定快照所属的 Look 账号，避免切换活跃账号后进入其他上下文。状态文案复用 `LookLecturePresentation.replayStatusLabel`（可回放、暂未提供录像、回放生成中、回放状态待确认），与单个教学班目录一致，未确认的状态不会被写成「暂未提供」。单个教学班读取失败只在该班下提示并可点「刷新课次」重试，不影响其他班级。这一步只读取元数据，不请求任何回放地址；搜索回放默认开启（`LOOK_SEARCH_REPLAY_ENABLED=true`），关闭时页面不渲染回放入口，只提示「搜索回放待授权开放」。返回链接回到 `/look` 并带回已提交的筛选和页码，快照令牌不进入搜索页地址。原 `/look/search/courses/<course_id>` 页面保留，用于直接进入单个教学班；该页面同样按发布开关渲染，关闭时不显示「观看回放」而只保留回放状态和官网提示，因此两个搜索入口的行为一致，「我的课程」不受影响。
2026-12-10 起，每条搜索结果直接进入 `/look/courses/<course_id>`；旧分组页仅保留兼容，正常搜索不再进入。该页和「我的课程」共用同一个课次页与五个操作位（观看回放、查看笔记、删除/恢复笔记、重新生成笔记、开始/重新处理）。服务端 `resolve_look_course_access` 先按当前账号的实时课程列表判断是否已选：已选读取该班课次；未选则用 `get_search_course` 读取 Look 搜索目录中的同一教学班，并把来源标记为 `search`；课次列表读取在课程列表不可读时把来源标记为 `unverified`，页面按课外班处理。课程提纲 GET 走 `current_look_course_lectures(cached=True)`，优先使用账号课程与课次缓存，Look 暂时不可用时仍能读取已生成提纲；提交提纲和 worker 使用实时列表重新核验，课程列表不可读时拒绝，避免把无法确认的班级关联到提纲。观看回放与课外处理是两个权限：观看沿用 `LOOK_SEARCH_REPLAY_ENABLED`（默认开启），处理使用 `LOOK_SEARCH_PROCESSING_ENABLED`（默认开启，可关闭以禁止课外处理）。关闭处理开关时，网页、助手、回放转 WAV、任务重试和后台 worker 都会拒绝课外处理并返回 `LOOK_SEARCH_PROCESSING_DISABLED`；课程列表不可读时返回 `LOOK_SEARCH_PROCESSING_UNAVAILABLE`。查看、恢复和重新生成已有笔记不受处理开关影响，但重新生成仍要求原课次在 Look 目录中可读。课程提纲只读取该账号已有的课堂笔记，因此搜索来源与已选课程使用同一读取和生成流程；`current_look_course_lectures` 对已选课程可读缓存、对未选课程用 `get_search_course` 解析搜索班，worker 也能处理其提纲任务；课程列表不可读时拒绝，避免把无法确认的班级关联到提纲。`GET /api/look/courses/<id>/lectures` 返回 `source`、`course` 和 `account_id`，并接受 `account_id` 查询参数把读取固定到页面账号；`lecture-results` 同样接受该参数。`GET/POST /api/look/follows` 与 `DELETE /api/look/follows/<course_id>` 维护按用户和 Look 账号隔离的关注列表（`data/look_follows.json`），也接受显式 `account_id`；关注只保存教学班导航元数据，不授予回放或处理权限，取消关注不删除笔记或产物。已发布的课堂笔记继续统一进入「我的笔记 → 课堂笔记」，该筛选按 `account_id + course_id` 分组，显示课程名和教学班稳定 ID，并提供带原账号的 `/look/courses/<id>?account=<account_id>` 回链；页面会校验该账号归属，避免切换活跃账号后打开错误上下文。



`GET /api/look/search/courses/<course_id>/lectures/<lecture_id>/replay` 先检查发布开关 `LOOK_SEARCH_REPLAY_ENABLED`（默认开启）：关闭时返回 `LOOK_SEARCH_REPLAY_DISABLED`（409）和官方课次入口，既不读取课次目录也不解析媒体。开启后优先使用请求里的 `account`：搜索回放页从共享课次页带入该参数，接口先校验账号归属，再按该账号重新读取教学班和课次；显式账号无效时拒绝，不静默回退到另一个标签页的活跃账号；只有未提供账号时才使用当前活跃账号。按账号重新读取该教学班和课次，确认课次存在、可见且标有回放，再解析媒体地址。2026-12-09 起暂时移除 403 选听设计：搜索回放不再读取 `study-auth`，不再返回 `LOOK_ENROLL_REQUIRED`（403）或选听入口；相关错误类型、响应辅助函数和前端的教学班目录入口已清理。`401` 仍按登录失效处理，其他非 200 响应（含 403）按 `LOOK_REQUEST_FAILED`（502）返回，不会误报重新登录。受限课次因此按普通媒体解析处理：能取到媒体地址时交给播放器，取不到时返回 `LOOK_REPLAY_UNAVAILABLE`（409）「该课次当前没有可用回放」。搜索回放调用 `get_replay_resource(..., classify_media=True)`，由 `classify_media` 决定是否探测媒体类型；账号回放仍不探测。解析媒体地址时用一个不带 Look Cookie 的 `Range: bytes=0-0` 请求读取响应类型：路径 `.m3u8` 或 HLS MIME（如 `application/vnd.apple.mpegurl`）判为 HLS，路径 `.mp4` 或 `video/mp4` 判为 MP4，其他为未知。探测只发往 `LOOK_TONGJI_BASE_URL` 的精确 HTTPS 源（同一主机和端口，不含子域），且不跟随重定向；其他源站的地址不探测、仍按路径推断，因此 Look 若改用 CDN 或新端口需先更新该源站。只有 2xx 响应才决定格式，错误页的响应类型不会被当作媒体类型。搜索回放的主接口候选还接受无扩展名的签名媒体地址（路径末段不含点）；账号回放不做后端 MIME 探测，播放器仍只播 HTTPS MP4。主接口只给出无后缀地址时仍会先读备用接口，备用接口给出带媒体后缀的地址时优先使用，避免无后缀猜测抢走可播放的媒体文件。探测未确认格式时（连接失败、非 2xx 或重定向）会标记为未确认：路径已给出格式时照常返回，仍为未知时接口返回 `LOOK_REPLAY_UNAVAILABLE`（409）「暂时无法确认回放格式，请重试」，播放器显示重试入口；探测成功但响应类型不是媒体时按已确认的不支持格式处理。成功响应在 `url` 之外返回 `media_type` 和 `content_type`。解析不到地址时统一报「暂无可用回放」。课次下架或上游临时不可用沿用原有错误码。 [搜索服务](../../services/look_service.py) · [快照服务](../../services/look_group_snapshot_service.py) · [路由](../../routes/look_routes.py) · [课程页](../../templates/look.html) · [LOOK-09](03_TEST_CASES.md#look-09-查找选课外的课程)

搜索来源的回放页复用现有播放器，只渲染视频和 Look 官方入口，不渲染字幕、课件和课堂通知（这些依赖该课次的已发布 Note）；失败时状态区显示「重试」，返回课程课次使用页面顶部的返回链接，播放器内不再单独提供教学班目录入口。播放器先读后端返回的 `media_type`，旧响应再退回 URL 后缀：`mp4` 交给原生 `<video>`；`hls` 显示「当前播放器暂不支持在应用内播放」并保留 Look 官方入口；未知格式同样提示并保留官方入口。仍然只播放 HTTPS MP4：直连由浏览器完成，媒体地址由后端在点击时解析，签名和 Cookie 不进前端错误信息。2026-12-09 用一节授权课程验证：`get-sub-info` 返回 `look.tongji.edu.cn` 下的 HTTPS MP4，未携带 Look Cookie 的 `Range: bytes=0-0` 请求得到 `206`、`video/mp4`、`Content-Range`；在应用内播放、暂停和拖动到 90% 均成功，播放器显示了可用时长。因此当前不实现按课次流式转发；若后续真实样本表明媒体依赖上游会话，再按课次和账号增加同源转发。 [播放器](../../static/js/look_replay.js)

`lecture-results` 为当前账号和教学班的可读笔记返回 `note_id` 和 `note_title`。课程页在确认课次列表后，把未在列表中的有效笔记显示在「未列出的课次笔记」。这些链接沿用笔记详情的归属校验，链接到原 Note ID。回放、处理和提纲选择继续使用 Look 当前可见课次。 [课次结果接口](../../routes/look_routes.py) · [课程页](../../static/js/look_course.js)

### 6.7 桌面端识别和保存 Look 录像

桌面 Look 窗口由 `desktop/look_window.js` 创建。它使用单独的 Chromium 会话，首次需要走同济 IAM 官方登录。窗口只允许 Look 和同济 IAM 主页面导航，远程页面运行于隔离、开启沙箱的渲染进程。主窗口中打开的 Look HTTPS 页面统一交给这个可观察窗口，不再落到不可观察的系统浏览器；非 Look 链接按原方式处理。

主进程在该窗口的会话中观察响应，按 HTTPS `.mp4` 后缀、`Content-Type`（`video/mp4`，或 `.mp4` 的 `application/octet-stream`）和 `media` 响应类型筛选，不依赖固定 `/play/` 路径；`/preview/` 等预览路径直接排除。只有 `GET` 的 `200`/`206` 响应进入候选；`206` 用 `Content-Range` 的总长度，`200` 用 `Content-Length`，非法范围或大小不一致的响应丢弃。候选按媒体 URL 归并请求次数；播放器快照只接受正式回放页中已开始播放的 `video#cmc_player_video`，并拒绝页面出现「申请选听」「无课程管理权限」「试看结束」「仅供预览」等文案。导航到另一课次或同一文档切换课次会清空候选。

用户通过「Look → 保存已获许可的 MP4…」指定路径。Chromium 在原浏览会话发起完整下载；若下载项中断、超时或无法启动，主进程在同一会话改用完整 GET 流式写入临时文件。两条路径都要求同一 Look origin、`200` 完整响应、MP4 文件头和与捕获总大小一致的字节数，通过后才将临时文件移到所选位置。失败会清理临时文件。完成窗口提供「打开本地文件」。保存过程不触发音频提取、ASR 或笔记生成。 [媒体识别](../../desktop/look-extension/media.js) · [下载](../../desktop/look_download.js) · [LOOK-10](03_TEST_CASES.md#look-10-桌面端识别和保存-look-mp4)

### 6.8 网页版识别和保存 Look 录像

2026-12-08 按 `35ec8c1` 基线上的本轮修改核对；2026-12-09 与桌面端同步放宽到 Look 主机下的 `media` 响应。Edge 本地扩展使用 Manifest V3。网络监听限定在 Look 的 HTTPS `media` 响应，再按 URL 后缀和 `Content-Type` 筛选，按标签页、文档和课次关联，并与官方播放器实际播放的地址匹配。与桌面端共用 MP4 识别、`206` 总长验证、去重和预览限制判断；共享核心位于扩展的 `media.js`，桌面 Look 窗口直接复用它，两个入口只保留平台适配（`chrome.webRequest` 与 Electron `session.webRequest`）。本机页面注入范围覆盖 `http://127.0.0.1/*` 和 `http://localhost/*`，因此默认 5123 端口也能加载面板；页面没有 `[data-look-capture]` 时脚本直接退出。

扩展在 Look 回放页和同一浏览器窗口的本机 `http://127.0.0.1/look` 或 `http://localhost/look` 显示课名、时长、响应状态和次数，端口沿用当前部署。多个 Look 课次同时可保存时，从对应的回放页发起。会话内的媒体地址仅供扩展的保存页使用，课程页只收到展示字段。

保存页由用户选文件后重新核对课次与播放器。扩展发起同源完整 GET，要求 200、MP4 文件头和完整字节数。文件按流写入浏览器的临时副本，校验通过后提交，失败或取消时丢弃未完成写入。完成后可在扩展页播放本地文件。 [扩展入口](../../desktop/look-extension/manifest.json) · [LOOK-11](03_TEST_CASES.md#look-11-网页版识别和保存-look-mp4)

## 7. 权限、并发与关键 API

登录采用 Werkzeug password_hash + Flask 签名 session；未实现角色/RBAC 系统。CSRF 对已登录非安全方法校验全局 token 及同源，登录/注册为例外；Agent 动作另有确认 token。API 仍执行 owner 检查与文件用户根约束。

Agent 查询和短 ASR 按用户及 IP 限流：默认 60 秒窗口，Agent 60 次、ASR 20 次，每用户分别最多 2 个并发 lease；429 带 Retry-After，finally 释放并发 lease。限流是进程内机制，不是分布式配额。

| API 合同 | 前后端协作和重要限制 |
| --- | --- |
| `/api/auth/*`、`/api/health` | 身份与健康；health 返回 `status`、`pid`、`time`，桌面端用 `pid` 确认响应来自本次启动的后端；health 不证明模型/ASR 可用 |
| `POST /api/audio/upload`、`POST /api/transcribe/existing` | 上传与转写分开，已有 WAV 引用必须属于本人 |
| `/api/notes`、`/api/notes/<id>`、`/api/notes/search` | CRUD、摘要列表/详情/搜索；条件写使用 ETag/If-Match |
| `/api/notes/<id>/export`、`/api/notes/<id>/transcript` | 文件导出及 Look 转写按需 API（详情页无转写控件）；ZIP 检查发布产物，不启动生成 |
| `/api/look/accounts/*`、`/api/look/courses/*` | 账号/课程/课次；部分显式账号路由和当前账号路由共同存在 |
| `/api/look/search/courses`、`/api/look/search/courses/<id>`、`.../lectures/<id>/replay` | 选课外教学班的搜索、目录与回放；不要求课程在「我的课程」，权限由 Look 实时反馈决定，见 [6.6](#66-look-课程搜索与选课外教学班) |
| `GET/POST /api/look/follows`、`DELETE /api/look/follows/<course_id>` | 当前 Look 账号的关注教学班列表与增删；只保存导航元数据，不授予回放或处理权限，见 [6.6](#66-look-课程搜索与选课外教学班) |
| `GET/POST /api/look/accounts/<account_id>/courses/<course_id>/review-outline` | 读取课程提纲或提交跨批生成任务，进度与重试见 [6.4](#64-跨课次复习提纲) |
| `.../process`、`.../regenerate`、`.../reprocess` | 不同 operation，后台接收返回任务；不可把 202 当处理完成 |
| `/api/tasks`、`/api/tasks/<id>/retry` | 汇总本人任务、查询/移除终态/重试；无运行中取消端点 |
| `/api/voice-agent/query`、`/api/voice-agent/conversations/*` | 接收已验证页面上下文，返回 answer/navigation/actions/previews 和历史状态 |
| `/api/voice-agent/actions/<id>/confirm`、`/api/voice-agent/actions/<id>/cancel` | URL ID + 会话/CSRF 请求头，禁止 body/query 操作参数 |
| `/api/voice-agent/note-results/<id>/apply` | 用户应用预览，先回执去重，再解析临时结果 |
| `/api/voice-agent/transcribe` | 短录音转文字，不自动发 query |
| `/api/settings/llm`、`/api/settings/llm/models`、`/api/settings/llm/test`、`/api/settings/llm/test-tools`、`/api/settings/llm/api-key` | 用户设置、模型列表、文本和函数调用测试、删除本人 Key |

通用 JSON 响应由 `utils/response.py` 产生 `success/message/data`，具体状态以 route 为准；下载、重定向不是这个 JSON 形状。客户端 `static/js/csrf.js` 补全局 token，编辑器维护 ETag，助手额外维护会话/确认 token。

## 8. 已知限制与证据边界

- 所有锁和状态协议建立在单后端进程前提上；注册读改写没有业务锁，存在未复现并发风险，不应推广成“全项目事务安全”。
- Note 版本、动作快照、manifest 发布分别解决不同一致性问题，不能只增加一种锁就替代其他机制。长时负载/真实宕机/磁盘耗尽未在本次测试。
- 会话和临时结果会丢；动作日志持久化只保留有界回执，unknown 不自动重放。没有长期聊天归档、RAG、流式输出或通用工作流引擎。
- 真实服务质量、设备/桌面包、PDF/DOCX 视觉效果存在验收缺口。本次只确认 [02 中记录](02_TEST_WORKFLOW.md#8-附2026-10-25-文档建设轮的执行记录历史快照) 的测试，不将历史报告或 Mock 通过当作当前全链真实验收。

后续修改模型预算、上下文裁剪、确认例外、版本算法或任务发布顺序时更新本文件和相应 CASE；不要求逐函数复述或新增文档生成框架。
