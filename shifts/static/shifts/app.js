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

  // Build the replay payload for a queued form. Returns null when the action
  // cannot honestly be represented offline.
  function offlinePayload(form, data) {
    const action = form.dataset.offlineAction;
    if (action === "skip") return { reason: data.get("reason") || "" };
    if (action !== "complete") return {};

    const file = data.get("file");
    if (file && file.size > 0) {
      // A photo needs a live multipart upload. Queueing the completion without
      // it would land a task in completion_pending_evidence with the photo lost.
      return null;
    }
    const kind = data.get("kind");
    if (!kind) return {};
    return {
      evidence: {
        kind,
        text_value: data.get("text_value") || "",
        numeric_value: data.get("numeric_value") || null,
      },
      evidence_key: crypto.randomUUID(),
    };
  }

  // Intercept task action forms while offline so work is never lost mid-shift.
  function interceptTaskForms() {
    document.body.addEventListener("submit", async (event) => {
      const form = event.target;
      if (!form.matches("form[data-offline-action]")) return;
      if (navigator.onLine) return;

      event.preventDefault();
      const data = new FormData(form);
      const payload = offlinePayload(form, data);
      if (payload === null) {
        notify("Photo evidence needs a connection. Reconnect, then submit this one again.");
        return;
      }

      await writeOne({
        idempotency_key: crypto.randomUUID(),
        action: form.dataset.offlineAction,
        task_id: Number(form.dataset.taskId),
        location_id: Number(form.dataset.locationId),
        captured_at: new Date().toISOString(),
        payload,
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

    // Registered from the root so the worker's scope covers the whole app;
    // /static/shifts/sw.js could only ever control /static/shifts/.
    if ("serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {});
    }

    // PWA install prompt — show a lightweight banner when the browser offers it.
    let deferredInstall = null;
    window.addEventListener("beforeinstallprompt", (event) => {
      event.preventDefault();
      deferredInstall = event;
      const banner = document.getElementById("install-banner");
      if (banner) banner.classList.add("is-visible");
    });
    document.getElementById("install-app")?.addEventListener("click", async () => {
      if (!deferredInstall) return;
      deferredInstall.prompt();
      await deferredInstall.userChoice;
      deferredInstall = null;
      document.getElementById("install-banner")?.classList.remove("is-visible");
    });
    document.getElementById("install-dismiss")?.addEventListener("click", () => {
      document.getElementById("install-banner")?.classList.remove("is-visible");
    });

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
