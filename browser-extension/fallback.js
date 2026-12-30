"use strict";

(() => {
  const {api, settings, request, driveRelaySource, driveRelayPermission} = globalThis.wayline;
  const match = /^#(\d+)\/([\da-f-]{36})$/.exec(location.hash);
  const status = document.getElementById("status");
  const buttons = ["drive", "retry", "browser", "cancel"].map(id => document.getElementById(id));
  const send = (choice, extra = {}) => api.runtime.sendMessage({type: "wayline-browser-choice", id: Number(match?.[1]),
    prompt: match?.[2], choice, ...extra});
  let info;
  let session;
  let controller;
  let active = false;

  const enable = () => {
    buttons.forEach(button => { button.disabled = false; });
    document.getElementById("retry").disabled = info?.retryable === false && !session;
    document.getElementById("drive").disabled = !info?.driveEligible;
  };
  const expired = () => { status.textContent = "This prompt has expired. Check VeloGet or start a fresh Drive download."; };
  if (!match) { expired(); return; }

  async function startDrive(connect, permission) {
    if (active) return;
    active = true;
    const current = new AbortController();
    controller = current;
    const cancelled = () => { if (current.signal.aborted) throw new Error("Download cancelled."); };
    document.title = "VeloGet — Google Drive download";
    document.getElementById("reason").textContent = "Your Drive connection is handled inside the browser. Choose where to save in VeloGet.";
    buttons.forEach(button => { button.disabled = button.id !== "cancel"; });
    try {
      if (permission && !await permission) throw new Error("Drive access was not granted. You can connect again or cancel this download.");
      cancelled();
      if (!await api.permissions.contains(driveRelayPermission)) throw new Error("Connect Google Drive to grant access to its download host.");
      cancelled();
      const config = await settings();
      cancelled();
      if (!config.strict || !config.automatic) throw new Error("Automatic VeloGet handoff is disabled.");
      status.textContent = "Opening the VeloGet download window…";
      if (!session) {
        const opened = await send("drive", {connect});
        if (!opened?.ok) throw new Error(opened?.error || "This Drive download changed. Start a fresh download from Drive.");
        const source = driveRelaySource(opened.url);
        if (!source || source.sanitized !== opened.sanitized) throw new Error("The Drive source could not be verified.");
        session = {...opened, config};
        cancelled();
      } else {
        const consent = (await api.storage.local.get("driveRelayConsent")).driveRelayConsent === true;
        if (!consent) throw new Error("Connect Google Drive before retrying.");
        const opened = await request("/v1/drive", {op: "open", url: session.sanitized,
          filename: session.filename, bytes: session.bytes}, config);
        if (!/^[0-9a-f]{32}$/.test(opened.receipt) || !["pending", "ready"].includes(opened.state)) {
          throw new Error("VeloGet could not open the Drive download window.");
        }
        session.receipt = opened.receipt;
        session.config = config;
        cancelled();
      }
      document.getElementById("recovery").textContent = "Keep this tab open while the file transfers. Closing it cancels the VeloGet transfer.";
      const result = await globalThis.velogetDriveRelay.transfer({...session, signal: current.signal,
        onState: text => { status.textContent = text; document.title = `VeloGet — ${text}`; },
        onProgress: (bytes, total) => { status.textContent = total ?
          `Sending to VeloGet: ${Math.floor(bytes / total * 100)}%` : `Sending to VeloGet: ${bytes.toLocaleString()} bytes`; },
      });
      session.receipt = null;
      document.title = "VeloGet — Download received";
      status.textContent = `Received by VeloGet (${result.bytes.toLocaleString()} bytes).`;
      document.getElementById("recovery").textContent = "The file is now in VeloGet. This tab will close automatically.";
      buttons.forEach(button => { button.disabled = true; });
      setTimeout(() => window.close(), 1500);
    } catch (error) {
      if (session?.receipt) await request("/v1/drive", {op: "abort", receipt: session.receipt}, session.config).catch(() => {});
      status.textContent = error.message || "Drive could not transfer the file. Try a fresh Drive download.";
      if (!current.signal.aborted) enable();
      else buttons.forEach(button => { button.disabled = true; });
    } finally { active = false; controller = null; }
  }

  send("info").then(result => {
    if (!result?.ok) { expired(); return; }
    info = result;
    document.getElementById("filename").textContent = result.filename || "Download";
    document.getElementById("reason").textContent = result.reason || "VeloGet could not accept this download. It is paused.";
    document.getElementById("browser").hidden = result.strict !== false;
    document.getElementById("drive").hidden = !result.driveEligible;
    document.getElementById("drive-privacy").hidden = !result.driveEligible;
    if (result.driveGranted) {
      document.getElementById("drive").textContent = "Download with VeloGet";
      document.getElementById("drive-privacy").textContent = "Chrome has already granted Drive access. Use your existing sign-in for this and future supported downloads. Your Google cookies stay in Chrome.";
    }
    if (result.strict === false) document.getElementById("recovery").textContent = "Closing this tab resumes the browser download. It also resumes after two minutes.";
    status.textContent = "Choose how to continue.";
    enable();
    if (result.autoDrive) void startDrive(false);
  }, expired);

  document.getElementById("drive").addEventListener("click", () => {
    // Keep this call synchronous with the user's click: no automatic permission requests.
    const permission = info?.driveGranted ? null : api.permissions.request(driveRelayPermission);
    void startDrive(true, permission);
  });
  ["retry", "browser", "cancel"].forEach(id => document.getElementById(id).addEventListener("click", async () => {
    if (id === "cancel" && (active || session)) {
      controller?.abort();
      if (session?.receipt) await request("/v1/drive", {op: "abort", receipt: session.receipt}, session.config).catch(() => {});
      else await send("cancel").catch(() => {});
      status.textContent = "Download cancelled.";
      return;
    }
    if (id === "retry" && session) { await startDrive(false); return; }
    buttons.forEach(button => { button.disabled = true; });
    try {
      const result = await send(id);
      if (!result?.ok) throw new Error("unavailable");
      status.textContent = id === "retry" ? "Retried in VeloGet. Check its download window or the new attention prompt." :
        id === "browser" ? "Download continued in your browser." : "Download cancelled.";
    } catch { expired(); }
  }));

  addEventListener("pagehide", () => {
    controller?.abort();
    if (!session?.receipt) return;
    const {port, token} = session.config;
    fetch(`http://127.0.0.1:${port}/v1/drive`, {method: "POST", credentials: "omit", redirect: "error", keepalive: true,
      headers: {"Content-Type": "application/json", "X-Wayline-Token": token},
      body: JSON.stringify({op: "abort", receipt: session.receipt})}).catch(() => {});
  });
})();
