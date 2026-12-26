"use strict";

(() => {
  const {api, cleanUrl, settings} = globalThis.wayline;
  const storageKey = "browserOnly";
  const lifetime = 60_000;
  const eventWindow = 500;
  let queue = Promise.resolve();

  function update(action) {
    const task = queue.catch(() => {}).then(async () => {
      const now = Date.now();
      const data = (await api.storage.session.get(storageKey))[storageKey] || {};
      const valid = values => (values || []).filter(value => value.expires > now);
      const state = {armed: valid(data.armed), skipped: valid(data.skipped)};
      const result = action(state, now);
      await api.storage.session.set({[storageKey]: state});
      return result;
    });
    queue = task;
    return task;
  }

  function watchTrustedLinks() {
    if (globalThis.waylineBrowserOnlyListener) return;
    globalThis.waylineBrowserOnlyListener = true;
    const runtime = (globalThis.browser || globalThis.chrome).runtime;
    function report(event) {
      if (!event.isTrusted || (event.type === "click" && event.button !== 0) ||
          (event.type === "auxclick" && event.button !== 1)) return;
      const link = event.composedPath().find(node => node instanceof HTMLAnchorElement && node.href);
      if (link) runtime.sendMessage({type: "wayline-browser-only-click", url: link.href}).catch(() => {});
    }
    addEventListener("click", report, true);
    addEventListener("auxclick", report, true);
  }

  async function arm(tab) {
    const page = cleanUrl(tab?.url);
    if (!Number.isInteger(tab?.id) || tab.incognito || !page || !api.storage.session) {
      throw new Error("Open an HTTP(S) page in a regular browser tab first.");
    }
    const {automatic} = await settings();
    if (!automatic || !await api.permissions.contains({permissions: ["downloads"]})) {
      throw new Error("Enable automatic handoff before using the browser-only override.");
    }
    await api.scripting.executeScript({target: {tabId: tab.id}, func: watchTrustedLinks});
    await update((state, now) => {
      state.armed = state.armed.filter(entry => entry.tabId !== tab.id).slice(-15);
      state.armed.push({tabId: tab.id, page, since: now, expires: now + lifetime, clicks: []});
    });
  }

  function clicked(sender, value) {
    const url = cleanUrl(value);
    const page = cleanUrl(sender.url);
    if (!api.storage.session || !url || !page || sender.frameId !== 0 || sender.tab?.incognito) return;
    return update((state, now) => {
      const entry = state.armed.find(current => current.tabId === sender.tab?.id && current.page === page);
      if (entry) entry.clicks = [...entry.clicks.filter(click => now - click.at <= 15_000), {url, at: now}].slice(-12);
    });
  }

  async function bypass(item, settle = true) {
    if (!api.storage.session) return false;
    const early = await update(state => ({matching: state.skipped.some(entry => entry.id === item.id &&
      entry.startTime === item.startTime), armed: state.armed.length > 0}));
    if (early.matching || !early.armed) return early.matching;
    // A fast native download can be reported before the isolated click message.
    if (settle) await new Promise(resolve => setTimeout(resolve, eventWindow));
    const url = cleanUrl(item.url);
    const referrer = cleanUrl(item.referrer);
    const started = Date.parse(item.startTime);
    return update((state, now) => {
      if (state.skipped.some(entry => entry.id === item.id && entry.startTime === item.startTime)) return true;
      const possible = state.armed.filter(entry => started >= entry.since && entry.clicks.some(click =>
        click.url === url && Math.abs(started - click.at) <= 15_000 &&
        (!referrer || referrer === entry.page || referrer === `${new URL(entry.page).origin}/`)));
      if (!possible.length) return false;
      // If several armed tabs opened the same link, keep the native transfer and
      // leave their individual overrides intact until they can be attributed.
      if (possible.length === 1) state.armed = state.armed.filter(entry => entry !== possible[0]);
      state.skipped = state.skipped.slice(-63);
      state.skipped.push({id: item.id, startTime: item.startTime, expires: now + lifetime});
      return true;
    });
  }

  api.tabs?.onRemoved?.addListener(tabId => {
    if (api.storage.session) update(state => { state.armed = state.armed.filter(entry => entry.tabId !== tabId); }).catch(() => {});
  });

  globalThis.waylineOverride = {arm, clicked, bypass};
})();
