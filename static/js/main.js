const page = document.body.dataset.page;
const audioLimits = document.querySelector("[data-audio-max-bytes]")?.dataset;
const MAX_AUDIO_SIZE = Number(audioLimits?.audioMaxBytes);
const MAX_AUDIO_DURATION_SECONDS = Number(audioLimits?.audioMaxSeconds);
const ALLOWED_EXTENSIONS = ["mp3", "wav", "m4a", "webm", "ogg", "mp4", "aac", "flac"];
const SETTINGS_KEY = "voiceNoteSettings";
const DEFAULT_SETTINGS = {
  theme: "light",
  fontFamily: "system",
  fontSize: "medium",
  notesView: "card",
};

let settings = loadSettings();
let currentDetailNote = null;
let currentUser = null;
let folderCache = [];
let notesState = {
  folderId: "",
  sourceType: "",
  keyword: "",
  sortField: "updated_at",
  sortDirection: "desc",
  notes: [],
  uncategorizedCount: 0,
};

function showMessage(element, message, type = "info", duration = 3200) {
  if (!element) return;
  if (element._messageTimer) {
    clearTimeout(element._messageTimer);
  }
  element.textContent = message;
  element.className = `message ${type}`;
  element.hidden = false;
  if (type !== "info" && duration > 0) {
    element._messageTimer = setTimeout(() => hideMessage(element), duration);
  }
}

function hideMessage(element) {
  if (!element) return;
  if (element._messageTimer) {
    clearTimeout(element._messageTimer);
    element._messageTimer = null;
  }
  element.hidden = true;
}

function showAccountMenuStatus(element, message, type = "info", duration = 3200) {
  if (!element) return;
  if (element._messageTimer) clearTimeout(element._messageTimer);
  element.textContent = message;
  element.className = `account-menu-status ${type}`;
  element.hidden = false;
  if (duration > 0) {
    element._messageTimer = setTimeout(() => {
      element.hidden = true;
      element._messageTimer = null;
    }, duration);
  }
}

function setButtonLoading(button, isLoading) {
  if (!button) return;
  button.disabled = isLoading;
  button.classList.toggle("is-loading", isLoading);
  const shouldSwapText = Boolean(button.dataset.idleText || button.dataset.loadingText);
  if (!shouldSwapText) return;
  const idleText = button.dataset.idleText || button.textContent;
  const loadingText = button.dataset.loadingText || idleText;
  button.textContent = isLoading ? loadingText : idleText;
}

const noteRevisions = new Map();

function noteRequestId(url, options = {}) {
  const match = String(url).match(/^\/api\/notes\/([A-Za-z0-9_-]+)(?:\/(?:rewrite\/replace|classify|analyze))?$/);
  if (String(url) === "/api/notes/rewrite") {
    try { const body = JSON.parse(options.body || "{}"); return body.note_id || body.context?.note_id || ""; } catch (_) { return ""; }
  }
  return match?.[1] || "";
}

function withNoteRevision(url, options) {
  const id = noteRequestId(url, options);
  const headers = new Headers(options.headers || {});
  if (id && !["GET", "HEAD"].includes(String(options.method || "GET").toUpperCase()) && !headers.has("If-Match") && noteRevisions.has(id)) {
    headers.set("If-Match", noteRevisions.get(id));
  }
  return { ...options, headers };
}

function rememberNoteRevision(url, options, response, body) {
  const revision = response.headers?.get?.("ETag");
  const id = body?.data?.note?.id || body?.data?.id || noteRequestId(url, options);
  if (response.ok && id && revision) {
    noteRevisions.set(id, revision);
    body.revision = revision;
  }
}

async function requestJson(url, options = {}) {
  const skipAuthRedirect = Boolean(options.skipAuthRedirect);
  const fetchOptions = { ...options };
  delete fetchOptions.skipAuthRedirect;

  let response;
  try {
    response = await fetch(url, withNoteRevision(url, fetchOptions));
  } catch (error) {
    throw new Error("网络连接异常，请检查服务是否已启动后重试");
  }

  let body = null;
  const text = await response.text();
  if (text) {
    try {
      body = JSON.parse(text);
    } catch (error) {
      throw new Error("服务器返回内容格式异常，请稍后重试");
    }
  }

  if (response.status === 401 && !skipAuthRedirect) {
    redirectToLogin(body?.message || "请先登录后继续使用");
    throw new Error(body?.message || "请先登录后继续使用");
  }

  if (!response.ok || body?.success === false) {
    const error = new Error(body?.message || `请求失败，状态码 ${response.status}`);
    error.code = body?.data?.code;
    throw error;
  }

  rememberNoteRevision(url, options, response, body);
  return body || { success: true, message: "操作成功", data: null };
}

function isAuthPage() {
  return page === "login" || page === "register";
}

function loginReturnPath() {
  const path = `${window.location.pathname}${window.location.search}`;
  return path && path !== "/login" && path !== "/register" ? path : "/";
}

function redirectToLogin(message = "请先登录后继续使用") {
  if (isAuthPage()) return;
  try {
    sessionStorage.setItem("authMessage", message);
  } catch (error) {
    // 无法保存提示不影响跳转登录。
  }
  window.location.href = `/login?return=${encodeURIComponent(loginReturnPath())}`;
}

function returnTarget() {
  const target = getQueryParam("return") || getQueryParam("next");
  if (!target || !target.startsWith("/") || target.startsWith("//")) return "/";
  if (target === "/login" || target === "/register" || target.startsWith("/login?") || target.startsWith("/register?")) {
    return "/";
  }
  return target;
}

async function getCurrentUser({ redirect = false } = {}) {
  try {
    const result = await requestJson("/api/auth/me", { skipAuthRedirect: true });
    currentUser = result.data;
    return currentUser;
  } catch (error) {
    currentUser = null;
    if (redirect) redirectToLogin(error.message || "请先登录后继续使用");
    return null;
  }
}

function updateAuthNavigation(user) {
  document.querySelectorAll("[data-auth-nav]").forEach((nav) => {
    const loginLink = nav.querySelector(".auth-login-link");
    const registerLink = nav.querySelector(".auth-register-link");
    const account = nav.querySelector(".auth-account");
    const userBadge = nav.querySelector(".current-user");
    const userName = nav.querySelector("[data-current-user]");
    const accountToggle = nav.querySelector(".account-toggle");
    const isLoggedIn = Boolean(user);

    if (loginLink) loginLink.hidden = isLoggedIn;
    if (registerLink) registerLink.hidden = isLoggedIn;
    if (account) account.hidden = !isLoggedIn;
    if (userBadge) userBadge.hidden = false;
    if (accountToggle) accountToggle.setAttribute("aria-expanded", "false");
    if (userName) userName.textContent = user?.display_name || user?.username || "";
  });
}

function setAccountMenuOpen(account, open) {
  if (!account) return;
  const toggle = account.querySelector(".account-toggle");
  const menu = account.querySelector(".account-menu");
  account.dataset.open = String(open);
  if (toggle) toggle.setAttribute("aria-expanded", String(open));
  if (menu) menu.hidden = !open;
}

function closeAccountMenus() {
  document.querySelectorAll(".auth-account").forEach((account) => setAccountMenuOpen(account, false));
}

function closeTaskMenus() {
  document.querySelectorAll("[data-task-center]").forEach((center) => {
    const panel = center.querySelector(".task-center-panel");
    const toggle = center.querySelector(".task-center-toggle");
    if (panel) panel.hidden = true;
    if (toggle) toggle.setAttribute("aria-expanded", "false");
  });
}

async function logoutCurrentUser(redirectUrl = "/login") {
  try {
    await requestJson("/api/auth/logout", { method: "POST", skipAuthRedirect: true });
  } finally {
    try {
      sessionStorage.removeItem("draftNote");
    } catch (error) {
      // 清理失败不影响退出。
    }
    currentUser = null;
    closeAccountMenus();
    updateAuthNavigation(null);
    window.location.href = redirectUrl;
  }
}

async function initAuthNavigation() {
  const user = await getCurrentUser({ redirect: false });
  updateAuthNavigation(user);

  document.querySelectorAll(".account-toggle").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      const account = button.closest(".auth-account");
      const shouldOpen = account?.querySelector(".account-menu")?.hidden;
      closeAccountMenus();
      closeTaskMenus();
      setAccountMenuOpen(account, Boolean(shouldOpen));
    });
  });

  document.querySelectorAll(".account-menu").forEach((menu) => {
    menu.addEventListener("click", (event) => event.stopPropagation());
  });

  document.querySelectorAll(".auth-cleanup-button").forEach((button) => {
    button.addEventListener("click", async () => {
      const menu = button.closest(".account-menu");
      const status = menu?.querySelector("[data-cleanup-status]");
      setButtonLoading(button, true);
      showAccountMenuStatus(status, "正在检查可清理音频...", "info", 0);
      try {
        const preview = (await requestJson("/api/audio/cleanup-unused")).data;
        if (!preview.count) {
          showAccountMenuStatus(status, "没有可安全清理的音频文件", "success", 3600);
          return;
        }
        const labels = { upload: "遗留上传", unused_wav: "未引用 WAV", look_temp: "Look 临时音频" };
        const categories = Object.entries(preview.categories).map(([key, value]) =>
          `${labels[key] || key} ${value.count} 个 (${(value.size / 1024 / 1024).toFixed(2)} MB)`
        ).join("；");
        const summary = `待删除 ${preview.count} 个文件，共 ${(preview.size / 1024 / 1024).toFixed(2)} MB：${categories}`;
        showAccountMenuStatus(status, summary, "info", 0);
        if (!window.confirm(`${summary}\n确认清理？执行时将再次校验引用及任务状态。`)) return;
        const result = await requestJson("/api/audio/cleanup-unused", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ files: preview.files }),
        });
        const data = result.data || {};
        const deletedCount = Number(data.deleted_count || 0);
        const resultSummary = deletedCount
          ? `${result.message || "清理完成"}，跳过 ${data.skipped_count || 0} 个已变化文件`
          : result.message || "没有需要清理的音频文件";
        showAccountMenuStatus(status, resultSummary, "success", 3600);
      } catch (error) {
        showAccountMenuStatus(status, error.message || "清理未使用音频失败，请稍后重试", "error", 0);
      } finally {
        setButtonLoading(button, false);
      }
    });
  });

  document.querySelectorAll(".auth-logout-button").forEach((button) => {
    button.addEventListener("click", async () => {
      button.disabled = true;
      await logoutCurrentUser("/login");
    });
  });

  document.addEventListener("click", closeAccountMenus);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeAccountMenus();
  });
}

async function requireAuth() {
  const user = await getCurrentUser({ redirect: true });
  updateAuthNavigation(user);
  return Boolean(user);
}

function fileExtension(filename) {
  return filename.split(".").pop().toLowerCase();
}

