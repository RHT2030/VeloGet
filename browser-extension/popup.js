"use strict";

const {
  api, cleanUrl, exclusionRule, exclusionMatch, suffixRule, filenameSuffix, linkFilename, settings,
  ping, desktopStatus, autoPair, getDiagnostics, clearDiagnostics, defaultSuffixes, discoverySuffixes,
  mediaSuffixes, subtitleSuffixes, unsafeSuffixes, canCaptureSuffix,
} = globalThis.wayline;
const byId = id => document.getElementById(id);
let currentTab;
let candidates = [];
let visible = [];
const selected = new Set();
const inFlight = new Set();
const downloadsAccess = {permissions: ["downloads"]};
const cookiesAccess = {permissions: ["cookies"], origins: ["http://*/*", "https://*/*"]};
const manifest = api.runtime.getManifest();
const optionalDownloads = manifest.optional_permissions?.includes("downloads");
const supportsAutomatic = manifest.permissions?.includes("downloads") || optionalDownloads;
const firefox = Boolean(manifest.browser_specific_settings?.gecko);
let automaticEnabled = false;
let pickerEnabled = false;
let pickerSite;
let configured = false;

function status(text, error = false) {
  byId("status").textContent = text;
  byId("status").classList.toggle("error", error);
}

async function sendLinks(urls, button) {
  if (inFlight.has(button)) return;
  inFlight.add(button);
  button.disabled = true;
  try {
    const pageUrl = cleanUrl(currentTab?.url || "");
    const message = pageUrl ? {type: "wayline-send", urls, pageUrl} : {type: "wayline-send", urls};
    const result = await api.runtime.sendMessage(message);
    if (!result?.ok) throw new Error(result?.error || "The extension could not contact the desktop app.");
    status(`Sent ${result.count} ${result.count === 1 ? "link" : "links"}. Check the queue in VeloGet.`);
    if (button.id === "send-selected") {
      for (const url of urls) selected.delete(url);
      renderResults();
    }
  } catch (error) { status(error.message, true); }
  finally {
    inFlight.delete(button);
    if (button.id === "send-selected") updateSelection();
    else button.disabled = false;
  }
}

// Read only the current tab's DOM and existing media/subtitle resource names on request.
function collectPageLinks(suffixes, mediaSuffixes, subtitleSuffixes) {
  const found = new Map();
  const resources = new Set([...mediaSuffixes, ...subtitleSuffixes]);
  function extractName(url) {
    const segment = url.pathname.split("/").pop() || "";
    let name = segment.toLowerCase();
    try { name = decodeURIComponent(segment).toLowerCase(); } catch {}
    if (name && name.includes(".")) return name;
    for (const key of ["filename", "file", "name", "download"]) {
      const candidate = url.searchParams.get(key);
      if (candidate && candidate.includes(".")) return candidate.toLowerCase();
    }
    return name;
  }
  function add(value, explicit, media = false, observed = false) {
    if (!value || value.length > 8192 || /[\s\x00-\x1f\x7f\\]/.test(value)) return;
    try {
      const url = new URL(value, document.baseURI);
      if (!["http:", "https:"].includes(url.protocol) || url.port === "0" || url.username || url.password) return;
      const name = extractName(url);
      const leaf = name.split(".").pop();
      if (observed && (!name.includes(".") || !resources.has(leaf))) return;
      if (!explicit && !suffixes.some(suffix => name.endsWith(`.${suffix}`))) return;
      url.hash = "";
      const previous = found.get(url.href);
      if (previous) {
        if (!observed) previous.occurrences++;
        if (media || observed) previous.media = true;
      } else if (found.size < 200) found.set(url.href, {url: url.href, occurrences: 1, media: media || observed});
    } catch { /* Ignore malformed, blob, data, and other non-direct sources. */ }
  }
  const nodes = document.querySelectorAll(
    "a[href], a[data-href], [data-download-url], video, audio, video source[src], audio source[src], track[src]"
  );
  for (let index = 0; index < Math.min(nodes.length, 5000); index++) {
    const node = nodes[index];
    if (node.tagName === "A") add(node.href || node.dataset?.href, node.hasAttribute("download"));
    else if (node.hasAttribute("data-download-url")) add(node.getAttribute("data-download-url"), true);
    else if (node.tagName === "TRACK") add(node.src, true, false);
    else {
      for (const source of new Set([node.currentSrc, node.src])) add(source, true, true);
    }
  }
  for (const entry of performance.getEntriesByType("resource").slice(-2000)) {
    add(entry.name, true, false, true);
  }
  return [...found.values()];
}

