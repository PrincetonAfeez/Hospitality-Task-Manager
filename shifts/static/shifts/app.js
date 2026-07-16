window.addEventListener("DOMContentLoaded", () => {
  const sync = document.getElementById("sync-state");
  const update = () => {
    if (!sync) return;
    sync.textContent = navigator.onLine ? "Online" : "Offline";
    sync.dataset.state = navigator.onLine ? "online" : "offline";
  };
  update();
  window.addEventListener("online", update);
  window.addEventListener("offline", update);
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/static/shifts/sw.js").catch(() => {});
  }
});
