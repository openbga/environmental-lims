/* Refuse an empty or oversized laboratory receipt photo on its field before the form is sent.
 *
 * A file larger than the request body limit would otherwise be refused before the form runs,
 * with no error on the field. The input carries the server's limit and messages
 * (receipt/forms.py); the server still checks every photo it receives. */
(function () {
  "use strict";

  if (window.vrReceiptPhoto) return; // Fragment extra_js may load this file again.
  window.vrReceiptPhoto = true;

  const inputSelector = "input[type=file][data-receipt-photo]";
  const refusalSelector = "[data-receipt-photo-refusal]";

  function refusal(input) {
    const file = input.files && input.files[0];
    if (!file) return "";
    if (!file.size) return input.dataset.photoEmpty;
    if (file.size > Number(input.dataset.photoMaxBytes)) return input.dataset.photoTooLarge;
    return "";
  }

  function show(input, message) {
    const field = input.closest(".vr-field");
    if (!field) return;
    const errorId = input.id + "_photo_error";
    let slot = field.querySelector(refusalSelector);
    if (input.vrServerInvalid === undefined) {
      input.vrServerInvalid = input.getAttribute("aria-invalid") === "true";
    }
    const descriptions = (input.getAttribute("aria-describedby") || "").split(/\s+/)
      .filter((id) => id && id !== errorId);
    if (message) {
      if (!slot) {
        slot = document.createElement("div");
        slot.setAttribute("data-receipt-photo-refusal", "");
        const alert = document.createElement("div");
        alert.setAttribute("role", "alert");
        const list = document.createElement("ul");
        list.className = "vr-field-errors";
        list.id = errorId;
        list.append(document.createElement("li"));
        alert.append(list);
        const remove = document.createElement("button");
        remove.type = "button";
        remove.className = "btn btn-outline-secondary btn-sm mt-1";
        remove.textContent = "Remove file";
        remove.addEventListener("click", () => {
          input.value = "";
          input.dispatchEvent(new Event("change", { bubbles: true }));
          input.focus();
        });
        slot.append(alert, remove);
        field.append(slot);
      }
      slot.querySelector("li").textContent = message;
      descriptions.push(errorId);
      input.setAttribute("aria-invalid", "true");
    } else {
      if (slot) slot.remove();
      if (!input.vrServerInvalid) input.removeAttribute("aria-invalid");
    }
    input.setAttribute("aria-describedby", descriptions.join(" "));
  }

  document.addEventListener("change", (event) => {
    if (event.target.matches(inputSelector)) show(event.target, refusal(event.target));
  });

  // Capture phase: runs before the dialog's HTMX submission and the native double-submit guard.
  document.addEventListener("submit", (event) => {
    const input = Array.from(event.target.querySelectorAll(inputSelector))
      .find((candidate) => !candidate.disabled && refusal(candidate));
    if (!input) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    show(input, refusal(input));
    input.focus();
  }, true);
})();
