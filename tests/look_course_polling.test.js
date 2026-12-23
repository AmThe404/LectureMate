const fs = require("fs");
const path = require("path");
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "..", "static", "js", "look_course.js"), "utf8");

test("background task polling never reloads the course or lecture lists", () => {
  const pollBody = source.slice(source.indexOf("async function pollTasks"), source.indexOf("function renderLectures"));

  assert.match(pollBody, /window\.TaskCenter\.refresh\(\)/);
  assert.doesNotMatch(pollBody, /\/api\/look\/courses/);
  assert.doesNotMatch(pollBody, /loadLectures\(/);
  assert.match(pollBody, /rowsByLecture\.forEach/);
  assert.doesNotMatch(source, /setInterval\(loadLectures/);
});

test("course task snapshots are subscribed from the single task center polling owner", () => {
  assert.match(source, /task-center:updated/);
  assert.match(source, /window\.TaskCenter\.ready/);
  assert.doesNotMatch(source, /pollingTimer|request\("\/api\/tasks"\)/);
  // The only local timer repaints the waiting_retry countdown; it never polls.
  const timers = source.match(/setInterval\([^)]*\)/g) || [];
  assert.deepEqual(timers, ["setInterval(tickCountdown, 1000)"]);
  assert.doesNotMatch(source, /setInterval\(loadLectures/);
});

test("stale lecture metadata is refreshed silently without resetting live task state", () => {
  const renderBody = source.slice(source.indexOf("function renderLectures"), source.indexOf("function updateCourseMetadata"));

  assert.match(source, /lectureData\.cache\?\.stale/);
  assert.match(source, /window\.setTimeout\(refreshLecturesSilently, 0\)/);
  assert.match(source, /lectures\$\{force \? "\/refresh" : ""\}/);
  assert.match(source, /readUrl\("\/lecture-results"\)/);
  assert.match(source, /lectureData\.account_id/);
  assert.match(source, /window\.TaskCenter\.refresh\(\)/);
  assert.doesNotMatch(renderBody, /replaceChildren\(\)/);
});

test("manual refresh forces a Look refresh and retains cached rows on failure", () => {
  assert.match(source, /loadLectures\(\{ force: true \}\)/);
  assert.match(source, /当前显示缓存数据，刷新失败/);
  assert.match(source, /Look 课次已刷新/);
});

function coursePage({ failure, tasks = [], taskReady, snapshot, lectureItems, delayedStatuses, delayedReview, search, replayEnabled = "true", processingEnabled = "false", accountId = "", lectureSource = search ? "search" : "enrolled", onStatusesRequest } = {}) {
  const elements = {};
  const listeners = {};
  const requests = [];
  const node = () => ({
    children: [],
    addEventListener(name, handler) { this[name] = handler; },
    replaceChildren(...items) { this.textContent = ""; this.append(...items); },
    append(...items) { items.forEach((item) => this.insertBefore(item, null)); },
    insertBefore(item, before) {
      if (item.parentNode) item.remove();
      const index = before ? this.children.indexOf(before) : this.children.length;
      this.children.splice(index, 0, item);
      item.parentNode = this;
    },
    remove() {
      if (this.parentNode) this.parentNode.children.splice(this.parentNode.children.indexOf(this), 1);
      this.parentNode = null;
    },
    // Mirror the browser: the attribute keeps the raw relative path while the
    // href property resolves it to an absolute URL.
    setAttribute(name, value) {
      if (name === "href") this._attributes = { ...this._attributes, href: String(value) };
      else this[name] = value;
    },
    getAttribute(name) {
      return this._attributes?.[name] ?? (name === "href" ? null : this[name] === undefined ? null : String(this[name]));
    },
    set href(value) { this.setAttribute("href", value); },
    get href() {
      const raw = this.getAttribute("href");
      return raw === null ? undefined : new URL(raw, "https://look.example.test").href;
    },
    set textContent(value) { this._textContent = value; this.children = []; },
    get textContent() { return this._textContent; },
    get childElementCount() { return this.children.length; },
  });
  if (snapshot) elements["#lookInitialSnapshot"] = { textContent: JSON.stringify(snapshot) };
  const context = {
    document: { body: { dataset: { courseId: "course", lookSource: search ? "search" : "", replayEnabled, processingEnabled, accountId } }, querySelector: (selector) => (elements[selector] ||= node()), createElement: node },
    window: {
      TaskCenter: { ready: taskReady || (failure === "tasks" ? Promise.reject(new Error("tasks unavailable")) : Promise.resolve(tasks)), refresh: () => failure === "tasks" ? Promise.reject(new Error("tasks unavailable")) : Promise.resolve(tasks) },
      addEventListener(name, handler) { listeners[name] = handler; },
      setTimeout() {},
      intervals: new Map(),
      setInterval(callback, delay) { const id = this.intervals.size + 1; this.intervals.set(id, { callback, delay }); return id; },
      clearInterval(id) { this.intervals.delete(id); },
      confirm: () => true,
    },
    fetch: async (url) => {
      requests.push(url);
      if (search && url === "/api/look/search/courses/course") {
        return { ok: true, json: async () => ({ success: true, data: {
          course: { id: "course", name: "线性代数B", teacher: "张甲", semester: { id: "20261", label: "2026 年秋季学期" } },
          lectures: lectureItems || [],
        } }) };
      }
      if (url.endsWith("/review-outline")) {
        if (failure === "review") {
          return { ok: false, status: 503, json: async () => ({ success: false, message: "提纲暂不可用" }) };
        }
        if (delayedReview) return { ok: true, json: () => delayedReview };
        const available = lectureItems || [{ id: "lecture", title: "Lecture" }];
        return { ok: true, json: async () => ({ success: true, data: {
          revision: 0, topics: [], lectures: available.map((lecture) => ({
            lecture_id: lecture.id, title: lecture.title, state: "available",
          })),
        } }) };
      }
      const path = url.split("?")[0];
      const kind = path.endsWith("/lecture-results") ? "statuses" : path === "/api/look/courses" ? "courses" : path === "/api/look/active-account" ? "account" : "lectures";
      if (failure === kind) return { ok: false, status: 503, json: async () => ({ success: false, message: `${kind} unavailable` }) };
      if (kind === "statuses" && onStatusesRequest) return onStatusesRequest();
      if (kind === "statuses" && delayedStatuses) return { ok: true, json: () => delayedStatuses };
      const data = kind === "lectures" ? { account_id: "account-a", source: lectureSource, lectures: lectureItems || [{ id: "lecture", title: "Lecture", has_replay: true }] }
        : kind === "statuses" ? { results: {} }
        : kind === "courses" ? { courses: [{ id: "course", name: "Course" }] }
        : { account: { id: "account-a" } };
      return { ok: true, json: async () => ({ success: true, data }) };
    },
    globalThis: {},
  };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "..", "static", "js", "look_lecture_presentation.js"), "utf8"), context);
  context.LookLecturePresentation = context.globalThis.LookLecturePresentation;
  vm.runInNewContext(source, context);
  return { context, elements, listeners, requests, async settle() { await new Promise(setImmediate); } };
}

function setSandboxClock(context, now) {
  vm.runInContext(`Date.now = () => ${Number(now)};`, context);
}

