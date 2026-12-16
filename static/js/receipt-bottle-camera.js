// Use a camera read as input for the selected physical container, within the accepted plan.
(function () {
  "use strict";

  const initialized = new WeakSet();
  const rowSelector = "[data-formset-row]";
  const inputSelector = "[data-receipt-bottle-code]";
  const buttonSelector = "[data-receipt-camera-start]";
  const removed = (row) => row.querySelector("input[name$='-DELETE']")?.checked;

  function init() {
    const plan = document.querySelector("[data-receipt-bottle-plan]");
    if (!plan || plan.closest("[inert]") || initialized.has(plan)) return;
    initialized.add(plan);
    const section = plan.closest("fieldset");
    const rows = section.querySelector(".vr-container-rows");
    const root = section.querySelector("[data-bottle-camera]");
    const codes = new Set(Array.from(
      plan.querySelectorAll("[data-receipt-planned-bottle-code]"), (label) => label.textContent.trim()
    ));

    function canRead(field) {
      const row = field.closest(rowSelector);
      return rows.contains(row) && !removed(row) && !field.disabled && !field.value.trim();
    }

    function syncButtons() {
      rows.querySelectorAll(buttonSelector).forEach((button) => {
        const field = button.closest(rowSelector).querySelector(inputSelector);
        button.disabled = !canRead(field) || camera.scanning(button);
        button.hidden = false;
      });
    }

    const camera = window.vrBottleCamera?.(root, () => {
      syncButtons();
      rows.addEventListener("click", (event) => {
        const button = event.target.closest(buttonSelector);
        if (!button || button.disabled) return;
        const row = button.closest(rowSelector);
        const field = row.querySelector(inputSelector);
        if (!canRead(field)) return;
        camera.stop();
        row.append(root);
        camera.start(button, field, {
          fieldLabels: Array.from(codes).some((code) => code.startsWith("FLD-")),
          canRead: () => canRead(field),
          check(code) {
            if (!codes.has(code)) return "This code is not in this sample’s accepted bottle plan.";
            const duplicate = Array.from(rows.querySelectorAll(inputSelector)).some((other) =>
              other !== field && !removed(other.closest(rowSelector)) && other.value.trim().toUpperCase() === code
            );
            if (duplicate) return "This planned bottle code was already entered for another container.";
          },
          fill(code) {
            field.value = code;
            field.dispatchEvent(new Event("input", { bubbles: true }));
            field.focus();
            camera.announce(code.startsWith("FLD-") ?
              "Field label entered. Check the container and preservative before receiving." :
              "Planned bottle code entered. Check the printed revision and bottle details before receiving.");
          },
        });
      });
      rows.addEventListener("input", (event) => {
        if (event.target.matches(inputSelector) && event.target.closest(rowSelector).contains(root)) {
          camera.announce("");
        }
        syncButtons();
      });
      rows.addEventListener("change", () => {
        const row = root.closest(rowSelector);
        if (row && removed(row)) camera.stop("Camera stopped.");
        syncButtons();
      });
      const observer = new MutationObserver(() => {
        if (root.closest(rowSelector) && !rows.contains(root)) {
          camera.stop();
          rows.before(root);
        }
        syncButtons();
      });
      observer.observe(rows, { childList: true });
    }, section);
  }

  document.addEventListener("DOMContentLoaded", init);
  document.addEventListener("vr:form-ready", init);
})();