function formatFileSize(bytes) {
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

function friendlyAudioError(message) {
  return String(message || "音频处理失败，请稍后重试");
}

function audioFileDuration(file) {
  return new Promise((resolve) => {
    if (!file) {
      resolve(null);
      return;
    }
    const audio = new Audio();
    const url = URL.createObjectURL(file);
    const cleanup = () => URL.revokeObjectURL(url);
    audio.preload = "metadata";
    audio.onloadedmetadata = () => {
      cleanup();
      resolve(Number.isFinite(audio.duration) ? audio.duration : null);
    };
    audio.onerror = () => {
      cleanup();
      resolve(null);
    };
    audio.src = url;
  });
}

async function validateAudioFile(file, messageElement) {
  if (!file) return false;
  if (!ALLOWED_EXTENSIONS.includes(fileExtension(file.name))) {
    showMessage(messageElement, "当前仅支持 mp3、wav、m4a、webm、ogg、mp4、aac、flac 格式", "error");
    return false;
  }
  if (file.size > MAX_AUDIO_SIZE) {
    showMessage(messageElement, `音频文件不能超过 ${formatFileSize(MAX_AUDIO_SIZE)}`, "error");
    return false;
  }
  const duration = await audioFileDuration(file);
  if (MAX_AUDIO_DURATION_SECONDS > 0 && duration !== null && duration > MAX_AUDIO_DURATION_SECONDS) {
    showMessage(messageElement, `仅支持时长在${MAX_AUDIO_DURATION_SECONDS}秒以内的音频`, "error");
    return false;
  }
  return true;
}

function splitTags(tagsText) {
  return tagsText
    .replaceAll("，", ",")
    .split(",")
    .map((tag) => tag.trim())
    .filter(Boolean);
}

function formatTags(tags = []) {
  if (!tags.length) return "";
  return tags.map((tag) => `<span class="tag">${escapeHtml(tag)}</span>`).join("");
}

async function loadFolders() {
  const result = await requestJson("/api/folders");
  folderCache = result.data?.folders || [];
  return folderCache;
}

function folderDisplayName(folderId) {
  if (!folderId || folderId === "uncategorized") return "未分类";
  return folderCache.find((folder) => folder.id === folderId)?.name || "未分类";
}

function folderQueryParam(folderId = notesState.folderId) {
  if (!folderId) return "";
  return `folder_id=${encodeURIComponent(folderId)}`;
}

function sortNotes(notes) {
  const field = notesState.sortField;
  const direction = notesState.sortDirection === "asc" ? 1 : -1;
  return [...notes].sort((left, right) => {
    const leftValue = String(left[field] || "");
    const rightValue = String(right[field] || "");
    return leftValue.localeCompare(rightValue, "zh-CN") * direction;
  });
}

function setFolderSelectOptions(select, selectedFolderId = "") {
  if (!select) return;
  select.innerHTML = [
    "<option value=\"\">未分类</option>",
    ...folderCache.map((folder) => `<option value="${escapeHtml(folder.id)}">${escapeHtml(folder.name)}</option>`),
  ].join("");
  select.value = selectedFolderId && folderCache.some((folder) => folder.id === selectedFolderId) ? selectedFolderId : "";
}

function escapeHtml(text = "") {
  return String(text)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll("\"", "&quot;")
    .replaceAll("'", "&#039;");
}

function normalizeLectureNotification(item = {}) {
  if (item.title && item.summary) {
    return { ...item, source_time: item.source_time || {}, evidence: Array.isArray(item.evidence) ? item.evidence : [] };
  }
  if (!item.text) return null;
  const timestamp = item.timestamp !== null && item.timestamp !== undefined ? item.timestamp : null;
  const labels = { assignment: "作业", attendance: "考勤", exam: "考试", schedule: "课程安排", platform: "平台通知", other: "其他" };
  return { title: labels[item.type] || labels.other, summary: item.text, deadline: item.deadline, category: ["assignment", "attendance"].includes(item.type) ? "action" : "notice", source_time: { start: timestamp, end: timestamp }, evidence: [] };
}

function renderLectureNotification(notification) {
  const event = normalizeLectureNotification(notification);
  if (!event) return "";
  const display = presentLectureNotification(event);
  return `<article class="notice-item"><h3>${escapeHtml(display.title)}</h3><p>${escapeHtml(display.summary)}</p></article>`;
}

function loadSettings() {
  try {
    return { ...DEFAULT_SETTINGS, ...JSON.parse(localStorage.getItem(SETTINGS_KEY) || "{}") };
  } catch (error) {
    return { ...DEFAULT_SETTINGS };
  }
}

function saveSettings() {
  try {
    localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings));
  } catch (error) {
    showMessage(document.querySelector(".message:not([hidden])"), "当前浏览器无法保存个性化设置", "warning");
  }
}

