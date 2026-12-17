const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

// Execute the production closure without a browser/network. Only its entry
// points are exposed in memory; requests and elapsed time are controlled here.
function panelHarness(request, { conversation = 'old-chat', actions = ['old-action'] } = {}) {
  const nodes = new Map();
  class Element {
    constructor(tag = 'div') {
      this.tagName = tag.toUpperCase(); this.dataset = {}; this.children = [];
      this.value = ''; this.hidden = false; this.disabled = false; this.style = {};
      this.className = ''; this.scrollHeight = 0; this.scrollTop = 0; this.clientHeight = 0;
      this.handlers = new Map(); this._text = '';
      this.classList = { add: (...items) => this.classes(items, true), remove: (...items) => this.classes(items, false) };
    }
    classes(items, add) { const values = new Set(this.className.split(' ')); for (const item of items) add ? values.add(item) : values.delete(item); this.className = [...values].join(' '); }
    set textContent(value) { this._text = String(value); this.children = []; }
    get textContent() { return this._text + this.children.map(child => child.textContent).join(''); }
    append(...children) { for (const child of children) { child.parent = this; this.children.push(child); } }
    replaceChildren(...children) { for (const child of this.children) child.parent = null; this.children = []; this._text = ''; this.append(...children); }
    remove() { if (this.parent) this.parent.children = this.parent.children.filter(child => child !== this); this.parent = null; }
    matches(selector) { return selector === 'button' ? this.tagName === 'BUTTON' : selector === '[data-action-id]' ? !!this.dataset.actionId : selector === '[data-event-id]' ? !!this.dataset.eventId : selector.startsWith('.') && this.className.split(' ').includes(selector.slice(1)); }
    querySelectorAll(selector) { return this.children.flatMap(child => [...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector)]); }
    querySelector(selector) { return nodes.get(selector) || this.querySelectorAll(selector)[0] || null; }
    addEventListener(event, handler) { this.handlers.set(event, handler); }
    setAttribute() {} focus() {}
    get isConnected() { return !!this.parent || this === nodes.get('[data-agent-messages]'); }
  }
  for (const name of ['panel', 'open', 'close', 'new', 'backdrop', 'messages', 'welcome', 'form', 'input', 'send', 'record', 'cancel', 'status', 'voice-row', 'voice-status', 'voice-duration']) {
    nodes.set(`[data-agent-${name}]`, new Element());
  }
  nodes.get('[data-agent-panel]').dataset.agentUser = 'audit';
  nodes.get('[data-agent-panel]').dataset.agentRuntime = 'current-runtime';
  nodes.get('[data-agent-messages]').append(nodes.get('[data-agent-welcome]'));
  const storage = new Map(conversation ? [['lectureMateAgent:audit', conversation], ['lectureMateAgent:audit:actions', JSON.stringify(actions)]] : []);
  storage.set('lectureMateAgentRuntime', 'current-runtime');
  const timers = new Map(); let timerId = 0;
  const requests = [], navigations = [];
  const context = {
    document: { querySelector: selector => nodes.get(selector), createElement: tag => new Element(tag), addEventListener() {}, body: { dataset: { page: 'notes' }, classList: { add() {}, remove() {} } } },
    window: { addEventListener() {}, matchMedia: () => ({ matches: true }), dispatchEvent() {},
      location: { assign: target => navigations.push(target) },
      LectureMateMarkdownMath: { render: async () => true } },
    sessionStorage: { getItem: key => storage.get(key) || null, setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key) },
    getComputedStyle: () => ({ lineHeight: '24', paddingTop: '0', paddingBottom: '0', borderTopWidth: '0', borderBottomWidth: '0' }),
    fetch: (url, options = {}) => { requests.push({ url, options }); return url.endsWith('/events') ? Promise.resolve(response(JSON.parse(options.body))) : request(url, options); },
    setTimeout: (callback, delay) => { const id = ++timerId; timers.set(id, { callback, delay }); return id; },
    clearTimeout: id => timers.delete(id), AbortController, Blob, FormData, CustomEvent: class {}, console,
  };
  const source = fs.readFileSync('static/js/agent_panel.js', 'utf8').replace(/\}\)\(\);\s*$/, `
    globalThis.agent = { restoreActions, newConversation, submitAction, submit, reconcilePending,
      recordResult, showStatus, restoreConversationSnapshot, restoreConversation, close, transcribe, cancelRecording, setVoiceState,
      state: () => ({ conversationId, actionCsrf, busy, pendingOutcome }) };})();`);
  vm.runInNewContext(source, context);
  return { ...context, nodes, requests, navigations, timers };
}
const response = data => ({ ok: true, status: 200, json: async () => ({ success: true, data }) });
const action = (status = 'pending') => ({ action_id: 'old-action', type: 'move_note_to_folder', status,
  result: status === 'succeeded' ? { note_id: 'n1' } : null,
  presentation: { title: '旧对话操作', description: '旧目标', message: status } });
