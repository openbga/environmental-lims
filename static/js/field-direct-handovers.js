// Capture the entire accepted sample from an online or prepared form.
window.vrDirectHandovers = function (field, handoverPrint) {
  "use strict";

  const photos = window.vrHandoverPhoto;
  const SAVED = "Handover saved on this device. Open Field device while connected to send it.";
  const ALREADY_SAVED = "This sample has a handover saved on this device. Check Saved direct handovers on Field device.";
  const REMOVED = "This handover is no longer saved on this device. Reopen the submission and review its current status before recording another handover.";
  const SIGN_IN = "Sign in again and reopen this handover on its registered browser.";
  const REVOKED = "This browser registration was revoked. Contact the laboratory.";
  const CAPTURE_DISABLED = "Offline capture is unavailable for this sign-in. While connected, use Record handover.";
  const EXPIRED = "The offline capture period has expired. Sign in again before saving a new handover.";
  const UNAVAILABLE = "This sample is unavailable for direct handover. Return to the submission to check its current status.";
  const CHECKING = "Checking handover eligibility…";
  const REVIEW = "Handover not sent. Review the bottle condition and seals, then select Record handover again.";
  const SAVE_HINT = "At handover, enter the bottle condition and any observed seals, then record or save the handover.";
  const SAVE_OFFLINE = "Connection lost. Save the handover on this device before closing the form.";
  const SAVE_PREPARED = "Save the handover on this device when you transfer the bottles.";
  const PREPARE_HINT = "Prepare this sample to reopen its handover from Field work after closing this form.";
  const PREPARE_RECONNECT = "Reconnect to prepare this handover. You can save a handover while this form stays open.";
  const PREPARE_TAB_ONLY = "Keep this form open to save offline. This browser could not prepare it for reopening from Field work.";
  const PREPARED = "Handover ready to reopen from Field work on this device.";
  const PREPARED_STALE = "This prepared handover changed. Return to prepared work or reconnect to prepare it again.";

  function capture(root, recheckOffline) {
    const {
      scope, captureWindow, submissionId, snapshotNumber, sampleId, clientSampleId,
      shipmentNumber, cocReference, samplerName, deviceName, serverNow, verifiedAt, offlineUntil, handoverUrl,
    } = root.dataset;
    const localOnly = root.hasAttribute("data-field-local-only");
    const signIn = localOnly ? window.vrFieldIdentity.signIn() : root.dataset.signIn;
    const recoveryMessage = root.hasAttribute("data-multi-lab") ?
      "If you switched labs, switch back and reopen the handover from the accepted submission. Otherwise, sign in again on this registered browser." : SIGN_IN;
    const preparedId = `direct:${sampleId}`;
    const preparedKey = [scope, submissionId, preparedId];
    const preparedBinding = {
      scope, verifiedAt, revision: snapshotNumber, loadedAt: Number(root.dataset.loadedAt),
      preparationId: root.dataset.preparationId, windowKey: root.dataset.windowKey, loginMarker: signIn,
    };
    const form = root.querySelector("form");
    const save = form.querySelector("[data-direct-handover-save]");
    const submit = form.querySelector("button[type=submit]");
    const sections = form.querySelectorAll(".vr-form-section");
    const status = root.querySelector("[data-direct-handover-status]");
    const device = root.querySelector("[data-direct-handover-device]");
    const deviceLink = device?.querySelector("a");
    const printTemplate = (localOnly ? root.closest("[data-field-offline]") : root)
      ?.querySelector("[data-handover-print-template][data-direct-url]");
    const saveNote = document.createElement("span");
    const printNote = document.createElement("span");
    status.append(saveNote, printNote);
    const preparation = root.querySelector("[data-direct-handover-preparation]");
    const prepare = preparation?.querySelector("[data-direct-handover-prepare]");
    const prepareStatus = preparation?.querySelector("[data-direct-handover-prepare-status]");
    const observations = ["condition", "seal_numbers"].map((name) => form.elements.namedItem(name));
    const errors = new Map(observations.map((control) => [control, field.localSaveError(control)]));
    const bottles = Array.from(root.querySelectorAll("[data-direct-handover-bottles] .vr-id"),
      (bottle) => bottle.textContent);
    const elapsed = field.elapsedTimer();
    const storageSupported = typeof window.indexedDB !== "undefined";
    const lifetime = new AbortController();
    const options = { signal: lifetime.signal };
    const photoControls = photos.capture(form, field, update, options);
    const removal = new MutationObserver(() => {
      if (!root.isConnected || !root.contains(form)) dispose();
    });
    removal.observe(root.closest("#vr-form-content") || root.parentElement, { childList: true, subtree: true });

    let leaving = false;
    let checkingStorage = true;
    let checkingAccess = false;
    let saving = false;
    let preparing = false;
    let submitting = false;
    let resumeSubmit = false;
    let saved;
    let print;
    let printMessage = "";
    let printRefused = false;
    let custodyUnavailable = false;
    let targetUnavailable = false;
    let windowExpired = false;
    let denied = false;
    let storageProblem = "";
    let preparationResult = "";
    let preparedUnavailable = false;
    let timer;

    const active = () => !denied && !leaving && root.isConnected && root.contains(form) && !form.closest("[inert]");
    const sameSignIn = () => window.vrFieldIdentity.sameSignIn(signIn);

    function dispose() {
      clearTimeout(timer);
      removal.disconnect();
      lifetime.abort();
    }

    function deny(state) {
      if (denied || !root.isConnected) return;
      // The offline page owns the sample and shipment details and the online review link.
      if (localOnly && recheckOffline && !sameSignIn()) return recheckOffline();
      denied = true;
      dispose();
      const restoreFocus = root.contains(document.activeElement);
      form.dispatchEvent(new CustomEvent("vr:form-saved", { bubbles: true }));
      root.replaceChildren(status);
      status.hidden = false;
      status.textContent = state === field.REVOKED ? REVOKED : recoveryMessage;
      if (restoreFocus) {
        status.tabIndex = -1;
        status.focus();
      }
    }

    function expiryRemaining() {
      return Number(offlineUntil) - Number(serverNow) - elapsed();
    }

    function refusal(printing = false) {
      if (!sameSignIn()) return SIGN_IN;
      // A custody conflict can still need reconciliation. A withdrawn version or
      // inaccessible sample cannot be printed offline after a connected refusal.
      if ((targetUnavailable || saved?.printAccessUnavailable) && !navigator.onLine ||
          custodyUnavailable && !printing) return UNAVAILABLE;
      if (printing) {
        const known = handoverPrint.savedPrintRefusal(saved, navigator.onLine);
        if (known) return known;
      }
      if (offlineUntil === verifiedAt) return CAPTURE_DISABLED;
      if (windowExpired || !(expiryRemaining() > 0)) return EXPIRED;
      // A submission dialog is outside the field cookie path. Its scoped capture grant
      // is bound to the sign-in marker on the form. Reopened work also requires the cookie.
      const binding = window.vrFieldIdentity.current();
      if (localOnly || printing && (binding || !root.closest("#vr-form-content"))) {
        if (binding?.scope !== scope || binding.verifiedAt !== verifiedAt || binding.offlineUntil < Number(offlineUntil)) {
          return SIGN_IN;
        }
        if (preparedUnavailable) return PREPARED_STALE;
      }
      if (!captureWindow || typeof crypto?.randomUUID !== "function") return CAPTURE_DISABLED;
      if (!storageSupported || storageProblem) return storageProblem || field.STORAGE_UNAVAILABLE;
      if (checkingAccess && navigator.onLine && !printing) return CHECKING;
      return "";
    }

    function updatePreparation(reason) {
      if (!prepare) return;
      prepare.disabled = preparing || saving || submitting || checkingStorage || Boolean(saved) ||
        Boolean(reason) || !navigator.onLine;
      const message = reason || (preparing ? "Preparing handover…" :
        preparationResult === PREPARED ? PREPARED :
          !navigator.onLine ? PREPARE_RECONNECT : preparationResult || PREPARE_HINT);
      if (prepareStatus.textContent !== message) prepareStatus.textContent = message;
    }

    function savedKey() {
      return {
        scope, submission_id: submissionId, snapshot_number: snapshotNumber, sample_id: sampleId,
        delivery_id: saved.deliveryId,
      };
    }

    function canAct(printing = false) {
      if (!active()) return false;
      if (!refusal(printing)) return true;
      // Another tab can switch labs before the browser reports the cookie change.
      update();
      return false;
    }

    function addPrint() {
      print = handoverPrint.printButton(printTemplate, savedKey(), {
        allowed: () => canAct(true) && !printRefused && saved.message !== REMOVED,
        describePhoto: photoControls.describe,
        checkPreparation: localOnly ? async () => {
          if (await field.preparedWork?.canUse(preparedBinding, preparedKey)) return true;
          preparedUnavailable = true;
          update();
          return false;
        } : undefined,
        report(message, refused = false) {
          const printHadFocus = document.activeElement === print;
          printMessage = message;
          printRefused = refused;
          if (message === handoverPrint.PRINT_DENIED) targetUnavailable = true;
          if (!message && navigator.onLine) targetUnavailable = false;
          update();
          checkSaved();
          if (refused && printHadFocus) focusStatus();
        },
      });
      print.setAttribute("aria-describedby", status.id);
      (device || status).after(print);
    }

    function update(message = "") {
      clearTimeout(timer);
      if (!active()) return;
      if (!sameSignIn()) {
        deny(field.UNVERIFIED);
        return;
      }
      const reason = refusal();
      const locked = saving || Boolean(saved) || custodyUnavailable || preparedUnavailable;
      sections.forEach((section) => { section.disabled = locked; });
      photoControls.render(locked || submitting, Boolean(saved), reason || saved);
      if (submit) submit.disabled = locked || checkingStorage || preparing || !navigator.onLine;
      save.disabled = locked || checkingStorage || submitting || preparing || Boolean(reason);
      if (device) device.hidden = !saved || saved.message === REMOVED;
      const note = saved?.message || (message === REVIEW ? REVIEW : reason || message) ||
        (localOnly ? SAVE_PREPARED :
          navigator.onLine ? SAVE_HINT : preparationResult === PREPARED ? SAVE_PREPARED : SAVE_OFFLINE);
      if (saveNote.textContent !== note) saveNote.textContent = note;
      if (saved && saved.message !== REMOVED && printTemplate && !print) addPrint();
      let printReason = "";
      if (print) {
        if (saved.message === REMOVED) {
          print.remove();
          print = null;
        } else {
          printReason = refusal(true);
          print.disabled = Boolean(printReason || printRefused);
        }
      }
      const feedback = print && (printReason || printMessage);
      const printText = feedback ? " " + feedback : "";
      if (printNote.textContent !== printText) printNote.textContent = printText;
      updatePreparation(reason);
      if (!saved && !reason || print && !printReason && !printRefused) {
        timer = setTimeout(update, Math.max(1, Math.min(expiryRemaining(), 2147483647)));
      }
    }

    function focusStatus() {
      status.tabIndex = -1;
      status.focus();
    }

    function accessSample(mode, operation) {
      return field.accessHandovers(scope, mode, (store, done) => {
        const lookup = store.index("shipment").getAll([scope, submissionId, snapshotNumber]);
        lookup.onsuccess = () => operation(store, lookup.result.find((row) => row.sample_id === sampleId), done);
      }, "direct");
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
          if (form.contains(document.activeElement)) focusTarget = deviceLink || status;
          saved = { deliveryId: stored.delivery_id, message: ALREADY_SAVED };
          // The other tab saved its own selection for this sample.
          photoControls.clear();
        } else if (saved && saved.message !== REMOVED && stored?.delivery_id !== saved.deliveryId) {
          saved = { ...saved, message: REMOVED };
          if (device?.contains(document.activeElement) || document.activeElement === print) focusTarget = status;
        }
        if (saved && stored?.delivery_id === saved.deliveryId) {
          // The durable denial follows this row into other tabs. Once observed, it
          // replaces the form-only latch and can be cleared by a later authorized check.
          if (stored.printAccessUnavailable) targetUnavailable = false;
          saved.deliveryRecorded = stored.deliveryRecorded;
          saved.printAccessUnavailable = stored.printAccessUnavailable;
          if (saved.deliveryRecorded && document.activeElement === print) focusTarget = status;
        }
      } catch {
        storageProblem = field.STORAGE_UNAVAILABLE;
      } finally {
        checkingStorage = false;
        // Another tab's save can arrive while this dialog is submitting. The server
        // still checks that this exact sample has no earlier handover before recording.
        update();
        if (active() && focusTarget === status) focusStatus();
        else if (active()) focusTarget?.focus();
      }
    }

    async function readHandover(method) {
      const url = new URL(handoverUrl, location.href);
      const pathEnd = `/shipments/${submissionId}/versions/${snapshotNumber}/samples/${sampleId}/handover/`;
      if (url.origin !== location.origin || url.search || url.hash || !url.pathname.endsWith(pathEnd)) {
        return { problem: PREPARE_TAB_ONLY };
      }
      const work = field.preparedWork;
      const plan = await work?.checkDirect(preparedKey, snapshotNumber, verifiedAt).catch(() => null);
      if (!sameSignIn()) return { problem: SIGN_IN };
      const response = await fetch(url, {
        method, credentials: "same-origin", redirect: "manual", cache: "no-store",
        headers: { "X-VR-Form": "1", [field.SCOPE_HEADER]: scope },
        signal: window.AbortSignal?.timeout?.(field.CONNECTION_TIMEOUT),
      });
      const state = response.headers.get(field.STATE_HEADER);
      // A scoped revocation also clears the login cookie on this response.
      if (state === field.REVOKED) {
        await field.denyAccess(scope, state);
        return { problem: SIGN_IN };
      }
      if (!sameSignIn()) return { problem: SIGN_IN };
      if (response.type === "opaqueredirect" || [401, 403].includes(response.status)) {
        await field.denyAccess(scope, state);
        return { problem: SIGN_IN };
      }
      if ([404, 409].includes(response.status)) {
        if (response.status === 404) {
          targetUnavailable = true;
          if (saved?.message && saved.message !== REMOVED) {
            if (await handoverPrint.rememberPrintState(savedKey(), "unavailable").catch(() => false)) {
              targetUnavailable = false;
              await checkSaved();
            }
          }
        }
        windowExpired = state === "offline-window-expired";
        custodyUnavailable = !windowExpired;
        // An older check must leave a newer preparation for the same sample alone.
        await work?.forgetDirect(preparedKey, snapshotNumber, verifiedAt,
          response.status === 409 && !windowExpired, plan).catch(() => {});
        return { problem: windowExpired ? EXPIRED : UNAVAILABLE };
      }
      return response.ok ? { response, url } : { problem: PREPARE_TAB_ONLY };
    }

    async function verify() {
      if (!active() || checkingAccess || preparing || submitting || !navigator.onLine || !sameSignIn()) return;
      checkingAccess = true;
      update();
      try {
        await readHandover("HEAD");
      } catch {
        // A service or connection failure leaves the original time-limited grant in force.
      } finally {
        checkingAccess = false;
        update();
      }
    }

    async function prepareHandover() {
      const work = field.preparedWork;
      if (!work || !await window.vrFieldLaunchReady) return PREPARE_TAB_ONLY;
      if (!active() || !navigator.onLine || refusal()) return PREPARE_RECONNECT;
      const fromDialog = Boolean(root.closest("#vr-form-content"));
      const target = {
        scope, verifiedAt, submission_id: submissionId, sample_id: preparedId, revision: snapshotNumber,
      };
      const currentTime = () => Number(serverNow) + elapsed();
      const until = Number(offlineUntil);
      const reservation = await work.reserveDirect(target, currentTime(), until, signIn, { fromDialog });
      if (!reservation) return PREPARE_TAB_ONLY;
      let stored = false;
      try {
        if (!active() || !navigator.onLine || refusal()) return PREPARE_RECONNECT;
        const requestTime = field.elapsedTimer();
        const { response, url, problem } = await readHandover("GET");
        if (problem) return problem;

        // Use a fresh form before enhancements or observations have been added.
        const documentCopy = new DOMParser().parseFromString(await response.text(), "text/html");
        if (!active() || !navigator.onLine || refusal()) return PREPARE_RECONNECT;
        const page = documentCopy.querySelector("[data-vr-form-page]");
        const fresh = page?.querySelector("[data-field-direct-handover]");
        const blank = fresh?.querySelector("form");
        if (!blank || fresh.dataset.bound !== "false" || fresh.dataset.handoverUrl !== url.pathname ||
            page.dataset.vrFormUrl !== url.pathname || fresh.dataset.submissionId !== submissionId ||
            fresh.dataset.snapshotNumber !== snapshotNumber || fresh.dataset.sampleId !== sampleId ||
            !fresh.dataset.captureWindow || observations.some(({ name }) => blank.elements.namedItem(name)?.value !== "")) {
          return PREPARE_TAB_ONLY;
        }
        if (fresh.dataset.scope !== scope || fresh.dataset.signIn !== signIn || fresh.dataset.verifiedAt !== verifiedAt ||
            fresh.dataset.offlineUntil !== offlineUntil) return SIGN_IN;
        const loadedAt = Number(fresh.dataset.serverNow);
        if (!Number.isSafeInteger(loadedAt) || loadedAt < Number(verifiedAt)) return PREPARE_TAB_ONLY;

        // Keep only this sample and a save-only form. The launch shell supplies the live clock.
        for (const name of ["signIn", "bound", "serverNow", "verifiedAt", "offlineUntil"]) {
          delete fresh.dataset[name];
        }
        fresh.dataset.fieldLocalOnly = "";
        fresh.querySelector("[data-direct-handover-preparation]").remove();
        fresh.querySelector("[data-direct-handover-device]").remove();
        // The current offline shell supplies the sheet for every prepared form.
        fresh.querySelector("[data-handover-print-template]")?.remove();
        blank.querySelectorAll("input[type=hidden], button[type=submit], .vr-form-actions a").forEach((node) => node.remove());
        blank.setAttribute("method", "dialog");
        blank.removeAttribute("action");
        blank.querySelector("[data-direct-handover-save]").classList.replace("btn-outline-secondary", "btn-primary");

        stored = await work.remember({
          ...target, sample: fresh.dataset.clientSampleId, shipment: fresh.dataset.shipmentNumber, delivery_id: "",
          loadedAt, url: url.pathname, html: fresh.outerHTML,
        }, Math.max(currentTime(), loadedAt + requestTime()), until, signIn, { fromDialog, reservation });
        if (!stored) return PREPARE_TAB_ONLY;
        return PREPARED;
      } finally {
        if (!stored) await work.cancelDirect(preparedKey, snapshotNumber, reservation).catch(() => {});
      }
    }

    prepare?.addEventListener("click", async () => {
      if (prepare.disabled || !canAct()) return;
      preparing = true;
      update();
      try {
        preparationResult = await prepareHandover();
      } catch {
        preparationResult = PREPARE_TAB_ONLY;
      } finally {
        preparing = false;
        update();
      }
    }, options);

    save.addEventListener("click", async () => {
      if (save.disabled || !canAct()) return;
      const capturedAt = new Date();
      const photo = photoControls.selected();
      const invalid = new Map();
      const values = Object.fromEntries(observations.map((control) => {
        const value = control.value.trim();
        const error = control.required && !value ? "Enter a value." :
          Array.from(value).length > control.maxLength ? `Enter at most ${control.maxLength} characters.` : "";
        if (error) invalid.set(control, error);
        return [control.name, value];
      }));
      photoControls.validate(photo, invalid);
      for (const [control, error] of [...errors, ...photoControls.errors]) error(invalid.get(control));
      if (invalid.size) {
        update("Review the highlighted fields before saving the handover.");
        const first = invalid.keys().next().value;
        (first.tomselect?.focus_node || first).focus();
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
      update(photo.file ? "Preparing the photo…" : "Saving handover…");
      let message = "";
      let invalidPhoto = false;
      try {
        if (photo.file) {
          const error = await photoControls.prepare(entry, photo);
          if (!active() || !sameSignIn()) return;
          if (error) {
            photoControls.errors.get(photoControls.file)(error);
            invalidPhoto = true;
            message = "Review the highlighted photo field.";
            return;
          }
          update("Saving handover…");
        }
        if (localOnly && !await field.preparedWork?.canUse(preparedBinding, preparedKey)) {
          preparedUnavailable = true;
          return;
        }
        const result = await accessSample("readwrite", (store, stored, done) => {
          const problem = refusal();
          if (!active() || problem) done(problem || SIGN_IN);
          else if (photoControls.changed(photo)) done("The photo selection changed. Review it and save again.");
          else if (stored) done({ deliveryId: stored.delivery_id, message: ALREADY_SAVED });
          else {
            store.add(entry);
            done({ deliveryId: entry.delivery_id, message: photo.file ? photos.SAVED : SAVED });
          }
        });
        if (result === field.REVOKED) {
          deny(field.REVOKED);
          return;
        }
        if (result?.deliveryId) {
          saved = result;
          photoControls.clear();
        } else {
          message = result;
        }
        if (result?.deliveryId === entry.delivery_id) {
          field.notifyHandovers(scope, field.directChangeKey);
          form.dispatchEvent(new CustomEvent("vr:form-saved", { bubbles: true }));
        }
      } catch {
        message = field.STORAGE_UNAVAILABLE + " The handover could not be saved.";
      } finally {
        saving = false;
        update(message);
        if (active() && saved && saved.message !== REMOVED) {
          if (deviceLink) deviceLink.focus();
          else focusStatus();
        } else if (active() && invalidPhoto) {
          photoControls.file.focus();
        }
      }
    }, options);

    form.addEventListener("submit", async (event) => {
      if (resumeSubmit) {
        resumeSubmit = false;
        return;
      }
      if (localOnly || !active() || saving || saved || custodyUnavailable || checkingStorage || submitting || preparing ||
          !navigator.onLine || !sameSignIn()) {
        event.preventDefault();
        event.stopImmediatePropagation();
        update();
        return;
      }
      const photoHint = photoControls.recordingHint();
      if (photoHint) {
        event.preventDefault();
        event.stopImmediatePropagation();
        update(photoHint);
        return;
      }
      submitting = true;
      update();
      const work = field.preparedWork;
      if (!work || typeof form.requestSubmit !== "function") return;

      // Finish retiring the blank copy before either transport can leave this page.
      event.preventDefault();
      event.stopImmediatePropagation();
      const submitted = observations.map((control) => control.value);
      // The sampler can dismiss either the dialog or browser warning during the wait.
      const discard = form.closest("#vr-form-dialog") && document.getElementById("vr-form-discard");
      let canceled = false;
      const cancel = () => { canceled = true; };
      discard?.addEventListener("show.bs.modal", cancel);
      window.addEventListener("beforeunload", cancel);
      try {
        await work.retireDirect(scope, submissionId, sampleId, snapshotNumber);
        preparationResult = "";
      } catch {
        // Site storage can be blocked. Online recording still uses server validation.
      } finally {
        discard?.removeEventListener("show.bs.modal", cancel);
        window.removeEventListener("beforeunload", cancel);
      }
      if (canceled || observations.some((control, index) => control.value !== submitted[index])) {
        submitting = false;
        update(REVIEW);
        return;
      }
      if (active() && sameSignIn() && navigator.onLine && !saved && !custodyUnavailable) {
        resumeSubmit = true;
        const submitter = event.submitter?.form === form ? event.submitter : undefined;
        form.requestSubmit(submitter);
        if (!resumeSubmit) return;
        resumeSubmit = false;
      }
      submitting = false;
      update();
    }, { ...options, capture: true });
    form.addEventListener("htmx:afterRequest", () => {
      submitting = false;
      // The dialog restores its temporarily disabled controls on the same event.
      queueMicrotask(() => update());
    }, options);
    for (const [control, error] of errors) control.addEventListener("input", () => error(), options);
    document.addEventListener("vr:field-access-denied", (event) => {
      if (event.detail.scope === scope) deny(event.detail.state);
    }, options);
    document.addEventListener("vr:field-identity-changed", () => update(), options);
    if (localOnly) {
      document.addEventListener("vr:field-plans-changed", (event) => {
        const change = event.detail;
        if (change?.scope !== scope || change.verifiedAt !== verifiedAt ||
            change.submissionId !== submissionId || change.sampleId !== preparedId ||
            change.revision !== snapshotNumber || typeof change.owned !== "boolean") return;
        preparedUnavailable = true;
        update();
      }, options);
    }
    window.addEventListener("storage", (event) => {
      if (event.key === field.directChangeKey && event.newValue === scope) checkSaved();
    }, options);
    function recheck() {
      checkSaved();
      verify();
    }
    window.addEventListener("online", recheck, options);
    window.addEventListener("offline", checkSaved, options);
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
    if (preparation) preparation.hidden = false;
    update();
    checkSaved();
    if (localOnly) verify();
  }

  return (recheckOffline) => {
    const retirements = document.querySelector("[data-field-direct-handover-retirements]:not([data-field-ready])");
    if (retirements && field.preparedWork) {
      retirements.dataset.fieldReady = "";
      const records = Array.from(retirements.children, ({ dataset: { sampleId, snapshotNumber } }) =>
        ({ sampleId, snapshotNumber }));
      field.preparedWork.retireRecordedDirect(retirements.dataset.submissionId, records, window.vrFieldIdentity.signIn())
        .catch(() => {});
    }
    document.querySelectorAll("[data-field-direct-handover]:not([data-field-ready])").forEach((root) => {
      if (root.closest("[inert]")) return;
      root.dataset.fieldReady = "";
      capture(root, recheckOffline);
    });
  };
};