function effectiveTheme(theme) {
  if (theme !== "system") return theme;
  if (!window.matchMedia) return "light";
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

function applySettings() {
  const root = document.documentElement;
  root.dataset.theme = effectiveTheme(settings.theme);
  root.dataset.fontFamily = settings.fontFamily;
  root.dataset.fontSize = settings.fontSize;

  document.querySelectorAll("[data-setting]").forEach((control) => {
    control.value = settings[control.dataset.setting] || DEFAULT_SETTINGS[control.dataset.setting];
  });

  document.querySelectorAll("[data-view-mode]").forEach((button) => {
    const isActive = button.dataset.viewMode === settings.notesView;
    button.classList.toggle("active", isActive);
    button.setAttribute("aria-pressed", String(isActive));
  });

  const notesList = document.querySelector("#notesList");
  if (notesList) {
    notesList.classList.toggle("list-view", settings.notesView === "list");
  }
}

function initSettings() {
  applySettings();

  document.querySelectorAll(".settings-toggle").forEach((button) => {
    const popover = document.getElementById(button.getAttribute("aria-controls"));
    if (!popover) return;

    button.addEventListener("click", (event) => {
      event.stopPropagation();
      const shouldOpen = popover.hidden;
      popover.hidden = !shouldOpen;
      button.setAttribute("aria-expanded", String(shouldOpen));
    });

    popover.addEventListener("click", (event) => {
      event.stopPropagation();
    });
  });

  document.addEventListener("click", () => {
    document.querySelectorAll(".settings-toggle").forEach((button) => {
      const popover = document.getElementById(button.getAttribute("aria-controls"));
      if (!popover) return;
      popover.hidden = true;
      button.setAttribute("aria-expanded", "false");
    });
  });

  document.querySelectorAll("[data-setting]").forEach((control) => {
    control.addEventListener("change", () => {
      settings[control.dataset.setting] = control.value;
      saveSettings();
      applySettings();
    });
  });

  document.querySelectorAll("[data-view-mode]").forEach((button) => {
    button.addEventListener("click", () => {
      settings.notesView = button.dataset.viewMode;
      saveSettings();
      applySettings();
    });
  });

  if (window.matchMedia) {
    const colorSchemeQuery = window.matchMedia("(prefers-color-scheme: dark)");
    const handleSchemeChange = () => {
      if (settings.theme === "system") applySettings();
    };
    if (colorSchemeQuery.addEventListener) {
      colorSchemeQuery.addEventListener("change", handleSchemeChange);
    } else if (colorSchemeQuery.addListener) {
      colorSchemeQuery.addListener(handleSchemeChange);
    }
  }
}

function sanitizeFilename(text) {
  return (text || "语音笔记").replace(/[\\/:*?"<>|]/g, "_").slice(0, 60);
}

function buildNoteText(note) {
  const tags = (note.tags || []).length ? note.tags.join(", ") : "暂无标签";
  return [
    `标题：${note.title || "未命名笔记"}`,
    `标签：${tags}`,
    note.created_at ? `创建时间：${note.created_at}` : "",
    note.updated_at ? `更新时间：${note.updated_at}` : "",
    `所属文件夹：${folderDisplayName(note.folder_id)}`,
    note.audio_filename ? `来源音频：${note.audio_filename}` : "",
    "",
    note.content || "",
  ]
    .filter((line) => line !== null && line !== undefined)
    .join("\n");
}

function downloadTxt(note) {
  const content = (note.content || "").trim();
  if (!content) {
    throw new Error("当前笔记内容为空，无法导出");
  }

  const blob = new Blob([buildNoteText(note)], { type: "text/plain;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `${sanitizeFilename(note.title)}.txt`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

function filenameFromDisposition(disposition, fallback) {
  const header = String(disposition || "");
  const encodedMatch = header.match(/filename\*=UTF-8''([^;]+)/i);
  if (encodedMatch) {
    try {
      return decodeURIComponent(encodedMatch[1].replaceAll("\"", ""));
    } catch (error) {
      return fallback;
    }
  }
  const plainMatch = header.match(/filename="?([^";]+)"?/i);
  return plainMatch?.[1] || fallback;
}

async function exportNoteFile(noteId, format = "txt") {
  const exportFormat = String(format || "txt").toLowerCase();
  const response = await fetch(`/api/notes/${encodeURIComponent(noteId)}/export?format=${encodeURIComponent(exportFormat)}`);
  if (response.status === 401) {
    let body = null;
    try {
      body = await response.json();
    } catch (error) {
      body = null;
    }
    redirectToLogin(body?.message || "请先登录后继续使用");
    throw new Error(body?.message || "请先登录后继续使用");
  }
  if (!response.ok) {
    const text = await response.text();
    if (text) {
      try {
        const body = JSON.parse(text);
        throw new Error(body?.message || `导出失败，状态码 ${response.status}`);
      } catch (error) {
        if (error instanceof SyntaxError) throw new Error(text);
        throw error;
      }
    }
    throw new Error(`导出失败，状态码 ${response.status}`);
  }

  const blob = await response.blob();
  const fallback = `note.${exportFormat}`;
  const filename = filenameFromDisposition(response.headers.get("Content-Disposition"), fallback);
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
  return { filename, format: exportFormat.toUpperCase() };
}

function setExportMenuOpen(button, menu, open) {
  if (!button || !menu) return;
  button.classList.toggle("active", open);
  button.setAttribute("aria-expanded", String(open));
  menu.hidden = !open;
}

function closeExportMenus(exceptMenu = null) {
  document.querySelectorAll(".export-menu").forEach((menu) => {
    if (menu === exceptMenu) return;
    const button = menu.closest(".export-menu-wrap")?.querySelector("[data-action='export-menu'], #exportDetailButton, #exportEditButton, [aria-controls]");
    setExportMenuOpen(button, menu, false);
  });
}

function initIndexPage() {
  const form = document.querySelector("#transcribeForm");
  const audioInput = document.querySelector("#audioInput");
  const fileName = document.querySelector("#fileName");
  const message = document.querySelector("#uploadMessage");
  const voiceButton = document.querySelector("#voiceButton");
  const voiceButtonText = document.querySelector("#voiceButtonText");
  const voiceResetButton = document.querySelector("#voiceResetButton");
  const voiceMessage = document.querySelector("#voiceMessage");
  const transcriptText = document.querySelector("#transcriptText");
  const goEditButton = document.querySelector("#goEditButton");
  let sourceAudio = "";
  let originalAudioFilename = "";
  let audioRevision = 0;
  let audioUploading = false;
  let audioUploadFailed = false;
  let pendingUpload = null;
  let pageActive = true;
  window.addEventListener?.("pagehide", () => {
    pageActive = false;
    audioRevision += 1;
    audioUploading = false;
    pendingUpload = null;
    voiceSilentStop = true;
    if (mediaRecorder?.state === "recording") mediaRecorder.stop();
    stopVoiceStream();
  });
  window.addEventListener?.("pageshow", () => { pageActive = true; });
  const audioStorageKey = `lectureMateLocalAudio:${document.querySelector("[data-agent-panel]")?.dataset?.agentUser || ""}`;
  try {
    const restoredAudio = JSON.parse(sessionStorage.getItem?.(audioStorageKey) || "null");
    if (restoredAudio?.reference) {
      sourceAudio = restoredAudio.reference;
      originalAudioFilename = restoredAudio.filename || "";
      fileName.textContent = restoredAudio.filename || "已上传音频";
      voiceResetButton.hidden = false;
    }
  } catch (_) { sessionStorage.removeItem?.(audioStorageKey); }
  window.lectureMateAgentPageContext = () => ({ page_type: "local_audio", audio:
    !audioUploadFailed && (sourceAudio || audioInput.files[0]) ? { reference: sourceAudio || null,
      ready: !!sourceAudio && !audioUploading && !isTranscribing && !voiceStarting && !isVoiceListening && !voiceStopping && !fileSubmitting,
      content: transcriptText.value.trim(), original_filename: originalAudioFilename } : null });
  let isTranscribing = false;
  let fileSubmitting = false;
  let voiceStarting = false;
  let voiceStopping = false;
  let isVoiceListening = false;
  let voiceSilentStop = false;
  let mediaRecorder = null;
  let voiceChunks = [];
  let voiceStream = null;
  const defaultComposerText = "选择要上传的本地音频文件";
  function syncControls() {
    const busy = fileSubmitting || voiceStarting || isVoiceListening || voiceStopping || isTranscribing;
    audioInput.disabled = busy;
    voiceButton.disabled = fileSubmitting || voiceStarting || voiceStopping || isTranscribing || audioUploading;
    voiceResetButton.disabled = busy;
    transcriptText.readOnly = busy;
    goEditButton.disabled = busy || !transcriptText.value.trim();
    updateActionLabel();
  }
  transcriptText.addEventListener("input", syncControls);
  function updateTranscript(text, source = "") {
    transcriptText.value = text;
    sourceAudio = source;
    goEditButton.disabled = !text.trim();
    if (source) sessionStorage.setItem(audioStorageKey, JSON.stringify({ reference: source, filename: originalAudioFilename }));
    else { originalAudioFilename = ""; sessionStorage.removeItem?.(audioStorageKey); }
  }

  function setResetVisible(visible) {
    voiceResetButton.hidden = !visible;
  }

  function setVoiceListening(listening) {
    isVoiceListening = listening;
    voiceButton.classList.toggle("listening", listening);
    voiceButton.setAttribute("aria-pressed", String(listening));
    updateActionLabel();
  }

  function updateActionLabel() {
    const label = isVoiceListening ? "结束录音并转写" : audioInput.files[0] ? "转写文件" : "开始录音";
    voiceButtonText.textContent = label;
    voiceButton.setAttribute("aria-label", label);
    voiceButton.setAttribute("title", label);
  }

  function supportedRecordingMimeType() {
    const types = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/ogg", "audio/mp4"];
    if (!window.MediaRecorder || !MediaRecorder.isTypeSupported) return "";
    return types.find((type) => MediaRecorder.isTypeSupported(type)) || "";
  }

  function stopVoiceStream() {
    if (!voiceStream) return;
    voiceStream.getTracks().forEach((track) => track.stop());
    voiceStream = null;
  }

  async function transcribeRecordedAudio(audioBlob) {
    if (!audioBlob || audioBlob.size === 0) {
      throw new Error("录音内容为空，请重新录音");
    }

    const extension = audioBlob.type.includes("ogg") ? "ogg" : audioBlob.type.includes("mp4") ? "mp4" : "webm";
    const file = new File([audioBlob], `browser-recording-${Date.now()}.${extension}`, {
      type: audioBlob.type || `audio/${extension}`,
    });
    const formData = new FormData();
    formData.append("audio", file);

    isTranscribing = true;
    const revision = audioRevision;
    syncControls();
    fileName.textContent = "正在上传录音并转写...";
    showMessage(voiceMessage, "正在使用 BcutASR 识别录音...", "info");

    try {
      const result = await requestJson("/api/transcribe", {
        method: "POST",
        body: formData,
      });
      if (!pageActive || revision !== audioRevision) return;
      const transcript = String(result.data?.transcript || "").trim();
      if (!transcript) {
        throw new Error("识别结果为空，请重新录音或上传音频");
      }

      originalAudioFilename = file.name;
      audioInput.value = "";
      audioUploadFailed = false;
      updateTranscript(transcript, result.data?.audio_filename || "");
      fileName.textContent = "录音转写完成";
      setResetVisible(true);
      showMessage(voiceMessage, result.message || "转写完成", "success");
    } finally {
      isTranscribing = false;
      syncControls();
    }
  }

  audioInput.addEventListener("click", (event) => {
    if (transcriptText.value.trim() && !window.confirm("选择新文件会清空当前转写文字，是否继续？")) {
      event.preventDefault();
    }
  });

  audioInput.addEventListener("change", async () => {
    const revision = ++audioRevision;
    const file = audioInput.files[0];
    originalAudioFilename = file?.name || "";
    transcriptText.value = "";
    sourceAudio = "";
    audioUploading = false;
    audioUploadFailed = false;
    sessionStorage.removeItem?.(audioStorageKey);
    goEditButton.disabled = true;
    syncControls();
    hideMessage(message);

    if (!file) {
      fileName.textContent = defaultComposerText;
      setResetVisible(false);
      return;
    }

    fileName.textContent = `${file.name}（${formatFileSize(file.size)}）`;
    setResetVisible(true);
    audioUploading = true;
    syncControls();
    pendingUpload = (async () => {
      if (!await validateAudioFile(file, message)) { if (revision === audioRevision) audioUploadFailed = true; return; }
      if (revision !== audioRevision) return;
      const data = new FormData();
      data.append("audio", file);
      showMessage(message, "正在上传音频...", "info");
      const result = await requestJson("/api/audio/upload", { method: "POST", body: data });
      if (revision !== audioRevision) return;
      sourceAudio = result.data.audio_filename;
      sessionStorage.setItem(audioStorageKey, JSON.stringify({ reference: sourceAudio, filename: file.name }));
      showMessage(message, "音频已上传，可转写或在学习助手中说“保存”。", "success");
    })().catch((error) => {
      if (revision === audioRevision) { audioUploadFailed = true; showMessage(message, friendlyAudioError(error.message), "error"); }
    }).finally(() => { if (revision === audioRevision) { audioUploading = false; syncControls(); } });
    await pendingUpload;
  });

  async function transcribeSelectedFile() {
    if (isTranscribing || fileSubmitting || voiceStarting || isVoiceListening || voiceStopping) return;
    fileSubmitting = true;
    syncControls();
    try {
      if (pendingUpload) await pendingUpload;
      if (!pageActive) return;
      hideMessage(message);

      const file = audioInput.files[0];
      if (!file && !sourceAudio) {
        showMessage(message, "请先选择音频文件", "error");
        return;
      }
      if (file && !await validateAudioFile(file, message)) return;

      const formData = new FormData();
      if (file) formData.append("audio", file);
      isTranscribing = true;
      const revision = audioRevision;
      setButtonLoading(voiceButton, true);
      fileName.textContent = "正在上传并转写音频...";
      setResetVisible(false);
      showMessage(message, "正在上传并转写音频，请保持页面打开...", "info");

      const result = sourceAudio ? await requestJson("/api/transcribe/existing", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ audio_filename: sourceAudio }),
      }) : await requestJson("/api/transcribe", { method: "POST", body: formData });
      if (!pageActive || revision !== audioRevision) return;
      const transcript = String(result.data?.transcript || "").trim();
      if (!transcript) throw new Error("识别结果为空，请重新转写");
      updateTranscript(transcript, result.data?.audio_filename || "");
      fileName.textContent = `转写完成：${file?.name || "已上传音频"}`;
      setResetVisible(true);
      showMessage(message, result.message || "转写完成", "success");
    } catch (error) {
      setResetVisible(Boolean(audioInput.files[0]));
      showMessage(message, friendlyAudioError(error.message), "error");
    } finally {
      isTranscribing = false;
      fileSubmitting = false;
      setButtonLoading(voiceButton, false);
      syncControls();
    }
  }

  async function handleComposerAction(event) {
    event.preventDefault();
    event.stopImmediatePropagation?.();
    if (!pageActive || voiceStarting || voiceStopping || isTranscribing || fileSubmitting || audioUploading) return;
    if (!isVoiceListening && audioInput.files[0]) {
      await transcribeSelectedFile();
      return;
    }
    hideMessage(voiceMessage);

    if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
      showMessage(voiceMessage, "当前浏览器不支持录音，请使用 Chrome 或上传音频", "error");
      return;
    }

    if (isVoiceListening && mediaRecorder) {
      showMessage(voiceMessage, "正在结束录音并上传转写...", "info");
      voiceStopping = true;
      syncControls();
      try {
        mediaRecorder.stop();
      } catch (error) {
        voiceStopping = false;
        setVoiceListening(false);
        stopVoiceStream();
        mediaRecorder = null;
        showMessage(voiceMessage, "结束录音失败，请重新录音", "error");
        syncControls();
      }
      return;
    }

    voiceStarting = true;
    voiceSilentStop = false;
    syncControls();
    voiceChunks = [];
    const revision = audioRevision;
    const previousFileLabel = fileName.textContent;
    fileName.textContent = "正在请求麦克风权限...";
    setResetVisible(false);

    try {
      voiceStream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (!pageActive || revision !== audioRevision) { stopVoiceStream(); return; }
      const mimeType = supportedRecordingMimeType();
      mediaRecorder = new MediaRecorder(voiceStream, mimeType ? { mimeType } : undefined);
      mediaRecorder.addEventListener("dataavailable", (recordEvent) => {
        if (recordEvent.data?.size) voiceChunks.push(recordEvent.data);
      });
      mediaRecorder.addEventListener("error", () => {
        voiceSilentStop = true;
        if (mediaRecorder?.state === "recording") mediaRecorder.stop();
        stopVoiceStream();
        setVoiceListening(false);
        voiceStopping = true;
        fileName.textContent = previousFileLabel;
        showMessage(voiceMessage, "录音失败，请重试或检查麦克风设备", "error");
        syncControls();
      });
      mediaRecorder.addEventListener("stop", async () => {
        const audioBlob = new Blob(voiceChunks, { type: mediaRecorder.mimeType || voiceChunks[0]?.type || "audio/webm" });
        mediaRecorder = null;
        setVoiceListening(false);
        stopVoiceStream();
        if (voiceSilentStop || !pageActive) {
          voiceSilentStop = false;
          voiceStopping = false;
          setResetVisible(Boolean(sourceAudio || audioInput.files[0] || transcriptText.value));
          syncControls();
          return;
        }
        try {
          await transcribeRecordedAudio(audioBlob);
        } catch (error) {
          fileName.textContent = previousFileLabel;
          showMessage(voiceMessage, friendlyAudioError(error.message), "error");
        } finally {
          voiceStopping = false;
          setResetVisible(Boolean(sourceAudio || audioInput.files[0] || transcriptText.value));
          syncControls();
        }
      });
      mediaRecorder.start();
      setVoiceListening(true);
      fileName.textContent = "正在录音，再次点击声波按钮结束";
      showMessage(voiceMessage, "正在录音，再次点击声波按钮结束并转写", "info");
    } catch (error) {
      setVoiceListening(false);
      stopVoiceStream();
      mediaRecorder = null;
      fileName.textContent = previousFileLabel;
      setResetVisible(Boolean(sourceAudio || audioInput.files[0] || transcriptText.value));
      showMessage(voiceMessage, "录音启动失败，请重新点击或检查麦克风权限", "error");
    } finally {
      voiceStarting = false;
      syncControls();
    }
  }

  form.addEventListener("submit", handleComposerAction);
  voiceButton.addEventListener("click", handleComposerAction, true);

  voiceResetButton.addEventListener("click", () => {
    if (voiceStarting || voiceStopping || isTranscribing || fileSubmitting || isVoiceListening) return;
    audioRevision += 1;
    audioUploading = false;
    pendingUpload = null;
    if (isVoiceListening && mediaRecorder) {
      voiceSilentStop = true;
      mediaRecorder.stop();
    }
    stopVoiceStream();
    setVoiceListening(false);
    audioInput.value = "";
    fileName.textContent = defaultComposerText;
    setResetVisible(false);
    updateTranscript("", "");
    syncControls();
    showMessage(voiceMessage, "已清空语音输入结果，可以重新输入", "success");
  });

  goEditButton.addEventListener("click", () => {
    const content = transcriptText.value.trim();
    if (!content) {
      showMessage(message, "请先完成转写，再编辑为笔记", "warning");
      return;
    }

    sessionStorage.setItem(
      "draftNote",
      JSON.stringify({
        content,
        source_audio: sourceAudio,
      }),
    );
    window.location.href = "/edit";
  });
}

function getQueryParam(name) {
  return new URLSearchParams(window.location.search).get(name);
}

function editorPlainText(editor) {
  return (editor?.innerText || "").replace(/\r/g, "");
}

function noteAudioUrl(note = {}) {
  const directUrl = String(note.audio?.url || "").trim();
  if (directUrl) return directUrl;
  const filename = String(note.audio_filename || "").trim();
  if (!filename || filename === "browser_voice_input") return "";
  return `/uploads/${filename.split("/").map((part) => encodeURIComponent(part)).join("/")}`;
}

function parseTimestampValue(value) {
  if (value === null || value === undefined || value === "") return null;
  if (typeof value === "string" && value.includes(":")) {
    const parts = value.split(":").map((part) => Number(part));
    if (parts.some((part) => Number.isNaN(part))) return null;
    return parts.reduce((total, part) => total * 60 + part, 0);
  }
  const number = Number(value);
  if (!Number.isFinite(number) || number < 0) return null;
  return number > 1000 ? number / 1000 : number;
}

function firstDefined(item, keys) {
  for (const key of keys) {
    if (item?.[key] !== undefined && item?.[key] !== null && item?.[key] !== "") return item[key];
  }
  return null;
}

function timestampCandidateArrays(note = {}) {
  return [
    note.timestamps,
    note.time_stamps,
    note.timestamp_data,
    note.time_data,
    note.segments,
    note.transcript_segments,
    note.audio_segments,
    note.sentence_segments,
    note.words,
    note.word_timestamps,
    note.timeline,
    note.sync_segments,
    note.alignment,
    note.aligned_words,
    note.asr_segments,
    note.transcript?.segments,
    note.recognition_result?.segments,
    note.recognition_result?.words,
    note.audio_timestamps?.segments,
    note.audio_timestamps?.words,
    note.timing?.segments,
    note.timing?.words,
    note.metadata?.segments,
    note.metadata?.timestamps,
    note.transcript_segments,
  ].filter(Array.isArray);
}

function normalizeTimestampSegments(note = {}) {
  const rawItems = timestampCandidateArrays(note).find((items) => items.length) || [];
  const segments = rawItems
    .map((item) => {
      if (typeof item === "string") return null;
      const text = String(firstDefined(item, ["text", "content", "word", "sentence", "transcript", "result"]) || "").trim();
      const start = parseTimestampValue(firstDefined(item, ["start", "start_time", "startTime", "begin", "begin_time", "beginTime", "from", "offset"]));
      let end = parseTimestampValue(firstDefined(item, ["end", "end_time", "endTime", "finish", "stop", "to", "offset_end"]));
      const duration = parseTimestampValue(firstDefined(item, ["duration", "duration_time", "length"]));
      if (end === null && start !== null && duration !== null) end = start + duration;
      const startIndex = firstDefined(item, ["start_index", "startIndex", "char_start", "charStart", "begin_index"]);
      const endIndex = firstDefined(item, ["end_index", "endIndex", "char_end", "charEnd", "finish_index"]);
      if (!text || start === null) return null;
      return {
        text,
        start,
        end,
        startIndex: Number.isFinite(Number(startIndex)) ? Number(startIndex) : null,
        endIndex: Number.isFinite(Number(endIndex)) ? Number(endIndex) : null,
      };
    })
    .filter(Boolean)
    .sort((left, right) => left.start - right.start);

  segments.forEach((segment, index) => {
    if (segment.end === null || segment.end <= segment.start) {
      const nextStart = segments[index + 1]?.start;
      segment.end = Number.isFinite(nextStart) && nextStart > segment.start ? nextStart : segment.start + Math.max(1, segment.text.length * 0.28);
    }
  });
  return segments;
}

function segmentsWithTextRanges(segments = [], content = "") {
  let cursor = 0;
  return segments.map((segment) => {
    if (segment.startIndex !== null && segment.endIndex !== null && segment.endIndex > segment.startIndex) {
      cursor = Math.max(cursor, segment.endIndex);
      return segment;
    }
    const foundIndex = content.indexOf(segment.text, cursor);
    if (foundIndex >= 0) {
      cursor = foundIndex + segment.text.length;
      return { ...segment, startIndex: foundIndex, endIndex: foundIndex + segment.text.length };
    }
    const fallbackStart = cursor;
    cursor += segment.text.length;
    return { ...segment, startIndex: fallbackStart, endIndex: fallbackStart + segment.text.length };
  });
}

function renderSynchronizedContent(content = "", rawSegments = []) {
  const segments = segmentsWithTextRanges(rawSegments, content);
  if (!segments.length) return escapeHtml(content);
  const html = [];
  let cursor = 0;
  segments.forEach((segment, index) => {
    if (segment.startIndex > cursor) {
      const gapText = content.slice(cursor, segment.startIndex);
      html.push(escapeHtml(gapText));
    }
    const segmentText = content.slice(segment.startIndex, segment.endIndex) || segment.text;
    html.push(`
      <button class="sync-text-segment" type="button" data-sync-index="${index}" data-sync-start="${segment.start}" data-sync-end="${segment.end}" title="跳转到 ${formatTime(segment.start)}">
        ${escapeHtml(segmentText)}
      </button>
    `);
    cursor = Math.max(cursor, segment.endIndex);
  });
  if (cursor < content.length) {
    html.push(escapeHtml(content.slice(cursor)));
  }
  return html.join("");
}

function formatTime(seconds = 0) {
  const total = Math.max(0, Math.floor(Number(seconds) || 0));
  const minutes = Math.floor(total / 60);
  const rest = String(total % 60).padStart(2, "0");
  return `${minutes}:${rest}`;
}

function updateSynchronizedHighlight(audioPlayer, contentElement) {
  if (!audioPlayer || !contentElement) return;
  const currentTime = audioPlayer.currentTime || 0;
  let activeSegment = null;
  contentElement.querySelectorAll(".sync-text-segment").forEach((segment) => {
    const start = Number(segment.dataset.syncStart);
    const end = Number(segment.dataset.syncEnd);
    const active = Number.isFinite(start) && Number.isFinite(end) && currentTime >= start && currentTime < end;
    segment.classList.toggle("active", active);
    if (active) activeSegment = segment;
  });
  if (activeSegment && contentElement._lastSyncSegment !== activeSegment.dataset.syncIndex) {
    activeSegment.scrollIntoView({ block: "nearest", inline: "nearest" });
    contentElement._lastSyncSegment = activeSegment.dataset.syncIndex;
  }
}

function fillNoteDetail(note, detailElements) {
  currentDetailNote = note;
  detailElements.title.textContent = note.title || "未命名笔记";
  detailElements.meta.textContent = `创建时间：${note.created_at} ｜ 更新时间：${note.updated_at} ｜ 文件夹：${folderDisplayName(note.folder_id)}`;
  detailElements.tags.innerHTML = formatTags(note.tags);
  const audioUrl = noteAudioUrl(note);
  const syncSegments = normalizeTimestampSegments(note);
  if (detailElements.audioPanel && detailElements.audioPlayer) {
    detailElements.audioPanel.hidden = !audioUrl;
    if (detailElements.syncStatus) {
      detailElements.syncStatus.hidden = !audioUrl || !syncSegments.length;
      detailElements.syncStatus.textContent = syncSegments.length ? "同步高亮已启用" : "";
      detailElements.syncStatus.classList.toggle("muted-sync", !syncSegments.length);
    }
    if (audioUrl) {
      if (detailElements.audioPlayer.getAttribute("src") !== audioUrl) {
        detailElements.audioPlayer.src = audioUrl;
      }
    } else {
      detailElements.audioPlayer.removeAttribute("src");
    }
  }
  detailElements.content.classList.toggle("sync-enabled", Boolean(audioUrl && syncSegments.length));
  detailElements.content.innerHTML = audioUrl && syncSegments.length
    ? renderSynchronizedContent(note.content || "", syncSegments)
    : escapeHtml(note.content || "");
  if (detailElements.analysis) {
    const analysis = note.analysis || {};
    const classAnalysis = analysis.class_analysis || {};
    const analysisTopics = classAnalysisTopics(classAnalysis);
    const analysisGroups = classAnalysisGroups(classAnalysis);
    const notifications = Array.isArray(analysis.notifications) ? analysis.notifications.map(normalizeLectureNotification).filter(Boolean) : [];
    const hasAnalysis = Boolean(analysisTopics.length || analysisGroups.length || notifications.length);
    detailElements.analysis.hidden = !hasAnalysis;
    if (hasAnalysis) {
      detailElements.analysis.innerHTML = `
        ${analysisTopics.length ? `<div class="detail-section-heading"><strong>课堂分析</strong></div><div class="class-analysis-topics">${analysisTopics.map((topic) => `<article class="class-analysis-topic"><h3 class="class-analysis-topic-title">${escapeHtml(topic.title)}</h3><p class="class-analysis-topic-overview">${escapeHtml(topic.overview)}</p></article>`).join("")}</div>` : analysisGroups.length ? `<div class="detail-section-heading"><strong>课堂分析</strong></div>${analysisGroups.map((group) => `<section class="class-analysis-group">${group.label ? `<h3 class="class-analysis-category">${escapeHtml(group.label)}</h3>` : ""}<ul class="class-analysis-list">${group.points.map((point) => `<li>${escapeHtml(point)}</li>`).join("")}</ul></section>`).join("")}` : ""}
        <div class="detail-notification-list${notifications.length ? "" : " empty"}"><strong>重要通知</strong>${notifications.length
          ? `<p class="muted">AI 整理结果可能存在误差，请以课堂原文为准。</p>${notifications.map(renderLectureNotification).join("")}`
          : "暂无重要通知。"}</div>
      `;
    }
  }
  detailElements.editLink.href = `/edit?id=${encodeURIComponent(note.id)}`;
}

async function fetchNoteWithOptionalReport(noteId) {
  const result = await requestJson(`/api/notes/${encodeURIComponent(noteId)}`);
  const note = result.data || {};
  try {
    const report = await requestJson(`/api/notes/${encodeURIComponent(noteId)}/report`);
    return { ...note, ...(report.data || {}) };
  } catch (error) {
    return note;
  }
}

async function initEditPage() {
  const noteId = document.querySelector("#noteId");
  const sourceAudio = document.querySelector("#sourceAudio");
  const title = document.querySelector("#noteTitle");
  const tags = document.querySelector("#noteTags");
  const folderSelect = document.querySelector("#noteFolder");
  const content = document.querySelector("#noteContent");
  const noteEditor = document.querySelector("#noteEditor");
  const metadataPanel = document.querySelector("#metadataPanel");
  const metadataToggleButton = document.querySelector("#metadataToggleButton");
  const metadataCloseButton = document.querySelector("#metadataCloseButton");
  const generateMetadataButton = document.querySelector("#generateMetadataButton");
  const applyMetadataButton = document.querySelector("#applyMetadataButton");
  const cancelMetadataButton = document.querySelector("#cancelMetadataButton");
  const metadataPreview = document.querySelector("#metadataPreview");
  const metadataMessage = document.querySelector("#metadataMessage");
  const form = document.querySelector("#noteForm");
  const message = document.querySelector("#noteMessage");
  const saveButton = document.querySelector("#saveNoteButton");
  const exportButton = document.querySelector("#exportEditButton");
  const editExportMenu = document.querySelector("#editExportMenu");
  const editingId = getQueryParam("id");
  const createMode = document.body.dataset.createMode === "true";
  let isSaving = false;
  let agentEditorReady = false;
  noteEditor.contentEditable = "false";
  noteEditor.setAttribute("aria-readonly", "true");
  for (const field of [title, tags, folderSelect]) field.disabled = true;
  let loadedRevision = "";
  let agentSelection = null;
  window.lectureMateAgentNoteContext = () => {
    if (!noteId.value) return null;
    const selection = agentSelection && window.lectureMateAgentCanApplyNote(noteId.value) &&
      window.LectureMateNoteSelection?.validRange(content.value, agentSelection) ? agentSelection : null;
    return { note_id: noteId.value, ...(selection ? { selection: { ...selection } } : {}) };
  };
  let agentSavedEditorState = null;
  function agentEditorState() {
    syncContentFromEditor();
    return JSON.stringify([title.value, tags.value, folderSelect.value, sourceAudio.value, content.value]);
  }
  window.lectureMateAgentCanApplyNote = (targetId) => targetId !== noteId.value ||
    (!isSaving && agentSavedEditorState !== null && agentEditorState() === agentSavedEditorState);
  window.lectureMateAgentCanNavigate = () => {
    if (!agentEditorReady || isSaving || (editingId && agentSavedEditorState === null)) return false;
    const currentState = agentEditorState();
    if (agentSavedEditorState !== null) return currentState === agentSavedEditorState;
    return ![title.value, tags.value, folderSelect.value, sourceAudio.value, content.value]
      .some(value => value.trim());
  };
  document.addEventListener('pointerdown', (event) => {
    if (!event.target.closest('[data-agent-panel], [data-agent-open]')) agentSelection = null;
  });
  document.addEventListener("selectionchange", () => {
    const selection = window.getSelection();
    const panel = document.querySelector("[data-agent-panel]");
    if (!selection || selection.isCollapsed) {
      if (!panel || panel.hidden || document.activeElement === noteEditor) agentSelection = null;
      return;
    }
    if (panel?.contains(selection.anchorNode)) return;
    if (!noteEditor.contains(selection.anchorNode) || !noteEditor.contains(selection.focusNode)) {
      agentSelection = null; return;
    }
    try {
      if (!window.lectureMateAgentCanApplyNote(noteId.value)) throw new Error("请先保存当前编辑，再选择正文进行改写。");
      agentSelection = window.LectureMateNoteSelection.selection(noteEditor, content.value);
    } catch (error) { agentSelection = null; showMessage(message, error.message, "info"); }
  });
  window.addEventListener("agent-note-saved", async (event) => {
    if (event.detail?.noteId !== noteId.value) return;
    if (!window.lectureMateAgentCanApplyNote(noteId.value)) {
      showMessage(message, "笔记已更新；当前未保存的编辑已保留，请重新加载最新版本后继续。", "warning");
      return;
    }
    try {
      const result = await requestJson(`/api/notes/${encodeURIComponent(noteId.value)}`);
      if (result.data.folder_id && !folderCache.some(folder => folder.id === result.data.folder_id)) await loadFolders();
      if (!window.lectureMateAgentCanApplyNote(noteId.value)) return;
      loadedRevision = result.revision || "";
      title.value = result.data.title;
      tags.value = (result.data.tags || []).join(", ");
      sourceAudio.value = result.data.audio_filename || "";
      setFolderSelectOptions(folderSelect, result.data.folder_id || "");
      setEditorContent(result.data.content || "");
      agentSavedEditorState = agentEditorState();
      showMessage(message, "改写已应用，正文已更新。", "success");
    } catch (error) { showMessage(message, error.message, "error"); }
  });
  window.addEventListener("agent-note-moved", async (event) => {
    const targetId = event.detail?.noteId;
    if ((targetId && targetId !== noteId.value) || !noteId.value || !agentEditorReady) return;
    const selectedFolder = folderSelect.value;
    const revisionBefore = loadedRevision;
    try {
      const savedState = JSON.parse(agentSavedEditorState || "null");
      if (!savedState || selectedFolder !== savedState[2]) return;
      const result = await requestJson(`/api/notes/${encodeURIComponent(noteId.value)}`);
      if (folderSelect.value !== selectedFolder || loadedRevision !== revisionBefore) return;
      // Only adopt a server-side folder move when the rest of the saved Note is
      // unchanged. A concurrent content edit must still go through conflict recovery.
      if (result.data.title !== savedState[0].trim() ||
          (result.data.tags || []).join(", ") !== splitTags(savedState[1]).join(", ") ||
          (result.data.audio_filename || "") !== savedState[3] ||
          (result.data.content || "") !== savedState[4]) return;
      const targetFolder = result.data.folder_id || "";
      if (targetFolder && !folderCache.some(folder => folder.id === targetFolder)) await loadFolders();
      if (folderSelect.value !== selectedFolder || loadedRevision !== revisionBefore ||
          !result.revision || (targetFolder && !folderCache.some(folder => folder.id === targetFolder))) return;
      setFolderSelectOptions(folderSelect, targetFolder);
      if (folderSelect.value !== targetFolder) return;
      loadedRevision = result.revision;
      savedState[2] = targetFolder;
      agentSavedEditorState = JSON.stringify(savedState);
    } catch (error) { /* The save path still reports conflicts. */ }
  });
  let initialFolderId = "";
  let isComposing = false;
  let metadataSuggestion = null;

  function setMetadataPanelOpen(open) {
    if (!metadataPanel || !metadataToggleButton) return;
    metadataPanel.hidden = !open;
    metadataToggleButton.classList.toggle("active", open);
    metadataToggleButton.setAttribute("aria-expanded", String(open));
    if (open) {
      window.setTimeout(() => {
        const firstEmptyField = !title.value.trim() ? title : tags;
        firstEmptyField?.focus();
      }, 40);
    }
  }

  function metadataTagsFromValue(value) {
    if (Array.isArray(value)) return value.map((tag) => String(tag || "").trim()).filter(Boolean);
    return splitTags(String(value || ""));
  }

  function generatedTitleFromContent(noteText) {
    const firstSentence = String(noteText || "")
      .replace(/\s+/g, " ")
      .split(/[。！？!?；;.\n]/)
      .map((item) => item.trim())
      .find(Boolean) || "";
    const cleanTitle = firstSentence.replace(/[，,、：:（）()\[\]【】"'“”‘’]/g, "").trim();
    return (cleanTitle || "未命名笔记").slice(0, 15);
  }

  function generatedTagsFromContent(noteText) {
    const source = String(noteText || "");
    const preferredKeywords = [
      "用户交互", "前端", "后端", "接口", "笔记", "标题", "标签", "文件夹",
      "排序", "搜索", "登录", "注册", "导出", "语音", "转写", "模型", "腾讯云", "百度云",
      "设计", "项目", "会议", "课堂", "学习", "需求", "功能", "优化",
    ];
    const tags = [];
    preferredKeywords.forEach((keyword) => {
      if (source.includes(keyword) && !tags.includes(keyword)) tags.push(keyword);
    });

    const stopWords = new Set(["今天", "这个", "那个", "进行", "需要", "支持", "增加", "完成", "现在", "然后", "可以", "应该"]);
    const counts = new Map();
    source.replace(/[^\u4e00-\u9fa5A-Za-z0-9]+/g, " ")
      .split(/\s+/)
      .map((word) => word.trim())
      .filter((word) => word.length >= 2 && word.length <= 12 && !stopWords.has(word))
      .forEach((word) => counts.set(word, (counts.get(word) || 0) + 1));
    [...counts.entries()]
      .sort((left, right) => right[1] - left[1] || left[0].length - right[0].length)
      .forEach(([word]) => {
        if (tags.length < 3 && !tags.includes(word)) tags.push(word);
      });

    return tags.slice(0, 3);
  }

  function localMetadataFromContent(noteText) {
    return {
      title: generatedTitleFromContent(noteText),
      tags: generatedTagsFromContent(noteText),
    };
  }

  function shouldUseLocalMetadata(error) {
    return /模型|生成|无法调用|未配置/i.test(error?.message || "");
  }

  function setMetadataActionsMode(hasSuggestion) {
    if (generateMetadataButton) generateMetadataButton.hidden = hasSuggestion;
    if (applyMetadataButton) applyMetadataButton.hidden = !hasSuggestion;
    if (cancelMetadataButton) cancelMetadataButton.hidden = !hasSuggestion;
  }

  function currentMetadataSuggestion() {
    return {
      title: String(metadataSuggestion?.title || "").trim(),
      tags: metadataTagsFromValue(metadataSuggestion?.tags || []),
    };
  }

  function metadataChipsHtml(tagList) {
    const cleanTags = metadataTagsFromValue(tagList);
    return cleanTags.length
      ? cleanTags.map((tag, index) => `<span class="metadata-chip metadata-chip-${index % 6}">${escapeHtml(tag)}</span>`).join("")
      : "<span class=\"muted\">暂无标签</span>";
  }

  function resetMetadataSuggestion({ clearMessage = true } = {}) {
    metadataSuggestion = null;
    if (metadataPreview) {
      metadataPreview.hidden = true;
      metadataPreview.innerHTML = "";
    }
    setMetadataActionsMode(false);
    if (clearMessage) hideMessage(metadataMessage);
  }

  function renderMetadataPreview(metadata = metadataSuggestion) {
    if (!metadataPreview) return;
    const cleanTitle = String(metadata?.title || "").trim();
    const cleanTags = metadataTagsFromValue(metadata?.tags);
    if (!cleanTitle && !cleanTags.length) {
      resetMetadataSuggestion({ clearMessage: false });
      return;
    }
    metadataSuggestion = { title: cleanTitle, tags: cleanTags };
    metadataPreview.hidden = false;
    metadataPreview.innerHTML = `
      <div class="metadata-preview-title">
        <span>建议标题</span>
        <strong>${escapeHtml(cleanTitle || "未命名笔记")}</strong>
      </div>
      <div class="metadata-preview-tags">
        <span>建议标签</span>
        <div class="metadata-chip-list">
          ${metadataChipsHtml(cleanTags)}
        </div>
      </div>
    `;
    setMetadataActionsMode(true);
  }

  function showMetadataSuggestion(metadata = {}) {
    const generatedTitle = String(metadata.title || "").trim();
    const generatedTags = metadataTagsFromValue(metadata.tags);
    renderMetadataPreview({ title: generatedTitle, tags: generatedTags });
  }

  function applyMetadataSuggestion() {
    const suggestion = currentMetadataSuggestion();
    title.value = suggestion.title;
    tags.value = suggestion.tags.join(", ");
    resetMetadataSuggestion();
  }

  async function generateMetadata() {
    hideMessage(message);
    hideMessage(metadataMessage);
    syncContentFromEditor();
    const noteText = content.value.trim();
    if (!noteText) {
      showMessage(metadataMessage || message, "笔记内容不能为空", "error", 3000);
      noteEditor.focus();
      return;
    }

    setButtonLoading(generateMetadataButton, true);
    try {
      const result = await requestJson("/api/notes/generate-metadata", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ content: noteText }),
      });
      const metadata = result.data || {};
      showMetadataSuggestion(metadata);
      showMessage(metadataMessage || message, result.message || "标题和标签生成成功", "success", 3000);
    } catch (error) {
      if (shouldUseLocalMetadata(error)) {
        showMetadataSuggestion(localMetadataFromContent(noteText));
        showMessage(metadataMessage || message, "后端生成服务暂不可用，已先生成可编辑建议", "warning", 3600);
      } else {
        resetMetadataSuggestion({ clearMessage: false });
        showMessage(metadataMessage || message, error.message, "error", 3600);
      }
    } finally {
      setButtonLoading(generateMetadataButton, false);
    }
  }

  function renderEditorContent() {
    const text = content.value || "";
    noteEditor.textContent = text;
  }

  function setEditorContent(text = "") {
    agentSelection = null;
    content.value = text;
    renderEditorContent();
  }

  function syncContentFromEditor({ rerender = false, restoreCaret = true } = {}) {
    const caretOffset = rerender ? caretOffsetInEditor() : null;
    content.value = editorPlainText(noteEditor);
    if (rerender) {
      renderEditorContent();
      if (restoreCaret && caretOffset !== null) setCaretInEditor(caretOffset);
    }
  }

  function caretOffsetInEditor() {
    const selection = window.getSelection();
    if (!selection || selection.rangeCount === 0) return null;
    const range = selection.getRangeAt(0);
    if (!noteEditor.contains(range.endContainer)) return null;
    const beforeRange = range.cloneRange();
    beforeRange.selectNodeContents(noteEditor);
    beforeRange.setEnd(range.endContainer, range.endOffset);
    return beforeRange.toString().length;
  }

  function setCaretInEditor(offset) {
    const walker = document.createTreeWalker(noteEditor, NodeFilter.SHOW_TEXT);
    let remaining = Math.max(0, offset);
    let node = walker.nextNode();
    while (node) {
      if (remaining < node.textContent.length) {
        const range = document.createRange();
        const selection = window.getSelection();
        range.setStart(node, remaining);
        range.collapse(true);
        selection.removeAllRanges();
        selection.addRange(range);
        noteEditor.focus();
        return;
      }
      if (remaining === node.textContent.length) {
        remaining = 0;
        node = walker.nextNode();
        if (!node) break;
        continue;
      }
      remaining -= node.textContent.length;
      node = walker.nextNode();
    }
    const range = document.createRange();
    const selection = window.getSelection();
    range.selectNodeContents(noteEditor);
    range.collapse(false);
    selection.removeAllRanges();
    selection.addRange(range);
    noteEditor.focus();
  }

  try {
    await loadFolders();
    setFolderSelectOptions(folderSelect);
  } catch (error) {
    showMessage(message, error.message, "error");
  }

  if (editingId) {
    showMessage(message, "正在加载笔记...", "info");
    try {
      const result = await requestJson(`/api/notes/${editingId}`);
      const note = result.data;
      loadedRevision = result.revision || "";
      noteId.value = note.id;
      sourceAudio.value = note.audio_filename || "";
      title.value = note.title || "";
      tags.value = (note.tags || []).join(", ");
      initialFolderId = note.folder_id || "";
      setFolderSelectOptions(folderSelect, initialFolderId);
      setEditorContent(note.content || "");
      agentSavedEditorState = agentEditorState();
      hideMessage(message);
    } catch (error) {
      showMessage(message, error.message, "error");
    }
  } else {
    const draft = createMode ? {} : JSON.parse(sessionStorage.getItem("draftNote") || "{}");
    sourceAudio.value = draft.source_audio || "";
    initialFolderId = draft.folder_id || "";
    setFolderSelectOptions(folderSelect, initialFolderId);
    setEditorContent(draft.content || "");
  }
  agentEditorReady = true;
  noteEditor.contentEditable = "true";
  noteEditor.setAttribute("aria-readonly", "false");
  for (const field of [title, tags, folderSelect]) field.disabled = false;

  noteEditor.addEventListener("input", () => {
    syncContentFromEditor({ rerender: !isComposing });
  });
  noteEditor.addEventListener("compositionstart", () => {
    isComposing = true;
  });
  noteEditor.addEventListener("compositionend", () => {
    isComposing = false;
    syncContentFromEditor({ rerender: true });
  });
  noteEditor.addEventListener("blur", () => syncContentFromEditor({ rerender: true, restoreCaret: false }));
  noteEditor.addEventListener("paste", (event) => {
    event.preventDefault();
    const text = event.clipboardData?.getData("text/plain") || "";
    document.execCommand("insertText", false, text);
  });

  metadataToggleButton?.addEventListener("click", () => setMetadataPanelOpen(metadataPanel?.hidden));
  metadataCloseButton?.addEventListener("click", () => setMetadataPanelOpen(false));
  generateMetadataButton?.addEventListener("click", generateMetadata);
  applyMetadataButton?.addEventListener("click", applyMetadataSuggestion);
  cancelMetadataButton?.addEventListener("click", () => resetMetadataSuggestion());

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (isSaving) return;
    hideMessage(message);
    syncContentFromEditor();

    const payload = {
      title: title.value.trim(),
      tags: splitTags(tags.value),
      content: content.value.trim(),
      source_audio: sourceAudio.value,
      folder_id: folderSelect.value || "",
    };

    if (!payload.title) {
      setMetadataPanelOpen(true);
      showMessage(message, "请输入笔记标题", "error");
      title.focus();
      return;
    }
    if (!payload.content) {
      showMessage(message, "笔记内容不能为空", "error");
      noteEditor.focus();
      return;
    }

    const id = noteId.value;
    const url = id ? `/api/notes/${id}` : "/api/notes";
    const method = id ? "PUT" : "POST";

    isSaving = true;
    setButtonLoading(saveButton, true);
    try {
      const result = await requestJson(url, {
        method,
        headers: { "Content-Type": "application/json", ...(id ? { "If-Match": loadedRevision } : {}) },
        body: JSON.stringify(payload),
      });
      noteId.value = result.data?.id || noteId.value;
      loadedRevision = result.revision || loadedRevision;
      sessionStorage.removeItem("draftNote");
      if (result.data) {
        setEditorContent(result.data.content || payload.content);
        agentSavedEditorState = agentEditorState();
      }
      if (createMode && noteId.value) {
        window.location.assign(`/notes/${encodeURIComponent(noteId.value)}`);
        return;
      }
      showMessage(message, result.message || "保存成功，可以前往历史笔记查看。", "success");
    } catch (error) {
      showMessage(message, error.message, "error");
      if (["NOTE_CONFLICT", "NOTE_REVISION_REQUIRED"].includes(error.code)) {
        document.querySelector("#noteConflictRecovery").hidden = false;
      }
    } finally {
      isSaving = false;
      setButtonLoading(saveButton, false);
    }
  });

  document.querySelector("#reloadLatestNote")?.addEventListener("click", async () => {
    syncContentFromEditor();
    const draft = { note_id: noteId.value, title: title.value, tags: tags.value,
      content: content.value, folder_id: folderSelect.value,
      source_audio: sourceAudio.value, revision: loadedRevision };
    const key = `lectureMateConflictDraft:${noteId.value}:${Date.now()}`;
    try {
      // Save first. If storage fails, keep the editor untouched.
      sessionStorage.setItem(key, JSON.stringify(draft));
      const result = await requestJson(`/api/notes/${encodeURIComponent(noteId.value)}`);
      title.value = result.data.title; tags.value = (result.data.tags || []).join(", ");
      sourceAudio.value = result.data.audio_filename || "";
      setFolderSelectOptions(folderSelect, result.data.folder_id || "");
      setEditorContent(result.data.content || "");
      loadedRevision = result.revision || "";
      agentSavedEditorState = agentEditorState();
      document.querySelector("#noteConflictRecovery").hidden = true;
      const restore = document.querySelector("#restoreConflictDraft");
      restore.hidden = false;
      restore.onclick = () => {
        title.value = draft.title; tags.value = draft.tags;
        sourceAudio.value = draft.source_audio;
        setFolderSelectOptions(folderSelect, draft.folder_id);
        setEditorContent(draft.content);
        loadedRevision = draft.revision;
        showMessage(message, "已恢复旧草稿；保存前仍需处理版本冲突。", "warning");
        document.querySelector("#noteConflictRecovery").hidden = false;
      };
      showMessage(message, "已加载最新笔记，原编辑草稿已另存，可恢复或导出。", "success");
    } catch (error) { showMessage(message, error.message || "无法另存草稿，当前输入已保留", "error"); }
  });

  function editExportPayload() {
    syncContentFromEditor();
    return {
      title: title.value.trim() || "未命名笔记",
      tags: splitTags(tags.value),
      content: content.value,
      source_audio: sourceAudio.value,
      folder_id: folderSelect.value || "",
    };
  }

  exportButton.addEventListener("click", (event) => {
    event.stopPropagation();
    const shouldOpen = editExportMenu?.hidden;
    closeExportMenus(shouldOpen ? editExportMenu : null);
    setExportMenuOpen(exportButton, editExportMenu, Boolean(shouldOpen));
  });

  editExportMenu?.addEventListener("click", async (event) => {
    const option = event.target.closest("[data-edit-export-format]");
    if (!option) return;
    const format = option.dataset.editExportFormat;
    setExportMenuOpen(exportButton, editExportMenu, false);
    try {
      hideMessage(message);
      if (format === "txt" && !noteId.value) {
        downloadTxt(editExportPayload());
        showMessage(message, "TXT 导出完成，已开始下载", "success");
        return;
      }
      if (!noteId.value) {
        showMessage(message, "请先保存笔记后再导出 PDF 或 Word", "warning", 0);
        return;
      }
      setButtonLoading(exportButton, true);
      const result = await exportNoteFile(noteId.value, format);
      showMessage(message, `${result.format} 导出完成，已开始下载：${result.filename}`, "success", 3600);
    } catch (error) {
      showMessage(message, error.message || "导出失败，请稍后重试", "error", 0);
    } finally {
      setButtonLoading(exportButton, false);
    }
  });
  document.addEventListener("click", () => closeExportMenus());
}

