(function () {
  // Shared by the browser extension and the Electron Look window. Keep media
  // recognition here so both capture paths make the same decisions.
  const LOOK_ORIGIN = "https://look.tongji.edu.cn";

  function parseUrl(value) {
    try {
      return new URL(value);
    } catch {
      return null;
    }
  }

  function replayPage(value, origin) {
    const url = parseUrl(value);
    if (url?.origin !== origin || url.pathname !== "/livingroom") return "";
    const course = url.searchParams.get("course_id");
    const lecture = url.searchParams.get("sub_id");
    return course && lecture ? JSON.stringify([course, lecture]) : "";
  }

  function mediaUrl(value, origin) {
    const url = parseUrl(value);
    if (url?.protocol !== "https:" || url.origin !== origin || url.username || url.password) return "";
    url.hash = "";
    return url.href;
  }

  function isMp4Path(url) {
    return /\.mp4$/i.test(new URL(url).pathname);
  }

  function header(headers, name) {
    if (Array.isArray(headers)) {
      return String(headers.find(({ name: key }) => key.toLowerCase() === name)?.value || "").trim();
    }
    if (typeof headers?.get === "function") return headers.get(name)?.trim() || "";
    const key = Object.keys(headers || {}).find((key) => key.toLowerCase() === name);
    return key ? String(headers[key][0] || "").trim() : "";
  }

  function inspectMediaResponse(details, origin) {
    if (details.method !== "GET" || details.resourceType !== "media") return null;
    const url = mediaUrl(details.url, origin);
    if (!url) return null;

    const mime = header(details.responseHeaders, "content-type").split(";")[0].trim().toLowerCase();
    if (/\/(?:preview|previews|preview-media)(?:\/|$)/i.test(new URL(url).pathname)) return null;
    const mp4Path = isMp4Path(url);
    if (mime !== "video/mp4" && !(mp4Path && (!mime || mime === "application/octet-stream"))) return null;

    const length = Number(header(details.responseHeaders, "content-length"));
    let total = length;
    if (details.statusCode === 206) {
      const range = /^bytes (\d+)-(\d+)\/(\d+)$/i.exec(header(details.responseHeaders, "content-range"));
      if (!range) return null;
      const [start, end, fullLength] = range.slice(1).map(Number);
      if (start > end || end >= fullLength || (length && length !== end - start + 1)) return null;
      total = fullLength;
    } else if (details.statusCode !== 200 || header(details.responseHeaders, "content-range")) {
      return null;
    }
    if (!Number.isSafeInteger(total) || total <= 0) return null;
    return { url, total, mime, status: details.statusCode };
  }

  function playerSnapshot() {
    const player = document.querySelector("#cmc_cmcPlayer_container video#cmc_player_video") ||
      document.querySelector("video#cmc_player_video");
    if (!player?.played.length || !Number.isFinite(player.duration) || player.duration <= 0) return null;
    if (/申请选听|无课程管理权限|无观看权限|试看结束|仅供预览/.test(document.body.innerText)) return null;
    return { url: player.currentSrc || player.src, duration: player.duration, title: document.title.slice(0, 160) };
  }

  function mergeMediaResponse(previous, candidate) {
    const conflict = Boolean(previous?.conflict || (previous && previous.total !== candidate.total));
    return {
      ...candidate,
      requests: (previous?.requests || 0) + 1,
      partial: candidate.status === 206 || Boolean(previous?.partial),
      conflict,
    };
  }

  function formatDuration(seconds) {
    const whole = Math.floor(seconds);
    return [Math.floor(whole / 3600), Math.floor(whole / 60) % 60, whole % 60]
      .map((part) => String(part).padStart(2, "0")).join(":");
  }

  const lookMedia = {
    LOOK_ORIGIN, inspectMediaResponse, isMp4Path, mediaUrl, parseUrl, replayPage, playerSnapshot,
    mergeMediaResponse, formatDuration,
  };
  if (typeof module === "object") module.exports = lookMedia;
  else globalThis.LectureMateLookMedia = lookMedia;
}());
