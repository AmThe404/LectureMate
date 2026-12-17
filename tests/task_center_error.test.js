const fs = require("fs");
const path = require("path");
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "..", "static", "js", "task_center.js"), "utf8");
const context = {};
vm.runInNewContext(source.slice(source.indexOf("const TERMINAL"), source.indexOf("function load")), context);

function html(task) {
  return context.renderTaskItems([{ id: "task", source: { course_id: "course", lecture_id: "lecture" }, ...task }]);
}

test("manifest validation failure shows preparing stage and safe error exactly once", () => {
  const output = html({ status: "failed", stage: "preparing", progress: { message: "处理失败", detail: "" }, error: { code: "MANIFEST_VALIDATION_ERROR", message: "历史处理记录格式无效" } });
  assert.match(output, /处理失败 · 准备阶段/);
  assert.match(output, /历史处理记录格式无效/);
  assert.doesNotMatch(output, /处理失败 · 处理失败/);
  assert.equal(output.split("历史处理记录格式无效").length - 1, 1);
});

test("failed audio task shows its reached stage rather than a generic failed stage", () => {
  const output = html({ status: "failed", stage: "extracting_audio", progress: { message: "处理失败" }, error: { code: "AUDIO_FAILED", message: "音频处理失败" } });
  assert.match(output, /处理失败 · 音频提取阶段/);
  assert.match(output, /音频处理失败/);
});

test("old tasks without structured errors fall back without repeating status", () => {
  assert.doesNotMatch(html({ status: "failed", stage: "failed", progress: { message: "处理失败" } }), /处理失败 · 处理失败/);
  assert.match(html({ status: "failed", stage: "preparing", progress: { message: "上游请求失败" } }), /上游请求失败/);
});

test("server errors are escaped before rendering", () => {
  const output = html({ status: "failed", stage: "preparing", progress: {}, error: { message: "<secret>" } });
  assert.match(output, /&lt;secret&gt;/);
  assert.doesNotMatch(output, /<secret>/);
});
