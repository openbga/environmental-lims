/* Prepare an online handover or collection photo only when the sampler submits the form. */
(function () {
  "use strict";

  const formSelector = "#dispatch-photo-form, #collection-photo-form";
  const preparing = new WeakSet();
  const prepared = new WeakSet();

  function setStatus(form, message) {
    const status = form.querySelector("[data-photo-status]");
    status.hidden = !message;
    status.textContent = message;
  }

  function initialize(root) {
    const form = root.querySelector(formSelector);
    if (!form || preparing.has(form) || !window.isSecureContext || !window.crypto?.subtle ||
      !window.Blob?.prototype.arrayBuffer || !form.requestSubmit) {
      return;
    }
    form.querySelector("button[type=submit]").disabled = false;
    setStatus(form, "");
  }

  document.addEventListener("vr:form-ready", (event) => initialize(event.target));
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => initialize(document));
  } else {
    initialize(document);
  }

  document.addEventListener("submit", async (event) => {
    const form = event.target;
    if (!form.matches(formSelector) || prepared.delete(form)) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (preparing.has(form)) return;

    const button = event.submitter || form.querySelector("button[type=submit]");
    const fileInput = form.elements.uploaded;
    const file = fileInput.files[0];
    const kind = form.elements.kind.value;
    if (!kind) {
      setStatus(form, form.id === "collection-photo-form" ? "Choose what the photo shows." : "Choose a photo type.");
      (form.elements.kind.tomselect?.control_input || form.elements.kind).focus();
      return;
    }
    if (!file || !file.size || file.size > Number(fileInput.dataset.photoMaxBytes)) {
      setStatus(form, "Choose a photo file that is greater than zero bytes and at most 10 MiB.");
      fileInput.focus();
      return;
    }
    if (!navigator.onLine) {
      setStatus(form, "Connect to the internet and submit the photo again.");
      return;
    }

    preparing.add(form);
    button.disabled = true;
    form.elements.sha256.value = "";
    setStatus(form, "Preparing the photo…");
    // A discard prompt or browser leave warning can close before the file read finishes.
    const discard = form.closest("#vr-form-dialog") && document.getElementById("vr-form-discard");
    let canceled = false;
    const cancel = () => { canceled = true; };
    discard?.addEventListener("show.bs.modal", cancel);
    window.addEventListener("beforeunload", cancel);
    try {
      const digest = await window.crypto.subtle.digest("SHA-256", await file.arrayBuffer());
      if (canceled || !form.isConnected || form.closest("[inert]") || fileInput.files[0] !== file ||
          form.elements.kind.value !== kind) {
        setStatus(form, "Review the photo and what it shows, then submit again.");
        return;
      }
      form.elements.sha256.value = Array.from(new Uint8Array(digest), (byte) =>
        byte.toString(16).padStart(2, "0")).join("");
      setStatus(form, "");
    } catch {
      setStatus(form, "The photo file could not be prepared. Reselect it and try again.");
      return;
    } finally {
      discard?.removeEventListener("show.bs.modal", cancel);
      window.removeEventListener("beforeunload", cancel);
      preparing.delete(form);
      button.disabled = false;
    }

    prepared.add(form);
    form.requestSubmit(button);
    prepared.delete(form);
  }, true);
})();
