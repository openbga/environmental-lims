// Unplanned collections started on a registered browser, with or without a connection.
// The prepared project choices and the sampler's entries stay in this browser. The only request
// that carries an entry is Send to the laboratory on the connected review list, which turns one
// saved entry into a submitted chain of custody and removes the copy once the laboratory confirms it.
window.vrNewCollections = function (field) {
  "use strict";

  const {
    preparedWork, accessNewCollections, collectionClocks, localSaveError, commitDates, confirmDiscard, photos, printSheet, RECORDED_HEADER,
    readRegistration, denyAccess, occurrenceOffset, elapsedTimer, REVOKED, UNVERIFIED, STORAGE_UNAVAILABLE,
    RECONNECT, CONNECTION_TIMEOUT, PHOTO_DELIVERY_TIMEOUT, SCOPE_HEADER, STATE_HEADER, PREPARATION_EXPIRED, PREPARATION_UNVERIFIED,
    PREPARATION_REVOKED,
  } = field;
  if (!preparedWork) return null;
  const { NEW_COLLECTION, PROJECT_PREFIX } = preparedWork;
  const OTHER = "__other__";
  const NOT_RECEIVED = "The laboratory has not received this collection.";
  const REVIEW_FIELDS = "Review the highlighted fields to save this collection.";
  const REQUIRED = "This field is required.";
  const CHANGED_ELSEWHERE = "This saved collection changed in another tab. Reopen it to see the latest copy.";
  const PROJECT_EXPIRED = "Offline access has expired. Sign in again to start a new collection.";
  const PROJECT_UNAVAILABLE = "This project is no longer available for new collections.";
  const PREPARE_FAILED = "Some selected projects could not be prepared. Reconnect and try again.";
  const LAUNCH_UNAVAILABLE = "This browser cannot reopen Field work offline. Check that it allows site storage " +
    "and background workers, then prepare again.";

  const NO_IDENTIFIER = "This browser cannot make a delivery identifier for a new collection. " +
    "Open Field work in a current browser over a secure connection.";
  const SEND_UNCONFIRMED = "The laboratory did not confirm this collection. It stays on this device. " +
    "Check your connection and send it again: the laboratory records it once.";
  const SEND_FAILED = "The laboratory could not accept this collection. Your saved entries stay on this device.";
  const SEND_CONFLICT = "The laboratory already has a different collection under this saved entry.";
  const SEND_IDENTIFIER_USED = "This saved entry's identifier was already used for another collection. " +
    "It was not recorded as a new collection.";
  // Refusals whose server text the sampler sees in the Not sent notice.
  const SERVER_TEXT = new Set(["delivery-conflict", "delivery-identifier-used", "project-unavailable"]);

  const notify = (scope) => preparedWork.notify({ scope, state: "drafts-changed" });
  const version = () => crypto.getRandomValues(new Uint32Array(4)).join("-");
  const newDeliveryId = () => (window.crypto?.randomUUID ? crypto.randomUUID() : "");

  // A preparation or save time in the laboratory's zone, as the server shows it ("2026-12-14 10:44 EST").
  function labTime(milliseconds, zone) {
    // Milliseconds as a number or digits (a prepared revision), or an ISO time (a save).
    const date = new Date(/^\d+$/.test(String(milliseconds)) ? Number(milliseconds) : milliseconds);
    if (!Number.isFinite(date.getTime())) return "";
    const options = { year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
      hourCycle: "h23", timeZoneName: "short" };
    let parts;
    try {
      parts = new Intl.DateTimeFormat("en-US", { ...options, ...(zone ? { timeZone: zone } : {}) }).formatToParts(date);
    } catch {
      parts = new Intl.DateTimeFormat("en-US", options).formatToParts(date);
    }
    const part = (type) => parts.find((item) => item.type === type)?.value || "";
    return `${part("year")}-${part("month")}-${part("day")} ${part("hour")}:${part("minute")} ${part("timeZoneName")}`;
  }
  const optionText = (select, value) =>
    Array.from(select?.options || []).find((option) => option.value === value)?.textContent.trim() || value;

  // ------------------------------------------------------------------ local storage

  function readSaved(scope, deliveryId) {
    return accessNewCollections(scope, "readonly", (collections, done) => {
      const request = collections.get([scope, deliveryId]);
      request.onsuccess = () => done(request.result);
    });
  }

  function readAll(scope) {
    return accessNewCollections(scope, "readonly", (collections, done) => {
      const request = collections.index("scope").getAll(scope);
      request.onsuccess = () => done(request.result);
    });
  }

  // Replace the copy this form last read, or refuse when another tab changed it since.
  function replace(scope, deliveryId, before, after, allowed = () => true) {
    return accessNewCollections(scope, "readwrite", (collections, done) => {
      const request = collections.get([scope, deliveryId]);
      request.onsuccess = () => {
        if (!allowed()) {
          done(UNVERIFIED);
        } else if (request.result?.version !== before?.version) {
          done("conflict");
        } else {
          if (after) collections.put(after);
          else collections.delete([scope, deliveryId]);
          done("ok");
        }
      };
    }, after?.fields.use_field_labels ? 3 : after?.photo ? 2 : 1);
  }

  // The offline list shows the saves of the open sign-in and registration only.
  async function list(scope, signInKey, verifiedAt) {
    const rows = await readAll(scope);
    if (rows === REVOKED) return [];
    return rows.filter((row) => row.signInKey === signInKey && row.verifiedAt === String(verifiedAt))
      .sort((a, b) => a.savedAt.localeCompare(b.savedAt))
      .map((row) => ({
        deliveryId: row.delivery_id, sample: row.fields.client_sample_id, project: row.project.name,
        projectId: row.projectId,
      }));
  }

  // ------------------------------------------------------------------ the form

  const validFieldLabel = (code) =>
    /^FLD-(?!000000-)(?:[0-9]{6}|[1-9][0-9]{6,18})-(?:00[1-9]|0[1-9][0-9]|1[0-9]{2}|200)$/.test(code);

  function intactLabels(fields) {
    if (!fields.use_field_labels) return fields.containers.every((row) => !row.field_labels);
    return fields.containers.every((row) => Array.isArray(row.field_labels) &&
      row.field_labels.length === row.quantity && row.field_labels.every(validFieldLabel));
  }

  function fieldLabelEditor(entry, offlineForm, getRows) {
    // The container formset keeps its row numbers when a type is removed. Keep a
    // separate slot per bottle within that row so a quantity edit never shifts codes.
    const panel = entry.querySelector("[data-field-labels]");
    if (!panel) return null; // An earlier project preparation still works with handwritten labels.
    const toggle = entry.elements.namedItem("use_field_labels");
    const editor = panel.querySelector("[data-field-label-editor]");
    const list = editor.querySelector("[data-field-label-list]");
    const hint = editor.querySelector("[data-field-label-hint]");
    const template = editor.querySelector("template");
    const preview = editor.querySelector("[data-bottle-camera]");
    const slots = new Map();
    const codeOf = (slot) => slot.input.value.trim().toUpperCase();
    let ready = false;
    panel.hidden = false;

    function canRead(slot) {
      return slot.active && toggle.checked && !toggle.disabled && !slot.input.disabled && !codeOf(slot) && entry.isConnected;
    }

    function syncButtons() {
      for (const slot of slots.values()) {
        slot.scan.hidden = !ready || !slot.active;
        slot.scan.disabled = !canRead(slot) || camera?.scanning(slot.scan);
      }
    }

    // The offline Field work shell already has the bottle reader. On the connected
    // collection page the same inputs accept a keyboard scanner or typed code.
    const camera = offlineForm && window.vrBottleCamera?.(preview, () => {
      ready = true;
      syncButtons();
    }, entry);
    if (camera) {
      const removal = new MutationObserver(() => {
        // Expiry can keep the form on screen as a read-only copy.
        if (entry.isConnected && !entry.hasAttribute("data-field-transcription")) return;
        removal.disconnect();
        camera.destroy();
      });
      removal.observe(document.body, { childList: true, subtree: true });
    }

    function makeSlot(key) {
      const block = template.content.firstElementChild.cloneNode(true);
      const input = block.querySelector("input");
      const scan = block.querySelector("button");
      const label = block.querySelector("label");
      const info = block.querySelector("[data-label-bottle]");
      label.htmlFor = input.id = "field-label-" + key;
      info.id = input.id + "-details";
      input.setAttribute("aria-describedby", info.id);
      const slot = { block, input, scan, info, label };
      input.addEventListener("input", syncButtons);
      scan.addEventListener("click", () => {
        if (!canRead(slot)) return;
        camera.stop();
        block.append(preview);
        camera.start(scan, input, {
          fieldLabels: true,
          // The camera checks before requesting access and again after decoding a frame.
          canRead: () => canRead(slot) && offlineForm.canAct(),
          check(code) {
            if (!validFieldLabel(code)) return "Use a preprinted FLD label for a new collection.";
            if (Array.from(slots.values()).some((other) => codeOf(other) === code)) {
              return "This code is already entered. Check the bottle label.";
            }
          },
          fill(code) {
            input.value = code;
            input.dispatchEvent(new Event("input", { bubbles: true }));
            input.focus();
            camera.announce("Field label entered. Check the container and preservative.");
          },
        });
      });
      slots.set(key, slot);
      return slot;
    }

    function refresh() {
      camera?.stop();
      editor.append(preview);
      editor.hidden = !toggle.checked;
      if (!toggle.checked) return;
      const ordered = [];
      for (const slot of slots.values()) slot.active = false;
      for (const row of getRows()) {
        if (!/^\d{1,2}$/.test(row.quantity) || Number(row.quantity) > 20) continue;
        for (let n = 1; n <= Number(row.quantity) && ordered.length < 20; n++) {
          const key = `${row.index}-${n}`;
          const slot = slots.get(key) || makeSlot(key);
          ordered.push(slot.block);
          slot.active = true;
          slot.label.textContent = `Bottle ${ordered.length} field code`;
          slot.scan.setAttribute("aria-label", `Scan with camera for bottle ${ordered.length}`);
          slot.info.textContent = `${row.description} · ${row.preservation || "Preservative not stated"}`;
        }
      }
      hint.textContent = ordered.length ?
        "Enter each code in bottle order. Intake checks availability when you send." :
        "Describe the containers and enter quantities above to add codes.";
      for (const slot of slots.values()) {
        if (slot.active || !codeOf(slot)) continue;
        slot.label.textContent = "Code without a bottle";
        slot.info.textContent = "Restore its container and quantity or clear this code.";
        ordered.push(slot.block);
      }
      list.replaceChildren(...ordered);
      syncButtons();
    }

    toggle.addEventListener("change", () => {
      if (!toggle.checked && Array.from(slots.values()).some(codeOf)) {
        toggle.checked = true;
        hint.textContent = "Clear the field codes before switching to handwritten labels.";
        return;
      }
      refresh();
    });
    for (const event of ["change", "input"]) {
      entry.addEventListener(event, ({ target }) => {
        if (toggle.checked && target.name?.startsWith("containers-")) refresh();
      });
    }

    function capture(rows) {
      if (!toggle.checked) return false;
      for (const row of rows) {
        row.field_labels = [];
        for (let n = 1; n <= Math.min(20, Number(row.quantity)); n++) {
          const slot = slots.get(`${row.index}-${n}`);
          row.field_labels.push(slot?.active ? codeOf(slot) : "");
        }
      }
      return true;
    }

    function validate(flag) {
      if (!toggle.checked) return;
      const used = new Set();
      for (const slot of slots.values()) {
        const code = codeOf(slot);
        if (!slot.active) {
          if (code) flag(slot.input, "Restore the container or clear this code.");
        } else if (!validFieldLabel(code)) {
          flag(slot.input, "Enter the complete FLD code printed on this bottle.");
        } else if (used.has(code)) {
          flag(slot.input, "This field label is already entered for another bottle.");
        }
        used.add(code);
      }
    }

    function restore(fields) {
      toggle.checked = true;
      refresh();
      fields.containers.forEach((row, index) => {
        row.field_labels.forEach((code, i) => { slots.get(`${index}-${i + 1}`).input.value = code; });
      });
      syncButtons();
    }

    return { capture, validate, restore, refresh, stop: () => camera?.stop() };
}

  function form(root, offlineForm) {
    const entry = root.querySelector("form");
    const status = root.querySelector("[data-field-new-collection-status]");
    const statusText = status.querySelector("[data-vr-notice-text]");
    const save = root.querySelector("[data-field-save]");
    const discard = root.querySelector("[data-field-discard]");
    const delivery = entry.elements.namedItem("delivery_id");
    const typeControl = entry.elements.namedItem("collection_type");
    const matrixControl = entry.elements.namedItem("matrix");
    const sourceControl = entry.elements.namedItem("source_type");
    const testsControl = entry.elements.namedItem("tests");
    const startOnly = root.querySelector("[data-field-composite-only]");
    const sources = JSON.parse(root.dataset.sources || "{}");
    const scope = offlineForm?.scope || root.dataset.scope;
    const verifiedAt = String(offlineForm?.verifiedAt || root.dataset.verifiedAt);
    const offlineUntil = Number(offlineForm?.offlineUntil || root.dataset.offlineUntil);
    const serverNow = Number(root.dataset.serverNow);
    const labZone = root.dataset.labZone || "";
    const elapsed = elapsedTimer();
    const identity = window.vrFieldIdentity?.current();
    const loginMarker = offlineForm?.loginMarker ||
      (window.vrFieldIdentity?.matches(scope, verifiedAt) ? identity.loginMarker : "");
    const setters = new Map();
    let blocked = false;
    let saved = null;
    let busy = false;
    let expiryTimer;
    let edits = 0;
    const warnBeforeLeaving = (event) => event.preventDefault();
    const noteEdit = (event) => {
      // Only the native select reports edits. Keep temporary search text out of
      // the offline page's leave warning and its check for edits at expiry.
      if (event.target.matches(".ts-wrapper input")) {
        if (offlineForm) event.stopPropagation();
        return;
      }
      edits += 1;
      // Field work offline handles navigation for its own forms.
      if (!offlineForm) window.addEventListener("beforeunload", warnBeforeLeaving);
      if (saved && !busy && !save.disabled) {
        showStatus("Unsaved changes. Save again before closing to keep your edits.", "warning");
      }
    };
    entry.addEventListener("input", noteEdit);
    entry.addEventListener("change", noteEdit);
    entry.addEventListener("vr:form-saved", () => window.removeEventListener("beforeunload", warnBeforeLeaving));
    const photo = photos.capture(entry, field, () => photo.render(saved, busy || blocked));
    const print = printButton(() => current() && saved, (error) => showStatus(error, "warning"), denial);
    print.hidden = true;
    save.before(print);

    entry.addEventListener("submit", (event) => event.preventDefault());
    // The picker keeps each selected test's metadata. Its native options can lose their data attributes.
    const testMetadata = new Map(Array.from(testsControl.options, (option) => {
      try {
        return [option.value, JSON.parse(option.dataset.test)];
      } catch {
        return [option.value, { text: option.textContent.trim() }];
      }
    }));
    if (offlineForm) {
      // Formsets and the test picker start from htmx:load on pages they did not load with.
      document.dispatchEvent(new CustomEvent("htmx:load", { detail: { elt: root } }));
    }
    if (!delivery.value) delivery.value = newDeliveryId();
    const clocks = collectionClocks(root, entry);
    const fieldLabels = fieldLabelEditor(entry, offlineForm, () => containerRows(new FormData(entry)));

    function showStatus(message, tone = "info") {
      if (blocked) return;
      statusText.textContent = message;
      status.hidden = !message;
      status.classList.toggle("alert-info", tone === "info");
      status.classList.toggle("alert-warning", tone === "warning");
    }

    function applyType() {
      const composite = typeControl.value === "composite";
      root.toggleAttribute("data-field-composite", composite);
      startOnly.hidden = !composite;
      startOnly.querySelectorAll("input").forEach((input) => { input.disabled = !composite; });
      clocks.refresh();
    }
    typeControl.addEventListener("change", applyType);

    function setError(control, message) {
      if (!setters.has(control)) setters.set(control, localSaveError(control));
      setters.get(control)(message);
    }

    function listOrOther(data, name) {
      const value = String(data.get(name) ?? "");
      if (value !== OTHER) return value.trim();
      return String(data.get(name + "_other") ?? "").trim() || OTHER;
    }

    function containerRows(data) {
      const total = Number(data.get("containers-TOTAL_FORMS")) || 0;
      const rows = [];
      for (let index = 0; index < total; index++) {
        const prefix = `containers-${index}-`;
        if (data.get(prefix + "DELETE")) continue;
        const description = listOrOther(data, prefix + "description");
        const preservation = listOrOther(data, prefix + "preservation");
        const quantity = String(data.get(prefix + "quantity") ?? "").trim();
        // Only skip a blank group with the formset's default bottle count.
        if (!description && !preservation && quantity === "1") continue;
        rows.push({ index, description, preservation, quantity });
      }
      return rows;
    }

    function read() {
      commitDates(entry);
      const data = new FormData(entry);
      const text = (name) => String(data.get(name) ?? "").trim();
      const fields = {
        delivery_id: delivery.value,
        client_sample_id: text("client_sample_id"),
        sample_type: text("sample_type"),
        collection_type: text("collection_type"),
        matrix: text("matrix"),
        source_type: text("source_type"),
        time_zone: text("time_zone"),
        collected_at: text("collected_at"),
        collector_name: text("collector_name"),
        collection_location: text("collection_location"),
        tests: data.getAll("tests").map(String),
      };
      for (const name of ["collected_at_occurrence",
        ...(fields.collection_type === "composite" ? ["collection_started_at", "collection_started_at_occurrence"] : [])]) {
        if (text(name)) fields[name] = text(name);
      }
      const rows = containerRows(data);
      if (fieldLabels?.capture(rows)) fields.use_field_labels = "on";
      return { fields, rows };
    }

    function testInfo(id) {
      const picked = testsControl.tomselect?.options[id];
      return picked?.matrix ? picked : testMetadata.get(id);
    }

    // The checks the portal applies to a declared sample, made here so a saved entry is complete.
    function validate({ fields, rows }) {
      setters.forEach((set) => set(""));
      clocks.clearSaveErrors();
      const problems = [];
      const flag = (name, message) => {
        const control = typeof name === "string" ? entry.elements.namedItem(name) : name;
        setError(control, message);
        problems.push(control);
      };
      for (const name of ["client_sample_id", "sample_type", "collection_type", "collector_name", "collection_location"]) {
        if (!fields[name]) flag(name, REQUIRED);
      }
      if (!fields.matrix) flag("matrix", "Choose a matrix.");
      if (fields.matrix && fields.source_type && !(sources[fields.matrix] || []).includes(fields.source_type)) {
        flag("source_type", `This source does not belong to ${optionText(matrixControl, fields.matrix)}.`);
      }
      if (!fields.time_zone) flag("time_zone", "Choose a time zone from the list.");
      const timeProblem = clocks.validateSave(fields, true);
      if (!fields.tests.length) {
        flag(testsControl, "Choose at least one intended test.");
      } else if (fields.matrix) {
        const wrong = fields.tests.map(testInfo).filter((test) => test?.matrix && test.matrix !== fields.matrix);
        if (wrong.length) {
          flag(testsControl, `These tests do not match ${optionText(matrixControl, fields.matrix)}: ` +
            `${wrong.map((test) => test.text).join("; ")}. Remove them or correct the matrix.`);
        }
      }
      const element = (index, part) => entry.elements.namedItem(`containers-${index}-${part}`);
      if (!rows.length) {
        flag(element(0, "description") || testsControl, "Describe at least one container.");
      }
      let total = 0;
      for (const row of rows) {
        if (!row.description) flag(element(row.index, "description"), REQUIRED);
        if (row.description === OTHER) flag(element(row.index, "description"), 'Describe the value after choosing "Other".');
        if (row.preservation === OTHER) flag(element(row.index, "preservation"), 'Describe the value after choosing "Other".');
        const quantity = /^\d{1,2}$/.test(row.quantity) ? Number(row.quantity) : NaN;
        if (!(quantity >= 1 && quantity <= 20)) {
          flag(element(row.index, "quantity"), "Enter a whole number from 1 to 20.");
        } else {
          total += quantity;
        }
      }
      if (total > 20) flag(element(rows.at(-1).index, "quantity"), "A sample may have at most 20 containers.");
      fieldLabels?.validate(flag);
      const first = [timeProblem, ...problems].filter(Boolean)
        .sort((a, b) => a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1)[0];
      return first;
    }

    function labels(fields) {
      return {
        sample_type: optionText(entry.elements.namedItem("sample_type"), fields.sample_type),
        collection_type: optionText(typeControl, fields.collection_type),
        matrix: optionText(matrixControl, fields.matrix),
        source_type: fields.source_type ? optionText(sourceControl, fields.source_type) : "",
        tests: fields.tests.map((id) => testInfo(id)?.text || id),
      };
    }

    function now() {
      return serverNow + elapsed();
    }

    function expired() {
      return !(now() < offlineUntil);
    }

    // Recheck inside each storage transaction too. Another tab can switch labs
    // before the browser reports the cookie change.
    function current() {
      if (blocked || !root.isConnected) return false;
      if (offlineForm) return offlineForm.canAct();
      if (!window.vrFieldIdentity?.matches(scope, verifiedAt) || !window.vrFieldIdentity.sameSignIn(loginMarker)) {
        block(PREPARATION_UNVERIFIED);
      } else if (expired()) {
        block(PROJECT_EXPIRED);
      }
      return !blocked;
    }

    async function denial() {
      if (!current()) return PREPARATION_UNVERIFIED;
      if (offlineForm && !await preparedWork.canUse(offlineForm, offlineForm.key).catch(() => false)) {
        return expired() ? PROJECT_EXPIRED : "The prepared project choices are no longer available on this device. " +
          "Your entries were not saved.";
      }
      return "";
    }

    function block(message) {
      if (blocked) return;
      const focused = entry.contains(document.activeElement);
      clearTimeout(expiryTimer);
      dismissDiscard();
      discard.disabled = true;
      save.disabled = true;
      print.disabled = true;
      photo.render(saved, true);
      fieldLabels?.stop();
      showStatus(entry.hidden ? message : message + " Copy any unsaved details before closing this form.", "warning");
      blocked = true;
      if (focused) {
        status.tabIndex = -1;
        status.focus();
      }
    }

    function watchExpiry() {
      clearTimeout(expiryTimer);
      const remaining = offlineUntil - now();
      if (remaining > 0) {
        expiryTimer = setTimeout(watchExpiry, Math.min(remaining, 2147483647));
      } else {
        block(PROJECT_EXPIRED);
      }
    }

    function showSaved(record) {
      // A discarded copy may still have had a print read in progress.
      if (!saved) print.disabled = false;
      saved = record;
      discard.hidden = false;
      print.hidden = false;
      photo.render(saved, busy);
      save.disabled = false;
      showStatus(`Saved on this device ${labTime(record.savedAt, labZone)}. ${NOT_RECEIVED}`);
    }

    async function updateSaved(id, record) {
      const result = await replace(scope, id, saved, record, current);
      if (result === "ok") notify(scope);
      if (!current()) return false;
      if (result === REVOKED) block(PREPARATION_REVOKED);
      if (result === "conflict") showStatus(CHANGED_ELSEWHERE, "warning");
      return result === "ok";
    }

    async function onSave() {
      if (busy || save.disabled) return;
      fieldLabels?.refresh();
      const draft = read();
      const invalid = validate(draft);
      if (invalid) {
        showStatus(REVIEW_FIELDS, "warning");
        (invalid.tomselect?.focus_node || invalid).focus();
        return;
      }
      if (!delivery.value) {
        showStatus(NO_IDENTIFIER + " Your entries were not saved.", "warning");
        return;
      }
      const capturedEdits = edits;
      const snapshot = JSON.stringify(draft);
      busy = true;
      dismissDiscard();
      discard.disabled = true;
      showStatus("Saving on this device…");
      photo.render(saved, true);
      try {
        const image = await photo.prepare(saved);
        if (image.error) {
          if (current()) showStatus(image.error, "warning");
          return;
        }
        const denied = await denial();
        // A lab switch can itself cause the prepared project check to fail.
        if (!current()) return;
        if (denied) {
          block(denied);
          return;
        }
        const { fields, rows } = draft;
        fields.containers = rows.map(({ description, preservation, quantity, field_labels }) =>
          ({ description, preservation, quantity: Number(quantity), ...(field_labels ? { field_labels } : {}) }));
        const record = {
          scope, delivery_id: fields.delivery_id, projectId: root.dataset.projectId,
          project: { name: root.dataset.projectName, number: root.dataset.projectNumber || "" },
          preparedAt: Number(root.dataset.preparedAt), verifiedAt, labZone,
          signInKey: offlineForm?.windowKey || await preparedWork.signInKey(loginMarker),
          savedAt: new Date().toISOString(), version: version(), fields, labels: labels(fields), ...image,
        };
        if (await updateSaved(fields.delivery_id, record)) {
          const unchanged = capturedEdits === edits && snapshot === JSON.stringify(read());
          photo.saved();
          showSaved(record);
          if (unchanged) {
            entry.dispatchEvent(new Event("vr:form-saved", { bubbles: true }));
          } else {
            showStatus("The earlier entry was saved. You have newer changes in the form. Save again to keep them.", "warning");
            entry.dispatchEvent(new Event("change", { bubbles: true }));
          }
        }
      } catch {
        if (!current()) return;
        showStatus(photo.hasSelection() ? photos.SAVE_FAILED : STORAGE_UNAVAILABLE + " Your entries were not saved.", "warning");
      } finally {
        busy = false;
        discard.disabled = blocked;
        photo.render(saved, save.disabled);
      }
    }

    function setValue(control, value) {
      if (!control) return false;
      if (control.tomselect) {
        const values = Array.isArray(value) ? value : [value];
        const known = values.filter((item) => item === "" || control.tomselect.options[item]);
        control.tomselect.setValue(Array.isArray(value) ? known : known[0] ?? "", true);
        control.dispatchEvent(new Event("change", { bubbles: true }));
        return known.length === values.length;
      }
      if (control instanceof HTMLSelectElement && !Array.from(control.options).some((option) => option.value === value)) {
        return false;
      }
      control.value = value;
      const date = Array.from(entry.querySelectorAll("input[data-vr-date]"))
        .map((input) => input.vrDateField).find((item) => item?.hidden === control);
      if (date) date.input.value = date.display(value);
      control.dispatchEvent(new Event("change", { bubbles: true }));
      return true;
    }

    function setListOrOther(name, value) {
      const select = entry.elements.namedItem(name);
      if (!value || setValue(select, value)) return;
      setValue(select, OTHER);
      const other = entry.elements.namedItem(name + "_other");
      if (other) other.value = value;
    }

    function restore(record) {
      const { fields } = record;
      const missing = [];
      delivery.value = record.delivery_id;
      for (const name of ["client_sample_id", "sample_type", "collection_type", "matrix", "source_type", "time_zone",
        "collector_name", "collection_location"]) {
        if (!setValue(entry.elements.namedItem(name), fields[name] ?? "")) missing.push(name);
      }
      applyType();
      for (const name of ["collection_started_at", "collected_at"]) {
        if (fields[name]) setValue(entry.elements.namedItem(name), fields[name]);
      }
      if (!setValue(testsControl, fields.tests)) missing.push("tests");
      const add = root.querySelector("[data-formset-add]");
      const total = entry.elements.namedItem("containers-TOTAL_FORMS");
      while (Number(total.value) < fields.containers.length && add && !add.disabled && !add.hidden) add.click();
      fields.containers.forEach((container, index) => {
        setListOrOther(`containers-${index}-description`, container.description);
        setListOrOther(`containers-${index}-preservation`, container.preservation);
        setValue(entry.elements.namedItem(`containers-${index}-quantity`), String(container.quantity));
      });
      if (!intactLabels(fields) || (fields.use_field_labels && !fieldLabels)) {
        block("Cannot open the saved field labels here. Keep this copy and prepare the project again.");
        return;
      }
      if (fields.use_field_labels) fieldLabels.restore(fields);
      clocks.restore(fields);
      showSaved(record);
      if (missing.length) {
        showStatus(`${statusText.textContent} Some saved choices are no longer in this prepared list. ` +
          "Check the highlighted entries before saving again.", "warning");
        missing.forEach((name) => setError(entry.elements.namedItem(name), "The saved choice is not in this list."));
      }
    }

    save.hidden = false;
    photo.render(saved, false);
    // Check before validation or opening a discard prompt, as well as during storage access.
    entry.addEventListener("click", (event) => {
      if (event.target.closest(".vr-form-actions button") && !current()) event.stopPropagation();
    }, true);
    save.addEventListener("click", onSave);
    const dismissDiscard = confirmDiscard(discard, async () => {
      if (!saved || busy || !current()) return;
      busy = true;
      try {
        if (!await updateSaved(saved.delivery_id, undefined)) return;
        saved = null;
        // A newly selected photo belongs to the open form, like the typed observations.
        photo.render(null, false);
        print.hidden = true;
        discard.hidden = true;
        // A later save is a new collection on this device.
        delivery.value = newDeliveryId();
        showStatus("Saved collection discarded from this device. The entries in this form are not saved.", "warning");
        save.focus();
      } catch {
        if (current()) showStatus(STORAGE_UNAVAILABLE + " The saved collection was kept.", "warning");
      } finally {
        busy = false;
      }
    });
    applyType();
    watchExpiry();
    // The offline shell already closes its own forms on an identity change.
    if (!offlineForm) document.addEventListener("vr:field-identity-changed", current);
    if (!current()) return;
    if (offlineForm?.savedId) {
      // A blank editor would accept edits that the pending read then replaces.
      entry.hidden = true;
      if (save.disabled) return;
      save.disabled = true;
      showStatus("Opening saved collection…");
      readSaved(scope, offlineForm.savedId).then(async (record) => {
        if (!current()) return;
        if (!record || record === REVOKED || record.signInKey !== offlineForm.windowKey ||
            record.verifiedAt !== verifiedAt || record.projectId !== root.dataset.projectId) {
          block("This saved collection is no longer available on this device.");
          return;
        }
        const denied = await denial();
        if (!current()) return;
        if (denied) {
          block(denied);
          return;
        }
        restore(record);
        // The hidden form fires change events as it fills in the saved choices.
        entry.dispatchEvent(new Event("vr:form-saved", { bubbles: true }));
        entry.hidden = false;
      }).catch(() => {
        if (current()) block(STORAGE_UNAVAILABLE);
      });
    }
  }

  // ------------------------------------------------------------------ preparation

  // A late project list belongs to the sign-in that requested it. Connected
  // searches still work when the offline grant alone has expired.
  const projects = document.querySelector("[data-field-projects]");
  const projectSignIn = projects?.dataset.signIn;

  function currentProjects(event) {
    if (!projectSignIn || (projects.isConnected && window.vrFieldIdentity?.sameSignIn(projectSignIn))) return true;
    event?.preventDefault();
    event?.stopPropagation();
    if (projects.isConnected) {
      const focused = projects.contains(document.activeElement);
      projects.remove();
      const notice = document.getElementById("field-projects-closed");
      notice.hidden = false;
      // The Columns dialog can no longer return focus to its opener.
      const columns = document.querySelector("#vr-columns-dialog[aria-modal=true]");
      if (columns) {
        columns.addEventListener("hidden.bs.modal", () => notice.focus(), { once: true });
      } else if (focused) {
        notice.focus();
      }
    }
    return false;
  }

  if (projectSignIn) {
    // The action can arrive before the browser reports a cookie change.
    projects.addEventListener("contextmenu", (event) => {
      if (event.target.closest?.("a[href]")) currentProjects(event);
    }, true);
    for (const type of ["click", "auxclick", "submit"]) {
      projects.addEventListener(type, currentProjects, true);
    }
    document.addEventListener("vr:field-identity-changed", () => currentProjects());
    currentProjects();
  }

  function preparation(root) {
    const panel = root.closest(".vr-table-card") || document;
    const { scope, verifiedAt } = root.dataset;
    const offlineUntil = Number(root.dataset.offlineUntil);
    const labZone = root.dataset.labZone || "";
    const elapsed = elapsedTimer();
    let serverBase = Number(root.dataset.serverNow);
    const now = () => serverBase + elapsed();
    const button = root.querySelector("[data-field-prepare-projects]");
    const status = root.querySelector("[data-field-project-preparation-status]");
    const rows = Array.from(panel.querySelectorAll("[data-field-project]"), (row) => ({
      id: row.dataset.projectId, box: row.querySelector("input[name=field_projects]"),
      link: row.querySelector("a.vr-row-link"), ready: row.querySelector("[data-field-project-ready]"),
    }));
    const bound = window.vrFieldIdentity?.matches(scope, verifiedAt) && window.vrFieldIdentity.current();
    const preparedAt = new Map();
    let blocked = bound ? "" : PREPARATION_UNVERIFIED;
    let pending = "";
    let result = "";
    let expiryTimer;

    function render() {
      const offline = !navigator.onLine;
      const locked = Boolean(blocked || pending || offline);
      rows.forEach((row) => {
        if (row.box) row.box.disabled = locked;
        const at = preparedAt.get(row.id);
        row.ready.hidden = !at || Boolean(blocked);
        row.ready.textContent = at ? `Ready offline · Choices prepared ${labTime(at, labZone)}` : "";
      });
      button.disabled = locked || !rows.some((row) => row.box?.checked);
      const count = blocked ? 0 : rows.filter((row) => preparedAt.has(row.id)).length;
      const ready = count ? `${count} ${count === 1 ? "project" : "projects"} ready offline.` : "";
      const hint = offline ? "Reconnect to prepare projects." : count || result ? "" :
        "Select the projects you may sample before leaving coverage.";
      const text = blocked || pending || [ready, result, hint].filter(Boolean).join(" ");
      if (status.textContent !== text) status.textContent = text;
    }

    function stop(message) {
      if (blocked === PREPARATION_REVOKED) return;
      blocked = message;
      clearTimeout(expiryTimer);
      render();
    }

    function watchExpiry() {
      clearTimeout(expiryTimer);
      if (blocked) return;
      const remaining = offlineUntil - now();
      if (remaining > 0) expiryTimer = setTimeout(watchExpiry, Math.min(remaining, 2147483647));
      else stop(PREPARATION_EXPIRED);
    }

    async function prepare(row) {
      let response;
      const started = performance.now();
      try {
        response = await fetch(row.link.href, {
          credentials: "same-origin", redirect: "manual", cache: "no-store",
          headers: { [SCOPE_HEADER]: scope }, signal: AbortSignal.timeout(CONNECTION_TIMEOUT),
        });
      } catch {
        return false;
      }
      const state = response.headers.get(STATE_HEADER);
      if (response.type === "opaqueredirect" || response.status === 401 || response.status === 403) {
        await denyAccess(scope, state === REVOKED ? REVOKED : UNVERIFIED);
        stop(state === REVOKED ? PREPARATION_REVOKED : PREPARATION_UNVERIFIED);
        return false;
      }
      if (response.status === 409) {
        stop(PREPARATION_EXPIRED);
        return false;
      }
      if (response.status === 404) {
        result = PROJECT_UNAVAILABLE;
        return false;
      }
      if (response.status !== 200) return false;
      const html = await response.text().catch(() => "");
      const start = new DOMParser().parseFromString(html, "text/html").querySelector("[data-field-new-collection]");
      const entry = start?.querySelector("form");
      if (!entry || start.dataset.projectId !== row.id) return false;
      if (start.dataset.scope !== scope || start.dataset.verifiedAt !== verifiedAt ||
          Number(start.dataset.offlineUntil) !== offlineUntil) {
        stop(PREPARATION_UNVERIFIED);
        return false;
      }
      const loadedAt = Number(start.dataset.preparedAt);
      serverBase = Math.max(serverBase, loadedAt + Math.ceil(performance.now() - started) - elapsed());
      watchExpiry();
      if (blocked || !Number.isSafeInteger(loadedAt)) return false;
      // Keep only the project's choices and an unbound local form. No CSRF token, cancel link or
      // page navigation is stored, and the shell opens the form in a page that cannot submit it.
      entry.querySelector("[name=csrfmiddlewaretoken]")?.remove();
      entry.setAttribute("method", "dialog");
      entry.removeAttribute("action");
      entry.querySelector(".vr-form-actions a")?.remove();
      if (!await window.vrFieldLaunchReady) {
        result = LAUNCH_UNAVAILABLE;
        return false;
      }
      const stored = await preparedWork.remember({
        scope, verifiedAt, submission_id: PROJECT_PREFIX + row.id, sample_id: NEW_COLLECTION,
        revision: String(loadedAt), loadedAt, sample: start.dataset.projectName,
        shipment: start.dataset.projectNumber || "", delivery_id: "", url: row.link.pathname, html: start.outerHTML,
      }, now(), offlineUntil, bound.loginMarker).catch(() => false);
      if (stored && !blocked) preparedAt.set(row.id, loadedAt);
      return Boolean(stored);
    }

    button.addEventListener("click", async () => {
      watchExpiry();
      if (blocked || pending || !navigator.onLine) return;
      const selected = rows.filter((row) => row.box?.checked);
      pending = "Preparing selected projects…";
      result = "";
      render();
      let failed = 0;
      try {
        for (const row of selected) {
          if (!currentProjects()) break;
          if (blocked || !navigator.onLine) {
            failed++;
            continue;
          }
          if (!await prepare(row)) failed++;
        }
      } finally {
        pending = "";
        if (failed && !blocked && !result) result = PREPARE_FAILED;
        render();
      }
    });

    root.hidden = false;
    panel.querySelectorAll("[data-field-project-selection]").forEach((element) => { element.hidden = false; });
    document.addEventListener("change", (event) => {
      if (event.target.name === "field_projects" || event.target.matches?.("[data-vr-select-all]")) render();
    });
    document.addEventListener("vr:field-access-denied", (event) => {
      if (event.detail.scope === scope) {
        stop(event.detail.state === REVOKED ? PREPARATION_REVOKED : PREPARATION_UNVERIFIED);
      }
    });
    document.addEventListener("vr:field-identity-changed", () => {
      if (bound && (!window.vrFieldIdentity.matches(scope, verifiedAt) ||
          !window.vrFieldIdentity.sameSignIn(bound.loginMarker))) stop(PREPARATION_UNVERIFIED);
    });
    window.addEventListener("online", render);
    window.addEventListener("offline", render);
    watchExpiry();
    render();
    if (bound) {
      preparedWork.projects(bound).then(({ projects }) => {
        for (const { projectId, preparedAt: at } of projects) preparedAt.set(projectId, at);
        render();
      }, () => {});
    }
  }

  // ------------------------------------------------------------------ recovery while connected

  function fact(label, value) {
    const item = document.createElement("div");
    item.className = "vr-fact";
    const term = document.createElement("dt");
    const description = document.createElement("dd");
    term.textContent = label;
    if (value instanceof Node) description.append(value);
    else description.textContent = value || "Not stated";
    item.append(term, description);
    return item;
  }

  function lines(values) {
    const items = document.createElement("ul");
    items.className = "list-unstyled mb-0";
    for (const value of values) {
      const item = document.createElement("li");
      item.textContent = value;
      items.append(item);
    }
    return items;
  }

  function details(record, labZone) {
    const { fields, labels: names } = record;
    const zone = record.labZone || labZone;
    const box = document.createElement("details");
    box.className = "w-100";
    const summary = document.createElement("summary");
    summary.textContent = "View saved details";
    const facts = document.createElement("dl");
    facts.className = "vr-facts";
    const time = (name) => fields[name] ?
      `${fields[name].replace("T", " ")}${fields[name + "_occurrence"] ? " (" + occurrenceOffset(fields, name) + ")" : ""}` : "";
    facts.append(
      fact("Project", [record.project.name, record.project.number].filter(Boolean).join(" · ")),
      fact("Choices prepared", labTime(record.preparedAt, zone)),
      fact("Saved on this device", labTime(record.savedAt, zone)),
      fact("Your sample ID", fields.client_sample_id),
      fact("Field designation", names.sample_type),
      fact("Matrix", names.matrix),
      fact("Sample source", names.source_type),
      fact("Collection type", names.collection_type),
      fact("Collection time zone", fields.time_zone),
      ...(fields.collection_type === "composite" ? [fact("Collection started at", time("collection_started_at"))] : []),
      fact("Collected at", time("collected_at")),
      fact("Collector", fields.collector_name),
      fact("Collection location", fields.collection_location),
      fact("Collection photo", photos.describe(record)),
      fact("Intended tests", lines(names.tests)),
      fact("Containers", lines(fields.containers.map((container) =>
        `${container.quantity} × ${container.description} · ${container.preservation || "Preservative not stated"}` +
        (Array.isArray(container.field_labels) ? " · " + container.field_labels.join(", ") : "")))),
    );
    facts.querySelectorAll(".vr-fact").forEach((item) => {
      if (item.querySelector("ul")) item.classList.add("vr-fact-wide");
    });
    box.append(summary, facts);
    return box;
  }

  function printButton(current, fail, denial) {
    const button = window.vrUi.button("Print saved copy", "secondary", true);
    button.dataset.fieldNewPrint = "";
    button.addEventListener("click", async () => {
      const record = current();
      if (!record || button.disabled) return;
      button.disabled = true;
      try {
        const denied = await denial();
        if (denied) return fail(denied);
        const copy = await readSaved(record.scope, record.delivery_id);
        if (!button.isConnected || button.closest("[inert]")) return;
        if (copy === REVOKED) return fail(PREPARATION_REVOKED);
        if (copy?.version !== record.version || current()?.version !== record.version) return fail(CHANGED_ELSEWHERE);
        const sheet = document.createElement("article");
        sheet.className = "d-none d-print-block";
        sheet.dataset.fieldPrintSheet = "";
        const heading = document.createElement("h1");
        heading.className = "vr-page-title";
        heading.textContent = "Saved new field collection";
        const notice = document.createElement("p");
        notice.textContent = "Local copy. Delivery to the laboratory is unconfirmed.";
        sheet.append(heading, notice, details(copy, copy.labZone).querySelector("dl"));
        printSheet(sheet, () => button.focus());
      } catch {
        fail("Could not print this saved collection. The saved copy was kept.");
      } finally {
        if (button.isConnected && current()) button.disabled = false;
      }
    });
    return button;
  }

  // The saved entry as the Start new collection form would post it, with the device's send time.
  function sendBody(record, csrf) {
    const body = new URLSearchParams();
    const { fields } = record;
    body.set("csrfmiddlewaretoken", csrf);
    body.set("project", record.projectId);
    for (const [name, value] of Object.entries(fields)) {
      if (name !== "tests" && name !== "containers") body.set(name, value);
    }
    fields.tests.forEach((id) => body.append("tests", id));
    body.set("containers-TOTAL_FORMS", String(fields.containers.length));
    body.set("containers-INITIAL_FORMS", "0");
    fields.containers.forEach((container, index) => {
      body.set(`containers-${index}-description`, container.description);
      body.set(`containers-${index}-preservation`, container.preservation || "");
      body.set(`containers-${index}-quantity`, String(container.quantity));
      container.field_labels?.forEach((code) => body.append("field_labels", code));
    });
    const sentAt = new Date();
    body.set("device_sent_at", sentAt.toISOString());
    body.set("device_utc_offset_minutes", String(-sentAt.getTimezoneOffset()));
    return photos.attach(body, record);
  }

  function recovery(root) {
    const { scope, sendUrl } = root.dataset;
    const labZone = root.dataset.labZone || "";
    const status = root.querySelector("[data-field-new-recovery-status]");
    const list = root.querySelector("[data-field-new-recovery-list]");
    const sentList = root.querySelector("[data-field-new-sent-list]");
    const refusalTemplate = root.querySelector("template[data-field-new-refusal]");
    const csrf = root.querySelector("[name=csrfmiddlewaretoken]").value;
    const signIn = root.dataset.signIn;
    let request = 0;
    let denied = "";
    let sending = false;
    let checkingPrint = false;
    root.hidden = false;

    function show(message, rows = []) {
      const focused = list.contains(document.activeElement) || (denied && sentList.contains(document.activeElement));
      list.replaceChildren(...rows);
      list.hidden = !rows.length;
      status.textContent = message;
      if (focused) status.focus();
    }

    function deny(message) {
      clearTimeout(fallback);
      ++request;
      if (!denied || message === PREPARATION_REVOKED) denied = message;
      show(denied);
      sentList.replaceChildren();
      sentList.hidden = true;
      if (document.activeElement === status) status.scrollIntoView({ block: "center" });
    }

    // A switch changes the login marker even when both labs have registered
    // this browser. Recovery can still run after the offline grant expires.
    function current() {
      if (!denied && !window.vrFieldIdentity?.sameSignIn(signIn)) deny(PREPARATION_UNVERIFIED);
      return !denied;
    }

    // Another tab can switch labs before the browser reports the cookie change.
    // Check both saved entries and links to submissions already sent from this page.
    function guardAction(event) {
      if (current()) return;
      event.preventDefault();
      event.stopPropagation();
    }
    for (const type of ["click", "auxclick", "contextmenu"]) {
      list.addEventListener(type, guardAction, true);
      sentList.addEventListener(type, guardAction, true);
    }

    function refusal(record) {
      const notice = refusalTemplate.content.firstElementChild.cloneNode(true);
      const text = notice.querySelector("[data-vr-notice-text]");
      const { error, problems = [], submission, url } = record.refusal;
      text.append(error || SEND_FAILED);
      if (submission && url) {
        const link = document.createElement("a");
        link.href = url;
        link.textContent = `Open ${submission}`;
        text.append(" ", link);
      }
      const reasons = notice.querySelector("[data-field-new-refusal-problems]");
      for (const problem of problems) {
        const reason = document.createElement("li");
        reason.textContent = [problem.label, problem.messages.join(" ")].filter(Boolean).join(": ");
        reasons.append(reason);
      }
      reasons.hidden = !problems.length;
      return notice;
    }

    // One saved entry goes to the laboratory. The copy stays until the laboratory confirms it.
    async function send(record, button) {
      if (sending || !current() || !navigator.onLine) return;
      if (!intactLabels(record.fields)) {
        status.textContent = "Cannot read the saved field labels. Keep this collection and contact intake.";
        return;
      }
      if (photos.stored(record) === false) {
        status.textContent = photos.UNREADABLE;
        return;
      }
      sending = true;
      list.querySelectorAll("[data-field-new-send]").forEach((item) => { item.disabled = true; });
      const label = `${record.fields.client_sample_id} · ${record.project.name}`;
      status.textContent = `Sending ${label} to the laboratory…`;
      let outcome = SEND_UNCONFIRMED;
      try {
        // Claim this copy so an edit in another tab is not lost behind the send.
        const attempt = { ...record, sendAttemptedAt: new Date().toISOString(), version: version() };
        const claim = await replace(scope, record.delivery_id, record, attempt, current);
        if (claim === REVOKED) {
          deny(PREPARATION_REVOKED);
          return;
        }
        if (!current()) return;
        if (claim !== "ok") {
          outcome = CHANGED_ELSEWHERE;
          return;
        }
        let response;
        let result = null;
        try {
          response = await fetch(sendUrl, {
            method: "POST", body: sendBody(attempt, csrf), credentials: "same-origin", redirect: "manual",
            cache: "no-store", signal: AbortSignal.timeout(attempt.photo ? PHOTO_DELIVERY_TIMEOUT : CONNECTION_TIMEOUT),
            headers: { "X-CSRFToken": csrf, [SCOPE_HEADER]: scope },
          });
          result = await response.json().catch(() => null);
        } catch {
          return;
        }
        const state = response.headers.get(STATE_HEADER) || result?.state;
        if (response.type === "opaqueredirect" || response.status === 401 || response.status === 403) {
          await denyAccess(scope, state === REVOKED ? REVOKED : UNVERIFIED);
          return;
        }
        if (response.ok && result?.submission && response.headers.get(RECORDED_HEADER) === attempt.delivery_id) {
          const removed = await replace(scope, record.delivery_id, attempt, undefined);
          if (removed === "ok") notify(scope);
          if (!current()) return;
          const message = `${label} was sent to the laboratory as ${result.submission}.`;
          // The status line says it once; the list keeps a link to each record sent from here.
          const item = document.createElement("li");
          item.className = "mb-2";
          const link = document.createElement("a");
          link.href = result.url;
          link.textContent = `Open ${result.submission}`;
          item.append(`${label} · `, link);
          sentList.append(item);
          sentList.hidden = false;
          outcome = removed === "ok" ? message :
            `${message} The saved copy on this device changed in another tab and was kept.`;
          return;
        }
        if ([404, 409, 422].includes(response.status) && result?.error) {
          const kept = { ...attempt, version: version(), refusal: {
            state: result.state, error: SERVER_TEXT.has(result.state) ? result.error : SEND_FAILED,
            problems: Array.isArray(result.problems) ? result.problems : [],
            submission: result.submission || "", url: result.url || "", at: new Date().toISOString(),
          } };
          await replace(scope, record.delivery_id, attempt, kept);
          outcome = result.state === "delivery-conflict" ? `${label}: ${SEND_CONFLICT}` :
            result.state === "delivery-identifier-used" ? `${label}: ${SEND_IDENTIFIER_USED}` :
            `${label} was not sent. ${SEND_FAILED}`;
          return;
        }
      } catch {
        outcome = STORAGE_UNAVAILABLE + " The saved collection was kept.";
      } finally {
        sending = false;
        if (denied) show(denied);
        else await refresh(outcome);
        if (!denied && button?.isConnected) button.focus();
      }
    }

    function item(record) {
      const row = document.createElement("li");
      row.className = "d-flex flex-column align-items-start gap-2 mb-3";
      row.dataset.fieldNewRecovery = record.delivery_id;
      const label = `${record.fields.client_sample_id} · ${record.project.name}`;
      const heading = document.createElement("p");
      heading.className = "mb-0";
      heading.textContent = `${label} — Saved on this device · Not sent to the laboratory`;
      const actions = document.createElement("div");
      actions.className = "d-flex flex-wrap gap-2";
      const submit = window.vrUi.button("Send to the laboratory", "primary", true);
      submit.dataset.fieldNewSend = "";
      submit.setAttribute("aria-label", "Send to the laboratory: " + label);
      submit.disabled = sending;
      submit.addEventListener("click", () => send(record, submit));
      const remove = window.vrUi.button("Discard saved collection", "destructive", true);
      remove.setAttribute("aria-label", "Discard saved collection for " + label);
      confirmDiscard(remove, async () => {
        remove.disabled = true;
        try {
          const result = await replace(scope, record.delivery_id, record, undefined, current);
          if (result === "ok") notify(scope);
          await refresh(result === "ok" ? "Saved collection discarded from this device." : CHANGED_ELSEWHERE);
        } catch {
          if (!current()) return;
          status.textContent = STORAGE_UNAVAILABLE + " The saved collection was kept.";
          remove.disabled = false;
        }
      });
      const print = printButton(() => current() && record, (message) => { status.textContent = denied || message; }, async () => {
        // This check also announces confirmation to all panels. Keep the print
        // button and its focus target attached until we compare the saved version.
        checkingPrint = true;
        try {
          const check = await readRegistration(root, csrf, [], AbortSignal.timeout(CONNECTION_TIMEOUT));
          return check === REVOKED ? PREPARATION_REVOKED : check === UNVERIFIED ? RECONNECT : "";
        } finally {
          checkingPrint = false;
        }
      });
      print.setAttribute("aria-label", "Print saved copy for " + label);
      actions.append(submit, print, remove);
      row.append(heading, ...(record.refusal ? [refusal(record)] : []), details(record, labZone), actions);
      return row;
    }

    async function render(outcome = "") {
      const run = ++request;
      let rows;
      try {
        rows = await readAll(scope);
      } catch {
        if (run === request) show(STORAGE_UNAVAILABLE);
        return;
      }
      if (run !== request || !current()) return;
      if (rows === REVOKED) {
        deny(PREPARATION_REVOKED);
        return;
      }
      rows.sort((a, b) => a.savedAt.localeCompare(b.savedAt));
      const summary = rows.length ?
        `${rows.length} new ${rows.length === 1 ? "collection is" : "collections are"} saved on this browser. ` +
        `The laboratory has not received ${rows.length === 1 ? "it" : "them"}.` :
        "No new collections are saved on this browser.";
      show([outcome, summary].filter(Boolean).join(" "), rows.map(item));
    }

    // Saved entries are shown once the laboratory confirms this registration. Only the
    // registration scope goes to the laboratory for that check, never the entries. Where the
    // saved planned collections panel already checks this registration, reuse its check, and
    // check here too if that check has not confirmed the registration in time.
    const sharedCheck = Array.from(document.querySelectorAll("[data-field-recovery]"))
      .some((panel) => panel.dataset.scope === scope);
    let ownCheck = !sharedCheck;
    let fallback;
    let confirmed = false;

    async function refresh(outcome = "") {
      if (!current()) return;
      if (!navigator.onLine) {
        confirmed = false;
        ++request;
        show("Reconnect to review and send new collections saved on this browser.");
        return;
      }
      if (confirmed) {
        await render(outcome);
        return;
      }
      if (!ownCheck) {
        show("Checking saved new collections…");
        clearTimeout(fallback);
        fallback = setTimeout(() => {
          ownCheck = true;
          refresh();
        }, CONNECTION_TIMEOUT + 1000);
        return;
      }
      const run = ++request;
      let check;
      try {
        check = await readRegistration(root, csrf, [], AbortSignal.timeout(CONNECTION_TIMEOUT));
      } catch {
        if (run === request) show("Could not check saved new collections. Check your connection and try again.");
        return;
      }
      if (run !== request) return;
      if (check === REVOKED || check === UNVERIFIED) return;
      confirmed = true;
      await render(outcome);
    }

    document.addEventListener("vr:field-registration-confirmed", (event) => {
      if (event.detail?.scope === scope && !denied && !checkingPrint && navigator.onLine) {
        clearTimeout(fallback);
        confirmed = true;
        render();
      }
    });
    document.addEventListener("vr:field-identity-changed", current);
    document.addEventListener("vr:field-access-denied", (event) => {
      if (event.detail.scope === scope) deny(event.detail.state === REVOKED ? PREPARATION_REVOKED : RECONNECT);
    });
    document.addEventListener("vr:field-drafts-changed", (event) => {
      if (event.detail?.scope === scope && !sending) refresh();
    });
    window.addEventListener("online", () => refresh());
    window.addEventListener("offline", () => refresh());
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden && !sending) refresh();
    });
    window.addEventListener("pageshow", (event) => {
      if (event.persisted) refresh();
    });
    refresh();
  }

  return { form, preparation, recovery, list, labTime };
};