const flush = async () => { for (let step = 0; step < 30; step++) await Promise.resolve(); };

test('delayed action GET cannot restore an old card or token after new chat', async () => {
  let release;
  const flow = panelHarness((_url, options) => options.method === 'DELETE' ? Promise.resolve({ ok: true }) : new Promise(resolve => { release = resolve; }));
  const pending = flow.agent.restoreActions();
  await flow.agent.newConversation();
  release(response({ action_csrf: 'old-token', action: action() }));
  await pending;
  assert.equal(flow.agent.state().conversationId, null);
  assert.equal(flow.agent.state().actionCsrf, '');
  assert.equal(flow.nodes.get('[data-agent-messages]').querySelectorAll('[data-action-id]').length, 0);
});

test('delayed confirmation cannot render its old success in a new chat', async () => {
  let release;
  const flow = panelHarness((url, options) => options.method === 'DELETE' ? Promise.resolve({ ok: true })
    : url.endsWith('/confirm') ? new Promise(resolve => { release = resolve; })
      : Promise.resolve(response({ action_csrf: 'old-token', action: action() })));
  await flow.agent.restoreActions();
  const pending = flow.agent.submitAction('old-action', 'confirm');
  await flow.agent.newConversation();
  release(response(action('succeeded')));
  await pending;
  assert.equal(flow.nodes.get('[data-agent-messages]').querySelectorAll('[data-action-id]').length, 0);
  assert.equal(flow.agent.state().actionCsrf, '');
});

test('older pending GET cannot overwrite confirmation success for the same action', async () => {
  let reads = 0, release;
  const flow = panelHarness((url) => url.endsWith('/confirm') ? Promise.resolve(response(action('succeeded')))
    : ++reads === 2 ? new Promise(resolve => { release = resolve; })
      : Promise.resolve(response({ action_csrf: 'current-token', action: action(reads > 2 ? 'succeeded' : 'pending') })));
  await flow.agent.restoreActions();
  const oldRead = flow.agent.restoreActions();
  await flow.agent.submitAction('old-action', 'confirm');
  release(response({ action_csrf: 'current-token', action: action() }));
  await oldRead;
  const cards = flow.nodes.get('[data-agent-messages]').querySelectorAll('[data-action-id]');
  assert.equal(cards.length, 1);
  assert.match(cards[0].textContent, /succeeded/);
  assert.equal(cards[0].querySelectorAll('button').length, 0);
});

test('auxiliary action request has a finite abort and keeps a recoverable status', async () => {
  let aborted = false;
  const flow = panelHarness((_url, options) => new Promise((_resolve, reject) => {
    options.signal?.addEventListener('abort', () => { aborted = true; reject(new DOMException('timeout', 'AbortError')); });
  }));
  const pending = flow.agent.restoreActions();
  await flush();
  assert.ok(flow.requests[0].options.signal, 'Auxiliary GET must have an abort signal');
  assert.ok([...flow.timers.values()].some(timer => timer.delay > 0 && timer.delay <= 30000));
  for (const timer of [...flow.timers.values()]) timer.callback();
  await pending;
  assert.equal(aborted, true);
  assert.match(flow.nodes.get('[data-agent-messages]').textContent, /暂不可用|稍后|超时/);
  assert.equal(flow.nodes.get('[data-agent-status]').textContent, '');
});