test("course links to active notes whose lectures are absent from the current list", async () => {
  let finishStatuses;
  const delayedStatuses = new Promise((resolve) => { finishStatuses = resolve; });
  const page = coursePage({ delayedStatuses });
  await page.settle();
  assert.equal(page.elements["#lookUnlistedNotes"].hidden, true);

  finishStatuses({ success: true, data: { account_id: "account-a", results: {
    lecture: { note_status: "active", note_id: "current-note", note_title: "当前课次" },
    archived: { note_status: "active", note_id: "older-note", note_title: "原课次笔记" },
    deleted: { note_status: "deleted", note_id: "deleted-note" },
  } } });
  await page.settle();

  assert.equal(page.elements["#lookUnlistedNotes"].hidden, false);
  const items = page.elements["#lookUnlistedNoteLinks"].children;
  assert.equal(items.length, 1);
  assert.equal(items[0].children[0].textContent, "原课次笔记");
  assert.equal(items[0].children[0].getAttribute("href"), "/notes/older-note?from=course");
});

test("opening a course distinguishes an unpublished outline from a failed read", async () => {
  const empty = coursePage();
  const unavailable = coursePage({ failure: "review" });
  await empty.settle();
  await unavailable.settle();
  assert.equal(empty.elements["#lookReviewAvailability"].textContent, "");
  assert.equal(empty.elements["#lookReviewAvailability"].hidden, true);
  assert.equal(empty.elements["#lookReviewLink"].hidden, true);
  assert.equal(empty.elements["#lookReviewLinkUnavailable"].hidden, false);
  assert.equal(empty.elements["#lookReviewCoverage"].hidden, false);
  assert.equal(empty.elements["#lookReviewCoverage"].textContent, "已纳入 0 节 · 1 节可加入 · 0 节缺笔记");
  assert.equal(unavailable.elements["#lookReviewCoverage"].hidden, true);
  assert.match(unavailable.elements["#lookReviewAvailability"].textContent, /读取课程提纲失败：提纲暂不可用/);
});

test("the course shows confirmed cached review labels and leaves unknown rows blank until refresh", async () => {
  const lectureItems = [{ id: "known" }, { id: "new" }];
  let finishReview;
  const delayedReview = new Promise((resolve) => { finishReview = resolve; });
  const page = coursePage({ lectureItems, delayedReview, snapshot: {
    account_id: "account-a", lectures: lectureItems,
    review: { revision: 0, lectures: [{ lecture_id: "known", state: "missing" }] },
  } });
  const [known, added] = page.elements["#lookLectures"].children.map((row) => row._look);
  assert.equal(known.reviewLabel.textContent, "缺笔记");
  assert.equal(known.choice.hidden, false);
  assert.equal(added.reviewLabel.textContent, "");
  assert.equal(added.choice.hidden, true);
  assert.equal(page.elements["#lookReviewAvailability"].hidden, true);
  assert.equal(page.elements["#lookReviewCoverage"].textContent, "已纳入 0 节 · 0 节可加入 · 1 节缺笔记");

  finishReview({ success: true, data: { revision: 0, lectures: [
    { lecture_id: "known", state: "available" }, { lecture_id: "new", state: "missing" },
  ] } });
  await page.settle();
  assert.equal(known.reviewLabel.textContent, "可加入");
  assert.equal(known.reviewCheckbox.disabled, false);
  assert.equal(added.reviewLabel.textContent, "缺笔记");
  assert.equal(added.choice.hidden, false);
});

test("the cached outline link and counts appear before refresh and update if the outline disappears", async () => {
  const lectureItems = [{ id: "known" }];
  let finishReview;
  const delayedReview = new Promise((resolve) => { finishReview = resolve; });
  const outlineUrl = "/look/accounts/account-a/courses/course/review-outline";
  const { elements, settle } = coursePage({ lectureItems, delayedReview, snapshot: {
    account_id: "account-a", lectures: lectureItems,
    review: { revision: 1, outline_url: outlineUrl, lectures: [{ lecture_id: "known", state: "included" }] },
  } });
  assert.equal(elements["#lookReviewGenerate"].textContent, "更新课程提纲");
  assert.equal(elements["#lookReviewGenerate"].disabled, true);
  assert.equal(elements["#lookReviewLink"].hidden, false);
  assert.equal(elements["#lookReviewLink"].getAttribute("href"), outlineUrl);
  assert.equal(elements["#lookReviewLinkUnavailable"].hidden, true);
  assert.equal(elements["#lookReviewCoverage"].textContent, "已纳入 1 节 · 0 节可加入 · 0 节缺笔记");

  finishReview({ success: true, data: { revision: 0, lectures: [{ lecture_id: "known", state: "missing" }] } });
  await settle();
  assert.equal(elements["#lookReviewGenerate"].textContent, "生成复习提纲");
  assert.equal(elements["#lookReviewLink"].hidden, true);
  assert.equal(elements["#lookReviewLinkUnavailable"].hidden, false);
  assert.equal(elements["#lookReviewCoverage"].textContent, "已纳入 0 节 · 0 节可加入 · 1 节缺笔记");
});

