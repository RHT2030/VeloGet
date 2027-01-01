const assert = require("node:assert/strict");
const {randomUUID} = require("node:crypto");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const extension = file => readFileSync(path.join(__dirname, "browser-extension", file), "utf8");
const flush = () => new Promise(resolve => setImmediate(resolve));
const receipt = "a".repeat(32);
const alarmName = "wayline-takeover:42";

function event() {
  const listeners = [];
  return {addListener: fn => listeners.push(fn), removeListener: fn => {
    const index = listeners.indexOf(fn);
    if (index >= 0) listeners.splice(index, 1);
  }, emit: (...args) => listeners.map(fn => fn(...args))};
}

function load({automatic, firefox = false, strict = false, fields = {}, saved = {}, response = {}, permission = true,
  downloadsAvailable = permission, restoredItems, cancelFails = false} = {}) {
  const state = {token: "fake-token", port: 8769, strict, ...(automatic === undefined ? {} : {automatic}), ...saved};
  const session = {};
  const operations = [];
  const requests = [];
  const alarms = new Map();
  const openedTabs = [];
  const menuItems = [];
  const permissionCalls = [];
  const scriptCalls = [];
  const active = {id: 7, url: "https://example.com/private"};
  const item = {id: 42, startTime: new Date().toISOString(), danger: "safe", mime: "application/zip",
    totalBytes: 100, bytesReceived: 15, state: "in_progress", paused: false, canResume: false,
    url: "https://example.com/file.zip", finalUrl: "https://example.com/file.zip",
    filename: "C:\\Downloads\\file.zip", incognito: false, referrer: "https://example.com/private", ...fields};
  const folder = firefox ? "manifest.firefox.json" : "manifest.json";
  const manifest = JSON.parse(extension(folder));
  if (firefox) delete item.finalUrl;
  const storage = data => ({
    get: async keys => Object.fromEntries((keys === null ? Object.keys(data) : [keys].flat())
      .filter(key => key in data).map(key => [key, structuredClone(data[key])])),
    set: async values => Object.assign(data, structuredClone(values)),
    remove: async keys => { for (const key of [keys].flat()) delete data[key]; }
  });
  const api = {
    runtime: {id: "test", getURL: file => `extension:test/${file}`, getManifest: () => manifest,
      onInstalled: event(), onStartup: event(), onMessage: event()},
    contextMenus: {onClicked: event(), removeAll: async () => { menuItems.length = 0; },
      create: item => menuItems.push(item)}, commands: {onCommand: event()},
    tabs: {onRemoved: event(), query: async () => [active], create: async tab => openedTabs.push(tab)},
    scripting: {executeScript: async value => { scriptCalls.push(value); return []; }, getRegisteredContentScripts: async () => []},
    action: {setBadgeBackgroundColor: async () => {}, setBadgeText: async () => {}, setTitle: async () => {}},
    storage: {local: storage(state), session: storage(session)},
    permissions: {contains: async () => permission,
      request: async value => { permissionCalls.push({op: "request", ...value}); return permission; },
      remove: async value => { permissionCalls.push({op: "remove", ...value}); return true; },
      onAdded: event(), onRemoved: event()},
    alarms: {onAlarm: event(), get: async name => alarms.get(name),
      create: async (name, options) => alarms.set(name, options), clear: async name => alarms.delete(name)}
  };
  if (downloadsAvailable) api.downloads = {
    onCreated: event(), onChanged: event(), onErased: event(),
    ...(!firefox ? {onDeterminingFilename: event()} : {}),
    search: async query => (restoredItems ?? [item]).filter(current => (query.id === undefined || current.id === query.id) &&
      (query.paused === undefined || query.paused === current.paused)).map(current => ({...current})),
    pause: async () => {
      assert.ok(state[alarmName]);
      assert.ok(alarms.has(alarmName));
      operations.push("pause");
      Object.assign(item, {paused: true, canResume: true});
      if (firefox) item.state = "interrupted";
    },
    resume: async id => {
      operations.push("resume");
      const resumed = restoredItems?.find(current => current.id === id) || item;
      Object.assign(resumed, {paused: false, canResume: false, state: "in_progress"});
    },
    cancel: async () => {
      operations.push("cancel");
      if (cancelFails) throw new Error("Chrome could not cancel the transfer");
      Object.assign(item, {canResume: false, state: "interrupted", error: "USER_CANCELED"});
    },
    erase: async () => { operations.push("erase"); }
  };
  api.runtime.sendMessage = message => new Promise(resolve => {
    const handled = api.runtime.onMessage.emit(message, {id: "test", url: "extension:test/popup.html"}, resolve);
    if (!handled.some(Boolean)) resolve(undefined);
  });
  const context = vm.createContext({URL, TextEncoder, AbortController, crypto: {randomUUID},
    setTimeout: (action, delay) => delay === 500 ? setImmediate(action) : 1, clearTimeout: () => {},
    [firefox ? "browser" : "chrome"]: api,
    fetch: async (url, options = {}) => {
      assert.match(url, /^http:\/\/127\.0\.0\.1:8769\/v1\//);
      assert.equal(options.credentials, "omit");
      if (url.endsWith("/v1/pair")) {
        const pairReply = response.pair;
        if (pairReply instanceof Error) throw pairReply;
        if (pairReply && typeof pairReply === "object") {
          operations.push("pair");
          return {ok: true, status: 200, json: async () => pairReply};
        }
        return {ok: false, status: 404, json: async () => ({error: "offline"})};
      }
      if (url.endsWith("/v1/ping")) {
        return {ok: true, status: 200, json: async () => ({ok: true, version: "2.0.0", takeover: true})};
      }
      const body = options.body ? JSON.parse(options.body) : {};
      requests.push(body);
      operations.push(body.op || "manual");
      if (url.endsWith("/v1/drive")) {
        const result = response.drive?.[body.op] || {open: {receipt, state: "pending"},
          status: {state: "ready"}, abort: {state: "closed"}}[body.op] || {state: "ready"};
        if (result instanceof Error) throw result;
        return {ok: true, json: async () => result};
      }
      if (response[body.op] instanceof Error) throw response[body.op];
      const defaults = {prepare: {receipt, ...((strict || !firefox) && {mode: "exclusive"}), ...(strict && {confirm: true})},
        commit: {state: "queued"}, status: firefox && !strict ? {state: "complete", bytes: 100} : {state: "ready"},
        activate: {state: "active"}};
      const result = response[body.op] || defaults[body.op] || (body.urls ? {accepted: 1} : {state: "closed"});
      return {ok: true, json: async () => result};
    }
  });
  const script = name => vm.runInContext(extension(name), context, {filename: name});
  if (!firefox) context.importScripts = (...scripts) => scripts.forEach(script);
  (firefox ? manifest.background.scripts : [manifest.background.service_worker]).forEach(script);
  return {api, state, session, item, operations, requests, manifest, context, alarms, active, openedTabs, menuItems,
    permissionCalls, scriptCalls, setPermission: value => { permission = value; },
    start: async () => { api.downloads?.onCreated.emit(item); await flush(); await flush(); },
    determine: async (suggest = () => { operations.push("suggest"); }) => {
      const results = api.downloads?.onDeterminingFilename?.emit(item, suggest) || [];
      await flush(); await flush();
      return results;
    },
    poll: async () => { api.alarms.onAlarm.emit({name: alarmName}); await flush(); }};
}

async function openPopup(browser) {
  const nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {id, value: "", checked: false, hidden: false, disabled: false,
      textContent: "", options: [], listeners: new Map(), classList: {add() {}, toggle() {}},
      addEventListener(type, listener) { this.listeners.set(type, listener); }});
    return nodes.get(id);
  };
  const context = vm.createContext({URL, TextEncoder, AbortController, setTimeout, clearTimeout,
    [browser.manifest.browser_specific_settings?.gecko ? "browser" : "chrome"]: browser.api,
    fetch: browser.context.fetch,
    document: {getElementById: node}, location: {hash: ""}, window: {close() {}}});
  for (const script of ["shared.js", "media.js", "popup.js"]) {
    vm.runInContext(extension(script), context, {filename: script});
  }
  await flush();
  await flush();
  return {node, click: async id => {
    await node(id).listeners.get("click")({target: node(id)});
    await flush();
  }};
}

