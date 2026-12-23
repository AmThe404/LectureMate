const fs = require("fs");
const path = require("path");
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "..", "static", "js", "task_center.js"), "utf8");

test("server creation order survives initial render and status polling", async () => {
  const ordered = [
    { id: "new", source_type: "local_audio", display: { title: "new-completed" }, status: "completed" },
    { id: "old", source_type: "local_audio", display: { title: "old-running" }, status: "running" },
  ];
  const page = createPage(ordered);
  await page.settle();
  assert.ok(page.list.innerHTML.indexOf("new-completed") < page.list.innerHTML.indexOf("old-running"));
  page.setTasks([{ ...ordered[0], status: "failed" }, { ...ordered[1], status: "queued" }]);
  await page.tick();
  assert.ok(page.list.innerHTML.indexOf("new-completed") < page.list.innerHTML.indexOf("old-running"));
});

test("a failed course outline shows its saved batch count and retry action", async () => {
  const page = createPage([{
    id: "review", task_type: "course_review", source: { course_id: "math" }, display: { course_name: "线性代数" },
    status: "failed", stage: "synthesizing_review", progress: { detail: "已完成 1/3 批" }, error: { message: "模型超时" },
  }]);
  await page.settle();
  assert.match(page.list.innerHTML, /线性代数 · 复习提纲/);
  assert.match(page.list.innerHTML, /处理失败 · 归纳整门课/);
  assert.match(page.list.innerHTML, /模型超时 · 已完成 1\/3 批/);
  assert.match(page.list.innerHTML, /data-task-retry="review"/);
});

test("a completed course outline shows its batch progress once in the status row", async () => {
  const page = createPage([{
    id: "review", task_type: "course_review", status: "completed",
    source: { course_id: "math" }, progress: { detail: "已完成 2/2 批" },
  }]);
  await page.settle();
  assert.match(page.list.innerHTML, /<span>已完成 2\/2 批<\/span>/);
  assert.equal((page.list.innerHTML.match(/已完成/g) || []).length, 1);
  assert.doesNotMatch(page.list.innerHTML, /<small>/);
});

function createPage(initialTasks = [], { authenticated = true, hasCenter = true, status = 200 } = {}) {
  const intervals = new Map();
  const documentListeners = {};
  const windowListeners = {};
  const panelListeners = {};
  const list = {};
  const headerActions = {};
  const elements = { ".task-center-toggle": { addEventListener() {}, setAttribute() {} }, "#taskCenterPanel": { addEventListener(name, handler) { panelListeners[name] = handler; } }, "[data-task-count]": {}, "[data-task-header-actions]": headerActions, "[data-task-list]": list };
  const center = { dataset: { authenticated: String(authenticated) }, querySelector: (selector) => elements[selector] };
  let tasks = initialTasks;
  let requests = 0;
  let nextTimer = 0;
  let pendingResponse;
  let responseStatus = status;
  let networkError = false;
  let retryError = "";
  const timeouts = new Map();
  const document = {
    visibilityState: "visible",
    querySelector: () => hasCenter ? center : null,
    addEventListener(name, handler) { (documentListeners[name] ||= []).push(handler); },
  };
  const window = {
    setInterval(callback, delay) { assert.equal(delay, 2000); intervals.set(++nextTimer, callback); return nextTimer; },
    clearInterval(id) { intervals.delete(id); },
    setTimeout(callback) { timeouts.set(++nextTimer, callback); return nextTimer; },
    clearTimeout(id) { timeouts.delete(id); },
    addEventListener(name, handler) { (windowListeners[name] ||= []).push(handler); },
    dispatchEvent(event) { for (const handler of windowListeners[event.type] || []) handler(event); },
  };
  const context = {
    document, window,
    CustomEvent: class { constructor(type, options) { this.type = type; this.detail = options.detail; } },
    fetch: async (url, options = {}) => {
      requests++;
      if (pendingResponse) await pendingResponse;
      if (networkError) throw new Error("Network unavailable");
      if (options.method === "POST" && url.endsWith("/retry") && retryError) {
        return { status: 409, ok: false, json: async () => ({ success: false, message: retryError }) };
      }
      return { status: responseStatus, ok: responseStatus >= 200 && responseStatus < 300, json: async () => ({ success: true, data: { tasks } }) };
    },
  };
  vm.createContext(context);
  vm.runInContext(source, context);
  return {
    context, list, headerActions, intervals, timeouts,
    get requests() { return requests; },
    setTasks(value) { tasks = value; },
    setStatus(value) { responseStatus = value; },
    setNetworkError(value) { networkError = value; },
    setRetryError(value) { retryError = value; },
    async clickRetry(id) {
      const button = { dataset: { taskRetry: id }, disabled: false };
      await panelListeners.click({ stopPropagation() {}, target: { closest: () => button } });
      return button;
    },
    deferResponse() { pendingResponse = new Promise((resolve) => { this.resolveResponse = resolve; }); },
    async settle() { await new Promise(setImmediate); },
    async tick() { for (const callback of [...intervals.values()]) callback(); await this.settle(); },
    async visibility(value) { document.visibilityState = value; for (const handler of documentListeners.visibilitychange || []) handler(); await this.settle(); },
    async windowEvent(type, properties = {}) { window.dispatchEvent({ type, ...properties }); await this.settle(); },
  };
}

