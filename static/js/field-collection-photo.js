// Planned and new collections use the same device copy and multipart delivery.
window.vrCollectionPhoto = (() => {
  "use strict";

  const images = window.vrHandoverPhoto;
  const subjects = new Map([["sampling_point", "Sampling point"], ["sample", "Sample"], ["label", "Bottle label"]]);
  const UNREADABLE = "The saved photo cannot be read. Reopen the collection and replace or clear the photo.";
  const SAVE_FAILED = "The browser could not save the photo with this collection. Clear the photo to save the observations without it.";
  const SEND = "Save any changes on this device. Send the saved collection and photo together from Field device.";

  function stored(row) {
    if (!row) return null;
    return images.storedPhoto({ observations: row, ...("photoBlob" in row ? { photoBlob: row.photoBlob } : {}) },
      subjects, 10 * 1024 * 1024);
  }

  function describe(row) {
    return images.photoDescription(stored(row), subjects);
  }

  function fields(row) {
    const photo = stored(row);
    // An incomplete local copy must never match an observation-only receipt.
    if (photo === false) return { photo_kind: "unreadable", photo_sha256: "" };
    return photo ? { photo_kind: photo.kind, photo_sha256: photo.sha256 } : {};
  }

  function attach(body, row) {
    const photo = stored(row);
    if (photo === null) return body;
    if (!photo) throw new Error(UNREADABLE);
    const data = new FormData();
    body.forEach((value, name) => data.append(name, value));
    data.set("photo_kind", photo.kind);
    data.set("photo_sha256", photo.sha256);
    data.set("photo_file", row.photoBlob, "collection" + (row.photoBlob.type === "image/png" ? ".png" : ".jpg"));
    return data;
  }

  function capture(form, field, update) {
    const status = form.querySelector("[data-field-collection-photo-status]");
    const clear = form.querySelector("[data-field-handover-clear-photo]");
    let removing = false;
    const input = images.capture(form, field, update, undefined, () => {
      removing = true;
      form.dispatchEvent(new Event("change", { bubbles: true }));
    });

    function hasSelection() {
      const photo = input.selected();
      return Boolean(photo.kind || photo.file);
    }

    function render(row, locked, unavailable = false) {
      if (!status) return; // Forms prepared before collection photos still preserve saved photos.
      const existing = stored(row) !== null;
      input.render(locked, false, unavailable && !existing);
      clear.disabled = locked;
      clear.hidden = !hasSelection() && (!existing || removing);
      const message = existing && removing && !hasSelection() ? "Save again to remove the saved photo." :
        existing ? describe(row) + ". Choose a new subject and file to replace it when you save." : "";
      status.hidden = !message;
      if (status.textContent !== message) status.textContent = message;
    }

    async function prepare(row) {
      const selection = input.selected();
      const invalid = new Map();
      input.validate(selection, invalid);
      const entry = { observations: {} };
      if (!invalid.size && selection.file) {
        let error = await input.prepare(entry, selection);
        if (!error && window.createImageBitmap) {
          try {
            (await createImageBitmap(entry.photoBlob)).close();
          } catch {
            error = "Choose a readable, still JPEG or PNG photo.";
          }
        }
        if (error) invalid.set(input.file, error);
      }
      for (const [control, error] of input.errors) error(invalid.get(control));
      const first = invalid.keys().next().value;
      if (first) {
        (first.tomselect?.focus_node || first).focus();
        return { error: "Review the highlighted photo fields or clear the photo to save without it." };
      }
      if (input.changed(selection)) return { error: "The photo changed. Check it and save again." };
      if (selection.file) return { photo: entry.observations.photo, photoBlob: entry.photoBlob };
      if (removing) return {};
      const existing = stored(row);
      if (existing === false) return { error: UNREADABLE };
      return existing ? { photo: existing, photoBlob: row.photoBlob } : {};
    }

    function saved() {
      removing = false;
      input.clear();
    }

    return { render, prepare, saved, hasSelection };
  }

  return { stored, describe, fields, attach, capture, UNREADABLE, SAVE_FAILED, SEND };
})();
