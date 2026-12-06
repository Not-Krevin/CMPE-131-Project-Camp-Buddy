/**
 * Camp Buddy Frontend Application Controller
 * Manages Auth/Sessions, Trip List, Dashboard, Shared Gear, My Gear,
 * Invitations, Campsite Search, Notifications, and Offline Trip Caching.
 */

window.CampBuddyApp = (function () {
  const TOKEN_KEY = "campbuddy_session_token";
  const USER_KEY = "campbuddy_current_user";
  const PRIVATE_CACHE_PREFIX = "campbuddy_private_v2_";
  const SYNC_INTERVAL_MS = 15000;

  function readStored(key, fallback = null) {
    try {
      const value = localStorage.getItem(key);
      return value === null ? fallback : JSON.parse(value);
    } catch {
      return fallback;
    }
  }

  function userId() {
    const id = state.user && (state.user.id || state.user.profileId);
    return id != null && Number.isSafeInteger(Number(id)) && Number(id) > 0
      ? Number(id) : null;
  }

  function cacheKey(kind, id = "") {
    return `${PRIVATE_CACHE_PREFIX}${userId()}:${kind}:${id}`;
  }

  function cacheTrip(trip) {
    if (userId() && trip && trip.id) {
      localStorage.setItem(cacheKey("trip", trip.id), JSON.stringify(trip));
    }
  }

  function clearLocalPrivateCaches(accountId = null) {
    const prefix = accountId == null
      ? PRIVATE_CACHE_PREFIX
      : `${PRIVATE_CACHE_PREFIX}${accountId}:`;
    Object.keys(localStorage).filter((key) => key.startsWith(prefix) ||
      (accountId == null && (key === "campbuddy_trips_cache" || key.startsWith("campbuddy_trip_detail_"))))
      .forEach((key) => localStorage.removeItem(key));
  }

  function tellWorkerToClear(token = null, all = false) {
    if (!("serviceWorker" in navigator)) return;
    const message = { type: "CAMPBUDDY_CLEAR_PRIVATE_CACHES" };
    if (!all && token) message.token = token;
    navigator.serviceWorker.ready.then((reg) => {
      const worker = navigator.serviceWorker.controller || reg.active;
      if (worker) worker.postMessage(message);
    }).catch(() => {});
  }

  let state = {
    token: localStorage.getItem(TOKEN_KEY) || "",
    user: readStored(USER_KEY),
    trips: [],
    currentTrip: null,
    activeTab: "dashboard",
    gearFilter: "all",
    gearMemberFilter: "",
    simulatedOffline: false,
    savedCampsites: [],
    campsiteView: "search",
    lastCampsiteResults: [],
    lastSync: null,
    workerReady: false,
    requestVersion: 0,
    busy: new Set(),
  };
  let modalReturnFocus = null;
  let syncTimer = null;
  const channel = "BroadcastChannel" in window ? new BroadcastChannel("campbuddy-sync") : null;

  function isOffline() {
    return state.simulatedOffline || !navigator.onLine;
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function toast(msg, type = "ok") {
    const c = document.getElementById("toastContainer");
    const div = document.createElement("div");
    div.className = `toast ${type === "error" ? "toast-error" : ""}`;
    div.textContent = msg;
    c.appendChild(div);
    setTimeout(() => div.remove(), 3800);
  }

  function showAlert(id, msg) {
    const el = document.getElementById(id);
    if (!el) return;
    if (!msg) {
      el.classList.add("hidden");
      el.textContent = "";
    } else {
      el.textContent = msg;
      el.classList.remove("hidden");
    }
  }

  async function apiFetch(url, options = {}) {
    const method = (options.method || "GET").toUpperCase();
    const requestToken = state.token;
    if (state.simulatedOffline || (isOffline() && method !== "GET")) {
      throw new Error("You are currently offline. Reconnect to perform this action.");
    }
    const headers = Object.assign(
      { "Content-Type": "application/json" },
      options.headers || {}
    );
    if (requestToken) {
      headers["Authorization"] = "Bearer " + requestToken;
    }
    const resp = await fetch(url, { ...options, headers, cache: "no-store" });
    let data = {};
    try {
      data = await resp.json();
    } catch {}
    if (!resp.ok) {
      if (resp.status === 401 && requestToken && state.token === requestToken &&
          !url.includes("/api/auth/login") && !url.includes("/api/auth/register")) {
        clearSession();
        closeModals();
        renderAuthOrApp();
        toast("Your session expired. Please log in again.", "error");
      }
      const error = new Error(data.error || `Request failed (${resp.status})`);
      error.status = resp.status;
      throw error;
    }
    return data;
  }

  function saveSession(user, token) {
    const previousUserId = userId();
    const previousToken = state.token;
    state.user = user;
    state.token = token;
    state.requestVersion++;
    state.currentTrip = null;
    state.trips = [];
    state.savedCampsites = [];
    localStorage.setItem(TOKEN_KEY, token);
    localStorage.setItem(USER_KEY, JSON.stringify(user));
    if (previousToken && previousToken !== token) {
      tellWorkerToClear(previousToken);
      if (previousUserId && previousUserId !== userId()) clearLocalPrivateCaches(previousUserId);
    }
  }

  function clearSession({ all = false } = {}) {
    const oldToken = state.token;
    const oldUserId = userId();
    state.requestVersion++;
    state.user = null;
    state.token = "";
    state.currentTrip = null;
    state.trips = [];
    state.savedCampsites = [];
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(USER_KEY);
    clearLocalPrivateCaches(all ? null : oldUserId);
    tellWorkerToClear(oldToken, all);
    if (window.CampBuddyMap?.onSignOut) window.CampBuddyMap.onSignOut();
    if (channel) channel.postMessage({ type: "signed-out", userId: oldUserId });
  }

  function setSyncStatus(message, stale = false) {
    const label = document.getElementById("syncStatus");
    if (label) {
      label.textContent = message;
      label.classList.toggle("sync-stale", stale);
    }
  }

  function markSynced() {
    state.lastSync = Date.now();
    setSyncStatus(`Synced ${new Date(state.lastSync).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}`);
  }

  function broadcastTrip(tripId) {
    if (channel) channel.postMessage({ type: "trip-changed", userId: userId(), tripId });
  }

  async function withBusy(button, work, label = "Working…") {
    if (button && state.busy.has(button)) return;
    const oldText = button?.textContent;
    if (button) {
      state.busy.add(button);
      button.disabled = true;
      button.setAttribute("aria-busy", "true");
      button.textContent = label;
    }
    try { return await work(); }
    finally {
      if (button) {
        state.busy.delete(button);
        button.disabled = false;
        button.removeAttribute("aria-busy");
        button.textContent = oldText;
      }
    }
  }

  function updateNetworkIndicator() {
    const pill = document.getElementById("networkStatusPill");
    const simBtn = document.getElementById("btnSimulateOffline");
    if (isOffline()) {
      pill.className = "pill pill-offline";
      pill.textContent = state.simulatedOffline ? "Offline (Simulated)" : "Offline";
      simBtn.textContent = state.simulatedOffline ? "Go Back Online" : "Simulate Offline";
    } else {
      pill.className = "pill pill-online";
      pill.textContent = "Online";
      simBtn.textContent = "Simulate Offline";
    }
    if (window.CampBuddyMap) {
      window.CampBuddyMap.onConnectivityChanged();
    }
  }

  // ---------- Modals ----------
  function openModal(modalId) {
    modalReturnFocus = document.activeElement;
    const backdrop = document.getElementById("modalBackdrop");
    backdrop.classList.remove("hidden");
    document.querySelectorAll(".modal").forEach((m) => m.classList.add("hidden"));
    const modal = document.getElementById(modalId);
    modal.classList.remove("hidden");
    backdrop.setAttribute("aria-hidden", "false");
    requestAnimationFrame(() => (modal.querySelector("input:not([type='hidden']), select, button") || modal).focus());
  }

  function closeModals() {
    const backdrop = document.getElementById("modalBackdrop");
    backdrop.classList.add("hidden");
    backdrop.setAttribute("aria-hidden", "true");
    document.querySelectorAll(".modal").forEach((m) => m.classList.add("hidden"));
    if (modalReturnFocus?.isConnected) modalReturnFocus.focus();
    modalReturnFocus = null;
  }

  // ---------- Auth Rendering & Handlers ----------
  function renderAuthOrApp() {
    const authView = document.getElementById("authView");
    const appView = document.getElementById("appView");
    const userControls = document.getElementById("authUserControls");

    if (state.user && state.token) {
      authView.classList.add("hidden");
      appView.classList.remove("hidden");
      userControls.classList.remove("hidden");
      document.getElementById("userChip").textContent =
        `${state.user.name} (ID #${state.user.profileId})`;
      loadTrips();
      refreshNotificationBadge();
      loadSavedCampsites();
    } else {
      authView.classList.remove("hidden");
      appView.classList.add("hidden");
      userControls.classList.add("hidden");
      setSyncStatus("Log in to sync trips");
    }
  }

  // ---------- Trip List ----------
  async function loadTrips() {
    if (!state.token || !userId()) return;
    const requestVersion = ++state.requestVersion;
    const currentToken = state.token;
    showAlert("tripListError", "");
    document.getElementById("tripListSection").classList.remove("hidden");
    document.getElementById("tripWorkspaceSection").classList.add("hidden");
    state.currentTrip = null;

    if (state.simulatedOffline) {
      const cached = readStored(cacheKey("trips"));
      if (!Array.isArray(cached)) {
        showAlert("tripListError", "No trip list has been cached for this account yet.");
        setSyncStatus("No cached trip list", true);
        return;
      }
      state.trips = cached;
      renderTripGrid();
      setSyncStatus("Cached trips · offline", true);
      return;
    }

    try {
      const data = await apiFetch("/api/trips");
      if (requestVersion !== state.requestVersion || currentToken !== state.token) return;
      state.trips = data.trips || [];
      localStorage.setItem(cacheKey("trips"), JSON.stringify(state.trips));
      renderTripGrid();
      if (isOffline()) setSyncStatus("Cached trips · offline", true);
      else markSynced();
    } catch (err) {
      if (requestVersion !== state.requestVersion || !state.token) return;
      const cached = readStored(cacheKey("trips"));
      if (Array.isArray(cached)) {
        state.trips = cached;
        renderTripGrid();
        setSyncStatus("Cached trips · reconnect to sync", true);
      } else {
        showAlert("tripListError", err.message);
        setSyncStatus("Trip sync unavailable", true);
      }
    }
  }

  function renderTripGrid() {
    const grid = document.getElementById("tripGrid");
    if (!state.trips.length) {
      grid.innerHTML = `<div class="card empty-state" style="grid-column: 1 / -1;">
        You are not part of any camping trips yet. Click <strong>+ Create Camping Trip</strong> to start planning!
      </div>`;
      return;
    }

    grid.innerHTML = state.trips
      .map(
        (t) => `
      <div class="card trip-card" role="button" tabindex="0" aria-label="Open ${escapeHtml(t.tripName)}" data-open-trip="${t.id}">
        <div class="row-between">
          <h3>${escapeHtml(t.tripName)}</h3>
          <span class="pill ${t.isLeader ? "pill-ok" : "pill-info"}">
            ${t.isLeader ? "Leader" : "Member"}
          </span>
        </div>
        <div class="meta-row" style="margin:6px 0 10px;">
          <span>${escapeHtml(t.location)}</span>
          <span>&bull;</span>
          <span>${escapeHtml(t.startDate)} to ${escapeHtml(t.endDate)}</span>
        </div>
        <div class="row-between small muted">
          <span>Leader: ${escapeHtml(t.leaderName)} (${t.memberCount} campers)</span>
          <strong>${t.packingSummary.progressPercent.toFixed(1)}% packed</strong>
        </div>
        <div class="progress-track">
          <div class="progress-fill" style="width:${t.packingSummary.progressPercent}%"></div>
        </div>
        ${
          t.attachedCampsite
            ? `<div class="small" style="margin-top:8px; color:var(--primary); font-weight:600;">Campsite: ${escapeHtml(t.attachedCampsite.name)}</div>`
            : ""
        }
      </div>
    `
      )
      .join("");

    grid.querySelectorAll("[data-open-trip]").forEach((card) => {
      card.addEventListener("click", () => openTrip(Number(card.dataset.openTrip)));
      card.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          openTrip(Number(card.dataset.openTrip));
        }
      });
    });
  }

  // ---------- Trip Workspace ----------
  async function openTrip(tripId, keepTab = false) {
    if (!state.token || !userId()) return;
    const requestVersion = ++state.requestVersion;
    const currentToken = state.token;
    showAlert("tripActionError", "");
    showAlert("tripActionSuccess", "");
    if (!keepTab) state.activeTab = "dashboard";

    if (state.simulatedOffline) {
      const cached = readStored(cacheKey("trip", tripId));
      if (!cached) {
        toast("This trip has not been opened online yet, so no local cache exists.", "error");
        return;
      }
      state.currentTrip = cached;
      showWorkspace();
      setSyncStatus("Cached trip · offline", true);
      return;
    }

    try {
      const data = await apiFetch(`/api/trips/${tripId}`);
      if (requestVersion !== state.requestVersion || currentToken !== state.token) return;
      state.currentTrip = data.trip;
      cacheTrip(data.trip);
      showWorkspace();
      if (isOffline()) setSyncStatus("Cached trip · offline", true);
      else markSynced();
    } catch (err) {
      if (requestVersion !== state.requestVersion || !state.token) return;
      if (err.status === 403 || err.status === 404) {
        localStorage.removeItem(cacheKey("trip", tripId));
        toast(err.message, "error");
        loadTrips();
        return;
      }
      const cached = readStored(cacheKey("trip", tripId));
      if (cached) {
        state.currentTrip = cached;
        showWorkspace();
        setSyncStatus("Cached trip · reconnect to sync", true);
        if (!isOffline()) toast("Showing the last saved trip while sync is unavailable.", "error");
      } else {
        toast(err.message, "error");
        loadTrips();
      }
    }
  }

  function showWorkspace() {
    const t = state.currentTrip;
    if (!t) return;
    document.getElementById("tripListSection").classList.add("hidden");
    document.getElementById("tripWorkspaceSection").classList.remove("hidden");

    document.getElementById("wsTripName").textContent = t.tripName;
    document.getElementById("wsTripLocation").textContent = t.location;
    document.getElementById("wsTripDates").textContent = `${t.startDate} to ${t.endDate}`;
    document.getElementById("wsTripLeader").textContent = `Leader: ${t.leaderName}`;
    document.getElementById("wsProgressPct").textContent = `${t.gear.summary.progressPercent.toFixed(1)}%`;

    // Leader-only controls
    document.getElementById("btnEditTrip").classList.toggle("hidden", !t.isLeader);
    document.getElementById("btnOpenInvite").classList.toggle("hidden", !t.isLeader);
    document.getElementById("btnDashInvite").classList.toggle("hidden", !t.isLeader);

    renderDashboard();
    renderSharedGear();
    renderMyGear();
    switchWorkspaceTab(state.activeTab);
  }

  function switchWorkspaceTab(tabName) {
    state.activeTab = tabName;
    document.querySelectorAll(".subnav-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tabName);
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("hidden", p.id !== `tab-${tabName}`);
    });
    if (tabName === "map" && state.currentTrip) {
      window.CampBuddyMap.openForTrip(state.currentTrip);
    }
    if (tabName === "campsites") {
      if (state.campsiteView === "saved") renderCampsites(state.savedCampsites, true);
      else searchCampsites();
    }
  }

  // ---------- Tab 1: Dashboard ----------
  function renderDashboard() {
    const t = state.currentTrip;
    const s = t.gear.summary;
    document.getElementById("statTotal").textContent = s.total;
    document.getElementById("statUnassigned").textContent = s.unassigned;
    document.getElementById("statAssigned").textContent = s.assigned;
    document.getElementById("statPacked").textContent = s.packed;
    document.getElementById("dashProgressText").textContent = `${s.progressPercent.toFixed(1)}%`;
    document.getElementById("dashProgressFill").style.width = `${s.progressPercent}%`;

    // Participants
    const pList = document.getElementById("participantsList");
    pList.innerHTML = t.members
      .map(
        (m) => `
      <li>
        <div>
          <strong>${escapeHtml(m.name)}</strong>
          ${m.isLeader ? `<span class="pill pill-ok" style="margin-left:6px;">Trip Leader</span>` : ""}
          <div class="small muted">${escapeHtml(m.email)}</div>
        </div>
        ${
          t.isLeader && !m.isLeader
            ? `<button class="btn btn-danger btn-xs" data-remove-member="${m.id}">Remove</button>`
            : ""
        }
      </li>
    `
      )
      .join("");

    pList.querySelectorAll("[data-remove-member]").forEach((btn) => {
      btn.addEventListener("click", () => withBusy(btn, async () => {
        const uid = Number(btn.dataset.removeMember);
        const member = t.members.find((m) => m.id === uid);
        if (!window.confirm(`Remove ${member?.name || "this member"} from this trip? Their assigned gear will become unassigned.`)) return;
        try {
          const data = await apiFetch(`/api/trips/${t.id}/members/${uid}`, { method: "DELETE" });
          state.currentTrip = data.trip;
          cacheTrip(data.trip);
          broadcastTrip(t.id);
          toast("Member removed from trip.");
          showWorkspace();
        } catch (err) {
          showAlert("tripActionError", err.message);
        }
      }, "Removing…"));
    });

    // Attached Campsite
    const csBox = document.getElementById("dashCampsiteBox");
    if (t.attachedCampsite) {
      const cs = t.attachedCampsite;
      csBox.className = "";
      csBox.innerHTML = `
        <div style="margin-top:10px;">
          <strong>${escapeHtml(cs.name)}</strong>
          <div class="small muted">${escapeHtml(cs.location)} &bull; Elev ${cs.elevationFt} ft</div>
          <div class="small muted">Coordinates: ${cs.latitude.toFixed(4)}, ${cs.longitude.toFixed(4)}</div>
          <p class="small" style="margin:6px 0;">${escapeHtml(cs.description)}</p>
          <div class="amenity-tags">
            ${(cs.amenities || []).map((a) => `<span class="amenity-tag">${escapeHtml(a)}</span>`).join("")}
          </div>
        </div>
      `;
    } else {
      csBox.className = "empty-state";
      csBox.textContent = "No campsite attached yet. Search campsites to attach one to this trip.";
    }

    // Missing / Unassigned
    const missEl = document.getElementById("dashMissingList");
    if (!t.gear.missingItems.length) {
      missEl.innerHTML = `<div class="empty-state">All gear items have been claimed.</div>`;
    } else {
      missEl.innerHTML = `<ul class="clean-list">${t.gear.missingItems
        .map(
          (i) => `<li>
            <span><strong>${escapeHtml(i.itemName)}</strong> (qty ${i.quantity}, ${escapeHtml(i.category)})</span>
            <span class="actions-cell">
              <button class="btn btn-primary btn-xs" data-dash-claim="${i.id}">Claim</button>
              ${i.quantity > 1 ? `<button class="btn btn-outline btn-xs" data-dash-claim-part="${i.id}">Claim part</button>` : ""}
            </span>
          </li>`
        )
        .join("")}</ul>`;
      missEl.querySelectorAll("[data-dash-claim]").forEach((btn) => {
        btn.addEventListener("click", () => claimGear(Number(btn.dataset.dashClaim), null, btn));
      });
      missEl.querySelectorAll("[data-dash-claim-part]").forEach((btn) => {
        btn.addEventListener("click", () => openClaimModal(Number(btn.dataset.dashClaimPart)));
      });
    }

    // Assigned, Not Packed
    const npEl = document.getElementById("dashNotPackedList");
    if (!t.gear.notPackedItems.length) {
      npEl.innerHTML = `<div class="empty-state">No pending unpacked items.</div>`;
    } else {
      npEl.innerHTML = `<ul class="clean-list">${t.gear.notPackedItems
        .map(
          (i) => `<li>
            <span><strong>${escapeHtml(i.itemName)}</strong> — ${escapeHtml(i.assignedUserName)}</span>
            ${
              i.assignedUserId === state.user.id
                ? `<button class="btn btn-outline btn-xs" data-dash-pack="${i.id}">Mark packed</button>`
                : `<span class="pill pill-info">Assigned</span>`
            }
          </li>`
        )
        .join("")}</ul>`;
      npEl.querySelectorAll("[data-dash-pack]").forEach((btn) => {
        btn.addEventListener("click", () => packGear(Number(btn.dataset.dashPack), btn));
      });
    }

    // Duplicate Warnings
    const dupBox = document.getElementById("dashDuplicateBox");
    const dupList = document.getElementById("dashDuplicateList");
    if (t.gear.duplicateWarnings && t.gear.duplicateWarnings.length) {
      dupBox.classList.remove("hidden");
      dupList.innerHTML = t.gear.duplicateWarnings
        .map((w) => `<li>${escapeHtml(w)}</li>`)
        .join("");
    } else {
      dupBox.classList.add("hidden");
    }
  }

  // ---------- Tab 2: Shared Gear ----------
  function renderSharedGear() {
    const t = state.currentTrip;
    const memberSelect = document.getElementById("gearMemberFilter");
    const prevVal = state.gearMemberFilter;
    memberSelect.innerHTML =
      `<option value="">All Members</option>` +
      t.members
        .map((m) => `<option value="${m.id}">${escapeHtml(m.name)}</option>`)
        .join("");
    state.gearMemberFilter = t.members.some((m) => String(m.id) === prevVal) ? prevVal : "";
    memberSelect.value = state.gearMemberFilter;

    const dupEl = document.getElementById("sharedGearDuplicateWarn");
    if (t.gear.duplicateWarnings && t.gear.duplicateWarnings.length) {
      dupEl.textContent = t.gear.duplicateWarnings.join(" ");
      dupEl.classList.remove("hidden");
    } else {
      dupEl.classList.add("hidden");
    }

    let items = t.gear.items || [];
    if (state.gearFilter === "unassigned") items = items.filter((i) => i.status === "UNASSIGNED");
    else if (state.gearFilter === "assigned") items = items.filter((i) => i.status === "ASSIGNED");
    else if (state.gearFilter === "packed") items = items.filter((i) => i.status === "PACKED");

    if (state.gearMemberFilter) {
      const mid = Number(state.gearMemberFilter);
      items = items.filter((i) => i.assignedUserId === mid);
    }

    const wrap = document.getElementById("sharedGearTableWrap");
    if (!items.length) {
      wrap.innerHTML = `<div class="empty-state">No gear items match the current filter.</div>`;
      return;
    }

    wrap.innerHTML = `
      <div style="overflow-x:auto;">
        <table class="gear-table">
          <thead>
            <tr>
              <th>Item</th>
              <th>Qty</th>
              <th>Category</th>
              <th>Status</th>
              <th>Assigned To</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            ${items
              .map((i) => {
                const isMine = i.assignedUserId === state.user.id;
                const canEdit = t.isLeader;
                const statusPill =
                  i.status === "PACKED"
                    ? `<span class="pill pill-ok">Packed</span>`
                    : i.status === "ASSIGNED"
                    ? `<span class="pill pill-info">Assigned</span>`
                    : `<span class="pill pill-warn">Unassigned</span>`;

                let actionBtns = "";
                if (i.status === "UNASSIGNED") {
                  actionBtns += `<button class="btn btn-primary btn-xs" data-claim-gear="${i.id}">Claim</button>`;
                  if (i.quantity > 1) actionBtns += `<button class="btn btn-outline btn-xs" data-claim-part="${i.id}">Claim part</button>`;
                } else if (isMine && i.status === "ASSIGNED") {
                  actionBtns += `<button class="btn btn-primary btn-xs" data-pack-gear="${i.id}">Mark packed</button>`;
                  actionBtns += `<button class="btn btn-ghost btn-xs" data-unclaim-gear="${i.id}">Unclaim</button>`;
                } else if (isMine && i.status === "PACKED") {
                  actionBtns += `<button class="btn btn-outline btn-xs" data-unpack-gear="${i.id}">Undo/Unpack</button>`;
                  if (t.isLeader) actionBtns += `<button class="btn btn-ghost btn-xs" data-unclaim-gear="${i.id}">Unclaim</button>`;
                } else {
                  actionBtns += `<button class="btn btn-ghost btn-xs" disabled title="Already assigned to ${escapeHtml(i.assignedUserName)}">Claimed</button>`;
                  if (t.isLeader) actionBtns += `<button class="btn btn-ghost btn-xs" data-unclaim-gear="${i.id}">Unclaim</button>`;
                }

                if (canEdit) {
                  actionBtns += `<button class="btn btn-outline btn-xs" data-edit-gear="${i.id}">Edit</button>`;
                  actionBtns += `<button class="btn btn-danger btn-xs" data-del-gear="${i.id}">Delete</button>`;
                }

                return `
                  <tr>
                    <td>
                      <strong>${escapeHtml(i.itemName)}</strong>
                      ${i.notes ? `<div class="small muted">${escapeHtml(i.notes)}</div>` : ""}
                    </td>
                    <td>${i.quantity}</td>
                    <td>${escapeHtml(i.category)}</td>
                    <td>${statusPill}</td>
                    <td>${i.assignedUserName ? escapeHtml(i.assignedUserName) : `<span class="muted">Unassigned</span>`}</td>
                    <td class="actions-cell">${actionBtns}</td>
                  </tr>
                `;
              })
              .join("")}
          </tbody>
        </table>
      </div>
    `;

    wrap.querySelectorAll("[data-claim-gear]").forEach((b) =>
      b.addEventListener("click", () => claimGear(Number(b.dataset.claimGear), null, b))
    );
    wrap.querySelectorAll("[data-claim-part]").forEach((b) =>
      b.addEventListener("click", () => openClaimModal(Number(b.dataset.claimPart)))
    );
    wrap.querySelectorAll("[data-unclaim-gear]").forEach((b) =>
      b.addEventListener("click", () => unclaimGear(Number(b.dataset.unclaimGear), b))
    );
    wrap.querySelectorAll("[data-pack-gear]").forEach((b) =>
      b.addEventListener("click", () => packGear(Number(b.dataset.packGear), b))
    );
    wrap.querySelectorAll("[data-unpack-gear]").forEach((b) =>
      b.addEventListener("click", () => unpackGear(Number(b.dataset.unpackGear), b))
    );
    wrap.querySelectorAll("[data-edit-gear]").forEach((b) =>
      b.addEventListener("click", () => openEditGearModal(Number(b.dataset.editGear)))
    );
    wrap.querySelectorAll("[data-del-gear]").forEach((b) =>
      b.addEventListener("click", () => deleteGear(Number(b.dataset.delGear), b))
    );
  }

  // ---------- Tab 3: My Gear ----------
  function renderMyGear() {
    const t = state.currentTrip;
    const mine = (t.gear.items || []).filter((i) => i.assignedUserId === state.user.id);
    const wrap = document.getElementById("myGearListWrap");
    if (!mine.length) {
      wrap.innerHTML = `<div class="empty-state">You have not claimed any gear yet. Open <strong>Shared Gear</strong> to claim items.</div>`;
      return;
    }

    wrap.innerHTML = `<ul class="clean-list">${mine
      .map(
        (i) => `
      <li>
        <div>
          <strong>${escapeHtml(i.itemName)}</strong> (qty ${i.quantity} &bull; ${escapeHtml(i.category)})
          ${i.notes ? `<div class="small muted">${escapeHtml(i.notes)}</div>` : ""}
        </div>
        <div class="actions-cell">
          <span class="pill ${i.status === "PACKED" ? "pill-ok" : "pill-info"}">
            ${i.status === "PACKED" ? "Packed" : "Assigned"}
          </span>
          ${
            i.status === "ASSIGNED"
              ? `<button class="btn btn-primary btn-xs" data-my-pack="${i.id}">Mark packed</button>
                 <button class="btn btn-ghost btn-xs" data-my-unclaim="${i.id}">Release</button>`
              : `<button class="btn btn-outline btn-xs" data-my-unpack="${i.id}">Undo/Unpack</button>`
          }
        </div>
      </li>
    `
      )
      .join("")}</ul>`;

    wrap.querySelectorAll("[data-my-pack]").forEach((b) =>
      b.addEventListener("click", () => packGear(Number(b.dataset.myPack), b))
    );
    wrap.querySelectorAll("[data-my-unpack]").forEach((b) =>
      b.addEventListener("click", () => unpackGear(Number(b.dataset.myUnpack), b))
    );
    wrap.querySelectorAll("[data-my-unclaim]").forEach((b) =>
      b.addEventListener("click", () => unclaimGear(Number(b.dataset.myUnclaim), b))
    );
  }

  // ---------- Gear API Actions ----------
  async function gearAction(gearId, action, button = null, payload = {}) {
    const tripId = state.currentTrip?.id;
    if (!tripId) return;
    showAlert("tripActionError", "");
    const messages = {
      claim: "Gear item claimed.", unclaim: "Gear item returned to unassigned.",
      pack: "Item marked packed.", unpack: "Item reverted to Assigned (Not Packed).",
      delete: "Gear item deleted.",
    };
    await withBusy(button, async () => {
      try {
        await apiFetch(`/api/gear/${gearId}${action === "delete" ? "" : `/${action}`}`, {
          method: action === "delete" ? "DELETE" : "POST",
          ...(action === "delete" ? {} : { body: JSON.stringify(payload) }),
        });
        broadcastTrip(tripId);
        await openTrip(tripId, true);
        toast(messages[action]);
        refreshNotificationBadge();
      } catch (err) {
        if (state.token) await openTrip(tripId, true);
        showAlert("tripActionError", err.message);
        toast(err.message, "error");
      }
    });
  }

  function claimGear(id, quantity = null, button = null) {
    return gearAction(id, "claim", button,
      quantity === null ? {} : { claimQuantity: quantity });
  }

  function unclaimGear(id, button = null) {
    const item = state.currentTrip?.gear?.items?.find((gear) => gear.id === id);
    if (item && item.assignedUserId !== userId() &&
        !window.confirm(`Unclaim ${item.itemName} from ${item.assignedUserName}?`)) return;
    return gearAction(id, "unclaim", button);
  }

  function packGear(id, button = null) { return gearAction(id, "pack", button); }
  function unpackGear(id, button = null) { return gearAction(id, "unpack", button); }

  function deleteGear(id, button = null) {
    if (!state.currentTrip?.isLeader) return;
    const item = state.currentTrip.gear.items.find((gear) => gear.id === id);
    if (!window.confirm(`Delete ${item?.itemName || "this gear item"} for everyone on this trip?`)) return;
    return gearAction(id, "delete", button);
  }

  function openClaimModal(gearId) {
    const item = state.currentTrip?.gear?.items?.find((gear) => gear.id === gearId);
    if (!item || item.status !== "UNASSIGNED") return;
    showAlert("claimModalError", "");
    document.getElementById("claimFormGearId").value = String(gearId);
    const amount = document.getElementById("claimFormQuantity");
    amount.value = "1";
    amount.max = String(item.quantity);
    document.getElementById("claimFormMax").textContent =
      `${item.itemName}: ${item.quantity} available. Claim any whole quantity from 1 to ${item.quantity}.`;
    openModal("claimModal");
  }

  function openAddGearModal() {
    showAlert("gearModalError", "");
    document.getElementById("gearModalTitle").textContent = "Add Gear Item";
    document.getElementById("gearFormId").value = "";
    document.getElementById("gearFormName").value = "";
    document.getElementById("gearFormQty").value = "1";
    document.getElementById("gearFormCategory").value = "Shelter";
    document.getElementById("gearFormNotes").value = "";
    openModal("gearModal");
  }

  function openEditGearModal(gearId) {
    if (!state.currentTrip?.isLeader) return;
    const item = state.currentTrip.gear.items.find((i) => i.id === gearId);
    if (!item) return;
    showAlert("gearModalError", "");
    document.getElementById("gearModalTitle").textContent = "Edit Gear Item";
    document.getElementById("gearFormId").value = String(item.id);
    document.getElementById("gearFormName").value = item.itemName;
    document.getElementById("gearFormQty").value = String(item.quantity);
    document.getElementById("gearFormCategory").value = item.category;
    document.getElementById("gearFormNotes").value = item.notes || "";
    openModal("gearModal");
  }

  // ---------- Tab 5: Campsites ----------
  function renderCampsites(list, savedView = false) {
    const results = document.getElementById("campsitesResults");
    const saved = document.getElementById("savedCampsitesResults");
    const button = document.getElementById("btnSavedCampsites");
    button.setAttribute("aria-pressed", String(savedView));
    results.classList.toggle("hidden", savedView);
    saved.classList.toggle("hidden", !savedView);
    const container = savedView ? saved : results;
    const savedIds = new Set(state.savedCampsites.map((cs) => cs.id));
    const attachedId = state.currentTrip?.attachedCampsite?.id;
    if (!list.length) {
      container.innerHTML = `<div class="empty-state">${savedView
        ? "You have no saved campsites. Save one from search to find it here later."
        : "No campsites matched your search filters."}</div>`;
      return;
    }
    container.innerHTML = list.map((cs) => {
      const isAttached = cs.id === attachedId;
      const isSaved = savedIds.has(cs.id);
      return `<article class="campsite-card ${isAttached ? "attached" : ""}">
        <div>
          <div class="row-between">
            <strong>${escapeHtml(cs.name)}</strong>
            ${isAttached ? `<span class="pill pill-ok">Attached</span>` : ""}
          </div>
          <div class="small muted">${escapeHtml(cs.location)} &bull; ${escapeHtml(cs.elevationFt)} ft</div>
          <div class="small muted">${Number(cs.latitude).toFixed(4)}, ${Number(cs.longitude).toFixed(4)}</div>
          <p class="small">${escapeHtml(cs.description)}</p>
          <div class="amenity-tags">${(cs.amenities || []).map((a) =>
            `<span class="amenity-tag">${escapeHtml(a)}</span>`).join("")}</div>
        </div>
        <div class="actions-cell campsite-actions">
          <button class="btn btn-outline btn-sm" data-save-cs="${escapeHtml(cs.id)}" aria-pressed="${isSaved}">
            ${isSaved ? "★ Saved" : "☆ Save campsite"}
          </button>
          <button class="btn ${isAttached ? "btn-outline" : "btn-primary"} btn-sm" data-attach-cs="${escapeHtml(cs.id)}">
            ${isAttached ? "Re-center Attached Site" : "Attach to Trip"}
          </button>
        </div>
      </article>`;
    }).join("");
    container.querySelectorAll("[data-save-cs]").forEach((btn) => btn.addEventListener("click", () =>
      withBusy(btn, async () => {
        const id = btn.dataset.saveCs;
        const alreadySaved = state.savedCampsites.some((cs) => cs.id === id);
        try {
          if (alreadySaved) {
            await apiFetch(`/api/saved-campsites/${encodeURIComponent(id)}`, { method: "DELETE" });
            state.savedCampsites = state.savedCampsites.filter((cs) => cs.id !== id);
            toast("Campsite removed from saved list.");
          } else {
            const data = await apiFetch("/api/saved-campsites", {
              method: "POST", body: JSON.stringify({ campsiteId: id }),
            });
            state.savedCampsites.unshift(data.campsite);
            toast("Campsite saved to your list.");
          }
          localStorage.setItem(cacheKey("saved"), JSON.stringify(state.savedCampsites));
          renderCampsites(state.campsiteView === "saved" ? state.savedCampsites : state.lastCampsiteResults,
            state.campsiteView === "saved");
        } catch (err) { toast(err.message, "error"); }
      }, "Saving…")));
    container.querySelectorAll("[data-attach-cs]").forEach((btn) => btn.addEventListener("click", () =>
      withBusy(btn, async () => {
        const tripId = state.currentTrip?.id;
        if (!tripId) return;
        try {
          const data = await apiFetch(`/api/trips/${tripId}/campsite`, {
            method: "POST", body: JSON.stringify({ campsiteId: btn.dataset.attachCs }),
          });
          state.currentTrip = data.trip;
          cacheTrip(data.trip);
          broadcastTrip(tripId);
          toast(`Attached ${data.trip.attachedCampsite.name} to trip.`);
          showWorkspace();
        } catch (err) { toast(err.message, "error"); }
      }, "Attaching…")));
  }

  async function loadSavedCampsites() {
    if (!state.token || !userId()) return;
    const token = state.token;
    const cached = readStored(cacheKey("saved"), []);
    if (Array.isArray(cached)) state.savedCampsites = cached;
    if (state.simulatedOffline) return;
    try {
      const data = await apiFetch("/api/saved-campsites");
      if (token !== state.token) return;
      state.savedCampsites = data.campsites || [];
      localStorage.setItem(cacheKey("saved"), JSON.stringify(state.savedCampsites));
      if (state.campsiteView === "saved" && state.currentTrip) renderCampsites(state.savedCampsites, true);
      else if (state.campsiteView === "search" && state.currentTrip &&
               state.lastCampsiteResults.length) renderCampsites(state.lastCampsiteResults);
    } catch (err) {
      if (err.status && err.status !== 401) toast(err.message, "error");
    }
  }

  async function searchCampsites() {
    if (!state.currentTrip || state.campsiteView !== "search") return;
    const q = document.getElementById("campsiteSearchInput").value.trim();
    const amenity = document.getElementById("campsiteAmenitySelect").value;
    const container = document.getElementById("campsitesResults");
    const params = new URLSearchParams();
    if (q) params.set("q", q);
    if (amenity) params.set("amenity", amenity);
    if (state.simulatedOffline) {
      const cached = readStored(cacheKey("campsites"));
      if (Array.isArray(cached)) {
        state.lastCampsiteResults = cached;
        renderCampsites(cached);
      } else container.innerHTML = `<div class="empty-state">Search campsites online once to save results for offline browsing.</div>`;
      return;
    }
    container.innerHTML = `<div class="empty-state">Searching campsites…</div>`;
    try {
      const data = await apiFetch(`/api/campsites?${params}`);
      if (state.campsiteView !== "search") return;
      state.lastCampsiteResults = data.campsites || [];
      localStorage.setItem(cacheKey("campsites"), JSON.stringify(state.lastCampsiteResults));
      renderCampsites(state.lastCampsiteResults);
    } catch (err) {
      const cached = readStored(cacheKey("campsites"));
      if (Array.isArray(cached)) {
        state.lastCampsiteResults = cached;
        renderCampsites(cached);
        toast("Showing previously viewed campsites while offline.");
      } else container.innerHTML = `<div class="alert alert-error">${escapeHtml(err.message)}</div>`;
    }
  }

  // ---------- Notifications ----------
  async function refreshNotificationBadge() {
    if (!state.token || !userId()) return;
    const requestToken = state.token;
    const requestUserId = userId();
    try {
      const data = await apiFetch("/api/notifications");
      if (requestToken !== state.token || requestUserId !== userId()) return null;
      localStorage.setItem(cacheKey("notifications"), JSON.stringify(data));
      showNotificationBadge(data);
      return data;
    } catch {
      if (requestToken !== state.token || requestUserId !== userId()) return null;
      const cached = readStored(cacheKey("notifications"));
      if (cached) showNotificationBadge(cached);
      return cached;
    }
  }

  function showNotificationBadge(data) {
    const badge = document.getElementById("notifBadge");
    const unread = Number(data?.unreadCount) || 0;
    badge.classList.toggle("hidden", unread <= 0);
    badge.textContent = String(unread);
  }

  function renderPreferenceValues(prefs) {
    if (!prefs) return;
    for (const [key, id] of Object.entries({
      gearAdded: "prefGearAdded", gearClaimedPacked: "prefGearClaimedPacked",
      tripUpdates: "prefTripUpdates", invitations: "prefInvitations",
    })) {
      const input = document.getElementById(id);
      if (input) input.checked = prefs[key] !== false;
    }
  }

  async function loadNotificationPreferences() {
    if (!state.token || !userId()) return;
    const cached = readStored(cacheKey("preferences"));
    renderPreferenceValues(cached);
    if (state.simulatedOffline) return;
    try {
      const data = await apiFetch("/api/notifications/preferences");
      renderPreferenceValues(data.preferences);
      localStorage.setItem(cacheKey("preferences"), JSON.stringify(data.preferences));
    } catch {}
  }

  async function openNotificationsModal() {
    openModal("notifModal");
    const list = document.getElementById("notifList");
    list.innerHTML = `<div class="muted small">Loading notifications…</div>`;
    loadNotificationPreferences();
    const data = await refreshNotificationBadge();
    if (!data || !data.notifications?.length) {
      list.innerHTML = `<div class="empty-state">${isOffline()
        ? "Notifications are unavailable offline until you view them online."
        : "No notifications yet."}</div>`;
      return;
    }
    list.innerHTML = data.notifications.map((n) => `
        <div class="notif-item ${n.isRead ? "" : "unread"}">
          <div>${escapeHtml(n.message)}</div>
          <div class="small muted" style="margin-top:3px;">${escapeHtml(n.createdAt)}</div>
        </div>
      `).join("");
  }

  // ---------- Event Wiring ----------
  function bindEvents() {
    // Auth Tabs
    document.getElementById("tabLogin").addEventListener("click", () => {
      document.getElementById("tabLogin").classList.add("active");
      document.getElementById("tabRegister").classList.remove("active");
      document.getElementById("loginForm").classList.remove("hidden");
      document.getElementById("registerForm").classList.add("hidden");
      showAlert("authError", "");
      showAlert("authSuccess", "");
    });
    document.getElementById("tabRegister").addEventListener("click", () => {
      document.getElementById("tabRegister").classList.add("active");
      document.getElementById("tabLogin").classList.remove("active");
      document.getElementById("registerForm").classList.remove("hidden");
      document.getElementById("loginForm").classList.add("hidden");
      showAlert("authError", "");
      showAlert("authSuccess", "");
    });

    // Quick-fill QA chips
    document.querySelectorAll("[data-fill-email]").forEach((chip) => {
      chip.addEventListener("click", () => {
        document.getElementById("loginEmail").value = chip.dataset.fillEmail;
        document.getElementById("loginPassword").value = "TrailTest!2026";
      });
    });

    // Login Submit
    document.getElementById("loginForm").addEventListener("submit", (e) => {
      e.preventDefault();
      showAlert("authError", "");
      showAlert("authSuccess", "");
      withBusy(document.querySelector("#loginForm [type='submit']"), async () => {
      const email = document.getElementById("loginEmail").value.trim();
      const password = document.getElementById("loginPassword").value;
      try {
        const data = await apiFetch("/api/auth/login", {
          method: "POST",
          body: JSON.stringify({ email, password }),
        });
        saveSession(data.user, data.token);
        toast(`Welcome back, ${data.user.name}!`);
        renderAuthOrApp();
      } catch (err) {
        showAlert("authError", err.message);
      }
      }, "Logging in…");
    });

    // Register Submit
    document.getElementById("registerForm").addEventListener("submit", (e) => {
      e.preventDefault();
      showAlert("authError", "");
      showAlert("authSuccess", "");
      withBusy(document.querySelector("#registerForm [type='submit']"), async () => {
      const name = document.getElementById("regName").value.trim();
      const email = document.getElementById("regEmail").value.trim();
      const password = document.getElementById("regPassword").value;
      const confirmPassword = document.getElementById("regConfirmPassword").value;
      try {
        const data = await apiFetch("/api/auth/register", {
          method: "POST",
          body: JSON.stringify({ name, email, password, confirmPassword }),
        });
        saveSession(data.user, data.token);
        toast(`Account created! Profile ID: ${data.user.profileId}`);
        renderAuthOrApp();
      } catch (err) {
        showAlert("authError", err.message);
      }
      }, "Creating…");
    });

    // Logout
    document.getElementById("btnLogout").addEventListener("click", (event) =>
      withBusy(event.currentTarget, async () => {
        try { await apiFetch("/api/auth/logout", { method: "POST" }); } catch {}
        clearSession();
        closeModals();
        toast("Logged out.");
        renderAuthOrApp();
      }, "Logging out…"));

    // Topbar controls
    document.getElementById("brandHome").addEventListener("click", () => {
      if (state.user) loadTrips();
    });
    document.getElementById("btnSimulateOffline").addEventListener("click", () => {
      state.simulatedOffline = !state.simulatedOffline;
      updateNetworkIndicator();
      toast(state.simulatedOffline ? "Simulated Offline Mode enabled." : "Back Online.");
      if (state.currentTrip) openTrip(state.currentTrip.id, true);
      else if (state.user) loadTrips();
    });
    document.getElementById("btnOpenQaModal").addEventListener("click", () => openModal("qaModal"));
    document.getElementById("btnOpenNotifications").addEventListener("click", openNotificationsModal);
    document.getElementById("btnMarkAllRead").addEventListener("click", (event) =>
      withBusy(event.currentTarget, async () => {
        try {
          await apiFetch("/api/notifications/read", { method: "POST" });
          await refreshNotificationBadge();
          await openNotificationsModal();
        } catch (err) { toast(err.message, "error"); }
      }, "Updating…"));

    document.getElementById("notifPreferencesForm").addEventListener("submit", (event) => {
      event.preventDefault();
      withBusy(document.getElementById("btnSaveNotifPrefs"), async () => {
        const prefs = {
          gearAdded: document.getElementById("prefGearAdded").checked,
          gearClaimedPacked: document.getElementById("prefGearClaimedPacked").checked,
          tripUpdates: document.getElementById("prefTripUpdates").checked,
          invitations: document.getElementById("prefInvitations").checked,
        };
        try {
          const data = await apiFetch("/api/notifications/preferences", {
            method: "PATCH", body: JSON.stringify(prefs),
          });
          localStorage.setItem(cacheKey("preferences"), JSON.stringify(data.preferences));
          toast("Notification preferences saved.");
        } catch (err) { toast(err.message, "error"); }
      }, "Saving…");
    });

    // QA Reset buttons
    const doReset = async (options, button) => {
      if (!window.confirm("Reset all Camp Buddy accounts, trips, gear, notifications, and saved campsites to this QA preset? This cannot be undone.")) return;
      await withBusy(button, async () => {
        try {
          if (isOffline()) throw new Error("Reconnect to reset QA fixtures.");
          const tokenResp = await fetch("/api/dev/reset-token", { cache: "no-store" });
          const tokenData = await tokenResp.json();
          if (!tokenResp.ok || !tokenData.resetToken) {
            throw new Error(tokenData.error || "QA reset is not available on this server.");
          }
          const response = await fetch("/api/dev/reset", {
            method: "POST", cache: "no-store",
            headers: { "Content-Type": "application/json", "X-CampBuddy-Reset-Token": tokenData.resetToken },
            body: JSON.stringify(options),
          });
          const data = await response.json();
          if (!response.ok) throw new Error(data.error || `Reset failed (${response.status}).`);
          clearSession({ all: true });
          try { await window.CampBuddyMap?.clearAllTileCache(); } catch (err) {
            console.warn("Offline map cache cleanup failed:", err);
          }
          closeModals();
          document.querySelectorAll("[data-fill-email]").forEach((chip) => {
            chip.classList.toggle("hidden", options.preset === "ch_sample"
              ? chip.dataset.fillEmail === "sam.lee@campbuddy.test" || chip.dataset.fillEmail === "mia.chen@campbuddy.test"
              : chip.dataset.fillEmail === "jordan.ch@campbuddy.test" || chip.dataset.fillEmail === "taylor.ch@campbuddy.test");
          });
          toast(`QA fixtures reset (${options.preset === "ch_sample" ? "CH Console Sample" : "Table 1"}). Please log in.`);
          renderAuthOrApp();
        } catch (err) { toast("Reset failed: " + err.message, "error"); }
      }, "Resetting…");
    };
    document.getElementById("btnResetQaDefault").addEventListener("click", (event) =>
      doReset({ invite_b: true, preset: "table1" }, event.currentTarget));
    document.getElementById("btnResetQaNoB").addEventListener("click", (event) =>
      doReset({ invite_b: false, preset: "table1" }, event.currentTarget));
    document.getElementById("btnResetQaSelected").addEventListener("click", (event) =>
      doReset({
        invite_b: true, preset: document.getElementById("qaPresetSelect").value,
        empty_t1_gear: document.getElementById("qaEmptyGear").checked,
        empty_trips: document.getElementById("qaEmptyTrips").checked,
      }, event.currentTarget));
    document.getElementById("btnClearOfflineCache").addEventListener("click", (event) => {
      if (!window.confirm("Remove downloaded offline maps for all accounts on this browser?")) return;
      withBusy(event.currentTarget, async () => {
        try {
          await window.CampBuddyMap.clearAllTileCache();
          toast("Browser offline map tile cache cleared.");
          closeModals();
        } catch (err) { toast(err.message, "error"); }
      }, "Clearing…");
    });

    // Trip List buttons
    document.getElementById("btnRefreshTrips").addEventListener("click", (event) =>
      withBusy(event.currentTarget, loadTrips, "Refreshing…"));
    document.getElementById("btnOpenCreateTrip").addEventListener("click", () => {
      showAlert("tripModalError", "");
      document.getElementById("tripModalTitle").textContent = "Create Camping Trip";
      document.getElementById("tripFormId").value = "";
      document.getElementById("tripFormName").value = "";
      document.getElementById("tripFormLocation").value = "";
      document.getElementById("tripFormStart").value = "";
      document.getElementById("tripFormEnd").value = "";
      openModal("tripModal");
    });

    // Workspace header controls
    document.getElementById("btnBackToTrips").addEventListener("click", loadTrips);
    document.getElementById("btnRefreshTrip").addEventListener("click", (event) => {
      if (state.currentTrip) withBusy(event.currentTarget,
        () => openTrip(state.currentTrip.id, true), "Refreshing…");
      refreshNotificationBadge();
    });
    document.getElementById("btnEditTrip").addEventListener("click", () => {
      const t = state.currentTrip;
      if (!t) return;
      showAlert("tripModalError", "");
      document.getElementById("tripModalTitle").textContent = "Edit Camping Trip";
      document.getElementById("tripFormId").value = String(t.id);
      document.getElementById("tripFormName").value = t.tripName;
      document.getElementById("tripFormLocation").value = t.location;
      document.getElementById("tripFormStart").value = t.startDate;
      document.getElementById("tripFormEnd").value = t.endDate;
      openModal("tripModal");
    });
    const openInv = () => {
      showAlert("inviteModalError", "");
      document.getElementById("inviteEmail").value = "";
      openModal("inviteModal");
    };
    document.getElementById("btnOpenInvite").addEventListener("click", openInv);
    document.getElementById("btnDashInvite").addEventListener("click", openInv);
    document.getElementById("btnGoCampsites").addEventListener("click", () => switchWorkspaceTab("campsites"));
    document.getElementById("btnGoSharedGear").addEventListener("click", () => switchWorkspaceTab("shared-gear"));

    // Subnav tabs
    document.querySelectorAll(".subnav-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchWorkspaceTab(btn.dataset.tab));
    });

    // Gear Filters & Add Item
    document.getElementById("btnOpenAddGear").addEventListener("click", openAddGearModal);
    document.querySelectorAll(".filter-pill").forEach((pill) => {
      pill.addEventListener("click", () => {
        document.querySelectorAll(".filter-pill").forEach((p) => p.classList.remove("active"));
        pill.classList.add("active");
        state.gearFilter = pill.dataset.filter;
        renderSharedGear();
      });
    });
    document.getElementById("gearMemberFilter").addEventListener("change", (e) => {
      state.gearMemberFilter = e.target.value;
      renderSharedGear();
    });

    // Campsite search
    document.getElementById("btnSearchCampsites").addEventListener("click", (event) => {
      state.campsiteView = "search";
      withBusy(event.currentTarget, searchCampsites, "Searching…");
    });
    document.getElementById("campsiteSearchInput").addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        state.campsiteView = "search";
        searchCampsites();
      }
    });
    document.getElementById("campsiteAmenitySelect").addEventListener("change", () => {
      state.campsiteView = "search";
      searchCampsites();
    });
    document.getElementById("btnSavedCampsites").addEventListener("click", () => {
      state.campsiteView = state.campsiteView === "saved" ? "search" : "saved";
      if (state.campsiteView === "saved") {
        loadSavedCampsites();
        renderCampsites(state.savedCampsites, true);
      } else searchCampsites();
    });

    // Trip Create / Edit Form Submit
    document.getElementById("tripForm").addEventListener("submit", (e) => {
      e.preventDefault();
      showAlert("tripModalError", "");
      withBusy(document.getElementById("tripFormSubmit"), async () => {
      const id = document.getElementById("tripFormId").value;
      const payload = {
        tripName: document.getElementById("tripFormName").value.trim(),
        location: document.getElementById("tripFormLocation").value.trim(),
        startDate: document.getElementById("tripFormStart").value.trim(),
        endDate: document.getElementById("tripFormEnd").value.trim(),
      };
      try {
        if (id) {
          const data = await apiFetch(`/api/trips/${id}`, {
            method: "PATCH",
            body: JSON.stringify(payload),
          });
          state.currentTrip = data.trip;
          cacheTrip(data.trip);
          broadcastTrip(Number(id));
          closeModals();
          toast("Trip updated.");
          showWorkspace();
        } else {
          const data = await apiFetch("/api/trips", {
            method: "POST",
            body: JSON.stringify(payload),
          });
          closeModals();
          toast(`Created trip "${data.trip.tripName}" (Trip ID #${data.trip.id}).`);
          broadcastTrip(data.trip.id);
          openTrip(data.trip.id);
        }
      } catch (err) {
        showAlert("tripModalError", err.message);
      }
      }, "Saving…");
    });

    // Invite Form Submit
    document.getElementById("inviteForm").addEventListener("submit", (e) => {
      e.preventDefault();
      showAlert("inviteModalError", "");
      withBusy(document.querySelector("#inviteForm [type='submit']"), async () => {
      const email = document.getElementById("inviteEmail").value.trim();
      try {
        const data = await apiFetch(`/api/trips/${state.currentTrip.id}/members`, {
          method: "POST",
          body: JSON.stringify({ email }),
        });
        state.currentTrip = data.trip;
        cacheTrip(data.trip);
        broadcastTrip(data.trip.id);
        closeModals();
        toast(`Added ${email} to ${data.trip.tripName}.`);
        showWorkspace();
      } catch (err) {
        showAlert("inviteModalError", err.message);
      }
      }, "Inviting…");
    });

    // Gear Create / Edit Submit
    document.getElementById("gearForm").addEventListener("submit", (e) => {
      e.preventDefault();
      showAlert("gearModalError", "");
      withBusy(document.querySelector("#gearForm [type='submit']"), async () => {
      const id = document.getElementById("gearFormId").value;
      const rawQuantity = document.getElementById("gearFormQty").value.trim();
      if (!/^[1-9][0-9]*$/.test(rawQuantity) || !Number.isSafeInteger(Number(rawQuantity))) {
        showAlert("gearModalError", "Error: Quantity must be a whole number of at least 1.");
        return;
      }
      const payload = {
        itemName: document.getElementById("gearFormName").value.trim(),
        quantity: Number(rawQuantity),
        category: document.getElementById("gearFormCategory").value,
        notes: document.getElementById("gearFormNotes").value.trim(),
      };
      try {
        if (id) {
          if (!state.currentTrip?.isLeader) throw new Error("Only the trip leader can edit gear.");
          await apiFetch(`/api/gear/${id}`, { method: "PATCH", body: JSON.stringify(payload) });
          toast("Gear item updated.");
        } else {
          await apiFetch(`/api/trips/${state.currentTrip.id}/gear`, {
            method: "POST",
            body: JSON.stringify(payload),
          });
          toast("Gear item added.");
        }
        const tripId = state.currentTrip.id;
        closeModals();
        broadcastTrip(tripId);
        await openTrip(tripId, true);
      } catch (err) {
        showAlert("gearModalError", err.message);
      }
      }, "Saving…");
    });

    document.getElementById("claimForm").addEventListener("submit", (event) => {
      event.preventDefault();
      const id = Number(document.getElementById("claimFormGearId").value);
      const input = document.getElementById("claimFormQuantity");
      const raw = input.value.trim();
      const maximum = Number(input.max);
      if (!/^[1-9][0-9]*$/.test(raw) || !Number.isSafeInteger(Number(raw)) ||
          Number(raw) > maximum) {
        showAlert("claimModalError", `Error: Claim quantity must be between 1 and ${maximum}.`);
        return;
      }
      withBusy(document.getElementById("claimFormSubmit"), async () => {
        try {
          await apiFetch(`/api/gear/${id}/claim`, {
            method: "POST", body: JSON.stringify({ claimQuantity: Number(raw) }),
          });
          const tripId = state.currentTrip.id;
          closeModals();
          broadcastTrip(tripId);
          await openTrip(tripId, true);
          toast(`Claimed ${raw} of this item.`);
        } catch (err) {
          showAlert("claimModalError", err.message);
          if (err.status === 409) toast("The available quantity changed. Refresh and try again.", "error");
        }
      }, "Claiming…");
    });

    // Modal closing
    document.querySelectorAll("[data-close-modal]").forEach((btn) =>
      btn.addEventListener("click", closeModals)
    );
    document.getElementById("modalBackdrop").addEventListener("click", (e) => {
      if (e.target.id === "modalBackdrop") closeModals();
    });

    document.addEventListener("keydown", (event) => {
      const modal = document.querySelector("#modalBackdrop .modal:not(.hidden)");
      if (!modal) return;
      if (event.key === "Escape") {
        event.preventDefault();
        closeModals();
      } else if (event.key === "Tab") {
        const controls = [...modal.querySelectorAll(
          "button:not([disabled]), input:not([disabled]):not([type='hidden']), select:not([disabled]), textarea:not([disabled]), [tabindex='0']"
        )].filter((element) => element.offsetParent !== null);
        if (!controls.length) return;
        const first = controls[0];
        const last = controls[controls.length - 1];
        if (event.shiftKey && document.activeElement === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && document.activeElement === last) {
          event.preventDefault();
          first.focus();
        }
      }
    });

    // Connectivity events
    window.addEventListener("online", () => {
      updateNetworkIndicator();
      if (state.currentTrip) openTrip(state.currentTrip.id, true);
      else if (state.token) loadTrips();
      refreshNotificationBadge();
    });
    window.addEventListener("offline", updateNetworkIndicator);
    window.addEventListener("focus", () => {
      if (!isOffline() && state.token &&
          (!state.lastSync || Date.now() - state.lastSync > SYNC_INTERVAL_MS)) syncVisibleData();
    });
    window.addEventListener("storage", (event) => {
      if (event.key !== TOKEN_KEY && event.key !== USER_KEY) return;
      setTimeout(() => {
        const token = localStorage.getItem(TOKEN_KEY) || "";
        const user = readStored(USER_KEY);
        if (token === state.token && user?.id === state.user?.id) return;
        const previousToken = state.token;
        const previousId = userId();
        state.token = token;
        state.user = user;
        state.trips = [];
        state.currentTrip = null;
        state.savedCampsites = [];
        state.requestVersion++;
        tellWorkerToClear(previousToken);
        if (previousId && previousId !== Number(user?.id)) clearLocalPrivateCaches(previousId);
        window.CampBuddyMap?.onSignOut?.();
        closeModals();
        renderAuthOrApp();
      }, 0);
    });
    if (channel) channel.addEventListener("message", (event) => {
      const message = event.data;
      if (message?.type === "trip-changed" && message.userId === userId() &&
          !isOffline() && document.visibilityState === "visible") {
        if (state.currentTrip?.id === message.tripId) openTrip(message.tripId, true);
        else if (!state.currentTrip) loadTrips();
        refreshNotificationBadge();
      }
    });
  }

  function syncVisibleData() {
    if (!state.token || isOffline() || document.visibilityState !== "visible") return;
    if (document.querySelector("#modalBackdrop .modal:not(.hidden)")) return;
    if (state.currentTrip) openTrip(state.currentTrip.id, true);
    else loadTrips();
    refreshNotificationBadge();
  }

  async function checkOfflineShell() {
    const controller = navigator.serviceWorker.controller;
    if (!controller) {
      state.workerReady = false;
      return;
    }
    try {
      const status = await new Promise((resolve) => {
        const channel = new MessageChannel();
        const timer = setTimeout(() => {
          channel.port1.close();
          resolve(null);
        }, 1800);
        channel.port1.onmessage = (event) => {
          clearTimeout(timer);
          channel.port1.close();
          resolve(event.data);
        };
        controller.postMessage({ type: "CAMPBUDDY_SHELL_STATUS" }, [channel.port2]);
      });
      if (navigator.serviceWorker.controller !== controller) return;
      state.workerReady = status?.type === "CAMPBUDDY_SHELL_STATUS" &&
        status.version === 2 && status.ready === true;
    } catch (error) {
      state.workerReady = false;
      console.warn("Offline shell status check failed:", error);
    }
    if (!state.workerReady) setSyncStatus("Offline shell unavailable · check local map files", true);
    else if (!state.lastSync) setSyncStatus("Offline shell ready · open a trip to cache its details");
    window.CampBuddyMap?.onConnectivityChanged?.();
  }

  function registerServiceWorker() {
    if (!("serviceWorker" in navigator)) {
      setSyncStatus("Offline shell unavailable in this browser", true);
      return;
    }
    if (!navigator.serviceWorker.controller && !state.lastSync) {
      setSyncStatus("Preparing offline shell…", true);
    }
    // An offline reload may already be controlled even when register's update
    // check cannot reach the local server. Verify that worker immediately.
    if (navigator.serviceWorker.controller) checkOfflineShell();
    let readyTimer;
    navigator.serviceWorker.register("/sw.js").then(() => Promise.race([
      navigator.serviceWorker.ready,
      new Promise((resolve) => { readyTimer = setTimeout(() => resolve(null), 8000); }),
    ])).then((registration) => {
        if (!registration) {
          if (navigator.serviceWorker.controller) checkOfflineShell();
          else setSyncStatus("Offline shell unavailable · check local map files", true);
          return;
        }
        checkOfflineShell();
      }).catch((err) => {
        console.warn("Service worker registration skipped:", err);
        if (navigator.serviceWorker.controller) checkOfflineShell();
        else if (!state.lastSync) setSyncStatus("Offline shell unavailable", true);
      }).finally(() => clearTimeout(readyTimer));
    navigator.serviceWorker.addEventListener("controllerchange", checkOfflineShell);
  }

  function init() {
    Object.keys(localStorage).filter((key) => key === "campbuddy_trips_cache" ||
      key.startsWith("campbuddy_trip_detail_")).forEach((key) => localStorage.removeItem(key));
    bindEvents();
    registerServiceWorker();
    updateNetworkIndicator();
    renderAuthOrApp();
    syncTimer = window.setInterval(syncVisibleData, SYNC_INTERVAL_MS);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible" && !isOffline()) syncVisibleData();
    });
  }

  document.addEventListener("DOMContentLoaded", init);

  return {
    apiFetch,
    isOffline,
    isOfflineShellReady: () => state.workerReady,
    getCurrentUser: () => state.user,
    reloadCurrentTrip: () => state.currentTrip && openTrip(state.currentTrip.id, true),
  };
})();