function relayHarness(options = {}) {
  const browser = load({strict: true});
  const source = "https://drive.usercontent.google.com/download?id=private_pdf&confirm=session-secret";
  const payload = options.payload || new Uint8Array(600_000).fill(65);
  const records = [];
  const written = [];
  let ready = false, googleFetches = 0, statusIndex = 0, busy = options.busy ? 1 : 0;
  browser.api.permissions.contains = async () => options.permission !== false;
  Object.assign(browser.context, {TextDecoder, Uint8Array,
    btoa: value => Buffer.from(value, "binary").toString("base64"),
    setTimeout: (callback, delay) => delay <= 400 ? setImmediate(callback) : 1,
    clearTimeout: clearImmediate,
  });
  browser.context.fetch = async (url, request = {}) => {
    if (url.startsWith("https://")) {
      assert.equal(ready, true, "Google must not be fetched until the desktop prompt is accepted");
      assert.equal(url, source);
      assert.equal(request.credentials, "include");
      assert.equal(request.redirect, "error");
      assert.equal(request.headers, undefined, "Google cookies or credentials must never be copied into headers");
      googleFetches++;
      let part = 0;
      const chunks = options.chunks || [payload];
      return {status: options.status || 200, url: options.returnedUrl || source, redirected: options.redirected || false,
        headers: {get: key => key === "content-type" ? options.type || "application/pdf" :
          key === "content-length" ? options.length === null ? null : String(options.length ?? payload.length) : null},
        body: {getReader: () => ({read: async () => part < chunks.length ? {value: chunks[part++], done: false} : {done: true},
          cancel: async () => { records.push({op: "reader-cancel"}); }, releaseLock() {}})}};
    }
    assert.equal(request.credentials, "omit");
    assert.equal(request.headers["X-Wayline-Token"], "fake-token");
    const body = JSON.parse(request.body);
    records.push(body);
    options.onBridge?.(body);
    let reply = {state: "ready"};
    if (body.op === "status") {
      const states = options.states || ["pending", "ready"];
      reply = {state: states[Math.min(statusIndex++, states.length - 1)]};
      if (reply.state === "ready") ready = true;
    }
    if (body.op === "push") {
      const bytes = Buffer.from(body.data, "base64");
      assert.ok(bytes.length <= 256 * 1024);
      if (busy-- > 0) reply = {state: "busy"};
      else { assert.equal(body.offset, written.reduce((sum, bytes) => sum + bytes.length, 0)); written.push(bytes); }
    }
    if (body.op === "finish") reply = {state: "received"};
    if (body.op === "abort") reply = {state: "aborted"};
    return {ok: true, json: async () => reply};
  };
  vm.runInContext(extension("drive-relay.js"), browser.context);
  return {browser, records, written, payload, googleFetches: () => googleFetches,
    transfer: extras => browser.context.velogetDriveRelay.transfer({url: source, receipt, bytes: options.bytes ?? payload.length,
      config: {token: "fake-token", port: 8769}, ...extras})};
}

async function fallbackHarness(options = {}) {
  const nodes = new Map(), calls = [], events = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {id, hidden: false, disabled: true, textContent: "", listeners: new Map(),
      addEventListener(type, listener) { this.listeners.set(type, listener); }});
    return nodes.get(id);
  };
  const url = "https://drive.usercontent.google.com/download?id=pdf_file&confirm=secret";
  const opened = {ok: true, receipt, url, sanitized: "https://drive.usercontent.google.com/download?id=pdf_file", bytes: 100, filename: "file.pdf"};
  const config = {strict: true, automatic: true, token: "fake-token", port: 8769};
  let transfers = 0;
  const api = {runtime: {sendMessage: async message => {
    calls.push(message);
    if (message.choice === "info") return {ok: true, strict: true, driveEligible: true, retryable: true,
      filename: "file.pdf", driveGranted: options.driveGranted, autoDrive: options.automatic === true};
    if (message.choice === "drive") return options.opening ? await options.opening : opened;
    return {ok: true};
  }}, permissions: {contains: async () => options.granted !== false,
    request: access => { calls.push({permission: access}); return options.permission || Promise.resolve(true); }},
    storage: {local: {get: async () => ({driveRelayConsent: true})}}};
  const context = vm.createContext({URL, AbortController, document: {getElementById: node, title: "Download needs attention"},
    location: {hash: "#42/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"}, window: {close() {}},
    setTimeout: () => 1, addEventListener: (type, listener) => events.set(type, listener), fetch: async () => ({ok: true}),
    wayline: {api, settings: async () => config, request: async (path, payload) => { calls.push({path, ...payload}); return {receipt, state: "pending"}; },
      driveRelayPermission: {origins: ["https://drive.usercontent.google.com/*"]},
      driveRelaySource: value => value === url ? {sanitized: opened.sanitized} : null},
    velogetDriveRelay: {transfer: async () => { transfers++; return {bytes: 100}; }}});
  vm.runInContext(extension("fallback.js"), context);
  await flush(); await flush();
  return {context, node, calls, events, opened, transfers: () => transfers,
    click: async id => { await node(id).listeners.get("click")(); await flush(); await flush(); }};
}

test("first Drive connection requests only its host from the click; later automatic relay requests no permissions", async () => {
  const first = await fallbackHarness();
  assert.equal(first.calls.some(call => call.permission), false);
  assert.equal(first.transfers(), 0);
  await first.click("drive");
  assert.deepEqual(JSON.parse(JSON.stringify(first.calls.find(call => call.permission).permission)),
    {origins: ["https://drive.usercontent.google.com/*"]});
  assert.equal(first.transfers(), 1);
  const alreadyGranted = await fallbackHarness({driveGranted: true});
  assert.equal(alreadyGranted.node("drive").textContent, "Download with VeloGet");
  await alreadyGranted.click("drive");
  assert.equal(alreadyGranted.calls.some(call => call.permission), false);
  assert.equal(alreadyGranted.transfers(), 1);
  const automatic = await fallbackHarness({automatic: true});
  assert.equal(automatic.calls.some(call => call.permission), false);
  assert.equal(automatic.transfers(), 1);
  assert.equal(automatic.context.document.title, "VeloGet — Download received");
  assert.equal(automatic.calls.find(call => call.choice === "drive").connect, false);
});

