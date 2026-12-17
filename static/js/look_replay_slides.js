(() => {
  const replay = document.querySelector("#lookReplay");
  const video = document.querySelector("#lookReplayVideo");
  const status = document.querySelector("#lookReplaySlideStatus");
  const stage = document.querySelector("#lookReplaySlideStage");
  const frame = document.querySelector("#lookReplaySlide");
  const caption = document.querySelector("#lookReplaySlideCaption");
  const mode = document.querySelector("#lookReplaySlideMode");
  const resume = document.querySelector("#lookReplaySlideResume");
  const pager = document.querySelector("#lookReplaySlidePager");
  const previous = document.querySelector("#lookReplaySlidePrevious");
  const next = document.querySelector("#lookReplaySlideNext");
  const page = document.querySelector("#lookReplaySlidePage");
  // Search-sourced replays have no LectureMate slides; the section is not rendered.
  if (!replay || !replay.dataset.slidesUrl || !status || !stage || !frame || !pager || !previous || !next || !page) return;
  let request;
  let state = "loading";
  let slides = [];
  let timedSlides = [];
  let selected;
  let manualIndex = null;

  function display(message, slide = null) {
    const index = slide ? slide.sequence - 1 : -1;
    pager.hidden = !slides.length;
    resume.hidden = state !== "ready" || manualIndex === null;
    mode.hidden = pager.hidden || !resume.hidden;
    mode.textContent = manualIndex === null ? "跟随视频 ✓" : "手动浏览";
    previous.disabled = index <= 0;
    next.disabled = index >= slides.length - 1;
    page.textContent = (slide ? index + 1 : "—") + " / " + slides.length;

    if (slide && selected === slide) return;
    if (status.textContent !== message) status.textContent = message;
    status.hidden = !message;
    if (selected === slide) return;
    selected = slide;
    stage.dataset.hasSlide = String(Boolean(slide));
    frame.hidden = true;
    frame.replaceChildren(caption);
    if (!slide) return;
    const image = document.createElement("img");
    image.alt = "课件快照 " + slide.sequence;
    caption.textContent = Number.isFinite(slide.time)
      ? image.alt + " · " + notificationTimeLabel(slide.time)
      : image.alt;
    image.addEventListener("load", () => {
      if (frame.firstElementChild !== image) return;
      status.hidden = true;
      frame.hidden = false;
    });
    image.addEventListener("error", () => {
      if (frame.firstElementChild !== image) return;
      status.textContent = "这张课件暂时无法加载。";
      status.hidden = false;
    });
    frame.prepend(image);
    image.src = slide.url;
  }

  function update() {
    if (state === "loading") return display("正在读取课件…");
    if (state === "error") return display("课件暂时无法读取。");
    if (state === "empty") return display("这节课没有已发布的课件快照。");
    if (manualIndex !== null) return display("正在加载课件…", slides[manualIndex]);
    if (!video.hasAttribute("src") || video.readyState < 1) return display("等待视频时间…");
    if (!Number.isFinite(video.duration) || video.duration <= 0 || !timedSlides.length ||
        timedSlides[0].time > video.duration) {
      return display("课件时间无法可靠对齐。");
    }
    const time = Math.min(video.currentTime, video.duration);
    let left = 0;
    let right = timedSlides.length;
    while (left < right) {
      const middle = Math.floor((left + right) / 2);
      if (timedSlides[middle].time <= time) left = middle + 1;
      else right = middle;
    }
    const slide = timedSlides[left - 1];
    if (!slide) return display("课件尚未出现。");
    display("正在加载课件…", slide);
  }

  function turnPage(offset) {
    const index = (selected ? selected.sequence - 1 : -1) + offset;
    if (index < 0 || index >= slides.length) return;
    manualIndex = index;
    update();
  }

  async function loadSlides() {
    request?.abort();
    const controller = new AbortController();
    request = controller;
    state = "loading";
    slides = [];
    manualIndex = null;
    update();
    const timer = window.setTimeout(() => controller.abort(), 90000);
    try {
      const response = await fetch(replay.dataset.slidesUrl, { signal: controller.signal, cache: "no-store" });
      const result = await response.json();
      if (request !== controller) return;
      if (!response.ok || !result.success || !Array.isArray(result.data.slides)) throw new Error("slide request failed");
      state = result.data.state;
      slides = result.data.slides;
      timedSlides = slides.filter((slide) => Number.isFinite(slide.time)).sort((a, b) => a.time - b.time);
      if (state === "untimed") manualIndex = 0;
    } catch {
      if (request !== controller) return;
      state = "error";
    } finally {
      window.clearTimeout(timer);
      if (request === controller) {
        request = null;
        update();
      }
    }
  }

  previous.addEventListener("click", () => turnPage(-1));
  next.addEventListener("click", () => turnPage(1));
  resume.addEventListener("click", () => {
    manualIndex = null;
    update();
    mode.focus();
  });

  for (const event of ["loadedmetadata", "durationchange", "timeupdate", "seeking", "seeked", "emptied"]) {
    video.addEventListener(event, () => {
      if (manualIndex === null) update();
    });
  }
  window.addEventListener("pagehide", () => {
    request?.abort();
    request = null;
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) loadSlides();
  });
  loadSlides();
})();
