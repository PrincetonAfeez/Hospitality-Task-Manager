/*
 * Shift OS floor client.
 *
 * The offline story used to be a label: this file toggled "Online"/"Offline"
 * text while the `captured_offline` checkbox, `client_idempotency_key` and the
 * whole OfflineReplayConflict model went unused. There was no queue and no
 * replay. This adds both, against POST /api/v1/offline/replay/.
 */
(() => {
  "use strict";

  const DB_NAME = "shift-os-queue";
  const STORE = "mutations";
  const REPLAY_URL = "/api/v1/offline/replay/";

  function csrfToken() {
    const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
  }

  function openDb() {
    return new Promise((resolve, reject) => {
      const request = indexedDB.open(DB_NAME, 1);
      request.onupgradeneeded = () => {
        const db = request.result;
        if (!db.objectStoreNames.contains(STORE)) {
          db.createObjectStore(STORE, { keyPath: "idempotency_key" });
        }
      };
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
  }

  function readAll() {
    return openDb().then(
      (db) =>
        new Promise((resolve, reject) => {
          const req = db.transaction(STORE, "readonly").objectStore(STORE).getAll();
          req.onsuccess = () => resolve(req.result || []);
          req.onerror = () => reject(req.error);
        })
    );
  }

  function writeOne(mutation) {
    return openDb().then(
      (db) =>
        new Promise((resolve, reject) => {
          const tx = db.transaction(STORE, "readwrite");
          tx.objectStore(STORE).put(mutation);
          tx.oncomplete = () => resolve();
          tx.onerror = () => reject(tx.error);
        })
    );
  }

  function deleteMany(keys) {
    return openDb().then(
      (db) =>
        new Promise((resolve, reject) => {
          const tx = db.transaction(STORE, "readwrite");
          const store = tx.objectStore(STORE);
          keys.forEach((key) => store.delete(key));
          tx.oncomplete = () => resolve();
          tx.onerror = () => reject(tx.error);
        })
    );
  }

  async function flush() {
    if (!navigator.onLine) return;
    const mutations = await readAll();
    if (!mutations.length) return;

    let response;
    try {
      response = await fetch(REPLAY_URL, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRFToken": csrfToken() },
        credentials: "same-origin",
        body: JSON.stringify({ mutations }),
      });
    } catch {
      return; // Still offline; keep the queue intact and retry later.
    }
    if (!response.ok) return;

    const body = await response.json();
    const results = body.results || [];
    // Applied, duplicate and conflict all leave the queue: a conflict has been
    // durably recorded server-side as an OfflineReplayConflict for a manager to
    // adjudicate, so replaying it would only duplicate that record.
    const settled = results
      .filter((r) => ["applied", "duplicate", "conflict"].includes(r.status))
      .map((r) => r.idempotency_key);
    if (settled.length) await deleteMany(settled);

    const conflicts = results.filter((r) => r.status === "conflict");
    if (conflicts.length) {
      notify(
        `${conflicts.length} offline action(s) could not be applied and were saved for a manager to review.`
      );
    }
    await render();
    if (settled.length && !conflicts.length) window.location.reload();
  }

  function notify(text) {
    let bar = document.querySelector(".messages");
    if (!bar) {
      bar = document.createElement("div");
      bar.className = "messages";
      bar.setAttribute("role", "status");
      document.querySelector("main")?.before(bar);
    }
    const line = document.createElement("div");
    line.className = "message warning";
    line.textContent = text;
    bar.appendChild(line);
  }

  async function render() {
    const badge = document.getElementById("sync-state");
    if (!badge) return;
    const pending = (await readAll()).length;
    const online = navigator.onLine;
    badge.dataset.state = online ? "online" : "offline";
    if (pending) {
      badge.textContent = `${online ? "Syncing" : "Offline"} · ${pending}`;
    } else {
      badge.textContent = online ? "Online" : "Offline";
    }
  }

  // Intercept task action forms while offline so work is never lost mid-shift.
  function interceptTaskForms() {
    document.body.addEventListener("submit", async (event) => {
      const form = event.target;
      if (!form.matches("form[data-offline-action]")) return;
      if (navigator.onLine) return;

      event.preventDefault();
      const data = new FormData(form);
      await writeOne({
        idempotency_key: crypto.randomUUID(),
        action: form.dataset.offlineAction,
        task_id: Number(form.dataset.taskId),
        location_id: Number(form.dataset.locationId),
        captured_at: new Date().toISOString(),
        payload: { reason: data.get("reason") || "" },
      });
      notify("Saved offline. It will sync when you're back online.");
      form.closest(".task-card")?.classList.add("task-queued");
      await render();
    });
  }

  window.addEventListener("DOMContentLoaded", () => {
    render();
    interceptTaskForms();

    window.addEventListener("online", () => {
      render();
      flush();
    });
    window.addEventListener("offline", render);

    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/static/shifts/sw.js").catch(() => {});
    }

    // Clear every cache and queue on logout; floor tablets are shared devices.
    document.querySelector('form[action*="logout"]')?.addEventListener("submit", () => {
      navigator.serviceWorker?.controller?.postMessage("purge");
      indexedDB.deleteDatabase(DB_NAME);
    });

    // htmx posts need the CSRF token; the header is set once, centrally.
    document.body.addEventListener("htmx:configRequest", (event) => {
      event.detail.headers["X-CSRFToken"] = csrfToken();
    });

    flush();
    setInterval(flush, 30000);
  });
})();
