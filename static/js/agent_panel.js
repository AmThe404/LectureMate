(() => {
  const panel = document.querySelector("[data-agent-panel]");
  if (!panel) return;

  const audioLimits = document.querySelector("[data-audio-max-bytes]")?.dataset;
  const maxAudioBytes = Number(audioLimits?.audioMaxBytes);
  const maxAudioSeconds = Number(audioLimits?.audioMaxSeconds);
  const oversizedRecordingMessage = `录音超过 ${maxAudioBytes / (1024 * 1024)} MiB，请缩短录音后重试。`;
  const openButton = document.querySelector("[data-agent-open]");
  const closeButton = panel.querySelector("[data-agent-close]");
  const newButton = panel.querySelector("[data-agent-new]");
  const backdrop = document.querySelector("[data-agent-backdrop]");
  const messages = panel.querySelector("[data-agent-messages]");
  const welcome = panel.querySelector("[data-agent-welcome]");
  const form = panel.querySelector("[data-agent-form]");
  const input = panel.querySelector("[data-agent-input]");
  const sendButton = panel.querySelector("[data-agent-send]");
  const recordButton = panel.querySelector("[data-agent-record]");
  const cancelButton = panel.querySelector("[data-agent-cancel]");
  const voiceRow = panel.querySelector("[data-agent-voice-row]");
  const voiceStatus = panel.querySelector("[data-agent-voice-status]");
  const voiceDuration = panel.querySelector("[data-agent-voice-duration]");
  const status = panel.querySelector("[data-agent-status]");
  const desktopViewport = window.matchMedia("(min-width: 1200px)");
  const storagePrefix = "lectureMateAgent:";
  const runtimeStorageKey = "lectureMateAgentRuntime";
  const runtimeId = panel.dataset.agentRuntime;
  if (sessionStorage.getItem(runtimeStorageKey) !== runtimeId) {
    for (const key of Object.keys(sessionStorage)) {
      if (key.startsWith(storagePrefix)) sessionStorage.removeItem(key);
    }
    sessionStorage.setItem(runtimeStorageKey, runtimeId);
  }
  const storageKey = `${storagePrefix}${panel.dataset.agentUser}`;
  const actionStorageKey = `${storageKey}:actions`;
  const navigationStorageKey = `${storageKey}:navigation`;
  let conversationId = sessionStorage.getItem(storageKey);
  let actionIds = [];
  try {
    const savedActions = JSON.parse(sessionStorage.getItem(actionStorageKey) || "[]");
    if (Array.isArray(savedActions)) actionIds = savedActions.filter((id) => typeof id === "string");
  } catch (_) { sessionStorage.removeItem(actionStorageKey); }
  let actionCsrf = "";
  const actionBusy = new Set();
  const actionRequestVersions = new Map();
  function nextActionRequest(id) {
    const version = (actionRequestVersions.get(id) || 0) + 1;
    actionRequestVersions.set(id, version);
    return version;
  }
  // Executable rewrite controls live only in this page, never in restored history.
  const rewritePreviews = new Map();
  const liveRewriteResults = new Set();
  const completedMoves = new Set();
  let busy = false;
  let restored = false;
  let generation = 0;
  let knownVisibleRevision = 0;
  let pendingOutcome = false;
  let pendingText = "";
  let voiceState = "idle";
  const transientStates = new Map();
  const resultEvents = new Map();
  const eventWrites = new Map();
  const unconfirmedEvents = new Set();
  let hintTimer;
  let restoreVersion = 0;
  let requestResultId = "";
  const newResultId = (prefix) => `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  const voiceSessionId = newResultId("voice");
  let voiceToken = 0;
  let recorder = null;
  let stream = null;
  let chunks = [];
  const reportedAudioTasks = new Map();
  let audioRefreshPending = false;
  function audioReply(taskId, article) {
    const previous = reportedAudioTasks.get(taskId);
    if (previous?.isConnected && previous !== article) {
      article?.remove();
      return previous;
    }
    article.dataset.audioTaskId = taskId;
    reportedAudioTasks.set(taskId, article);
    return article;
  }
  window.addEventListener("task-center:updated", (event) => {
    if (busy) { audioRefreshPending = true; return; }
    for (const task of event.detail || []) {
      if (task.source_type !== "local_audio" || task.conversation_id !== conversationId ||
          !["queued", "running", "completed", "failed", "interrupted"].includes(task.status)) continue;
      const saved = task.status === "completed" && task.note_status === "active" && /^[A-Za-z0-9_-]+$/.test(task.current_note_id || "");
      const text = saved ? "笔记已成功保存！" : task.status === "completed"
        ? "笔记结果暂不可用，请在任务中心查看。" : task.feedback || task.error?.message || "音频任务状态暂不可确认，请在任务中心查看。";
      let article = reportedAudioTasks.get(task.id);
      if (!article?.isConnected) article = audioReply(task.id, appendMessage("assistant", text));
      if (article.dataset.audioTaskStatus === task.status && article.dataset.audioTaskFeedback === text) continue;
      replaceThinkingMessage(article, text, saved ? [{ type: "note", label: "打开新笔记", href: `/api/voice-agent/resources/note/${task.current_note_id}` }] : []);
      article.dataset.audioTaskStatus = task.status;
      article.dataset.audioTaskFeedback = text;
    }
  });
  let voiceRequest = null;
  let recordingTimer = null;
  let durationTimer;

  function showRecordingDuration(startedAt) {
    const elapsedSeconds = Math.floor((Date.now() - startedAt) / 1000);
    const minutes = String(Math.floor(elapsedSeconds / 60)).padStart(2, "0");
    const seconds = String(elapsedSeconds % 60).padStart(2, "0");
    voiceDuration.textContent = `${minutes}:${seconds}`;
    durationTimer = setTimeout(() => showRecordingDuration(startedAt), 1000);
  }

  function setVoiceState(state) {
    const changed = state !== voiceState;
    voiceState = state;
    const recording = state === "recording";
    const idle = state === "idle";
    const label = { requesting: "正在请求麦克风权限…", recording: "录音中", transcribing: "正在转写…" }[state];
    recordButton.disabled = busy || (!idle && !recording);
    recordButton.dataset.state = state;
    recordButton.setAttribute("aria-label", recording ? "停止录音" : label || "开始录音");
    recordButton.title = recording ? "停止录音" : label || "语音输入";
    voiceRow.hidden = idle;
    voiceRow.dataset.state = state;
    if (changed) {
      voiceStatus.textContent = label || "";
      voiceDuration.hidden = !recording;
      clearTimeout(durationTimer);
      if (recording) showRecordingDuration(Date.now());
    }
    sendButton.disabled = busy || state !== "idle";
    newButton.disabled = busy || state !== "idle";
  }

  function releaseStream() {
    if (recordingTimer) clearTimeout(recordingTimer);
    recordingTimer = null;
    stream?.getTracks().forEach((track) => track.stop());
    stream = null;
  }

  function cancelRecording(message = "已取消录音。") {
    if (voiceState === "idle") return;
    const resultId = `${voiceSessionId}-${voiceToken}`;
    voiceToken += 1;
    voiceRequest?.abort();
    voiceRequest = null;
    if (recorder?.state === "recording") recorder.stop();
    recorder = null;
    chunks = [];
    releaseStream();
    setVoiceState("idle");
    recordResult(resultId, message);
  }

  function showStatus(text, kind = "info", owner = "hint") {
    if (owner === "hint") {
      clearTimeout(hintTimer);
      if (text) hintTimer = setTimeout(() => showStatus(""), 6000);
    }
    if (text) transientStates.set(owner, { text, kind });
    else transientStates.delete(owner);
    status.replaceChildren();
    for (const state of transientStates.values()) {
      const line = document.createElement("div");
      line.textContent = state.text;
      line.dataset.kind = state.kind;
      status.append(line);
    }
    status.hidden = !transientStates.size;
  }

  function renderResult(event, verified = false) {
    let article = [...messages.querySelectorAll('[data-event-id]')].find(node => node.dataset.eventId === event.event_id);
    const card = event.action_id && [...messages.querySelectorAll('[data-action-id]')].find(node => node.dataset.actionId === event.action_id);
    const preview = event.event_id.startsWith("rewrite-") && rewritePreviews.get(event.event_id.slice(8));
    const target = card || preview?.container;
    if (target) {
      article?.remove();
      if (verified && event.uncertain && event.content) {
        recordResult(event.event_id, "", event.action_id);
        return;
      }
      if (["succeeded", "cancelled", "expired", "failed"].includes(target.dataset.actionStatus) || !event.content) return;
      let feedback = target.querySelector('.agent-panel__action-state');
      if (!feedback) {
        feedback = document.createElement("p");
        feedback.className = "agent-panel__action-state";
        feedback.setAttribute("role", "status");
        target.append(feedback);
        if (preview) preview.feedback = feedback;
      }
      feedback.textContent = event.content;
      return;
    }
    if (!event.content) { article?.remove(); return; }
    if (!article) {
      article = appendMessage("operation", event.content);
      article.dataset.eventId = event.event_id;
    } else article.querySelector('.agent-panel__message-content').textContent = event.content;
  }

  function recordResult(id, text, actionId = null, uncertain = false) {
    const payload = { event_id: id, content: text.slice(0, 4000), ...(actionId ? { action_id: actionId } : {}), ...(uncertain ? { uncertain: true, ...(!actionId ? { query_revision: knownVisibleRevision } : {}) } : {}) };
    const event = { role: "operation", ...payload };
    resultEvents.set(id, event);
    unconfirmedEvents.add(id);
    renderResult(event);
    const scope = requestScope();
    if (!scope.conversationId) return; // Establishment/auth failures remain readable on this page.
    const previous = eventWrites.get(id) || Promise.resolve();
    const write = previous.catch(() => {}).then(async () => {
      if (!isCurrentScope(scope)) return;
      try {
        const { response, result } = await auxiliaryRequest(`/api/voice-agent/conversations/${encodeURIComponent(scope.conversationId)}/events`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        if (isCurrentScope(scope) && response.ok && result?.success && resultEvents.get(id) === event) unconfirmedEvents.delete(id);
      } catch (_) { /* Keep the receipt locally when the connection itself failed. */ }
    });
    eventWrites.set(id, write);
    void write.finally(() => { if (eventWrites.get(id) === write) eventWrites.delete(id); });
  }

  function canNavigateAway() {
    if (window.lectureMateAgentCanNavigate?.() !== false) return true;
    showStatus("当前有未保存的编辑，请先保存笔记后再打开其他页面。", "error");
    return false;
  }

  async function readResponse(response) {
    try {
      const result = await response.json();
      return result && typeof result === "object" ? result : null;
    } catch (_) {
      return null;
    }
  }

  const requestScope = () => ({ conversationId, generation });
  const isCurrentScope = (scope) => scope.generation === generation && scope.conversationId === conversationId;
  async function auxiliaryRequest(url, options = {}) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    try {
      const response = await fetch(url, { ...options, signal: controller.signal });
      return { response, result: await readResponse(response) };
    } finally {
      clearTimeout(timeout);
    }
  }

  function setBusy(value) {
    busy = value;
    input.disabled = value;
    messages.setAttribute("aria-busy", String(value));
    setVoiceState(voiceState);
    sendButton.setAttribute("aria-label", value ? "正在查询" : "发送");
  }

  function resizeInput() {
    input.style.height = "auto";
    const style = getComputedStyle(input);
    const lineHeight = Number.parseFloat(style.lineHeight) || 24;
    const verticalExtras = Number.parseFloat(style.paddingTop) + Number.parseFloat(style.paddingBottom) +
      Number.parseFloat(style.borderTopWidth) + Number.parseFloat(style.borderBottomWidth);
    const maxHeight = lineHeight * 5 + verticalExtras;
    input.style.height = `${Math.min(input.scrollHeight, maxHeight)}px`;
    input.style.overflowY = input.scrollHeight > maxHeight ? "auto" : "hidden";
  }

  function updateModalState() {
    const modal = !desktopViewport.matches;
    backdrop.hidden = panel.hidden || !modal;
    panel.setAttribute("aria-modal", String(modal));
    if (modal && !panel.hidden && !panel.contains(document.activeElement)) {
      (busy || voiceState !== "idle" ? closeButton : input).focus();
    }
  }

  function open() {
    panel.hidden = false;
    updateModalState();
    document.body.classList.add("agent-panel-open");
    openButton.setAttribute("aria-expanded", "true");
    input.focus();
    if (conversationId && (!restored || pendingOutcome)) restoreConversation();
    else if (conversationId) restoreActions();
  }

  function rememberAction(action) {
    if (!actionIds.includes(action.action_id)) actionIds.push(action.action_id);
    sessionStorage.setItem(actionStorageKey, JSON.stringify(actionIds));
    renderAction(action);
  }

  function renderAction(action) {
    if (action?.type === "save_note_result" && action.mode === rewritePreviews.get(action.result_id)?.mode && rewritePreviews.has(action.result_id)) {
      updateRewriteAction(rewritePreviews.get(action.result_id), action);
      return;
    }
    if (!action || typeof action.action_id !== "string") return;
    welcome.hidden = true;
    const existing = [...messages.querySelectorAll("[data-action-id]")].find((element) => element.dataset.actionId === action.action_id);
    const card = existing || document.createElement("article");
    card.className = "agent-panel__action-card";
    card.dataset.actionId = action.action_id;
    card.dataset.actionStatus = action.status;
    if (action.type === "save_note_result") card.dataset.noteId = action.target;
    card.replaceChildren();
    const presentation = action.presentation;
    if (action.status === "pending") {
      const title = document.createElement("strong");
      title.textContent = presentation.title;
      const description = document.createElement("p");
      description.textContent = presentation.description;
      card.append(title, description);
    }
    if (action.status === "pending" && action.type === "save_note_result" && typeof action.preview === "string") {
      const preview = document.createElement("pre");
      preview.textContent = action.preview;
      preview.style.whiteSpace = "pre-wrap";
      preview.style.overflowWrap = "anywhere";
      card.append(preview);
    }
    const state = document.createElement("p");
    state.className = "agent-panel__action-state";
    state.setAttribute("role", "status");
    state.textContent = presentation.message;
    card.append(state);
    if (action.status === "succeeded" && action.result) {
      if (["save_note_result"].includes(action.type) && !completedMoves.has(action.action_id)) {
        completedMoves.add(action.action_id);
        window.dispatchEvent(new CustomEvent("agent-note-saved", { detail: { noteId: action.result.note_id } }));
      }
      if (action.type === "move_note_to_folder" && !completedMoves.has(action.action_id)) {
        completedMoves.add(action.action_id);
        window.dispatchEvent(new CustomEvent("agent-note-moved", { detail: { noteId: action.result.note_id } }));
      }
      if (action.type === "delete_look_note" && !completedMoves.has(action.action_id)) {
        completedMoves.add(action.action_id);
        window.dispatchEvent(new CustomEvent("agent-note-deleted", { detail: { noteId: action.result.note_id } }));
      }
    }
    const rewrite = action.type === "save_note_result" && ["rewrite", "edit", "explain"].includes(action.operation) &&
      ["replace", "insert", "append"].includes(action.mode);
    if (action.status === "pending" && rewrite && !liveRewriteResults.has(action.result_id)) {
      state.textContent = "请重新生成改写预览后应用。";
    }
    if (action.status === "pending" && (!rewrite || liveRewriteResults.has(action.result_id))) {
      const controls = document.createElement("div");
      controls.className = "agent-panel__action-controls";
      for (const [label, operation] of [[rewrite ? "应用" : (["process_lecture", "reprocess_lecture"].includes(action.type) ? "确认开始处理" : "确认"), "confirm"], ["取消", "cancel"]]) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = label;
        button.disabled = actionBusy.has(action.action_id);
        button.addEventListener("click", () => submitAction(action.action_id, operation));
        controls.append(button);
      }
      card.append(controls);
    }
    if (!existing) {
      const owner = [...messages.querySelectorAll('[data-edit-result-ids]')].find(
        element => JSON.parse(element.dataset.editResultIds).includes(action.result_id));
      (owner || messages).append(card);
    }
    const feedback = resultEvents.get(`action-${action.action_id}`);
    if (feedback) renderResult(feedback, true);
    const rewriteFeedback = action.type === "save_note_result" && resultEvents.get(`rewrite-${action.result_id}`);
    if (rewriteFeedback?.content && rewriteFeedback.action_id !== action.action_id) {
      recordResult(rewriteFeedback.event_id, rewriteFeedback.content, action.action_id);
    }
  }

  function updateRewriteAction(preview, action) {
    preview.container.dataset.actionStatus = action.status;
    const succeeded = action.status === "succeeded";
    preview.button.textContent = succeeded ? "已应用" : action.status === "pending" ? "应用" : "不可应用";
    preview.button.disabled = action.status !== "pending" || preview.busy;
    preview.cancel.disabled = action.status !== "pending" || preview.busy;
    if (action.action_id) {
      preview.container.dataset.actionId = action.action_id;
      preview.actionId = action.action_id;
    }
    preview.content.hidden = succeeded || action.status === "cancelled";
    if (!preview.feedback) {
      preview.feedback = document.createElement("p");
      preview.feedback.className = "agent-panel__action-state";
      preview.feedback.setAttribute("role", "status");
      preview.container.append(preview.feedback);
    }
    preview.feedback.textContent = action.presentation.message;
    const event = action.action_id && resultEvents.get(`action-${action.action_id}`);
    if (event) renderResult(event, true);
    const rewriteEvent = resultEvents.get(`rewrite-${preview.container.dataset.rewriteResultId}`);
    if (rewriteEvent) renderResult(rewriteEvent);
    if (succeeded && !completedMoves.has(action.action_id)) {
      completedMoves.add(action.action_id);
      window.dispatchEvent(new CustomEvent("agent-note-saved", { detail: { noteId: action.result.note_id } }));
    }
  }

  function renderRewritePreviews(previews, article, actions = []) {
    for (const item of previews || []) {
      if (typeof item.result_id !== "string" || typeof item.text !== "string") continue;
      const explicitSave = actions.find(action => action.result_id === item.result_id && ["replace", "insert", "append"].includes(action.mode));
      const mode = explicitSave?.mode || item.edit_mode || "replace";
      if (!["replace", "insert", "append"].includes(mode)) continue;
      const sourceText = mode === "replace" ? item.source_text : "";
      liveRewriteResults.add(item.result_id);
      const container = previews.length === 1 ? article : document.createElement("section");
      container.dataset.rewriteResultId = item.result_id;
      container.dataset.noteId = item.note_id;
      container.dataset.editMode = mode;
      const content = previews.length === 1 ? article.querySelector(".agent-panel__message-content") : container;
      // Invalidate any pending renderer for the conversational answer before
      // replacing it with the canonical target preview.
      content._replyText = null;
      content.replaceChildren();
      if (item.note_title) {
        const title = document.createElement("strong");
        title.textContent = `目标笔记：《${item.note_title}》`;
        content.append(title);
      }
      if (item.target_label || explicitSave) {
        const label = document.createElement("p");
        label.textContent = explicitSave ? explicitSave.presentation.description : item.edit_mode
          ? `编辑操作：${{ replace: "替换", insert: "插入", append: "追加" }[mode]}；目标位置：${item.target_label}`
          : `改写范围：${item.target_label}`;
        content.append(label);
      }
      if (window.LectureMateRewriteDiff && typeof sourceText === 'string') {
        window.LectureMateRewriteDiff.mount(content, sourceText, item.text);
      } else {
        for (const [label, value] of [['原始内容', sourceText], ['改写后的内容', item.text]]) {
          if (typeof value !== 'string') continue;
          const title = document.createElement('p'); title.textContent = label;
          const text = document.createElement('pre'); text.textContent = value;
          text.className = 'agent-rewrite-diff__text';
          content.append(title, text);
        }
      }
      if (previews.length > 1) article.append(container);
      const controls = document.createElement("div");
      controls.className = "agent-panel__action-controls";
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = "应用";
      controls.append(button);
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.textContent = "取消";
      controls.append(cancel);
      container.append(controls);
      const preview = { button, cancel, content, container, conversationId, noteId: item.note_id, mode, busy: false, checkOnly: false };
      rewritePreviews.set(item.result_id, preview);
      button.addEventListener("click", () => {
        if (explicitSave) { void submitAction(preview.actionId, "confirm"); return; }
        void applyRewrite(item.result_id, preview);
      });
      cancel.addEventListener("click", () => {
        if (preview.busy || button.disabled) return;
        if (preview.actionId) { void submitAction(preview.actionId, "cancel"); return; }
        updateRewriteAction(preview, { status: "cancelled", presentation: { message: "已取消编辑，笔记未修改。" } });
        recordResult(`rewrite-${item.result_id}`, "已取消编辑，笔记未修改。");
      });
      if (explicitSave) updateRewriteAction(preview, explicitSave);
    }
  }

  async function applyRewrite(resultId, preview) {
    if (preview.busy || preview.button.disabled || preview.conversationId !== conversationId || !actionCsrf) return;
    if (window.lectureMateAgentCanApplyNote && !window.lectureMateAgentCanApplyNote(preview.noteId)) {
      showStatus("当前有未保存的编辑，请先保存或重新加载笔记后再应用。", "error");
      return;
    }
    preview.busy = true;
    preview.button.disabled = true;
    preview.cancel.disabled = true;
    preview.button.textContent = "应用中...";
    const currentId = conversationId;
    const scope = requestScope();
    const active = () => isCurrentScope(scope) && rewritePreviews.get(resultId) === preview;
    if (preview.feedback) preview.feedback.textContent = "正在应用改写...";
    try {
      if (!preview.checkOnly) {
        const { response, result } = await auxiliaryRequest(`/api/voice-agent/note-results/${encodeURIComponent(resultId)}/apply`, {
          method: "POST", headers: { "X-Agent-Conversation-ID": currentId, "X-Agent-CSRF": actionCsrf },
        });
        if (!active()) return;
        if (response.ok && result?.success) {
          preview.busy = false;
          rememberAction(result.data);
          if (resultEvents.has(`rewrite-${resultId}`)) recordResult(`rewrite-${resultId}`, "");
          return;
        }
        recordResult(`rewrite-${resultId}`, result?.message || "应用失败，请重试。");
        if ([400, 401, 403, 404, 409, 410].includes(response.status)) {
          preview.button.textContent = "不可应用";
          return;
        }
      }
      // Reconcile a failed/lost response before allowing a retry. The server
      // reuses the result's action, including an already successful write.
      preview.checkOnly = true;
      const { response, result } = await auxiliaryRequest(`/api/voice-agent/conversations/${encodeURIComponent(currentId)}`);
      if (!active()) return;
      if (!response.ok || !result?.success) throw new Error("status unavailable");
      actionCsrf = result.data.action_csrf || actionCsrf;
      const action = (result.data.actions || []).find(action => action.result_id === resultId && action.mode === preview.mode);
      preview.busy = false;
      preview.checkOnly = false;
      if (action) {
        const event = resultEvents.get(`rewrite-${resultId}`);
        if (event?.content) recordResult(event.event_id, event.content, action.action_id);
        updateRewriteAction(preview, action);
        if (["succeeded", "cancelled"].includes(action.status) && resultEvents.has(`rewrite-${resultId}`)) recordResult(`rewrite-${resultId}`, "");
      } else {
        preview.button.disabled = false;
        preview.cancel.disabled = false;
        preview.button.textContent = "应用";
      }
    } catch (_) {
      if (active()) {
        preview.checkOnly = true;
        preview.button.disabled = false;
        preview.cancel.disabled = true;
        preview.button.textContent = "查看状态";
        recordResult(`rewrite-${resultId}`, "应用结果暂时无法确认，请查看状态后重试。");
      }
    } finally {
      preview.busy = false;
    }
  }

  async function restoreActions() {
    if (!conversationId) return;
    const scope = requestScope();
    const headers = { "X-Agent-Conversation-ID": scope.conversationId };
    for (const id of [...actionIds]) {
      if (!isCurrentScope(scope)) return;
      const version = nextActionRequest(id);
      try {
        const { response, result } = await auxiliaryRequest(`/api/voice-agent/actions/${encodeURIComponent(id)}`, { headers });
        if (!isCurrentScope(scope)) return;
        if (actionRequestVersions.get(id) !== version || actionBusy.has(id)) continue;
        if (!response.ok || !result?.success) throw new Error("action unavailable");
        actionCsrf = result.data.action_csrf;
        renderAction(result.data.action);
      } catch (_) {
        if (isCurrentScope(scope) && actionRequestVersions.get(id) === version && !actionBusy.has(id)) {
          recordResult(`action-${id}`, "操作状态暂不可用，请稍后重新打开面板。", id, true);
        }
      }
    }
  }

  function restoreConversationSnapshot(data) {
    const localEvents = [...resultEvents.values()].filter(event => unconfirmedEvents.has(event.event_id));
    resultEvents.clear();
    for (const event of localEvents) resultEvents.set(event.event_id, event);
    rewritePreviews.clear();
    liveRewriteResults.clear();
    messages.replaceChildren(welcome);
    welcome.hidden = false;
    if (data.visible_truncated) {
      const notice = document.createElement("p");
      notice.className = "agent-panel__history-notice";
      notice.setAttribute("role", "status");
      notice.textContent = "更早的对话已省略，当前显示最近的消息。";
      messages.append(notice);
    }
    for (const message of data.messages) {
      if (message.role === "operation" && typeof message.event_id === "string") {
        if (!resultEvents.has(message.event_id)) resultEvents.set(message.event_id, message);
        renderResult(resultEvents.get(message.event_id));
      }
      if (["user", "assistant"].includes(message.role) && typeof message.content === "string") {
        let article = appendMessage(message.role, message.content, message.links || []);
        if (message.edit_result_ids?.length) article.dataset.editResultIds = JSON.stringify(message.edit_result_ids);
        if (message.role === "assistant" && message.audio_task_id) {
          article = audioReply(message.audio_task_id, article);
          replaceThinkingMessage(article, message.content, message.links || []);
        }
      }
    }
    actionCsrf = data.action_csrf || "";
    actionIds = [];
    sessionStorage.removeItem(actionStorageKey);
    for (const action of data.actions || []) rememberAction(action);
    let unresolvedQuery = null;
    for (const event of resultEvents.values()) {
      if (event.uncertain && !event.action_id && Number.isInteger(event.query_revision)) {
        requestResultId = event.event_id;
        if (!data.processing && data.visible_revision > event.query_revision) {
          recordResult(event.event_id, "已恢复服务端回复，请核对结果；没有重复提交。");
          if (unresolvedQuery === null) unresolvedQuery = false;
        } else unresolvedQuery = true;
      }
      renderResult(resultEvents.get(event.event_id));
    }
    if (unresolvedQuery !== null) pendingOutcome = unresolvedQuery;
    window.dispatchEvent(new CustomEvent("agent-note-moved"));
    window.TaskCenter?.refresh();
  }

  async function submitAction(id, operation) {
    if (actionBusy.has(id) || !conversationId || !actionCsrf) return;
    const card = [...messages.querySelectorAll("[data-action-id]")].find((element) => element.dataset.actionId === id);
    if (operation === "confirm" && card?.dataset.noteId && window.lectureMateAgentCanApplyNote &&
        !window.lectureMateAgentCanApplyNote(card.dataset.noteId)) {
      showStatus("当前有未保存的编辑，请先保存或重新加载笔记后再应用。", "error");
      return;
    }
    actionBusy.add(id);
    nextActionRequest(id);
    const scope = requestScope();
    card?.querySelectorAll("button").forEach((button) => { button.disabled = true; });
    const feedback = card?.querySelector('.agent-panel__action-state');
    if (feedback) feedback.textContent = operation === "confirm" ? "正在检查并执行操作..." : "正在取消操作...";
    try {
      const { response, result } = await auxiliaryRequest(`/api/voice-agent/actions/${encodeURIComponent(id)}/${operation}`, {
        method: "POST", headers: { "X-Agent-Conversation-ID": scope.conversationId, "X-Agent-CSRF": actionCsrf },
      });
      if (!isCurrentScope(scope)) return;
      if (!response.ok || !result?.success) recordResult(`action-${id}`, result?.message || "暂时无法确认操作结果，请稍后查看。", id);
      else {
        renderAction(result.data);
      }
    } catch (_) {
      if (isCurrentScope(scope)) recordResult(`action-${id}`, "网络中断或请求超时，无法判断操作是否生效；请勿重复提交，先查看状态。", id, true);
    } finally {
      if (isCurrentScope(scope)) nextActionRequest(id);
      actionBusy.delete(id);
      if (isCurrentScope(scope)) await restoreActions();
    }
  }

  async function restoreConversation() {
    const version = ++restoreVersion;
    const currentId = conversationId;
    const scope = requestScope();
    showStatus("正在恢复当前对话...", "info", "restore");
    try {
      const { response, result } = await auxiliaryRequest(`/api/voice-agent/conversations/${encodeURIComponent(currentId)}`);
      if (!isCurrentScope(scope) || version !== restoreVersion) return;
      if (restored && !pendingOutcome) return;
      if (!response.ok || !result?.success || !Array.isArray(result.data?.messages)) {
        if (response.status === 404) {
          if (!actionIds.length) {
            conversationId = null;
            sessionStorage.removeItem(storageKey);
          } else void restoreActions();
          pendingOutcome = false;
          showStatus("对话已过期或不可用，请开始新对话。", "error");
        } else showStatus("恢复对话失败，请稍后重试。", "error");
        return;
      }
      restoreConversationSnapshot(result.data);
      restored = true;
      if (result.data.processing) {
        knownVisibleRevision = result.data.visible_revision;
        pendingOutcome = true;
        showStatus("上一条请求仍在处理中，请稍后查看结果，勿重复发送。", "info");
      } else if (pendingOutcome) {
        showStatus("上一条请求可能已完成，请先确认结果，勿直接重发。", "info");
      } else {
        knownVisibleRevision = result.data.visible_revision;
        showStatus("");
      }
    } catch (_) {
      if (isCurrentScope(scope) && version === restoreVersion) showStatus("恢复对话失败，请稍后重试。", "error");
    } finally {
      if (scope.generation === generation && version === restoreVersion) showStatus("", "info", "restore");
    }
  }

  function close() {
    cancelRecording();
    transientStates.clear();
    showStatus("");
    panel.hidden = true;
    backdrop.hidden = true;
    document.body.classList.remove("agent-panel-open");
    openButton.setAttribute("aria-expanded", "false");
    openButton.focus({ preventScroll: true });
  }

  function appendMessage(role, text, links = [], { thinking = false } = {}) {
    const follow = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 100;
    welcome.hidden = true;
    const article = document.createElement("article");
    article.className = `agent-panel__message agent-panel__message--${role}`;
    const content = document.createElement("div");
    content.className = "agent-panel__message-content";
    content.textContent = text;
    if (role === "assistant" || role === "operation") {
      const label = document.createElement("span");
      label.className = "agent-panel__message-label";
      label.textContent = role === "operation" ? "操作结果" : "学习助手";
      article.append(label);
    }
    if (thinking) {
      article.classList.add("agent-panel__message--thinking");
      content.classList.add("agent-panel__message-content--thinking");
    }
    article.append(content);
    if (role === "assistant" && links.length) appendMessageResources(article, links);
    messages.append(article);
    if (follow) messages.scrollTop = messages.scrollHeight;
    if (role === "assistant" && !thinking) renderReply(content, text, follow, messages.scrollTop);
    return article;
  }

  function appendMessageResources(article, links) {
    if (links.length) {
      const resources = document.createElement("div");
      resources.className = "agent-panel__resources";
      for (const item of links) {
        if (!item || !["note", "course"].includes(item.type) || !item.href?.startsWith(`/api/voice-agent/resources/${item.type}/`)) continue;
        const anchor = document.createElement("a");
        anchor.href = item.href;
        anchor.textContent = `${item.type === "note" ? "笔记" : "课程"} · ${item.label}`;
        resources.append(anchor);
      }
      article.append(resources);
    }
  }

  function replaceThinkingMessage(article, text, links = []) {
    const follow = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 100;
    const content = article.querySelector(".agent-panel__message-content");
    article.classList.remove("agent-panel__message--thinking");
    content.classList.remove("agent-panel__message-content--thinking");
    content.textContent = text;
    article.querySelector(".agent-panel__resources")?.remove();
    appendMessageResources(article, links);
    if (follow) messages.scrollTop = messages.scrollHeight;
    renderReply(content, text, follow, messages.scrollTop);
  }

  function renderReply(element, text, follow, positionAfterAppend) {
    const renderGeneration = generation;
    element._replyText = text;
    window.LectureMateMarkdownMath.render(element, text, {
      forbidLinks: true, isCurrent: () => renderGeneration === generation && element.isConnected && element._replyText === text,
    }).then(() => {
      if (renderGeneration === generation && element.isConnected && follow && messages.scrollTop >= positionAfterAppend - 80) messages.scrollTop = messages.scrollHeight;
    });
  }

  async function newConversation() {
    if (busy || voiceState !== "idle") return;
    generation += 1;
    resultEvents.clear();
    unconfirmedEvents.clear();
    transientStates.clear();
    requestResultId = "";
    const oldId = conversationId;
    conversationId = null;
    restored = true;
    pendingOutcome = false;
    pendingText = "";
    actionIds = [];
    actionRequestVersions.clear();
    rewritePreviews.clear();
    liveRewriteResults.clear();
    reportedAudioTasks.clear();
    completedMoves.clear();
    actionCsrf = "";
    sessionStorage.removeItem(actionStorageKey);
    knownVisibleRevision = 0;
    sessionStorage.removeItem(storageKey);
    messages.replaceChildren(welcome);
    welcome.hidden = false;
    input.value = "";
    showStatus("");
    input.focus();
    if (oldId) {
      const scope = requestScope();
      try {
        const { response } = await auxiliaryRequest(`/api/voice-agent/conversations/${encodeURIComponent(oldId)}`, { method: "DELETE" });
        if (!response.ok && isCurrentScope(scope)) showStatus("旧对话未能删除，已从当前标签页断开。", "error");
      } catch (_) {
        if (isCurrentScope(scope)) showStatus("旧对话未能删除，已从当前标签页断开。", "error");
      }
    }
  }

  async function reconcilePending() {
    const scope = requestScope();
    try {
      const { response, result } = await auxiliaryRequest(`/api/voice-agent/conversations/${encodeURIComponent(scope.conversationId)}`);
      if (!isCurrentScope(scope)) return false;
      if (response.status === 404) {
        conversationId = null;
        sessionStorage.removeItem(storageKey);
        pendingOutcome = false;
        showStatus("对话已过期，请确认输入后重新发送以开始新对话。", "error");
        return false;
      }
      if (!response.ok || !result?.success || !Array.isArray(result.data?.messages)) {
        showStatus("无法确认上一条请求的结果，请稍后重试，勿重复发送。", "error");
        return false;
      }
      if (result.data.processing) {
        showStatus("上一条请求仍在处理中，请稍后查看结果，勿重复发送。", "info");
        return false;
      }
      const history = result.data.messages.filter(message => ["user", "assistant"].includes(message.role));
      if (result.data.visible_revision > knownVisibleRevision) {
        restoreConversationSnapshot(result.data);
        knownVisibleRevision = result.data.visible_revision;
        if (history.at(-2)?.content === pendingText && input.value.trim() === pendingText) input.value = "";
        pendingOutcome = false;
        pendingText = "";
        if (requestResultId) recordResult(requestResultId, "上一条请求已完成，已从服务端恢复回复；没有重复提交。");
        showStatus("");
        return false;
      }
      const hasNewAction = (result.data.actions || []).some((action) => !actionIds.includes(action.action_id));
      if (hasNewAction) {
        restoreConversationSnapshot(result.data);
        knownVisibleRevision = result.data.visible_revision;
        if (input.value.trim() === pendingText) input.value = "";
        pendingOutcome = false;
        pendingText = "";
        if (requestResultId) recordResult(requestResultId, "已恢复已有操作提案；没有重复提交。");
        showStatus("");
        return false;
      }
      pendingOutcome = false;
      pendingText = "";
      recordResult(requestResultId || newResultId("request"), "未发现上一条请求结果；请确认后再次点击发送以重试，不会自动重发。");
      return false;
    } catch (_) {
      if (isCurrentScope(scope)) showStatus("无法确认上一条请求的结果，请稍后重试，勿重复发送。", "error");
      return false;
    }
  }

  async function ensureConversation() {
    if (conversationId && !restored) await restoreConversation();
    if (conversationId && restored) return conversationId;
    const scope = requestScope();
    const { response: created, result } = await auxiliaryRequest("/api/voice-agent/conversations", { method: "POST" });
    if (!isCurrentScope(scope)) return null;
    if (!created.ok || !result?.success || typeof result.data?.conversation_id !== "string") {
      throw new Error("无法建立对话，请检查登录状态后重试。");
    }
    conversationId = result.data.conversation_id;
    sessionStorage.setItem(storageKey, conversationId);
    restored = true;
    knownVisibleRevision = 0;
    return conversationId;
  }

  async function submit(event) {
    event.preventDefault();
    if (busy || voiceState !== "idle" || !input.value.trim()) return;
    const text = input.value.trim();
    const submissionGeneration = generation;
    const resultId = newResultId("request");
    setBusy(true);
    let timeout;
    let pendingMessage;
    let pendingAssistant;
    let completed = false;
    try {
      if (conversationId && !restored) {
        await restoreConversation();
        if (!restored) return;
      }
      if (pendingOutcome && !await reconcilePending()) return;
      if (!await ensureConversation() || submissionGeneration !== generation) return;
      const scope = requestScope();
      requestResultId = resultId;
      input.value = "";
      resizeInput();
      pendingMessage = appendMessage("user", text);
      showStatus("");
      pendingAssistant = appendMessage("assistant", "思考中...", [], { thinking: true });
      const controller = new AbortController();
      timeout = setTimeout(() => controller.abort(), 90000);
      try {
        const response = await fetch("/api/voice-agent/query", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text, conversation_id: scope.conversationId,
            note_context: window.lectureMateAgentNoteContext?.() || null,
            page_context: window.lectureMateAgentPageContext?.() || { page_type: document.body.dataset.page || "unknown" } }), signal: controller.signal,
        });
        const result = await readResponse(response);
        if (!isCurrentScope(scope)) return;
        if (!response.ok || !result?.success || typeof result.data?.answer !== "string") {
          const contextLimit = result?.data?.code === "CONTEXT_LIMIT";
          // The server rejected these before reading or saving anything, so a
          // retry cannot duplicate a page or an action; skip the reconcile round.
          const retrySafe = ["LOOK_TIMEOUT", "LOOK_REQUEST_FAILED", "LOOK_AUTH_REQUIRED"].includes(result?.data?.code);
          pendingOutcome = !contextLimit && !retrySafe && ((response.status === 409 && result?.data?.code === "CONVERSATION_BUSY") ||
            response.status >= 500 || response.ok);
          pendingText = pendingOutcome ? text : "";
          if (contextLimit) {
            recordResult(resultId, "当前对话内容过长，请新建对话后继续。");
          } else if (response.status === 404 && !["NOTE_CONTEXT_INVALID", "PAGE_CONTEXT_INVALID"].includes(result?.data?.code)) {
            conversationId = null;
            sessionStorage.removeItem(storageKey);
            pendingOutcome = false;
            recordResult(resultId, "对话已过期，请确认输入后重新发送以开始新对话。");
          } else if (response.status === 401) {
            recordResult(resultId, "登录已失效，请重新登录后发送。");
          } else {
            recordResult(resultId, result?.message || "抱歉，这次操作没有成功，请稍后再试。", null, pendingOutcome);
          }
          return;
        }
        pendingOutcome = false;
        pendingText = "";
        knownVisibleRevision = result.data.visible_revision;
        const audioTask = result.data.audio_tasks?.[result.data.audio_tasks.length - 1];
        if (audioTask) {
          pendingAssistant = audioReply(audioTask.task_id, pendingAssistant);
          pendingAssistant.dataset.audioTaskStatus = audioTask.status;
          pendingAssistant.dataset.audioTaskFeedback = result.data.answer;
        }
        replaceThinkingMessage(pendingAssistant, result.data.answer, result.data.links || []);
        actionCsrf = result.data.action_csrf || actionCsrf;
        renderRewritePreviews(result.data.rewrite_previews, pendingAssistant, result.data.actions);
        completed = true;
        if (audioTask) audioRefreshPending = true;
        for (const action of result.data.actions || []) rememberAction(action);
        if (result.data.notes_changed) window.dispatchEvent(new CustomEvent("agent-note-moved"));
        showStatus("");
        if (result.data.actions?.length) void restoreActions();
        const navigation = result.data.navigation;
        const noteId = navigation?.note_id;
        if (navigation?.type === "note" && typeof noteId === "string" &&
            noteId.length >= 1 && noteId.length <= 128 && !/[^A-Za-z0-9_-]/.test(noteId) &&
            navigation.href === `/api/voice-agent/resources/note/${noteId}`) {
          if (!canNavigateAway()) return;
          sessionStorage.setItem(navigationStorageKey, conversationId);
          window.location.assign(navigation.href);
        }
      } catch (error) {
        if (!isCurrentScope(scope)) return;
        pendingOutcome = true;
        pendingText = text;
        recordResult(resultId, error.name === "AbortError" ?
          "请求超时，服务端可能仍在处理。请稍后确认结果，勿立即重发。" :
          "网络中断，无法确认请求结果。请稍后确认，勿立即重发。", null, true);
      } finally {
        clearTimeout(timeout);
        if (!completed && submissionGeneration === generation) {
          input.value = text;
          resizeInput();
          pendingMessage?.remove();
          pendingAssistant?.remove();
        }
      }
    } catch (_) {
      if (submissionGeneration === generation) recordResult(resultId, "无法连接学习助手，请稍后重试。");
    } finally {
      if (submissionGeneration === generation) {
        setBusy(false);
        if (audioRefreshPending) { audioRefreshPending = false; window.TaskCenter?.refresh(); }
        if (!panel.hidden) input.focus();
      }
    }
  }

  async function transcribe(blob, token) {
    if (!blob.size || blob.size > maxAudioBytes) {
      setVoiceState("idle");
      showStatus(blob.size ? oversizedRecordingMessage : "录音为空，请重新录音。", "error");
      return;
    }
    const extension = blob.type.includes("ogg") ? "ogg" : blob.type.includes("mp4") ? "mp4" : "webm";
    const data = new FormData();
    data.append("audio", blob, `agent-recording.${extension}`);
    const controller = new AbortController();
    voiceRequest = controller;
    const timeout = setTimeout(() => controller.abort(), 300000);
    try {
      const response = await fetch("/api/voice-agent/transcribe", {
        method: "POST", body: data, signal: controller.signal,
      });
      const result = await readResponse(response);
      if (token !== voiceToken) return;
      if (!response.ok || !result?.success) {
        if (response.status === 413) throw new Error(oversizedRecordingMessage);
        throw new Error(response.status === 400 ? result?.message || "录音无效，请重试。" : "语音识别暂不可用，请重试或输入文字。");
      }
      const text = String(result.data?.transcript || "").trim();
      if (!text) throw new Error("识别结果为空，请重新录制");
      input.value = text;
      recordResult(`${voiceSessionId}-${token}`, "识别完成。请检查或编辑文字，然后主动点击发送。");
      input.focus();
    } catch (error) {
      if (token === voiceToken) recordResult(`${voiceSessionId}-${token}`, error.name === "AbortError" ? "语音识别超时，请稍后重试或输入文字。" :
        error instanceof TypeError ? "网络中断，语音识别失败，请稍后重试。" : error.message || "语音识别失败，请重试。");
    } finally {
      clearTimeout(timeout);
      if (token === voiceToken) { voiceRequest = null; setVoiceState("idle"); }
    }
  }

  async function startRecording() {
    if (busy || voiceState !== "idle") return;
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
      showStatus("此浏览器或页面不支持安全的麦克风录音，请使用 HTTPS 或 localhost。", "error");
      return;
    }
    const token = ++voiceToken;
    setVoiceState("requesting");
    try {
      const media = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (token !== voiceToken) { media.getTracks().forEach((track) => track.stop()); return; }
      stream = media;
      const mime = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/ogg", "audio/mp4"]
        .find((type) => MediaRecorder.isTypeSupported(type));
      recorder = mime ? new MediaRecorder(media, { mimeType: mime }) : new MediaRecorder(media);
      chunks = [];
      recorder.ondataavailable = (event) => { if (token === voiceToken && event.data?.size) chunks.push(event.data); };
      recorder.onstop = () => {
        if (token !== voiceToken) return;
        releaseStream();
        const blob = new Blob(chunks, { type: recorder.mimeType || chunks[0]?.type || "audio/webm" });
        chunks = [];
        recorder = null;
        setVoiceState("transcribing");
        transcribe(blob, token);
      };
      recorder.onerror = () => {
        if (token !== voiceToken) return;
        cancelRecording("录音设备发生错误，请重试。");
      };
      recorder.start();
      setVoiceState("recording");
      if (maxAudioSeconds > 0) {
        const stopAfterSeconds = Math.max(0.5, maxAudioSeconds - 5);
        recordingTimer = setTimeout(() => { if (recorder?.state === "recording") recorder.stop(); }, stopAfterSeconds * 1000);
      }
    } catch (error) {
      if (token !== voiceToken) return;
      releaseStream();
      setVoiceState("idle");
      showStatus(error.name === "NotAllowedError" ? "麦克风权限被拒绝，请在浏览器中允许后重试。" : "无法开始录音，请检查麦克风。", "error");
    }
  }

  openButton.addEventListener("click", open);
  panel.addEventListener("click", (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    if (event.target.closest("a[href]") && !canNavigateAway()) event.preventDefault();
  });
  closeButton.addEventListener("click", close);
  backdrop.addEventListener("click", close);
  newButton.addEventListener("click", newConversation);
  form.addEventListener("submit", submit);
  recordButton.addEventListener("click", () => {
    if (voiceState === "recording") {
      if (recorder?.state === "recording") recorder.stop();
    } else startRecording();
  });
  cancelButton.addEventListener("click", () => {
    cancelRecording();
    recordButton.focus();
  });
  window.addEventListener("pagehide", () => cancelRecording());
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      form.requestSubmit();
    }
  });
  input.addEventListener("input", resizeInput);
  desktopViewport.addEventListener?.("change", updateModalState);
  resizeInput();
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !panel.hidden) close();
    if (event.key === "Tab" && !panel.hidden && panel.getAttribute("aria-modal") === "true") {
      const focusable = [...panel.querySelectorAll("a[href], button, textarea, input, select, [tabindex]")]
        .filter(element => !element.disabled && element.tabIndex >= 0 && element.getClientRects().length);
      if (!focusable.length) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (!panel.contains(document.activeElement)) {
        event.preventDefault();
        (event.shiftKey ? last : first).focus();
        return;
      }
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
  });
  const navigationConversationId = sessionStorage.getItem(navigationStorageKey);
  sessionStorage.removeItem(navigationStorageKey);
  if (conversationId && navigationConversationId === conversationId) open();
})();
