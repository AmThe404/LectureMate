const fs = require("node:fs/promises");
const path = require("node:path");

function startDownload(contents, url, savePath, origin, signal, onProgress) {
  return new Promise((resolve, reject) => {
    const session = contents.session;
    let item;
    const timeout = setTimeout(() => finish(new Error("下载请求超时")), 30_000);

    function cleanup() {
      clearTimeout(timeout);
      session.removeListener("will-download", willDownload);
      signal.removeEventListener("abort", cancel);
    }

    function finish(error, bytes) {
      cleanup();
      if (error) reject(error);
      else resolve(bytes);
    }

    function cancel() {
      if (item) item.cancel();
      else finish(new Error("已取消下载"));
    }

    function willDownload(event, candidate, sender) {
      const urls = candidate.getURLChain();
      if (sender !== contents || urls[0] !== url) return;
      clearTimeout(timeout);
      session.removeListener("will-download", willDownload);
      const mime = candidate.getMimeType().toLowerCase();
      if (!urls.every((value) => new URL(value).origin === origin) ||
          !["video/mp4", "application/octet-stream"].includes(mime)) {
        event.preventDefault();
        finish(new Error("下载响应不是同一 Look 会话的 MP4"));
        return;
      }
      item = candidate;
      item.setSavePath(savePath);
      item.on("updated", (_event, state) => {
        if (state === "interrupted") item.cancel();
        else onProgress(item.getReceivedBytes());
      });
      item.once("done", (_event, state) => {
        if (state === "completed") finish(null, item.getReceivedBytes());
        else finish(new Error("录像下载中断，请回到课次重新播放后重试"));
      });
    }

    session.on("will-download", willDownload);
    signal.addEventListener("abort", cancel, { once: true });
    if (signal.aborted || contents.isDestroyed()) {
      cancel();
      return;
    }
    try {
      contents.downloadURL(url);
    } catch {
      finish(new Error("无法启动录像下载"));
    }
  });
}

async function fetchReplay(contents, media, savePath, origin, signal, onProgress) {
  const session = contents.session;
  if (!session || typeof session.fetch !== "function") throw new Error("无法启动录像下载");
  if (signal.aborted || contents.isDestroyed()) throw new Error("已取消下载");

  const timeoutController = new AbortController();
  const timeout = setTimeout(() => timeoutController.abort(), 30_000);
  const abort = () => timeoutController.abort();
  signal.addEventListener("abort", abort, { once: true });
  let response;
  try {
    response = await session.fetch(media.url, { cache: "no-store", signal: timeoutController.signal });
  } catch (error) {
    if (signal.aborted) throw new Error("已取消下载");
    if (timeoutController.signal.aborted) throw new Error("下载请求超时");
    throw new Error("录像下载中断，请回到课次重新播放后重试");
  } finally {
    clearTimeout(timeout);
    signal.removeEventListener("abort", abort);
  }

  const mime = String(response.headers.get("content-type") || "").split(";")[0].trim().toLowerCase();
  if (response.status !== 200 || !["video/mp4", "application/octet-stream"].includes(mime) ||
      (response.url && new URL(response.url).origin !== origin)) {
    throw new Error("下载响应不是同一 Look 会话的 MP4");
  }
  const length = Number(response.headers.get("content-length"));
  if ((Number.isSafeInteger(length) && length > 0 && length !== media.total) || !response.body) {
    throw new Error("录像文件不完整或格式无效，请重新播放后重试");
  }

  const file = await fs.open(savePath, "w");
  const reader = response.body.getReader();
  const cancel = () => reader.cancel().catch(() => {});
  signal.addEventListener("abort", cancel, { once: true });
  let received = 0;
  try {
    while (true) {
      if (signal.aborted) throw new Error("已取消下载");
      const { done, value } = await reader.read();
      if (done) break;
      let offset = 0;
      while (offset < value.length) {
        const { bytesWritten } = await file.write(value, offset, value.length - offset);
        if (!bytesWritten) throw new Error("录像下载中断，请回到课次重新播放后重试");
        offset += bytesWritten;
      }
      received += value.length;
      if (onProgress) onProgress(received);
    }
  } finally {
    signal.removeEventListener("abort", cancel);
    await file.close();
  }
  if (received !== media.total) throw new Error("录像文件不完整或格式无效，请重新播放后重试");
  return received;
}

function canRetryWithFetch(error) {
  return /录像下载中断|下载请求超时|无法启动录像下载/.test(String(error?.message || ""));
}

async function saveReplayMp4(contents, media, destination, { signal, onProgress }) {
  const staging = await fs.mkdtemp(path.join(path.dirname(destination), ".lecturemate-video-"));
  try {
    const temporary = path.join(staging, "replay.mp4");
    let bytes;
    try {
      bytes = await startDownload(contents, media.url, temporary, new URL(media.url).origin, signal, onProgress);
    } catch (error) {
      if (signal.aborted || !canRetryWithFetch(error)) throw error;
      bytes = await fetchReplay(contents, media, temporary, new URL(media.url).origin, signal, onProgress);
    }
    const file = await fs.open(temporary, "r");
    try {
      const { size } = await file.stat();
      const header = Buffer.alloc(8);
      await file.read(header);
      if (bytes !== media.total || size !== media.total || header.toString("ascii", 4) !== "ftyp") {
        throw new Error("录像文件不完整或格式无效，请重新播放后重试");
      }
    } finally {
      await file.close();
    }
    if (signal.aborted) throw new Error("已取消下载");
    await fs.rename(temporary, destination);
  } finally {
    await fs.rm(staging, { recursive: true, force: true }).catch(() => {});
  }
}

module.exports = { saveReplayMp4 };
