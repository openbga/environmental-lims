// A review can arrive after another tab has switched laboratories.
(function () {
  "use strict";

  const review = document.querySelector("[data-field-shipment-review]");
  const signIn = review?.dataset.signIn;
  if (!signIn) return;
  const header = review.closest("main").querySelector(".vr-page-header");
  const submit = header.querySelector(".vr-page-actions button");
  const notice = document.getElementById("shipment-review-closed");

  function closeIfChanged(event) {
    // Switching back restores the field marker but the old form token has expired.
    if (notice.hidden && window.vrFieldIdentity?.sameSignIn(signIn)) return;
    event?.preventDefault();
    if (!notice.hidden) return;
    const focused = header.contains(document.activeElement) || review.contains(document.activeElement);
    header.querySelectorAll("nav, .vr-page-meta, .vr-page-intro").forEach(part => part.remove());
    review.remove();
    submit.disabled = true;
    submit.setAttribute("aria-describedby", notice.id);
    notice.hidden = false;
    if (focused) notice.focus();
  }

  // A keyboard or pointer action can precede the browser's cookie notification.
  function guardLink(event) {
    const link = event.target.closest?.("a[href]");
    if (link && (header.contains(link) || review.contains(link))) closeIfChanged(event);
  }
  window.addEventListener("click", guardLink, true);
  window.addEventListener("auxclick", guardLink, true);
  submit.form?.addEventListener("submit", closeIfChanged);
  document.addEventListener("vr:field-identity-changed", () => closeIfChanged());
  closeIfChanged();
})();
