(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory(require('../vendor/jsdiff/diff-8.0.3.min.js'));
  else root.LectureMateRewriteDiff = factory(root.Diff);
}(typeof window === 'object' ? window : globalThis, function (diff) {
  'use strict';
  // Input generation limits live on the server. These independent display
  // budgets also protect old previews and configurations with larger inputs.
  const MAX_CHARACTERS = 6000;
  const TIMEOUT_MS = 35;
  const MAX_SEGMENTS = 1200;
  let segmenter;
  const now = () => performance.now();

  function compute(original, rewritten, options = {}) {
    const maxChars = options.maxChars ?? MAX_CHARACTERS;
    if (!diff || original.length > maxChars * 2 || rewritten.length > maxChars * 2 ||
        Array.from(original).length > maxChars || Array.from(rewritten).length > maxChars) return null;
    const deadline = now() + (options.timeout ?? TIMEOUT_MS);
    const budget = () => ({ timeout: Math.max(0, deadline - now()), maxEditLength: options.maxEditLength ?? 1000 });
    try {
      let changes;
      if (typeof Intl.Segmenter === 'function') {
        segmenter ||= new Intl.Segmenter('zh', { granularity: 'word' });
        const tokens = text => Array.from(segmenter.segment(text), part => part.segment);
        const before = tokens(original), after = tokens(rewritten);
        if (now() >= deadline) return null;
        changes = diff.diffArrays(before, after, budget());
        if (changes) changes = changes.map(change => ({ ...change, value: change.value.join('') }));
      } else changes = diff.diffChars(original, rewritten, budget());
      if (!changes || now() >= deadline) return null;
      const result = [];
      const append = change => {
        if (!change.value) return;
        const item = { value: change.value, added: !!change.added, removed: !!change.removed };
        const previous = result[result.length - 1];
        if (previous && previous.added === item.added && previous.removed === item.removed) previous.value += item.value;
        else result.push(item);
      };
      for (let index = 0; index < changes.length;) {
        if (!changes[index].added && !changes[index].removed) { append(changes[index++]); continue; }
        let before = '', after = '';
        while (index < changes.length && (changes[index].added || changes[index].removed)) {
          const change = changes[index++];
          if (change.removed) before += change.value;
          else after += change.value;
        }
        // Refine changed words so adding one Chinese character never highlights
        // a whole word or paragraph. The shared deadline bounds all refinements.
        if (now() >= deadline) return null;
        const refined = diff.diffChars(before, after, budget());
        if (!refined) return null;
        for (const change of refined) append(change);
        if (result.length > (options.maxSegments ?? MAX_SEGMENTS)) return null;
      }
      return now() < deadline && result.length <= (options.maxSegments ?? MAX_SEGMENTS) ? result : null;
    } catch (_) { return null; }
  }

  function mount(container, original, rewritten) {
    const document = container.ownerDocument;
    const changes = compute(original, rewritten); // Once per preview, never per mode toggle.
    const controls = document.createElement('div');
    controls.className = 'agent-rewrite-diff__modes';
    controls.setAttribute('role', 'group');
    controls.setAttribute('aria-label', '改写显示模式');
    const buttons = ['差异对比', '纯文本'].map((label, index) => {
      const button = document.createElement('button');
      button.type = 'button'; button.textContent = label;
      button.dataset.rewriteMode = index === 0 ? 'diff' : 'plain';
      controls.append(button);
      return button;
    });
    const panes = ['原始内容', '改写后的内容'].map((label, index) => {
      const title = document.createElement('p'); title.textContent = label;
      const text = document.createElement('pre');
      text.className = 'agent-rewrite-diff__text';
      text.dataset.rewriteText = index === 0 ? 'original' : 'rewritten';
      return { title, text };
    });
    container.append(controls);
    for (const pane of panes) container.append(pane.title, pane.text);
    if (!changes) {
      const hint = document.createElement('p');
      hint.className = 'agent-rewrite-diff__hint'; hint.setAttribute('role', 'status');
      hint.textContent = '差异较复杂，已使用纯文本展示。';
      container.append(hint);
      buttons[0].disabled = true;
    }
    function show(highlight) {
      buttons[0].setAttribute('aria-pressed', String(highlight));
      buttons[1].setAttribute('aria-pressed', String(!highlight));
      panes[0].text.textContent = original;
      panes[1].text.textContent = rewritten;
      if (!highlight) return;
      for (let index = 0; index < panes.length; index++) {
        const fragment = document.createDocumentFragment();
        for (const change of changes) {
          if (index === 0 && change.added || index === 1 && change.removed) continue;
          if (change.added || change.removed) {
            const mark = document.createElement(change.removed ? 'del' : 'ins');
            mark.textContent = change.value;
            fragment.append(mark);
          } else fragment.append(document.createTextNode(change.value));
        }
        panes[index].text.replaceChildren(fragment);
      }
    }
    buttons[0].addEventListener('click', () => { if (changes) show(true); });
    buttons[1].addEventListener('click', () => show(false));
    show(!!changes);
  }
  return { compute, mount };
}));
