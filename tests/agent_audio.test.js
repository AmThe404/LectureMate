const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('static/js/main.js', 'utf8');
const code = source.slice(source.indexOf('function initIndexPage() {'), source.indexOf('function getQueryParam('));
function page(request, storage = new Map()) {
  const nodes = new Map(), handlers = new Map(), requests = [];
  const element = (selector) => {
    if (!nodes.has(selector)) nodes.set(selector, { value: '', textContent: '', files: [], dataset: { agentUser: 'student' },
      classList: { toggle() {} }, setAttribute() {}, addEventListener(event, handler) { handlers.set(`${selector}:${event}`, handler); } });
    return nodes.get(selector);
  };
  const window = { location: {} };
  vm.runInNewContext(`${code}\ninitIndexPage();`, { document: { querySelector: element }, window,
    sessionStorage: { getItem: (key) => storage.get(key), setItem: (key, value) => storage.set(key, value), removeItem: (key) => storage.delete(key) },
    File, Blob, FormData, Date, validateAudioFile: async () => true,
    requestJson: async (url, options) => { requests.push({ url, options }); return request(url, options); },
    showMessage() {}, hideMessage() {}, friendlyAudioError: (message) => message, setButtonLoading() {}, formatFileSize: () => '1 KB',
  });
  return { window, element, handlers, requests, storage, context: () => window.lectureMateAgentPageContext(),
    select(name) { element('#audioInput').files = name ? [new File(['wav'], name)] : []; return handlers.get('#audioInput:change')(); },
    reset() { handlers.get('#voiceResetButton:click')(); } };
}
const result = (reference) => ({ data: { audio_filename: reference } });
test('sidebar upload, select, save controls and their script are removed', () => {
  const navbar = fs.readFileSync('templates/components/navbar.html', 'utf8');
  assert.doesNotMatch(navbar, /data-agent-audio|上传笔记音频|保存当前笔记|agent_audio\.js/);
  assert.equal(fs.existsSync('static/js/agent_audio.js'), false);
  assert.match(fs.readFileSync('templates/index.html', 'utf8'), /id="audioInput"/);
});
test('original file selector uploads once and exposes its actual reference to Agent and page context', async () => {
  const flow = page(() => result('users/student/one/audio.wav'));
  assert.equal(flow.context().audio, null);
  await flow.select('lecture.m4a');
  assert.equal(flow.requests[0].url, '/api/audio/upload');
  assert.equal(flow.context().page_type, 'local_audio');
  assert.equal(flow.context().audio.reference, 'users/student/one/audio.wav');
  assert.equal(flow.context().audio.ready, true);
  assert.equal(flow.context().audio.original_filename, 'lecture.m4a');
});
test('upload in flight exposes unready state rather than the previous reference', async () => {
  let release;
  const flow = page(() => new Promise((resolve) => { release = resolve; }));
  const pending = flow.select('one.wav');
  await new Promise(setImmediate);
  assert.equal(flow.context().audio.ready, false);
  assert.equal(flow.context().audio.reference, null);
  release(result('users/student/one/audio.wav')); await pending;
  assert.equal(flow.context().audio.ready, true);
});
test('selecting a new file ignores late response from the old upload', async () => {
  const releases = [];
  const flow = page(() => new Promise((resolve) => releases.push(resolve)));
  const old = flow.select('old.wav'); await new Promise(setImmediate);
  const current = flow.select('new.wav'); await new Promise(setImmediate);
  releases[1](result('users/student/new/audio.wav')); await current;
  releases[0](result('users/student/old/audio.wav')); await old;
  assert.equal(flow.context().audio.reference, 'users/student/new/audio.wav');
});
test('clear invalidates pending upload and refresh restores only actual page reference', async () => {
  let release;
  const flow = page(() => new Promise((resolve) => { release = resolve; }));
  const pending = flow.select('one.wav'); await new Promise(setImmediate);
  flow.element('#audioInput').files = []; flow.reset();
  assert.equal(flow.element('#voiceButton').disabled, false);
  release(result('users/student/old/audio.wav')); await pending;
  assert.equal(flow.context().audio, null);
  const saved = page(() => result('users/student/current/audio.wav'));
  await saved.select('current.wav');
  const restored = page(() => { throw new Error('must not upload on refresh'); }, saved.storage);
  assert.equal(restored.context().audio.reference, 'users/student/current/audio.wav');
  assert.equal(restored.context().audio.original_filename, 'current.wav');
  assert.equal(restored.requests.length, 0);
  restored.reset();
  assert.equal(page(() => {}, saved.storage).context().audio, null);
});
test('invalid audio failure never exposes a stale audio target', async () => {
  const flow = page(async () => { throw new Error('invalid audio'); });
  await flow.select('broken.m4a');
  assert.equal(flow.context().audio, null);
});
test('normal transcription reuses the uploaded reference', async () => {
  const flow = page((url) => url === '/api/audio/upload' ? result('users/student/current/audio.wav')
    : { data: { transcript: '课堂正文', audio_filename: 'users/student/current/audio.wav' } });
  await flow.select('current.wav');
  await flow.handlers.get('#transcribeForm:submit')({ preventDefault() {} });
  assert.equal(flow.requests[1].url, '/api/transcribe/existing');
  assert.equal(flow.context().audio.content, '课堂正文');
  assert.equal(flow.context().audio.original_filename, 'current.wav');
  assert.equal(flow.context().audio.reference, 'users/student/current/audio.wav');
  assert.equal(flow.requests.length, 2);
});