function updateSelection() {
  const checked = visible.filter(file => selected.has(file.url)).length;
  const capacity = Math.min(visible.length, 100);
  byId("count").textContent = `${checked} of ${visible.length} shown selected`;
  byId("select-all-label").textContent = visible.length > 100 ? "Select first 100 shown" : "Select shown";
  byId("select-all").checked = checked === capacity && checked > 0;
  byId("select-all").indeterminate = checked > 0 && checked < capacity;
  byId("select-all").disabled = !capacity;
  byId("send-selected").disabled = checked < 1 || checked > 100 || inFlight.has(byId("send-selected"));
}

function renderResults() {
  const suffix = byId("filter-suffix").value;
  const kind = byId("filter-kind").value;
  const repeats = byId("filter-repeats").checked;
  visible = candidates.filter(file => {
    if (suffix && file.suffix !== suffix) return false;
    if (kind === "media" && !file.media) return false;
    if (kind === "subtitle" && !file.subtitle) return false;
    if (kind === "other" && (file.media || file.subtitle)) return false;
    if (repeats && file.occurrences <= 1) return false;
    return true;
  });
  const shown = new Set(visible.map(file => file.url));
  for (const url of selected) if (!shown.has(url)) selected.delete(url);
  const list = byId("links");
  list.replaceChildren();
  for (const file of visible) {
    const label = document.createElement("label");
    label.className = "file";
    const check = document.createElement("input");
    check.type = "checkbox";
    check.checked = selected.has(file.url);
    check.addEventListener("change", () => {
      if (check.checked && visible.filter(row => selected.has(row.url)).length >= 100) {
        check.checked = false;
        return status("You can send up to 100 links at a time.", true);
      }
      if (check.checked) selected.add(file.url);
      else selected.delete(file.url);
      updateSelection();
    });
    const text = document.createElement("span");
    text.textContent = file.url;
    if (file.occurrences > 1) {
      const repeat = document.createElement("small");
      repeat.textContent = `Found ${file.occurrences} times`;
      text.append(repeat);
    }
    label.append(check, text);
    list.append(label);
  }
  if (!visible.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "No links match these filters.";
    list.append(empty);
  }
  updateSelection();
}

function showFiles(files, suffixes = discoverySuffixes, title = "File links") {
  const found = new Map();
  for (const file of files.slice(0, 200)) {
    const url = cleanUrl(file.url);
    if (!url || found.has(url)) continue;
    const name = linkFilename(url);
    const suffix = filenameSuffix(name, suffixes) || suffixRule(/\.([^.]+)$/.exec(name)?.[1]) || "-";
    const isSubtitle = subtitleSuffixes.has(suffix);
    found.set(url, {
      url, suffix,
      subtitle: isSubtitle,
      media: !isSubtitle && (file.media === true || mediaSuffixes.has(suffix)),
      occurrences: Number.isInteger(file.occurrences) ? file.occurrences : 1,
    });
  }
  candidates = [...found.values()];
  selected.clear();
  byId("filter-suffix").options.length = 1;
  for (const suffix of [...new Set(candidates.map(file => file.suffix))].sort()) {
    byId("filter-suffix").add(new Option(suffix === "-" ? "No extension" : `.${suffix}`, suffix));
  }
  byId("filter-kind").value = "";
  byId("filter-repeats").checked = false;
  byId("repeated-filter").hidden = !candidates.some(file => file.occurrences > 1);
  byId("result-title").textContent = title;
  byId("results").hidden = !candidates.length;
  renderResults();
}

function formatAgo(timestamp) {
  if (!Number.isFinite(timestamp)) return "";
  const secs = Math.max(0, Math.floor((Date.now() - timestamp) / 1000));
  if (secs < 5) return "just now";
  if (secs < 60) return `${secs}s ago`;
  const mins = Math.floor(secs / 60);
  if (mins < 60) return `${mins}m ago`;
  return `${Math.floor(mins / 60)}h ago`;
}

