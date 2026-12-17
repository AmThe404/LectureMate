const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const { readFileSync } = require("node:fs");
const fs = require("node:fs/promises");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const { inspectMediaResponse, mediaUrl, replayPage, mergeMediaResponse } = require("../desktop/look-extension/media");
const { saveReplayMp4 } = require("../desktop/look_download");

const origin = "https://look.tongji.edu.cn";
const url = `${origin}/play/fixture.MP4?token=fixture`;
const partial = {
  url, method: "GET", resourceType: "media", statusCode: 206,
  responseHeaders: { "Content-Type": ["Video/MP4; charset=binary"], "Content-Range": ["bytes 300-399/1000"], "Content-Length": ["100"] },
};

test("MP4 range responses report the full resource size and normalize the source", () => {
  assert.deepEqual(inspectMediaResponse(partial, origin), { url, total: 1000, mime: "video/mp4", status: 206 });
  assert.equal(mediaUrl(`${url}#t=3`, origin), url);
  assert.equal(inspectMediaResponse({ ...partial, url: `${origin}/play/without-extension` }, origin).total, 1000);
});

test("Chromium WebRequest and Fetch share range and size validation with Electron", () => {
  const responseHeaders = Object.entries(partial.responseHeaders).map(([name, [value]]) => ({ name, value }));
  const first = inspectMediaResponse({ ...partial, responseHeaders }, origin);
  const complete = inspectMediaResponse({
    ...partial, statusCode: 200, responseHeaders: new Headers({ "content-type": "video/mp4", "content-length": "1000" }),
  }, origin);
  const merged = mergeMediaResponse(mergeMediaResponse(null, first), complete);
  assert.equal(merged.requests, 2);
  assert.equal(merged.partial, true);
  assert.equal(merged.total, 1000);
  assert.equal(mergeMediaResponse(merged, { ...complete, total: 2000 }).conflict, true);
});

test("the browser extension starts observing Look without accepting messages from outside the extension", async () => {
  const directory = path.join(__dirname, "../desktop/look-extension");
  const read = (name) => readFileSync(path.join(directory, name), "utf8");
  const manifest = JSON.parse(read("manifest.json"));
  const appMatches = manifest.content_scripts.flatMap((script) => script.matches);
  assert.ok(appMatches.includes("http://127.0.0.1/*"));
  assert.ok(appMatches.includes("http://localhost/*"));
  let respond;
  let filter;
  const context = vm.createContext({
    URL,
    importScripts: (name) => vm.runInContext(read(name), context),
    chrome: {
      storage: { session: {} },
      webRequest: { onResponseStarted: { addListener(_handler, value) { filter = value; } } },
      tabs: { onRemoved: { addListener() {} } },
      runtime: { id: "installed-extension", onMessage: { addListener(handler) { respond = handler; } } },
    },
  });
  vm.runInContext(read("background.js"), context);
  assert.equal(filter.urls[0], `${origin}/*`);
  assert.equal(filter.types[0], "media");
  const reply = await new Promise((resolve) => respond({ type: "open-save" }, {
    id: "other-extension", tab: { id: 1 }, frameId: 0, url: "http://127.0.0.1:8000/look",
  }, resolve));
  assert.equal(reply, null);
});

