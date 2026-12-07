// Prepared plans and the capture window share IndexedDB transactions with the existing
// draft and registration stores. Only the stable scope and verified sign-in select a plan.
window.vrPreparedWork = function (database) {
  "use strict";

  const EXPIRED = "Offline access has expired. Sign in again and prepare the samples again.";
  const UNVERIFIED = "Sign in again and prepare samples on this registered browser.";
  const REVOKED = "This browser registration was revoked. Contact the laboratory.";
  const EMPTY = "No samples are prepared on this device.";
  const STALE = "The prepared plan changed. Reopen the sample online to see the current plan.";
  const UNAVAILABLE = "Browser storage is unavailable. Check that this browser allows site storage.";
  const stores = ["prepared", "preparationClock", "revoked"];
  const identity = () => window.vrFieldIdentity?.current();
  const matches = (scope, verifiedAt) => window.vrFieldIdentity?.matches(scope, verifiedAt);
  let elapsedAnchor;
  let fingerprint;
  function windowKey(marker) {
    if (marker !== fingerprint?.marker) {
      const digest = crypto.subtle.digest("SHA-256", new TextEncoder().encode(marker)).then((bytes) =>
        Array.from(new Uint8Array(bytes), (value) => value.toString(16).padStart(2, "0")).join(""));
      fingerprint = { marker, digest };
    }
    return fingerprint.digest;
  }

  const channel = typeof BroadcastChannel === "function" ? new BroadcastChannel("vr-field-plans") : null;
  function changed(detail) {
    document.dispatchEvent(new CustomEvent("vr:field-plans-changed", { detail }));
  }
  const revokedKey = "vr-field-registration-revoked";
  if (channel) {
    channel.addEventListener("message", (event) => changed(event.data));
  } else {
    window.addEventListener("storage", (event) => {
      if (event.key === revokedKey && event.newValue) {
        changed({ scope: event.newValue, state: "registration-revoked" });
      }
    });
  }
  function notify(detail) {
    changed(detail);
    if (channel) {
      channel.postMessage(detail);
    } else if (detail.state === "registration-revoked") {
      try {
        // Only signal that the registration was revoked. IndexedDB owns its durable state.
        localStorage.setItem(revokedKey, detail.scope);
        localStorage.removeItem(revokedKey);
      } catch {
        // Browser privacy settings can prevent cross-tab notification.
      }
    }
  }

  async function transaction(operation) {
    const db = await database();
    return new Promise((resolve, reject) => {
      const tx = db.transaction(stores, "readwrite");
      let result;
      tx.oncomplete = () => resolve(result);
      tx.onabort = () => reject(tx.error);
      operation(tx, (value) => { result = value; });
    });
  }

  function deleteMatching(store, scope, matchesRecord) {
    const request = store.index("scope").openCursor(scope);
    request.onsuccess = () => {
      const cursor = request.result;
      if (cursor) {
        if (matchesRecord(cursor.value)) cursor.delete();
        cursor.continue();
      }
    };
  }

  function forget(scope, verifiedAt, submissionId, sampleId, revision, owned) {
    return transaction((tx) => {
      const store = tx.objectStore("prepared");
      const stale = (row) => row?.verifiedAt === verifiedAt && (!revision || +row.revision <= +revision);
      if (sampleId) {
        const key = [scope, submissionId, sampleId];
        const read = store.get(key);
        read.onsuccess = () => { if (stale(read.result)) store.delete(key); };
      } else {
        deleteMatching(store, scope, (row) => stale(row) && (!submissionId || row.submission_id === submissionId));
      }
    }).then(() => notify({ scope, verifiedAt, submissionId, sampleId, revision, owned }));
  }

  // Clean expired grants even after the associated cookie has expired. A new verified
  // sign-in also retires the previous window of that registration. Drafts stay untouched.
  async function prune() {
    const binding = identity();
    const tag = binding && await windowKey(binding.loginMarker);
    return transaction((tx) => {
      const cursor = tx.objectStore("preparationClock").openCursor();
      cursor.onsuccess = () => {
        if (!cursor.result) return;
        const grant = cursor.result.value;
        const superseded = binding?.scope === grant.scope && window.vrFieldIdentity.sameSignIn(binding.loginMarker) &&
          (binding.verifiedAt !== grant.verifiedAt || tag !== grant.windowKey);
        const elapsed = Date.now() - grant.wall;
        if (superseded || !grant.expired && (elapsed < 0 || grant.server + elapsed >= grant.until)) {
          deleteMatching(tx.objectStore("prepared"), grant.scope, (row) => row.verifiedAt === grant.verifiedAt);
          if (superseded) cursor.result.delete();
          else cursor.result.update({ ...grant, expired: true });
        }
        cursor.result.continue();
      };
    });
  }

  // Clock samples taken on a live page bound the server time from above. Across launches
  // advance its last checkpoint by wall time. Refuse a rollback we can observe. Within a
  // live page, the monotonic clock also advances the checkpoint through wall-clock changes.
  function advance(clock) {
    const wall = Date.now();
    const mono = performance.now();
    const same = elapsedAnchor?.scope === clock.scope && elapsedAnchor.verifiedAt === clock.verifiedAt;
    const server = Math.max(clock.server + wall - clock.wall,
      same ? elapsedAnchor.server + mono - elapsedAnchor.mono : 0);
    if (wall < clock.wall || !Number.isFinite(server) || server >= clock.until) {
      clock.expired = true;
    }
    Object.assign(clock, { server, wall });
    elapsedAnchor = { scope: clock.scope, verifiedAt: clock.verifiedAt, server, mono };
    return server;
  }

  function access(tx, scope, verifiedAt, tag, accept, deny) {
    const revoked = tx.objectStore("revoked").get(scope);
    revoked.onsuccess = () => {
      if (revoked.result || !matches(scope, verifiedAt)) {
        deny(revoked.result ? REVOKED : UNVERIFIED);
        return;
      }
      const clocks = tx.objectStore("preparationClock");
      const read = clocks.get(scope);
      read.onsuccess = () => {
        const clock = read.result;
        if (!clock || clock.verifiedAt !== verifiedAt || clock.windowKey !== tag) {
          deny(EMPTY);
          return;
        }
        clock.until = Math.min(clock.until, Number(identity()?.offlineUntil) || clock.until);
        advance(clock);
        clocks.put(clock);
        if (clock.expired) {
          deleteMatching(tx.objectStore("prepared"), scope, (row) => row.verifiedAt === verifiedAt);
          deny(EXPIRED);
        } else {
          accept(clock);
        }
      };
    };
  }

  async function remember(record, server, until, marker) {
    const tag = await windowKey(marker);
    const eligible = () => matches(record.scope, record.verifiedAt) && window.vrFieldIdentity.sameSignIn(marker);
    return transaction((tx, done) => {
      const { scope, verifiedAt } = record;
      const revoked = tx.objectStore("revoked").get(scope);
      revoked.onsuccess = () => {
        if (revoked.result || !eligible()) return;
        const clocks = tx.objectStore("preparationClock");
        const previous = clocks.get(scope);
        previous.onsuccess = () => {
          if (!eligible() || !Number.isFinite(server) || !(server < until)) return;
          const store = tx.objectStore("prepared");
          const read = store.get([scope, record.submission_id, record.sample_id]);
          read.onsuccess = () => {
            if (!eligible()) return;
            if (read.result?.verifiedAt === verifiedAt && +read.result.revision > +record.revision) return;
            const wall = Date.now();
            const prior = previous.result;
            if (prior && prior.windowKey !== tag) {
              deleteMatching(store, scope, (row) => row.windowKey !== tag);
            }
            if (prior?.windowKey === tag) {
              server = Math.max(server, prior.server + Math.max(0, wall - prior.wall));
            }
            if (!(server < until)) return;
            clocks.put({ scope, verifiedAt, until, server, wall, windowKey: tag });
            store.put({ ...record, windowKey: tag });
            done(true);
          };
        };
      };
    }).then((stored) => {
      if (stored) notify({ scope: record.scope });
      return stored;
    });
  }

  function getRecord(tx, scope, verifiedAt, tag, entryKey, accept, deny) {
    access(tx, scope, verifiedAt, tag, (clock) => {
      const request = tx.objectStore("prepared").get(entryKey);
      request.onsuccess = () => {
        const record = request.result;
        if (!matches(scope, verifiedAt)) {
          deny(UNVERIFIED);
        } else if (record?.windowKey !== tag || record.verifiedAt !== verifiedAt) {
          deny(STALE);
        } else {
          accept(record, clock);
        }
      };
    }, deny);
  }

  function guardDraft(tx, form, entryKey, accept, deny) {
    getRecord(tx, form.scope, form.verifiedAt, form.windowKey, entryKey, (record) => {
      if (record.revision === form.revision && window.vrFieldIdentity.sameSignIn(form.loginMarker)) accept();
      else deny();
    }, deny);
  }

  function canUse(form, entryKey) {
    return transaction((tx, done) => guardDraft(tx, form, entryKey, () => done(true), () => done(false)));
  }

  async function read(binding, entryKey) {
    if (!binding) return { error: UNVERIFIED };
    const tag = await windowKey(binding.loginMarker);
    const { scope, verifiedAt } = binding;
    return transaction((tx, done) => {
      const deny = (error) => done({ error });
      if (entryKey) {
        getRecord(tx, scope, verifiedAt, tag, entryKey, (record, clock) => done({ record, clock }), deny);
        return;
      }
      access(tx, scope, verifiedAt, tag, (clock) => {
        const rows = [];
        // Return only identifiers and labels to the list. Load form markup on opening.
        const index = tx.objectStore("prepared").index("labels");
        const cursor = index.openKeyCursor(IDBKeyRange.bound([scope, tag], [scope, tag, []]));
        cursor.onsuccess = () => {
          if (cursor.result) {
            const [, , sample, shipment, expected_revision, delivery_id] = cursor.result.key;
            const key = cursor.result.primaryKey;
            rows.push({ sample, shipment, key, entry: {
              submission_id: key[1], sample_id: key[2], expected_revision, delivery_id,
            } });
            cursor.result.continue();
          } else {
            done({ rows, clock });
          }
        };
      }, deny);
    });
  }

  function shell(root, initForm, preserve) {
    if (location.pathname !== new URL(root.dataset.fieldLaunchUrl, location.href).pathname || location.search) return;
    const list = root.querySelector("[data-field-offline-list]");
    const body = root.querySelector("[data-field-offline-form]");
    const status = root.querySelector("[data-field-offline-status]");
    const back = root.querySelector("[data-field-offline-back]");
    const online = root.querySelector("[data-field-offline-online]");
    let timer, active, request = 0, dirty = false;

    function clear() {
      clearTimeout(timer);
      list.hidden = true;
      list.replaceChildren();
      body.replaceChildren();
      document.querySelector("body > [data-field-print-sheet]")?.remove();
      back.hidden = online.hidden = true;
      online.removeAttribute("href");
      active = null;
      dirty = false;
    }

    function connectivity() {
      if (active && !active.retained) {
        online.hidden = !navigator.onLine;
        status.textContent = active.label + (navigator.onLine ?
          ". Save any changes on this device before opening the current online form." : ".");
      }
    }

    function expiredHere() {
      if (!active) return false;
      const elapsed = Math.max(performance.now() - active.mono, Date.now() - active.wall);
      return active.server + elapsed >= active.until && window.vrFieldIdentity?.sameSignIn(active.loginMarker);
    }

    function refuse(message, canRetain) {
      if (dirty && active && canRetain) {
        if (!active.retained) {
          body.replaceChildren(preserve(body.querySelector("form")));
          document.querySelector("body > [data-field-print-sheet]")?.remove();
          active.retained = true;
        }
        clearTimeout(timer);
        timer = setTimeout(() => refresh(), 60000);
        online.hidden = true;
      } else {
        clear();
        if (message === STALE) back.hidden = false;
      }
      status.textContent = message;
    }

    async function refresh(entryKey = active?.key, opening = false) {
      const version = ++request;
      const binding = identity();
      const result = await read(binding, entryKey).catch(() => ({ error: UNAVAILABLE }));
      if (version !== request) return;
      if (!binding || !window.vrFieldIdentity.sameSignIn(binding.loginMarker) || !matches(binding.scope, binding.verifiedAt) || result.error) {
        const expired = !binding && expiredHere();
        const message = expired ? EXPIRED : result.error || UNVERIFIED;
        const same = active && matches(active.key[0], active.verifiedAt);
        refuse(message, expired || same && (message === EXPIRED || message === STALE && active.ownedChange));
        return;
      }
      clearTimeout(timer);
      // Checkpoint while displayed, including after sleep and back/forward restoration.
      timer = setTimeout(() => refresh(), Math.min(60000, Math.max(1, result.clock.until - result.clock.server)));
      if (entryKey) {
        const record = result.record;
        if (active && active.revision !== record.revision) {
          active.ownedChange = true;
          refuse(STALE, true);
          return;
        }
        if (!active || opening) {
          const template = document.createElement("template");
          template.innerHTML = record.html;
          const collection = template.content.querySelector("[data-field-collection]");
          collection.dataset.serverNow = String(result.clock.server);
          list.hidden = true;
          list.replaceChildren();
          body.replaceChildren(template.content);
          back.hidden = false;
          online.href = record.url;
          active = {
            key: entryKey, revision: record.revision, label: record.sample + " · " + record.shipment,
            verifiedAt: binding.verifiedAt, loginMarker: binding.loginMarker,
            server: result.clock.server, until: result.clock.until, mono: performance.now(), wall: Date.now(),
          };
          dirty = false;
          initForm(collection, { ...collection.dataset, windowKey: record.windowKey, loginMarker: binding.loginMarker });
          status.tabIndex = -1;
          status.focus();
        }
        connectivity();
      } else {
        const focused = document.activeElement?.dataset.fieldOfflineSample;
        list.replaceChildren();
        list.hidden = !result.rows.length;
        for (const row of result.rows) {
          const item = document.createElement("li");
          item.className = "list-group-item";
          const button = window.vrUi.button(row.sample + " · " + row.shipment, "quiet");
          button.dataset.fieldOfflineSample = row.key.join("/");
          button.addEventListener("click", () => refresh(row.key, true));
          item.append(button);
          list.append(item);
          if (focused === button.dataset.fieldOfflineSample) button.focus({ preventScroll: true });
        }
        status.textContent = result.rows.length ? "Open a prepared sample to record a collection on this device." : EMPTY;
      }
    }

    back.addEventListener("click", () => {
      if (dirty && !window.confirm("Leave this collection and discard unsaved changes?")) return;
      const key = active?.key.join("/");
      clear();
      refresh(null).then(() => {
        Array.from(list.querySelectorAll("button")).find((node) => node.dataset.fieldOfflineSample === key)?.focus();
      });
    });
    body.addEventListener("input", () => { dirty = true; });
    body.addEventListener("change", () => { dirty = true; });
    body.addEventListener("vr:form-saved", () => { dirty = false; });
    body.addEventListener("submit", (event) => {
      event.preventDefault();
      event.stopImmediatePropagation();
    }, true);
    window.addEventListener("beforeunload", (event) => {
      if (dirty) event.preventDefault();
    });
    function recheck() {
      if (active && (!window.vrFieldIdentity.sameSignIn(active.loginMarker) ||
          !matches(active.key[0], active.verifiedAt) && !expiredHere())) clear();
      refresh();
    }
    document.addEventListener("vr:field-identity-changed", recheck);
    document.addEventListener("vr:field-plans-changed", (event) => {
      const change = event.detail;
      if (change?.scope !== (active?.key[0] || identity()?.scope)) return;
      if (active && change.verifiedAt === active.verifiedAt &&
          change.submissionId === active.key[1] && (!change.sampleId || change.sampleId === active.key[2]) &&
          (!change.revision || +active.revision <= +change.revision)) {
        if (typeof change.owned === "boolean") active.ownedChange = change.owned;
      }
      recheck();
    });
    window.addEventListener("focus", recheck);
    window.addEventListener("online", recheck);
    window.addEventListener("offline", connectivity);
    window.addEventListener("pagehide", () => { ++request; clear(); });
    window.addEventListener("pageshow", (event) => { if (event.persisted) recheck(); });
    document.addEventListener("visibilitychange", () => { if (!document.hidden) recheck(); });
    refresh(null);
  }

  return { remember, forget, prune, notify, guardDraft, canUse, shell,
    async entries(binding) { return (await read(binding)).rows?.map((row) => row.entry) || []; },
  };
};
