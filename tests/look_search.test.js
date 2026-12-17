const fs = require("fs");
const path = require("path");
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "..", "static", "js", "look.js"), "utf8");

function node() {
  return {
    children: [], hidden: false, disabled: false, className: "", textContent: "", value: "", href: "",
    addEventListener(event, handler) { this[event] = handler; },
    replaceChildren(...items) { this.children = items; },
    append(...items) { this.children.push(...items); },
    focus() { this.focused = true; },
  };
}

function Option(text, value) {
  this.text = text;
  this.value = value;
}

function memoryStorage() {
  const data = new Map();
  return {
    getItem: (key) => (data.has(key) ? data.get(key) : null),
    setItem: (key, value) => { data.set(key, String(value)); },
    removeItem: (key) => { data.delete(key); },
    keys: () => [...data.keys()],
  };
}

function lookPage({ searchResponses = [], search = "", searchTerms = null, searchTermAccounts = null,
  termResponses = null, storage = memoryStorage(), scrollY = 0, runtime = "", initialTerms = null } = {}) {
  const elements = {};
  const inputs = { title: node(), realname: node() };
  elements["#lookSearch"] = Object.assign(node(), { elements: { namedItem: (name) => inputs[name] } });
  elements["#lookInitialSearchTerms"] = { textContent: JSON.stringify(initialTerms) };
  [
    "#lookAccountReady", "#lookCurrentAccount", "#lookAccountState", "#lookLoadCourses", "#lookCoursesPanel",
    "#lookCourseListSection", "#lookCourses", "#lookSemester", "#lookSearchTerm", "#lookSearchState",
    "#lookSearchResults", "#lookSearchPager", "#lookSearchPrevious", "#lookSearchNext", "#lookSearchPage",
    "#lookSearchOfficial", "#lookSearchClear",
    "#lookSearchSummary", "#lookSearchCount",
  ].forEach((selector) => { elements[selector] = node(); });
  // The template ships these blocks hidden until a search fills them.
  ["#lookSearchState", "#lookSearchResults", "#lookSearchPager"]
    .forEach((selector) => { elements[selector].hidden = true; });
  const requests = [];
  const scrolls = [];
  const queue = [...searchResponses];
  const termQueue = termResponses
    ? [...termResponses]
    : (Array.isArray(searchTerms) && Array.isArray(searchTerms[0]) ? [...searchTerms] : null);
  const defaultTerms = [{ id: "39", label: "20261", value: "20261" }];
  const nextTerms = () => {
    if (!termQueue) return searchTerms || defaultTerms;
    const next = termQueue.length > 1 ? termQueue.shift() : termQueue[0];
    return typeof next === "function" ? next() : next;
  };
  const accountQueue = searchTermAccounts ? [...searchTermAccounts] : null;
  const nextAccountId = () => accountQueue
    ? (accountQueue.length > 1 ? accountQueue.shift() : accountQueue[0])
    : "a1";
  const fetch = async (url, options = {}) => {
    requests.push({ url, options });
    if (url === "/api/look/search/terms") {
      let terms = nextTerms();
      if (terms && typeof terms.then === "function") terms = await terms;
      if (terms && terms.ok === false) return { ok: false, json: async () => terms };
      return { ok: true, json: async () => ({ success: true, data: {
        terms, account_id: nextAccountId(),
      } }) };
    }
    if (url.startsWith("/api/look/search/courses")) {
      const next = queue.shift();
      const payload = typeof next === "function" ? await next() : next;
      return { ok: payload.ok !== false, json: async () => payload };
    }
    if (url === "/api/look/active-account") {
      return { ok: true, json: async () => ({ success: true, data: { account: { id: "a", username: "u" } } }) };
    }
    if (url === "/api/look/courses") {
      return { ok: true, json: async () => ({ success: true, data: { courses: [], semesters: [], selected_semester: "" } }) };
    }
    return { ok: true, json: async () => ({ success: true, data: {} }) };
  };
  const location = { search, pathname: "/look", hash: "" };
  const historyUrls = [];
  const context = {
    document: {
      querySelector: (selector) => elements[selector], createElement: node,
      body: { dataset: { lookRuntime: runtime } },
    },
    fetch, URLSearchParams, AbortController, Option,
    location,
    // The page strips its own search parameters with replaceState, so the mock
    // updates the address it reports on the next load.
    history: {
      replaceState(_state, _title, url) {
        historyUrls.push(url);
        const at = url.indexOf("?");
        location.search = at === -1 ? "" : url.slice(at);
      },
    },
    sessionStorage: storage,
    scrollY,
    scrollTo: (x, y) => { scrolls.push([x, y]); },
  };
  vm.runInNewContext(source, context);
  return {
    elements, inputs, requests, storage, scrolls, location, historyUrls,
    async settle() {
      await new Promise((resolve) => setTimeout(resolve, 0));
      await new Promise((resolve) => setTimeout(resolve, 0));
    },
  };
}

