"use strict";

// Real headless Chrome E2E test verifying strict handoff, including a tiny Drive
// file left at its verification-failure prompt beyond Chrome's 16-second timeout.
// Pass a packaged Chromium directory as argv[2] to test the MSI/installer bundle extension.
const assert = require("node:assert/strict");
const {spawn} = require("node:child_process");
const {cpSync, mkdtempSync, mkdirSync, readFileSync, writeFileSync, readdirSync, statSync, rmSync} = require("node:fs");
const {createServer} = require("node:http");
const {tmpdir} = require("node:os");
const path = require("node:path");
const {setTimeout: delay} = require("node:timers/promises");

const chromePath = process.env.CHROME_PATH || "C:/Program Files/Google/Chrome/Application/chrome.exe";
const testToken = "veloget-takeover-e2e-token";
const extension = process.argv[2] ? path.resolve(process.argv[2]) : path.join(__dirname, "browser-extension");

async function until(read, description, triesLimit = 600) {
  for (let tries = 0; tries < triesLimit; tries++) {
    const value = await read();
    if (value) return value;
    await delay(100);
  }
  throw new Error(`Timed out waiting for ${description}`);
}

function launch(profile) {
  const proc = spawn(chromePath, [
    "--headless=new", "--disable-gpu", "--disable-background-networking", "--no-first-run",
    "--remote-debugging-pipe", "--enable-unsafe-extension-debugging", `--user-data-dir=${profile}`,
  ], {windowsHide: true, stdio: ["ignore", "ignore", "pipe", "pipe", "pipe"]});
  const exited = new Promise(resolve => proc.once("exit", resolve));
  let id = 0, buffer = "", stderr = "";
  proc.stderr.setEncoding("utf8");
  proc.stderr.on("data", chunk => { stderr = (stderr + chunk).slice(-2000); });
  const pending = new Map();
  proc.stdio[4].setEncoding("utf8");
  proc.stdio[4].on("data", chunk => {
    buffer += chunk;
    while (buffer.includes("\0")) {
      const end = buffer.indexOf("\0");
      const message = JSON.parse(buffer.slice(0, end));
      buffer = buffer.slice(end + 1);
      pending.get(message.id)?.(message);
    }
  });
  function call(method, params = {}, sessionId) {
    const request = ++id;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        pending.delete(request);
        reject(new Error(`${method} timed out${stderr && `\n${stderr}`}`));
      }, 45_000);
      pending.set(request, response => {
        clearTimeout(timer);
        pending.delete(request);
        if (response.error) reject(new Error(response.error.message));
        else resolve(response.result);
      });
      proc.stdio[3].write(JSON.stringify({id: request, method, params, sessionId}) + "\0");
    });
  }
  async function open(url) {
    const {targetId} = await call("Target.createTarget", {url});
    const {sessionId} = await call("Target.attachToTarget", {targetId, flatten: true});
    return {targetId, sessionId};
  }
  async function evaluate(tab, expression, userGesture = false) {
    const result = await call("Runtime.evaluate", {expression, userGesture, awaitPromise: true, returnByValue: true}, tab.sessionId);
    if (result.exceptionDetails) {
      throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
    }
    return result.result.value;
  }
  async function close() {
    try { await call("Browser.close"); } catch { proc.kill(); }
    await exited;
  }
  return {call, open, evaluate, close};
}

