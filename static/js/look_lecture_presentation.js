(function (root) {
  function formatSequenceLabel(value) {
    const label = String(value || "").trim();
    const match = /^(\d{4})-(\d{1,2})-(\d+)$/.exec(label);
    if (!match) return label;
    return `${match[1]}年${Number(match[2])}月第${Number(match[3])}次课`;
  }

  function formatLectureTitle(lecture) {
    const date = String(lecture?.date || "").trim();
    if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) return String(lecture?.title || "").trim() || "未命名课次";
    const time = String(lecture?.start_time || "").trim();
    return /^([01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?$/.test(time) ? `${date} · ${time.slice(0, 5)}` : date;
  }

  const REPLAY_STATUS_LABELS = {
    AVAILABLE: "可回放",
    UNAVAILABLE: "暂未提供录像",
    PENDING: "回放生成中",
    UNKNOWN: "回放状态待确认",
  };

  function replayStatusLabel(lecture) {
    // Search catalogs cannot always confirm playback state; say so instead of
    // presenting a missing value as "no replay".
    return REPLAY_STATUS_LABELS[lecture?.replay_status] || REPLAY_STATUS_LABELS.UNKNOWN;
  }

  function formatSemester(semester) {
    // Look's search endpoints return a term code such as 20261 (2026-2027
    // academic year, first term) instead of a display name. The code's first
    // four digits are the starting year and the last digit is 1 for autumn or
    // 2 for the following spring. Other labels are already readable.
    const label = String(semester?.label || semester?.id || "").trim();
    const match = /^(20\d{2})([12])$/.exec(label);
    if (!match) return label;
    const year = Number(match[1]) + (match[2] === "2" ? 1 : 0);
    return `${year} 年${match[2] === "1" ? "秋" : "春"}季学期`;
  }

  const STAGE_LABELS = {
    replay: "正在获取回放",
    audio: "正在提取音频",
    asr: "正在转写音频",
    timeline: "正在整理时间线",
    slides: "正在处理课件",
    notes: "正在生成笔记",
    analysis: "正在分析课堂内容",
    note_sync: "正在同步笔记",
  };

  function latestAttempt(result) {
    return result && result.latest_attempt ? result.latest_attempt : result;
  }

  function statusOf(result) {
    if (result?.processing_status) return result.processing_status;
    if (result && (typeof result.is_running === "boolean" || typeof result.retryable === "boolean")) {
      return result.status || "not_started";
    }
    const attempt = latestAttempt(result);
    return attempt && attempt.status ? attempt.status : "not_started";
  }

  function displayStage(result) {
    const attempt = latestAttempt(result);
    if (!attempt || statusOf(result) !== "processing") return "";
    const stage = result.stage || attempt.stage;
    return STAGE_LABELS[stage] || "";
  }

  function activeResult(result) {
    if (!result) return null;
    return result.active_result || (statusOf(result) === "completed" ? result : null);
  }

  function noteLabel(result) {
    return { active: "已生成笔记", deleted: "笔记已删除", missing: "笔记缺失" }[result?.note_status] || "";
  }

  function noteId(result) {
    return result?.note_status === "active" ? result.note_id || "" : "";
  }

  function statusText(result, task) {
    const fact = noteLabel(result) || "未处理";
    const status = task?.status || statusOf(result);
    const operation = task?.operation || result?.latest_attempt?.operation || "process";
    const action = { process: "处理", regenerate: "重新生成笔记", reprocess: "重新处理课程" }[operation];
    const running = ["queued", "running", "processing"].includes(status) || result?.is_running;
    const failed = ["failed", "partial", "interrupted"].includes(status);
    const recent = operation === "regenerate" ? "最近重新生成失败" : operation === "reprocess" ? "最近重新处理失败" : "最近处理失败";
    return [fact, running ? `正在${action || "处理"}` : failed ? recent : ""].filter(Boolean).join(" · ");
  }

  // A deferred Bcut query (HTTP 412) is still the same active task: show the
  // wait countdown and which automatic retry comes next, never a retry button.
  function retrySeconds(waiting, nowSeconds) {
    const nextAt = Number(waiting?.next_at);
    if (!Number.isFinite(nextAt)) return 0;
    const now = nowSeconds === undefined || nowSeconds === null ? Date.now() / 1000 : Number(nowSeconds);
    return Math.max(0, Math.ceil(nextAt - (Number.isFinite(now) ? now : Date.now() / 1000)));
  }

  function retryCountdown(waiting, nowSeconds) {
    return `${retrySeconds(waiting, nowSeconds)} 秒后自动重试`;
  }

  function retryAttempt(waiting) {
    const count = Number(waiting?.retry_count);
    const limit = Number(waiting?.retry_limit);
    if (!Number.isInteger(count) || !Number.isInteger(limit) || count < 1 || limit < count) return "";
    return `第 ${count}/${limit} 次`;
  }

  function waitingRetryText(task, nowSeconds) {
    const waiting = task?.status === "waiting_retry" && task.waiting_retry && typeof task.waiting_retry === "object"
      ? task.waiting_retry : null;
    if (!waiting) return "";
    const detail = task.progress?.detail || "等待转写服务恢复";
    return [detail, retryAttempt(waiting), retryCountdown(waiting, nowSeconds)].filter(Boolean).join(" · ");
  }

  root.LookLecturePresentation = { activeResult, displayStage, formatLectureTitle, formatSemester, formatSequenceLabel, noteId, noteLabel, replayStatusLabel, retryAttempt, retryCountdown, retrySeconds, statusOf, statusText, waitingRetryText };
}(globalThis));
