"use strict";

globalThis.velogetDriveRelay = (() => {
  const {api, driveRelaySource, driveRelayPermission, request} = globalThis.wayline;
  const chunkLimit = 256 * 1024;
  const stopped = signal => { if (signal?.aborted) throw new Error("Drive transfer cancelled."); };
  const wait = (ms, signal) => new Promise((resolve, reject) => {
    stopped(signal);
    const cancelled = () => { clearTimeout(timer); reject(new Error("Drive transfer cancelled.")); };
    const timer = setTimeout(() => { signal?.removeEventListener("abort", cancelled); resolve(); }, ms);
    signal?.addEventListener("abort", cancelled, {once: true});
  });

  function base64(bytes) {
    const parts = [];
    for (let index = 0; index < bytes.length; index += 8192) {
      parts.push(String.fromCharCode(...bytes.subarray(index, index + 8192)));
    }
    return btoa(parts.join(""));
  }

  async function transfer({url, receipt, bytes = null, config, signal, onProgress = () => {}, onState = () => {}}) {
    const source = driveRelaySource(url);
    if (!source || !/^[0-9a-f]{32}$/.test(receipt)) throw new Error("This is not a verified Drive download source.");
    const send = payload => request("/v1/drive", {receipt, ...payload}, config, 10_000);
    let reader;
    try {
      if (!await api.permissions.contains(driveRelayPermission)) throw new Error("Connect Google Drive to allow this transfer.");
      onState("Waiting for your choice in VeloGet…");
      const expires = Date.now() + 10 * 60_000;
      while (true) {
        stopped(signal);
        if (Date.now() >= expires) throw new Error("The VeloGet prompt expired. Retry this download.");
        const status = await send({op: "status"});
        if (status.state === "ready") break;
        if (status.state !== "pending") throw new Error("The download was cancelled or stopped in VeloGet.");
        await wait(400, signal);
      }
      stopped(signal);
      if (!await api.permissions.contains(driveRelayPermission)) throw new Error("Google Drive permission was removed.");
      onState("Receiving your Drive file in VeloGet…");
      const response = await fetch(source.url, {method: "GET", credentials: "include", redirect: "error",
        cache: "no-store", referrerPolicy: "no-referrer", signal});
      const returned = driveRelaySource(response.url);
      if (response.status !== 200 || response.redirected || !returned || returned.id !== source.id) {
        throw new Error("Drive did not return the requested file directly. Open a fresh download link and try again.");
      }
      const type = response.headers.get("content-type") || "";
      if (/\b(?:text\/html|application\/xhtml\+xml)\b/i.test(type)) {
        throw new Error("Drive returned a sign-in or confirmation page instead of the file. Open Drive and try a fresh download.");
      }
      const rawLength = response.headers.get("content-length");
      const length = rawLength && /^\d+$/.test(rawLength) ? Number(rawLength) : null;
      const expected = Number.isSafeInteger(bytes) && bytes > 0 ? bytes : null;
      if (length !== null && (!Number.isSafeInteger(length) || (expected !== null && length !== expected))) {
        throw new Error("Drive returned a different file size. Retry with a fresh download link.");
      }
      if (!response.body?.getReader) throw new Error("Drive did not return a readable file.");
      reader = response.body.getReader();
      let offset = 0;
      let prefix = new Uint8Array(0);
      let checked = false;
      const push = async value => {
        for (let start = 0; start < value.length; start += chunkLimit) {
          stopped(signal);
          if (!await api.permissions.contains(driveRelayPermission)) throw new Error("Google Drive permission was removed.");
          const part = value.subarray(start, start + chunkLimit);
          if (!Number.isSafeInteger(offset + part.length) || (expected !== null && offset + part.length > expected)) {
            throw new Error("Drive sent more data than the requested file.");
          }
          const data = base64(part);
          let retries = 0;
          while (true) {
            stopped(signal);
            const reply = await send({op: "push", offset, data});
            if (reply.state === "ready") break;
            if (reply.state !== "busy" || ++retries > 300) throw new Error("VeloGet stopped accepting file data. Retry this download.");
            await wait(100, signal);
          }
          offset += part.length;
          onProgress(offset, expected ?? length);
        }
      };
      const inspect = async () => {
        const text = new TextDecoder().decode(prefix).replace(/^\uFEFF/, "").trimStart();
        if (/^(?:<!doctype\s+html\b|<html\b|<head\b|<body\b)/i.test(text)) {
          throw new Error("Drive returned a webpage instead of the file. Try a fresh Drive download link.");
        }
        checked = true;
        await push(prefix);
        prefix = new Uint8Array(0);
      };
      while (true) {
        stopped(signal);
        const {value, done} = await reader.read();
        if (done) break;
        if (!(value instanceof Uint8Array)) throw new Error("Drive returned invalid file data.");
        if (!checked) {
          const count = Math.min(512 - prefix.length, value.length);
          const joined = new Uint8Array(prefix.length + count);
          joined.set(prefix); joined.set(value.subarray(0, count), prefix.length); prefix = joined;
          if (prefix.length < 512) continue;
          await inspect();
          await push(value.subarray(count));
        } else await push(value);
      }
      if (!checked) await inspect();
      if ((expected !== null && offset !== expected) || (length !== null && offset !== length)) {
        throw new Error("The Drive connection ended before the complete file arrived.");
      }
      stopped(signal);
      const finished = await send({op: "finish", offset});
      if (finished.state !== "received") throw new Error("VeloGet could not confirm receipt of the file.");
      return {bytes: offset};
    } catch (error) {
      await reader?.cancel().catch(() => {});
      await send({op: "abort"}).catch(() => {});
      throw error;
    } finally { reader?.releaseLock(); }
  }

  return {transfer};
})();
