const fs = require("fs");
const path = require("path");
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "..", "static", "js", "look_search_group.js"), "utf8");
const presentationSource = fs.readFileSync(
  path.join(__dirname, "..", "static", "js", "look_lecture_presentation.js"), "utf8",
);

function node() {
  return {
    children: [], hidden: false, disabled: false, className: "", textContent: "", href: "",
    addEventListener(event, handler) { this[event] = handler; },
    replaceChildren(...items) { this.children = items; this.textContent = ""; },
    append(...items) { this.children.push(...items); },
  };
}

function groupPage(responses = [], filters = {
  title: "线性代数B", teacher: "张甲", term: "20261", snapshot: "s1", page: "2", replay: "true",
}) {
  const elements = {
    "#lookGroupName": node(), "#lookGroupMeta": node(), "#lookGroupState": node(),
    "#lookGroupClasses": node(), "#lookGroupRefresh": node(), "#lookGroupMore": node(),
    // The rendered page's back link keeps the submitted filters and page.
    ".look-course-back": Object.assign(node(), { href: backHref }),
  };
  const requests = [];
  const queue = [...responses];
  const fetch = async (url) => {
    requests.push(url);
    const next = queue.shift();
    return { ok: next.ok !== false, json: async () => next };
  };
  const context = {
    document: {
      body: { dataset: {
        groupKey: "g1", title: filters.title, teacher: filters.teacher, term: filters.term,
        snapshot: filters.snapshot, searchPage: filters.page, replayEnabled: filters.replay,
      } },
      querySelector: (selector) => elements[selector],
      createElement: node,
    },
    fetch, URLSearchParams,
  };
  vm.runInNewContext(presentationSource, context);
  vm.runInNewContext(source, context);
  return {
    elements, requests,
    async settle() {
      await new Promise((resolve) => setTimeout(resolve, 0));
      await new Promise((resolve) => setTimeout(resolve, 0));
    },
  };
}

const filtersQuery = "title=%E7%BA%BF%E6%80%A7%E4%BB%A3%E6%95%B0B&term=20261"
  + "&teacher=%E5%BC%A0%E7%94%B2&snapshot=s1";
// What the template renders for the page's back link: filters and page, no token.
const backHref = "/look?title=%E7%BA%BF%E6%80%A7%E4%BB%A3%E6%95%B0B&teacher=%E5%BC%A0%E7%94%B2"
  + "&term=20261&page=2";

function groupPayload() {
  return { success: true, data: {
    group: { key: "g1", name: "线性代数B", teacher: "张甲", class_count: 2,
      semesters: [{ id: "20261", label: "2026 年秋季学期" }] },
    classes: [
      { id: "52000", class_name: "01008", semester: { id: "20261", label: "2026 年秋季学期" },
        error: "", lectures: [
          { id: "9001001", date: "2026-09-15", period_label: "3-4", has_replay: true, replay_status: "AVAILABLE" },
          { id: "1133479", date: "2026-09-22", period_label: "3-4", has_replay: false, replay_status: "UNAVAILABLE" },
        ] },
      { id: "52001", class_name: "01009", semester: { id: "20262", label: "2027 年春季学期" },
        error: "", lectures: [
          { id: "1133500", date: "2027-03-01", period_label: "1-2", has_replay: true, replay_status: "AVAILABLE" },
        ] },
    ],
    class_total: 2, offset: 0, has_more: false, truncated: false, account_id: "a1",
  } };
}

test("a course group lists every class and only links to replays", async () => {
  const page = groupPage([groupPayload()]);
  await page.settle();

  assert.equal(page.elements["#lookGroupName"].textContent, "线性代数B");
  assert.match(page.elements["#lookGroupMeta"].textContent, /张甲/);
  assert.match(page.elements["#lookGroupMeta"].textContent, /2 个教学班/);

  const semesters = page.elements["#lookGroupClasses"].children;
  assert.equal(semesters.length, 2);
  assert.equal(semesters[0].children[0].textContent, "2026 年秋季学期");
  assert.equal(semesters[1].children[0].textContent, "2027 年春季学期");

  const classSection = semesters[0].children[1];
  assert.equal(classSection.children[0].textContent, "教学班 52000 · 01008");
  assert.equal(classSection.children[0].href, "/look/courses/52000?account=a1");
  const rows = classSection.children.slice(1);
  assert.equal(rows.length, 2);
  assert.equal(rows[0].children[0].textContent, "2026-09-15 · 第 3-4 节");
  assert.equal(rows[0].children[1].textContent, "可回放");
  assert.equal(
    rows[0].children[2].href,
    `/look/search/courses/52000/lectures/9001001/replay?${filtersQuery}&group=g1&page=2&account=a1`,
  );
  assert.equal(rows[1].children.length, 2);
  assert.equal(rows[1].children[1].textContent, "暂未提供录像");
  assert.equal(page.elements["#lookGroupMore"].hidden, true);
  // Opening the catalog must not request media.
  assert.deepEqual(page.requests, [`/api/look/search/groups/g1?${filtersQuery}`]);
});


