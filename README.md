# Camp Buddy — Offline Navigation & Group Trip Planner

**CMPE 131 Software Engineering I · Team W05**  
AJ Jebali · Charan Kalvakota · Kevin Higgins · Htut Aung

Camp Buddy is a locally hosted trip planner for coordinating people, shared gear, campsites, and map pins. The web server, API, SQLite database, and web app run on your own computer at **http://127.0.0.1:8000**. It uses Python 3.8 or newer with the standard library only; there is no `pip install` step. Leaflet 1.9.4 is served from files in `frontend/vendor/leaflet/`.

The **application is hosted locally**. On the first online map visit or when downloading a new offline area, the local server fetches USGS topographic tiles from The National Map. Downloaded areas and the app shell can then be used without a network connection in the same browser profile. Uncached map areas still require an internet connection.

## Start the app

From the project root on Fedora KDE, another Linux distribution, or macOS:

```bash
python3 start.py
```

On Windows, use a terminal where `python3` is installed and run the same command. If your Python installation provides the Windows launcher instead, `py -3 start.py` is equivalent. Open **http://127.0.0.1:8000** in a current Chrome, Edge, or Firefox browser. Press `Ctrl+C` in the terminal to stop the server.

`start.py` binds only to `127.0.0.1`; it refuses `CAMPBUDDY_HOST=0.0.0.0` or any other host. It enables the guarded local QA reset endpoint. The default port is 8000; `CAMPBUDDY_PORT` can select another local port if needed. No Python packages, cloud account, API key, or build command are required.

The first launch creates `backend/campbuddy.db`, enables SQLite WAL mode, and loads the default Table 1 fixtures **only if the users table is empty**. Later launches keep your existing database. To run against a separate database, set `CAMPBUDDY_DB` to its path before starting.

## Local Leaflet assets

Place Leaflet **1.9.4** at these exact paths before starting a new browser session:

```text
frontend/vendor/leaflet/leaflet.js
frontend/vendor/leaflet/leaflet.css
frontend/vendor/leaflet/images/marker-icon.png
frontend/vendor/leaflet/images/marker-icon-2x.png
frontend/vendor/leaflet/images/marker-shadow.png
```

`index.html` loads the CSS and JavaScript locally, `map.js` points Leaflet marker icons at the local image directory, and `sw.js` precaches all five assets. There are no CDN references in the app shell. After replacing frontend files, reload the page while online so the new service worker can install; wait for the map's offline-ready badge before testing an offline reload.

## Repeatable QA fixtures

All sample accounts use password **`TrailTest!2026`**.

| Table 1 role | User | Email | Access |
| --- | --- | --- | --- |
| A, T1 leader | Alex Morgan, ID 1 | `alex.morgan@campbuddy.test` | T1 only |
| B, T1 member | Sam Lee, ID 2 | `sam.lee@campbuddy.test` | T1 when invited |
| C, T2 leader | Mia Chen, ID 3 | `mia.chen@campbuddy.test` | T2 only |

The default reset places A and B in **T1, `Yosemite Weekend QA`**, dated November 20–22, 2026. C is the sole member of **T2, `Tahoe Separate Trip`**, dated November 27–29, 2026. T1 starts with unassigned **G1 `Tent` ×1**, **G2 `Sleeping Bags` ×4**, and **G3 `Camp Stove` ×1**. These IDs, names, memberships, quantities, and fixed dates support the PDF's Table 1 cases.

To reset from the UI, choose **QA Reset** in the top bar, select a preset or quick-reset button, and accept the confirmation dialog. The UI fetches a server-issued reset token and sends it with a same-origin JSON request. Reset deletes current app data and sessions; log in again afterward. The reset API is available only with `CAMPBUDDY_QA_MODE=1`, which `start.py` enables for its loopback-only server. Do not expose this QA launcher on a network.

The command-line seeder also works when the server is stopped:

```bash
python3 -m backend.seed_qa
python3 -m backend.seed_qa --no-invite-b
python3 -m backend.seed_qa --empty-t1-gear
python3 -m backend.seed_qa --empty-trips
python3 -m backend.seed_qa --preset ch_sample
```

