(function (root, factory) {
  const helpers = factory();
  if (typeof module === "object" && module.exports) module.exports = helpers;
  else root.LectureMateNoteSelection = helpers;
}(typeof window === "object" ? window : globalThis, function () {
  "use strict";
  const message = "该选区无法安全映射到原文，请打开编辑页面并选择已保存的正文。";
  function codePointOffset(text, offset) { return Array.from(text.slice(0, offset)).length; }
  function validRange(content, item) {
    if (!Number.isInteger(item.start) || !Number.isInteger(item.end) || item.start < 0 || item.end <= item.start || item.end > Array.from(content).length) return false;
    return Array.from(content).slice(item.start, item.end).join("") === item.text;
  }
  function paragraph(node) {
    return (node.nodeType === 1 ? node : node.parentElement)?.closest("p");
  }
  function paragraphOffset(range, block, source, entry, side) {
    const outside = range.cloneRange();
    outside.selectNodeContents(block);
    if (side === "start") outside.setEnd(range.startContainer, range.startOffset);
    else outside.setStart(range.endContainer, range.endOffset);
    const edge = outside.toString();
    // For a plain paragraph the browser's text offset is also its source offset.
    // A formatted paragraph is safe only when the selection includes that edge.
    if (block.textContent === source && !/[*_\[\]<>$\\`]/.test(source)) {
      return side === "start" ? entry.start + edge.length : entry.end - edge.length;
    }
    if (edge.trim()) throw new Error("这段正文含 Markdown 格式，请选中完整段落后再交给助手。");
    return entry[side];
  }
  function markdownSelection(range, content, paragraphs) {
    const first = paragraph(range.startContainer);
    const last = paragraph(range.endContainer);
    const startBlock = paragraphs?.get(first);
    const endBlock = paragraphs?.get(last);
    if (!startBlock || !endBlock) throw new Error(message);
    for (let block = first; block !== last;) {
      const next = block.nextElementSibling;
      const nextRange = paragraphs.get(next);
      if (!nextRange || content.slice(paragraphs.get(block).end, nextRange.start).trim()) throw new Error(message);
      block = next;
    }
    const start = paragraphOffset(range, first, content.slice(startBlock.start, startBlock.end), startBlock, "start");
    const end = paragraphOffset(range, last, content.slice(endBlock.start, endBlock.end), endBlock, "end");
    const result = { text: content.slice(start, end), start: codePointOffset(content, start), end: codePointOffset(content, end) };
    if (!result.text.trim() || !validRange(content, result)) throw new Error(message);
    return result;
  }
  function selection(element, content, options = {}) {
    const current = element.ownerDocument.defaultView.getSelection();
    if (!current || current.isCollapsed || !current.rangeCount) throw new Error("请先在正文中选择要处理的内容。");
    const range = current.getRangeAt(0);
    if (!element.contains(range.startContainer) || !element.contains(range.endContainer)) throw new Error(message);
    const text = current.toString();
    // Only the server limits the actual rewrite target, including configured limits.
    if (!text.trim() || text !== text.trim()) throw new Error('请选择首尾不含空白的原文。');
    if (options.markdown) return markdownSelection(range, content, options.paragraphs);
    if (element.textContent !== content) throw new Error(message);
    const prefix = range.cloneRange(); prefix.selectNodeContents(element); prefix.setEnd(range.startContainer, range.startOffset);
    const start = codePointOffset(content, prefix.toString().length);
    const result = { text, start, end: start + Array.from(text).length };
    if (!validRange(content, result)) throw new Error(message);
    return result;
  }
  return { codePointOffset, validRange, selection };
}));
