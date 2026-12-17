"""Presentation of Agent failures; raw tool results stay available for diagnostics."""

import httpx
from requests.exceptions import ConnectionError as RequestConnectionError, Timeout


_MESSAGES = {
    'LECTURE_TASK_RECEIPT_UNCERTAIN': '任务已提交但回执未能保存，请先在任务中心核对，勿重复发起。',
    'LECTURE_OPERATION_CHANGE_REQUIRED': '重新生成未能执行；如果需要重新获取回放和转写，请明确提出重新处理请求。',
    'LECTURE_NOT_PROCESSED': '该课次尚未处理，需要先进行课程转写。请发起首次处理确认提案。',
    'LECTURE_INPUTS_UNAVAILABLE': '没有完整的已发布可复用输入，请检查原任务或明确是否从头重新处理。',
    'LECTURE_TASK_ACTIVE': '该课次已有处理任务，请在任务中心查看进度。',
    'LECTURE_UNAVAILABLE': '当前课次无法访问或已下架，暂时不能开始处理。',
    'LECTURE_ACCESS_DENIED': '你目前没有权限访问该课程。',
    'LECTURE_REPLAY_UNAVAILABLE': '该课次回放尚不可用，暂时不能开始转写。',
    'LECTURE_ALREADY_PROCESSED': '该课次已有笔记或发布结果，请查询笔记；更新内容可申请重新生成。',
    'LECTURE_RETRY_REQUIRED': '该课次已有失败或中断任务，请先查询原任务，判断是否可以安全重试。',
    'LECTURE_NOTE_DELETED': '笔记已删除，请先明确是否恢复笔记。',
    'LECTURE_STATE_CHANGED': '课次或笔记状态已变化，请重新查询后发起提案。',
    'LECTURE_WORKER_UNAVAILABLE': '后台处理服务尚未就绪，未能创建任务。',
    'LECTURE_TASK_CREATE_FAILED': '未能创建或提交处理任务，请检查任务中心后重新发起。',
    'ACTION_EXPIRED': '该提案已过期，请重新发起处理请求。',
    'ACTION_NOT_PENDING': '该提案已取消或已执行，不能继续确认。',
    'LECTURE_SELECTION_INVALID': '无法可靠确定课次选择，请使用已列出的有效序号（如第一节和第二节、第1至3节）；范围须从小到大，不支持的选择请重新明确。',
    'AGENT_CALL_LIMIT': '本轮工具调用次数已达上限，请缩小范围或分批继续；尚未查询的内容无法确认。',
    'AGENT_ROUND_LIMIT': '本轮查询轮数已达上限，操作尚未全部完成，请分批继续查询。',
    'AGENT_TOOL_FAILED': '业务查询暂时失败，请稍后重试。',
    'AGENT_REQUEST_FAILED': '本次请求处理失败，请稍后重试。',
    'LECTURE_STATUS_UNAVAILABLE': '部分课次处理记录暂时无法验证，笔记状态未知，请稍后重试。',
    'LECTURE_COLLECTION_UNAVAILABLE': '此前课次集合不完整或已失效，请重新列出课次再查询。',
    'LECTURE_COLLECTION_INVALID': '课次集合或账号、课程不匹配，请核对查询范围后重试。',
    'LLM_TIMEOUT': '模型回复超时，请稍后重试。',
    'LOOK_TIMEOUT': '同济 Look 响应超时，这次没有读取到内容，请稍后重试。',
    "LOOK_SEARCH_TERM_REQUIRED": "请先选择学期，再搜索全校课程。",
    "LOOK_SEARCH_TERM_INVALID": "所选学期不可用，请从当前账号可用的学期中重新选择。",
    "LOOK_SEARCH_TERM_AMBIGUOUS": "无法确定具体学期，请说明学年和季节，或先查询可用学期。",
    "COURSE_SELECTION_RANGE": "指定序号超出当前候选范围，请重新选择教学班。",
    "SCHOOL_COURSE_TITLE_REQUIRED": "全校课程搜索需要课程名称或关键词；请告诉我要找哪门课。",
    'LOOK_REQUEST_FAILED': '请求同济 Look 失败，请检查网络后重试。',
    'LOOK_AUTH_REQUIRED': '同济账号登录已失效，请在账号管理中重新登录。',
    'LOOK_REPLAY_UNAVAILABLE': '该课次回放尚不可用，暂时无法读取课堂内容。',
    'LOOK_INVALID_DATA': '同济 Look 返回的数据无法识别，请稍后重试。',
    'LLM_CONNECTION_FAILED': '无法连接模型服务，请检查网络后重试。',
    'LLM_AUTH_FAILED': '模型服务认证失败，请检查模型设置。',
    'LLM_RATE_LIMITED': '模型服务额度不足或请求受限，请稍后重试。',
    "AGENT_TIMEOUT": "本轮处理等待已达上限，请先核对已有回复、笔记预览或任务状态，再继续操作。",
    "LLM_CONFIG_UNAVAILABLE": "无法读取模型配置，请检查模型设置后重试。",
    "NOTE_EXPLANATION_TOO_LONG": "本次讲解原文过长，请选择不超过 5000 字符的范围。",
    "NOTE_EXPLANATION_FAILED": "本次讲解未能完成，请稍后重试。",
    "REPLY_REFERENCE_REQUIRED": "找不到唯一且仍可访问的回答，请指定当前会话中的讲解版本。",
    "NOTE_EDIT_INVALID": "内容与目标章节结构不匹配，请检查预览范围和标题层级。",
    "LLM_RESPONSE_INCOMPLETE": "模型未完整生成回答，请缩小提问范围后重试。",
    "LLM_RESPONSE_TOO_LARGE": "模型回答过长，请缩小提问范围后重试。",
    "LLM_RESPONSE_INVALID": "模型返回的回答格式无效，请重试。",
    "NOTE_CONFLICT": "笔记已发生变化，请重新生成改写预览后应用。",
    "NOTE_SAVE_RETRYABLE": "保存失败，原笔记未修改，请重试。",
    "INTENT_UNCLEAR": "抱歉，我没太理解你的意思，可以换种说法吗？",
    "NOTE_AMBIGUOUS": "找到多个可能的笔记，我还不能确定你指的是哪篇。请从候选中选择一篇，或告诉我更准确的标题。",
    "NOTE_TARGET_REQUIRED": "你想操作哪篇笔记？可以告诉我标题，或先打开目标笔记。如果已列出候选，也可以直接选择。",
    "LECTURE_TARGET_REQUIRED": "请先选择具体课次：可以告诉我上面列表中的序号或课次标题，再查询笔记或处理状态。",
    "LECTURE_TRANSCRIPT_TARGET_REQUIRED": "请打开对应的 Look 课堂笔记，或指定要查的课程和一节具体课次。",
    "LECTURE_TRANSCRIPT_QUERY_REQUIRED": "请提供想在原始转写中查找的关键词或短语。",
    "LECTURE_TRANSCRIPT_UNAVAILABLE": "该课次没有可读取的带时间戳原始转写，暂时无法核实老师说过什么。",
    "NOTE_NOT_FOUND": "未找到可访问的笔记，笔记可能不存在或无权访问。可以换个标题或关键词试试。",
    "NOTE_NO_MATCH": "未找到符合指定课程和日期的笔记，可以换个关键词试试。",
    "NOTE_SELECTION_RANGE": "指定序号超出候选范围，请从已列出的笔记中重新选择。",
    "NOTE_OPEN_INTENT_REQUIRED": "如果想打开笔记，请明确告诉我；这次还没有打开。",
    "NOTE_READ_INTENT_REQUIRED": "这次没有读取正文。如果需要阅读或总结，请明确告诉我。",
    "SAVE_INTENT_REQUIRED": "处理结果已保留。如果需要保存，请明确提出保存要求。",
    "REPLACE_INTENT_REQUIRED": "如果需要覆盖原文，请明确告诉我；也可以选择追加保存。",
    "NOTE_SELECTION_REQUIRED": "请先在笔记正文中选中要处理的内容，再试一次。",
    "NOTE_EMPTY": "这篇笔记还没有可处理的正文。可以先添加内容。",
    "NOTE_SCOPE_REQUIRED": "无法确定改写范围，请确认段落编号或唯一章节标题；也可以重新选择正文。",
    "NOTE_EDIT_POSITION_REQUIRED": "请明确写入位置：唯一章节或段落的前后、章节开头或末尾，或整篇笔记末尾；不会自动改为整篇追加。",
    "NOTE_CODE_BLOCK_REQUIRED": "请明确选择所引用回答中的第几个代码块，不会自动选择。",
    "NOTE_CODE_BLOCK_MISSING": "所引用回答没有完整代码块，请提供代码或指定另一条回答。",
    "NOTE_RANGE_NOT_FOUND": "指定的段落或章节不存在，请核对当前笔记中的范围后重新生成。",
    "NOTE_SECTION_AMBIGUOUS": "存在同名章节，请用章节编号明确目标后重新生成。",
    "NOTE_SELECTION_UNSUPPORTED": "该选区涉及复杂 Markdown，请在编辑页面选择普通正文；格式标记需选完整段落。",
    "NOTE_REWRITE_INVALID": "改写结果未保留目标的 Markdown 结构，请重新生成。",
    "CLASSIFICATION_MANUAL_ONLY": "自动分类仅适用于普通笔记，课程笔记不参与分类。",
    "NOTE_ALREADY_CLASSIFIED": "这篇笔记已经分类，无需再次分类。",
    "CLASSIFICATION_EMPTY": "目前没有需要分类的普通笔记。",
    "FOLDER_AMBIGUOUS": "存在同名文件夹，请先调整文件夹名称，再重新分类。",
    "NOTE_QUERY_REQUIRED": "你想在这篇笔记中查找什么内容？",
    "AUDIO_PAGE_REQUIRED": "请先进入本地音频上传页面并上传音频。",
    "AUDIO_REQUIRED": "请先在本地音频上传页面上传音频。",
    "AUDIO_NOT_READY": "音频正在上传或转写，请稍后再保存。",
    "AUDIO_TASK_REQUIRED": "你想查看或重试哪个音频任务？可以先在任务中心选择。",
    "EDIT_SAVE_REQUIRED": "如果要保存当前编辑内容，请在对应的笔记页面操作。",
    "COURSE_NOT_FOUND": "未找到这门课程，可以换个课程名称试试。",
    "LECTURE_NOT_FOUND": "未找到这次课，可以先查询课程的课次列表再选择。",
    "CONTEXT_LIMIT": "当前对话内容过长，请新建对话后继续。",
    "CONVERSATION_BUSY": "上一条消息还在处理中，请稍等片刻。",
    "NOTE_CONTEXT_INVALID": "当前笔记信息已失效，请重新打开笔记后再试。",
    "PAGE_CONTEXT_INVALID": "当前音频信息已失效，请在本地音频上传页面重新上传。",
    "RESULT_TOO_LARGE": "查询结果太多了，可以缩小范围后再试。",
    "TRANSCRIPT_RANGE_REQUIRED": "此前保存的转写读取位置已失效，请重新指定要读取的回放时间范围。",
    "no_bound_account": "请先在账号管理中绑定同济账号，再查询课程。",
    "no_active_account": "请先在账号管理中选择要使用的同济账号。",
    "reauth_required": "同济账号登录已失效，请在账号管理中重新登录。",
    "account_not_found": "未找到可访问的同济账号，请在账号管理中检查后重试。",
    "permission_denied": "你目前没有权限执行这个操作。",
}
_OPERATIONS = {
    "reply": "回复",
    "search_notes": "笔记查询", "open_note": "打开笔记", "get_note_detail": "阅读笔记",
    "process_note": "笔记处理", "prepare_note_edit": "笔记编辑预览", "save_note_result": "保存笔记", "classify_notes": "笔记分类",
    "audio_note": "音频处理", "search_courses": "课程查询", "list_lectures": "课次查询",
    "list_course_terms": "学期查询", "search_school_courses": "全校课程查询",
    "list_followed_courses": "关注课程查询",
    "get_lecture_status": "课堂处理进度查询", "list_lecture_note_statuses": "课次笔记状态查询", "get_lecture_overview": "课堂概览查询",
    "get_lecture_notifications": "课堂通知查询", "search_lecture_transcript": "课堂原始转写检索",
    "read_lecture_transcript_window": "课堂原始转写阅读", "list_tasks": "任务查询",
    "get_task_detail": "任务详情查询", "list_folders": "文件夹查询",
    "move_note_to_folder": "移动笔记", "retry_failed_task": "重试任务",
    "process_lecture": "首次处理课次", "reprocess_lecture": "从头重新处理课次",
    "regenerate_lecture_note": "重新生成笔记", "delete_look_note": "删除笔记",
}