test("cancelling while permission or receipt opening is pending never starts a Drive transfer", async () => {
  let grant;
  const permission = new Promise(resolve => { grant = resolve; });
  const waiting = await fallbackHarness({permission});
  await waiting.click("drive");
  await waiting.click("cancel");
  grant(true);
  await flush(); await flush();
  assert.equal(waiting.calls.some(call => call.choice === "drive"), false);
  assert.equal(waiting.transfers(), 0);
  let finishOpen;
  const opening = new Promise(resolve => { finishOpen = resolve; });
  const pending = await fallbackHarness({opening});
  await pending.click("drive");
  await pending.click("cancel");
  finishOpen(pending.opened);
  await flush(); await flush();
  assert.equal(pending.transfers(), 0);
  assert.ok(pending.calls.some(call => call.op === "abort"));
});

test("Drive relay waits for desktop acceptance and streams bounded chunks with same-offset busy retries", async () => {
  const harness = relayHarness({busy: true});
  const result = await harness.transfer();
  assert.equal(result.bytes, harness.payload.length);
  assert.equal(harness.googleFetches(), 1);
  assert.deepEqual(Buffer.concat(harness.written), Buffer.from(harness.payload));
  const pushes = harness.records.filter(body => body.op === "push");
  assert.deepEqual(pushes[0], pushes[1]);
  assert.equal(harness.records.at(-1).op, "finish");
  assert.equal(harness.records.at(-1).offset, harness.payload.length);
  assert.equal(harness.records.some(body => body.op === "abort"), false);
  assert.equal(JSON.stringify(harness.records).includes("session-secret"), false);
});

test("Drive relay fails closed for cancellation, revoked permission, HTML, redirects, and truncated files", async () => {
  for (const options of [
    {states: ["cancelled"]}, {permission: false}, {type: "text/html"},
    {payload: new TextEncoder().encode("<!doctype html><html>sign in</html>"), type: "application/octet-stream"},
    {status: 302}, {returnedUrl: "https://example.com/download?id=private_pdf"}, {redirected: true},
    {bytes: 600_001, length: null},
  ]) {
    const harness = relayHarness(options);
    await assert.rejects(harness.transfer());
    assert.ok(harness.records.some(body => body.op === "abort"));
    assert.equal(harness.records.some(body => body.op === "finish"), false);
    if (options.permission === false || options.states) assert.equal(harness.googleFetches(), 0);
  }
});

test("Drive relay cancellation while desktop prompt is pending never fetches Google", async () => {
  const controller = new AbortController();
  const harness = relayHarness({states: ["pending"], onBridge: body => { if (body.op === "status") controller.abort(); }});
  await assert.rejects(harness.transfer({signal: controller.signal}), /cancelled/);
  assert.equal(harness.googleFetches(), 0);
  assert.ok(harness.records.some(body => body.op === "abort"));
});

test("only the Drive endpoint permits a bounded chunk JSON body above the ordinary bridge limit", async () => {
  const browser = load();
  const payload = {op: "push", receipt, offset: 0, data: "a".repeat(350_000)};
  const config = {token: "fake-token", port: 8769};
  await browser.context.wayline.request("/v1/drive", payload, config);
  await assert.rejects(browser.context.wayline.request("/v1/takeover", payload, config), /too large/);
  await assert.rejects(browser.context.wayline.request("/v1/drive", {...payload, data: "a".repeat(400_001)}, config), /too large/);
});

test("manual sends in both browser manifests with private bridge fetch", async () => {
  for (const firefox of [false, true]) {
    const browser = load({firefox, automatic: false});
    assert.ok(browser.manifest.permissions.includes("downloads"));
    assert.equal(browser.manifest.optional_permissions?.includes("downloads") || false, false);
    assert.deepEqual(browser.manifest.host_permissions, ["http://127.0.0.1/*"]);
    const result = await new Promise(resolve => browser.api.runtime.onMessage.emit({type: "wayline-send",
      urls: ["https://example.com/file.zip#page"]}, {id: "test", url: "extension:test/popup.html"}, resolve));
    assert.equal(result.ok, true);
    assert.deepEqual(browser.requests, [{urls: ["https://example.com/file.zip"]}]);
  }
});

test("strict defaults migrate old capture and confirmation settings and force exclusive prompts in both browsers", async () => {
  for (const firefox of [false, true]) {
    const browser = load({strict: true, firefox, saved: {strict: undefined, captureAll: false, confirmAutomatic: false},
      fields: {filename: "package.customdata", bytesReceived: 0}});
    const config = await browser.context.wayline.settings();
    assert.equal(config.strict, true);
    assert.equal(config.captureAll, true);
    assert.equal(config.confirmAutomatic, true);
    await browser.start();
    assert.deepEqual(browser.operations, firefox ? ["pause", "prepare", "commit"] : ["pause", "cancel", "prepare", "commit"]);
    assert.equal(browser.requests[0].strict, true);
    assert.equal(browser.requests[0].confirm, true);
    assert.equal(browser.requests[0].mode, "exclusive");
    await browser.poll();
    assert.ok(browser.operations.includes("activate"));
    assert.equal(browser.operations.includes("resume"), false);
  }
});

test("strict Chrome waits for the cancellation to become visible before preparing a file", async () => {
  const browser = load({strict: true});
  const cancel = browser.api.downloads.cancel;
  let attempts = 0;
  browser.api.downloads.cancel = async id => {
    if (++attempts === 1) return;
    await cancel(id);
    browser.item.paused = false;
  };
  browser.context.setTimeout = (callback, delay) => delay === 50 ? setImmediate(callback) : 1;
  await browser.start();
  for (let i = 0; i < 10; i++) await flush();
  assert.equal(attempts, 2);
  assert.deepEqual(browser.operations, ["pause", "cancel", "prepare", "commit"]);
  await browser.poll();
  assert.ok(browser.operations.includes("activate"));
  assert.equal(browser.operations.includes("resume"), false);
});

test("Drive relay validates the exact HTTPS download host and sanitizes all session parameters", () => {
  const browser = load();
  const valid = "https://drive.usercontent.google.com/download?id=Ab_123-xyz&export=download&authuser=0&confirm=secret-token";
  const source = browser.context.wayline.driveRelaySource(valid);
  assert.equal(source.url, valid);
  assert.equal(source.sanitized, "https://drive.usercontent.google.com/download?id=Ab_123-xyz");
  for (const value of ["http://drive.usercontent.google.com/download?id=a",
    "https://drive.usercontent.google.com.example.com/download?id=a", "https://drive.usercontent.google.com:8443/download?id=a",
    "https://user:password@drive.usercontent.google.com/download?id=a", "https://drive.google.com/uc?id=a",
    "https://drive.usercontent.google.com/api/download?id=a", "https://drive.usercontent.google.com/download?id=a&id=b",
    "https://drive.usercontent.google.com/download?id=", "https://drive.usercontent.google.com/download?id=a%0ab",
    "blob:https://drive.google.com/opaque"]) assert.equal(browser.context.wayline.driveRelaySource(value), null, value);
});

