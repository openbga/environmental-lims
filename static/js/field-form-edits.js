// Online sampler transfers have no device storage scripts. Keep this check independent.
document.addEventListener("DOMContentLoaded", () => {
  // Dialogs and the offline shell handle leaving themselves. On the full page,
  // listen above the form so bottle and time zone searches stay local to it.
  const page = document.querySelector("main[data-vr-form-page]");
  const photoForm = page?.querySelector("#collection-photo-form, #dispatch-photo-form");
  const root = photoForm || page?.querySelector(
    "[data-field-handover-form], [data-field-collection]:not([data-field-collection-fallback])"
  );
  const form = root?.closest("form") || root?.querySelector("form");
  if (!form) return;
  const warn = (event) => {
    if (!form.hidden && page.contains(form)) event.preventDefault();
  };
  const protect = () => window.addEventListener("beforeunload", warn);
  const edited = (event) => {
    if (form.contains(event.target) && !event.target.matches(".ts-wrapper input")) protect();
  };
  const clear = () => window.removeEventListener("beforeunload", warn);
  // A rejected POST can return the sampler's observations on a new page.
  if (photoForm?.elements.kind.value || root.hasAttribute("data-field-observation-changes")) protect();
  if (root.matches("[data-field-handover-form][data-bound=true]") &&
      Array.from(form.elements).some((control) => control.name && control.type !== "hidden" && control.value)) {
    protect();
  }
  page.addEventListener("input", edited);
  page.addEventListener("change", edited);
  form.addEventListener("vr:form-saved", clear);
  form.addEventListener("submit", (event) => {
    if (!event.defaultPrevented) clear();
  });
});