test("a refreshed account clears the review selection and discards its previous response", async () => {
  const lectureItems = Array.from({ length: 8 }, (_, index) => ({ id: `id-${index}`, title: `Lecture ${index}` }));
  const page = coursePage({ lectureItems });
  await page.settle();
  const generate = page.elements["#lookReviewGenerate"];
  page.elements["#lookReviewSelectAll"].click();
  assert.equal(page.elements["#lookReviewSelection"].textContent, "已选 8 节。");
  assert.equal(generate.disabled, false);

  let finishReview;
  const previousFetch = page.context.fetch;
  page.context.fetch = async (url, options) => {
    if (url.endsWith("/review-outline") && options?.method === "POST") {
      assert.match(url, /accounts\/account-a\//);
      assert.deepEqual(JSON.parse(options.body), { lecture_ids: lectureItems.map((lecture) => lecture.id), revision: 0 });
      return new Promise((resolve) => { finishReview = resolve; });
    }
    if (url.split("?")[0].endsWith("/lectures/refresh")) {
      return { ok: true, json: async () => ({ success: true, data: { account_id: "account-b", lectures: lectureItems } }) };
    }
    return previousFetch(url);
  };
  const generation = generate.click();
  assert.equal(generate.disabled, true);
  page.elements["#lookRefreshLectures"].click();
  await page.settle();
  finishReview({ ok: true, json: async () => ({ success: true, data: { task: { status: "queued", id: "old-task" } } }) });
  await generation;
  assert.equal(page.elements["#lookReviewLink"].hidden, true);
  assert.equal(generate.disabled, true);
  assert.ok(page.elements["#lookLectures"].children.every((row) => !row._look.reviewCheckbox.checked));
});

test("course rows use minute precision for all refreshed lectures", async () => {
  const page = coursePage({ lectureItems: [
    { id: "section", title: "2026-10-07第5-6节", date: "2026-10-07", period_label: "5-6", start_time: "13:30:00" },
    { id: "time", title: "2026-10-10 13:30:42", date: "2026-10-10", period_label: "", start_time: "13:30:42" },
    { id: "date", title: "课堂导论", date: "2026-10-12", period_label: "", start_time: "" },
  ] });
  await page.settle();
  assert.deepEqual(page.elements["#lookLectures"].children.map((row) => row._look.title.textContent),
    ["2026-10-07 · 13:30", "2026-10-10 · 13:30", "2026-10-12"]);
});

test("successful lectures render before a slow auxiliary task snapshot resolves", async () => {
  let finishTasks;
  const page = coursePage({ taskReady: new Promise((resolve) => { finishTasks = resolve; }) });
  await page.settle();
  assert.equal(page.elements["#lookLectures"].children[0]._look.title.textContent, "Lecture");
  finishTasks([]);
  await page.settle();
});

for (const failure of ["statuses", "account", "tasks"]) {
  test(`initial ${failure} failure leaves successful lecture rows visible with degraded state`, async () => {
    const page = coursePage({ failure, tasks: [{ status: "running", source: { account_id: "account-a", course_id: "course", lecture_id: "lecture" } }] });
    await page.settle();
    const row = page.elements["#lookLectures"].children[0];
    assert.equal(row?._look.title.textContent, "Lecture");
    assert.match(page.elements["#lookLectureState"].textContent, /unavailable/);
    if (failure === "account") assert.equal(row._look.process.className.includes("unavailable"), false);
  });
}

test("unknown active account never associates tasks even with a matching course and lecture", async () => {
  const page = coursePage({ failure: "account", tasks: [{ status: "running", source: { account_id: null, course_id: "course", lecture_id: "lecture" } }] });
  await page.settle();
  assert.equal(page.elements["#lookLectures"].children[0]._look.process.className.includes("unavailable"), false);
});

test("failed forced lecture refresh keeps cached rows", async () => {
  const page = coursePage();
  await page.settle();
  const row = page.elements["#lookLectures"].children[0];
  page.context.fetch = async (url) => url.split("?")[0].endsWith("/lectures/refresh")
    ? { ok: false, status: 503, json: async () => ({ success: false, message: "refresh unavailable" }) }
    : { ok: true, json: async () => ({ success: true, data: {} }) };
  page.elements["#lookRefreshLectures"].click();
  await page.settle();
  assert.equal(page.elements["#lookLectures"].children[0], row);
  assert.match(page.elements["#lookLectureState"].textContent, /当前显示缓存数据，刷新失败/);
});

test("course and lecture cache populate first-frame metadata and rows", () => {
  const page = coursePage({ snapshot: {
    account_id: "account-a", courses: [{ id: "course", name: "Linear Algebra", teacher: "Teacher" }],
    lectures: [{ id: "lecture", title: "Cached lecture", has_replay: true }],
  } });
  assert.equal(page.elements["#lookCourseName"].textContent, "Linear Algebra");
  assert.equal(page.elements["#lookCourseTeacher"].textContent, "授课教师：Teacher");
  assert.equal(page.elements["#lookLectures"].children[0]._look.title.textContent, "Cached lecture");
  assert.notEqual(page.elements["#lookLectures"].textContent, "正在获取课次…");
});

test("replay links follow the account that supplied each lecture list", async () => {
  const items = [{ id: "lecture", has_replay: true }, { id: "missing", has_replay: false }];
  const page = coursePage({ snapshot: { account_id: "cached-account", lectures: items }, lectureItems: items });
  const [available, missing] = page.elements["#lookLectures"].children;
  assert.equal(available._look.replay.getAttribute("href"), "/look/accounts/cached-account/courses/course/lectures/lecture/replay");
  assert.equal(missing._look.replay.hidden, true);
  await page.settle();
  assert.equal(available._look.replay.getAttribute("href"), "/look/accounts/cached-account/courses/course/lectures/lecture/replay");
  assert.equal(page.requests.some((url) => url.endsWith("/replay")), false);
});

test("no cache fetch creates all 24 rows from an empty DOM", async () => {
  const items = Array.from({ length: 24 }, (_, index) => ({ id: `lecture-${index}`, title: `Lecture ${index}`, has_replay: true }));
  const page = coursePage({ snapshot: { account_id: "account-a", courses: [], lectures: null }, lectureItems: items });
  assert.equal(page.elements["#lookLectures"].children.length, 0);
  await page.settle();
  assert.equal(page.elements["#lookLectures"].children.length, 24);
  assert.equal(page.elements["#lookLectures"].children[23]._look.title.textContent, "Lecture 23");
});

test("same snapshot preserves every row and action identity across refresh", async () => {
  const page = coursePage();
  await page.settle();
  const row = page.elements["#lookLectures"].children[0];
  const action = row._look.view;
  const note = row._look.noteAction.children[0];
  await page.elements["#lookRefreshLectures"].click();
  await page.settle();
  assert.equal(page.elements["#lookLectures"].children[0], row);
  assert.equal(row._look.view, action);
  assert.equal(row._look.noteAction.children[0], note);
});

test("one changed task updates only its matching row", async () => {
  const items = ["one", "two"].map((id) => ({ id, title: id, has_replay: true }));
  const page = coursePage({ lectureItems: items });
  await page.settle();
  const [first, second] = page.elements["#lookLectures"].children;
  const firstAction = first._look.view;
  const secondAction = second._look.view;
  page.listeners["task-center:updated"]({ detail: [{ status: "running", source: { account_id: "account-a", course_id: "course", lecture_id: "two" } }] });
  assert.equal(first._look.view, firstAction);
  // The second row's Note link keeps its target (none); its busy state shows on
  // the operation buttons instead of replacing the link node.
  assert.equal(second._look.view, secondAction);
  assert.equal(second._look.process.className.includes("unavailable"), true);
  assert.equal(second._look.regenerate.className.includes("unavailable"), true);
});

test("a waiting_retry task keeps its lecture busy, shows the countdown and retry attempt, and keeps counting down", async () => {
  let finishStatuses;
  const page = coursePage({
    tasks: [{ status: "running", source: { account_id: "account-a", course_id: "course", lecture_id: "lecture" } }],
    delayedStatuses: new Promise((resolve) => { finishStatuses = resolve; }),
  });
  await page.settle();
  finishStatuses({ success: true, data: { results: {
    lecture: { note_status: "active", note_id: "old-note", has_processing_history: true },
  } } });
  await page.settle();
  const row = page.elements["#lookLectures"].children[0];
  assert.equal(row._look.taskStatus.hidden, true);
  assert.equal(row._look.taskStatus.textContent, "");
  // The old Note stays readable while a new task waits to retry.
  assert.equal(row._look.view.getAttribute("href"), "/notes/old-note?from=course");
  const oldNoteLink = row._look.view;
  const viewAction = row._look.viewAction;
  const requestCount = page.requests.length;

  let nowMs = 1_800_000_000_000;
  setSandboxClock(page.context, nowMs);
  try {
    const waiting = { id: "task", status: "waiting_retry", source: { account_id: "account-a", course_id: "course", lecture_id: "lecture" },
      progress: { message: "等待转写服务恢复", detail: "进度已保存，无需重新上传音频" },
      waiting_retry: { next_at: nowMs / 1000 + 10, retry_count: 2, retry_limit: 3, delay_seconds: 20 } };
    page.listeners["task-center:updated"]({ detail: [waiting] });
    assert.equal(row._look.taskStatus.hidden, false);
    // Entering the wait state repaints the wait text only: the action area and
    // its old Note link keep their identity and no request is sent.
    assert.equal(row._look.viewAction, viewAction);
    assert.equal(row._look.view, oldNoteLink);
    assert.equal(row._look.viewAction.children[0], oldNoteLink);
    assert.equal(page.requests.length, requestCount);
    assert.equal(row._look.taskStatus.textContent, "进度已保存，无需重新上传音频 · 第 2/3 次 · 10 秒后自动重试");
    assert.equal(row._look.process.className.includes("unavailable"), true);
    assert.equal(page.elements["#lookLectures"].children[0], row);
    assert.deepEqual([...page.context.window.intervals.values()].map(({ delay }) => delay), [1000]);

    nowMs += 4000;
    setSandboxClock(page.context, nowMs);
    page.context.window.intervals.get(1).callback();
    assert.equal(row._look.taskStatus.textContent, "进度已保存，无需重新上传音频 · 第 2/3 次 · 6 秒后自动重试");

    // The tick repaints only the wait text: the action area and its focused
    // Note link keep their identity and no request is sent.
    assert.equal(row._look.viewAction, viewAction);
    assert.equal(row._look.viewAction.children[0], oldNoteLink);
    assert.equal(row._look.view, oldNoteLink);
    assert.equal(oldNoteLink.getAttribute("href"), "/notes/old-note?from=course");
    assert.equal(page.requests.length, requestCount);
    assert.equal(page.context.window.intervals.size, 1);

    page.listeners["task-center:updated"]({ detail: [{ ...waiting, status: "completed" }] });
    assert.equal(row._look.taskStatus.hidden, true);
    assert.equal(row._look.taskStatus.textContent, "");
    assert.equal(page.context.window.intervals.size, 0);
  } finally {
    vm.runInContext("delete Date.now;", page.context);
  }
});

test("a Note result arriving after the wait state links the existing view button and a same-target retry switch keeps the link node", async () => {
  let finishStatuses;
  const nowMs = 1_800_000_000_000;
  const page = coursePage({
    tasks: [{ status: "waiting_retry", source: { account_id: "account-a", course_id: "course", lecture_id: "lecture" },
      waiting_retry: { next_at: nowMs / 1000 + 10, retry_count: 1, retry_limit: 3 } }],
    delayedStatuses: new Promise((resolve) => { finishStatuses = resolve; }),
  });
  setSandboxClock(page.context, nowMs);
  await page.settle();
  try {
    const row = page.elements["#lookLectures"].children[0];
    const viewAction = row._look.viewAction;
    const requestCount = page.requests.length;
    // The wait state was rendered before any Note result: the view action is an
    // unlinked button that explains the absence.
    const unlinked = row._look.view;
    assert.equal(unlinked.href, undefined);
    assert.equal(unlinked.type, "button");
    assert.equal(viewAction.children[0], unlinked);
    assert.equal(row._look.taskStatus.hidden, false);
    assert.equal(row._look.taskStatus.textContent, "等待转写服务恢复 · 第 1/3 次 · 10 秒后自动重试");
    assert.equal(page.context.window.intervals.size, 1);

    // The old Note result arrives while the task still waits: the same slot now
    // holds a real link to that Note instead of the unlinked button, and the
    // countdown keeps running without a new request.
    finishStatuses({ success: true, data: { results: {
      lecture: { note_status: "active", note_id: "old-note", has_processing_history: true },
    } } });
    await page.settle();
    const link = row._look.view;
    assert.notEqual(link, unlinked);
    assert.equal(viewAction.children[0], link);
    assert.equal(viewAction.children.length, 1);
    assert.equal(link.getAttribute("href"), "/notes/old-note?from=course");
    assert.equal(link.textContent, "查看笔记");
    assert.equal(row._look.taskStatus.hidden, false);
    assert.equal(row._look.process.className.includes("unavailable"), true);
    assert.equal(page.requests.length, requestCount);
    setSandboxClock(page.context, nowMs + 4000);
    page.context.window.intervals.get(1).callback();
    assert.equal(row._look.taskStatus.textContent, "等待转写服务恢复 · 第 1/3 次 · 6 秒后自动重试");
    assert.equal(row._look.view, link);
    assert.equal(page.requests.length, requestCount);

    // The due retry flips the same task back to running: the Note target is
    // unchanged, so the mounted link node (and any keyboard focus on it) stays.
    // The browser resolves a.href to an absolute URL; the raw attribute keeps the
    // relative path the row compares against.
    assert.equal(link.href, "https://look.example.test/notes/old-note?from=course");
    assert.equal(link.getAttribute("href"), "/notes/old-note?from=course");
    page.listeners["task-center:updated"]({ detail: [{ id: "task", status: "running",
      source: { account_id: "account-a", course_id: "course", lecture_id: "lecture" } }] });
    assert.equal(row._look.view, link);
    assert.equal(viewAction.children[0], link);
    assert.equal(link.href, "https://look.example.test/notes/old-note?from=course");
    assert.equal(link.getAttribute("href"), "/notes/old-note?from=course");
    assert.equal(row._look.taskStatus.hidden, true);
    assert.equal(row._look.taskStatus.textContent, "");
    assert.equal(row._look.process.className.includes("unavailable"), true);
    assert.equal(page.requests.length, requestCount);

    // A different Note target (a new result for the same lecture) arriving on
    // the original page: the row stays mounted, the old link is replaced in the
    // same slot and the new link points at the new Note.
    const nextId = "new-note";
    page.context.fetch = async (url) => {
      page.requests.push(url);
      const path = url.split("?")[0];
      if (path.endsWith("/lecture-results")) {
        return { ok: true, json: async () => ({ success: true, data: { results: {
          lecture: { note_status: "active", note_id: nextId, has_processing_history: true },
        } } }) };
      }
      if (path === "/api/look/active-account") {
        return { ok: true, json: async () => ({ success: true, data: { account: { id: "account-a" } } }) };
      }
      if (path === "/api/look/courses") {
        return { ok: true, json: async () => ({ success: true, data: { courses: [{ id: "course", name: "Course" }] } }) };
      }
      return { ok: true, json: async () => ({ success: true, data: {
        account_id: "account-a", source: "enrolled", lectures: [{ id: "lecture", title: "Lecture", has_replay: true }],
      } }) };
    };
    const beforeRefresh = page.requests.length;
    await page.elements["#lookRefreshLectures"].click();
    await page.settle();
    assert.ok(page.requests.length > beforeRefresh);
    assert.equal(page.elements["#lookLectures"].children[0], row);
    const replaced = row._look.view;
    assert.notEqual(replaced, link);
    assert.equal(viewAction.children.length, 1);
    assert.equal(viewAction.children[0], replaced);
    assert.equal(replaced.textContent, "查看笔记");
    assert.equal(replaced.getAttribute("href"), `/notes/${nextId}?from=course`);
    assert.equal(replaced.href, `https://look.example.test/notes/${nextId}?from=course`);
    assert.equal(row._look.taskStatus.hidden, true);
    assert.equal(row._look.process.className.includes("unavailable"), true);
    page.listeners["task-center:updated"]({ detail: [] });
    assert.equal(page.context.window.intervals.size, 0);
  } finally {
    vm.runInContext("delete Date.now;", page.context);
  }
});

test("a waiting_retry review task keeps the outline controls busy and shows its next attempt", async () => {
  const lectureItems = [{ id: "known" }];
  let finishReview;
  const delayedReview = new Promise((resolve) => { finishReview = resolve; });
  const tasks = [{ id: "review", task_type: "course_review", status: "running",
    source: { account_id: "account-a", course_id: "course" }, progress: { detail: "" } }];
  const page = coursePage({ lectureItems, delayedReview, tasks, snapshot: {
    account_id: "account-a", lectures: lectureItems,
    review: { revision: 0, lectures: [{ lecture_id: "known", state: "available" }] },
  } });
  finishReview({ success: true, data: { revision: 0, lectures: [{ lecture_id: "known", state: "available" }] } });
  await page.settle();
  const nowMs = 1_800_000_000_000;
  setSandboxClock(page.context, nowMs);
  try {
    page.listeners["task-center:updated"]({ detail: [{ ...tasks[0], status: "waiting_retry",
      waiting_retry: { next_at: nowMs / 1000 + 30, retry_count: 1, retry_limit: 3 } }] });
    const progress = page.elements["#lookReviewProgress"].textContent;
    assert.match(progress, /等待转写服务恢复/);
    assert.match(progress, /第 1\/3 次 · 30 秒后自动重试/);
    assert.equal(page.elements["#lookReviewTask"].hidden, false);
    assert.equal(page.elements["#lookReviewRetry"].hidden, true);
    assert.equal(page.elements["#lookReviewGenerate"].disabled, true);
    assert.equal(page.elements["#lookReviewSelectAll"].disabled, true);
    assert.equal(page.context.window.intervals.size, 1);
    const progressNode = page.elements["#lookReviewProgress"];
    const requests = page.requests.length;
    setSandboxClock(page.context, nowMs + 5000);
    page.context.window.intervals.get(1).callback();
    assert.match(progressNode.textContent, /第 1\/3 次 · 25 秒后自动重试/);
    assert.equal(page.elements["#lookReviewProgress"], progressNode);
    assert.equal(page.requests.length, requests);
  } finally {
    vm.runInContext("delete Date.now;", page.context);
  }
});

test("one changed result patches only its matching row", async () => {
  let finishStatus;
  const page = coursePage({
    lectureItems: ["one", "two"].map((id) => ({ id, title: id, has_replay: true })),
    delayedStatuses: new Promise((resolve) => { finishStatus = resolve; }),
  });
  await page.settle();
  const [first, second] = page.elements["#lookLectures"].children;
  const firstAction = first._look.view;
  const secondAction = second._look.view;
  finishStatus({ success: true, data: { results: { two: { note_status: "active", note_id: "note-two", has_processing_history: true } } } });
  await page.settle();
  assert.equal(page.elements["#lookLectures"].children[0], first);
  assert.equal(page.elements["#lookLectures"].children[1], second);
  assert.equal(first._look.view, firstAction);
  assert.notEqual(second._look.view, secondAction);
  assert.equal(second._look.view.getAttribute("href"), "/notes/note-two?from=course");
});

test("empty cached lecture list inserts 24 rows when refresh returns lectures", async () => {
  const items = Array.from({ length: 24 }, (_, index) => ({ id: `lecture-${index}`, title: `Lecture ${index}` }));
  const page = coursePage({ snapshot: { account_id: "account-a", courses: [], lectures: [] }, lectureItems: items });
  assert.equal(page.elements["#lookLectures"].children.length, 0);
  await page.settle();
  assert.equal(page.elements["#lookLectures"].children.length, 24);
});

test("reconcile removes absent rows and moves retained rows without replacing them", async () => {
  const page = coursePage({ lectureItems: ["one", "two", "three"].map((id) => ({ id, title: id })) });
  await page.settle();
  const [one, two, three] = page.elements["#lookLectures"].children;
  page.context.fetch = async (url) => ({ ok: true, json: async () => ({ success: true, data: url.split("?")[0].endsWith("/refresh")
    ? { account_id: "account-a", source: "enrolled", lectures: [{ id: "three", title: "three" }, { id: "one", title: "one" }] }
    : url === "/api/look/active-account" ? { account: { id: "account-a" } } : {} }) });
  await page.elements["#lookRefreshLectures"].click();
  assert.deepEqual(page.elements["#lookLectures"].children, [three, one]);
  assert.equal(two.parentNode, null);
});

test("lecture list is visible while result and task snapshots remain pending", async () => {
  let finishStatus, finishTasks;
  const page = coursePage({
    delayedStatuses: new Promise((resolve) => { finishStatus = resolve; }),
    taskReady: new Promise((resolve) => { finishTasks = resolve; }),
  });
  await page.settle();
  assert.equal(page.elements["#lookLectures"].children[0]._look.title.textContent, "Lecture");
  finishStatus({ success: true, data: { results: {} } });
  finishTasks([]);
  await page.settle();
});

test("result failure leaves all fetched rows visible", async () => {
  const page = coursePage({ failure: "statuses", lectureItems: Array.from({ length: 24 }, (_, index) => ({ id: String(index), title: String(index) })) });
  await page.settle();
  assert.equal(page.elements["#lookLectures"].children.length, 24);
  assert.match(page.elements["#lookLectureState"].textContent, /statuses unavailable/);
});

function setup({ result = {}, task, replay = true, confirm = true, request } = {}) {
  const context = { globalThis: {} };
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "..", "static", "js", "look_lecture_presentation.js"), "utf8"), context);
  context.LookLecturePresentation = context.globalThis.LookLecturePresentation;
  context.resultsByLecture = { lecture: { processing_status: "completed", active_result_available: true, has_processing_history: true, has_completed_generation: true, note_status: "deleted", note_restore_available: true, note_regenerate_available: true, ...result } };
  context.tasksByLecture = task ? { lecture: task } : {};
  context.activeStatuses = new Set(["queued", "running"]);
  context.document = { createElement: () => ({
    children: [],
    append(...items) { this.children.push(...items); },
    replaceChildren() { this.children = []; },
    setAttribute(name, value) { if (name === "href") this._attributes = { ...this._attributes, href: String(value) }; else this[name] = value; },
    getAttribute(name) { return this._attributes?.[name] ?? null; },
    get href() { const raw = this.getAttribute("href"); return raw === null ? undefined : new URL(raw, "https://look.example.test").href; },
    set href(value) { this.setAttribute("href", value); },
    addEventListener(event, handler) { this[event] = handler; },
  }) };
  context.courseId = "course";
  context.courseUrl = (suffix = "") => `/api/look/courses/${context.courseId}${suffix}`;
  context.readUrl = context.courseUrl;
  context.searchProcessingEnabled = false;
  context.boundAccountId = "";
  const confirmations = [];
  context.window = { confirm: (message) => { confirmations.push(message); return confirm; }, location: { assign() {} } };
  context.setState = (message) => { context.message = message; };
  context.pollTasks = async () => {};
  const requests = [];
  context.fetch = async (url) => ({
    ok: true, headers: { get: (name) => name === "ETag" ? '"note-revision"' : null },
    json: async () => ({ success: true, data: { id: url.split("/").pop() } }),
  });
  context.request = async (url, options) => {
    requests.push({ url, options });
    if (request) return request(url, options);
    return url.endsWith("/note/restore") ? { ...context.resultsByLecture.lecture, note_status: "active", note_id: "restored", note_restore_available: false } : { task_id: "task" };
  };
  context.reviewAccountId = null;
  vm.runInNewContext(source.slice(source.indexOf("function updateRow"), source.indexOf("async function refreshLectureResult")), context);
  const row = context.renderLecture({ id: "lecture", has_replay: replay });
  context.refreshLectureResult = async (lectureId) => {
    context.resultsByLecture[lectureId] = await context.request(`/api/look/courses/course/lectures/${lectureId}/result`);
    context.updateRow(row);
  };
  return { context, row, requests, confirmations };
}