async function renderDiagnostics() {
  const container = byId("diagnostics-list");
  if (!container || typeof container.replaceChildren !== "function") return;
  const entries = await getDiagnostics();
  container.replaceChildren();
  if (!entries.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "No recent captures yet.";
    container.append(empty);
    return;
  }
  for (const item of entries) {
    const row = document.createElement("div");
    row.className = `diag-row ${item.outcome === "captured" ? "captured" : ""}`;
    const title = document.createElement("strong");
    title.textContent = item.filename || item.url;
    const note = document.createElement("span");
    const ago = formatAgo(item.at);
    const reason = item.reason || item.outcome;
    note.textContent = ago ? `${reason} · ${ago}` : reason;
    row.append(title, note);
    container.append(row);
  }
}

async function updateAutomatic() {
  const saved = await settings();
  configured = Boolean(saved.token);
  const pill = byId("handoff-pill");
  if (!supportsAutomatic) {
    if (pill) {
      pill.textContent = configured ? "Bridge ready" : "Needs token";
      pill.className = configured ? "pill active" : "pill warn";
    }
    return;
  }
  automaticEnabled = configured && saved.automatic && await api.permissions.contains(downloadsAccess);
  byId("automatic").textContent = automaticEnabled ? "Disable automatic handoff" : "Enable automatic handoff";
  byId("automatic").disabled = !configured;
  byId("automatic-settings").hidden = false;
  byId("browser-only").hidden = !automaticEnabled;
  byId("browser-only").disabled = !cleanUrl(currentTab?.url) || currentTab?.incognito === true;
  if (pill) {
    if (!configured) {
      pill.textContent = "Needs token";
      pill.className = "pill warn";
    } else if (automaticEnabled) {
      pill.textContent = "Auto-capture On";
      pill.className = "pill active";
    } else {
      pill.textContent = "Manual ready";
      pill.className = "pill";
    }
  }
}

async function stopAutomatic() {
  const result = await api.runtime.sendMessage({type: "wayline-stop-automatic"});
  if (!result?.ok) throw new Error("Could not stop automatic handoff. Try again from this popup.");
  if (!result.pending && optionalDownloads) await api.permissions.remove(downloadsAccess);
  return result.pending;
}

byId("automatic").addEventListener("click", async () => {
  if (!configured) return;
  byId("automatic").disabled = true;
  try {
    if (automaticEnabled) {
      const pending = await stopAutomatic();
      status(pending ? "Automatic handoff is off. VeloGet will retry resuming paused downloads." : "Automatic handoff is off.");
    } else {
      const permission = optionalDownloads ? api.permissions.request(downloadsAccess) : api.permissions.contains(downloadsAccess);
      const choice = api.storage.local.set({automatic: true, automaticSince: Date.now()});
      try {
        const granted = await permission;
        await choice;
        if (!granted) throw new Error("Allow download access in your browser's extension settings to enable automatic handoff.");
      } catch (error) {
        await choice;
        await api.storage.local.set({automatic: false});
        throw error;
      }
      status("Automatic handoff is on for eligible new downloads.");
    }
  } catch (error) { status(error.message, true); }
  finally { await updateAutomatic(); }
});

function readRules() {
  const suffixField = byId("capture-suffixes");
  const captureSuffixes = new Set();
  for (const value of suffixField.value.split(/[\s,;]+/).filter(Boolean)) {
    const suffix = suffixRule(value);
    if (!suffix || !canCaptureSuffix(suffix)) {
      suffixField.focus();
      throw new Error(`Use a valid file extension. VeloGet cannot automatically capture .${suffix || value}.`);
    }
    captureSuffixes.add(suffix);
    if (captureSuffixes.size > 100) throw new Error("Enter up to 100 file extensions.");
  }
  const field = byId("excluded-hosts");
  const excludedHosts = new Set();
  const excludedUrls = new Set();
  for (const [index, line] of field.value.split(/\r?\n/).entries()) {
    const value = line.trim();
    if (!value) continue;
    const url = /^https?:\/\//i.test(value);
    const rule = url ? cleanUrl(value) : exclusionRule(value);
    if (!rule) {
      field.focus();
      throw new Error(`Line ${index + 1} needs a hostname, a subdomain wildcard, or an exact HTTP(S) URL.`);
    }
    (url ? excludedUrls : excludedHosts).add(rule);
    if (excludedHosts.size + excludedUrls.size > 100) throw new Error("Enter up to 100 capture exclusions.");
  }
  return {
    captureSuffixes: [...captureSuffixes],
    excludedHosts: [...excludedHosts],
    excludedUrls: [...excludedUrls],
  };
}