- The default command restores exact Table 1, including Sam in T1 and G1–G3.
- `--no-invite-b` leaves Sam out of T1 for a fresh **AJ-03 Invite** demonstration.
- `--empty-t1-gear` keeps the selected preset's trips and users but starts without its sample gear for fresh-item cases such as AJ-04/AJ-06. It also works with the CH preset.
- `--empty-trips` keeps sample users but removes trips and gear so the next created trip receives ID 1, useful for CH-03.
- `--preset ch_sample` selects a **separate CH Console Sample** with Alex Morgan, Jordan, and Taylor; its single `Yosemite Weekend` trip includes a four-person tent, a first aid kit assigned to Taylor, and six packed water bottles assigned to Jordan. One of the three gear rows is packed, giving **33.3%** progress. `--preset ch-console` is an alias.

The UI's preset selector offers Table 1 and CH Console Sample, plus empty gear and empty trips options. Reset is destructive; back up `backend/campbuddy.db` first if you need to retain your own trips.

## Features and permissions

| Action | Who can do it |
| --- | --- |
| View a trip, its gear, members, pins, and attached campsite | Current trip members only |
| Create a trip | Any signed-in user; creator becomes its leader |
| Edit a trip, invite/remove members | That trip's leader only |
| Add a gear item, claim all or a partial quantity | Current trip members |
| Edit or delete a gear item | That trip's leader only |
| Mark packed / Undo/Unpack | Assigned gear owner only |
| Unclaim gear | Assigned owner or trip leader |
| Add a shared map pin | Current trip members |
| Delete a map pin | Pin creator or trip leader |
| Attach a campsite to a trip | Current trip members |
| Save or unsave a campsite | Signed-in user; personal list only |
| Change notification preferences | Signed-in user; personal settings only |

A partial claim splits the original unassigned gear row into a remaining unassigned quantity and a newly assigned row. Refresh another browser tab to observe changes immediately, or leave it open for the app's sync polling. Destructive member, gear, pin, offline-area, and QA reset actions ask for confirmation where applicable.

Saved Campsites closes **Product Backlog #29**: a user can save or remove a campsite from search and open **Saved Campsites**; the trip attachment remains separate. Notification Preferences closes **Product Backlog #31**: switches for gear added, gear claimed/packed, trip updates (including pins), and invitations control which new notifications are delivered. Preference changes do not remove old notices; users can mark them read. Removing a member deletes that member's notifications for the trip.

### New personal-data endpoints

All endpoints below require `Authorization: Bearer <token>`. Send `application/json` for POST and PATCH request bodies; DELETE needs no body.

| Method and path | Purpose |
| --- | --- |
| `GET /api/saved-campsites` | List the signed-in user's saved campsite records |
| `POST /api/saved-campsites` | Save `{"campsiteId":"..."}` for that user |
| `DELETE /api/saved-campsites/{campsiteId}` | Remove that user's saved campsite |
| `GET /api/notifications/preferences` | Read the four notification switches |
| `PATCH /api/notifications/preferences` | Set one or more Boolean keys: `gearAdded`, `gearClaimedPacked`, `tripUpdates`, `invitations` |

The rest of the app uses local `/api/auth`, `/api/trips`, `/api/gear`, `/api/pins`, `/api/campsites`, `/api/notifications`, and `/api/map/tile` routes. The tile proxy accepts only bounded numeric tile coordinates for the fixed USGS Topo service; it is not a general URL fetch endpoint.

## Run automated tests

```bash
python3 tests/run_tests.py
```

The test runner starts its own loopback server and temporary SQLite database. It keeps the 11 existing grouped checks for AJ/CH/HT and API-backed KH cases and adds **nine security, concurrency, migration, and regression suites**. It does not reset your regular `backend/campbuddy.db` or require live USGS access. Test assertions use the server-issued QA reset token and same-origin header. A passing API suite does not replace the browser-only KH-01 and KH-04–KH-07 map checks below.

The PDF has **32 planned case IDs**: AJ-01–AJ-08, CH-01–CH-08, KH-01–KH-08, and HT-01–HT-08. Use the exact Table 1 fixtures or the indicated clean/CH preset for each scenario. Run the browser-specific map cases manually and record their actual results on the test sheet.

## Browser demo and real offline checklist

Use a normal browser window for Alex and a separate private window for Sam when demonstrating two sessions. Separate profiles have separate service workers and tile caches. First, load T1 online in each window, share a pin or claim gear in one window, and use **Refresh** or the sync indicator in the other to show updates. T2 should never appear in Alex's or Sam's trip list.

For **KH-01/KH-04–KH-07**, perform the network test in the **same browser profile** that downloaded the tiles:

