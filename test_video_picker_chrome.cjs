"use strict";

// Run with Node.js and ffmpeg. CHROME_PATH can override the installed Chrome binary.
// Pass a packaged Chromium directory to test it in place of the source extension.
const assert = require("node:assert/strict");
const {spawn, spawnSync} = require("node:child_process");
const {mkdtempSync, readFileSync, rmSync} = require("node:fs");
const {createServer} = require("node:http");
const {tmpdir} = require("node:os");
const path = require("node:path");
const {setTimeout: delay} = require("node:timers/promises");

const chromePath = process.env.CHROME_PATH || "C:/Program Files/Google/Chrome/Application/chrome.exe";
const testToken = "veloget-video-picker-fixture";
const extension = process.argv[2] ? path.resolve(process.argv[2]) : path.join(__dirname, "browser-extension");
const hostSelector = "[data-veloget-video-picker]";

async function until(read, description) {
  for (let tries = 0; tries < 80; tries++) {
    const value = await read();
    if (value) return value;
    await delay(125);
  }
  throw new Error(`Timed out waiting for ${description}`);
}

function makeVideos(directory) {
  const files = {};
  for (const [name, dimensions] of [["first", "640x360"], ["second", "320x240"], ["clip", "320x240"]]) {
    const encoding = name === "clip" ? ["-c:v", "libvpx-vp9"] : ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart"];
    const suffix = name === "clip" ? "webm" : "mp4";
    const filename = `${name}.${suffix}`;
    const result = spawnSync("ffmpeg", ["-loglevel", "error", "-f", "lavfi", "-i", `testsrc2=size=${dimensions}:rate=12`,
      "-t", "3", "-an", ...encoding, filename], {cwd: directory, encoding: "utf8"});
    assert.equal(result.status, 0, result.stderr || result.error?.message);
    files[filename] = readFileSync(path.join(directory, filename));
  }
  const result = spawnSync("ffmpeg", ["-loglevel", "error", "-i", "first.mp4", "-c", "copy", "-f", "mpegts", "segment.ts"],
    {cwd: directory, encoding: "utf8"});
  assert.equal(result.status, 0, result.stderr || result.error?.message);
  files["segment.ts"] = readFileSync(path.join(directory, "segment.ts"));
  return files;
}

function launch(profile) {
  const process = spawn(chromePath, ["--headless=new", "--disable-gpu", "--disable-background-networking", "--no-first-run",
    "--remote-debugging-pipe", "--enable-unsafe-extension-debugging", "--window-size=1050,900", `--user-data-dir=${profile}`],
  {windowsHide: true, stdio: ["ignore", "ignore", "pipe", "pipe", "pipe"]});
  const exited = new Promise(resolve => process.once("exit", resolve));
  let id = 0, buffer = "", stderr = "";
  process.stderr.setEncoding("utf8");
  process.stderr.on("data", chunk => { stderr = (stderr + chunk).slice(-2000); });
  const pending = new Map();
  process.stdio[4].setEncoding("utf8");
  process.stdio[4].on("data", chunk => {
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
        const command = params.expression ? `${method}: ${params.expression.slice(0, 120)}` : method;
        reject(new Error(`${command} timed out${stderr && `\n${stderr}`}`));
      }, 12_000);
      pending.set(request, response => {
        clearTimeout(timer);
        pending.delete(request);
        if (response.error) reject(new Error(response.error.message));
        else resolve(response.result);
      });
      process.stdio[3].write(JSON.stringify({id: request, method, params, sessionId}) + "\0");
    });
  }
  async function open(url) {
    const {targetId} = await call("Target.createTarget", {url});
    const {sessionId} = await call("Target.attachToTarget", {targetId, flatten: true});
    return {targetId, sessionId};
  }
  async function evaluate(tab, expression, userGesture = false) {
    const result = await call("Runtime.evaluate", {expression, userGesture, awaitPromise: true, returnByValue: true}, tab.sessionId);
    if (result.exceptionDetails) throw new Error(result.exceptionDetails.exception?.description || result.exceptionDetails.text);
    return result.result.value;
  }
  async function readShadow(tab, index, fn) {
    const {root} = await call("DOM.getDocument", {}, tab.sessionId);
    const {nodeIds} = await call("DOM.querySelectorAll", {nodeId: root.nodeId, selector: hostSelector}, tab.sessionId);
    const {node} = await call("DOM.describeNode", {nodeId: nodeIds[index], depth: 1, pierce: true}, tab.sessionId);
    const {object} = await call("DOM.resolveNode", {backendNodeId: node.shadowRoots[0].backendNodeId}, tab.sessionId);
    const result = await call("Runtime.callFunctionOn", {objectId: object.objectId, functionDeclaration: fn.toString(), returnByValue: true}, tab.sessionId);
    assert(!result.exceptionDetails, JSON.stringify(result.exceptionDetails));
    return result.result.value;
  }
  async function click(tab, point) {
    for (const type of ["mousePressed", "mouseReleased"]) {
      await call("Input.dispatchMouseEvent", {type, ...point, button: "left", clickCount: 1}, tab.sessionId);
    }
  }
  async function close() {
    try { await call("Browser.close"); } catch { process.kill(); }
    await exited;
  }
  return {call, open, evaluate, readShadow, click, close};
}

