// Filter and favorite only destinations already authorized for this account.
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
  const empty = menu.querySelector("nav [role=status]");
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
          selected === "favorites"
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
      selected === "favorites"
        ? "No favorites yet. Choose All sections and select a star."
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

  const favorites = document.querySelector(".vr-favorites");
  if (!favorites) return;
  const list = favorites.querySelector("ul");
  const more = favorites.querySelector(".dropdown");
  const toggle = more.querySelector("button");
  const overflow = more.querySelector("ul");
  const stars = new Map(
    [...menu.querySelectorAll("[data-favorite]")].map(button => [button.dataset.favorite, button]),
  );
  const reset = menu.querySelector("[data-reset-favorites]");
  const status = menu.querySelector(".modal-footer [role=status]");
  let selected = [...list.children].map(item => item.dataset.shortcut);

  // Measure the whole row, then move links that don't fit into More favorites.
  // Observe the header, whose width is independent of where these links end up.
  function fitFavorites() {
    if (!favorites.clientWidth) {
      bootstrap.Dropdown.getInstance(toggle)?.hide();
      return;
    }
    const focused = document.activeElement;
    for (const item of [...overflow.children]) {
      item.className = "nav-item";
      item.firstElementChild.className = "nav-link";
      list.append(item);
    }
    const needsMore = list.scrollWidth > favorites.clientWidth + 1;
    if (!needsMore && !more.hidden) bootstrap.Dropdown.getInstance(toggle)?.hide();
    more.hidden = !needsMore;
    if (needsMore) {
      const edge = list.getBoundingClientRect().right;
      const extra = [...list.children].filter(item => item.getBoundingClientRect().right > edge + 1);
      for (const item of extra) {
        item.removeAttribute("class");
        item.firstElementChild.className = "dropdown-item";
        overflow.append(item);
      }
    }
    if (favorites.contains(focused) && focused !== document.activeElement) {
      (focused.offsetWidth ? focused : toggle).focus();
    }
  }
  new ResizeObserver(fitFavorites).observe(favorites.closest("header"));
  document.fonts.ready.then(fitFavorites);

  function shortcut(key) {
    const item = document.createElement("li");
    item.className = "nav-item";
    item.dataset.shortcut = key;
    const source = stars.get(key).closest("li").querySelector("a");
    const link = document.createElement("a");
    link.className = "nav-link";
    link.href = source.href;
    link.textContent = source.querySelector("span").textContent;
    if (source.hasAttribute("aria-current")) link.setAttribute("aria-current", "page");
    item.append(link);
    return item;
  }

  async function save(value) {
    if (reset.hasAttribute("aria-disabled")) return;
    status.textContent = "Saving…";
    for (const button of [...stars.values(), reset]) button.setAttribute("aria-disabled", "true");
    const response = await window.vrPreferences.set("nav.favorites", value);
    for (const button of [...stars.values(), reset]) button.removeAttribute("aria-disabled");
    if (response?.status !== 204) {
      status.textContent = "Could not save favorites. Try again.";
      return;
    }
    // Reset uses the defaults in effect when the request was handled.
    selected = value ?? (response.headers.get("X-VR-Default-Favorites") || "")
      .split(" ").filter(key => stars.has(key));
    stars.forEach((button, key) => button.setAttribute("aria-pressed", selected.includes(key)));
    menu.querySelector("[data-total]").textContent = selected.length;
    overflow.replaceChildren();
    list.replaceChildren(...selected.map(shortcut));
    favorites.hidden = !selected.length;
    fitFavorites();
    if (document.activeElement === reset) search.focus();
    reset.disabled = value === null;
    filter();
    if (menu.querySelector("li[hidden] :focus")) {
      menu.querySelector('[data-group="favorites"]').focus();
    }
    status.textContent = value === null ? "Role defaults restored." : "Favorites saved.";
  }

  reset.addEventListener("click", () => save(null));
  stars.forEach((button, key) =>
    button.addEventListener("click", () => {
      save(selected.includes(key) ? selected.filter(item => item !== key) : [...selected, key]);
    }),
  );
})();
