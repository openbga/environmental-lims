"use strict";

const config = {{ config|safe }};
const launchUrl = new URL(config.launch, self.location.origin).href;
const shellUrl = new URL(config.shell, self.location.origin).href;
const assetUrls = new Set(config.assets.map((url) => new URL(url, self.location.origin).href));
const cachePrefix = `openbga-field-work:${config.launch}:`;
const cacheName = cachePrefix + config.version;
const resourceUrls = [...assetUrls, shellUrl];
const contentTypes = {
  css: ["text/css"],
  js: ["text/javascript", "application/javascript"],
  svg: ["image/svg+xml"],
  woff2: ["font/woff2"],
};
let preparing;

async function fetchPublicResource(url) {
  const response = await fetch(url, {
    mode: "same-origin", credentials: "omit", redirect: "error", cache: "reload",
  });
  const type = response.headers.get("Content-Type")?.split(";", 1)[0];
  const extension = new URL(url).pathname.split(".").pop();
  const expected = url === shellUrl
    ? type === "text/html" && response.headers.get(config.shellHeader) === config.shellDigest
    : contentTypes[extension]?.includes(type);
  if (response.status !== 200 || response.url !== url || !expected) {
    throw new Error("Field work received an unexpected offline resource.");
  }
  return response;
}

async function preparePublicResources() {
  const cache = await caches.open(cacheName);
  const existing = await Promise.all(resourceUrls.map((url) => cache.match(url)));
  if (existing.every(Boolean)) return;

  const responses = await Promise.all(resourceUrls.map(fetchPublicResource));
  await Promise.all([...assetUrls].map((url, index) => cache.put(url, responses[index])));
  // Write the launch document last so an interrupted install cannot offer a partial shell.
  await cache.put(shellUrl, responses[responses.length - 1]);
}

function prepare() {
  if (!preparing) {
    preparing = preparePublicResources().finally(() => { preparing = undefined; });
  }
  return preparing;
}

self.addEventListener("install", (event) => {
  event.waitUntil(prepare());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    const names = await caches.keys();
    await Promise.all(names.filter((name) => name.startsWith(cachePrefix) && name !== cacheName)
      .map((name) => caches.delete(name)));
    await self.clients.claim();
  })());
});

self.addEventListener("message", (event) => {
  const port = event.ports[0];
  if (event.data !== "prepare-field-launch" || !port) return;
  event.waitUntil(prepare().then(() => port.postMessage(true), () => port.postMessage(false)));
});

async function launch(request) {
  try {
    return await fetch(request);
  } catch {
    // A redirect, login, denial, or server error is an HTTP response and reaches the browser.
    const offline = await caches.match(shellUrl, { cacheName });
    return offline || Response.error();
  }
}

async function publicAsset(request) {
  const cached = await caches.match(request, { cacheName }).catch(() => undefined);
  return cached || fetch(request);
}

self.addEventListener("fetch", (event) => {
  const { request } = event;
  if (request.method !== "GET") return;
  if (request.mode === "navigate") {
    if (request.url === launchUrl && request.destination === "document") {
      event.respondWith(launch(request));
    }
  } else if (assetUrls.has(request.url)) {
    event.respondWith(publicAsset(request));
  }
});
