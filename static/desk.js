// Keeps the list up to date. The page also works without this: then reload it yourself.
const list = document.getElementById("list");
const offline = document.getElementById("offline");
let shown = null;
let sending = false;

// What a button or link does, to find it again after an update
const target = (element) => element.closest("form")?.action ?? element.href;

async function refresh() {
  if (sending || document.hidden) return; // a hidden tab doesn't keep Render awake
  try {
    const response = await fetch("/list");
    if (response.status === 401) { location.reload(); return; } // the login has ended
    if (!response.ok) throw new Error(response.status);
    const html = await response.text();
    offline.hidden = true;
    if (sending || html === shown) return;
    const focused = list.contains(document.activeElement) ? target(document.activeElement) : null;
    const open = list.querySelector("details")?.open;
    list.innerHTML = html;
    if (open) list.querySelector("details")?.setAttribute("open", "");
    if (focused) [...list.querySelectorAll("button, a")].find((e) => target(e) === focused)?.focus();
    shown = html;
  } catch {
    offline.hidden = false;
  }
}

// One click is enough: the server ignores a second one too
document.addEventListener("submit", (event) => {
  if (sending) { event.preventDefault(); return; }
  sending = true;
  const button = event.target.querySelector("button");
  button.textContent = button.classList.contains("main") ? "Posting…" : "Working…";
  setTimeout(() => document.querySelectorAll("button").forEach((b) => { b.disabled = true; }));
});

// Coming back with the browser's Back button
window.addEventListener("pageshow", (event) => { if (event.persisted) location.reload(); });

// Drop the "?changed=1" so that a reload doesn't show the notice again
if (location.search) history.replaceState(null, "", "/");

refresh();
setInterval(refresh, 3000);
