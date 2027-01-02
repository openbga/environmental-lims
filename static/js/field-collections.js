// An open field form can save its typed collection details on this browser. Django
// still owns eligibility, identity, validation and the acknowledgement of delivery.
(function () {
  "use strict";

  const photos = window.vrCollectionPhoto;
  const DATABASE = "vr-field-collections";
  const HANDOVER_DATABASE = "vr-field-carrier-handovers";
  const DIRECT_HANDOVER_DATABASE = "vr-field-direct-handovers";
  const TRANSFER_DATABASE = "vr-field-sampler-transfers";
  // Unplanned collections stay apart from planned drafts, which every recovery check sends by ID.
  const NEW_COLLECTION_DATABASE = "vr-field-new-collections";
  const KEY = ["scope", "submission_id", "sample_id"];
  // The sampler's optional readings and preservation steps. Django owns the units and the rules.
  const FIELD_DATA_PARAMETERS = [
    { key: "ph", label: "pH" },
    { key: "temperature", label: "Temperature" },
    { key: "residual_chlorine", label: "Residual chlorine" },
    { key: "dissolved_oxygen", label: "Dissolved oxygen (probe)" },
    { key: "conductivity", label: "Conductivity" },
  ];
  const READING_PARTS = ["value", "unit", "measured_at", "measured_at_occurrence", "instrument"];
  const FIELD_DATA_TIMES = {
    ...Object.fromEntries(FIELD_DATA_PARAMETERS.map(({ key, label }) =>
      [`reading_${key}_measured_at`, `${label} time measured`])),
    preservation_filtered_at: "Time filtered",
    preservation_added_at: "Time preservative added",
  };
  const FIELD_DATA_FIELDS = [
    ...FIELD_DATA_PARAMETERS.flatMap(({ key }) => READING_PARTS.map((part) => `reading_${key}_${part}`)),
    "preservation_filtered_at", "preservation_filtered_at_occurrence", "preservation_added_at",
    "preservation_added_at_occurrence", "preservation_added",
  ];
  const PREPARED_FIELDS = [
    ...FIELD_DATA_PARAMETERS.flatMap(({ key }) => [`reading_${key}_value`, `reading_${key}_instrument`]),
    "preservation_added",
  ];
  const FIELDS = [
    "delivery_id", "expected_revision", "time_zone", "collection_started_at",
    "collection_started_at_occurrence", "collected_at", "collected_at_occurrence",
    "collector_name", "collection_location", "device_position", ...FIELD_DATA_FIELDS,
  ];
  const FIFTEEN_MINUTES = 15n * 60n * 1000000n;
  const FIELD_LABELS = {
    time_zone: "Collection time zone",
    collection_started_at: "Collection started at",
    collection_started_at_occurrence: "Collection start occurrence",
    collected_at: "Collected at",
    collected_at_occurrence: "Collected time occurrence",
    collector_name: "Collector",
    collection_location: "Collection location",
    ...Object.fromEntries(Object.entries(FIELD_DATA_TIMES).map(([name, label]) =>
      [name + "_occurrence", label + " occurrence"])),
  };
  const OPTIONAL_PRINT_FIELDS = ["collection_started_at", "collection_started_at_occurrence", "collected_at_occurrence"];
  const SCOPE_HEADER = "X-Field-Collection-Scope";
  const STATE_HEADER = "X-Field-Collection-State";
  const RECORDED_HEADER = "X-Field-Collection-Recorded";
  const REVOKED = "registration-revoked";
  const UNVERIFIED = "registration-unverified";
  const STORAGE_UNAVAILABLE = "Browser storage is unavailable. Check that this browser allows site storage.";
  const RECONNECT = "Your browser registration could not be verified. Sign in again and check your connection.";
  const STALE = "The draft changed after this collection was saved.";
  const REVIEW_COLLECTION_TIMES = "Review the highlighted times to save this collection.";
  const REVIEW_COLLECTION_FIELDS = "Review the highlighted fields to mark this collection ready.";
  const READY_TO_SEND = "Ready to send";
  const QUEUED_FOR_DELIVERY = "Queued for delivery";
  const QUEUE_REVIEW_FIELDS = "Review the highlighted fields to queue this collection.";
  const QUEUE_INSTRUCTIONS = "Open Field device, Planned samples, or Prepare shipment while connected to send it.";
  const QUEUE_UNAVAILABLE = "Automatic delivery is unavailable here. Use Send collection for saved samples.";
  const SEND_CHECK_FAILED = "Could not check the saved collection. Check your connection and try again.";
  const SEND_CHANGED = "The saved collection changed on this device. Review the current copy before sending.";
  const SEND_REFUSED = "The laboratory could not record this collection. Open the sample to review the saved details.";
  const SEND_UNCONFIRMED = "Delivery is unconfirmed. Check the saved collection before retrying.";
  const SEND_CONFLICT = "This delivery identifier was used with different collection details. The saved copy was kept. Contact the laboratory.";
  const SEND_DONE = "Collection recorded.";
  const SEND_DONE_RETURN = "vr-field-send-confirmed";
  const COLLECTION_CONFIRMED = "The laboratory confirmed a collection. The confirmed copy was removed from this device.";
  const REFRESH_PLAN = "Refresh this page to see the current plan after finishing with any prepared samples in this tab.";
  const PRINT_ACCESS_FAILED = "Could not verify access to the saved collection. Check your connection and try again.";
  const PRINT_DENIED = "This saved collection is unavailable for printing.";
  const PRINT_UNAVAILABLE = "Printing is unavailable here. Open the site in this browser’s full view and try again.";
  const PRINT_FAILED = "Could not print the saved collection. Check your browser settings and try again.";
  const CONNECTION_TIMEOUT = 8000;
  const PHOTO_DELIVERY_TIMEOUT = 180_000;
  const CLOCK_OFFLINE = "Reconnect to check the device clock.";
  const CLOCK_FAILED = "Could not check the device clock. Check your connection and try again.";
  const CLOCK_INCONSISTENT = "The device clock changed or its timers were too imprecise during the check. Try again.";
  const CLOCK_CHECKING = "Checking the device clock…";
  const CLOCK_UNSUPPORTED = "This browser cannot check the device clock.";
  const POSITION_TIMEOUT = 10000;
  const POSITION_UNAVAILABLE = "The device could not provide a position.";
  const POSITION_NUMBER = /^-?\d+(?:\.\d+)?(?:e[+-]?\d+)?$/i;
  const POSITION_TIMESTAMP = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/;
  const PREPARATION_EXPIRED = "Offline access has expired. Sign in again and prepare your field work again.";
  const LAB_SWITCH_GUIDANCE = "This browser registration could not be verified. If you switched labs, switch back in the other tab and open Field device while connected. Otherwise, sign in again and reload this page.";
  const LAB_RECOVERY = document.querySelector(".vr-lab-options") &&
    document.querySelector("[data-field-preparation], [data-field-new-recovery], [data-field-new-collection], [data-prepare-transfer]") ?
    LAB_SWITCH_GUIDANCE : "";
  const PREPARATION_UNVERIFIED = LAB_RECOVERY || "This browser registration could not be verified. Sign in again and reload this page.";
  const PREPARATION_REVOKED = "This browser registration was revoked. Contact the laboratory.";
  const PREPARATION_STALE = "The prepared collection plan changed. Reconnect and reopen the sample to see the current plan.";
  const PREPARATION_MISSING = "This sample was not prepared for offline use. Reconnect to open it.";
  const SHIPMENT_CHANGED = "The shipment changed. Reload this page while connected to prepare the current draft.";
  const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
  const DAY = 24 * 60 * 60 * 1000;
  const forms = new WeakMap();
  const preparations = new WeakMap();
  const zoneFormats = new Map();
  // An older tab cannot send a photo or field labels but deletes the whole row on
  // success. Raise the version on the first save that needs each feature. Keep every
  // store, index, observation and revocation marker. Older tabs then fail to reopen.
  let plannedVersion = 2;
  let newVersion = 1;
  let connection;
  const preparedWork = window.vrPreparedWork?.(database);

  function database() {
    if (!connection) {
      connection = new Promise((resolve, reject) => {
        const request = indexedDB.open(DATABASE, plannedVersion);
        request.onupgradeneeded = (event) => {
          const db = request.result;
          if (event.oldVersion < 1) {
            db.createObjectStore("drafts", { keyPath: KEY }).createIndex("scope", "scope");
            db.createObjectStore("revoked", { keyPath: "scope" });
          }
          if (event.oldVersion >= 2) return;
          const plans = db.createObjectStore("prepared", { keyPath: KEY });
          plans.createIndex("scope", "scope");
          plans.createIndex("labels", ["scope", "windowKey", "sample", "shipment", "revision", "delivery_id"]);
          db.createObjectStore("preparationClock", { keyPath: "scope" });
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
        if (error?.name === "VersionError" && plannedVersion === 2) {
          plannedVersion = 3;
          return database();
        }
        throw error;
      });
    }
    return connection;
  }

  async function transaction(mode, operation, extraStores = []) {
    const db = await database();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(["drafts", "revoked", ...extraStores], mode);
      let result;
      tx.oncomplete = () => resolve(result);
      tx.onabort = () => reject(tx.error);
      operation(tx.objectStore("drafts"), tx.objectStore("revoked"), (value) => { result = value; });
    });
  }

  function handoverTransaction(name, mode, operation) {
    // Keep each type separate from earlier tabs that interpret every row as a carrier dispatch.
    return new Promise((resolve, reject) => {
      const request = indexedDB.open(name, 1);
      request.onupgradeneeded = () => {
        const db = request.result;
        db.createObjectStore("revoked", { keyPath: "scope" });
        const handovers = db.createObjectStore("handovers", { keyPath: ["scope", "delivery_id"] });
        handovers.createIndex("scope", "scope");
        handovers.createIndex("shipment", ["scope", "submission_id", "snapshot_number"]);
      };
      request.onerror = () => reject(request.error);
      request.onblocked = () => reject(new Error("Browser storage is blocked."));
      request.onsuccess = () => {
        const db = request.result;
        db.onversionchange = () => db.close();
        const tx = db.transaction(["handovers", "revoked"], mode);
        let result;
        tx.oncomplete = () => {
          db.close();
          resolve(result);
        };
        tx.onabort = () => {
          db.close();
          reject(tx.error);
        };
        operation(tx.objectStore("handovers"), tx.objectStore("revoked"), (value) => { result = value; });
      };
    });
  }

  function newCollectionTransaction(mode, operation) {
    const version = newVersion;
    return new Promise((resolve, reject) => {
      const request = indexedDB.open(NEW_COLLECTION_DATABASE, version);
      request.onupgradeneeded = (event) => {
        if (event.oldVersion >= 1) return;
        const db = request.result;
        db.createObjectStore("revoked", { keyPath: "scope" });
        db.createObjectStore("collections", { keyPath: ["scope", "delivery_id"] }).createIndex("scope", "scope");
      };
      request.onerror = () => reject(request.error);
      request.onblocked = () => reject(new Error("Browser storage is blocked."));
      request.onsuccess = () => {
        const db = request.result;
        db.onversionchange = () => db.close();
        const tx = db.transaction(["collections", "revoked"], mode);
        let result;
        tx.oncomplete = () => {
          db.close();
          resolve(result);
        };
        tx.onabort = () => {
          db.close();
          reject(tx.error);
        };
        operation(tx.objectStore("collections"), tx.objectStore("revoked"), (value) => { result = value; });
      };
    }).catch((error) => {
      if (error?.name === "VersionError" && version < 3) {
        newVersion = Math.max(newVersion, version + 1);
        return newCollectionTransaction(mode, operation);
      }
      throw error;
    });
  }

  function purgeNewCollections(scope) {
    return newCollectionTransaction("readwrite", (collections, revoked) => {
      revoked.put({ scope });
      deleteScope(collections, scope);
    });
  }

  // The registration tombstone in the collection database also guards a separate store.
  async function accessNewCollections(scope, mode, operation, minimumVersion = 1) {
    const revokedEarlier = await transaction("readonly", (_drafts, revoked, done) => {
      const guard = revoked.get(scope);
      guard.onsuccess = () => done(Boolean(guard.result));
    });
    if (revokedEarlier) {
      await purgeNewCollections(scope).catch(() => {});
      return REVOKED;
    }
    newVersion = Math.max(newVersion, minimumVersion);
    return newCollectionTransaction(mode, (collections, revoked, done) => {
      const guard = revoked.get(scope);
      guard.onsuccess = () => {
        if (guard.result) done(REVOKED);
        else operation(collections, done);
      };
    });
  }

  function purgeHandovers(scope, name) {
    return handoverTransaction(name, "readwrite", (handovers, revoked) => {
      revoked.put({ scope });
      deleteScope(handovers, scope);
    });
  }

  function notifyHandovers(scope, changeKey) {
    try {
      // Signal the scope only. IndexedDB owns the observations.
      localStorage.setItem(changeKey, scope);
      localStorage.removeItem(changeKey);
    } catch {
      // Browser privacy settings may block cross-tab notifications.
    }
  }

  async function accessHandovers(scope, mode, operation, kind = "carrier") {
    const name = { carrier: HANDOVER_DATABASE, direct: DIRECT_HANDOVER_DATABASE, transfer: TRANSFER_DATABASE }[kind];
    const revokedEarlier = await transaction("readonly", (_drafts, revoked, done) => {
      const guard = revoked.get(scope);
      guard.onsuccess = () => done(Boolean(guard.result));
    });
    if (revokedEarlier) {
      await purgeHandovers(scope, name).catch(() => {});
      return REVOKED;
    }
    return handoverTransaction(name, mode, (handovers, revoked, done) => {
      const guard = revoked.get(scope);
      guard.onsuccess = () => {
        if (guard.result) done(REVOKED);
        else operation(handovers, done);
      };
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

  async function replace(entryKey, before, after, { offlineForm, queuedBySampler, lostIdentity, unchanged } = {}) {
    if (after?.photo && plannedVersion < 3) {
      const old = await database();
      if (old.version < 3 && plannedVersion < 3) {
        plannedVersion = 3;
        old.close();
        connection = null;
      }
    }
    // The version check, offline access checks and write share one transaction across tabs.
    return transaction("readwrite", (drafts, revoked, done) => {
      function write() {
        const read = drafts.get(entryKey);
        read.onsuccess = () => {
          if (read.result?.version !== before?.version) {
            done("conflict");
          } else if (lostIdentity?.()) {
            done(UNVERIFIED);
          } else if (unchanged && !unchanged()) {
            done("edited");
          } else {
            if (after) drafts.put(after);
            else drafts.delete(entryKey);
            done("ok");
          }
        };
      }
      if (offlineForm) {
        preparedWork.guardDraft(drafts.transaction, offlineForm, entryKey, write, () => done("plan-unavailable"));
      } else {
        const guard = revoked.get(entryKey[0]);
        guard.onsuccess = () => guard.result ? done(REVOKED) : write();
      }
    }, offlineForm ? ["prepared", "preparationClock"] : []).then((result) => {
      // A provisional send may be interrupted before it dispatches. Only refresh
      // recovery on a local save here, while the row still carries metadata alone.
      const readinessChanged = !after?.attempted &&
        (isReadyToSend(before) !== isReadyToSend(after) || before?.directSend === true ||
          isQueuedForDelivery(before) !== isQueuedForDelivery(after) ||
          (isQueuedForDelivery(after) && before?.version !== after.version));
      if (result === "ok" && (Boolean(before) !== Boolean(after) || readinessChanged || queuedBySampler)) {
        preparedWork?.notify({ scope: entryKey[0], state: "drafts-changed", readinessChanged, queuedBySampler,
          removedVersion: !after ? before?.version : undefined });
      }
      return result;
    });
  }

  function deleteScope(store, scope) {
    const request = store.index("scope").openKeyCursor(scope);
    request.onsuccess = () => {
      const cursor = request.result;
      if (cursor) {
        store.delete(cursor.primaryKey);
        cursor.continue();
      }
    };
  }

  async function revoke(scope) {
    reportDenial(scope, REVOKED);
    const collections = transaction("readwrite", (drafts, revoked) => {
      const tx = drafts.transaction;
      revoked.put({ scope });
      tx.objectStore("preparationClock").delete(scope);
      deleteScope(drafts, scope);
      deleteScope(tx.objectStore("prepared"), scope);
    }, ["prepared", "preparationClock"]);
    const results = await Promise.allSettled([
      collections, purgeHandovers(scope, HANDOVER_DATABASE), purgeHandovers(scope, DIRECT_HANDOVER_DATABASE),
      purgeNewCollections(scope), purgeHandovers(scope, TRANSFER_DATABASE),
    ]);
    preparedWork?.notify({ scope, state: REVOKED, handoversPurged: results[1].status === "fulfilled",
      directHandoversPurged: results[2].status === "fulfilled", newCollectionsPurged: results[3].status === "fulfilled",
      transfersPurged: results[4].status === "fulfilled" });
    const failed = results.find((result) => result.status === "rejected");
    if (failed) throw failed.reason;
  }

  function reportDenial(scope, state) {
    document.dispatchEvent(new CustomEvent("vr:field-access-denied", { detail: { scope, state } }));
  }

  document.addEventListener("vr:field-plans-changed", (event) => {
    if (event.detail?.state === REVOKED) {
      reportDenial(event.detail.scope, REVOKED);
      // An older tab only knows about the collection DB. Its tombstone is
      // also checked at each handover access if the notification never arrives.
      if (!event.detail.handoversPurged) purgeHandovers(event.detail.scope, HANDOVER_DATABASE).catch(() => {});
      if (!event.detail.directHandoversPurged) purgeHandovers(event.detail.scope, DIRECT_HANDOVER_DATABASE).catch(() => {});
      if (!event.detail.transfersPurged) purgeHandovers(event.detail.scope, TRANSFER_DATABASE).catch(() => {});
      if (!event.detail.newCollectionsPurged) purgeNewCollections(event.detail.scope).catch(() => {});
    }
  });

  function denyAccess(scope, state) {
    return state === REVOKED ? revoke(scope).catch(() => {}) : reportDenial(scope, UNVERIFIED);
  }

  async function readRegistration(root, csrf, entries, signal, clockCheck = false, declarations = []) {
    const { scope, collectionCheckUrl } = root.dataset;
    const response = await fetch(collectionCheckUrl, {
      method: "POST", credentials: "same-origin", redirect: "manual", cache: "no-store", signal,
      headers: { "Content-Type": "application/json", "X-CSRFToken": csrf, [SCOPE_HEADER]: scope },
      body: JSON.stringify({ entries, ...(clockCheck ? { clock_check: true } : {}),
        ...(declarations.length ? { shipments: declarations.map((row) => row.submission_id) } : {}) }),
    });
    if (response.type === "opaqueredirect" || response.status === 401 || response.status === 403) {
      const result = await response.json().catch(() => null);
      const state = result?.state === REVOKED ? REVOKED : UNVERIFIED;
      await denyAccess(scope, state);
      return state;
    }
    const result = await response.json();
    if (response.ok && result?.scope && result.scope !== scope) {
      reportDenial(scope, UNVERIFIED);
      return UNVERIFIED;
    }
    if (!response.ok || result?.scope !== scope || !Array.isArray(result.entries)) {
      throw new Error(RECONNECT);
    }
    // Other panels on the page can rely on this check instead of repeating it.
    document.dispatchEvent(new CustomEvent("vr:field-registration-confirmed", { detail: { scope } }));
    if (preparedWork) {
      // Persist a definitive refusal before acknowledging or removing a saved draft.
      const verifiedAt = String(result.verified_at);
      const revisions = result.shipment_revisions;
      if (declarations.length && revisions && typeof revisions === "object" && !Array.isArray(revisions)) {
        const stale = declarations.filter((row) => revisions[row.submission_id] !== row.expected_revision);
        await Promise.all(stale.map((row) => {
          const stillDraft = Object.hasOwn(revisions, row.submission_id);
          // A newer owned draft may still accept compatible sibling collections. A
          // shipment no longer available as a draft cannot offer any of its plans.
          return preparedWork.forget(scope, verifiedAt, row.submission_id, stillDraft ? "" : undefined,
            stillDraft ? row.expected_revision : undefined, stillDraft);
        }));
      }
      const refused = entries.filter((entry) => {
        const remote = collectionStatus(result.entries, entry);
        return remote && remote.state !== "open";
      });
      await Promise.all(refused.map((entry) => preparedWork.forget(scope, verifiedAt,
        entry.submission_id, entry.sample_id, entry.expected_revision,
        collectionStatus(result.entries, entry).owned).catch(() => {})));
    }
    return result;
  }

  async function checkRegistration(root, csrf, entries, signal, declarations = []) {
    const result = await readRegistration(root, csrf, entries, signal, false, declarations);
    return result.entries || result;
  }

  function supportsClockCheck() {
    return typeof window.performance?.now === "function" && typeof window.AbortController === "function" &&
      typeof window.fetch === "function";
  }

  function elapsedTimer() {
    const started = performance.now();
    const wallStart = Date.now();
    return () => Math.max(performance.now() - started, Date.now() - wallStart);
  }

  async function measureDeviceClock(root, csrf, signal, entry) {
    const started = performance.now();
    const sent_ms = Date.now();
    const registration = await readRegistration(root, csrf, entry ? [entry] : [], signal, Boolean(entry));
    const received_ms = Date.now();
    const elapsed_ms = Math.ceil(performance.now() - started);
    return { registration, sent_ms, received_ms, elapsed_ms };
  }

  function clockReading(server, sent, received, elapsed) {
    // Privacy settings can round browser timers to 100 ms (or more). Allow for
    // that common resolution in the estimate and reject inconsistent readings.
    const roundingAllowance = 100;
    if (!Number.isSafeInteger(server) || !Number.isSafeInteger(sent) || !Number.isSafeInteger(received) ||
        !Number.isSafeInteger(elapsed) || elapsed < 0 || elapsed > CONNECTION_TIMEOUT) {
      throw new Error("Clock reading unavailable");
    }
    if (received < sent || Math.abs(received - sent - elapsed) > roundingAllowance) {
      return null;
    }

    // The server took its one reading between dispatch and receipt. Widen both
    // ends for rounded timestamps without assuming symmetric network travel.
    const low = sent - server - roundingAllowance;
    const high = received - server + roundingAllowance;
    const ms = (value) => value.toLocaleString("en-US");
    let difference;
    if (low > 0) {
      difference = `This device appeared to be ${ms(low)} to ${ms(high)} ms ahead of the laboratory server.`;
    } else if (high < 0) {
      difference = `This device appeared to be ${ms(-high)} to ${ms(-low)} ms behind the laboratory server.`;
    } else {
      difference = `The estimated clock readings overlap. This device could be up to ${ms(Math.abs(low))} ms behind or ${ms(high)} ms ahead of the laboratory server.`;
    }
    const checkedAt = new Date(server).toISOString().replace("T", " ").replace("Z", " UTC");
    const roundTrip = elapsed ? `Round trip about ${ms(elapsed)} ms.` : "Round trip below the timer’s resolution.";
    return `${difference} ${roundTrip} Checked at ${checkedAt}.`;
  }

  function guardDeviceLinks() {
    const notice = document.getElementById("field-device-links-closed");
    const actions = notice?.closest("main").querySelector(".vr-page-actions");
    if (!actions) return;
    const message = notice.querySelector("[data-sign-in]");
    const links = new Set(actions.querySelectorAll("a[href]"));

    function check(event) {
      if (!notice.hidden || window.vrFieldIdentity?.sameSignIn(message.dataset.signIn)) return;
      event?.preventDefault();
      event?.stopPropagation();
      const focused = actions.contains(document.activeElement);
      actions.replaceChildren();
      message.textContent = PREPARATION_UNVERIFIED;
      notice.hidden = false;
      if (notice.closest("[inert]")) {
        document.getElementById("vr-form-dialog").addEventListener("hidden.bs.modal", () => notice.focus(), { once: true });
      } else if (event || focused) {
        notice.focus();
      }
    }

    // Run before the document's form dialog can open Start from a kit.
    function guard(event) {
      if (links.has(event.target.closest?.("a[href]"))) check(event);
    }
    for (const type of ["click", "auxclick", "contextmenu", "vr:form-follow"]) {
      window.addEventListener(type, guard, true);
    }
    // Try again retains the original link even after the page removes it.
    document.addEventListener("vr:form-load", (event) => {
      if (!links.has(event.detail.source)) return;
      check();
      if (!notice.hidden) {
        event.preventDefault();
        event.detail.fail(PREPARATION_UNVERIFIED);
      }
    });
    document.addEventListener("vr:field-identity-changed", () => check());
    check();
  }

  function deviceClock(root) {
    const button = root.querySelector("button");
    const status = root.querySelector("[role=status]");
    const ready = status.textContent;
    const csrf = root.querySelector("[name=csrfmiddlewaretoken]").value;
    const sameSignIn = () => window.vrFieldIdentity?.sameSignIn(root.dataset.signIn);
    let request;
    let blocked = "";
    root.hidden = false;

    function reset(message = ready) {
      if (!sameSignIn()) blocked ||= PREPARATION_UNVERIFIED;
      // Revocation can clear the login cookie before the denial arrives. Discard
      // the reading but let readRegistration finish clearing this device's data.
      if (!blocked) request?.abort();
      request = null;
      status.textContent = blocked || (navigator.onLine ? message : CLOCK_OFFLINE);
      button.setAttribute("aria-disabled", blocked || !navigator.onLine ? "true" : "false");
    }

    if (!supportsClockCheck()) {
      status.textContent = CLOCK_UNSUPPORTED;
      button.hidden = true;
      return;
    }

    button.addEventListener("click", async () => {
      if (!sameSignIn()) return reset();
      if (request || blocked || !navigator.onLine) return;
      const current = new AbortController();
      request = current;
      button.setAttribute("aria-disabled", "true");
      status.textContent = CLOCK_CHECKING;
      const timeout = setTimeout(() => current.abort(), CONNECTION_TIMEOUT);
      let message;
      try {
        const { registration, sent_ms, received_ms, elapsed_ms } = await measureDeviceClock(root, csrf, current.signal);
        message = clockReading(registration.server_now, sent_ms, received_ms, elapsed_ms) || CLOCK_INCONSISTENT;
      } catch {
        message = CLOCK_FAILED;
      } finally {
        clearTimeout(timeout);
        if (request === current) {
          request = null;
          reset(message);
        }
      }
    });

    document.addEventListener("vr:field-access-denied", (event) => {
      if (event.detail.scope === root.dataset.scope) {
        if (event.detail.state === REVOKED) blocked = PREPARATION_REVOKED;
        reset(RECONNECT);
      }
    });
    document.addEventListener("vr:field-identity-changed", () => {
      if (!sameSignIn()) reset();
    });
    window.addEventListener("offline", () => reset());
    window.addEventListener("online", () => reset());
    window.addEventListener("pagehide", () => reset());
    window.addEventListener("pageshow", (event) => {
      if (event.persisted) reset();
    });
    reset();
  }

  function collectionMetadata({ submission_id, sample_id, expected_revision, delivery_id }) {
    return { submission_id, sample_id, expected_revision, delivery_id };
  }

  function collectionStatus(states, entry) {
    return states.find((state) => String(state.sample_id) === entry.sample_id &&
      String(state.submission_id) === entry.submission_id && state.delivery_id === entry.delivery_id);
  }

  function savedCollectionUrl(remote) {
    if (!remote?.url) return null;
    const url = new URL(remote.url, location.href);
    return url.origin === location.origin ? url : null;
  }

  function directSendPending(entry) {
    return entry?.attempted === true && entry.directSend === true;
  }

  // Saved entries with readings are large. The server refuses a status request over 128 KiB or
  // 50 entries, so a batch ends before either limit, counting each entry as it would be sent in full.
  const STATUS_BATCH_ENTRIES = 50;
  const STATUS_BATCH_BYTES = 96 * 1024;

  function statusBatches(requests) {
    const encoder = new TextEncoder();
    const batches = [];
    let start = 0;
    let bytes = 0;
    requests.forEach((entry, index) => {
      const size = entry.sample_id === "" ? 64 :
        encoder.encode(JSON.stringify(entry.fields ? recoveryPayload(entry) : collectionMetadata(entry))).length + 1;
      if (index > start && (index - start >= STATUS_BATCH_ENTRIES || bytes + size > STATUS_BATCH_BYTES)) {
        batches.push([start, index]);
        start = index;
        bytes = 0;
      }
      bytes += size;
    });
    batches.push([start, requests.length]);
    return batches;
  }

  function recoveryPayload(entry) {
    return { ...collectionMetadata(entry), fields: { ...entry.fields, ...photos.fields(entry) } };
  }

  function deliveryBody(entry) {
    const body = new URLSearchParams();
    for (const name of FIELDS) {
      if (Object.hasOwn(entry.fields, name)) body.set(name, entry.fields[name]);
    }
    body.set("field_scope", entry.scope);
    if (entry.clockCheck?.proof?.token) {
      body.set("collection_clock_check", JSON.stringify(entry.clockCheck.proof));
    }
    setDeliveryClock(body);
    return photos.attach(body, entry);
  }

  async function checkPrintAccess(root, csrf, entry) {
    const signal = window.AbortSignal?.timeout?.(CONNECTION_TIMEOUT);
    const states = await checkRegistration(root, csrf, [collectionMetadata(entry)], signal).catch(() => null);
    return Array.isArray(states) ? collectionStatus(states, entry) : states;
  }

  function canPrintSaved(status) {
    return status?.owned === true && status.can_print_saved === true && status.state !== "recorded";
  }

  function bottleCamera(panel, form, bottle, submit) {
    const root = panel.querySelector("[data-bottle-camera]");
    if (!root || !form || !bottle || !submit) return;
    const start = root.querySelector("[data-field-camera-start]");
    let eligible = false;
    const canRead = () => eligible && !submit.disabled;

    const camera = window.vrBottleCamera?.(root, () => {
      (form.querySelector(".vr-filter-actions") || form).append(start);
      updateButton();
      start.hidden = false;
    });
    if (!camera) return;

    function updateButton() {
      start.disabled = !canRead() || camera.scanning(start);
    }

    start.addEventListener("click", () => camera.start(start, bottle, {
      canRead,
      fill(code) {
        bottle.value = code;
        bottle.dispatchEvent(new Event("input", { bubbles: true }));
        bottle.focus();
        form.requestSubmit(submit);
      },
    }));
    bottle.addEventListener("input", () => camera.announce(""));

    return (available) => {
      eligible = available;
      if (!eligible) camera.stop();
      updateButton();
    };
  }

  function preparation(root) {
    const panel = root.closest(".vr-table-card");
    const recovery = document.querySelector("[data-field-recovery]");
    const csrf = recovery.querySelector("[name=csrfmiddlewaretoken]").value;
    const scope = recovery.dataset.scope;
    const shipmentRevision = root.dataset.fieldShipmentRevision;
    const shipmentDetails = document.querySelector("[data-field-shipment-details]");
    const shipmentHeader = shipmentDetails?.closest("main").querySelector(".vr-page-header");
    const declarationPanel = document.querySelector("[data-field-shipment-declaration] details");
    const declarationStatus = root.querySelector("[data-field-declaration-preparation-status]");
    const declarationEntry = { submission_id: root.dataset.submissionId, expected_revision: shipmentRevision };
    const plannedPath = root.dataset.fieldPlannedUrl || location.pathname;
    const filters = shipmentRevision ? null : panel.querySelector("form[role=search]");
    const closedNotice = document.getElementById("field-samples-closed");
    const scanner = panel.querySelector("[data-field-shipment-lookup]");
    const scannerHint = panel.querySelector("[data-field-shipment-bottle-hint]");
    const scannerStatus = panel.querySelector("[data-field-shipment-bottle-status]");
    const bottle = (scanner || filters)?.elements.namedItem("bottle_code");
    const apply = filters?.querySelector("button[type=submit]");
    const applyLabel = apply?.textContent;
    const openPrepared = scanner?.querySelector("button[type=submit]");
    const camera = bottleCamera(panel, scanner || filters, bottle, openPrepared || apply);
    const dialog = document.getElementById("vr-form-dialog");
    const select = panel.querySelector("[data-vr-select-all=field_samples]");
    const button = root.querySelector("[data-field-prepare]");
    const status = root.querySelector("[data-field-preparation-status]");
    const items = new Map(Array.from(panel.querySelectorAll("[data-field-plan]"), (row) => {
      const link = row.querySelector("a.vr-row-link");
      return [link.href, {
        link, box: row.querySelector("input[name=field_samples]"),
        ready: row.querySelector("[data-field-plan-ready]"), ...row.dataset,
      }];
    }));
    const available = new Map();
    const boundIdentity = window.vrFieldIdentity?.matches(scope, root.dataset.verifiedAt) && window.vrFieldIdentity.current();
    // Connected searches still work without an offline grant. Use the sign-in
    // from the page, even when its response arrives after a lab switch.
    const searchSignInChanged = () => Boolean(root.dataset.signIn) && !window.vrFieldIdentity?.sameSignIn(root.dataset.signIn);
    const sessionChanged = () => boundIdentity && (!window.vrFieldIdentity.matches(scope, root.dataset.verifiedAt) ||
      !window.vrFieldIdentity.sameSignIn(boundIdentity.loginMarker));
    const eligible = Array.from(items.values()).filter((item) => item.ready);
    const offlineUntil = Number(root.dataset.offlineUntil);
    const elapsed = elapsedTimer();
    let serverBase = Number(root.dataset.serverNow);
    let active;
    let declarationReady = false;
    let pending = "";
    let recheck = false;
    let blocked = "";
    let searchBlocked = false;
    let identityError;
    let result = "";
    let bottleMessage = "";
    let scanned;
    let expiryTimer;
    let generation = 0;

    preparations.set(recovery, {
      inUse: () => Boolean(pending) || Array.from(available.values()).some((record) => !record.durable),
      retire(entry, restoreFocus) {
        const item = Array.from(items.values()).find(({ sampleId, submissionId }) =>
          sampleId === entry.sample_id && submissionId === entry.submission_id);
        if (!item) return false;
        const row = item.link.closest("tr");
        const focused = document.activeElement;
        remove(item, PREPARATION_STALE, true);
        items.delete(item.link.href);
        const index = eligible.indexOf(item);
        if (index !== -1) eligible.splice(index, 1);
        row.hidden = true;
        render();
        if (row.contains(focused) && [focused, document.body].includes(document.activeElement)) restoreFocus();
        return true;
      },
    });

    const now = () => serverBase + elapsed();
    const sameWindow = (verifiedAt, until) =>
      String(verifiedAt) === root.dataset.verifiedAt && Number(until) === offlineUntil;
    const selected = () => eligible.filter((item) => shipmentRevision ? !available.get(item)?.durable : item.box?.checked);
    const refreshActive = (state) => {
      if (active?.form.isConnected) {
        forms.get(active.form)?.preparedOnline(state);
      } else {
        active = null;
      }
    };

    function renderScanner(offline, hasCodes) {
      const canScan = hasCodes && !blocked && !pending;
      bottle.disabled = !canScan;
      openPrepared.disabled = !canScan;
      if (canScan && bottleMessage) {
        bottle.setAttribute("aria-invalid", "true");
      } else {
        bottle.removeAttribute("aria-invalid");
      }
      let hint;
      if (!eligible.length) {
        hint = "No uncollected samples have requested tests. Open a row while connected to see what is missing.";
      } else if (hasCodes) {
        hint = "You can find only forms prepared for this shipment in this tab.";
      } else if (available.size) {
        hint = "No forms prepared in this tab have bottle codes.";
      } else {
        hint = offline ? "Reconnect and prepare this shipment before looking up a bottle." :
          "Prepare this shipment in this tab before looking up a bottle.";
      }
      const message = blocked || pending || bottleMessage || hint;
      if (scannerStatus.textContent !== message) {
        scannerStatus.textContent = message;
      }
    }

    function render() {
      const count = available.size;
      const checked = selected().length;
      const offline = !navigator.onLine;
      const hasCodes = Array.from(available.values()).some(({ bottleCodes }) => bottleCodes.size);
      const canSelect = !blocked && !pending && !offline;
      if (filters) {
        filters.elements.namedItem("q").disabled = offline || searchBlocked;
        apply.textContent = offline ? "Open prepared sample" : applyLabel;
        apply.disabled = searchBlocked || (offline && Boolean(blocked || pending || !count));
        bottle.disabled = apply.disabled;
      }
      if (scanner) {
        renderScanner(offline, hasCodes);
      }
      camera?.(scanner || offline ? hasCodes && !blocked :
        blocked !== PREPARATION_REVOKED && blocked !== PREPARATION_UNVERIFIED);
      if (select) {
        select.disabled = !canSelect || !Array.from(items.values()).some(({ box }) => box);
      }
      const canPrepareDeclaration = declarationPanel?.isConnected && !declarationReady;
      root.hidden = !shipmentRevision && !items.size && !offline && !searchBlocked;
      button.hidden = !items.size && !declarationPanel?.isConnected;
      button.disabled = !canSelect || !checked && !canPrepareDeclaration;
      if (declarationStatus) declarationStatus.hidden = Boolean(blocked);
      for (const item of items.values()) {
        if (item.box) {
          item.box.disabled = !canSelect;
        }
        if (item.ready) {
          const record = available.get(item);
          item.ready.hidden = !record;
          item.ready.textContent = record && !record.durable ? "Ready in this tab only" : "Ready offline";
        }
      }
      let text;
      if (shipmentRevision) {
        const countText = `${count} of ${eligible.length} eligible ${eligible.length === 1 ? "sample" : "samples"} ready offline.`;
        text = [countText, result].filter(Boolean).join(" ");
      } else {
        const ready = count ? `${count} ${count === 1 ? "sample" : "samples"} ready offline.` : "";
        const offlineHint = count ? "Enter a planned bottle code to open a prepared sample." :
          "Reconnect to prepare samples before looking up a bottle offline.";
        const hint = offline ? bottleMessage || offlineHint :
          result || (count ? "" : "Select samples to prepare before disconnecting.");
        text = [ready, offline && result, hint].filter(Boolean).join(" ");
      }
      if (!blocked && !pending && Array.from(available.values()).some((record) => !record.durable)) {
        text += " Some forms are available only in this tab. Keep it open.";
      }
      text = blocked || pending || text;
      if (status.textContent !== text) {
        status.textContent = text;
      }
    }

    function forget(item, revision) {
      preparedWork?.forget(scope, root.dataset.verifiedAt, item?.submissionId, item?.sampleId, revision).catch(() => {});
    }

    function remove(item, message = PREPARATION_STALE, preserve = false) {
      if (message === PREPARATION_STALE) forget(item, available.get(item)?.entry.expected_revision);
      available.delete(item);
      if (active?.item === item) {
        const error = active.block(message, preserve && (() => preserveObservations(active.form)));
        if (message === PREPARATION_UNVERIFIED) identityError = error;
        if (!active.form.isConnected) {
          active = null;
        }
      }
    }

    function block(message, preserve = false, forgetShipment = true) {
      if (blocked === PREPARATION_REVOKED) return;
      blocked = message;
      if (message === SHIPMENT_CHANGED) {
        declarationReady = false;
        declarationPanel?.dispatchEvent(new Event("vr:field-shipment-changed"));
        if (forgetShipment) forget({ submissionId: declarationEntry.submission_id }, shipmentRevision);
      }
      // A lab switch in another tab also makes this page unverified. Block
      // the tab, but leave stored plans to the registration and revision checks.
      available.clear();
      if (active) {
        remove(active.item, message, preserve);
      }
      render();
    }

    function watchExpiry(serverNow) {
      if (Number.isFinite(Number(serverNow))) {
        serverBase = Math.max(serverBase, Number(serverNow) - elapsed());
      }
      clearTimeout(expiryTimer);
      if (blocked) {
        return;
      }
      const remaining = offlineUntil - now();
      if (remaining > 0) {
        expiryTimer = setTimeout(watchExpiry, Math.min(remaining, 2147483647));
      } else {
        block(offlineUntil && offlineUntil === Number(root.dataset.verifiedAt) ?
          "The laboratory has disabled preparing field work for offline use." : PREPARATION_EXPIRED, true);
      }
    }

    function closeSampleList(state) {
      // The registration denial can arrive after the login cookie disappears.
      if (state === REVOKED) closedNotice.querySelector("[data-vr-notice-text]").textContent = PREPARATION_REVOKED;
      if (!panel.isConnected) return;
      const focused = [panel, shipmentHeader, shipmentDetails].some(part => part?.contains(document.activeElement));
      if (shipmentHeader) {
        shipmentHeader.querySelectorAll("nav, .vr-page-meta, .vr-page-intro").forEach(part => part.remove());
        shipmentDetails.remove();
        updateShipmentReview();
      }
      panel.remove();
      closedNotice.hidden = false;
      // A dialog can no longer return focus to the row or Columns button.
      const modal = closedNotice.closest("[inert]") ? dialog : document.querySelector("#vr-columns-dialog[aria-modal=true]");
      if (modal) {
        modal.addEventListener("hidden.bs.modal", () => closedNotice.focus(), { once: true });
      } else if (focused) {
        closedNotice.focus();
      }
    }

    function accessFailure(state) {
      searchBlocked ||= state === REVOKED || searchSignInChanged();
      if (searchBlocked && closedNotice) closeSampleList(state);
      // The cookie can disappear first. The private form is already gone, but its
      // exact error can still receive the server's more specific reason.
      if (state === REVOKED && identityError?.isConnected) identityError.data = PREPARATION_REVOKED;
      block(state === REVOKED ? PREPARATION_REVOKED : PREPARATION_UNVERIFIED);
    }

    function unavailable(item) {
      if (shipmentRevision) {
        block(SHIPMENT_CHANGED);
      } else {
        remove(item);
      }
    }

    function finishRequest() {
      pending = "";
      if (recheck) {
        recheck = false;
        verify();
      } else {
        render();
      }
    }

    async function fetchPlan(item) {
      const start = performance.now();
      try {
        const response = await fetch(item.link.href, {
          credentials: "same-origin", redirect: "manual", cache: "no-store",
          headers: { "X-VR-Form": "1", [SCOPE_HEADER]: scope },
          signal: AbortSignal.timeout(CONNECTION_TIMEOUT),
        });
        const html = response.status === 200 ? await response.text() : "";
        return { response, html, elapsed: Math.ceil(performance.now() - start) };
      } catch {
        return null;
      }
    }

    async function readPlan(item, fetched, run) {
      if (!fetched) return null;
      const { response, html } = fetched;
      // This endpoint reports revocation only after checking the request's original
      // scope. Clearing its cookie can block the page before the response arrives.
      if (response.status === 403 && response.headers.get("X-Field-Collection-State") === REVOKED) {
        await denyAccess(scope, REVOKED);
        return null;
      }
      if (blocked || run !== generation) return null;
      const destination = response.headers.get("HX-Redirect");
      if (response.type === "opaqueredirect" || response.status === 401 || response.status === 403 ||
          destination && new URL(destination, location.href).pathname !== plannedPath) {
        await denyAccess(scope, response.headers.get("X-Field-Collection-State"));
        return null;
      }
      if (response.status !== 200) {
        if (response.status === 404 || destination) {
          unavailable(item);
        } else if (response.status < 500) {
          remove(item);
        }
        return null;
      }
      if (!html) {
        return null;
      }
      const page = new DOMParser().parseFromString(html, "text/html").querySelector("[data-vr-form-page]");
      const collection = page?.querySelector("[data-field-collection]");
      const form = collection?.querySelector("form");
      if (!form || new URL(page.dataset.vrFormUrl, location.href).href !== item.link.href ||
          collection.dataset.bound !== "false" || collection.dataset.submissionId !== item.submissionId ||
          collection.dataset.sampleId !== item.sampleId) {
        unavailable(item);
        return null;
      }
      if (collection.dataset.scope !== scope || form.elements.namedItem("field_scope")?.value !== scope ||
          !sameWindow(collection.dataset.verifiedAt, collection.dataset.offlineUntil)) {
        accessFailure(UNVERIFIED);
        return null;
      }
      if (shipmentRevision && collection.dataset.revision !== shipmentRevision) {
        block(SHIPMENT_CHANGED, true);
        return null;
      }
      watchExpiry(Number(collection.dataset.serverNow) + fetched.elapsed);
      const delivery = form.elements.namedItem("delivery_id")?.value;
      if (blocked || !UUID.test(delivery) || !/^[1-9]\d*$/.test(collection.dataset.revision)) {
        return null;
      }
      const containers = JSON.parse(collection.dataset.savedPlan || "{}").containers || [];
      return {
        page, form, bottleCodes: new Set(containers.flatMap((container) => container.bottle_codes || [])),
        entry: { submission_id: item.submissionId, sample_id: item.sampleId,
          expected_revision: collection.dataset.revision, delivery_id: delivery },
      };
    }

    async function prepare(item, run) {
      const plan = await readPlan(item, await fetchPlan(item), run);
      if (!plan || blocked || run !== generation || !items.has(item.link.href)) {
        return false;
      }
      // Keep markup in memory instead of a document tree and a time-zone option node per zone
      // for every prepared sample. Reuse this page's CSRF token when opening it.
      plan.form.elements.namedItem("csrfmiddlewaretoken").removeAttribute("value");
      const html = plan.page.outerHTML;
      // The durable copy contains only the sample's plan and its unbound local form.
      // Never persist page help, flash messages, other navigation, or CSRF/clock proofs.
      const collection = plan.form.closest("[data-field-collection]");
      const planPanel = collection.previousElementSibling;
      let durable = false;
      if (preparedWork && boundIdentity && planPanel?.matches("section.card") && await window.vrFieldLaunchReady) {
        plan.form.elements.namedItem("csrfmiddlewaretoken").remove();
        const clockProof = plan.form.elements.namedItem("collection_clock_check");
        if (clockProof) {
          clockProof.removeAttribute("value");
          clockProof.removeAttribute("data-field-clock-server-now");
        }
        collection.querySelector("[data-field-collection-clock]")?.remove();
        // Reopened forms use the offline shell's verified identity.
        delete collection.dataset.signIn;
        plan.form.setAttribute("method", "dialog");
        plan.form.removeAttribute("action");
        plan.form.querySelector("button[type=submit]")?.remove();
        plan.form.querySelector(".vr-form-actions a")?.remove();
        collection.dataset.fieldLocalOnly = "";
        collection.dataset.fieldPrepared = "";
        durable = await preparedWork.remember({
          scope, verifiedAt: root.dataset.verifiedAt, ...plan.entry, revision: collection.dataset.revision,
          sample: collection.dataset.clientSampleId, shipment: collection.dataset.submissionNumber,
          url: item.link.pathname, html: planPanel.outerHTML + collection.outerHTML,
        }, now(), offlineUntil, boundIdentity.loginMarker).catch(() => false);
      }
      if (!items.has(item.link.href)) {
        if (durable) forget(item, plan.entry.expected_revision);
        return false;
      }
      if (blocked || run !== generation || sessionChanged()) {
        return false;
      }
      available.set(item, { html, bottleCodes: plan.bottleCodes, entry: plan.entry, durable });
      return true;
    }

    async function prepareDeclaration(run) {
      // The lab can change while the offline worker starts or the revision check runs.
      function current() {
        if (blocked || run !== generation || !declarationPanel.isConnected || !navigator.onLine) return false;
        if (!sessionChanged()) return true;
        accessFailure(UNVERIFIED);
        return false;
      }
      if (!preparedWork || !boundIdentity || !await window.vrFieldLaunchReady || !current()) return;
      // Check the displayed revision even when there are no collection forms to fetch.
      const check = await readRegistration(recovery, csrf, [], AbortSignal.timeout(CONNECTION_TIMEOUT), false, [declarationEntry]);
      if (!current()) return;
      if (!sameWindow(check.verified_at, check.offline_until)) {
        accessFailure(UNVERIFIED);
        return;
      }
      watchExpiry(check.server_now);
      if (blocked || !check.shipment_revisions) return;
      if (check.shipment_revisions[declarationEntry.submission_id] !== shipmentRevision) {
        block(SHIPMENT_CHANGED);
        return;
      }
      // An empty sample ID is reserved for the read-only shipment. No form, private
      // navigation, session proof or local observation belongs in its stored markup.
      const saved = await preparedWork.remember({
        scope, verifiedAt: root.dataset.verifiedAt, ...declarationEntry, revision: shipmentRevision,
        // The array sorts beyond the original sample-only label index range.
        // Older open tabs continue to see only their compatible collection forms.
        sample_id: "", sample: [], delivery_id: "", shipment: root.dataset.submissionNumber,
        loadedAt: Date.parse(declarationPanel.querySelector("time").dateTime),
        url: document.querySelector("[data-field-review-url]").dataset.fieldReviewUrl, html: declarationPanel.outerHTML,
      }, now(), offlineUntil, boundIdentity.loginMarker);
      return saved && !blocked && run === generation && !sessionChanged();
    }

    async function verify() {
      watchExpiry();
      const opened = active?.form.isConnected ? active : null;
      const retained = opened?.form.hasAttribute("data-field-transcription");
      if (!navigator.onLine) {
        if (opened && await lookup(scope, key({ scope, ...opened.entry })).catch(() => null) === REVOKED) {
          accessFailure(REVOKED);
        }
        render();
        return;
      }
      if (pending) {
        recheck = true;
        return;
      }
      if (!available.size && !retained) {
        render();
        return;
      }
      pending = "Checking prepared samples…";
      refreshActive(null);
      render();
      const records = Array.from(available);
      if (retained) {
        records.push([opened.item, opened]);
      }
      const run = generation;
      let connected = false;
      try {
        for (let start = 0; start < records.length; start += 50) {
          if (searchSignInChanged()) {
            accessFailure(UNVERIFIED);
            return;
          }
          const batch = records.slice(start, start + 50);
          const check = await readRegistration(recovery, csrf, batch.map(([, { entry }]) => entry),
            AbortSignal.timeout(CONNECTION_TIMEOUT));
          if (run !== generation || check === REVOKED || check === UNVERIFIED) {
            return;
          }
          if (!sameWindow(check.verified_at, check.offline_until)) {
            accessFailure(UNVERIFIED);
            return;
          }
          watchExpiry(check.server_now);
          for (const [item, { entry }] of batch) {
            if (!items.has(item.link.href)) continue;
            const plan = collectionStatus(check.entries, entry);
            if (item === active?.item && active.form.hasAttribute("data-field-transcription")) {
              if (!plan?.owned) {
                remove(item);
              }
            } else if (shipmentRevision && plan?.state !== "open") {
              block(SHIPMENT_CHANGED, plan?.owned);
              return;
            } else if (plan?.state !== "open") {
              remove(item, PREPARATION_STALE, plan?.owned);
              result = "Some prepared samples changed. Reopen them online to see the current plans.";
            }
          }
        }
        connected = true;
      } catch (error) {
        // Keep eligible copies for a transport outage. Definitive denials clear them above.
      } finally {
        if (run === generation) {
          refreshActive(connected);
          finishRequest();
        }
      }
    }

    if (closedNotice && root.dataset.signIn) {
      // Catch row links before the document's form dialog, even if the
      // browser has not yet reported a cookie change in the other tab.
      function guardList(event) {
        if (event.type === "contextmenu" && !event.target.closest?.("a[href]")) return;
        const shipmentLink = shipmentHeader?.contains(event.target) && event.target.closest("a");
        if (!(shipmentLink || declarationPanel?.contains(event.target) || panel.contains(event.target)) ||
            !searchSignInChanged()) return;
        event.preventDefault();
        event.stopPropagation();
        accessFailure(UNVERIFIED);
      }
      for (const type of ["click", "auxclick", "contextmenu", "submit"]) {
        window.addEventListener(type, guardList, true);
      }
    }

    (scanner || filters)?.addEventListener("submit", (event) => {
      if (!scanner && navigator.onLine && !searchBlocked) return;
      event.preventDefault();
      watchExpiry();
      if (blocked || pending || !available.size) return;
      const code = bottle.value.trim().toUpperCase();
      for (const [item, record] of available) {
        if (record.bottleCodes.has(code)) {
          bottleMessage = "";
          if (scanner) {
            scanned = { item, code, record };
          }
          render();
          // Open through the guarded row link, then return the scanner to the code field.
          dialog.addEventListener("hidden.bs.modal", () => {
            scanned = null;
            if (bottle.isConnected && !bottle.disabled) {
              bottle.focus();
              bottle.select();
            } else {
              scannerStatus?.focus();
            }
          }, { once: true });
          item.link.click();
          return;
        }
      }
      bottleMessage = code ?
        scanner ? "No form prepared for this shipment matches this bottle code. Check the label and the ready samples below." :
          "No prepared sample matches this bottle code. Check the label or reconnect to search all planned samples." :
        "Enter the full code printed on the bottle label.";
      render();
      bottle.focus();
      bottle.select();
    });

    if (scanner) {
      scanner.hidden = scannerHint.hidden = scannerStatus.hidden = false;
      bottle.addEventListener("input", () => {
        if (bottleMessage) {
          bottleMessage = "";
          render();
        }
      });
    }

    button.addEventListener("click", async () => {
      watchExpiry();
      if (blocked || pending || !navigator.onLine) {
        return;
      }
      const batch = selected();
      const run = generation;
      pending = shipmentRevision ? "Preparing shipment…" : "Preparing selected samples…";
      result = "";
      render();
      let failed = 0;
      try {
        if (declarationPanel?.isConnected && !declarationReady) {
          declarationStatus.textContent = "";
          declarationReady = Boolean(await prepareDeclaration(run).catch(() => false));
          if (run === generation && !blocked) {
            declarationStatus.textContent = declarationReady ? "Shipment declaration ready offline." :
              "The declaration is available only in this tab. Keep it open, or try preparing the shipment again.";
          }
        }
        for (let start = 0; start < batch.length && !blocked && navigator.onLine && run === generation; start += 4) {
          if (searchSignInChanged()) {
            accessFailure(UNVERIFIED);
            break;
          }
          const outcomes = await Promise.allSettled(batch.slice(start, start + 4).map((item) => prepare(item, run)));
          failed += outcomes.filter((outcome) => outcome.value !== true).length;
        }
      } finally {
        if (run === generation) {
          if (failed || !navigator.onLine) {
            result = shipmentRevision ? "Reconnect and prepare the shipment again to retry the remaining samples." :
              "Some selected samples could not be prepared. Reconnect or check their collection plans and try again.";
          }
          finishRequest();
        }
      }
    });

    document.addEventListener("change", (event) => {
      if (event.target === select || event.target.name === "field_samples") {
        render();
      }
    });

    document.addEventListener("vr:form-load", async (event) => {
      const { url, source, transportFailed, show, fail } = event.detail;
      const item = items.get(url);
      const scan = scanned?.item === item ? scanned : null;
      if (!item || item.link !== source) return;
      // Try again lives in the dialog, outside the list that opened it.
      if (searchSignInChanged()) accessFailure(UNVERIFIED);
      if (!searchBlocked && navigator.onLine && !transportFailed && !scan) return;
      event.preventDefault();
      watchExpiry();
      const record = available.get(item);
      if (!record || blocked || pending) {
        fail(blocked || pending || (navigator.onLine ?
          "The collection plan could not be loaded. Check the connection and try again." : PREPARATION_MISSING));
        return;
      }
      if (scan && scan.record !== record) {
        fail(PREPARATION_STALE);
        return;
      }
      if (scan && navigator.onLine) {
        // A connected scan opens the current server form only after rechecking
        // the prepared revision and bottle. The dialog stays on this shipment.
        const run = generation;
        const fetched = await fetchPlan(item);
        if (fetched && ![408, 502, 503, 504].includes(fetched.response.status)) {
          const plan = await readPlan(item, fetched, run).catch(() => null);
          if (plan && !plan.bottleCodes.has(scan.code)) {
            block(SHIPMENT_CHANGED);
          }
          if (!plan || blocked || pending || available.get(item) !== record || run !== generation) {
            fail(blocked || pending || "The collection plan could not be verified. Check the connection and try again.");
          } else {
            active = { item, form: plan.form, entry: plan.entry, block: show(plan.page) };
          }
          return;
        }
      }
      const guard = await lookup(scope, key({ scope, ...record.entry })).catch(() => null);
      watchExpiry();
      if (guard === REVOKED) {
        accessFailure(REVOKED);
      }
      if (blocked || pending || available.get(item) !== record || guard === null) {
        fail(blocked || pending || (guard === null ? STORAGE_UNAVAILABLE : PREPARATION_STALE));
        return;
      }
      const template = document.createElement("template");
      template.innerHTML = record.html;
      const page = document.importNode(template.content.firstElementChild, true);
      const collection = page.querySelector("[data-field-collection]");
      collection.dataset.fieldPrepared = "";
      collection.dataset.serverNow = String(now());
      const form = collection.querySelector("form");
      form.elements.namedItem("csrfmiddlewaretoken").value = csrf;
      active = { item, form, entry: record.entry, block: show(page) };
    });

    // Normal connected opens still use the live server form. A denial or vanished row
    // observed on that path must take precedence over the offline copy.
    function requestedItem(detail, path) {
      return detail.elt.id === "vr-form-dialog" && path && items.get(new URL(path, location.href).href);
    }

    document.addEventListener("htmx:configRequest", (event) => {
      const detail = event.detail;
      const item = requestedItem(detail, detail.path);
      if (item && (shipmentRevision || available.has(item))) {
        detail.headers[SCOPE_HEADER] = scope;
        detail.timeout = CONNECTION_TIMEOUT;
      }
    });
    document.addEventListener("htmx:beforeOnLoad", (event) => {
      const { xhr, pathInfo } = event.detail;
      const item = requestedItem(event.detail, pathInfo?.requestPath);
      if (!item || !shipmentRevision && !available.has(item)) {
        return;
      }
      const destination = xhr.getResponseHeader("HX-Redirect");
      if (xhr.status === 401 || xhr.status === 403 ||
          destination && new URL(destination, location.href).pathname !== plannedPath) {
        denyAccess(scope, xhr.getResponseHeader("X-Field-Collection-State"));
      } else if (xhr.status === 404 || destination) {
        unavailable(item);
        render();
      }
    });

    document.addEventListener("vr:form-ready", (event) => {
      const page = event.target.querySelector("[data-vr-form-page]");
      const collection = page?.querySelector("[data-field-collection]");
      if (collection?.hasAttribute("data-field-prepared")) {
        return;
      }
      const item = page && items.get(new URL(page.dataset.vrFormUrl, location.href).href);
      const existing = available.get(item);
      if (!item || !existing && !shipmentRevision) {
        return;
      }
      if (collection && (collection.dataset.scope !== scope || !sameWindow(collection.dataset.verifiedAt, collection.dataset.offlineUntil))) {
        accessFailure(UNVERIFIED);
      } else if (shipmentRevision && (collection || item.ready) && collection?.dataset.revision !== shipmentRevision) {
        block(SHIPMENT_CHANGED, Boolean(collection));
      } else if (existing && collection?.dataset.revision !== existing.entry.expected_revision) {
        remove(item);
        render();
      }
    });
    document.addEventListener("vr:field-plans-changed", (event) => {
      const change = event.detail;
      if (shipmentRevision && !blocked && change?.scope === scope && change.verifiedAt === root.dataset.verifiedAt &&
          change.submissionId === declarationEntry.submission_id && !change.sampleId &&
          (!change.revision || +change.revision >= +shipmentRevision)) {
        block(SHIPMENT_CHANGED, change.owned, false);
      }
    });
    document.addEventListener("vr:field-access-denied", (event) => {
      if (event.detail.scope === scope) {
        accessFailure(event.detail.state);
      }
    });
    document.addEventListener("vr:field-identity-changed", () => {
      if ((searchSignInChanged() || sessionChanged()) && blocked !== PREPARATION_REVOKED) {
        accessFailure(UNVERIFIED);
      }
    });
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") {
        verify();
      }
    });
    window.addEventListener("focus", verify);
    window.addEventListener("online", verify);
    window.addEventListener("offline", () => {
      bottleMessage = "";
      refreshActive(false);
      watchExpiry();
      render();
    });
    window.addEventListener("pagehide", () => {
      generation++;
      clearTimeout(expiryTimer);
      available.clear();
      if (active) {
        remove(active.item, PREPARATION_MISSING);
      }
      pending = "";
      recheck = false;
      result = "";
      bottleMessage = "";
    });
    window.addEventListener("pageshow", (event) => {
      if (event.persisted) {
        verify();
      }
    });
    panel.querySelectorAll("[data-field-selection]").forEach((control) => { control.hidden = false; });
    if (searchSignInChanged()) accessFailure(UNVERIFIED);
    watchExpiry();
    render();
  }

  function preserveObservations(form) {
    if (!form.hasAttribute("data-field-transcription")) {
      form.setAttribute("data-field-transcription", "");
      form.querySelector(".vr-form-actions").hidden = true;
      const note = document.createElement("p");
      note.className = "vr-form-note";
      note.textContent = "Copy any unsaved details before closing this form.";
      form.prepend(note);
      form.querySelectorAll("input, textarea, select, button").forEach((control) => {
        if (control.matches("textarea, input[type=text]")) {
          control.readOnly = true;
        } else {
          control.disabled = true;
          control.tomselect?.disable();
        }
      });
      forms.get(form)?.update();
    }
    return form;
  }

  function values(form) {
    const data = new FormData(form);
    const fields = {};
    for (const name of FIELDS) {
      if (data.has(name) && (name !== "device_position" || data.get(name))) {
        fields[name] = data.get(name);
      }
    }
    // The draft, the printed copy, the recovery check and the delivery keep the prepared text,
    // never the raw text, so padding cannot grow them. The server prepares text the same way.
    for (const name of PREPARED_FIELDS) {
      if (Object.hasOwn(fields, name)) {
        fields[name] = prepared(fields[name]);
      }
    }
    // Readings and steps the sampler did not enter are not part of the collection. A reading
    // is in use when it has a value, time or instrument; its default unit alone is not input.
    for (const { key } of FIELD_DATA_PARAMETERS) {
      const names = READING_PARTS.map((part) => `reading_${key}_${part}`);
      if (!["value", "measured_at", "instrument"].some((part) => prepared(fields[`reading_${key}_${part}`]))) {
        names.forEach((name) => delete fields[name]);
      }
    }
    for (const name of FIELD_DATA_FIELDS) {
      if (fields[name] === "") {
        delete fields[name];
      }
    }
    return fields;
  }

  function sameFields(first, second) {
    return FIELDS.every((name) => first[name] === second[name]);
  }

  function isReadyToSend(row) {
    return row?.readyToSend === true && !row.attempted;
  }

  function isQueuedForDelivery(row) {
    return isReadyToSend(row) && Boolean(row.queuedFor?.signInKey);
  }

  function setDeliveryClock(formData) {
    const sentAt = new Date();
    const offset = -sentAt.getTimezoneOffset();
    if (Number.isFinite(sentAt.getTime()) && Number.isInteger(offset)) {
      formData.set("device_sent_at", sentAt.toISOString());
      formData.set("device_utc_offset_minutes", String(offset));
    }
  }

  function commitDates(form) {
    form.querySelectorAll("input[data-vr-date]").forEach((input) => input.vrDateField?.commit());
  }

  function restore(form, fields) {
    for (const name of FIELDS) {
      if (name.endsWith("_occurrence") || !Object.hasOwn(fields, name)) {
        continue;
      }
      const field = form.elements.namedItem(name);
      const value = fields[name];
      if (field) {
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

  function readDevicePosition(value) {
    if (!value) {
      return null;
    }
    try {
      const { latitude, longitude, accuracy_m, captured_at } = JSON.parse(value);
      const numbers = [latitude, longitude, accuracy_m];
      if (numbers.every((number) => typeof number === "string" && POSITION_NUMBER.test(number) &&
          Number.isFinite(Number(number))) &&
          Math.abs(Number(latitude)) <= 90 && Math.abs(Number(longitude)) <= 180 && Number(accuracy_m) >= 0 &&
          typeof captured_at === "string" && POSITION_TIMESTAMP.test(captured_at) &&
          Number.isFinite(Date.parse(captured_at)) && new Date(captured_at).toISOString() === captured_at) {
        return { latitude, longitude, accuracy_m, captured_at };
      }
    } catch {
      // Keep the original value in the form so it can be removed or replaced.
    }
    return null;
  }

  function showDevicePosition(reading, position) {
    if (!reading) {
      return;
    }
    reading.hidden = !position;
    reading.querySelectorAll("[data-field-position-value]").forEach((target) => {
      const name = target.dataset.fieldPositionValue;
      const value = position?.[name] || "";
      if (name === "captured_at") {
        target.textContent = value.replace("T", " ").replace(/Z$/, "");
        if (value) {
          target.dateTime = value;
        } else {
          target.removeAttribute("datetime");
        }
      } else {
        target.textContent = value;
      }
    });
  }

  function collectionPosition(form, blocked, refreshForm, checkAccess) {
    const section = form.querySelector("[data-field-position]");
    const input = form.elements.namedItem("device_position");
    if (!section || !input) {
      return null;
    }
    const capture = section.querySelector("[data-field-position-capture]");
    const remove = section.querySelector("[data-field-position-remove]");
    const cancel = section.querySelector("[data-field-position-cancel]");
    const status = section.querySelector("[data-field-position-status]");
    const reading = section.querySelector("[data-field-position-reading]");
    const canLocate = window.isSecureContext && typeof navigator.geolocation?.getCurrentPosition === "function";
    const active = () => form.isConnected && !form.hidden && !form.closest("[inert], [data-field-transcription]");
    let pending;
    let message = "";

    function update() {
      const inactive = !active();
      const locked = blocked() || inactive;
      const position = readDevicePosition(input.value);
      if (locked && pending) {
        pending = undefined;
        if (!inactive) {
          message = position ? "Position capture interrupted. The previous reading is still attached." :
            "Position capture interrupted. Try again when the collection is ready.";
        }
      }
      section.hidden = form.hidden || (form.hasAttribute("data-field-transcription") && !input.value);
      capture.hidden = inactive || !canLocate;
      capture.textContent = input.value ? "Replace device position" : "Capture device position";
      capture.setAttribute("aria-disabled", String(locked || Boolean(pending)));
      remove.hidden = inactive || !input.value;
      remove.disabled = locked || Boolean(pending);
      cancel.hidden = !pending;
      showDevicePosition(reading, position);
      const text = pending ? "Getting device position…" : message ||
        (position ? "Device position attached to this collection." :
          input.value ? (canLocate ? "Replace or remove the unreadable device position." :
            "Remove the unreadable device position.") :
          canLocate ? "Attach this device’s position to the collection and its custody sheet." :
            "Position is unavailable in this browser. You can continue without it.");
      if (status.textContent !== text) {
        status.textContent = text;
      }
    }

    function setReading(value) {
      input.value = value;
      input.dispatchEvent(new Event("change", { bubbles: true }));
      refreshForm();
    }

    capture.addEventListener("click", () => {
      if (!canLocate || pending || !active() || !checkAccess() || blocked()) {
        return;
      }
      const request = Symbol();
      pending = request;
      message = "";
      refreshForm();

      function finish(value, failure) {
        if (pending !== request) {
          return;
        }
        pending = undefined;
        // A lab switch must close the form even if offline access just expired.
        const isActive = active();
        if (isActive && !checkAccess()) return;
        if (!isActive || blocked()) {
          refreshForm();
          return;
        }
        const returnFocus = document.activeElement === cancel;
        if (readDevicePosition(value)) {
          setReading(value);
        } else {
          message = failure + (readDevicePosition(input.value) ?
            " The previous reading is still attached." :
            input.value ? " Remove the unreadable position before continuing." : " You can continue without a position.");
          refreshForm();
        }
        if (returnFocus) {
          capture.focus();
        }
      }

      try {
        navigator.geolocation.getCurrentPosition(({ coords, timestamp }) => {
          const capturedAt = new Date(timestamp);
          if (!Number.isFinite(timestamp) || !Number.isFinite(capturedAt.getTime()) ||
              ![coords.latitude, coords.longitude, coords.accuracy].every(Number.isFinite)) {
            finish("", POSITION_UNAVAILABLE);
            return;
          }
          finish(JSON.stringify({
            latitude: String(coords.latitude),
            longitude: String(coords.longitude),
            accuracy_m: String(coords.accuracy),
            captured_at: capturedAt.toISOString(),
          }), POSITION_UNAVAILABLE);
        }, ({ code }) => {
          const failure = code === 1 ? "Location permission was denied." :
            code === 3 ? "The device position request timed out." : POSITION_UNAVAILABLE;
          finish("", failure);
        }, { maximumAge: 0, timeout: POSITION_TIMEOUT, enableHighAccuracy: true });
      } catch {
        finish("", POSITION_UNAVAILABLE);
      }
    });

    remove.addEventListener("click", () => {
      if (pending || !active() || !checkAccess() || blocked()) {
        return;
      }
      message = "Device position removed.";
      setReading("");
      (canLocate ? capture : status).focus();
    });

    cancel.addEventListener("click", () => {
      if (!pending || !checkAccess()) {
        return;
      }
      pending = undefined;
      message = "Position capture canceled." + (readDevicePosition(input.value) ?
        " The previous reading is still attached." : "");
      refreshForm();
      capture.focus();
    });

    return { get pending() { return Boolean(pending); }, update };
  }

  function wallTime(value) {
    const match = /^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::(\d{2})(\.\d{1,6})?)?$/.exec(value.trim());
    if (!match) {
      return;
    }
    const [, date, minute, second = "00", fraction = ""] = match;
    const iso = `${date}T${minute}:${second}`;
    const millis = Date.parse(iso + "Z");
    if (Number.isFinite(millis) && new Date(millis).toISOString().startsWith(iso)) {
      return { millis, fraction: fraction.slice(1).padEnd(6, "0") };
    }
  }

  function offsetLabel(milliseconds) {
    const seconds = Math.abs(milliseconds / 1000);
    const pad = (number) => String(number).padStart(2, "0");
    return `UTC${milliseconds < 0 ? "-" : "+"}${pad(Math.floor(seconds / 3600))}:${pad(Math.floor(seconds / 60) % 60)}` +
      (seconds % 60 ? ":" + pad(seconds % 60) : "");
  }

  function zoneName(formatter, instant) {
    return formatter.formatToParts(instant).find((part) => part.type === "timeZoneName")?.value;
  }

  function zoneFormatter(zone, timeZoneName) {
    const key = zone + " " + timeZoneName;
    if (!zoneFormats.has(key)) {
      zoneFormats.set(key, new Intl.DateTimeFormat("en", { timeZone: zone, timeZoneName }));
    }
    return zoneFormats.get(key);
  }

  function zoneOffset(formatter, instant) {
    const label = zoneName(formatter, instant);
    if (label === "GMT") {
      return 0;
    }
    const match = /^GMT([+-])(\d{2}):(\d{2})(?::(\d{2}))?$/.exec(label);
    if (!match) {
      throw new RangeError("This browser cannot read the collection time zone offset.");
    }
    const [, sign, hours, minutes, seconds = 0] = match;
    return (sign === "-" ? -1 : 1) * (Number(hours) * 3600 + Number(minutes) * 60 + Number(seconds)) * 1000;
  }

  function localOccurrences(zone, wall) {
    const local = wallTime(wall);
    if (!zone || !local) {
      return;
    }
    const { millis, fraction } = local;
    try {
      const long = zoneFormatter(zone, "longOffset");
      const short = zoneFormatter(zone, "short");
      // Probe on both sides of a possible clock change, then keep only offsets that
      // actually map the candidate instant back to the entered local time.
      const offsets = new Set([zoneOffset(long, millis - DAY), zoneOffset(long, millis + DAY)]);
      return Array.from(offsets).sort((a, b) => b - a).flatMap((offset) => {
        const instant = millis - offset;
        if (zoneOffset(long, instant) !== offset) {
          return [];
        }
        const suffix = Number(fraction) ? "." + fraction : "";
        const iso = new Date(instant).toISOString().slice(0, 19) + suffix + "+00:00";
        const abbreviation = zoneName(short, instant);
        const label = (/^[A-Z]{2,6}$/.test(abbreviation) && abbreviation !== "UTC" ? abbreviation + ", " : "") +
          offsetLabel(offset);
        const epochMicroseconds = BigInt(instant) * 1000n + BigInt(fraction);
        return [{ iso, label, offset, epochMicroseconds }];
      });
    } catch (error) {
      // Only a successful lookup with no matching instant establishes a skipped time.
      return;
    }
  }

  function localSaveError(control) {
    const field = control.closest(".vr-field");
    const inputs = control.type === "radio" ? Array.from(field.querySelectorAll("input[type=radio]")) :
      [control.tomselect?.focus_node || control];
    const serverInvalid = new Set(inputs.filter((input) => input.getAttribute("aria-invalid") === "true"));
    const errorId = control.id + "_save_error";
    let saveError;
    return (message) => {
      // The bound form already describes its server errors through aria-describedby.
      if (message && Array.from(field.querySelectorAll(".vr-field-errors li"))
          .some((error) => error.textContent === message)) {
        inputs.forEach((input) => input.setAttribute("aria-invalid", "true"));
        message = "";
      }
      if (!message && !saveError) return;
      if (message) {
        if (!saveError) {
          saveError = document.createElement("div");
          saveError.className = "invalid-feedback d-block";
          saveError.id = errorId;
          field.append(saveError);
        }
        saveError.textContent = message;
      } else {
        saveError.remove();
        saveError = undefined;
      }
      for (const input of inputs) {
        const descriptions = (input.getAttribute("aria-describedby") || "").split(/\s+/)
          .filter((id) => id && id !== errorId);
        if (message) {
          descriptions.push(errorId);
          input.setAttribute("aria-invalid", "true");
        } else if (!serverInvalid.has(input) && !control.vrDateField?.error.textContent) {
          input.removeAttribute("aria-invalid");
        }
        input.setAttribute("aria-describedby", descriptions.join(" "));
      }
    };
  }

  // The preparation every free-text input of the readings block goes through, on this side and on
  // the server (commercial/field_readings.py prepare_text): remove leading and trailing spaces and
  // tabs (U+0020, U+0009) and nothing else. A no-break space, zero-width or byte-order character is
  // never trimmed, so it stays in the text and fails the format rule. An empty result means the
  // sampler entered nothing.
  function prepared(text) {
    return String(text ?? "").replace(/^[ \t]+|[ \t]+$/g, "");
  }

  // One strict grammar for a reading value, the same on the server (commercial/field_readings.py):
  // an optional sign, ASCII digits 0-9, and an optional fraction with digits. No exponent, no
  // trailing or leading point. At most 40 characters, 10 decimal places (trailing zeros do not
  // count) and 14 integer digits (leading zeros do not count). Read as text, never as a number.
  const READING_VALUE = /^([+-]?)([0-9]+)(?:\.([0-9]+))?$/;
  const READING_VALUE_LENGTH = 40;
  const INSTRUMENT_LENGTH = 120;
  const PRESERVATIVE_LENGTH = 160;
  const READING_DECIMAL_PLACES = 10;
  const READING_INTEGER_DIGITS = 14;
  const NON_NEGATIVE_READINGS = ["residual_chlorine", "dissolved_oxygen", "conductivity"];

  // Returns {kind, message} for a refused text, or null. The text is already prepared.
  function readingValueProblem(text, key) {
    const label = FIELD_DATA_PARAMETERS.find((parameter) => parameter.key === key)?.label ?? "Value";
    if (Array.from(text).length > READING_VALUE_LENGTH) {
      return { kind: "length", message: `Value must be at most ${READING_VALUE_LENGTH} characters.` };
    }
    const match = READING_VALUE.exec(text);
    if (!match) {
      return {
        kind: "format",
        message: "Enter a number with digits 0-9 only: an optional sign, the digits and an optional " +
          "decimal part. No exponent, units or symbols.",
      };
    }
    const [, sign, whole, fraction = ""] = match;
    const significant = whole.replace(/^0+/, "");
    if (significant.length > READING_INTEGER_DIGITS) {
      return { kind: "too_large", message: "Value is too large to store." };
    }
    if (fraction.replace(/0+$/, "").length > READING_DECIMAL_PLACES) {
      return {
        kind: "decimal_places",
        message: `Value has more than ${READING_DECIMAL_PLACES} decimal places and would be rounded. ` +
          "Enter a value that can be stored exactly.",
      };
    }
    if (sign === "-" && NON_NEGATIVE_READINGS.includes(key) && (significant || /[1-9]/.test(fraction))) {
      return { kind: "negative", message: `${label} cannot be negative.` };
    }
    return null;
  }

  // What typed text becomes: "none" (nothing entered), a refusal kind, or "saved" (kept as prepared).
  function readingValueOutcome(typed, key) {
    const text = prepared(typed);
    return text ? (readingValueProblem(text, key)?.kind ?? "saved") : "none";
  }

  // For the parity test: window.vrFieldReadings.valueOutcome(typed, parameterKey).
  window.vrFieldReadings = { valueOutcome: readingValueOutcome, prepared };

  function requiredFieldDataTime(name, fields) {
    const parameter = FIELD_DATA_PARAMETERS.find(({ key }) => name === `reading_${key}_measured_at`);
    if (parameter) {
      return ["value", "instrument"].some((part) => prepared(fields[`reading_${parameter.key}_${part}`])) ?
        "Enter the time measured." : "";
    }
    return name === "preservation_added_at" && prepared(fields.preservation_added) ?
      "Enter the time the preservative was added." : "";
  }

  // Checks the typed readings the way Django will, so a saved copy is not refused on delivery.
  function fieldDataChecks(form) {
    const setters = new Map();
    const control = (name) => {
      const found = form.elements.namedItem(name);
      return found && !found.length ? found : undefined;
    };
    return {
      clear() {
        setters.forEach((setError) => setError(""));
      },
      validate(fields, complete) {
        let first;
        const flag = (name, message) => {
          const target = control(name);
          if (!target) {
            return;
          }
          if (!setters.has(target)) {
            setters.set(target, localSaveError(target));
          }
          setters.get(target)(message);
          first ||= target;
        };
        for (const { key } of FIELD_DATA_PARAMETERS) {
          const text = (part) => prepared(fields[`reading_${key}_${part}`]);
          const value = text("value");
          const instrument = text("instrument");
          if (!value && !text("measured_at") && !instrument) {
            continue;
          }
          const problem = value ? readingValueProblem(value, key)?.message : "";
          if (problem) {
            flag(`reading_${key}_value`, problem);
          } else if (complete && !value) {
            flag(`reading_${key}_value`, "Enter the value.");
          }
          if (Array.from(instrument).length > INSTRUMENT_LENGTH) {
            flag(`reading_${key}_instrument`, `Instrument must be at most ${INSTRUMENT_LENGTH} characters.`);
          }
          if (complete && !text("unit")) {
            flag(`reading_${key}_unit`, "Choose a unit.");
          }
        }
        const preservative = prepared(fields.preservation_added);
        if (Array.from(preservative).length > PRESERVATIVE_LENGTH) {
          flag("preservation_added", `Preservative must be at most ${PRESERVATIVE_LENGTH} characters.`);
        } else if (complete && prepared(fields.preservation_added_at) && !preservative) {
          flag("preservation_added", "Enter what was added.");
        }
        return first;
      },
    };
  }

  // A reading or step is in use when the sampler entered more than the default unit.
  function fieldDataEntries(fields) {
    const text = (name) => prepared(fields[name]);
    const when = (name) => text(name) ? [
      text(name).replace(/^(\d{4}-\d{2}-\d{2})T(?=\d)/, "$1 "),
      fields[name + "_occurrence"] ? occurrenceOffset(fields, name) : "",
    ].filter(Boolean).join(" ") : "";
    const readings = FIELD_DATA_PARAMETERS.flatMap(({ key, label }) => {
      const name = (part) => `reading_${key}_${part}`;
      if (!text(name("value")) && !text(name("measured_at")) && !text(name("instrument"))) {
        return [];
      }
      return [{
        key, label, value: text(name("value")), unit: text(name("unit")),
        time: when(name("measured_at")), instrument: text(name("instrument")),
      }];
    });
    const preservation = {
      filtered: when("preservation_filtered_at"),
      added: when("preservation_added_at"),
      preservative: text("preservation_added"),
    };
    return {
      readings,
      preservation: preservation.filtered || preservation.added || preservation.preservative ? preservation : undefined,
    };
  }

  function openFieldData(form) {
    const details = form.querySelector("details[data-field-data]");
    if (details && !details.open && FIELD_DATA_FIELDS.some((name) => {
      const control = form.elements.namedItem(name);
      return control && !(control.length) && control.type !== "radio" && control.value &&
        !(control.tagName === "SELECT" && control.options.length === 2);
    })) {
      details.open = true;
    }
  }

  function fieldDataWarning(item, composite, instant, end) {
    if (instant === undefined || end === undefined || (item.hasAttribute("data-grab-only") && composite) ||
        instant - end <= FIFTEEN_MINUTES) {
      return "";
    }
    const seconds = Number((instant - end) / 1000000n);
    const duration = `${Math.floor(seconds / 60)} min` + (seconds % 60 ? ` ${seconds % 60} s` : "");
    return `${item.dataset.label} was recorded ${duration} after ${composite ? "the end of collection" : "collection"}. ` +
      (composite ? item.dataset.ruleComposite : item.dataset.rule);
  }

  // The instant a saved local time stands for, once any repeated time has its occurrence chosen.
  function savedInstant(fields, name) {
    const choices = localOccurrences(fields.time_zone, fields[name] || "");
    const chosen = fields[name + "_occurrence"];
    return (chosen ? choices?.find(({ iso }) => chosen === fields.time_zone + " " + iso) :
      choices?.length === 1 ? choices[0] : undefined)?.epochMicroseconds;
  }

  function printFieldData(sheet, fields) {
    const section = sheet.querySelector("[data-field-print-field-data]");
    const { readings, preservation } = fieldDataEntries(fields);
    if (!section || (!readings.length && !preservation)) {
      return;
    }
    const table = section.querySelector("[data-field-print-readings]");
    for (const reading of readings) {
      const row = table.tBodies[0].insertRow();
      row.insertCell().textContent = reading.label;
      for (const value of [reading.value, reading.unit, reading.time, reading.instrument]) {
        row.insertCell().textContent = value || "Not stated";
      }
    }
    table.hidden = !readings.length;
    const facts = section.querySelector("[data-field-print-preservation]");
    facts.hidden = !preservation;
    for (const target of facts.querySelectorAll("[data-field-print-field-data-value]")) {
      target.textContent = preservation?.[target.dataset.fieldPrintFieldDataValue] || "Not recorded";
    }
    const composite = Boolean(fields.collection_started_at);
    const end = savedInstant(fields, "collected_at");
    const warnings = section.querySelector("[data-field-print-field-data-warnings]");
    for (const item of section.querySelectorAll("[data-field-print-rules] > li")) {
      const used = item.dataset.name.startsWith("reading_") ?
        readings.some(({ key }) => item.dataset.name === `reading_${key}_measured_at`) :
        Boolean(fields[item.dataset.name]?.trim());
      const message = used ? fieldDataWarning(item, composite, savedInstant(fields, item.dataset.name), end) : "";
      if (message) {
        warnings.append(Object.assign(document.createElement("li"), { textContent: message }));
      }
    }
    warnings.hidden = !warnings.children.length;
    section.hidden = false;
  }

  function collectionClocks(root, form) {
    const zone = form.elements.namedItem("time_zone");
    const template = root.querySelector("[data-field-clock-options]");
    const zoneFieldName = zone?.name;
    let previousZone = zone?.value;
    const clocks = Array.from(form.querySelectorAll("input[data-vr-date=datetime]"), (date) => {
      const fieldName = date.vrDateField?.hidden.name || date.name;
      const name = fieldName + "_occurrence";
      const field = date.closest(".vr-field");
      let group = form.elements.namedItem(name)?.[0]?.closest("fieldset");
      let occurrenceError;
      let retained;
      let key = root.dataset.bound === "true" ? currentKey() : "";

      function wall() {
        return date.vrDateField ? date.vrDateField.parse(date.value) || "" : date.value.trim();
      }

      function currentKey() {
        return (zone?.value || "") + " " + wall();
      }

      function mount(choices, selected, legacy) {
        group = template.content.firstElementChild.cloneNode(true);
        const id = "id_" + name;
        group.querySelector("legend").firstChild.textContent = FIELD_LABELS[name];
        group.querySelector(".vr-choices").id = id;
        group.querySelector(".form-text").id = id + "_helptext";
        group.setAttribute("aria-describedby", id + "_helptext");
        group.querySelectorAll("input").forEach((radio, index) => {
          const label = group.querySelector(`label[for="${radio.id}"]`);
          radio.name = name;
          radio.id = id + "_" + index;
          radio.value = (legacy ? "" : zone.value + " ") + choices[index].iso;
          radio.checked = radio.value === selected;
          label.htmlFor = radio.id;
          label.textContent = `${label.textContent} (${choices[index].label})`;
        });
        field.after(group);
      }

      function retain(choice) {
        retained = document.createElement("div");
        retained.className = "vr-field";
        const hidden = document.createElement("input");
        hidden.type = "hidden";
        hidden.name = name;
        hidden.value = choice;
        const note = document.createElement("p");
        note.className = "form-text";
        note.textContent = FIELD_LABELS[name] + " (" + savedOffset(choice, wall(), zone?.value) + ")";
        retained.append(hidden, note);
        field.after(retained);
      }

      return {
        date, name, fieldName,
        setSaveError: localSaveError(date),
        setOccurrenceError(message) {
          const radio = group?.querySelector("input[type=radio]");
          if (radio && (message || occurrenceError)) {
            occurrenceError ||= localSaveError(radio);
            occurrenceError(message);
          }
          return radio;
        },
        resolve(fields) {
          const selected = fields[name];
          const choices = localOccurrences(fields.time_zone, fields[fieldName] || "");
          // A saved occurrence or choices from Django may use different time zone rules.
          if (!choices || (group && !selected)) {
            return { repeated: Boolean(group) };
          }
          if (!choices.length && !selected) {
            return { skipped: true };
          }
          const choice = selected ? choices.find(({ iso }) => selected === fields.time_zone + " " + iso) :
            choices.length === 1 ? choices[0] : undefined;
          return { instant: choice?.epochMicroseconds, repeated: choices.length === 2 };
        },
        refresh(savedChoice, restoring = false) {
          const next = currentKey();
          if (key === next && !restoring) {
            return;
          }
          key = next;
          group?.remove();
          group = undefined;
          occurrenceError = undefined;
          retained?.remove();
          retained = undefined;
          const choices = template && zone ? localOccurrences(zone.value, wall()) : [];
          const legacy = !zone?.name;
          let selected = savedChoice;
          if (selected && !legacy && !selected.includes(" ")) {
            selected = zone.value + " " + selected;
          }
          if (choices?.length === 2 && (!selected || choices.some(({ iso }) =>
            selected === (legacy ? iso : zone.value + " " + iso)))) {
            mount(choices, selected, legacy);
          } else if (savedChoice) {
            retain(selected); // The browser's rules may differ from those used when it was saved.
          }
        },
      };
    });

    function showWarnings() {
      const spans = form.querySelectorAll("[data-field-time-warning-for]");
      if (!spans.length) {
        return;
      }
      const fields = values(form);
      const times = Object.fromEntries(clocks.map((clock) => [clock.fieldName, clock.resolve(fields)]));
      const end = times.collected_at?.instant;
      for (const span of spans) {
        const message = fieldDataWarning(span, root.hasAttribute("data-field-composite"),
          times[span.dataset.fieldTimeWarningFor]?.instant, end);
        if (span.textContent !== message) {
          span.textContent = message;
        }
        span.closest(".alert").hidden = !message;
      }
    }

    function refresh() {
      if (zone && zone.value !== previousZone) {
        previousZone = zone.value;
        zone.name = zoneFieldName;
      }
      clocks.forEach((clock) => clock.refresh());
      showWarnings();
    }

    form.addEventListener("input", refresh);
    form.addEventListener("change", refresh);
    refresh();
    return {
      refresh,
      isTimeControl(control) {
        return control === zone || clocks.some(({ date, name }) =>
          control === date || control === date.vrDateField?.hidden || control.name === name);
      },
      clearSaveErrors() {
        clocks.forEach((clock) => {
          clock.setSaveError("");
          clock.setOccurrenceError("");
        });
      },
      validateSave(fields, complete) {
        const times = Object.fromEntries(clocks.map((clock) => [clock.fieldName, clock.resolve(fields)]));
        const start = times.collection_started_at?.instant;
        const end = times.collected_at?.instant;
        const composite = root.hasAttribute("data-field-composite");
        const reversed = composite && start !== undefined && end !== undefined && start > end;
        const now = BigInt(Date.now()) * 1000n;
        let firstInvalid;
        for (const clock of clocks) {
          // A planned grab can still show a submitted start after a draft change.
          if (clock.date.closest("[data-field-composite-only][hidden]")) continue;
          const { instant, repeated, skipped } = times[clock.fieldName];
          const value = fields[clock.fieldName];
          const dateError = complete && clock.date.vrDateField?.error.textContent;
          const occurrenceMessage = complete && repeated && instant === undefined ?
            "Choose an occurrence for the time shown." : "";
          const occurrence = clock.setOccurrenceError(occurrenceMessage);
          let message = skipped ? "The clock change skipped this local time. Enter the actual " +
            (FIELD_DATA_TIMES[clock.fieldName] ? "time." : "collection time.") :
            instant !== undefined && instant > now ?
            "This time cannot be in the future according to this device’s clock." :
            reversed && clock.fieldName === "collection_started_at" ? "Start must not be after the end time." : "";
          if (complete && !message && !dateError) {
            if (!value && (clock.fieldName === "collected_at" || composite && clock.fieldName === "collection_started_at")) {
              message = "Enter the collection date and time.";
            } else if (!value && requiredFieldDataTime(clock.fieldName, fields)) {
              message = requiredFieldDataTime(clock.fieldName, fields);
            } else if (value && !wallTime(value)) {
              message = "Enter a valid local date and time.";
            } else if (value && fields.time_zone && instant === undefined) {
              message = occurrenceMessage ? (occurrence ? "" : occurrenceMessage) :
                "This time could not be checked in the selected time zone.";
            }
          }
          clock.setSaveError(message);
          if (message || dateError || occurrenceMessage) {
            firstInvalid ||= message || dateError ? clock.date : occurrence || clock.date;
          }
        }
        return firstInvalid;
      },
      restore(fields) {
        if (!Object.hasOwn(fields, "time_zone")) {
          zone?.removeAttribute("name"); // Older saves used the server's implicit site zone.
        }
        clocks.forEach((clock) => clock.refresh(fields[clock.name], true));
        showWarnings();
      },
      readyFields() {
        const fields = values(form);
        // Marking ready accepts the displayed zone for an implicit-zone draft.
        // Change neither the editable form nor the draft until this save succeeds.
        if (zone && !zone.name && zone.value) {
          fields.time_zone = zone.value;
          for (const { name } of clocks) {
            if (fields[name] && !fields[name].includes(" ")) {
              fields[name] = zone.value + " " + fields[name];
            }
          }
        }
        return fields;
      },
      adoptReadyZone(fields) {
        if (zone && !zone.name) {
          zone.name = zoneFieldName;
          clocks.forEach((clock) => clock.refresh(fields[clock.name], true));
        }
      },
      submittedFields() {
        const fields = values(form);
        if (zone?.hasAttribute("data-field-legacy-zone")) {
          delete fields.time_zone;
        }
        for (const { date, name } of clocks) {
          if (date.dataset.fieldSubmittedOccurrence) {
            fields[name] = date.dataset.fieldSubmittedOccurrence;
          }
        }
        return fields;
      },
    };
  }

  function rowFor(entryKey, fields, { attempted, readyToSend, queuedFor, identity, optionalFields, clockCheck }) {
    const [scope, submission_id, sample_id] = entryKey;
    return {
      scope, submission_id, sample_id, fields, attempted, identity, optionalFields, clockCheck,
      ...(readyToSend ? { readyToSend } : {}),
      ...(queuedFor ? { queuedFor } : {}),
      delivery_id: fields.delivery_id,
      expected_revision: fields.expected_revision,
      version: draftVersion(),
    };
  }

  function draftVersion() {
    return crypto.getRandomValues(new Uint32Array(4)).join("-");
  }

  function savedOffset(choice, wall, zone) {
    const instant = zone && choice.startsWith(zone + " ") ? choice.slice(zone.length + 1) : choice;
    const match = localOccurrences(zone, wall)?.find((occurrence) => occurrence.iso === instant);
    if (match) {
      return offsetLabel(match.offset);
    }
    return "Review saved choice (" + choice + ")";
  }

  function occurrenceOffset(fields, name) {
    const choice = fields[name + "_occurrence"];
    return choice ? savedOffset(choice, fields[name] || "", fields.time_zone) : "Not selected";
  }

  function fitHandoverDeclarations(handover) {
    // Measure the whole handover to leave room for the handwritten details.
    const measure = handover.cloneNode(true);
    measure.classList.add("vr-field-print-measure");
    document.body.append(measure);
    const declarations = ["declared_seal_numbers", "carrier"].map((name) => {
      const selector = `[data-field-print-shipment-value="${name}"]`;
      const value = measure.querySelector(selector);
      return { selector, value, height: value.closest("div").offsetHeight };
    }).sort((first, second) => second.height - first.height);
    for (const { selector, value } of declarations) {
      const height = measure.scrollHeight;
      if (height <= measure.clientHeight) {
        break;
      }
      const reference = "See Shipment declarations on the matching saved field collection.";
      const declaration = value.textContent;
      value.textContent = reference;
      if (measure.scrollHeight < height) {
        handover.querySelector(selector).textContent = reference;
      } else {
        value.textContent = declaration;
      }
    }
    measure.remove();
  }

  function printSavedShipment(sheet, shipment) {
    if (!shipment) {
      return;
    }
    for (const template of sheet.querySelectorAll("[data-field-print-shipment-template]")) {
      const facts = template.content.firstElementChild.cloneNode(true);
      for (const target of facts.querySelectorAll("[data-field-print-shipment-value]")) {
        const value = shipment[target.dataset.fieldPrintShipmentValue];
        target.textContent = value?.toString().trim() ? value : "Not stated";
      }
      template.parentElement.querySelector("[data-field-print-shipment-missing]").remove();
      template.replaceWith(facts);
    }
    fitHandoverDeclarations(sheet.querySelector("[data-field-print-handover]"));
  }

  function printSavedPlan(sheet, plan, revision) {
    const template = sheet.querySelector("[data-field-print-plan]");
    if (!template || !plan) {
      return;
    }
    const section = template.content.cloneNode(true);
    const tests = section.querySelector("[data-field-print-tests]");
    for (const label of plan.tests) {
      const item = document.createElement("li");
      item.textContent = label;
      tests.append(item);
    }
    if (plan.tests.length) {
      section.querySelector("[data-field-print-no-tests]").remove();
    } else {
      tests.remove();
    }
    const table = section.querySelector("[data-field-print-containers]");
    const rowTemplate = table.tBodies[0].rows[0];
    rowTemplate.remove();
    let hasBottleCodes = false;
    for (const container of plan.containers) {
      const row = rowTemplate.cloneNode(true);
      row.cells[0].textContent = container.description;
      row.cells[1].textContent = container.quantity;
      row.cells[2].textContent = container.preservation || "Preservative not stated";
      const codes = container.bottle_codes?.join(", ");
      row.cells[3].textContent = codes || "Unavailable in this copy";
      hasBottleCodes ||= Boolean(codes);
      table.tBodies[0].append(row);
    }
    if (hasBottleCodes) {
      const note = section.querySelector("[data-field-print-bottle-revision]");
      note.querySelector("span").textContent = revision;
      note.hidden = false;
    }
    if (plan.containers.length) {
      section.querySelector("[data-field-print-no-containers]").remove();
    } else {
      table.remove();
    }
    section.querySelector("[data-field-print-notes]").textContent = plan.notes || "No field notes.";
    sheet.querySelector("[data-field-print-plan-missing]").remove();
    template.replaceWith(section);
  }

  function printFocus(button) {
    const wasFocused = document.activeElement === button;
    return () => {
      if (wasFocused && button.isConnected && !button.hidden && !button.disabled &&
          !button.closest("[inert]") && document.activeElement === document.body) {
        button.focus({ preventScroll: true });
      }
    };
  }

  function printCollection(root, row, { state, restoreFocus, sameRevisionIdentity }) {
    const identity = row.identity || sameRevisionIdentity;
    const fields = row.fields;
    const plan = row.identity?.plan;
    const planText = (value) => value === undefined ? "Unavailable in this copy" :
      value?.trim() ? value : "Not stated";
    const content = {
      ...row.identity?.classification,
      sample: identity?.sample || "Record " + row.sample_id,
      submission: identity?.submission || "Record " + row.submission_id,
      coc: identity?.coc,
      planned_collection_on: planText(plan?.planned_collection_on),
      special_instructions: planText(plan?.shipment?.special_instructions),
      collection_photo: photos.describe(row),
      collector_name: fields.collector_name,
      collection_location: fields.collection_location,
      time_zone: fields.time_zone,
      collection_started_at: fields.collection_started_at?.replace(/^(\d{4}-\d{2}-\d{2})T(?=\d)/, "$1 "),
      collection_started_at_occurrence: occurrenceOffset(fields, "collection_started_at"),
      collected_at: fields.collected_at?.replace(/^(\d{4}-\d{2}-\d{2})T(?=\d)/, "$1 "),
      collected_at_occurrence: occurrenceOffset(fields, "collected_at"),
    };
    const sheet = root.querySelector("[data-field-print-template]").content.firstElementChild.cloneNode(true);
    sheet.querySelectorAll("[data-field-print-stale], [data-field-print-blocked]").forEach((notice) => {
      notice.hidden = !notice.hasAttribute("data-field-print-" + state);
    });
    sheet.querySelectorAll("[data-field-print-legacy]").forEach((notice) => {
      notice.hidden = Boolean(identity);
    });
    const classification = sheet.querySelector("[data-field-print-classification]");
    if (classification && row.identity?.classification) {
      classification.replaceWith(classification.content.cloneNode(true));
      sheet.querySelector("[data-field-print-classification-missing]").hidden = true;
    }
    sheet.querySelectorAll("[data-field-print-value]").forEach((target) => {
      const name = target.dataset.fieldPrintValue;
      if (OPTIONAL_PRINT_FIELDS.includes(name) && !Object.hasOwn(fields, name) && !row.optionalFields?.includes(name)) {
        target.closest("dd").parentElement.remove();
        return;
      }
      const value = content[name];
      target.textContent = value?.trim() ? value : "Not saved";
    });
    showDevicePosition(sheet.querySelector("[data-field-position-reading]"), readDevicePosition(fields.device_position));
    printFieldData(sheet, fields);
    printSavedShipment(sheet, plan?.shipment);
    printSavedPlan(sheet, plan, row.expected_revision);
    printSheet(sheet, restoreFocus);
  }

  function printSheet(sheet, restoreFocus) {
    document.querySelector("body > [data-field-print-sheet]")?.remove();
    const lifetime = new AbortController();
    const cleanup = () => {
      lifetime.abort();
      sheet.remove();
      restoreFocus();
    };
    document.body.append(sheet);
    const options = { signal: lifetime.signal };
    window.addEventListener("afterprint", cleanup, options);
    window.addEventListener("pagehide", cleanup, options);
    document.addEventListener("vr:field-access-denied", cleanup, options);
    document.addEventListener("vr:field-identity-changed", cleanup, options);
    try {
      window.print();
    } catch (error) {
      cleanup();
      throw error;
    }
  }

  function confirmDiscard(button, discard, noun = "collection", prompt = `Discard this ${noun} from this browser?`) {
    let dismiss;
    button.addEventListener("click", () => {
      if (button.getAttribute("aria-expanded") === "true") {
        button.nextElementSibling.querySelector("button").focus();
        return;
      }
      button.setAttribute("aria-expanded", "true");
      const confirmation = document.createElement("span");
      confirmation.className = "d-inline-flex flex-wrap gap-2 align-items-center";
      const message = document.createElement("span");
      message.textContent = prompt;
      const keep = window.vrUi.button(`Keep saved ${noun}`, "secondary", true);
      const remove = window.vrUi.button("Discard", "destructive", true);
      dismiss = () => {
        dismiss = undefined;
        confirmation.remove();
        button.setAttribute("aria-expanded", "false");
      };
      const close = () => {
        dismiss();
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
    return () => dismiss?.();
  }

  // A send from the open form posts the prepared text too, as a saved copy does. This listens on the
  // window in the capture phase so it runs before the dialog script reads the form's data.
  window.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || !form.closest("[data-field-collection]")) {
      return;
    }
    if (blockUnmanagedPlan(form.closest("[data-field-collection-fallback]"))) {
      event.preventDefault();
      event.stopPropagation();
      return;
    }
    for (const name of PREPARED_FIELDS) {
      const control = form.elements.namedItem(name);
      if (control && !control.length && control.value !== prepared(control.value)) {
        control.value = prepared(control.value);
      }
    }
  }, true);

  function collectionRecoveryMessage(root) {
    return root.hasAttribute("data-multi-lab") ? LAB_SWITCH_GUIDANCE :
      "Sign in again with the account that opened this collection, then reopen the form.";
  }

  function hideCollectionPlan(root) {
    // The plan, shipment link and missing-test warning are outside the entry form.
    let hadFocus = false;
    root.closest("[data-vr-form-page]")?.querySelectorAll(
      ".vr-page-meta, #field-collection-plan, [data-field-no-tests]"
    ).forEach((part) => {
      hadFocus ||= part.contains(document.activeElement);
      part.remove();
    });
    return hadFocus;
  }

  function collectionSignInChanged(root) {
    return root?.dataset.signIn && !window.vrFieldIdentity?.sameSignIn(root.dataset.signIn);
  }

  // Plans without tests and legacy validation responses have no delivery ID,
  // so neither installs the local save and recovery handlers.
  function blockUnmanagedPlan(root) {
    if (!collectionSignInChanged(root)) return false;
    const notice = root.querySelector("[data-field-collection-status]");
    if (!notice.hidden) return true;
    const form = root.querySelector("form");
    const focused = hideCollectionPlan(root) || form?.contains(document.activeElement);
    if (form) form.hidden = true;
    notice.querySelector("[data-vr-notice-text]").textContent = collectionRecoveryMessage(root);
    notice.hidden = false;
    if (focused) {
      notice.tabIndex = -1;
      notice.focus();
    }
    return true;
  }

  // A polling browser may not have reported a switch in another tab yet.
  // Check before following plan links or expanding the sampler's readings.
  function guardPlanAction(event) {
    const action = event.target.closest?.(".vr-page-meta a, [data-field-no-tests] a, [data-field-data] summary");
    const root = action?.closest("[data-vr-form-page]")?.querySelector(
      "[data-field-collection-fallback], [data-field-collection][data-sign-in]"
    );
    if (!collectionSignInChanged(root)) return;
    event.preventDefault();
    event.stopPropagation();
    refreshForms();
  }
  window.addEventListener("click", guardPlanAction, true);
  window.addEventListener("auxclick", guardPlanAction, true);
  window.addEventListener("contextmenu", guardPlanAction, true);
  window.addEventListener("vr:form-follow", guardPlanAction, true);

  function collection(root, offlineForm) {
    const form = root.querySelector("form");
    const clocks = collectionClocks(root, form);
    const fieldData = fieldDataChecks(form);
    const photo = photos.capture(form, { localSaveError }, update);
    const save = root.querySelector("[data-field-save]");
    // Prepared forms may contain markup saved before this action was available.
    const markReady = window.vrUi.button("Mark ready to send", "secondary");
    markReady.dataset.fieldMarkReady = "";
    markReady.hidden = true;
    const queue = window.vrUi.button("Queue for delivery", "secondary");
    queue.dataset.fieldQueue = "";
    queue.hidden = true;
    save.after(markReady, queue);
    const zone = form.elements.namedItem("time_zone");
    const requiredDetails = Object.entries({
      time_zone: "Choose a collection time zone.",
      collector_name: "Enter the collector.",
      collection_location: "Enter the collection location.",
    }).flatMap(([name, required]) => {
      const control = form.elements.namedItem(name);
      return control ? [{ name, control, required, setSaveError: localSaveError(control) }] : [];
    });
    const discard = root.querySelector("[data-field-discard]");
    const print = root.querySelector("[data-field-print]");
    const send = form.querySelector("button[type=submit]");
    const delivery = form.elements.namedItem("delivery_id");
    const unconfirmed = delivery?.dataset.vrUnconfirmedMessage;
    const notice = root.querySelector("[data-field-collection-status]");
    const text = notice.querySelector("[data-vr-notice-text]");
    const clockSection = form.querySelector("[data-field-collection-clock]");
    const clockButton = clockSection?.querySelector("[data-field-collection-clock-check]");
    const clockStatus = clockSection?.querySelector("[data-field-collection-clock-status]");
    const clockDetails = clockSection?.querySelector("[data-field-collection-clock-reading]");
    const clockInput = form.elements.namedItem("collection_clock_check");
    const clockReady = clockStatus?.textContent;
    const clockSupported = supportsClockCheck();
    const scope = root.dataset.scope;
    // A form response can arrive after another tab has switched laboratories.
    const formSignIn = offlineForm?.loginMarker || root.dataset.signIn || window.vrFieldIdentity?.signIn();
    const sameFormSignIn = () => window.vrFieldIdentity?.sameSignIn(formSignIn);
    const recoveryMessage = collectionRecoveryMessage(root);
    const entryKey = [scope, root.dataset.submissionId, root.dataset.sampleId];
    const planIdentity = {
      sample: root.dataset.clientSampleId,
      submission: root.dataset.submissionNumber,
      coc: root.dataset.cocReference,
    };
    const plan = root.dataset.savedPlan ? JSON.parse(root.dataset.savedPlan) : undefined;
    const planClassification = root.dataset.matrix ? {
      matrix: root.dataset.matrix,
      source: root.dataset.source,
      sample_type: root.dataset.sampleType,
      collection_type: root.dataset.collectionType,
    } : undefined;
    const serverNow = Number(root.dataset.serverNow);
    const verifiedAt = Number(root.dataset.verifiedAt);
    const offlineUntil = Number(root.dataset.offlineUntil);
    const expiryMessage = verifiedAt && offlineUntil === verifiedAt ?
      "The laboratory has disabled saving on this device." :
      verifiedAt ? "Sign in again and reopen this form to save on this device." :
      "Sign in again and reopen this form to save on this device if your laboratory allows offline capture.";
    const elapsed = elapsedTimer();
    let current;
    let busy = true;
    let ready = false;
    let revoked = false;
    let unverified = false;
    let checking = false;
    let conflicting = false;
    let unavailable = false;
    let resubmitting = false;
    let edits = 0;
    let savedEdits = 0;
    let saveConfirmation = "";
    let message = "";
    let printMessage = "";
    let printBlocked = false;
    let sent;
    let dispatched;
    let clockCheck;
    let clockRequest;
    let clockMessage = "";
    const localOnly = root.hasAttribute("data-field-local-only");
    const lostIdentity = () => unverified || (formSignIn && !sameFormSignIn()) ||
      (localOnly && !window.vrFieldIdentity?.matches(scope, verifiedAt));
    if (!localOnly && !lostIdentity() && !root.hasAttribute("data-field-prepared") && +root.dataset.revision > 1) {
      preparedWork?.forget(scope, root.dataset.verifiedAt, root.dataset.submissionId, root.dataset.sampleId,
        Number(root.dataset.revision) - 1, true).catch(() => {});
    }
    const prepared = root.hasAttribute("data-field-prepared");
    let preparedOnline = !prepared;
    const isOffline = () => localOnly || !navigator.onLine || !preparedOnline;
    let leaseExpired = !offlineUntil;
    let savedPlanState;
    const otherRevision = () => current && current.expected_revision !== root.dataset.revision;
    const planRefused = () => savedPlanState === "stale" || savedPlanState === "blocked";
    const needsPlanCheck = () => otherRevision() && (checking || savedPlanState !== "open");
    const expired = () => {
      leaseExpired ||= serverNow + elapsed() >= offlineUntil;
      return leaseExpired;
    };
    const markClean = () => {
      savedEdits = edits;
      form.dispatchEvent(new CustomEvent("vr:form-saved", { bubbles: true }));
    };
    const confirmationPending = () => current?.attempted || Boolean(dispatched);
    // A lab switch can precede the cookie notification or the location callback.
    function checkPositionAccess() {
      if (!lostIdentity()) return true;
      update();
      return false;
    }
    const position = collectionPosition(form, () => busy || revoked || unverified || conflicting ||
      clockRequest || preparedOnline === null || needsPlanCheck() || confirmationPending() ||
      (isOffline() && expired()), update, checkPositionAccess);
    const clockBlocked = () => !clockSupported || busy || clockRequest || position?.pending || revoked || unverified ||
      conflicting || needsPlanCheck() || isOffline() || confirmationPending();

    function attachClockCheck(check) {
      if (!clockInput || !check?.proof?.token) {
        return false;
      }
      const { token, sent_ms, received_ms, elapsed_ms } = check.proof;
      const reading = clockReading(check.serverNow, sent_ms, received_ms, elapsed_ms);
      if (!reading) {
        return false;
      }
      clockCheck = check;
      clockInput.value = JSON.stringify({ token, sent_ms, received_ms, elapsed_ms });
      if (clockDetails) {
        clockDetails.textContent = reading;
        clockDetails.hidden = false;
      }
      return true;
    }

    function updateClock() {
      if (!clockSection) {
        return;
      }
      if (clockRequest && (isOffline() || revoked || unverified || conflicting)) {
        clockRequest.abort();
        clockRequest = undefined;
      }
      clockSection.hidden = revoked || unverified;
      clockButton.hidden = !clockSupported;
      clockButton.setAttribute("aria-disabled", String(Boolean(clockBlocked())));
      const failure = clockMessage && (clockCheck ? clockMessage + " The previous check is still attached." : clockMessage);
      const status = !clockSupported ? CLOCK_UNSUPPORTED :
        clockRequest ? CLOCK_CHECKING :
        isOffline() ? CLOCK_OFFLINE :
        conflicting || needsPlanCheck() ? "Reopen the sample to check the device clock." :
        confirmationPending() ? "The clock check cannot be changed while collection delivery is unconfirmed." :
        failure || (clockCheck ? "Device clock check attached to this collection." : clockReady);
      if (clockStatus.textContent !== status) {
        clockStatus.textContent = status;
      }
    }

    function update() {
      let focusNotice = false;
      if (!localOnly && lostIdentity()) {
        focusNotice = hideCollectionPlan(root) || form.contains(document.activeElement) || print === document.activeElement;
        unverified = true;
        form.hidden = true;
        print.hidden = true;
      }
      if (root.closest("[inert]") || form.hasAttribute("data-field-transcription")) {
        position?.update();
        return;
      }
      // Recheck on refusal and after async work. Only the offline shell can
      // distinguish a lab switch from expiry that still allows copying notes.
      if (localOnly && lostIdentity()) {
        if (root.isConnected) offlineForm.recheck();
        return;
      }
      updateClock();
      position?.update();
      const offline = isOffline();
      const verifying = preparedOnline === null;
      const captureExpired = expired();
      const working = busy || Boolean(clockRequest) || position?.pending;
      const pending = confirmationPending();
      const withPhoto = photos.stored(current) !== null || photo.hasSelection();
      const savedReady = isReadyToSend(current) && !pending;
      const savedQueued = isQueuedForDelivery(current) && preparedWork?.canQueue && sameFormSignIn() &&
        current.queuedFor.verifiedAt === root.dataset.verifiedAt;
      const state = revoked ? "This browser registration was revoked. Contact the laboratory." :
        unverified ? recoveryMessage :
        conflicting ? "The saved collection changed in another tab. Reopen this form to review it." :
        printMessage ? printMessage :
        needsPlanCheck() ? (checking ? "Checking the saved collection plan…" :
          savedPlanState === "stale" ? STALE + " Review the saved details before discarding this copy or recording a new collection." :
          savedPlanState === "blocked" ? "This saved collection cannot be sent. Check the submission or contact the laboratory." :
          "Reconnect and reopen the form to check the saved collection plan.") :
        unavailable ? STORAGE_UNAVAILABLE :
        captureExpired ? expiryMessage :
        verifying ? "Checking the prepared collection plan…" :
        message || (pending ? "Delivery is unconfirmed. Send the saved collection again with the same details." :
          current && edits !== savedEdits ? "Changes have not been saved to this device." :
          savedReady ? (savedQueued ? QUEUED_FOR_DELIVERY + ". Saved on this device. " + QUEUE_INSTRUCTIONS :
            READY_TO_SEND + ". Saved on this device." + (offline ? " Reconnect to send it." : "")) :
          current && saveConfirmation ? saveConfirmation :
          withPhoto ? "Use Mark ready to send or Queue for delivery. " + photos.SEND :
          offline ? (navigator.onLine ? "The connection is unavailable." : "You are offline.") +
          " Save this collection on this device and reconnect to send it." :
          current ? "This collection is saved on this device." : "");
      if (text.textContent !== state) {
        text.textContent = state;
      }
      notice.hidden = !state;
      if (focusNotice) {
        notice.tabIndex = -1;
        notice.focus();
      }
      save.hidden = !ready || !send && !localOnly;
      save.disabled = working || verifying || revoked || unverified || unavailable || conflicting || Boolean(needsPlanCheck()) || captureExpired;
      photo.render(current, Boolean(save.disabled || pending), unavailable || save.hidden);
      markReady.hidden = save.hidden || requiredDetails.length < 3;
      markReady.disabled = save.disabled || markReady.hidden || pending;
      queue.hidden = markReady.hidden || !formSignIn || !preparedWork?.canQueue;
      queue.disabled = markReady.disabled || !sameFormSignIn();
      discard.hidden = !current || revoked || localOnly;
      discard.disabled = working || offline || conflicting;
      print.hidden = !current || revoked || unverified;
      print.disabled = working || verifying || unavailable || conflicting || printBlocked;
      if (send) {
        send.textContent = current ? "Send saved collection" : "Record collection";
        send.disabled = withPhoto || working || offline || revoked || conflicting || Boolean(needsPlanCheck());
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
      if (result === UNVERIFIED) unverifiedHere();
      if (result === "plan-unavailable") preparedWork.notify({ scope });
      return result === "ok";
    }

    async function saveRow(fields, attempted, { readyToSend = false, queuedFor, image = {}, unchanged } = {}) {
      // A confirmation for the previous copy must not discard its replacement.
      dismissDiscard();
      // FormData omits unchecked radios, even when the form displayed those choices.
      const optionalFields = OPTIONAL_PRINT_FIELDS.filter((name) => form.elements.namedItem(name));
      const sameRevision = fields.expected_revision === root.dataset.revision;
      // Already-open older tabs carry the entire identity through local edits and retries.
      // Keep missing plan details on legacy saves even when the revision still matches.
      let identity = current?.identity;
      if (!identity && sameRevision) {
        identity = current ? planIdentity : { ...planIdentity, classification: planClassification, plan };
      }
      const next = current?.attempted === attempted && isReadyToSend(current) === readyToSend &&
        current.queuedFor?.signInKey === queuedFor?.signInKey && current.queuedFor?.verifiedAt === queuedFor?.verifiedAt &&
        current.clockCheck === clockCheck && current.photoBlob === image.photoBlob &&
        current.photo === image.photo && sameFields(current.fields, fields) ? current :
        { ...rowFor(entryKey, fields, { attempted, readyToSend, queuedFor, identity, optionalFields, clockCheck }), ...image };
      const options = { offlineForm, queuedBySampler: Boolean(queuedFor), lostIdentity, unchanged };
      const result = await replace(entryKey, current, next, options);
      if (result === "edited") {
        printMessage = "";
        message = "The collection changed. Review your entries and try again.";
        return false;
      }
      if (outcome(result)) {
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
      update();
    }

    async function verify() {
      if (!ready || isOffline() || checking || revoked || unverified || (prepared && !otherRevision())) {
        return;
      }
      // The saved row keeps its original revision. Only the server can establish that
      // the intervening changes were this browser collecting other samples in the shipment.
      const entry = otherRevision() ? collectionMetadata(current) : null;
      checking = true;
      update();
      try {
        const csrf = form.elements.namedItem("csrfmiddlewaretoken").value;
        const signal = window.AbortSignal?.timeout?.(CONNECTION_TIMEOUT);
        const registration = await checkRegistration(root, csrf, entry ? [entry] : [], signal);
        if (registration === REVOKED) {
          revokedHere();
        } else if (registration === UNVERIFIED) {
          unverifiedHere();
        } else if (entry) {
          const plan = collectionStatus(registration, entry);
          notePlanState(plan);
        }
      } catch (error) {
        // With no answer, a row from another revision stays on the device for recovery.
        if (!planRefused()) {
          savedPlanState = null;
        }
      } finally {
        checking = false;
        update();
      }
    }

    function notePlanState(plan) {
      // Intervening edits and receipts are permanent. An earlier status request
      // can finish after a print check, so never undo an observed refusal here.
      if (otherRevision() && !planRefused()) {
        savedPlanState = plan?.owned === false ? "blocked" : plan?.state;
      }
    }

    async function verifyForPrint(entry) {
      if (localOnly && !await preparedWork.canUse(offlineForm, entryKey)) return null;
      if (isOffline()) {
        return savedPlanState || (otherRevision() ? "stale" : "offline");
      }
      const csrf = form.elements.namedItem("csrfmiddlewaretoken").value;
      const status = await checkPrintAccess(root, csrf, entry);
      if (status === REVOKED) {
        revokedHere();
      } else if (status === UNVERIFIED) {
        unverifiedHere();
      } else if (!status) {
        printMessage = PRINT_ACCESS_FAILED;
      } else {
        notePlanState(status);
        if (canPrintSaved(status) || (status.can_print_saved === undefined && status.owned === true &&
            (status.state === "open" || status.state === "stale"))) {
          return savedPlanState || status.state;
        }
        printBlocked = true;
        printMessage = PRINT_DENIED + " Check Saved collections and reopen the form.";
      }
      return null;
    }

    forms.set(form, {
      scope, offlineKey: entryKey, verifiedAt: root.dataset.verifiedAt, get sent() { return sent; }, update, verify, revoked: revokedHere, unverified: unverifiedHere,
      canRedirect() {
        if (!lostIdentity() && !revoked) return true;
        update();
        return false;
      },
      preparedOnline(state) {
        preparedOnline = state;
        if (state && otherRevision()) {
          verify();
        }
        update();
      },
      dispatch() {
        dispatched = values(form);
        message = "";
        update();
      },
      confirm() {
        current = undefined;
        busy = true;
        update();
      },
    });
    form.addEventListener("formdata", (event) => {
      if (!form.hasAttribute("hx-post")) {
        setDeliveryClock(event.formData);
      }
    });

    function clearSaveErrors() {
      clocks.clearSaveErrors();
      fieldData.clear();
      requiredDetails.forEach(({ setSaveError }) => setSaveError(""));
      if ([REVIEW_COLLECTION_TIMES, REVIEW_COLLECTION_FIELDS, QUEUE_REVIEW_FIELDS].includes(message)) {
        message = "";
        update();
      }
    }

    function noteEdit(event) {
      // Only the select changes the zone. Keep filter text out of the dialog
      // and offline page's unsaved-change checks as well.
      if (event.target === zone?.tomselect?.control_input) {
        event.stopPropagation();
        return;
      }
      dismissDiscard();
      edits += 1;
      if (clocks.isTimeControl(event.target) || FIELD_DATA_FIELDS.includes(event.target.name) ||
          message === REVIEW_COLLECTION_FIELDS || message === QUEUE_REVIEW_FIELDS) {
        clearSaveErrors();
      }
      if (ready && current) update();
    }

    form.addEventListener("input", noteEdit);
    form.addEventListener("change", noteEdit);

    if (clockInput?.dataset.fieldClockServerNow) {
      try {
        attachClockCheck({ proof: JSON.parse(clockInput.value), serverNow: Number(clockInput.dataset.fieldClockServerNow) });
      } catch {
        // The server still owns validation of the optional evidence.
      }
    }

    clockButton?.addEventListener("click", async () => {
      if (clockBlocked() || lostIdentity()) {
        update();
        return;
      }
      const [, submission_id, sample_id] = entryKey;
      const entry = collectionMetadata({
        submission_id, sample_id,
        expected_revision: form.elements.namedItem("expected_revision").value,
        delivery_id: delivery.value,
      });
      const csrf = form.elements.namedItem("csrfmiddlewaretoken").value;
      const request = new AbortController();
      clockRequest = request;
      clockMessage = "";
      update();
      const timeout = setTimeout(() => request.abort(), CONNECTION_TIMEOUT);
      try {
        const { registration, ...timestamps } = await measureDeviceClock(root, csrf, request.signal, entry);
        if (clockRequest !== request || !root.isConnected || root.closest("[inert]")) {
          return;
        }
        if (registration === REVOKED) {
          revokedHere();
        } else if (registration === UNVERIFIED) {
          unverifiedHere();
        } else {
          const plan = collectionStatus(registration.entries, entry);
          notePlanState(plan);
          if (plan?.state !== "open") {
            clockMessage = "This plan is unavailable for a clock check. Reopen the sample to review its collection plan.";
          } else if (typeof registration.clock_token !== "string" || !registration.clock_token) {
            clockMessage = CLOCK_FAILED;
          } else {
            const proof = { token: registration.clock_token, ...timestamps };
            if (attachClockCheck({ proof, serverNow: registration.server_now })) {
              clockInput.dispatchEvent(new Event("change", { bubbles: true }));
            } else {
              clockMessage = CLOCK_INCONSISTENT;
            }
          }
        }
      } catch {
        if (clockRequest === request) {
          clockMessage = CLOCK_FAILED;
        }
      } finally {
        clearTimeout(timeout);
        if (clockRequest === request) {
          clockRequest = undefined;
          update();
        }
      }
    });

    async function saveOnDevice(action) {
      const asQueue = action === queue;
      const asReady = action !== save;
      if (expired() || lostIdentity() || action.disabled || action.hidden) {
        update();
        return;
      }
      clearSaveErrors();
      commitDates(form);
      clocks.refresh();
      const readFields = asReady ? clocks.readyFields : () => values(form);
      const fields = readFields();
      if (current?.attempted && !sameFields(current.fields, fields)) {
        message = "Confirmation is pending. Reopen this form to retry with the saved details.";
        update();
        return;
      }
      const invalidTime = clocks.validateSave(fields, asReady) || fieldData.validate(fields, asReady);
      let invalidDetail;
      if (asReady) {
        for (const { name, control, required, setSaveError } of requiredDetails) {
          const value = fields[name]?.trim();
          const maxlength = control.maxLength;
          const error = !value ? required : maxlength >= 0 && Array.from(value).length > maxlength ?
            `Enter ${maxlength} characters or fewer.` : "";
          setSaveError(error);
          if (error) invalidDetail ||= control;
        }
      }
      const invalid = invalidDetail === zone ? invalidDetail : invalidTime || invalidDetail;
      if (invalid) {
        message = asQueue ? QUEUE_REVIEW_FIELDS : asReady ? REVIEW_COLLECTION_FIELDS : REVIEW_COLLECTION_TIMES;
        update();
        invalid.closest("details[data-field-data]")?.setAttribute("open", "");
        (invalid.tomselect?.focus_node || invalid).focus();
        return;
      }
      const capturedEdits = edits;
      busy = true;
      message = "";
      update();
      try {
        const attempted = Boolean(current?.attempted || dispatched && sameFields(dispatched, fields));
        const queuedFor = asQueue ? {
          signInKey: await preparedWork.signInKey(formSignIn), verifiedAt: root.dataset.verifiedAt,
        } : undefined;
        if (asQueue && (!sameFormSignIn() || expired())) return;
        const image = await photo.prepare(current);
        if (image.error) {
          message = image.error;
          return;
        }
        if (expired() || lostIdentity() || (asQueue && !sameFormSignIn())) return;
        // A photo read or storage wait can outlast an edit. Check delivery consent
        // at the write, then check again before clearing the unsaved-changes warning.
        const unchanged = () => capturedEdits === edits && sameFields(fields, readFields());
        const options = { readyToSend: asReady, queuedFor, image, unchanged: asReady ? unchanged : undefined };
        if (await saveRow(fields, attempted, options)) {
          const savedLatest = unchanged();
          if (savedLatest) {
            photo.saved();
            if (asReady) clocks.adoptReadyZone(fields);
            markClean();
          }
          printMessage = "";
          saveConfirmation = asReady ? "" : image.photo ?
            "Collection and photo saved on this device. Mark ready to send or queue for delivery when complete." :
            "Collection saved on this device.";
          if (!asReady && !savedLatest) message = "Collection saved on this device. You have newer changes in the form.";
        }
      } catch (error) {
        message = photo.hasSelection() ? photos.SAVE_FAILED : STORAGE_UNAVAILABLE + " Your entries are still open in this form.";
      } finally {
        busy = false;
        update();
      }
    }

    for (const action of [save, markReady, queue]) {
      action.addEventListener("click", () => saveOnDevice(action));
    }

    print.addEventListener("click", async () => {
      if (print.hidden || print.disabled || lostIdentity()) {
        update();
        return;
      }
      if (typeof window.print !== "function") {
        printMessage = PRINT_UNAVAILABLE;
        update();
        return;
      }
      const before = current;
      const restoreFocus = printFocus(print);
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
        if (!root.isConnected || root.closest("[inert]") || !current || revoked || unverified || lostIdentity() ||
            localOnly && expired()) {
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
          printCollection(root, saved, {
            state: status,
            restoreFocus,
            // A same-revision form can supply labels missing from a legacy save.
            sameRevisionIdentity: otherRevision() ? undefined : planIdentity,
          });
        }
      } catch (error) {
        printMessage = PRINT_FAILED;
      } finally {
        busy = false;
        update();
        restoreFocus();
      }
    });

    const dismissDiscard = confirmDiscard(discard, async () => {
      if (busy || clockRequest || position?.pending || isOffline() || lostIdentity()) {
        update();
        return;
      }
      const confirmedEdits = edits;
      printMessage = "";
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
        if (!form.isConnected || root.closest("[inert]") || lostIdentity()) return;
        if (edits !== confirmedEdits) {
          message = "Discard canceled. Your new observations are still in this form and have not been saved.";
          return;
        }
        // The reset below would also erase edits made during the storage transaction.
        form.inert = true;
        if (outcome(await replace(entryKey, current, undefined, { lostIdentity }))) {
          current = undefined;
          if (!form.isConnected || lostIdentity()) return;
          markClean();
          // Retire the old editor even if loading the fresh delivery ID and
          // date and choice widgets takes time or navigation is interrupted.
          form.hidden = true;
          message = "Saved collection discarded. If the form does not reload, reopen the sample from Planned samples.";
          window.location.assign(form.action);
        }
      } catch (error) {
        message = RECONNECT + " The saved collection was kept.";
      } finally {
        form.inert = false;
        busy = false;
        update();
      }
    });

    form.addEventListener("submit", async (event) => {
      if (form.hasAttribute("data-field-transcription") || lostIdentity()) {
        event.preventDefault();
        event.stopImmediatePropagation();
        update();
        return;
      }
      if (event.defaultPrevented || resubmitting) {
        return;
      }
      if (photo.hasSelection() || photos.stored(current) !== null) {
        event.preventDefault();
        event.stopImmediatePropagation();
        message = photos.SEND;
        update();
        return;
      }
      clearSaveErrors();
      clocks.refresh();
      if (!busy && !clockRequest && !position?.pending && !isOffline() &&
          !revoked && !unverified && !conflicting && !current) {
        return; // The ordinary online workflow is independent of local storage.
      }
      event.preventDefault();
      event.stopImmediatePropagation();
      if (busy || clockRequest || position?.pending || isOffline() || revoked || unverified ||
          conflicting || needsPlanCheck()) {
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
        if (!isOffline() && form.isConnected) {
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
      if (lostIdentity() || !root.isConnected) return;
      if (saved === REVOKED) {
        revoked = true;
      } else if (saved) {
        current = saved;
        if (saved.fields.device_position && !position) {
          conflicting = true;
        } else if (root.dataset.bound === "true") {
          // A bound response with the same identifier is a server validation
          // response. Keep the echoed input and any newly shown clock choices.
          conflicting = photos.stored(saved) !== null || !sameFields(saved.fields, clocks.submittedFields());
          // The full page warns immediately, until we know the observations are safe.
          if (!conflicting && !edits && root.closest("main[data-vr-form-page]")) markClean();
          if (!conflicting && saved.attempted) {
            await saveRow(saved.fields, false);
          }
        } else if (edits) {
          conflicting = true;
        } else {
          restore(form, saved.fields);
          openFieldData(form);
          clocks.restore(saved.fields);
          try {
            attachClockCheck(saved.clockCheck);
          } catch {
            // An unreadable local clock check does not prevent restoring the observations.
          }
          markClean();
          if (!isReadyToSend(saved) && !saved.attempted) saveConfirmation = "Saved collection restored from this device.";
        }
      }
    }).catch(() => { unavailable = true; }).finally(() => {
      ready = true;
      busy = false;
      if (otherRevision()) {
        verify();
      }
      update();
    });
  }

  function recovery(root) {
    const { scope } = root.dataset;
    const status = root.querySelector("[data-field-recovery-status]");
    const list = root.querySelector("[data-field-recovery-list]");
    const csrf = root.querySelector("[name=csrfmiddlewaretoken]").value;
    const printTemplate = root.querySelector("[data-field-print-template]");
    const positionTemplate = root.querySelector("[data-field-recovery-position]");
    // A late page must not check saved entries in the newly selected lab.
    const initialSignIn = root.dataset.signIn;
    const signInKey = initialSignIn && preparedWork?.canQueue && preparedWork.signInKey(initialSignIn).catch(() => undefined);
    const signInChanged = () => !window.vrFieldIdentity?.sameSignIn(initialSignIn);
    let queueRequested = true;
    let queueUnavailable = !signInKey;
    let drainingQueue = false;
    let leaving = false;
    let checking = false;
    let printing = false;
    let sending;
    let readinessRefreshPending = false;
    let denied;
    let outcomeMessage;
    const discarding = new Set();
    const queueIssues = new Map();
    root.hidden = false;

    function refreshReadiness() {
      if (readinessRefreshPending && !checking && !printing && !sending && !drainingQueue) {
        readinessRefreshPending = false;
        refresh();
        return true;
      }
      return false;
    }

    function canAutoSend() {
      return !queueUnavailable && !leaving && !denied && navigator.onLine && !document.hidden && root.isConnected &&
        !signInChanged() && !root.closest("[inert]") &&
        !document.querySelector(".modal.show, [data-field-collection] form:not([hidden])");
    }

    async function drainQueue(entries) {
      if (!queueRequested || drainingQueue || checking || printing || sending || discarding.size || !canAutoSend()) return;
      queueRequested = false;
      if (!entries.length) return;
      drainingQueue = true;
      let started = false;
      try {
        // The next foreground tab waits for this pass to finish. Every snapshot
        // is checked and claimed again before posting, including after a handoff.
        await navigator.locks.request(`vr-field-delivery:${scope}`, async () => {
          for (const entry of entries) {
            if (!canAutoSend() || printing || sending || checking || discarding.size) {
              queueRequested = true;
              break;
            }
            started = true;
            if (!await sendEntry(null, entry, true)) {
              if (!canAutoSend()) queueRequested = true;
              break;
            }
          }
        });
      } catch {
        if (!denied && root.isConnected) {
          queueUnavailable = true;
          status.textContent = outcomeMessage = QUEUE_UNAVAILABLE;
        }
      } finally {
        drainingQueue = false;
        if (started || queueUnavailable || readinessRefreshPending || queueRequested && canAutoSend()) await refresh();
      }
    }

    function showDenial(state) {
      denied = state;
      sending?.abort();
      const hadFocus = list.contains(document.activeElement);
      list.replaceChildren();
      list.hidden = true;
      status.textContent = state === REVOKED ? PREPARATION_REVOKED : LAB_RECOVERY || RECONNECT;
      if (hadFocus) {
        focusStatus();
        // A long list can leave the message above the viewport or under the portal header.
        status.scrollIntoView({ block: "center" });
      }
    }

    // Another tab can switch labs before the browser delivers its cookie change event.
    function currentSignIn() {
      if (!denied && signInChanged()) showDenial(UNVERIFIED);
      return !denied;
    }

    // Check before the document's form dialog can open a saved sample link
    // and before a row action can show details or start a delivery check.
    function guardSavedAction(event) {
      if (!list.contains(event.target) || currentSignIn()) return;
      event.preventDefault();
      event.stopPropagation();
    }
    for (const type of ["click", "auxclick", "contextmenu"]) {
      window.addEventListener(type, guardSavedAction, true);
    }

    function focusStatus() {
      status.tabIndex = -1;
      status.focus({ preventScroll: true });
    }

    function reloadAfterSend() {
      const preparation = preparations.get(root);
      if (!preparation || preparation.inUse()) return false;
      try {
        sessionStorage.setItem(SEND_DONE_RETURN, scope);
      } catch {
        return false;
      }
      location.reload();
      return true;
    }

    function returnedAfterSend() {
      try {
        if (sessionStorage.getItem(SEND_DONE_RETURN) !== scope) return false;
        sessionStorage.removeItem(SEND_DONE_RETURN);
        return true;
      } catch {
        return false;
      }
    }

    async function sendEntry(button, entry, automatic = false) {
      const active = () => automatic ? root.isConnected : button.isConnected && !button.closest("[inert]");
      if (sending || printing || checking || discarding.size || denied || !navigator.onLine || !active() ||
          (automatic && !canAutoSend())) return false;
      const request = new AbortController();
      const canContinue = () => !request.signal.aborted && !denied && navigator.onLine && active() && !signInChanged();
      const canDispatch = () => canContinue() && (!automatic || canAutoSend());
      const entryKey = key(entry);
      sending = request;
      outcomeMessage = undefined;
      button?.setAttribute("aria-disabled", "true");
      status.textContent = automatic ? "Checking the queued collection…" : "Checking the saved collection…";
      let timeout = setTimeout(() => request.abort(), CONNECTION_TIMEOUT);
      let dispatched = false;
      let refreshNeeded = false;
      let reloading = false;
      let canSendNext = false;
      let message = SEND_CHECK_FAILED;
      try {
        const metadata = collectionMetadata(entry);
        const registration = await readRegistration(root, csrf, [metadata], request.signal);
        const { queuedFor, ...snapshot } = entry;
        const remote = registration.entries && collectionStatus(registration.entries, entry);
        const url = savedCollectionUrl(remote);
        if (!canDispatch()) {
          if (automatic) message = undefined;
          return false;
        }
        if (automatic && queuedFor?.verifiedAt !== String(registration.verified_at)) return false;
        if (remote?.state !== "open" || remote.owned !== true || !url) {
          refreshNeeded = true;
          message = remote ? "This saved collection is unavailable to send. Check its status below." : SEND_CHECK_FAILED;
          return remote?.state === "stale" || remote?.state === "blocked";
        }

        if (photos.stored(entry) === false) {
          message = photos.UNREADABLE;
          return false;
        }
        // Claim this exact snapshot before dispatch. Another tab can only send
        // or edit the version it opened, and a closed tab can recover this claim.
        const pending = { ...snapshot, attempted: true, directSend: true, version: draftVersion() };
        const claim = await replace(entryKey, entry, pending);
        if (claim !== "ok") {
          if (claim === REVOKED) showDenial(REVOKED);
          refreshNeeded = true;
          message = SEND_CHANGED;
          return claim === "conflict";
        }
        if (!canDispatch()) {
          // If execution continues before dispatch, release this unchanged claim.
          // Recovery treats an interrupted claim as unconfirmed after a tab closes.
          await replace(entryKey, pending, entry);
          if (automatic) message = undefined;
          return false;
        }

        const body = deliveryBody(pending);
        if (pending.photo) {
          clearTimeout(timeout);
          timeout = setTimeout(() => request.abort(), PHOTO_DELIVERY_TIMEOUT);
        }
        status.textContent = automatic ? "Sending queued collection…" : "Sending collection…";
        const response = fetch(url, {
          method: "POST", body, credentials: "same-origin", redirect: "manual", cache: "no-store",
          signal: request.signal,
          headers: { "X-CSRFToken": csrf, "X-VR-Form": "1", "X-Field-Collection-Send": "1", [SCOPE_HEADER]: scope },
        });
        dispatched = true;
        preparedWork?.notify({ scope, state: "drafts-changed", readinessChanged: true });
        refreshNeeded = true;
        message = SEND_UNCONFIRMED;

        const result = await response;
        clearTimeout(timeout);
        const state = result.headers.get(STATE_HEADER);
        if (result.type === "opaqueredirect" || result.status === 401 || result.status === 403) {
          await denyAccess(scope, state === REVOKED ? REVOKED : UNVERIFIED);
          return;
        }
        if (!canContinue()) return false;
        if (result.status === 204 && result.headers.get(RECORDED_HEADER) === pending.delivery_id) {
          const removed = await replace(entryKey, pending, undefined);
          const alreadyRemoved = removed === "conflict" && (await lookup(scope, entryKey)) === undefined;
          if (removed === "ok" || alreadyRemoved) {
            message = SEND_DONE;
            canSendNext = true;
            await preparedWork?.forget(scope, String(registration.verified_at), entry.submission_id, entry.sample_id)
              .catch(() => {});
            if (canContinue() && preparations.has(root)) {
              // Automatic delivery leaves every open page and form in place.
              reloading = !automatic && reloadAfterSend();
              if (!reloading) {
                if (!automatic || canAutoSend()) preparations.get(root).retire(entry, focusStatus);
                message += " " + REFRESH_PLAN;
              }
            }
          } else if (removed === REVOKED) {
            showDenial(REVOKED);
          } else {
            message = "The laboratory confirmed the sent collection. The saved copy on this device changed.";
            canSendNext = removed === "conflict";
          }
        } else if ((result.status === 422 && state === "collection-invalid") ||
            (result.status === 409 && state === "collection-blocked")) {
          // This response is a definitive refusal. Keep the observations and
          // let the sampler correct or review them on the collection form.
          const resultBody = await result.json().catch(() => null);
          const problems = Array.isArray(resultBody?.problems) ? resultBody.problems : [];
          const refusal = problems.join(" ") || (result.status === 409 ?
            "This sample is no longer awaiting collection on a draft submission." : SEND_REFUSED);
          const draft = { ...pending, attempted: false, directSend: false, readyToSend: false, refusal, version: draftVersion() };
          const restored = await replace(entryKey, pending, draft);
          if (restored === REVOKED) showDenial(REVOKED);
          message = restored === "ok" ? SEND_REFUSED : SEND_CHANGED;
          canSendNext = restored === "ok" || restored === "conflict";
          if (automatic && restored === "ok") {
            queueIssues.set(draft.delivery_id, { version: draft.version, message });
          }
        } else if (result.status === 409 && state === "delivery-conflict") {
          message = SEND_CONFLICT;
          canSendNext = true;
          if (automatic) queueIssues.set(pending.delivery_id, { version: pending.version, message });
        }
      } catch {
        if (dispatched) message = SEND_UNCONFIRMED;
      } finally {
        clearTimeout(timeout);
        if (!reloading) {
          sending = undefined;
          button?.removeAttribute("aria-disabled");
          if (currentSignIn() && root.isConnected) {
            if (automatic) {
              if (message) status.textContent = outcomeMessage = message;
            } else if (refreshNeeded || !navigator.onLine) {
              await refresh({ message });
            } else {
              status.textContent = outcomeMessage = message;
            }
          }
          if (!automatic && !refreshReadiness() && queueRequested && canAutoSend()) refresh();
        }
      }
      return canSendNext;
    }

    async function printEntry(button, item, entry) {
      if (printing || sending || !currentSignIn() || !navigator.onLine) {
        return;
      }
      if (typeof window.print !== "function") {
        status.textContent = PRINT_UNAVAILABLE;
        return;
      }

      const wasFocused = document.activeElement === button;
      const restoreFocus = printFocus(button);
      const previousMessage = status.textContent;
      const checkingPrint = "Checking access to the saved collection…";
      const canContinue = () => currentSignIn() && button.isConnected && !button.closest("[inert]") && navigator.onLine;
      printing = true;
      button.disabled = true;
      status.textContent = checkingPrint;
      try {
        const remote = await checkPrintAccess(root, csrf, entry);
        if (!canContinue()) {
          return;
        }
        if (!remote) {
          status.textContent = PRINT_ACCESS_FAILED;
          return;
        }
        if (!canPrintSaved(remote)) {
          if (remote.owned === true) {
            button.remove();
          } else {
            list.replaceChildren();
            list.hidden = true;
          }
          status.textContent = PRINT_DENIED;
          return;
        }
        // The authority check and the local version must describe the same saved copy.
        const saved = await lookup(scope, key(entry)).catch(() => STORAGE_UNAVAILABLE);
        if (!canContinue()) {
          return;
        }
        if (saved === REVOKED) {
          showDenial(REVOKED);
        } else if (saved === STORAGE_UNAVAILABLE) {
          status.textContent = STORAGE_UNAVAILABLE;
        } else if (!saved || saved.version !== entry.version) {
          item.remove();
          list.hidden = !list.children.length;
          status.textContent = "The saved collection changed on this device. Reload this page to review it.";
        } else {
          printCollection(root, saved, { state: remote.state, restoreFocus });
        }
      } catch (error) {
        if (currentSignIn()) status.textContent = PRINT_FAILED;
      } finally {
        printing = false;
        button.disabled = false;
        if (status.textContent === checkingPrint) {
          status.textContent = previousMessage;
        }
        if (wasFocused && !button.isConnected && root.isConnected && !root.closest("[inert]") &&
            document.activeElement === document.body) {
          focusStatus();
        } else {
          restoreFocus();
        }
        if (!refreshReadiness() && queueRequested && canAutoSend()) refresh();
      }
    }

    function localDetails(entry) {
      const details = document.createElement("details");
      details.className = "w-100";
      const summary = document.createElement("summary");
      const facts = document.createElement("dl");
      summary.textContent = "View saved details";
      summary.dataset.fieldRecoveryFocus = "summary";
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
        description.textContent = name.endsWith("_occurrence") ?
          occurrenceOffset(entry.fields, name.slice(0, -"_occurrence".length)) : entry.fields[name];
        fact.append(term, description);
        facts.append(fact);
      }
      const { readings, preservation } = fieldDataEntries(entry.fields);
      const fieldFacts = [
        ...(photos.stored(entry) !== null ? [["Collection photo", photos.describe(entry)]] : []),
        ...readings.map(({ label, value, unit, time, instrument }) =>
          [label, [`${value || "No value"} ${unit}`.trim(), time, instrument].filter(Boolean).join(" · ")]),
        ...(preservation ? [
          ["Time filtered", preservation.filtered || "Not recorded"],
          ["Preservative added", [preservation.preservative, preservation.added].filter(Boolean).join(" · ") || "Not recorded"],
        ] : []),
      ];
      for (const [label, value] of fieldFacts) {
        const fact = document.createElement("div");
        fact.className = "vr-fact";
        const term = document.createElement("dt");
        const description = document.createElement("dd");
        term.textContent = label;
        description.textContent = value;
        fact.append(term, description);
        facts.append(fact);
      }
      details.append(summary, facts);
      const position = readDevicePosition(entry.fields.device_position);
      if (position && positionTemplate) {
        const reading = positionTemplate.content.firstElementChild.cloneNode(true);
        showDevicePosition(reading, position);
        details.append(reading);
      }
      return { details, summary };
    }

    function add(entry, remote, queued) {
      const item = document.createElement("li");
      item.className = "d-flex flex-column align-items-start gap-2 mb-3";
      item.dataset.fieldRecoveryDelivery = entry.delivery_id;
      const label = remote?.label || (remote?.owned ? entry.identity?.sample || "Sample record " + entry.sample_id :
        "Saved collection");
      const description = document.createElement("p");
      description.className = "mb-0";
      const url = savedCollectionUrl(remote);
      let link;
      if (url) {
        link = document.createElement("a");
        link.href = url;
        link.textContent = label;
        link.dataset.fieldRecoveryFocus = "link";
        description.append(link);
      } else {
        description.append(label);
      }
      const state = remote?.state;
      if (remote?.owned && entry.refusal) description.append(" — " + entry.refusal);
      const ready = remote?.owned === true && state === "open" && isReadyToSend(entry);
      const pending = remote?.owned === true && directSendPending(entry);
      if (state === "stale") {
        description.append(" — " + STALE);
      } else if (state === "blocked") {
        description.append(" — This saved collection cannot be sent. Check the submission or contact the laboratory.");
      } else if (ready || pending) {
        const readyLabel = document.createElement("span");
        readyLabel.textContent = pending ? "Delivery unconfirmed" : queued ? QUEUED_FOR_DELIVERY : READY_TO_SEND;
        description.append(" — ", readyLabel);
      }
      const discard = window.vrUi.button("Discard saved collection", "destructive", true);
      discard.dataset.fieldRecoveryFocus = "discard";
      discard.setAttribute("aria-label", "Discard saved collection for " + label);
      confirmDiscard(discard, async () => {
        if (!navigator.onLine || printing || sending || !currentSignIn()) {
          return;
        }
        discard.disabled = true;
        discarding.add(entry.version);
        try {
          const registration = await checkRegistration(root, csrf, []);
          if (registration === REVOKED || registration === UNVERIFIED || !currentSignIn()) {
            return;
          }
          const result = await replace(key(entry), entry, undefined, {
            lostIdentity: () => denied || signInChanged(),
          });
          if (!currentSignIn()) return;
          if (result === "ok") {
            status.textContent = "Saved collection discarded from this device.";
            item.remove();
            list.hidden = !list.children.length;
            focusStatus();
          } else {
            await refresh();
          }
        } catch (error) {
          if (!currentSignIn()) return;
          status.textContent = RECONNECT + " The saved collection was kept.";
          discard.disabled = false;
        } finally {
          discarding.delete(entry.version);
          if (queueRequested && canAutoSend()) refresh();
        }
      });
      const issue = queueIssues.get(entry.delivery_id);
      const needsReview = remote?.owned === true && issue?.version === entry.version;
      item.append(description);
      let details, summary;
      if (remote?.owned) {
        if (needsReview) {
          const note = document.createElement("p");
          note.className = "vr-form-note mb-0";
          note.textContent = issue.message;
          item.append(note);
        }
        ({ details, summary } = localDetails(entry));
        item.append(details);
      }
      let send;
      if (link && (ready || pending && state === "open")) {
        const action = pending ? "Retry send collection" : "Send collection";
        send = window.vrUi.button(action, "secondary", true);
        send.setAttribute("aria-label", `${action} for ${label}`);
        send.dataset.fieldRecoverySend = entry.delivery_id;
        send.dataset.fieldRecoveryFocus = "send";
        send.addEventListener("click", () => sendEntry(send, entry));
        item.append(send);
      }
      let print;
      if (printTemplate && canPrintSaved(remote)) {
        print = window.vrUi.button("Print saved collection", "secondary", true);
        print.insertAdjacentHTML("afterbegin", window.vrUi.icon("printer"));
        print.setAttribute("aria-label", "Print saved collection for " + label);
        print.dataset.fieldRecoveryPrint = entry.delivery_id;
        print.dataset.fieldRecoveryFocus = "print";
        print.addEventListener("click", () => printEntry(print, item, entry));
        item.append(print);
      }
      item.append(discard);
      list.append(item);
      return { link, print, send, discard, details, summary, needsReview };
    }

    async function refresh({ message, focusConfirmation = false, detail } = {}) {
      if (detail?.queue) queueRequested = true;
      if (sending) {
        if (!navigator.onLine || signInChanged()) sending.abort();
        return;
      }
      if (!currentSignIn() || checking || printing || drainingQueue) {
        return;
      }
      readinessRefreshPending = false;
      if (message) outcomeMessage = message;
      const focused = document.activeElement;
      const focusedAction = list.contains(focused) ? focused : null;
      const focusedDelivery = focusedAction?.closest("[data-field-recovery-delivery]")?.dataset.fieldRecoveryDelivery;
      const focusedDetailsOpen = focusedAction?.closest("details")?.open;
      list.replaceChildren();
      list.hidden = true;
      if (!navigator.onLine) {
        status.textContent = "Reconnect to check saved collections.";
        if (focusedAction) {
          focusStatus();
        }
        return;
      }
      checking = true;
      status.textContent = outcomeMessage || "Checking saved collections…";
      let nextFocus;
      let queuedEntries = [];
      try {
        const entries = await lookup(scope).catch(() => null);
        if (!currentSignIn() || !navigator.onLine) {
          return;
        }
        if (!entries) {
          status.textContent = STORAGE_UNAVAILABLE;
          if (document.querySelector("[data-field-shipment-declaration] details")) {
            // The open declaration needs registration checks even when local storage is blocked.
            await checkRegistration(root, csrf, []);
          }
          return;
        }
        if (entries === REVOKED) {
          reportDenial(scope, REVOKED);
          return;
        }
        const binding = window.vrFieldIdentity?.current();
        const plans = binding?.scope === scope ? await preparedWork?.entries(binding).catch(() => []) : [];
        const targets = new Set(entries.map((entry) => [entry.submission_id, entry.sample_id, entry.expected_revision].join("/")));
        const metadata = (plans || []).filter((entry) =>
          !targets.has([entry.submission_id, entry.sample_id, entry.expected_revision].join("/")));
        const requests = entries.concat(metadata);
        const visible = [];
        for (const [start, end] of statusBatches(requests)) {
          // Reading prepared plans and confirming earlier batches both yield to other tabs.
          if (!currentSignIn() || !navigator.onLine) return;
          const batch = requests.slice(start, end);
          const declarations = batch.filter((entry) => entry.sample_id === "");
          const payload = batch.filter((entry) => entry.sample_id !== "").map((entry) =>
            entry.attempted && !directSendPending(entry) ? recoveryPayload(entry) : collectionMetadata(entry));
          const signal = window.AbortSignal?.timeout?.(CONNECTION_TIMEOUT);
          const states = await checkRegistration(root, csrf, payload, signal, declarations);
          if (!currentSignIn() || states === REVOKED || states === UNVERIFIED || !navigator.onLine) {
            return;
          }
          const localBatch = entries.slice(start, end);
          const receiptChecks = localBatch.filter((entry) => {
            // A claim can survive a tab closing before it dispatches. For these
            // rows send only metadata until the server sees an owned receipt.
            const remote = collectionStatus(states, entry);
            return directSendPending(entry) && remote?.owned === true && remote.has_receipt === true;
          });
          const receipts = receiptChecks.length ? await checkRegistration(root, csrf,
            receiptChecks.map(recoveryPayload), window.AbortSignal?.timeout?.(CONNECTION_TIMEOUT)).catch(() => []) : [];
          if (!currentSignIn() || !navigator.onLine) return;
          for (const entry of localBatch) {
            const metadata = collectionStatus(states, entry);
            const receipt = collectionStatus(receipts, entry);
            const remote = receipt || (receiptChecks.includes(entry) ? { ...metadata, state: "pending" } : metadata);
            if (remote?.state === "recorded" && remote.owned === true && entry.attempted) {
              if (await replace(key(entry), entry, undefined) === "ok") {
                outcomeMessage = COLLECTION_CONFIRMED;
                if (directSendPending(entry) && canAutoSend() && preparations.get(root)?.retire(entry, focusStatus)) {
                  outcomeMessage += " " + REFRESH_PLAN;
                }
              }
            } else {
              visible.push({ entry, remote });
            }
          }
        }
        const currentSignInKey = await signInKey;
        if (!currentSignIn() || !navigator.onLine || readinessRefreshPending) {
          return;
        }
        let needsReview = false;
        for (const { entry, remote } of visible) {
          const queued = !queueUnavailable && isQueuedForDelivery(entry) && entry.queuedFor.signInKey === currentSignInKey;
          if (queued && remote?.owned === true && remote.state === "open") queuedEntries.push(entry);
          const controls = add(entry, remote, queued);
          needsReview ||= controls.needsReview;
          if (focusedDelivery === entry.delivery_id) {
            if (focusedDetailsOpen && controls.details) controls.details.open = true;
            nextFocus = controls[focusedAction.dataset.fieldRecoveryFocus] || controls.link || controls.discard;
          }
        }
        list.hidden = !visible.length;
        const summary = outcomeMessage || (visible.length ?
          "Saved on this device until the laboratory confirms delivery." : "No collections are saved on this device.");
        status.textContent = needsReview && outcomeMessage !== SEND_REFUSED && outcomeMessage !== SEND_CONFLICT ?
          summary + " Some queued collections need review." : summary;
      } catch (error) {
        if (!denied && navigator.onLine) {
          status.textContent = [outcomeMessage, "Could not check saved collections. Check your connection and reload this page."]
            .filter(Boolean).join(" ");
        }
      } finally {
        checking = false;
        if ((focusedAction || focusConfirmation) && document.activeElement === document.body &&
            root.isConnected && !root.closest("[inert]")) {
          if (nextFocus) {
            nextFocus.focus({ preventScroll: true });
          } else {
            focusStatus();
          }
        }
        if (!refreshReadiness()) void drainQueue(queuedEntries).catch(() => {});
      }
    }

    document.addEventListener("vr:field-access-denied", (event) => {
      if (event.detail.scope === scope && root.isConnected) {
        showDenial(event.detail.state);
      }
    });
    document.addEventListener("vr:field-identity-changed", () => {
      if (root.isConnected) currentSignIn();
    });
    document.addEventListener("vr:field-drafts-changed", (event) => {
      const change = event.detail;
      if (change?.scope !== scope || !root.isConnected) return;
      if (change.queuedBySampler) queueRequested = true;
      if (change.readinessChanged && !discarding.has(change.removedVersion)) readinessRefreshPending = true;
      if (!refreshReadiness() && change.queuedBySampler && canAutoSend()) refresh();
    });
    document.addEventListener("hidden.bs.modal", (event) => {
      if (event.target.id !== "vr-form-dialog" && queueRequested && canAutoSend()) refresh();
    });
    window.addEventListener("pagehide", () => { leaving = true; sending?.abort(); });
    window.addEventListener("pageshow", (event) => { if (event.persisted) leaving = false; });
    root.addEventListener("vr:field-refresh", refresh);
    const focusConfirmation = returnedAfterSend();
    refresh({ message: focusConfirmation ? SEND_DONE : undefined, focusConfirmation });
  }

  function updateShipmentReview(event) {
    const link = document.querySelector("[data-field-review-url]");
    const note = document.querySelector("[data-field-review-offline]");
    if (!link || !note) return;
    // The preparation page can arrive after another tab switches labs.
    const signIn = link.dataset.signIn;
    const changed = signIn && !window.vrFieldIdentity?.sameSignIn(signIn);
    const disabled = !navigator.onLine || Boolean(changed);
    if (disabled) {
      event?.preventDefault();
      note.textContent = changed ?
        "If you switched labs, switch back to review this shipment. Otherwise, sign in again and reopen it." :
        "Reconnect to review the latest draft.";
      link.removeAttribute("href");
      link.setAttribute("aria-describedby", note.id);
    } else {
      link.setAttribute("href", link.dataset.fieldReviewUrl);
      link.removeAttribute("aria-describedby");
    }
    link.classList.toggle("disabled", disabled);
    link.setAttribute("aria-disabled", String(disabled));
    note.hidden = !disabled;
  }

  function preparedShipmentDeclaration(root) {
    const declaration = root.querySelector("details");
    const status = root.querySelector("[data-field-declaration-status]");
    const { scope, verifiedAt, expiredMessage } = root.dataset;
    const initial = window.vrFieldIdentity?.current();
    const offlineUntil = Number(root.dataset.offlineUntil);
    const serverNow = Number(root.dataset.serverNow);
    const elapsed = elapsedTimer();
    let expiryTimer;

    function hide(message) {
      // Keep the first reason unless the laboratory specifically confirms revocation.
      if (!declaration.isConnected && (message !== PREPARATION_REVOKED || status.textContent === message)) return;
      clearTimeout(expiryTimer);
      const focused = declaration.contains(document.activeElement);
      declaration.remove();
      status.textContent = message;
      status.hidden = false;
      if (focused) status.focus({ preventScroll: true });
    }

    function check() {
      if (!declaration.isConnected) return;
      clearTimeout(expiryTimer);
      const binding = window.vrFieldIdentity?.current();
      const remaining = Math.min(offlineUntil, binding?.offlineUntil || offlineUntil) - serverNow - elapsed();
      if (remaining <= 0) {
        hide(expiredMessage);
      } else if (!binding || binding.scope !== scope || binding.verifiedAt !== verifiedAt ||
          binding.loginMarker !== initial?.loginMarker) {
        hide(PREPARATION_UNVERIFIED);
      } else {
        expiryTimer = setTimeout(check, Math.min(remaining, 2147483647));
      }
    }

    root.hidden = false;
    check();
    declaration.addEventListener("toggle", check);
    declaration.addEventListener("vr:field-shipment-changed", () => hide(SHIPMENT_CHANGED));
    document.addEventListener("vr:field-identity-changed", check);
    document.addEventListener("visibilitychange", () => {
      check();
      if (!document.hidden && navigator.onLine && declaration.isConnected) {
        document.querySelector("[data-field-recovery]").dispatchEvent(new Event("vr:field-refresh"));
      }
    });
    for (const event of ["focus", "pageshow", "online", "offline"]) {
      window.addEventListener(event, check);
    }
    window.addEventListener("pagehide", () => {
      hide("Reload this page while connected to prepare the shipment declaration again.");
    });
    document.addEventListener("vr:field-access-denied", (event) => {
      if (event.detail.scope === scope) {
        hide(event.detail.state === REVOKED ? PREPARATION_REVOKED : PREPARATION_UNVERIFIED);
      }
    });
  }

  const handoverField = {
    accessHandovers, notifyHandovers, preparedWork, elapsedTimer, readRegistration, denyAccess, confirmDiscard, localSaveError,
    printFocus, printSheet, preserveObservations,
    REVOKED, UNVERIFIED, STORAGE_UNAVAILABLE, SCOPE_HEADER, STATE_HEADER, CONNECTION_TIMEOUT,
    PHOTO_DELIVERY_TIMEOUT, LAB_RECOVERY,
    directChangeKey: "vr-field-direct-handover-changed",
    transferChangeKey: "vr-field-sampler-transfer-changed",
  };
  const handoverPrint = window.vrHandoverPrint?.(handoverField);
  const initHandovers = window.vrCarrierHandovers?.(handoverField, handoverPrint);
  const initDirectHandovers = window.vrDirectHandovers?.(handoverField, handoverPrint);
  const transfers = window.vrSamplerTransfers?.(handoverField, handoverPrint);
  const newCollections = window.vrNewCollections?.({
    preparedWork, accessNewCollections, collectionClocks, localSaveError, commitDates, confirmDiscard, photos, printSheet, RECORDED_HEADER,
    readRegistration, denyAccess, occurrenceOffset, elapsedTimer, REVOKED, UNVERIFIED, STORAGE_UNAVAILABLE, RECONNECT, CONNECTION_TIMEOUT,
    SCOPE_HEADER, STATE_HEADER, PHOTO_DELIVERY_TIMEOUT, PREPARATION_EXPIRED, PREPARATION_UNVERIFIED, PREPARATION_REVOKED,
  });

  function init() {
    initHandovers?.();
    initDirectHandovers?.();
    transfers?.init();
    const shell = document.querySelector("[data-field-offline]:not([data-field-ready])");
    if (shell && preparedWork) {
      shell.dataset.fieldReady = "";
      preparedWork.shell(shell, (root, offlineForm) => {
        window.vrControls?.init(root);
        if (root.hasAttribute("data-field-handover")) {
          initHandovers(offlineForm.recheck);
        } else if (root.hasAttribute("data-field-direct-handover")) {
          initDirectHandovers(offlineForm.recheck);
        } else if (root.hasAttribute("data-field-transfer")) {
          transfers.capture(root, offlineForm.recheck);
        } else if (root.hasAttribute("data-field-new-collection")) {
          root.dataset.fieldReady = "";
          newCollections?.form(root, offlineForm);
        } else {
          root.dataset.fieldReady = "";
          collection(root, offlineForm);
        }
      }, preserveObservations, bottleCamera, async (scope, submissionId, revision) => {
        // On an explicit return to online review, retire a known stale or closed copy
        // before navigation. Only the public URL and cookie name belong in the shell.
        const prefix = shell.dataset.csrfCookieName + "=";
        const csrf = document.cookie.split("; ").find((part) => part.startsWith(prefix))?.slice(prefix.length);
        if (csrf) {
          const check = { dataset: { scope, collectionCheckUrl: shell.dataset.collectionCheckUrl } };
          await readRegistration(check, csrf, [], AbortSignal.timeout(CONNECTION_TIMEOUT), false,
            [{ submission_id: submissionId, expected_revision: revision }]).catch(() => {});
        }
      }, newCollections, transfers);
    }
    updateShipmentReview();
    document.querySelectorAll("[data-field-shipment-declaration]:not([data-field-ready])").forEach((root) => {
      root.dataset.fieldReady = "";
      preparedShipmentDeclaration(root);
    });
    document.querySelectorAll("[data-field-preparation]:not([data-field-ready])").forEach((root) => {
      root.dataset.fieldReady = "";
      preparation(root);
    });
    document.querySelectorAll("[data-field-collection][data-scope]:not([data-field-ready])").forEach((root) => {
      if (root.dataset.scope && !root.closest("[inert]")) {
        root.dataset.fieldReady = "";
        const delivery = root.querySelector("input[name=delivery_id]");
        if (UUID.test(delivery?.value)) {
          collection(root);
        } else {
          root.dataset.fieldCollectionFallback = "";
        }
      }
    });
    document.querySelectorAll("[data-field-recovery]:not([data-field-ready])").forEach((root) => {
      root.dataset.fieldReady = "";
      recovery(root);
    });
    if (newCollections) {
      document.querySelectorAll("[data-field-new-collection][data-scope]:not([data-field-ready])").forEach((root) => {
        root.dataset.fieldReady = "";
        newCollections.form(root);
      });
      document.querySelectorAll("[data-field-project-preparation]:not([data-field-ready])").forEach((root) => {
        root.dataset.fieldReady = "";
        newCollections.preparation(root);
      });
      document.querySelectorAll("[data-field-new-recovery]:not([data-field-ready])").forEach((root) => {
        root.dataset.fieldReady = "";
        newCollections.recovery(root);
      });
    }
    document.querySelectorAll("[data-field-clock]:not([data-field-ready])").forEach((root) => {
      root.dataset.fieldReady = "";
      deviceClock(root);
    });
    document.querySelectorAll("[data-field-revoked]:not([data-field-ready])").forEach((root) => {
      root.dataset.fieldReady = "";
      if (root.dataset.scope) {
        revoke(root.dataset.scope).catch(() => {
          const status = document.createElement("p");
          status.setAttribute("role", "status");
          status.textContent = STORAGE_UNAVAILABLE + " Some saved field records may still be on this device.";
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
      setDeliveryClock(event.detail.formData);
    }
  });

  document.addEventListener("htmx:beforeOnLoad", (event) => {
    const { elt, xhr } = event.detail;
    const state = forms.get(elt);
    const redirect = xhr.getResponseHeader("HX-Redirect");
    if (!state) {
      // Corrected legacy forms have no delivery ID or local draft handlers.
      if (redirect && blockUnmanagedPlan(elt.closest?.("[data-field-collection-fallback]"))) {
        event.preventDefault();
      }
      return;
    }
    const denied = xhr.getResponseHeader("X-Field-Collection-State");
    if (denied === REVOKED) {
      state.revoked();
      denyAccess(state.scope, REVOKED);
      return;
    } else if (denied === "scope-mismatch" || denied === "registration-required" || xhr.status === 401 || xhr.status === 403) {
      state.unverified();
      reportDenial(state.scope, UNVERIFIED);
      return;
    }
    const sent = state.sent;
    const recorded = xhr.getResponseHeader("X-Field-Collection-Recorded");
    if (xhr.status < 300 && redirect && recorded && UUID.test(recorded)) {
      event.preventDefault();
      const [, submissionId, sampleId] = state.offlineKey;
      const cleanups = [preparedWork?.forget(state.scope, state.verifiedAt, submissionId, sampleId)];
      if (sent?.delivery_id === recorded) {
        state.confirm();
        cleanups.push(replace(key(sent), sent, undefined));
      }
      // Retire the confirmed copy even after a switch. Recheck the lab after
      // storage finishes, just before opening Planned samples.
      Promise.allSettled(cleanups).then(() => {
        if (state.canRedirect()) location.assign(redirect);
      });
    } else if (redirect && !state.canRedirect()) {
      event.preventDefault();
    }
  });

  function refreshForms(verify = false) {
    blockUnmanagedPlan(document.querySelector("[data-field-collection-fallback]"));
    document.querySelectorAll("[data-field-collection] form").forEach((form) => {
      const state = forms.get(form);
      state?.update();
      if (verify) {
        state?.verify();
      }
    });
  }

  function refresh(verify = false, queue = false) {
    updateShipmentReview();
    refreshForms(verify);
    document.querySelectorAll("[data-field-recovery]").forEach((root) => {
      root.dispatchEvent(new CustomEvent("vr:field-refresh", { detail: { queue } }));
    });
  }

  document.addEventListener("vr:form-ready", () => {
    init();
    refreshForms();
  });
  document.addEventListener("DOMContentLoaded", () => {
    guardDeviceLinks();
    preparedWork?.prune().catch(() => {});
    const review = document.querySelector("[data-field-review-url]");
    review?.addEventListener("click", updateShipmentReview);
    review?.addEventListener("auxclick", updateShipmentReview);
    review?.addEventListener("contextmenu", updateShipmentReview);
    init();
    blockUnmanagedPlan(document.querySelector("[data-field-collection-fallback]"));
  });
  document.addEventListener("vr:field-identity-changed", () => {
    updateShipmentReview();
    refreshForms();
    preparedWork?.prune().catch(() => {});
  });
  document.addEventListener("hidden.bs.modal", (event) => {
    if (event.target.id === "vr-form-dialog") {
      refresh();
    }
  });
  window.addEventListener("online", () => refresh(true, true));
  window.addEventListener("offline", () => refresh());
  window.addEventListener("focus", () => refresh(true));
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refresh(true, true);
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) {
      refresh(true, true);
    }
  });
})();