async function run() {
  const temporary = mkdtempSync(path.join(tmpdir(), "veloget-chrome-video-"));
  let server, browser;
  try {
    const files = makeVideos(temporary);
    const sent = [];
    const manifests = {
      "master.m3u8": "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=675000,AVERAGE-BANDWIDTH=600000,RESOLUTION=1280x720\nclear.m3u8\n" +
        "#EXT-X-STREAM-INF:BANDWIDTH=1400000,RESOLUTION=1920x1080\nprotected.m3u8\n",
      "clear.m3u8": "#EXTM3U\n#EXTINF:3,\nsegment.ts\n#EXT-X-ENDLIST\n",
      "protected.m3u8": "#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"key\"\n#EXTINF:3,\nsegment.ts\n#EXT-X-ENDLIST\n",
    };
    server = createServer(async (req, res) => {
      const name = req.url.split("?")[0].slice(1);
      if (name === "v1/urls" && req.method === "POST" && req.headers["x-wayline-token"] === testToken) {
        const chunks = [];
        for await (const chunk of req) chunks.push(chunk);
        sent.push(JSON.parse(Buffer.concat(chunks)));
        return res.writeHead(200, {"Content-Type": "application/json"}).end('{"accepted":1}');
      }
      if (name === "fixture") {
        return res.writeHead(200, {"Content-Type": "text/html"}).end(`<!doctype html>
          <video id="first" width="400" height="225" controls muted loop preload="metadata">
            <source src="/first.mp4" type="video/mp4"><source src="/master.m3u8" type="application/vnd.apple.mpegurl">
            <track kind="subtitles" label="English" srclang="en" src="/subs.vtt">
          </video><video id="second" width="360" height="225" controls muted loop preload="metadata" src="/second.mp4"></video>
          <p><iframe id="same" src="/frame" width="420" height="235"></iframe>
          <iframe id="cross" src="http://localhost:${server.address().port}/frame" width="420" height="235"></iframe></p>
          <script>window.addEventListener('message',event => { if(event.source === document.querySelector('#cross').contentWindow) window.crossCount=event.data; });</script>`);
      }
      if (name === "frame") {
        return res.writeHead(200, {"Content-Type": "text/html"}).end(`<!doctype html>
          <video src="/first.mp4" muted autoplay loop width="380" height="210"></video>
          <script>setInterval(() => parent.postMessage(document.querySelectorAll('${hostSelector}').length,'*'),100);</script>`);
      }
      if (name === "subs.vtt") {
        const vtt = "WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nHello VeloGet\n";
        return res.writeHead(200, {"Content-Type": "text/vtt", "Content-Length": vtt.length}).end(vtt);
      }
      if (manifests[name]) return res.writeHead(200, {"Content-Type": "application/vnd.apple.mpegurl"}).end(manifests[name]);
      if (name === "second.mp4" && req.method === "HEAD") return res.writeHead(405).end();
      const file = files[name];
      if (!file) return res.writeHead(404).end();
      const range = /^bytes=(\d+)-(\d*)$/.exec(req.headers.range || "");
      const start = range ? Number(range[1]) : 0;
      const end = range && range[2] ? Math.min(Number(range[2]), file.length - 1) : file.length - 1;
      const type = name.endsWith(".webm") ? "video/webm" : name.endsWith(".ts") ? "video/mp2t" : "video/mp4";
      const headers = {"Content-Type": type, "Content-Length": end - start + 1, "Accept-Ranges": "bytes"};
      if (range) headers["Content-Range"] = `bytes ${start}-${end}/${file.length}`;
      return res.writeHead(range ? 206 : 200, headers).end(req.method === "HEAD" ? undefined : file.subarray(start, end + 1));
    });
    await new Promise(resolve => server.listen(0, resolve));
    const address = `http://127.0.0.1:${server.address().port}`;
    browser = launch(path.join(temporary, "profile"));
    const {id} = await browser.call("Extensions.loadUnpacked", {path: extension});
    const fixture = await browser.open(`${address}/fixture`);
    const popup = await browser.open(`chrome-extension://${id}/popup.html`);
    const script = "Promise.all([...document.querySelectorAll('video')].map(video=>video.play())).then(()=>true)";
    const pickerCount = `document.querySelectorAll('${hostSelector}').length`;
    await browser.call("Target.activateTarget", {targetId: fixture.targetId});
    await until(() => browser.evaluate(fixture, "document.readyState === 'complete' && !!document.querySelector('#first')"), "video fixture");
    await browser.evaluate(fixture, script, true);
    assert.equal(await browser.evaluate(fixture, pickerCount), 0);

    await browser.call("Page.reload", {}, popup.sessionId);
    await until(() => browser.evaluate(popup, "!!document.querySelector('#players') && !document.querySelector('#players').disabled"), "video picker setting");
    await browser.evaluate(popup, `chrome.storage.local.set({token:${JSON.stringify(testToken)},port:${server.address().port}}).then(()=>true)`);
    await browser.evaluate(popup, "document.querySelector('#players').click()", true);
    await until(() => browser.evaluate(popup, "document.querySelector('#players').textContent === 'Disable video picker'"), "site opt-in");
    await browser.call("Page.reload", {}, fixture.sessionId);
    await until(() => browser.evaluate(fixture, "document.readyState === 'complete' && !!document.querySelector('#first')"), "reloaded fixture");
    await browser.evaluate(fixture, "fetch('/clip.webm').then(response=>response.arrayBuffer()).then(()=>true)");
    assert.equal(await browser.evaluate(fixture, pickerCount), 0);
    await browser.evaluate(fixture, script, true);
    await until(async () => (await browser.evaluate(fixture, pickerCount)) === 2, "two playback controls");
    await until(() => browser.evaluate(fixture, `document.querySelector('#same').contentDocument.querySelectorAll('${hostSelector}').length === 1`), "permitted embedded player");
    assert.equal(await browser.evaluate(fixture, "window.crossCount"), 0);

    const firstDetails = await browser.readShadow(fixture, 0, function () {
      return [...this.querySelectorAll('.choice')].map(option => [option.firstChild.textContent, option.lastChild.textContent]);
    });
    const secondDetails = await browser.readShadow(fixture, 1, function () {
      return [...this.querySelectorAll('.choice')].map(option => [option.firstChild.textContent, option.lastChild.textContent]);
    });
    const details = [firstDetails, secondDetails].sort((a, b) => b.length - a.length);
    const hasSubs = details[0].some(([title]) => title.includes("VTT") || title.includes("English"));
    assert.ok(hasSubs, `Expected subtitle option in picker: ${JSON.stringify(details)}`);
    const withoutSubs = details[0].filter(([title]) => !title.includes("VTT") && !title.includes("English"));
    assert.deepEqual([withoutSubs, details[1]], [[['HLS · MPEG-TS · 720p', '225 kB (estimated)'], ['MP4 · 360p',
      `${new Intl.NumberFormat('en-US', {maximumFractionDigits: 1}).format(files['first.mp4'].length / 1000)} kB`]],
    [['MP4 · 240p', 'Size unknown']]]);

    const masterIndex = firstDetails.length > 1 ? 0 : 1;
    await browser.click(fixture, await browser.readShadow(fixture, masterIndex, function () {
      const rect = this.querySelector('.toggle').getBoundingClientRect();
      return {x: rect.left + 15, y: rect.top + 15};
    }));
    await browser.click(fixture, await browser.readShadow(fixture, masterIndex, function () {
      const rect = this.querySelector('.choice').getBoundingClientRect();
      return {x: rect.left + 15, y: rect.top + 15};
    }));
    await until(() => sent.length === 1, "only the chosen HLS rendition sent to VeloGet");
    assert.deepEqual(sent[0], {urls: [`${address}/clear.m3u8`], pageUrl: `${address}/fixture`});

    await browser.evaluate(fixture, `(() => {
      const video = document.createElement('video'); video.src='/clip.webm';
      video.muted=true; video.width=300; video.height=200;
      document.querySelector('#second').replaceWith(video); return video.play().then(()=>true);
    })()`);
    await until(async () => (await browser.evaluate(fixture, pickerCount)) === 2, "replacement video picker");
    await browser.evaluate(popup, "document.querySelector('#players').click()", true);
    await until(async () => (await browser.evaluate(fixture, pickerCount)) === 0, "revoked player access");
    assert.equal(await browser.evaluate(fixture, `document.querySelector('#same').contentDocument.querySelectorAll('${hostSelector}').length`), 0);
    await browser.call("Page.reload", {}, fixture.sessionId);
    await until(() => browser.evaluate(fixture, "document.readyState === 'complete' && !!document.querySelector('#first')"), "disabled fixture reload");
    await browser.evaluate(fixture, script, true);
    await delay(400);
    assert.equal(await browser.evaluate(fixture, pickerCount), 0);
    console.log("Chrome video picker passed site opt-in, playback, two players, permitted iframe, rendition sizes, clear HLS handoff, and revocation.");
  } finally {
    if (browser) await browser.close();
    if (server) {
      server.closeAllConnections();
      await new Promise(resolve => server.close(resolve));
    }
    rmSync(temporary, {recursive: true, force: true, maxRetries: 3});
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