test("the page selects the latest cached term without a startup terms request", async () => {
  const page = lookPage({ initialTerms: { account_id: "a1", terms: [
    { id: "39", label: "20261" }, { id: "38", label: "20252" },
  ] } });
  assert.equal(page.elements["#lookSearchTerm"].value, "39");
  assert.equal(page.elements["#lookSearchTerm"].disabled, false);
  await page.settle();
  assert.equal(page.requests.some(({ url }) => url === "/api/look/search/terms"), false);
});

function searchClass(key, name, teacher, extra = {}) {
  return {
    id: "52000", name, teacher, class_name: "", term: "20261",
    semester: { id: "20261", label: "2026 年秋季学期" },
    ...extra,
  };
}

function classData(page, total, item) {
  const classes = Array.isArray(item) ? item : [item];
  return { success: true, data: {
    classes, page, per_page: 10, total, account_id: "a1",
    terms: [{ id: "39", label: "20261", value: "20261" }],
  } };
}

test("a blank course name is rejected before any Look request", async () => {
  const page = lookPage();
  await page.settle();
  page.inputs.title.value = "   ";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  assert.match(page.elements["#lookSearchState"].textContent, /请输入课程名/);
  assert.equal(page.requests.filter((item) => item.url.includes("/api/look/search/courses")).length, 0);
});

test("the search semester selector has no all-semesters option and defaults to the newest", async () => {
  const page = lookPage({
    searchResponses: [{ success: true, data: {
      classes: [searchClass("g1", "线性代数B", "张甲")], page: 1, per_page: 10, total: 1,
      terms: [{ id: "40", label: "20261" }], account_id: "a1",
    } }],
    searchTerms: [
      { id: "40", label: "20261", value: "20261" },
      { id: "39", label: "20252", value: "20252" },
    ],
  });
  await page.settle();

  const term = page.elements["#lookSearchTerm"];
  assert.equal(term.disabled, false);
  assert.equal(term.children.length, 2);
  assert.equal(term.children[0].text, "20261");
  assert.equal(term.value, "40");
  assert.equal(term.children.some((option) => option.text === "全部学期"), false);

  page.inputs.title.value = "线性代数B";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();
  const last = new URLSearchParams(page.requests.at(-1).url.split("?")[1]);
  assert.equal(last.get("term"), "40");
});

test("each teaching class renders as its own search result", async () => {
  const classes = [
    searchClass("g1", "线性代数B", "张甲", { id: "52000" }),
    searchClass("g2", "线性代数B", "张甲", { id: "52001", class_name: "01009" }),
  ];
  const page = lookPage({ searchResponses: [classData(1, 2, classes)] });
  await page.settle();

  page.inputs.title.value = "线性代数B";
  page.inputs.realname.value = "张甲";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  const results = page.elements["#lookSearchResults"];
  assert.equal(results.hidden, false);
  assert.equal(results.children.length, 2);
  const first = results.children[0];
  assert.equal(first.children[0].textContent, "线性代数B");
  assert.match(first.children[1].textContent, /张甲/);
  assert.equal(first.children[1].textContent.split(" · ").at(-1), "52000");
  assert.equal(first.children[2].children[0].href, "/look/courses/52000?account=a1");
  const second = results.children[1];
  assert.equal(second.children[1].textContent.split(" · ").at(-1), "52001");
  assert.equal(second.children[2].children[0].href, "/look/courses/52001?account=a1");
  assert.match(page.requests.at(-1).url, /teacher=%E5%BC%A0%E7%94%B2/);
  assert.match(page.elements["#lookSearchPage"].textContent, /第 1 \/ 1 页 · 共 2 个教学班/);
});

test("a single teaching class opens the shared course page directly", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const page = lookPage({ searchResponses: [classData(1, 1, item)] });
  await page.settle();

  page.inputs.title.value = "线性代数B";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  const row = page.elements["#lookSearchResults"].children[0];
  assert.equal(row.children[1].textContent.split(" · ").at(-1), "52000");
  assert.equal(row.children[2].children[0].href, "/look/courses/52000?account=a1");
  assert.equal(row.children[2].children[0].textContent, "查看课次");
});

test("the same course and teacher with different classes stays separate", async () => {
  const classes = [
    searchClass("g1", "软件工程", "王老师", { id: "67862" }),
    searchClass("g2", "软件工程", "王老师", { id: "67863" }),
  ];
  const page = lookPage({ searchResponses: [classData(1, 2, classes)] });
  await page.settle();

  page.inputs.title.value = "软件工程";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  const rows = page.elements["#lookSearchResults"].children;
  assert.equal(rows.length, 2);
  assert.equal(rows[0].children[1].textContent.split(" · ").at(-1), "67862");
  assert.equal(rows[1].children[1].textContent.split(" · ").at(-1), "67863");
  assert.equal(rows[0].children[2].children[0].href, "/look/courses/67862?account=a1");
  assert.equal(rows[1].children[2].children[0].href, "/look/courses/67863?account=a1");
  assert.equal(rows.some((row) => row.children.some((child) => child.className === "look-search-class-list")), false);
});

