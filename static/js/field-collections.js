// An open field form can save its typed collection details on this browser. Django
// still owns eligibility, identity, validation and the acknowledgement of delivery.
(function () {
  "use strict";

  const DATABASE = "vr-field-collections";
  const KEY = ["scope", "submission_id", "sample_id"];
  const FIELDS = [
    "delivery_id", "expected_revision", "time_zone", "collection_started_at",
    "collection_started_at_occurrence", "collected_at", "collected_at_occurrence",
    "collector_name", "collection_location",
  ];
  const FIELD_LABELS = {
    time_zone: "Collection time zone",
    collection_started_at: "Collection started at",
    collection_started_at_occurrence: "Collection start occurrence",
    collected_at: "Collected at",
    collected_at_occurrence: "Collected time occurrence",
    collector_name: "Collector",
    collection_location: "Collection location",
  };
  const OPTIONAL_PRINT_FIELDS = ["collection_started_at", "collection_started_at_occurrence", "collected_at_occurrence"];
  const SCOPE_HEADER = "X-Field-Collection-Scope";
  const REVOKED = "registration-revoked";
  const UNVERIFIED = "registration-unverified";
  const STORAGE_UNAVAILABLE = "Browser storage is unavailable. Check that this browser allows site storage.";
  const RECONNECT = "Your browser registration could not be verified. Sign in again and check your connection.";
  const STALE = "The draft changed after this collection was saved.";
  const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
  const forms = new WeakMap();
  let connection;

  function database() {
    if (!connection) {
      connection = new Promise((resolve, reject) => {
        const request = indexedDB.open(DATABASE, 1);
        request.onupgradeneeded = () => {
          request.result.createObjectStore("drafts", { keyPath: KEY }).createIndex("scope", "scope");
          request.result.createObjectStore("revoked", { keyPath: "scope" });
        };
        request.onerror = () => reject(request.error);
        request.onblocked = () => reject(new Error("Browser storage is blocked."));
        request.onsuccess = () => {
          const db = request.result;
          db.onversionchange = () => {
            db.close();
            connection = null;
          };
          resolve(db);
        };
      }).catch((error) => {
        connection = null;
        throw error;
      });
    }
    return connection;
  }

  async function transaction(mode, operation) {
    const db = await database();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(["drafts", "revoked"], mode);
      let result;
      tx.oncomplete = () => resolve(result);
      tx.onabort = () => reject(tx.error);
      operation(tx.objectStore("drafts"), tx.objectStore("revoked"), (value) => { result = value; });
    });
  }

  function key(row) {
    return KEY.map((name) => row[name]);
  }

  function lookup(scope, entryKey) {
    return transaction("readonly", (drafts, revoked, done) => {
      const guard = revoked.get(scope);
      guard.onsuccess = () => {
        if (guard.result) {
          done(REVOKED);
          return;
        }
        const request = entryKey ? drafts.get(entryKey) : drafts.index("scope").getAll(scope);
        request.onsuccess = () => done(request.result);
      };
    });
  }

  function replace(entryKey, before, after) {
    // The version check and the write share one read/write transaction across tabs.
    return transaction("readwrite", (drafts, revoked, done) => {
      const guard = revoked.get(entryKey[0]);
      guard.onsuccess = () => {
        if (guard.result) {
          done(REVOKED);
          return;
        }
        const read = drafts.get(entryKey);
        read.onsuccess = () => {
          if (read.result?.version !== before?.version) {
            done("conflict");
            return;
          }
          if (after) {
            drafts.put(after);
          } else {
            drafts.delete(entryKey);
          }
          done("ok");
        };
      };
    });
  }

  function revoke(scope) {
    return transaction("readwrite", (drafts, revoked) => {
      revoked.put({ scope });
      const request = drafts.index("scope").openCursor(scope);
      request.onsuccess = () => {
        const cursor = request.result;
        if (cursor) {
          cursor.delete();
          cursor.continue();
        }
      };
    });
  }

  async function checkRegistration(root, csrf, entries, signal) {
    const { scope, collectionCheckUrl } = root.dataset;
    const response = await fetch(collectionCheckUrl, {
      method: "POST", credentials: "same-origin", redirect: "error", cache: "no-store", signal,
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf, [SCOPE_HEADER]: scope },
      body: JSON.stringify({ entries }),
    });
    if (response.status === 401 || response.status === 403) {
      const result = await response.json().catch(() => null);
      if (result?.state === REVOKED) {
        await revoke(scope);
        return REVOKED;
      }
      return UNVERIFIED;
    }
    const result = await response.json();
    if (!response.ok || result.scope !== scope) {
      throw new Error(RECONNECT);
    }
    return result.entries;
  }

  function collectionStatus(states, entry) {
    return states.find((state) => String(state.sample_id) === entry.sample_id &&
      String(state.submission_id) === entry.submission_id && state.delivery_id === entry.delivery_id);
  }

  function values(form) {
    const data = new FormData(form);
    const fields = {};
    for (const name of FIELDS) {
      if (data.has(name)) {
        fields[name] = data.get(name);
      }
    }
    return fields;
  }

  function sameFields(first, second) {
    return FIELDS.every((name) => first[name] === second[name]);
  }

  function commitDates(form) {
    form.querySelectorAll("input[data-vr-date]").forEach((input) => input.vrDateField?.commit());
  }

  function restore(form, fields) {
    for (const name of FIELDS) {
      if (!Object.hasOwn(fields, name)) {
        continue;
      }
      const field = form.elements.namedItem(name);
      const value = fields[name];
      if (name.endsWith("_occurrence")) {
        if (field instanceof RadioNodeList) {
          field.value = value;
        } else if (!field) {
          // An unbound Django form renders the clock-change choices after it has seen
          // the local time. Keep the saved choice for validation on the next send.
          const hidden = document.createElement("input");
          hidden.type = "hidden";
          hidden.name = name;
          hidden.value = value;
          form.append(hidden);
          const timeName = name.replace(/_occurrence$/, "");
          form.addEventListener("change", (event) => {
            if ((event.target.name === timeName || event.target.name === "time_zone") &&
                (form.elements.namedItem(timeName)?.value !== fields[timeName] ||
                 form.elements.namedItem("time_zone").value !== fields.time_zone)) {
              hidden.remove();
            }
          });
        }
      } else if (field) {
        if (field.tomselect) {
          field.tomselect.setValue(value, true);
          field.dispatchEvent(new Event("change", { bubbles: true }));
        } else {
          field.value = value;
          const date = Array.from(form.querySelectorAll("input[data-vr-date]"))
            .map((input) => input.vrDateField).find((control) => control?.hidden === field);
          if (date) {
            date.input.value = date.display(value);
          }
        }
      }
    }
  }

  function rowFor(entryKey, fields, attempted, identity, optionalFields) {
    const [scope, submission_id, sample_id] = entryKey;
    return {
      scope, submission_id, sample_id, fields, attempted, identity, optionalFields,
      delivery_id: fields.delivery_id,
      expected_revision: fields.expected_revision,
      version: crypto.getRandomValues(new Uint32Array(4)).join("-"),
    };
  }

  function occurrenceOffset(fields, name) {
    const choice = fields[name + "_occurrence"];
    if (!choice) {
      return "Not selected";
    }
    // A choice carries its UTC instant and, on current forms, the site zone it was chosen in.
    const [value, zonedInstant] = choice.split(" ");
    const instant = Date.parse(zonedInstant || value);
    const wallTime = Date.parse((fields[name] || "").replace(" ", "T") + "Z");
    const review = "Review saved choice (" + choice + ")";
    const zone = fields.time_zone;
    if (!zone || (zonedInstant && value !== zone) || !Number.isFinite(instant) || !Number.isFinite(wallTime)) {
      return review;
    }
    try {
      const formatter = new Intl.DateTimeFormat("en", { timeZone: zone, timeZoneName: "longOffset" });
      const part = formatter.formatToParts(instant).find(({ type }) => type === "timeZoneName");
      const offset = part?.value.replace(/^GMT/, "") || "+00:00";
      const [, sign, hours, minutes, seconds = 0] = /^([+-])(\d{2}):(\d{2})(?::(\d{2}))?$/.exec(offset) || [];
      const magnitude = Number(hours) * 3600 + Number(minutes) * 60 + Number(seconds);
      const localTime = instant + (sign === "-" ? -magnitude : magnitude) * 1000;
      return localTime === wallTime ? "UTC" + offset : review;
    } catch (error) {
      // The browser may not recognise the zone saved by the server. Preserve the choice as saved.
      return review;
    }
  }

  function printCollection(root, row, planIdentity, status, restoreFocus) {
    const stale = row.expected_revision !== root.dataset.revision;
    // Older rows carry only stable record IDs. Use current labels only for the same revision.
    const identity = row.identity || (stale ? null : planIdentity);
    const fields = row.fields;
    const content = {
      sample: identity?.sample || "Record " + row.sample_id,
      submission: identity?.submission || "Record " + row.submission_id,
      coc: identity?.coc,
      collector_name: fields.collector_name,
      collection_location: fields.collection_location,
      time_zone: fields.time_zone,
      collection_started_at: fields.collection_started_at?.replace(/^(\d{4}-\d{2}-\d{2})T(?=\d)/, "$1 "),
      collection_started_at_occurrence: occurrenceOffset(fields, "collection_started_at"),
      collected_at: fields.collected_at?.replace(/^(\d{4}-\d{2}-\d{2})T(?=\d)/, "$1 "),
      collected_at_occurrence: occurrenceOffset(fields, "collected_at"),
    };
    const sheet = root.querySelector("[data-field-print-template]").content.firstElementChild.cloneNode(true);
    sheet.querySelector("[data-field-print-stale]").hidden = !stale && status !== "stale";
    sheet.querySelector("[data-field-print-legacy]").hidden = Boolean(identity);
    sheet.querySelectorAll("[data-field-print-value]").forEach((target) => {
      const name = target.dataset.fieldPrintValue;
      if (OPTIONAL_PRINT_FIELDS.includes(name) && !Object.hasOwn(fields, name) && !row.optionalFields?.includes(name)) {
        target.closest("dd").parentElement.remove();
        return;
      }
      const value = content[name];
      target.textContent = value?.trim() ? value : "Not saved";
    });
    const cleanup = () => {
      sheet.remove();
      restoreFocus();
    };
    document.querySelector("body > [data-field-print-sheet]")?.remove();
    document.body.append(sheet);
    window.addEventListener("afterprint", cleanup, { once: true });
    try {
      window.print();
    } catch (error) {
      window.removeEventListener("afterprint", cleanup);
      cleanup();
      throw error;
    }
  }

  function confirmDiscard(button, discard) {
    button.addEventListener("click", () => {
      if (button.getAttribute("aria-expanded") === "true") {
        button.nextElementSibling.querySelector("button").focus();
        return;
      }
      button.setAttribute("aria-expanded", "true");
      const confirmation = document.createElement("span");
      confirmation.className = "d-inline-flex flex-wrap gap-2 align-items-center";
      const message = document.createElement("span");
      message.textContent = "Discard this collection from this browser?";
      const keep = window.vrUi.button("Keep saved collection", "secondary", true);
      const remove = window.vrUi.button("Discard", "destructive", true);
      const close = () => {
        confirmation.remove();
        button.setAttribute("aria-expanded", "false");
        button.focus();
      };
      keep.addEventListener("click", close);
      confirmation.addEventListener("keydown", (event) => {
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          close();
        }
      });
      remove.addEventListener("click", () => {
        close();
        discard();
      });
      confirmation.append(message, keep, remove);
      button.after(confirmation);
      keep.focus();
    });
  }

  function collection(root) {
    const form = root.querySelector("form");
    const save = root.querySelector("[data-field-save]");
    const discard = root.querySelector("[data-field-discard]");
    const print = root.querySelector("[data-field-print]");
    const send = form.querySelector("button[type=submit]");
    const delivery = form.elements.namedItem("delivery_id");
    const unconfirmed = delivery?.dataset.vrUnconfirmedMessage;
    const notice = root.querySelector("[data-field-collection-status]");
    const text = notice.querySelector("[data-vr-notice-text]");
    const scope = root.dataset.scope;
    const entryKey = [scope, root.dataset.submissionId, root.dataset.sampleId];
    const planIdentity = {
      sample: root.dataset.clientSampleId,
      submission: root.dataset.submissionNumber,
      coc: root.dataset.cocReference,
    };
    const serverNow = Number(root.dataset.serverNow);
    const verifiedAt = Number(root.dataset.verifiedAt);
    const offlineUntil = Number(root.dataset.offlineUntil);
    const expiryMessage = verifiedAt && offlineUntil === verifiedAt ?
      "The laboratory has disabled saving on this device." :
      verifiedAt ? "Sign in again and reopen this form to save on this device." :
      "Sign in again and reopen this form to save on this device if your laboratory allows offline capture.";
    const started = performance.now();
    const browserNow = Date.now();
    let current;
    let busy = true;
    let ready = false;
    let revoked = false;
    let unverified = false;
    let checking = false;
    let conflicting = false;
    let unavailable = false;
    let resubmitting = false;
    let edited = false;
    let message = "";
    let printMessage = "";
    let printBlocked = false;
    let sent;
    let dispatched;
    let leaseExpired = !offlineUntil;
    const stale = () => current && current.expected_revision !== root.dataset.revision;
    const expired = () => {
      leaseExpired ||= serverNow + Math.max(performance.now() - started, Date.now() - browserNow) >= offlineUntil;
      return leaseExpired;
    };
    const markClean = () => form.dispatchEvent(new CustomEvent("vr:form-saved", { bubbles: true }));

    function update() {
      if (root.closest("[inert]")) {
        return;
      }
      const offline = !navigator.onLine;
      const captureExpired = expired();
      const state = revoked ? "This browser registration was revoked. Contact the laboratory." :
        unverified ? "Sign in again with the account that opened this collection, then reopen the form." :
        conflicting ? "The saved collection changed in another tab. Reopen this form to review it." :
        printMessage ? printMessage :
        stale() ? STALE + " Review the saved details before discarding this copy or recording a new collection." :
        unavailable ? STORAGE_UNAVAILABLE :
        captureExpired ? expiryMessage :
        message || (offline ? "You are offline. Save this collection on this device and reconnect to send it." :
          current ? "This collection is saved on this device." : "");
      text.textContent = state;
      notice.hidden = !state;
      save.hidden = !ready || !send;
      save.disabled = busy || revoked || unavailable || conflicting || Boolean(stale()) || captureExpired;
      discard.hidden = !current || revoked;
      discard.disabled = busy || offline || conflicting;
      print.hidden = !current || revoked || unverified;
      print.disabled = busy || unavailable || conflicting || printBlocked;
      if (send) {
        send.textContent = current ? "Send saved collection" : "Record collection";
        send.disabled = busy || offline || revoked || conflicting || Boolean(stale());
      }
      if (unconfirmed) {
        delivery.dataset.vrUnconfirmedMessage = current ?
          "Your confirmation did not arrive. Reconnect and select Send saved collection again with the same details." :
          unconfirmed;
      }
    }

    function outcome(result) {
      revoked = result === REVOKED;
      conflicting = result === "conflict";
      return result === "ok";
    }

    async function saveRow(fields, attempted) {
      // FormData omits unchecked radios, even when the form displayed those choices.
      const optionalFields = OPTIONAL_PRINT_FIELDS.filter((name) => form.elements.namedItem(name));
      const next = current?.attempted === attempted && sameFields(current.fields, fields) ?
        current : rowFor(entryKey, fields, attempted, current?.identity ||
          (fields.expected_revision === root.dataset.revision ? planIdentity : undefined), optionalFields);
      if (outcome(await replace(entryKey, current, next))) {
        current = next;
        return true;
      }
      return false;
    }

    function revokedHere() {
      revoked = true;
      current = undefined;
      form.hidden = true;
      update();
    }

    function unverifiedHere() {
      unverified = true;
      form.hidden = true;
      update();
    }

    async function verify() {
      if (!navigator.onLine || checking || revoked || unverified) {
        return;
      }
      checking = true;
      try {
        const csrf = form.elements.namedItem("csrfmiddlewaretoken").value;
        const registration = await checkRegistration(root, csrf, []);
        if (registration === REVOKED) {
          revokedHere();
        } else if (registration === UNVERIFIED) {
          unverifiedHere();
        }
      } catch (error) {
        // Loss of connectivity leaves the previously verified form available for capture.
      } finally {
        checking = false;
      }
    }

    async function verifyForPrint(entry) {
      if (!navigator.onLine) {
        return "offline";
      }
      const { submission_id, sample_id, expected_revision, delivery_id } = entry;
      const csrf = form.elements.namedItem("csrfmiddlewaretoken").value;
      const metadata = { submission_id, sample_id, expected_revision, delivery_id };
      const signal = window.AbortSignal?.timeout?.(8000);
      const states = await checkRegistration(root, csrf, [metadata], signal).catch(() => null);
      if (states === REVOKED) {
        revokedHere();
      } else if (states === UNVERIFIED) {
        unverifiedHere();
      } else {
        const status = Array.isArray(states) && collectionStatus(states, entry);
        if (!status) {
          printMessage = "Could not verify access to the saved collection. Check your connection and try again.";
        } else if (status.owned) {
          return status.state;
        } else {
          printBlocked = true;
          printMessage = "This saved collection is unavailable for printing. Check Saved collections and reopen the form.";
        }
      }
      return null;
    }

    forms.set(form, {
      scope, get sent() { return sent; }, update, verify, revoked: revokedHere, unverified: unverifiedHere,
      dispatch() { dispatched = values(form); },
      confirm() {
        current = undefined;
        busy = true;
        update();
      },
    });
    form.addEventListener("input", () => { edited = true; });
    form.addEventListener("change", () => { edited = true; });

    save.addEventListener("click", async () => {
      if (expired() || busy) {
        update();
        return;
      }
      commitDates(form);
      const fields = values(form);
      if (current?.attempted && !sameFields(current.fields, fields)) {
        message = "Confirmation is pending. Reopen this form to retry with the saved details.";
        update();
        return;
      }
      busy = true;
      update();
      try {
        const attempted = Boolean(current?.attempted || dispatched && sameFields(dispatched, fields));
        if (await saveRow(fields, attempted)) {
          const unchanged = sameFields(fields, values(form));
          if (unchanged) {
            markClean();
          }
          message = unchanged ? "Collection saved on this device." :
            "Collection saved on this device. You have newer changes in the form.";
        }
      } catch (error) {
        message = STORAGE_UNAVAILABLE + " Your entries are still open in this form.";
      } finally {
        busy = false;
        update();
      }
    });

    print.addEventListener("click", async () => {
      if (print.hidden || print.disabled) {
        return;
      }
      if (typeof window.print !== "function") {
        printMessage = "Printing is unavailable here. Open the site in this browser’s full view and try again.";
        update();
        return;
      }
      const before = current;
      const wasFocused = document.activeElement === print;
      const restoreFocus = () => {
        if (wasFocused && print.isConnected && !print.hidden && !print.disabled &&
            !print.closest("[inert]") && document.activeElement === document.body) {
          print.focus({ preventScroll: true });
        }
      };
      busy = true;
      printMessage = "";
      update();
      try {
        const status = await verifyForPrint(before);
        if (!status) {
          return;
        }
        // Read the row and its revocation guard together after any online access check.
        const saved = await lookup(scope, entryKey);
        if (!root.isConnected || root.closest("[inert]") || !current || revoked || unverified) {
          return;
        }
        if (saved === REVOKED) {
          revokedHere();
        } else if (saved?.version !== before.version) {
          if (!saved) {
            current = undefined;
          }
          conflicting = true;
        } else {
          printCollection(root, saved, planIdentity, status, restoreFocus);
        }
      } catch (error) {
        printMessage = "Could not print the saved collection. Check your browser settings and try again.";
      } finally {
        busy = false;
        update();
        restoreFocus();
      }
    });

    confirmDiscard(discard, async () => {
      if (busy || !navigator.onLine) {
        update();
        return;
      }
      busy = true;
      update();
      try {
        const csrf = form.elements.namedItem("csrfmiddlewaretoken").value;
        const registration = await checkRegistration(root, csrf, []);
        if (registration === REVOKED) {
          revokedHere();
          return;
        } else if (registration === UNVERIFIED) {
          unverifiedHere();
          return;
        }
        if (outcome(await replace(entryKey, current, undefined))) {
          current = undefined;
          markClean();
          // Date and choice widgets also have their own visible controls. Reopen
          // this server form to reset them together with the delivery identifier.
          window.location.assign(form.action);
        }
      } catch (error) {
        message = RECONNECT + " The saved collection was kept.";
      } finally {
        busy = false;
        update();
      }
    });

    form.addEventListener("submit", async (event) => {
      if (event.defaultPrevented || resubmitting) {
        return;
      }
      if (!busy && navigator.onLine && !revoked && !unverified && !conflicting && !current) {
        return; // The ordinary online workflow is independent of local storage.
      }
      event.preventDefault();
      event.stopImmediatePropagation();
      if (busy || !navigator.onLine || revoked || unverified || conflicting || stale()) {
        update();
        return;
      }
      const fields = values(form);
      const changed = !sameFields(current.fields, fields);
      if (changed && (current.attempted || expired())) {
        message = current.attempted ?
          "Confirmation is pending. Reopen this form to retry with the saved details." :
          "Sign in again and reopen this form before sending changes to the saved collection.";
        update();
        return;
      }
      busy = true;
      update();
      try {
        if (!await saveRow(fields, true)) {
          return;
        }
        if (!sameFields(fields, values(form))) {
          message = "The form changed before sending. Review it and try again.";
          await saveRow(fields, false);
          return;
        }
        sent = current;
        resubmitting = true;
        busy = false;
        update();
        if (navigator.onLine && form.isConnected) {
          form.requestSubmit();
        }
      } catch (error) {
        message = STORAGE_UNAVAILABLE + " The saved collection was kept.";
      } finally {
        resubmitting = false;
        busy = false;
        update();
      }
    }, true);

    update();
    lookup(scope, entryKey).then(async (saved) => {
      if (saved === REVOKED) {
        revoked = true;
      } else if (saved) {
        current = saved;
        if (root.dataset.bound === "true") {
          // A bound response with the same identifier is a server validation
          // response. Keep the echoed input and any newly shown clock choices.
          conflicting = !sameFields(saved.fields, values(form));
          if (!conflicting && saved.attempted) {
            await saveRow(saved.fields, false);
          }
        } else if (edited) {
          conflicting = true;
        } else {
          restore(form, saved.fields);
          markClean();
          message = "Saved collection restored from this device.";
        }
      }
    }).catch(() => { unavailable = true; }).finally(() => {
      ready = true;
      busy = false;
      update();
    });
  }

  function recovery(root) {
    const { scope } = root.dataset;
    const status = root.querySelector("[data-field-recovery-status]");
    const list = root.querySelector("[data-field-recovery-list]");
    const csrf = root.querySelector("[name=csrfmiddlewaretoken]").value;
    let checking = false;
    root.hidden = false;

    function localDetails(entry) {
      const details = document.createElement("details");
      details.className = "w-100";
      const summary = document.createElement("summary");
      const facts = document.createElement("dl");
      summary.textContent = "View saved details";
      facts.className = "vr-facts";
      for (const [name, label] of Object.entries(FIELD_LABELS)) {
        if (!entry.fields[name]) {
          continue;
        }
        const fact = document.createElement("div");
        fact.className = "vr-fact";
        const term = document.createElement("dt");
        const description = document.createElement("dd");
        term.textContent = label;
        description.textContent = entry.fields[name];
        fact.append(term, description);
        facts.append(fact);
      }
      details.append(summary, facts);
      return details;
    }

    function add(entry, remote) {
      const item = document.createElement("li");
      item.className = "d-flex flex-column align-items-start gap-2 mb-3";
      const label = remote?.label || "Saved collection";
      const description = document.createElement("p");
      description.className = "mb-0";
      if (remote?.url && new URL(remote.url, location.href).origin === location.origin) {
        const link = document.createElement("a");
        link.href = remote.url;
        link.textContent = label;
        description.append(link);
      } else {
        description.append(label);
      }
      const state = remote?.state;
      if (state === "stale") {
        description.append(" — " + STALE);
      } else if (state === "blocked") {
        description.append(" — This saved collection cannot be sent. Check the submission or contact the laboratory.");
      }
      const discard = window.vrUi.button("Discard saved collection", "destructive", true);
      discard.setAttribute("aria-label", "Discard saved collection for " + label);
      confirmDiscard(discard, async () => {
        if (!navigator.onLine) {
          return;
        }
        discard.disabled = true;
        try {
          const registration = await checkRegistration(root, csrf, []);
          if (registration === REVOKED) {
            list.replaceChildren();
            list.hidden = true;
            status.textContent = "This browser registration was revoked. Its saved collections were removed.";
            return;
          } else if (registration === UNVERIFIED) {
            list.replaceChildren();
            list.hidden = true;
            status.textContent = RECONNECT;
            return;
          }
          const result = await replace(key(entry), entry, undefined);
          if (result === "ok") {
            status.textContent = "Saved collection discarded from this device.";
            item.remove();
            list.hidden = !list.children.length;
            status.tabIndex = -1;
            status.focus();
          } else {
            await refresh();
          }
        } catch (error) {
          status.textContent = RECONNECT + " The saved collection was kept.";
          discard.disabled = false;
        }
      });
      item.append(description);
      if (remote?.owned) {
        item.append(localDetails(entry));
      }
      item.append(discard);
      list.append(item);
    }

    async function refresh() {
      if (checking) {
        return;
      }
      list.replaceChildren();
      list.hidden = true;
      if (!navigator.onLine) {
        status.textContent = "Reconnect to check saved collections.";
        return;
      }
      checking = true;
      status.textContent = "Checking saved collections…";
      try {
        const entries = await lookup(scope).catch(() => null);
        if (!entries) {
          status.textContent = STORAGE_UNAVAILABLE;
          return;
        }
        if (entries === REVOKED) {
          status.textContent = "This browser registration was revoked. Contact the laboratory.";
          return;
        }
        const visible = [];
        let confirmed = false;
        for (let start = 0; start < (entries.length || 1); start += 50) {
          const batch = entries.slice(start, start + 50);
          // Records saved locally have never been sent. Include their details only
          // after the sampler explicitly attempted delivery of that exact copy.
          const payload = batch.map(({ submission_id, sample_id, expected_revision, delivery_id, fields, attempted }) =>
            ({ submission_id, sample_id, expected_revision, delivery_id, ...(attempted ? { fields } : {}) }));
          const states = await checkRegistration(root, csrf, payload);
          if (states === REVOKED) {
            status.textContent = "This browser registration was revoked. Its saved collections were removed.";
            return;
          } else if (states === UNVERIFIED) {
            status.textContent = RECONNECT;
            return;
          }
          for (const entry of batch) {
            const remote = collectionStatus(states, entry);
            if (remote?.state === "recorded" && entry.attempted) {
              if (await replace(key(entry), entry, undefined) === "ok") {
                confirmed = true;
              }
            } else {
              visible.push({ entry, remote });
            }
          }
        }
        for (const { entry, remote } of visible) {
          add(entry, remote);
        }
        list.hidden = !visible.length;
        status.textContent = confirmed ? "The laboratory confirmed a collection. The confirmed copy was removed from this device." :
          visible.length ? "Saved on this device until the laboratory confirms delivery." : "No collections are saved on this device.";
      } catch (error) {
        status.textContent = "Could not check saved collections. Check your connection and reload this page.";
      } finally {
        checking = false;
      }
    }

    root.addEventListener("vr:field-refresh", refresh);
    refresh();
  }

  function init() {
    document.querySelectorAll("[data-field-collection][data-scope]:not([data-field-ready])").forEach((root) => {
      if (root.dataset.scope && !root.closest("[inert]")) {
        root.dataset.fieldReady = "";
        const delivery = root.querySelector("input[name=delivery_id]");
        if (UUID.test(delivery?.value)) {
          collection(root);
        }
      }
    });
    document.querySelectorAll("[data-field-recovery]:not([data-field-ready])").forEach((root) => {
      root.dataset.fieldReady = "";
      recovery(root);
    });
    document.querySelectorAll("[data-field-revoked]:not([data-field-ready])").forEach((root) => {
      root.dataset.fieldReady = "";
      if (root.dataset.scope) {
        revoke(root.dataset.scope).catch(() => {
          const status = document.createElement("p");
          status.setAttribute("role", "status");
          status.textContent = STORAGE_UNAVAILABLE + " Saved collections could not be removed.";
          root.after(status);
        });
      }
    });
  }

  document.addEventListener("htmx:configRequest", (event) => {
    const state = forms.get(event.detail.elt);
    if (state) {
      event.detail.headers[SCOPE_HEADER] = state.scope;
      state.dispatch();
    }
  });

  document.addEventListener("htmx:beforeOnLoad", (event) => {
    const state = forms.get(event.detail.elt);
    if (!state) {
      return;
    }
    const xhr = event.detail.xhr;
    const denied = xhr.getResponseHeader("X-Field-Collection-State");
    if (denied === REVOKED) {
      state.revoked();
      revoke(state.scope).catch(() => {});
      return;
    } else if (denied === "scope-mismatch" || denied === "registration-required") {
      state.unverified();
      return;
    }
    const sent = state.sent;
    const redirect = xhr.getResponseHeader("HX-Redirect");
    if (sent && xhr.status < 300 && redirect &&
        xhr.getResponseHeader("X-Field-Collection-Recorded") === sent.delivery_id) {
      event.preventDefault();
      state.confirm();
      // HTMX would navigate immediately. Wait for the conditional deletion first;
      // if storage is unavailable, the next online visit can check the receipt.
      replace(key(sent), sent, undefined).catch(() => {}).finally(() => location.assign(redirect));
    }
  });

  function refreshForms(verify = false) {
    document.querySelectorAll("[data-field-collection] form").forEach((form) => {
      const state = forms.get(form);
      state?.update();
      if (verify) {
        state?.verify();
      }
    });
  }

  function refresh(verify = false) {
    refreshForms(verify);
    document.querySelectorAll("[data-field-recovery]").forEach((root) => {
      root.dispatchEvent(new Event("vr:field-refresh"));
    });
  }

  document.addEventListener("vr:form-ready", () => {
    init();
    refreshForms();
  });
  document.addEventListener("DOMContentLoaded", init);
  document.addEventListener("hidden.bs.modal", (event) => {
    if (event.target.id === "vr-form-dialog") {
      refresh();
    }
  });
  window.addEventListener("online", () => refresh(true));
  window.addEventListener("offline", () => refresh());
  window.addEventListener("focus", () => refresh(true));
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      refresh(true);
    }
  });
})();
