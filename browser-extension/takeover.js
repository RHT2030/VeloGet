"use strict";

(() => {
  const {
    api, autoPair, cleanUrl, exclusionMatch, filenameSuffix, defaultSuffixes, subtitleSuffixes,
    diskAndInstallerSuffixes, unsafeSuffixes, suffixRule, request, settings, recordDiagnostic,
  } = globalThis.wayline;
  const firefox = Boolean(api.runtime.getManifest().browser_specific_settings?.gecko);
  const {bypass} = globalThis.waylineOverride;
  const prefix = "wayline-takeover:";
  const access = {permissions: ["downloads"]};
  // Leave new downloads with browser warnings or pending scans in the browser.
  // An already claimed transfer has its own reconciliation rules below.
  const eligibleAtStart = new Set(["safe", "accepted", "deepScannedSafe", "allowlistedByPolicy"]);
  const allowedDanger = new Set([
    "safe", "accepted", "file",
    "asyncScanning", "deepScannedSafe", "allowlistedByPolicy", "promptForScanning",
  ]);
  const candidateAge = 60_000;
  const maximumWait = 10 * 60_000;
  const work = new Map();
  const tried = new Map();
  const timers = new Map();
  const discoveryTimers = new Map();
  const pendingSuggests = new Map();
  const pendingFilenames = new Map();
  let registered;
  let stopping = false;

  function releaseSuggest(id) {
    const suggest = pendingSuggests.get(id);
    if (!suggest) return;
    pendingSuggests.delete(id);
    try { suggest(); } catch {}
  }

  const key = id => `${prefix}${id}`;
  const pending = async id => (await api.storage.local.get(key(id)))[key(id)];
  const save = (id, track) => api.storage.local.set({[key(id)]: track});
  const desktop = (payload, config) => request("/v1/takeover", payload, config, payload.op === "prepare" ? 7500 : 4000);
  const operate = (op, track, config) => desktop({op, receipt: track.receipt,
    ...(track.exclusive ? {mode: "exclusive"} : {})}, config);
  const bestEffort = (op, track, config) => operate(op, track, config).catch(() => {});

  function serial(id, action) {
    const task = (work.get(id) || Promise.resolve()).catch(() => {}).then(action);
    work.set(id, task);
    const done = () => { if (work.get(id) === task) work.delete(id); };
    task.then(done, done);
    return task;
  }

  async function entries() {
    return Object.keys(await api.storage.local.get(null))
      .filter(name => name.startsWith(prefix))
      .map(name => Number(name.slice(prefix.length)));
  }

  async function browserItem(id, track, hint = null) {
    const [found] = await api.downloads.search({id});
    let item = found;
    if (item && (hint?.id === item.id && hint?.startTime === item.startTime || pendingFilenames.has(id) || track?.filename)) {
      const sameHint = hint && hint.id === item.id && hint.startTime === item.startTime;
      item = {
        ...item,
        filename: pendingFilenames.get(id) || (sameHint ? hint.filename : "") || item.filename || track?.filename || "",
        finalUrl: item.finalUrl || (sameHint ? hint.finalUrl : "") || "",
        mime: item.mime || (sameHint ? hint.mime : "") || "",
        totalBytes: Number.isSafeInteger(item.totalBytes) && item.totalBytes > 0 ? item.totalBytes : (sameHint ? hint.totalBytes : item.totalBytes),
        danger: item.danger || (sameHint ? hint.danger : "") || "",
      };
    } else if (!item && hint && hint.id === id) {
      item = hint;
    }
    if (!firefox || !track || item?.startTime === track.startTime) return item;
    // Firefox may assign different download IDs when restoring its history.
    const matches = (await api.downloads.search({paused: true}))
      .filter(current => current.startTime === track.startTime &&
        (track.bytes === null || current.totalBytes === track.bytes));
    return matches.length === 1 ? matches[0] : undefined;
  }

  function excluded(item, config) {
    return [item?.url, item?.finalUrl, item?.referrer].some(url => exclusionMatch(url, config));
  }

  const basename = item => item?.filename?.split(/[\\/]/).pop();

  function leafSuffix(filename) {
    if (typeof filename !== "string") return "";
    const lower = filename.toLowerCase();
    const dot = lower.lastIndexOf(".");
    return dot >= 0 ? lower.slice(dot + 1) : "";
  }

  function isBlockedSuffix(filename) {
    const leaf = leafSuffix(filename);
    return Boolean(leaf) && unsafeSuffixes.has(leaf);
  }

  function driveDownload(value) {
    const cleaned = cleanUrl(value);
    if (!cleaned) return false;
    const url = new URL(cleaned);
    return ((url.hostname === "drive.google.com" || url.hostname === "docs.google.com") &&
      /^\/(?:uc|download)(?:\/|$)/.test(url.pathname)) ||
      (url.hostname === "drive.usercontent.google.com" && /^\/download(?:\/|$)/.test(url.pathname)) ||
      ((url.hostname === "googleusercontent.com" || url.hostname.endsWith(".googleusercontent.com")) &&
        /^\/docs\/securesc\//.test(url.pathname));
  }

  function driveBlob(value) {
    try {
      const url = new URL(value);
      return url.protocol === "blob:" && ["https://drive.google.com", "https://docs.google.com",
        "https://drive.usercontent.google.com"].includes(url.origin);
    } catch { return false; }
  }

  function captureSuffix(item, config) {
    const name = basename(item);
    if (!name || isBlockedSuffix(name)) return null;
    const matched = filenameSuffix(name, config.captureSuffixes);
    if (firefox && matched === "bin") return null;
    if (matched) return matched;
    if (config.captureAll) {
      const leaf = suffixRule(leafSuffix(name));
      if (firefox && leaf === "bin") return null;
      return leaf || "";
    }
    return null;
  }

  function candidate(item, config) {
    const start = Date.parse(item?.startTime);
    if (!Number.isFinite(start) || start < Math.max(Date.now() - candidateAge, config.automaticSince) ||
        item.incognito || item.byExtensionId || item.state !== "in_progress" || item.paused || item.error ||
        (firefox && (item.bytesReceived <= 0 || (item.cookieStoreId && item.cookieStoreId !== "firefox-default"))) ||
        !eligibleAtStart.has(item.danger) || !item.filename || excluded(item, config) ||
        /^(?:text\/html|application\/xhtml\+xml)\b/i.test(item.mime || "")) return null;
    const hasBytes = Number.isSafeInteger(item.totalBytes) && item.totalBytes > 0;
    if (firefox && hasBytes && item.bytesReceived >= item.totalBytes) return null;
    const url = cleanUrl(item.finalUrl || item.url) || cleanUrl(item.url) ||
      (driveBlob(item.finalUrl) ? item.finalUrl : driveBlob(item.url) ? item.url : null);
    if (!url) return null;
    const filename = basename(item);
    if (!filename || [...filename].length > 180 || /[<>:"|?*\x00-\x1f\x7f]/.test(filename) ||
        /\.m3u8?$/i.test(filename) || /\.m3u8?$/i.test(new URL(url).pathname)) return null;
    const suffix = captureSuffix(item, config);
    if (suffix === null) return null;
    const referer = cleanUrl(item.referrer || "");
    const userAgent = globalThis.navigator?.userAgent || "";
    const forceConfirm = Boolean(config.confirmAutomatic || driveDownload(item.url) || driveDownload(url) ||
      (suffix && diskAndInstallerSuffixes.has(suffix)));
    return {
      url,
      filename,
      bytes: hasBytes ? item.totalBytes : null,
      ...(config.captureAll ? {captureAll: true} : {}),
      ...(suffix && !defaultSuffixes.includes(suffix) ? {customSuffix: suffix} : {}),
      ...(forceConfirm ? {confirm: true} : {}),
      ...(referer ? {referer} : {}),
      ...(userAgent ? {userAgent} : {}),
      _suffix: suffix,
      _browserOnly: driveBlob(url),
    };
  }

  function ownsPause(item, track) {
    return item?.startTime === track.startTime && item.paused === true && item.canResume === true;
  }

  function canFinish(item, track, config) {
    return ownsPause(item, track) && allowedDanger.has(item.danger) &&
      (track.bytes === null || item.totalBytes === track.bytes) &&
      !excluded(item, config) && captureSuffix(item, config) !== null;
  }

  async function collectCookies(url, item, config) {
    if (!config.includeCookies || !api.cookies?.getAll) return "";
    try {
      const list = await api.cookies.getAll({
        url,
        ...(item.cookieStoreId ? {storeId: item.cookieStoreId} : {}),
      });
      if (!Array.isArray(list) || !list.length) return "";
      const joined = list.map(c => `${c.name}=${c.value}`).join("; ");
      return joined.length <= 16_000 && !/[\r\n\x00-\x1f\x7f]/.test(joined) ? joined : "";
    } catch {
      return "";
    }
  }

  async function arm(id) {
    await api.alarms.create(key(id), {periodInMinutes: 0.5});
  }

  function pollSoon(id, fast = false) {
    if (timers.has(id)) return;
    timers.set(id, setTimeout(() => {
      timers.delete(id);
      run(id);
    }, fast ? 60 : 800));
  }

  async function discardInBrowser(id, track, config, state) {
    track.phase = "cancelling";
    await save(id, track);
    let stopped = false;
    let item = null;
    try {
      item = api.downloads ? await browserItem(id, track) : null;
      if (!item || item.startTime !== track.startTime) {
        stopped = true;
      } else if (item.state === "in_progress") {
        try {
          await api.downloads.cancel(item.id);
          stopped = true;
        } catch {}
        releaseSuggest(id);
        const after = await browserItem(id, track).catch(() => null);
        if (after && after.startTime === track.startTime && after.state === "in_progress") {
          try {
            await api.downloads.cancel(after.id);
            const retryCheck = await browserItem(id, track).catch(() => null);
            stopped = !retryCheck || retryCheck.state !== "in_progress";
          } catch {
            stopped = false;
          }
        } else if (after && after.startTime === track.startTime && after.state === "complete") {
          await release(id, track, config);
          return;
        } else {
          stopped = true;
        }
      } else if (item.state === "complete") {
        await release(id, track, config);
        return;
      } else {
        releaseSuggest(id);
        stopped = true;
      }
      if (stopped && item && api.downloads?.erase) {
        await api.downloads.erase({id: item.id}).catch(() => {});
      }
    } catch {}
    if (!stopped && state === "claimed") {
      await recordDiagnostic({
        filename: track.filename || "download",
        url: "",
        outcome: "skipped",
        reason: "Browser could not cancel — kept in browser",
      });
      await release(id, track, config);
      return;
    }
    await recordDiagnostic({
      filename: track.filename || "download",
      url: "",
      outcome: state === "cancelled" ? "skipped" : "captured",
      reason: state === "cancelled" ? "Cancelled in VeloGet (stopped in browser)" : "Claimed by VeloGet",
    });
    await forget(id);
    await bestEffort("ack", track, config);
  }

  async function forget(id) {
    clearTimeout(timers.get(id));
    timers.delete(id);
    releaseSuggest(id);
    pendingFilenames.delete(id);
    await api.storage.local.remove(key(id));
    await api.alarms.clear(key(id));
  }

  async function release(id, track, config) {
    // Persist the decision so recovery can never cancel after a fallback starts.
    if (track.phase !== "releasing") {
      track.phase = "releasing";
      await save(id, track);
    }
    releaseSuggest(id);
    if (track.exclusive) {
      let released = false;
      try {
        if (api.downloads) {
          const item = await browserItem(id, track);
          if (ownsPause(item, track)) await api.downloads.resume(item.id);
          released = true;
        }
        const reply = track.receipt ? await operate("abandon", track, config) : {state: "closed"};
        if (released && ["closed", "missing"].includes(reply.state)) {
          await forget(id);
          return;
        }
      } catch {}
      pollSoon(id);
      return;
    }
    const abandon = track.receipt ? bestEffort("abandon", track, config) : Promise.resolve();
    try {
      if (!api.downloads) {
        await api.alarms.clear(key(id));
        return;
      }
      const item = await browserItem(id, track);
      if (ownsPause(item, track)) {
        if (firefox) {
          api.downloads.resume(item.id).catch(() => {});
          pollSoon(id);
          return;
        }
        await api.downloads.resume(item.id);
      }
      await forget(id);
    } catch {
      // A failed resume is retried by the alarm. It may need restored permission.
    } finally { await abandon; }
  }

  async function activate(id, track, config) {
    try {
      const reply = await operate("activate", track, config);
      if (reply.state === "active") {
        try {
          const item = api.downloads && await browserItem(id, track);
          if (cancelledByBrowser(item, track)) await api.downloads.erase({id: item.id});
        } catch {}
        await forget(id);
        await bestEffort("ack", track, config);
        return;
      }
    } catch {}
    pollSoon(id);
  }

  function cancelledByBrowser(item, track) {
    // Chrome can keep the paused flag on a cancelled download.
    return item?.startTime === track.startTime && item.state === "interrupted" &&
      item.error === "USER_CANCELED" && item.canResume === false;
  }

  async function reconcileExclusive(id, track, config) {
    if (track.phase === "owned") return await activate(id, track, config);
    if (track.phase === "releasing" || track.phase === "pausing" || track.phase === "preparing") {
      return await release(id, track, config);
    }
    if (!api.downloads) {
      pollSoon(id);
      return;
    }

    let item;
    try {
      item = await browserItem(id, track);
      if (track.phase === "cancelling" && cancelledByBrowser(item, track)) {
        track.phase = "owned";
        await save(id, track);
        return await activate(id, track, config);
      }
    } catch {
      pollSoon(id);
      return;
    }
    const hardAbort = stopping || !config.automatic || !await api.permissions.contains(access) ||
      Date.now() >= track.deadline || !item || item.startTime !== track.startTime ||
      excluded(item, config) || !allowedDanger.has(item.danger) || captureSuffix(item, config) === null;
    if (hardAbort || (track.phase === "committing" && !canFinish(item, track, config))) {
      return await release(id, track, config);
    }

    let reply;
    try {
      reply = await operate(track.phase === "committing" ? "commit" : "status", track, config);
    } catch {
      return await release(id, track, config);
    }
    if (reply.state === "queued") {
      track.phase = "queued";
      await save(id, track);
      pollSoon(id, pendingSuggests.has(id) || true);
      return;
    }
    if (reply.state === "claimed" || reply.state === "cancelled") {
      await discardInBrowser(id, track, config, reply.state);
      return;
    }
    if (reply.state !== "ready") return await release(id, track, config);

    const currentConfig = await settings();
    item = await browserItem(id, track);
    if (stopping || !currentConfig.automatic || !await api.permissions.contains(access) || !canFinish(item, track, currentConfig)) {
      return await release(id, track, config);
    }
    track.phase = "cancelling";
    await save(id, track);
    let cancelled = false;
    try {
      await api.downloads.cancel(item.id);
      cancelled = true;
    } catch {}
    releaseSuggest(id);
    item = await browserItem(id, track);
    if (cancelledByBrowser(item, track) || (cancelled && item?.startTime === track.startTime &&
        item.state === "interrupted" && item.canResume === false && !item.error)) {
      track.phase = "owned";
      await save(id, track);
      await activate(id, track, config);
    } else if (!cancelled || item?.state === "complete" || item?.startTime !== track.startTime) {
      await release(id, track, config);
    } else {
      pollSoon(id);
    }
  }

  async function reconcile(id, track, config) {
    if (track.phase === "browser-choice") {
      if (stopping || !config.automatic || Date.now() >= track.deadline || !await api.permissions.contains(access)) {
        await release(id, track, config);
      }
      return;
    }
    if (track.exclusive) return await reconcileExclusive(id, track, config);
    let complete = false;
    try {
      if (stopping || !config.automatic || !await api.permissions.contains(access) || track.phase === "releasing" || track.phase === "pausing" ||
          Date.now() >= track.deadline || !api.downloads) return;
      let item = await browserItem(id, track);
      if (!canFinish(item, track, config)) return;
      const reply = await operate(track.phase === "committing" ? "commit" : "status", track, config);
      if (reply.state === "queued") {
        if (track.phase === "committing") {
          track.phase = "queued";
          await save(id, track);
        }
        pollSoon(id);
        complete = true;
      } else if (reply.state === "claimed" || reply.state === "cancelled") {
        await discardInBrowser(id, track, config, reply.state);
        complete = true;
      } else if ((reply.state === "complete" && (track.bytes === null || reply.bytes === track.bytes) || reply.state === "later") && !stopping) {
        item = await browserItem(id, track);
        const currentConfig = await settings();
        if (stopping || !currentConfig.automatic || !await api.permissions.contains(access) || !canFinish(item, track, currentConfig)) return;
        await api.downloads.cancel(item.id);
        if (api.downloads.erase) await api.downloads.erase({id: item.id}).catch(() => {});
        await forget(id);
        complete = true;
        await bestEffort("ack", track, config);
      }
    } catch {
      // Resume whenever the bridge or browser cannot confirm the handoff.
    } finally {
      if (!complete) await release(id, track, config);
    }
  }

  async function browserChoice(id, track) {
    track.phase = "browser-choice";
    track.browserPrompt = crypto.randomUUID();
    track.deadline = Date.now() + 2 * 60_000;
    await save(id, track);
    const tab = await api.tabs.create({url: `${api.runtime.getURL("fallback.html")}#${id}/${track.browserPrompt}`});
    if (Number.isInteger(tab?.id)) {
      track.promptTab = tab.id;
      await save(id, track);
    }
  }

  api.runtime.onMessage.addListener((message, sender, respond) => {
    if (sender.id !== api.runtime.id || sender.url?.split("#")[0] !== api.runtime.getURL("fallback.html") ||
        sender.frameId !== 0 || message?.type !== "wayline-browser-choice" || !Number.isInteger(message.id)) return false;
    serial(message.id, async () => {
      const track = await pending(message.id);
      if (track?.phase !== "browser-choice" || track.browserPrompt !== message.prompt) return {ok: false};
      if (message.choice === "info") return {ok: true, filename: track.filename};
      const config = await settings();
      if (message.choice === "browser") await release(message.id, track, config);
      else if (message.choice === "cancel") {
        const item = await browserItem(message.id, track);
        if (ownsPause(item, track)) await api.downloads.cancel(item.id);
        else if (item?.state !== "complete") return {ok: false};
        await forget(message.id);
        if (track.receipt) await bestEffort("abandon", track, config);
      } else return {ok: false};
      return {ok: true};
    }).then(respond, () => respond({ok: false}));
    return true;
  });

  api.tabs?.onRemoved?.addListener(tabId => {
    entries().then(ids => Promise.all(ids.map(id => serial(id, async () => {
      const track = await pending(id);
      if (track?.phase === "browser-choice" && track.promptTab === tabId) await release(id, track, await settings());
    })))).catch(() => {});
  });

  async function tryTakeover(id, config, hint = null) {
    if (stopping || !config.automatic || !await api.permissions.contains(access)) return;
    if (!config.token) {
      config = await autoPair(config) || config;
      if (!config.automatic || !config.token) return;
    }
    const now = Date.now();
    for (const [previous, expires] of tried) if (expires <= now) tried.delete(previous);
    if (tried.has(id) || tried.size >= 64 || work.size > 8) return;
    const initial = await browserItem(id, null, hint);
    const parsed = candidate(initial, config);
    if (!parsed) {
      const age = now - Date.parse(initial?.startTime);
      const waitingForMetadata = !initial?.filename || !initial?.danger || (firefox && initial?.bytesReceived <= 0);
      if (waitingForMetadata && initial?.state === "in_progress" && !initial.incognito && !initial.byExtensionId &&
          !excluded(initial, config) && age < 10_000 && !discoveryTimers.has(id) && discoveryTimers.size < 24) {
        discoveryTimers.set(id, setTimeout(() => {
          discoveryTimers.delete(id);
          run(id, true);
        }, 500));
      }
      return;
    }
    const {_suffix: suffix, _browserOnly: browserOnly, ...payload} = parsed;
    tried.set(id, now + candidateAge);
    if (await bypass(initial)) {
      await recordDiagnostic({filename: payload.filename, url: payload.url, outcome: "skipped", reason: "Browser-only override"});
      return;
    }

    const exclusive = !firefox;
    // Even tiny archives can finish during the bridge roundtrip. Persist recovery
    // first, then pause every Chromium candidate before contacting the desktop.
    const preemptivePause = exclusive || browserOnly;
    pendingFilenames.set(id, payload.filename);
    let track = null;
    let recorded = false;
    try {
      if (preemptivePause) {
        track = {
          receipt: "", startTime: initial.startTime, bytes: payload.bytes,
          filename: payload.filename,
          deadline: now + maximumWait, phase: "preparing",
          ...(payload.confirm ? {confirm: true} : {}), exclusive: true,
        };
        await Promise.all([arm(id), save(id, track)]);
        recorded = true;
        await api.downloads.pause(id);
      }

      if (browserOnly) {
        await browserChoice(id, track);
        return;
      }

      const cookies = await collectCookies(payload.url, initial, config);
      if (cookies) payload.cookies = cookies;

      const prepared = await desktop({op: "prepare", ...payload, ...(exclusive ? {mode: "exclusive"} : {})}, config);
      if (!/^[0-9a-f]{32}$/.test(prepared.receipt) || (exclusive && prepared.mode !== "exclusive")) {
        await recordDiagnostic({filename: payload.filename, url: payload.url, outcome: "skipped", reason: "Legacy or invalid bridge response"});
        if (recorded) await release(id, track, config);
        return;
      }

      if (!track) {
        track = {
          receipt: prepared.receipt, startTime: initial.startTime, bytes: payload.bytes,
          filename: payload.filename,
          deadline: now + maximumWait, phase: "pausing",
          ...(payload.confirm ? {confirm: true} : {}),
          ...(exclusive ? {exclusive: true} : {}),
        };
      } else {
        track.receipt = prepared.receipt;
        track.phase = "committing";
      }

      if (payload.confirm && prepared.confirm !== true) {
        await recordDiagnostic({filename: payload.filename, url: payload.url, outcome: "skipped", reason: "Confirmation mismatch"});
        if (recorded) await release(id, track, config);
        return;
      }

      if (!preemptivePause) {
        await arm(id);
      }
      const current = await browserItem(id, track, hint);
      const [currentConfig, hasPerm, bypassed] = await Promise.all([
        settings(),
        api.permissions.contains(access),
        bypass(current, false),
      ]);
      const fresh = candidate(current, currentConfig);
      const stillValid = Boolean(
        !stopping && currentConfig.automatic && hasPerm &&
        currentConfig.token === config.token && currentConfig.port === config.port &&
        current?.startTime === initial.startTime &&
        (preemptivePause ? (current?.paused && current?.canResume &&
          !excluded(current, currentConfig) && captureSuffix(current, currentConfig) !== null &&
          !bypassed) :
          (fresh && fresh.url === payload.url && fresh.filename === payload.filename &&
           fresh.bytes === payload.bytes && fresh.confirm === payload.confirm &&
           fresh.customSuffix === payload.customSuffix && !bypassed))
      );
      if (!stillValid) {
        if (recorded) await release(id, track, config);
        return;
      }

      await save(id, track);
      recorded = true;
      if (!preemptivePause) {
        await api.downloads.pause(id);
        track.phase = "committing";
        await save(id, track);
      }
      recordDiagnostic({filename: payload.filename, url: payload.url, outcome: "captured", reason: "Handed off to VeloGet"});
      await reconcile(id, track, config);
    } catch (error) {
      await recordDiagnostic({filename: payload.filename, url: payload.url, outcome: "skipped", reason: error?.message || "Kept in browser"});
      if (error?.status === 409 && (driveDownload(initial.url) || driveDownload(payload.url))) {
        try {
          if (!recorded) {
            track = {receipt: "", startTime: initial.startTime, bytes: payload.bytes, filename: payload.filename,
              deadline: now + maximumWait, phase: "preparing", exclusive: true};
            await Promise.all([arm(id), save(id, track)]);
            recorded = true;
            await api.downloads.pause(id);
          }
          if (ownsPause(await browserItem(id, track), track)) {
            await browserChoice(id, track);
            return;
          }
        } catch {}
      }
      if (recorded && track && track.phase !== "cancelling" && track.phase !== "owned") {
        await release(id, track, config);
      } else if (recorded) {
        pollSoon(id);
      }
    } finally {
      if (!recorded) {
        releaseSuggest(id);
        pendingFilenames.delete(id);
        await api.alarms.clear(key(id));
        if (track?.receipt) await bestEffort("abandon", track, config);
      }
    }
  }

  function run(id, discover = false, hint = null) {
    return serial(id, async () => {
      const [config, track] = await Promise.all([settings(), pending(id)]);
      if (track) await reconcile(id, track, config);
      else if (discover) await tryTakeover(id, config, hint);
      else await api.alarms.clear(key(id));
    }).catch(() => {});
  }

  const created = item => { if (!item.incognito) run(item.id, true, item); };
  const determining = (item, suggest) => {
    if (item.incognito) {
      if (typeof suggest === "function") suggest();
      return false;
    }
    if (item.filename) pendingFilenames.set(item.id, item.filename);
    if (typeof suggest === "function") {
      pendingSuggests.set(item.id, suggest);
      run(item.id, true, item).finally(() => {
        pending(item.id).then(track => {
          if (!track) {
            releaseSuggest(item.id);
            pendingFilenames.delete(item.id);
          }
        }, () => {
          releaseSuggest(item.id);
          pendingFilenames.delete(item.id);
        });
      });
      return true;
    }
    run(item.id, true, item);
    return false;
  };
  const changed = delta => {
    const discover = Boolean(delta.filename || delta.totalBytes || delta.danger || delta.finalUrl || delta.mime);
    if (discover || delta.state || delta.paused) run(delta.id, discover);
  };
  const erased = id => {
    clearTimeout(discoveryTimers.get(id));
    discoveryTimers.delete(id);
    run(id);
  };

  function register() {
    const downloads = api.downloads;
    if (!downloads || registered) return;
    downloads.onCreated.addListener(created);
    downloads.onDeterminingFilename?.addListener(determining);
    downloads.onChanged.addListener(changed);
    downloads.onErased.addListener(erased);
    registered = downloads;
  }

  async function recover() {
    for (const id of await entries()) {
      await arm(id);
      run(id);
    }
  }

  globalThis.stopWaylineTakeovers = async () => {
    stopping = true;
    try {
      await api.storage.local.set({automatic: false});
      const ids = new Set([...work.keys(), ...await entries()]);
      await Promise.all([...ids].map(id => run(id)));
      return (await entries()).length;
    } finally { stopping = false; }
  };

  if (!api.alarms || !api.permissions) return;
  register();
  api.permissions.onAdded.addListener(({permissions}) => {
    if (permissions?.includes("downloads")) {
      register();
      recover().catch(() => {});
    }
  });
  api.permissions.onRemoved.addListener(({permissions}) => {
    if (!permissions?.includes("downloads")) return;
    registered?.onCreated.removeListener(created);
    registered?.onDeterminingFilename?.removeListener(determining);
    registered?.onChanged.removeListener(changed);
    registered?.onErased.removeListener(erased);
    registered = undefined;
    globalThis.stopWaylineTakeovers().catch(() => {});
  });
  api.alarms.onAlarm.addListener(alarm => {
    if (alarm.name.startsWith(prefix)) run(Number(alarm.name.slice(prefix.length)));
  });
  api.runtime.onStartup.addListener(() => { recover().catch(() => {}); });
  recover().catch(() => {});
})();