test("a long class list pages as separate results", async () => {
  const classes = Array.from({ length: 12 }, (_, index) => (
    searchClass(`g${index}`, "线性代数B", "张甲", { id: String(52000 + index) })
  ));
  const page = lookPage({
    searchResponses: [classData(1, 12, classes.slice(0, 10)), classData(2, 12, classes.slice(10))],
  });
  await page.settle();

  page.inputs.title.value = "线性代数B";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();
  assert.equal(page.elements["#lookSearchResults"].children.length, 10);
  assert.match(page.elements["#lookSearchPage"].textContent, /共 12 个教学班/);

  page.elements["#lookSearchNext"].click();
  await page.settle();
  assert.equal(page.elements["#lookSearchResults"].children.length, 2);
  assert.equal(page.elements["#lookSearchResults"].children[0].children[1].textContent.split(" · ").at(-1), "52010");
});

test("an older response cannot overwrite the newest search", async () => {
  let releaseFirst;
  const firstResponse = new Promise((resolve) => { releaseFirst = resolve; });
  const page = lookPage({ searchResponses: [
    () => firstResponse,
    classData(1, 1, searchClass("g2", "新结果", "")),
  ] });
  await page.settle();

  page.inputs.title.value = "线性代数";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();
  page.inputs.title.value = "线性代数B";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();
  releaseFirst(classData(1, 1, searchClass("g3", "旧结果", "")));
  await page.settle();

  const results = page.elements["#lookSearchResults"];
  assert.equal(results.children.length, 1);
  assert.equal(results.children[0].children[0].textContent, "新结果");
});

test("empty and failed searches report a state instead of stale rows", async () => {
  const empty = lookPage({ searchResponses: [{ success: true, data: {
    classes: [], page: 1, per_page: 10, total: 0, terms: [{ id: "39", label: "20261", value: "20261" }],
  } }] });
  await empty.settle();
  empty.inputs.title.value = "不存在的课程";
  empty.elements["#lookSearch"].submit({ preventDefault() {} });
  await empty.settle();
  assert.match(empty.elements["#lookSearchState"].textContent, /没有找到匹配的教学班/);
  assert.equal(empty.elements["#lookSearchResults"].hidden, true);

  const failed = lookPage({ searchResponses: [{
    ok: false, success: false, message: "同济 Look 服务暂时不可用", data: { code: "LOOK_REQUEST_FAILED" },
  }] });
  await failed.settle();
  failed.inputs.title.value = "线性代数B";
  failed.elements["#lookSearch"].submit({ preventDefault() {} });
  await failed.settle();
  assert.match(failed.elements["#lookSearchState"].textContent, /服务暂时不可用/);
});

test("a page with no courses keeps paging reachable", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const page = lookPage({ searchResponses: [
    { success: true, data: { classes: [], page: 1, per_page: 10, total: 25, terms: [{ id: "39", label: "20261", value: "20261" }] } },
    classData(2, 25, item),
  ] });
  await page.settle();
  page.inputs.title.value = "线性代数B";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  assert.match(page.elements["#lookSearchState"].textContent, /本页没有教学班/);
  assert.equal(page.elements["#lookSearchResults"].hidden, true);
  assert.equal(page.elements["#lookSearchPager"].hidden, false);
  assert.equal(page.elements["#lookSearchNext"].disabled, false);

  page.elements["#lookSearchNext"].click();
  await page.settle();
  assert.equal(page.elements["#lookSearchResults"].hidden, false);
  assert.equal(page.elements["#lookSearchResults"].children.length, 1);
  assert.match(page.elements["#lookSearchPage"].textContent, /第 2 \/ 3 页/);
});

test("an empty last page keeps the previous page reachable", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const page = lookPage({ searchResponses: [
    classData(1, 17, item),
    { success: true, data: { classes: [], page: 2, per_page: 10, total: 17, terms: [{ id: "39", label: "20261", value: "20261" }] } },
    classData(1, 17, item),
  ] });
  await page.settle();
  page.inputs.title.value = "线性代数B";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();
  assert.equal(page.elements["#lookSearchResults"].children.length, 1);

  page.elements["#lookSearchNext"].click();
  await page.settle();
  assert.equal(page.elements["#lookSearchResults"].hidden, true);
  assert.match(page.elements["#lookSearchState"].textContent, /可返回上一页查看/);
  assert.equal(page.elements["#lookSearchPager"].hidden, false);
  assert.equal(page.elements["#lookSearchPrevious"].disabled, false);
  assert.equal(page.elements["#lookSearchNext"].disabled, true);

  page.elements["#lookSearchPrevious"].click();
  await page.settle();
  assert.equal(page.elements["#lookSearchResults"].children.length, 1);
  assert.match(page.elements["#lookSearchPage"].textContent, /第 1 \/ 2 页/);
});