test("deleted Note restores exactly through restore endpoint without starting generation", async () => {
  const { row, requests, context } = setup({ replay: false });
  assert.equal(row._look.noteAction.children[0].textContent, "恢复笔记");
  assert.equal(row._look.meta, undefined);
  await row._look.noteAction.children[0].click();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, "/api/look/courses/course/lectures/lecture/note/restore");
  assert.equal(requests[0].options.method, "POST");
  assert.equal(row._look.noteAction.children[0].textContent, "删除笔记");
  assert.equal(row._look.view.getAttribute("href"), "/notes/restored?from=course");
  context.updateRow(row);
  assert.equal(row._look.view.getAttribute("href"), "/notes/restored?from=course");
});

test("missing Note with recoverable artifacts can be restored before regenerating", async () => {
  const { row, requests } = setup({ replay: false, result: {
    note_status: "missing", note_regenerate_available: false, regenerate_reason: "笔记记录缺失，请先恢复笔记。",
  } });
  assert.match(row._look.noteAction.children[0].className, /primary/);
  await row._look.regenerate.click();
  assert.equal(requests.length, 0);
  await row._look.noteAction.children[0].click();
  assert.equal(requests.length, 1);
  assert.match(requests[0].url, /\/note\/restore$/);
  assert.equal(row._look.view.getAttribute("href"), "/notes/restored?from=course");
});

