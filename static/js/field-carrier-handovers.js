// Capture and delivery are separate operator actions. A saved handover keeps its
// original observations and delivery identifier through every retry.
window.vrCarrierHandovers = function (field) {
  "use strict";

  const SAVED = "Handover saved on this device. Open Field device while connected to send it.";
  const UNCONFIRMED = "Delivery is unconfirmed. The saved handover is still on this device. Select Send handover to retry.";
  const SIGN_IN = "Sign in again on this registered browser to use saved handovers.";
  const REVOKED = "This browser registration was revoked. Contact the laboratory.";
  const RECONNECT = "Reconnect to check saved carrier handovers.";
  const EMPTY = "No carrier handovers are saved on this device.";
  const EXPIRED = "The offline capture period has expired. Sign in again before saving a new handover.";
  const ALREADY_SAVED = "One or more bottles are in a handover already saved on this device. Check Saved carrier handovers on Field device.";
  const OBSERVATIONS = ["carrier", "tracking", "condition", "seal_numbers"];
  const CHANGE_KEY = "vr-field-handover-changed";
  const DISCARD_PROMPT = "Discard this handover from this browser? A handover already sent to the laboratory may still be recorded.";

  function key(entry) {
    return [entry.scope, entry.delivery_id];
  }

  function deliveryBody(entry) {
    return JSON.stringify({ delivery_id: entry.delivery_id, ...entry.observations });
  }

  function notify(scope) {
    try {
      // Signal the scope only. IndexedDB owns the observations.
      localStorage.setItem(CHANGE_KEY, scope);
      localStorage.removeItem(CHANGE_KEY);
    } catch {
      // Browser privacy settings may block cross-tab notifications.
    }
  }

  function saveEntry(entry, blocked) {
    return field.accessHandovers(entry.scope, "readwrite", (handovers, done) => {
      const shipment = handovers.index("shipment").getAll([entry.scope, entry.submission_id, entry.snapshot_number]);
      shipment.onsuccess = () => {
        const reason = blocked();
        if (reason) {
          done(reason);
          return;
        }
        const bottles = new Set(entry.observations.bottle_codes);
        if (shipment.result.some((row) => row.observations.bottle_codes.some((code) => bottles.has(code)))) {
          done(ALREADY_SAVED);
          return;
        }
        handovers.add(entry);
      };
    });
  }

  function changeEntry(entry, active, operation) {
    return field.accessHandovers(entry.scope, "readwrite", (handovers, done) => {
      const request = handovers.get(key(entry));
      request.onsuccess = () => {
        if (active() && request.result) {
          operation(handovers, request.result);
          done(request.result);
        }
      };
    });
  }

  function bottleLines(value) {
    return value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  }

  function bottleCamera(form, bottles, available, multiline) {
    const section = form.querySelector("[data-field-dispatch-camera]");
    if (!section) return;
    const root = section.querySelector("[data-bottle-camera]");
    const start = root.querySelector("[data-field-camera-start]");
    const camera = window.vrBottleCamera?.(root, () => {
      section.hidden = start.hidden = false;
    }, form);
    if (!camera) return;

    function appended(code) {
      const text = bottles.value;
      const separator = text && !text.endsWith("\n") ? "\n" : "";
      return `${text}${separator}${code}`;
    }

    start.addEventListener("click", () => camera.start(start, bottles, {
      canRead: () => form.isConnected && !form.closest("[inert]") && !bottles.matches(":disabled"),
      manualEntry: multiline ? undefined : "Choose the bottles from the list.",
      check(code) {
        if (!available.has(code)) return `${code} is unavailable for this dispatch.`;
        const selected = multiline ? bottleLines(bottles.value).includes(code) :
          Array.from(bottles.selectedOptions).some((option) => option.value === code);
        if (selected) return `${code} is already selected.`;
        if (multiline && appended(code).length > bottles.maxLength) {
          return "There is no room to add this bottle code. Review the existing entries.";
        }
      },
      fill(code) {
        if (multiline) {
          bottles.value = appended(code);
          bottles.dispatchEvent(new Event("input", { bubbles: true }));
        } else if (bottles.tomselect) {
          bottles.tomselect.addItem(code);
        } else {
          Array.from(bottles.options).find((option) => option.value === code).selected = true;
          bottles.dispatchEvent(new Event("input", { bubbles: true }));
          bottles.dispatchEvent(new Event("change", { bubbles: true }));
        }
        start.focus();
        camera.announce(`${code} added to Bottles handed over.`);
      },
    }));
    bottles.addEventListener("input", () => camera.announce(""));
    return camera;
  }

  function capture(root) {
    const {
      scope, submissionId, snapshotNumber, shipmentNumber, cocReference, serverNow, offlineUntil, verifiedAt,
      deliveryMaxBytes,
    } = root.dataset;
    const form = root.querySelector("form");
    const save = root.querySelector("[data-field-handover-save]");
    const submit = form.querySelector("button[type=submit]");
    const fields = form.querySelector(".vr-form-section");
    const status = root.querySelector("[data-field-handover-status]");
    const deviceLink = root.querySelector("[data-field-handover-device]");
    const csrf = form.elements.namedItem("csrfmiddlewaretoken").value;
    const bottles = form.elements.namedItem("bottle_codes");
    const codesFrom = root.querySelector("[data-field-handover-bottles]");
    const available = codesFrom ? new Set(Array.from(codesFrom.querySelectorAll("dd .vr-id"),
      (code) => code.textContent)) : new Set(Array.from(bottles.options, (option) => option.value));
    const camera = bottleCamera(form, bottles, available, Boolean(codesFrom));
    const controls = OBSERVATIONS.map((name) => form.elements.namedItem(name));
    const errors = new Map([bottles, ...controls].map((control) => [control, field.localSaveError(control)]));
    const elapsed = field.elapsedTimer();
    const signIn = window.vrFieldIdentity.signIn();
    const ends = Number(offlineUntil);
    const lifetime = new AbortController();
    const options = { signal: lifetime.signal };
    const removal = new MutationObserver(() => {
      if (!form.isConnected) dispose();
    });
    // The form dialog removes its content directly on close, without an HTMX cleanup event.
    removal.observe(root.closest("#vr-form-content") || root.parentElement, { childList: true, subtree: true });
    let busy = false;
    let saved = false;
    let denied;
    let checking = false;
    let expiryTimer;

    function dispose() {
      camera?.destroy();
      clearTimeout(expiryTimer);
      removal.disconnect();
      lifetime.abort();
    }

    function blocked() {
      if (denied) return denied;
      if (typeof window.crypto?.randomUUID !== "function") return "This browser cannot save carrier handovers.";
      if (ends === Number(verifiedAt)) return "Offline capture is unavailable for this sign-in.";
      if (Number(serverNow) + elapsed() >= ends) return EXPIRED;
      const identity = window.vrFieldIdentity.current();
      if (!window.vrFieldIdentity.sameSignIn(signIn) || identity?.scope !== scope ||
          identity.verifiedAt !== verifiedAt || identity.offlineUntil !== ends) return SIGN_IN;
      return "";
    }

    function update(message = "") {
      clearTimeout(expiryTimer);
      if (!root.isConnected) return;
      const reason = blocked();
      save.disabled = busy || saved || Boolean(reason);
      status.textContent = saved ? SAVED : message || reason ||
        "Save the handover here if you need to send it from Field device later.";
      if (!reason && !saved) {
        const remaining = ends - Number(serverNow) - elapsed();
        expiryTimer = setTimeout(update, Math.max(1, Math.min(remaining, 2147483647)));
      }
    }

    function deny(state) {
      denied = state === field.REVOKED ? REVOKED : denied || SIGN_IN;
      const restoreFocus = form.contains(document.activeElement);
      dispose();
      form.dispatchEvent(new CustomEvent("vr:form-saved", { bubbles: true }));
      form.remove();
      codesFrom?.remove();
      deviceLink.hidden = true;
      status.textContent = denied;
      if (restoreFocus) {
        status.tabIndex = -1;
        status.focus();
      }
    }

    function identityChanged() {
      if (signIn && !window.vrFieldIdentity.sameSignIn(signIn)) deny(field.UNVERIFIED);
      else if (!denied) update();
    }

    async function verify() {
      if (checking || denied || !root.isConnected || !navigator.onLine ||
          !window.vrFieldIdentity.sameSignIn(signIn)) return;
      checking = true;
      try {
        await field.readRegistration(root, csrf, [], window.AbortSignal?.timeout?.(field.CONNECTION_TIMEOUT));
      } catch {
        // A lost connection does not invalidate an open, time-limited capture grant.
      } finally {
        checking = false;
      }
    }

    function readObservations() {
      const data = new FormData(form);
      const codes = codesFrom ? bottleLines(bottles.value) : data.getAll("bottle_codes");
      const observations = { bottle_codes: codes };
      const invalid = new Map();
      if (!codes.length) {
        invalid.set(bottles, "Choose the bottles you handed to the carrier.");
      } else if (codes.some((code) => !available.has(code))) {
        invalid.set(bottles, "Use the bottle codes listed under Available bottles.");
      } else if (new Set(codes).size !== codes.length) {
        invalid.set(bottles, "Enter each bottle only once.");
      }
      for (const control of controls) {
        const value = data.get(control.name).trim();
        observations[control.name] = value;
        if (control.required && !value) {
          invalid.set(control, "Enter a value.");
        } else if (Array.from(value).length > control.maxLength) {
          invalid.set(control, `Enter at most ${control.maxLength} characters.`);
        }
      }
      for (const [control, error] of errors) error(invalid.get(control));
      if (!invalid.size) return observations;
      const [first] = invalid.keys();
      (first.tomselect?.focus_node || first).focus();
    }

    save.addEventListener("click", async () => {
      camera?.stop();
      if (save.disabled || blocked()) {
        update();
        return;
      }
      const capturedAt = new Date();
      const observations = readObservations();
      if (!observations) {
        update("Review the highlighted fields before saving the handover.");
        return;
      }
      observations.handed_over_at = capturedAt.toISOString();
      observations.offset_minutes = -capturedAt.getTimezoneOffset();
      const entry = {
        scope, delivery_id: crypto.randomUUID(), submission_id: submissionId, snapshot_number: snapshotNumber,
        shipmentNumber, cocReference, observations,
      };
      if (new TextEncoder().encode(deliveryBody(entry)).length > Number(deliveryMaxBytes)) {
        errors.get(bottles)("Select fewer bottles for this handover.");
        (bottles.tomselect?.focus_node || bottles).focus();
        update("This handover is too large to send. Save fewer bottles at a time.");
        return;
      }
      busy = true;
      submit.disabled = true;
      fields.disabled = true;
      bottles.tomselect?.disable();
      update("Saving handover…");
      let message = "";
      try {
        const refusal = await saveEntry(entry, blocked);
        if (refusal) {
          if (refusal === field.REVOKED) deny(field.REVOKED);
          message = refusal;
          if (refusal === ALREADY_SAVED) deviceLink.hidden = false;
        } else {
          saved = true;
          camera?.destroy();
          notify(scope);
          form.dispatchEvent(new CustomEvent("vr:form-saved", { bubbles: true }));
          deviceLink.hidden = false;
          deviceLink.focus();
        }
      } catch {
        message = field.STORAGE_UNAVAILABLE + " The handover could not be saved.";
      } finally {
        if (!saved) {
          submit.disabled = false;
          fields.disabled = false;
          bottles.tomselect?.enable();
        }
        busy = false;
        if (!denied) update(message);
      }
    }, options);
    form.addEventListener("submit", (event) => {
      if (busy || saved) {
        event.preventDefault();
        event.stopImmediatePropagation();
      }
    }, { ...options, capture: true });
    for (const name of ["input", "change"]) {
      form.addEventListener(name, (event) => errors.get(event.target)?.(), options);
    }
    document.addEventListener("vr:field-access-denied", (event) => {
      if (event.detail.scope === scope) deny(event.detail.state);
    }, options);
    document.addEventListener("vr:field-identity-changed", identityChanged, options);
    window.addEventListener("focus", verify, options);
    window.addEventListener("online", verify, options);
    window.addEventListener("pageshow", identityChanged, options);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) verify();
    }, options);
    save.hidden = false;
    status.hidden = false;
    update();
  }

  function deliveryUrl(root, entry) {
    const positiveInteger = /^[1-9][0-9]*$/;
    if (!positiveInteger.test(entry.submission_id) || !positiveInteger.test(entry.snapshot_number)) return;
    const url = new URL(root.dataset.deliveryUrl, location.href);
    const pattern = /\/shipments\/0\/versions\/0\/dispatch\/deliver\/$/;
    if (url.origin !== location.origin || url.search || url.hash || !pattern.test(url.pathname)) return;
    url.pathname = url.pathname.replace(pattern,
      `/shipments/${entry.submission_id}/versions/${entry.snapshot_number}/dispatch/deliver/`);
    return url;
  }

  function showObservations(item, entry) {
    const observations = entry.observations;
    const offset = observations.offset_minutes;
    const absoluteOffset = Math.abs(offset);
    const clockPart = (value) => String(value).padStart(2, "0");
    const offsetLabel = `UTC${offset < 0 ? "−" : "+"}${clockPart(Math.floor(absoluteOffset / 60))}:${clockPart(absoluteOffset % 60)}`;
    const facts = {
      shipment: `Shipment ${entry.shipmentNumber} · Accepted version ${entry.snapshot_number}`,
      "shipment-number": entry.shipmentNumber, coc: entry.cocReference || "—", version: entry.snapshot_number,
      time: observations.handed_over_at, offset: offsetLabel, bottles: observations.bottle_codes.join(", "),
      carrier: observations.carrier, tracking: observations.tracking, condition: observations.condition,
      seals: observations.seal_numbers || "None recorded",
    };
    for (const [name, value] of Object.entries(facts)) {
      item.querySelector(`[data-handover-${name}]`).textContent = value;
    }
    item.querySelector("[data-handover-time]").dateTime = observations.handed_over_at;
  }

  function recovery(root) {
    const { scope } = root.dataset;
    const csrf = root.querySelector("[name=csrfmiddlewaretoken]").value;
    const status = root.querySelector("[data-field-handover-recovery-status]");
    const list = root.querySelector("[data-field-handover-list]");
    const template = root.querySelector("[data-field-handover-entry]");
    const identity = window.vrFieldIdentity;
    const signIn = identity.signIn();
    let request;
    let refreshPending = false;
    let denied;
    let leaving = false;
    let outcome = "";
    let connected = false;

    const active = () => !denied && !leaving && navigator.onLine && identity.sameSignIn(signIn);
    const focusStatus = () => status.focus({ preventScroll: true });

    function hide(message) {
      connected = false;
      list.replaceChildren();
      list.hidden = true;
      status.textContent = message;
    }

    function deny(state) {
      if (state === field.REVOKED) {
        denied = REVOKED;
        request?.abort();
      } else {
        // A revocation response can clear the sign-in cookie before fetch exposes
        // its scope-checked refusal. Hide observations now and let the request
        // finish so that definitive revocation can still purge this scope.
        denied ||= SIGN_IN;
      }
      hide(denied);
    }

    function setBusy(busy) {
      for (const button of list.querySelectorAll("button")) button.disabled = busy;
    }

    async function readHandovers(query) {
      const result = await field.accessHandovers(scope, "readonly", (handovers, done) => {
        const request = query(handovers.index("scope"));
        request.onsuccess = () => done(request.result);
      }).catch(() => null);
      if (result === field.REVOKED) {
        deny(field.REVOKED);
        return;
      }
      if (!active()) return;
      if (result === null) {
        hide(field.STORAGE_UNAVAILABLE);
        return;
      }
      return result;
    }

    async function load(focusDelivery) {
      const entries = await readHandovers((index) => index.getAll(scope));
      if (!entries || !active()) return;

      const focused = list.contains(document.activeElement) && document.activeElement;
      const focusedId = focused && focused.closest("[data-field-handover-delivery]").dataset.fieldHandoverDelivery;
      const focusTarget = focused?.dataset?.handoverAction;
      const expanded = new Set(Array.from(list.querySelectorAll("details[open]"),
        (details) => details.closest("[data-field-handover-delivery]").dataset.fieldHandoverDelivery));
      list.replaceChildren();
      let nextFocus;
      let deliveryNotice;
      for (const entry of entries) {
        const item = template.content.firstElementChild.cloneNode(true);
        const details = item.querySelector("details");
        const summary = item.querySelector("summary");
        const notice = item.querySelector("[data-handover-delivery-status]");
        item.dataset.fieldHandoverDelivery = entry.delivery_id;
        details.open = expanded.has(entry.delivery_id);
        summary.dataset.handoverAction = "details";
        showObservations(item, entry);
        if (entry.deliveryStatus) {
          notice.textContent = entry.deliveryStatus;
          notice.hidden = false;
          if (focusDelivery === entry.delivery_id) deliveryNotice = notice;
        }
        const send = window.vrUi.button("Send handover", "secondary", true);
        send.dataset.handoverAction = "send";
        send.addEventListener("click", () => change(entry, true));
        const discard = window.vrUi.button("Discard saved handover", "destructive", true);
        discard.dataset.handoverAction = "discard";
        field.confirmDiscard(discard, () => change(entry, false), "handover", DISCARD_PROMPT);
        item.append(send, discard);
        list.append(item);
        if (focusedId === entry.delivery_id && focusTarget) {
          nextFocus = item.querySelector(`[data-handover-action="${focusTarget}"]`);
        }
      }
      list.hidden = !entries.length;
      status.textContent = outcome || (entries.length ?
        "Saved on this device until the laboratory confirms delivery." : EMPTY);
      if (deliveryNotice) deliveryNotice.focus({ preventScroll: true });
      else if (nextFocus) nextFocus.focus({ preventScroll: true });
      else if (focused || focusDelivery) focusStatus();
    }

    function finishRequest() {
      request = undefined;
      if (refreshPending) {
        refreshPending = false;
        refresh();
      }
    }

    async function refresh() {
      if (!identity.sameSignIn(signIn)) {
        deny(field.UNVERIFIED);
        return;
      }
      if (denied || leaving) return;
      if (request) {
        refreshPending = true;
        return;
      }
      if (!navigator.onLine) {
        hide(RECONNECT);
        return;
      }
      const check = request = new AbortController();
      const hadListFocus = list.contains(document.activeElement);
      setBusy(true);
      let timeout;
      try {
        // Empty storage needs no additional registration request. Only load the
        // saved observations after the server approves this scope.
        const count = await readHandovers((index) => index.count(scope));
        if (count === undefined || !active() || check.signal.aborted) return;
        if (count === 0) {
          const focused = document.activeElement;
          const movedToBody = hadListFocus && focused === document.body;
          const restoreFocus = list.contains(focused) || movedToBody;
          hide(outcome || EMPTY);
          if (restoreFocus) focusStatus();
          return;
        }
        timeout = setTimeout(() => check.abort(), field.CONNECTION_TIMEOUT);
        const registration = await field.readRegistration(root, csrf, [], check.signal);
        if (!registration.entries || !active() || check.signal.aborted) return;
        connected = true;
        await load();
      } catch {
        if (active()) hide("Could not check saved carrier handovers. Check your connection and reload this page.");
      } finally {
        clearTimeout(timeout);
        setBusy(false);
        finishRequest();
      }
    }

    async function send(entry, signal) {
      const url = deliveryUrl(root, entry);
      if (!url) return "Could not open the dispatch delivery address. The saved handover is still on this device.";
      try {
        const response = await fetch(url, {
          method: "POST", credentials: "same-origin", redirect: "manual", cache: "no-store", signal,
          headers: { "Content-Type": "application/json", "X-CSRFToken": csrf, [field.SCOPE_HEADER]: scope },
          body: deliveryBody(entry),
        });
        const state = response.headers.get(field.STATE_HEADER);
        if (state === field.REVOKED) {
          await field.denyAccess(scope, field.REVOKED);
          return;
        }
        if (response.type === "opaqueredirect" || response.status === 401 || response.status === 403) {
          field.denyAccess(scope, field.UNVERIFIED);
          return;
        }
        const result = await response.json();
        if (response.status === 200 && result?.delivery_id === entry.delivery_id) return true;
        if (response.status >= 400 && response.status < 500 && typeof result?.error === "string" && result.error) {
          return result.error + " The saved handover is still on this device.";
        }
      } catch {
        // The server may have committed the handover before the response was lost.
      }
      return UNCONFIRMED;
    }

    async function change(entry, sending) {
      if (request || !connected || !active()) return;
      const action = request = new AbortController();
      const timeout = setTimeout(() => action.abort(), field.CONNECTION_TIMEOUT);
      const operationActive = () => active() && !action.signal.aborted;
      setBusy(true);
      outcome = "";
      status.textContent = sending ? "Sending handover…" : "Discarding handover…";
      try {
        const current = await changeEntry(entry, operationActive, (store, row) => {
          if (sending) store.put({ ...row, deliveryStatus: UNCONFIRMED });
          else store.delete(key(row));
        });
        if (current === field.REVOKED) {
          deny(field.REVOKED);
          return;
        }
        if (current && operationActive()) {
          if (!sending) {
            outcome = "Saved handover discarded from this device.";
            notify(scope);
          } else {
            const result = await send(current, action.signal);
            if (result && active()) {
              const changed = await changeEntry(current, active, (store, row) => {
                if (result === true) store.delete(key(row));
                else store.put({ ...row, deliveryStatus: result });
              });
              if (changed === field.REVOKED) {
                deny(field.REVOKED);
                return;
              }
              if (result === true) outcome = "Carrier dispatch recorded.";
              notify(scope);
            }
          }
        }
        if (active()) await load(entry.delivery_id);
      } catch {
        if (active()) {
          status.textContent = field.STORAGE_UNAVAILABLE + " Check this device before sending or discarding again.";
        }
      } finally {
        clearTimeout(timeout);
        setBusy(false);
        finishRequest();
      }
    }

    document.addEventListener("vr:field-access-denied", (event) => {
      if (event.detail.scope === scope) deny(event.detail.state);
    });
    document.addEventListener("vr:field-identity-changed", () => {
      if (!identity.sameSignIn(signIn)) deny(field.UNVERIFIED);
    });
    window.addEventListener("online", refresh);
    window.addEventListener("focus", refresh);
    window.addEventListener("storage", (event) => {
      if (event.key === CHANGE_KEY && event.newValue === scope) refresh();
    });
    window.addEventListener("offline", () => {
      request?.abort();
      if (!denied) hide(RECONNECT);
    });
    window.addEventListener("pagehide", () => {
      leaving = true;
      request?.abort();
      if (!denied) hide("Checking saved carrier handovers…");
    });
    window.addEventListener("pageshow", (event) => {
      if (event.persisted) {
        leaving = false;
        refresh();
      }
    });
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) refresh();
    });
    root.hidden = false;
    status.textContent = "Checking saved carrier handovers…";
    refresh();
  }

  return () => {
    for (const [selector, attach] of [
      ["data-field-handover", capture], ["data-field-handover-recovery", recovery],
    ]) {
      document.querySelectorAll(`[${selector}]:not([data-field-ready])`).forEach((root) => {
        if (root.closest("[inert]")) return;
        root.dataset.fieldReady = "";
        attach(root);
      });
    }
  };
};