test("a changed search account reloads that account's semester options", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const current = [{ id: "39", label: "20261", value: "20261" }];
  const next = [{ id: "40", label: "20262", value: "20262" }];
  const page = lookPage({
    searchResponses: [
      { success: true, data: { classes: [item], page: 1, per_page: 10, total: 1,
        terms: current, account_id: "a1" } },
      { success: true, data: { classes: [item], page: 1, per_page: 10, total: 1,
        terms: current, account_id: "a2" } },
      { success: true, data: { classes: [item], page: 1, per_page: 10, total: 1,
        terms: next, account_id: "a2" } },
    ],
    searchTerms: [current, next],
    searchTermAccounts: ["a1", "a2"],
  });
  await page.settle();
  page.inputs.title.value = "线性代数B";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();
  assert.equal(page.elements["#lookSearchTerm"].disabled, false);
  // No "all semesters" option: exactly one selected semester is available.
  assert.equal(page.elements["#lookSearchTerm"].children.length, 1);
  assert.equal(page.elements["#lookSearchTerm"].value, "39");

  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();
  const termRequests = page.requests.filter((item) => item.url === "/api/look/search/terms");
  assert.equal(termRequests.length, 2);
  assert.equal(page.elements["#lookSearchTerm"].disabled, false);
  assert.equal(page.elements["#lookSearchTerm"].children.length, 1);
  assert.equal(page.elements["#lookSearchTerm"].value, "40");
  const searchUrls = page.requests.map((item) => item.url)
    .filter((url) => url.startsWith("/api/look/search/courses"));
  assert.equal(searchUrls.length, 3);
  assert.equal(new URLSearchParams(searchUrls.at(-1).split("?")[1]).get("term"), "40");
});

test("a changed account retries the submitted query with the new account's semester and first page", async () => {
  const fresh = searchClass("g1", "重搜结果", "张甲");
  const stale = searchClass("g2", "过渡结果", "李四");
  const current = [{ id: "39", label: "20261", value: "20261" }];
  const next = [{ id: "40", label: "20262", value: "20262" }];
  let releaseStale;
  let releaseRetry;
  const staleResponse = new Promise((resolve) => { releaseStale = resolve; });
  const retryResponse = new Promise((resolve) => { releaseRetry = resolve; });
  const page = lookPage({
    searchResponses: [
      { success: true, data: { classes: [fresh], page: 1, per_page: 10, total: 17,
        terms: current, account_id: "a1" } },
      () => staleResponse,
      () => retryResponse,
    ],
    searchTerms: [current, next],
    searchTermAccounts: ["a1", "a2"],
  });
  await page.settle();
  page.inputs.title.value = "线性代数B";
  page.inputs.realname.value = "张甲";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  page.elements["#lookSearchNext"].click();
  // Editing while the page-2 request is pending must not leak into the retry.
  page.inputs.title.value = "高等数学";
  page.inputs.realname.value = "";
  releaseStale({ success: true, data: { classes: [stale], page: 2, per_page: 10, total: 17,
    terms: current, account_id: "a2" } });
  await page.settle();

  // The discarded page-2 result must never reach the list while the retry runs.
  const results = page.elements["#lookSearchResults"];
  assert.equal(results.hidden, true);
  assert.equal(results.children.some((row) => row.children[0].textContent === "过渡结果"), false);

  releaseRetry({ success: true, data: { classes: [fresh], page: 1, per_page: 10, total: 17,
    terms: next, account_id: "a2" } });
  await page.settle();

  const searchUrls = page.requests.map((item) => item.url)
    .filter((url) => url.startsWith("/api/look/search/courses"));
  assert.equal(searchUrls.length, 3);
  const last = new URLSearchParams(searchUrls.at(-1).split("?")[1]);
  assert.equal(last.get("title"), "线性代数B");
  assert.equal(last.get("teacher"), "张甲");
  assert.equal(last.get("term"), "40");
  assert.equal(last.get("page"), "1");
  // The user's in-progress edit stays in the field; only the results follow
  // the submitted query.
  assert.equal(page.inputs.title.value, "高等数学");
  assert.equal(results.hidden, false);
  assert.equal(results.children.length, 1);
  assert.equal(results.children[0].children[0].textContent, "重搜结果");
  assert.equal(page.elements["#lookSearchTerm"].disabled, false);
  assert.equal(page.elements["#lookSearchTerm"].value, "40");
});

