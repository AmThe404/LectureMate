const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "../static/js/look_replay.js"), "utf8");
const endpoint = "/api/look/accounts/a/courses/c/lectures/l/replay";
const noticesEndpoint = endpoint.replace("/replay", "/notifications");
const presenter = fs.readFileSync(path.join(__dirname, "../static/js/notification_presentation.js"), "utf8");

function replayPage(search, responses, noticeResponses = []) {
  function element() {
    return { children: [], get childElementCount() { return this.children.length; }, replaceChildren() { this.children.length = 0; }, append(...items) { this.children.push(...items); }, addEventListener(event, callback) { this[event] = callback; } };
  }
  const handlers = {};
  const requests = [];
  const video = {
    duration: 300,
    readyState: 1,
    scrollIntoView() { this.scrolled = true; },
    currentTime: 0,
    textTracks: { addEventListener(event, listener) { this[event] = listener; } },
    addEventListener(event, listener) { this[event] = listener; },
    hasAttribute(name) { return Object.hasOwn(this, name); },
    removeAttribute(name) { delete this[name]; },
    pause() { this.paused = true; },
    load() { this.currentTime = 0; },
  };
  const status = {};
  const retry = { addEventListener(_event, listener) { this.click = listener; } };
  const captions = {
    readyState: 0,
    track: { mode: "disabled", cues: [] },
    addEventListener(event, listener) { this[event] = listener; },
  };
  const captionToggle = {
    hidden: true,
    addEventListener(event, listener) { this[event] = listener; },
    setAttribute(name, value) { this[name] = value; },
  };
  const captionStatus = { hidden: true };
  const notices = element();
  const noticeStatus = {};
  const elements = {
    "#lookReplay": { dataset: { replayUrl: endpoint, noticesUrl: noticesEndpoint } },
    "#lookReplayNotices": notices,
    "#lookReplayNoticeStatus": noticeStatus,
    "#lookReplayVideo": video,
    "#lookReplayStatus": status,
    "#lookReplayRetry": retry,
    "#lookReplayCaptions": captions,
    "#lookReplayCaptionStatus": captionStatus,
    "#lookReplayCaptionToggle": captionToggle,
    "#lookReplayCourse": {},
    "#lookReplayTitle": {},
  };
  const context = {
    document: { querySelector: (selector) => elements[selector], createElement: element },
    location: { search },
    URL, URLSearchParams, AbortController,
    window: { setTimeout, clearTimeout, addEventListener(event, listener) { handlers[event] = listener; } },
    fetch: async (url, options) => {
      if (url === endpoint) requests.push({ url, options });
      const payload = await (url === endpoint ? responses.shift() : noticeResponses.shift() || { success: true, data: { notifications: [] } });
      return { ok: payload.success, json: async () => payload };
    },
  };
  vm.runInNewContext(presenter, context);
  vm.runInNewContext(script, context);
  return { video, status, retry, captions, captionToggle, captionStatus, notices, noticeStatus, requests, handlers, settle: () => new Promise(setImmediate) };
}

function media(url) {
  return { success: true, data: { url, course_name: "课程", lecture_title: "课次" } };
}

test("replay seeks after metadata and refreshes a failed source at the last position", async () => {
  const first = "https://media.example.test/replay.mp4?token=one";
  const second = "https://media.example.test/replay.mp4?token=two";
  const { video, status, retry, requests, handlers, settle } = replayPage("?t=90.5", [media(first), media(second)]);
  await settle();
  assert.equal(video.src, first);
  assert.equal(video.currentTime, 0);
  video.loadedmetadata();
  assert.equal(video.currentTime, 90.5);
  video.currentTime = 123;
  video.error();
  assert.equal(video.src, undefined);
  assert.equal(retry.hidden, false);
  await retry.click();
  assert.equal(video.src, second);
  assert.deepEqual(requests.map(({ url, options }) => [url, options.cache]), [[endpoint, "no-store"], [endpoint, "no-store"]]);
  video.loadedmetadata();
  assert.equal(video.currentTime, 123);
  assert.equal(status.hidden, true);
  handlers.pagehide();
  assert.equal(video.src, undefined);
  assert.equal(video.paused, true);
});

test("replay presents the backend error and keeps unsupported formats out of the native player", async () => {
  const { video, status, retry, settle } = replayPage("?t=bad", [
    { success: false, message: "同济登录已失效，请重新认证" },
    media("https://media.example.test/replay.m3u8"),
  ]);
  await settle();
  assert.match(status.textContent, /重新认证/);
  await retry.click();
  assert.equal(video.src, undefined);
  assert.match(status.textContent, /HLS/);
  assert.match(status.textContent, /官方入口/);
});

