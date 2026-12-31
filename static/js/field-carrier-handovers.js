// Capture and delivery are separate operator actions. A saved handover keeps its
// original observations and delivery identifier through every retry.
window.vrCarrierHandovers = function (field, handoverPrint) {
  "use strict";

  const { handoverUrl, showObservations, printButton } = handoverPrint;
  const photos = window.vrHandoverPhoto;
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
  const PHOTO_DISCARD_PROMPT = "Discard the handover and its photo from this browser? If they were already sent to the laboratory, its copies may still be recorded.";
  const PHOTO_UNAVAILABLE = "The saved photo could not be read. The handover is still on this device.";
  const PREPARED = "Dispatch ready offline. Reopen it from Field work on this browser.";
  const PREPARE_HINT = "Prepare this dispatch to reopen it from Field work after closing this tab.";
  const PREPARE_RECONNECT = "Reconnect to prepare this dispatch. You can save a handover while this tab stays open.";
  const PREPARE_TAB_ONLY = "Dispatch is available in this tab only. Keep it open to save a handover offline.";
  const PREPARE_CHANGED = "This dispatch changed or has no available bottles. Reopen the accepted submission to review it.";
  const PREPARED_STALE = "This prepared dispatch changed. Return to prepared work to check the current copy.";

  function key(entry) {
    return [entry.scope, entry.delivery_id];
  }

  function deliveryBody(entry) {
    return JSON.stringify({ delivery_id: entry.delivery_id, ...entry.observations });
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

  function changeEntry(entry, active, operation, kind) {
    return field.accessHandovers(entry.scope, "readwrite", (handovers, done) => {
      const request = handovers.get(key(entry));
      request.onsuccess = () => {
        if (active() && request.result) {
          operation(handovers, request.result);
          done(request.result);
        }
      };
    }, kind);
  }

  function bottleLines(value) {
    return value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  }

  function bottleCamera(form, bottles, available, multiline, canScan) {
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
      fieldLabels: Array.from(available).some((code) => code.startsWith("FLD-")),
      canRead: () => canScan() && !bottles.matches(":disabled"),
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

  function capture(root, recheckOffline) {
    const {
      scope, submissionId, snapshotNumber, shipmentNumber, cocReference, serverNow, offlineUntil, verifiedAt,
      deliveryMaxBytes,
    } = root.dataset;
    const form = root.querySelector("form");
    const save = root.querySelector("[data-field-handover-save]");
    const submit = form.querySelector("button[type=submit]");
    const fields = form.querySelectorAll(".vr-form-section");
    const status = root.querySelector("[data-field-handover-status]");
    const deviceLink = root.querySelector("[data-field-handover-device]");
    const csrf = form.elements.namedItem("csrfmiddlewaretoken")?.value;
    const localOnly = root.hasAttribute("data-field-local-only");
    const preparation = root.querySelector("[data-field-handover-preparation]");
    const prepare = preparation?.querySelector("[data-field-handover-prepare]");
    const prepareStatus = preparation?.querySelector("[data-field-handover-prepare-status]");
    const bottles = form.elements.namedItem("bottle_codes");
    const codesFrom = root.querySelector("[data-field-handover-bottles]");
    const available = codesFrom ? new Set(Array.from(codesFrom.querySelectorAll("dd .vr-id"),
      (code) => code.textContent)) : new Set(Array.from(bottles.options, (option) => option.value));
    const controls = OBSERVATIONS.map((name) => form.elements.namedItem(name));
    const elapsed = field.elapsedTimer();
    // A connected form can arrive after another tab has switched laboratories.
    const signIn = root.dataset.signIn || window.vrFieldIdentity.signIn();
    const signInChanged = () => signIn && !window.vrFieldIdentity.sameSignIn(signIn);
    const recoveryMessage = root.hasAttribute("data-multi-lab") ?
      "If you switched labs, switch back and reopen the dispatch from the accepted shipment. Otherwise, sign in again on this registered browser." : SIGN_IN;
    const preparedKey = [scope, submissionId, "dispatch"];
    const preparedBinding = {
      scope, verifiedAt, revision: snapshotNumber, loadedAt: Number(root.dataset.loadedAt),
      windowKey: root.dataset.windowKey, loginMarker: signIn,
    };
    const ends = Number(offlineUntil);
    const lifetime = new AbortController();
    const options = { signal: lifetime.signal };
    const photoControls = photos.capture(form, field, update, options);
    const errors = new Map([bottles, ...controls].map((control) => [control, field.localSaveError(control)]));
    const removal = new MutationObserver(() => {
      if (!root.isConnected || !root.contains(form)) dispose();
    });
    // The form dialog removes its content directly on close, without an HTMX cleanup event.
    removal.observe(root.closest("#vr-form-content") || root.parentElement, { childList: true, subtree: true });
    let busy = false;
    let saved = false;
    let savedPhoto = false;
    let print;
    let printMessage = "";
    let printRefused = false;
    let denied;
    let checking = false;
    let leaving = false;
    let expiryTimer;
    let preparing = false;
    let preparationResult = "";
    let preparedAt = localOnly ? preparedBinding.loadedAt : Number(serverNow);

    const active = () => !leaving && root.isConnected && root.contains(form) && !form.closest("[inert]");
    const focusControl = (control) => (control.tomselect?.focus_node || control).focus();
    const camera = bottleCamera(form, bottles, available, Boolean(codesFrom), canAct);

    // Another tab can switch labs before the browser reports the cookie change.
    function canAct() {
      if (!active() || denied) return false;
      if (!signInChanged()) return true;
      deny(field.UNVERIFIED);
      return false;
    }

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

    function updatePreparation(reason) {
      if (!preparation) return;
      prepare.disabled = preparing || busy || saved || Boolean(reason) || !navigator.onLine;
      const message = reason || (preparing ? "Preparing dispatch…" :
        preparationResult === PREPARED ? PREPARED :
          !navigator.onLine ? PREPARE_RECONNECT : preparationResult || PREPARE_HINT);
      if (prepareStatus.textContent !== message) prepareStatus.textContent = message;
    }

    function update(message = "") {
      clearTimeout(expiryTimer);
      if (signInChanged()) return deny(field.UNVERIFIED);
      if (!active()) return;
      const reason = blocked();
      save.disabled = busy || saved || Boolean(reason);
      photoControls.render(busy || saved, saved, reason && !savedPhoto);
      if (print) print.disabled = Boolean(reason || printRefused);
      status.textContent = saved ? (reason || printMessage || (savedPhoto ? photos.SAVED : SAVED)) : reason || message ||
        (localOnly ? "Save the handover here before leaving this form." :
          "Save the handover here if you need to send it from Field device later.");
      updatePreparation(reason);
      if (!reason && (!saved || print && !printRefused)) {
        const remaining = ends - Number(serverNow) - elapsed();
        expiryTimer = setTimeout(update, Math.max(1, Math.min(remaining, 2147483647)));
      }
    }

    function deny(state) {
      // A print check can also report the switch. The offline page owns the
      // shipment details and review link outside the form, so close them together.
      if (localOnly && recheckOffline && signInChanged()) return recheckOffline();
      denied = state === field.REVOKED ? REVOKED : denied || recoveryMessage;
      const restoreFocus = root.contains(document.activeElement);
      dispose();
      form.dispatchEvent(new CustomEvent("vr:form-saved", { bubbles: true }));
      print?.remove();
      form.remove();
      codesFrom?.remove();
      preparation?.remove();
      if (deviceLink) deviceLink.hidden = true;
      status.textContent = denied;
      if (restoreFocus) {
        status.tabIndex = -1;
        status.focus();
      }
    }

    async function readDispatch(method) {
      const url = new URL(root.dataset.dispatchUrl || "", location.href);
      const pathEnd = `/shipments/${submissionId}/versions/${snapshotNumber}/dispatch/`;
      if (url.origin !== location.origin || url.search || url.hash || !url.pathname.endsWith(pathEnd)) {
        return { problem: PREPARE_TAB_ONLY };
      }
      const response = await fetch(url, {
        method, credentials: "same-origin", redirect: "manual", cache: "no-store",
        headers: { "X-VR-Form": "1", [field.SCOPE_HEADER]: scope },
        signal: window.AbortSignal?.timeout?.(field.CONNECTION_TIMEOUT),
      });
      if (response.type === "opaqueredirect" || response.status === 401 || response.status === 403) {
        await field.denyAccess(scope, response.headers.get(field.STATE_HEADER));
        return { problem: SIGN_IN };
      }
      if ([404, 409].includes(response.status)) {
        const owned = response.status === 409;
        await field.preparedWork?.forget(scope, verifiedAt, submissionId, "dispatch", snapshotNumber, owned, preparedAt);
        const expired = response.headers.get(field.STATE_HEADER) === "offline-window-expired";
        return { problem: expired ? EXPIRED : PREPARE_CHANGED };
      }
      return response.ok ? { response, url } : { problem: PREPARE_TAB_ONLY };
    }

    async function verify() {
      if (checking || denied || !active() || !navigator.onLine ||
          !window.vrFieldIdentity.sameSignIn(signIn)) return;
      checking = true;
      try {
        if (localOnly) {
          await readDispatch("HEAD");
        } else {
          await field.readRegistration(root, csrf, [], window.AbortSignal?.timeout?.(field.CONNECTION_TIMEOUT));
        }
      } catch {
        // A lost connection does not invalidate an open, time-limited capture grant.
      } finally {
        checking = false;
      }
    }

    async function prepareDispatch() {
      if (!field.preparedWork || !await window.vrFieldLaunchReady) return PREPARE_TAB_ONLY;
      if (!active() || blocked() || !navigator.onLine) return PREPARE_RECONNECT;
      const requestTime = field.elapsedTimer();
      const { response, url, problem } = await readDispatch("GET");
      if (problem) return problem;

      // Use a fresh unbound form so installed controls and in-progress observations stay in this tab.
      const doc = new DOMParser().parseFromString(await response.text(), "text/html");
      if (!active() || blocked() || !navigator.onLine) return PREPARE_RECONNECT;
      const page = doc.querySelector("[data-vr-form-page]");
      const fresh = page?.querySelector("[data-field-handover]");
      const blank = fresh?.querySelector("form");
      if (!blank || fresh.dataset.bound !== "false" || page.dataset.vrFormUrl !== url.pathname ||
          fresh.dataset.submissionId !== submissionId || fresh.dataset.snapshotNumber !== snapshotNumber) {
        return PREPARE_TAB_ONLY;
      }
      const binding = window.vrFieldIdentity.current();
      if (fresh.dataset.scope !== scope || fresh.dataset.signIn !== signIn || fresh.dataset.verifiedAt !== verifiedAt ||
          Number(fresh.dataset.offlineUntil) !== ends || !binding || blocked()) return SIGN_IN;
      const loadedAt = Number(fresh.dataset.serverNow);
      if (!Number.isSafeInteger(loadedAt) || loadedAt < Number(verifiedAt)) return PREPARE_TAB_ONLY;
      // The launch shell supplies the active clock. This copy can only save to this device.
      for (const name of ["signIn", "collectionCheckUrl", "dispatchUrl", "bound", "serverNow", "offlineUntil", "verifiedAt"]) {
        delete fresh.dataset[name];
      }
      fresh.dataset.fieldLocalOnly = "";
      fresh.querySelector("[data-field-handover-preparation]").remove();
      fresh.querySelector("[data-field-handover-device]").remove();
      // Reopened forms use the print template from the offline launch page.
      fresh.querySelector("[data-handover-print-template]")?.remove();
      blank.querySelectorAll("input[type=hidden], button[type=submit], .vr-form-actions a").forEach((node) => node.remove());
      blank.setAttribute("method", "dialog");
      blank.removeAttribute("action");
      blank.removeAttribute("enctype");
      const localSave = blank.querySelector("[data-field-handover-save]");
      localSave.classList.replace("btn-outline-secondary", "btn-primary");

      const stored = await field.preparedWork.remember({
        scope, verifiedAt, submission_id: submissionId, sample_id: "dispatch", revision: snapshotNumber,
        sample: "", shipment: shipmentNumber, delivery_id: "", loadedAt, url: url.pathname, html: fresh.outerHTML,
      }, Math.max(Number(serverNow) + elapsed(), loadedAt + requestTime()), ends, binding.loginMarker);
      if (!stored) return PREPARE_TAB_ONLY;
      preparedAt = loadedAt;
      return PREPARED;
    }

    prepare?.addEventListener("click", async () => {
      if (prepare.disabled || !active() || blocked()) return update();
      preparing = true;
      updatePreparation("");
      try {
        preparationResult = await prepareDispatch();
      } catch {
        preparationResult = PREPARE_TAB_ONLY;
      } finally {
        preparing = false;
        if (active()) updatePreparation(blocked());
      }
    }, options);

    function readObservations(photo) {
      const codes = codesFrom ? bottleLines(bottles.value) :
        Array.from(bottles.selectedOptions, (option) => option.value);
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
        const value = control.value.trim();
        observations[control.name] = value;
        if (control.required && !value) {
          invalid.set(control, "Enter a value.");
        } else if (Array.from(value).length > control.maxLength) {
          invalid.set(control, `Enter at most ${control.maxLength} characters.`);
        }
      }
      photoControls.validate(photo, invalid);
      for (const [control, error] of [...errors, ...photoControls.errors]) error(invalid.get(control));
      if (invalid.size) focusControl(invalid.keys().next().value);
      if (!invalid.size) return observations;
    }

    function captureRefusal(photo) {
      if (!active()) return SIGN_IN;
      return blocked() || (photoControls.changed(photo) ?
        "The photo selection changed. Review it and save again." : "");
    }

    function lockForm(locked) {
      if (submit) submit.disabled = locked;
      fields.forEach((section) => { section.disabled = locked; });
      if (locked) bottles.tomselect?.disable();
      else bottles.tomselect?.enable();
    }

    save.addEventListener("click", async () => {
      camera?.stop();
      if (!canAct()) return;
      if (save.disabled || blocked()) {
        update();
        return;
      }
      const capturedAt = new Date();
      const photo = photoControls.selected();
      const observations = readObservations(photo);
      if (!observations) {
        update("Review the highlighted fields before saving the handover.");
        return;
      }
      observations.handed_over_at = capturedAt.toISOString();
      observations.offset_minutes = -capturedAt.getTimezoneOffset();
      const entry = {
        scope, delivery_id: crypto.randomUUID(), submission_id: submissionId, snapshot_number: snapshotNumber,
        shipmentNumber, cocReference, observations,
        samplerName: root.dataset.samplerName, deviceName: root.dataset.deviceName,
      };
      busy = true;
      lockForm(true);
      update(photo.file ? "Preparing the photo…" : "Saving handover…");
      let message = "";
      let invalidControl;
      try {
        if (photo.file) {
          const error = await photoControls.prepare(entry, photo);
          if (error) {
            photoControls.errors.get(photoControls.file)(error);
            invalidControl = photoControls.file;
            message = "Review the highlighted photo field.";
            return;
          }
        }
        message = captureRefusal(photo);
        if (message) return;
        if (new TextEncoder().encode(deliveryBody(entry)).length > Number(deliveryMaxBytes)) {
          errors.get(bottles)("Select fewer bottles for this handover.");
          invalidControl = bottles;
          message = "This handover is too large to send. Save fewer bottles at a time.";
          return;
        }
        if (localOnly && !await field.preparedWork?.canUse(preparedBinding, preparedKey)) {
          message = PREPARED_STALE;
          return;
        }
        if (!canAct()) return;
        update("Saving handover…");
        const refusal = await saveEntry(entry, () => captureRefusal(photo));
        if (!refusal) field.notifyHandovers(scope, CHANGE_KEY);
        if (!active() || !window.vrFieldIdentity.sameSignIn(signIn)) return;
        if (refusal) {
          if (refusal === field.REVOKED) deny(field.REVOKED);
          message = refusal;
          if (refusal === ALREADY_SAVED && deviceLink) deviceLink.hidden = false;
        } else {
          saved = true;
          savedPhoto = Boolean(photo.file);
          if (savedPhoto) photoControls.clear();
          const template = root.querySelector("[data-handover-print-template]") ||
            root.closest("[data-field-offline]")?.querySelector("[data-handover-print-template][data-dispatch-url]");
          if (template) {
            print = printButton(template, entry, {
              allowed: () => canAct() && !blocked() && !printRefused,
              describePhoto: photoControls.describe,
              report(message, refused = false) {
                printMessage = message;
                printRefused = refused;
                update();
              },
            });
            (deviceLink || status).after(print);
          }
          camera?.destroy();
          form.dispatchEvent(new CustomEvent("vr:form-saved", { bubbles: true }));
          if (deviceLink) {
            deviceLink.hidden = false;
            deviceLink.focus();
          } else {
            status.tabIndex = -1;
            status.focus();
          }
        }
      } catch {
        message = field.STORAGE_UNAVAILABLE + " The handover could not be saved.";
      } finally {
        if (!saved && active()) lockForm(false);
        busy = false;
        if (canAct()) {
          update(message);
          if (invalidControl && !invalidControl.closest("[hidden]")) focusControl(invalidControl);
        }
      }
    }, options);
    form.addEventListener("submit", (event) => {
      if (localOnly || signInChanged()) {
        event.preventDefault();
        event.stopImmediatePropagation();
        update();
        return;
      }
      const hint = !busy && !saved && photoControls.recordingHint();
      if (busy || saved || hint) {
        event.preventDefault();
        event.stopImmediatePropagation();
        if (hint) update(hint);
      }
    }, { ...options, capture: true });
    for (const name of ["input", "change"]) {
      form.addEventListener(name, (event) => {
        // The dialog and offline page track edits above the form. Only the native
        // select reports bottle choices. Typing in the search box just filters them.
        if (event.target.matches(".ts-wrapper input")) event.stopPropagation();
        else errors.get(event.target)?.();
      }, options);
    }
    document.addEventListener("vr:field-access-denied", (event) => {
      if (event.detail.scope === scope) deny(event.detail.state);
    }, options);
    document.addEventListener("vr:field-identity-changed", () => update(), options);
    window.addEventListener("focus", verify, options);
    window.addEventListener("online", () => {
      verify();
      updatePreparation(blocked());
    }, options);
    window.addEventListener("offline", () => updatePreparation(blocked()), options);
    window.addEventListener("pagehide", () => { leaving = true; }, options);
    window.addEventListener("pageshow", () => {
      leaving = false;
      update();
    }, options);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) verify();
    }, options);
    save.hidden = false;
    status.hidden = false;
    if (preparation) preparation.hidden = false;
    update();
    if (localOnly) verify();
  }

  function recovery(root) {
    const { scope } = root.dataset;
    const direct = root.hasAttribute("data-direct-handover-recovery");
    const transfer = root.hasAttribute("data-transfer-recovery");
    const kind = transfer ? "transfer" : direct ? "direct" : "carrier";
    const changeKey = transfer ? field.transferChangeKey : direct ? field.directChangeKey : CHANGE_KEY;
    const label = transfer ? "transfers" : `${kind} handovers`;
    const empty = transfer ? "No transfers are saved on this device." :
      direct ? "No direct handovers are saved on this device." : EMPTY;
    const reconnect = transfer ? "Reconnect to check saved transfers." :
      direct ? "Reconnect to check saved direct handovers." : RECONNECT;
    const checking = `Checking saved ${label}…`;
    const csrf = root.querySelector("[name=csrfmiddlewaretoken]").value;
    const status = root.querySelector("[data-field-handover-recovery-status]");
    const list = root.querySelector("[data-field-handover-list]");
    const template = root.querySelector("[data-field-handover-entry]");
    const printTemplate = root.querySelector("[data-handover-print-template]");
    const photoKinds = photos.kindsFromTemplates(root);
    const photoMaxBytes = Number(root.dataset.photoMaxBytes);
    const identity = window.vrFieldIdentity;
    const signIn = root.dataset.signIn;
    let request;
    let refreshPending = false;
    let denied;
    let leaving = false;
    let outcome = "";
    let connected = false;

    const active = () => currentSignIn() && !leaving && root.isConnected && navigator.onLine;
    const focusStatus = () => status.focus({ preventScroll: true });

    function currentSignIn() {
      if (!denied && !identity.sameSignIn(signIn)) deny(field.UNVERIFIED);
      return !denied;
    }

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
        denied ||= field.LAB_RECOVERY || SIGN_IN;
      }
      const focused = list.contains(document.activeElement);
      hide(denied);
      if (focused) focusStatus();
    }

    function setBusy(busy) {
      for (const button of list.querySelectorAll("button")) button.disabled = busy;
    }

    async function readHandovers(query) {
      const result = await field.accessHandovers(scope, "readonly", (handovers, done) => {
        const request = query(handovers.index("scope"));
        request.onsuccess = () => done(request.result);
      }, kind).catch(() => null);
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
        const photo = photos.storedPhoto(entry, photoKinds, photoMaxBytes);
        item.querySelector("[data-handover-shipment]").textContent =
          `Shipment ${entry.shipmentNumber} · Accepted version ${entry.snapshot_number}` +
          (direct ? ` · ${entry.clientSampleId}` : "");
        showObservations(item, entry, photos.photoDescription(photo, photoKinds), direct);
        const recorded = direct && handoverPrint.savedPrintRefusal(entry, true);
        if (photo === false || recorded || entry.deliveryStatus) {
          notice.textContent = recorded || (photo === false ? PHOTO_UNAVAILABLE : entry.deliveryStatus);
          notice.hidden = false;
          if (focusDelivery === entry.delivery_id) deliveryNotice = notice;
        }
        if (photo !== false) {
          const send = window.vrUi.button(transfer ? "Send transfer" : "Send handover", "secondary", true);
          send.dataset.handoverAction = "send";
          send.addEventListener("click", () => change(entry, true));
          item.append(send);
        }
        if (printTemplate && !recorded) {
          const print = printButton(printTemplate, entry, {
            small: true,
            allowed: () => connected && active() && !request,
            describePhoto: (row) => photos.photoDescription(photos.storedPhoto(row, photoKinds, photoMaxBytes), photoKinds),
            report(message, refused) {
              if (direct && refused) {
                notice.textContent = message;
                notice.hidden = false;
                if (document.activeElement === print) notice.focus({ preventScroll: true });
                print.remove();
              } else {
                status.textContent = message || "Saved on this device until the laboratory confirms delivery.";
              }
            },
          });
          item.append(print);
        }
        const discard = window.vrUi.button(transfer ? "Discard saved transfer" : "Discard saved handover", "destructive", true);
        discard.dataset.handoverAction = "discard";
        field.confirmDiscard(discard, () => change(entry, false), transfer ? "transfer" : "handover",
          transfer ? "Discard this transfer from this browser? A transfer already sent may still be recorded." :
            photo === null ? DISCARD_PROMPT : PHOTO_DISCARD_PROMPT);
        item.append(discard);
        list.append(item);
        if (focusedId === entry.delivery_id && focusTarget) {
          nextFocus = item.querySelector(`[data-handover-action="${focusTarget}"]`);
        }
      }
      list.hidden = !entries.length;
      status.textContent = outcome || (entries.length ?
        "Saved on this device until the laboratory confirms delivery." : empty);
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
      if (!currentSignIn() || leaving) return;
      if (request) {
        refreshPending = true;
        return;
      }
      if (!navigator.onLine) {
        hide(reconnect);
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
          hide(outcome || empty);
          if (restoreFocus) focusStatus();
          return;
        }
        timeout = setTimeout(() => check.abort(), field.CONNECTION_TIMEOUT);
        const registration = await field.readRegistration(root, csrf, [], check.signal);
        if (!registration.entries || !active() || check.signal.aborted) return;
        connected = true;
        await load();
      } catch {
        if (active()) hide(`Could not check saved ${label}. Check your connection and reload this page.`);
      } finally {
        clearTimeout(timeout);
        setBusy(false);
        finishRequest();
      }
    }

    const unconfirmed = transfer ?
      "Delivery is unconfirmed. The saved transfer is still on this device. Select Send transfer to retry." : UNCONFIRMED;

    async function send(entry, photo, signal) {
      const url = handoverUrl(root.dataset.deliveryUrl, entry, direct, true, transfer);
      if (!url) return "Could not open the handover delivery address. The saved handover is still on this device.";
      try {
        const headers = { "X-CSRFToken": csrf, [field.SCOPE_HEADER]: scope };
        if (direct) headers["X-Field-Direct-Handover-Window"] = entry.captureWindow;
        let body = deliveryBody(entry);
        if (photo) {
          const parts = new FormData();
          parts.append("handover", body);
          parts.append("uploaded", entry.photoBlob);
          body = parts;
        } else {
          headers["Content-Type"] = "application/json";
        }
        const response = await fetch(url, {
          method: "POST", credentials: "same-origin", redirect: "manual", cache: "no-store", signal,
          headers, body,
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
        if (response.status === 200 && result?.delivery_id === entry.delivery_id &&
            (!photo || (result.photo?.kind === photo.kind && result.photo?.sha256 === photo.sha256))) {
          return true;
        }
        if (response.status >= 400 && response.status < 500 && typeof result?.error === "string" && result.error) {
          return result.error + (transfer ? " The saved transfer is still on this device." : " The saved handover is still on this device.");
        }
      } catch {
        // The server may have committed the handover before the response was lost.
      }
      return unconfirmed;
    }

    async function change(entry, sending) {
      if (request || !connected || !active()) return;
      const action = request = new AbortController();
      let timeout = setTimeout(() => action.abort(), field.CONNECTION_TIMEOUT);
      const operationActive = () => active() && !action.signal.aborted;
      setBusy(true);
      outcome = "";
      status.textContent = (sending ? "Sending " : "Discarding ") + (transfer ? "transfer…" : "handover…");
      try {
        let attempt;
        const current = await changeEntry(entry, operationActive, (store, row) => {
          if (sending) {
            attempt = (row.sendAttempt || 0) + 1;
            store.put({ ...row, sendAttempt: attempt, sendStartedAt: Date.now(), deliveryStatus: unconfirmed });
          } else {
            store.delete(key(row));
          }
        }, kind);
        if (current === field.REVOKED) {
          deny(field.REVOKED);
          return;
        }
        if (current && operationActive()) {
          if (!sending) {
            outcome = transfer ? "Saved transfer discarded from this device." : "Saved handover discarded from this device.";
            field.notifyHandovers(scope, changeKey);
          } else {
            const photo = photos.storedPhoto(current, photoKinds, photoMaxBytes);
            clearTimeout(timeout);
            timeout = setTimeout(() => action.abort(), photo ? field.PHOTO_DELIVERY_TIMEOUT : field.CONNECTION_TIMEOUT);
            const result = photo === false ? PHOTO_UNAVAILABLE : await send(current, photo, action.signal);
            if (direct && result === true) {
              // Confirming this sample closes its accepted copy, regardless of which sign-in prepared it.
              await field.preparedWork?.retireDirect(scope, current.submission_id, current.sample_id,
                current.snapshot_number).catch(() => {});
            }
            if (result && active()) {
              const canUpdate = result === true ? operationActive : active;
              const changed = await changeEntry(current, canUpdate, (store, row) => {
                if (result === true) {
                  store.delete(key(row));
                } else if (row.sendAttempt === attempt) {
                  delete row.sendStartedAt;
                  store.put({ ...row, deliveryStatus: result });
                }
              }, kind);
              if (changed === field.REVOKED) {
                deny(field.REVOKED);
                return;
              }
              if (changed) {
                if (result === true) {
                  const name = direct ? "Direct handover" : "Carrier dispatch";
                  outcome = transfer ? "Your entry was recorded. Check the shipment for the other sampler’s entry." :
                    photo ? `${name} and photo recorded.` : `${name} recorded.`;
                }
                field.notifyHandovers(scope, changeKey);
              }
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
    document.addEventListener("vr:field-identity-changed", currentSignIn);
    // A lab switch can precede its cookie event. Check before native details
    // expand or a button opens a discard confirmation.
    list.addEventListener("click", (event) => {
      if (!currentSignIn()) {
        event.preventDefault();
        event.stopPropagation();
      }
    }, true);
    window.addEventListener("online", refresh);
    window.addEventListener("focus", refresh);
    window.addEventListener("storage", (event) => {
      if (event.key === changeKey && event.newValue === scope) refresh();
    });
    window.addEventListener("offline", () => {
      request?.abort();
      if (!denied) hide(reconnect);
    });
    window.addEventListener("pagehide", () => {
      leaving = true;
      request?.abort();
      if (!denied) hide(checking);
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
    status.textContent = checking;
    refresh();
  }

  return (recheckOffline) => {
    for (const [selector, attach] of [
      ["data-field-handover", capture], ["data-field-handover-recovery", recovery],
    ]) {
      document.querySelectorAll(`[${selector}]:not([data-field-ready])`).forEach((root) => {
        if (root.closest("[inert]")) return;
        root.dataset.fieldReady = "";
        attach(root, recheckOffline);
      });
    }
  };
};