function noteCardMarkup(note) {
  const preview = note.preview || "";
  return `
        <article class="note-card">
          <div class="note-main-meta">
            <h2>${escapeHtml(note.title)}</h2>
            ${note.source_type === "look" ? `<p class="muted">课堂笔记 · ${escapeHtml(note.source?.course_name || "Look")}${note.source?.lecture_date ? ` · ${escapeHtml(note.source.lecture_date)}` : ""}</p>` : ""}
            <div class="note-time-lines">
              <p class="muted">创建时间：${escapeHtml(note.created_at)}</p>
              <p class="muted">更新时间：${escapeHtml(note.updated_at)}</p>
            </div>
            <p class="muted">文件夹：${escapeHtml(folderDisplayName(note.folder_id))}</p>
          </div>
          <div class="note-content">
            <div class="tags">${formatTags(note.tags)}</div>
            <p class="note-preview">${escapeHtml(preview || "暂无正文内容")}</p>
          </div>
          <div class="card-actions">
            <a class="button" href="/notes/${encodeURIComponent(note.id)}">查看笔记</a>
            <button class="button danger" type="button" data-action="delete" data-id="${escapeHtml(note.id)}">删除笔记</button>
          </div>
          <div class="message card-message" data-card-message hidden></div>
        </article>
      `;
}