test('completed query releases composer and navigates without waiting for action history GET', async () => {
  const navigation = { type: 'note', note_id: 'n1', href: '/api/voice-agent/resources/note/n1' };
  const flow = panelHarness((url) => url === '/api/voice-agent/conversations' ? Promise.resolve(response({ conversation_id: 'new-chat' }))
    : url.endsWith('/query') ? Promise.resolve(response({ answer: '正在打开', visible_revision: 1, actions: [action()], navigation }))
      : new Promise(() => {}), { conversation: null });
  flow.nodes.get('[data-agent-input]').value = '打开笔记 n1';
  const pending = flow.agent.submit({ preventDefault() {} });
  await flush();
  assert.equal(flow.agent.state().busy, false);
  assert.deepEqual(flow.navigations, [navigation.href]);
  await pending;
});

test('unknown query result reconciles by revision even when retained history length stays fixed', async () => {
  let reads = 0;
  const history = final => Array.from({ length: 100 }, (_, index) => ({ role: index % 2 ? 'assistant' : 'user', content: index === 99 ? final : `消息${index}` }));
  const flow = panelHarness(url => url.endsWith('/query') ? Promise.reject(new TypeError('lost reply'))
    : Promise.resolve(response({ messages: history(++reads === 1 ? '旧回答' : '新回答'), actions: [], processing: false,
      visible_revision: reads === 1 ? 50 : 51, visible_truncated: true, action_csrf: 'current-token' })), { actions: [] });
  flow.nodes.get('[data-agent-input]').value = '继续提问';
  await flow.agent.submit({ preventDefault() {} });
  assert.equal(flow.agent.state().pendingOutcome, true);
  await flow.agent.reconcilePending();
  assert.equal(flow.agent.state().pendingOutcome, false);
  assert.match(flow.nodes.get('[data-agent-messages]').textContent, /新回答/);
  assert.match(flow.nodes.get('[data-agent-messages]').textContent, /更早|省略/);
});

test('query failure is a scrollable receipt, survives snapshot and never becomes a query', async () => {
  const flow = panelHarness(url => url.endsWith('/query')
    ? Promise.resolve({ ok: false, status: 400, json: async () => ({ message: '无法读取笔记' }) })
    : Promise.resolve(response({ messages: [], actions: [], processing: false, visible_revision: 0 })) , { actions: [] });
  flow.nodes.get('[data-agent-input]').value = '读取笔记';
  await flow.agent.submit({ preventDefault() {} });
  await flush();
  const log = flow.nodes.get('[data-agent-messages]');
  assert.equal(log.querySelectorAll('[data-event-id]').length, 1);
  assert.match(log.textContent, /操作结果.*无法读取笔记/);
  assert.equal(flow.nodes.get('[data-agent-status]').textContent, '');
  const write = flow.requests.find(request => request.url.endsWith('/events'));
  const event = { role: 'operation', ...JSON.parse(write.options.body) };
  flow.agent.restoreConversationSnapshot({ messages: [event], actions: [] });
  assert.equal(log.querySelectorAll('[data-event-id]').length, 1);
  assert.equal(flow.requests.filter(request => request.url.endsWith('/query')).length, 1);
});

for (const state of ['succeeded', 'cancelled']) {
  test(`action ${state} has one card receipt and no composer result`, async () => {
    let confirmed = false;
    const flow = panelHarness(url => url.endsWith('/confirm') || url.endsWith('/cancel')
      ? (confirmed = true, Promise.resolve(response(action(state))))
      : Promise.resolve(response({ action_csrf: 'token', action: action(confirmed ? state : 'pending') })));
    await flow.agent.restoreActions();
    await flow.agent.submitAction('old-action', state === 'cancelled' ? 'cancel' : 'confirm');
    const log = flow.nodes.get('[data-agent-messages]');
    assert.equal(log.querySelectorAll('[data-action-id]').length, 1);
    assert.equal(log.querySelectorAll('[data-event-id]').length, 0);
    assert.equal(log.textContent.split(state).length - 1, 1);
    assert.equal(flow.nodes.get('[data-agent-status]').textContent, '');
  });
}

