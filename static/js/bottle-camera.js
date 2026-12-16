// Shared Code 128 capture for planned bottle labels. Frames stay on this device.
(function () {
  "use strict";

  const BOTTLE_BARCODE_FORMAT = "code_128";
  // Match the complete printed code accepted by FieldPlannedSampleFilter: a planned label of a
  // client submission, or one bottle of a packed kit (receipt.kits.bottle_code).
  const BOTTLE_BARCODE = /^(?:PLN-[1-9][0-9]{0,18}-[1-9][0-9]{0,18}-(?:0[1-9]|[1-9][0-9]{1,18})|KIT-[0-9]{6,18}-[0-9]{3})$/;
  const FIELD_BARCODE = /^FLD-[0-9]{6,19}-[0-9]{3}$/;
  const CAMERA_FALLBACK = "Type the bottle code or use a keyboard scanner.";
  let bundledDetector;

  function bundledBottleDetector() {
    const decoder = window.Quagga;
    if (typeof decoder?.decodeSingle !== "function") return null;
    const frame = document.createElement("canvas");
    const context = frame.getContext("2d");
    if (!context) return null;
    let pending;
    let dataImageAllowed = false;

    async function decodeFrame(src) {
      // Check the data image once before handing a frame to Quagga, whose
      // single-frame decoder does not report an asynchronous image load error.
      if (!dataImageAllowed) {
        const image = new Image();
        image.src = src;
        await image.decode();
        dataImageAllowed = true;
      }
      return decoder.decodeSingle({
        src,
        numOfWorkers: 0,
        inputStream: { size: 0, willReadFrequently: true, createOverlay: false },
        locate: true,
        locator: { halfSample: false },
        decoder: { readers: ["code_128_reader"], multiple: true },
      });
    }

    return {
      async detect(video) {
        // A cancelled scan can still have a frame in the decoder. Quagga's
        // single-frame calls share an internal result event, so keep them serial.
        if (pending || !video.videoWidth || !video.videoHeight) return { barcodes: [] };
        const scale = Math.min(1, 1280 / Math.max(video.videoWidth, video.videoHeight));
        const width = Math.max(1, Math.round(video.videoWidth * scale));
        const height = Math.max(1, Math.round(video.videoHeight * scale));
        if (frame.width !== width) frame.width = width;
        if (frame.height !== height) frame.height = height;
        context.drawImage(video, 0, 0, width, height);
        // Decode an in-memory image from our preview. The app still owns the
        // camera stream, and the decoder uses no workers or network requests.
        const src = frame.toDataURL("image/png");
        context.clearRect(0, 0, width, height);
        pending = decodeFrame(src);
        try {
          const result = await pending;
          const candidates = Array.isArray(result) ? result : result?.barcodes || [result];
          const barcodes = candidates.flatMap((read) => {
            const code = read?.codeResult;
            return code ? [{ format: code.format, rawValue: code.code }] : [];
          });
          // The locator can see another barcode region without resolving its
          // contents. Keep scanning instead of opening the only decoded code.
          const unresolved = candidates.some((read) => read?.box && !read.codeResult);
          return { barcodes, unresolved };
        } finally {
          pending = null;
          const image = decoder.canvas?.dom.image;
          decoder.canvas?.ctx.image?.clearRect(0, 0, image.width, image.height);
        }
      },
    };
  }

  function createCamera(root, onReady, owner = root) {
    const media = navigator.mediaDevices;
    const Detector = window.BarcodeDetector;
    if (!window.isSecureContext || typeof media?.getUserMedia !== "function") return;
    bundledDetector ??= bundledBottleDetector();
    const fallback = bundledDetector;
    const supportsNative = typeof Detector?.getSupportedFormats === "function";
    if (!supportsNative && !fallback) return;

    const preview = root.querySelector("[data-field-camera-preview]");
    const video = root.querySelector("[data-field-camera-video]");
    const cancel = root.querySelector("[data-field-camera-cancel]");
    const status = root.querySelector("[data-field-camera-status]");
    const lifetime = new AbortController();
    const options = { signal: lifetime.signal };
    let nativeDetector;
    let probeTimer;
    let session;
    let ready = false;

    const stopTracks = (stream) => stream?.getTracks().forEach((track) => track.stop());
    const announce = (message) => {
      if (status.textContent !== message) status.textContent = message;
    };
    const focusField = (field) => (field.tomselect?.focus_node || field).focus();

    function stop(message = "") {
      const scan = session;
      if (!scan) return;
      session = null;
      clearTimeout(scan.timer);
      scan.events.abort();
      stopTracks(scan.stream);
      video.srcObject = null;
      video.hidden = preview.hidden = true;
      scan.button.setAttribute("aria-expanded", "false");
      scan.button.disabled = !scan.canRead();
      announce(message);
      return scan;
    }

    function current(scan) {
      if (session !== scan) return false;
      if (root.isConnected && !document.hidden) return true;
      stop();
      return false;
    }

    function destroy() {
      stop();
      clearTimeout(probeTimer);
      lifetime.abort();
    }

    function fail(scan, message) {
      if (!current(scan)) return;
      const restoreFocus = preview.contains(document.activeElement);
      stop(`${message} ${scan.manualEntry}`);
      if (restoreFocus && !scan.field.matches(":disabled")) focusField(scan.field);
    }

    async function readFrame(scan) {
      if (scan.detector !== fallback) {
        try {
          return { barcodes: await scan.detector.detect(video) };
        } catch (error) {
          if (!fallback) throw error;
          if (!current(scan)) return { barcodes: [] };
          nativeDetector = null;
          scan.detector = fallback;
        }
      }
      return fallback.detect(video);
    }

    async function detect(scan) {
      if (!current(scan)) return;
      try {
        if (video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA && scan.canRead()) {
          const { barcodes, unresolved } = await readFrame(scan);
          if (!current(scan)) return;
          if (scan.canRead()) {
            const reads = barcodes.filter((read) => read?.format === BOTTLE_BARCODE_FORMAT);
            const raw = reads[0]?.rawValue;
            const code = typeof raw === "string" ? raw.trim().toUpperCase() : "";
            if (reads.length > 1 || (reads.length === 1 && unresolved)) {
              announce("Show one bottle barcode at a time.");
            } else if (BOTTLE_BARCODE.test(code) || (scan.fieldLabels && FIELD_BARCODE.test(code))) {
              const rejection = scan.check?.(code);
              if (rejection) {
                announce(rejection);
              } else {
                stop();
                scan.fill(code);
                return;
              }
            } else if (reads.length) {
              announce(scan.fieldLabels ? "Check the bottle label and scan its complete barcode." :
                "This barcode does not contain a full planned bottle code. Check the bottle label.");
            }
          }
        }
        scan.timer = setTimeout(() => detect(scan), 150);
      } catch {
        fail(scan, "The camera could not read barcodes.");
      }
    }

    async function start(button, field, { canRead, check, fill, fieldLabels = false, manualEntry = CAMERA_FALLBACK }) {
      const detector = nativeDetector || fallback;
      if (!detector || lifetime.signal.aborted || button.disabled || !canRead() || document.hidden) return;
      stop();
      const scan = { detector, button, field, canRead, check, fill, fieldLabels, manualEntry, events: new AbortController() };
      const scanOptions = { signal: scan.events.signal };
      session = scan;
      field.addEventListener("input", () => stop(), scanOptions);
      field.form.addEventListener("submit", () => stop(), { ...scanOptions, capture: true });
      preview.hidden = false;
      button.setAttribute("aria-expanded", "true");
      button.disabled = true;
      announce("Opening camera…");
      cancel.focus();
      try {
        const stream = await media.getUserMedia({ audio: false, video: { facingMode: { ideal: "environment" } } });
        if (!current(scan)) {
          // A browser prompt can resolve after the user cancels or leaves.
          stopTracks(stream);
          return;
        }
        scan.stream = stream;
        stream.getVideoTracks().forEach((track) => track.addEventListener("ended", () => {
          fail(scan, "The camera stopped.");
        }, scanOptions));
        video.srcObject = stream;
        video.hidden = false;
        await video.play();
        if (!current(scan)) return;
        if (preview.contains(document.activeElement)) preview.scrollIntoView({ block: "nearest" });
        announce("Hold one bottle barcode in the preview. The camera scans on this device.");
        detect(scan);
      } catch (error) {
        const message = error.name === "NotAllowedError" ? "Camera access was denied." :
          error.name === "NotFoundError" ? "No camera is available." : "The camera could not start.";
        fail(scan, message);
      }
    }

    function cancelScan() {
      const scan = stop("Camera stopped.");
      if (!scan) return;
      if (!scan.button.disabled) scan.button.focus();
      else if (!scan.field.matches(":disabled")) focusField(scan.field);
    }
    cancel.addEventListener("click", cancelScan, options);
    preview.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        cancelScan();
      }
    }, options);
    document.addEventListener("show.bs.modal", () => stop(), options);
    document.addEventListener("hide.bs.modal", (event) => {
      if (event.target.contains(root)) stop();
    }, options);
    document.addEventListener("htmx:beforeCleanupElement", (event) => {
      if (event.detail.elt.contains(owner)) destroy();
    }, options);
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) stop("Camera stopped.");
    }, options);
    window.addEventListener("pagehide", () => stop(), options);

    function showStart() {
      if (ready || lifetime.signal.aborted) return;
      ready = true;
      onReady();
    }

    if (supportsNative) {
      // Give native detection the first chance without waiting indefinitely
      // for a platform capability check if the bundled reader is available.
      if (fallback) probeTimer = setTimeout(showStart, 1000);
      Promise.resolve().then(async () => {
        if ((await Detector.getSupportedFormats()).includes(BOTTLE_BARCODE_FORMAT)) {
          nativeDetector = new Detector({ formats: [BOTTLE_BARCODE_FORMAT] });
        }
      }).catch(() => {}).finally(() => {
        clearTimeout(probeTimer);
        if (nativeDetector || fallback) showStart();
      });
    } else {
      queueMicrotask(showStart);
    }

    return { start, stop, destroy, announce, scanning: (button) => session?.button === button };
  }

  window.vrBottleCamera = createCamera;
})();