test("one failing class keeps the others readable", async () => {
  const payload = groupPayload();
  payload.data.classes[1].error = "该教学班暂时不可用";
  payload.data.classes[1].lectures = [];
  const page = groupPage([payload]);
  await page.settle();

  const semesters = page.elements["#lookGroupClasses"].children;
  const healthy = semesters[0].children[1];
  assert.equal(healthy.children.length, 3);
  const failed = semesters[1].children[1];
  assert.equal(failed.children[0].textContent, "教学班 52001 · 01009");
  assert.match(failed.children[1].textContent, /该教学班暂时不可用/);
  assert.match(failed.children[1].textContent, /刷新课次/);
});

test("a class without lectures says so instead of rendering nothing", async () => {
  const payload = groupPayload();
  payload.data.classes[0].lectures = [];
  const page = groupPage([payload]);
  await page.settle();

  const classSection = page.elements["#lookGroupClasses"].children[0].children[1];
  assert.match(classSection.children[1].textContent, /没有可见课次/);
});

test("unconfirmed playback states are not shown as missing replays", async () => {
  const payload = groupPayload();
  payload.data.classes[0].lectures = [
    { id: "1133480", date: "2026-09-29", period_label: "3-4", has_replay: false, replay_status: "PENDING" },
    { id: "1133481", date: "2026-10-06", period_label: "3-4", has_replay: false },
  ];
  const page = groupPage([payload]);
  await page.settle();

  const rows = page.elements["#lookGroupClasses"].children[0].children[1].children.slice(1);
  assert.equal(rows[0].children[1].textContent, "回放生成中");
  assert.equal(rows[1].children[1].textContent, "回放状态待确认");
});

test("a group that is no longer in the results asks for a new search", async () => {
  const page = groupPage([{
    ok: false, success: false, message: "该课程已不在当前搜索结果中，请重新搜索",
    data: { code: "LOOK_PROTOCOL_ERROR" },
  }]);
  await page.settle();

  const state = page.elements["#lookGroupState"];
  assert.equal(state.hidden, false);
  assert.match(state.textContent, /请重新搜索/);
  assert.match(state.textContent, /刷新课次/);
  assert.equal(page.elements["#lookGroupClasses"].children.length, 0);
});

test("a reauthentication failure offers the account entry", async () => {
  const page = groupPage([{
    ok: false, success: false, message: "同济 Look 登录状态已失效，请重新登录",
    data: { code: "LOOK_AUTH_REQUIRED" },
  }]);
  await page.settle();

  const state = page.elements["#lookGroupState"];
  assert.equal(state.hidden, false);
  assert.match(state.children[0].textContent, /登录状态已失效/);
  assert.equal(state.children[1].href, "/settings/tongji-accounts");
  // Returning to the search keeps the filters and page this catalog was opened with.
  assert.equal(state.children[2].href, backHref);
});

test("refresh rereads the same group with the same filters", async () => {
  const page = groupPage([groupPayload(), groupPayload()]);
  await page.settle();
  page.elements["#lookGroupRefresh"].click();
  await page.settle();

  assert.deepEqual(page.requests, [
    `/api/look/search/groups/g1?${filtersQuery}`,
    `/api/look/search/groups/g1?${filtersQuery}`,
  ]);
  assert.equal(page.elements["#lookGroupClasses"].children.length, 2);
});

test("a truncated group says only part of its classes are shown", async () => {
  const payload = groupPayload();
  payload.data.truncated = true;
  const page = groupPage([payload]);
  await page.settle();

  assert.match(page.elements["#lookGroupMeta"].textContent, /搜索结果不完整/);
});

