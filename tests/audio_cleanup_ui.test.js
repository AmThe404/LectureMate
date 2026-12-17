const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "..", "static", "js", "main.js"), "utf8");
const start = source.indexOf('  document.querySelectorAll(".auth-cleanup-button")');
const end = source.indexOf('  document.querySelectorAll(".auth-logout-button")', start);

async function runCleanup(files, confirm) {
  let click;
  const requests = [];
  const statuses = [];
  const status = {};
  const menu = { querySelector: () => status };
  const button = { closest: () => menu, addEventListener: (_, handler) => { click = handler; } };
  const preview = { count: files.length, size: files.reduce((sum, file) => sum + file.size, 0),
    files, categories: { unused_wav: { count: files.length, size: files.reduce((sum, file) => sum + file.size, 0) } } };
  vm.runInNewContext(`(function () { ${source.slice(start, end)} })()`, {
    document: { querySelectorAll: () => [button] },
    window: { confirm },
    setButtonLoading: (element, value) => { element.disabled = value; },
    showAccountMenuStatus: (_, message) => statuses.push(message),
    requestJson: async (url, options) => {
      requests.push({ url, options });
      return options ? { message: "清理完成", data: { deleted_count: files.length } } : { data: preview };
    },
  });
  await click();
  return { requests, statuses, button };
}

test("preview reports category and size before confirmed deletion", async () => {
  const file = { path: "users/u/audio.wav", size: 1048576, category: "unused_wav", mtime_ns: 1 };
  let dialog;
  const result = await runCleanup([file], (message) => { dialog = message; return true; });
  assert.match(dialog, /未引用 WAV 1 个 \(1\.00 MB\)/);
  assert.equal(result.requests.length, 2);
  assert.equal(result.requests[0].options, undefined);
  assert.equal(result.requests[1].options.method, "POST");
  assert.deepEqual(JSON.parse(result.requests[1].options.body).files, [file]);
  assert.equal(result.button.disabled, false);
});

test("cancel and empty preview never send a deletion request", async () => {
  const file = { path: "users/u/audio.wav", size: 1, category: "unused_wav", mtime_ns: 1 };
  assert.equal((await runCleanup([file], () => false)).requests.length, 1);
  const empty = await runCleanup([], () => { throw new Error("should not prompt"); });
  assert.equal(empty.requests.length, 1);
  assert.match(empty.statuses.at(-1), /没有可安全清理/);
});