function populateRules(config) {
  byId("capture-suffixes").value = config.captureSuffixes.join(" ");
  byId("excluded-hosts").value = [...config.excludedHosts, ...config.excludedUrls].join("\n");
}

byId("save-exclusions").addEventListener("click", async () => {
  try {
    const rules = readRules();
    await api.storage.local.set(rules);
    populateRules(rules);
    status("Capture rules saved.");
  } catch (error) { status(error.message, true); }
});

byId("reset-suffixes").addEventListener("click", () => {
  byId("capture-suffixes").value = defaultSuffixes.join(" ");
  status("Default extensions restored in the editor. Save capture rules to apply them.");
});

byId("capture-all").addEventListener("change", async event => {
  const field = event.target;
  try {
    await api.storage.local.set({captureAll: field.checked, captureAllExplicit: true});
    status(field.checked ? "Capturing all non-webpage downloads (ISOs, subtitles, media, archives, docs)." : "Capturing only extensions listed below.");
  } catch (error) { field.checked = !field.checked; status(error.message, true); }
});

byId("confirm-automatic").addEventListener("change", async event => {
  const field = event.target;
  try { await api.storage.local.set({confirmAutomatic: field.checked}); }
  catch (error) { field.checked = !field.checked; status(error.message, true); }
});

byId("include-cookies").addEventListener("change", async event => {
  const field = event.target;
  try {
    if (field.checked) {
      const granted = await api.permissions.request(cookiesAccess);
      if (!granted) throw new Error("Cookie permission was not granted.");
      await api.storage.local.set({includeCookies: true});
      status("Session cookie forwarding enabled (RAM-only, never saved to disk).");
    } else {
      await api.storage.local.set({includeCookies: false});
      await api.permissions.remove({permissions: ["cookies"]}).catch(() => {});
      status("Session cookie forwarding disabled.");
    }
  } catch (error) {
    field.checked = !field.checked;
    await api.storage.local.set({includeCookies: false}).catch(() => {});
    status(error.message, true);
  }
});

byId("preview-rule").addEventListener("click", () => {
  const result = byId("preview-result");
  try {
    const raw = byId("preview-url").value.trim();
    const url = cleanUrl(raw);
    if (!url) throw new Error("Enter an HTTP(S) link to preview.");
    const rules = readRules();
    const exclusion = exclusionMatch(url, rules);
    const fname = linkFilename(url);
    const leaf = fname.toLowerCase().split(".").pop();
    const suffix = filenameSuffix(fname, rules.captureSuffixes);
    const captureAll = byId("capture-all").checked;
    if (exclusion) result.textContent = `Stays in the browser. Matches ${exclusion}.`;
    else if (leaf && unsafeSuffixes.has(leaf)) result.textContent = `Stays in the browser (.${leaf} is blocked from auto-capture).`;
    else if (captureAll) result.textContent = `Will hand off to VeloGet under "Capture all non-webpage downloads".`;
    else if (!suffix || (firefox && suffix === "bin")) result.textContent = "Stays in the browser under these file extension rules.";
    else result.textContent = `Matches .${suffix}. Handoff also depends on the browser’s reported filename and Safe Browsing verdict.`;
  } catch (error) { result.textContent = error.message; }
});

byId("browser-only").addEventListener("click", async () => {
  try {
    const response = await api.runtime.sendMessage({type: "wayline-browser-only"});
    if (!response?.ok) throw new Error(response?.error || "Could not arm the browser-only override.");
    status("For one minute, the next eligible link download from this tab stays in the browser.");
    window.close();
  } catch (error) { status(error.message, true); }
});

byId("test-connection").addEventListener("click", async () => {
  const token = byId("token").value.trim();
  const port = Number(byId("port").value);
  const started = performance.now();
  try {
    const res = await ping({token, port});
    const ms = Math.max(1, Math.round(performance.now() - started));
    status(`Connected to VeloGet ${res.version || "2.0"} on port ${port} (${ms} ms).`);
  } catch (error) {
    status(error.message, true);
  }
});

