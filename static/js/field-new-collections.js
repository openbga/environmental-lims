// Unplanned collections started on a registered browser, with or without a connection.
// The prepared project choices and the sampler's entries stay in this browser. No request in
// this file carries the entries: the laboratory receives nothing until a later delivery step.
window.vrNewCollections = function (field) {
  "use strict";

  const {
    preparedWork, accessNewCollections, collectionClocks, localSaveError, commitDates, confirmDiscard,
    readRegistration, denyAccess, occurrenceOffset, elapsedTimer, REVOKED, UNVERIFIED, STORAGE_UNAVAILABLE,
    RECONNECT, CONNECTION_TIMEOUT, SCOPE_HEADER, STATE_HEADER, PREPARATION_EXPIRED, PREPARATION_UNVERIFIED,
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

  const notify = (scope) => preparedWork.notify({ scope, state: "drafts-changed" });
  const version = () => crypto.getRandomValues(new Uint32Array(4)).join("-");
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
  function replace(scope, deliveryId, before, after) {
    return accessNewCollections(scope, "readwrite", (collections, done) => {
      const request = collections.get([scope, deliveryId]);
      request.onsuccess = () => {
        if (request.result?.version !== before?.version) {
          done("conflict");
        } else {
          if (after) collections.put(after);
          else collections.delete([scope, deliveryId]);
          done("ok");
        }
      };
    });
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
    const elapsed = elapsedTimer();
    const identity = window.vrFieldIdentity?.current();
    const loginMarker = offlineForm?.loginMarker ||
      (window.vrFieldIdentity?.matches(scope, verifiedAt) ? identity.loginMarker : "");
    const setters = new Map();
    let saved = null;
    let busy = false;
    let expiryTimer;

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
    if (!delivery.value && crypto.randomUUID) delivery.value = crypto.randomUUID();
    const clocks = collectionClocks(root, entry);

    function showStatus(message, tone = "info") {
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
        // An untouched row has only its default quantity: the formset ignores it.
        if (!description && !preservation) continue;
        rows.push({ index, description, preservation, quantity: String(data.get(prefix + "quantity") ?? "").trim() });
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
      return { fields, rows: containerRows(data) };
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

    // The same sign-in and registration may still start work, and offline the prepared copy is current.
    async function denial() {
      if (!window.vrFieldIdentity?.matches(scope, verifiedAt) || !window.vrFieldIdentity.sameSignIn(loginMarker)) {
        return PREPARATION_UNVERIFIED;
      }
      if (expired()) return PROJECT_EXPIRED;
      if (offlineForm && !await preparedWork.canUse(offlineForm, offlineForm.key).catch(() => false)) {
        return expired() ? PROJECT_EXPIRED : "The prepared project choices are no longer available on this device. " +
          "Your entries were not saved.";
      }
      return "";
    }

    function block(message) {
      clearTimeout(expiryTimer);
      save.disabled = true;
      showStatus(message + (saved ? " The saved copy stays on this device." : " Copy any unsaved details."), "warning");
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
      saved = record;
      discard.hidden = false;
      save.disabled = false;
      showStatus(`Saved on this device ${new Date(record.savedAt).toLocaleString()}. ${NOT_RECEIVED}`);
    }

    async function onSave() {
      if (busy || save.disabled) return;
      const current = read();
      const invalid = validate(current);
      if (invalid) {
        showStatus(REVIEW_FIELDS, "warning");
        (invalid.tomselect?.focus_node || invalid).focus();
        return;
      }
      busy = true;
      try {
        const denied = await denial();
        if (denied) {
          block(denied);
          return;
        }
        const { fields, rows } = current;
        fields.containers = rows.map(({ description, preservation, quantity }) =>
          ({ description, preservation, quantity: Number(quantity) }));
        const record = {
          scope, delivery_id: fields.delivery_id, projectId: root.dataset.projectId,
          project: { name: root.dataset.projectName, number: root.dataset.projectNumber || "" },
          preparedAt: Number(root.dataset.preparedAt), verifiedAt,
          signInKey: offlineForm?.windowKey || await preparedWork.signInKey(loginMarker),
          savedAt: new Date().toISOString(), version: version(), fields, labels: labels(fields),
        };
        const result = await replace(scope, fields.delivery_id, saved, record);
        if (result === REVOKED) {
          block(PREPARATION_REVOKED);
        } else if (result === "conflict") {
          showStatus(CHANGED_ELSEWHERE, "warning");
        } else {
          showSaved(record);
          entry.dispatchEvent(new Event("vr:form-saved", { bubbles: true }));
          notify(scope);
        }
      } catch {
        showStatus(STORAGE_UNAVAILABLE + " Your entries were not saved.", "warning");
      } finally {
        busy = false;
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
      clocks.restore(fields);
      showSaved(record);
      if (missing.length) {
        showStatus(`${statusText.textContent} Some saved choices are no longer in this prepared list. ` +
          "Check the highlighted entries before saving again.", "warning");
        missing.forEach((name) => setError(entry.elements.namedItem(name), "The saved choice is not in this list."));
      }
    }

    save.hidden = false;
    save.addEventListener("click", onSave);
    confirmDiscard(discard, async () => {
      if (!saved || busy) return;
      busy = true;
      try {
        const result = await replace(scope, saved.delivery_id, saved, undefined);
        if (result === "conflict") {
          showStatus(CHANGED_ELSEWHERE, "warning");
          return;
        }
        saved = null;
        discard.hidden = true;
        // A later save is a new collection on this device.
        delivery.value = crypto.randomUUID();
        showStatus("Saved collection discarded from this device. The entries in this form are not saved.", "warning");
        save.focus();
        notify(scope);
      } catch {
        showStatus(STORAGE_UNAVAILABLE + " The saved collection was kept.", "warning");
      } finally {
        busy = false;
      }
    });
    applyType();
    watchExpiry();
    if (!loginMarker) block(PREPARATION_UNVERIFIED);
    if (offlineForm?.savedId) {
      readSaved(scope, offlineForm.savedId).then((record) => {
        if (record && record !== REVOKED && record.signInKey === offlineForm.windowKey &&
            record.projectId === root.dataset.projectId) {
          restore(record);
        } else {
          block("This saved collection is no longer available on this device.");
        }
      }, () => block(STORAGE_UNAVAILABLE));
    }
  }

  // ------------------------------------------------------------------ preparation

  function preparation(root) {
    const panel = root.closest(".vr-table-card") || document;
    const { scope, verifiedAt } = root.dataset;
    const offlineUntil = Number(root.dataset.offlineUntil);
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
        row.ready.textContent = at ? `Ready offline · Choices prepared ${new Date(at).toLocaleString()}` : "";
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

  function details(record) {
    const { fields, labels: names } = record;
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
      fact("Choices prepared", new Date(record.preparedAt).toLocaleString()),
      fact("Saved on this device", new Date(record.savedAt).toLocaleString()),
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
      fact("Intended tests", lines(names.tests)),
      fact("Containers", lines(fields.containers.map((container) =>
        `${container.quantity} × ${container.description} · ${container.preservation || "Preservative not stated"}`))),
    );
    facts.querySelectorAll(".vr-fact").forEach((item) => {
      if (item.querySelector("ul")) item.classList.add("vr-fact-wide");
    });
    box.append(summary, facts);
    return box;
  }

  function recovery(root) {
    const { scope } = root.dataset;
    const status = root.querySelector("[data-field-new-recovery-status]");
    const list = root.querySelector("[data-field-new-recovery-list]");
    const csrf = root.querySelector("[name=csrfmiddlewaretoken]").value;
    let request = 0;
    let denied = "";
    root.hidden = false;

    function show(message, rows = []) {
      const focused = list.contains(document.activeElement);
      list.replaceChildren(...rows);
      list.hidden = !rows.length;
      status.textContent = message;
      if (focused) status.focus();
    }

    function item(record) {
      const row = document.createElement("li");
      row.className = "d-flex flex-column align-items-start gap-2 mb-3";
      row.dataset.fieldNewRecovery = record.delivery_id;
      const label = `${record.fields.client_sample_id} · ${record.project.name}`;
      const heading = document.createElement("p");
      heading.className = "mb-0";
      heading.textContent = `${label} — Saved on this device · Not sent to the laboratory`;
      const remove = window.vrUi.button("Discard saved collection", "destructive", true);
      remove.setAttribute("aria-label", "Discard saved collection for " + label);
      confirmDiscard(remove, async () => {
        remove.disabled = true;
        try {
          const result = await replace(scope, record.delivery_id, record, undefined);
          if (result === "ok") notify(scope);
          await refresh(result === "ok" ? "Saved collection discarded from this device." : CHANGED_ELSEWHERE);
        } catch {
          status.textContent = STORAGE_UNAVAILABLE + " The saved collection was kept.";
          remove.disabled = false;
        }
      });
      row.append(heading, details(record), remove);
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
      if (run !== request || denied) return;
      if (rows === REVOKED) {
        show(PREPARATION_REVOKED);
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
    // saved planned collections panel already checks this registration, reuse its check.
    const sharedCheck = Array.from(document.querySelectorAll("[data-field-recovery]"))
      .some((panel) => panel.dataset.scope === scope);
    let confirmed = false;

    async function refresh(outcome = "") {
      if (denied) return;
      if (!navigator.onLine) {
        confirmed = false;
        ++request;
        show("Reconnect to review new collections saved on this browser.");
        return;
      }
      if (confirmed) {
        await render(outcome);
        return;
      }
      if (sharedCheck) {
        show("Checking saved new collections…");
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
      if (check === REVOKED || check === UNVERIFIED) {
        denied = check === REVOKED ? PREPARATION_REVOKED : RECONNECT;
        show(denied);
        return;
      }
      confirmed = true;
      await render(outcome);
    }

    document.addEventListener("vr:field-registration-confirmed", (event) => {
      if (event.detail?.scope === scope && !denied && navigator.onLine) {
        confirmed = true;
        render();
      }
    });
    document.addEventListener("vr:field-access-denied", (event) => {
      if (event.detail.scope === scope) {
        denied = event.detail.state === REVOKED ? PREPARATION_REVOKED : RECONNECT;
        show(denied);
      }
    });
    document.addEventListener("vr:field-drafts-changed", (event) => {
      if (event.detail?.scope === scope) refresh();
    });
    window.addEventListener("online", () => refresh());
    window.addEventListener("offline", () => refresh());
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) refresh();
    });
    window.addEventListener("pageshow", (event) => {
      if (event.persisted) refresh();
    });
    refresh();
  }

  return { form, preparation, recovery, list };
};
