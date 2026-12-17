const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");

function fixture(data, ok = true) {
  const handlers = {};
  const video = {
    currentTime: 0, duration: 90, readyState: 1,
    hasAttribute: () => true,
    addEventListener(name, listener) { handlers[name] = listener; },
  };
  const status = {};
  const caption = {};
  const frame = {
    children: [], hidden: true,
    get firstElementChild() { return this.children[0]; },
    replaceChildren(...children) { this.children = children; },
    prepend(el) { this.children.unshift(el); },
  };
  const images = [];
  const controls = {};
  for (const name of ["Mode", "Resume", "Pager", "Previous", "Next", "Page"]) {
    controls[name] = {
      addEventListener(event, listener) { this[event] = listener; },
      focus() {},
    };
  }
  const map = {
    "#lookReplay": { dataset: { slidesUrl: "/slides" } }, "#lookReplayVideo": video,
    "#lookReplaySlideStatus": status, "#lookReplaySlide": frame, "#lookReplaySlideCaption": caption,
    "#lookReplaySlideStage": { dataset: {} },
  };
  for (const [name, element] of Object.entries(controls)) {
    map["#lookReplaySlide" + name] = element;
  }
  const context = {
    document: { querySelector: (key) => map[key], createElement() {
      const image = { addEventListener(name, listener) { this[name] = listener; } };
      images.push(image);
      return image;
    } },
    fetch: async () => ({ ok, json: async () => ({ success: ok, data }) }),
    AbortController,
    window: { setTimeout, clearTimeout, addEventListener() {} },
  };
  for (const file of ["notification_presentation.js", "look_replay_slides.js"]) {
    vm.runInNewContext(readFileSync(join(__dirname, "../static/js", file), "utf8"), context);
  }
  return { video, frame, status, caption, handlers, images, controls, settle: () => new Promise(setImmediate) };
}

test("slide selection waits for the first snapshot, advances, and clears after seeking backwards", async () => {
  const { video, frame, status, caption, handlers, images, settle } = fixture({
    state: "ready", slides: [10, 25, 40].map((time, i) => ({ time, sequence: i + 1, url: "/outputs/" + i })),
  });
  await settle();
  assert.match(status.textContent, /课件尚未出现/);
  video.currentTime = 10;
  handlers.loadedmetadata();
  images[0].load();
  assert.equal(frame.hidden, false);
  assert.equal(caption.textContent, "课件快照 1 · 00:10");
  video.currentTime = 24.9;
  handlers.timeupdate();
  assert.equal(images.length, 1);
  video.currentTime = 25;
  handlers.timeupdate();
  images[1].load();
  assert.equal(caption.textContent, "课件快照 2 · 00:25");
  video.currentTime = 41;
  handlers.seeked();
  assert.equal(caption.textContent, "课件快照 3 · 00:40");
  video.currentTime = 2;
  handlers.seeked();
  images[2].load();
  assert.equal(frame.hidden, true);
  assert.match(status.textContent, /课件尚未出现/);
});

test("missing, unaligned and failed slides show distinct states without changing playback", async () => {
  for (const [data, ok, expected] of [
    [{ state: "empty", slides: [] }, true, /没有已发布/],
    [{ state: "ready", slides: [{ sequence: 1, time: 990, url: "/bad" }] }, true, /无法可靠对齐/],
    [null, false, /暂时无法读取/],
  ]) {
    const { video, frame, status, settle } = fixture(data, ok);
    video.currentTime = 9;
    await settle();
    assert.equal(video.currentTime, 9);
    assert.equal(frame.hidden, true);
    assert.match(status.textContent, expected);
  }
});

test("manual paging uses index order and resumes the current video time", async () => {
  const { video, frame, status, caption, handlers, images, controls, settle } = fixture({
    state: "ready",
    slides: [25, null, 10, 120].map((time, i) => ({ time, sequence: i + 1, url: "/outputs/" + i })),
  });
  await settle();
  assert.equal(controls.Page.textContent, "— / 4");
  assert.equal(controls.Previous.disabled, true);
  assert.equal(controls.Next.disabled, false);
  video.currentTime = 25;
  handlers.timeupdate();
  assert.equal(controls.Page.textContent, "1 / 4");
  controls.Next.click();
  images[0].load();
  assert.equal(frame.hidden, true);
  images[1].load();
  assert.equal(caption.textContent, "课件快照 2");
  assert.equal(video.currentTime, 25);
  assert.equal(controls.Resume.hidden, false);
  video.currentTime = 12;
  handlers.seeked();
  assert.equal(controls.Page.textContent, "2 / 4");
  controls.Next.click();
  controls.Next.click();
  assert.equal(controls.Page.textContent, "4 / 4");
  assert.equal(controls.Next.disabled, true);
  controls.Resume.click();
  assert.equal(controls.Page.textContent, "3 / 4");
  assert.equal(controls.Resume.hidden, true);
  assert.equal(video.currentTime, 12);
  video.currentTime = 28;
  handlers.timeupdate();
  assert.equal(controls.Page.textContent, "1 / 4");
  images[0].error();
  assert.match(status.textContent, /正在加载课件/);
  images.at(-1).load();
  assert.equal(frame.hidden, false);
});

test("untimed snapshots open in manual mode and can be browsed without video", async () => {
  const { video, caption, handlers, controls, settle } = fixture({
    state: "untimed",
    slides: [1, 2].map((sequence) => ({ time: null, sequence, url: "/outputs/" + sequence })),
  });
  video.readyState = 0;
  await settle();
  assert.equal(controls.Mode.textContent, "手动浏览");
  assert.equal(controls.Page.textContent, "1 / 2");
  assert.equal(controls.Resume.hidden, true);
  controls.Next.click();
  handlers.emptied();
  assert.equal(caption.textContent, "课件快照 2");
  controls.Previous.click();
  assert.equal(controls.Page.textContent, "1 / 2");
});
