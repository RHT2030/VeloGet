/* Shared by extension pages only. Nothing is exposed to visited web pages. */
"use strict";

globalThis.wayline = (() => {
  const api = globalThis.browser || globalThis.chrome;
  const defaultSuffixes = (
    "7z aac apk appimage ass avif azw3 bin bmp bz2 cab crx csv deb dfxp djvu dmg doc docx epub exe flac flv gif gz " +
    "heic heif ico idx img ipa iso jar jpeg jpg json lrc lz4 m2ts m4a m4v md mkv mobi mov mp3 mp4 mpeg mpg msi msix " +
    "msixbundle odp ods odt ogg ogv opus otf parquet pdf pkg png ppt pptx psd rar rpm rtf sbv smi sql sqlite srt ssa " +
    "sub sup svg tar tbz2 tgz tif tiff toast torrent ts ttf ttml txt vhd vhdx vsix vtt wasm wav webm webp whl wim wma " +
    "wmv woff woff2 xpi xls xlsx xml xz yaml yml zip zst"
  ).split(" ");
  const mediaSuffixes = new Set("aac avi flac flv m2ts m3u8 m4a m4v mkv mov mp3 mp4 mpeg mpg ogg ogv opus ts wav webm wma wmv".split(" "));
  const subtitleSuffixes = new Set("srt vtt ass ssa sub idx sup smi sbv lrc ttml dfxp".split(" "));
  const diskAndInstallerSuffixes = new Set(
    "apk appimage appx appxbundle bin deb dmg exe img ipa iso jar msi msix msixbundle pkg rpm toast vhd vhdx wim".split(" ")
  );
  const discoverySuffixes = new Set([...defaultSuffixes, ...mediaSuffixes, ...subtitleSuffixes, ...diskAndInstallerSuffixes]);
  const unsafeSuffixes = new Set(
    "application bat chm cmd com cpl hta htm html inf ins jnlp js jse lnk mht mhtml msc pif ps1 psd1 psm1 py reg scf scr sh url vb vbe vbs wsc wsf wsh xhtml xll".split(" ")
  );

  const canCaptureSuffix = suffix =>
    Boolean(suffix) && !suffix.split(".").some(part => unsafeSuffixes.has(part));

  function cleanUrl(value) {
    if (typeof value !== "string" || !value || value.length > 8192 || /[\s\x00-\x1f\x7f\\]/.test(value)) return null;
    try {
      const url = new URL(value);
      if (!["http:", "https:"].includes(url.protocol) || !url.hostname || url.port === "0" || url.username || url.password) return null;
      url.hash = "";
      return url.href;
    } catch { return null; }
  }

  const driveRelayPermission = {origins: ["https://drive.usercontent.google.com/*"]};

  function driveRelaySource(value) {
    const cleaned = cleanUrl(value);
    if (!cleaned) return null;
    const url = new URL(cleaned);
    const ids = url.searchParams.getAll("id");
    if (url.origin !== "https://drive.usercontent.google.com" || url.pathname !== "/download" ||
        ids.length !== 1 || !/^[A-Za-z0-9_-]{1,256}$/.test(ids[0])) return null;
    return {url: cleaned, id: ids[0], sanitized: `https://drive.usercontent.google.com/download?id=${ids[0]}`};
  }

  function exclusionRule(value) {
    if (typeof value !== "string") return null;
    const rule = value.trim();
    const wildcard = rule.startsWith("*.");
    const name = wildcard ? rule.slice(2) : rule;
    if (!name || /[\s/%?#@\\]/u.test(name) || (name.includes(":") && !/^\[[\da-f:]+\]$/i.test(name))) return null;
    try {
      const host = new URL(`https://${name}`).hostname.replace(/\.$/, "");
      if (host.length > 253 || (!/^\[[\da-f:]+\]$/i.test(host) &&
          !/^[\da-z](?:[\da-z-]{0,61}[\da-z])?(?:\.[\da-z](?:[\da-z-]{0,61}[\da-z])?)*$/i.test(host))) return null;
      if (wildcard && (host.startsWith("[") || /^\d+(?:\.\d+){3}$/.test(host))) return null;
      return wildcard ? `*.${host}` : host;
    } catch { return null; }
  }

  function suffixRule(value) {
    if (typeof value !== "string") return null;
    const suffix = value.trim().toLowerCase().replace(/^\*?\./, "");
    return /^[a-z0-9][a-z0-9_+-]{0,15}(?:\.[a-z0-9][a-z0-9_+-]{0,15}){0,3}$/.test(suffix) ? suffix : null;
  }

  function filenameSuffix(filename, suffixes) {
    if (typeof filename !== "string") return null;
    const name = filename.toLowerCase();
    return [...suffixes].filter(suffix => name.endsWith(`.${suffix}`))
      .reduce((longest, match) => !longest || match.length > longest.length ? match : longest, null);
  }

  function linkFilename(value) {
    const parsed = new URL(value);
    const raw = parsed.pathname.split("/").pop() || "";
    let name = raw;
    try { name = decodeURIComponent(raw); } catch { /* keep encoded */ }
    if (name && name.includes(".")) return name;
    for (const key of ["filename", "file", "name", "download"]) {
      const candidate = parsed.searchParams.get(key);
      if (candidate && candidate.includes(".")) return candidate.split(/[\\/]/).pop() || name;
    }
    const disp = parsed.searchParams.get("response-content-disposition") || "";
    const match = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(disp);
    if (match?.[1]) return match[1].split(/[\\/]/).pop() || name;
    return name;
  }

  function exclusionMatch(value, {excludedHosts, excludedUrls}) {
    if (typeof value !== "string" || !value) return null;
    try {
      const url = new URL(value);
      if (!["http:", "https:"].includes(url.protocol)) return null;
      const exact = cleanUrl(value);
      if (excludedUrls.includes(exact)) return exact;
      const host = url.hostname.replace(/\.$/, "");
      return excludedHosts.find(rule => rule.startsWith("*.") ? host.endsWith(rule.slice(1)) : host === rule) || null;
    } catch { return null; }
  }

  function textLinks(text) {
    const found = new Set();
    for (const [raw] of String(text || "").slice(0, 131072).matchAll(/https?:\/\/[^\s<>"`]+/gi)) {
      let link = raw.replace(/[.,;:!?…'’”]+$/u, "");
      for (const [open, close] of [["(", ")"], ["[", "]"], ["{", "}"]]) {
        let surplus = 0;
        for (const char of link) surplus += char === close ? 1 : char === open ? -1 : 0;
        let end = link.length;
        while (end && link[end - 1] === close && surplus > 0) {
          end--;
          surplus--;
        }
        link = link.slice(0, end);
      }
      const url = cleanUrl(link);
      if (url) found.add(url);
      if (found.size === 200) break;
    }
    return [...found];
  }

  async function settings() {
    const saved = await api.storage.local.get([
      "token", "port", "automatic", "automaticSince", "excludedHosts",
      "excludedUrls", "captureSuffixes", "confirmAutomatic", "captureAll", "captureAllExplicit", "includeCookies", "strict"
    ]);
    const rules = (values, parse) => Array.isArray(values) ? [...new Set(values.slice(0, 100).map(parse).filter(Boolean))] : [];
    return {
      token: saved.token || "",
      port: saved.port || 8769,
      automatic: saved.automatic !== false,
      automaticSince: saved.automaticSince || 0,
      excludedHosts: rules(saved.excludedHosts, exclusionRule),
      excludedUrls: rules(saved.excludedUrls, cleanUrl),
      strict: saved.strict !== false,
      confirmAutomatic: saved.strict !== false || saved.confirmAutomatic === true,
      captureAll: saved.strict === false || saved.captureAllExplicit === true ? saved.captureAll !== false : true,
      includeCookies: saved.includeCookies === true,
      captureSuffixes: Array.isArray(saved.captureSuffixes)
        ? rules(saved.captureSuffixes, suffixRule).filter(canCaptureSuffix)
        : [...defaultSuffixes],
    };
  }

  async function request(path, payload, {token, port}, timeoutMs = 7000) {
    if (!/^[\x21-\x7e]{1,512}$/.test(token)) throw new Error("Paste the browser token from the desktop app, then save settings.");
    if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("Save a valid desktop port.");
    const body = JSON.stringify(payload);
    if (new TextEncoder().encode(body).length > (path === "/v1/drive" ? 400000 : 65536)) {
      throw new Error("The selection is too large. Send fewer links at a time.");
    }
    const abort = new AbortController();
    const timeout = setTimeout(() => abort.abort(), timeoutMs);
    try {
      const response = await fetch(`http://127.0.0.1:${port}${path}`, {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-Wayline-Token": token},
        body,
        credentials: "omit",
        redirect: "error",
        cache: "no-store",
        signal: abort.signal
      });
      const result = await response.json();
      if (!response.ok) {
        const error = new Error(result.error || `Desktop returned ${response.status}.`);
        error.status = response.status;
        throw error;
      }
      return result;
    } catch (error) {
      if (error.name === "AbortError" || error instanceof TypeError) {
        throw new Error("Cannot reach VeloGet. Open the desktop app, enable its browser bridge, and check the port.");
      }
      throw error;
    } finally { clearTimeout(timeout); }
  }

  async function ping(config) {
    return await request("/v1/ping", {}, config, 2500);
  }

  async function desktopStatus(config) {
    try {
      return await request("/v1/status", {}, config, 2000);
    } catch {
      return null;
    }
  }

  let inFlightPair = null;
  let pairPort = null;
  async function autoPair(override = {}) {
    const current = await settings();
    const explicitPort = Number.isInteger(override.port) && override.port >= 1 && override.port <= 65535;
    const port = explicitPort ? override.port : current.port || 8769;
    if (inFlightPair && pairPort === port) return await inFlightPair;
    pairPort = port;
    const task = (async () => {
      const abort = new AbortController();
      const timeout = setTimeout(() => abort.abort(), 2500);
      try {
        const response = await fetch(`http://127.0.0.1:${port}/v1/pair`, {
          method: "POST",
          headers: {"Content-Type": "application/json", "X-Wayline-Client": "veloget-extension"},
          body: "{}",
          credentials: "omit",
          redirect: "error",
          cache: "no-store",
          signal: abort.signal,
        });
        if (!response.ok) return null;
        const result = await response.json();
        if (typeof result?.token !== "string" || !/^[\x21-\x7e]{1,512}$/.test(result.token)) return null;
        const stored = await api.storage.local.get(["token", "port", "automaticSince"]);
        // A delayed reply must not replace a connection edited while pairing.
        if ((stored.token || "") !== (current.token || "")) {
          // The popup and service worker can finish the same pairing together.
          return stored.port === port && stored.token === result.token ? await settings() : null;
        }
        if (!override.force && stored.port && stored.port !== port) {
          return null;
        }
        await api.storage.local.set({
          token: result.token,
          port,
          ...(stored.automaticSince === undefined ? {automaticSince: Date.now() - 5000} : {}),
        });
        return await settings();
      } catch {
        return null;
      } finally {
        clearTimeout(timeout);
        if (inFlightPair === task) {
          inFlightPair = null;
          pairPort = null;
        }
      }
    })();
    inFlightPair = task;
    return await task;
  }

  async function send(urls, pageUrl = "") {
    if (!Array.isArray(urls) || !urls.length || urls.length > 100) throw new Error("Select between 1 and 100 links.");
    const cleaned = urls.map(cleanUrl);
    if (cleaned.some(url => !url)) throw new Error("Only HTTP and HTTPS links without embedded credentials can be sent.");
    const payload = {urls: [...new Set(cleaned)]};
    const sourcePage = cleanUrl(pageUrl);
    if (sourcePage) payload.pageUrl = sourcePage;
    const result = await request("/v1/urls", payload, await settings());
    if (!Number.isInteger(result.accepted)) throw new Error("Unexpected response from the desktop app.");
    return result.accepted;
  }

  const memoryDiagnostics = [];
  let diagChain = Promise.resolve();
  function recordDiagnostic(entry) {
    const drive = driveRelaySource(entry.url);
    const item = {at: Date.now(), ...entry, ...(drive ? {url: drive.sanitized} : {})};
    diagChain = diagChain.catch(() => {}).then(async () => {
      try {
        if (api.storage?.session) {
          const current = (await api.storage.session.get("waylineDiagnostics")).waylineDiagnostics || [];
          await api.storage.session.set({waylineDiagnostics: [item, ...current].slice(0, 10)});
          return;
        }
      } catch {}
      memoryDiagnostics.unshift(item);
      memoryDiagnostics.splice(10);
    });
    return diagChain;
  }

  async function getDiagnostics() {
    try {
      if (api.storage?.session) {
        return (await api.storage.session.get("waylineDiagnostics")).waylineDiagnostics || [];
      }
    } catch {}
    return [...memoryDiagnostics];
  }

  async function clearDiagnostics() {
    memoryDiagnostics.length = 0;
    try {
      if (api.storage?.session) {
        await api.storage.session.remove("waylineDiagnostics");
      }
    } catch {}
  }

  return {
    api, cleanUrl, driveRelaySource, driveRelayPermission, exclusionRule, exclusionMatch, suffixRule, filenameSuffix, linkFilename, textLinks,
    settings, request, ping, desktopStatus, autoPair, send, recordDiagnostic, getDiagnostics, clearDiagnostics,
    defaultSuffixes, discoverySuffixes, mediaSuffixes, subtitleSuffixes, diskAndInstallerSuffixes,
    unsafeSuffixes, canCaptureSuffix,
  };
})();