test("only successful MP4 responses in the Look media path are candidates", () => {
  for (const response of [
    { ...partial, resourceType: "image" },
    { ...partial, url: url.replace("https:", "http:") },
    { ...partial, url: url.replace("tongji.edu.cn", "other.example") },
    { ...partial, url: url.replace("/play/", "/preview/") },
    { ...partial, statusCode: 403 },
    { ...partial, responseHeaders: { "Content-Range": ["bytes 300-399/*"] } },
    { ...partial, responseHeaders: { "Content-Range": ["bytes 300-999/900"] } },
    { ...partial, responseHeaders: { "Content-Range": ["bytes 300-399/1000"], "Content-Length": ["20"] } },
    { ...partial, responseHeaders: { "Content-Range": ["bytes 300-399/1000"], "Content-Type": ["application/vnd.apple.mpegurl"] } },
  ]) {
    assert.equal(inspectMediaResponse(response, origin), null);
  }
  const complete = { ...partial, statusCode: 200, responseHeaders: { "content-length": ["1000"], "content-type": ["application/octet-stream"] } };
  assert.equal(inspectMediaResponse(complete, origin).total, 1000);
  const otherPath = { ...partial, url: `${origin}/media/authorized.MP4?token=fixture` };
  assert.equal(inspectMediaResponse(otherPath, origin).total, 1000);
  assert.equal(replayPage(`${origin}/livingroom?course_id=12&sub_id=34`, origin), '["12","34"]');
  assert.equal(replayPage(`${origin}/livingroom?course_id=12`, origin), "");
  assert.equal(replayPage(`${origin}/searchContent?course_id=12&sub_id=34`, origin), "");
});

test("the desktop Look window resets capture on main-frame navigation and merges MP4 ranges", async () => {
  const { EventEmitter } = require("node:events");
  const desktopDir = path.join(__dirname, "../desktop");
  const source = readFileSync(path.join(desktopDir, "look_window.js"), "utf8");
  const replay = `${origin}/livingroom?course_id=79182&sub_id=9001001&tenant_code=222`;
  const media = `${origin}/play/1/newdefault/2025/02/25/replay.mp4?clientUUID=fixture&t=fixture`;
  let responseHandler = null;
  let interval = null;
  let currentUrl = `${origin}/searchContent?title=fixture`;
  let player = { url: media, duration: 5695.376, title: "fixture" };

  const lookSession = new EventEmitter();
  lookSession.setPermissionRequestHandler = () => {};
  lookSession.setPermissionCheckHandler = () => {};
  lookSession.webRequest = {
    onResponseStarted(filter, handler) {
      responseHandler = filter ? handler : null;
    },
  };

  const contents = new EventEmitter();
  contents.id = 42;
  contents.session = lookSession;
  contents.setWindowOpenHandler = () => {};
  contents.getURL = () => currentUrl;
  contents.loadURL = (url) => {
    currentUrl = url;
    return Promise.resolve();
  };
  contents.executeJavaScriptInIsolatedWorld = async () => player;
  contents.downloadURL = () => {};
  contents.isDestroyed = () => false;

  class FakeWindow extends EventEmitter {
    constructor() {
      super();
      this.webContents = contents;
      this.title = "";
    }
    setTitle(value) { this.title = value; }
    setMenu() {}
    isDestroyed() { return false; }
    loadURL(url) { return contents.loadURL(url); }
  }

  const fakeElectron = {
    BrowserWindow: FakeWindow,
    Menu: { buildFromTemplate: (template) => ({ template }) },
    dialog: { showMessageBox: async () => ({ response: 1 }), showSaveDialog: async () => ({ canceled: true }) },
    session: { fromPartition: () => lookSession },
    shell: { openPath: async () => "" },
  };
  const context = vm.createContext({
    require: (id) => {
      if (id === "electron") return fakeElectron;
      if (id === "node:path") return path;
      if (id === "./look_download") return require("../desktop/look_download");
      if (id === "./look-extension/media") return require("../desktop/look-extension/media");
      return require(id);
    },
    module: { exports: {} },
    exports: {},
    __dirname: desktopDir,
    __filename: path.join(desktopDir, "look_window.js"),
    console,
    URL,
    AbortController,
    setImmediate,
    setInterval: (callback) => {
      interval = callback;
      return 1;
    },
    clearInterval: () => {},
  });
  vm.runInContext(source, context, { filename: "look_window.js" });
  const window = context.module.exports.createLookWindow(currentUrl, { origin, partition: "test" });
  assert.match(window.title, /在 Look 搜索并打开课次/);

  // Electron passes a details object (and deprecated positional fields). The
  // details object is what identifies the replay page and starts capture.
  contents.emit("did-start-navigation", { url: replay, isSameDocument: false, isMainFrame: true }, replay, false, true, 1, 1);
  assert.match(window.title, /请播放课次以识别 MP4/);
  currentUrl = replay;

  const response = {
    webContentsId: contents.id, url: media, method: "GET", resourceType: "media", statusCode: 206,
    responseHeaders: {
      "Content-Type": ["video/mp4"], "Content-Range": ["bytes 0-1023/2048"], "Content-Length": ["1024"],
    },
  };
  responseHandler(response);
  await interval();
  assert.match(window.title, /已识别 MP4 · 01:34:55 · HTTP 206 · 1 次响应/);

  responseHandler({ ...response, responseHeaders: { "Content-Type": ["video/mp4"], "Content-Range": ["bytes 1024-2047/2048"], "Content-Length": ["1024"] } });
  await interval();
  assert.match(window.title, /2 次响应/);

  contents.emit("did-start-navigation", { url: `${origin}/livingroom?course_id=1&sub_id=2`, isSameDocument: false, isMainFrame: true }, `${origin}/livingroom?course_id=1&sub_id=2`, false, true, 1, 1);
  currentUrl = `${origin}/livingroom?course_id=1&sub_id=2`;
  assert.match(window.title, /请播放课次以识别 MP4/);
  player = null;
  responseHandler(response);
  await interval();
  assert.match(window.title, /请播放课次以识别 MP4/);

  contents.emit("did-navigate-in-page", {}, `${origin}/livingroom?course_id=3&sub_id=4`, true, 1, 1);
  currentUrl = `${origin}/livingroom?course_id=3&sub_id=4`;
  assert.match(window.title, /请播放课次以识别 MP4/);
});