async function run() {
  const tempRoot = mkdtempSync(path.join(tmpdir(), "vg-e2e-takeover-"));
  const profileDir = path.join(tempRoot, "profile");
  const downloadDir = path.join(tempRoot, "downloads");
  const fixtureExtension = path.join(tempRoot, "extension");
  cpSync(extension, fixtureExtension, {recursive: true});
  // Test the shipped logic against a local Drive-shaped endpoint. The installed
  // production extension retains its exact Google hostname checks.
  const takeoverPath = path.join(fixtureExtension, "takeover.js");
  const takeover = readFileSync(takeoverPath, "utf8");
  assert.ok(takeover.includes('url.hostname === "drive.usercontent.google.com"'));
  writeFileSync(takeoverPath, takeover.replace('url.hostname === "drive.usercontent.google.com"', 'url.hostname === "127.0.0.1"'));
  mkdirSync(downloadDir);
  mkdirSync(path.join(profileDir, "Default"), {recursive: true});
  // Configure real Chrome DownloadPrefs (so onDeterminingFilename behaves identically to user Chrome).
  writeFileSync(path.join(profileDir, "Default", "Preferences"), JSON.stringify({
    download: {default_directory: downloadDir, prompt_for_download: false},
    profile: {default_content_setting_values: {automatic_downloads: 1}},
  }));

  const payload = Buffer.alloc(187546, 65);
  const privatePayload = Buffer.alloc(1024, 65);
  const receipts = new Map();
  const ops = [];
  let seq = 0, privateAttempts = 0, takeoverReady = false, sentPrivate = 0;
  let server, browser;

  try {
    server = createServer(async (req, res) => {
      const cleanPath = req.url.split("?")[0];
      if (cleanPath === "/v1/pair" && req.method === "POST") {
        const origin = String(req.headers.origin || "");
        assert.match(origin, /^chrome-extension:\/\/[a-p]{32}$/);
        assert.equal(req.headers["x-wayline-client"], "veloget-extension");
        ops.push({op: "pair"});
        return res.writeHead(200, {
          "Content-Type": "application/json",
          "Access-Control-Allow-Origin": origin,
        }).end(JSON.stringify({ok: true, token: testToken, version: "2.0.5", port, takeover: true}));
      }
      if (cleanPath === "/v1/ping") {
        const origin = String(req.headers.origin || "");
        if (req.method === "POST") {
          takeoverReady = true;
          ops.push({op: "ping", takeover: true});
        }
        return res.writeHead(200, {
          "Content-Type": "application/json",
          ...(origin ? {"Access-Control-Allow-Origin": origin} : {}),
        }).end(JSON.stringify({ok: true, version: "2.0.5", takeover: true}));
      }
      if (cleanPath === "/v1/takeover" && req.method === "POST") {
        assert.equal(req.headers["x-wayline-token"], testToken);
        const chunks = [];
        for await (const chunk of req) chunks.push(chunk);
        const body = JSON.parse(Buffer.concat(chunks).toString("utf8"));
        ops.push(body);
        if (body.op === "prepare") {
          assert.equal(takeoverReady, true, "the bridge must advertise takeover support before strict preparation");
          assert.equal(body.confirm, true);
          assert.equal(body.strict, true);
          if (body.filename === "private-drive.zip" && ++privateAttempts === 1) {
            return res.writeHead(409, {"Content-Type": "application/json"})
              .end('{"error":"This private Google Drive download cannot be verified"}');
          }
          // Simulate slow network verification latency (250 ms) — smaller/fast files finish locally much faster.
          await delay(250);
          const receipt = String(++seq).padStart(32, "a");
          receipts.set(receipt, {
            filename: body.filename,
            url: body.url,
            bytes: body.bytes,
            statusMode: body.filename === "keep.zip" ? "failed"
              : (body.filename === "claimed.iso" || body.filename === "ZoomInstallerFull.exe" || body.filename === "shopledger-legacy-workshop-main.zip") ? "claimed"
              : body.filename === "cancelled.srt" ? "cancelled"
              : "ready",
            statusCalls: 0,
            activated: false,
            acked: false,
            abandoned: false,
          });
          return res.writeHead(200, {"Content-Type": "application/json"}).end(JSON.stringify({
            receipt,
            mode: "exclusive",
            ...(body.confirm ? {confirm: true} : {}),
          }));
        }
        if (body.op === "blocked") return res.writeHead(200, {"Content-Type": "application/json"}).end('{"state":"blocked"}');
        const entry = receipts.get(body.receipt);
        if (!entry) return res.writeHead(404, {"Content-Type": "application/json"}).end('{"error":"missing"}');
        if (body.op === "commit") return res.writeHead(200, {"Content-Type": "application/json"}).end('{"state":"queued"}');
        if (body.op === "status") {
          entry.statusCalls += 1;
          return res.writeHead(200, {"Content-Type": "application/json"}).end(JSON.stringify({state: entry.statusMode}));
        }
        if (body.op === "activate") {
          entry.activated = true;
          return res.writeHead(200, {"Content-Type": "application/json"}).end('{"state":"active"}');
        }
        if (body.op === "ack") {
          entry.acked = true;
          return res.writeHead(200, {"Content-Type": "application/json"}).end('{"state":"closed"}');
        }
        if (body.op === "abandon") {
          entry.abandoned = true;
          return res.writeHead(200, {"Content-Type": "application/json"}).end('{"state":"closed"}');
        }
      }
      if (cleanPath === "/page") {
        return res.writeHead(200, {"Content-Type": "text/html"}).end(`<!doctype html>
          <a id="srt" href="/subTitles/the-further-mis-adventures-of-cliff-booth-persian-movieland.af.srt" download>srt</a>
          <a id="iso" href="/ubuntu.iso" download>iso</a>
          <a id="claimed" href="/claimed.iso" download>claimed</a>
          <a id="cancelled" href="/cancelled.srt" download>cancelled</a>
          <a id="exe" href="/ZoomInstallerFull.exe" download>exe</a>
          <a id="gdrive" href="/download?id=shop123&export=download">gdrive</a>
          <a id="private-drive" href="/download?id=private&export=download">private Drive</a>
          <a id="zip" href="/keep.zip" download>zip</a>
          <a id="html" href="/doc.html" download="doc.html">html</a>`);
      }
      if (cleanPath === "/ZoomInstallerFull.exe") {
        const total = 2 * 1024 * 1024;
        res.writeHead(200, {"Content-Type": "application/octet-stream", "Content-Length": total});
        const chunk = Buffer.alloc(65536, 0x4d);
        for (let sent = 0; sent < total; sent += chunk.length) {
          if (res.destroyed) break;
          res.write(chunk);
          await delay(30);
        }
        if (!res.destroyed) res.end();
        return;
      }
      if (cleanPath === "/download") {
        const content = req.url.includes("id=private") ? privatePayload : payload;
        if (content === privatePayload) res.once("finish", () => { sentPrivate += content.length; });
        return res.writeHead(200, {
          "Content-Type": "application/zip",
          "Content-Disposition": req.url.includes("id=private") ? 'attachment; filename="private-drive.zip"' :
            'attachment; filename="shopledger-legacy-workshop-main.zip"',
          "Content-Length": content.length,
        }).end(content);
      }
      if (cleanPath.endsWith(".srt") || cleanPath.endsWith(".iso") || cleanPath.endsWith(".zip")) {
        const name = cleanPath.split("/").pop();
        return res.writeHead(200, {
          "Content-Type": "application/octet-stream",
          "Content-Disposition": `attachment; filename="${name}"`,
          "Content-Length": payload.length,
        }).end(payload);
      }
      if (cleanPath === "/doc.html") {
        const html = "<!doctype html><p>Page</p>";
        return res.writeHead(200, {"Content-Type": "text/html", "Content-Length": html.length}).end(html);
      }
      return res.writeHead(404).end();
    });
    await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
    const port = server.address().port;
    const base = `http://127.0.0.1:${port}`;

    browser = launch(profileDir);
    const {id: extId} = await browser.call("Extensions.loadUnpacked", {path: fixtureExtension});
    const popup = await browser.open(`chrome-extension://${extId}/popup.html`);
    await until(() => browser.evaluate(popup, "!!document.querySelector('#token')"), "extension popup ready");
    // 0. Zero-config auto-pairing via /v1/pair (starting with empty token, pointing at our mock port)
    await browser.evaluate(popup, `chrome.storage.local.set({
      token: "",
      port: ${port},
      automatic: true,
      automaticSince: 0,
      captureAll: true, strict: true
    }).then(() => true)`);
    const pairReply = await browser.evaluate(popup, `chrome.runtime.sendMessage({type: 'wayline-pair', port: ${port}})`);
    assert.equal(pairReply?.ok, true, `Auto-pair failed: ${JSON.stringify(pairReply)}`);
    assert.equal(pairReply?.token, testToken);
    const tok = await browser.evaluate(popup, "chrome.storage.local.get('token').then(v => v.token)");
    assert.equal(tok, testToken);
    const capabilities = await browser.evaluate(popup,
      "globalThis.wayline.settings().then(config => globalThis.wayline.ping(config))");
    assert.equal(capabilities.takeover, true);

    const page = await browser.open(`${base}/page`);
    await until(() => browser.evaluate(page, "document.readyState === 'complete' && !!document.querySelector('#srt')"), "fixture loaded");
    // Give the MV3 service worker a brief moment to settle after storage write.
    await delay(200);

    // 1. Fast 183 KB .srt subtitle must be captured automatically by VeloGet and NOT saved by Chrome
    await browser.evaluate(page, 'document.getElementById("srt").click()', true);
    try {
      await until(() => [...receipts.values()].some(r => r.filename.endsWith(".srt") && r.acked), "srt handoff complete");
    } catch (err) {
      const diag = await browser.evaluate(popup, 'chrome.storage.session.get("waylineDiagnostics").then(JSON.stringify)').catch(() => "");
      const localSt = await browser.evaluate(popup, 'chrome.storage.local.get(null).then(JSON.stringify)').catch(() => "");
      const dls = await browser.evaluate(popup, 'chrome.downloads.search({}).then(JSON.stringify)').catch(() => "");
      throw new Error(`${err.message}\nops=${JSON.stringify(ops)}\nlocal=${localSt}\ndiag=${diag}\ndls=${dls}`);
    }

    // 2. Disk image .iso must be captured with confirm: true and NOT saved by Chrome
    await browser.evaluate(page, 'document.getElementById("iso").click()', true);
    await until(() => [...receipts.values()].some(r => r.filename === "ubuntu.iso" && r.acked), "iso handoff complete");
    const isoPrep = ops.find(o => o.op === "prepare" && o.filename === "ubuntu.iso");
    assert.equal(isoPrep.confirm, true);

    // 2b. Claimed prompt (dialog open) & Cancelled in VeloGet -> Chrome must cancel & erase with ZERO fallback/history
    await browser.evaluate(page, 'document.getElementById("claimed").click()', true);
    await until(() => [...receipts.values()].some(r => r.filename === "claimed.iso" && r.acked), "claimed iso cleared in Chrome");
    const claimedEntry = [...receipts.values()].find(r => r.filename === "claimed.iso");
    assert.equal(claimedEntry.abandoned, false);
    assert.equal(claimedEntry.activated, false);

    await browser.evaluate(page, 'document.getElementById("cancelled").click()', true);
    await until(() => [...receipts.values()].some(r => r.filename === "cancelled.srt" && r.acked), "cancelled srt cleared in Chrome");
    const cancelledEntry = [...receipts.values()].find(r => r.filename === "cancelled.srt");
    assert.equal(cancelledEntry.abandoned, false);
    assert.equal(cancelledEntry.activated, false);

    // 2c. Streaming .exe and Content-Disposition .zip claimed by desktop -> cancelled with ZERO files left on disk
    await browser.evaluate(page, 'document.getElementById("exe").click()', true);
    await until(() => [...receipts.values()].some(r => r.filename === "ZoomInstallerFull.exe" && r.acked), "streaming exe cleared in Chrome");
    const exeEntry = [...receipts.values()].find(r => r.filename === "ZoomInstallerFull.exe");
    assert.equal(exeEntry.abandoned, false);

    await browser.evaluate(page, 'document.getElementById("gdrive").click()', true);
    await until(() => [...receipts.values()].some(r => r.filename === "shopledger-legacy-workshop-main.zip" && r.acked), "Content-Disposition zip cleared in Chrome");
    const gdriveEntry = [...receipts.values()].find(r => r.filename === "shopledger-legacy-workshop-main.zip");
    assert.equal(gdriveEntry.abandoned, false);

    async function attention() {
      const target = await until(async () => (await browser.call("Target.getTargets")).targetInfos
        .find(target => target.url.startsWith(`chrome-extension://${extId}/fallback.html#`)), "attention prompt");
      const attached = await browser.call("Target.attachToTarget", {targetId: target.targetId, flatten: true});
      const tab = {sessionId: attached.sessionId};
      await until(() => browser.evaluate(tab, 'document.getElementById("cancel")?.disabled === false'), "attention ready");
      assert.equal(await browser.evaluate(tab, 'document.getElementById("browser").hidden'), true);
      return {tab, target};
    }

    // Regression: Chrome used to complete fully buffered files about 16 seconds
    // after pause. A verification failure must cancel native ownership instead.
    await browser.evaluate(page, 'document.getElementById("private-drive").click()', true);
    const failed = await attention();
    await delay(19_000);
    const privateUrl = `${base}/download?id=private&export=download`;
    const nativePrivate = await browser.evaluate(popup,
      `chrome.downloads.search({}).then(items => items.find(item => item.url === ${JSON.stringify(privateUrl)}))`);
    assert.ok(nativePrivate, "the cancelled native Drive transfer must remain identifiable before retry");
    assert.equal(nativePrivate.state, "interrupted", "the native transfer must be cancelled beyond Chrome's completion deadline");
    assert.equal(nativePrivate.error, "USER_CANCELED");
    assert.equal(nativePrivate.canResume, false);
    assert.equal(nativePrivate.totalBytes, privatePayload.length);
    // Chrome can reset bytesReceived to zero after cancellation. Check that the
    // entire response was sent and no second native request was made.
    assert.equal(sentPrivate, privatePayload.length);
    assert.deepEqual(readdirSync(downloadDir), [], "waiting at the attention prompt must never save a browser file");
    await browser.evaluate(failed.tab, 'document.getElementById("retry").click()', true);
    await until(() => [...receipts.values()].some(r => r.filename === "private-drive.zip" && r.acked), "private Drive retried in VeloGet");
    const retriedPrivate = [...receipts.values()].find(r => r.filename === "private-drive.zip" && r.acked);
    assert.equal(retriedPrivate.bytes, privatePayload.length);
    assert.equal(retriedPrivate.activated, true);
    assert.equal(readdirSync(downloadDir).includes("private-drive.zip"), false);
    assert.equal(ops.filter(op => op.op === "prepare" && op.filename === "private-drive.zip").length, 2);
    await browser.call("Target.closeTarget", {targetId: failed.target.targetId});

    // A desktop refusal opens retry/cancel, and explicit cancel leaves no browser file.
    await browser.evaluate(page, 'document.getElementById("zip").click()', true);
    const refused = await attention();
    await browser.evaluate(refused.tab, 'document.getElementById("cancel").click()', true);
    await until(() => browser.evaluate(popup, 'chrome.downloads.search({}).then(items => items.some(i => (i.filename || i.url).endsWith("keep.zip") && i.state === "interrupted"))'), "cancelled ZIP");
    assert.equal(readdirSync(downloadDir).includes("keep.zip"), false);
    await browser.call("Target.closeTarget", {targetId: refused.target.targetId});

    // Active HTML is held for an explanation. Closing the prompt cancels it.
    await browser.evaluate(page, 'document.getElementById("html").click()', true);
    const html = await attention();
    assert.equal(await browser.evaluate(html.tab, 'document.getElementById("retry").disabled'), true);
    await browser.call("Target.closeTarget", {targetId: html.target.targetId});
    await until(() => browser.evaluate(popup, 'chrome.downloads.search({}).then(items => items.some(i => (i.filename || i.url).endsWith("doc.html") && i.state === "interrupted"))'), "HTML cancelled on closing prompt");
    assert.equal(readdirSync(downloadDir).includes("doc.html"), false);
    assert.equal(ops.some(o => o.op === "prepare" && String(o.filename).endsWith(".html")), false);

    // Final disk & history check: .srt, .iso, claimed.iso, cancelled.srt do NOT exist on disk or in Chrome history
    // Chrome reports "interrupted" before its file thread unlinks staging files.
    await until(() => !readdirSync(downloadDir).some(f => /\.(tmp|crdownload)$/i.test(f)),
      "Chrome to clean cancelled temporary files", 100);
    const savedFiles = readdirSync(downloadDir);
    assert.deepEqual(savedFiles, [], "strict handoff must leave no saved browser files");
    assert.equal(savedFiles.some(f => f.endsWith(".srt") || f.endsWith(".iso") || f.endsWith(".exe") || f.includes("shopledger") || f.endsWith(".crdownload") || f.endsWith(".tmp")), false,
      `Unexpected files left in Chrome download dir: ${JSON.stringify(savedFiles)}`);
    const historyItems = await browser.evaluate(popup, "chrome.downloads.search({})");
    assert.equal(historyItems.some(h => /movie\.srt|ubuntu\.iso|claimed\.iso|cancelled\.srt|ZoomInstallerFull\.exe|shopledger/i.test(h.filename || h.url || "")), false,
      `Cancelled/claimed items leaked into Chrome history: ${JSON.stringify(historyItems)}`);

    console.log("Chrome real download takeover E2E passed (auto-pair, fast files, 19-second buffered Drive regression, retry, explicit cancellation, and closed-tab cancellation).");
  } finally {
    if (browser) await browser.close();
    if (server) {
      server.closeAllConnections();
      await new Promise(resolve => server.close(resolve));
    }
    rmSync(tempRoot, {recursive: true, force: true, maxRetries: 5, retryDelay: 200});
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
