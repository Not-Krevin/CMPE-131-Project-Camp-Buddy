/* Camp Buddy offline shell. All files are hosted by the local Python server. */
"use strict";

const SHELL_CACHE = "campbuddy-shell-v2";
const PRIVATE_CACHE_PREFIX = "campbuddy-private-v2-";
const LEGACY_CACHES = new Set([
  "campbuddy-shell-v1",
  "campbuddy-usgs-tiles-v1", // The old shared tile cache was not user-scoped.
]);
const SHELL_ASSETS = [
  "/",
  "/index.html",
  "/styles.css",
  "/app.js",
  "/map.js",
  "/vendor/leaflet/leaflet.js",
  "/vendor/leaflet/leaflet.css",
  "/vendor/leaflet/images/marker-icon.png",
  "/vendor/leaflet/images/marker-icon-2x.png",
  "/vendor/leaflet/images/marker-shadow.png",
];
const SHELL_PATHS = new Set(SHELL_ASSETS);

self.addEventListener("install", (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(SHELL_CACHE);
    // Installation succeeds only after all shell and Leaflet assets are cached.
    await cache.addAll(SHELL_ASSETS);
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    const names = await caches.keys();
    await Promise.all(names.filter((name) =>
      LEGACY_CACHES.has(name) ||
      (name.startsWith("campbuddy-shell-") && name !== SHELL_CACHE) ||
      (name.startsWith("campbuddy-private-") &&
       !name.startsWith(PRIVATE_CACHE_PREFIX))
    ).map((name) => caches.delete(name)));
    await self.clients.claim();
  })());
});

function isTripDataPath(path) {
  return path === "/api/trips" ||
    /^\/api\/trips\/[1-9][0-9]*(?:\/(?:gear|pins))?$/.test(path);
}

function bearerToken(request) {
  const match = /^Bearer ([A-Za-z0-9_-]{1,256})$/.exec(
    request.headers.get("Authorization") || ""
  );
  return match ? match[1] : null;
}

async function privateCacheFor(token) {
  // Never put a bearer token or personal data in a shared cache name.
  const digest = await crypto.subtle.digest(
    "SHA-256", new TextEncoder().encode(token)
  );
  const hash = Array.from(new Uint8Array(digest), (byte) =>
    byte.toString(16).padStart(2, "0")
  ).join("");
  return PRIVATE_CACHE_PREFIX + hash;
}

async function networkFirstShell(request) {
  try {
    const response = await fetch(request);
    if (response.ok && response.type === "basic") {
      try {
        const cache = await caches.open(SHELL_CACHE);
        await cache.put(request, response.clone());
      } catch (error) {
        // A full cache must not turn an otherwise valid page load into a failure.
        console.warn("Camp Buddy could not refresh its offline shell:", error);
      }
    }
    return response;
  } catch (error) {
    const cache = await caches.open(SHELL_CACHE);
    const cached = await cache.match(request);
    if (cached) return cached;
    if (request.mode === "navigate") {
      const index = await cache.match("/index.html");
      if (index) return index;
    }
    throw error;
  }
}

async function networkFirstPrivate(request, token) {
  const name = await privateCacheFor(token);
  try {
    const response = await fetch(request);
    if (response.ok &&
        (response.headers.get("Content-Type") || "").includes("application/json")) {
      try {
        const cache = await caches.open(name);
        // The cache name carries a token digest; the stored request key must
        // contain only the URL so the bearer itself is never saved there.
        await cache.put(request.url, response.clone());
      } catch (error) {
        console.warn("Camp Buddy could not cache trip data:", error);
      }
    }
    return response;
  } catch (error) {
    const cached = await (await caches.open(name)).match(request.url);
    if (cached) return cached;
    throw error;
  }
}

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") return;
  const url = new URL(event.request.url);
  if (url.origin !== self.location.origin) return;

  // map.js owns its user-, trip-, and area-scoped tile caches. A global tile
  // cache here could expose another account's downloaded area after a switch.
  if (url.pathname.startsWith("/api/map/tile/")) return;

  if (isTripDataPath(url.pathname)) {
    const token = bearerToken(event.request);
    if (token) event.respondWith(networkFirstPrivate(event.request, token));
    return;
  }

  if (url.pathname.startsWith("/api/")) return;

  if (SHELL_PATHS.has(url.pathname) || event.request.mode === "navigate") {
    event.respondWith(networkFirstShell(event.request));
  }
});

self.addEventListener("message", (event) => {
  if (!event.data) return;
  if (event.data.type === "CAMPBUDDY_SHELL_STATUS") {
    event.waitUntil((async () => {
      let ready = false;
      try {
        const cache = await caches.open(SHELL_CACHE);
        const entries = await Promise.all(SHELL_ASSETS.map((url) => cache.match(url)));
        ready = entries.every(Boolean);
      } catch (error) {
        console.warn("Camp Buddy could not verify its offline shell:", error);
      }
      if (event.ports && event.ports[0]) {
        event.ports[0].postMessage({ type: "CAMPBUDDY_SHELL_STATUS", version: 2, ready });
      }
    })());
    return;
  }
  if (event.data.type !== "CAMPBUDDY_CLEAR_PRIVATE_CACHES") return;
  event.waitUntil((async () => {
    const name = event.data.token ? await privateCacheFor(event.data.token) : null;
    const names = await caches.keys();
    await Promise.all(names.filter((entry) =>
      entry.startsWith(PRIVATE_CACHE_PREFIX) && (!name || entry === name)
    ).map((entry) => caches.delete(entry)));
    if (event.ports && event.ports[0]) {
      event.ports[0].postMessage({ type: "CAMPBUDDY_CACHES_CLEARED" });
    }
  })());
});
