"use strict";

(() => {
  const {api, cleanUrl, send} = globalThis.wayline;
  const {sitePattern} = globalThis.velogetMedia;
  const popup = api.runtime.getURL("popup.html");
  const scriptId = "veloget-video-picker";
  const scripts = ["media.js", "players.js"];
  let changes = Promise.resolve();

  function update(task) {
    changes = changes.catch(() => {}).then(task);
    return changes;
  }

  async function savedSites() {
    const {videoPickerSites} = await api.storage.local.get("videoPickerSites");
    return Array.isArray(videoPickerSites) ? videoPickerSites.filter(pattern => sitePattern(pattern) === pattern) : [];
  }

  const granted = pattern => api.permissions.contains({origins: [pattern]});

  async function enabled(pattern) {
    return !!pattern && (await savedSites()).includes(pattern) && await granted(pattern);
  }

  async function register(sites) {
    const [existing] = await api.scripting.getRegisteredContentScripts({ids: [scriptId]});
    if (!sites.length) {
      if (existing) await api.scripting.unregisterContentScripts({ids: [scriptId]});
    } else {
      const script = {id: scriptId, matches: sites, allFrames: true, js: scripts,
        runAt: "document_idle", persistAcrossSessions: true};
      if (existing) await api.scripting.updateContentScripts([script]);
      else await api.scripting.registerContentScripts([script]);
    }
  }

  async function refreshOpenPages() {
    const tabs = await api.tabs.query({});
    await Promise.allSettled(tabs.map(tab => api.tabs.sendMessage(tab.id, {type: "veloget-video-refresh"})));
  }

  function reconcile() {
    return update(async () => {
      const sites = await savedSites();
      const permission = await Promise.all(sites.map(granted));
      const available = sites.filter((_, index) => permission[index]);
      if (available.length !== sites.length) {
        await api.storage.local.set({videoPickerSites: available});
        await refreshOpenPages();
      }
      await register(available);
    });
  }

  async function configure(message) {
    const [tab] = await api.tabs.query({active: true, currentWindow: true});
    const pattern = sitePattern(tab?.url);
    if (!pattern || tab.id !== message.tabId || pattern !== message.pattern) {
      throw new Error("Open the site where you want to change the video picker.");
    }
    return update(async () => {
      const sites = new Set(await savedSites());
      if (message.enabled) {
        if (!await granted(pattern)) throw new Error("Allow site access to enable the video picker.");
        sites.add(pattern);
        await register([...sites]);
        await api.storage.local.set({videoPickerSites: [...sites]});
        try {
          await api.scripting.executeScript({target: {tabId: tab.id, allFrames: true}, files: scripts});
          return {enabled: true};
        } catch {
          await api.scripting.executeScript({target: {tabId: tab.id}, files: scripts}).catch(() => {});
          return {enabled: true, refresh: true};
        }
      }
      sites.delete(pattern);
      await api.storage.local.set({videoPickerSites: [...sites]});
      await register([...sites]);
      if (!api.runtime.getManifest().host_permissions.includes(pattern)) {
        await api.permissions.remove({origins: [pattern]});
      }
      await refreshOpenPages();
      return {enabled: false};
    });
  }

  api.runtime.onInstalled.addListener(() => { reconcile().catch(() => {}); });
  api.runtime.onStartup?.addListener(() => { reconcile().catch(() => {}); });
  api.permissions.onRemoved?.addListener(removed => {
    if (removed.origins?.length) reconcile().catch(() => {});
  });

  api.runtime.onMessage.addListener((message, sender, respond) => {
    if (sender.id !== api.runtime.id) return false;
    let action;
    if (sender.url === popup) {
      if (message?.type === "veloget-video-state") action = async () => ({enabled: await enabled(message.pattern)});
      if (message?.type === "veloget-video-configure") action = () => configure(message);
    } else if (sender.tab && Number.isInteger(sender.frameId)) {
      const pattern = sitePattern(sender.url);
      if (message?.type === "veloget-video-active") action = async () => ({enabled: await enabled(pattern)});
      if (message?.type === "veloget-video-download") action = async () => {
        if (!await enabled(pattern)) throw new Error("Video picker access for this site has ended.");
        const url = cleanUrl(message.url);
        if (!url) throw new Error("Only direct HTTP and HTTPS video links can be sent.");
        const count = await send([url], sender.url);
        if (!count) throw new Error("VeloGet did not accept this video.");
        return {count};
      };
    }
    if (!action) return false;
    action().then(result => respond({ok: true, ...result}), error => respond({ok: false, error: error.message}));
    return true;
  });
})();
