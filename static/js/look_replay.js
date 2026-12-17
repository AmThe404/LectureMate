(() => {
  const replay = document.querySelector("#lookReplay");
  const video = document.querySelector("#lookReplayVideo");
  const status = document.querySelector("#lookReplayStatus");
  const retry = document.querySelector("#lookReplayRetry");
  const captions = document.querySelector("#lookReplayCaptions");
  const captionStatus = document.querySelector("#lookReplayCaptionStatus");
  const captionToggle = document.querySelector("#lookReplayCaptionToggle");
  const course = document.querySelector("#lookReplayCourse");
  const title = document.querySelector("#lookReplayTitle");
  const notices = document.querySelector("#lookReplayNotices");
  const noticeStatus = document.querySelector("#lookReplayNoticeStatus");
  const official = document.querySelector("#lookReplayOfficial");
  const start = new URLSearchParams(location.search).get("t") || "";
  let position = /^\d+(?:\.\d+)?$/.test(start) && Number.isFinite(Number(start)) ? Number(start) : 0;
  let request;
  let noticeRequest;

  function setStatus(message, canRetry = false) {
    status.textContent = message;
    status.hidden = !message;
    retry.hidden = !canRetry;
  }

  function useOfficialEntry(url) {
    if (!official || !url) return;
    official.href = url;
  }

  function setNoticeStatus(message) {
    if (!noticeStatus) return;
    noticeStatus.textContent = message;
    noticeStatus.hidden = !message;
  }

  function replayNotice(start) {
    const target = Math.max(0, start - 3);
    if (video.readyState > 0 && start >= video.duration) {
      setNoticeStatus("该通知的时间超出视频范围。");
      return;
    }
    position = target;
    if (video.readyState > 0) video.currentTime = target;
    setNoticeStatus("");
    video.scrollIntoView({ block: "center" });
  }

  async function loadNotifications() {
    if (!notices || !noticeStatus || !replay.dataset.noticesUrl) return;
    noticeRequest?.abort();
    const controller = new AbortController();
    noticeRequest = controller;
    notices.replaceChildren();
    setNoticeStatus("正在读取课堂通知…");
    const timer = window.setTimeout(() => controller.abort(), 90000);
    try {
      const response = await fetch(replay.dataset.noticesUrl, { signal: controller.signal, cache: "no-store" });
      const result = await response.json();
      if (noticeRequest !== controller) return;
      if (!response.ok || !result.success) throw new Error("notice request failed");
      const count = renderLectureNotifications(notices, result.data.notifications, { onReplay: replayNotice, showCategory: true });
      setNoticeStatus(count ? "" : "这节课暂无已发布的课堂通知。");
    } catch {
      if (noticeRequest === controller) setNoticeStatus("课堂通知暂时无法读取，视频仍可播放。");
    } finally {
      window.clearTimeout(timer);
      if (noticeRequest === controller) noticeRequest = null;
    }
  }

  function syncCaptionToggle() {
    captionToggle.setAttribute("aria-pressed", String(captions.track.mode === "showing"));
  }

  function showCaptionResult(available, message = "") {
    captionToggle.hidden = !available;
    captionStatus.textContent = message;
    captionStatus.hidden = !message;
    syncCaptionToggle();
  }

  if (captions && captionToggle && captionStatus) {
    captions.addEventListener("load", () => {
      const available = Boolean(captions.track.cues?.length);
      if (captions.track.mode === "hidden") captions.track.mode = "disabled";
      showCaptionResult(available, available ? "" : "这节课暂无已发布字幕。");
    });
    captions.addEventListener("error", () => {
      captions.track.mode = "disabled";
      showCaptionResult(false, "字幕暂时无法加载，视频仍可播放。");
    });
    captionToggle.addEventListener("click", () => {
      captions.track.mode = captions.track.mode === "showing" ? "disabled" : "showing";
      syncCaptionToggle();
    });
    video.textTracks.addEventListener("change", syncCaptionToggle);
  }

  function releaseVideo() {
    if (!video.hasAttribute("src")) return;
    video.pause();
    video.removeAttribute("src");
    video.load();
    video.hidden = true;
  }

  async function load() {
    request?.abort();
    const controller = new AbortController();
    request = controller;
    releaseVideo();
    setStatus("正在获取回放…");
    const timer = window.setTimeout(() => controller.abort(), 90000);
    try {
      const response = await fetch(replay.dataset.replayUrl, { signal: controller.signal, cache: "no-store" });
      const data = await response.json();
      if (request !== controller) return;
      if (!response.ok || !data.success) {
        const failure = data.data || {};
        useOfficialEntry(failure.official_url);
        setStatus(data.message || "暂时无法获取回放，请重试。", true);
        return;
      }
      title.textContent = data.data.lecture_title || "课堂回放";
      course.textContent = data.data.course_name || "";
      course.hidden = !course.textContent;
      const media = new URL(data.data.url);
      if (media.protocol !== "https:") {
        setStatus("此回放地址无法在应用内安全播放，请去 Look 观看。");
        return;
      }
      const path = media.pathname.toLowerCase();
      // The backend classifies the resolved address from its path and response
      // type; the path check keeps older responses working.
      const mediaType = data.data.media_type
        || (path.endsWith(".m3u8") ? "hls" : path.endsWith(".mp4") ? "mp4" : "");
      if (mediaType === "hls") {
        setStatus("该回放是 HLS 格式，当前播放器暂不支持在应用内播放。请使用下方的 Look 官方入口。");
        return;
      }
      if (mediaType !== "mp4") {
        setStatus("此回放格式暂无法在应用内播放，请去 Look 观看。");
        return;
      }
      setStatus("正在加载视频…");
      video.src = media.href;
      video.hidden = false;
      if (captions && captions.readyState === 0 && captions.track.mode === "disabled") captions.track.mode = "hidden";
    } catch (error) {
      if (request !== controller) return;
      setStatus(error.name === "AbortError" ? "获取回放超时，请重试。" : "暂时无法获取回放，请重试。", true);
    } finally {
      window.clearTimeout(timer);
      if (request === controller) request = null;
    }
  }

  video.addEventListener("loadedmetadata", () => {
    if (!video.hasAttribute("src")) return;
    if (position < video.duration && position !== video.currentTime) video.currentTime = position;
    setStatus("");
  });
  video.addEventListener("error", () => {
    if (!video.hasAttribute("src")) return;
    if (video.currentTime > 0) position = video.currentTime;
    releaseVideo();
    setStatus("视频暂时无法播放。可以重试获取回放地址，或去 Look 观看。", true);
  });
  retry.addEventListener("click", load);
  window.addEventListener("pagehide", () => {
    request?.abort();
    request = null;
    noticeRequest?.abort();
    noticeRequest = null;
    if (video.currentTime > 0) position = video.currentTime;
    releaseVideo();
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      load();
      loadNotifications();
    }
  });
  load();
  loadNotifications();
})();