test("remaining classes are loaded on demand instead of being hidden", async () => {
  const first = groupPayload();
  first.data.group.class_count = 10;
  first.data.class_total = 10;
  first.data.has_more = true;
  const second = groupPayload();
  second.data.classes = [{
    id: "52009", class_name: "01017", semester: { id: "20261", label: "2026 年秋季学期" },
    error: "", lectures: [
      { id: "1133600", date: "2026-11-03", period_label: "3-4", has_replay: true, replay_status: "AVAILABLE" },
    ],
  }];
  second.data.group.class_count = 10;
  second.data.class_total = 10;
  second.data.offset = 2;
  second.data.has_more = false;
  const page = groupPage([first, second]);
  await page.settle();

  assert.match(page.elements["#lookGroupMeta"].textContent, /已显示 2 \/ 10 个教学班/);
  assert.equal(page.elements["#lookGroupMore"].hidden, false);

  page.elements["#lookGroupMore"].click();
  await page.settle();

  assert.deepEqual(page.requests, [
    `/api/look/search/groups/g1?${filtersQuery}`,
    `/api/look/search/groups/g1?${filtersQuery}&offset=2`,
  ]);
  assert.equal(page.elements["#lookGroupMore"].hidden, true);
  assert.doesNotMatch(page.elements["#lookGroupMeta"].textContent, /已显示/);
  // The earlier classes stay visible next to the newly loaded ones, grouped by semester.
  const semesters = page.elements["#lookGroupClasses"].children;
  const headings = semesters.flatMap((semester) => semester.children
    .filter((child) => child.className === "look-class-group")
    .map((section) => section.children[0].textContent));
  assert.deepEqual(headings, ["教学班 52000 · 01008", "教学班 52009 · 01017", "教学班 52001 · 01009"]);
});

test("a load more that reads no class explains itself and stays available", async () => {
  const first = groupPayload();
  first.data.class_total = 10;
  first.data.has_more = true;
  // The catalog read stopped before the next class, so the page returns no rows
  // but still reports more classes behind the same snapshot.
  const second = groupPayload();
  second.data.classes = [];
  second.data.class_total = 10;
  second.data.offset = 2;
  second.data.has_more = true;
  const page = groupPage([first, second]);
  await page.settle();
  const before = page.elements["#lookGroupClasses"].children.length;

  page.elements["#lookGroupMore"].click();
  await page.settle();

  assert.equal(page.elements["#lookGroupMore"].hidden, false);
  assert.match(page.elements["#lookGroupState"].textContent, /没有读到新的教学班/);
  assert.equal(page.elements["#lookGroupState"].hidden, false);
  // Nothing new was read, so the classes already shown stay as they were.
  assert.equal(page.elements["#lookGroupClasses"].children.length, before);
});

test("search-sourced replays stay closed until the gate opens", async () => {
  const page = groupPage([groupPayload()], {
    title: "线性代数B", teacher: "张甲", term: "20261", snapshot: "s1", page: "2", replay: "false",
  });
  await page.settle();

  assert.equal(page.requests.length, 1);
  assert.match(page.elements["#lookGroupMeta"].textContent, /搜索回放待授权开放/);
  const rows = page.elements["#lookGroupClasses"].children[0].children[1].children.slice(1);
  // Playable lectures explain the gate instead of linking to a closed API.
  assert.equal(rows[0].children.length, 3);
  assert.match(rows[0].children[2].textContent, /搜索回放待授权开放/);
  assert.equal(rows[0].children[2].href, "");
  assert.equal(rows[1].children.length, 2);
});

test("an expired or foreign group link asks for a new search", async () => {
  const page = groupPage([{
    ok: false, success: false, message: "该课程链接已过期，请返回重新搜索",
    data: { code: "LOOK_GROUP_EXPIRED" },
  }]);
  await page.settle();

  const state = page.elements["#lookGroupState"];
  assert.equal(state.hidden, false);
  assert.match(state.children[0].textContent, /已过期/);
  assert.equal(state.children[1].href, backHref);
  assert.equal(state.children.length, 2);
  // The same token cannot be retried, so the catalog and its controls are closed
  // and only the new-search link remains usable.
  assert.equal(page.elements["#lookGroupMore"].hidden, true);
  assert.equal(page.elements["#lookGroupMore"].disabled, true);
  assert.equal(page.elements["#lookGroupRefresh"].disabled, true);
  const requestsBefore = page.requests.length;
  page.elements["#lookGroupRefresh"].click();
  await page.settle();
  assert.equal(page.requests.length, requestsBefore);
});

test("a load more that hits an expired snapshot clears the catalog", async () => {
  const first = groupPayload();
  first.data.class_total = 10;
  first.data.has_more = true;
  const page = groupPage([first, {
    ok: false, success: false, message: "该课程链接已过期，请返回重新搜索",
    data: { code: "LOOK_GROUP_EXPIRED" },
  }]);
  await page.settle();
  assert.equal(page.elements["#lookGroupClasses"].children.length > 0, true);

  page.elements["#lookGroupMore"].click();
  await page.settle();

  // Stale classes must not stay next to a link that can never load the rest.
  assert.equal(page.elements["#lookGroupClasses"].children.length, 0);
  assert.equal(page.elements["#lookGroupMore"].hidden, true);
  assert.equal(page.elements["#lookGroupMore"].disabled, true);
  assert.match(page.elements["#lookGroupState"].children[0].textContent, /已过期/);
  assert.deepEqual(page.requests, [
    `/api/look/search/groups/g1?${filtersQuery}`,
    `/api/look/search/groups/g1?${filtersQuery}&offset=2`,
  ]);
});
