"use strict";
(() => {
  const root = document.documentElement;
  const picker = document.getElementById("theme-choice");
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  const key = "mcp-printer-theme";
  const valid = value => ["system", "light", "dark"].includes(value);
  let preference = "system";
  try { const saved = localStorage.getItem(key); if (valid(saved)) preference = saved; } catch (_) {}
  const preview = new URLSearchParams(location.search).get("theme");
  if (valid(preview)) preference = preview;
  function apply() {
    root.dataset.theme = preference === "system" ? (media.matches ? "dark" : "light") : preference;
    if (picker) picker.value = preference;
  }
  if (picker) picker.addEventListener("change", () => {
    preference = picker.value;
    try { localStorage.setItem(key, preference); } catch (_) {}
    apply();
  });
  media.addEventListener("change", () => { if (preference === "system") apply(); });
  apply();
  document.querySelectorAll("[data-copy]").forEach(button => button.addEventListener("click", async () => {
    const input = document.getElementById(button.dataset.copy);
    const status = document.getElementById("copy-status");
    try {
      await navigator.clipboard.writeText(input.value);
      button.textContent = "Copied";
      status.textContent = button.getAttribute("aria-label") + " copied.";
      setTimeout(() => { button.textContent = "Copy"; }, 1600);
    } catch (_) {
      input.focus(); input.select();
      status.textContent = "Text selected. Use your copy shortcut.";
    }
  }));
  const toggle = document.getElementById("password-toggle");
  if (toggle) toggle.addEventListener("click", () => {
    const input = document.getElementById("printer-password");
    const show = input.type === "password";
    input.type = show ? "text" : "password";
    toggle.textContent = show ? "Hide" : "Show";
    toggle.setAttribute("aria-label", show ? "Hide password" : "Show password");
    toggle.setAttribute("aria-pressed", String(show));
  });
  const form = document.getElementById("login-form");
  const submit = document.getElementById("sign-in");
  if (form) form.addEventListener("submit", () => { submit.disabled = true; submit.textContent = "Connecting…"; });
  window.addEventListener("pageshow", () => { if (submit) { submit.disabled = false; submit.textContent = "Sign in and connect →"; } });
})();
