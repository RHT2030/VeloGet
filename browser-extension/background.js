"use strict";

// Firefox's event page loads these scripts in the manifest's order.
if (typeof importScripts === "function") {
  importScripts("shared.js", "override.js", "takeover.js", "media.js", "media-background.js");
}
const {api, autoPair, cleanUrl, send, settings, textLinks} = globalThis.wayline;
const override = globalThis.waylineOverride;
const reviewPrefix = "wayline-review:";

api.runtime.onInstalled.addListener(async () => {
  await api.contextMenus.removeAll();
  api.contextMenus.create({
    id: "wayline-send",
    title: "Download with VeloGet",
    contexts: ["link", "video", "audio", "image", "selection"],
    documentUrlPatterns: ["http://*/*", "https://*/*"]
  });
  if (api.storage.local.setAccessLevel) {
    await api.storage.local.setAccessLevel({accessLevel: "TRUSTED_CONTEXTS"});
  }
  await autoPair().catch(() => {});
});

api.runtime.onStartup?.addListener(() => {
  autoPair().catch(() => {});
});

settings().then(cfg => {
  if (!cfg.token) autoPair(cfg).catch(() => {});
}).catch(() => {});

async function notice(text, failed = false) {
  await api.storage.local.set({lastNotice: text});
  await api.action.setBadgeBackgroundColor({color: failed ? "#b84a3b" : "#296e5a"});
  await api.action.setBadgeText({text: failed ? "!" : "OK"});
  await api.action.setTitle({title: text});
}

async function reviewSelection(info) {
  if (!cleanUrl(info.frameUrl || info.pageUrl)) throw new Error("Select text on an HTTP(S) page first.");
  const urls = textLinks(info.selectionText);
  if (!urls.length) throw new Error("No direct HTTP(S) links found in the selected text.");
  const all = await api.storage.session.get(null);
  const stale = Object.keys(all).filter(key => key.startsWith(reviewPrefix))
    .sort((a, b) => all[b].created - all[a].created)
    .filter((key, index) => index >= 15 || Date.now() - all[key].created > 10 * 60_000);
  if (stale.length) await api.storage.session.remove(stale);
  const id = crypto.randomUUID();
  const key = reviewPrefix + id;
  await api.storage.session.set({[key]: {urls, created: Date.now()}});
  try {
    await api.tabs.create({url: `${api.runtime.getURL("popup.html")}#review=${id}`});
  } catch (error) {
    await api.storage.session.remove(key);
    throw error;
  }
}

api.contextMenus.onClicked.addListener(async info => {
  try {
    if (info.menuItemId !== "wayline-send") return;
    const link = info.linkUrl || info.srcUrl;
    const magnet = (link || info.selectionText || "").trim();
    if (/^magnet:/i.test(magnet)) {
      if (!/^magnet:\?/i.test(magnet) || magnet.length > 16384 || /[\r\n"]/.test(magnet) ||
          !new URL(magnet).searchParams.getAll("xt").some(value =>
            /^urn:(?:btih:(?:[a-f0-9]{40}|[a-z2-7]{32})|btmh:1220[a-f0-9]{64})$/i.test(value))) {
        throw new Error("Choose one valid BitTorrent magnet link.");
      }
      await globalThis.wayline.request("/v1/magnet", {magnet}, await settings());
      return await notice("Review this magnet link in VeloGet.");
    }
    if (!link && info.selectionText) return await reviewSelection(info);
    const url = cleanUrl(link || "");
    if (!url) throw new Error("This source is not a direct HTTP(S) link. Open VeloGet to find public file links.");
    const count = await send([url], info.frameUrl || info.pageUrl || "");
    await notice(`Sent ${count} link to VeloGet.`);
  } catch (error) { await notice(error.message || "Could not send this link.", true); }
});

const activeTab = async () => (await api.tabs.query({active: true, currentWindow: true}))[0];

api.commands?.onCommand.addListener((command, tab) => {
  if (command !== "wayline-browser-only") return;
  (async () => {
    await override.arm(tab || await activeTab());
    await notice("The next eligible link download from this tab stays in the browser for one minute.");
  })().catch(error => notice(error.message || "Could not arm the browser-only override.", true).catch(() => {}));
});

api.runtime.onMessage.addListener((message, sender, respond) => {
  if (message?.type === "wayline-browser-only-click" && sender.id === api.runtime.id && sender.tab) {
    override.clicked(sender, message.url)?.catch(() => {});
    return false;
  }
  const popup = api.runtime.getURL("popup.html");
  const review = sender.url?.startsWith(`${popup}#review=`) && sender.frameId === 0;
  if (sender.id !== api.runtime.id || (!review && (sender.url !== popup || (sender.tab && sender.frameId !== 0)))) return false;
  if (!review && message?.type === "wayline-pair") {
    settings().then(cfg => autoPair(message.port ? {port: message.port, force: true} : cfg))
      .then(paired => respond({ok: Boolean(paired?.token), token: paired?.token || ""}),
            () => respond({ok: false}));
    return true;
  }
  if (!review && message?.type === "wayline-browser-only") {
    activeTab().then(override.arm).then(() => respond({ok: true}), error => respond({ok: false, error: error.message}));
    return true;
  }
  if (!review && message?.type === "wayline-stop-automatic" && globalThis.stopWaylineTakeovers) {
    globalThis.stopWaylineTakeovers().then(
      pending => respond({ok: true, pending}),
      () => respond({ok: false})
    );
    return true;
  }
  if (message?.type !== "wayline-send") return false;
  send(message.urls, message.pageUrl || "").then(
    count => respond({ok: true, count}),
    error => respond({ok: false, error: error.message || "Could not send these links."})
  );
  return true;
});