test("a late semester list cannot overwrite a newer search", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const fresh = searchClass("g2", "新账号结果", "李四");
  const current = [{ id: "39", label: "20261", value: "20261" }];
  const next = [{ id: "40", label: "20262", value: "20262" }];
  let releaseStale;
  const staleTerms = new Promise((resolve) => { releaseStale = resolve; });
  const page = lookPage({
    searchResponses: [
      { success: true, data: { classes: [item], page: 1, per_page: 10, total: 1,
        terms: current, account_id: "a1" } },
      { success: true, data: { classes: [item], page: 1, per_page: 10, total: 1,
        terms: current, account_id: "a2" } },
      { success: true, data: { classes: [fresh], page: 1, per_page: 10, total: 1,
        terms: [...current, ...next], account_id: "a2" } },
    ],
    termResponses: [current, staleTerms],
    searchTermAccounts: ["a1", "a2"],
  });
  await page.settle();
  page.inputs.title.value = "线性代数B";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();
  // The second response changes the active account and starts a term reload.
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();
  // A newer search starts while that term request is still pending.
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  const results = page.elements["#lookSearchResults"];
  assert.equal(results.children[0].children[0].textContent, "新账号结果");

  // The stale request fails after the newer search completed. It must not
  // replace the options or turn the completed search into an auth error.
  releaseStale({ ok: false, success: false, message: "旧账号学期失败", data: { code: "LOOK_AUTH_REQUIRED" } });
  await page.settle();

  assert.equal(page.elements["#lookSearchTerm"].value, "39");
  assert.equal(page.elements["#lookSearchTerm"].children.length, 2);
  assert.equal(page.elements["#lookSearchState"].textContent.includes("旧账号学期失败"), false);
  assert.equal(results.children[0].children[0].textContent, "新账号结果");
});

test("paging continues the query behind the shown results", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const page = lookPage({ searchResponses: [classData(1, 17, item), classData(2, 17, item)] });
  await page.settle();
  page.inputs.title.value = "线性代数B";
  page.inputs.realname.value = "张甲";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  page.inputs.title.value = "高等数学";
  page.inputs.realname.value = "";
  page.elements["#lookSearchNext"].click();
  await page.settle();

  const last = new URLSearchParams(page.requests.at(-1).url.split("?")[1]);
  assert.equal(last.get("title"), "线性代数B");
  assert.equal(last.get("teacher"), "张甲");
  assert.equal(last.get("page"), "2");
  assert.match(page.elements["#lookSearchPage"].textContent, /第 2 \/ 2 页/);
  assert.equal(page.inputs.title.value, "高等数学");
});

test("submitting retries a failed initial semester load", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const page = lookPage({
    searchResponses: [classData(1, 1, item)],
    termResponses: [[], [{ id: "39", label: "20261", value: "20261" }]],
  });
  await page.settle();
  assert.equal(page.elements["#lookSearchTerm"].disabled, true);

  page.inputs.title.value = "线性代数B";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  const termRequests = page.requests.filter((entry) => entry.url === "/api/look/search/terms");
  assert.equal(termRequests.length, 2);
  assert.equal(page.elements["#lookSearchTerm"].disabled, false);
  assert.equal(page.elements["#lookSearchTerm"].value, "39");
  const searchUrls = page.requests.map((entry) => entry.url)
    .filter((url) => url.startsWith("/api/look/search/courses"));
  assert.equal(searchUrls.length, 1);
  assert.equal(new URLSearchParams(searchUrls[0].split("?")[1]).get("term"), "39");
});

test("a semester that disappears is replaced by the newest available option", async () => {
  const stale = searchClass("g2", "过滤结果", "李四");
  const fresh = searchClass("g1", "重搜结果", "张甲");
  const next = [{ id: "40", label: "20262", value: "20262" }];
  let releaseRetry;
  const retryResponse = new Promise((resolve) => { releaseRetry = resolve; });
  const page = lookPage({ searchResponses: [
    { success: true, data: { classes: [fresh], page: 1, per_page: 10, total: 17,
      terms: [{ id: "39", label: "20261", value: "20261" }], account_id: "a1" } },
    { success: true, data: { classes: [stale], page: 1, per_page: 10, total: 17,
      terms: next, account_id: "a1" } },
    () => retryResponse,
  ] });
  await page.settle();
  page.inputs.title.value = "线性代数B";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  page.elements["#lookSearchTerm"].value = "39";
  page.elements["#lookSearchTerm"].change();
  await page.settle();

  // The filtered rows must not be shown against a dropdown that dropped them.
  const results = page.elements["#lookSearchResults"];
  assert.equal(results.hidden, true);
  assert.equal(results.children.some((row) => row.children[0].textContent === "过滤结果"), false);

  releaseRetry({ success: true, data: { classes: [fresh], page: 1, per_page: 10, total: 17,
    terms: next, account_id: "a1" } });
  await page.settle();

  const searchUrls = page.requests.map((item) => item.url)
    .filter((url) => url.startsWith("/api/look/search/courses"));
  assert.equal(searchUrls.length, 3);
  assert.equal(new URLSearchParams(searchUrls[1].split("?")[1]).get("term"), "39");
  const last = new URLSearchParams(searchUrls.at(-1).split("?")[1]);
  assert.equal(last.get("term"), "40");
  assert.equal(last.get("page"), "1");
  assert.equal(page.elements["#lookSearchTerm"].value, "40");
  assert.equal(results.hidden, false);
  assert.equal(results.children[0].children[0].textContent, "重搜结果");
});

