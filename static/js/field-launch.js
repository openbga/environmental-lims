// Register the public launch shell while the sampler is connected to the laboratory.
(function () {
  "use strict";

  const script = document.currentScript;
  const workers = navigator.serviceWorker;
  if (!workers || !window.MessageChannel) {
    window.vrFieldLaunchReady = Promise.resolve(false);
    return;
  }

  const channel = new MessageChannel();
  let timer;
  const reply = new Promise((resolve) => {
    timer = setTimeout(() => resolve(false), 10000);
    channel.port1.onmessage = (event) => resolve(event.data === true);
  });

  function activated(worker) {
    if (!worker) return Promise.resolve(false);
    return new Promise((resolve) => {
      function check() {
        if (worker.state === "activated" || worker.state === "redundant") {
          worker.removeEventListener("statechange", check);
          resolve(worker.state === "activated");
        }
      }
      worker.addEventListener("statechange", check);
      check();
    });
  }

  const prepare = (async () => {
    const registration = await workers.register(script.dataset.workerUrl, {
      scope: script.dataset.launchUrl, updateViaCache: "none",
    });
    if (registration.active && !registration.installing && !registration.waiting) {
      await registration.update();
    }
    const next = registration.installing || registration.waiting;
    // An older active worker can still reopen its own prepared work. Until it yields
    // this scope, don't promise that its shell can read newly prepared forms.
    if (registration.active && next) return false;
    const worker = next || registration.active;
    if (!await activated(worker) || registration.active !== worker ||
        registration.installing || registration.waiting) return false;
    worker.postMessage("prepare-field-launch", [channel.port2]);
    return reply;
  })();
  window.vrFieldLaunchReady = Promise.race([prepare, reply]).catch(() => false).finally(() => {
    clearTimeout(timer);
    channel.port1.close();
  });
})();