def action_presentation(item):
    """Project durable business records into copy safe for both live and restored chat."""
    kind, snapshot, params = item["type"], item["snapshot"], item["params"]
    title, description, success = "确认操作", "请确认是否继续。", "操作已完成。"
    if kind == "save_note_result":
        name = item["title"].removeprefix("保存处理结果：")
        note = f"《{name}》" if name else "原笔记"
        content = {"rewrite": "改写内容", "edit": "所选内容", "explain": "讲解内容"}.get(snapshot['operation'], '概括内容')
        if params["mode"] == "replace":
            title = "应用改写" if snapshot["operation"] == "rewrite" else "应用概括"
            scope = "选区，保留其余正文" if snapshot.get("selection") else "正文"
            if (snapshot.get('selection') or {}).get('kind') in {'paragraph', 'section'}:
                scope = snapshot['selection']['label'] + '，保留其余正文'
            description = f"将{content}应用到{note}的{scope}。"
            success = f"已成功将{content}应用到{note}。"
        elif params['mode'] == 'insert':
            title, description = '插入内容', f"将{content}插入到{note}的{snapshot['selection']['label']}之后。"
            success = f"已将{content}插入{note}。"
        elif params["mode"] == "version":
            title, description = "保存改写版本", f"为{note}保存改写版本，保留当前正文。"
            success = f"已保存{note}的改写版本。"
        else:
            title, description = "保存改写" if snapshot["operation"] == "rewrite" else "保存概括", f"将{content}追加到{note}末尾。"
            success = f"已将{content}保存到{note}。"
    elif kind == "move_note_to_folder":
        note, folder = snapshot["note_title"], snapshot["to_name"]
        if note == item["target"]:
            note = "未命名笔记"
        title, description = "移动笔记", f"将《{note}》从「{snapshot['from_name']}」移动到「{folder}」。"
        success = f"已将《{note}》移动到「{folder}」。"
    elif kind == "retry_failed_task":
        title = "重试任务"
        labels = snapshot.get("display") or {}
        course = labels.get("course_name") or "未命名课程"
        lecture = labels.get("lecture_name") or "未命名课次"
        operation = {"process": "处理", "reprocess": "重新处理", "regenerate": "重新生成笔记"}.get(
            labels.get("operation"), "原操作")
        description = f"将重试「{course} / {lecture}」的{operation}任务，可能消耗下载、ASR 转写和内容生成资源。"
        success = "重试已提交，请在任务中心查看处理结果。"
    elif kind in {'process_lecture', 'reprocess_lecture'}:
        display = snapshot['display']
        title = '开始处理课程回放' if kind == 'process_lecture' else '从头重新处理课程回放'
        description = (f"即将{title}「{display['course_name']} / {display['lecture_name']}」。"
                       '需要获取回放、提取音频、执行语音转写并生成笔记，可能耗时较长并产生 API 调用开销。')
        success = '已创建课次处理任务，已提交后台队列。你可以在任务中心查看进度；笔记尚待处理完成。'
    elif kind == "regenerate_lecture_note":
        title = "重新生成课堂笔记"
        # A generated title may fall back to resource IDs when names are missing.
        # Use only its human labels, never the resource identifiers themselves.
        label = item["title"].removeprefix("重新生成课堂笔记：") if item["title"].startswith("重新生成课堂笔记：") else ""
        resource_labels = {value[:48] for value in params.values()}
        names = [part for part in label.split(" / ") if part and part not in resource_labels]
        subject = " / ".join(names) or "该课次"
        description = f"使用现有课堂资料重新生成{subject}的笔记，可能产生内容生成费用；原笔记暂不改变。"
        success = "重新生成任务已提交，请在任务中心查看处理结果。"
    elif kind == "delete_look_note":
        note = "未命名课堂笔记" if snapshot["title"] == item["target"] else snapshot["title"]
        title = f"删除《{note}》"
        source = snapshot["source"]
        labels = [f"{label}：{snapshot[key]}" for label, key, resource in (
            ("课程", "course_name", "course_id"), ("课次", "lecture_name", "lecture_id"))
            if snapshot.get(key) and snapshot[key] != source.get(resource)]
        description = "；".join(labels) + ("。" if labels else "") + (
            "从笔记列表和详情隐藏，保留课堂资料，已有资料链接仍可能访问。恢复取决于账号权限及资料是否完整。")
        success = f"《{note}》已从笔记列表隐藏，课堂资料仍保留。"
    messages = {
        "pending": "等待确认" if not item.get("error") else "尚未保存，请重试。",
        "executing": "正在处理，请稍候。", "succeeded": success,
        "failed": "这次操作未完成，请检查目标后重新发起。",
        "unknown": "暂时无法确认是否已完成，请先查看笔记或任务状态，避免重复操作。",
        "cancelled": "已取消这次操作。", "expired": "这次操作已过期，请重新发起。",
    }
    return {"title": title, "description": description,
            "message": messages.get(item["status"], "暂时无法确认操作状态，请稍后查看。")}


