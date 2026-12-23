(function () {
  const state = document.querySelector("#noteDetailState");
  const reviewUrl = document.body.dataset.reviewUrl;

  async function request(path, options = {}) {
    const response = await fetch(path, options);
    const body = await response.json();
    if (!response.ok || !body.success) throw new Error(body.message || "请求失败");
    return body.data;
  }

  function setState(message, type) {
    state.textContent = message;
    state.className = `message ${type || "info"}`;
    state.hidden = !message;
  }
  function renderMarkdown(markdown, { forbidLinks = false } = {}) {
    const target = document.querySelector("#lookMarkdown");
    const source = typeof markdown === "string" ? markdown : "";
    if (!source.trim()) { target.textContent = "未生成课堂笔记。"; return; }
    window.LectureMateMarkdownMath.render(target, source, {
      macros: { "\\iddots": "\\mathinner{\\text{⋰}}" },
      trackParagraphs: true,
      literalSingleTilde: !reviewUrl,
      forbidLinks,
    });
  }

  if (reviewUrl) {
    const reviewExportButton = document.querySelector("#reviewExportButton");
    setState("正在读取课程提纲…");
    request(reviewUrl).then(({ outline, lectures }) => {
      const meta = document.querySelector("#lookNoteMeta");
      meta.textContent = outline?.course_name || "";
      meta.hidden = !meta.textContent;
      if (!outline?.content?.trim()) {
        setState(outline ? "本版提纲没有可展示的要点。" : "暂无已发布的提纲。");
        return;
      }
      document.querySelector("#lookNoteTitle").textContent = outline.title;
      document.querySelector("#reviewBody").hidden = false;
      renderMarkdown(outline.content, { forbidLinks: true });

      const references = document.querySelector("#noteReviewReferences");
      const list = references.querySelector("ol");
      const sources = lectures.filter((lecture) => lecture.source_number)
        .sort((first, second) => first.source_number - second.source_number)
        .map((source) => ({
          ...source,
          statusLabel: !source.note_url ? " · 来源不可用"
            : source.source_state === "changed" ? " · 来源已更新，需重新纳入" : "",
        }));
      for (const source of sources) {
        const item = document.createElement("li");
        item.value = source.source_number;
        if (source.note_url) {
          const link = document.createElement("a");
          link.href = source.note_url;
          link.textContent = source.title;
          item.append(link);
          item.append(source.statusLabel);
        } else {
          item.textContent = source.title + source.statusLabel;
        }
        list.append(item);
      }
      references.hidden = !sources.length;
      setState("");
      reviewExportButton.addEventListener("click", () => {
        const escapeLabel = (label) => label.replace(/\s+/g, " ").trim()
          .replace(/[\\`*_{}\[\]()<>#!&~]/g, "\\$&");
        const sections = [`# ${escapeLabel(outline.title)}`];
        if (outline.course_name) sections.push(escapeLabel(outline.course_name));
        sections.push(outline.content.trim());
        if (sources.length) {
          const entries = sources.map((source) =>
            `- ${source.source_number}：${escapeLabel(source.title)}${source.statusLabel}`);
          sections.push(["## 来源笔记", "", ...entries].join("\n"));
        }
        const blob = new Blob([sections.join("\n\n"), "\n"], { type: "text/markdown;charset=utf-8" });
        const filename = sanitizeFilename([outline.course_name, outline.title].filter(Boolean).join(" - "));
        downloadDetailBlob(blob, `${filename}.md`);
      });
      reviewExportButton.disabled = false;
    }).catch((error) => setState(error.message, "error"));
    return;
  }

  const noteId = document.body.dataset.noteId;
  if (!noteId) return;
  let agentSelection = null;
  let noteReady = false;
  let currentNote = null;
  let selectionNotice = "";
  const noteSelection = window.LectureMateNoteSelection;
  window.lectureMateAgentNoteContext = () => noteReady ? {
    note_id: noteId, ...(agentSelection ? { selection: { ...agentSelection } } : {}),
  } : null;
  function clearSelectionNotice() {
    if (selectionNotice && state.textContent === selectionNotice) setState("");
    selectionNotice = "";
  }
  document.addEventListener('pointerdown', (event) => {
    if (!event.target.closest('[data-agent-panel], [data-agent-open]')) {
      agentSelection = null;
      clearSelectionNotice();
    }
  });
  document.addEventListener("selectionchange", () => {
    // Keep the last note selection while the user types a request in the Agent.
    const agentPanel = document.querySelector("[data-agent-panel]");
    const selection = window.getSelection();
    if (!selection || selection.isCollapsed) {
      if (!agentPanel || agentPanel.hidden || (!agentPanel.contains(document.activeElement) &&
          !document.activeElement?.closest("[data-agent-open]") &&
          selection?.anchorNode?.parentElement?.closest("#manualNoteContent, #lookMarkdown"))) {
        agentSelection = null;
        clearSelectionNotice();
      }
      return;
    }
    const inBody = (node) => (node?.nodeType === Node.ELEMENT_NODE ? node : node?.parentElement)
      ?.closest("#manualNoteContent, #lookMarkdown");
    const body = inBody(selection.anchorNode);
    if (!body && agentPanel?.contains(selection.anchorNode)) return;
    try {
      const content = currentNote?.content || "";
      const markdown = currentNote?.source_type === "look";
      agentSelection = body && body === inBody(selection.focusNode) && currentNote && noteSelection
        ? noteSelection.selection(body, content, {
          markdown, paragraphs: markdown ? window.LectureMateMarkdownMath.paragraphs?.(body, content) : null,
        }) : null;
      clearSelectionNotice();
    } catch (error) {
      agentSelection = null;
      selectionNotice = error.message;
      setState(selectionNotice, "info");
    }
  });

  const manual = document.querySelector("#manualNoteDetail");
  const look = document.querySelector("#lookNoteDetail");
  const audioSection = document.querySelector("#noteAudioSection");
  const audioPlayer = document.querySelector("#noteAudioPlayer");
  const audioLink = document.querySelector("#noteAudioLink");
  const audioMissing = document.querySelector("#noteAudioMissing");
  const fromCourse = new URLSearchParams(window.location.search).get("from") === "course";
  function text(value) { return typeof value === "string" ? value.trim() : ""; }
  function escape(value) {
    return String(value || "").replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
  }
  function renderAudio(note) {
    const audio = note.audio || {};
    const hasReference = Boolean(text(audio.relative_path) || text(note.audio_filename));
    const url = text(audio.url);
    const playable = Boolean(audio.exists && url);
    audioSection.hidden = !playable;
    audioMissing.hidden = !hasReference || playable;
    if (playable) {
      audioPlayer.src = url;
      audioLink.href = url;
      return;
    }
    audioPlayer.removeAttribute("src");
    audioPlayer.load();
    audioLink.removeAttribute("href");
  }
  function appendClassAnalysis(classAnalysis) {
    const target = document.querySelector("#lookAnalysis");
    const section = document.querySelector("#lookAnalysisSection");
    const topics = classAnalysisTopics(classAnalysis);
    if (topics.length) {
      target.replaceChildren();
      topics.forEach((topic) => {
        const item = document.createElement("article"); item.className = "class-analysis-topic";
        const heading = document.createElement("h3"); heading.className = "class-analysis-topic-title"; heading.textContent = topic.title;
        const overview = document.createElement("p"); overview.className = "class-analysis-topic-overview"; overview.textContent = topic.overview;
        item.append(heading, overview); target.append(item);
      });
      section.hidden = false;
      return;
    }
    const groups = classAnalysisGroups(classAnalysis);
    if (!groups.length) return;
    target.replaceChildren();
    groups.forEach((group) => {
      const block = document.createElement("section"); block.className = "class-analysis-group";
      if (group.label) {
        const heading = document.createElement("h3"); heading.className = "class-analysis-category"; heading.textContent = group.label;
        block.append(heading);
      }
      const list = document.createElement("ul"); list.className = "class-analysis-list";
      group.points.forEach((point) => { const item = document.createElement("li"); item.textContent = point; list.append(item); });
      block.append(list); target.append(block);
    });
    section.hidden = false;
  }
  function appendNotifications(notifications) {
    const target = document.querySelector("#lookNotices");
    document.querySelector("#lookNoticesSection").hidden = !renderLectureNotifications(target, notifications);
  }
  function renderSlides(note) {
    const slides = Array.isArray(note.slides) ? note.slides : [];
    if (!slides.length) return;
    const index = text(note.artifacts?.slides_index);
    const base = index ? index.replace(/index\.json$/, "") : "";
    slides.forEach((slide, position) => {
      const filename = text(slide.filename);
      if (!filename || !base) return;
      const image = document.createElement("img");
      image.loading = "lazy";
      image.alt = `第 ${position + 1} 张幻灯片`;
      image.src = `/outputs/${base.split("/").map(encodeURIComponent).join("/")}${encodeURIComponent(filename)}`;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "slide-thumbnail";
      button.setAttribute("aria-haspopup", "dialog");
      button.append(image);
      const previewPosition = slideGrid.childElementCount;
      button.addEventListener("click", () => {
        button.focus({ preventScroll: true });
        slidePreview.showModal();
        showSlide(previewPosition);
      });
      slideGrid.append(button);
    });
    if (slideGrid.childElementCount) {
      document.querySelector("#lookSlidesTitle").textContent = `幻灯片 · ${slideGrid.childElementCount} 张`;
      document.querySelector("#lookSlidesSection").hidden = false;
    }
  }

  const slideGrid = document.querySelector("#lookSlides");
  const slidePreview = document.querySelector("#lookSlidePreview");
  const previewStage = slidePreview.querySelector(".slide-preview__stage");
  const previewStatus = slidePreview.querySelector(".slide-preview__status");
  const previewCount = slidePreview.querySelector(".slide-preview__count");
  const previousSlide = slidePreview.querySelector(".slide-preview__previous");
  const nextSlide = slidePreview.querySelector(".slide-preview__next");
  const zoomIn = slidePreview.querySelector("[data-preview-zoom-in]");
  const zoomOut = slidePreview.querySelector("[data-preview-zoom-out]");
  const resetZoom = slidePreview.querySelector("[data-preview-reset]");
  const zoomLabel = slidePreview.querySelector(".slide-preview__zoom");
  const minZoom = 0.5;
  const maxZoom = 5;
  const zoomStep = 1.25;
  let activeSlide = 0;
  let previewImage = null;
  let zoom = 1;
  let panX = 0;
  let panY = 0;
  let drag = null;
  let draggedImage = false;
  let backdropPressed = false;

  function clamp(value, min, max) {
    return Math.min(max, Math.max(min, value));
  }

  function positionSlide() {
    const limitX = Math.max(0, (previewImage.offsetWidth * zoom - previewStage.clientWidth) / 2);
    const limitY = Math.max(0, (previewImage.offsetHeight * zoom - previewStage.clientHeight) / 2);
    panX = clamp(panX, -limitX, limitX);
    panY = clamp(panY, -limitY, limitY);
    previewImage.style.transform = `translate(${panX}px, ${panY}px) scale(${zoom})`;
  }

  function updateZoomControls() {
    const ready = previewImage && !previewImage.hidden;
    const percent = `${Math.round(zoom * 100)}%`;
    if (zoomLabel.value !== percent) zoomLabel.value = percent;
    zoomIn.setAttribute("aria-disabled", String(!ready || zoom >= maxZoom));
    zoomOut.setAttribute("aria-disabled", String(!ready || zoom <= minZoom));
    resetZoom.setAttribute("aria-disabled", String(!ready || zoom === 1));
    previewStage.classList.toggle("is-zoomed", zoom > 1);
  }

  function fitSlide() {
    if (!slidePreview.open || !previewImage || previewImage.hidden) return;
    const aspectRatio = previewImage.naturalWidth / previewImage.naturalHeight;
    previewImage.style.width = `${Math.min(previewStage.clientWidth, previewStage.clientHeight * aspectRatio)}px`;
    positionSlide();
  }

  function resetSlideView() {
    zoom = 1;
    panX = 0;
    panY = 0;
    if (previewImage && !previewImage.hidden) positionSlide();
    updateZoomControls();
  }

  function zoomSlide(value, point) {
    if (!previewImage || previewImage.hidden || drag) return;
    const nextZoom = Math.abs(value - 1) < 1e-6 ? 1 : clamp(value, minZoom, maxZoom);
    if (nextZoom === zoom) return;
    const stage = previewStage.getBoundingClientRect();
    const x = point ? point.clientX - stage.left - stage.width / 2 : 0;
    const y = point ? point.clientY - stage.top - stage.height / 2 : 0;
    const ratio = nextZoom / zoom;
    panX = x - (x - panX) * ratio;
    panY = y - (y - panY) * ratio;
    zoom = nextZoom;
    positionSlide();
    updateZoomControls();
  }

  function endSlideDrag() {
    drag = null;
    previewStage.classList.remove("is-dragging");
  }

  async function showSlide(position) {
    activeSlide = position;
    const total = slideGrid.childElementCount;
    const thumbnail = slideGrid.children[position].firstElementChild;
    previousSlide.setAttribute("aria-disabled", String(position === 0));
    nextSlide.setAttribute("aria-disabled", String(position === total - 1));
    previewCount.textContent = `${position + 1} / ${total}`;
    previewStatus.textContent = "正在加载图片…";
    previewStatus.hidden = false;

    endSlideDrag();
    draggedImage = false;
    previewImage?.remove();
    const image = new Image();
    image.className = "slide-preview__image";
    image.alt = `第 ${position + 1} 张幻灯片`;
    image.hidden = true;
    image.draggable = false;
    previewImage = image;
    resetSlideView();
    previewStage.append(image);
    image.src = thumbnail.getAttribute("src");
    try {
      await image.decode();
      if (image.isConnected && slidePreview.open) {
        image.hidden = false;
        previewStatus.hidden = true;
        fitSlide();
        updateZoomControls();
      }
    } catch {
      if (image.isConnected && slidePreview.open) previewStatus.textContent = "图片加载失败";
    }
  }

  function moveSlide(offset) {
    const position = activeSlide + offset;
    if (position >= 0 && position < slideGrid.childElementCount) showSlide(position);
  }

  previousSlide.addEventListener("click", () => moveSlide(-1));
  nextSlide.addEventListener("click", () => moveSlide(1));
  zoomIn.addEventListener("click", () => zoomSlide(zoom * zoomStep));
  zoomOut.addEventListener("click", () => zoomSlide(zoom / zoomStep));
  resetZoom.addEventListener("click", () => resetSlideView());
  new ResizeObserver(fitSlide).observe(previewStage);

  previewStage.addEventListener("wheel", (event) => {
    event.preventDefault();
    const delta = event.deltaY * (event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? previewStage.clientHeight : 1);
    zoomSlide(zoom * Math.exp(-delta * 0.002), event);
  }, { passive: false });
  previewStage.addEventListener("dblclick", (event) => {
    if (event.target !== previewImage || draggedImage) return;
    if (zoom > 1) resetSlideView();
    else zoomSlide(2, event);
  });
  previewStage.addEventListener("pointerdown", (event) => {
    if (event.target !== previewImage || !event.isPrimary || event.button !== 0) return;
    draggedImage = false;
    if (zoom <= 1) return;
    previewImage.setPointerCapture(event.pointerId);
    drag = { id: event.pointerId, x: event.clientX, y: event.clientY };
  });
  previewStage.addEventListener("pointermove", (event) => {
    if (drag?.id !== event.pointerId) return;
    const dx = event.clientX - drag.x;
    const dy = event.clientY - drag.y;
    if (!draggedImage && Math.hypot(dx, dy) < 4) return;
    draggedImage = true;
    previewStage.classList.add("is-dragging");
    panX += dx;
    panY += dy;
    drag.x = event.clientX;
    drag.y = event.clientY;
    positionSlide();
  });
  previewStage.addEventListener("lostpointercapture", (event) => {
    if (drag?.id === event.pointerId) endSlideDrag();
  });

  slidePreview.querySelector(".slide-preview__close").addEventListener("click", () => slidePreview.close());
  slidePreview.addEventListener("close", () => {
    if (slidePreview.open) return;
    endSlideDrag();
    previewImage?.remove();
    previewImage = null;
  });
  const isBackdrop = (target) => target === slidePreview || target === previewStage;
  slidePreview.addEventListener("pointerdown", (event) => {
    backdropPressed = event.isPrimary && event.button === 0 && isBackdrop(event.target);
  });
  slidePreview.addEventListener("click", (event) => {
    if (backdropPressed && isBackdrop(event.target)) slidePreview.close();
    backdropPressed = false;
  });
  document.addEventListener("keydown", (event) => {
    if (!slidePreview.open) return;
    if (event.key === "Escape") event.stopPropagation();
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    event.stopPropagation();
    moveSlide(event.key === "ArrowLeft" ? -1 : 1);
  }, { capture: true });

  const exportButton = document.querySelector("#lookExportButton");
  const exportState = document.querySelector("#lookExportState");
  exportButton.addEventListener("click", async () => {
    if (exportButton.disabled) return;
    exportButton.disabled = true;
    exportButton.textContent = "正在导出...";
    exportState.hidden = true;
    try {
      const response = await fetch(`/api/notes/${encodeURIComponent(noteId)}/export?format=zip`);
      if (!response.ok) {
        let body = null;
        try { body = await response.json(); } catch (error) { /* 非 JSON 错误使用状态提示。 */ }
        const fallback = {
          401: "请先登录后再导出课程资料。",
          403: "无权导出该课程资料。",
          409: "暂无有效的课程资料可导出。",
          410: "课程资料文件已丢失，请重新处理课程。",
          422: "课程资料文件不完整，请重新处理课程。",
        };
        const message = text(body?.message) || fallback[response.status] || "导出失败，请稍后重试。";
        if (response.status === 401) redirectToLogin(message);
        throw new Error(message);
      }
      const blob = await response.blob();
      const disposition = response.headers.get("Content-Disposition") || "";
      const encodedName = disposition.match(/filename\*=UTF-8''([^;]+)/i);
      const plainName = disposition.match(/filename="?([^";]+)"?/i);
      let filename = plainName?.[1] || "course-materials.zip";
      if (encodedName) {
        try { filename = decodeURIComponent(encodedName[1].replaceAll('"', "")); } catch (error) { /* 使用普通文件名。 */ }
      }
      downloadDetailBlob(blob, filename);
    } catch (error) {
      exportState.textContent = error.message || "导出失败，请稍后重试。";
      exportState.className = "message error";
      exportState.hidden = false;
    } finally {
      exportButton.disabled = false;
      exportButton.textContent = "导出";
    }
  });
  function downloadDetailBlob(blob, filename) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 0);
  }
  function renderManual(note) {
    manual.hidden = false;
    document.querySelector("#manualEditLink").href = `/edit?id=${encodeURIComponent(noteId)}`;
    document.querySelector("#manualNoteTitle").textContent = note.title || "未命名笔记";
    document.querySelector("#manualNoteContent").textContent = note.content || "暂无正文内容";
    document.querySelector("#manualNoteTags").innerHTML = (note.tags || []).map((tag) => `<span class="tag">${escape(tag)}</span>`).join("");
  }
  function renderLook(note) {
    look.hidden = false;
    const source = note.source || {};
    const analysis = note.analysis || {};
    document.querySelector("#lookNoteTitle").textContent = note.title || source.lecture_name || "课堂笔记";
    document.querySelector("#lookNoteMeta").textContent = [source.course_name, source.lecture_date].filter(Boolean).join(" · ");
    const origin = fromCourse && source.course_id ? "&from=course" : "";
    document.querySelector("#lookEditLink").href = `/edit?id=${encodeURIComponent(noteId)}${origin}`;
    if (origin) document.querySelector("#lookReturnLink").href = `/look/courses/${encodeURIComponent(source.course_id)}`;
    appendClassAnalysis(analysis.class_analysis); appendNotifications(analysis.notifications); renderMarkdown(note.content || note.notes_markdown); renderSlides(note);
  }
  async function reloadNote() {
    const note = await request(`/api/notes/${encodeURIComponent(noteId)}`);
    if (slidePreview.open) slidePreview.close();
    manual.hidden = true; look.hidden = true;
    for (const id of ["#lookAnalysis", "#lookNotices", "#lookSlides"]) document.querySelector(id)?.replaceChildren();
    for (const id of ["#lookAnalysisSection", "#lookNoticesSection", "#lookSlidesSection"]) { const section = document.querySelector(id); if (section) section.hidden = true; }
    renderAudio(note);
    if (note.source_type === "look") renderLook(note); else renderManual(note);
    currentNote = note; agentSelection = null; noteReady = true;
  }
  request(`/api/notes/${encodeURIComponent(noteId)}`).then((note) => {
    renderAudio(note);
    if (note.source_type === "look") renderLook(note); else renderManual(note);
    currentNote = note;
    noteReady = true;
    setState("");
  }).catch((error) => setState(error.message, "error"));
  window.addEventListener("agent-note-saved", (event) => {
    if (event.detail?.noteId === noteId) {
      agentSelection = null;
      reloadNote().then(() => setState("Agent 修改已保存，正文已更新。", "success")).catch(error => setState(error.message, "error"));
    }
  });
}());
