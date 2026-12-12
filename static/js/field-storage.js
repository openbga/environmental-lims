// Storage persistence belongs to this site in this browser profile.
(function () {
  "use strict";

  const section = document.querySelector("[data-field-storage]");
  if (!section) return;
  const status = section.querySelector("[role=status]");
  const button = section.querySelector("button");
  const granted = "Persistent storage is on for this site.";
  const unprotected = "This browser may remove saved collections when storage space runs low.";
  const unsupported = "This browser does not support persistent storage requests.";
  const unknown = "The browser could not check its storage status.";
  section.hidden = false;

  function showStatus(message, canRequest) {
    status.textContent = message;
    if (!canRequest && document.activeElement === button) status.focus();
    button.hidden = !canRequest;
  }

  async function check() {
    if (button.getAttribute("aria-disabled") === "true") return;
    button.setAttribute("aria-disabled", "true");
    let canRequest = false;
    try {
      const storage = navigator.storage;
      canRequest = typeof storage?.persist === "function";
      if (typeof storage?.persisted !== "function") {
        showStatus(canRequest ? unknown : unsupported, canRequest);
      } else if (await storage.persisted()) {
        showStatus(granted, false);
      } else {
        showStatus(canRequest ? unprotected : unprotected + " " + unsupported, canRequest);
      }
    } catch {
      showStatus(unknown, canRequest);
    } finally {
      button.removeAttribute("aria-disabled");
    }
  }

  button.addEventListener("click", async () => {
    if (button.getAttribute("aria-disabled") === "true") return;
    button.setAttribute("aria-disabled", "true");
    status.textContent = "Requesting persistent storage…";
    try {
      const allowed = await navigator.storage.persist();
      showStatus(allowed ? granted :
        "The browser did not grant persistent storage. Send saved collections when you reconnect.", !allowed);
    } catch {
      showStatus("The browser could not complete the request. You can try again.", true);
    } finally {
      button.removeAttribute("aria-disabled");
    }
  });

  check();
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) check();
  });
})();
