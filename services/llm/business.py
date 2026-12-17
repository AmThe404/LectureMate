import json
import re

from services.llm.llm_service import LLMServiceError as LLMTransportError, get_llm_service
from services.lecture_analysis_service import AnalysisSchemaError, canonicalize_topic_overview


class LLMServiceError(Exception):
    """Raised when a LectureMate LLM operation cannot be completed."""

    def __init__(self, message, status_code=500):
        super().__init__(message)
        self.status_code = status_code


def _extract_json(text):
    raw_text = str(text or "").strip()
    if not raw_text:
        raise LLMServiceError("模型返回内容为空", 502)

    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text, flags=re.IGNORECASE)
        raw_text = re.sub(r"\s*```$", "", raw_text)

    try:
        return json.loads(raw_text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", raw_text, flags=re.S)
        if not match:
            raise LLMServiceError("模型返回内容不是合法 JSON", 502)
        try:
            return json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            raise LLMServiceError("模型返回内容不是合法 JSON", 502) from exc


def _normalize_tags(raw_tags):
    if isinstance(raw_tags, list):
        tags = raw_tags
    elif isinstance(raw_tags, str):
        tags = re.split(r"[，,、\s]+", raw_tags)
    else:
        tags = []

    normalized_tags = []
    seen_tags = set()
    for tag in tags:
        text = str(tag or "").strip().strip("#")
        if not text or text in seen_tags:
            continue
        seen_tags.add(text)
        normalized_tags.append(text[:12])
        if len(normalized_tags) >= 3:
            break

    return normalized_tags


def _normalize_metadata(metadata, content):
    if not isinstance(metadata, dict):
        raise LLMServiceError("模型返回 JSON 格式不正确", 502)

    title = str(metadata.get("title") or "").strip()
    tags = _normalize_tags(metadata.get("tags"))

    if not title:
        title = str(content).strip()[:15]
    title = title.replace("\n", " ").strip()[:15]

    if not tags:
        raise LLMServiceError("模型未返回有效标签", 502)

    return {"title": title, "tags": tags}


def _llm_json_completion(system_prompt, user_content):
    try:
        return get_llm_service().generate_json(system_prompt, user_content, temperature=0.1)
    except LLMTransportError as exc:
        raise LLMServiceError(str(exc), exc.status_code) from exc


def _analysis_json_completion(system_prompt, user_content, repair_prompt, defer_parse_repair=False):
    """Parse one Analysis response and allow one syntax-only repair attempt."""
    try:
        raw = get_llm_service().generate_text(system_prompt, user_content, temperature=0.1)
    except LLMTransportError as exc:
        raise LLMServiceError(str(exc), exc.status_code) from exc
    try:
        return _extract_json(raw)
    except LLMServiceError as error:
        if defer_parse_repair:
            return raw
        return _repair_json(raw, repair_prompt, str(error))


def _repair_json(raw_value, repair_prompt, error):
    user_content = (
        "以下模型输出不符合要求。只返回修复后的 JSON，不要解释。\n"
        f"校验错误：{error}\n原始输出：\n{raw_value}"
    )
    try:
        repaired = get_llm_service().generate_text(repair_prompt, user_content, temperature=0.0)
    except LLMTransportError as exc:
        raise LLMServiceError(str(exc), exc.status_code) from exc
    return _extract_json(repaired)


def _llm_text_completion(system_prompt, user_content, *, read_timeout=None):
    options = {"read_timeout": read_timeout} if read_timeout is not None else {}
    try:
        text = get_llm_service().generate_text(system_prompt, user_content, temperature=0.2, **options)
    except LLMTransportError as exc:
        raise LLMServiceError(str(exc), exc.status_code) from exc
    if text.startswith("```"):
        text = re.sub(r"^```(?:text|markdown)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    if not text:
        raise LLMServiceError("模型返回内容为空", 502)
    return text.strip()


def generate_note_metadata(content):
    note_content = str(content or "").strip()
    if not note_content:
        raise LLMServiceError("笔记正文不能为空", 400)
    prompt = (
        "你是一个智能笔记整理助手。请根据用户提供的笔记正文，"
        "生成一个简洁准确的中文标题和 1 到 3 个中文标签。"
        "标题长度控制在 15 个字以内，标签使用中文短词，不要太长。"
        "只返回 JSON，不要返回多余解释。JSON 格式如下：\n"
        "{\n"
        '  "title": "标题",\n'
        '  "tags": ["标签1", "标签2", "标签3"]\n'
        "}"
    )

    metadata = _llm_json_completion(prompt, note_content)
    return _normalize_metadata(metadata, note_content)


def generate_note_summary(content):
    note_content = str(content or "").strip()
    if not note_content:
        raise LLMServiceError("笔记正文不能为空", 400)

    prompt = (
        "你是一个智能语音笔记摘要助手。请根据用户提供的语音识别文本或笔记正文生成结构化摘要。"
        "不要编造原文没有的信息；摘要要简洁自然，适合学生笔记或会议记录阅读，通常控制在 80 到 200 字，"
        "原文较短时可以更短；main_points 提取 3 到 6 条主要观点，原文较短时可以少于 3 条；"
        "todos 只提取原文中明确出现的任务、安排或待处理事项，没有则返回空数组；"
        "keywords 返回 3 到 6 个中文短关键词，不要带 #。"
        "只返回 JSON，不要返回多余解释。JSON 格式如下：\n"
        "{\n"
        '  "summary": "摘要内容",\n'
        '  "main_points": ["要点1", "要点2"],\n'
        '  "todos": ["待办1"],\n'
        '  "keywords": ["关键词1", "关键词2", "关键词3"]\n'
        "}"
    )
    return _llm_json_completion(prompt, note_content)


def extract_lecture_notification_events(content, _segments=None):
    transcript = str(content or "").strip()
    if not transcript:
        raise LLMServiceError("课堂转写不能为空", 400)

    segments = [
        {"segment_id": str(item.get("segment_id") or ""), "text": str(item.get("text") or "")}
        for item in (_segments or []) if isinstance(item, dict)
    ]
    prompt = (
        "你是大学课堂通知整理助手。根据原始课堂 transcript 和 segments 只提取局部重要通知事件，不生成课堂知识分析。"
        "local_events 只提取会改变学生课后行动、课程安排、提交要求、行政流程、成绩规则、考试要求或后续课程参与方式的明确事项；相同事项的补充应合并，事项冲突时分开。"
        "从学生实际场景出发，优先回答学生要做什么、何时做、在哪里做；只保留少量真正需要学生行动或影响课程参与的重要通知，没有则返回空数组。"
        "常见场景包括课程群与入群/二维码/昵称、教学平台与提交/实名/成绩、具体作业、后续课程安排、考勤和考试。"
        "同场景相关补充要形成完整提醒，不能按每句话或每个操作拆碎；课程群和教学平台是不同主题，具体作业要求和 deadline 不得被平台介绍吞并。"
        "课程群提醒保留原文明说的加入方式、二维码获取和昵称要求；数字用途不明确时不要写成群号、建群数字或邀请码。"
        "根据上下文区分加入课程平台与加入聊天群：加课码发到群里只说明投递渠道，不代表该码用于入群，也不代表平台实名要求是群昵称要求。"
        "summary 直接面向学生，用简洁完整的提醒语气写明必要行动、条件和已明确的时间，不要逐句转述老师讲话，也不要遗漏二维码等实际操作信息。"
        "不得把普通知识点、公式重点、教学重点、“这个很重要”、“大家要记住”、一般学习建议或普通课堂讲解当作通知，即使老师强调其重要性。"
        "只有知识内容附带明确外部要求时才可提取，例如要求期末默写、下节课提交或作为作业完成。"
        "每个事件的 evidence_segment_ids 只能使用输入中提供的 segment_id，且只引用支持该事件的片段。"
        "保留可能、暂定、如果等不确定性，不得把它们改成确定事实。"
        "日期、数字和 deadline 只能沿用 evidence 原文明确表达的值；deadline 优先沿用原文短语，不推算绝对日期或本周/下周等相对限定，不把讲课日期当作作业截止时间。"
        "deadline 仅表示学生必须在某时间之前完成、提交或处理某项任务的截止期限。"
        "上课日期、课程讲授日期、作业讲评日期、考勤发生日期、普通活动发生日期可以写在 summary 和 evidence 中，但 deadline 应为空（null）。"
        "例如‘下周一讲第一章作业并继续第二章’→deadline=null；‘下周一进行考勤’→deadline=null；"
        "‘第一章作业必须在下周一之前提交’→deadline=下周一。"
        "scope 只能是 class、individual、unclear；category 只能是 action、notice 或 null。"
        "scope 表示老师向谁发布要求，而不是谁实际执行动作：面向全班或公开条件群体的统一要求（如大家改昵称、所有同学填写信息、没签到同学补签）都用 class；"
        "只有明确点名某个学生、单独对话或个人特殊情况才用 individual。"
        "identifier 只在原文明确把数值称为群号、编号、邀请码、代码或 ID 时填写；日期、时间、课次号和附近普通数字不得填入 identifier。"
        "title 和 summary 必须非空；action、channel、identifier、deadline、constraint、consequence、uncertainty 没有依据时使用 null 或省略。"
        "只返回以下 JSON，不能多字段：\n"
        '{"local_events":[{"title":"事项标题","summary":"事项摘要","action":null,"channel":null,"identifier":null,"deadline":null,"constraint":null,"consequence":null,"uncertainty":null,"category":"action","scope":"class","evidence_segment_ids":["S0001"]}]}'
    )
    return _analysis_json_completion(prompt, json.dumps({"transcript": transcript, "segments": segments}, ensure_ascii=False), prompt, defer_parse_repair=True)


def repair_local_notification_events(raw_result, error):
    """Ask once to repair malformed local notification JSON."""
    prompt = (
        "你是 JSON 格式修复助手。只返回严格的局部通知 JSON：根对象只能有 local_events 数组；"
        "每个 local_event 只能使用 title、summary、action、channel、identifier、deadline、constraint、consequence、uncertainty、category、scope、evidence_segment_ids；"
        "title、summary、category、scope、evidence_segment_ids 必填，scope 只能是 class、individual、unclear，category 只能是 action、notice 或 null，evidence_segment_ids 是非空字符串数组。"
    )
    return _repair_json(raw_result if isinstance(raw_result, str) else json.dumps(raw_result, ensure_ascii=False), prompt, error)


def generate_class_overview(notes_markdown):
    """Generate a topic overview from completed Markdown notes, never raw transcript."""
    notes = str(notes_markdown or "")
    if not notes.strip():
        raise LLMServiceError("课堂笔记不能为空", 400)
    prompt = (
        "你是大学课堂整理助手。输入是已经生成完成的完整 notes.md。"
        "课堂概览用于让学生在20～30秒内了解整节课的主要内容，不是重要知识点清单，也不是压缩版复习资料。"
        "先完整阅读笔记并参考Markdown章节结构，在内部识别3～5个最能代表整节课的核心主题；不要机械照搬标题。"
        "每个入选主题只能生成一个topic，用简短title和一句overview概括主题核心内容或学习目的。"
        "不要把同一主题拆成定义、公式、性质、方法、例题等多个topic；相近的小知识归入同一主题。"
        "优先保留课程前后半段的主线，主动舍弃次要定义、补充知识、证明细节、计算过程和例题。"
        "内容特别丰富时最多8个topic，但不要为了凑数量制造内容；不要把无关主题塞进一个超长overview。"
        "课程安排、作业、考试、截止时间和其他行政提醒不属于课堂概览。"
        "仅使用notes.md中明确出现的事实和术语，不得新增事实、公式、数字、条件或方向，也不要凭常识修正笔记内容。"
        "只能返回JSON：根对象只能有topics数组，每个topic只能有title和overview两个字段。"
        "title和overview都必须是非空纯文本；topic标题不得重复；不得输出summary、groups、category、points、text、source、evidence或其它字段。"
    )
    draft = _analysis_json_completion(prompt, notes, prompt, defer_parse_repair=True)
    try:
        normalized = canonicalize_topic_overview(draft)
    except AnalysisSchemaError:
        return draft
    return normalized


def repair_class_overview(raw_result, error):
    prompt = "只修复格式：仅返回 {\"topics\":[{\"title\":\"主题名称\",\"overview\":\"主题概述\"}]}；不得新增笔记中没有的事实。"
    return _repair_json(raw_result if isinstance(raw_result, str) else json.dumps(raw_result, ensure_ascii=False), prompt, error)


def merge_lecture_notification_events(local_events, evidence):
    """Use one global LLM pass to organize local events into canonical events."""
    prompt = (
        "你是大学课堂整理助手。请将局部通知事件整理为整节课唯一的 canonical_events。"
        "以学生场景组织少量、完整、可行动的主题提醒，通常约3到6条，但不为凑数量删掉有效要求或强行合并无关事项。"
        "Local Event 是待整理提示，可能误判归属；以原始 evidence 和完整上下文为事实依据。边界按同一现实事项及学生行动场景判断，不按句子或动作拆分。"
        "同一课程群的加入方式、二维码获取、昵称及通知用途组成一条提醒；同一教学平台的通用提交、实名和成绩说明组成另一条。"
        "具体作业及 deadline 保持独立；上课、讲作业、停课和无课节点整理成一条课程安排，保留各节点限定；讲作业的日期放课程安排，不要再塞入作业要求。考勤、考试和其他独立目标不强行合并。"
        "加课码发到群里只是投递方式，不等于加入微信群；后文平台实名、作业统计的补充应回到对应平台主题，不能另建群昵称事件。归属含混时沿用原文，不做确定推断。"
        "重复并丢弃的是重复表达，不是有效事实或证据：同主题补充、再次提醒和明确更正合并，同时保留相关 evidence_segment_ids；冲突的独立要求保留。"
        "summary 简洁自然地写学生需要做什么，包含原文明说的必要行动、时间和条件；不串接事件摘要，不重复原事件标题，不写复核说明，面向学生无须展示来源。"
        "仅对 summary 做文案压缩，不因压缩改变事件边界、scope、category、证据或已有业务字段。"
        "summary 是学生待办，不是课堂摘要或 evidence 复述：优先级为行动 > 时间/deadline > 平台/地点 > 必须遵守的限制 > 背景。"
        "默认1到2句话，尽量20到60个汉字，非必要不超过约80字；不能截断文字，重要限制较多时允许更长。"
        "删除老师安排原因的解释过程、重复描述、推理过程、与行动无关的背景和次要细节；删除“老师说”“大家需要”等套话。"
        "用直接动词开头，已有明确平台才写平台，不从其他事件补写作业平台、日期或要求；重复行动只保留一次。"
        "只删除没有行动价值的日期说明（例如建群时解释今天日期）和可选的邀请未到课同学，不删除实际课程日期、入群码或必需邀请要求。"
        "课程群 summary 保留明确的加入方式/群号、昵称要求和通知用途；教学平台保留真实姓名/学号、提交位置及成绩影响，省去重复加入说明。"
        "作业 summary 尽量一句写清任务和原文deadline；课程安排保留各日期、是否上课及是否最后一节课，合并重复说法但不删独立日期。"
        "签到、成绩、考试等关键后果及限制必须保留，尤其补签有效条件、离开后再找老师不算等限制；考试时间、范围和形式不能因变短而省略。"
        "保留可能、暂定、预计、大概、如果等限定及其对应事项，不能把不确定安排写成确定事实，也不能改变截止时间含义。"
        "信息完整优先于字数：输出前逐一核对相关 local_events 和 evidence 中每个独立时间点及其行动、是否上课、是否最后一次课、可能/暂定/预计等限定；"
        "同一安排有多个实际日期（上课、讲作业、可能停课等）时都要写入同一 summary，并引用各日期对应的 evidence_segment_ids，不能只保留其中一个日期。"
        "作业任务、原文截止时间和已明确的提交平台必须保留；未有本事件证据支持的平台不能借另一通知补写。"
        "签到的有效条件和离开后再找老师不算等限制、成绩后果、考试时间、范围和形式均不可为了压缩丢失；可删除可选邀请等无关背景。"
        "不增设模型调用或额外输出字段，在当前一次生成中完成事实覆盖核对；如果1到2句或60字不足以容纳所有独立重要事实，就用紧凑并列短句完整表达。"
        "保留可能、暂定、如果等不确定性。日期、数字、deadline 及本周/下周等限定必须直接有该事件引用的 evidence 支持，不推算、不跨事件借用未引用的日期。deadline 沿用原文短语。"
        "deadline 仅表示学生必须在某时间之前完成、提交或处理某项任务的截止期限。"
        "上课日期、课程讲授日期、作业讲评日期、考勤发生日期、普通活动发生日期可以写在 summary 和 evidence 中，但 deadline 应为空（null）。"
        "例如‘下周一讲第一章作业并继续第二章’→deadline=null；‘下周一进行考勤’→deadline=null；"
        "‘第一章作业必须在下周一之前提交’→deadline=下周一。"
        "只有原文明确将某个值表达为群号、编号、邀请码、代码或 ID 时才填写 identifier；数字用途不明确时在所有字段中省略，不得将日期、课次编号或普通数字改写成群号或建群数字。"
        "scope 表示发布对象：面向全班或公开条件群体的统一要求用 class；明确针对某个学生的个别事项用 individual。每个 evidence_segment_ids 只能引用输入中支持本条提醒的证据，不能生成新 ID。"
        "只返回 {\"canonical_events\":[...]}；每个事件只能使用 title、summary、action、channel、identifier、deadline、constraint、consequence、uncertainty、category、scope、evidence_segment_ids。"
        "title、summary、category、scope、evidence_segment_ids 必填，scope 为 class、individual、unclear，category 为 action、notice 或 null。"
    )
    return _analysis_json_completion(prompt, json.dumps({"local_events": local_events, "evidence": evidence}, ensure_ascii=False), prompt)


def repair_merged_notification_events(raw_result, error, _local_events, _evidence):
    prompt = (
        "你是 JSON 格式修复助手。只返回 {\"canonical_events\":[...]}。每个事件只能有 title、summary、action、channel、identifier、deadline、constraint、consequence、uncertainty、category、scope、evidence_segment_ids；"
        "title、summary、category、scope、evidence_segment_ids 必填，scope 只能是 class、individual、unclear，category 只能是 action、notice 或 null，evidence_segment_ids 是非空字符串数组。"
    )
    return _repair_json(json.dumps(raw_result, ensure_ascii=False), prompt, error)


def cluster_lecture_notification_events(events):
    """One global LLM pass groups published canonical events by real student task."""
    prompt = (
        "你正在整理一堂课中已抽取并校验的全部重要通知 Canonical Events。"
        "唯一任务是 Same-task Coreference：判断哪些事件描述学生现实中需要处理的同一个任务或事项，把它们归入一个 cluster。"
        "不要生成通知正文，不要总结、改写或删掉任何事件。分组依据不是文本相似度、标题相似度或字段类别。"
        "综合考虑行动对象、学生实际要做的动作、作业范围、平台/地点、提交方式、deadline、格式、成绩/考勤影响、"
        "summary、结构化字段、原始 evidence 中的代词指代、source_time 以及前后上下文连续性。"
        "同一任务的范围、提交方式、截止时间、格式、成绩后果和补充提醒是属性，不是新任务。"
        "例如‘完成第一章练习和测验卷／拍照上传／这个节日前要交／这个也算平时成绩’，"
        "若 evidence 上下文明确‘这个’指同一作业，则必须归入同一个第一章作业 cluster。"
        "‘第一章作业节日前提交’与‘截止时间之前上交该作业’不能拆成‘作业’和‘截止提醒’。"
        "但相关不等于同一事件：加入课程群、完成第一章作业、下周课程安排是不同事项；"
        "两件事即使都用课堂派或都与下周有关，也不能仅凭共同平台/时间合并。"
        "如果学生需要分别处理不同现实事项通常分开；无法证明两个事件同指一事时优先保持独立，不要猜测。"
        "一次处理本堂课全部 events，禁止逐对 pairwise 判断。"
        "输入各事件有临时 event_id（e1 等），每个 ID 必须且只能出现一次，不得遗漏、重复或编造 ID；"
        "group_id 不重复。suggested_title 只作后续 Final Synthesis 的主题提示，不是事实来源。"
        "严格只返回 JSON：{\"groups\":[{\"group_id\":\"g1\",\"member_ids\":[\"e1\"],\"suggested_title\":\"课程群\"},"
        "{\"group_id\":\"g2\",\"member_ids\":[\"e2\",\"e3\",\"e4\",\"e5\",\"e6\"],\"suggested_title\":\"第一章作业\"},"
        "{\"group_id\":\"g3\",\"member_ids\":[\"e7\"],\"suggested_title\":\"下周课程安排\"}]}。"
    )
    return _llm_json_completion(prompt, json.dumps({"events": events}, ensure_ascii=False))


def synthesize_lecture_notifications(group):
    """Rewrite one already-grouped notification topic without a repair chain."""
    prompt = (
        "你是大学课堂通知的 Final Synthesis 助手。此调用只处理一个已经分组的 topic；"
        "其中全部 canonical_events 包含 title、summary、结构化字段、原始 evidence 和 source_time。"
        "先整体阅读本主题所有相关事件及证据，再重新组织恰好一条最终通知；不能只选其中一条，也不能逐条串接旧摘要。"
        "canonical_events 的 summary 只是待整理素材，即使只有一条也不能原样照搬；先识别实际必须做的动作、时间、对象、平台和关键后果，再用自己的话简洁重写。"
        "输入中的 summary、结构化字段、evidence、source_time 可能只是同一个课堂事实的不同表达，不代表多个独立事实。"
        "先理解事实并进行语义归并，再生成通知；不得按输入顺序逐条总结、逐字段复述或把多个候选文本直接串接。"
        "你的目标不是让每一个输入字段都体现在正文中，而是保留所有独立且会影响学生行动的事实；不要因为多个字段重复出现，就换一种说法再写一次。"
        "主题以学生最终处理的同一个任务或事项命名；任务范围、提交地点/方式、截止时间、成绩影响、格式、适用对象及补充提醒是同一任务的属性，不是多条通知。"
        "例如本主题事件为‘完成练习册第一章全部内容／包括第一章测验卷／拍照上传／节日时间之前提交／该作业计入平时成绩’时，"
        "错误主题是‘第一章作业、作业提交截止提醒、平时成绩提醒’，正确主题只叫‘第一章作业’并包含全部独立行动事实。"
        "描述同一件事的重复说法只保留一次，例如扫码进群/扫码加入课程群；第一章所有内容/第一章内容及测验卷只保留不重复但重要的要求。"
        "上位描述与更具体描述同时存在时，只保留更具体的一项；具体事实覆盖泛化事实。"
        "已有具体 deadline 时不要另写泛化的“截止时间之前”；同一任务的完成、提交、计入成绩等互补事实合成一条。"
        "例如“节日时间之前提交”已经覆盖“截止时间之前提交”，最终只说具体时间；"
        "“完成练习册第一章全部内容，包括测验卷”已经覆盖“完成第一章所有内容及测验卷”，作业范围只说一次。"
        "保留所有影响学生行动的动作、对象、平台/地点、提交方式、deadline、格式、姓名和学号、加课码/签到码、加入码、成绩或考勤后果、适用对象。"
        "可能、暂定、预计等不确定性必须跟随对应事项，不能改成确定事实；不同日期和限制不能为了简短而丢失。"
        "删掉口语、重复和无行动价值的背景解释，不从输入外推断事实；具体信息优先于泛化信息。"
        "主动删除教师口语、重复解释、相同事实的不同改写、没有新增行动信息的句子、结构化字段造成的机械复述以及被具体事实包含的泛化要求。"
        "每个句子和分句都必须带来新的行动信息；已有‘完成练习册第一章全部内容（含测验卷）’时，"
        "后文不得再出现‘练习册第一章所有内容’、‘完成第一章所有内容及测验卷’、‘第一章内容包括测验卷’等换句话重复范围的表达。"
        "完整句后不要追加同义短语；已有具体 deadline 就不要再写‘截止时间之前’，同一提交方式也不要换一种说法再次出现。"
        "示例1（课程群）：输入‘尚未进群的同学扫码加入课程群／扫二维码加入课程群／课堂展示了二维码’；"
        "错误输出‘尚未进群的同学请扫码加入课程群。扫码二维码加入课程群。’；"
        "正确输出‘尚未进群的同学请扫描课堂提供的二维码加入课程群。’"
        "示例2（第一章作业）：输入‘完成练习册第一章全部内容，包括测验卷／完成第一章所有内容及测验卷／拍照上传／截止时间之前提交／节日时间之前完成／该作业计入平时成绩’；"
        "错误输出‘请完成练习册第一章全部内容（含测验卷），拍照上传，并于节日时间前提交。练习册第一章所有内容包括测验卷；作业需在截止时间之前提交；截止时间为节日时间之前。’；"
        "正确输出‘请完成练习册第一章全部内容（含测验卷），拍照上传，并在节日时间前提交；该作业计入平时成绩。’"
        "输出前逐个主题自检：同一加入/实名/提交动作只写一次，姓名和学号要求只写一次，成绩影响只写一次；"
        "只在必需时保留邀请他人，可选的'认识没来的同学可以邀请'不是学生必须执行的通知，不要占据正文。"
        "删除'老师会说/大家需要/加一下'等口语及'方便统计平时成绩'等与已说明的成绩后果重复的原因。"
        "输出前在内部检查，不输出检查过程：①两句话是否表达同一个事实；②具体 deadline 后是否还出现‘截止时间之前’；"
        "③同一作业范围是否换了两种说法；④是否仅因多个输入字段重复而重复写入；⑤删除一句是否不会丢失新的行动信息，若是则删除。"
        "还要检查：本主题内是否把同一任务的属性当成独立通知；每个句子是否增加新行动信息；删掉重复分句是否损失独立事实。"
        "本主题输出简短标题和通常1到2句自然中文；只有确实存在较多独立事实才允许3句。不要写成字段列表，也不追求越短越好，目标是完整、自然、不重复；不新增、遗漏或拆分主题。"
        "最终只返回通知结果，不输出分析、事实列表或检查过程。"
        "严格只返回一个 JSON 对象，键为 title 和 summary，不要 notifications 数组，不要 summary_note、evidence、topic、action、source_time 等其它字段。"
    )
    return _llm_json_completion(prompt, json.dumps(group, ensure_ascii=False))


def generate_lecture_notes(transcript, timeline):
    """Generate the baseline Markdown lesson notes from persisted artifacts."""
    transcript = str(transcript or "").strip()
    if not transcript:
        raise LLMServiceError("课堂转写不能为空", 400)
    prompt = (
        "你是大学课堂整理助手。根据课堂转写和时间线生成中文 Markdown 课堂笔记。"
        "只保留课程知识：概念、定义、公式、推导、例题解法、知识点解释、易错点和知识总结，覆盖课堂主要教学内容。"
        "课堂笔记与重要通知职责分离：作业布置、提交要求与截止时间、课程日期与调课/停课安排、考勤签到、考试时间与安排、"
        "课程群及入群/昵称要求、课堂派等平台操作、成绩管理及其他行政或行动信息全部交给“重要通知”模块，不写入课堂笔记。"
        "不得生成“课堂通知与作业提醒”、作业布置、课程安排、行政提醒或待办等章节，也不要在结尾附加这些信息。"
        "这不是按关键词删除知识：作业题或考试例题中的概念、公式、推导、解题步骤仍应保留；"
        "不能因出现“作业”“考试”“时间”“群”等词而丢弃正常课程概念或知识讲解，只排除行政安排与学生行动要求。"
        "不得编造。"
        "正文以自然段落为主体，按教材式讲义组织内容。概念定义及其解释、理论阐述、因果关系、递进论证、连续推导、教师展开讲解以及紧密相关的例子或类比，"
        "应将逻辑相连的句子整合为连贯的一个或多个自然段，不要把每句解释机械拆成单独列表项。"
        "列表只用于多个相互独立的知识要点、明确的分类/特征/组成部分、操作流程或解题步骤、并列条件，以及便于快速查阅的总结；"
        "不要为了减少列表而合并无关内容，也不要为了凑列表而拆散同一论述。段落保持适中长度，复杂内容可用多个短段落表达。"
        "在调整表达形式时必须完整保留重要概念、定义、公式及推导、论证过程、课堂例子、教师强调的重点和必要限定条件；继续保留合理的标题层级、加粗、必要的列表、表格和公式。"
        "省略按时间提示查阅幻灯片或课件的语句，保留该处讲解的知识内容。课程知识以转写和时间线为依据。"
        "数学公式格式：行内公式使用 $...$；独立公式使用 $$...$$。不得使用 \\(...\\) 或 \\[...\\]。只输出 Markdown，不要解释。"
    )
    return _llm_text_completion(prompt, f"## 时间线\n{timeline}\n\n## 转写\n{transcript[:30000]}", read_timeout=75)


def rewrite_note_content(content, instructions=""):
    note_content = str(content or "").strip()
    if not note_content:
        raise LLMServiceError("笔记正文不能为空", 400)

    prompt = (
        "请将以下语音识别文本改写为更通顺、正式、适合阅读的笔记内容。"
        "要求保留原意，不要添加原文没有的信息；删除明显重复、口语化、无意义的表达；"
        "调整语序，使内容更清晰；可以适当分段。"
        "不要生成总结、标签、分类或新增标题；保留原有 Markdown 标题及层级。"
        "只输出改写后的正文，不要返回解释或修改建议。"
    )
    if instructions:
        prompt += "改写要求（仅改变表达方式，不改变事实）：" + str(instructions)[:500]
    return _llm_text_completion(prompt, note_content)


def classify_note_folder(title, content, existing_folder_names=None):
    note_title = str(title or "").strip() or "未命名笔记"
    note_content = str(content or "").strip()
    existing_names = [
        str(name or "").strip()
        for name in (existing_folder_names or [])
        if str(name or "").strip()
    ]
    existing_text = "、".join(existing_names) if existing_names else "无"
    recommended = "课程笔记、会议记录、学习资料、项目讨论、实验报告、生活备忘、待办事项、其他"
    prompt = (
        "你是一个笔记文件夹分类助手。请根据笔记标题和正文内容，只判断最合适的文件夹名称。"
        "优先从已有文件夹中选择；只有已有文件夹都不合适时，才从推荐名称中选择或创建一个简短明确的新名称。"
        "不要返回标签，不要返回解释，不要修改正文。"
        "只返回 JSON，格式如下：\n"
        "{\n"
        '  "folder_name": "课程笔记"\n'
        "}\n"
        f"已有文件夹：{existing_text}\n"
        f"推荐名称：{recommended}\n"
        "如果无法准确判断，请返回“其他”。"
    )
    user_content = f"标题：{note_title}\n正文：{note_content[:3000]}"
    result = _llm_json_completion(prompt, user_content)
    folder_name = str((result or {}).get("folder_name") or "").strip()
    if not folder_name:
        raise LLMServiceError("模型未返回有效文件夹名称", 502)
    return {"folder_name": folder_name[:30]}