function lookNoteGroupKey(note) {
  const source = note.source || {};
  // One teaching class is identified by the Look account and stable class id,
  // so two classes with the same course name never share a group.
  return `${source.account_id || ""}:${source.course_id || ""}`;
}

function renderLookNoteGroups(notes) {
  const groups = new Map();
  notes.forEach((note) => {
    const source = note.source || {};
    const key = lookNoteGroupKey(note);
    if (!groups.has(key)) {
      groups.set(key, {
        name: source.course_name || "Look 课程",
        accountId: source.account_id || "",
        courseId: source.course_id || "",
        notes: [],
      });
    }
    groups.get(key).notes.push(note);
  });
  return [...groups.values()]
    .map((group) => `
        <section class="note-course-group">
          <div class="note-course-group-heading">
            <div>
              <h2>${escapeHtml(group.name)}</h2>
              <p class="muted">教学班 ${escapeHtml(group.courseId || "未知")}</p>
            </div>
            ${group.courseId ? `<a class="button" href="/look/courses/${encodeURIComponent(group.courseId)}${group.accountId ? `?account=${encodeURIComponent(group.accountId)}` : ""}">查看教学班</a>` : ""}
          </div>
          ${group.notes.map(noteCardMarkup).join("")}
        </section>
      `)
    .join("");
}