test("Drive connection stops Chrome before waiting for a grant and sends only sanitized metadata", async () => {
  for (const firefox of [false, true]) {
    const url = "https://drive.usercontent.google.com/download?id=private_pdf&authuser=0&confirm=secret";
    const browser = load({strict: true, firefox, fields: {url, finalUrl: url, filename: "private.pdf"},
      saved: {includeCookies: true}, response: {prepare: Object.assign(new Error("Private"), {status: 409})}});
    browser.api.cookies = {getAll: async () => { throw new Error("Google cookies must never be read"); }};
    await browser.start();
    const source = {id: "test", url: browser.openedTabs[0].url, frameId: 0};
    const message = {type: "wayline-browser-choice", id: 42, prompt: browser.state[alarmName].browserPrompt};
    const send = choice => new Promise(resolve => browser.api.runtime.onMessage.emit({...message, ...choice}, source, resolve));
    const info = await send({choice: "info"});
    if (!firefox) {
      assert.equal(browser.item.state, "interrupted");
      assert.equal(browser.item.error, "USER_CANCELED");
      browser.item.paused = false;
    }
    assert.equal(info.driveEligible, true);
    assert.equal(info.autoDrive, false);
    assert.deepEqual(browser.permissionCalls, []);
    assert.equal((await send({choice: "drive"})).ok, false);
    await browser.api.permissions.request({origins: ["https://drive.usercontent.google.com/*"]});
    const opened = await send({choice: "drive", connect: true});
    assert.equal(opened.ok, true);
    assert.equal(opened.url, url);
    assert.deepEqual(browser.requests.find(request => request.op === "open"), {op: "open",
      url: "https://drive.usercontent.google.com/download?id=private_pdf", filename: "private.pdf", bytes: 100});
    assert.equal(browser.state.driveRelayConsent, true);
    assert.equal(browser.state[alarmName], undefined);
    assert.ok(browser.operations.includes("cancel"));
    assert.equal(browser.operations.includes("resume"), false);
    assert.equal(JSON.stringify(browser.state).includes("secret"), false);
    assert.equal(JSON.stringify(browser.session).includes("secret"), false);
    assert.ok(browser.requests.every(request => !request.cookies));
  }
});

test("saved Drive consent auto-opens eligible relay tabs in background without requesting permission again", async () => {
  for (const granted of [false, true]) {
    const url = "https://drive.usercontent.google.com/download?id=private_pdf&confirm=secret";
    const browser = load({strict: true, fields: {url, finalUrl: url}, saved: {driveRelayConsent: true},
      response: {prepare: Object.assign(new Error("Private"), {status: 409})}});
    browser.api.permissions.contains = async access => access.origins ? granted : true;
    await browser.start();
    assert.equal(browser.openedTabs[0].active, granted ? false : undefined);
    assert.deepEqual(browser.permissionCalls, []);
    assert.equal(browser.operations.includes("open"), false, "opening the extension tab must not itself fetch Drive");
    if (granted) assert.equal(browser.operations.includes("blocked"), false, "automatic Drive relay must not show an attention notification");
  }
});

test("strict pauses without requiring canResume and respects explicit opt-outs and exclusions", async () => {
  const browser = load({strict: true});
  const pause = browser.api.downloads.pause;
  browser.api.downloads.pause = async id => { await pause(id); browser.item.canResume = false; };
  await browser.start();
  assert.ok(browser.operations.includes("commit"));
  await browser.poll();
  assert.ok(browser.operations.includes("activate"));
  for (const options of [{automatic: false}, {saved: {excludedHosts: ["example.com"]}},
    {saved: {captureAll: false, captureAllExplicit: true, captureSuffixes: ["pdf"]}}]) {
    const opted = load({strict: true, ...options});
    await opted.start();
    assert.deepEqual(opted.operations, []);
  }
});

test("strict unsupported and unverifiable downloads never continue in browser, including prompt expiry", async () => {
  for (const firefox of [false, true]) for (const fields of [
    {url: "blob:https://example.com/session", finalUrl: ""},
    {filename: "page.html", mime: "text/html"},
    {filename: "unverified.zip"},
  ]) {
    const failure = Object.assign(new Error("Cannot verify"), {status: 409});
    const browser = load({strict: true, firefox, fields, response: {prepare: failure}});
    await browser.start();
    assert.equal(browser.state[alarmName].phase, "browser-choice");
    assert.equal(browser.item.paused, true);
    assert.equal(browser.operations.includes("resume"), false);
    assert.ok(browser.requests.some(request => request.op === "blocked"));
    const message = {type: "wayline-browser-choice", id: 42, prompt: browser.state[alarmName].browserPrompt, choice: "browser"};
    const source = {id: "test", url: browser.openedTabs[0].url, frameId: 0};
    const rejected = await new Promise(resolve => browser.api.runtime.onMessage.emit(message, source, resolve));
    assert.equal(rejected.ok, false);
    browser.state[alarmName].deadline = Date.now() - 1;
    await browser.poll();
    assert.ok(browser.operations.includes("cancel"));
    assert.equal(browser.operations.includes("resume"), false);
  }
});

test("strict retries a verified direct URL without cookie sharing or browser resumption", async () => {
  const replies = {prepare: Object.assign(new Error("Cannot verify"), {status: 409})};
  const browser = load({strict: true, response: replies});
  await browser.start();
  const message = {type: "wayline-browser-choice", id: 42, prompt: browser.state[alarmName].browserPrompt, choice: "retry"};
  const source = {id: "test", url: browser.openedTabs[0].url, frameId: 0};
  const olderStart = new Date(Date.now() - 90_000).toISOString();
  browser.item.startTime = olderStart;
  browser.state[alarmName].startTime = olderStart;
  delete replies.prepare;
  const result = await new Promise(resolve => browser.api.runtime.onMessage.emit(message, source, resolve));
  assert.equal(result.ok, true);
  await browser.poll();
  assert.ok(browser.operations.includes("activate"));
  assert.equal(browser.operations.includes("resume"), false);
  assert.ok(browser.requests.filter(request => request.op === "prepare").every(request => !request.cookies));
});

test("strict preserves completed browser files and only resumes automatically when desktop is offline", async () => {
  const complete = load({strict: true, response: {status: {state: "claimed"}}});
  complete.api.downloads.removeFile = async () => { throw new Error("Completed files must never be removed"); };
  await complete.start();
  Object.assign(complete.item, {state: "complete", paused: false});
  await complete.poll();
  assert.ok(complete.operations.includes("abandon"));
  assert.equal(complete.operations.includes("erase"), false);
  const offline = load({strict: true, response: {prepare: new TypeError("offline")}});
  const fetch = offline.context.fetch;
  offline.context.fetch = async (url, options) => {
    if (url.endsWith("/v1/ping")) throw new TypeError("offline");
    return await fetch(url, options);
  };
  await offline.start();
  assert.ok(offline.operations.includes("resume"));
  assert.equal(offline.openedTabs.length, 0);
});

test("paired profiles default to handoff in both browsers without scanning pages or asking for extra hosts", async () => {
  for (const firefox of [false, true]) {
    const browser = load({firefox});
    assert.equal((await browser.context.wayline.settings()).automatic, true);
    assert.equal(browser.state.automatic, undefined);
    await browser.start();
    assert.deepEqual(browser.operations, firefox ? ["prepare", "pause", "commit"] : ["pause", "prepare", "commit"]);
    await browser.poll();
    assert.ok(browser.operations.includes("cancel"));
    assert.equal(browser.state[alarmName], undefined);
    assert.deepEqual(browser.permissionCalls, []);
    assert.deepEqual(browser.scriptCalls, []);
    assert.equal(browser.state.videoPickerSites, undefined);
  }
});

test("unpaired, opted-out, and permission-denied profiles leave new downloads in the browser", async () => {
  for (const firefox of [false, true]) {
    for (const options of [{saved: {token: ""}}, {automatic: false}, {permission: false, downloadsAvailable: true}]) {
      const browser = load({firefox, ...options});
      await browser.start();
      assert.deepEqual(browser.operations, []);
      assert.equal(browser.item.paused, false);
    }
  }
});

