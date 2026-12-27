// Filter the destinations already authorized for this account. Pins only select
// existing links, so a change of role cannot restore a hidden destination.
(function () {
  "use strict";
  const lookup = document.getElementById("vr-lookup-q");
  if (lookup) {
    const hint = lookup.parentElement.querySelector("kbd");
    if (hint && navigator.platform.startsWith("Mac")) hint.textContent = "Cmd K";
    document.addEventListener("keydown", event => {
      if (
        (event.ctrlKey || event.metaKey) &&
        event.key.toLowerCase() === "k" &&
        !event.altKey &&
        !event.shiftKey &&
        !event.defaultPrevented &&
        lookup.offsetWidth &&
        !document.querySelector(".modal.show, dialog[open]")
      ) {
        event.preventDefault();
        lookup.focus();
        lookup.select();
      }
    });
  }

  const menu = document.getElementById("vr-destinations");
  if (!menu) return;
  const search = menu.querySelector("input");
  const groups = menu.querySelectorAll("[data-group]");
  const sections = menu.querySelectorAll("[data-section]");
  const pins = [...menu.querySelectorAll("[data-pin]")];
  const empty = menu.querySelector("nav [role=status]");
  const stored = window.vrPreferences.get("nav.pinned") || [];
  const saved = new Set(pins.map(pin => pin.dataset.pin).filter(key => stored.includes(key)));
  let current = "all";

  function filter() {
    const term = search.value.trim().toLowerCase();
    const selected = term ? "all" : current;
    groups.forEach(button =>
      button.setAttribute("aria-pressed", button.dataset.group === selected),
    );
    let matches = 0;
    sections.forEach(section => {
      const label = section.querySelector("p").textContent.toLowerCase();
      let count = 0;
      section.querySelectorAll("li").forEach(item => {
        const show =
          selected === "pinned"
            ? item.querySelector('[aria-pressed="true"]')
            : selected === "all" || selected === section.dataset.section;
        item.hidden = !show || !(label + " " + item.textContent.toLowerCase()).includes(term);
        if (!item.hidden) count++;
      });
      section.hidden = !count;
      matches += count;
    });
    empty.hidden = matches > 0;
    empty.textContent =
      selected === "pinned"
        ? "No pins yet. Choose All sections to pin a destination."
        : "No destinations found. Try another name.";
  }

  groups.forEach(button =>
    button.addEventListener("click", () => {
      current = button.dataset.group;
      search.value = "";
      filter();
    }),
  );
  search.addEventListener("input", filter);
  menu.addEventListener("shown.bs.modal", () => search.focus());
  menu.addEventListener("hidden.bs.modal", () => {
    search.value = "";
    filter();
  });

  function updatePins() {
    if (!pins.length) return;
    let total = 0;
    pins.forEach(pin => {
      const pinned = saved.has(pin.dataset.pin);
      pin.setAttribute("aria-pressed", pinned);
      if (pinned) total++;
    });
    menu.querySelector("[data-total]").textContent = total;
    filter();
  }

  updatePins();
  pins.forEach(pin =>
    pin.addEventListener("click", async () => {
      if (pin.getAttribute("aria-disabled") === "true") return;
      const key = pin.dataset.pin;
      if (saved.has(key)) saved.delete(key);
      else saved.add(key);
      if (current === "pinned" && !search.value.trim()) {
        menu.querySelector('[data-group="pinned"]').focus();
      }
      updatePins();
      const status = menu.querySelector(".modal-footer span");
      status.textContent = "Saving…";
      pins.forEach(button => button.setAttribute("aria-disabled", "true"));
      const response = await window.vrPreferences.set("nav.pinned", [...saved]);
      pins.forEach(button => button.removeAttribute("aria-disabled"));
      status.textContent =
        response?.status === 204
          ? "Quick access saved."
          : "Could not save Quick access. Changes apply only to this page.";
    }),
  );
})();