test("deleted and active Notes regenerate without replay, force payload, or restore", async () => {
  for (const note_status of ["deleted", "active"]) {
    const { row, requests, confirmations } = setup({ replay: false, result: { note_status, note_id: "old" } });
    assert.equal(row._look.regenerate.hidden, false);
    assert.match(row._look.regenerate.title, /基于现有转写/);
    assert.equal(row._look.process.textContent, "重新处理");
    await row._look.regenerate.click();
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, "/api/look/courses/course/lectures/lecture/regenerate");
    assert.equal(requests[0].options.method, "POST");
    assert.equal(requests[0].options.body, undefined);
    assert.equal(confirmations.length, 0);
  }
});

test("deleted and active generations reprocess only after explicit high-cost confirmation", async () => {
  for (const note_status of ["deleted", "active"]) {
    const { row, requests, confirmations } = setup({ result: { note_status, note_id: "old" } });
    assert.equal(row._look.process.textContent, "重新处理");
    await row._look.process.click();
    assert.equal(requests.length, 1);
    assert.equal(requests[0].url, "/api/look/courses/course/lectures/lecture/reprocess");
    assert.equal(requests[0].options.body, undefined);
    assert.equal(confirmations.length, 1);
    for (const term of ["音频", "ASR", "转写文本", "时间线", "课件", "笔记", "课堂分析", "成本", "旧的有效", "失败不会替换"]) assert.ok(confirmations[0].includes(term));
  }
});

