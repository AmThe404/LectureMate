/* Shared Markdown renderer: tokenize math before Markdown can consume TeX escapes. */
(function () {
  if (window.LectureMateMarkdownMath) return;
  let dependencies;
  const renders = new WeakMap();
  const paragraphMaps = new WeakMap();
  const displayMathStart = /^(?=\$\$|\\\[)/gm;
  const delimiters = [
    { left: "$$", right: "$$", display: true },
    { left: "\\[", right: "\\]", display: true },
    { left: "\\(", right: "\\)", display: false },
    { left: "$", right: "$", display: false },
  ];

  function loadScript(src, name) {
    if (window[name]) return Promise.resolve();
    return new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = src;
      script.onload = () => window[name] ? resolve() : reject(new Error("Missing renderer"));
      script.onerror = reject;
      document.head.append(script);
    });
  }

  function ready() {
    dependencies ||= loadScript("https://cdn.jsdelivr.net/npm/marked@15.0.12/lib/marked.umd.js", "marked")
      .then(() => loadScript("https://cdn.jsdelivr.net/npm/dompurify@3.2.4/dist/purify.min.js", "DOMPurify"))
      .then(() => loadScript("https://cdn.jsdelivr.net/npm/katex@0.16.22/dist/katex.min.js", "katex"))
      .catch((error) => { dependencies = null; throw error; });
    return dependencies;
  }

  function escaped(source, index) {
    let count = 0;
    while (index > 0 && source[--index] === "\\") count++;
    return count % 2 === 1;
  }

  function mathToken(source, block) {
    const delimiter = delimiters.find((item) => source.startsWith(item.left));
    if (!delimiter || (block && !delimiter.display)) return;
    // Consume an unmatched opening delimiter intact, rather than letting Markdown
    // eat its escape or reconsider the second dollar as a new inline opener.
    const literal = () => block ? undefined : { type: "lectureMathInline", raw: delimiter.left, literal: true };
    let end = delimiter.left.length;
    while ((end = source.indexOf(delimiter.right, end)) !== -1) {
      if (!escaped(source, end) && !(delimiter.left === "$" && (source[end + 1] === "$" || source[end - 1] === "$"))) {
        const raw = source.slice(0, end + delimiter.right.length);
        const formula = source.slice(delimiter.left.length, end);
        // TeX permits soft line breaks, including matrix rows. Protect them
        // before Markdown consumes backslashes, but do not cross paragraphs.
        if (!formula.trim() || (delimiter.left === "$" && /\n[ \t]*\n/.test(formula))) return literal();
        if (block && !/^(?:[ \t]*\n|[ \t]*$)/.test(source.slice(raw.length))) return;
        return { type: block ? "lectureMathBlock" : "lectureMathInline", raw, formula, display: delimiter.display };
      }
      end += delimiter.right.length;
    }
    return literal();
  }

  function hasOpaqueInline(tokens) {
    return tokens.some(token => token.type === "html" || token.type === "image"
      || (token.tokens && hasOpaqueInline(token.tokens)));
  }

  function markParagraphs(tokens, source, ranges) {
    let offset = 0;
    for (const token of tokens) {
      // Marked may normalize the input or absorb definitions into other tokens.
      // Only attach ranges while the tokens account for the exact source prefix.
      if (!token.raw || !source.startsWith(token.raw, offset)) break;
      if (token.type === "paragraph" && !hasOpaqueInline(token.tokens)) {
        const start = offset + token.raw.length - token.raw.trimStart().length;
        const end = offset + token.raw.trimEnd().length;
        if (start < end) ranges.set(token, { start, end });
      }
      offset += token.raw.length;
    }
    return tokens;
  }

  function paragraphs(element, source) {
    const map = paragraphMaps.get(element);
    return map?.source === source ? map.ranges : null;
  }

  async function render(element, source, options = {}) {
    const revision = {};
    renders.set(element, revision);
    paragraphMaps.delete(element);
    const current = () => renders.get(element) === revision && (!options.isCurrent || options.isCurrent());
    element.textContent = source;
    element.classList.remove("is-rendered");
    try {
      await ready();
      if (!current()) return false;
      const formulas = [];
      const marker = Math.random().toString(36).slice(2);
      const placeholder = (token) => {
        if (token.literal) return token.raw.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
        const index = formulas.push(token) - 1;
        const tag = token.type === "lectureMathBlock" ? "div" : "span";
        return `<${tag} data-lecture-math="${marker}-${index}"></${tag}>`;
      };
      const ranges = new Map();
      const annotated = [];
      const parser = new window.marked.Marked({
        tokenizer: {
          del(source) {
            if (options.literalSingleTilde && !source.startsWith("~~")) return;
            return false;
          },
          lheading(source) {
            const heading = this.rules.block.lheading.exec(source);
            if (!heading) return;
            // Marked checks underlined headings before paragraphs can yield to
            // the math extension. Let complete display blocks take precedence.
            for (const opening of heading[1].matchAll(displayMathStart)) {
              if (mathToken(source.slice(opening.index), true)) return;
            }
            return false;
          },
        },
        extensions: [
          { name: "lectureMathBlock", level: "block",
            start: (source) => source.search(displayMathStart),
            tokenizer: (source) => mathToken(source, true), renderer: placeholder },
          { name: "lectureMathInline", level: "inline",
            start: (source) => { const index = source.search(/\$|\\[([]/); return index < 0 ? undefined : index; },
            tokenizer: (source) => mathToken(source, false), renderer: placeholder },
        ],
      });
      if (options.trackParagraphs) {
        parser.use({
          hooks: { processAllTokens: tokens => markParagraphs(tokens, source, ranges) },
          renderer: {
            paragraph(token) {
              const range = ranges.get(token);
              if (!range) return false;
              const id = annotated.push(range) - 1;
              const inline = this.parser.parseInline(token.tokens);
              return `<p data-lecture-paragraph="${marker}-${id}">${inline}</p>\n`;
            },
          },
        });
      }
      const sanitizeOptions = options.forbidLinks ? { FORBID_TAGS: ["a", "img", "iframe"], FORBID_ATTR: ["style"] } : {};
      element.innerHTML = window.DOMPurify.sanitize(parser.parse(source), sanitizeOptions);
      // Only generated, empty placeholders are used; raw HTML cannot inject TeX.
      const placeholders = [...element.querySelectorAll("[data-lecture-math]")];
      for (const target of placeholders) {
        const key = target.dataset.lectureMath;
        const formula = key.startsWith(`${marker}-`) ? formulas[Number(key.slice(marker.length + 1))] : null;
        target.removeAttribute("data-lecture-math");
        if (!formula || target.childNodes.length) continue;
        if (target.closest("pre, code, kbd, textarea, script, style, noscript, option")) {
          target.textContent = formula.raw;
          continue;
        }
        try {
          window.katex.render(formula.formula, target, {
            displayMode: formula.display, throwOnError: true, trust: false,
            macros: { ...(options.macros || {}) },
          });
        } catch (_) {
          target.textContent = formula.raw;
          target.classList.add("math-render-error");
          target.setAttribute("title", "公式格式无效，已保留原文");
          console.warn("LectureMate: a formula could not be rendered.");
        }
      }
      if (options.trackParagraphs) {
        const mapped = new WeakMap();
        for (const block of element.querySelectorAll("[data-lecture-paragraph]")) {
          const key = block.dataset.lectureParagraph;
          const range = key.startsWith(marker + "-") ? annotated[Number(key.slice(marker.length + 1))] : null;
          block.removeAttribute("data-lecture-paragraph");
          if (range && block.parentElement === element && block.tagName === "P") mapped.set(block, range);
        }
        paragraphMaps.set(element, { source, ranges: mapped });
      }
      element.classList.add("is-rendered");
      return true;
    } catch (_) {
      if (!current()) return false;
      element.textContent = source;
      const notice = document.createElement("p");
      notice.className = "markdown-render-notice";
      notice.textContent = "格式渲染暂不可用，已显示原文。";
      element.append(notice);
      console.warn("LectureMate: Markdown/math rendering is unavailable.");
      return false;
    }
  }

  window.LectureMateMarkdownMath = { render, paragraphs };
})();
