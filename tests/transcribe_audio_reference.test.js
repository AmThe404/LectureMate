const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "..", "static", "js", "main.js"), "utf8");
const start = source.indexOf("function initIndexPage() {");
const end = source.indexOf("function getQueryParam(", start);

test("transcribed WAV reference reaches the editor draft and Agent page context", async () => {
  const handlers = new Map();
  const nodes = new Map();
  const element = (selector) => {
    if (!nodes.has(selector)) nodes.set(selector, {
      value: "", textContent: "", disabled: false, files: [], hidden: false,
      classList: { toggle() {} }, setAttribute() {},
      addEventListener(event, handler) { handlers.set(`${selector}:${event}`, handler); },
    });
    return nodes.get(selector);
  };
  const storage = new Map();
  const requests = [];
  const window = { location: { href: "" } };
  vm.runInNewContext(`${source.slice(start, end)}\ninitIndexPage();`, {
    document: { querySelector: element }, window, sessionStorage: { setItem: (key, value) => storage.set(key, value) },
    File, FormData, Blob, Date,
    validateAudioFile: async () => true,
    requestJson: async (url, options) => {
      requests.push({ url, options });
      return url === "/api/transcribe"
        ? { data: { transcript: "课堂内容", audio_filename: "users/student/task/audio.wav" } }
        : { success: true, data: {} };
    },
    showMessage() {}, hideMessage() {}, setButtonLoading() {}, formatFileSize: () => "1 KB",
  });
  element("#audioInput").files = [new File(["audio"], "class.wav")];
  await handlers.get("#transcribeForm:submit")({ preventDefault() {} });
  handlers.get("#goEditButton:click")();

  const expected = "users/student/task/audio.wav";
  assert.equal(JSON.parse(storage.get("draftNote")).source_audio, expected);
  assert.equal(window.lectureMateAgentPageContext().audio.reference, expected);
  assert.equal(requests.length, 1);
});