test("Firefox keeps binary files and non-default containers in the browser", async () => {
  for (const fields of [{filename: "C:\\Downloads\\file.bin"}, {cookieStoreId: "firefox-container-1"}]) {
    const browser = load({firefox: true, fields: {startTime: new Date(Date.now() - 11_000).toISOString(), ...fields}});
    await browser.start();
    assert.deepEqual(browser.operations, []);
  }
});

test("permission loss during preparation or a staged handoff cannot cancel the browser download", async () => {
  for (const firefox of [false, true]) {
    const preparing = load({firefox});
    let checks = 0;
    preparing.api.permissions.contains = async () => ++checks === 1;
    await preparing.start();
    assert.deepEqual(preparing.operations, firefox ? ["prepare", "abandon"] : ["pause", "prepare", "resume", "abandon"]);
    assert.equal(preparing.item.paused, false);

    const staged = load({firefox});
    await staged.start();
    staged.setPermission(false);
    await staged.poll();
    assert.ok(staged.operations.includes("resume"));
    assert.equal(staged.operations.includes("cancel"), false);
    assert.equal(staged.item.paused, false);
  }
});

test("permission revocation releases a pause and remains opted out after access returns", async () => {
  for (const firefox of [false, true]) {
    const browser = load({firefox});
    await browser.start();
    browser.setPermission(false);
    await Promise.all(browser.api.permissions.onRemoved.emit({permissions: ["downloads"]}));
    await flush();
    await flush();
    assert.equal(browser.state.automatic, false);
    assert.equal(browser.item.paused, false);
    assert.equal(browser.operations.includes("cancel"), false);
    await browser.poll();
    const operations = [...browser.operations];
    browser.setPermission(true);
    await Promise.all(browser.api.permissions.onAdded.emit({permissions: ["downloads"]}));
    await browser.start();
    assert.deepEqual(browser.operations, operations);
    assert.equal(browser.state.automatic, false);
  }
});

test("first pairing enables only new eligible downloads and keeps existing opt-outs", async () => {
  for (const automatic of [undefined, false]) {
    const browser = load({automatic, saved: {token: ""}, fields: {startTime: new Date(Date.now() - 1000).toISOString()}});
    const popup = await openPopup(browser);
    assert.equal(popup.node("settings").open, false);
    assert.equal(popup.node("automatic").disabled, true);
    assert.equal(popup.node("browser-only").hidden, true);
    const beforePairing = Date.now();
    popup.node("token").value = "new-token";
    await popup.click("save");
    assert.equal(browser.state.token, "new-token");
    assert.ok(browser.state.automaticSince >= beforePairing);
    assert.equal(browser.state.automatic, automatic !== false);
    assert.equal(popup.node("automatic").textContent,
      automatic === false ? "Enable automatic handoff" : "Disable automatic handoff");
    await browser.start();
    assert.deepEqual(browser.operations, []);
    browser.item.startTime = new Date(browser.state.automaticSince + 1).toISOString();
    await browser.start();
    assert.deepEqual(browser.operations, automatic === false ? [] : ["pause", "prepare", "commit"]);
    assert.deepEqual(browser.permissionCalls, []);
    assert.deepEqual(browser.scriptCalls, []);
  }
});

test("the popup can disable and re-enable required download access without permission prompts", async () => {
  const browser = load();
  const popup = await openPopup(browser);
  assert.equal(popup.node("automatic").textContent, "Disable automatic handoff");
  await popup.click("automatic");
  assert.equal(browser.state.automatic, false);
  assert.equal(popup.node("automatic").textContent, "Enable automatic handoff");
  await popup.click("automatic");
  assert.equal(browser.state.automatic, true);
  assert.equal(popup.node("automatic").textContent, "Disable automatic handoff");
  assert.deepEqual(browser.permissionCalls, []);
});

test("changing the pairing token resumes a staged download and preserves the automatic choice", async () => {
  for (const automatic of [true, false]) {
    const browser = load({automatic});
    await browser.start();
    const popup = await openPopup(browser);
    popup.node("token").value = "replacement-token";
    await popup.click("save");
    assert.equal(browser.state.token, "replacement-token");
    assert.equal(browser.state.automatic, automatic);
    assert.equal(browser.item.paused, false);
    assert.equal(browser.state[alarmName], undefined);
    assert.deepEqual(browser.permissionCalls, []);
  }
});

test("denied or rejected access requests leave the automatic preference off", async () => {
  for (const mode of ["required", "optional-denied", "optional-rejected"]) {
    const browser = load({permission: false, downloadsAvailable: true});
    if (mode !== "required") {
      browser.manifest.permissions = browser.manifest.permissions.filter(permission => permission !== "downloads");
      browser.manifest.optional_permissions = ["downloads"];
    }
    if (mode === "optional-rejected") browser.api.permissions.request = async () => { throw new Error("Permission request rejected"); };
    const popup = await openPopup(browser);
    await popup.click("automatic");
    assert.equal(browser.state.automatic, false);
    await browser.start();
    assert.deepEqual(browser.operations, []);
  }
});

test("Chromium confirms a staged handoff before cancelling, then activates desktop once", async () => {
  const browser = load();
  await browser.start();
  assert.deepEqual(browser.operations, ["pause", "prepare", "commit"]);
  assert.deepEqual(browser.requests[0], {op: "prepare", url: "https://example.com/file.zip", filename: "file.zip",
    bytes: 100, captureAll: true, referer: "https://example.com/private", mode: "exclusive"});
  assert.equal(browser.state[alarmName].phase, "queued");
  assert.equal(browser.state[alarmName].url, undefined);
  await browser.poll();
  assert.deepEqual(browser.operations, ["pause", "prepare", "commit", "status", "cancel", "activate", "erase", "ack"]);
  assert.equal(browser.state[alarmName], undefined);
  assert.equal(browser.alarms.has(alarmName), false);
});

test("Drive download endpoints request the desktop prompt in both browsers without forwarding cookies by default", async () => {
  for (const firefox of [false, true]) {
    for (const url of [
      "https://drive.usercontent.google.com/download?id=drive-file&export=download&authuser=0",
      "https://drive.google.com/uc?export=download&id=drive-file",
      "https://docs.google.com/uc?export=download&id=drive-file",
      "https://doc-01-docs.googleusercontent.com/docs/securesc/session/file",
    ]) {
      const browser = load({firefox, fields: {url, finalUrl: url},
        response: {prepare: {receipt, confirm: true, ...(!firefox && {mode: "exclusive"})}}});
      browser.api.cookies = {getAll: async () => { throw new Error("Cookies require explicit opt-in"); }};
      await browser.start();
      assert.equal(browser.requests[0].url, url);
      assert.equal(browser.requests[0].confirm, true);
      assert.equal(browser.requests[0].cookies, undefined);
      await browser.poll();
      assert.ok(browser.operations.includes("cancel"));
      assert.equal(browser.operations.includes("resume"), false);
    }
  }
  const ordinary = load({fields: {
    url: "https://drive.usercontent.google.com.example.com/download?id=drive-file",
    finalUrl: "https://drive.usercontent.google.com.example.com/download?id=drive-file",
  }});
  await ordinary.start();
  assert.equal(ordinary.requests[0].confirm, undefined);
});