test("the semester filter keeps the query behind the shown results", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const page = lookPage({ searchResponses: [classData(1, 17, item), classData(1, 17, item)] });
  await page.settle();
  page.inputs.title.value = "线性代数B";
  page.inputs.realname.value = "张甲";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  page.inputs.title.value = "高等数学";
  page.inputs.realname.value = "";
  page.elements["#lookSearchTerm"].value = "39";
  page.elements["#lookSearchTerm"].change();
  await page.settle();

  const last = new URLSearchParams(page.requests.at(-1).url.split("?")[1]);
  assert.equal(last.get("title"), "线性代数B");
  assert.equal(last.get("teacher"), "张甲");
  assert.equal(last.get("term"), "39");
  assert.equal(last.get("page"), "1");
  assert.equal(page.elements["#lookSearchTerm"].value, "39");
});

test("returning from a course group restores the submitted search", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const page = lookPage({
    searchResponses: [classData(2, 17, item)],
    search: "?title=%E7%BA%BF%E6%80%A7%E4%BB%A3%E6%95%B0B&teacher=%E5%BC%A0%E7%94%B2&term=20261&page=2",
  });
  await page.settle();

  assert.equal(page.inputs.title.value, "线性代数B");
  assert.equal(page.inputs.realname.value, "张甲");
  const searchUrls = page.requests.map((entry) => entry.url)
    .filter((url) => url.startsWith("/api/look/search/courses"));
  assert.equal(searchUrls.length, 1);
  const query = new URLSearchParams(searchUrls[0].split("?")[1]);
  assert.equal(query.get("title"), "线性代数B");
  assert.equal(query.get("teacher"), "张甲");
  assert.equal(query.get("term"), "39");
  assert.equal(query.get("page"), "2");
  // The dropdown reflects the restored filter once its options arrive.
  assert.equal(page.elements["#lookSearchTerm"].value, "39");
  assert.match(page.elements["#lookSearchPage"].textContent, /第 2 \/ 2 页/);
});

test("a truncated scan with no rows is reported as incomplete, not empty", async () => {
  const page = lookPage({ searchResponses: [{ success: true, data: {
    classes: [], page: 1, per_page: 10, total: 0, terms: [{ id: "39", label: "20261", value: "20261" }], truncated: true, scanned_pages: 5,
  } }] });
  await page.settle();
  page.inputs.title.value = "线性代数B";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  assert.match(page.elements["#lookSearchState"].textContent, /未读完/);
  assert.doesNotMatch(page.elements["#lookSearchState"].textContent, /没有找到匹配的教学班/);
  assert.match(page.elements["#lookSearchPage"].textContent, /仅已读页/);
});

test("a truncated result page labels the course count as partial", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const page = lookPage({ searchResponses: [{ success: true, data: {
    classes: [item], page: 1, per_page: 10, total: 40, account_id: "a1", truncated: true, scanned_pages: 5,
    terms: [{ id: "39", label: "20261" }],
  } }] });
  await page.settle();
  page.inputs.title.value = "线性代数B";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  assert.match(page.elements["#lookSearchPage"].textContent, /共 40 个教学班（仅已读页）/);
  assert.match(page.elements["#lookSearchState"].textContent, /已读取前 5 页/);
});

test("a restored term that Look no longer offers is replaced by the newest option", async () => {
  const next = [{ id: "40", label: "20262", value: "20262" }];
  const page = lookPage({
    searchResponses: [
      { success: true, data: { classes: [searchClass("g1", "重搜结果", "张甲")], page: 1,
        per_page: 10, total: 1, account_id: "a1", terms: next } },
    ],
    searchTerms: next,
    search: "?title=%E7%BA%BF%E6%80%A7%E4%BB%A3%E6%95%B0B&term=39&page=2",
  });
  await page.settle();

  const searchUrls = page.requests.map((entry) => entry.url)
    .filter((url) => url.startsWith("/api/look/search/courses"));
  assert.equal(searchUrls.length, 1);
  const retry = new URLSearchParams(searchUrls[0].split("?")[1]);
  assert.equal(retry.get("term"), "40");
  // A replaced semester cannot keep the old page number.
  assert.equal(retry.get("page"), "1");
  assert.equal(page.elements["#lookSearchTerm"].value, "40");
  assert.match(page.elements["#lookSearchState"].textContent, /原学期已不可用/);
  assert.equal(page.elements["#lookSearchResults"].children[0].children[0].textContent, "重搜结果");
});

test("an authentication failure ends the search state and offers account management", async () => {
  const page = lookPage({ searchResponses: [{
    ok: false, success: false, message: "同济 Look 登录状态已失效，请重新登录",
    data: { code: "LOOK_AUTH_REQUIRED" },
  }] });
  await page.settle();
  page.inputs.title.value = "线性代数B";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  const state = page.elements["#lookSearchState"];
  assert.match(state.textContent, /登录状态已失效/);
  assert.equal(state.hidden, false);
  assert.equal(state.children.at(-1).href, "/settings/tongji-accounts");
  assert.equal(page.elements["#lookSearchTerm"].disabled, true);
});

function seventeenClasses() {
  return Array.from({ length: 17 }, (_, index) => (
    searchClass(`g${index}`, "线性代数B", "张甲", { id: String(52000 + index) })
  ));
}

