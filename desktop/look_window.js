const { BrowserWindow, Menu, dialog, session, shell } = require("electron");
const path = require("node:path");
const { saveReplayMp4 } = require("./look_download");
// The browser extension's media.js is the shared source of truth for URL,
// MIME, range, merge, and player checks. This window only adapts Electron's
// session and player APIs to it.
const {
  LOOK_ORIGIN, inspectMediaResponse, mediaUrl, parseUrl, replayPage, playerSnapshot, mergeMediaResponse, formatDuration,
} = require("./look-extension/media");

const IAM_ORIGIN = "https://iam.tongji.edu.cn";
const PLAYER_STATE = `(${playerSnapshot.toString()})()`;

function createLookWindow(searchUrl, { origin = LOOK_ORIGIN, partition = "persist:lecturemate-look" } = {}) {
  const lookSession = session.fromPartition(partition);
  lookSession.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  lookSession.setPermissionCheckHandler(() => false);
  const window = new BrowserWindow({
    width: 1260,
    height: 850,
    minWidth: 760,
    title: "LectureMate · Look",
    webPreferences: { session: lookSession, sandbox: true, nodeIntegration: false, contextIsolation: true },
  });
  const contents = window.webContents;
  const contentsId = contents.id;
  const responses = new Map();
  let activeReplay = "";
  let media = null;
  let reading = false;
  let saving = null;
  let navigation = 0;
  let windowStatus = "";

  function showStatus(message) {
    if (window.isDestroyed() || windowStatus === message) return;
    windowStatus = message;
    window.setTitle(`LectureMate · Look · ${message}`);
  }

  function allowedLocation(url) {
    const parsed = parseUrl(url);
    return parsed && !parsed.username && !parsed.password &&
      (parsed.href.startsWith(`${origin}/`) || parsed.href.startsWith(`${IAM_ORIGIN}/`));
  }

  contents.on("will-navigate", (event) => {
    if (!allowedLocation(event.url)) event.preventDefault();
  });
  contents.on("will-redirect", (event) => {
    if (event.isMainFrame && !allowedLocation(event.url)) event.preventDefault();
  });
  contents.setWindowOpenHandler(({ url, postBody }) => {
    if (!postBody && allowedLocation(url)) setImmediate(() => navigate(url));
    return { action: "deny" };
  });
  window.on("page-title-updated", (event) => event.preventDefault());

  function navigate(url) {
    if (!contents.isDestroyed()) contents.loadURL(url).catch(() => {});
  }

  function resetCapture(url) {
    navigation += 1;
    activeReplay = replayPage(url, origin);
    responses.clear();
    media = null;
    if (!saving) showStatus(activeReplay ? "请播放课次以识别 MP4" : "在 Look 搜索并打开课次");
  }

  function trackNavigation(details, url, isInPlace, isMainFrame) {
    const target = details?.url || url;
    const sameDocument = details?.isSameDocument ?? isInPlace;
    const mainFrame = details?.isMainFrame ?? isMainFrame;
    if (mainFrame && (!sameDocument || replayPage(target, origin) !== activeReplay)) resetCapture(target);
  }

  contents.on("did-start-navigation", trackNavigation);
  contents.on("did-redirect-navigation", trackNavigation);
  contents.on("did-navigate-in-page", (_event, url, isMainFrame) => {
    if (isMainFrame && replayPage(url, origin) !== activeReplay) resetCapture(url);
  });
  lookSession.webRequest.onResponseStarted({ urls: ["<all_urls>"] }, (response) => {
    if (response.webContentsId !== contentsId || !activeReplay ||
        replayPage(contents.getURL(), origin) !== activeReplay) return;
    const candidate = inspectMediaResponse(response, origin);
    if (!candidate) return;
    responses.set(candidate.url, mergeMediaResponse(responses.get(candidate.url), candidate));
  });

  async function currentMedia() {
    if (contents.isDestroyed() || !activeReplay || !responses.size) return null;
    const revision = navigation;
    const page = contents.getURL();
    try {
      const player = await contents.executeJavaScriptInIsolatedWorld(1001, [{ code: PLAYER_STATE }]);
      if (contents.isDestroyed() || page !== contents.getURL() || revision !== navigation) return null;
      const match = player && responses.get(mediaUrl(player.url, origin));
      return match && !match.conflict ? { ...match, duration: player.duration } : null;
    } catch {
      // The page can be replaced while the player is being inspected.
      return null;
    }
  }

  async function readPlayback() {
    if (reading || contents.isDestroyed() || !activeReplay || !responses.size) return;
    const revision = navigation;
    reading = true;
    try {
      const current = await currentMedia();
      if (revision !== navigation) return;
      media = current;
      if (saving) return;
      if (media) {
        showStatus(`已识别 MP4 · ${formatDuration(media.duration)} · ${media.partial ? "HTTP 206" : "HTTP 200"} · ${media.requests} 次响应`);
      } else {
        showStatus("请播放课次以识别 MP4");
      }
    } finally {
      reading = false;
    }
  }

  async function saveCurrentReplay() {
    if (saving) return;
    if (!media) {
      await dialog.showMessageBox(window, {
        title: "保存 Look 录像", message: "请先在 Look 播放有权观看的课次，等待识别到 MP4。",
        detail: "需要选听权限时，请在 Look 申请选听。预览资源无法在此保存。",
      });
      return;
    }
    const selected = media;
    const revision = navigation;
    saving = new AbortController();
    try {
      const result = await dialog.showSaveDialog(window, {
        title: "保存已获许可的 Look 录像",
        defaultPath: "Look-录像.mp4",
        filters: [{ name: "MP4 视频", extensions: ["mp4"] }],
      });
      if (result.canceled || window.isDestroyed()) return;
      const current = await currentMedia();
      if (window.isDestroyed()) return;
      if (revision !== navigation || current?.url !== selected.url || current.total !== selected.total) {
        await dialog.showMessageBox(window, { message: "当前课次或媒体已变化，请重新播放后再保存。" });
        return;
      }
      const destination = result.filePath;
      if (path.extname(destination).toLowerCase() !== ".mp4") {
        await dialog.showMessageBox(window, { message: "请选择以 .mp4 结尾的文件名。" });
        return;
      }
      showStatus("正在保存 MP4");
      await saveReplayMp4(contents, selected, destination, {
        signal: saving.signal,
        onProgress: (bytes) => showStatus(`正在保存 MP4 · ${Math.min(99, Math.floor(100 * bytes / selected.total))}%`),
      });
      if (window.isDestroyed()) return;
      showStatus("已保存完整 MP4");
      const choice = await dialog.showMessageBox(window, {
        title: "Look 录像已保存", message: path.basename(destination),
        detail: `${formatDuration(selected.duration)} · ${selected.total.toLocaleString()} 字节`,
        buttons: ["打开本地文件", "完成"], cancelId: 1,
      });
      if (choice.response === 0 && await shell.openPath(destination) && !window.isDestroyed()) {
        await dialog.showMessageBox(window, { message: "无法打开本地文件，请从保存位置打开。" });
      }
    } catch {
      if (!window.isDestroyed()) {
        showStatus("未保存录像");
        await dialog.showMessageBox(window, {
          type: "error", message: "未能保存完整录像",
          detail: "请确认有录像保存许可和可用空间，再回到 Look 重新播放后重试。",
        });
      }
    } finally {
      saving = null;
    }
  }

  window.setMenu(Menu.buildFromTemplate([
    { label: "Look", submenu: [
      { label: "后退", accelerator: "Alt+Left", click: () => contents.goBack() },
      { label: "刷新", accelerator: "CmdOrCtrl+R", click: () => contents.reload() },
      { label: "识别状态", click: () => dialog.showMessageBox(window, {
        title: "Look 媒体识别", message: windowStatus,
        detail: "请使用 Look 官方回放入口。需申请选听时，请按 Look 页面提示操作。",
      }) },
      { label: "保存已获许可的 MP4…", click: saveCurrentReplay },
    ] },
  ]));

  const timer = setInterval(readPlayback, 750);
  window.on("closed", () => {
    saving?.abort();
    clearInterval(timer);
    lookSession.webRequest.onResponseStarted(null);
  });
  showStatus("在 Look 搜索并打开课次");
  navigate(searchUrl);
  return window;
}

module.exports = { createLookWindow, LOOK_ORIGIN };
