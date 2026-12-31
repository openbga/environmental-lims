// A prepared copy contains a blank form. Each sampler's observation has its own
// immutable delivery identifier and survives replacement of the blank form.
window.vrSamplerTransfers = function (field, handoverPrint) {
  "use strict";
  const { showObservations } = handoverPrint;
  const work = field.preparedWork;
  const identity = window.vrFieldIdentity;
  const EXPIRED = "Sign in again and prepare this transfer on your registered browser.";
  const STALE = "This prepared transfer changed. Open Field work again to check the current copy.";
  const REVOKED = "This browser registration was revoked. Contact the laboratory.";
  const UNAVAILABLE = "Could not prepare this transfer. Reconnect and check the accepted shipment.";
  const UNSENT = "Not sent to the laboratory";
  const RETRY = "Delivery unconfirmed";

  function matches(scope, verifiedAt, marker) {
    return identity.sameSignIn(marker) && identity.matches(scope, verifiedAt);
  }

  function prepare(root) {
    const { scope, verifiedAt, submissionId, snapshotNumber, offlineUntil, serverNow } = root.dataset;
    const marker = identity.signIn();
    const elapsed = field.elapsedTimer();
    const status = root.querySelector("[role=status]");
    const button = root.querySelector("button");
    const link = root.querySelector("[data-open-transfer]");
    let form, timer, denied;
    let busy = false;
    let dirty = false;
    const remaining = () => Number(offlineUntil) - Number(serverNow) - elapsed();
    const active = () => !denied && root.isConnected && matches(scope, verifiedAt, marker) && remaining() > 0;

    function update(message) {
      clearTimeout(timer);
      const allowed = active();
      const focused = document.activeElement;
      button.disabled = busy || Boolean(form) || !allowed || !navigator.onLine;
      if (allowed) {
        timer = setTimeout(update, Math.min(remaining(), 2147483647));
      } else {
        // Like the reopened Field work form, keep unsaved input for transcription
        // on expiry. Signing out or revoking the registration clears it.
        const restoreFocus = focused === button || focused === link || form?.contains(focused);
        if (form && dirty && !denied && remaining() <= 0 && identity.sameSignIn(marker)) {
          const input = form.querySelector("form");
          if (!input.hasAttribute("data-field-transcription")) {
            form.replaceChildren(field.preserveObservations(input));
          }
        } else {
          form?.remove();
          form = null;
          dirty = false;
        }
        link.hidden = true;
        status.textContent = denied || (remaining() > 0 && field.LAB_RECOVERY) || EXPIRED;
        if (restoreFocus) {
          status.tabIndex = -1;
          status.focus();
        }
        return;
      }
      if (message) status.textContent = message;
      else if (!busy && !form) status.textContent = navigator.onLine ?
        "Prepare a blank form. Both samplers can then reopen it from Field work offline." :
        "Reconnect to prepare this transfer.";
    }
    async function load() {
      if (!await window.vrFieldLaunchReady || !work || !active()) {
        return "Offline launch is unavailable. Check the browser registration and reload while connected.";
      }
      const started = field.elapsedTimer();
      const response = await fetch(location.pathname, {
        cache: "no-store", credentials: "same-origin", redirect: "manual",
        headers: { [field.SCOPE_HEADER]: scope }, signal: AbortSignal.timeout(field.CONNECTION_TIMEOUT),
      });
      if (response.headers.get(field.STATE_HEADER) === field.REVOKED) {
        await field.denyAccess(scope, field.REVOKED);
        return REVOKED;
      }
      if (!response.ok) return UNAVAILABLE;
      const page = new DOMParser().parseFromString(await response.text(), "text/html");
      const fresh = page.querySelector("[data-prepare-transfer]");
      const blank = fresh?.querySelector("template")?.content.querySelector("[data-field-transfer]");
      if (!blank || !active() || fresh.dataset.scope !== scope || fresh.dataset.verifiedAt !== verifiedAt ||
          fresh.dataset.offlineUntil !== offlineUntil || blank.dataset.submissionId !== submissionId ||
          blank.dataset.snapshotNumber !== snapshotNumber) return UNAVAILABLE;
      const loadedAt = Number(fresh.dataset.serverNow);
      if (!Number.isSafeInteger(loadedAt) || loadedAt < Number(verifiedAt)) return UNAVAILABLE;
      // Only the local save action belongs in the prepared copy.
      const localForm = blank.querySelector("form");
      if (!localForm) return UNAVAILABLE;
      localForm.querySelectorAll("input[type=hidden], button[type=submit], .vr-form-actions a").forEach((node) => node.remove());
      localForm.setAttribute("method", "dialog");
      localForm.removeAttribute("action");
      blank.dataset.scope = scope;
      blank.dataset.fieldLocalOnly = "";
      const server = Math.max(Number(serverNow) + elapsed(), loadedAt + started());
      const stored = await work.remember({
        scope, verifiedAt, submission_id: submissionId, sample_id: work.TRANSFER, revision: snapshotNumber,
        sample: "", shipment: blank.dataset.shipmentNumber, delivery_id: "", loadedAt,
        url: location.pathname, html: blank.outerHTML,
      }, server, Number(offlineUntil), marker);
      if (!stored || !active()) return UNAVAILABLE;
      const windowKey = await work.signInKey(marker);
      if (!active()) return EXPIRED;
      form = document.importNode(blank, true);
      Object.assign(form.dataset, { verifiedAt, offlineUntil, windowKey, loadedAt, serverNow: Number(serverNow) + elapsed() });
      // The online preparation already identifies the account and device above.
      form.querySelector("[data-transfer-account]").remove();
      root.append(form);
      window.vrControls?.init(form);
      capture(form, update);
      link.hidden = false;
      return "Transfer ready offline. Use this form or reopen it from Prepared transfers in Field work.";
    }

    // Field work opens the currently selected lab, which another tab can change
    // before this page receives the cookie notification.
    function guardFieldWork(event) {
      if (active()) return;
      event.preventDefault();
      update();
    }
    for (const type of ["click", "auxclick", "contextmenu"]) {
      link.addEventListener(type, guardFieldWork);
    }

    button.addEventListener("click", async () => {
      if (busy || button.disabled) return;
      if (!active()) return update();
      busy = true;
      update("Preparing transfer…");
      let message;
      try {
        message = await load();
      } catch {
        message = UNAVAILABLE;
      } finally {
        busy = false;
        update(message);
        status.tabIndex = -1;
        status.focus();
      }
    });
    for (const event of ["online", "offline", "pageshow", "focus"]) window.addEventListener(event, () => update());
    root.addEventListener("input", () => { dirty = true; });
    root.addEventListener("change", () => { dirty = true; });
    root.addEventListener("vr:form-saved", () => { dirty = false; });
    window.addEventListener("beforeunload", (event) => {
      if (dirty) event.preventDefault();
    });
    document.addEventListener("visibilitychange", () => update());
    document.addEventListener("vr:field-identity-changed", () => update());
    document.addEventListener("vr:field-access-denied", (event) => {
      if (event.detail.scope !== scope) return;
      if (event.detail.state === field.REVOKED) denied = REVOKED;
      else denied ||= field.LAB_RECOVERY || EXPIRED;
      update();
    });
    window.addEventListener("pagehide", () => {
      clearTimeout(timer);
      form?.remove();
      form = null;
      dirty = false;
      link.hidden = true;
    });
    update();
  }

  async function list(binding) {
    const { scope, verifiedAt, loginMarker } = binding;
    const result = await field.accessHandovers(scope, "readonly", (store, done) => {
      const request = store.index("scope").getAll(scope);
      request.onsuccess = () => done(request.result.map((entry) => ({
        shipment: entry.submission_id, revision: entry.snapshot_number,
        attempted: Boolean(entry.sendAttempt),
      })));
    }, "transfer");
    if (!matches(scope, verifiedAt, loginMarker) || result === field.REVOKED) return null;
    return result;
  }

  function summary(entries, shipment, revision) {
    if (!entries) return "Saved transfer status unavailable";
    const matching = entries.filter((entry) => entry.shipment === shipment && entry.revision === revision);
    if (!matching.length) return "";
    const retry = matching.filter((entry) => entry.attempted).length;
    const unsent = matching.length - retry;
    const counts = [];
    if (unsent) counts.push(`${UNSENT} (${unsent})`);
    if (retry) counts.push(`${RETRY} (${retry})`);
    return "Saved on this device · " + counts.join(" · ");
  }

  function capture(root, recheck) {
    const { scope, verifiedAt, submissionId, snapshotNumber, windowKey, shipmentNumber, cocReference,
      offlineUntil, serverNow, deliveryMaxBytes, samplerName, deviceName } = root.dataset;
    const marker = identity.signIn();
    const key = [scope, submissionId, work.TRANSFER];
    const binding = { scope, verifiedAt, revision: snapshotNumber, windowKey, loginMarker: marker,
      loadedAt: Number(root.dataset.loadedAt) };
    const shipment = [scope, submissionId, snapshotNumber];
    const elapsed = field.elapsedTimer();
    const form = root.querySelector("form");
    const save = form.querySelector("[data-transfer-save]");
    const status = root.querySelector("[data-transfer-status]");
    const saved = root.querySelector("[data-transfer-saved]");
    // Both preparation and Field work track edits above the form. Let the native
    // select report choices without counting temporary picker text as an observation.
    for (const type of ["input", "change"]) {
      form.addEventListener(type, (event) => {
        if (event.target.matches(".ts-wrapper input")) event.stopPropagation();
      });
    }
    const fields = ["side", "other_id", "bottle_codes", "condition", "seal_numbers"].map((name) => form.elements.namedItem(name));
    const [side, other, bottles, condition, seals] = fields;
    const errors = new Map(fields.map((input) => [input, field.localSaveError(input)]));
    const codes = root.querySelector("[data-transfer-bottles]");
    const available = new Set(codes ? Array.from(codes.querySelectorAll("dd .vr-id"), (el) => el.textContent) :
      Array.from(bottles.options, (option) => option.value));

    function lock(value) {
      save.disabled = value;
      form.querySelector("fieldset").disabled = value;
      for (const input of fields) {
        if (value) input.tomselect?.disable();
        else input.tomselect?.enable();
      }
    }
    const active = () => root.isConnected && matches(scope, verifiedAt, marker) &&
      Number(serverNow) + elapsed() < Number(offlineUntil);

    // Another tab can switch labs before the browser announces the cookie change.
    function canAct() {
      if (active()) return true;
      if (root.isConnected) recheck();
      return false;
    }

    root.addEventListener("click", (event) => {
      if (event.target.closest("summary") && !canAct()) event.preventDefault();
    });

    function observations() {
      const selected = codes ? bottles.value.split(/\r?\n/).map((v) => v.trim()).filter(Boolean) :
        Array.from(bottles.selectedOptions, (option) => option.value);
      const invalid = new Map();
      if (!side.value) invalid.set(side, "Choose your part in this transfer.");
      if (!other.value) invalid.set(other, "Choose the other sampler.");
      if (!selected.length) invalid.set(bottles, "Choose at least one bottle.");
      else if (selected.some((code) => !available.has(code))) invalid.set(bottles, "Use the codes listed under Available bottles.");
      else if (new Set(selected).size !== selected.length) invalid.set(bottles, "Enter each bottle only once.");
      if (!condition.value.trim()) invalid.set(condition, "Enter the condition of the bottles.");
      for (const input of [condition, seals]) {
        if (Array.from(input.value.trim()).length > input.maxLength) {
          invalid.set(input, `Enter at most ${input.maxLength} characters.`);
        }
      }
      for (const [input, error] of errors) error(invalid.get(input));
      if (invalid.size) {
        const input = invalid.keys().next().value;
        (input.tomselect?.focus_node || input).focus();
        return;
      }
      const now = new Date();
      return {
        side: side.value, other_id: other.value, bottle_codes: selected,
        condition: condition.value.trim(), seal_numbers: seals.value.trim(),
        handed_over_at: now.toISOString(), offset_minutes: -now.getTimezoneOffset(),
      };
    }

    function show(entries) {
      const list = saved.querySelector("ul");
      list.replaceChildren();
      for (const entry of entries) {
        const item = saved.querySelector("template").content.firstElementChild.cloneNode(true);
        const obs = entry.observations;
        const action = obs.side === "sender" ? "Handed to" : "Received from";
        item.querySelector("[data-transfer-summary]").textContent = `${action} ${entry.otherName} · ${obs.bottle_codes.join(", ")}`;
        item.querySelector("[data-transfer-state]").textContent = "Saved on this device · " + (entry.sendAttempt ? RETRY : UNSENT);
        showObservations(item, entry);
        list.append(item);
      }
      saved.hidden = !entries.length;
    }

    // Read again in the write transaction so two open tabs cannot save the same side twice.
    async function access(entry) {
      if (!active()) return EXPIRED;
      if (!await work.canUse(binding, key)) return STALE;
      const rows = await field.accessHandovers(scope, entry ? "readwrite" : "readonly", (store, done) => {
        const request = store.index("shipment").getAll(shipment);
        request.onsuccess = () => {
          if (!active()) return done(EXPIRED);
          const existing = request.result;
          if (entry) {
            const current = entry.observations;
            const selected = new Set(current.bottle_codes);
            if (existing.some(({ observations: obs }) =>
                obs.side === current.side && obs.other_id === current.other_id &&
                obs.bottle_codes.length === selected.size && obs.bottle_codes.every((code) => selected.has(code)))) {
              return done("This transfer is already saved. Check Saved transfers on Field device before recording another.");
            }
            store.add(entry);
            existing.push(entry);
          }
          done(existing);
        };
      }, "transfer");
      if (rows === field.REVOKED) return REVOKED;
      if (typeof rows === "string") return rows;
      if (active()) show(rows);
      return "";
    }

    save.addEventListener("click", async () => {
      if (save.disabled || !canAct()) return;
      const values = observations();
      if (!values) {
        status.textContent = "Review the highlighted fields before saving.";
        return;
      }
      const entry = { scope, delivery_id: crypto.randomUUID(), submission_id: submissionId,
        snapshot_number: snapshotNumber, shipmentNumber, cocReference, samplerName, deviceName,
        otherName: other.selectedOptions[0].textContent, observations: values };
      if (new Blob([JSON.stringify({ delivery_id: entry.delivery_id, ...values })]).size > Number(deliveryMaxBytes)) {
        status.textContent = "This transfer is too large. Check the bottles with intake.";
        return;
      }
      lock(true);
      status.textContent = "Saving transfer…";
      const error = await access(entry).catch(() => field.STORAGE_UNAVAILABLE);
      if (!error) field.notifyHandovers(scope, field.transferChangeKey);
      if (!canAct()) return;
      if (!error) {
        status.textContent = "Transfer saved on this device. Send it from Field device when connected.";
        form.dispatchEvent(new CustomEvent("vr:form-saved", { bubbles: true }));
      } else {
        lock(false);
        status.textContent = error;
      }
      status.focus();
    });
    lock(true);
    status.textContent = "Checking saved transfers…";
    access().catch(() => field.STORAGE_UNAVAILABLE).then((error) => {
      if (!canAct()) return;
      status.textContent = error;
      if (!error) lock(false);
    });
  }

  return { list, summary, capture, init() {
    document.querySelectorAll("[data-prepare-transfer]:not([data-field-ready])").forEach((root) => {
      root.dataset.fieldReady = "";
      prepare(root);
    });
  } };
};
