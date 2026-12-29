// Prepared plans and the capture window share IndexedDB transactions with the existing
// draft and registration stores. Only the stable scope and verified sign-in select a plan.
window.vrPreparedWork = function (database) {
  "use strict";

  const EXPIRED = "Offline access has expired. Sign in again and prepare your field work again.";
  const UNVERIFIED = "Sign in again and prepare your field work on this registered browser.";
  const REVOKED = "This browser registration was revoked. Contact the laboratory.";
  const EMPTY = "No field work is prepared on this device.";
  const STALE = "The prepared plan changed. Reopen the sample online to see the current plan.";
  const SHIPMENT_STALE = "This prepared shipment changed. Reconnect and prepare its current draft again.";
  const DISPATCH_STALE = "This prepared dispatch changed. Return to prepared work or reconnect to prepare it again.";
  const DIRECT_STALE = "This prepared direct handover is no longer available. Return to prepared work or review the submission online.";
  const NEW_STALE = "The prepared project choices changed. Return to prepared work and open the project again.";
  const DISPATCH = "dispatch";
  const TRANSFER = "transfer";
  const TRANSFER_STALE = "This prepared transfer changed. Return to prepared work or prepare it again.";
  const DIRECT_PREFIX = "direct:";
  // A project prepared for unplanned collections: [scope, "project:<id>", NEW_COLLECTION].
  const NEW_COLLECTION = "new-collection";
  const PROJECT_PREFIX = "project:";
  const isDirect = (sampleId) => typeof sampleId === "string" && sampleId.startsWith(DIRECT_PREFIX);
  const isHandover = (sampleId) => sampleId === DISPATCH || isDirect(sampleId) || sampleId === TRANSFER;
  const isNewCollection = (sampleId) => sampleId === NEW_COLLECTION;
  const recordVerifiedAt = (row) => row?.directVerifiedAt ?? row?.verifiedAt;
  const UNAVAILABLE = "Browser storage is unavailable. Check that this browser allows site storage.";
  const BOTTLE_CODE = /^PLN-([1-9][0-9]{0,18})-([1-9][0-9]{0,18})-(?:0[1-9]|[1-9][0-9]{1,18})$/;
  // One bottle of a packed kit (receipt.kits.bottle_code). Its code does not name the shipment or
  // the sample, so the prepared samples are searched for it.
  const KIT_BOTTLE_CODE = /^KIT-[0-9]{6,18}-[0-9]{3}$/;
  const BOTTLE_INVALID = "Enter the full code printed on the bottle label.";
  const BOTTLE_MISSING = "No prepared sample matches this bottle code. Check the label or open a sample below.";
  const stores = ["prepared", "preparationClock", "revoked"];
  const canQueue = typeof navigator.locks?.request === "function" && Boolean(crypto.subtle);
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

  // Keep each kind outside the label index range queried by older tabs.
  function labelWindow(tag, sampleId) {
    if (sampleId === DISPATCH) return tag + ":dispatch";
    if (isDirect(sampleId)) return tag + ":handover";
    // Sorts after the handovers, beyond the range older tabs read.
    if (isNewCollection(sampleId)) return tag + ":project";
    if (sampleId === TRANSFER) return tag + ":transfer";
    return tag;
  }

  const channel = typeof BroadcastChannel === "function" ? new BroadcastChannel("vr-field-plans") : null;
  function changed(detail) {
    const name = detail?.state === "drafts-changed" ? "vr:field-drafts-changed" : "vr:field-plans-changed";
    document.dispatchEvent(new CustomEvent(name, { detail }));
  }
  const revokedKey = "vr-field-registration-revoked";
  const queuedKey = "vr-field-collection-queued";
  if (channel) {
    channel.addEventListener("message", (event) => changed(event.data));
  } else {
    window.addEventListener("storage", (event) => {
      if (!event.newValue) return;
      if (event.key === revokedKey) {
        changed({ scope: event.newValue, state: "registration-revoked" });
      } else if (event.key === queuedKey) {
        changed({ scope: event.newValue, state: "drafts-changed", queuedBySampler: true });
      }
    });
  }
  function notify(detail) {
    changed(detail);
    if (channel) {
      channel.postMessage(detail);
    } else {
      const signalKey = detail.state === "registration-revoked" ? revokedKey : detail.queuedBySampler ? queuedKey : null;
      if (!signalKey) return;
      try {
        // Signal the affected scope only. IndexedDB owns the durable state.
        localStorage.setItem(signalKey, detail.scope);
        localStorage.removeItem(signalKey);
      } catch {
        // Browser privacy settings can prevent cross-tab notification.
      }
    }
  }

  async function transaction(operation, extraStores = []) {
    const db = await database();
    return new Promise((resolve, reject) => {
      const tx = db.transaction([...stores, ...extraStores], "readwrite");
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

  function directReservationKey([scope, submissionId, sampleId], revision) {
    return [scope, submissionId, `${sampleId}:${revision}:pending`];
  }

  function forget(scope, verifiedAt, submissionId, sampleId, revision, owned, loadedAt) {
    return transaction((tx, done) => {
      const store = tx.objectStore("prepared");
      const stale = (row) => row && recordVerifiedAt(row) === verifiedAt && (!revision || +row.revision <= +revision) &&
        (loadedAt === undefined || row.loadedAt <= loadedAt);
      if (sampleId !== undefined) {
        const key = [scope, submissionId, sampleId];
        const read = store.get(key);
        read.onsuccess = () => {
          if (stale(read.result)) {
            store.delete(key);
            done(true);
          }
        };
      } else {
        // Retiring a collection or an entire draft does not retire an accepted handover
        // or a project prepared for new collections.
        deleteMatching(store, scope, (row) => !isHandover(row.sample_id) && !isNewCollection(row.sample_id) && stale(row) &&
          (!submissionId || row.submission_id === submissionId));
      }
    }).then((removed) => {
      if (loadedAt === undefined || removed) notify({ scope, verifiedAt, submissionId, sampleId, revision, owned });
    });
  }

  function readDirect(store, key, revision, inspect) {
    const ready = store.get(key);
    const pendingKey = directReservationKey(key, revision);
    const pending = store.get(pendingKey);
    pending.onsuccess = () => {
      inspect(ready.result?.revision === revision ? ready.result : undefined, pending.result, pendingKey);
    };
  }

  function checkDirect(key, revision, verifiedAt) {
    return transaction((tx, done) => {
      readDirect(tx.objectStore("prepared"), key, revision, (ready, pending) => done({
        preparationId: recordVerifiedAt(ready) === verifiedAt ? ready.preparationId : undefined,
        reservation: recordVerifiedAt(pending) === verifiedAt ? pending.reservation : undefined,
      }));
    });
  }

  function notifyDirectRetirement([scope, submissionId, sampleId], revision, verifiedAt, owned = true) {
    notify({ scope, verifiedAt, submissionId, sampleId, revision, owned });
  }

  function forgetDirect(key, revision, verifiedAt, owned, checked) {
    if (!checked) return Promise.resolve();
    return transaction((tx, done) => {
      const store = tx.objectStore("prepared");
      readDirect(store, key, revision, (ready, pending, pendingKey) => {
        if (checked.reservation && recordVerifiedAt(pending) === verifiedAt &&
            pending.reservation === checked.reservation) store.delete(pendingKey);
        const preparationId = ready?.preparationId;
        if (preparationId && recordVerifiedAt(ready) === verifiedAt &&
            (preparationId === checked.preparationId || preparationId === checked.reservation)) {
          store.delete(key);
          done(true);
        }
      });
    }).then((removed) => {
      if (removed) notifyDirectRetirement(key, revision, verifiedAt, owned);
    });
  }

  function retireDirectCopy(store, key, revision, retired) {
    store.delete(directReservationKey(key, revision));
    const ready = store.get(key);
    ready.onsuccess = () => {
      if (!ready.result || ready.result.revision !== revision) return;
      store.delete(key);
      retired(recordVerifiedAt(ready.result));
    };
  }

  function retireDirect(scope, submissionId, sampleId, revision) {
    const key = [scope, submissionId, DIRECT_PREFIX + sampleId];
    return transaction((tx, done) => {
      retireDirectCopy(tx.objectStore("prepared"), key, revision, done);
    }).then((verifiedAt) => {
      if (verifiedAt) notifyDirectRetirement(key, revision, verifiedAt);
    });
  }

  async function retireRecordedDirect(submissionId, records, signIn) {
    if (!window.vrFieldIdentity.sameSignIn(signIn)) return;
    const tag = await windowKey(signIn);
    const retired = await transaction((tx, done) => {
      const changes = [];
      const clocks = tx.objectStore("preparationClock").getAll();
      clocks.onsuccess = () => {
        if (!window.vrFieldIdentity.sameSignIn(signIn)) return;
        const store = tx.objectStore("prepared");
        for (const { scope, windowKey } of clocks.result) {
          if (windowKey !== tag) continue;
          for (const { sampleId, snapshotNumber } of records) {
            const key = [scope, submissionId, DIRECT_PREFIX + sampleId];
            retireDirectCopy(store, key, snapshotNumber, (verifiedAt) => changes.push([key, snapshotNumber, verifiedAt]));
          }
        }
        done(changes);
      };
    });
    retired?.forEach(([key, revision, verifiedAt]) => notifyDirectRetirement(key, revision, verifiedAt));
  }

  // Clean expired grants even after the associated cookie has expired. A new verified
  // sign-in also retires the previous window of that registration. Drafts stay untouched.
  async function prune() {
    const binding = identity();
    const marker = window.vrFieldIdentity.signIn();
    const tag = marker && await windowKey(marker);
    return transaction((tx) => {
      const prepared = tx.objectStore("prepared");
      const cursor = tx.objectStore("preparationClock").openCursor();
      cursor.onsuccess = () => {
        if (!cursor.result) return;
        const grant = cursor.result.value;
        const current = binding && binding.loginMarker === marker && window.vrFieldIdentity.sameSignIn(marker);
        const superseded = current && binding.scope === grant.scope &&
          (binding.verifiedAt !== grant.verifiedAt || tag !== grant.windowKey);
        const elapsed = Date.now() - grant.wall;
        if (superseded || !grant.expired && (elapsed < 0 || grant.server + elapsed >= grant.until)) {
          deleteMatching(prepared, grant.scope, (row) => recordVerifiedAt(row) === grant.verifiedAt);
          if (superseded) cursor.result.delete();
          else cursor.result.update({ ...grant, expired: true });
        } else if (current && Number(binding.verifiedAt) > Number(grant.verifiedAt)) {
          // Labs have different markers during one sign-in. Only a later verified
          // sign-in retires another registration’s blank handovers and transfers.
          deleteMatching(prepared, grant.scope, (row) => isDirect(row.sample_id) || row.sample_id === TRANSFER);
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
          deleteMatching(tx.objectStore("prepared"), scope, (row) => recordVerifiedAt(row) === verifiedAt);
          deny(EXPIRED);
        } else {
          accept(clock);
        }
      };
    };
  }

  async function writePreparation(record, server, until, marker, { fromDialog, reservation, reserving } = {}) {
    const tag = await windowKey(marker);
    const label = labelWindow(tag, record.sample_id);
    const direct = isDirect(record.sample_id);
    // A portal dialog reads the same root sign-in marker but cannot read the /field/
    // grant cookie. Its caller supplies scope and window from a fresh, scope-checked form.
    const eligible = () => window.vrFieldIdentity.sameSignIn(marker) &&
      (matches(record.scope, record.verifiedAt) || fromDialog && direct && !identity());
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
          const key = [scope, record.submission_id, record.sample_id];
          function commit() {
            const read = store.get(key);
            read.onsuccess = () => {
              if (!eligible()) return;
              if (read.result?.windowKey === label && (+read.result.revision > +record.revision ||
                  read.result.revision === record.revision && read.result.loadedAt > record.loadedAt)) return;
              const wall = Date.now();
              const prior = previous.result;
              if (prior && prior.windowKey !== tag) {
                deleteMatching(store, scope, (row) => row.windowKey !== labelWindow(tag, row.sample_id));
              }
              if (prior?.windowKey === tag) {
                server = Math.max(server, prior.server + Math.max(0, wall - prior.wall));
              }
              if (!(server < until)) return;
              clocks.put({ scope, verifiedAt, until, server, wall, windowKey: tag });
              const saved = { ...record, windowKey: label };
              if (direct) {
                // Older draft retirement deletes all rows with its verifiedAt value.
                saved.directVerifiedAt = verifiedAt;
                delete saved.verifiedAt;
                if (reservation) saved.preparationId = reservation;
              }
              store.put(saved);
              done(true);
            };
          }
          if (!direct || reserving) {
            commit();
          } else if (reservation) {
            // A definitive refusal or a newer preparation may have superseded this response.
            const pendingKey = directReservationKey(key, record.revision);
            const pending = store.get(pendingKey);
            pending.onsuccess = () => {
              if (pending.result?.reservation !== reservation || pending.result.windowKey !== label ||
                  recordVerifiedAt(pending.result) !== verifiedAt) return;
              store.delete(pendingKey);
              commit();
            };
          }
        };
      };
    });
  }

  function remember(record, server, until, marker, { fromDialog, reservation } = {}) {
    return writePreparation(record, server, until, marker, { fromDialog, reservation }).then((stored) => {
      if (stored) notify({ scope: record.scope });
      return stored;
    });
  }

  async function reserveDirect(
    { scope, verifiedAt, submission_id, sample_id, revision }, server, until, marker, { fromDialog } = {},
  ) {
    const reservation = crypto.randomUUID();
    const key = directReservationKey([scope, submission_id, sample_id], revision);
    // Without label fields this reservation stays out of the list, including in older tabs.
    if (await writePreparation({
      scope, verifiedAt, submission_id, sample_id: key[2], revision, reservation,
    }, server, until, marker, { fromDialog, reserving: true })) return reservation;
  }

  function cancelDirect(key, revision, reservation) {
    return transaction((tx) => {
      const store = tx.objectStore("prepared");
      const pendingKey = directReservationKey(key, revision);
      const pending = store.get(pendingKey);
      pending.onsuccess = () => {
        if (pending.result?.reservation === reservation) store.delete(pendingKey);
      };
    });
  }

  function getRecord(tx, scope, verifiedAt, tag, entryKey, accept, deny) {
    access(tx, scope, verifiedAt, tag, (clock) => {
      if (entryKey[0] !== scope) {
        deny(UNVERIFIED);
        return;
      }
      const request = tx.objectStore("prepared").get(entryKey);
      request.onsuccess = () => {
        const record = request.result;
        if (!matches(scope, verifiedAt)) {
          deny(UNVERIFIED);
        } else if (record?.windowKey !== labelWindow(tag, entryKey[2]) || recordVerifiedAt(record) !== verifiedAt) {
          deny(STALE, clock);
        } else {
          accept(record, clock);
        }
      };
    }, deny);
  }

  function guardDraft(tx, form, entryKey, accept, deny) {
    getRecord(tx, form.scope, form.verifiedAt, form.windowKey, entryKey, (record) => {
      const sampleId = entryKey[2];
      if (record.revision === form.revision && (!isHandover(sampleId) || record.loadedAt === form.loadedAt) &&
          (!isDirect(sampleId) || record.preparationId === form.preparationId) &&
          window.vrFieldIdentity.sameSignIn(form.loginMarker)) accept();
      else deny();
    }, deny);
  }

  function canUse(form, entryKey) {
    return transaction((tx, done) => guardDraft(tx, form, entryKey, () => done(true), () => done(false)));
  }

  function hasBottleCode(html, code) {
    if (typeof html !== "string" || !html.includes(code)) return false;
    const template = document.createElement("template");
    template.innerHTML = html;
    const collection = template.content.querySelector("[data-field-collection]");
    try {
      const containers = JSON.parse(collection?.dataset.savedPlan || "{}")?.containers;
      return Array.isArray(containers) && containers.some((container) =>
        Array.isArray(container?.bottle_codes) && container.bottle_codes.includes(code));
    } catch {
      // Records prepared without a readable bottle plan can still open from the list.
      return false;
    }
  }

  function readLabels(tx, scope, tag, includeHandovers, done) {
    // Return only identifiers and labels to the list. Load form markup on opening or bottle lookup.
    const rows = [];
    const drafts = tx.objectStoreNames.contains("drafts") ? tx.objectStore("drafts") : null;
    const index = tx.objectStore("prepared").index("labels");
    // Only the launch list includes handovers and prepared projects. Online collection checks
    // read draft plans.
    const lastTag = includeHandovers ? labelWindow(tag, TRANSFER) : tag;
    const request = index.openKeyCursor(IDBKeyRange.bound([scope, tag], [scope, lastTag + "\0"], false, true));
    request.onsuccess = () => {
      const cursor = request.result;
      if (cursor) {
        const [, , sample, shipment, expected_revision, delivery_id] = cursor.key;
        const key = cursor.primaryKey;
        const row = { sample, shipment, key, entry: {
          submission_id: key[1], sample_id: key[2], expected_revision, delivery_id,
        } };
        rows.push(row);
        if (drafts && key[2] !== "" && !isHandover(key[2]) && !isNewCollection(key[2])) {
          // A saved observation follows the sample across plan revisions, just as on the form.
          // Return only the delivery status to the list, without the saved observations.
          const saved = drafts.get(key);
          saved.onsuccess = () => {
            const draft = saved.result;
            row.saved = draft !== undefined;
            row.queued = canQueue && draft?.readyToSend === true && !draft.attempted && draft.queuedFor?.signInKey === tag;
          };
        }
        cursor.continue();
      } else {
        done(rows);
      }
    };
  }

  async function read(binding, entryKey, bottleLookup, showSaved = false) {
    if (!binding) return { error: UNVERIFIED };
    const tag = await windowKey(binding.loginMarker);
    const { scope, verifiedAt } = binding;
    const readPrepared = (extraStores) => transaction((tx, done) => {
      const deny = (error) => done({ error });
      const list = (clock, lookupError) => readLabels(tx, scope, tag, showSaved, (rows) => done({ rows, clock, lookupError }));
      if (bottleLookup) {
        // The printed IDs address one record. The saved bottle plan confirms the ordinal exists.
        const { code, submissionId, sampleId } = bottleLookup;
        const miss = (clock) => list(clock, BOTTLE_MISSING);
        if (submissionId === undefined) {
          // A kit bottle: look through the prepared samples of this sign-in for the code.
          readLabels(tx, scope, tag, false, (rows) => {
            let index = 0;
            const next = () => {
              const row = rows[index++];
              if (!row) {
                access(tx, scope, verifiedAt, tag, miss, deny);
                return;
              }
              getRecord(tx, scope, verifiedAt, tag, row.key, (record, clock) => {
                if (hasBottleCode(record.html, code)) done({ record, clock, key: row.key });
                else next();
              }, (error) => {
                if (error === STALE) next();
                else deny(error);
              });
            };
            next();
          });
          return;
        }
        const key = [scope, submissionId, sampleId];
        getRecord(tx, scope, verifiedAt, tag, key, (record, clock) => {
          if (hasBottleCode(record.html, code)) done({ record, clock, key });
          else miss(clock);
        }, (error, clock) => {
          if (error === STALE) miss(clock);
          else deny(error);
        });
        return;
      }
      if (entryKey) {
        getRecord(tx, scope, verifiedAt, tag, entryKey, (record, clock) => done({ record, clock }), deny);
        return;
      }
      access(tx, scope, verifiedAt, tag, list, deny);
    }, extraStores);
    if (!showSaved || entryKey) return readPrepared();
    // If reading draft status fails, recheck access and keep eligible plans available.
    return readPrepared(["drafts"]).catch(async () => ({
      ...await readPrepared(), savedStatusUnavailable: true,
    }));
  }

  function shell(root, initForm, preserve, bottleCamera, checkShipment, newCollections, transfers) {
    const labZone = root.dataset.labZone || "";
    if (location.pathname !== new URL(root.dataset.fieldLaunchUrl, location.href).pathname || location.search) return;
    const list = root.querySelector("[data-field-offline-list]");
    const shipments = root.querySelector("[data-field-offline-shipments]");
    const shipmentList = shipments.querySelector("ul");
    const transferPanel = root.querySelector("[data-field-offline-transfers]");
    const transferList = transferPanel.querySelector("ul");
    const dispatches = root.querySelector("[data-field-offline-dispatches]");
    const dispatchList = dispatches.querySelector("ul");
    const directHandovers = root.querySelector("[data-field-offline-direct-handovers]");
    const directList = directHandovers.querySelector("ul");
    const projects = root.querySelector("[data-field-offline-projects]");
    const projectList = projects.querySelector("ul");
    const savedNew = root.querySelector("[data-field-offline-new-collections]");
    const savedNewList = savedNew.querySelector("ul");
    const body = root.querySelector("[data-field-offline-form]");
    const status = root.querySelector("[data-field-offline-status]");
    const back = root.querySelector("[data-field-offline-back]");
    const online = root.querySelector("[data-field-offline-online]");
    const lookup = root.querySelector("[data-field-offline-lookup]");
    const lookupForm = lookup.querySelector("form");
    const bottle = lookupForm.elements.namedItem("bottle_code");
    const submit = lookupForm.querySelector("button[type=submit]");
    const bottleStatus = lookup.querySelector("#prepared-bottle-status");
    const camera = bottleCamera(lookup, lookupForm, bottle, submit);
    const switched = "If you switched labs, switch back and open Field device while connected. Otherwise, reopen Field work under your own sign-in.";
    // The marker is specific to this lab and sign-in. Keep it even when the
    // list is cleared and another lab verifies its own registration.
    const launchMarker = window.vrFieldIdentity.signIn();
    let timer, active, listed, selection, request = 0, dirty = false;

    function bottleError(message) {
      bottleStatus.textContent = message;
      if (message) {
        bottle.setAttribute("aria-invalid", "true");
        bottle.focus();
        bottle.select();
      } else {
        bottle.removeAttribute("aria-invalid");
      }
    }

    function showLookup(available) {
      lookup.hidden = bottle.disabled = submit.disabled = !available;
      camera?.(available);
      if (!available) {
        bottle.value = "";
        bottleError("");
      }
    }

    function clearLists() {
      list.hidden = shipments.hidden = transferPanel.hidden = dispatches.hidden = directHandovers.hidden = projects.hidden = savedNew.hidden = true;
      list.replaceChildren();
      shipmentList.replaceChildren();
      dispatchList.replaceChildren();
      transferList.replaceChildren();
      directList.replaceChildren();
      projectList.replaceChildren();
      savedNewList.replaceChildren();
    }

    function clear() {
      clearTimeout(timer);
      showLookup(false);
      clearLists();
      body.replaceChildren();
      document.querySelector("body > [data-field-print-sheet]")?.remove();
      back.hidden = online.hidden = true;
      online.removeAttribute("href");
      online.removeAttribute("aria-busy");
      status.textContent = "";
      active = listed = selection = null;
      dirty = false;
    }

    function connectivity() {
      if (active && !active.retained) {
        online.hidden = !navigator.onLine || active.newCollection;
        if (active.newCollection) {
          status.textContent = `${active.label}. Entries you save stay on this device. The laboratory has not received them.`;
          return;
        }
        if (active.declaration || active.handover) {
          status.textContent = active.label;
          return;
        }
        const revision = active.matchedBottle ? ` Compare the printed label with draft revision ${active.revision} before recording.` : "";
        const next = navigator.onLine ? " Save any changes on this device before opening the current online form." : "";
        status.textContent = `${active.label}.${revision}${next}`;
      }
    }

    function expiredHere() {
      if (!active) return false;
      const elapsed = Math.max(performance.now() - active.mono, Date.now() - active.wall);
      return active.server + elapsed >= active.until && window.vrFieldIdentity?.sameSignIn(active.loginMarker);
    }

    function refuse(message, canRetain) {
      const restoreFocus = body.contains(document.activeElement) || document.activeElement === online ||
        document.activeElement === back || lookup.contains(document.activeElement) || itemKey(document.activeElement);
      if (dirty && active && canRetain && body.querySelector("form")) {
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
        if ([STALE, SHIPMENT_STALE, DISPATCH_STALE, DIRECT_STALE, TRANSFER_STALE, NEW_STALE].includes(message)) back.hidden = false;
      }
      status.textContent = message;
      if (restoreFocus) {
        status.tabIndex = -1;
        status.focus();
      }
    }

    // A list action must use the registration that supplied the rows, even before
    // the browser reports a cookie change or while saved entries are loading.
    function guardWindow() {
      const marker = window.vrFieldIdentity.signIn();
      if (marker && marker === launchMarker && (!listed || matches(listed.scope, listed.verifiedAt))) return true;
      ++request;
      refuse(marker && launchMarker && marker !== launchMarker ? switched : UNVERIFIED);
      return false;
    }

    // A lab switch can precede the cookie notification. Check before the browser expands the section.
    function guardExpansion(event) {
      if (!guardWindow()) event.preventDefault();
    }

    async function refresh() {
      if (!guardWindow()) return;
      const version = ++request;
      const binding = listed || identity();
      if (!active) listed = binding;
      const opening = selection;
      let entryKey = opening?.key || active?.key;
      const result = await read(binding, entryKey, opening?.bottleLookup, true).catch(() => ({ error: UNAVAILABLE }));
      if (version !== request || !guardWindow()) return;
      selection = null;
      if (!binding || !window.vrFieldIdentity.sameSignIn(binding.loginMarker) || !matches(binding.scope, binding.verifiedAt) || result.error) {
        const expired = !binding && expiredHere();
        let message = expired ? EXPIRED : result.error || UNVERIFIED;
        if (message === STALE && entryKey?.[2] === "") message = SHIPMENT_STALE;
        if (message === STALE && entryKey?.[2] === TRANSFER) message = TRANSFER_STALE;
        if (message === STALE && entryKey?.[2] === DISPATCH) message = DISPATCH_STALE;
        if (message === STALE && isDirect(entryKey?.[2])) message = DIRECT_STALE;
        if (message === STALE && isNewCollection(entryKey?.[2])) message = NEW_STALE;
        const same = active && matches(active.key[0], active.verifiedAt);
        const retainStale = active?.ownedChange && [STALE, DISPATCH_STALE, DIRECT_STALE, TRANSFER_STALE, NEW_STALE].includes(message);
        refuse(message, expired || same && (message === EXPIRED || retainStale));
        return;
      }
      clearTimeout(timer);
      // Checkpoint while displayed, including after sleep and back/forward restoration.
      timer = setTimeout(() => refresh(), Math.min(60000, Math.max(1, result.clock.until - result.clock.server)));
      entryKey ||= result.key;
      if (entryKey) {
        const record = result.record;
        if (active?.handover && (active.loadedAt !== record.loadedAt || active.revision !== record.revision ||
            active.preparationId !== record.preparationId)) {
          refuse(active.handover === TRANSFER ? TRANSFER_STALE :
            active.handover === DISPATCH ? DISPATCH_STALE : DIRECT_STALE, true);
          return;
        }
        if (active && active.revision !== record.revision) {
          active.ownedChange = true;
          refuse(active.declaration ? SHIPMENT_STALE : active.newCollection ? NEW_STALE : STALE, !active.declaration);
          return;
        }
        if (!active || opening) {
          const template = document.createElement("template");
          template.innerHTML = record.html;
          const collection = template.content.querySelector("[data-field-collection]");
          const declaration = entryKey[2] === "";
          const dispatch = entryKey[2] === DISPATCH;
          const transfer = entryKey[2] === TRANSFER;
          const direct = isDirect(entryKey[2]);
          const newCollection = isNewCollection(entryKey[2]);
          const handover = template.content.firstElementChild;
          let label = record.sample + " · " + record.shipment;
          if (newCollection) {
            const start = template.content.firstElementChild;
            if (template.content.childElementCount !== 1 || !start?.matches("[data-field-new-collection]") ||
                start.dataset.scope !== binding.scope || PROJECT_PREFIX + start.dataset.projectId !== entryKey[1] ||
                start.dataset.preparedAt !== record.revision) {
              refuse(NEW_STALE);
              return;
            }
            start.dataset.serverNow = String(result.clock.server);
            label = record.sample + " · New collection";
            const heading = document.createElement("h2");
            heading.className = "h5";
            heading.textContent = opening?.savedId ? "Saved new collection" : "Start new collection";
            template.content.prepend(heading);
          } else if (declaration) {
            const panel = template.content.firstElementChild;
            if (!panel?.matches("details") || template.content.childElementCount !== 1) {
              refuse(SHIPMENT_STALE);
              return;
            }
            panel.open = true;
            panel.querySelector("summary")?.addEventListener("click", guardExpansion);
            label = record.shipment + " · Draft revision " + record.revision;
          } else if (dispatch || direct || transfer) {
            const selector = transfer ? "[data-field-transfer]" : dispatch ? "[data-field-handover]" : "[data-field-direct-handover]";
            if (template.content.childElementCount !== 1 || !handover?.matches(selector + "[data-field-local-only]") ||
                handover.dataset.scope !== binding.scope || handover.dataset.submissionId !== entryKey[1] ||
                handover.dataset.snapshotNumber !== record.revision || !Number.isFinite(record.loadedAt) ||
                direct && (!record.preparationId || DIRECT_PREFIX + handover.dataset.sampleId !== entryKey[2] ||
                  handover.dataset.clientSampleId !== record.sample || handover.dataset.shipmentNumber !== record.shipment)) {
              refuse(transfer ? TRANSFER_STALE : dispatch ? DISPATCH_STALE : DIRECT_STALE);
              return;
            }
            Object.assign(handover.dataset, {
              verifiedAt: binding.verifiedAt, offlineUntil: result.clock.until, serverNow: result.clock.server,
              windowKey: result.clock.windowKey, loadedAt: record.loadedAt,
            });
            if (!transfer) handover.dataset[dispatch ? "dispatchUrl" : "handoverUrl"] = record.url;
            if (direct) handover.dataset.preparationId = record.preparationId;
            const coc = handover.dataset.cocReference;
            label = `${direct ? label : record.shipment}${coc ? " · COC " + coc : ""} · Accepted version ${record.revision}. ` +
              `Bottles available as of ${new Date(record.loadedAt).toLocaleString()}.`;
            const heading = document.createElement("h2");
            heading.className = "h5";
            heading.textContent = transfer ? "Record transfer" : dispatch ? "Record carrier dispatch" : "Hand over to laboratory";
            template.content.prepend(heading);
          } else if (collection) {
            collection.dataset.serverNow = String(result.clock.server);
            collection.querySelector("[data-field-data] summary")?.addEventListener("click", guardExpansion);
          } else if (!newCollection) {
            refuse(STALE);
            return;
          }
          showLookup(false);
          clearLists();
          body.replaceChildren(template.content);
          back.hidden = false;
          back.textContent = collection && !newCollection ? "Back to prepared samples" : "Back to prepared work";
          if (transfer) online.textContent = "Review current transfer choices online";
          else if (dispatch) online.textContent = "Review current dispatch online";
          else if (direct) online.textContent = "Review current handover online";
          else online.textContent = declaration ? "Review current shipment online" : "Review current collection online";
          online.href = record.url;
          listed = null;
          active = {
            key: entryKey, revision: record.revision, declaration, handover: isHandover(entryKey[2]) ? entryKey[2] : null,
            newCollection, savedId: opening?.savedId, label, loadedAt: record.loadedAt, preparationId: record.preparationId,
            matchedBottle: Boolean(result.key),
            verifiedAt: binding.verifiedAt, loginMarker: binding.loginMarker,
            server: result.clock.server, until: result.clock.until, mono: performance.now(), wall: Date.now(),
          };
          dirty = false;
          if (active.handover) {
            initForm(handover, { recheck });
          } else if (newCollection) {
            const start = body.querySelector("[data-field-new-collection]");
            initForm(start, {
              scope: binding.scope, verifiedAt: binding.verifiedAt, loginMarker: binding.loginMarker,
              windowKey: result.clock.windowKey, key: entryKey, revision: record.revision,
              offlineUntil: result.clock.until, savedId: opening?.savedId,
              canAct() {
                if (window.vrFieldIdentity.sameSignIn(binding.loginMarker) &&
                    matches(binding.scope, binding.verifiedAt) && !expiredHere()) return true;
                // A switch closes the form. Expiry alone allows copying unsaved observations.
                recheck();
                // A pending print disables its button, so focus may already have left the form.
                if (!active && document.activeElement === document.body) status.focus();
                return false;
              },
            });
          } else if (collection) {
            initForm(collection, {
              ...collection.dataset, windowKey: record.windowKey, loginMarker: binding.loginMarker, recheck,
            });
          }
          connectivity();
          status.tabIndex = -1;
          status.focus();
        } else {
          connectivity();
        }
      } else {
        const focusKey = itemKey(document.activeElement);
        // Saved new collections of this sign-in. Only identifiers and labels reach the list.
        const saved = newCollections ? await newCollections.list(binding.scope, result.clock.windowKey,
          binding.verifiedAt).catch(() => null) : [];
        if (version !== request || !guardWindow()) return;
        const pending = result.rows.some((row) => row.key[2] === TRANSFER) ?
          await transfers.list(binding).catch(() => null) : [];
        if (version !== request || !guardWindow()) return;
        clearLists();
        for (const row of result.rows) {
          if (isNewCollection(row.key[2])) {
            const item = document.createElement("li");
            item.className = "list-group-item";
            const button = window.vrUi.button(`Start new collection · ${row.sample}`, "quiet");
            button.classList.add("text-wrap", "text-start");
            button.dataset.fieldOfflineProject = row.key.join("/");
            button.addEventListener("click", () => open({ key: row.key }));
            const prepared = document.createElement("span");
            prepared.className = "vr-muted d-block";
            prepared.id = "field-offline-project-" + row.key[1].slice(PROJECT_PREFIX.length);
            prepared.textContent = "Choices prepared " + (newCollections?.labTime(row.entry.expected_revision, labZone) ||
              new Date(Number(row.entry.expected_revision)).toLocaleString());
            button.setAttribute("aria-describedby", prepared.id);
            item.append(button, prepared);
            projectList.append(item);
            continue;
          }
          const declaration = row.key[2] === "";
          const dispatch = row.key[2] === DISPATCH;
          const transfer = row.key[2] === TRANSFER;
          const direct = isDirect(row.key[2]);
          let target = list;
          let label = row.sample + " · " + row.shipment;
          let itemType = "fieldOfflineSample";
          if (declaration) {
            target = shipmentList;
            label = `Review ${row.shipment} · Draft revision ${row.entry.expected_revision}`;
            itemType = "fieldOfflineShipment";
          } else if (transfer) {
            target = transferList;
            label = `Open ${row.shipment} · `;
            itemType = "fieldOfflineTransfer";
          } else if (dispatch) {
            target = dispatchList;
            label = `Open ${row.shipment} · `;
            itemType = "fieldOfflineDispatch";
          } else if (direct) {
            target = directList;
            label = `Open ${label} · `;
            itemType = "fieldOfflineDirect";
          }
          const item = document.createElement("li");
          item.className = "list-group-item";
          const button = window.vrUi.button(label, "quiet");
          if (dispatch || direct || transfer) {
            button.classList.add("d-inline-block");
            const version = document.createElement("span");
            version.className = "text-nowrap";
            version.textContent = "Accepted version " + row.entry.expected_revision;
            button.append(version);
          }
          button.classList.add("text-wrap", "text-start");
          button.dataset[itemType] = row.key.join("/");
          button.addEventListener("click", () => open({ key: row.key }));
          item.append(button);
          if (transfer) {
            const note = transfers.summary(pending, row.key[1], row.entry.expected_revision);
            if (note) {
              const saved = document.createElement("span");
              saved.className = "vr-muted d-block";
              saved.id = "field-offline-transfer-" + row.key[1];
              saved.textContent = note;
              button.setAttribute("aria-describedby", saved.id);
              item.append(saved);
            }
          }
          if (row.saved) {
            const saved = document.createElement("span");
            saved.className = "vr-muted d-block";
            saved.id = "field-offline-saved-" + row.entry.sample_id;
            saved.textContent = row.queued ? "Saved on this device · Queued for delivery" :
              "Saved on this device · Delivery unconfirmed";
            button.setAttribute("aria-describedby", saved.id);
            item.append(saved);
          }
          target.append(item);
        }
        const preparedProjects = new Set(Array.from(projectList.querySelectorAll("[data-field-offline-project]"),
          (button) => button.dataset.fieldOfflineProject));
        for (const entry of saved || []) {
          const key = [binding.scope, PROJECT_PREFIX + entry.projectId, NEW_COLLECTION];
          if (!preparedProjects.has(key.join("/"))) continue;
          const item = document.createElement("li");
          item.className = "list-group-item";
          const button = window.vrUi.button(`Open ${entry.sample} · ${entry.project}`, "quiet");
          button.classList.add("text-wrap", "text-start");
          button.dataset.fieldOfflineNewCollection = entry.deliveryId;
          button.addEventListener("click", () => open({ key, savedId: entry.deliveryId }));
          const note = document.createElement("span");
          note.className = "vr-muted d-block";
          note.id = "field-offline-new-" + entry.deliveryId;
          note.textContent = "Saved on this device · Not sent to the laboratory";
          button.setAttribute("aria-describedby", note.id);
          item.append(button, note);
          savedNewList.append(item);
        }
        shipments.hidden = !shipmentList.childElementCount;
        transferPanel.hidden = !transferList.childElementCount;
        dispatches.hidden = !dispatchList.childElementCount;
        directHandovers.hidden = !directList.childElementCount;
        projects.hidden = !projectList.childElementCount;
        savedNew.hidden = !savedNewList.childElementCount;
        list.hidden = !list.childElementCount;
        if (focusKey) focusItem(focusKey);
        showLookup(!list.hidden);
        const actions = [];
        if (!shipments.hidden) actions.push("Open a prepared shipment to review its declaration.");
        if (!transferPanel.hidden) actions.push("Open a prepared transfer to record handing over or receiving bottles.");
        if (!dispatches.hidden) actions.push("Open a prepared dispatch to record a carrier handover on this device.");
        if (!directHandovers.hidden) actions.push("Open a prepared direct handover to record it on this device.");
        if (!list.hidden) actions.push("Open a prepared sample to record a collection on this device.");
        if (!projects.hidden) actions.push("Choose a prepared project to start a new collection on this device.");
        if (!savedNew.hidden) actions.push("Open a saved new collection to review or change it.");
        let message = actions.join(" ") || EMPTY;
        if (!projects.hidden && saved === null) message += " Saved new collections are unavailable.";
        if (!list.hidden && result.savedStatusUnavailable) message += " Saved collection status is unavailable.";
        if (status.textContent !== message) status.textContent = message;
        if (result.rows.length && result.lookupError) bottleError(result.lookupError);
      }
    }

    function itemKey(node) {
      return node?.dataset.fieldOfflineSample || node?.dataset.fieldOfflineShipment || node?.dataset.fieldOfflineDispatch ||
        node?.dataset.fieldOfflineDirect || node?.dataset.fieldOfflineTransfer || node?.dataset.fieldOfflineProject || node?.dataset.fieldOfflineNewCollection;
    }

    function focusItem(key) {
      Array.from(root.querySelectorAll(
        "[data-field-offline-sample], [data-field-offline-shipment], [data-field-offline-dispatch], [data-field-offline-direct], " +
        "[data-field-offline-transfer], [data-field-offline-project], [data-field-offline-new-collection]"))
        .find((node) => itemKey(node) === key)?.focus({ preventScroll: true });
    }

    function open(target) {
      selection = target;
      camera?.(false);
      refresh();
    }

    lookup.addEventListener("click", (event) => {
      if (event.target.closest("[data-field-camera-start]") && !guardWindow()) event.stopPropagation();
    }, true);
    lookupForm.addEventListener("submit", (event) => {
      event.preventDefault();
      if (submit.disabled || !guardWindow()) return;
      const typed = bottle.value.trim().toUpperCase();
      const match = BOTTLE_CODE.exec(typed);
      if (match) {
        const [code, submissionId, sampleId] = match;
        bottleError("");
        open({ bottleLookup: { code, submissionId, sampleId } });
      } else if (KIT_BOTTLE_CODE.test(typed)) {
        bottleError("");
        open({ bottleLookup: { code: typed } });
      } else {
        bottleError(BOTTLE_INVALID);
      }
    });
    bottle.addEventListener("input", () => {
      bottleError("");
      if (selection?.bottleLookup) {
        selection = null;
        refresh();
      }
    });

    async function reviewOnline(event) {
      if (event.type === "auxclick" && event.button !== 1) return;
      // The lab can change before the cookie event or while the shipment check is in flight.
      const review = active;
      const current = () => review && window.vrFieldIdentity.sameSignIn(review.loginMarker) &&
        matches(review.key[0], review.verifiedAt);
      if (!current()) {
        event.preventDefault();
        recheck();
        return;
      }
      // Opening the link menu must not start a shipment check or navigate.
      if (event.type === "contextmenu" || !review.declaration) return;
      const verify = () => checkShipment(review.key[0], review.key[1], review.revision);
      if (event.type === "auxclick" || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) {
        // The original tab stays open when the browser opens a separate review.
        await verify();
        return;
      }
      event.preventDefault();
      const href = online.href;
      if (online.getAttribute("aria-busy") === "true") return;
      online.setAttribute("aria-busy", "true");
      try {
        await verify();
      } finally {
        // Switching back restores the original sign-in, but the link can now belong to another form.
        if (active === review) {
          online.removeAttribute("aria-busy");
          if (current()) location.assign(href);
          else recheck();
        }
      }
    }
    online.addEventListener("click", reviewOnline);
    online.addEventListener("auxclick", reviewOnline);
    online.addEventListener("contextmenu", reviewOnline);

    back.addEventListener("click", () => {
      if (!guardWindow()) return;
      const question = active?.handover ? "Leave this handover and discard unsaved changes?" :
        "Leave this collection and discard unsaved changes?";
      if (dirty) {
        const discard = window.confirm(question);
        if (!guardWindow() || !discard) return;
      }
      const key = active?.savedId || active?.key.join("/");
      const matchedBottle = active?.matchedBottle;
      clear();
      refresh().then(() => {
        if (matchedBottle && !bottle.disabled) {
          bottle.focus();
        } else {
          focusItem(key);
        }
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
      if (!guardWindow()) return;
      if (active && !matches(active.key[0], active.verifiedAt) && !expiredHere()) clear();
      refresh();
    }
    document.addEventListener("vr:field-identity-changed", () => {
      if (!guardWindow()) return;
      if (!active) clear();
      recheck();
    });
    document.addEventListener("vr:field-drafts-changed", (event) => {
      if (!active && event.detail.scope === identity()?.scope) refresh();
    });
    document.addEventListener("vr:field-plans-changed", (event) => {
      const change = event.detail;
      if (change?.scope !== (active?.key[0] || identity()?.scope)) return;
      if (!active && change.state === "registration-revoked") clear();
      if (active && change.verifiedAt === active.verifiedAt &&
          change.submissionId === active.key[1] &&
          (change.sampleId === active.key[2] || change.sampleId === undefined && !active.handover) &&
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
    refresh();
  }

  return { remember, forget, reserveDirect, cancelDirect, checkDirect, forgetDirect, retireDirect,
    retireRecordedDirect, prune, notify, guardDraft, canUse, shell, canQueue, signInKey: windowKey,
    NEW_COLLECTION, PROJECT_PREFIX, TRANSFER,
    async entries(binding) { return (await read(binding)).rows?.map((row) => row.entry) || []; },
    // Projects prepared under this sign-in, with the server time their choices were loaded.
    async projects(binding) {
      const result = await read(binding, undefined, undefined, true);
      return { error: result.error, projects: (result.rows || []).filter((row) => isNewCollection(row.key[2]))
        .map((row) => ({ projectId: row.key[1].slice(PROJECT_PREFIX.length), preparedAt: Number(row.entry.expected_revision) })) };
    },
  };
};
