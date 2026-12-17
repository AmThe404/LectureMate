function presentLectureNotification(event) {
  return { title: event.title, summary: event.summary };
}

const NOTICE_CATEGORY_LABELS = { action: "行动事项", notice: "一般通知" };
const NOTICE_TYPE_LABELS = { assignment: "作业", attendance: "考勤", exam: "考试", schedule: "课程安排", platform: "平台通知", other: "其他" };

function notificationText(value) {
  return typeof value === "string" ? value.trim() : "";
}

function notificationTimeLabel(seconds) {
  const total = Math.floor(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = String(Math.floor(total / 60) % 60).padStart(2, "0");
  const remainder = String(total % 60).padStart(2, "0");
  return (hours ? hours + ":" : "") + minutes + ":" + remainder;
}

function renderLectureNotifications(target, notifications, { onReplay, showCategory = false } = {}) {
  target.replaceChildren();
  let count = 0;
  for (const notification of Array.isArray(notifications) ? notifications : []) {
    const notice = notification || {};
    const hasFinalText = notificationText(notice.title) && notificationText(notice.summary);
    const summary = hasFinalText ? notice.summary : notificationText(notice.text);
    if (!summary) continue;
    const title = hasFinalText ? notice.title : (NOTICE_TYPE_LABELS[notificationText(notice.type)] || "其他");
    const category = notificationText(notice.category) || (!hasFinalText && (["assignment", "attendance"].includes(notice.type) ? "action" : "notice"));
    const deadline = notificationText(notice.deadline);
    const start = notice.source_time?.start;
    if (!count) {
      const caveat = document.createElement("p");
      caveat.className = "muted";
      caveat.textContent = "AI 整理结果可能存在误差，请以课堂原文为准。";
      target.append(caveat);
    }
    const item = document.createElement("article");
    item.className = "notice-item";
    const heading = document.createElement("h3");
    heading.textContent = title;
    const body = document.createElement("p");
    body.textContent = summary;
    item.append(heading, body);
    const details = document.createElement("div");
    details.className = "notice-details muted";
    if (showCategory && Object.hasOwn(NOTICE_CATEGORY_LABELS, category)) {
      const label = document.createElement("span");
      label.textContent = NOTICE_CATEGORY_LABELS[category];
      details.append(label);
    }
    if (deadline) {
      const due = document.createElement("p");
      due.textContent = "截止时间：" + deadline;
      details.append(due);
    }
    if (onReplay && Number.isFinite(start) && start >= 0) {
      const jump = document.createElement("button");
      jump.type = "button";
      jump.className = "button notice-replay";
      jump.textContent = notificationTimeLabel(start) + " · 回看";
      jump.addEventListener("click", () => onReplay(start));
      details.append(jump);
    }
    if (details.childElementCount) item.append(details);
    target.append(item);
    count += 1;
  }
  return count;
}

function classAnalysisBullets(value) {
  const lines = String(value || "").split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  return lines.map((line) => line.replace(/^[-*+]\s+/, "").replace(/^\d+[.)]\s+/, "")).filter(Boolean);
}

const CLASS_ANALYSIS_LABELS = {
  review: "回顾", concept: "新概念", method: "方法", property: "重点性质",
  example: "例题", summary: "小结", other: "其他",
};

function classAnalysisGroups(analysis) {
  if (Array.isArray(analysis?.groups)) {
    return analysis.groups.map((group) => ({
      label: CLASS_ANALYSIS_LABELS[group.category] || CLASS_ANALYSIS_LABELS.other,
      points: Array.isArray(group.points) ? group.points : [],
    })).filter((group) => group.points.length);
  }
  // Historical Note text is displayed read-only; new generations never write it.
  const points = classAnalysisBullets(analysis?.text);
  return points.length ? [{ label: "", points }] : [];
}

function classAnalysisTopics(analysis) {
  if (!Array.isArray(analysis?.topics)) return [];
  return analysis.topics.map((topic) => ({
    title: typeof topic?.title === "string" ? topic.title.trim() : "",
    overview: typeof topic?.overview === "string" ? topic.overview.trim() : "",
  })).filter((topic) => topic.title && topic.overview);
}
