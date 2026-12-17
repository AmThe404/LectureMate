const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "..", "static", "js", "look.js"), "utf8");
const presentation = fs.readFileSync(
  path.join(__dirname, "..", "static", "js", "look_lecture_presentation.js"), "utf8",
);

function node() {
  return {
    children: [], hidden: false, disabled: false, className: "", textContent: "", value: "", href: "",
    addEventListener(event, handler) { this[event] = handler; },
    replaceChildren(...items) { this.children = items; this.textContent = items.map((item) => item.textContent || "").join(""); },
    append(...items) {
      this.children.push(...items);
      this.textContent += items.map((item) => item.textContent || "").join("");
    },
    focus() { this.focused = true; },
  };
}

function Option(text, value) {
  this.text = text;
  this.value = value;
}

function lookPage(searchResponses) {
  const elements = {};
  const inputs = { title: node(), realname: node() };
  elements["#lookSearch"] = Object.assign(node(), { elements: { namedItem: (name) => inputs[name] } });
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
  const queue = [...searchResponses];
  const fetch = async (url) => {
    requests.push(url);
    if (url === "/api/look/search/terms") {
      return { ok: true, json: async () => ({ success: true, data: {
        terms: [{ id: "39", label: "20261", value: "20261" }], account_id: "a1",
      } }) };
    }
    if (url.startsWith("/api/look/search/courses")) {
      return { ok: true, json: async () => queue.shift() };
    }
    if (url === "/api/look/active-account") {
      return { ok: true, json: async () => ({ success: true, data: { account: { id: "a", username: "u" } } }) };
    }
    return {
      ok: true,
      json: async () => ({ success: true, data: { courses: [], semesters: [], selected_semester: "" } }),
    };
  };
  const context = {
    document: { querySelector: (selector) => elements[selector], createElement: node },
    fetch, URLSearchParams, AbortController, Option,
    location: { search: "" },
  };
  vm.runInNewContext(presentation, context);
  vm.runInNewContext(source, context);
  return {
    elements, inputs, requests,
    async settle() {
      await new Promise((resolve) => setTimeout(resolve, 0));
      await new Promise((resolve) => setTimeout(resolve, 0));
    },
  };
}

test("search rows show the teaching-class id and a readable term", async () => {
  const item = {
    id: "79699", name: "线性代数B", teacher: "张甲", class_name: "",
    semester: { id: "20261", label: "20261" },
  };
  const page = lookPage([{ success: true, data: {
    classes: [item], page: 1, per_page: 10, total: 1,
    terms: [{ id: "39", label: "20261", value: "20261" }], account_id: "a1",
  } }]);
  await page.settle();

  page.inputs.title.value = "线性代数B";
  page.elements["#lookSearch"].submit({ preventDefault() {} });
  await page.settle();

  const row = page.elements["#lookSearchResults"].children[0];
  assert.equal(row.children[1].textContent, "张甲 · 79699");
  assert.equal(row.children[1].textContent.split(" · ").at(-1), "79699");
  assert.equal(row.children[2].children[0].href, "/look/courses/79699?account=a1");
  assert.equal(page.elements["#lookSearchCount"].textContent, "搜索结果 · 1 个教学班");

  const term = page.elements["#lookSearchTerm"].children[0];
  assert.equal(term.text, "2026 年秋季学期");
  assert.equal(term.label, "2026 秋季");
  assert.equal(term.value, "39");
});
