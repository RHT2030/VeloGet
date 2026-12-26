"use strict";

globalThis.velogetMedia = (() => {
  const formats = new Map([
    ["mp4", "MP4"], ["m4v", "M4V"], ["webm", "WebM"], ["mov", "QuickTime"],
    ["ogv", "Ogg"], ["ogg", "Ogg"], ["mkv", "Matroska"], ["mpeg", "MPEG"], ["mpg", "MPEG"],
    ["m3u8", "HLS"],
  ]);
  const subtitleFormats = new Map([
    ["vtt", "VTT"], ["srt", "SRT"], ["ass", "ASS"], ["ssa", "SSA"],
    ["ttml", "TTML"], ["dfxp", "DFXP"], ["sbv", "SBV"], ["smi", "SMI"],
  ]);
  const contentTypes = new Map([
    ["video/mp4", "MP4"], ["video/x-m4v", "M4V"], ["video/webm", "WebM"],
    ["video/quicktime", "QuickTime"], ["video/ogg", "Ogg"], ["video/x-matroska", "Matroska"],
    ["video/mpeg", "MPEG"], ["application/vnd.apple.mpegurl", "HLS"], ["application/x-mpegurl", "HLS"],
  ]);
  const subtitleContentTypes = new Map([
    ["text/vtt", "VTT"], ["application/x-subrip", "SRT"], ["text/srt", "SRT"],
    ["text/x-ssa", "SSA"], ["text/x-ass", "ASS"], ["application/ttml+xml", "TTML"],
  ]);
  const unsupportedTags = new Set([
    "#EXT-X-GAP", "#EXT-X-I-FRAMES-ONLY",
    "#EXT-X-PART", "#EXT-X-PRELOAD-HINT", "#EXT-X-SKIP", "#EXT-X-SESSION-KEY",
  ]);
  const requestTimeout = 4500;

  function httpUrl(raw, base) {
    if (!raw || typeof raw !== "string" || raw.length > 8192 || /[\s\x00-\x1f\x7f\\]/.test(raw)) return null;
    try {
      const url = new URL(raw, base);
      if (!/^https?:$/.test(url.protocol) || !url.hostname || url.port === "0" || url.username || url.password) return null;
      url.hash = "";
      return url.href;
    } catch { return null; }
  }

  function sitePattern(raw) {
    const url = httpUrl(raw);
    if (!url) return null;
    const {hostname, protocol} = new URL(url);
    return `${protocol}//${hostname}/*`;
  }

  function pathExtension(url) {
    try {
      return /\.([a-z\d]+)$/i.exec(decodeURIComponent(new URL(url).pathname))?.[1]?.toLowerCase() || "";
    } catch { return ""; }
  }

  function pathFormat(url) {
    return formats.get(pathExtension(url));
  }

  function subtitlePathFormat(url) {
    return subtitleFormats.get(pathExtension(url));
  }

  function mimeFormat(raw) {
    return contentTypes.get((raw || "").split(";")[0].trim().toLowerCase());
  }

  function subtitleMimeFormat(raw) {
    return subtitleContentTypes.get((raw || "").split(";")[0].trim().toLowerCase());
  }

  function heightFromLabel(label) {
    return Number(/^(\d{3,4})$/.exec(label)?.[1] || /\b\d{2,5}x(\d{2,5})\b/i.exec(label)?.[1] ||
      /\b(\d{3,4})p\b/i.exec(label)?.[1] || 0);
  }

  function sources(video) {
    const result = new Map();
    if (video.srcObject || video.mediaKeys) return [];
    const current = httpUrl(video.currentSrc);
    function add(raw, type = "", label = "") {
      const url = httpUrl(raw);
      if (!url || result.size >= 12 && !result.has(url)) return;
      const previous = result.get(url);
      const format = pathFormat(url) || mimeFormat(type) || previous?.format;
      const height = (url === current ? video.videoHeight : 0) || heightFromLabel(label) || previous?.height || 0;
      result.set(url, {url, format, height, current: url === current});
    }
    add(current);
    add(video.src);
    for (const source of video.querySelectorAll(":scope > source[src]")) {
      add(source.src, source.type, source.getAttribute("data-quality") || source.getAttribute("label") ||
        source.getAttribute("res") || source.getAttribute("title") || "");
    }
    // Fallback for MSE / blob: players (HLS.js, Video.js, Shaka) only when no direct HTTP(S) video source exists.
    if (!result.size && typeof video.currentSrc === "string" && video.currentSrc.startsWith("blob:") &&
        typeof performance !== "undefined" && performance.getEntriesByType) {
      const entries = performance.getEntriesByType("resource").slice(-150).reverse();
      for (const entry of entries) {
        const ext = pathExtension(entry.name);
        if (ext === "m3u8" || ext === "mp4" || ext === "webm") {
          add(entry.name);
        }
      }
    }
    for (const track of video.querySelectorAll(":scope > track[src]")) {
      const kind = (track.kind || "subtitles").toLowerCase();
      if (!["subtitles", "captions", ""].includes(kind)) continue;
      const url = httpUrl(track.src);
      if (!url || (result.size >= 16 && !result.has(url))) continue;
      const format = subtitlePathFormat(url) || "SUB";
      const label = (track.label || track.srclang || "Subtitles").trim();
      result.set(url, {url, format, height: 0, current: false, subtitle: true, label});
    }
    return [...result.values()];
  }

  function attributes(raw) {
    const result = new Map();
    const pattern = /([A-Z0-9-]+)=("[^"\r\n]*"|[^,\r\n]+)(?:,|$)/gy;
    let position = 0;
    while (position < raw.length) {
      const match = pattern.exec(raw);
      if (!match || result.has(match[1])) throw new Error("Invalid HLS attributes");
      const value = match[2];
      result.set(match[1], value.startsWith('"') ? value.slice(1, -1) : value);
      position = pattern.lastIndex;
    }
    return result;
  }

  function parsePlaylist(body, base) {
    const cleanBody = body.charCodeAt(0) === 0xFEFF ? body.slice(1) : body;
    const lines = cleanBody.split(/\r?\n/);
    if (lines.shift() !== "#EXTM3U") throw new Error("Invalid HLS playlist");
    let pending, ended = false, duration = 0, segments = 0, firstSegment, hasMap = false;
    const variants = [];
    for (const line of lines) {
      if (!line) continue;
      if (/\p{Cc}/u.test(line)) throw new Error("Invalid HLS playlist");
      if (!line.startsWith("#")) {
        const url = httpUrl(line, base);
        if (!url || !pending) throw new Error("Invalid HLS resource");
        if (pending.variant) {
          variants.push({...pending.variant, url});
          if (variants.length > 64) throw new Error("HLS variant limit exceeded");
        } else {
          firstSegment ||= url;
          duration += pending.duration;
          if (++segments > 10_000) throw new Error("HLS segment limit exceeded");
        }
        pending = null;
        continue;
      }
      const divider = line.indexOf(":");
      const tag = divider < 0 ? line : line.slice(0, divider);
      const value = divider < 0 ? "" : line.slice(divider + 1);
      if (unsupportedTags.has(tag) || (tag === "#EXT-X-KEY" && value !== "METHOD=NONE")) {
        throw new Error("Unsupported HLS playlist");
      }
      if (tag === "#EXT-X-MAP") hasMap = true;
      if (tag === "#EXT-X-ENDLIST") ended = true;
      if (!["#EXT-X-STREAM-INF", "#EXTINF"].includes(tag)) continue;
      if (pending) throw new Error("Invalid HLS playlist");
      if (tag === "#EXT-X-STREAM-INF") {
        const data = attributes(value);
        const bandwidth = Number(data.get("BANDWIDTH"));
        const average = Number(data.get("AVERAGE-BANDWIDTH"));
        if (!Number.isSafeInteger(bandwidth) || bandwidth <= 0) throw new Error("Invalid HLS bandwidth");
        pending = {variant: {bandwidth, bitrate: Number.isSafeInteger(average) && average > 0 ? average : bandwidth,
          height: heightFromLabel(data.get("RESOLUTION") || ""), split: data.has("AUDIO") || data.has("VIDEO")}};
      } else {
        const match = /^(\d+(?:\.\d+)?),/.exec(value);
        if (!match || !Number.isFinite(Number(match[1])) || Number(match[1]) <= 0) throw new Error("Invalid HLS duration");
        pending = {duration: Number(match[1])};
      }
    }
    if (pending || variants.length && segments || !variants.length && (!ended || !segments)) {
      throw new Error("Incomplete HLS playlist");
    }
    return {variants, duration, firstSegment, hasMap};
  }

  async function readBytes(response, limit, partial = false) {
    if (!response.body) throw new Error("No media response");
    const reader = response.body.getReader();
    let size = 0;
    const chunks = [];
    try {
      while (true) {
        const {done, value} = await reader.read();
        if (done) break;
        const remaining = limit - size;
        if (!partial && value.length > remaining) throw new Error("Media response limit exceeded");
        const chunk = value.subarray(0, remaining);
        chunks.push(chunk);
        size += chunk.length;
        if (partial && size === limit) break;
      }
    } finally { reader.cancel().catch(() => {}); }
    const bytes = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) {
      bytes.set(chunk, offset);
      offset += chunk.length;
    }
    return bytes;
  }

  function get(url, signal, options = {}) {
    return fetch(url, {credentials: "omit", redirect: "error", ...options,
      signal: AbortSignal.any([signal, AbortSignal.timeout(requestTimeout)])});
  }

  async function playlist(url, signal) {
    const response = await get(url, signal);
    if (!response.ok) throw new Error("HLS playlist unavailable");
    const body = await readBytes(response, 256 * 1024);
    return parsePlaylist(new TextDecoder("utf-8", {fatal: true, ignoreBOM: true}).decode(body), url);
  }

  async function clearTransportStream(url, signal) {
    if (!url) return false;
    const response = await get(url, signal, {headers: {Range: "bytes=0-375"}});
    if (!response.ok) return false;
    const prefix = await readBytes(response, 376, true);
    return prefix.length === 376 && prefix[0] === 0x47 && prefix[188] === 0x47 &&
      !(prefix[3] & 0xc0) && !(prefix[191] & 0xc0);
  }

  async function hlsRenditions(item, signal) {
    if (pathFormat(item.url) !== "HLS") return [];
    const root = await playlist(item.url, signal);
    if (!root.variants.length) {
      if (root.hasMap) return [{...item, format: "HLS · fMP4"}];
      return await clearTransportStream(root.firstSegment, signal) ? [{...item, format: "HLS · MPEG-TS"}] : [];
    }
    const variants = root.variants.filter(variant => !variant.split && pathFormat(variant.url) === "HLS")
      .sort((a, b) => b.height - a.height || b.bandwidth - a.bandwidth).slice(0, 12);
    const results = await Promise.allSettled(variants.map(async variant => {
      const child = await playlist(variant.url, signal);
      if (!child.hasMap && !await clearTransportStream(child.firstSegment, signal)) return null;
      const estimated = Math.round(child.duration * variant.bitrate / 8);
      return {url: variant.url, format: child.hasMap ? "HLS · fMP4" : "HLS · MPEG-TS",
        height: variant.height, bitrate: variant.bitrate,
        bytes: Number.isSafeInteger(estimated) && estimated > 0 ? estimated : undefined, estimated: true};
    }));
    return results.flatMap(result => result.status === "fulfilled" && result.value ? [result.value] : []);
  }

  async function subtitleRendition(item, signal) {
    const response = await get(item.url, signal, {method: "HEAD"}).catch(() => null);
    if (response && [404, 410].includes(response.status)) return [];
    if (response && !response.ok && ![405, 501].includes(response.status)) return [];
    const suppliedType = response?.ok ? response.headers.get("content-type") : "";
    if (suppliedType && !/^(?:text\/(?:vtt|plain|srt|x-ssa|x-ass)|application\/(?:x-subrip|ttml\+xml|octet-stream))(?:;|$)/i.test(suppliedType)) {
      return [];
    }
    const format = subtitleMimeFormat(suppliedType) || item.format || "SUB";
    const length = Number(response?.headers.get("content-length"));
    const bytes = response?.status === 200 && Number.isSafeInteger(length) && length > 0 ? length : undefined;
    return [{...item, format, bytes, subtitle: true}];
  }

  async function directRendition(item, signal) {
    const response = await get(item.url, signal, {method: "HEAD"}).catch(() => null);
    if (response && [404, 410].includes(response.status)) return [];
    if (response && !response.ok && ![405, 501].includes(response.status)) return [];
    const suppliedType = response?.ok ? response.headers.get("content-type") : "";
    const format = mimeFormat(suppliedType) || item.format;
    if (!format || format === "HLS") return [];
    if (suppliedType && !/^video\/|^application\/(?:octet-stream|ogg)(?:;|$)/i.test(suppliedType)) return [];
    const length = Number(response?.headers.get("content-length"));
    const encoding = response?.headers.get("content-encoding");
    const complete = response?.status === 200 && !response.headers.has("content-range") &&
      (encoding?.toLowerCase() === "identity" || (!encoding && new URL(item.url).origin === location.origin));
    const bytes = complete && Number.isSafeInteger(length) && length > 0 ? length : undefined;
    return [{...item, format, bytes}];
  }

  async function inspect(items, signal) {
    const results = await Promise.allSettled(items.map(item =>
      item.subtitle ? subtitleRendition(item, signal) :
      item.format === "HLS" ? hlsRenditions(item, signal) : directRendition(item, signal)));
    const unique = new Map();
    for (const result of results) {
      if (result.status !== "fulfilled") continue;
      for (const option of result.value) if (!unique.has(option.url)) unique.set(option.url, option);
    }
    return [...unique.values()].sort((a, b) =>
      Number(!!a.subtitle) - Number(!!b.subtitle) ||
      b.height - a.height ||
      Number(!!b.current) - Number(!!a.current)).slice(0, 16);
  }

  function details(item) {
    const quality = item.subtitle ? (item.label || "Subtitles") :
      item.height ? `${item.height}p` : item.bitrate ? `${new Intl.NumberFormat(undefined,
        {maximumFractionDigits: 1}).format(item.bitrate / 1_000_000)} Mb/s` : "Quality unknown";
    if (!item.bytes) return {quality, size: "Size unknown"};
    const unit = item.bytes >= 1e9 ? 3 : item.bytes >= 1e6 ? 2 : item.bytes >= 1e3 ? 1 : 0;
    const amount = new Intl.NumberFormat(undefined, {maximumFractionDigits: unit ? 1 : 0})
      .format(item.bytes / (1000 ** unit));
    return {quality, size: `${amount} ${["B", "kB", "MB", "GB"][unit]}${item.estimated ? " (estimated)" : ""}`};
  }

  return {httpUrl, sitePattern, sources, pathFormat, parsePlaylist, inspect, details};
})();
