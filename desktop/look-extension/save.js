(() => {
  const { LOOK_ORIGIN, inspectMediaResponse, mediaUrl, formatDuration } = globalThis.LectureMateLookMedia;
  const lecture = document.querySelector("#lecture");
  const status = document.querySelector("#status");
  const save = document.querySelector("#save");
  const cancel = document.querySelector("#cancel");
  const open = document.querySelector("#open");
  const player = document.querySelector("#player");
  const unavailable = "请回到 Look 播放课次，再从 LectureMate 打开保存页。";
  let run = null;
  let savedFile = null;
  let playbackUrl = "";

  function verifyCompleteMp4(expected) {
    const header = new Uint8Array(8);
    let bytes = 0;
    let progress = 0;
    return new TransformStream({
      transform(chunk, controller) {
        if (bytes < header.length) header.set(chunk.subarray(0, header.length - bytes), bytes);
        bytes += chunk.length;
        if (bytes > expected) throw new Error("录像大小已变化");
        if (bytes >= header.length && String.fromCharCode(...header.subarray(4)) !== "ftyp") {
          throw new Error("录像格式无效");
        }
        const percent = Math.min(99, Math.floor(100 * bytes / expected));
        if (percent !== progress) {
          progress = percent;
          status.textContent = `正在保存 MP4 · ${progress}%`;
        }
        controller.enqueue(chunk);
      },
      flush() {
        if (bytes !== expected || bytes < header.length) throw new Error("录像不完整");
      },
    });
  }

  save.addEventListener("click", async (event) => {
    if (!event.isTrusted || run || savedFile) return;
    save.disabled = true;
    run = new AbortController();
    let response;
    try {
      const file = await window.showSaveFilePicker({
        suggestedName: "Look-录像.mp4",
        types: [{ description: "MP4 视频", accept: { "video/mp4": [".mp4"] } }],
        excludeAcceptAllOption: true,
      });
      const source = await chrome.runtime.sendMessage({ type: "save-source" });
      if (!source || mediaUrl(source.url, LOOK_ORIGIN) !== source.url) {
        status.textContent = unavailable;
        return;
      }
      cancel.hidden = false;
      status.textContent = "正在读取完整录像…";
      response = await fetch(source.url, {
        credentials: "include", redirect: "error", cache: "no-store", signal: run.signal,
      });
      const info = inspectMediaResponse({
        url: response.url, method: "GET", resourceType: "media",
        statusCode: response.status, responseHeaders: response.headers,
      }, LOOK_ORIGIN);
      if (response.status !== 200 || !response.body || info?.total !== source.total) {
        throw new Error("服务器未返回完整 MP4");
      }
      const destination = await file.createWritable();
      await response.body.pipeThrough(verifyCompleteMp4(source.total)).pipeTo(destination, { signal: run.signal });
      savedFile = file;
      status.textContent = `已保存完整 MP4 · ${file.name}`;
      open.hidden = false;
    } catch (error) {
      if (response?.body && !response.body.locked) await response.body.cancel().catch(() => {});
      status.textContent = error.name === "AbortError"
        ? "已取消保存。"
        : "未能保存完整录像。请确认保存许可和磁盘空间，再重新播放后重试。";
    } finally {
      run = null;
      save.disabled = Boolean(savedFile);
      cancel.hidden = true;
    }
  });

  cancel.addEventListener("click", (event) => {
    if (event.isTrusted) run?.abort();
  });
  open.addEventListener("click", async (event) => {
    if (!event.isTrusted || !savedFile) return;
    try {
      const local = await savedFile.getFile();
      if (playbackUrl) URL.revokeObjectURL(playbackUrl);
      playbackUrl = URL.createObjectURL(local);
      player.src = playbackUrl;
      player.hidden = false;
      player.play().catch(() => {});
    } catch {
      status.textContent = "无法打开文件，请从保存位置打开。";
    }
  });
  window.addEventListener("pagehide", () => {
    run?.abort();
    if (playbackUrl) URL.revokeObjectURL(playbackUrl);
  });

  chrome.runtime.sendMessage({ type: "save-summary" }).then((result) => {
    if (!result) {
      status.textContent = unavailable;
      return;
    }
    lecture.textContent = `${result.title} · ${formatDuration(result.duration)}`;
    if (!window.showSaveFilePicker) {
      status.textContent = "当前浏览器无法选择本地保存位置，请在 Edge 或 Chrome 中打开。";
      return;
    }
    status.textContent = "请仅保存你有权留存的录像。";
    save.disabled = false;
  }, () => { status.textContent = unavailable; });
})();