function renderNotes(notes) {
  const list = document.querySelector("#notesList");
  applySettings();

  if (!notes.length) {
    list.innerHTML = "<section class=\"panel empty-state\"><p class=\"muted\">暂无笔记。</p></section>";
    return;
  }

  // The course-note filter groups published work by teaching class; the mixed
  // "全部" view and manual notes keep the flat card list.
  const groupByCourse = notesState.sourceType === "look"
    && notes.every((note) => note.source_type === "look");
  list.innerHTML = groupByCourse
    ? renderLookNoteGroups(notes)
    : notes.map(noteCardMarkup).join("");
}

async function loadNotes(keyword = "", { render = true } = {}) {
  notesState.keyword = keyword;
  const folderQuery = folderQueryParam();
  const queryParts = [];
  if (keyword) queryParts.push(`q=${encodeURIComponent(keyword)}`);
  if (folderQuery) queryParts.push(folderQuery);
  if (notesState.sourceType) queryParts.push(`source_type=${encodeURIComponent(notesState.sourceType)}`);
  const query = queryParts.length ? `?${queryParts.join("&")}` : "";
  const url = keyword ? `/api/notes/search${query}` : `/api/notes${query}`;
  const result = await requestJson(url);
  notesState.notes = result.data || [];
  if (!notesState.folderId && !keyword) {
    notesState.uncategorizedCount = notesState.notes.filter((note) => !note.folder_id).length;
  }
  if (render) renderNotes(sortNotes(notesState.notes));
  return result;
}