test("the desktop download publishes only a complete MP4", async (t) => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "lecturemate-mp4-"));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  const destination = path.join(directory, "video.mp4");
  const data = Buffer.from("0000ftypfixture");
  const session = new EventEmitter();
  function download(content) {
    return {
      session, isDestroyed: () => false,
      downloadURL(requestUrl) {
        assert.equal(requestUrl, url);
        const item = new EventEmitter();
        item.getURLChain = () => [url];
        item.getMimeType = () => "video/mp4";
        item.getReceivedBytes = () => content.length;
        item.setSavePath = async (filename) => {
          await fs.writeFile(filename, content);
          item.emit("done", {}, "completed");
        };
        session.emit("will-download", {}, item, this);
      },
    };
  }

  const media = { url, total: data.length };
  const options = { signal: new AbortController().signal, onProgress: () => {} };
  await assert.rejects(saveReplayMp4(download(data.subarray(0, 8)), media, destination, options), /不完整/);
  assert.deepEqual(await fs.readdir(directory), []);
  await saveReplayMp4(download(data), media, destination, options);
  assert.deepEqual(await fs.readFile(destination), data);
  assert.deepEqual(await fs.readdir(directory), ["video.mp4"]);
});

test("an interrupted Chromium download retries the complete file through the same session", async (t) => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), "lecturemate-fetch-"));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  const destination = path.join(directory, "video.mp4");
  const data = Buffer.from("0000ftypfixture");
  const session = new EventEmitter();
  session.fetch = async (requestUrl) => {
    assert.equal(requestUrl, url);
    return new Response(data, {
      status: 200,
      headers: { "content-type": "video/mp4", "content-length": String(data.length) },
    });
  };
  const contents = {
    session, isDestroyed: () => false,
    downloadURL() {
      const item = new EventEmitter();
      item.getURLChain = () => [url];
      item.getMimeType = () => "video/mp4";
      item.getReceivedBytes = () => 0;
      item.cancel = () => {};
      item.setSavePath = () => {};
      session.emit("will-download", {}, item, this);
      setImmediate(() => {
        item.emit("updated", {}, "interrupted");
        item.emit("done", {}, "interrupted");
      });
    },
  };
  const progress = [];
  const media = { url, total: data.length };
  await saveReplayMp4(contents, media, destination, {
    signal: new AbortController().signal,
    onProgress: (bytes) => progress.push(bytes),
  });
  assert.deepEqual(await fs.readFile(destination), data);
  assert.deepEqual(progress, [data.length]);
});