test("retry admission failures stay visible without executing another retry", async () => {
  const page = createPage([{ id: "failed-task", status: "failed", source: { course_id: "course", lecture_id: "lecture" } }]);
  await page.settle();
  page.setRetryError("账号已解绑 <script>alert(1)</script>");
  const button = await page.clickRetry("failed-task");
  assert.equal(button.disabled, false);
  assert.match(page.list.innerHTML, /role="alert"/);
  assert.match(page.list.innerHTML, /账号已解绑 &lt;script&gt;alert\(1\)&lt;\/script&gt;/);
  assert.doesNotMatch(page.list.innerHTML, /<script>/);
});

for (const status of [401, 403]) {
  test(`${status} stops active polling and blocks lifecycle or explicit refresh retries`, async () => {
    const page = createPage([{ status: "running" }]);
    await page.settle();
    assert.equal(page.intervals.size, 1);
    page.setStatus(status);
    await page.tick();
    assert.equal(page.intervals.size, 0);
    assert.equal(page.timeouts.size, 0);
    await page.visibility("visible");
    await page.windowEvent("pagehide");
    await page.windowEvent("pageshow", { persisted: true });
    await page.context.window.TaskCenter.refresh();
    await page.tick();
    assert.equal(page.requests, 2);
    assert.equal(page.intervals.size, 0);
    assert.equal(page.timeouts.size, 0);
  });

  test(`initial ${status} never starts polling and a new authenticated page initializes normally`, async () => {
    const page = createPage([], { status });
    await page.settle();
    await page.visibility("visible");
    assert.equal(page.requests, 1);
    assert.equal(page.intervals.size, 0);
    assert.equal(page.timeouts.size, 0);
    const signedInPage = createPage([{ status: "queued" }]);
    await signedInPage.settle();
    assert.equal(signedInPage.requests, 1);
    assert.equal(signedInPage.intervals.size, 1);
  });
}

test("anonymous shared-navbar pages and pages without a task center make no task requests", async () => {
  for (const options of [{ authenticated: false }, { hasCenter: false }]) {
    const page = createPage([], options);
    await page.settle();
    await page.visibility("visible");
    await page.windowEvent("pageshow", { persisted: true });
    if (page.context.window.TaskCenter) await page.context.window.TaskCenter.refresh();
    assert.equal(page.requests, 0);
    assert.equal(page.intervals.size, 0);
    assert.equal(page.timeouts.size, 0);
  }
});

test("5xx and network errors retain existing active polling and recover normally", async () => {
  for (const failure of [500, 503, "network"]) {
    const page = createPage([{ status: "running" }]);
    await page.settle();
    if (failure === "network") page.setNetworkError(true);
    else page.setStatus(failure);
    await page.tick();
    assert.equal(page.intervals.size, 1);
    await page.tick();
    assert.equal(page.requests, 3);
    page.setStatus(200);
    page.setNetworkError(false);
    page.setTasks([{ status: "completed" }]);
    await page.tick();
    assert.equal(page.intervals.size, 0);
  }
});

