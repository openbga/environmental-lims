// Handovers and collections keep the original image alongside their saved observations.
window.vrHandoverPhoto = (() => {
  "use strict";

  const SAVED = "Handover and photo saved on this device. Open Field device while connected to send them.";
  const SAVE_WITH_PHOTO = "Use Save handover on this device to keep the photo with this handover, or clear the photo to record directly.";

  // Read dimensions before saving. The lab verifies and decodes the original image.
  function pngPixels(data) {
    if (data.byteLength < 33 || data.getUint32(8) !== 13 || data.getUint32(12) !== 0x49484452) return;
    // The animation control chunk, when present, precedes the first image data chunk.
    let offset = 33;
    while (offset + 12 <= data.byteLength) {
      const length = data.getUint32(offset);
      const next = offset + 12 + length;
      if (next > data.byteLength) return;
      const chunk = data.getUint32(offset + 4);
      if (chunk === 0x6163544c && (length !== 8 || data.getUint32(offset + 8) !== 1)) return; // acTL
      if (chunk === 0x49444154) return data.getUint32(16) * data.getUint32(20); // IDAT
      offset = next;
    }
  }

  function jpegPixels(data) {
    let offset = 2;
    while (offset + 4 <= data.byteLength && data.getUint8(offset++) === 0xff) {
      const marker = data.getUint8(offset);
      if (marker === 0xff) continue; // Padding before the marker.
      if (marker === 0x00 || marker === 0xd9 || marker === 0xda) return;
      offset++;
      if (marker === 0x01) continue; // TEM has no length.
      const length = data.getUint16(offset);
      if (length < 2 || offset + length > data.byteLength) return;
      // Start-of-frame markers specify height and width before the compressed scan.
      if (marker >= 0xc0 && marker <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(marker)) {
        if (length >= 8) return data.getUint16(offset + 3) * data.getUint16(offset + 5);
        return;
      }
      offset += length;
    }
  }

  function imageDetails(bytes) {
    const data = new DataView(bytes);
    if (data.byteLength >= 8 && data.getUint32(0) === 0x89504e47 && data.getUint32(4) === 0x0d0a1a0a) {
      return { type: "image/png", pixels: pngPixels(data) };
    }
    if (data.byteLength >= 2 && data.getUint16(0) === 0xffd8) {
      return { type: "image/jpeg", pixels: jpegPixels(data) };
    }
    return {};
  }

  function storedPhoto(entry, photoKinds, photoMaxBytes) {
    const { photo } = entry.observations;
    const { photoBlob } = entry;
    if (!Object.hasOwn(entry.observations, "photo") && !Object.hasOwn(entry, "photoBlob")) return null;
    if (photo && photoKinds.has(photo.kind) && typeof photo.sha256 === "string" &&
        /^[0-9a-f]{64}$/.test(photo.sha256) && photoBlob instanceof Blob &&
        photoBlob.size > 0 && photoBlob.size <= photoMaxBytes) return photo;
    return false;
  }

  function photoDescription(photo, kinds) {
    if (photo === false) return "Could not read saved photo";
    return photo ? `${kinds.get(photo.kind)} · Saved on this device` : "None saved";
  }

  function kindsFromTemplates(root) {
    return new Map(Array.from(root.querySelectorAll("[data-handover-photo-kind]"),
      (choice) => [choice.dataset.handoverPhotoKind, choice.content.textContent]));
  }

  function capture(form, field, update, options, onClear) {
    const section = form.querySelector("[data-field-handover-photo], [data-field-collection-photo]");
    const kind = form.elements.namedItem("photo_kind");
    const file = form.elements.namedItem("photo_file");
    const clearButton = section?.querySelector("[data-field-handover-clear-photo]");
    const maxBytes = Number(file?.dataset.photoMaxBytes);
    const maxPixels = Number(file?.dataset.photoMaxPixels);
    const supported = typeof window.crypto?.subtle?.digest === "function" &&
      typeof window.Blob?.prototype.arrayBuffer === "function" && maxBytes > 0 && maxPixels > 0;
    const kinds = new Map(Array.from(kind?.options || [], (option) => [option.value, option.text]));
    const errors = new Map([kind, file].filter(Boolean).map((control) => [control, field.localSaveError(control)]));

    const selected = () => ({ kind: kind?.value, file: file?.files[0] });
    const changed = (photo) => photo.kind !== kind?.value || photo.file !== file?.files[0];

    function validate(photo, invalid) {
      if (!photo.kind && !photo.file) return;
      if (!photo.kind || !kinds.has(photo.kind)) invalid.set(kind, "Choose a photo type.");
      if (!photo.file) invalid.set(file, "Choose a photo file.");
      else if (!photo.file.size || photo.file.size > maxBytes) {
        invalid.set(file, "Choose a photo file that is greater than zero bytes and at most 10 MiB.");
      }
    }

    function recordingHint() {
      const photo = selected();
      if (!photo.kind && !photo.file) return "";
      const invalid = new Map();
      validate(photo, invalid);
      for (const [control, error] of errors) error(invalid.get(control));
      const first = invalid.keys().next().value;
      if (first) (first.tomselect?.focus_node || first).focus();
      return invalid.size ? "Review the highlighted photo fields." : SAVE_WITH_PHOTO;
    }

    async function prepare(entry, photo) {
      try {
        const bytes = await photo.file.arrayBuffer();
        const { type, pixels } = imageDetails(bytes);
        if (!pixels || pixels > maxPixels) {
          return pixels ? "Use a photo with at most 16 million pixels." : "Choose a readable, still JPEG or PNG photo.";
        }
        const digest = await crypto.subtle.digest("SHA-256", bytes);
        const sha256 = Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, "0")).join("");
        // Send the bytes that were hashed even if the camera's temporary file goes away.
        entry.photoBlob = new Blob([bytes], { type });
        entry.observations.photo = { kind: photo.kind, sha256 };
      } catch {
        return "The photo file could not be read. Reselect it and try again.";
      }
    }

    function render(locked, saved, unavailable) {
      if (!section) return; // A form prepared before photo capture still accepts observations.
      const hasSelection = Boolean(kind.value || file.files.length);
      section.hidden = !supported || Boolean(unavailable && !hasSelection);
      clearButton.hidden = saved || !hasSelection;
      // The file widget handles drops itself and checks the input's own disabled state.
      if (file.disabled !== locked) {
        file.disabled = locked;
        if (locked) kind.tomselect?.disable();
        else kind.tomselect?.enable();
      }
    }

    function clear() {
      if (!kind?.value && !file?.files.length) return;
      if (kind.tomselect) kind.tomselect.clear();
      else kind.value = "";
      file.value = "";
      file.dispatchEvent(new Event("change", { bubbles: true }));
      for (const error of errors.values()) error();
    }

    clearButton?.addEventListener("click", () => {
      onClear?.();
      clear();
      update();
      const target = section.hidden ? form.querySelector("button[type=submit]") : (kind.tomselect?.focus_node || kind);
      target?.focus();
    }, options);
    for (const [control, error] of errors) {
      for (const event of ["change", "input"]) {
        control.addEventListener(event, () => {
          error();
          update();
        }, options);
      }
    }

    function describe(entry) {
      // Older blank prepared forms have no photo controls. Use the active shell's choices
      // if another tab has since saved a photo for the same handover.
      const shell = !section && form.closest("[data-field-offline]");
      const choices = shell ? kindsFromTemplates(shell) : kinds;
      const limit = shell ? Number(shell.dataset.photoMaxBytes) : maxBytes;
      return photoDescription(storedPhoto(entry, choices, limit), choices);
    }

    return { file, errors, selected, changed, validate, recordingHint, prepare, render, clear, describe };
  }

  return { capture, storedPhoto, photoDescription, kindsFromTemplates, SAVED };
})();
