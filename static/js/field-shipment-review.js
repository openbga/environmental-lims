// A review can arrive after another tab has switched laboratories.
(function () {
  "use strict";

  const review = document.querySelector("[data-field-shipment-review]");
  const signIn = review?.dataset.signIn;
  if (!signIn) return;
  const main = review.closest("main");
  const header = main.querySelector(".vr-page-header");
  const submit = header.querySelector(".vr-page-actions button");
  const noticeId = "shipment-review-closed";
  const notice = document.getElementById(noticeId);

  function closeIfChanged(event) {
    // Switching back restores the field marker but the old form token has expired.
    if (notice.hidden && window.vrFieldIdentity?.sameSignIn(signIn)) return;
    event?.preventDefault();
    if (!notice.hidden) return;
    const messages = main.querySelector(":scope > .vr-messages");
    const focused = [header, review, messages].some(part => part?.contains(document.activeElement));
    header.querySelectorAll("nav, .vr-page-meta, .vr-page-intro").forEach(part => part.remove());
    messages?.remove();
    review.remove();
    submit.disabled = true;
    // The form dialog temporarily renames background IDs. Its opener is now gone.
    submit.setAttribute("aria-describedby", noticeId);
    notice.hidden = false;
    if (notice.closest("[inert]")) {
      document.getElementById("vr-form-dialog").addEventListener("hidden.bs.modal", () => notice.focus(), { once: true });
    } else if (focused) {
      notice.focus();
    }
  }

  // A keyboard or pointer action can precede the browser's cookie notification.
  function guardLink(event) {
    const link = event.target.closest?.("a[href]");
    if (link && (header.contains(link) || review.contains(link))) closeIfChanged(event);
  }
  window.addEventListener("click", guardLink, true);
  window.addEventListener("auxclick", guardLink, true);
  window.addEventListener("contextmenu", guardLink, true);
  submit.form?.addEventListener("submit", closeIfChanged);
  document.addEventListener("vr:field-identity-changed", () => closeIfChanged());
  closeIfChanged();
})();