test("initial empty or terminal task snapshots never keep polling", async () => {
  for (const tasks of [[], ["completed", "failed", "cancelled", "interrupted"].map((status) => ({ status }))]) {
    const page = createPage(tasks);
    await page.settle();
    assert.equal(page.requests, 1);
    assert.equal(page.intervals.size, 0);
    await page.tick();
    assert.equal(page.requests, 1);
  }
});

test("queued and running tasks poll every two seconds without duplicate timers", async () => {
  for (const status of ["queued", "running"]) {
    const page = createPage([{ status }]);
    await page.settle();
    assert.equal(page.intervals.size, 1);
    await page.tick();
    assert.equal(page.requests, 2);
    await page.visibility("visible");
    await page.visibility("visible");
    assert.equal(page.intervals.size, 1);
  }
});

test("a waiting_retry task keeps polling, shows its countdown and next attempt, and offers no manual retry", async () => {
  const waiting = { status: "waiting_retry", source: { course_id: "course", lecture_id: "lecture" },
    progress: { message: "等待转写服务恢复", detail: "进度已保存，无需重新上传音频" },
    waiting_retry: { next_at: Date.now() / 1000 + 20, retry_count: 1, retry_limit: 3, delay_seconds: 10 } };
  const page = createPage([waiting]);
  await page.settle();
  assert.equal(page.intervals.size, 1);
  assert.match(page.list.innerHTML, /<span>等待转写服务恢复<\/span>/);
  assert.match(page.list.innerHTML, /进度已保存，无需重新上传音频 · 第 1\/3 次 · 20 秒后自动重试/);
  assert.doesNotMatch(page.list.innerHTML, /data-task-retry/);
  assert.doesNotMatch(page.list.innerHTML, /data-task-remove/);
  await page.tick();
  assert.equal(page.requests, 2);
  assert.equal(page.intervals.size, 1);
  assert.doesNotMatch(page.headerActions.innerHTML, /清除已结束任务/);
});

test("the next terminal snapshot immediately stops polling", async () => {
  for (const status of ["completed", "failed", "cancelled", "interrupted"]) {
    const page = createPage([{ status: "running" }]);
    await page.settle();
    page.setTasks([{ status }]);
    await page.tick();
    assert.equal(page.intervals.size, 0);
    await page.tick();
    assert.equal(page.requests, 2);
  }
});

test("becoming visible refreshes once and resumes polling for new active tasks", async () => {
  const page = createPage([{ status: "completed" }]);
  await page.settle();
  await page.visibility("hidden");
  assert.equal(page.requests, 1);
  page.setTasks([{ status: "running" }]);
  await page.visibility("visible");
  assert.equal(page.requests, 2);
  assert.equal(page.intervals.size, 1);
  await page.tick();
  assert.equal(page.requests, 3);
});

test("slow requests are shared and cannot restart polling after pagehide", async () => {
  const page = createPage([{ status: "running" }]);
  await page.settle();
  page.deferResponse();
  await page.tick();
  await page.visibility("visible");
  await page.tick();
  assert.equal(page.requests, 2);
  await page.windowEvent("pagehide");
  assert.equal(page.intervals.size, 0);
  page.resolveResponse();
  await page.settle();
  assert.equal(page.intervals.size, 0);
  await page.windowEvent("pageshow", { persisted: true });
  assert.equal(page.intervals.size, 1);
});

test("task center renders active tasks directly and prefers task display names", async () => {
  const page = createPage([{ status: "running", display: { course_name: "课程名", lecture_name: "课次名" } }]);
  await page.context.window.TaskCenter.ready;
  assert.match(page.list.innerHTML, /课程名 · 课次名/);
  assert.doesNotMatch(page.list.innerHTML, /进行中|最近\/已结束/);
  assert.match(source, /display\.course_name \|\| source\.course_name/);
  assert.match(source, /display\.lecture_name \|\| source\.lecture_name/);
});