def error_presentation(exc, *, fallback_code=None):
    """Prefer explicit codes; never classify an error by matching its prose."""
    status = getattr(exc, "status", 500)
    if status in {401, 403}:
        return {"code": getattr(exc, "code", None), "status": status,
                "message": "登录已失效，请重新登录后再试。" if status == 401 else "你目前没有权限执行这个操作。"}
    cause = exc
    seen = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        code = getattr(cause, "code", None)
        if code == 'NOTE_REWRITE_TOO_LONG':
            from services.rewrite_limits import rewrite_limit_message
            return {"code": code, "status": status, "message": rewrite_limit_message()}
        if code in _MESSAGES:
            return {"code": code, "status": status, "message": _MESSAGES[code]}
        if isinstance(cause, (ConnectionError, TimeoutError, httpx.TransportError, RequestConnectionError, Timeout)):
            return {"code": "NETWORK_ERROR", "status": status, "message": "当前网络连接异常，请稍后重试。"}
        cause = cause.__cause__
    if fallback_code in _MESSAGES and status not in {401, 403}:
        return {"code": fallback_code, "status": status, "message": _MESSAGES[fallback_code]}
    if getattr(exc, 'code', None) == 'LLM_PROCESSING_FAILED':
        return {'code': 'LLM_PROCESSING_FAILED', 'status': status, 'message': '模型服务未能完成回复，请稍后重试。'}
    message = {
        404: "未找到可访问的内容，内容可能不存在或无权访问。请检查后再试。",
        429: "操作有些频繁，请稍等片刻再试。",
    }.get(status, "抱歉，这次操作未能完成，请稍后再试。")
    return {"code": getattr(exc, "code", None), "status": status, "message": message}


def failure_reply(errors, successful_tools=(), proposed=(), audio_tasks=()):
    parts = []
    completed = [("音频查询" if name == "audio_note" else _OPERATIONS.get(name, "查询"))
                 for name in sorted(successful_tools) if name != "open_note" and (name != "audio_note" or not audio_tasks)]
    if completed:
        parts.append("已完成：" + "、".join(dict.fromkeys(completed)) + "。")
    if "open_note" in successful_tools:
        # Authorization produces an opening instruction, not proof of browser navigation.
        parts.append("目标笔记已确认。")
    if proposed:
        operations = "、".join(_OPERATIONS.get(name, "操作") for name in sorted(proposed))
        parts.append(f"已准备好{operations}的确认卡片，确认后才会执行。")
    if audio_tasks:
        from services.agent_audio_service import audio_task_feedback
        parts.append(audio_task_feedback(audio_tasks[-1]))
    failures = list(dict.fromkeys(
        (_OPERATIONS.get(item["name"], "这次操作"), item["message"]) for item in errors))
    parts.extend(f"{operation}未完成：{message}" for operation, message in failures)
    return "\n\n".join(parts)