test("Chromium pauses a fast Drive archive before a delayed prepare and resumes if its prompt cannot be guaranteed", async () => {
  const browser = load({fields: {
    url: "https://drive.usercontent.google.com/download?id=drive-file&export=download",
    finalUrl: "blob:https://drive.google.com/opaque",
    filename: "project.zip", bytesReceived: 100,
  }});
  const originalFetch = browser.context.fetch;
  let reply;
  browser.context.fetch = async (url, options) => {
    if (JSON.parse(options.body).op !== "prepare") return await originalFetch(url, options);
    assert.equal(browser.item.paused, true, "the file must be held before waiting for the bridge");
    return await new Promise(resolve => { reply = resolve; });
  };
  await browser.start();
  assert.equal(browser.item.paused, true);
  assert.equal(browser.operations.includes("cancel"), false);
  reply({ok: true, json: async () => ({receipt, mode: "exclusive"})});
  await flush(); await flush();
  assert.equal(browser.item.paused, false);
  assert.equal(browser.operations.includes("cancel"), false);
  assert.ok(browser.operations.includes("abandon"));
});

test("the determining-filename event overrides an earlier provisional Chrome name", async () => {
  const browser = load({fields: {filename: "download"}});
  const item = {...browser.item, filename: "actual-project.zip"};
  browser.api.downloads.onDeterminingFilename.emit(item, () => browser.operations.push("suggest"));
  await flush(); await flush();
  assert.equal(browser.requests[0].filename, "actual-project.zip");
  await browser.poll();
  assert.ok(browser.operations.indexOf("cancel") < browser.operations.indexOf("suggest"));
});

test("unverifiable and opaque Drive downloads pause for an authenticated browser fallback choice", async () => {
  for (const firefox of [false, true]) for (const opaque of [false, true]) for (const choice of ["browser", "cancel"]) {
    const url = opaque ? "blob:https://drive.google.com/session-file" :
      "https://drive.usercontent.google.com/download?id=private-file&export=download";
    const failure = Object.assign(new Error("Could not verify this private file"), {status: 409});
    const browser = load({firefox, fields: {url, finalUrl: url}, response: {prepare: failure}});
    await browser.determine();
    if (firefox) await browser.start();
    assert.equal(browser.item.paused, true);
    assert.equal(browser.operations.includes("cancel"), false);
    assert.equal(browser.state[alarmName].phase, "browser-choice");
    assert.equal(browser.openedTabs.length, 1);
    const message = {type: "wayline-browser-choice", id: 42, prompt: browser.state[alarmName].browserPrompt, choice};
    const source = {id: "test", url: browser.openedTabs[0].url, frameId: 0};
    const forged = browser.api.runtime.onMessage.emit(message, {...source, url: "https://drive.google.com/"}, () => {});
    assert.equal(forged.some(Boolean), false);
    const result = await new Promise(resolve => browser.api.runtime.onMessage.emit(message, source, resolve));
    assert.equal(result.ok, true);
    assert.equal(browser.state[alarmName], undefined);
    assert.equal(browser.operations.includes("resume"), choice === "browser");
    assert.equal(browser.operations.includes("cancel"), choice === "cancel");
    assert.equal(browser.operations.includes("activate"), false);
    if (opaque) assert.equal(browser.requests.length, 0);
  }
});

test("Drive fallback resumes on expiry or when its local prompt cannot open", async () => {
  for (const cannotOpen of [false, true]) {
    const browser = load({fields: {url: "blob:https://drive.google.com/private", finalUrl: ""}});
    if (cannotOpen) browser.api.tabs.create = async () => { throw new Error("Tab unavailable"); };
    await browser.start();
    if (!cannotOpen) {
      browser.state[alarmName].deadline = Date.now() - 1;
      await browser.poll();
    }
    assert.equal(browser.item.paused, false);
    assert.equal(browser.operations.includes("cancel"), false);
    assert.equal(browser.state[alarmName], undefined);
  }
});

test("magnet context actions only send a valid link for desktop review", async () => {
  for (const firefox of [false, true]) {
    const browser = load({firefox, automatic: false});
    await Promise.all(browser.api.runtime.onInstalled.emit());
    const magnet = "magnet:?xt=urn:btih:" + "a".repeat(40);
    for (const linkUrl of ["magnet:?xt=wrong", magnet]) {
      await Promise.all(browser.api.contextMenus.onClicked.emit({menuItemId: "wayline-send", linkUrl}));
    }
    assert.deepEqual(browser.requests, [{magnet}]);
  }
});

test("a single context command sends a direct URL without starting Chrome", async () => {
  for (const firefox of [false, true]) {
    const browser = load({firefox, automatic: false});
    await Promise.all(browser.api.runtime.onInstalled.emit());
    assert.equal(browser.menuItems.length, 1);
    assert.equal(browser.menuItems[0].title, "Download with VeloGet");
    const url = "https://example.com/media.mp4";
    const pageUrl = "https://example.com/watch";
    await Promise.all(browser.api.contextMenus.onClicked.emit({menuItemId: browser.menuItems[0].id,
      linkUrl: url, pageUrl, selectionText: "Some selected text"}));
    assert.deepEqual(browser.requests, [{urls: [url], pageUrl}]);
    assert.deepEqual(browser.operations, ["manual"]);
  }
});

test("Chromium resumes when the desktop fails, disappears, or returns a legacy response", async () => {
  for (const status of [{state: "failed"}, new TypeError("disconnected"), {state: "complete", bytes: 100}]) {
    const browser = load({response: {status}});
    await browser.start();
    await browser.poll();
    assert.deepEqual(browser.operations, ["pause", "prepare", "commit", "status", "resume", "abandon"]);
    assert.equal(browser.item.paused, false);
    assert.equal(browser.alarms.has(alarmName), false);
  }
});

test("Chromium resumes its download if the direct probe or protocol negotiation fails", async () => {
  for (const prepare of [new TypeError("disconnected"), {receipt}]) {
    const browser = load({response: {prepare}});
    await browser.start();
    assert.deepEqual(browser.operations, ["pause", "prepare", "resume"]);
    assert.equal(browser.item.paused, false);
    assert.equal(browser.state[alarmName], undefined);
  }
});

test("Chromium retains ownership across a failed activation response and restart", async () => {
  const response = {activate: new TypeError("disconnected")};
  const first = load({response});
  await first.start();
  await first.poll();
  assert.deepEqual(first.operations, ["pause", "prepare", "commit", "status", "cancel", "activate"]);
  assert.equal(first.state[alarmName].phase, "owned");
  const restarted = load({automatic: false, fields: first.item, saved: {[alarmName]: {
    ...first.state[alarmName], deadline: Date.now() - 1, phase: "cancelling"
  }}});
  await flush();
  assert.deepEqual(restarted.operations, ["activate", "erase", "ack"]);
  assert.equal(restarted.state[alarmName], undefined);
});

test("Chromium keeps its original job if its pause cannot be cancelled", async () => {
  const browser = load({cancelFails: true});
  await browser.start();
  await browser.poll();
  assert.deepEqual(browser.operations, ["pause", "prepare", "commit", "status", "cancel", "resume", "abandon"]);
  assert.equal(browser.item.state, "in_progress");
});