test("task center offers removal only for terminal tasks and safe bulk clearing", () => {
  assert.match(source, /TERMINAL\.has\(task\.status\)/);
  assert.match(source, /\["completed", "cancelled"\]\.includes\(task\.status\)/);
  assert.match(source, /data-task-remove/);
  assert.match(source, /data-task-clear/);
});

test("clear finished tasks stays in the heading and leaves no stale control", async () => {
  const page = createPage([{ status: "completed" }]);
  await page.context.window.TaskCenter.ready;
  assert.match(page.headerActions.innerHTML, /清除已结束任务/);
  assert.doesNotMatch(page.list.innerHTML, /清除已结束任务/);
  page.setTasks([]);
  await page.context.window.TaskCenter.refresh();
  assert.equal(page.headerActions.innerHTML, "");
  assert.match(page.list.innerHTML, /暂无后台任务/);
});

test("task links use current Note status rather than the cached historical id", () => {
  const context = { TERMINAL: new Set(["completed"]) };
  vm.runInNewContext(source.slice(source.indexOf("function escapeHtml"), source.indexOf("function renderTaskItems")), context);
  const task = { id: "task", status: "completed", note_id: "cached", current_note_id: "actual", source: { course_id: "course" } };
  const active = context.taskActions({ ...task, note_status: "active" });
  assert.match(active, /href="\/notes\/actual"/);
  assert.match(active, /查看笔记/);
  assert.doesNotMatch(active, /查看处理结果/);
  assert.doesNotMatch(active, /cached/);
  for (const note_status of ["deleted", "missing", "not_created", undefined]) {
    const actions = context.taskActions({ ...task, note_status });
    assert.doesNotMatch(actions, /\/notes\//);
    assert.doesNotMatch(actions, /查看笔记/);
    if (note_status === "deleted") assert.match(actions, /笔记已删除/);
  }
});

test("completed tasks show only the completed status while active stages remain visible", () => {
  const context = {
    TERMINAL: new Set(["completed"]),
    labels: { running: "处理中", completed: "已完成" },
    failureStages: {},
    reviewStages: {},
  };
  vm.runInNewContext(source.slice(source.indexOf("function escapeHtml"), source.indexOf("function render(")), context);
  const completed = context.renderTaskItems([{ status: "completed", source: {}, progress: { message: "处理完成" }, note_status: "active", current_note_id: "note" }]);
  assert.match(completed, /已完成/);
  assert.doesNotMatch(completed, /处理完成/);
  const running = context.renderTaskItems([{ status: "running", source: {}, progress: { message: "正在生成笔记" } }]);
  assert.match(running, /处理中 · 正在生成笔记/);
});

test("refresh replaces an active Note link with deleted Note status", async () => {
  const task = { id: "task", status: "completed", note_id: "cached", note_status: "active", current_note_id: "actual", source: { course_id: "course" } };
  const page = createPage([task]);
  await page.settle();
  assert.match(page.list.innerHTML, /\/notes\/actual/);
  page.setTasks([{ ...task, note_status: "deleted", current_note_id: "" }]);
  await page.visibility("visible");
  assert.match(page.list.innerHTML, /笔记已删除/);
  assert.doesNotMatch(page.list.innerHTML, /\/notes\//);
  assert.doesNotMatch(page.list.innerHTML, /查看笔记/);
});

test("course page shares the initial query and polling with the task center", async () => {
  const page = createPage([{ status: "running", source: { account_id: "account-a", course_id: "course", lecture_id: "lecture" } }]);
  const courseElements = {};
  page.context.document.body = { dataset: { courseId: "course" } };
  page.context.document.querySelector = (selector) => (courseElements[selector] ||= { addEventListener() {}, replaceChildren() {}, append() {} });
  const taskFetch = page.context.fetch;
  page.context.fetch = (url) => url === "/api/tasks" ? taskFetch() : Promise.resolve({ ok: true, json: async () => ({ success: true, data: url === "/api/look/active-account" ? { account: { id: "account-a" } } : {} }) });
  vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "static", "js", "look_course.js"), "utf8"), page.context);
  await page.settle();
  assert.equal(page.requests, 1);
  assert.equal(page.intervals.size, 1);
  await page.tick();
  assert.equal(page.requests, 2);
  page.setTasks([{ status: "completed" }]);
  await page.tick();
  assert.equal(page.intervals.size, 0);
});