test('lost confirm response is reconciled to success without obsolete transport error', async () => {
  let submitted = false;
  const flow = panelHarness(url => url.endsWith('/confirm')
    ? (submitted = true, Promise.reject(new TypeError('lost')))
    : Promise.resolve(response({ action_csrf: 'token', action: action(submitted ? 'succeeded' : 'pending') })));
  await flow.agent.restoreActions();
  await flow.agent.submitAction('old-action', 'confirm');
  assert.match(flow.nodes.get('[data-agent-messages]').textContent, /succeeded/);
  assert.doesNotMatch(flow.nodes.get('[data-agent-messages]').textContent, /网络中断|无法判断/);
  assert.equal(flow.nodes.get('[data-agent-status]').textContent, '');
});

test('independent result ids deduplicate callbacks and isolate actions', async () => {
  const flow = panelHarness(() => Promise.resolve(response({})), { actions: [] });
  flow.agent.recordResult('first', '操作甲失败');
  flow.agent.recordResult('second', '操作乙取消');
  flow.agent.recordResult('first', '操作甲已核对');
  const log = flow.nodes.get('[data-agent-messages]');
  assert.equal(log.querySelectorAll('[data-event-id]').length, 2);
  assert.match(log.textContent, /操作甲已核对/);
  assert.match(log.textContent, /操作乙取消/);
  assert.doesNotMatch(log.textContent, /操作甲失败/);
  await flow.agent.newConversation();
  assert.doesNotMatch(log.textContent, /操作甲|操作乙/);
});

test('temporary owners coexist, end independently and close clears only temporary feedback', () => {
  const flow = panelHarness(() => Promise.resolve(response({})), { actions: [] });
  flow.agent.recordResult('kept', '已完成');
  flow.agent.showStatus('录音中', 'info', 'voice');
  flow.agent.showStatus('恢复中', 'info', 'restore');
  flow.agent.showStatus('', 'info', 'restore');
  assert.equal(flow.nodes.get('[data-agent-status]').textContent, '录音中');
  flow.agent.close();
  assert.equal(flow.nodes.get('[data-agent-status]').textContent, '');
  assert.match(flow.nodes.get('[data-agent-messages]').textContent, /已完成/);
});

test('transcription completion ends process and keeps one receipt without auto-sending', async () => {
  const flow = panelHarness(() => Promise.resolve(response({ transcript: '检查后发送' })), { actions: [] });
  flow.agent.setVoiceState('transcribing');
  assert.equal(flow.nodes.get('[data-agent-voice-status]').textContent, '正在转写…');
  assert.equal(flow.nodes.get('[data-agent-record]').disabled, true);
  await flow.agent.transcribe(new Blob(['audio']), 0);
  assert.equal(flow.nodes.get('[data-agent-voice-row]').hidden, true);
  assert.equal(flow.nodes.get('[data-agent-status]').textContent, '');
  assert.equal(flow.nodes.get('[data-agent-input]').value, '检查后发送');
  assert.match(flow.nodes.get('[data-agent-messages]').textContent, /识别完成/);
  assert.equal(flow.requests.filter(request => request.url.endsWith('/query')).length, 0);
});

test('overlapping restores cannot leave restoring indicator or replace latest snapshot', async () => {
  const releases = [];
  const flow = panelHarness(() => new Promise(resolve => releases.push(resolve)), { actions: [] });
  const older = flow.agent.restoreConversation();
  const newer = flow.agent.restoreConversation();
  releases[1](response({ messages: [{ role: 'assistant', content: '新快照' }], actions: [], processing: false, visible_revision: 1 }));
  await newer;
  releases[0](response({ messages: [{ role: 'assistant', content: '旧快照' }], actions: [], processing: false, visible_revision: 0 }));
  await older;
  assert.equal(flow.nodes.get('[data-agent-status]').textContent, '');
  assert.match(flow.nodes.get('[data-agent-messages]').textContent, /新快照/);
  assert.doesNotMatch(flow.nodes.get('[data-agent-messages]').textContent, /旧快照/);
});