1. With internet available and the local server running, open T1 → **USGS Map & Offline**. Verify that the local Leaflet files load and USGS terrain/contours appear. If demonstrating the shared pin, create **Upper Pines Basecamp** at `37.7381, -119.5668` with a note, then refresh the member's T1 map.
2. Select **Yosemite Valley (Upper Pines)**, leave the suggested zoom range or choose a smaller area, and click **Download Area**. Wait for **100%** and **Offline Map Available (Cached)**. The worker checks that the app shell and all local Leaflet assets are cached before showing that readiness badge.
3. In the browser's DevTools **Network** panel, select **Offline**. **Reload the whole page while Offline**. From the cached trip list, reopen T1 and its map. Confirm **Offline Mode Using Cached Map**, readable cached USGS tiles, local marker icons, the green cached boundary, and any previously synced shared pins and campsite marker. This checks the app shell, JSON snapshot, and tile cache together.
4. Pan outside the cached boundary or zoom beyond its downloaded levels. Confirm **Map Area Not Downloaded for Offline Use** and a visible placeholder for uncached tiles. Return to the cached boundary and check that those tiles remain available.
5. Reconnect. Select **Half Dome Backcountry**, start **Download Area**, then click **Simulate Network Drop (Test KH-07)** while progress is running. Confirm **Download interrupted network connection lost** and **Incomplete / Failed**; a partial area must not receive the cached-ready badge. Use **Retry** after reconnecting.

The top-bar **Simulate Offline** button previews read-only offline behavior but does not cut the browser's network connection or prove a full offline reload. Use DevTools Offline for KH-05. New tile downloads require USGS connectivity; saved areas are device- and browser-profile-specific. Clearing site data or **Clear Browser Offline Map Cache** removes them. Browser storage quota or cache eviction may mark an area incomplete, in which case reconnect and retry the download.

## Data and security notes

- Passwords use salted PBKDF2-HMAC-SHA256 hashes. Session bearer tokens are random, stored in SQLite only as SHA-256 digests, expire after seven days, and are revoked at logout. A server-side reset revokes all sessions. The browser keeps its own token in localStorage for the local demo.
- Every trip-scoped API checks current membership. Trip leaders alone may edit/delete gear and change trip membership/details; assigned owners alone may pack/unpack. Write requests start an SQLite `BEGIN IMMEDIATE` transaction before authentication and ownership reads, so competing claims, removal, and pack operations serialize. SQLite uses WAL and a busy timeout.
- Offline area metadata is scoped by user and trip in SQLite. The browser's downloaded tiles are stored in user/trip/area caches, and app JSON is cached per bearer-token digest. A cached area is checked for every required tile before the UI calls it available.
- QA reset is a development feature protected by loopback binding, QA mode, a same-origin check, `application/json`, a server-issued reset token, and a UI confirmation. Local software with access to the same browser profile or loopback server is outside the app's remote-user isolation model.
- Static serving is confined to `frontend/`. The USGS tile proxy checks zoom/x/y bounds, upstream image type/size, redirects, timeouts, and concurrent fetch count.

### USGS map source and acknowledgment

Map tiles are requested from **USGS The National Map's USGS Topo** service by the fixed local proxy route. The map's Leaflet attribution identifies USGS The National Map. The [USGS terms for The National Map services and data](https://www.usgs.gov/faqs/what-are-terms-uselicensing-map-services-and-data-national-map) state that those services and data are free and in the public domain and request this acknowledgment when citing, copying, or reprinting derived products or data:

> Map services and data available from U.S. Geological Survey, National Geospatial Program.

Keep that acknowledgment and the map attribution in screenshots, presentations, and exported work. The first tile request and each new offline-area download need internet access to the USGS service, even though the Camp Buddy application itself is served only from `127.0.0.1`.

## Project layout

```text
start.py                         Loopback launcher; enables guarded QA mode
backend/db.py                    Schema, migration, SQLite, password/session helpers
backend/seed_qa.py               Table 1 and CH sample fixtures
backend/server.py                API, static files, bounded USGS tile proxy
backend/data/campsites.json      Bundled campsite catalog
frontend/index.html              Single-page UI and dialogs
frontend/styles.css              Responsive visual design
frontend/app.js                  Auth, trips, gear, campsites, notifications, sync
frontend/map.js                  Map, shared pins, personal offline area downloads
frontend/sw.js                   Offline shell and session-scoped trip JSON cache
frontend/vendor/leaflet/         Five locally hosted Leaflet 1.9.4 files listed above
tests/run_tests.py                API/security/concurrency integration runner
```