function courseNode() {
  return {
    children: [],
    addEventListener() {},
    replaceChildren() { this.children = []; },
    append(...items) { items.forEach((item) => this.insertBefore(item, null)); },
    insertBefore(item, before) {
      if (item.parentNode) item.remove();
      this.children.splice(before ? this.children.indexOf(before) : this.children.length, 0, item);
      item.parentNode = this;
    },
    remove() {
      if (this.parentNode) this.parentNode.children.splice(this.parentNode.children.indexOf(this), 1);
      this.parentNode = null;
    },
    setAttribute() {},
  };
}

test("slow course loading cannot overwrite a newer task snapshot", async () => {
  const task = { id: "task", status: "running", source: { account_id: "account-a", course_id: "course", lecture_id: "lecture" } };
  const page = createPage([task]);
  const courseElements = {};
  page.context.document.body = { dataset: { courseId: "course" } };
  page.context.document.createElement = courseNode;
  page.context.document.querySelector = (selector) => (courseElements[selector] ||= courseNode());
  page.context.globalThis = page.context;
  vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "static", "js", "look_lecture_presentation.js"), "utf8"), page.context);
  let finishLectures;
  const lectureResponse = new Promise((resolve) => { finishLectures = resolve; });
  const taskFetch = page.context.fetch;
  page.context.fetch = async (url) => {
    if (url === "/api/tasks") return taskFetch();
    const data = url.split("?")[0].endsWith("/lectures") ? await lectureResponse : url === "/api/look/active-account" ? { account: { id: "account-a" } } : {};
    if (data.lectures) Object.assign(data, { account_id: "account-a", source: "enrolled" });
    return { ok: true, json: async () => ({ success: true, data }) };
  };
  vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "static", "js", "look_course.js"), "utf8"), page.context);
  await page.settle();
  page.setTasks([{ ...task, status: "completed" }]);
  await page.tick();
  finishLectures({ lectures: [{ id: "lecture", has_replay: true }] });
  await page.settle();
  const row = courseElements["#lookLectures"].children[0];
  assert.equal(row._look.meta, undefined);
  assert.equal(row._look.process.className.includes("unavailable"), false);
  assert.equal(row._look.process.textContent, "开始处理");
  assert.equal(page.intervals.size, 0);
});

test("course task association requires the active account as well as course and lecture IDs", async () => {
  const page = createPage([
    { id: "foreign", status: "running", source: { account_id: "account-b", course_id: "course", lecture_id: "lecture" } },
    { id: "own", status: "completed", source: { account_id: "account-a", course_id: "course", lecture_id: "lecture" } },
  ]);
  const elements = {};
  page.context.document.body = { dataset: { courseId: "course" } };
  page.context.document.createElement = courseNode;
  page.context.document.querySelector = (selector) => (elements[selector] ||= courseNode());
  page.context.globalThis = page.context;
  vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "static", "js", "look_lecture_presentation.js"), "utf8"), page.context);
  const taskFetch = page.context.fetch;
  page.context.fetch = (url) => url === "/api/tasks" ? taskFetch() : Promise.resolve({ ok: true, json: async () => ({ success: true, data: url === "/api/look/active-account" ? { account: { id: "account-a" } } : url.split("?")[0].endsWith("/lectures") ? { account_id: "account-a", source: "enrolled", lectures: [{ id: "lecture", has_replay: true }] } : {} }) });
  vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "static", "js", "look_course.js"), "utf8"), page.context);
  await page.settle();
  const row = elements["#lookLectures"].children[0];
  assert.equal(row._look.process.className.includes("unavailable"), false);
  page.setTasks([{ id: "foreign", status: "running", source: { account_id: "account-b", course_id: "course", lecture_id: "lecture" } }]);
  await page.context.window.TaskCenter.refresh();
  assert.equal(row._look.process.className.includes("unavailable"), false);
});
