"use strict";

(() => {
  const api = globalThis.browser || globalThis.chrome;
  const match = /^#(\d+)\/([\da-f-]{36})$/.exec(location.hash);
  const status = document.getElementById("status");
  const buttons = ["browser", "cancel"].map(id => document.getElementById(id));
  const send = choice => api.runtime.sendMessage({type: "wayline-browser-choice", id: Number(match?.[1]), prompt: match?.[2], choice});
  const expired = () => { status.textContent = "This prompt has expired. Check your browser downloads."; };
  if (!match) { expired(); return; }
  send("info").then(result => {
    if (!result?.ok) { expired(); return; }
    document.getElementById("filename").textContent = result.filename || "Download";
    status.textContent = "Choose how to continue.";
    buttons.forEach(button => { button.disabled = false; });
  }, expired);
  buttons.forEach(button => button.addEventListener("click", async () => {
    buttons.forEach(current => { current.disabled = true; });
    try {
      const result = await send(button.id);
      if (!result?.ok) throw new Error("unavailable");
      status.textContent = button.id === "browser" ? "Download continued in your browser." : "Download cancelled.";
    } catch { expired(); }
  }));
})();
