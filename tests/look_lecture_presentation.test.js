const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");

const source = fs.readFileSync(path.join(__dirname, "..", "static", "js", "look_lecture_presentation.js"), "utf8");
const context = { globalThis: {} };
vm.runInNewContext(source, context);
const presentation = context.globalThis.LookLecturePresentation;

test("uses start time even when the lecture also has a period", () => {
  assert.equal(presentation.formatLectureTitle({ date: "2026-10-07", period_label: "5-6", start_time: "13:30:00", title: "2026-10-07第5-6节" }), "2026-10-07 · 13:30");
  assert.equal(presentation.formatLectureTitle({ date: "2026-10-12", period_label: "1-2", start_time: "08:00:00", title: "2026-10-12第1-2节" }), "2026-10-12 · 08:00");
});

test("uses minute precision when there is a start time but no period", () => {
  assert.equal(presentation.formatLectureTitle({ date: "2026-10-10", start_time: "13:30:42", title: "2026-10-10 13:30:42" }), "2026-10-10 · 13:30");
});

test("shows only a reliable date, then preserves a title if the date is missing", () => {
  assert.equal(presentation.formatLectureTitle({ date: "2026-10-12", title: "课堂导论" }), "2026-10-12");
  assert.equal(presentation.formatLectureTitle({ date: "2026-10-12", period_label: "1-2", title: "2026-10-12第1-2节" }), "2026-10-12");
  assert.equal(presentation.formatLectureTitle({ date: "2026-10-12", start_time: "bad" }), "2026-10-12");
  assert.equal(presentation.formatLectureTitle({ title: "课堂导论", start_time: "13:30:42" }), "课堂导论");
  assert.equal(presentation.formatLectureTitle({ date: "2026-10-2", title: "原始标题" }), "原始标题");
  assert.equal(presentation.formatLectureTitle({}), "未命名课次");
});

test("formats 2026-3-2 as a monthly lecture sequence", () => {
  assert.equal(presentation.formatSequenceLabel("2026-3-2"), "2026年3月第2次课");
});

test("formats 2026-3-3 as a monthly lecture sequence", () => {
  assert.equal(presentation.formatSequenceLabel("2026-3-3"), "2026年3月第3次课");
});

test("does not turn a monthly sequence into a calendar date", () => {
  assert.notEqual(presentation.formatSequenceLabel("2026-3-3"), "2026年3月3日");
  assert.equal(presentation.formatSequenceLabel("2026-3-3"), "2026年3月第3次课");
});

test("status text reports owned Note first, never a raw state prefix", () => {
  assert.equal(presentation.statusText(), "未处理");
  assert.equal(presentation.statusText({ processing_status: "completed", note_status: "active" }), "已生成笔记");
  assert.equal(presentation.statusText({ note_status: "deleted" }), "笔记已删除");
  assert.equal(presentation.statusText({ processing_status: "failed", note_status: "active", latest_attempt: { operation: "regenerate" } }), "已生成笔记 · 最近重新生成失败");
  assert.equal(presentation.statusText({ processing_status: "failed", note_status: "active", latest_attempt: { operation: "reprocess" } }), "已生成笔记 · 最近重新处理失败");
});

test("uses the latest attempt and exposes its processing stage", () => {
  const result = {
    status: "completed",
    latest_attempt: { status: "processing", stage: "note_sync" },
    active_result: { status: "completed", note_id: "old-note" },
  };

  assert.equal(presentation.statusOf(result), "processing");
  assert.equal(presentation.statusText(result), "未处理 · 正在处理");
  assert.equal(presentation.displayStage(result), "正在同步笔记");
  assert.deepEqual(presentation.activeResult(result), result.active_result);
});

test("active task wording uses operation without changing the business buttons", () => {
  for (const [operation, label] of [["process", "正在处理"], ["regenerate", "正在重新生成笔记"], ["reprocess", "正在重新处理课程"]]) {
    assert.equal(presentation.statusText({ note_status: "active" }, { status: "running", operation }), `已生成笔记 · ${label}`);
  }
});

test("note presence is independent of processing completion", () => {
  const completed = { status: "completed", processing_status: "completed", active_result: { note_id: "stale" } };
  assert.equal(presentation.noteLabel({ ...completed, note_status: "active" }), "已生成笔记");
  assert.equal(presentation.noteLabel({ ...completed, note_status: "deleted" }), "笔记已删除");
  assert.equal(presentation.noteLabel({ ...completed, note_status: "missing" }), "笔记缺失");
  assert.equal(presentation.noteId({ ...completed, note_status: "deleted" }), "");
  assert.equal(presentation.noteId({ ...completed, note_status: "missing" }), "");
  assert.equal(presentation.noteId({ ...completed, note_status: "active", note_id: "actual" }), "actual");
});

test("unknown status is not displayed as an internal enum", () => {
  assert.equal(presentation.statusText({ processing_status: "transcribing", note_status: "active" }), "已生成笔记");
});

test("a deferred Bcut task shows the wait countdown and the next automatic attempt", () => {
  const task = { status: "waiting_retry", progress: { detail: "进度已保存，无需重新上传音频" },
    waiting_retry: { next_at: 1_800_000_020, retry_count: 2, retry_limit: 3 } };
  assert.equal(presentation.waitingRetryText(task, 1_800_000_000), "进度已保存，无需重新上传音频 · 第 2/3 次 · 20 秒后自动重试");
  assert.equal(presentation.waitingRetryText(task, 1_800_000_025), "进度已保存，无需重新上传音频 · 第 2/3 次 · 0 秒后自动重试");
  assert.equal(presentation.waitingRetryText({ ...task, status: "running" }, 1_800_000_000), "");
  assert.equal(presentation.waitingRetryText({ status: "waiting_retry", waiting_retry: { next_at: 1_800_000_000 } }, 1_800_000_000), "等待转写服务恢复 · 0 秒后自动重试");
  assert.equal(presentation.waitingRetryText({ status: "waiting_retry", waiting_retry: {} }, 1_800_000_000), "等待转写服务恢复 · 0 秒后自动重试");
  assert.equal(presentation.waitingRetryText({ status: "waiting_retry" }, 1_800_000_000), "");
  assert.equal(presentation.retryAttempt({ retry_count: 4, retry_limit: 3 }), "");
  assert.equal(presentation.retryAttempt({ retry_count: 3, retry_limit: 3 }), "第 3/3 次");
  assert.equal(presentation.statusText({ note_status: "active", note_id: "old" }, task), "已生成笔记");
});
