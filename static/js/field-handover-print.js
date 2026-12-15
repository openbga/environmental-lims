// Read the saved handover for its original registration before producing a local paper copy.
window.vrHandoverPrint = function (field) {
  "use strict";

  const PRINT_CHECK_FAILED = "Could not check this saved handover with the laboratory. Check your connection and try again.";
  const PRINT_DENIED = "This shipment version is unavailable. Check the submission before printing.";
  const recordedMessage = (direct) =>
    `The laboratory already recorded this delivery identifier. Check the ${direct ? "handover" : "dispatch"} on the submission.`;
  const PRINT_MISSING = "This handover is no longer saved on this device.";

  function handoverUrl(template, entry, direct, delivery = false, transfer = false) {
    const { submission_id: shipment, snapshot_number: version, sample_id: sample } = entry;
    const ids = direct ? [shipment, version, sample] : [shipment, version];
    if (!ids.every((id) => /^[1-9][0-9]*$/.test(id))) return;
    const path = (shipment, version, sample) => `/shipments/${shipment}/versions/${version}` +
      (direct ? `/samples/${sample}/handover/` : transfer ? "/transfers/" : "/dispatch/") + (delivery ? "deliver/" : "");
    const url = new URL(template, location.href);
    const placeholder = path(0, 0, 0);
    if (url.origin !== location.origin || url.search || url.hash || !url.pathname.endsWith(placeholder)) return;
    url.pathname = url.pathname.slice(0, -placeholder.length) + path(shipment, version, sample);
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
    if (entry.otherName) {
      facts["other-sampler"] = entry.otherName;
      facts.side = observations.side === "sender" ? "Handed over" : "Received";
    } else if (direct) {
      facts["client-sample"] = entry.clientSampleId || "Unavailable in this copy";
      if (!item.hasAttribute("data-field-print-sheet")) {
        facts.time = observations.handed_over_at.replace("T", " ").replace(/Z$/, "");
      }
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

  function sameTarget(row, entry, direct) {
    return row && row.submission_id === entry.submission_id && row.snapshot_number === entry.snapshot_number &&
      (!direct || row.sample_id === entry.sample_id);
  }

  function savedPrintRefusal(entry, online) {
    if (entry?.deliveryRecorded) return recordedMessage(true);
    return entry?.printAccessUnavailable && !online ? PRINT_DENIED : "";
  }

  // Keep authoritative direct-handover refusals across tabs and offline reopenings.
  // Read the current row inside the write transaction to preserve any concurrent send.
  async function rememberPrintState(entry, state) {
    const result = await field.accessHandovers(entry.scope, "readwrite", (handovers, done) => {
      const read = handovers.get([entry.scope, entry.delivery_id]);
      read.onsuccess = () => {
        const row = read.result;
        if (!sameTarget(row, entry, true) || row.deliveryRecorded) return;
        if (state === "unavailable") {
          // A delayed positive check can only clear the denial it started with.
          row.printAccessUnavailable = crypto.randomUUID();
        } else {
          if (state === "recorded") row.deliveryRecorded = true;
          else if (row.printAccessUnavailable !== entry.printAccessUnavailable) return;
          delete row.printAccessUnavailable;
        }
        handovers.put(row);
        done(true);
      };
    }, "direct");
    if (result === field.REVOKED) await field.denyAccess(entry.scope, result);
    else if (result) field.notifyHandovers(entry.scope, field.directChangeKey);
    return result === true;
  }

  async function checkPrintAccess(template, entry, direct) {
    const url = handoverUrl(template.dataset.directUrl || template.dataset.dispatchUrl, entry, direct);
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
        return "Sign in again on this registered browser to use saved handovers.";
      }
      if (response.status === 404) {
        if (direct) await rememberPrintState(entry, "unavailable").catch(() => {});
        return PRINT_DENIED;
      }
      if (response.status !== 204) return PRINT_CHECK_FAILED;
      if (state === "recorded") {
        // Refuse this attempt even if browser storage fails while retaining the confirmation.
        if (direct) await rememberPrintState(entry, state).catch(() => {});
        return recordedMessage(direct);
      }
      if (state !== "unconfirmed") return PRINT_CHECK_FAILED;
      if (direct && entry.printAccessUnavailable) await rememberPrintState(entry, state);
      return "";
    } catch {
      return PRINT_CHECK_FAILED;
    }
  }

  function savedHandover(entry, direct) {
    return field.accessHandovers(entry.scope, "readonly", (handovers, done) => {
      const read = handovers.get([entry.scope, entry.delivery_id]);
      read.onsuccess = () => done(read.result);
    }, direct ? "direct" : "carrier");
  }

  function printButton(template, entry, { allowed, checkPreparation, describePhoto, report, small = false }) {
    const direct = template.hasAttribute("data-direct-url");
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
        const before = await savedHandover(entry, direct);
        if (before === field.REVOKED) {
          await field.denyAccess(entry.scope, field.REVOKED);
          return;
        }
        if (!eligible()) return;
        if (!sameTarget(before, entry, direct)) {
          report(PRINT_MISSING, true);
          return;
        }
        const known = direct && savedPrintRefusal(before, online);
        if (known) {
          report(known, Boolean(before.deliveryRecorded));
          return;
        }
        if (online) {
          const refusal = await checkPrintAccess(template, before, direct);
          if (!eligible()) return;
          if (refusal) {
            report(refusal, !direct && refusal === PRINT_DENIED || refusal === recordedMessage(direct));
            return;
          }
        }
        if (checkPreparation && !await checkPreparation()) return;
        // A different tab may have sent or discarded the entry since it was displayed.
        const row = online || checkPreparation ? await savedHandover(entry, direct) : before;
        if (row === field.REVOKED) {
          await field.denyAccess(entry.scope, field.REVOKED);
          return;
        }
        if (!eligible()) return;
        if (!sameTarget(row, entry, direct)) {
          report(PRINT_MISSING, true);
          return;
        }
        const refusal = direct && savedPrintRefusal(row, false);
        if (refusal) {
          report(refusal, Boolean(row.deliveryRecorded));
          return;
        }
        // A lost reply leaves the entry in storage even if a concurrent send committed
        // after the server answered our check. Take a fresh reading on the next click.
        const sendTimeout = row.observations.photo ? field.PHOTO_DELIVERY_TIMEOUT : field.CONNECTION_TIMEOUT;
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
        showObservations(sheet, row, describePhoto?.(row), direct);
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

  return { handoverUrl, showObservations, printButton, savedPrintRefusal, rememberPrintState, PRINT_DENIED };
};
