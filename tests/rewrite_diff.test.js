const assert = require('node:assert/strict');
const test = require('node:test');
const { performance } = require('node:perf_hooks');
const { compute } = require('../static/js/rewrite_diff.js');

function check(before, after, timeout = Infinity) {
  // Content assertions should not depend on how quickly the test runner schedules work.
  const changes = compute(before, after, { timeout });
  assert.ok(changes, 'ordinary input must produce a diff');
  assert.equal(changes.filter(c => !c.added).map(c => c.value).join(''), before);
  assert.equal(changes.filter(c => !c.removed).map(c => c.value).join(''), after);
  return changes;
}

test('additions and deletions only highlight the actual change', () => {
  assert.deepEqual(check('课堂内容。', '课堂新内容。').filter(c => c.added).map(c => c.value), ['新']);
  assert.deepEqual(check('课堂多余内容。', '课堂内容。').filter(c => c.removed).map(c => c.value), ['多余']);
  assert.equal(check('完全相同。', '完全相同。').filter(c => c.added || c.removed).length, 0);
});

test('Chinese phrase replacement preserves unchanged characters within words', () => {
  const diff = check('事务保证一致性。', '事务保持正确。');
  assert.equal(diff.filter(c => c.removed).map(c => c.value).join(''), '证一致性');
  assert.equal(diff.filter(c => c.added).map(c => c.value).join(''), '持正确');
  check('性能十分重要。', '性价比十分重要。');
});

test('whitespace, punctuation, repeated words, Markdown and emoji remain exact', () => {
  for (const [before, after] of [
    ['甲，乙。\r\n\n 空格  空格', '甲、乙。\n\n空格 空格'],
    ['重复文字重复文字重复文字', '重复文字新增重复文字重复文字'],
    ['😀课程📘', '😀课程📗'],
    ['# 标题\n$$x=1$$\n```js\nalert("<x>");\n```\n[链接](https://a.test) ![图](a.png)',
     '# 标题\n$$x=2$$\n```js\nalert("<y>");\n```\n[链接](https://b.test) ![图](b.png)'],
    ['<img src=x onerror=alert(1)>', '<script>alert(2)</script>'],
  ]) check(before, after);
});

test('oversized and high complexity inputs fall back without a quadratic table', () => {
  assert.equal(compute('长'.repeat(6001), '短'), null);
  assert.equal(compute('甲'.repeat(5000), '乙'.repeat(5000), { timeout: Infinity, maxEditLength: 8 }), null);
  assert.equal(compute('甲乙', '甲丙', { timeout: 0 }), null);
  assert.equal(compute('甲乙', '甲丙', { timeout: Infinity, maxSegments: 1 }), null);
});

test('5000 character small edits stay local with bounded cost', () => {
  const original = '课堂内容。'.repeat(1000);
  const rewritten = original.slice(0, 2500) + '新的' + original.slice(2500);
  const timeLimit = 250;
  const start = performance.now();
  const changes = check(original, rewritten, timeLimit);
  const elapsed = performance.now() - start;
  assert.equal(changes.filter(c => c.added).map(c => c.value).join(''), '新的');
  assert.ok(elapsed < timeLimit, `bounded diff took ${elapsed}ms`);
});

test('browsers without a Chinese segmenter still preserve character differences', () => {
  const segmenter = Intl.Segmenter;
  try {
    Intl.Segmenter = undefined;
    const changes = check('中文小改动。', '中文很小改动。');
    assert.equal(changes.filter(c => c.added).map(c => c.value).join(''), '很');
  } finally { Intl.Segmenter = segmenter; }
});
