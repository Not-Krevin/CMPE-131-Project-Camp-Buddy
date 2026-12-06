/* Camp Buddy map: USGS tiles, shared pins, and account-scoped offline areas. */
window.CampBuddyMap = (function () {
  "use strict";

  const TILE_PREFIX = "campbuddy-usgs-u";
  const LEGACY_TILE_CACHE = "campbuddy-usgs-tiles-v1";
  const AREA_KEY_PREFIX = "campbuddy_offline_areas_u";
  const REMOVED_KEY_PREFIX = "campbuddy_removed_offline_areas_u";
  const MAX_LAT = 85.05112878;
  const MAX_TILES = 260;
  const MIN_ZOOM = 4;
  const MAX_ZOOM = 16;
  const PRESET_BOUNDS = {
    "yosemite-valley": {
      name: "Yosemite Valley Core", south: 37.715, west: -119.625,
      north: 37.765, east: -119.535,
    },
    "half-dome": {
      name: "Half Dome Backcountry", south: 37.72, west: -119.575,
      north: 37.77, east: -119.495,
    },
  };
  const EMPTY_TILE = "data:image/svg+xml;charset=utf-8," + encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256" viewBox="0 0 256 256">' +
    '<rect width="256" height="256" fill="#edf2ee"/>' +
    '<path d="M0 64h256M0 128h256M0 192h256M64 0v256M128 0v256M192 0v256" stroke="#d8e3dc"/>' +
    '<text x="128" y="122" text-anchor="middle" fill="#345443" font-family="sans-serif" font-size="12">Map Area Not Downloaded</text>' +
    '<text x="128" y="142" text-anchor="middle" fill="#51705c" font-family="sans-serif" font-size="11">for Offline Use</text></svg>'
  );

  let map = null;
  let tileLayer = null;
  let pinGroup = null;
  let campsiteGroup = null;
  let boxesGroup = null;
  let previewBox = null;
  let currentTrip = null;
  let currentUserId = null;
  let activeDownload = null;
  let integrityVersion = 0;
  let badgeVersion = 0;
  const verifiedCaches = new Set();

  function byId(id) { return document.getElementById(id); }
  function app() { return window.CampBuddyApp || {}; }
  function isOffline() {
    return navigator.onLine === false || Boolean(app().isOffline && app().isOffline());
  }
  function userId() {
    const u = app().getCurrentUser && app().getCurrentUser();
    const value = u && (u.id || u.profileId);
    return Number.isSafeInteger(Number(value)) && Number(value) > 0 ? Number(value) : null;
  }
  function sameContext(uid, tripId) {
    return currentUserId === uid && currentTrip && currentTrip.id === tripId;
  }
  function safeText(value) {
    return String(value == null ? "" : value).replace(/&/g, "&amp;")
      .replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  function setAlert(message, kind) {
    const el = byId("mapAlertBox");
    if (!el) return;
    el.textContent = message || "";
    el.className = message ? "alert alert-" + (kind || "error") : "alert hidden";
    el.setAttribute("role", kind === "error" && message ? "alert" : "status");
  }
  function areaKey(uid, tripId) { return AREA_KEY_PREFIX + uid + "_t" + tripId; }
  function removedKey(uid, tripId) { return REMOVED_KEY_PREFIX + uid + "_t" + tripId; }
  function cachePrefix(uid, tripId) { return TILE_PREFIX + uid + "-t" + tripId + "-a"; }
  function newCacheName(uid, tripId, areaId) {
    return cachePrefix(uid, tripId) + areaId + "-n" + Date.now() + "-" +
      Math.random().toString(36).slice(2, 10) + "-v2";
  }
  function validBounds(b) {
    return b && [b.south, b.west, b.north, b.east].every(Number.isFinite) &&
      b.south >= -MAX_LAT && b.north <= MAX_LAT && b.south < b.north &&
      b.west >= -180 && b.east <= 180 && b.west < b.east;
  }
  function validZoom(minZoom, maxZoom) {
    return Number.isInteger(minZoom) && Number.isInteger(maxZoom) &&
      minZoom >= MIN_ZOOM && maxZoom <= MAX_ZOOM && minZoom <= maxZoom;
  }
  function validArea(area, uid, tripId) {
    return area && typeof area.id === "string" && /^[A-Za-z0-9_-]{1,80}$/.test(area.id) &&
      validBounds(area.bounds) && validZoom(area.minZoom, area.maxZoom) &&
      typeof area.name === "string" && area.name.length <= 160 &&
      (!area.cacheName || (typeof area.cacheName === "string" &&
        area.cacheName.startsWith(cachePrefix(uid, tripId) + area.id + "-n")));
  }
  function readArray(key) {
    try {
      const value = JSON.parse(localStorage.getItem(key) || "[]");
      return Array.isArray(value) ? value : [];
    } catch (_) { return []; }
  }
  function writeArray(key, value) {
    try { localStorage.setItem(key, JSON.stringify(value)); return true; }
    catch (err) { console.warn("Offline map metadata could not be saved:", err); return false; }
  }
  function localAreas(uid, tripId) {
    return readArray(areaKey(uid, tripId)).filter(a => validArea(a, uid, tripId));
  }
  function storedAreas() {
    if (!currentTrip || !currentUserId) return [];
    const uid = currentUserId;
    const tripId = currentTrip.id;
    const removed = new Set(readArray(removedKey(uid, tripId)));
    const merged = new Map();
    for (const raw of currentTrip.offlineAreas || []) {
      if (!validArea(raw, uid, tripId) || removed.has(raw.id)) continue;
      // Server metadata is useful for Retry, but its tiles may live on another device.
      merged.set(raw.id, { ...raw, cacheName: null, status: "Incomplete / Failed" });
    }
    for (const area of localAreas(uid, tripId)) {
      if (!removed.has(area.id)) merged.set(area.id, area);
    }
    return Array.from(merged.values());
  }
  function availableAreas() {
    return storedAreas().filter(a => a.status === "Available Offline" &&
      a.cacheName && verifiedCaches.has(a.cacheName));
  }
  function persistArea(uid, tripId, area) {
    const current = localAreas(uid, tripId).filter(a => a.id !== area.id);
    current.unshift(area);
    if (!writeArray(areaKey(uid, tripId), current)) {
      throw new Error("Browser storage is full. Offline map metadata could not be saved.");
    }
  }
  function tileX(lon, zoom) { return (lon + 180) / 360 * (2 ** zoom); }
  function tileY(lat, zoom) {
    const rad = Math.max(-MAX_LAT, Math.min(MAX_LAT, lat)) * Math.PI / 180;
    return (1 - Math.asinh(Math.tan(rad)) / Math.PI) / 2 * (2 ** zoom);
  }
  function tileRange(bounds, z) {
    const limit = 2 ** z - 1;
    const clamp = n => Math.max(0, Math.min(limit, n));
    // Floating-point round trips at Web Mercator tile seams can miss by a few ULPs.
    const epsilon = 1e-9;
    // East and south edges on tile boundaries have zero area in the next tile.
    return {
      xMin: clamp(Math.floor(tileX(bounds.west, z) + epsilon)),
      xMax: clamp(Math.ceil(tileX(bounds.east, z) - epsilon) - 1),
      yMin: clamp(Math.floor(tileY(bounds.north, z) + epsilon)),
      yMax: clamp(Math.ceil(tileY(bounds.south, z) - epsilon) - 1),
    };
  }
  function tileUrl(z, y, x) { return `/api/map/tile/${z}/${y}/${x}`; }
  function tilesForBounds(bounds, minZoom, maxZoom, maxCount = MAX_TILES + 1) {
    if (!validBounds(bounds) || !validZoom(minZoom, maxZoom)) return [];
    const tiles = [];
    for (let z = minZoom; z <= maxZoom; z++) {
      const range = tileRange(bounds, z);
      for (let y = range.yMin; y <= range.yMax; y++) {
        for (let x = range.xMin; x <= range.xMax; x++) {
          tiles.push({ z, y, x, url: tileUrl(z, y, x) });
          if (tiles.length >= maxCount) return tiles;
        }
      }
    }
    return tiles;
  }
  function tileInArea(coords, area) {
    if (coords.z < area.minZoom || coords.z > area.maxZoom) return false;
    const r = tileRange(area.bounds, coords.z);
    return coords.x >= r.xMin && coords.x <= r.xMax &&
      coords.y >= r.yMin && coords.y <= r.yMax;
  }
  async function findCachedTile(coords) {
    if (!("caches" in window)) return null;
    const url = tileUrl(coords.z, coords.y, coords.x);
    for (const area of availableAreas()) {
      if (!tileInArea(coords, area)) continue;
      try {
        const cache = await caches.open(area.cacheName);
        const response = await cache.match(url);
        if (response && response.ok) return response;
      } catch (err) { console.warn("Offline tile read failed:", err); }
    }
    return null;
  }
  function placeholder(tile, done) {
    tile.onload = () => done(null, tile);
    tile.onerror = () => done(null, tile);
    tile.src = EMPTY_TILE;
  }
  function createTileLayer() {
    const Layer = L.TileLayer.extend({
      createTile: function (coords, done) {
        const tile = document.createElement("img");
        tile.alt = "";
        tile.setAttribute("role", "presentation");
        const n = 2 ** coords.z;
        if (coords.y < 0 || coords.y >= n || coords.z < MIN_ZOOM || coords.z > MAX_ZOOM) {
          placeholder(tile, done); return tile;
        }
        const normalized = { z: coords.z, y: coords.y, x: ((coords.x % n) + n) % n };
        const offline = isOffline();
        const uid = currentUserId;
        const tripId = currentTrip && currentTrip.id;
        (async () => {
          try {
            const cached = await findCachedTile(normalized);
            if (uid !== currentUserId || !currentTrip || tripId !== currentTrip.id) {
              placeholder(tile, done); return;
            }
            if (cached) {
              const objectUrl = URL.createObjectURL(await cached.blob());
              tile.onload = () => { URL.revokeObjectURL(objectUrl); done(null, tile); };
              tile.onerror = () => { URL.revokeObjectURL(objectUrl); placeholder(tile, done); };
              tile.src = objectUrl;
            } else if (offline) {
              placeholder(tile, done);
            } else {
              tile.onload = () => done(null, tile);
              tile.onerror = () => placeholder(tile, done);
              tile.src = tileUrl(normalized.z, normalized.y, normalized.x);
            }
          } catch (err) {
            console.warn("Map tile load failed:", err);
            if (offline) placeholder(tile, done);
            else {
              tile.onload = () => done(null, tile);
              tile.onerror = () => placeholder(tile, done);
              tile.src = tileUrl(normalized.z, normalized.y, normalized.x);
            }
          }
        })();
        return tile;
      },
    });
    return new Layer("", {
      minZoom: MIN_ZOOM, maxZoom: MAX_ZOOM,
      attribution: 'USGS The National Map (USGSTopo)',
    });
  }
  function centerReadout() {
    const el = byId("mapCenterReadout");
    if (!el || !map) return;
    const c = map.getCenter();
    el.textContent = `Center: ${c.lat.toFixed(4)}, ${c.lng.toFixed(4)} | Zoom: ${map.getZoom()}`;
  }
  function selectedBounds() {
    const selected = byId("offlinePresetSelect");
    const preset = selected && selected.value;
    if (PRESET_BOUNDS[preset]) return { ...PRESET_BOUNDS[preset] };
    if (!map) return { ...PRESET_BOUNDS["yosemite-valley"] };
    const b = map.getBounds();
    return {
      south: Number(b.getSouth().toFixed(6)),
      west: Number(b.getWest().toFixed(6)),
      north: Number(b.getNorth().toFixed(6)),
      east: Number(b.getEast().toFixed(6)),
    };
  }
  function chosenZooms() {
    return [Number(byId("offlineMinZoom")?.value), Number(byId("offlineMaxZoom")?.value)];
  }
  function updateEstimate() {
    const box = byId("offlineEstimateBox");
    if (!box) return;
    const [minZoom, maxZoom] = chosenZooms();
    const bounds = selectedBounds();
    const button = byId("btnDownloadOffline");
    if (!validBounds(bounds) || !validZoom(minZoom, maxZoom)) {
      box.textContent = "Choose valid bounds and zoom levels (4–16). Select a preset if the viewport crosses the date line.";
      if (button) button.disabled = true;
      return;
    }
    const tiles = tilesForBounds(bounds, minZoom, maxZoom);
    if (tiles.length > MAX_TILES) {
      box.textContent = `More than ${MAX_TILES} tiles selected. Zoom in or lower Max Zoom.`;
      if (button) button.disabled = true;
      return;
    }
    box.textContent = `Estimated tiles: ${tiles.length} (zoom ${minZoom}–${maxZoom}) | Approx size: ${(tiles.length * 28 / 1024).toFixed(2)} MB`;
    if (button) button.disabled = Boolean(activeDownload) || isOffline();
  }
  function previewSelectedBounds() {
    if (!map) return;
    const bounds = selectedBounds();
    if (!validBounds(bounds)) {
      setAlert("Choose a map view within -180° to 180° or select a preset.", "error");
      return;
    }
    if (previewBox) map.removeLayer(previewBox);
    previewBox = L.rectangle([[bounds.south, bounds.west], [bounds.north, bounds.east]],
      { color: "#a35722", weight: 2, dashArray: "6 4", fillOpacity: 0.08 }).addTo(map);
    map.fitBounds(previewBox.getBounds(), { padding: [20, 20] });
    updateEstimate();
  }
  function renderBoxes() {
    if (!boxesGroup) return;
    boxesGroup.clearLayers();
    for (const area of availableAreas()) {
      L.rectangle([[area.bounds.south, area.bounds.west],
        [area.bounds.north, area.bounds.east]], {
        color: "#067647", weight: 2.5, dashArray: "6 4",
        fillColor: "#216144", fillOpacity: 0.08,
    }).bindTooltip("Cached Offline: " + safeText(area.name), { sticky: true }).addTo(boxesGroup);
    }
  }
  function drawAreasList() {
    const container = byId("offlineAreasList");
    if (!container) return;
    const areas = storedAreas();
    if (!areas.length) {
      container.innerHTML = '<div class="muted">No offline areas downloaded yet. Choose a preset and download one for the offline demo.</div>';
      return;
    }
    container.innerHTML = areas.map(area => {
      const ready = area.status === "Available Offline" && verifiedCaches.has(area.cacheName);
      const checking = area.status === "Available Offline" && !ready;
      const status = ready ? "Available Offline" : checking ? "Checking local tiles" : "Incomplete / Failed";
      const count = Number.isFinite(Number(area.tileCount)) ? Number(area.tileCount) : 0;
      const size = Number.isFinite(Number(area.sizeMb)) ? Number(area.sizeMb) : 0;
      return `<div class="area-item">
        <div class="row-between"><strong>${safeText(area.name)}</strong>
          <span class="pill ${ready ? "pill-ok" : checking ? "pill-info" : "pill-danger"}">${status}</span></div>
        <div class="muted" style="margin:4px 0">Zoom ${area.minZoom}–${area.maxZoom} &bull;
          ${count} tiles (${size.toFixed(2)} MB)</div>
        <div class="btn-row">
          <button type="button" class="btn btn-outline btn-xs" data-focus-area="${safeText(area.id)}">Focus</button>
          ${!ready ? `<button type="button" class="btn btn-primary btn-xs" data-retry-area="${safeText(area.id)}">Retry</button>` : ""}
          <button type="button" class="btn btn-ghost btn-xs" data-delete-area="${safeText(area.id)}">Remove</button>
        </div></div>`;
    }).join("");
    container.querySelectorAll("[data-focus-area]").forEach(btn => {
      btn.addEventListener("click", () => {
        const area = areas.find(a => a.id === btn.dataset.focusArea);
        if (area && map) map.fitBounds([[area.bounds.south, area.bounds.west],
          [area.bounds.north, area.bounds.east]], { padding: [24, 24] });
      });
    });
    container.querySelectorAll("[data-retry-area]").forEach(btn => {
      btn.addEventListener("click", () => {
        const area = areas.find(a => a.id === btn.dataset.retryArea);
        if (!area) return;
        if (byId("offlineAreaName")) byId("offlineAreaName").value = area.name;
        downloadOfflineArea(area.name, area.bounds, area.minZoom, area.maxZoom, area.id);
      });
    });
    container.querySelectorAll("[data-delete-area]").forEach(btn => {
      btn.addEventListener("click", () => removeArea(btn.dataset.deleteArea));
    });
  }
  async function removeArea(areaId) {
    if (!currentTrip || !currentUserId) return;
    const uid = currentUserId, tripId = currentTrip.id;
    const area = storedAreas().find(a => a.id === areaId);
    if (!area || !window.confirm(`Remove the offline map area "${area.name}" from this browser?`)) return;
    if (activeDownload && activeDownload.areaId === areaId) {
      activeDownload.reason = "removed";
      activeDownload.controller.abort();
    }
    const next = localAreas(uid, tripId).filter(a => a.id !== areaId);
    if (!writeArray(areaKey(uid, tripId), next)) {
      setAlert("Could not update offline map storage. Try again.", "error"); return;
    }
    const removed = new Set(readArray(removedKey(uid, tripId)));
    removed.add(areaId);
    writeArray(removedKey(uid, tripId), Array.from(removed));
    if (area.cacheName && "caches" in window) {
      try { await caches.delete(area.cacheName); }
      catch (err) { console.warn("Offline map cache removal failed:", err); }
      verifiedCaches.delete(area.cacheName);
    }
    await syncRemovedAreas(uid, tripId);
    drawAreasList(); renderBoxes(); updateBadges();
    if (tileLayer) tileLayer.redraw();
  }
  async function syncRemovedAreas(uid, tripId) {
    if (isOffline() || !app().apiFetch) return;
    const key = removedKey(uid, tripId);
    for (const id of readArray(key)) {
      try {
        await app().apiFetch(`/api/trips/${tripId}/offline-areas/${encodeURIComponent(id)}`,
          { method: "DELETE" });
        const left = readArray(key).filter(item => item !== id);
        writeArray(key, left);
        if (sameContext(uid, tripId)) {
          currentTrip.offlineAreas = (currentTrip.offlineAreas || []).filter(area => area.id !== id);
        }
      } catch (err) {
        if (!/not found/i.test(err.message || "")) break;
        writeArray(key, readArray(key).filter(item => item !== id));
        if (sameContext(uid, tripId)) {
          currentTrip.offlineAreas = (currentTrip.offlineAreas || []).filter(area => area.id !== id);
        }
      }
    }
  }
  async function refreshIntegrity() {
    if (!currentTrip || !currentUserId) return;
    const uid = currentUserId, tripId = currentTrip.id;
    const version = ++integrityVersion;
    if (!("caches" in window)) {
      verifiedCaches.clear(); drawAreasList(); renderBoxes(); updateBadges(); return;
    }
    let names;
    try { names = new Set(await caches.keys()); }
    catch (err) { console.warn("Could not inspect offline map cache:", err); return; }
    const areas = localAreas(uid, tripId);
    for (const area of areas) {
      if (version !== integrityVersion || !sameContext(uid, tripId)) return;
      if (area.status !== "Available Offline") continue;
      let complete = Boolean(area.cacheName && names.has(area.cacheName));
      const tiles = tilesForBounds(area.bounds, area.minZoom, area.maxZoom);
      if (!tiles.length || tiles.length > MAX_TILES || tiles.length !== area.tileCount) complete = false;
      if (complete) {
        try {
          const cache = await caches.open(area.cacheName);
          for (const tile of tiles) {
            if (!await cache.match(tile.url)) { complete = false; break; }
          }
        } catch (err) { complete = false; console.warn("Cached map is incomplete:", err); }
      }
      if (version !== integrityVersion || !sameContext(uid, tripId)) return;
      if (complete) verifiedCaches.add(area.cacheName);
      else {
        const staleCache = area.cacheName;
        verifiedCaches.delete(area.cacheName);
        area._originalCacheName = staleCache;
        area.status = "Incomplete / Failed";
        area.tileCount = 0;
        area.cacheName = null;
        try { if (names.has(staleCache)) await caches.delete(staleCache); }
        catch (_) { /* Best effort; stale cache can be cleaned on a future visit. */ }
      }
    }
    if (version !== integrityVersion || !sameContext(uid, tripId)) return;
    // Keep failed areas for Retry; no server metadata can claim a cache on this device.
    const latest = localAreas(uid, tripId);
    for (const checked of areas) {
      if (checked.status !== "Incomplete / Failed") continue;
      const index = latest.findIndex(a => a.id === checked.id && a.cacheName === checked._originalCacheName);
      if (index >= 0) {
        const { _originalCacheName, ...clean } = checked;
        latest[index] = clean;
      }
    }
    writeArray(areaKey(uid, tripId), latest);
    drawAreasList(); renderBoxes(); updateBadges();
    if (tileLayer) tileLayer.redraw();
    // Remove caches abandoned by a closed tab, while preserving recent downloads
    // that might still be in progress in another browser tab.
    const referenced = new Set(latest.map(a => a.cacheName).filter(Boolean));
    for (const name of names) {
      if (!name.startsWith(cachePrefix(uid, tripId)) || referenced.has(name)) continue;
      const match = /-n([0-9]{13})-/.exec(name);
      if (match && Date.now() - Number(match[1]) > 3600_000) {
        try { await caches.delete(name); } catch (_) { /* Browser may be low on storage. */ }
      }
    }
  }
  function updateBadges() {
    const main = byId("mapOfflineBadge");
    const coverage = byId("mapCoverageBadge");
    if (!main || !coverage || !currentTrip) return;
    const offline = isOffline();
    const ready = availableAreas();
    const shellReady = Boolean(app().isOfflineShellReady?.());
    const version = ++badgeVersion;
    if (!offline) {
      main.className = ready.length && shellReady ? "pill pill-ok" : "pill pill-neutral";
      main.textContent = ready.length
        ? shellReady ? "Offline Map Available (Cached)" : "Map tiles cached · preparing offline reload"
        : "Online Map Only (Not Cached)";
      coverage.classList.add("hidden");
      return;
    }
    main.className = "pill pill-warn";
    main.textContent = shellReady ? "Offline Mode Using Cached Map" : "Offline shell unavailable";
    coverage.className = "pill pill-danger";
    coverage.textContent = "Map Area Not Downloaded for Offline Use";
    if (!shellReady || !map || !ready.length) return;
    const zoom = map.getZoom();
    const b = map.getBounds();
    const visible = {
      south: b.getSouth(), west: b.getWest(), north: b.getNorth(), east: b.getEast(),
    };
    if (!validBounds(visible) || !validZoom(zoom, zoom)) return;
    const tiles = tilesForBounds(visible, zoom, zoom, MAX_TILES + 1);
    if (!tiles.length || tiles.length > MAX_TILES) return;
    Promise.all(tiles.map(findCachedTile)).then(responses => {
      if (version !== badgeVersion || !isOffline()) return;
      if (responses.every(Boolean)) {
        coverage.className = "pill pill-ok";
        coverage.textContent = "Viewing Cached Area";
      }
    }).catch(() => {});
  }
  async function syncMetadata(tripId, area) {
    if (isOffline() || !app().apiFetch) return false;
    try {
      await app().apiFetch(`/api/trips/${tripId}/offline-areas`, {
        method: "POST", body: JSON.stringify({
          id: area.id, name: area.name, bounds: area.bounds,
          minZoom: area.minZoom, maxZoom: area.maxZoom,
          tileCount: area.tileCount, sizeMb: area.sizeMb, status: area.status,
        }),
      });
      return true;
    } catch (err) { console.warn("Could not sync offline area metadata:", err); return false; }
  }
  function toggleDownloadButtons(busy) {
    if (byId("btnCancelDownload")) byId("btnCancelDownload").disabled = !busy;
    if (byId("btnSimulateDrop")) byId("btnSimulateDrop").disabled = !busy;
    updateEstimate();
  }
  async function downloadOfflineArea(areaName, bounds, minZoom, maxZoom, existingId) {
    if (!currentTrip || !currentUserId) return;
    if (activeDownload) { setAlert("A map download is already running.", "error"); return; }
    const uid = currentUserId, tripId = currentTrip.id;
    const name = String(areaName || "Selected Map Area").trim();
    if (!name || name.length > 160 || !validBounds(bounds) || !validZoom(minZoom, maxZoom)) {
      setAlert("Choose a valid area name, map bounds, and zoom levels (4–16).", "error"); return;
    }
    const tiles = tilesForBounds(bounds, minZoom, maxZoom);
    if (!tiles.length || tiles.length > MAX_TILES) {
      setAlert(`Select between 1 and ${MAX_TILES} map tiles by zooming in or lowering Max Zoom.`, "error"); return;
    }
    const id = existingId || "area_" + Date.now().toString(36) + "_" + Math.random().toString(36).slice(2, 9);
    const cacheName = newCacheName(uid, tripId, id);
    const controller = new AbortController();
    const operation = { controller, reason: "", areaId: id, uid, tripId, cacheName };
    activeDownload = operation;
    ++integrityVersion;
    const wrap = byId("downloadProgressWrap");
    const bar = byId("downloadProgressBar");
    const pct = byId("downloadProgressPct");
    const label = byId("downloadProgressLabel");
    if (wrap) wrap.classList.remove("hidden");
    if (bar) bar.style.width = "0%";
    if (pct) pct.textContent = "0%";
    if (label) label.textContent = `Downloading "${name}" (0 / ${tiles.length} tiles)...`;
    toggleDownloadButtons(true);
    setAlert("", "error");
    const old = localAreas(uid, tripId).find(a => a.id === id);
    const failed = {
      id, tripId, name, bounds, minZoom, maxZoom,
      tileCount: 0, sizeMb: 0, cacheName: null,
      status: "Incomplete / Failed", updatedAt: new Date().toISOString(),
    };
    const onlineAtStart = !isOffline();
    const offlineEvent = () => { operation.reason = "network"; controller.abort(); };
    window.addEventListener("offline", offlineEvent);
    let totalBytes = 0;
    try {
      persistArea(uid, tripId, failed);
      drawAreasList();
      if (!onlineAtStart || isOffline()) throw new Error("Network offline");
      if (!("caches" in window)) throw new Error("This browser does not support offline map storage.");
      const cache = await caches.open(cacheName);
      for (let index = 0; index < tiles.length; index++) {
        if (controller.signal.aborted || isOffline() || !sameContext(uid, tripId)) {
          throw new Error("Network offline");
        }
        const tile = tiles[index];
        const response = await fetch(tile.url, { signal: controller.signal, cache: "no-store" });
        if (!response.ok || !/^image\/(jpeg|png|webp)/i.test(response.headers.get("Content-Type") || "")) {
          throw new Error(`Tile server returned ${response.status}.`);
        }
        const blob = await response.blob();
        if (!blob.size || blob.size > 1024 * 1024) throw new Error("Tile response exceeds the size limit.");
        totalBytes += blob.size;
        await cache.put(tile.url, new Response(blob, {
          status: 200, headers: { "Content-Type": response.headers.get("Content-Type") || "image/png" },
        }));
        const percent = Math.round((index + 1) * 100 / tiles.length);
        if (bar) bar.style.width = percent + "%";
        if (pct) pct.textContent = percent + "%";
        if (label) label.textContent = `Downloading "${name}" (${index + 1} / ${tiles.length} tiles)...`;
      }
      if (controller.signal.aborted || isOffline() || !sameContext(uid, tripId)) {
        throw new Error("Network offline");
      }
      const complete = { ...failed, tileCount: tiles.length,
        sizeMb: Number((totalBytes / 1048576).toFixed(2)), cacheName,
        status: "Available Offline", updatedAt: new Date().toISOString() };
      ++integrityVersion;
      persistArea(uid, tripId, complete);
      verifiedCaches.add(cacheName);
      if (old && old.cacheName && old.cacheName !== cacheName) {
        verifiedCaches.delete(old.cacheName);
        try { await caches.delete(old.cacheName); } catch (_) { /* No cross-area cache deletion. */ }
      }
      if (sameContext(uid, tripId)) {
        await syncMetadata(tripId, complete);
        setAlert(`Offline map download complete for "${name}" (${tiles.length} tiles cached).`, "success");
      }
    } catch (err) {
      try { if ("caches" in window) await caches.delete(cacheName); } catch (_) { /* Best effort. */ }
      verifiedCaches.delete(cacheName);
      if (sameContext(uid, tripId) && operation.reason !== "removed") {
        try { persistArea(uid, tripId, failed); } catch (_) { /* Alert remains visible. */ }
        if (!isOffline()) await syncMetadata(tripId, failed);
        const interrupted = operation.reason === "network" || isOffline() ||
          (err && err.name === "AbortError" && operation.reason !== "cancel") ||
          (err && err.name === "TypeError" && /fetch|network|load/i.test(err.message || ""));
        const explanation = interrupted ? "Download interrupted network connection lost" :
          operation.reason === "cancel" ? "Download cancelled" :
          /quota|storage/i.test(String(err && (err.name + " " + err.message))) ? "Browser storage is full" :
          `Map download failed: ${err && err.message ? err.message : "unknown error"}`;
        setAlert(`${explanation}. "${name}" marked Incomplete / Failed; partial cache cleaned up.`, "error");
      }
    } finally {
      window.removeEventListener("offline", offlineEvent);
      if (activeDownload === operation) activeDownload = null;
      if (operation.reason === "removed" && sameContext(uid, tripId)) {
        await syncRemovedAreas(uid, tripId);
      }
      toggleDownloadButtons(false);
      if (wrap) setTimeout(() => { if (!activeDownload) wrap.classList.add("hidden"); }, 1200);
      if (sameContext(uid, tripId)) {
        drawAreasList(); renderBoxes(); updateBadges();
        if (tileLayer) tileLayer.redraw();
      }
    }
  }
  function drawPins(pins, campsite) {
    if (!pinGroup || !campsiteGroup) return;
    pinGroup.clearLayers(); campsiteGroup.clearLayers();
    if (campsite) {
      const lat = Number(campsite.latitude), lng = Number(campsite.longitude);
      if (Number.isFinite(lat) && Number.isFinite(lng)) {
        L.circleMarker([lat, lng], { radius: 9, color: "#143325", fillColor: "#c86a28",
          fillOpacity: 0.92, weight: 2 }).bindPopup(
          `<strong>Attached Campsite: ${safeText(campsite.name)}</strong><br>` +
          `${safeText(campsite.location)}<br>Coords: ${lat.toFixed(4)}, ${lng.toFixed(4)}<br>` +
          `Amenities: ${safeText((campsite.amenities || []).join(", "))}`
        ).addTo(campsiteGroup);
      }
    }
    for (const pin of pins || []) {
      const lat = Number(pin.latitude), lng = Number(pin.longitude);
      if (!Number.isFinite(lat) || !Number.isFinite(lng)) continue;
      L.marker([lat, lng]).bindPopup(
        `<strong>${safeText(pin.title)}</strong> (${safeText(pin.pointType)})<br>` +
        `Coords: ${lat.toFixed(4)}, ${lng.toFixed(4)}<br>` +
        (pin.notes ? `Note: ${safeText(pin.notes)}<br>` : "") +
        `<span class="muted">Shared by ${safeText(pin.createdByName)}</span>`
      ).addTo(pinGroup);
    }
    const list = byId("pinsList");
    if (!list) return;
    if (!(pins || []).length) {
      list.innerHTML = '<div class="muted">No shared map pins yet. Click the map or fill the form above to add one.</div>';
      return;
    }
    const uid = currentUserId;
    list.innerHTML = pins.map(pin => {
      const mayDelete = uid === Number(pin.createdById) || currentTrip.isLeader;
      const lat = Number(pin.latitude), lng = Number(pin.longitude);
      return `<div class="pin-item"><div class="row-between"><strong>${safeText(pin.title)}</strong>
        <span class="pill pill-info">${safeText(pin.pointType)}</span></div>
        <div class="muted" style="margin:3px 0">${Number.isFinite(lat) ? lat.toFixed(4) : "?"},
          ${Number.isFinite(lng) ? lng.toFixed(4) : "?"} &bull; By ${safeText(pin.createdByName)}</div>
        ${pin.notes ? `<div style="margin-bottom:6px">${safeText(pin.notes)}</div>` : ""}
        <div class="btn-row"><button type="button" class="btn btn-outline btn-xs" data-pan-pin="${Number(pin.id)}">Pan To</button>
          ${mayDelete ? `<button type="button" class="btn btn-ghost btn-xs" data-del-pin="${Number(pin.id)}">Delete</button>` : ""}</div></div>`;
    }).join("");
    list.querySelectorAll("[data-pan-pin]").forEach(btn => {
      btn.addEventListener("click", () => {
        const p = pins.find(item => Number(item.id) === Number(btn.dataset.panPin));
        if (p && map) map.setView([p.latitude, p.longitude], 14);
      });
    });
    list.querySelectorAll("[data-del-pin]").forEach(btn => {
      btn.addEventListener("click", async () => {
        const id = Number(btn.dataset.delPin);
        if (!window.confirm("Delete this shared map pin?")) return;
        btn.disabled = true;
        try {
          await app().apiFetch(`/api/pins/${id}`, { method: "DELETE" });
          await app().reloadCurrentTrip();
        } catch (err) { setAlert(err.message || "Could not remove pin.", "error"); btn.disabled = false; }
      });
    });
  }
  function ensureMap(lat, lng, resetView) {
    if (typeof L === "undefined") {
      setAlert("The local map library did not load. Reload Camp Buddy while online once to cache the app shell.", "error");
      return false;
    }
    L.Icon.Default.imagePath = "/vendor/leaflet/images/";
    if (!map) {
      map = L.map("leafletMap", { center: [lat, lng], zoom: 12, minZoom: MIN_ZOOM, maxZoom: MAX_ZOOM });
      tileLayer = createTileLayer().addTo(map);
      boxesGroup = L.layerGroup().addTo(map);
      campsiteGroup = L.layerGroup().addTo(map);
      pinGroup = L.layerGroup().addTo(map);
      map.on("click", event => {
        if (byId("pinLat")) byId("pinLat").value = event.latlng.lat.toFixed(4);
        if (byId("pinLng")) byId("pinLng").value = event.latlng.lng.toFixed(4);
      });
      map.on("moveend zoomend", () => { centerReadout(); updateEstimate(); updateBadges(); });
    } else if (resetView) map.setView([lat, lng], 12);
    setTimeout(() => { if (map) map.invalidateSize(); }, 120);
    return true;
  }
  function bindOnce() {
    if (bindOnce.done) return;
    bindOnce.done = true;
    byId("pinForm")?.addEventListener("submit", async event => {
      event.preventDefault();
      if (!currentTrip) return;
      const form = event.currentTarget;
      const submit = form.querySelector('[type="submit"]');
      const title = byId("pinTitle").value.trim();
      const latRaw = byId("pinLat").value.trim();
      const lngRaw = byId("pinLng").value.trim();
      const latitude = Number(latRaw), longitude = Number(lngRaw);
      if (!title) { setAlert("Error: Pin title is required.", "error"); return; }
      if (!latRaw || !lngRaw || !Number.isFinite(latitude) || !Number.isFinite(longitude) ||
          latitude < -90 || latitude > 90 || longitude < -180 || longitude > 180) {
        setAlert("Error: Latitude must be between -90 and 90 and longitude must be between -180 and 180.", "error");
        return;
      }
      if (isOffline()) { setAlert("Reconnect to share a pin with trip members.", "error"); return; }
      if (submit) submit.disabled = true;
      try {
        const tripId = currentTrip.id;
        await app().apiFetch(`/api/trips/${tripId}/pins`, { method: "POST",
          body: JSON.stringify({ title, latitude, longitude, pointType: byId("pinType").value,
            notes: byId("pinNotes").value.trim() }) });
        byId("pinTitle").value = "";
        byId("pinNotes").value = "";
        setAlert(`Shared pin "${title}" at ${latitude.toFixed(4)}, ${longitude.toFixed(4)}.`, "success");
        await app().reloadCurrentTrip();
        if (map) map.setView([latitude, longitude], 13);
      } catch (err) { setAlert(err.message || "Could not share pin.", "error"); }
      finally { if (submit) submit.disabled = false; }
    });
    byId("offlinePresetSelect")?.addEventListener("change", event => {
      const chosen = PRESET_BOUNDS[event.target.value];
      if (chosen && byId("offlineAreaName")) byId("offlineAreaName").value = chosen.name;
      updateEstimate();
    });
    byId("offlineMinZoom")?.addEventListener("change", updateEstimate);
    byId("offlineMaxZoom")?.addEventListener("change", updateEstimate);
    byId("btnPreviewBox")?.addEventListener("click", previewSelectedBounds);
    byId("btnDownloadOffline")?.addEventListener("click", () => {
      const [minZoom, maxZoom] = chosenZooms();
      downloadOfflineArea(byId("offlineAreaName")?.value, selectedBounds(), minZoom, maxZoom);
    });
    byId("btnSimulateDrop")?.addEventListener("click", () => {
      if (!activeDownload) return;
      activeDownload.reason = "network";
      activeDownload.controller.abort();
    });
    byId("btnCancelDownload")?.addEventListener("click", () => {
      if (!activeDownload) return;
      activeDownload.reason = "cancel";
      activeDownload.controller.abort();
    });
    toggleDownloadButtons(false);
  }
  return {
    openForTrip(trip) {
      if (!trip || !Number.isSafeInteger(Number(trip.id))) return;
      const uid = userId();
      if (!uid) { setAlert("Log In to view your trip map.", "error"); return; }
      const changed = currentUserId !== uid || !currentTrip || currentTrip.id !== trip.id;
      if (changed && activeDownload) {
        activeDownload.reason = "cancel";
        activeDownload.controller.abort();
      }
      if (changed) { verifiedCaches.clear(); ++integrityVersion; }
      currentUserId = uid;
      currentTrip = trip;
      bindOnce();
      if ("caches" in window) caches.delete(LEGACY_TILE_CACHE).catch(() => {});
      const c = trip.attachedCampsite;
      const lat = Number(c ? c.latitude : trip.centerLat) || 37.74557;
      const lng = Number(c ? c.longitude : trip.centerLng) || -119.593604;
      if (!ensureMap(lat, lng, changed)) return;
      drawPins(trip.pins || [], trip.attachedCampsite);
      drawAreasList(); renderBoxes(); centerReadout(); updateEstimate(); updateBadges();
      refreshIntegrity().catch(err => console.warn("Offline area check failed:", err));
      syncRemovedAreas(uid, trip.id).catch(() => {});
    },
    onConnectivityChanged() {
      updateEstimate(); updateBadges();
      if (tileLayer) tileLayer.redraw();
      if (!isOffline() && currentTrip && currentUserId) {
        syncRemovedAreas(currentUserId, currentTrip.id).catch(() => {});
        refreshIntegrity().catch(() => {});
      }
    },
    onSignOut() {
      if (activeDownload) {
        activeDownload.reason = "cancel";
        activeDownload.controller.abort();
      }
      ++integrityVersion;
      ++badgeVersion;
      currentTrip = null;
      currentUserId = null;
      verifiedCaches.clear();
      if (map) map.remove();
      map = tileLayer = pinGroup = campsiteGroup = boxesGroup = previewBox = null;
    },
    async clearAllTileCache() {
      if (activeDownload) { activeDownload.reason = "removed"; activeDownload.controller.abort(); }
      ++integrityVersion;
      verifiedCaches.clear();
      if ("caches" in window) {
        const names = await caches.keys();
        for (const name of names) {
          if (name.startsWith(TILE_PREFIX) || name === LEGACY_TILE_CACHE) await caches.delete(name);
        }
      }
      for (const key of Object.keys(localStorage)) {
        if (key.startsWith(AREA_KEY_PREFIX) || key.startsWith(REMOVED_KEY_PREFIX)) localStorage.removeItem(key);
      }
      if (currentTrip) currentTrip.offlineAreas = [];
      drawAreasList(); renderBoxes(); updateBadges();
      if (tileLayer) tileLayer.redraw();
    },
  };
})();
