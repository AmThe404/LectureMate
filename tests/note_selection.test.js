const assert = require("node:assert/strict");
const test = require("node:test");
const selection = require("../static/js/note_selection.js");

test("Agent selection offsets are Unicode code points, not UTF-16 units", () => {
  const content = "😀课程📘重要内容";
  const range = { text: "重要内容", start: 4, end: 8 };
  assert.deepEqual(range, { text: "重要内容", start: 4, end: 8 });
  assert.equal(selection.codePointOffset(content, 6), 4);
  assert.equal(selection.validRange(content, range), true);
  assert.equal(selection.validRange(content, { text: "重要内容", start: 6, end: 10 }), false);
});

test("exact ranges distinguish repeated text and reject invalid offsets", () => {
  // A manual selection anchored by an exact range can identify the occurrence.
  assert.equal(selection.validRange("重点和重点", { text: "重点", start: 3, end: 5 }), true);
  assert.equal(selection.validRange("重点", { text: "重点", start: -1, end: 2 }), false);
});

function rawSelection(content, start, end, rendered = content) {
  const node = { nodeType: 3, textContent: rendered };
  const range = {
    startContainer: node, endContainer: node, startOffset: start, endOffset: end,
    cloneRange: () => ({ selectNodeContents() {}, setEnd(_node, offset) { this.end = offset; }, toString() { return rendered.slice(0, this.end); } }),
  };
  const element = {
    textContent: rendered, contains: item => item === node,
    ownerDocument: { defaultView: { getSelection: () => ({
      isCollapsed: start === end, rangeCount: 1, getRangeAt: () => range,
      toString: () => rendered.slice(start, end),
    }) } },
  };
  return options => selection.selection(element, content, options);
}

test("raw DOM positions select the second duplicate without text search", () => {
  const source = "😀重点和重点";
  assert.deepEqual(rawSelection(source, 5, 7)(), { text: "重点", start: 4, end: 6 });
});

test("raw selection spans paragraphs and preserves their exact separators", () => {
  const source = "第一段\n\n第二段\n\n第三段";
  assert.deepEqual(rawSelection(source, 0, 8)(), { text: "第一段\n\n第二段", start: 0, end: 8 });
});

test("rendered Markdown and stale raw source are rejected", () => {
  assert.throws(() => rawSelection("普通正文", 0, 4)({ markdown: true }), /编辑页面/);
  assert.throws(() => rawSelection("原始正文", 0, 4, "已改正文")(), /编辑页面/);
  assert.equal(selection.validRange("正文", { text: "正文", start: 0, end: 99 }), false);
});

test("selection capture does not impose a second fixed rewrite character limit", () => {
  const source = '😀'.repeat(7001);
  assert.deepEqual(rawSelection(source, 0, source.length)(), { text: source, start: 0, end: 7001 });
});
