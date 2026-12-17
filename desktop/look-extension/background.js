importScripts("media.js");

const { LOOK_ORIGIN, inspectMediaResponse, mediaUrl, mergeMediaResponse, parseUrl, replayPage } =
  globalThis.LectureMateLookMedia;
const store = chrome.storage.session;
let pending = Promise.resolve();

function writeState(update) {
  pending = pending.then(update).catch(() => {});
}

chrome.webRequest.onResponseStarted.addListener((details) => {
  if (details.tabId < 0 || details.frameId !== 0 || !details.documentId || details.initiator !== LOOK_ORIGIN) return;
  const media = inspectMediaResponse({
    ...details, resourceType: details.type,
  }, LOOK_ORIGIN);
  if (!media) return;

  writeState(async () => {
    const key = `replay:${details.tabId}`;
    const page = replayPage((await chrome.tabs.get(details.tabId)).url, LOOK_ORIGIN);
    if (!page) return;
    const old = (await store.get(key))[key];
    const sources = old?.documentId === details.documentId && old.page === page ? old.sources : {};
    sources[media.url] = mergeMediaResponse(sources[media.url], media);
    const urls = Object.keys(sources);
    if (urls.length > 8) delete sources[urls[0]];
    await store.set({ [key]: { documentId: details.documentId, page, sources } });
  });
}, { urls: [`https://${new URL(LOOK_ORIGIN).hostname}/*`], types: ["media"] }, ["responseHeaders"]);

chrome.tabs.onRemoved.addListener((tabId) => {
  writeState(() => store.remove([`replay:${tabId}`, `save:${tabId}`]));
});

async function currentReplay(tabId) {
  await pending;
  const key = `replay:${tabId}`;
  const capture = (await store.get(key))[key];
  if (!capture) return null;
  try {
    const tab = await chrome.tabs.get(tabId);
    const page = replayPage(tab.url, LOOK_ORIGIN);
    if (!page || page !== capture.page) return null;
    const player = await chrome.tabs.sendMessage(tabId, { type: "read-player" }, { documentId: capture.documentId });
    const candidate = capture.sources[mediaUrl(player?.url, LOOK_ORIGIN)];
    if (!candidate || candidate.conflict || !Number.isFinite(player.duration) || player.duration <= 0 ||
        page !== replayPage((await chrome.tabs.get(tabId)).url, LOOK_ORIGIN)) return null;
    return { ...candidate, duration: player.duration, title: player.title, page, tabId, documentId: capture.documentId };
  } catch {
    return null;
  }
}

function isAppPage(value) {
  const url = parseUrl(value);
  return url?.protocol === "http:" && ["localhost", "127.0.0.1"].includes(url.hostname) && url.pathname === "/look";
}

function summary(replay) {
  const { title, duration, partial, requests, total } = replay;
  return { title, duration, partial, requests, total };
}

async function handle(message, sender) {
  if (sender.id !== chrome.runtime.id || sender.frameId !== 0 || !sender.tab) return null;
  if (sender.url === chrome.runtime.getURL("save.html") && ["save-summary", "save-source"].includes(message.type)) {
    const key = `save:${sender.tab.id}`;
    const selected = (await store.get(key))[key];
    if (!selected) return null;
    const replay = await currentReplay(selected.tabId);
    if (!replay || replay.documentId !== selected.documentId || replay.page !== selected.page ||
        replay.url !== selected.url || replay.total !== selected.total) return null;
    return message.type === "save-source" ? { url: replay.url, total: replay.total } : summary(replay);
  }
  if (!["summary", "open-save"].includes(message.type)) return null;
  let replay;
  if (replayPage(sender.url, LOOK_ORIGIN)) {
    replay = await currentReplay(sender.tab.id);
    if (replay?.documentId !== sender.documentId) return null;
  } else if (isAppPage(sender.url)) {
    const tabs = await chrome.tabs.query({
      windowId: sender.tab.windowId, url: `https://${new URL(LOOK_ORIGIN).hostname}/livingroom*`,
    });
    const replays = (await Promise.all(tabs.map((tab) => currentReplay(tab.id)))).filter(Boolean);
    if (replays.length > 1) return { multiple: true };
    [replay] = replays;
  }
  if (!replay) return null;
  if (message.type === "open-save") {
    const tab = await chrome.tabs.create({ url: "about:blank", openerTabId: replay.tabId });
    try {
      await store.set({ [`save:${tab.id}`]: replay });
      await chrome.tabs.update(tab.id, { url: chrome.runtime.getURL("save.html") });
    } catch (error) {
      await chrome.tabs.remove(tab.id).catch(() => {});
      throw error;
    }
  }
  return summary(replay);
}

chrome.runtime.onMessage.addListener((message, sender, respond) => {
  handle(message, sender).then(respond, () => respond(null));
  return true;
});