test("cancelled reprocess and missing replay send no request", async () => {
  for (const options of [{ confirm: false }, { replay: false }]) {
    const { row, requests } = setup(options);
    await row._look.process.click();
    assert.equal(requests.length, 0);
  }
});

test("active tasks keep business labels and explain conflicting clicks", async () => {
  for (const status of ["queued", "running"]) {
    const { row, requests, context } = setup({ task: { status } });
    assert.equal(row._look.process.textContent, "重新处理");
    assert.equal(row._look.regenerate.textContent, "重新生成笔记");
    assert.equal(row._look.noteAction.children[0].textContent, "恢复笔记");
    await row._look.process.click();
    await row._look.regenerate.click();
    await row._look.noteAction.children[0].click();
    assert.match(context.message, /已有课堂处理任务正在运行/);
    assert.equal(requests.length, 0);
  }
  const { row } = setup({ task: { status: "running" }, result: { note_status: "active", note_id: "old" } });
  assert.equal(row._look.view.getAttribute("href"), "/notes/old?from=course");
});

test("processing result blocks every operation even before task snapshot arrives", async () => {
  for (const result of [{ processing_status: "processing" }, { is_running: true }]) {
    const { row, requests, context } = setup({ result });
    await row._look.regenerate.click();
    await row._look.process.click();
    await row._look.noteAction.children[0].click();
    assert.match(context.message, /已有课堂处理任务正在运行/);
    assert.equal(requests.length, 0);
  }
});

test("pending operation rejects duplicate submissions without relabeling actions", async () => {
  let finish;
  const { row, requests, context } = setup({ request: () => new Promise((resolve) => { finish = resolve; }) });
  const pending = row._look.regenerate.click();
  assert.equal(row["aria-busy"], "true");
  assert.equal(row._look.regenerate.textContent, "重新生成笔记");
  assert.equal(row._look.process.textContent, "重新处理");
  await row._look.process.click();
  assert.match(context.message, /已有课堂处理任务正在运行/);
  assert.equal(requests.length, 1);
  finish({ task_id: "task" });
  await pending;
  assert.equal(row["aria-busy"], "false");
});

test("failed tasks retain standard actions; Task Center owns retry", async () => {
  for (const status of ["failed", "interrupted"]) {
    for (const operation of ["process", "regenerate", "reprocess"]) {
      const { row, requests, confirmations } = setup({ task: { id: "failed-task", status, operation } });
      assert.equal(row._look.process.textContent, "重新处理");
      assert.equal(row._look.regenerate.textContent, "重新生成笔记");
      await row._look.process.click();
      assert.equal(requests.length, 1);
      assert.equal(requests[0].url, "/api/look/courses/course/lectures/lecture/reprocess");
      assert.equal(requests[0].options.body, undefined);
      assert.equal(confirmations.length, 1);
    }
  }
});

test("unavailable regeneration stays visible and request failures restore controls", async () => {
  const unavailable = setup({ result: { note_regenerate_available: false } });
  assert.equal(unavailable.row._look.regenerate.hidden, false);
  await unavailable.row._look.regenerate.click();
  assert.equal(unavailable.requests.length, 0);
  assert.match(unavailable.context.message, /没有可复用的转写结果/);
  const { row, context } = setup({ request: async () => { throw new Error("network failure"); } });
  await row._look.regenerate.click();
  assert.equal(context.message, "network failure");
  assert.equal(row._look.regenerate.textContent, "重新生成笔记");
  assert.equal(row._look.process.textContent, "重新处理");
});

test("first processing still uses process and valid old generation remains accessible after failure", async () => {
  const initial = setup({ result: { processing_status: "not_started", note_status: "not_created", has_processing_history: false, has_completed_generation: false, active_result_available: false, note_regenerate_available: false, note_restore_available: false } });
  await initial.row._look.process.click();
  assert.equal(initial.requests[0].url, "/api/look/courses/course/lectures/lecture/process");
  const { row } = setup({ result: { processing_status: "failed", note_status: "active", note_id: "old", message: "Old generation preserved" } });
  assert.equal(row._look.process.textContent, "重新处理");
  assert.equal(row._look.meta, undefined);
  assert.equal(row._look.view.getAttribute("href"), "/notes/old?from=course");
});

