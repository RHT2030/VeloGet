"use strict";

// Runs only in the extension's isolated world for a site the user enabled.
(() => {
  if (globalThis.velogetPlayerCleanup) return;
  const api = globalThis.browser || globalThis.chrome;
  const media = globalThis.velogetMedia;
  const controls = new Map();
  const encrypted = new WeakSet();
  const starting = new WeakSet();
  const events = new AbortController();
  const resize = new ResizeObserver(schedule);
  const mutations = new MutationObserver(schedule);
  let frame = 0;

  function close(control, focus = false) {
    control.panel.hidden = true;
    control.button.setAttribute("aria-expanded", "false");
    if (focus) control.button.focus();
  }

  function remove(video) {
    const control = controls.get(video);
    if (!control) return;
    controls.delete(video);
    control.probe.abort();
    control.host.remove();
    resize.unobserve(video);
  }

  function cleanup() {
    events.abort();
    mutations.disconnect();
    resize.disconnect();
    cancelAnimationFrame(frame);
    for (const video of controls.keys()) remove(video);
    api.runtime.onMessage.removeListener(refresh);
    delete globalThis.velogetPlayerCleanup;
  }

  function refresh(message) {
    if (message?.type !== "veloget-video-refresh") return false;
    checkAccess().then(enabled => { if (!enabled) cleanup(); });
    return false;
  }

  async function checkAccess() {
    try { return (await api.runtime.sendMessage({type: "veloget-video-active"}))?.enabled === true; }
    catch { return false; }
  }

  function schedule() {
    if (frame || events.signal.aborted) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      synchronize();
    });
  }

  function appendOptions(control, options) {
    control.panel.replaceChildren(control.feedback);
    for (const option of options) {
      const {quality, size} = media.details(option);
      const choice = document.createElement("button");
      choice.type = "button";
      choice.className = "choice";
      const name = document.createElement("span");
      name.textContent = `${option.format} · ${quality}`;
      const metadata = document.createElement("small");
      metadata.textContent = size;
      choice.append(name, metadata);
      choice.addEventListener("click", event => {
        if (event.isTrusted && !control.sending) void download(control, option);
      });
      control.panel.append(choice);
    }
  }

  async function download(control, option) {
    const {video, feedback, button} = control;
    if (controls.get(video) !== control || !video.isConnected || video.mediaKeys || encrypted.has(video) ||
        control.signature !== JSON.stringify(media.sources(video))) {
      schedule();
      return;
    }
    control.sending = true;
    control.panel.setAttribute("aria-busy", "true");
    feedback.textContent = "Sending to VeloGet…";
    try {
      const result = await api.runtime.sendMessage({type: "veloget-video-download", url: option.url});
      if (!result?.ok) throw new Error(result?.error || "Could not reach VeloGet.");
      feedback.textContent = "Sent to VeloGet.";
      button.textContent = "✓ Sent to VeloGet";
    } catch (error) {
      feedback.textContent = error.message;
    } finally {
      control.sending = false;
      control.panel.removeAttribute("aria-busy");
    }
  }

  function create(video, items, signature) {
    const host = document.createElement("div");
    host.setAttribute("data-veloget-video-picker", "");
    host.style.cssText = "all:initial;position:fixed;z-index:2147483647;display:none";
    const shadow = host.attachShadow({mode: "closed"});
    const style = document.createElement("style");
    style.textContent = `
      :host { color-scheme: dark; }
      .wrap { display: flex; flex-direction: column; align-items: flex-end; gap: 5px; }
      button, .panel { box-sizing: border-box; background: #151923; color: #f2f6f8;
        font: 600 13px/1.35 system-ui, sans-serif; }
      button { cursor: pointer; }
      .toggle { min-height: 32px; border: 1px solid #ff7354; border-radius: 8px; padding: 5px 10px;
        box-shadow: 0 3px 10px #0008; }
      button:focus-visible { outline: 2px solid #ffad9a; outline-offset: -2px; }
      .panel { width: min(270px, calc(100vw - 16px)); max-height: min(230px, 45vh); overflow-y: auto;
        padding: 4px; border: 1px solid #596172; border-radius: 8px; box-shadow: 0 5px 18px #0009; }
      .choice { display: grid; gap: 3px; width: 100%; text-align: start; border: 0; padding: 7px 10px;
        border-radius: 4px; }
      .choice:hover, .choice:focus-visible { background: #293345; }
      small { color: #c1cbdb; font-size: 12px; font-weight: 400; }
      .feedback { margin: 0; padding: 5px 10px; overflow-wrap: anywhere; font-weight: 400; }
      .feedback:empty { padding: 0; }
    `;
    const wrap = document.createElement("div");
    wrap.className = "wrap";
    const button = document.createElement("button");
    button.type = "button";
    button.className = "toggle";
    button.textContent = "↓ Download video";
    button.setAttribute("aria-expanded", "false");
    button.setAttribute("aria-controls", "renditions");
    const panel = document.createElement("div");
    panel.className = "panel";
    panel.id = "renditions";
    panel.role = "group";
    panel.setAttribute("aria-label", "Available video downloads");
    panel.hidden = true;
    const feedback = document.createElement("p");
    feedback.className = "feedback";
    feedback.setAttribute("role", "status");
    const control = {video, host, button, panel, feedback, signature, probe: new AbortController(), options: []};
    button.addEventListener("click", event => {
      if (!event.isTrusted) return;
      if (!panel.hidden) return close(control);
      for (const other of controls.values()) if (other !== control) close(other);
      panel.hidden = false;
      button.setAttribute("aria-expanded", "true");
    });
    wrap.addEventListener("keydown", event => {
      if (event.key === "Escape" && !panel.hidden) {
        event.stopPropagation();
        close(control, true);
      }
    });
    wrap.append(button, panel);
    shadow.append(style, wrap);
    controls.set(video, control);
    resize.observe(video);
    media.inspect(items, control.probe.signal).then(options => {
      if (control.probe.signal.aborted || !options.length) return;
      control.options = options;
      appendOptions(control, options);
      if (video.isConnected) document.documentElement.append(host);
      schedule();
    });
    return control;
  }

  function position(control) {
    const {video, host} = control;
    const rect = video.getBoundingClientRect();
    const shown = control.options.length && rect.width >= 130 && rect.height >= 35 &&
      rect.bottom > 35 && rect.top < innerHeight - 32 && rect.right > 130 && rect.left < innerWidth - 130 &&
      getComputedStyle(video).visibility === "visible";
    host.style.display = shown ? "block" : "none";
    if (!shown) return close(control);
    host.style.top = `${Math.max(4, rect.top + 6)}px`;
    host.style.right = `${Math.max(4, innerWidth - rect.right + 6)}px`;
  }

  function synchronize() {
    for (const video of controls.keys()) if (!video.isConnected) remove(video);
    for (const video of document.querySelectorAll("video")) {
      const previous = controls.get(video);
      if (starting.has(video) || video.mediaKeys || encrypted.has(video) ||
          (!previous && !video.played.length && (video.paused || video.readyState < 2))) {
        remove(video);
        continue;
      }
      const items = media.sources(video);
      const signature = JSON.stringify(items);
      if (previous?.signature === signature) {
        position(previous);
        continue;
      }
      remove(video);
      if (items.length) position(create(video, items, signature));
    }
  }

  function onVideoEvent(event) {
    const video = event.target;
    if (video?.localName !== "video" || !event.isTrusted) return;
    if (event.type === "encrypted") encrypted.add(video);
    else if (event.type === "loadstart" || event.type === "emptied") {
      encrypted.delete(video);
      starting.add(video);
      remove(video);
    } else if (event.type === "playing") starting.delete(video);
    schedule();
  }

  async function start() {
    if (!await checkAccess() || events.signal.aborted) return cleanup();
    api.runtime.onMessage.addListener(refresh);
    const options = {capture: true, signal: events.signal};
    for (const name of ["playing", "loadedmetadata", "loadstart", "emptied", "encrypted"]) {
      document.addEventListener(name, onVideoEvent, options);
    }
    document.addEventListener("pointerdown", event => {
      for (const control of controls.values()) if (event.target !== control.host && !control.panel.hidden) close(control);
    }, options);
    addEventListener("scroll", schedule, {...options, passive: true});
    addEventListener("resize", schedule, options);
    addEventListener("pagehide", event => { if (!event.persisted) cleanup(); }, options);
    addEventListener("pageshow", event => { if (event.persisted) refresh({type: "veloget-video-refresh"}); }, options);
    mutations.observe(document.documentElement, {subtree: true, childList: true, attributes: true,
      attributeFilter: ["src", "type", "label", "data-quality", "res", "title", "kind", "srclang"]});
    schedule();
  }

  globalThis.velogetPlayerCleanup = cleanup;
  void start();
})();