test("new downloads with a pending scan or suspicious filename stay in Chromium", async () => {
  for (const danger of ["file", "asyncScanning", "promptForScanning", "sensitiveContentWarning"]) {
    const browser = load({fields: {danger}});
    await browser.start();
    assert.deepEqual(browser.operations, [], danger);
  }
});

test("private navigation and opt-out stay in Chromium while signed, redirected, chunked, subtitle, and ISO downloads are captured", async () => {
  for (const fields of [{incognito: true}, {danger: "uncommon"}, {filename: "C:\\Downloads\\page.html", mime: "text/html"}]) {
    const browser = load({fields});
    await browser.start();
    assert.deepEqual(browser.operations, []);
  }
  const signed = load({fields: {
    url: "https://example.com/file.zip?signature=secret",
    finalUrl: "https://cdn.example/file.zip?signature=secret",
  }});
  await signed.start();
  assert.deepEqual(signed.operations, ["pause", "prepare", "commit"]);

  const chunked = load({fields: {
    totalBytes: -1,
    filename: "C:\\Downloads\\movie.srt",
    url: "https://example.com/movie.srt",
    finalUrl: "https://example.com/movie.srt",
    mime: "application/x-subrip",
  }});
  await chunked.start();
  assert.deepEqual(chunked.operations, ["pause", "prepare", "commit"]);
  assert.equal(chunked.requests[0].bytes, null);

  const iso = load({
    fields: {
      danger: "safe",
      filename: "C:\\Downloads\\ubuntu.iso",
      url: "https://example.com/ubuntu.iso",
      finalUrl: "https://example.com/ubuntu.iso",
      mime: "application/x-iso9660-image",
    },
    response: {prepare: {receipt, confirm: true, mode: "exclusive"}},
  });
  await iso.start();
  assert.deepEqual(iso.operations, ["pause", "prepare", "commit"]);
  assert.equal(iso.requests[0].confirm, true);

  const browser = load({automatic: false});
  await browser.start();
  assert.deepEqual(browser.operations, []);
});

test("site exclusions match the file or referrer hostname and preserve manual sends", async () => {
  for (const [fields, excludedHosts] of [
    [{}, ["EXAMPLE.com."]],
    [{url: "https://cdn.example.net/file.zip", finalUrl: "https://cdn.example.net/file.zip"}, ["example.com"]],
    [{referrer: "https://a.b.example.net/download"}, ["*.example.net"]],
    [{referrer: "https://a.b.example.net/download?query=" + "x".repeat(8192)}, ["*.example.net"]],
    [{url: "https://xn--bcher-kva.example/file.zip", finalUrl: "https://xn--bcher-kva.example/file.zip"}, ["bücher.example"]],
  ]) {
    const browser = load({fields, saved: {excludedHosts}});
    await browser.start();
    assert.deepEqual(browser.operations, []);
    const result = await new Promise(resolve => browser.api.runtime.onMessage.emit({type: "wayline-send",
      urls: [browser.item.url]}, {id: "test", url: "extension:test/popup.html"}, resolve));
    assert.equal(result.ok, true);
    assert.deepEqual(browser.operations, ["manual"]);
  }
  const browser = load({saved: {excludedHosts: ["*.example.com", "notexample.com", "https://example.com", 2]}});
  await browser.start();
  assert.deepEqual(browser.operations, ["pause", "prepare", "commit"]);
});

test("selection links keep balanced URL brackets and strip unmatched punctuation", () => {
  const browser = load({automatic: false});
  const links = browser.context.wayline.textLinks(
    "(https://example.com/a_(b))) https://example.com/a[b]] https://example.com/a{b}}. " +
    "https://example.com/a_(b) https://example.com/plain,"
  );
  assert.deepEqual(Array.from(links), ["https://example.com/a_(b)", "https://example.com/a[b]",
    "https://example.com/a%7Bb%7D", "https://example.com/plain"]);
});

test("custom capture suffixes keep compound data types and reject active components", async () => {
  const browser = load({fields: {filename: "C:\\Downloads\\file.tar.zst"}, saved: {
    captureAll: false,
    captureSuffixes: ["tar.zst", ".asset_v2", "file+data", "data.exe", "application", "sh", "chm", "xll", "bin.data"]
  }});
  const settings = await browser.context.wayline.settings();
  assert.deepEqual(Array.from(settings.captureSuffixes), ["tar.zst", "asset_v2", "file+data", "data.exe", "bin.data"]);
  await browser.start();
  assert.equal(browser.requests[0].customSuffix, "tar.zst");
  assert.deepEqual(browser.operations, ["pause", "prepare", "commit"]);
});

test("media scanner collects video sources and VTT/SRT subtitle tracks and optional cookies are forwarded", async () => {
  const browser = load({
    permission: true,
    saved: {includeCookies: true},
    fields: {filename: "C:\\Downloads\\archive.zip"},
  });
  browser.api.cookies = {getAll: async () => [{name: "cf_clearance", value: "abc123"}]};
  await browser.start();
  assert.equal(browser.requests[0].cookies, "cf_clearance=abc123");

  const fakeDoc = {
    querySelectorAll: sel => sel === "track[src]"
      ? [{src: "https://example.com/subs.vtt", label: "English", srclang: "en"}]
      : [],
  };
  assert.ok(browser.context.wayline.subtitleSuffixes.has("vtt"));
  assert.equal(browser.context.wayline.linkFilename("https://cdn.example/dl?file=subtitles.srt"), "subtitles.srt");
  assert.ok(fakeDoc.querySelectorAll("track[src]").length === 1);
});

test("adding a site exclusion releases a paused browser download at the next check", async () => {
  const browser = load();
  await browser.start();
  browser.state.excludedHosts = ["example.com"];
  await browser.poll();
  assert.deepEqual(browser.operations, ["pause", "prepare", "commit", "resume", "abandon"]);
  assert.equal(browser.state[alarmName], undefined);
});

test("restart releases an uncommitted pause and disabling releases a committed pause", async () => {
  const startTime = new Date().toISOString();
  const interrupted = load({fields: {startTime, paused: true, canResume: true}, saved: {
    [alarmName]: {receipt, startTime, deadline: Date.now() + 60_000, phase: "pausing", bytes: 100}
  }});
  await flush();
  assert.deepEqual(interrupted.operations, ["abandon", "resume"]);
  assert.equal(interrupted.state[alarmName], undefined);

  const active = load();
  await active.start();
  assert.equal(await active.context.stopWaylineTakeovers(), 0);
  assert.equal(active.state.automatic, false);
  assert.deepEqual(active.operations, ["pause", "prepare", "commit", "resume", "abandon"]);
});

