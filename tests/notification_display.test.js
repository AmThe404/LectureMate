const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");

function loadFunctions(filename, start, end, context = {}) {
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "..", "static", "js", "notification_presentation.js"), "utf8"), context);
  const source = fs.readFileSync(path.join(__dirname, "..", "static", "js", filename), "utf8");
  vm.runInNewContext(source.slice(source.indexOf(start), source.indexOf(end)), context);
  return context;
}

function renderMain(notice) {
  return loadFunctions("main.js", "function escapeHtml", "function loadSettings").renderLectureNotification(notice);
}

function renderDetail(notice) {
  function element(tagName) {
    return { tagName, children: [], get childElementCount() { return this.children.length; }, append(...items) { this.children.push(...items); }, replaceChildren() { this.children.length = 0; }, textContent: "", className: "" };
  }
  const targets = new Map();
  const context = loadFunctions("note_detail.js", "  function appendNotifications", "  function renderSlides", {
    text: (value) => String(value || "").trim(),
    document: { createElement: element, querySelector: (selector) => {
      if (!targets.has(selector)) targets.set(selector, element());
      return targets.get(selector);
    } },
  });
  context.appendNotifications([notice]);
  return targets.get("#lookNotices")?.children[1] || null;
}

test("structured class analysis renders one translated category heading with independent points", () => {
  const context = {};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "..", "static", "js", "notification_presentation.js"), "utf8"), context);
  const groups = { groups: [{ category: "concept", points: ["余子式定义。", "代数余子式定义。"] }] };
  const visible = Array.from(context.classAnalysisGroups(groups));
  assert.equal(visible.length, 1);
  assert.equal(visible[0].label, "新概念");
  assert.deepEqual(Array.from(visible[0].points), groups.groups[0].points);
  assert.ok(!visible[0].points.some((point) => point.includes("新概念：")));
});

test("topic overview renders titles and one overview without category labels", () => {
  const context = {};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "..", "static", "js", "notification_presentation.js"), "utf8"), context);
  const topics = { topics: [{ title: "谐振电路", overview: "理解谐振条件。" }, { title: "三相电源", overview: "认识三相电源。" }] };
  const visible = Array.from(context.classAnalysisTopics(topics));
  assert.deepEqual(JSON.parse(JSON.stringify(visible)), topics.topics);
  assert.deepEqual(Array.from(context.classAnalysisGroups(topics)), []);
});

test("every category enum has one fixed Chinese display name", () => {
  const context = {};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "..", "static", "js", "notification_presentation.js"), "utf8"), context);
  const categories = ["review", "concept", "method", "property", "example", "summary", "other"];
  const labels = ["回顾", "新概念", "方法", "重点性质", "例题", "小结", "其他"];
  const output = Array.from(context.classAnalysisGroups({ groups: categories.map((category) => ({ category, points: ["知识点"] })) }));
  assert.deepEqual(output.map((group) => group.label), labels);
  assert.ok(output.every((group) => group.label !== group.category));
});

test("Note Detail creates one heading and two bullets for a concept group", () => {
  function element(tagName) {
    return { tagName, children: [], append(...items) { this.children.push(...items); }, replaceChildren(...items) { this.children = items; }, textContent: "", className: "", hidden: false };
  }
  const targets = new Map();
  const context = loadFunctions("note_detail.js", "  function appendClassAnalysis", "  function appendNotifications", {
    text: (value) => String(value || "").trim(),
    document: { createElement: element, querySelector: (selector) => {
      if (!targets.has(selector)) targets.set(selector, element());
      return targets.get(selector);
    } },
  });
  context.appendClassAnalysis({ groups: [{ category: "concept", points: ["A", "B"] }] });
  const panel = targets.get("#lookAnalysis");
  assert.equal(panel.children.length, 1);
  assert.equal(panel.children[0].children[0].textContent, "新概念");
  assert.deepEqual(panel.children[0].children[1].children.map((item) => item.textContent), ["A", "B"]);
  assert.equal(targets.get("#lookAnalysisSection").hidden, false);
  const main = fs.readFileSync(path.join(__dirname, "..", "static", "js", "main.js"), "utf8");
  assert.ok(main.includes("classAnalysisGroups(classAnalysis)"));
});

test("Note Detail renders topic title and overview", () => {
  function element(tagName) {
    return { tagName, children: [], append(...items) { this.children.push(...items); }, replaceChildren(...items) { this.children = items; }, textContent: "", className: "", hidden: false };
  }
  const targets = new Map();
  const context = loadFunctions("note_detail.js", "  function appendClassAnalysis", "  function appendNotifications", {
    text: (value) => String(value || "").trim(),
    document: { createElement: element, querySelector: (selector) => {
      if (!targets.has(selector)) targets.set(selector, element());
      return targets.get(selector);
    } },
  });
  context.appendClassAnalysis({ topics: [{ title: "谐振电路", overview: "理解谐振条件。" }] });
  const topic = targets.get("#lookAnalysis").children[0];
  assert.equal(topic.children[0].textContent, "谐振电路");
  assert.equal(topic.children[1].textContent, "理解谐振条件。");
});

test("legacy class_analysis.text remains a read-only display fallback", () => {
  const context = {};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "..", "static", "js", "notification_presentation.js"), "utf8"), context);
  const legacy = { text: "- 新概念：旧知识点。\n- 另一知识点。" };
  const visible = Array.from(context.classAnalysisGroups(legacy));
  assert.equal(visible.length, 1);
  assert.equal(visible[0].label, "");
  assert.deepEqual(Array.from(visible[0].points), ["新概念：旧知识点。", "另一知识点。"]);
  assert.equal(legacy.text, "- 新概念：旧知识点。\n- 另一知识点。");
});