test("captions are opt-in and synchronized with the native menu", async () => {
  const { video, captions, captionToggle, captionStatus, settle } = replayPage("", [
    media("https://media.example.test/replay.mp4"),
  ]);
  await settle();
  assert.equal(captions.track.mode, "hidden");
  captions.track.cues = [{}];
  captions.load();
  assert.equal(captionToggle.hidden, false);
  assert.equal(captionStatus.hidden, true);
  assert.equal(captions.track.mode, "disabled");
  captionToggle.click();
  assert.equal(captions.track.mode, "showing");
  assert.equal(captionToggle["aria-pressed"], "true");
  captions.track.mode = "disabled";
  video.textTracks.change();
  assert.equal(captionToggle["aria-pressed"], "false");
});

test("empty or failed captions do not release the video or show the replay retry", async () => {
  for (const event of ["load", "error"]) {
    const src = "https://media.example.test/replay.mp4";
    const { video, status, retry, captions, captionToggle, captionStatus, settle } = replayPage("", [media(src)]);
    await settle();
    video.loadedmetadata();
    captions[event]();
    assert.equal(captionToggle.hidden, true);
    assert.equal(captionStatus.hidden, false);
    assert.match(captionStatus.textContent, event === "load" ? /暂无已发布/ : /暂时无法加载/);
    assert.equal(video.src, src);
    assert.equal(status.hidden, true);
    assert.equal(retry.hidden, true);
  }
});

test("shared notification cards seek three seconds early without changing playback or captions", async () => {
  const src = "https://media.example.test/replay.mp4";
  const notifications = [
    { title: "零点", summary: "记下开场", category: "notice", source_time: { start: 0 } },
    { title: "作业", summary: "提交练习", deadline: "周五", category: "action", source_time: { start: 72.5 } },
    { title: "安排", summary: "照常上课", source_time: { start: null } },
  ];
  const { video, captions, notices, noticeStatus, settle } = replayPage("", [media(src)], [{ success: true, data: { notifications } }]);
  await settle();
  const [, first, second, untimed] = notices.children;
  const firstJump = first.children[2].children.at(-1);
  const [category, deadline, secondJump] = second.children[2].children;
  assert.equal(firstJump.textContent, "00:00 · 回看");
  assert.equal(secondJump.textContent, "01:12 · 回看");
  assert.equal(category.textContent, "行动事项");
  assert.equal(deadline.textContent, "截止时间：周五");
  assert.equal(untimed.children.length, 2);
  assert.equal(noticeStatus.hidden, true);
  captions.track.mode = "showing";
  video.paused = false;
  secondJump.click();
  assert.equal(video.currentTime, 69.5);
  assert.equal(video.paused, false);
  assert.equal(captions.track.mode, "showing");
  video.paused = true;
  firstJump.click();
  assert.equal(video.currentTime, 0);
  assert.equal(video.paused, true);
  assert.equal(video.scrolled, true);
  assert.equal(video.src, src);
});

test("the resolved media type wins over the URL suffix", async () => {
  const { video, status, retry, settle } = replayPage("", [
    { success: true, data: {
      url: "https://media.example.test/replay.mp4",
      media_type: "hls", content_type: "application/vnd.apple.mpegurl",
    } },
    { success: true, data: {
      url: "https://media.example.test/replay.bin",
      media_type: "mp4", content_type: "video/mp4",
    } },
  ]);
  await settle();
  // The response type says HLS even though the path ends in .mp4.
  assert.equal(video.src, undefined);
  assert.match(status.textContent, /HLS/);
  await retry.click();
  // A classified MP4 without a .mp4 suffix is still handed to the player.
  assert.equal(video.src, "https://media.example.test/replay.bin");
});

test("an unknown media type keeps the official Look entry available", async () => {
  const { video, status, settle } = replayPage("", [
    { success: true, data: {
      url: "https://media.example.test/replay.bin",
      media_type: "unknown", content_type: "application/octet-stream",
    } },
  ]);
  await settle();
  assert.equal(video.src, undefined);
  assert.match(status.textContent, /格式暂无法/);
});

test("a notification can queue a seek before metadata; read errors do not disturb video", async () => {
  const src = "https://media.example.test/replay.mp4";
  const notifications = [{ title: "通知", summary: "正文", source_time: { start: 18 } }];
  const { video, notices, noticeStatus, status, handlers, settle } = replayPage("?t=360", [media(src), media(src)], [
    { success: true, data: { notifications } },
    { success: false },
  ]);
  await settle();
  video.readyState = 0;
  notices.children[1].children[2].children[0].click();
  assert.equal(video.currentTime, 0);
  video.loadedmetadata();
  assert.equal(video.currentTime, 15);
  handlers.pageshow({ persisted: true });
  await settle();
  video.loadedmetadata();
  assert.equal(notices.children.length, 0);
  assert.match(noticeStatus.textContent, /暂时无法读取/);
  assert.equal(status.hidden, true);
  assert.equal(video.src, src);
});