function renderFolderFilters() {
  const folderList = document.querySelector("#folderList");
  if (!folderList) return;
  const systemFolders = [
    { id: "uncategorized", name: "未分类", note_count: notesState.uncategorizedCount },
  ];
  const folders = [...systemFolders, ...folderCache];

  folderList.innerHTML = folders
    .map((folder) => {
      const isSystemFolder = folder.id === "" || folder.id === "uncategorized";
      const isActive = notesState.folderId === folder.id;
      const countText = folder.note_count === "" || folder.note_count === undefined ? "" : `${folder.note_count} 条`;
      return `
        <article class="folder-chip${isActive ? " active" : ""}" data-folder-card="${escapeHtml(folder.id)}">
          <button class="folder-filter-button" type="button" data-folder-filter="${escapeHtml(folder.id)}">
            <span class="folder-name">${escapeHtml(folder.name)}</span>
            <span class="folder-count">${countText || (isActive ? "当前文件夹" : "筛选笔记")}</span>
          </button>
          ${isSystemFolder ? "" : `
            <div class="folder-actions">
              <button class="folder-menu-button" type="button" data-folder-menu="${escapeHtml(folder.id)}" aria-expanded="false" title="管理文件夹">
                <svg class="collection-icon" viewBox="0 0 24 24" aria-hidden="true">
                  <path d="M12 12h.01"></path>
                  <path d="M19 12h.01"></path>
                  <path d="M5 12h.01"></path>
                </svg>
              </button>
              <div class="folder-menu" hidden>
                <button class="folder-action-button" type="button" data-folder-action="rename" data-id="${escapeHtml(folder.id)}" data-name="${escapeHtml(folder.name)}">重命名</button>
                <button class="folder-action-button danger" type="button" data-folder-action="delete" data-id="${escapeHtml(folder.id)}" data-name="${escapeHtml(folder.name)}">删除文件夹</button>
              </div>
              <div class="folder-rename-popover" hidden>
                <form class="folder-rename-form" data-folder-rename-form data-id="${escapeHtml(folder.id)}">
                  <input class="input folder-rename-input" type="text" maxlength="30" value="${escapeHtml(folder.name)}" aria-label="文件夹名称">
                  <div class="folder-rename-actions">
                    <button class="button primary" type="submit" data-folder-rename-save data-idle-text="保存" data-loading-text="保存中...">保存</button>
                    <button class="button" type="button" data-folder-rename-cancel>取消</button>
                  </div>
                </form>
              </div>
            </div>
          `}
        </article>
      `;
    })
    .join("");
}

async function refreshFoldersAndNotes(messageElement, keyword = notesState.keyword) {
  const [, result] = await Promise.all([loadFolders(), loadNotes(keyword, { render: false })]);
  renderNotes(sortNotes(notesState.notes));
  renderFolderFilters();
  if (messageElement) hideMessage(messageElement);
  return result;
}

