const fs = require("fs");
const path = require("path");
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "..", "static", "js", "main.js"), "utf8");
const start = source.indexOf("function noteCardMarkup");
const end = source.indexOf("async function loadNotes");

function notesPage(sourceType) {
  const list = { innerHTML: "" };
  const context = {
    notesState: { sourceType },
    document: { querySelector: () => list },
    applySettings() {},
    escapeHtml: (value) => String(value ?? ""),
    formatTags: () => "",
    folderDisplayName: () => "未分类",
  };
  vm.runInNewContext(source.slice(start, end), context);
  return { context, list };
}

function note(id, courseId, courseName, title) {
  return {
    id, title, source_type: "look", preview: "正文",
    source: { account_id: "account", course_id: courseId, course_name: courseName, lecture_date: "2026-09-15" },
    tags: [], created_at: "2026-09-15", updated_at: "2026-09-15", folder_id: "",
  };
}

test("course notes are grouped by account and stable teaching-class id", () => {
  const { context, list } = notesPage("look");
  context.renderNotes([
    note("n1", "52000", "线性代数B", "第一节"),
    note("n2", "52000", "线性代数B", "第二节"),
    note("n3", "52001", "线性代数B", "同名另一班"),
  ]);

  assert.equal((list.innerHTML.match(/class="note-course-group"/g) || []).length, 2);
  assert.match(list.innerHTML, /教学班 52000/);
  assert.match(list.innerHTML, /教学班 52001/);
  assert.match(list.innerHTML, /href="\/look\/courses\/52000\?account=account"/);
  assert.match(list.innerHTML, /href="\/look\/courses\/52001\?account=account"/);
});

test("the mixed note list stays flat and keeps the manual card layout", () => {
  const { context, list } = notesPage("");
  const manual = { ...note("m1", "", "", "手动笔记"), source_type: "manual", source: null };
  context.renderNotes([note("n1", "52000", "线性代数B", "第一节"), manual]);

  assert.doesNotMatch(list.innerHTML, /note-course-group/);
  assert.match(list.innerHTML, /查看笔记/);
});
