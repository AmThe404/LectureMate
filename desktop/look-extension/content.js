(() => {
  const { LOOK_ORIGIN, replayPage, playerSnapshot, formatDuration } = globalThis.LectureMateLookMedia;
  const official = location.origin === LOOK_ORIGIN;
  let panel;
  if (official) {
    if (!replayPage(location.href, LOOK_ORIGIN)) return;
    chrome.runtime.onMessage.addListener((message, sender, respond) => {
      if (message.type === "read-player" && sender.id === chrome.runtime.id && !sender.tab) {
        respond(replayPage(location.href, LOOK_ORIGIN) ? playerSnapshot() : null);
      }
    });
    const container = document.createElement("aside");
    const root = container.attachShadow({ mode: "closed" });
    root.innerHTML = `
      <style>
        :host { position: fixed; left: 16px; bottom: 16px; z-index: 1000; width: min(340px, calc(100vw - 32px)); }
        section { padding: 12px 14px; border: 1px solid #ccd8e6; border-radius: 8px; background: #fff;
          color: #182532; box-shadow: 0 2px 12px #24374c30; font: 14px/1.5 system-ui, sans-serif; }
        p { margin: 4px 0 8px; } button { padding: 5px 10px; font: inherit; }
        [hidden] { display: none; }
      </style>
      <section aria-label="LectureMate Look 助手" hidden>
        <strong>LectureMate</strong>
        <p data-look-capture-status role="status"></p>
        <button type="button" data-look-capture-save>保存已获许可的 MP4…</button>
      </section>`;
    panel = root.querySelector("section");
    document.body.append(container);
  } else {
    panel = document.querySelector("[data-look-capture]");
  }
  if (!panel) return;

  const status = panel.querySelector("[data-look-capture-status]");
  const save = panel.querySelector("[data-look-capture-save]");
  const setup = panel.querySelector("[data-look-capture-setup]");
  let selecting = false;

  function render(result) {
    const ready = Boolean(result && !result.multiple);
    if (official) panel.hidden = !ready;
    if (setup) setup.hidden = true;
    save.hidden = !ready;
    save.disabled = selecting;
    let text = "扩展已连接。开始播放 Look 正式回放后，这里会显示识别结果。";
    if (ready) {
      const format = result.partial ? "HTTP 206" : "HTTP 200";
      text = `${result.title} · MP4 · ${formatDuration(result.duration)} · ${format} · ${result.requests} 次响应`;
    } else if (result?.multiple) {
      text = "当前有多个可保存的课次，请在对应的 Look 标签页选择保存。";
    }
    if (status.textContent !== text) status.textContent = text;
  }

  async function poll() {
    if (document.hidden || selecting) return;
    try {
      render(await chrome.runtime.sendMessage({ type: "summary" }));
    } catch {
      if (setup) setup.hidden = false;
      if (official) panel.hidden = true;
      save.hidden = true;
      status.textContent = "";
    }
  }

  save.addEventListener("click", async (event) => {
    if (!event.isTrusted || selecting) return;
    selecting = true;
    save.disabled = true;
    try {
      render(await chrome.runtime.sendMessage({ type: "open-save" }));
    } catch {
      status.textContent = "无法打开保存页，请刷新 Look 课次后重试。";
    } finally {
      selecting = false;
      save.disabled = false;
    }
  });
  document.addEventListener("visibilitychange", poll);
  setInterval(poll, 1500);
  poll();
})();