async function initNotesPage() {
  window.addEventListener("agent-note-moved", () => {
    refreshFoldersAndNotes().catch(() => {});
  });
  window.addEventListener("agent-note-saved", () => {
    refreshFoldersAndNotes().catch(() => {});
  });
  const pageHeading = document.querySelector(".page-heading");
  const controlPanel = document.querySelector(".notes-control-panel");
  const foldersToggleButton = document.querySelector("#foldersToggleButton");
  const allNotesButton = document.querySelector("#allNotesButton");
  const lookNotesButton = document.querySelector("#lookNotesButton");
  const manualNotesButton = document.querySelector("#manualNotesButton");
  const createFolderToggleButton = document.querySelector("#createFolderToggleButton");
  const searchToggleButton = document.querySelector("#searchToggleButton");
  const sortToggleButton = document.querySelector("#sortToggleButton");
  const createFolderPanel = document.querySelector("#createFolderPanel");
  const searchPanel = document.querySelector("#searchPanel");
  const sortPanel = document.querySelector("#sortPanel");
  const folderShelf = document.querySelector("#folderShelf");
  const searchForm = document.querySelector("#searchForm");
  const searchInput = document.querySelector("#searchInput");
  const clearButton = document.querySelector("#clearSearchButton");
  const sortFieldSelect = document.querySelector("#sortFieldSelect");
  const sortDirectionSelect = document.querySelector("#sortDirectionSelect");
  const folderList = document.querySelector("#folderList");
  const folderCreateForm = document.querySelector("#folderCreateForm");
  const folderNameInput = document.querySelector("#folderNameInput");
  const createFolderButton = document.querySelector("#createFolderButton");
  const cancelFolderEditButton = document.querySelector("#cancelFolderEditButton");
  const folderMessage = document.querySelector("#folderMessage");
  const message = document.querySelector("#notesMessage");
  const folderBreadcrumb = document.querySelector("#folderBreadcrumb");
  const folderBackButton = document.querySelector("#folderBackButton");
  const folderBreadcrumbName = document.querySelector("#folderBreadcrumbName");
  const list = document.querySelector("#notesList");
  const detail = document.querySelector("#noteDetail");
  window.addEventListener("agent-note-deleted", (event) => {
    if (currentDetailNote?.id === event.detail?.noteId) {
      detail.hidden = true;
      currentDetailNote = null;
    }
    refreshFoldersAndNotes(null, searchInput.value.trim()).catch(() => {});
  });
  const detailTitle = document.querySelector("#detailTitle");
  const detailMeta = document.querySelector("#detailMeta");
  const detailTags = document.querySelector("#detailTags");
  const detailAnalysis = document.querySelector("#detailAnalysis");
  const analyzeDetailButton = document.querySelector("#analyzeDetailButton");
  const detailMessage = document.querySelector("#detailMessage");
  const detailContent = document.querySelector("#detailContent");
  const detailAudioPanel = document.querySelector("#detailAudioPanel");
  const detailAudioPlayer = document.querySelector("#detailAudioPlayer");
  const detailSyncStatus = document.querySelector("#detailSyncStatus");
  const detailEditLink = document.querySelector("#detailEditLink");
  const viewingId = document.body.dataset.noteId || getQueryParam("view");
  notesState.folderId = getQueryParam("folder_id") || "";
  notesState.keyword = "";
  notesState.sortField = sortFieldSelect?.value || "updated_at";
  notesState.sortDirection = sortDirectionSelect?.value || "desc";
  const detailElements = {
    title: detailTitle,
    meta: detailMeta,
    tags: detailTags,
    analysis: detailAnalysis,
    content: detailContent,
    audioPanel: detailAudioPanel,
    audioPlayer: detailAudioPlayer,
    syncStatus: detailSyncStatus,
    editLink: detailEditLink,
  };

  function setPanelOpen(button, panel, open) {
    if (!button || !panel) return;
    button.classList.toggle("active", open);
    button.setAttribute("aria-expanded", String(open));
    panel.hidden = !open;
  }

  function closeFloatingPanels(except = "") {
    if (except !== "create") setPanelOpen(createFolderToggleButton, createFolderPanel, false);
    if (except !== "search") setPanelOpen(searchToggleButton, searchPanel, false);
    if (except !== "sort") setPanelOpen(sortToggleButton, sortPanel, false);
  }

  function updateCollectionToolbar() {
    const folderShelfOpen = !folderShelf?.hidden;
    foldersToggleButton?.classList.toggle("active", folderShelfOpen || Boolean(notesState.folderId));
    foldersToggleButton?.setAttribute("aria-expanded", String(folderShelfOpen));
    allNotesButton?.classList.toggle("active", !notesState.folderId && !folderShelfOpen && !notesState.sourceType);
    lookNotesButton?.classList.toggle("active", notesState.sourceType === "look");
    manualNotesButton?.classList.toggle("active", notesState.sourceType === "manual");
    if (list) list.hidden = folderShelfOpen;
    if (folderBreadcrumb) folderBreadcrumb.hidden = folderShelfOpen || !notesState.folderId;
    if (folderBreadcrumbName) folderBreadcrumbName.textContent = folderDisplayName(notesState.folderId);
    if (message) message.hidden = folderShelfOpen || message.hidden;
  }

  function closeFolderMenus() {
    folderList?.querySelectorAll("[data-folder-card]").forEach((card) => {
      const menu = card.querySelector(".folder-menu");
      const renamePopover = card.querySelector(".folder-rename-popover");
      const button = card.querySelector("[data-folder-menu]");
      card.dataset.menuOpen = "false";
      if (menu) menu.hidden = true;
      if (renamePopover) renamePopover.hidden = true;
      if (button) {
        button.classList.remove("active");
        button.setAttribute("aria-expanded", "false");
      }
    });
  }

  if (viewingId) {
    pageHeading.hidden = true;
    controlPanel.hidden = true;
    list.hidden = true;
    detail.hidden = false;
    detail.classList.add("full-page-detail");
    try {
      await loadFolders();
      const note = await fetchNoteWithOptionalReport(viewingId);
      fillNoteDetail(note, detailElements);
      hideMessage(detailMessage);
    } catch (error) {
      controlPanel.hidden = false;
      showMessage(detailMessage, error.message, "error");
    }
    analyzeDetailButton?.addEventListener("click", async () => {
      if (!currentDetailNote) return;
      try {
        setButtonLoading(analyzeDetailButton, true);
        const result = await requestJson(`/api/notes/${encodeURIComponent(currentDetailNote.id)}/analyze`, { method: "POST" });
        fillNoteDetail(result.data?.note || currentDetailNote, detailElements);
        showMessage(detailMessage, result.message || "课堂分析完成", "success", 3600);
      } catch (error) {
        showMessage(detailMessage, error.message || "课堂分析失败", "error", 0);
      } finally {
        setButtonLoading(analyzeDetailButton, false);
      }
    });
    document.addEventListener("click", () => closeExportMenus());

    detailContent?.addEventListener("click", (event) => {
      const segment = event.target.closest(".sync-text-segment");
      if (!segment || !detailAudioPlayer) return;
      const start = Number(segment.dataset.syncStart);
      if (!Number.isFinite(start)) return;
      detailAudioPlayer.currentTime = start;
      updateSynchronizedHighlight(detailAudioPlayer, detailContent);
      detailAudioPlayer.play().catch(() => {});
    });
    detailAudioPlayer?.addEventListener("timeupdate", () => updateSynchronizedHighlight(detailAudioPlayer, detailContent));
    detailAudioPlayer?.addEventListener("seeked", () => updateSynchronizedHighlight(detailAudioPlayer, detailContent));
    detailAudioPlayer?.addEventListener("ended", () => {
      detailContent?.querySelectorAll(".sync-text-segment.active").forEach((segment) => segment.classList.remove("active"));
    });
    return;
  }

  try {
    await refreshFoldersAndNotes(message);
    updateCollectionToolbar();
  } catch (error) {
    showMessage(message, error.message, "error");
  }

  foldersToggleButton?.addEventListener("click", () => {
    if (notesState.folderId && folderShelf.hidden) {
      closeFloatingPanels();
      closeFolderMenus();
      updateCollectionToolbar();
      return;
    }
    if (folderShelf) folderShelf.hidden = false;
    closeFloatingPanels();
    closeFolderMenus();
    updateCollectionToolbar();
  });

  folderBackButton?.addEventListener("click", () => {
    if (folderShelf) folderShelf.hidden = false;
    closeFloatingPanels();
    closeFolderMenus();
    updateCollectionToolbar();
  });

  allNotesButton?.addEventListener("click", async () => {
    notesState.folderId = "";
    notesState.sourceType = "";
    if (folderShelf) folderShelf.hidden = true;
    closeFloatingPanels();
    closeFolderMenus();
    try {
      await refreshFoldersAndNotes(message, searchInput.value.trim());
      updateCollectionToolbar();
    } catch (error) {
      showMessage(message, error.message, "error");
    }
  });

  async function applySourceFilter(sourceType = "") {
    notesState.folderId = "";
    notesState.sourceType = sourceType;
    if (folderShelf) folderShelf.hidden = true;
    try { await loadNotes(searchInput.value.trim()); updateCollectionToolbar(); }
    catch (error) { showMessage(message, error.message, "error"); }
  }
  lookNotesButton?.addEventListener("click", () => applySourceFilter("look"));
  manualNotesButton?.addEventListener("click", () => applySourceFilter("manual"));

  createFolderToggleButton?.addEventListener("click", () => {
    const shouldOpen = createFolderPanel.hidden;
    closeFloatingPanels(shouldOpen ? "create" : "");
    setPanelOpen(createFolderToggleButton, createFolderPanel, shouldOpen);
    if (shouldOpen) {
      setFolderFormMode();
      folderNameInput.focus();
    }
  });

  [createFolderPanel, searchPanel, sortPanel].forEach((panel) => {
    panel?.addEventListener("click", (event) => event.stopPropagation());
  });

  searchToggleButton?.addEventListener("click", () => {
    const shouldOpen = searchPanel.hidden;
    closeFloatingPanels(shouldOpen ? "search" : "");
    setPanelOpen(searchToggleButton, searchPanel, shouldOpen);
    if (shouldOpen) searchInput.focus();
  });

  sortToggleButton?.addEventListener("click", () => {
    const shouldOpen = sortPanel.hidden;
    closeFloatingPanels(shouldOpen ? "sort" : "");
    setPanelOpen(sortToggleButton, sortPanel, shouldOpen);
  });

  sortFieldSelect?.addEventListener("change", () => {
    notesState.sortField = sortFieldSelect.value;
    renderNotes(sortNotes(notesState.notes));
  });

  sortDirectionSelect?.addEventListener("change", () => {
    notesState.sortDirection = sortDirectionSelect.value;
    renderNotes(sortNotes(notesState.notes));
  });

  function setFolderFormMode() {
    folderNameInput.value = "";
    folderNameInput.placeholder = "新建文件夹";
    createFolderButton.dataset.idleText = "新建";
    createFolderButton.dataset.loadingText = "新建中...";
    createFolderButton.textContent = createFolderButton.dataset.idleText;
    cancelFolderEditButton.hidden = true;
  }

  cancelFolderEditButton?.addEventListener("click", () => {
    setFolderFormMode();
    hideMessage(folderMessage);
  });

  folderCreateForm?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const name = folderNameInput.value.trim();
    hideMessage(folderMessage);
    if (!name) {
      showMessage(folderMessage, "请输入文件夹名称", "error");
      folderNameInput.focus();
      return;
    }

    setButtonLoading(createFolderButton, true);
    try {
      const result = await requestJson("/api/folders", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      setFolderFormMode();
      showMessage(folderMessage, result.message || "操作成功", "success");
      await refreshFoldersAndNotes(null);
      updateCollectionToolbar();
    } catch (error) {
      showMessage(folderMessage, error.message, "error");
    } finally {
      setButtonLoading(createFolderButton, false);
    }
  });

  folderList?.addEventListener("click", async (event) => {
    const cancelRenameButton = event.target.closest("[data-folder-rename-cancel]");
    const filterButton = event.target.closest("[data-folder-filter]");
    const menuButton = event.target.closest("[data-folder-menu]");
    const actionButton = event.target.closest("[data-folder-action]");

    if (cancelRenameButton) {
      event.stopPropagation();
      const popover = cancelRenameButton.closest(".folder-rename-popover");
      if (popover) popover.hidden = true;
      return;
    }

    if (menuButton) {
      event.stopPropagation();
      const card = menuButton.closest("[data-folder-card]");
      const menu = card?.querySelector(".folder-menu");
      const shouldOpen = menu?.hidden;
      closeFolderMenus();
      if (card && menu) {
        card.dataset.menuOpen = String(shouldOpen);
        menu.hidden = !shouldOpen;
        menuButton.classList.toggle("active", Boolean(shouldOpen));
        menuButton.setAttribute("aria-expanded", String(Boolean(shouldOpen)));
      }
      return;
    }

    if (filterButton && !actionButton) {
      notesState.folderId = filterButton.dataset.folderFilter || "";
      if (folderShelf) folderShelf.hidden = true;
      closeFloatingPanels();
      closeFolderMenus();
      hideMessage(folderMessage);
      hideMessage(message);
      try {
        await refreshFoldersAndNotes(null, searchInput.value.trim());
        updateCollectionToolbar();
      } catch (error) {
        showMessage(message, error.message, "error");
      }
      return;
    }

    if (!actionButton) return;
    const folderId = actionButton.dataset.id;
    const folderName = actionButton.dataset.name || "";

    if (actionButton.dataset.folderAction === "rename") {
      event.stopPropagation();
      const card = actionButton.closest("[data-folder-card]");
      const renamePopover = card?.querySelector(".folder-rename-popover");
      const renameInput = card?.querySelector(".folder-rename-input");
      closeFolderMenus();
      closeFloatingPanels();
      if (renamePopover) renamePopover.hidden = false;
      if (renameInput) {
        renameInput.value = folderName;
        renameInput.focus();
        renameInput.select();
      }
      return;
    }

    if (actionButton.dataset.folderAction === "delete") {
      const confirmed = window.confirm(`确定删除“${folderName}”吗？该文件夹下的笔记会移动到未分类。`);
      if (!confirmed) return;
      actionButton.disabled = true;
      showMessage(folderMessage, "正在删除文件夹...", "info");
      try {
        const result = await requestJson(`/api/folders/${encodeURIComponent(folderId)}`, { method: "DELETE" });
        if (notesState.folderId === folderId) notesState.folderId = "uncategorized";
        showMessage(folderMessage, result.message || "文件夹已删除，相关笔记已移动到未分类", "success");
        await refreshFoldersAndNotes(null, searchInput.value.trim());
        updateCollectionToolbar();
      } catch (error) {
        showMessage(folderMessage, error.message, "error");
      } finally {
        actionButton.disabled = false;
      }
    }
  });

  folderList?.addEventListener("submit", async (event) => {
    const form = event.target.closest("[data-folder-rename-form]");
    if (!form) return;
    event.preventDefault();
    const folderId = form.dataset.id;
    const input = form.querySelector(".folder-rename-input");
    const saveButton = form.querySelector("[data-folder-rename-save]");
    const name = input?.value.trim() || "";
    if (!name) {
      input?.focus();
      return;
    }

    setButtonLoading(saveButton, true);
    try {
      await requestJson(`/api/folders/${encodeURIComponent(folderId)}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      closeFolderMenus();
      await refreshFoldersAndNotes(null, searchInput.value.trim());
      updateCollectionToolbar();
    } catch (error) {
      showMessage(folderMessage, error.message, "error");
    } finally {
      setButtonLoading(saveButton, false);
    }
  });

  document.addEventListener("click", (event) => {
    if (!folderList?.contains(event.target)) closeFolderMenus();
  });

  searchForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const keyword = searchInput.value.trim();
    try {
      const result = await loadNotes(keyword);
      renderFolderFilters();
      const count = (result.data || []).length;
      const type = count ? "success" : "warning";
      showMessage(message, `${result.message}，共 ${count} 条结果。`, type);
    } catch (error) {
      showMessage(message, error.message, "error");
    }
  });

  clearButton.addEventListener("click", async () => {
    searchInput.value = "";
    detail.hidden = true;
    currentDetailNote = null;
    try {
      await loadNotes();
      renderFolderFilters();
      hideMessage(message);
    } catch (error) {
      showMessage(message, error.message, "error");
    }
  });

  list.addEventListener("click", async (event) => {
    const target = event.target.closest("[data-action]");
    if (!target) return;

    const id = target.dataset.id;
    const card = target.closest(".note-card");
    const cardMessage = card?.querySelector("[data-card-message]");

    if (target.dataset.action === "export-menu") {
      event.stopPropagation();
      const menu = target.closest(".export-menu-wrap")?.querySelector(".export-menu");
      const shouldOpen = menu?.hidden;
      closeExportMenus(shouldOpen ? menu : null);
      setExportMenuOpen(target, menu, Boolean(shouldOpen));
      return;
    }

    if (target.dataset.action === "export-format") {
      event.stopPropagation();
      const menu = target.closest(".export-menu");
      const toggle = target.closest(".export-menu-wrap")?.querySelector("[data-action='export-menu']");
      setExportMenuOpen(toggle, menu, false);
      target.disabled = true;
      hideMessage(cardMessage);
      showMessage(cardMessage, "正在准备导出...", "info");
      try {
        const result = await exportNoteFile(id, target.dataset.format || "txt");
        showMessage(cardMessage, `${result.format} 导出完成，已开始下载：${result.filename}`, "success", 3600);
      } catch (error) {
        showMessage(cardMessage, error.message || "导出失败，请稍后重试", "error", 0);
      } finally {
        target.disabled = false;
      }
      return;
    }

    if (target.dataset.action === "delete") {
      const note = notesState.notes.find((item) => item.id === id);
      try {
        await requestJson(`/api/notes/${encodeURIComponent(id)}`);
      } catch (error) {
        showMessage(cardMessage, error.message, "error");
        return;
      }
      const confirmed = window.confirm(note?.source_type === "look"
        ? "确定隐藏这条课堂笔记吗？课堂原始产物仍保留，恢复取决于 Look 账号权限及有效产物。"
        : "确定要删除这条笔记吗？删除后无法恢复。");
      if (!confirmed) return;

      target.disabled = true;
      showMessage(cardMessage, "正在删除笔记...", "info");
      try {
        const result = await requestJson(`/api/notes/${encodeURIComponent(id)}`, { method: "DELETE" });
        showMessage(cardMessage, result.message || "删除成功", "success", 1600);
        detail.hidden = true;
        currentDetailNote = null;
        setTimeout(async () => {
          try {
            await refreshFoldersAndNotes(null, searchInput.value.trim());
          } catch (error) {
            showMessage(cardMessage, error.message, "error");
            target.disabled = false;
          }
        }, 1600);
      } catch (error) {
        showMessage(cardMessage, error.message, "error");
        target.disabled = false;
      }
    }

    if (target.dataset.action === "export") {
      target.disabled = true;
      showMessage(cardMessage, "正在准备导出...", "info");
      try {
        const result = await exportNoteFile(id, "txt");
        showMessage(cardMessage, `${result.format} 导出完成，已开始下载：${result.filename}`, "success", 3600);
      } catch (error) {
        showMessage(cardMessage, error.message, "error");
      } finally {
        target.disabled = false;
      }
    }
  });

  document.addEventListener("click", () => closeExportMenus());
}

async function initLoginPage() {
  const form = document.querySelector("#loginForm");
  const username = document.querySelector("#loginUsername");
  const password = document.querySelector("#loginPassword");
  const message = document.querySelector("#loginMessage");
  const button = document.querySelector("#loginButton");
  let isSubmitting = false;

  if (currentUser) {
    window.location.href = returnTarget();
    return;
  }

  try {
    const authMessage = sessionStorage.getItem("authMessage");
    if (authMessage) {
      showMessage(message, authMessage, "warning", 0);
      sessionStorage.removeItem("authMessage");
    }
  } catch (error) {
    // 忽略无法读取临时提示的情况。
  }

  form?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (isSubmitting) return;
    hideMessage(message);

    const payload = {
      username: username.value.trim(),
      password: password.value,
    };

    if (!payload.username) {
      showMessage(message, "请输入用户名", "error");
      username.focus();
      return;
    }
    if (!payload.password) {
      showMessage(message, "请输入密码", "error");
      password.focus();
      return;
    }

    isSubmitting = true;
    setButtonLoading(button, true);
    try {
      await requestJson("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        skipAuthRedirect: true,
      });
      window.location.href = returnTarget();
    } catch (error) {
      showMessage(message, error.message, "error");
    } finally {
      isSubmitting = false;
      setButtonLoading(button, false);
    }
  });
}

async function initRegisterPage() {
  const form = document.querySelector("#registerForm");
  const username = document.querySelector("#registerUsername");
  const displayName = document.querySelector("#registerDisplayName");
  const password = document.querySelector("#registerPassword");
  const message = document.querySelector("#registerMessage");
  const button = document.querySelector("#registerButton");
  let isSubmitting = false;

  if (currentUser) {
    window.location.href = returnTarget();
    return;
  }

  form?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (isSubmitting) return;
    hideMessage(message);

    const payload = {
      username: username.value.trim(),
      display_name: displayName.value.trim(),
      password: password.value,
    };

    if (!payload.username) {
      showMessage(message, "请输入用户名", "error");
      username.focus();
      return;
    }
    if (payload.password.length < 6) {
      showMessage(message, "密码长度至少 6 位", "error");
      password.focus();
      return;
    }

    isSubmitting = true;
    setButtonLoading(button, true);
    try {
      const result = await requestJson("/api/auth/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        skipAuthRedirect: true,
      });
      showMessage(message, result.message || "注册成功，请登录", "success", 0);
      setTimeout(() => {
        window.location.href = `/login?return=${encodeURIComponent(returnTarget())}`;
      }, 900);
    } catch (error) {
      showMessage(message, error.message, "error");
    } finally {
      isSubmitting = false;
      setButtonLoading(button, false);
    }
  });
}

async function bootstrap() {
  initSettings();
  await initAuthNavigation();

  if (page === "login") {
    initLoginPage();
    return;
  }
  if (page === "register") {
    initRegisterPage();
    return;
  }

  if (["index", "edit", "notes", "look", "note-detail"].includes(page) && !currentUser) {
    redirectToLogin("请先登录后继续使用");
    return;
  }

  if (page === "index") initIndexPage();
  if (page === "edit") initEditPage();
  if (page === "notes") initNotesPage();
}

bootstrap();
