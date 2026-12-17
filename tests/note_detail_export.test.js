const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "..", "static", "js", "note_detail.js"), "utf8");
const exportHandler = source.slice(source.indexOf("  const exportButton ="), source.indexOf("  function renderManual"));

function setup(response) {
  const requests = [];
  const links = [];
  const button = { disabled: false, addEventListener(_event, handler) { this.click = handler; } };
  const state = { hidden: true, textContent: "" };
  const context = {
    noteId: "lecture / 1",
    document: {
      querySelector(selector) { return selector === "#lookExportButton" ? button : state; },
      createElement() {
        const link = { click() { this.clicked = true; }, remove() { this.removed = true; } };
        links.push(link);
        return link;
      },
      body: { append() {} },
    },
    fetch: async (url) => { requests.push(url); return response; },
    URL: { createObjectURL: () => "blob:zip", revokeObjectURL() {} },
    setTimeout(callback) { callback(); },
    redirectToLogin(message) { context.loginMessage = message; },
    text: (value) => typeof value === "string" ? value.trim() : "",
  };
  vm.runInNewContext(exportHandler, context);
  return { button, state, requests, links, context };
}

test("export downloads the zip attachment using the encoded note ID", async () => {
  const response = {
    ok: true,
    headers: { get: () => "attachment; filename*=UTF-8''%E8%AF%BE%E7%A8%8B.zip" },
    blob: async () => "zip contents",
  };
  const { button, state, requests, links } = setup(response);

  await button.click();

  assert.deepEqual(requests, ["/api/notes/lecture%20%2F%201/export?format=zip"]);
  assert.equal(links[0].download, "课程.zip");
  assert.equal(links[0].clicked, true);
  assert.equal(state.hidden, true);
  assert.equal(button.disabled, false);
});

test("export ignores repeated clicks while a download is pending", async () => {
  let release;
  const response = {
    ok: true,
    headers: { get: () => null },
    blob: () => new Promise((resolve) => { release = resolve; }),
  };
  const { button, requests, links } = setup(response);
  const pending = button.click();
  await Promise.resolve();
  await button.click();
  assert.equal(requests.length, 1);
  release("zip contents");
  await pending;
  assert.equal(links[0].download, "course-materials.zip");
});

test("export reports auth, unavailable results and missing files without downloading", async () => {
  for (const [status, expected] of [
    [401, "请先登录"], [403, "无权导出"], [409, "暂无有效"],
    [410, "文件已丢失"], [422, "文件不完整"],
  ]) {
    const response = { ok: false, status, json: async () => ({}) };
    const { button, state, links, context } = setup(response);
    await button.click();
    assert.match(state.textContent, new RegExp(expected));
    assert.equal(state.hidden, false);
    assert.equal(links.length, 0);
    assert.equal(button.disabled, false);
    assert.equal(Boolean(context.loginMessage), status === 401);
  }
});

test("export shows the API error message when provided", async () => {
  const { button, state } = setup({ ok: false, status: 410, json: async () => ({ message: "课件丢失，请重新生成" }) });
  await button.click();
  assert.equal(state.textContent, "课件丢失，请重新生成");
});