test('expired restore releases its process lane even after dropping the conversation id', async () => {
  const flow = panelHarness(() => Promise.resolve({ ok: false, status: 404, json: async () => ({ success: false }) }), { actions: [] });
  await flow.agent.restoreConversation();
  assert.equal(flow.agent.state().conversationId, null);
  assert.doesNotMatch(flow.nodes.get('[data-agent-status]').textContent, /正在恢复/);
});

test('successful action read removes old read error even when action remains pending', async () => {
  let fail = true;
  const flow = panelHarness(() => fail ? Promise.reject(new TypeError('offline'))
    : Promise.resolve(response({ action_csrf: 'token', action: action() })));
  await flow.agent.restoreActions();
  assert.match(flow.nodes.get('[data-agent-messages]').textContent, /暂不可用/);
  fail = false;
  await flow.agent.restoreActions();
  assert.doesNotMatch(flow.nodes.get('[data-agent-messages]').textContent, /暂不可用/);
  assert.equal(flow.nodes.get('[data-agent-messages]').querySelectorAll('[data-action-id]').length, 1);
});

test('restored uncertain request is resolved by query revision without duplicate receipt', () => {
  const flow = panelHarness(() => Promise.resolve(response({})), { actions: [] });
  flow.agent.restoreConversationSnapshot({ messages: [
    { role: 'operation', event_id: 'request-lost', content: '网络中断', uncertain: true, query_revision: 4 },
    { role: 'user', content: '原问题' }, { role: 'assistant', content: '完成的回答' },
  ], actions: [], processing: false, visible_revision: 5 });
  const log = flow.nodes.get('[data-agent-messages]');
  assert.equal(log.querySelectorAll('[data-event-id]').length, 1);
  assert.doesNotMatch(log.textContent, /网络中断/);
  assert.match(log.textContent, /已恢复服务端回复/);
  assert.match(log.textContent, /完成的回答/);
});

test('two actions completing in reverse order keep their own result and controls', async () => {
  const releases = new Map(), states = new Map();
  const make = id => ({ ...action(states.get(id) || 'pending'), action_id: id,
    presentation: { title: id, description: id, message: `${id}-${states.get(id) || 'pending'}` } });
  const flow = panelHarness(url => {
    const id = url.split('/')[4];
    if (url.endsWith('/confirm')) return new Promise(resolve => releases.set(id, () => {
      states.set(id, 'succeeded'); resolve(response(make(id)));
    }));
    return Promise.resolve(response({ action_csrf: 'token', action: make(id) }));
  }, { actions: ['a', 'b'] });
  await flow.agent.restoreActions();
  const first = flow.agent.submitAction('a', 'confirm');
  const second = flow.agent.submitAction('b', 'confirm');
  releases.get('b')();
  await second;
  releases.get('a')();
  await first;
  const cards = flow.nodes.get('[data-agent-messages]').querySelectorAll('[data-action-id]');
  assert.equal(cards.length, 2);
  assert.equal(cards.find(card => card.dataset.actionId === 'a').textContent, 'a-succeeded');
  assert.equal(cards.find(card => card.dataset.actionId === 'b').textContent, 'b-succeeded');
  assert.equal(flow.nodes.get('[data-agent-status]').textContent, '');
});

test('restored successful apply absorbs its formerly unassociated error receipt', () => {
  const flow = panelHarness(() => Promise.resolve(response({})), { actions: [] });
  flow.agent.restoreConversationSnapshot({ messages: [
    { role: 'operation', event_id: 'rewrite-draft1', content: '应用结果暂时无法确认' },
  ], actions: [{ ...action('succeeded'), type: 'save_note_result', result_id: 'draft1' }], processing: false, visible_revision: 1 });
  const log = flow.nodes.get('[data-agent-messages]');
  assert.doesNotMatch(log.textContent, /暂时无法确认/);
  assert.equal(log.querySelectorAll('[data-event-id]').length, 0);
  assert.equal(log.querySelectorAll('[data-action-id]').length, 1);
});
