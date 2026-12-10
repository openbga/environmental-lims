// Capture the entire sample from the eligible form that was opened online.
window.vrDirectHandovers = function (field) {
  "use strict";

  const SAVED = "Handover saved on this device. Open Field device while connected to send it.";
  const ALREADY_SAVED = "This sample has a handover saved on this device. Check Saved direct handovers on Field device.";
  const REMOVED = "This handover is no longer saved on this device. Reopen the submission and review its current status before recording another handover.";
  const SIGN_IN = "Sign in again and reopen this handover on its registered browser.";
  const REVOKED = "This browser registration was revoked. Contact the laboratory.";
  const CAPTURE_DISABLED = "Offline capture is unavailable for this sign-in. While connected, use Record handover.";
  const EXPIRED = "The offline capture period has expired. Sign in again before saving a new handover.";
  const UNAVAILABLE = "This sample is unavailable for direct handover. Return to the submission to check its current status.";
  const CHECKING = "Checking handover eligibility…";
  const SAVE_HINT = "Keep this form open if you lose connection. At handover, record the bottle condition and save it on this device.";

  function capture(root) {
    const {
      scope, signIn, captureWindow, submissionId, snapshotNumber, sampleId, clientSampleId,
      shipmentNumber, cocReference, samplerName, deviceName, serverNow, verifiedAt, offlineUntil, handoverUrl,
    } = root.dataset;
    const form = root.querySelector("form");
    const save = form.querySelector("[data-direct-handover-save]");
    const submit = form.querySelector("button[type=submit]");
    const fields = form.querySelector(".vr-form-section");
    const status = root.querySelector("[data-direct-handover-status]");
    const device = root.querySelector("[data-direct-handover-device]");
    const deviceLink = device.querySelector("a");
    const observations = ["condition", "seal_numbers"].map((name) => form.elements.namedItem(name));
    const errors = observations.map((control) => field.localSaveError(control));
    const bottles = Array.from(root.querySelectorAll("[data-direct-handover-bottles] .vr-id"),
      (bottle) => bottle.textContent);
    const elapsed = field.elapsedTimer();
    const url = new URL(handoverUrl, location.href);
    const storageSupported = typeof window.indexedDB !== "undefined";
    const lifetime = new AbortController();
    const options = { signal: lifetime.signal };
    const removal = new MutationObserver(() => {
      if (!root.isConnected) dispose();
    });
    removal.observe(root.closest("#vr-form-content") || root.parentElement, { childList: true, subtree: true });

    let leaving = false;
    let checkingStorage = true;
    let checkingAccess = false;
    let saving = false;
    let submitting = false;
    let saved;
    let custodyUnavailable = false;
    let windowExpired = false;
    let denied = false;
    let storageProblem = "";
    let timer;

    const active = () => !denied && !leaving && root.isConnected && !form.closest("[inert]");
    const sameSignIn = () => window.vrFieldIdentity.sameSignIn(signIn);

    function dispose() {
      clearTimeout(timer);
      removal.disconnect();
      lifetime.abort();
    }

    function deny(state) {
      if (denied || !root.isConnected) return;
      denied = true;
      dispose();
      const restoreFocus = root.contains(document.activeElement);
      form.dispatchEvent(new CustomEvent("vr:form-saved", { bubbles: true }));
      root.replaceChildren(status);
      status.hidden = false;
      status.textContent = state === field.REVOKED ? REVOKED : SIGN_IN;
      if (restoreFocus) {
        status.tabIndex = -1;
        status.focus();
      }
    }

    function expiryRemaining() {
      return Number(offlineUntil) - Number(serverNow) - elapsed();
    }

    function refusal() {
      if (!sameSignIn()) return SIGN_IN;
      if (custodyUnavailable) return UNAVAILABLE;
      if (offlineUntil === verifiedAt) return CAPTURE_DISABLED;
      if (windowExpired || !(expiryRemaining() > 0)) return EXPIRED;
      if (!captureWindow || typeof crypto?.randomUUID !== "function") return CAPTURE_DISABLED;
      if (!storageSupported || storageProblem) return storageProblem || field.STORAGE_UNAVAILABLE;
      if (checkingAccess && navigator.onLine) return CHECKING;
      return "";
    }

    function update(message = "") {
      clearTimeout(timer);
      if (!active()) return;
      if (!sameSignIn()) {
        deny(field.UNVERIFIED);
        return;
      }
      const reason = refusal();
      const locked = saving || Boolean(saved) || custodyUnavailable;
      fields.disabled = locked;
      submit.disabled = locked || checkingStorage || !navigator.onLine;
      save.disabled = locked || checkingStorage || submitting || Boolean(reason);
      device.hidden = !saved || saved.message === REMOVED;
      const note = saved?.message || reason || message ||
        (navigator.onLine ? SAVE_HINT : "Connection lost. Save the handover on this device before closing the form.");
      if (status.textContent !== note) status.textContent = note;
      if (!reason && !saved) timer = setTimeout(update, Math.min(expiryRemaining(), 2147483647));
    }

    function accessSample(mode, operation) {
      return field.accessHandovers(scope, mode, (store, done) => {
        const lookup = store.index("shipment").getAll([scope, submissionId, snapshotNumber]);
        lookup.onsuccess = () => operation(store, lookup.result.find((row) => row.sample_id === sampleId), done);
      }, true);
    }

    async function checkSaved() {
      if (!storageSupported || denied || !sameSignIn()) {
        checkingStorage = false;
        update();
        return;
      }
      const previous = saved;
      let focusTarget;
      try {
        const stored = await accessSample("readonly", (_store, row, done) => done(row));
        if (stored === field.REVOKED) {
          deny(field.REVOKED);
          return;
        }
        // A read started before our own save must not overwrite the newly committed state.
        if (saved !== previous) return;
        if (!saved && stored) {
          saved = { deliveryId: stored.delivery_id, message: ALREADY_SAVED };
          if (form.contains(document.activeElement)) focusTarget = deviceLink;
        } else if (saved && saved.message !== REMOVED && stored?.delivery_id !== saved.deliveryId) {
          saved = { ...saved, message: REMOVED };
          if (device.contains(document.activeElement)) {
            status.tabIndex = -1;
            focusTarget = status;
          }
        }
      } catch {
        storageProblem = field.STORAGE_UNAVAILABLE;
      } finally {
        checkingStorage = false;
        // Another tab's save can arrive while this dialog is submitting. The server
        // still checks that this exact sample has no earlier handover before recording.
        update();
        if (active()) focusTarget?.focus();
      }
    }

    async function verify() {
      if (!active() || checkingAccess || !navigator.onLine || !sameSignIn()) return;
      checkingAccess = true;
      update();
      try {
        const response = await fetch(url, {
          method: "HEAD", credentials: "same-origin", redirect: "manual", cache: "no-store",
          headers: { [field.SCOPE_HEADER]: scope },
          signal: window.AbortSignal?.timeout?.(field.CONNECTION_TIMEOUT),
        });
        const state = response.headers.get(field.STATE_HEADER);
        if (response.type === "opaqueredirect" || [401, 403].includes(response.status)) {
          await field.denyAccess(scope, state);
        } else if (state === "offline-window-expired") {
          windowExpired = true;
        } else if ([404, 409].includes(response.status)) {
          custodyUnavailable = true;
        }
      } catch {
        // A service or connection failure leaves the original time-limited grant in force.
      } finally {
        checkingAccess = false;
        update();
      }
    }

    save.addEventListener("click", async () => {
      if (!active() || save.disabled || refusal()) return;
      const capturedAt = new Date();
      let invalid;
      const values = Object.fromEntries(observations.map((control, index) => {
        const value = control.value.trim();
        const error = control.required && !value ? "Enter a value." :
          Array.from(value).length > control.maxLength ? `Enter at most ${control.maxLength} characters.` : "";
        errors[index](error);
        if (error) invalid ||= control;
        return [control.name, value];
      }));
      if (invalid) {
        update("Review the highlighted fields before saving the handover.");
        invalid.focus();
        return;
      }
      const entry = {
        scope, delivery_id: crypto.randomUUID(), submission_id: submissionId, snapshot_number: snapshotNumber,
        sample_id: sampleId, clientSampleId, shipmentNumber, cocReference, samplerName, deviceName, captureWindow,
        observations: {
          ...values, bottle_codes: bottles,
          handed_over_at: capturedAt.toISOString(), offset_minutes: -capturedAt.getTimezoneOffset(),
        },
      };
      saving = true;
      update("Saving handover…");
      let message = "";
      try {
        const result = await accessSample("readwrite", (store, stored, done) => {
          const problem = refusal();
          if (!active() || problem) done(problem || SIGN_IN);
          else if (stored) done({ deliveryId: stored.delivery_id, message: ALREADY_SAVED });
          else {
            store.add(entry);
            done({ deliveryId: entry.delivery_id, message: SAVED });
          }
        });
        if (result === field.REVOKED) {
          deny(field.REVOKED);
          return;
        }
        if (result?.deliveryId) saved = result;
        else message = result;
        if (result?.message === SAVED) {
          try {
            localStorage.setItem(field.directChangeKey, scope);
            localStorage.removeItem(field.directChangeKey);
          } catch {
            // The committed handover is still available in IndexedDB.
          }
          form.dispatchEvent(new CustomEvent("vr:form-saved", { bubbles: true }));
        }
      } catch {
        message = field.STORAGE_UNAVAILABLE + " The handover could not be saved.";
      } finally {
        saving = false;
        update(message);
        if (active() && saved && saved.message !== REMOVED) deviceLink.focus();
      }
    }, options);

    form.addEventListener("submit", (event) => {
      if (denied || saving || saved || custodyUnavailable || checkingStorage || submitting ||
          !navigator.onLine || !sameSignIn()) {
        event.preventDefault();
        event.stopImmediatePropagation();
        update();
      } else {
        submitting = true;
        update();
      }
    }, { ...options, capture: true });
    form.addEventListener("htmx:afterRequest", () => {
      submitting = false;
      // The dialog restores its temporarily disabled controls on the same event.
      queueMicrotask(() => update());
    }, options);
    observations.forEach((control, index) => control.addEventListener("input", () => errors[index](), options));
    document.addEventListener("vr:field-access-denied", (event) => {
      if (event.detail.scope === scope) deny(event.detail.state);
    }, options);
    document.addEventListener("vr:field-identity-changed", () => update(), options);
    window.addEventListener("storage", (event) => {
      if (event.key === field.directChangeKey && event.newValue === scope) checkSaved();
    }, options);
    function recheck() {
      checkSaved();
      verify();
    }
    window.addEventListener("online", recheck, options);
    window.addEventListener("offline", () => update(), options);
    window.addEventListener("focus", recheck, options);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) recheck();
    }, options);
    window.addEventListener("pagehide", () => {
      leaving = true;
      clearTimeout(timer);
    }, options);
    window.addEventListener("pageshow", () => {
      leaving = false;
      submitting = false;
      recheck();
    }, options);
    save.hidden = false;
    status.hidden = false;
    update();
    checkSaved();
  }

  return () => {
    document.querySelectorAll("[data-field-direct-handover]:not([data-field-ready])").forEach((root) => {
      if (root.closest("[inert]")) return;
      root.dataset.fieldReady = "";
      capture(root);
    });
  };
};
