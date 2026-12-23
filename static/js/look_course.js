(function () {
  const courseId = document.body.dataset.courseId;
  if (!courseId) return;
  const lookSource = document.body.dataset.lookSource || "";
  const isSearch = lookSource === "search";
  // Search-sourced replays stay behind LOOK_SEARCH_REPLAY_ENABLED; the
  // 我的课程 page keeps offering the replays it already serves.
  const searchReplayEnabled = document.body.dataset.replayEnabled === "true";
  // Processing is a separate permission from watching a replay and is closed
  // for off-enrollment classes unless explicitly enabled.
  const searchProcessingEnabled = document.body.dataset.processingEnabled === "true";
  // A note link pins the account that owns the note; a normal course page
  // follows the active account.
  const boundAccountId = document.body.dataset.accountId || "";
  // A shared course page starts from the enrolled catalog and switches to
  // "search" when the API reports a class that is only in Look's search.
  let courseSource = isSearch ? "search" : "enrolled";

  const courseName = document.querySelector("#lookCourseName");
  const courseTeacher = document.querySelector("#lookCourseTeacher");
  const state = document.querySelector("#lookLectureState");
  const lectures = document.querySelector("#lookLectures");
  const unlistedNotes = document.querySelector("#lookUnlistedNotes");
  const unlistedNoteLinks = document.querySelector("#lookUnlistedNoteLinks");
  const refreshButton = document.querySelector("#lookRefreshLectures");
  const reviewButton = document.querySelector("#lookReviewGenerate");
  const reviewSelectAll = document.querySelector("#lookReviewSelectAll");
  const reviewSelection = document.querySelector("#lookReviewSelection");
  const reviewStatus = document.querySelector("#lookReviewStatus");
  const reviewTaskPanel = document.querySelector("#lookReviewTask");
  const reviewProgress = document.querySelector("#lookReviewProgress");
  const reviewRetry = document.querySelector("#lookReviewRetry");
  const reviewAvailability = document.querySelector("#lookReviewAvailability");
  const reviewLink = document.querySelector("#lookReviewLink");
  const reviewLinkUnavailable = document.querySelector("#lookReviewLinkUnavailable");
  const reviewCoverage = document.querySelector("#lookReviewCoverage");
  const selectedReviewLectures = new Set();
  let reviewAccountId = null;
  let reviewData = null;
  let reviewItems = new Map();
  let reviewLoad = null;
  let reviewRequest = null;
  let reviewTask = null;
  let reviewRetrying = null;
  // waiting_retry (deferred Bcut query) keeps the lecture busy and polled.
  const activeStatuses = new Set(["queued", "running", "waiting_retry"]);
  let accountId = boundAccountId || null;
  let latestTasks = [];
  let tasksByLecture = {};
  let rowsByLecture = new Map();
  let resultsByLecture = {};
  let countdownTimer = null;
  let loadInFlight = false;
  let reloadPending = false;
  let hasInitialSnapshot = false;
  let hasVerifiedLectures = false;
  let loadGeneration = 0;
  const resultRequestGeneration = new Map();

  async function request(path, options) {
    const response = await fetch(path, options);
    const body = await response.json();
    if (!response.ok || !body.success) {
      const error = new Error(body.message || "请求失败");
      error.data = body.data;
      error.status = response.status;
      throw error;
    }
    return body.data;
  }

  function setState(message, type) {
    state.textContent = message;
    state.className = `message ${type || "info"}`;
    state.hidden = !message;
  }

  function courseUrl(suffix = "") {
    const base = accountId
      ? `/api/look/accounts/${encodeURIComponent(accountId)}`
      : "/api/look";
    return `${base}/courses/${encodeURIComponent(courseId)}${suffix}`;
  }

  function readUrl(suffix = "") {
    const query = accountId ? `?account_id=${encodeURIComponent(accountId)}` : "";
    return `/api/look/courses/${encodeURIComponent(courseId)}${suffix}${query}`;
  }

  function isSearchedClass() {
    // An unverified source is treated like an off-enrollment class: no course
    // review, and processing needs the separate off-enrollment gate.
    return isSearch || courseSource !== "enrolled";
  }

  function reviewAllowed() {
    // Notes and their outline belong to the account and course, not to the
    // membership list. A class found through search can therefore use the same
    // review flow; an unverified source cannot prove which class it is.
    return courseSource === "enrolled" || courseSource === "search";
  }

  function updateCourseMetadataFromPayload(course, source) {
    if (!course) return;
    const name = course.name || "课程课次";
    const semester = course.semester?.label || "";
    const teacher = [
      course.teacher ? `授课教师：${course.teacher}` : "",
      semester,
      source === "search" ? `教学班 ${course.code || course.id || courseId}` : "",
    ].filter(Boolean).join(" · ");
    if (courseName.textContent !== name) courseName.textContent = name;
    if (courseTeacher.textContent !== teacher) courseTeacher.textContent = teacher;
  }

  function hideReviewControls() {
    // Only an unverified class hides review: its source cannot be checked, so
    // the server cannot safely associate an outline with it.
    resetReviewState();
    [reviewButton, reviewSelectAll, reviewAvailability, reviewLink, reviewLinkUnavailable, reviewCoverage, reviewStatus, reviewTask]
      .forEach((element) => { if (element) element.hidden = true; });
  }

  function tasksForCourse(tasks) {
    const mapped = {};
    if (!accountId) return mapped;
    (tasks || []).filter((task) => task.source?.lecture_id && task.source.account_id === accountId && task.source.course_id === courseId).forEach((task) => {
      if (!mapped[task.source.lecture_id]) mapped[task.source.lecture_id] = task;
    });
    return mapped;
  }

  // The wait text is its own node: entering, ticking and leaving waiting_retry
  // repaint only this text, never the action area or its Note link.
  function updateRowCountdown(row) {
    const task = tasksByLecture[row._look.lecture.id];
    const waitingText = LookLecturePresentation.waitingRetryText(task, Date.now() / 1000);
    if (row._look.taskStatus.textContent !== waitingText) row._look.taskStatus.textContent = waitingText;
    row._look.taskStatus.hidden = !waitingText;
  }

  // The Note link is rebuilt only when its target or meaning changes; a repaint
  // keeps the mounted node so keyboard focus on it survives.
  function syncViewAction(row, capabilities, noteId, primary, unavailableMessage) {
    const { viewAction } = row._look;
    const current = row._look.view;
    const href = capabilities.can_view_note ? `/notes/${encodeURIComponent(noteId)}?from=course` : null;
    const className = primary === "view" ? "button primary" : capabilities.can_view_note ? "button" : "button unavailable";
    // Compare the raw attribute: browsers resolve a.href to an absolute URL, so
    // comparing it to a relative path would rebuild (and drop focus from) the
    // mounted link on every repaint.
    const linked = Boolean(current?.getAttribute?.("href"));
    row._look.viewMessage = unavailableMessage;
    if (current && viewAction.children[0] === current && linked === Boolean(href) && (!href || current.getAttribute("href") === href)) {
      if (current.className !== className) current.className = className;
      return;
    }
    viewAction.replaceChildren();
    const view = document.createElement(capabilities.can_view_note ? "a" : "button");
    view.className = className;
    view.textContent = "查看笔记";
    // Kept inline so note_detail_navigation.test.js can pin the Note target.
    if (capabilities.can_view_note) view.href = `/notes/${encodeURIComponent(noteId)}?from=course`;
    else {
      view.type = "button";
      view.addEventListener("click", () => setState(row._look.viewMessage || "当前没有可查看的笔记。", "info"));
    }
    viewAction.append(view);
    row._look.view = view;
  }

  // The operation buttons rebuild whenever the row state changes; the Note link
  // keeps its node above when its target and meaning are unchanged.
  function renderRowActions(row, result, capabilities, primary, busy) {
    const { noteAction, regenerate, process } = row._look;
    noteAction.replaceChildren();
    const note = document.createElement("button");
    note.type = "button";
    note.className = primary === "restore" ? "button primary" : busy || !(result?.note_status === "active" ? capabilities.can_delete_note : capabilities.can_restore_note) ? "button unavailable" : "button";
    note.textContent = result?.note_status === "active" ? "删除笔记" : "恢复笔记";
    note.title = result?.note_status === "active" ? "保留课堂处理结果，仅删除当前笔记"
      : result?.note_status === "missing" ? "从现有课程产物恢复笔记，不重新生成内容"
      : "恢复删除前原笔记，不重新生成内容";
    note.addEventListener("click", () => submitOperation(row, result?.note_status === "active" ? "delete" : "restore"));
    noteAction.append(note);
    regenerate.hidden = false;
    regenerate.className = busy || !capabilities.can_regenerate ? "button unavailable" : "button";
    process.textContent = result?.has_processing_history ? "重新处理" : "开始处理";
    process.className = primary === "process" ? "button primary" : busy || !capabilities.can_reprocess ? "button unavailable" : "button";
    row._look.operation = result?.has_processing_history ? "reprocess" : "process";
    row._look.capabilities = capabilities;
  }

  function updateRow(row) {
    if (row._look.search) {
      updateSearchRow(row);
      return;
    }
    updateRowCountdown(row);
    const { lecture, title, process, noteAction, regenerate, replay, replayUnavailable, blocked, choice, sourceAccountId } = row._look;
    // The focused row tests evaluate this function without the page-level
    // helpers, so both fall back to the enrolled behavior they exercise.
    const searched = typeof isSearchedClass === "function" ? isSearchedClass() : false;
    const canReview = typeof reviewAllowed === "function" ? reviewAllowed() : !searched;
    const gateOpen = typeof searchReplayEnabled === "boolean" ? searchReplayEnabled : true;
    const result = resultsByLecture[lecture.id];
    const task = tasksByLecture[lecture.id];
    const signature = JSON.stringify([
      lecture.title, lecture.date, lecture.period_label, lecture.start_time, lecture.has_replay, sourceAccountId,
      searched, canReview, gateOpen, typeof courseSource === "string" ? courseSource : "",
      result?.note_status, result?.note_id,
      result?.note_restore_available, result?.note_regenerate_available,
      result?.restore_reason, result?.regenerate_reason,
      result?.has_processing_history, result?.is_running,
      LookLecturePresentation.statusOf(result), task?.status, row._look.pending,
    ]);
    if (row._look.signature === signature) return;
    row._look.signature = signature;
    row.setAttribute("aria-busy", String(row._look.pending));
    const noteId = LookLecturePresentation.noteId(result);
    const capabilities = {
      can_view_note: Boolean(noteId),
      can_restore_note: Boolean(result?.note_restore_available),
      can_delete_note: Boolean(noteId),
      can_regenerate: Boolean(result?.note_regenerate_available),
      // Processing has its own gate: a replay may be watchable while the
      // off-enrollment processing permission is still closed.
      can_reprocess: Boolean(lecture.has_replay) && (!searched || searchProcessingEnabled),
    };
    const busy = row._look.pending || activeStatuses.has(task?.status) || result?.is_running || LookLecturePresentation.statusOf(result) === "processing";
    const primary = capabilities.can_view_note ? "view"
      : !busy && capabilities.can_restore_note ? "restore"
      : !busy && !result?.has_processing_history && capabilities.can_reprocess ? "process"
      : "";
    title.textContent = LookLecturePresentation.formatLectureTitle(lecture);
    if (choice) choice.hidden = !canReview || !row._look.reviewLabel.textContent;
    const replayOffered = Boolean(lecture.has_replay)
      && (!searched || gateOpen)
      && (searched || Boolean(sourceAccountId));
    replay.hidden = !replayOffered;
    replayUnavailable.hidden = replayOffered || (searched && !gateOpen);
    if (replayOffered) {
      const accountQuery = searched && accountId ? `?account=${encodeURIComponent(accountId)}` : "";
      replay.href = searched
        ? `/look/search/courses/${encodeURIComponent(courseId)}/lectures/${encodeURIComponent(lecture.id)}/replay${accountQuery}`
        : `/look/accounts/${encodeURIComponent(sourceAccountId)}/courses/${encodeURIComponent(courseId)}/lectures/${encodeURIComponent(lecture.id)}/replay`;
    }
    if (blocked) {
      blocked.hidden = !(lecture.has_replay && searched && !gateOpen);
    }
    // The Note link is rebuilt only when its target or meaning changes, so a
    // state switch between running and waiting_retry keeps the same node (and
    // keyboard focus); a newly arrived or changed Note is linked correctly.
    syncViewAction(row, capabilities, noteId, primary,
      result?.note_status === "deleted" ? "笔记已删除，请先恢复或重新生成。" : "当前没有可查看的笔记。");
    row._look.actions = true;
    renderRowActions(row, result, capabilities, primary, busy);
  }

  async function submitOperation(row, operation) {
    const { lecture } = row._look;
    const result = resultsByLecture[lecture.id];
    const task = tasksByLecture[lecture.id];
    if (row._look.pending || activeStatuses.has(task?.status) || result?.is_running || LookLecturePresentation.statusOf(result) === "processing") {
      setState("当前已有课堂处理任务正在运行，请等待完成后再操作。", "info");
      return;
    }
    const capabilities = row._look.capabilities;
    const searched = typeof isSearchedClass === "function" ? isSearchedClass() : false;
    const gateOpen = typeof searchReplayEnabled === "boolean" ? searchReplayEnabled : true;
    const reprocessReason = searched && !searchProcessingEnabled
      ? "课外课堂处理尚未开放，暂不能处理该课次。"
      : "当前课次暂无可用回放，无法处理。";
    const unavailable = {
      restore: !capabilities.can_restore_note && (result?.restore_reason || "当前没有可恢复的已删除笔记。"),
      delete: !capabilities.can_delete_note && "当前没有可删除的笔记。",
      regenerate: !capabilities.can_regenerate && (result?.regenerate_reason || "当前没有可复用的转写结果，请先处理课程。"),
      process: !capabilities.can_reprocess && reprocessReason,
      reprocess: !capabilities.can_reprocess && reprocessReason,
    }[operation];
    if (unavailable) {
      setState(unavailable, "info");
      return;
    }
    if (operation === "reprocess" && !window.confirm("重新处理将重新获取回放，并重新运行音频提取、ASR 转写、转写文本整理、时间线、课件、笔记和课堂分析，耗时和资源成本较高。新版本成功前，旧的有效处理版本和笔记仍可使用；失败不会替换旧版本。是否继续？")) return;
    row._look.pending = true;
    updateRow(row);
    try {
      const prefix = courseUrl(`/lectures/${encodeURIComponent(lecture.id)}`);
      const endpoint = operation === "delete" ? `/api/notes/${encodeURIComponent(LookLecturePresentation.noteId(result))}` : `${prefix}/${operation === "restore" ? "note/restore" : operation}`;
      const headers = {};
      if (operation === "delete") {
        const snapshot = await fetch(endpoint);
        const body = await snapshot.json();
        if (!snapshot.ok || !body.success) throw new Error(body.message || "无法读取待删除的笔记");
        headers["If-Match"] = snapshot.headers.get("ETag") || "";
      }
      const data = await request(endpoint, { method: operation === "delete" ? "DELETE" : "POST", headers });
      if (operation === "restore" || operation === "delete") {
        resultsByLecture[lecture.id] = operation === "restore" ? data : await request(`${prefix}/result`);
        setState(operation === "restore" ? "已恢复原来的笔记，未重新生成内容。" : "笔记已删除，可恢复原笔记或重新生成。", "info");
        loadReview();
      } else if (data.task_id) {
        setState(operation === "regenerate" ? "AI 重新生成任务已进入队列，不重新处理回放、音频或 ASR。" : "任务已进入队列。", "info");
        await pollTasks();
      } else {
        resultsByLecture[lecture.id] = data;
        const noteId = LookLecturePresentation.noteId(data);
        if (noteId) window.location.assign(`/notes/${encodeURIComponent(noteId)}?from=course`);
      }
    } catch (error) {
      setState(error.message, "error");
      if ([404, 409].includes(error.status)) await refreshLectureResult(lecture.id);
    } finally {
      row._look.pending = false;
      updateRow(row);
    }
  }

  function canAddReviewLecture(item) {
    return item?.state === "available" || item?.source_state === "changed";
  }

  function reviewLectureLabel(item) {
    if (!item) return "";
    if (item.state === "missing") return "缺笔记";
    if (item.source_state === "changed") return "来源已更新 · 需重新纳入";
    if (item.source_state === "unavailable") return "来源不可用";
    if (item.state === "empty") return "已检查 · 无复习要点";
    return item.state === "included" ? "已纳入" : "可加入";
  }

  function updateReviewControls() {
    if (isSearch) return;
    const count = selectedReviewLectures.size;
    const busy = Boolean(reviewRequest || reviewRetrying) || activeStatuses.has(reviewTask?.status);
    const available = newReviewLectureIds();
    const allSelected = available.length && available.every((id) => selectedReviewLectures.has(id));
    reviewSelection.textContent = count ? `已选 ${count} 节。` : "选择有笔记的课次。";
    reviewButton.disabled = !reviewData || count === 0 || busy;
    reviewSelectAll.textContent = allSelected ? "取消全选" : "全选";
    reviewSelectAll.disabled = busy || !available.length;
    reviewRetry.disabled = busy;
    rowsByLecture.forEach((row, lectureId) => {
      const { choice, reviewCheckbox, reviewLabel, title } = row._look;
      const item = reviewItems.get(lectureId);
      const selectable = canAddReviewLecture(item);
      const label = reviewLectureLabel(item);
      reviewCheckbox.checked = selectable ? selectedReviewLectures.has(lectureId) : item?.state === "included";
      choice.hidden = !reviewAllowed() || !label;
      reviewCheckbox.disabled = !reviewData || !selectable || busy;
      const action = item?.state === "available" ? "加入提纲" : label;
      reviewCheckbox.setAttribute("aria-label", `${action}：${title.textContent}`);
      reviewLabel.textContent = label;
    });
  }

  function newReviewLectureIds() {
    if (!reviewData) return [];
    return [...rowsByLecture.keys()].filter((id) => reviewItems.get(id)?.state === "available");
  }

  function toggleAllReviewLectures() {
    const available = newReviewLectureIds();
    const allSelected = available.every((id) => selectedReviewLectures.has(id));
    available.forEach((id) => {
      if (allSelected) selectedReviewLectures.delete(id);
      else selectedReviewLectures.add(id);
    });
    updateReviewControls();
  }

  function reviewProgressText(task) {
    const showProgress = task && task.status !== "completed";
    const labels = { queued: "提纲任务已排队", running: "正在更新课程提纲", waiting_retry: "等待转写服务恢复",
      completed: "提纲任务已完成", failed: "提纲任务失败", interrupted: "提纲任务已中断", cancelled: "提纲任务已取消" };
    const phases = { extracting_review: "提取课次要点", synthesizing_review: "归纳整门课" };
    const phase = phases[task?.stage];
    const status = task?.status === "running" && phase ? "" : labels[task?.status];
    const countdown = task?.status === "waiting_retry"
      ? [LookLecturePresentation.retryAttempt(task.waiting_retry), LookLecturePresentation.retryCountdown(task.waiting_retry, Date.now() / 1000)].filter(Boolean).join(" · ") : "";
    return showProgress
      ? [status, countdown, phase, task.progress?.detail, task.error?.message].filter(Boolean).join(" · ") : "";
  }

  function updateReviewProgressCountdown(task) {
    const text = reviewProgressText(task);
    if (reviewProgress.textContent !== text) reviewProgress.textContent = text;
  }

  function setReviewTask(task) {
    const previous = reviewTask;
    reviewTask = task;
    reviewTaskPanel.hidden = !(task && task.status !== "completed");
    reviewRetry.hidden = !["failed", "interrupted"].includes(task?.status);
    updateReviewProgressCountdown(task);
    updateReviewControls();
    if (task && (task.id !== previous?.id || task.status !== previous.status
        || task.progress?.detail !== previous.progress?.detail)) {
      reviewLoad = null;
      loadReview(true);
    }
  }

  function syncReviewTask(tasks) {
    if (isSearch || !reviewAccountId) return;
    const matching = tasks.filter((task) => task.task_type === "course_review"
      && task.source?.account_id === reviewAccountId && task.source.course_id === courseId);
    const task = matching.find((item) => activeStatuses.has(item.status)) || matching[0] || null;
    if (task || !activeStatuses.has(reviewTask?.status)) setReviewTask(task);
  }

  function setReviewStatus(message, type = "info") {
    reviewStatus.textContent = message;
    reviewStatus.className = `message ${type}`;
    reviewStatus.hidden = !message;
  }

  function resetReviewState() {
    selectedReviewLectures.clear();
    reviewAccountId = null;
    reviewData = null;
    reviewItems = new Map();
    reviewLoad = null;
    reviewRequest = null;
    reviewRetrying = null;
    setReviewTask(null);
    renderReviewSummary(null);
    setReviewAvailability("");
    setReviewStatus("");
  }

  function setReviewLectures(items, sourceAccountId, cachedReview = null) {
    if (reviewAccountId !== sourceAccountId) {
      reviewAccountId = sourceAccountId;
      selectedReviewLectures.clear();
      reviewData = null;
      reviewItems = new Map((cachedReview?.lectures || []).map((item) => [item.lecture_id, item]));
      reviewLoad = null;
      reviewRequest = null;
      reviewRetrying = null;
      setReviewTask(null);
      renderReviewSummary(cachedReview);
      if (reviewButton) reviewButton.hidden = false;
      if (reviewSelectAll) reviewSelectAll.hidden = false;
      setReviewAvailability("");
      setReviewStatus("");
    }
    const ids = new Set(items.map((lecture) => lecture.id));
    selectedReviewLectures.forEach((id) => {
      if (!ids.has(id)) selectedReviewLectures.delete(id);
    });
    syncReviewTask(latestTasks);
    updateReviewControls();
    loadReview();
  }

  function appendReviewText(parent, tag, text) {
    const element = document.createElement(tag);
    element.textContent = text;
    parent.append(element);
    return element;
  }

  function setReviewAvailability(message) {
    reviewAvailability.textContent = message;
    reviewAvailability.hidden = !message;
  }

  function reviewEndpoint() {
    return `/api/look/accounts/${encodeURIComponent(reviewAccountId)}/courses/${encodeURIComponent(courseId)}/review-outline`;
  }

  function renderReview(data) {
    const coverage = data.lectures;
    reviewData = data;
    reviewItems = new Map(coverage.map((item) => [item.lecture_id, item]));
    selectedReviewLectures.forEach((id) => {
      if (!canAddReviewLecture(reviewItems.get(id))) selectedReviewLectures.delete(id);
    });
    updateReviewControls();

    renderReviewSummary(data);
  }

  function renderReviewSummary(data) {
    reviewButton.textContent = data?.revision > 0 ? "更新课程提纲" : "生成复习提纲";
    reviewLink.hidden = !data?.outline_url;
    reviewLinkUnavailable.hidden = Boolean(data?.outline_url);
    if (data?.outline_url) reviewLink.href = data.outline_url;
    reviewCoverage.hidden = !data;
    if (!data) {
      reviewCoverage.textContent = "";
      return;
    }
    const coverage = data.lectures;
    const count = (state) => coverage.filter((item) => item.state === state).length;
    const stale = coverage.filter((item) => ["changed", "unavailable"].includes(item.source_state)).length;
    const empty = count("empty");
    reviewCoverage.textContent = `已纳入 ${count("included")} 节 · ${count("available")} 节可加入 · ${count("missing")} 节缺笔记${empty ? ` · ${empty} 节无复习要点` : ""}${stale ? ` · ${stale} 节来源待核对` : ""}`;
  }

  async function loadReview(keepStatus = false) {
    if (!reviewAccountId || reviewLoad || reviewRequest) return;
    const token = {};
    reviewLoad = token;
    try {
      const data = await request(reviewEndpoint());
      if (reviewLoad !== token || reviewRequest) return;
      if (!reviewData || data.revision !== reviewData.revision || data.outline_url !== reviewData.outline_url
          || JSON.stringify(data.lectures) !== JSON.stringify(reviewData.lectures)) renderReview(data);
      setReviewAvailability("");
      if (!keepStatus) setReviewStatus("");
    } catch (error) {
      if (reviewLoad === token && !reviewRequest) setReviewAvailability(`读取课程提纲失败：${error.message}`);
    } finally {
      if (reviewLoad === token) reviewLoad = null;
    }
  }

  async function generateReview() {
    if (reviewButton.disabled) return;
    const generation = {};
    reviewRequest = generation;
    reviewLoad = null;
    const ids = [...rowsByLecture.keys()].filter((id) => selectedReviewLectures.has(id));
    updateReviewControls();
    setReviewStatus("正在提交提纲任务…");
    let refresh = false;
    let acceptedTask = null;
    try {
      const data = await request(reviewEndpoint(), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ lecture_ids: ids, revision: reviewData.revision }),
      });
      if (reviewRequest !== generation) return;
      selectedReviewLectures.clear();
      acceptedTask = data.task;
      setReviewTask(acceptedTask);
      setReviewStatus("");
    } catch (error) {
      if (reviewRequest !== generation) return;
      refresh = !error.status || error.status >= 500 || [404, 409, 422].includes(error.status);
      setReviewStatus(error.message, "error");
    } finally {
      if (reviewRequest === generation) {
        reviewRequest = null;
        updateReviewControls();
        if (acceptedTask) refreshReviewTasks(acceptedTask.id);
        else if (refresh) {
          loadReview(true);
          window.TaskCenter.refresh();
        }
      }
    }
  }

  async function refreshReviewTasks(taskId, retry = false) {
    // An in-flight snapshot may have started before enqueue or retry.
    const tasks = await window.TaskCenter.refresh();
    const current = tasks?.find((task) => task.id === taskId);
    if (!current || (retry && ["failed", "interrupted"].includes(current.status))) {
      await window.TaskCenter.refresh();
    }
  }

  async function retryReview() {
    const task = reviewTask;
    if (!task || reviewRetry.disabled) return;
    reviewRetrying = task.id;
    updateReviewControls();
    try {
      const updated = await request(`/api/tasks/${encodeURIComponent(task.id)}/retry`, { method: "POST" });
      if (reviewTask?.id === task.id) {
        setReviewTask(updated);
        setReviewStatus("");
      }
      await refreshReviewTasks(task.id, true);
    } catch (error) {
      if (reviewTask?.id === task.id) setReviewStatus(error.message, "error");
    } finally {
      if (reviewRetrying === task.id) reviewRetrying = null;
      updateReviewControls();
    }
  }

  function requiresAccountManagement(error) {
    return ["no_bound_account", "no_active_account", "reauth_required", "LOOK_AUTH_REQUIRED", "account_not_found"]
      .includes(error.data?.code);
  }

  function updateSearchRow(row) {
    const { lecture, title, status, replay, blocked } = row._look;
    title.textContent = LookLecturePresentation.formatLectureTitle(lecture);
    const period = lecture.period_label ? `第 ${lecture.period_label} 节` : "";
    // The same labels describe searched lectures here and in the course group page.
    const label = LookLecturePresentation.replayStatusLabel(lecture);
    const summary = [period, label].filter(Boolean).join(" · ");
    if (status.textContent !== summary) status.textContent = summary;
    const offered = Boolean(lecture.has_replay) && searchReplayEnabled;
    replay.hidden = !offered;
    if (offered) {
      replay.href = `/look/search/courses/${encodeURIComponent(courseId)}/lectures/${encodeURIComponent(lecture.id)}/replay`;
    }
    // A closed gate keeps the lecture's replay status visible but must not offer
    // a player link the API would refuse.
    blocked.hidden = !(lecture.has_replay && !searchReplayEnabled);
  }

  function renderSearchLecture(lecture) {
    const row = document.createElement("article");
    row.className = "look-lecture-row";
    const details = document.createElement("div");
    details.className = "look-lecture-details";
    const title = document.createElement("h3");
    const status = document.createElement("p");
    status.className = "muted";
    const blocked = document.createElement("p");
    blocked.className = "muted";
    blocked.textContent = "搜索回放待授权开放，可到 Look 官网观看。";
    blocked.hidden = true;
    details.append(title, status, blocked);
    const actions = document.createElement("div");
    actions.className = "card-actions";
    const replay = document.createElement("a");
    replay.className = "button";
    replay.textContent = "观看回放";
    actions.append(replay);
    row.append(details, actions);
    row._look = { lecture, title, status, replay, blocked, search: true };
    updateSearchRow(row);
    return row;
  }

  function renderLecture(lecture, sourceAccountId) {
    const row = document.createElement("article");
    row.className = "look-lecture-row";
    const details = document.createElement("div");
    details.className = "look-lecture-details";
    const title = document.createElement("h3");
    title.textContent = LookLecturePresentation.formatLectureTitle(lecture);
    details.append(title);
    const taskStatus = document.createElement("p");
    taskStatus.className = "muted look-lecture-task";
    taskStatus.hidden = true;
    details.append(taskStatus);
    const choice = document.createElement("label");
    choice.className = "look-review-choice";
    const reviewCheckbox = document.createElement("input");
    reviewCheckbox.type = "checkbox";
    reviewCheckbox.disabled = true;
    choice.append(reviewCheckbox);
    const reviewLabel = appendReviewText(choice, "span", "");
    reviewCheckbox.addEventListener("change", () => {
      const id = row._look.lecture.id;
      if (reviewCheckbox.checked) selectedReviewLectures.add(id);
      else selectedReviewLectures.delete(id);
      updateReviewControls();
    });
    details.append(choice);
    const actions = document.createElement("div");
    actions.className = "card-actions";
    const replay = document.createElement("a");
    replay.className = "button";
    replay.textContent = "观看回放";
    const blocked = document.createElement("p");
    blocked.className = "muted";
    blocked.textContent = "搜索回放待授权开放，可到 Look 官网观看。";
    blocked.hidden = true;
    const replayUnavailable = document.createElement("button");
    replayUnavailable.type = "button";
    replayUnavailable.className = "button unavailable";
    replayUnavailable.textContent = replay.textContent;
    replayUnavailable.disabled = true;
    const viewAction = document.createElement("span");
    const noteAction = document.createElement("span");
    const process = document.createElement("button");
    process.type = "button";
    process.className = "button";
    process.addEventListener("click", () => submitOperation(row, row._look.operation));
    const regenerate = document.createElement("button");
    regenerate.type = "button";
    regenerate.className = "button";
    regenerate.textContent = "重新生成笔记";
    regenerate.title = "基于现有转写，仅重新生成笔记和课堂分析；不重新获取回放、提取音频或运行 ASR";
    regenerate.addEventListener("click", () => submitOperation(row, "regenerate"));
    actions.append(replay, replayUnavailable, viewAction, noteAction, regenerate, process, blocked);
    row.append(details, actions);
    row._look = { lecture, title, taskStatus, reviewCheckbox, reviewLabel, process, regenerate, replay, replayUnavailable, blocked, choice, sourceAccountId, viewAction, noteAction, pending: false, signature: null };
    updateRow(row);
    return row;
  }

  async function refreshLectureResult(lectureId) {
    const generation = (resultRequestGeneration.get(lectureId) || 0) + 1;
    resultRequestGeneration.set(lectureId, generation);
    try {
      const result = await request(courseUrl(`/lectures/${encodeURIComponent(lectureId)}/result`));
      if (resultRequestGeneration.get(lectureId) !== generation) return;
      resultsByLecture[lectureId] = result;
      const row = rowsByLecture.get(lectureId);
      if (row) updateRow(row);
      loadReview();
    } catch (_error) {
      // The next manual course refresh can recover a transient result request failure.
    }
  }

  async function pollTasks() {
    await window.TaskCenter.refresh();
  }

  // Local ticking only repaints the waiting_retry countdown; task polling stays
  // owned by task_center.js.
  function hasWaitingRetry() {
    return Object.values(tasksByLecture).some((task) => task?.status === "waiting_retry")
      || reviewTask?.status === "waiting_retry";
  }

  function syncCountdown() {
    const waiting = hasWaitingRetry();
    if (waiting && !countdownTimer) countdownTimer = window.setInterval(tickCountdown, 1000);
    else if (!waiting && countdownTimer) {
      window.clearInterval(countdownTimer);
      countdownTimer = null;
    }
  }

  function tickCountdown() {
    if (!hasWaitingRetry()) {
      syncCountdown();
      return;
    }
    rowsByLecture.forEach((row) => updateRowCountdown(row));
    if (reviewTask?.status === "waiting_retry") updateReviewProgressCountdown(reviewTask);
  }

  function updateTasks(tasks) {
    latestTasks = tasks;
    syncReviewTask(tasks);
    const previous = tasksByLecture;
    tasksByLecture = tasksForCourse(tasks);
    rowsByLecture.forEach((row, lectureId) => {
      updateRow(row);
      if (activeStatuses.has(previous[lectureId]?.status) && !activeStatuses.has(tasksByLecture[lectureId]?.status)) refreshLectureResult(lectureId);
    });
    syncCountdown();
  }

  function renderLectures(items, sourceAccountId) {
    if (!items.length) {
      rowsByLecture.forEach((row) => row.remove());
      rowsByLecture = new Map();
      lectures.textContent = "该课程暂无课次。";
      return;
    }
    if (!rowsByLecture.size) lectures.textContent = "";
    const nextIds = new Set(items.map((lecture) => lecture.id));
    rowsByLecture.forEach((row, lectureId) => {
      if (!nextIds.has(lectureId)) row.remove();
    });
    items.forEach((lecture, index) => {
      let row = rowsByLecture.get(lecture.id);
      if (row) {
        row._look.lecture = lecture;
        if (!isSearch) row._look.sourceAccountId = sourceAccountId;
        updateRow(row);
      } else {
        row = isSearch ? renderSearchLecture(lecture) : renderLecture(lecture, sourceAccountId);
        rowsByLecture.set(lecture.id, row);
      }
      if (lectures.children[index] !== row) lectures.insertBefore(row, lectures.children[index] || null);
    });
    rowsByLecture.forEach((_row, lectureId) => {
      if (!nextIds.has(lectureId)) rowsByLecture.delete(lectureId);
    });
  }

  function updateCourseMetadata(courses) {
    const course = (courses || []).find((item) => item.id === courseId);
    if (!course) return;
    const name = course.name || "课程课次";
    const teacher = course.teacher ? `授课教师：${course.teacher}` : "";
    if (courseName.textContent !== name) courseName.textContent = name;
    if (courseTeacher.textContent !== teacher) courseTeacher.textContent = teacher;
  }

  function renderUnlistedNotes() {
    if (!unlistedNotes || !unlistedNoteLinks) return;
    const items = [];
    if (hasVerifiedLectures) {
      for (const [lectureId, result] of Object.entries(resultsByLecture)) {
        if (rowsByLecture.has(lectureId) || result?.note_status !== "active" || !result.note_id) continue;
        const link = document.createElement("a");
        link.textContent = result.note_title || `课次 ${lectureId} 的笔记`;
        link.href = `/notes/${encodeURIComponent(result.note_id)}?from=course`;
        const item = document.createElement("li");
        item.append(link);
        items.push(item);
      }
    }
    unlistedNoteLinks.replaceChildren(...items);
    unlistedNotes.hidden = items.length === 0;
  }

  function updateSearchCourseMetadata(course) {
    if (!course) return;
    const name = course.name || "课程课次";
    const teacher = [
      course.teacher ? `授课教师：${course.teacher}` : "",
      String(course.semester?.label || "").trim(),
      `教学班 ${course.id || courseId}`,
    ].filter(Boolean).join(" · ");
    if (courseName.textContent !== name) courseName.textContent = name;
    if (courseTeacher.textContent !== teacher) courseTeacher.textContent = teacher;
  }

  async function loadSearchCourse({ silent = false } = {}) {
    if (loadInFlight) return;
    loadInFlight = true;
    const generation = ++loadGeneration;
    refreshButton.disabled = true;
    if (!silent && !rowsByLecture.size) lectures.textContent = "正在读取教学班课次…";
    try {
      const data = await request(`/api/look/search/courses/${encodeURIComponent(courseId)}`);
      if (generation !== loadGeneration) return;
      updateSearchCourseMetadata(data.course);
      renderLectures(data.lectures || [], null);
      setState("", "info");
    } catch (error) {
      if (generation !== loadGeneration) return;
      if (!rowsByLecture.size) lectures.replaceChildren();
      setState(requiresAccountManagement(error)
        ? `${error.message} 请前往同济账号管理重新认证后重试。` : error.message, "error");
    } finally {
      loadInFlight = false;
      refreshButton.disabled = false;
    }
  }

  function applyInitialSnapshot() {
    if (isSearch) return;
    const element = document.querySelector("#lookInitialSnapshot");
    if (!element) return;
    try {
      const snapshot = JSON.parse(element.textContent || "{}");
      hasInitialSnapshot = Boolean(snapshot.account_id && Array.isArray(snapshot.lectures));
      accountId = snapshot.account_id || null;
      resultsByLecture = snapshot.states && typeof snapshot.states === "object" ? snapshot.states : {};
      updateCourseMetadata(snapshot.courses || []);
      if (hasInitialSnapshot) {
        renderLectures(snapshot.lectures, snapshot.account_id);
      }
      if (hasInitialSnapshot || (accountId && snapshot.review)) {
        setReviewLectures(snapshot.lectures || [], accountId, snapshot.review);
      }
    } catch (_error) {
      // A malformed snapshot is treated as a cache miss and recovered by the API.
    }
  }

  function resetAccountState(nextAccount) {
    accountId = nextAccount;
    tasksByLecture = {};
    resultsByLecture = {};
    latestTasks = [];
    rowsByLecture.clear();
    lectures.replaceChildren();
    hasVerifiedLectures = false;
    renderUnlistedNotes();
    resetReviewState();
  }

  async function loadLectures({ force = false, silent = false, initial = false } = {}) {
    if (isSearch) return loadSearchCourse({ silent });
    if (loadInFlight) return;
    loadInFlight = true;
    const generation = ++loadGeneration;
    refreshButton.disabled = true;
    if (!silent && !(initial && hasInitialSnapshot)) {
      if (force) setState("正在刷新 Look 课次…", "info");
      else if (!rowsByLecture.size) {
        lectures.textContent = "正在获取课次…";
        setState("");
      }
    }
    const failures = [];
    const reportFailure = (error) => {
      failures.push(error.message);
      setState(`部分课次信息暂不可用：${failures.join("；")}`, "error");
    };
    request(readUrl("/lecture-results"))
      .then((data) => {
        if (generation !== loadGeneration) return;
        if (accountId && data.account_id && data.account_id !== accountId) return;
        resultsByLecture = data.results || {};
        rowsByLecture.forEach((row) => updateRow(row));
        renderUnlistedNotes();
      }, reportFailure);
    if (!accountId && !boundAccountId) {
      request("/api/look/active-account").then((data) => {
        if (generation !== loadGeneration) return;
        accountId = data.account?.id || null;
        updateTasks(latestTasks);
      }, reportFailure);
    } else {
      updateTasks(latestTasks);
    }
    (initial ? window.TaskCenter.ready : window.TaskCenter.refresh()).catch(reportFailure);
    try {
      const lectureData = await request(readUrl(`/lectures${force ? "/refresh" : ""}`), force ? { method: "POST" } : undefined);
      if (generation !== loadGeneration) return;
      if (accountId && lectureData.account_id && lectureData.account_id !== accountId) {
        // The account changed between the page snapshot and this response.
        resetAccountState(lectureData.account_id || null);
        setState("Look 账号已切换，正在重新读取该账号的课次。", "info");
        reloadPending = true;
        return;
      }
      if (!accountId) accountId = lectureData.account_id || null;
      const items = lectureData.lectures || [];
      courseSource = ["search", "enrolled", "unverified"].includes(lectureData.source)
        ? lectureData.source : "unknown";
      updateCourseMetadataFromPayload(lectureData.course, courseSource);
      renderLectures(items, lectureData.account_id || accountId);
      hasVerifiedLectures = reviewAllowed();
      renderUnlistedNotes();
      if (courseSource === "unverified" || courseSource === "unknown") {
        hideReviewControls();
      } else {
        setReviewLectures(items, lectureData.account_id || accountId || null);
        if (!reviewAccountId) setReviewAvailability("当前课程没有可用的 Look 账号。");
      }
      if (!force && lectureData.cache?.stale) window.setTimeout(refreshLecturesSilently, 0);
      if (force && !silent && !failures.length) setState("Look 课次已刷新。", "info");
    } catch (error) {
      if (!reviewAccountId && courseSource === "enrolled") setReviewAvailability("暂时无法读取课程提纲，请刷新状态后重试。");
      if (force || silent) setState(`当前显示缓存数据，刷新失败：${error.message}`, "error");
      else {
        if (!hasInitialSnapshot) lectures.replaceChildren();
        setState(error.message, "error");
      }
    } finally {
      loadInFlight = false;
      refreshButton.disabled = false;
      if (reloadPending) {
        reloadPending = false;
        window.setTimeout(() => loadLectures({ force: true }), 0);
      }
    }
  }

  function refreshLecturesSilently() {
    loadLectures({ force: true, silent: true });
  }

  refreshButton.addEventListener("click", () => loadLectures({ force: true }));
  reviewSelectAll.addEventListener("click", toggleAllReviewLectures);
  reviewButton.addEventListener("click", generateReview);
  reviewRetry.addEventListener("click", retryReview);
  if (!isSearch) {
    window.addEventListener("task-center:updated", (event) => updateTasks(event.detail));
    window.TaskCenter.ready.then(updateTasks, () => {});
  }
  applyInitialSnapshot();
  loadLectures({ initial: true });
  window.addEventListener("focus", () => loadLectures({ silent: true }));
  window.addEventListener("pageshow", (event) => { if (event.persisted) loadLectures({ silent: true }); });
}());