test("returning from a class restores the shown search page without a new request", async () => {
  const classes = seventeenClasses();
  const first = lookPage({
    searchResponses: [classData(1, 17, classes.slice(0, 10)), classData(2, 17, classes.slice(10))],
    scrollY: 480,
  });
  await first.settle();
  first.inputs.title.value = "线性代数B";
  first.inputs.realname.value = "张甲";
  first.elements["#lookSearch"].submit({ preventDefault() {} });
  await first.settle();
  first.elements["#lookSearchNext"].click();
  await first.settle();
  assert.equal(first.elements["#lookSearchResults"].children.length, 7);

  // Opening a class saves where the user was before the page unloads.
  first.elements["#lookSearchResults"].click({ target: null });
  assert.equal(JSON.parse(first.storage.getItem("lookSearchSession")).scrollY, 480);

  // The same tab comes back with an empty URL and no cached response to use.
  const back = lookPage({ storage: first.storage });
  await back.settle();

  assert.equal(back.inputs.title.value, "线性代数B");
  assert.equal(back.inputs.realname.value, "张甲");
  const results = back.elements["#lookSearchResults"];
  assert.equal(results.hidden, false);
  assert.equal(results.children.length, 7);
  assert.equal(results.children[0].children[1].textContent.split(" · ").at(-1), "52010");
  assert.equal(results.children[0].children[2].children[0].href, "/look/courses/52010?account=a1");
  assert.match(back.elements["#lookSearchPage"].textContent, /第 2 \/ 2 页/);
  assert.equal(back.elements["#lookSearchTerm"].value, "39");
  assert.equal(back.elements["#lookSearchTerm"].disabled, false);
  // Restoring the shown page costs no Look request.
  assert.equal(back.requests.filter((entry) => entry.url.startsWith("/api/look/search/courses")).length, 0);
  assert.deepEqual(back.scrolls.at(-1), [0, 480]);
});

test("clearing the search drops the saved page so returning starts empty", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const first = lookPage({ searchResponses: [classData(1, 1, item)] });
  await first.settle();
  first.inputs.title.value = "线性代数B";
  first.inputs.realname.value = "张甲";
  first.elements["#lookSearch"].submit({ preventDefault() {} });
  await first.settle();
  assert.notEqual(first.storage.getItem("lookSearchSession"), null);

  first.inputs.title.value = "";
  first.inputs.title.input();
  assert.equal(first.inputs.title.value, "");
  assert.equal(first.inputs.realname.value, "张甲");
  assert.equal(first.elements["#lookSearchResults"].hidden, true);
  assert.equal(first.elements["#lookSearchResults"].children.length, 0);
  assert.equal(first.elements["#lookSearchPager"].hidden, true);
  assert.equal(first.storage.getItem("lookSearchSession"), null);

  const back = lookPage({ storage: first.storage });
  await back.settle();
  assert.equal(back.inputs.title.value, "");
  assert.equal(back.elements["#lookSearchResults"].hidden, true);
  assert.equal(back.elements["#lookSearchResults"].children.length, 0);
});

test("a saved page from another account is not restored", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const first = lookPage({ searchResponses: [classData(1, 1, item)] });
  await first.settle();
  first.inputs.title.value = "线性代数B";
  first.elements["#lookSearch"].submit({ preventDefault() {} });
  await first.settle();

  const switched = lookPage({ storage: first.storage, searchTermAccounts: ["a2"] });
  await switched.settle();

  const results = switched.elements["#lookSearchResults"];
  assert.equal(results.hidden, true);
  assert.equal(results.children.length, 0);
  // The typed query stays so the user can search again under this account.
  assert.equal(switched.inputs.title.value, "线性代数B");
  assert.match(switched.elements["#lookSearchState"].textContent, /账号已切换/);
  assert.equal(switched.storage.getItem("lookSearchSession"), null);
});

test("a saved page whose semester disappeared is searched again from the first page", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const first = lookPage({ searchResponses: [classData(1, 17, item)] });
  await first.settle();
  first.inputs.title.value = "线性代数B";
  first.elements["#lookSearch"].submit({ preventDefault() {} });
  await first.settle();

  const next = [{ id: "40", label: "20262", value: "20262" }];
  const back = lookPage({
    storage: first.storage,
    searchTerms: next,
    searchResponses: [{ success: true, data: {
      classes: [searchClass("g2", "重搜结果", "张甲")], page: 1, per_page: 10, total: 1,
      terms: next, account_id: "a1",
    } }],
  });
  await back.settle();

  const searchUrls = back.requests.map((entry) => entry.url)
    .filter((url) => url.startsWith("/api/look/search/courses"));
  assert.equal(searchUrls.length, 1);
  const retry = new URLSearchParams(searchUrls[0].split("?")[1]);
  assert.equal(retry.get("term"), "40");
  assert.equal(retry.get("page"), "1");
  assert.match(back.elements["#lookSearchState"].textContent, /原学期已不可用/);
  assert.equal(back.elements["#lookSearchResults"].children[0].children[0].textContent, "重搜结果");
  assert.equal(back.elements["#lookSearchTerm"].value, "40");
});