test("modern assignment title and body come only from Final Synthesis", () => {
  const notice = {
    title: "第一章作业与测验卷",
    summary: "请完成练习册第一章所有内容（包括测验卷），拍照上传，并在节日时间前提交；该作业计入平时成绩。",
    action: "第一章作业与测验卷：完成练习册第一章所有内容及测验卷，并拍照上传\n作业须在截止时间前提交：在截止时间之前上交作业",
    constraint: "第一章作业与测验卷：练习册第一章所有内容，包括测验卷",
    deadline: "第一章作业与测验卷：节日时间之前\n作业须在截止时间前提交：截止时间之前",
    consequence: "作业须在截止时间前提交：该作业是平时成绩的一部分",
    channel: "拍照上传", identifier: "内部编号",
    evidence_segment_ids: ["S1224", "S2244"], source_time: { start: 2770, end: 5231 },
    evidence: [{ start: 2770, end: 2772, text: "<script>证据</script>" }],
  };
  const original = JSON.stringify(notice);
  const detail = renderDetail(notice);
  assert.equal(detail.children.length, 3);
  assert.equal(detail.children[2].children[0].textContent, "截止时间：" + notice.deadline);
  assert.equal(detail.children[0].textContent, notice.title);
  assert.equal(detail.children[1].textContent, notice.summary);
  const html = renderMain(notice);
  assert.ok(html.includes(`<h3>${notice.title}</h3><p>${notice.summary}</p>`));
  assert.equal((html.match(/<p>/g) || []).length, 1);
  for (const unwanted of ["作业须在截止时间前提交", "截止时间为", "第一章所有内容及测验卷", "内部编号", "<script>", "来源："]) {
    assert.ok(!html.includes(unwanted), unwanted);
    assert.ok(!detail.children[1].textContent.includes(unwanted), unwanted);
  }
  assert.equal(JSON.stringify(notice), original);
});

test("course group action and evidence cannot repeat a complete summary", () => {
  const summary = "尚未进课程群的同学，请扫描课堂提供的二维码加入课程群。";
  const notice = {
    title: "加入课程群", summary,
    action: "扫描课堂拍的二维码加入课程群", channel: "课堂二维码", identifier: "课堂二维码",
    evidence: [{ start: 20, end: 22, text: "扫一下二维码" }], source_time: { start: 20, end: 22 },
  };
  assert.equal(renderDetail(notice).children[1].textContent, summary);
  assert.ok(renderMain(notice).includes(`<p>${summary}</p>`));
  assert.equal((renderDetail(notice).children[1].textContent.match(/扫描/g) || []).length, 1);
});

test("legacy flat text notification still uses the existing normalizers", () => {
  const notice = { type: "assignment", text: "请按时提交旧作业。", deadline: "周一前", timestamp: 2990 };
  const detail = renderDetail(notice);
  assert.equal(detail.children[0].textContent, "作业");
  assert.equal(detail.children[1].textContent, notice.text);
  assert.equal(detail.children.length, 3);
  assert.deepEqual(detail.children[2].children.map((item) => item.textContent), ["截止时间：周一前"]);
  const html = renderMain(notice);
  assert.ok(html.includes(`<h3>作业</h3><p>${notice.text}</p>`));
  assert.ok(!html.includes(notice.deadline));
});

test("structured-only input without summary or legacy text remains unrendered", () => {
  const notice = { title: "旧通知", action: "提交作业", deadline: "周一前" };
  assert.equal(renderDetail(notice), null);
  assert.equal(renderMain(notice), "");
});

test("Note Detail keeps internal notification categories out of the card", () => {
  for (const category of ["action", "notice"]) {
    const notice = { title: "课堂安排", summary: "请查看课程平台。", category };
    const card = renderDetail(notice);
    assert.deepEqual(card.children.map((item) => item.textContent), [notice.title, notice.summary]);
  }
});

test("different topics keep their complete supplied summary without truncation or field fusion", () => {
  for (const notice of [
    { title: "下周一考勤", summary: "下周一将进行一次考勤，请按时到课。", action: "签到" },
    { title: "下周课程安排", summary: "下周一先讲部分作业，随后继续第二章。可能是节前最后一次课。", uncertainty: "可能", deadline: "下周一" },
  ]) {
    assert.equal(renderDetail(notice).children[0].textContent, notice.title);
    assert.equal(renderDetail(notice).children[1].textContent, notice.summary);
    assert.ok(renderMain(notice).includes(`<p>${notice.summary}</p>`));
  }
});

test("both renderers encode untrusted final text without rewriting it", () => {
  const notice = { title: '<img src=x onerror="1">', summary: '<script>alert("x")</script>&', action: "冗余动作" };
  const html = renderMain(notice);
  assert.ok(html.includes('&lt;img src=x onerror=&quot;1&quot;&gt;'));
  assert.ok(html.includes('&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;&amp;'));
  assert.ok(!html.includes("<script"));
  const detail = renderDetail(notice);
  assert.equal(detail.children[0].textContent, notice.title);
  assert.equal(detail.children[1].textContent, notice.summary);
  assert.equal(detail.children[1].innerHTML, undefined);
});

test("both notification pages load the shared presenter before the renderer", () => {
  for (const [template, script] of [["notes.html", "js/main.js"], ["note_detail.html", "js/note_detail.js"], ["look_replay.html", "js/look_replay.js"]]) {
    const html = fs.readFileSync(path.join(__dirname, "..", "templates", template), "utf8");
    assert.ok(html.indexOf("js/notification_presentation.js") >= 0);
    assert.ok(html.indexOf("js/notification_presentation.js") < html.indexOf(script));
  }
});