byId("save").addEventListener("click", async () => {
  const token = byId("token").value.trim();
  const port = Number(byId("port").value);
  if (!/^[\x21-\x7e]{1,512}$/.test(token) || !Number.isInteger(port) || port < 1 || port > 65535) {
    status("Enter the browser token and a port from 1 to 65535.", true);
    return;
  }
  try {
    const previous = await settings();
    if (supportsAutomatic && previous.token && (previous.token !== token || previous.port !== port)) {
      if (await stopAutomatic()) throw new Error("VeloGet is still resuming a browser download. Save the new connection once it resumes.");
    }
    const connectionChanged = previous.token !== token || previous.port !== port;
    await api.storage.local.set({token, port, ...(connectionChanged ? {
      automatic: previous.automatic, automaticSince: Date.now()
    } : {})});
    await updateAutomatic();
    status(automaticEnabled ? "Connection saved. Automatic handoff is on for eligible new downloads while VeloGet is running." :
      "Connection saved. Automatic handoff is off. You can enable it below or send links manually.");
    byId("settings").open = false;
  } catch (error) { status(error.message, true); }
});

byId("send-url").addEventListener("click", () => {
  const url = cleanUrl(byId("url").value.trim());
  if (!url) return status("Enter an HTTP(S) file link without embedded credentials.", true);
  sendLinks([url], byId("send-url"));
});

byId("scan").addEventListener("click", async () => {
  const button = byId("scan");
  button.disabled = true;
  try {
    if (!currentTab?.id || !cleanUrl(currentTab.url || "")) throw new Error("Open an ordinary HTTP(S) web page first.");
    const suffixes = new Set([...discoverySuffixes, ...(await settings()).captureSuffixes]);
    const injected = await api.scripting.executeScript({target: {tabId: currentTab.id}, func: collectPageLinks,
      args: [[...suffixes], [...mediaSuffixes], [...subtitleSuffixes]]});
    showFiles(injected[0]?.result || [], suffixes);
    status(candidates.length ? `Found ${candidates.length} direct file links. Select up to 100 to send.` : "No direct file links found. Some sites use protected or browser-only streams.");
  } catch (error) { status(error.message || "This browser page does not allow scanning.", true); }
  finally { button.disabled = false; }
});

function updateVideoPicker(enabled) {
  pickerEnabled = enabled;
  const button = byId("players");
  button.textContent = enabled ? "Disable video picker" : "Enable video picker";
  button.disabled = !pickerSite;
}

byId("players").addEventListener("click", async () => {
  if (!pickerSite) return;
  const button = byId("players");
  const enabled = !pickerEnabled;
  button.disabled = true;
  try {
    if (enabled && !await api.permissions.request({origins: [pickerSite]})) {
      throw new Error("Allow access to this site to enable the video picker.");
    }
    const result = await api.runtime.sendMessage({type: "veloget-video-configure", enabled,
      tabId: currentTab.id, pattern: pickerSite});
    if (!result?.ok) throw new Error(result?.error || "Could not update this site's video picker.");
    updateVideoPicker(result.enabled);
    if (!result.enabled) status("Video picker disabled for this site.");
    else if (result.refresh) status("Video picker enabled. Refresh this page to include eligible embedded players.");
    else status("Video picker enabled. Play a video to see its available download & subtitle options.");
  } catch (error) { status(error.message, true); }
  finally { button.disabled = false; }
});

byId("select-all").addEventListener("change", event => {
  for (const file of visible) selected.delete(file.url);
  if (event.target.checked) for (const file of visible.slice(0, 100)) selected.add(file.url);
  renderResults();
});
for (const id of ["filter-suffix", "filter-kind", "filter-repeats"]) byId(id).addEventListener("change", renderResults);
byId("send-selected").addEventListener("click", () => {
  const urls = visible.filter(file => selected.has(file.url)).map(file => file.url);
  if (!urls.length || urls.length > 100) return status("Select between 1 and 100 links to send.", true);
  sendLinks(urls, byId("send-selected"));
});