test("fixed actions remain present without artifacts and explain why unavailable", async () => {
  const { row, requests, context } = setup({ replay: false, result: { processing_status: "not_started", has_processing_history: false, has_completed_generation: false, active_result_available: false, note_status: "not_created", note_id: "", note_restore_available: false, note_regenerate_available: false } });
  assert.equal(row._look.meta, undefined);
  assert.equal(row._look.view.textContent, "查看笔记");
  assert.equal(row._look.regenerate.hidden, false);
  assert.equal(row._look.process.textContent, "开始处理");
  await row._look.view.click();
  assert.match(context.message, /没有可查看的笔记/);
  await row._look.regenerate.click();
  assert.match(context.message, /没有可复用的转写结果/);
  await row._look.process.click();
  assert.match(context.message, /暂无可用回放/);
  assert.equal(requests.length, 0);
});

test("failed latest attempts retain old Note fact and all standard business actions", () => {
  for (const operation of ["regenerate", "reprocess"]) {
    const { row } = setup({ task: { status: "failed", operation }, result: { processing_status: "failed", note_status: "active", note_id: "old" } });
    assert.equal(row._look.meta, undefined);
    assert.equal(row._look.view.textContent, "查看笔记");
    assert.equal(row._look.noteAction.children[0].textContent, "删除笔记");
    assert.equal(row._look.regenerate.textContent, "重新生成笔记");
    assert.equal(row._look.process.textContent, "重新处理");
  }
});

test("active Note deletion and deleted Note restoration use a single action position", async () => {
  const { row, requests, context } = setup({ result: { note_status: "active", note_id: "old" }, request: async (url) => {
    if (url === "/api/notes/old") return {};
    if (url.endsWith("/result")) return { ...context.resultsByLecture.lecture, note_status: "deleted", note_id: "", note_restore_available: true };
    return { ...context.resultsByLecture.lecture, note_status: "active", note_id: "old", note_restore_available: false };
  } });
  assert.equal(row._look.noteAction.children.length, 1);
  assert.equal(row._look.noteAction.children[0].textContent, "删除笔记");
  await row._look.noteAction.children[0].click();
  assert.equal(requests[0].url, "/api/notes/old");
  assert.equal(requests[0].options.method, "DELETE");
  assert.equal(requests[0].options.headers["If-Match"], '"note-revision"');
  assert.equal(row._look.noteAction.children[0].textContent, "恢复笔记");
  await row._look.noteAction.children[0].click();
  assert.equal(requests[2].url.endsWith("/note/restore"), true);
  assert.equal(row._look.noteAction.children[0].textContent, "删除笔记");
});

test("operation wording remains distinct during active tasks without replacing actions", async () => {
  for (const [operation, wording] of [["process", "正在处理"], ["regenerate", "正在重新生成笔记"], ["reprocess", "正在重新处理课程"]]) {
    const { row, context, requests } = setup({ task: { status: "running", operation }, result: { note_status: "active", note_id: "old" } });
    assert.equal(row._look.meta, undefined);
    assert.equal(row._look.process.textContent, "重新处理");
    assert.equal(row._look.regenerate.textContent, "重新生成笔记");
    await row._look.regenerate.click();
    assert.match(context.message, /已有课堂处理任务正在运行/);
    assert.equal(requests.length, 0);
  }
});

test("stale restore errors surface backend reason and refresh the lecture result", async () => {
  const { row, requests, context } = setup({ request: async (url) => {
    if (url.endsWith("/note/restore")) throw Object.assign(new Error("笔记已由其他操作恢复"), { status: 409 });
    return { ...context.resultsByLecture.lecture, note_status: "active", note_id: "restored", note_restore_available: false };
  } });
  await row._look.noteAction.children[0].click();
  assert.match(context.message, /已由其他操作恢复/);
  assert.equal(requests.length, 2);
  assert.equal(requests[1].url, "/api/look/courses/course/lectures/lecture/result");
  assert.equal(row._look.view.getAttribute("href"), "/notes/restored?from=course");
  assert.equal(row._look.noteAction.children[0].textContent, "删除笔记");
});

test("390px course layout wraps the navbar", () => {
  const css = fs.readFileSync(path.join(__dirname, "..", "static", "css", "style.css"), "utf8");
  const mobile = css.slice(css.indexOf("@media (max-width: 720px) {", css.indexOf("body[data-course-id] .look-lecture-row")));
  assert.match(mobile, /\n\s*\.app-navbar\s*\{[^}]*flex-wrap:\s*wrap/s);
});

test("course-facing source and initial template contain no redundant status prefix", () => {
  const presentation = fs.readFileSync(path.join(__dirname, "..", "static", "js", "look_lecture_presentation.js"), "utf8");
  const template = fs.readFileSync(path.join(__dirname, "..", "templates", "look_course.html"), "utf8");
  for (const content of [source, presentation, template]) assert.doesNotMatch(content, /(?:状态|处理状态|当前状态)：/);
});

test("lecture rows render only the title in the left details block", () => {
  const { row } = setup({ result: { note_status: "deleted", has_processing_history: true } });
  assert.equal(row._look.title.textContent, "未命名课次");
  assert.equal(row._look.title.parentNode?.querySelector?.("p"), undefined);
  assert.equal(row._look.meta, undefined);
});

test("one primary action follows the usable Note, restore, then first-process facts", () => {
  const cases = [
    [{ note_status: "active", note_id: "note", active_result_available: true }, true, "view"],
    [{ note_status: "active", note_id: "note", active_result_available: true, processing_status: "failed" }, true, "view"],
    [{ note_status: "deleted", note_id: "", active_result_available: true }, true, "note"],
    [{ note_status: "not_created", note_id: "", note_restore_available: false, has_processing_history: false, active_result_available: false }, true, "process"],
    [{ note_status: "not_created", note_id: "", note_restore_available: false, has_processing_history: false, active_result_available: false }, false, null],
    [{ note_status: "deleted", note_restore_available: false }, true, null],
  ];
  for (const [result, replay, primary] of cases) {
    const { row } = setup({ result, replay });
    const actions = { view: row._look.view, note: row._look.noteAction.children[0], regenerate: row._look.regenerate, process: row._look.process };
    assert.deepEqual(Object.keys(actions).filter((key) => actions[key].className.split(" ").includes("primary")), primary ? [primary] : []);
    assert.equal(row._look.process.textContent, result.has_processing_history === false ? "开始处理" : "重新处理");
    assert.notEqual(row._look.process.textContent, "重新处理课程");
  }
  const firstLoad = setup({ replay: true });
  delete firstLoad.context.resultsByLecture.lecture;
  firstLoad.context.updateRow(firstLoad.row);
  assert.equal(firstLoad.row._look.process.className, "button primary");
  assert.equal(firstLoad.row._look.process.textContent, "开始处理");
});

test("running without an active Note has no primary but keeps usable old Note primary", () => {
  for (const [note_status, note_id, primary] of [["not_created", "", false], ["active", "note", true]]) {
    const { row } = setup({ result: { note_status, note_id }, task: { status: "running", operation: "reprocess" } });
    assert.equal(row._look.view.className.includes("primary"), primary);
    assert.equal([row._look.view, row._look.noteAction.children[0], row._look.regenerate, row._look.process].filter((button) => button.className.includes("primary")).length, Number(primary));
  }
});

