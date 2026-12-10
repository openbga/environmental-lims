// Capture and delivery are separate operator actions. A saved handover keeps its
// original observations and delivery identifier through every retry.
window.vrCarrierHandovers = function (field) {
  "use strict";

  const SAVED = "Handover saved on this device. Open Field device while connected to send it.";
  const PHOTO_SAVED = "Handover and photo saved on this device. Open Field device while connected to send them.";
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
  const PHOTO_DIRECT = "Use Save handover on this device to keep the photo with this handover, or clear the photo to record directly.";
  const PHOTO_DELIVERY_TIMEOUT = 180_000;
  const PRINT_CHECK_FAILED = "Could not check this saved handover with the laboratory. Check your connection and try again.";
  const PRINT_DENIED = "This shipment version is unavailable. Check the submission before printing.";
  const PRINT_RECORDED = "The laboratory already recorded this delivery identifier. Check the dispatch on the submission.";
  const PRINT_MISSING = "This handover is no longer saved on this device.";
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

  // Read dimensions before saving. The lab verifies and decodes the original image.
  function pngPixels(data) {
    if (data.byteLength < 33 || data.getUint32(8) !== 13 || data.getUint32(12) !== 0x49484452) return;
    // The animation control chunk, when present, precedes the first image data chunk.
    let offset = 33;
    while (offset + 12 <= data.byteLength) {
      const length = data.getUint32(offset);
      const next = offset + 12 + length;
      if (next > data.byteLength) return;
      const chunk = data.getUint32(offset + 4);
      if (chunk === 0x6163544c && (length !== 8 || data.getUint32(offset + 8) !== 1)) return; // acTL
      if (chunk === 0x49444154) return data.getUint32(16) * data.getUint32(20); // IDAT
      offset = next;
    }
  }

  function jpegPixels(data) {
    let offset = 2;
    while (offset + 4 <= data.byteLength && data.getUint8(offset++) === 0xff) {
      const marker = data.getUint8(offset);
      if (marker === 0xff) continue; // Padding before the marker.
      if (marker === 0x00 || marker === 0xd9 || marker === 0xda) return;
      offset++;
      if (marker === 0x01) continue; // TEM has no length.
      const length = data.getUint16(offset);
      if (length < 2 || offset + length > data.byteLength) return;
      // Start-of-frame markers specify height and width before the compressed scan.
      if (marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker)) {
        if (length >= 8) return data.getUint16(offset + 3) * data.getUint16(offset + 5);
        return;
      }
      offset += length;
    }
  }

  function imageDetails(bytes) {
    const data = new DataView(bytes);
    if (data.byteLength >= 8 && data.getUint32(0) === 0x89504e47 && data.getUint32(4) === 0x0d0a1a0a) {
      return { type: "image/png", pixels: pngPixels(data) };
    }
    if (data.byteLength >= 2 && data.getUint16(0) === 0xffd8) {
      return { type: "image/jpeg", pixels: jpegPixels(data) };
    }
    return {};
  }

  function notify(scope, changeKey = CHANGE_KEY) {
    try {
      // Signal the scope only. IndexedDB owns the observations.
      localStorage.setItem(changeKey, scope);
      localStorage.removeItem(changeKey);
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

  function changeEntry(entry, active, operation, direct) {
    return field.accessHandovers(entry.scope, "readwrite", (handovers, done) => {
      const request = handovers.get(key(entry));
      request.onsuccess = () => {
        if (active() && request.result) {
          operation(handovers, request.result);
          done(request.result);
        }
      };
    }, direct);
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
    const camera = bottleCamera(form, bottles, available, Boolean(codesFrom));
    const controls = OBSERVATIONS.map((name) => form.elements.namedItem(name));
    const photoFields = form.querySelector("[data-field-handover-photo]");
    const photoKind = form.elements.namedItem("photo_kind");
    const photoFile = form.elements.namedItem("photo_file");
    const clearPhoto = form.querySelector("[data-field-handover-clear-photo]");
    const photoMaxBytes = Number(photoFile?.dataset.photoMaxBytes);
    const photoMaxPixels = Number(photoFile?.dataset.photoMaxPixels);
    const photoSupported = typeof window.crypto?.subtle?.digest === "function" &&
      typeof window.Blob?.prototype.arrayBuffer === "function" &&
      photoMaxBytes > 0 && photoMaxPixels > 0;
    const errors = new Map(
      [bottles, ...controls, photoKind, photoFile].filter(Boolean)
        .map((control) => [control, field.localSaveError(control)]),
    );
    const elapsed = field.elapsedTimer();
    const signIn = window.vrFieldIdentity.signIn();
    const preparedKey = [scope, submissionId, "dispatch"];
    const preparedBinding = {
      scope, verifiedAt, revision: snapshotNumber, loadedAt: Number(root.dataset.loadedAt),
      windowKey: root.dataset.windowKey, loginMarker: signIn,
    };
    const ends = Number(offlineUntil);
    const lifetime = new AbortController();
    const options = { signal: lifetime.signal };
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
    const selectedPhoto = () => ({ kind: photoKind?.value, file: photoFile?.files[0] });
    const focusControl = (control) => (control.tomselect?.focus_node || control).focus();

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
      if (!active()) return;
      const reason = blocked();
      const { kind, file } = selectedPhoto();
      save.disabled = busy || saved || Boolean(reason);
      if (photoFields) {
        photoFields.hidden = !photoSupported || Boolean(reason && !kind && !file && !savedPhoto);
        clearPhoto.hidden = saved || (!kind && !file);
      }
      if (print) print.disabled = Boolean(reason || printRefused);
      status.textContent = saved ? (reason || printMessage || (savedPhoto ? PHOTO_SAVED : SAVED)) : reason || message ||
        (localOnly ? "Save the handover here before leaving this form." :
          "Save the handover here if you need to send it from Field device later.");
      updatePreparation(reason);
      if (!reason && (!saved || print && !printRefused)) {
        const remaining = ends - Number(serverNow) - elapsed();
        expiryTimer = setTimeout(update, Math.max(1, Math.min(remaining, 2147483647)));
      }
    }

    function deny(state) {
      denied = state === field.REVOKED ? REVOKED : denied || SIGN_IN;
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

    function identityChanged() {
      if (signIn && !window.vrFieldIdentity.sameSignIn(signIn)) deny(field.UNVERIFIED);
      else if (!denied) update();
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
      if (fresh.dataset.scope !== scope || fresh.dataset.verifiedAt !== verifiedAt ||
          Number(fresh.dataset.offlineUntil) !== ends || !binding || blocked()) return SIGN_IN;
      const loadedAt = Number(fresh.dataset.serverNow);
      if (!Number.isSafeInteger(loadedAt) || loadedAt < Number(verifiedAt)) return PREPARE_TAB_ONLY;
      // The launch shell supplies the active clock. This copy can only save to this device.
      for (const name of ["collectionCheckUrl", "dispatchUrl", "bound", "serverNow", "offlineUntil", "verifiedAt"]) {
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
      if (prepare.disabled || !active() || blocked()) return;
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

    function photoErrors({ kind, file }, invalid) {
      if (!kind && !file) return;
      if (!kind || !Array.from(photoKind.options).some((option) => option.value === kind)) {
        invalid.set(photoKind, "Choose a photo type.");
      }
      if (!file) {
        invalid.set(photoFile, "Choose a photo file.");
      } else if (!file.size || file.size > photoMaxBytes) {
        invalid.set(photoFile, "Choose a photo file that is greater than zero bytes and at most 10 MiB.");
      }
    }

    function showErrors(invalid) {
      for (const [control, error] of errors) error(invalid.get(control));
      if (invalid.size) focusControl(invalid.keys().next().value);
    }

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
      photoErrors(photo, invalid);
      showErrors(invalid);
      if (!invalid.size) return observations;
    }

    function captureRefusal(photo) {
      if (!active()) return SIGN_IN;
      return blocked() || (photo.kind !== photoKind?.value || photo.file !== photoFile?.files[0] ?
        "The photo selection changed. Review it and save again." : "");
    }

    function lockForm(locked) {
      if (submit) submit.disabled = locked;
      fields.forEach((section) => { section.disabled = locked; });
      // The widget's drop handler checks the input's own disabled state.
      if (photoFile) photoFile.disabled = locked;
      [bottles, photoKind].forEach((control) => {
        if (locked) control?.tomselect?.disable();
        else control?.tomselect?.enable();
      });
    }

    function clearSelectedPhoto() {
      if (photoKind.tomselect) photoKind.tomselect.clear();
      else photoKind.value = "";
      photoFile.value = "";
      photoFile.dispatchEvent(new Event("change", { bubbles: true }));
      errors.get(photoKind)();
      errors.get(photoFile)();
    }

    clearPhoto?.addEventListener("click", () => {
      clearSelectedPhoto();
      update();
      if (photoFields.hidden) (submit || save).focus();
      else focusControl(photoKind);
    }, options);

    save.addEventListener("click", async () => {
      camera?.stop();
      if (!active() || save.disabled || blocked()) {
        update();
        return;
      }
      const capturedAt = new Date();
      const photo = selectedPhoto();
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
          try {
            const bytes = await photo.file.arrayBuffer();
            message = captureRefusal(photo);
            if (message) return;
            const { type, pixels } = imageDetails(bytes);
            if (!pixels || pixels > photoMaxPixels) {
              errors.get(photoFile)(pixels ? "Use a photo with at most 16 million pixels." :
                "Choose a readable, still JPEG or PNG photo.");
              invalidControl = photoFile;
              message = "Review the highlighted photo field.";
              return;
            }
            const digest = await crypto.subtle.digest("SHA-256", bytes);
            const sha256 = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
            // Keep the bytes that were hashed even if a camera's temporary file goes away.
            entry.photoBlob = new Blob([bytes], { type });
            observations.photo = { kind: photo.kind, sha256 };
          } catch {
            errors.get(photoFile)("The photo file could not be read. Reselect it and try again.");
            invalidControl = photoFile;
            message = "The photo could not be prepared.";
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
        update("Saving handover…");
        const refusal = await saveEntry(entry, () => captureRefusal(photo));
        if (!refusal) notify(scope);
        if (!active() || !window.vrFieldIdentity.sameSignIn(signIn)) return;
        if (refusal) {
          if (refusal === field.REVOKED) deny(field.REVOKED);
          message = refusal;
          if (refusal === ALREADY_SAVED && deviceLink) deviceLink.hidden = false;
        } else {
          saved = true;
          savedPhoto = Boolean(photo.file);
          if (savedPhoto) clearSelectedPhoto();
          const template = root.querySelector("[data-handover-print-template]") ||
            root.closest("[data-field-offline]")?.querySelector("[data-handover-print-template]");
          if (template) {
            const kinds = new Map(Array.from(photoKind?.options || [], (option) => [option.value, option.text]));
            print = printButton(template, entry, {
              allowed: () => active() && !blocked() && !printRefused,
              describePhoto: (row) => photoDescription(storedPhoto(row, kinds, photoMaxBytes), kinds),
              report(message) {
                printMessage = message;
                printRefused = [PRINT_DENIED, PRINT_RECORDED, PRINT_MISSING].includes(message);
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
        if (active() && window.vrFieldIdentity.sameSignIn(signIn)) {
          update(message);
          if (invalidControl && !invalidControl.closest("[hidden]")) focusControl(invalidControl);
        }
      }
    }, options);
    form.addEventListener("submit", (event) => {
      if (localOnly) {
        event.preventDefault();
        event.stopImmediatePropagation();
        return;
      }
      const photo = selectedPhoto();
      if (busy || saved || photo.kind || photo.file) {
        event.preventDefault();
        event.stopImmediatePropagation();
        if (!busy && !saved) {
          const invalid = new Map();
          photoErrors(photo, invalid);
          showErrors(invalid);
          update(invalid.size ? "Review the highlighted photo fields." : PHOTO_DIRECT);
        }
      }
    }, { ...options, capture: true });
    for (const name of ["input", "change"]) {
      form.addEventListener(name, (event) => {
        errors.get(event.target)?.();
        if (!busy && (event.target === photoKind || event.target === photoFile)) update();
      }, options);
    }
    document.addEventListener("vr:field-access-denied", (event) => {
      if (event.detail.scope === scope) deny(event.detail.state);
    }, options);
    document.addEventListener("vr:field-identity-changed", identityChanged, options);
    window.addEventListener("focus", verify, options);
    window.addEventListener("online", () => {
      verify();
      updatePreparation(blocked());
    }, options);
    window.addEventListener("offline", () => updatePreparation(blocked()), options);
    window.addEventListener("pagehide", () => { leaving = true; }, options);
    window.addEventListener("pageshow", () => {
      leaving = false;
      identityChanged();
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

  function shipmentUrl(template, entry) {
    const positiveInteger = /^[1-9][0-9]*$/;
    if (!positiveInteger.test(entry.submission_id) || !positiveInteger.test(entry.snapshot_number)) return;
    const url = new URL(template, location.href);
    const pattern = /\/shipments\/0\/versions\/0\/dispatch\/(deliver\/)?$/;
    if (url.origin !== location.origin || url.search || url.hash || !pattern.test(url.pathname)) return;
    url.pathname = url.pathname.replace(pattern,
      `/shipments/${entry.submission_id}/versions/${entry.snapshot_number}/dispatch/$1`);
    return url;
  }

  function directDeliveryUrl(template, entry) {
    const ids = [entry.submission_id, entry.snapshot_number, entry.sample_id];
    if (!ids.every((id) => /^[1-9][0-9]*$/.test(id))) return;
    const [shipment, version, sample] = ids;
    const url = new URL(template, location.href);
    const pattern = /\/shipments\/0\/versions\/0\/samples\/0\/handover\/deliver\/$/;
    if (url.origin !== location.origin || url.search || url.hash || !pattern.test(url.pathname)) return;
    url.pathname = url.pathname.replace(pattern, `/shipments/${shipment}/versions/${version}/samples/${sample}/handover/deliver/`);
    return url;
  }

  function showObservations(item, entry, photoStatus, direct = false) {
    const observations = entry.observations;
    const offset = observations.offset_minutes;
    const absoluteOffset = Math.abs(offset);
    const clockPart = (value) => String(value).padStart(2, "0");
    const offsetLabel = `UTC${offset < 0 ? "−" : "+"}${clockPart(Math.floor(absoluteOffset / 60))}:${clockPart(absoluteOffset % 60)}`;
    const facts = {
      sampler: entry.samplerName || "Unavailable in this copy",
      "device-name": entry.deviceName || "Unavailable in this copy",
      "shipment-number": entry.shipmentNumber, coc: entry.cocReference || "—", version: entry.snapshot_number,
      time: observations.handed_over_at, offset: offsetLabel,
      condition: observations.condition,
      seals: observations.seal_numbers || "None recorded",
    };
    if (direct) {
      facts["client-sample"] = entry.clientSampleId;
      facts.time = observations.handed_over_at.replace("T", " ").replace(/Z$/, "");
    } else {
      facts.carrier = observations.carrier;
      facts.tracking = observations.tracking;
    }
    for (const [name, value] of Object.entries(facts)) {
      item.querySelector(`[data-handover-${name}]`).textContent = value;
    }
    const bottles = item.querySelector("[data-handover-bottles]");
    if (item.hasAttribute("data-field-print-sheet")) {
      // Keep each printed label code together across line and page breaks.
      for (const code of observations.bottle_codes) {
        const label = document.createElement("span");
        label.className = "d-inline-block";
        label.textContent = code;
        if (bottles.hasChildNodes()) bottles.append(", ");
        bottles.append(label);
      }
    } else {
      bottles.textContent = observations.bottle_codes.join(", ");
    }
    item.querySelector("[data-handover-time]").dateTime = observations.handed_over_at;
    const photoFact = item.querySelector("[data-handover-photo]");
    if (photoFact) photoFact.textContent = photoStatus;
  }

  function storedPhoto(entry, photoKinds, photoMaxBytes) {
    const { photo } = entry.observations;
    const { photoBlob } = entry;
    if (!Object.hasOwn(entry.observations, "photo") && !Object.hasOwn(entry, "photoBlob")) return null;
    if (photo && photoKinds.has(photo.kind) && typeof photo.sha256 === "string" &&
        /^[0-9a-f]{64}$/.test(photo.sha256) && photoBlob instanceof Blob &&
        photoBlob.size > 0 && photoBlob.size <= photoMaxBytes) return photo;
    return false;
  }

  function photoDescription(photo, kinds) {
    if (photo === false) return "Could not read saved photo";
    return photo ? `${kinds.get(photo.kind)} · Saved on this device` : "None saved";
  }

  async function checkPrintAccess(template, entry) {
    const url = shipmentUrl(template.dataset.dispatchUrl, entry);
    if (!url) return PRINT_CHECK_FAILED;
    url.searchParams.set("delivery_id", entry.delivery_id);
    try {
      const response = await fetch(url, {
        method: "HEAD", credentials: "same-origin", redirect: "manual", cache: "no-store",
        headers: { [field.SCOPE_HEADER]: entry.scope }, signal: window.AbortSignal?.timeout?.(field.CONNECTION_TIMEOUT),
      });
      const state = response.headers.get(field.STATE_HEADER);
      if (response.type === "opaqueredirect" || [401, 403].includes(response.status)) {
        await field.denyAccess(entry.scope, state);
        return SIGN_IN;
      }
      if (response.status === 404) return PRINT_DENIED;
      if (response.status === 204 && state === "recorded") return PRINT_RECORDED;
      return response.status === 204 && state === "unconfirmed" ? "" : PRINT_CHECK_FAILED;
    } catch {
      return PRINT_CHECK_FAILED;
    }
  }

  function savedHandover(entry) {
    return field.accessHandovers(entry.scope, "readonly", (handovers, done) => {
      const read = handovers.get(key(entry));
      read.onsuccess = () => done(read.result);
    });
  }

  function printButton(template, entry, { allowed, describePhoto, report, small = false }) {
    const button = window.vrUi.button("Print saved handover", "secondary", small);
    button.insertAdjacentHTML("afterbegin", window.vrUi.icon("printer"));
    button.dataset.handoverAction = "print";
    const eligible = () => button.isConnected && !button.closest("[inert]") && allowed();
    button.addEventListener("click", async () => {
      if (!eligible() || button.getAttribute("aria-busy") === "true") return;
      if (typeof window.print !== "function") {
        report("Printing is unavailable in this browser.");
        return;
      }
      const restoreFocus = field.printFocus(button);
      button.setAttribute("aria-busy", "true");
      const online = navigator.onLine;
      try {
        const before = await savedHandover(entry);
        if (before === field.REVOKED) {
          await field.denyAccess(entry.scope, field.REVOKED);
          return;
        }
        if (!eligible()) return;
        if (!before) {
          report(PRINT_MISSING);
          return;
        }
        if (online) {
          const refusal = await checkPrintAccess(template, entry);
          if (!eligible()) return;
          if (refusal) {
            report(refusal);
            return;
          }
        }
        // A different tab may have sent or discarded the entry since it was displayed.
        const row = online ? await savedHandover(entry) : before;
        if (row === field.REVOKED) {
          await field.denyAccess(entry.scope, field.REVOKED);
          return;
        }
        if (!eligible()) return;
        if (!row || row.submission_id !== entry.submission_id || row.snapshot_number !== entry.snapshot_number) {
          report(PRINT_MISSING);
          return;
        }
        // A lost reply leaves the entry in storage even if a concurrent send committed
        // after the server answered our check. Take a fresh reading on the next click.
        const sendTimeout = row.observations.photo ? PHOTO_DELIVERY_TIMEOUT : field.CONNECTION_TIMEOUT;
        const pending = row.sendStartedAt && Math.abs(Date.now() - row.sendStartedAt) < sendTimeout;
        if (row.sendAttempt !== before.sendAttempt || row.deliveryStatus !== before.deliveryStatus || pending) {
          report("A delivery attempt is in progress or changed during the check. Try printing again in a moment.");
          return;
        }
        if (!online && navigator.onLine) {
          report("The connection returned. Select Print saved handover again to check delivery.");
          return;
        }
        const sheet = template.content.firstElementChild.cloneNode(true);
        showObservations(sheet, row, describePhoto(row));
        report("");
        field.printSheet(sheet, restoreFocus);
      } catch {
        if (eligible()) report("Could not print this handover. Check the saved entry and try again.");
      } finally {
        button.removeAttribute("aria-busy");
      }
    });
    return button;
  }

  function recovery(root) {
    const { scope } = root.dataset;
    const direct = root.hasAttribute("data-direct-handover-recovery");
    const kind = direct ? "direct" : "carrier";
    const changeKey = direct ? field.directChangeKey : CHANGE_KEY;
    const empty = direct ? "No direct handovers are saved on this device." : EMPTY;
    const reconnect = direct ? "Reconnect to check saved direct handovers." : RECONNECT;
    const checking = `Checking saved ${kind} handovers…`;
    const csrf = root.querySelector("[name=csrfmiddlewaretoken]").value;
    const status = root.querySelector("[data-field-handover-recovery-status]");
    const list = root.querySelector("[data-field-handover-list]");
    const template = root.querySelector("[data-field-handover-entry]");
    const printTemplate = root.querySelector("[data-handover-print-template]");
    const photoKinds = new Map(Array.from(root.querySelectorAll("[data-handover-photo-kind]"),
      (choice) => [choice.dataset.handoverPhotoKind, choice.content.textContent]));
    const photoMaxBytes = Number(root.dataset.photoMaxBytes);
    const identity = window.vrFieldIdentity;
    const signIn = identity.signIn();
    let request;
    let refreshPending = false;
    let denied;
    let leaving = false;
    let outcome = "";
    let connected = false;

    const active = () => !denied && !leaving && root.isConnected && navigator.onLine && identity.sameSignIn(signIn);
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
      }, direct).catch(() => null);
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
        const photo = direct ? null : storedPhoto(entry, photoKinds, photoMaxBytes);
        item.querySelector("[data-handover-shipment]").textContent =
          `Shipment ${entry.shipmentNumber} · Accepted version ${entry.snapshot_number}` +
          (direct ? ` · ${entry.clientSampleId}` : "");
        showObservations(item, entry, photoDescription(photo, photoKinds), direct);
        if (photo === false || entry.deliveryStatus) {
          notice.textContent = photo === false ? PHOTO_UNAVAILABLE : entry.deliveryStatus;
          notice.hidden = false;
          if (focusDelivery === entry.delivery_id) deliveryNotice = notice;
        }
        if (photo !== false) {
          const send = window.vrUi.button("Send handover", "secondary", true);
          send.dataset.handoverAction = "send";
          send.addEventListener("click", () => change(entry, true));
          item.append(send);
        }
        if (printTemplate) {
          item.append(printButton(printTemplate, entry, {
            small: true,
            allowed: () => connected && active() && !request,
            describePhoto: (row) => photoDescription(storedPhoto(row, photoKinds, photoMaxBytes), photoKinds),
            report(message) {
              status.textContent = message || "Saved on this device until the laboratory confirms delivery.";
            },
          }));
        }
        const discard = window.vrUi.button("Discard saved handover", "destructive", true);
        discard.dataset.handoverAction = "discard";
        field.confirmDiscard(discard, () => change(entry, false), "handover",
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
        if (active()) hide(`Could not check saved ${kind} handovers. Check your connection and reload this page.`);
      } finally {
        clearTimeout(timeout);
        setBusy(false);
        finishRequest();
      }
    }

    async function send(entry, photo, signal) {
      const url = direct ? directDeliveryUrl(root.dataset.deliveryUrl, entry) :
        shipmentUrl(root.dataset.deliveryUrl, entry);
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
      let timeout = setTimeout(() => action.abort(), field.CONNECTION_TIMEOUT);
      const operationActive = () => active() && !action.signal.aborted;
      setBusy(true);
      outcome = "";
      status.textContent = sending ? "Sending handover…" : "Discarding handover…";
      try {
        let attempt;
        const current = await changeEntry(entry, operationActive, (store, row) => {
          if (sending) {
            attempt = (row.sendAttempt || 0) + 1;
            store.put({ ...row, sendAttempt: attempt, sendStartedAt: Date.now(), deliveryStatus: UNCONFIRMED });
          } else {
            store.delete(key(row));
          }
        }, direct);
        if (current === field.REVOKED) {
          deny(field.REVOKED);
          return;
        }
        if (current && operationActive()) {
          if (!sending) {
            outcome = "Saved handover discarded from this device.";
            notify(scope, changeKey);
          } else {
            const photo = direct ? null : storedPhoto(current, photoKinds, photoMaxBytes);
            clearTimeout(timeout);
            timeout = setTimeout(() => action.abort(), photo ? PHOTO_DELIVERY_TIMEOUT : field.CONNECTION_TIMEOUT);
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
              }, direct);
              if (changed === field.REVOKED) {
                deny(field.REVOKED);
                return;
              }
              if (changed) {
                if (result === true) outcome = direct ? "Direct handover recorded." :
                  photo ? "Carrier dispatch and photo recorded." : "Carrier dispatch recorded.";
                notify(scope, changeKey);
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
    document.addEventListener("vr:field-identity-changed", () => {
      if (!identity.sameSignIn(signIn)) deny(field.UNVERIFIED);
    });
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