test("Chromium holds suggest() across fast 100%-buffered subtitle and ISO downloads until cancel, or releases suggest() on decline", async () => {
  // Fast 183 KB .srt: bytesReceived === totalBytes when onDeterminingFilename fires,
  // and downloads.search() omits filename until suggest() is called.
  const srt = load({fields: {
    url: "https://cdn.example/subs/movie.srt",
    finalUrl: "https://cdn.example/subs/movie.srt",
    filename: "movie.srt",
    totalBytes: 187546,
    bytesReceived: 187546,
    mime: "application/octet-stream",
  }});
  const origSearch = srt.api.downloads.search;
  let suggested = false;
  srt.api.downloads.search = async query => {
    const rows = await origSearch(query);
    return suggested ? rows : rows.map(r => ({...r, filename: ""}));
  };
  const ret = await srt.determine(() => { suggested = true; srt.operations.push("suggest"); });
  assert.deepEqual(ret, [true]);
  // Held paused while queued — suggest() NOT called yet!
  assert.deepEqual(srt.operations, ["pause", "prepare", "commit"]);
  assert.equal(suggested, false);
  assert.equal(srt.state[alarmName].url, undefined);

  await srt.poll();
  // Cancelled BEFORE suggest(), then activate -> erase -> ack
  const cancelIdx = srt.operations.indexOf("cancel");
  const suggestIdx = srt.operations.indexOf("suggest");
  assert.ok(cancelIdx >= 0 && suggestIdx > cancelIdx);
  assert.deepEqual(srt.operations, ["pause", "prepare", "commit", "status", "cancel", "suggest", "activate", "erase", "ack"]);

  // Declined / failed takeover: suggest() IS called BEFORE resume so Chrome finishes saving
  const declined = load({
    fields: {filename: "keep.zip", totalBytes: 187546, bytesReceived: 187546},
    response: {status: {state: "failed"}},
  });
  let declinedSuggested = false;
  await declined.determine(() => { declinedSuggested = true; declined.operations.push("suggest"); });
  assert.equal(declinedSuggested, false);
  await declined.poll();
  const relSuggestIdx = declined.operations.indexOf("suggest");
  const resumeIdx = declined.operations.indexOf("resume");
  assert.ok(relSuggestIdx >= 0 && resumeIdx > relSuggestIdx);
  assert.deepEqual(declined.operations, ["pause", "prepare", "commit", "status", "suggest", "resume", "abandon"]);
});

test("Chrome completing a file before desktop readiness preserves the browser copy", async () => {
  const browser = load({fields: {filename: "movie.srt", bytesReceived: 100}});
  browser.api.downloads.removeFile = async () => { browser.operations.push("removeFile"); };
  await browser.determine();
  Object.assign(browser.item, {state: "complete", paused: true, canResume: false});
  await browser.poll();
  assert.deepEqual(browser.operations, ["pause", "prepare", "commit", "status", "suggest", "abandon"]);
  assert.equal(browser.state[alarmName], undefined);
  assert.equal(browser.item.state, "complete");
});

test("zero-config auto-pairing retrieves token from /v1/pair and strict IDM cancel/claimed never resume in Chrome", async () => {
  const auto = load({
    saved: {token: ""},
    response: {pair: {ok: true, token: "auto-paired-tok", version: "2.0.0", port: 8769}},
  });
  await flush();
  assert.equal(auto.state.token, "auto-paired-tok");
  assert.ok(auto.operations.includes("pair"));
  await auto.start();
  assert.ok(auto.operations.includes("prepare"));
  assert.ok(auto.operations.includes("commit"));

  for (const state of ["claimed", "cancelled"]) {
    const strict = load({
      fields: {filename: "movie.srt", url: "https://cdn.example/movie.srt",
        finalUrl: "https://cdn.example/movie.srt", totalBytes: 187546, bytesReceived: 187546},
      response: {status: {state}},
    });
    await strict.determine();
    await strict.poll();
    assert.equal(strict.operations.includes("resume"), false, `${state} must never resume in browser`);
    assert.ok(strict.operations.includes("cancel"), `${state} must cancel in browser`);
    assert.ok(strict.operations.includes("erase"), `${state} must erase browser history entry`);
    assert.ok(strict.operations.includes("ack"), `${state} must ack bridge`);
  }
});

test("Safe Browsing scanning states and transient post-commit changes never resume Chrome when desktop claimed", async () => {
  for (const danger of ["asyncScanning", "deepScannedSafe", "allowlistedByPolicy", "promptForScanning"]) {
    const scanning = load({
      fields: {filename: "C:\\Downloads\\ZoomInstallerFull.exe", totalBytes: 5_000_000, danger: "safe"},
      response: {prepare: {receipt, mode: "exclusive", confirm: true}, status: {state: "claimed"}},
    });
    await scanning.start();
    // Chrome transitions danger to scanning and transiently sets canResume: false / totalBytes change.
    scanning.item.danger = danger;
    scanning.item.canResume = false;
    scanning.item.totalBytes = 5_000_128;
    await scanning.poll();
    assert.equal(scanning.operations.includes("resume"), false, `${danger} must not resume Chrome`);
    assert.ok(scanning.operations.includes("cancel"), `${danger} must cancel Chrome`);
    assert.ok(scanning.operations.includes("ack"), `${danger} must ack desktop`);
  }
});

test("discardInBrowser preserves completed files and abandons claimed handoff if cancel fails", async () => {
  // A completed browser copy must survive even when the desktop prompt is cancelled.
  const removed = [];
  const tiny = load({
    fields: {filename: "C:\\Downloads\\shopledger.zip", totalBytes: 33126},
    response: {status: {state: "claimed"}},
  });
  tiny.api.downloads.removeFile = async id => { removed.push(id); };
  await tiny.start();
  tiny.item.state = "complete";
  tiny.item.paused = false;
  await tiny.poll();
  assert.deepEqual(removed, []);
  assert.equal(tiny.operations.includes("erase"), false);
  assert.equal(tiny.operations.includes("ack"), false);
  assert.ok(tiny.operations.includes("abandon"));

  // 2. Persistent cancel failure during claimed abandons so desktop closes its prompt instead of duplicating
  const unkillable = load({
    cancelFails: true,
    response: {status: {state: "claimed"}},
  });
  await unkillable.start();
  await unkillable.poll();
  assert.ok(unkillable.operations.includes("abandon"), "failed cancel must abandon desktop handoff");
  assert.equal(unkillable.operations.includes("ack"), false, "failed cancel must not ack claimed");
});

test("autoPair ignores stale response if user changed port while pairing was in flight", async () => {
  const browser = load({saved: {token: "", port: 8769}});
  let resolveFetch;
  browser.context.fetch = () => new Promise(resolve => { resolveFetch = resolve; });
  const pendingPair = browser.context.wayline.autoPair();
  await flush();
  // User switches to a custom port before 8769 replies
  browser.state.port = 9999;
  resolveFetch({ok: true, status: 200, json: async () => ({ok: true, token: "stale-8769-token", port: 8769})});
  const res = await pendingPair;
  assert.equal(res, null);
  assert.equal(browser.state.port, 9999);
  assert.equal(browser.state.token, "");
});

test("autoPair accepts an identical pairing completed concurrently in the popup", async () => {
  const browser = load({saved: {token: "", port: 8769}});
  await flush();
  let resolveFetch;
  browser.context.fetch = () => new Promise(resolve => { resolveFetch = resolve; });
  const pendingPair = browser.context.wayline.autoPair();
  await flush();
  browser.state.token = "same-connection";
  resolveFetch({ok: true, status: 200, json: async () => ({token: "same-connection"})});
  assert.equal((await pendingPair)?.token, "same-connection");
});

test("autoPair preserves a connection token edited while pairing was in flight", async () => {
  const browser = load();
  await flush();
  let resolveFetch;
  browser.context.fetch = () => new Promise(resolve => { resolveFetch = resolve; });
  const pendingPair = browser.context.wayline.autoPair({force: true});
  await flush();
  browser.state.token = "manually-saved-token";
  resolveFetch({ok: true, status: 200, json: async () => ({token: "stale-token"})});
  assert.equal(await pendingPair, null);
  assert.equal(browser.state.token, "manually-saved-token");
});