test("unavailable buttons look unavailable but remain clickable for a reason", async () => {
  const { row, context, requests } = setup({ replay: false, result: { note_status: "not_created", note_id: "", note_restore_available: false, note_regenerate_available: false, active_result_available: false, has_processing_history: false } });
  for (const button of [row._look.view, row._look.noteAction.children[0], row._look.regenerate, row._look.process]) {
    assert.equal(button.className.includes("unavailable"), true);
    assert.equal(button.className.includes("primary"), false);
    await button.click();
    assert.ok(context.message);
  }
  assert.equal(requests.length, 0);
});

test("failed reprocess or regenerate keeps deleted Note recovery and old upstream artifacts", async () => {
  for (const operation of ["regenerate", "reprocess"]) {
    const { row, requests } = setup({
      task: { status: "failed", operation },
      result: { processing_status: "failed", note_status: "deleted", note_id: "", has_processing_history: true, has_completed_generation: true, active_result_available: true, note_restore_available: true, note_regenerate_available: true },
    });
    assert.equal(row._look.meta, undefined);
    assert.equal(row._look.process.textContent, "重新处理");
    assert.equal(row._look.noteAction.children[0].className, "button primary");
    assert.equal(row._look.regenerate.className, "button");
    await row._look.noteAction.children[0].click();
    assert.equal(requests[0].url.endsWith("/note/restore"), true);
    assert.equal(row._look.view.className, "button primary");
    assert.equal(row._look.process.textContent, "重新处理");
  }
});

test("invalid old generation keeps history but does not invent restore or transcript capability", async () => {
  const { row, context, requests } = setup({ result: {
    note_status: "deleted", active_result_available: false, has_completed_generation: false, has_processing_history: true,
    note_restore_available: false, note_regenerate_available: false,
    restore_reason: "历史处理状态无效，无法恢复原笔记；请重新处理课程。",
    regenerate_reason: "旧转写缺少课件索引，无法重新生成笔记。",
  } });
  assert.equal(row._look.process.textContent, "重新处理");
  assert.equal(row._look.process.className.includes("primary"), false);
  assert.equal(row._look.noteAction.children[0].className.includes("unavailable"), true);
  await row._look.noteAction.children[0].click();
  assert.match(context.message, /历史处理状态无效/);
  await row._look.regenerate.click();
  assert.match(context.message, /缺少课件索引/);
  assert.equal(requests.length, 0);
});

test("first failed process without Note still has history and reprocess label", () => {
  const { row } = setup({ result: {
    processing_status: "failed", note_status: "not_created", note_id: "", active_result_available: false,
    has_processing_history: true, has_completed_generation: false, note_restore_available: false, note_regenerate_available: false,
  } });
  assert.equal(row._look.process.textContent, "重新处理");
  assert.equal(row._look.process.className.includes("primary"), false);
});

test("a searched class opened from search keeps the shared notes, replay and review actions", async () => {
  const page = coursePage({
    lectureSource: "search", processingEnabled: "false",
    lectureItems: [{ id: "l1", date: "2026-09-15", period_label: "3-4", has_replay: true, replay_status: "AVAILABLE" }],
  });
  await page.settle();
  await page.settle();

  const row = page.elements["#lookLectures"].children[0];
  assert.equal(row._look.choice.hidden, false);
  assert.equal(row._look.replay.getAttribute("href"), "/look/search/courses/course/lectures/l1/replay?account=account-a");
  assert.equal(row._look.process.className.includes("unavailable"), true);
  assert.equal(page.elements["#lookReviewGenerate"].hidden, false);
  assert.ok(page.requests.some((url) => url.includes("/review-outline")));
});

test("a searched teaching class lists live lectures without membership requests", async () => {
  const lectures = [
    { id: "l1", date: "2026-09-15", period_label: "3-4", has_replay: true, replay_status: "AVAILABLE" },
    { id: "l2", title: "2026-09-22第5-6节", has_replay: false, replay_status: "UNAVAILABLE" },
  ];
  const page = coursePage({ search: true, lectureItems: lectures });
  await page.settle();
  await page.settle();

  assert.equal(page.requests.filter((url) => url === "/api/look/courses").length, 0);
  assert.equal(page.requests.filter((url) => url.includes("/review-outline")).length, 0);
  const rows = page.elements["#lookLectures"].children;
  assert.equal(rows.length, 2);
  assert.equal(rows[0]._look.title.textContent, "2026-09-15");
  assert.equal(rows[0]._look.status.textContent, "第 3-4 节 · 可回放");
  assert.equal(rows[0]._look.replay.getAttribute("href"), "/look/search/courses/course/lectures/l1/replay");
  assert.equal(rows[0]._look.replay.hidden, false);
  assert.equal(rows[1]._look.status.textContent, "暂未提供录像");
  assert.equal(rows[1]._look.replay.hidden, true);
  assert.equal(page.elements["#lookCourseName"].textContent, "线性代数B");
  assert.match(page.elements["#lookCourseTeacher"].textContent, /张甲/);
  assert.match(page.elements["#lookCourseTeacher"].textContent, /教学班 course/);
});

test("a closed search replay gate keeps the status but offers no player link", async () => {
  const lectures = [
    { id: "l1", date: "2026-09-15", period_label: "3-4", has_replay: true, replay_status: "AVAILABLE" },
    { id: "l2", date: "2026-09-22", period_label: "3-4", has_replay: false, replay_status: "UNAVAILABLE" },
  ];
  const page = coursePage({ search: true, lectureItems: lectures, replayEnabled: "false" });
  await page.settle();
  await page.settle();

  const rows = page.elements["#lookLectures"].children;
  // The catalog still reports the replay state, so a pending or available replay
  // is not silently rewritten as "no replay".
  assert.equal(rows[0]._look.status.textContent, "第 3-4 节 · 可回放");
  assert.equal(rows[0]._look.replay.hidden, true);
  // No player URL is attached while the gate is closed, so the row cannot lead
  // to an API call that would be refused.
  assert.ok(!rows[0]._look.replay.href);
  assert.equal(rows[0]._look.blocked.hidden, false);
  assert.match(rows[0]._look.blocked.textContent, /搜索回放待授权开放/);
  // A lecture without a replay keeps its plain label and needs no gate notice.
  assert.equal(rows[1]._look.blocked.hidden, true);
  assert.equal(rows[1]._look.replay.hidden, true);
});

test("off-enrollment processing is controlled by its own gate", async () => {
  const items = [{ id: "lecture", has_replay: true }];
  const closed = coursePage({ lectureSource: "search", processingEnabled: "false", lectureItems: items });
  await closed.settle();
  await closed.settle();
  assert.equal(closed.elements["#lookLectures"].children[0]._look.process.className.includes("unavailable"), true);

  const open = coursePage({ lectureSource: "search", processingEnabled: "true", lectureItems: items });
  await open.settle();
  await open.settle();
  assert.equal(open.elements["#lookLectures"].children[0]._look.process.className.includes("unavailable"), false);
});

test("membership courses keep their replay links regardless of the search gate", async () => {
  const page = coursePage({ replayEnabled: "false" });
  await page.settle();
  await page.settle();

  const rows = page.elements["#lookLectures"].children;
  assert.equal(rows[0]._look.replay.hidden, false);
});