async function updateSyncBanner(config) {
  const banner = byId("sync-banner");
  const title = byId("sync-title");
  const note = byId("sync-note");
  const btn = byId("reconnect");
  if (!banner || !title || !note) return;
  try {
    const info = await ping(config);
    banner.className = "sync-banner ok";
    title.textContent = `Connected to VeloGet ${info.version || ""}`.trim();
    const live = (typeof desktopStatus === "function" && typeof document?.createElement === "function")
      ? await desktopStatus(config) : null;
    if (live && Number.isFinite(live.active)) {
      const parts = [];
      if (live.active > 0) parts.push(`${live.active} active`);
      if (live.queued > 0) parts.push(`${live.queued} queued`);
      if (live.speedText) parts.push(live.speedText);
      note.textContent = parts.length ? `${parts.join(" · ")} · Handed off cleanly.` : "Ready · Downloads go directly to VeloGet cleanly.";
    } else {
      note.textContent = "Downloads go directly to VeloGet cleanly.";
    }
    const version = api.runtime.getManifest?.().version;
    if (version && info.version && version !== info.version) {
      note.textContent = `Extension ${version} · Desktop ${info.version}. Update both and reload the extension.`;
    }
    if (btn) btn.textContent = "Synced";
  } catch {
    const repaired = typeof autoPair === "function" ? await autoPair({port: config.port}) : null;
    if (repaired?.token) {
      byId("token").value = repaired.token;
      banner.className = "sync-banner ok";
      title.textContent = "Connected to VeloGet";
      note.textContent = "Paired and ready to download.";
      if (btn) btn.textContent = "Synced";
      await updateAutomatic();
      return;
    }
    banner.className = "sync-banner warn";
    title.textContent = "VeloGet is disconnected";
    note.textContent = "Open the desktop Setup guide, then click Reconnect.";
    if (btn) btn.textContent = "Reconnect";
  }
}

byId("clear-diagnostics")?.addEventListener?.("click", async event => {
  event.preventDefault();
  event.stopPropagation();
  if (typeof clearDiagnostics === "function") await clearDiagnostics();
  await renderDiagnostics();
});

byId("reconnect")?.addEventListener?.("click", async () => {
  const btn = byId("reconnect");
  if (btn) btn.disabled = true;
  try {
    const saved = await settings();
    const paired = typeof autoPair === "function" ? await autoPair({port: Number(byId("port").value) || saved.port}) : null;
    if (paired?.token) {
      byId("token").value = paired.token;
      await updateAutomatic();
      await updateSyncBanner(paired);
      status("Automatically synced with VeloGet.");
    } else {
      status("Start the VeloGet desktop app first, then click Reconnect.", true);
      await updateSyncBanner(saved);
    }
  } finally {
    if (btn) btn.disabled = false;
  }
});

(async () => {
  try {
    const reviewId = /^#review=([\da-f-]{36})$/i.exec(location.hash)?.[1];
    if (reviewId) {
      document.body?.classList?.add("review");
      byId("sync-banner").hidden = true;
      byId("quick-send").hidden = true;
      byId("automatic-settings").hidden = true;
      byId("settings").hidden = true;
      byId("diagnostics-panel").hidden = true;
      const key = `wayline-review:${reviewId}`;
      const review = (await api.storage.session.get(key))[key];
      if (!review || Date.now() - review.created > 10 * 60_000) throw new Error("This link review has expired. Select the text again on the source page.");
      showFiles(review.urls.map(url => ({url})), discoverySuffixes, "Links from selected text");
      status(`Found ${candidates.length} ${candidates.length === 1 ? "link" : "links"}. Review and select up to 100 to send.`);
      return;
    }
    let saved = await settings();
    if (!saved.token && typeof autoPair === "function") {
      saved = (await autoPair()) || saved;
    }
    byId("token").value = saved.token;
    byId("port").value = saved.port;
    populateRules(saved);
    byId("capture-all").checked = saved.captureAll;
    byId("confirm-automatic").checked = saved.confirmAutomatic;
    byId("confirm-automatic").disabled = saved.strict;
    byId("include-cookies").checked = saved.includeCookies;
    byId("settings").open = false;
    [currentTab] = await api.tabs.query({active: true, currentWindow: true});
    pickerSite = globalThis.velogetMedia.sitePattern(currentTab?.url);
    if (pickerSite) {
      const result = await api.runtime.sendMessage({type: "veloget-video-state", pattern: pickerSite});
      if (result?.ok) updateVideoPicker(result.enabled);
    }
    await updateAutomatic();
    await renderDiagnostics();
    byId("url").value = cleanUrl(currentTab?.url || "") || "";
    const {lastNotice} = await api.storage.local.get("lastNotice");
    if (lastNotice) status(lastNotice);
    await api.action.setBadgeText({text: ""});
    await updateSyncBanner(saved);
  } catch (error) { status(error.message, true); }
})();