test("a linked URL search wins over the saved page", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const first = lookPage({ searchResponses: [classData(1, 1, item)] });
  await first.settle();
  first.inputs.title.value = "线性代数B";
  first.elements["#lookSearch"].submit({ preventDefault() {} });
  await first.settle();

  const linked = lookPage({
    storage: first.storage,
    searchResponses: [classData(1, 1, searchClass("g9", "高等数学", "李四"))],
    search: "?title=%E9%AB%98%E7%AD%89%E6%95%B0%E5%AD%A6&term=20261&page=1",
  });
  await linked.settle();

  assert.equal(linked.inputs.title.value, "高等数学");
  assert.equal(linked.elements["#lookSearchResults"].children[0].children[0].textContent, "高等数学");
  assert.equal(JSON.parse(linked.storage.getItem("lookSearchSession")).query.title, "高等数学");
});

test("a saved page is not shown before the current account is confirmed", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const first = lookPage({ searchResponses: [classData(1, 1, item)] });
  await first.settle();
  first.inputs.title.value = "线性代数B";
  first.elements["#lookSearch"].submit({ preventDefault() {} });
  await first.settle();

  let releaseTerms;
  const pendingTerms = new Promise((resolve) => { releaseTerms = resolve; });
  const waiting = lookPage({ storage: first.storage, termResponses: [() => pendingTerms] });
  await waiting.settle();
  // Nothing from the snapshot may appear while the account is still unknown.
  assert.equal(waiting.elements["#lookSearchResults"].hidden, true);
  assert.equal(waiting.inputs.title.value, "");

  // The account turns out to have no semester: the old rows never appear.
  releaseTerms([]);
  await waiting.settle();
  assert.equal(waiting.elements["#lookSearchResults"].hidden, true);
  assert.equal(waiting.elements["#lookSearchResults"].children.length, 0);
  assert.equal(waiting.inputs.title.value, "");
});

test("clearing the course name drops the shown search", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const page = lookPage({ searchResponses: [classData(1, 1, item)] });
  await page.settle();
  page.inputs.title.value = "线性代数B";
  page.inputs.realname.value = "张甲";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();
  assert.equal(page.elements["#lookSearchResults"].hidden, false);

  page.inputs.title.value = "";
  page.inputs.title.input();

  assert.equal(page.elements["#lookSearchResults"].hidden, true);
  assert.equal(page.elements["#lookSearchResults"].children.length, 0);
  assert.equal(page.elements["#lookSearchPager"].hidden, true);
  assert.equal(page.storage.getItem("lookSearchSession"), null);
  // The teacher stays as typed so a new course can be searched straight away.
  assert.equal(page.inputs.realname.value, "张甲");

  const back = lookPage({ storage: page.storage });
  await back.settle();
  assert.equal(back.inputs.title.value, "");
  assert.equal(back.elements["#lookSearchResults"].children.length, 0);
});

test("clearing removes the search from the address bar so a reload stays empty", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const page = lookPage({
    search: "?title=%E7%BA%BF%E6%80%A7%E4%BB%A3%E6%95%B0B&term=20261&page=1",
    searchResponses: [classData(1, 1, item)],
  });
  await page.settle();
  assert.equal(page.inputs.title.value, "线性代数B");

  page.inputs.title.value = "";
  page.inputs.title.input();
  assert.equal(page.historyUrls.at(-1), "/look");
  assert.equal(page.location.search, "");

  const reload = lookPage({ search: page.location.search, storage: page.storage });
  await reload.settle();
  assert.equal(reload.inputs.title.value, "");
  assert.equal(reload.elements["#lookSearchResults"].children.length, 0);
  assert.equal(reload.requests.filter((entry) => entry.url.startsWith("/api/look/search/courses")).length, 0);
});

test("a restarted app does not restore the saved page", async () => {
  const item = searchClass("g1", "线性代数B", "张甲");
  const first = lookPage({ searchResponses: [classData(1, 1, item)], runtime: "run-1" });
  await first.settle();
  first.inputs.title.value = "线性代数B";
  first.elements["#lookSearch"].submit({ preventDefault() {} });
  await first.settle();

  // The same run keeps the search across a reload of the tab.
  const sameRun = lookPage({ storage: first.storage, runtime: "run-1" });
  await sameRun.settle();
  assert.equal(sameRun.inputs.title.value, "线性代数B");
  assert.equal(sameRun.elements["#lookSearchResults"].children.length, 1);

  // A restarted backend must not revive it.
  const restarted = lookPage({ storage: first.storage, runtime: "run-2" });
  await restarted.settle();
  assert.equal(restarted.inputs.title.value, "");
  assert.equal(restarted.elements["#lookSearchResults"].hidden, true);
  assert.equal(restarted.storage.getItem("lookSearchSession"), null);
  assert.equal(restarted.requests.filter((entry) => entry.url.startsWith("/api/look/search/courses")).length, 0);
});
