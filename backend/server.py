"""Camp Buddy local HTTP API using the Python standard library.

Every write transaction starts before authorization and owns all related changes.
The application binds only to 127.0.0.1.
"""
from __future__ import annotations

import json
import mimetypes
import os
import re
import secrets
import sqlite3
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend.db import (
    ALLOWED_GEAR_CATEGORIES, ALLOWED_PIN_TYPES, find_campsite_by_id,
    get_connection, guess_coordinates, hash_password, init_db,
    is_valid_email, load_campsites, session_expiry, session_token_hash,
    strict_finite_float, strict_json_int, utc_now, validate_date_range,
    verify_password,
)
from backend.seed_qa import reset_qa_fixtures

FRONTEND_DIR = ROOT_DIR / "frontend"
USGS_TILE_TEMPLATE = "https://basemap.nationalmap.gov/arcgis/rest/services/USGSTopo/MapServer/tile/{z}/{y}/{x}"
TILE_FETCH_SLOTS = threading.BoundedSemaphore(6)
MAX_TILE_BYTES = 1024 * 1024
MAX_BODY_BYTES = 2 * 1024 * 1024
SESSION_TOKEN_LIMIT = 256
PREF_KEYS = {
    "gearAdded": "gear_added",
    "gearClaimedPacked": "gear_claimed_packed",
    "tripUpdates": "trip_updates",
    "invitations": "invitations",
}


class APIError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def notify_trip_members(conn, trip_id: int, actor_user_id: int, message: str,
                        event_type: str = "gear_added",
                        recipient_user_id: int | None = None) -> None:
    """Notify current members whose preferences allow this category."""
    if event_type not in PREF_KEYS.values():
        raise ValueError("Unknown notification event type")
    conn.execute("""
        INSERT INTO notifications (trip_id, recipient_user_id, message, is_read, created_at)
        SELECT tm.trip_id, tm.user_id, ?, 0, ?
        FROM trip_members AS tm
        LEFT JOIN notification_preferences AS p ON p.user_id = tm.user_id
        WHERE tm.trip_id = ? AND tm.user_id != ?
          AND (? IS NULL OR tm.user_id = ?)
          AND COALESCE(CASE ?
              WHEN 'gear_added' THEN p.gear_added
              WHEN 'gear_claimed_packed' THEN p.gear_claimed_packed
              WHEN 'trip_updates' THEN p.trip_updates
              WHEN 'invitations' THEN p.invitations END, 1) = 1
    """, (message, utc_now(), trip_id, actor_user_id,
          recipient_user_id, recipient_user_id, event_type))


def _preferences(conn, user_id: int) -> dict:
    row = conn.execute("SELECT * FROM notification_preferences WHERE user_id = ?", (user_id,)).fetchone()
    return {api_key: bool(row[column]) if row else True
            for api_key, column in PREF_KEYS.items()}


def _positive_int(value, label: str, maximum: int = 2**31 - 1) -> int:
    try:
        return strict_json_int(value, label, minimum=1, maximum=maximum)
    except ValueError as exc:
        raise APIError(400, f"Error: {label} must be a whole number of at least 1.") from exc


def _path_id(raw: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,17}", raw):
        raise APIError(404, "Error: Resource not found.")
    return int(raw)


def _is_under(path: Path, root: Path) -> bool:
    """Path.is_relative_to with a Python 3.8 compatible fallback."""
    try:
        return path.is_relative_to(root)
    except AttributeError:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False


class _NoCrossHostRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        source = urllib.parse.urlsplit(request.full_url)
        target = urllib.parse.urlsplit(newurl)
        if target.scheme != "https" or target.hostname != source.hostname:
            raise urllib.error.HTTPError(newurl, 502, "Unexpected tile redirect", headers, fp)
        return super().redirect_request(request, fp, code, msg, headers, newurl)


TILE_OPENER = urllib.request.build_opener(_NoCrossHostRedirect)


def serialize_user(row) -> dict:
    return {
        "profileId": row["id"],
        "id": row["id"],
        "name": row["name"],
        "email": row["email"],
    }


def compute_gear_payload(conn, trip_id: int, filter_mode: str = "all", member_id: int | None = None, current_user_id: int | None = None) -> dict:
    rows = conn.execute(
        """
        SELECT g.*, u.name AS assigned_name, c.name AS created_by_name
        FROM gear_items g
        LEFT JOIN users u ON g.assigned_user_id = u.id
        LEFT JOIN users c ON g.created_by_user_id = c.id
        WHERE g.trip_id = ?
        ORDER BY g.id ASC
        """,
        (trip_id,),
    ).fetchall()

    all_items = []
    name_counts: dict[str, list[str]] = {}
    total = 0
    unassigned = 0
    assigned = 0
    packed = 0

    for r in rows:
        total += 1
        st = r["status"]
        if st == "UNASSIGNED":
            unassigned += 1
        elif st == "ASSIGNED":
            assigned += 1
        elif st == "PACKED":
            packed += 1

        norm = r["item_name"].strip().lower()
        name_counts.setdefault(norm, []).append(r["item_name"])

        all_items.append(
            {
                "id": r["id"],
                "tripId": r["trip_id"],
                "itemName": r["item_name"],
                "quantity": r["quantity"],
                "category": r["category"],
                "notes": r["notes"],
                "status": st,
                "assignedUserId": r["assigned_user_id"],
                "assignedUserName": r["assigned_name"],
                "createdByUserId": r["created_by_user_id"],
                "createdByName": r["created_by_name"],
                "createdAt": r["created_at"],
            }
        )

    duplicate_warnings = []
    for norm, names in name_counts.items():
        if len(names) > 1:
            duplicate_warnings.append(
                f'Duplicate gear item detected: "{names[0]}" appears {len(names)} times.'
            )

    filtered = []
    for item in all_items:
        if filter_mode == "mine" and item["assignedUserId"] != current_user_id:
            continue
        elif filter_mode == "unassigned" and item["status"] != "UNASSIGNED":
            continue
        elif filter_mode == "assigned" and item["status"] != "ASSIGNED":
            continue
        elif filter_mode == "packed" and item["status"] != "PACKED":
            continue
        if member_id is not None and item["assignedUserId"] != member_id:
            continue
        filtered.append(item)

    progress_pct = round((packed / total) * 100.0, 1) if total > 0 else 0.0
    missing_items = [i for i in all_items if i["status"] == "UNASSIGNED"]
    not_packed_items = [i for i in all_items if i["status"] == "ASSIGNED"]

    return {
        "items": filtered,
        "allItemsCount": total,
        "summary": {
            "total": total,
            "unassigned": unassigned,
            "assigned": assigned,
            "packed": packed,
            "progressPercent": progress_pct,
        },
        "missingItems": missing_items,
        "notPackedItems": not_packed_items,
        "duplicateWarnings": duplicate_warnings,
    }


def serialize_trip_detail(conn, trip_row, current_user_id: int) -> dict:
    trip_id = trip_row["id"]
    members = conn.execute(
        """
        SELECT u.id, u.name, u.email, tm.role, tm.joined_at
        FROM trip_members tm
        JOIN users u ON tm.user_id = u.id
        WHERE tm.trip_id = ?
        ORDER BY CASE WHEN tm.role = 'leader' THEN 0 ELSE 1 END, u.name ASC
        """,
        (trip_id,),
    ).fetchall()

    leader = conn.execute("SELECT id, name, email FROM users WHERE id = ?", (trip_row["leader_id"],)).fetchone()
    gear_payload = compute_gear_payload(conn, trip_id, current_user_id=current_user_id)

    pins = conn.execute(
        """
        SELECT p.*, u.name AS creator_name
        FROM map_pins p
        JOIN users u ON p.created_by_user_id = u.id
        WHERE p.trip_id = ?
        ORDER BY p.id ASC
        """,
        (trip_id,),
    ).fetchall()

    offline_areas = conn.execute(
        """
        SELECT * FROM offline_areas
        WHERE trip_id = ? AND user_id = ?
        ORDER BY updated_at DESC
        """,
        (trip_id, current_user_id),
    ).fetchall()

    attached_campsite = find_campsite_by_id(trip_row["attached_campsite_id"])

    return {
        "id": trip_row["id"],
        "tripName": trip_row["trip_name"],
        "location": trip_row["location"],
        "startDate": trip_row["start_date"],
        "endDate": trip_row["end_date"],
        "leaderId": trip_row["leader_id"],
        "leaderName": leader["name"] if leader else "Unknown",
        "isLeader": trip_row["leader_id"] == current_user_id,
        "centerLat": trip_row["center_lat"],
        "centerLng": trip_row["center_lng"],
        "attachedCampsite": attached_campsite,
        "members": [
            {
                "id": m["id"],
                "profileId": m["id"],
                "name": m["name"],
                "email": m["email"],
                "role": m["role"],
                "isLeader": m["id"] == trip_row["leader_id"],
            }
            for m in members
        ],
        "gear": gear_payload,
        "pins": [
            {
                "id": p["id"],
                "tripId": p["trip_id"],
                "title": p["title"],
                "pointType": p["point_type"],
                "latitude": p["latitude"],
                "longitude": p["longitude"],
                "notes": p["notes"],
                "createdById": p["created_by_user_id"],
                "createdByName": p["creator_name"],
                "createdAt": p["created_at"],
            }
            for p in pins
        ],
        "offlineAreas": [
            {
                "id": a["id"],
                "tripId": a["trip_id"],
                "name": a["name"],
                "bounds": {
                    "south": a["south"],
                    "west": a["west"],
                    "north": a["north"],
                    "east": a["east"],
                },
                "minZoom": a["min_zoom"],
                "maxZoom": a["max_zoom"],
                "tileCount": a["tile_count"],
                "sizeMb": a["size_mb"],
                "status": a["status"],
                "updatedAt": a["updated_at"],
            }
            for a in offline_areas
        ],
    }


class CampBuddyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "CampBuddy"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, format, *args):
        if os.environ.get("CAMPBUDDY_QUIET") != "1":
            super().log_message(format, *args)

    def send_json(self, status: int, data: dict | list) -> None:
        raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(raw)

    def _origin(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    def _check_host_and_origin(self, reset: bool = False) -> None:
        host = self.headers.get("Host", "").lower()
        if host != f"127.0.0.1:{self.server.server_port}":
            raise APIError(403, "Error: Use the local Camp Buddy address.")
        origin = self.headers.get("Origin")
        if reset and origin != self._origin():
            raise APIError(403, "Error: QA reset must come from Camp Buddy.")
        if origin and origin != self._origin():
            raise APIError(403, "Error: Request must come from Camp Buddy.")
        if self.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
            raise APIError(403, "Error: Request must come from Camp Buddy.")

    def read_json(self, required_json: bool = False) -> dict:
        size = self.headers.get("Content-Length")
        if size is None:
            if required_json:
                raise APIError(411, "Error: A JSON request body is required.")
            return {}
        if not re.fullmatch(r"[0-9]{1,8}", size):
            raise APIError(400, "Error: Invalid Content-Length header.")
        count = int(size)
        if count > MAX_BODY_BYTES:
            self.close_connection = True
            raise APIError(413, "Error: Payload too large.")
        if required_json or count:
            if self.headers.get_content_type().lower() != "application/json":
                self.close_connection = True
                raise APIError(415, "Error: Send application/json.")
        if not count:
            return {}
        try:
            data = self.rfile.read(count)
        except (TimeoutError, OSError) as exc:
            self.close_connection = True
            raise APIError(408, "Error: Timed out reading request body.") from exc
        if len(data) != count:
            self.close_connection = True
            raise APIError(400, "Error: Incomplete request body.")
        def reject_constant(value):
            raise ValueError("Nonfinite JSON number")
        try:
            parsed = json.loads(data.decode("utf-8"), parse_constant=reject_constant)
            if not isinstance(parsed, dict):
                raise TypeError("Expected object")
            # Reject lone surrogates and excessive nesting before SQLite or response encoding.
            json.dumps(parsed, ensure_ascii=False, allow_nan=False).encode("utf-8")
            return parsed
        except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
            raise APIError(400, "Error: Malformed JSON request body.") from exc

    def get_auth_token(self) -> str | None:
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        token = auth[7:].strip()
        return token if 1 <= len(token) <= SESSION_TOKEN_LIMIT else None

    def require_auth(self, conn):
        token = self.get_auth_token()
        if not token:
            raise APIError(401, "Error: Authentication required.")
        row = conn.execute("""
            SELECT u.id, u.name, u.email FROM sessions s
            JOIN users u ON s.user_id = u.id
            WHERE s.token_hash = ? AND s.expires_at > ?
        """, (session_token_hash(token), utc_now())).fetchone()
        if not row:
            raise APIError(401, "Error: Invalid or expired session token.")
        return row, token

    def get_trip_and_check_member(self, conn, trip_id: int, user_id: int,
                                  leader_only: bool = False):
        trip = conn.execute("""
            SELECT t.* FROM trips t JOIN trip_members tm ON tm.trip_id = t.id
            WHERE t.id = ? AND tm.user_id = ?
        """, (trip_id, user_id)).fetchone()
        if not trip:
            raise APIError(403, "Error: Access denied. You are not a member of this trip.")
        if leader_only and trip["leader_id"] != user_id:
            raise APIError(403, "Error: Only the trip leader can perform this action.")
        return trip

    def _with_connection(self, writing: bool, handler):
        conn = get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE" if writing else "BEGIN")
            result = handler(conn)
            conn.execute("COMMIT")
            return result
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _request(self):
        try:
            path = urllib.parse.urlsplit(self.path).path
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            is_reset = path == "/api/dev/reset" and self.command == "POST"
            if is_reset and self.headers.get_content_type().lower() != "application/json":
                raise APIError(415, "Error: Send application/json.")
            self._check_host_and_origin(reset=is_reset)
            if self.command == "OPTIONS":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.command == "GET":
                if path.startswith("/api/map/tile/"):
                    self.serve_tile(path)
                    return
                if not path.startswith("/api/"):
                    self.serve_static(path)
                    return
                if path == "/api/health":
                    self.send_json(200, {"status": "ok", "service": "Camp Buddy Local Server"})
                    return
                if path == "/api/dev/reset-token":
                    if not getattr(self.server, "qa_mode", False):
                        raise APIError(404, "Error: Endpoint not found.")
                    self.send_json(200, {"resetToken": self.server.reset_token})
                    return
                result = self._with_connection(False, lambda c: self.handle_api_get(c, path, query))
            elif self.command in ("POST", "PATCH", "DELETE"):
                data = self.read_json(required_json=is_reset)
                result = self._with_connection(True,
                    lambda c: self.handle_api_write(c, self.command, path, data))
            else:
                raise APIError(405, "Error: Method not allowed.")
            self.send_json(*result)
        except APIError as exc:
            self.send_json(exc.status, {"error": exc.message})
        except sqlite3.IntegrityError:
            self.send_json(409, {"error": "Error: Conflicting data. Refresh and retry."})
        except sqlite3.OperationalError as exc:
            self.log_error("SQLite operation failed: %s", exc)
            status = 503 if "locked" in str(exc).lower() or "busy" in str(exc).lower() else 500
            self.send_json(status, {"error": "Error: Database temporarily unavailable."})
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as exc:
            self.log_error("Unexpected request error: %s", exc)
            self.send_json(500, {"error": "Error: Request could not be completed."})

    do_GET = do_POST = do_PATCH = do_DELETE = do_OPTIONS = _request

    def serve_static(self, path: str) -> None:
        rel = "index.html" if path in ("", "/") else urllib.parse.unquote(path.lstrip("/"))
        if rel.startswith("/") or "\\" in rel or "\x00" in rel:
            raise APIError(404, "Error: File not found.")
        root = FRONTEND_DIR.resolve()
        target = (root / rel).resolve()
        if not _is_under(target, root) or not target.is_file():
            # Preserve frontend navigation while keeping file requests confined to the root.
            if rel in ("trips", "dashboard") or re.fullmatch(r"trips/[0-9]{1,18}", rel):
                target = root / "index.html"
            else:
                raise APIError(404, "Error: File not found.")
        content = target.read_bytes()
        mime, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".js":
            mime = "application/javascript; charset=utf-8"
        elif target.suffix == ".css":
            mime = "text/css; charset=utf-8"
        elif target.suffix == ".html":
            mime = "text/html; charset=utf-8"
        elif not mime:
            mime = "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        if target.name == "sw.js":
            self.send_header("Service-Worker-Allowed", "/")
        self.end_headers()
        self.wfile.write(content)

    def serve_tile(self, path: str) -> None:
        match = re.fullmatch(r"/api/map/tile/([0-9]{1,2})/([0-9]{1,5})/([0-9]{1,5})", path)
        if not match:
            raise APIError(400, "Error: Invalid map tile coordinates.")
        z, y, x = map(int, match.groups())
        if z < 0 or z > 16 or x >= 2**z or y >= 2**z:
            raise APIError(400, "Error: Invalid map tile coordinates.")
        if not TILE_FETCH_SLOTS.acquire(blocking=False):
            raise APIError(503, "Error: Map tile service is busy. Retry shortly.")
        try:
            url = USGS_TILE_TEMPLATE.format(z=z, y=y, x=x)
            req = urllib.request.Request(url, headers={"User-Agent": "CampBuddy-CMPE131-LocalApp/1.0"})
            with TILE_OPENER.open(req, timeout=8) as upstream:
                mime = upstream.headers.get_content_type().lower()
                if mime not in {"image/jpeg", "image/png", "image/webp"}:
                    raise ValueError("Unexpected tile MIME type")
                advertised = upstream.headers.get("Content-Length")
                if advertised and advertised.isdigit() and int(advertised) > MAX_TILE_BYTES:
                    raise ValueError("Tile too large")
                body = upstream.read(MAX_TILE_BYTES + 1)
                if len(body) > MAX_TILE_BYTES:
                    raise ValueError("Tile too large")
                if mime == "image/jpeg" and not body.startswith(b"\xff\xd8"):
                    raise ValueError("Invalid JPEG tile")
                if mime == "image/png" and not body.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise ValueError("Invalid PNG tile")
                if mime == "image/webp" and not (body.startswith(b"RIFF") and body[8:12] == b"WEBP"):
                    raise ValueError("Invalid WebP tile")
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
        except (urllib.error.URLError, OSError, ValueError):
            raise APIError(502, "Error: USGS map tile unavailable.") from None
        finally:
            TILE_FETCH_SLOTS.release()

    def handle_api_get(self, conn, path: str, query: dict):
        user, _ = self.require_auth(conn)
        uid = user["id"]
        if path == "/api/auth/me":
            return 200, {"user": serialize_user(user)}
        if path == "/api/trips":
            trips = []
            for row in conn.execute("""
                SELECT t.*, u.name AS leader_name,
                    (SELECT COUNT(*) FROM trip_members m2 WHERE m2.trip_id = t.id) AS member_count
                FROM trips t JOIN trip_members m ON m.trip_id = t.id
                JOIN users u ON u.id = t.leader_id
                WHERE m.user_id = ? ORDER BY t.start_date ASC, t.id ASC
            """, (uid,)):
                gear = compute_gear_payload(conn, row["id"], current_user_id=uid)
                trips.append({
                    "id": row["id"], "tripName": row["trip_name"],
                    "location": row["location"], "startDate": row["start_date"],
                    "endDate": row["end_date"], "leaderId": row["leader_id"],
                    "leaderName": row["leader_name"], "isLeader": row["leader_id"] == uid,
                    "memberCount": row["member_count"], "centerLat": row["center_lat"],
                    "centerLng": row["center_lng"],
                    "attachedCampsite": find_campsite_by_id(row["attached_campsite_id"]),
                    "packingSummary": gear["summary"],
                })
            return 200, {"trips": trips}

        match = re.fullmatch(r"/api/trips/([0-9]+)/gear", path)
        if match:
            trip_id = _path_id(match.group(1))
            self.get_trip_and_check_member(conn, trip_id, uid)
            filter_mode = query.get("filter", ["all"])[0]
            if filter_mode not in {"all", "mine", "unassigned", "assigned", "packed"}:
                raise APIError(400, "Error: Invalid gear filter.")
            member_id_raw = query.get("memberId", [None])[0]
            member_id = _path_id(member_id_raw) if member_id_raw else None
            return 200, compute_gear_payload(conn, trip_id, filter_mode, member_id, uid)
        match = re.fullmatch(r"/api/trips/([0-9]+)/pins", path)
        if match:
            trip_id = _path_id(match.group(1))
            self.get_trip_and_check_member(conn, trip_id, uid)
            rows = conn.execute("""
                SELECT p.*, u.name AS creator_name FROM map_pins p
                JOIN users u ON u.id = p.created_by_user_id
                WHERE p.trip_id = ? ORDER BY p.id
            """, (trip_id,))
            return 200, {"pins": [{
                "id": p["id"], "tripId": p["trip_id"], "title": p["title"],
                "pointType": p["point_type"], "latitude": p["latitude"],
                "longitude": p["longitude"], "notes": p["notes"],
                "createdById": p["created_by_user_id"], "createdByName": p["creator_name"],
                "createdAt": p["created_at"],
            } for p in rows]}
        match = re.fullmatch(r"/api/trips/([0-9]+)", path)
        if match:
            trip_id = _path_id(match.group(1))
            trip = self.get_trip_and_check_member(conn, trip_id, uid)
            return 200, {"trip": serialize_trip_detail(conn, trip, uid)}
        if path == "/api/campsites":
            q = (query.get("q", [""])[0] or "").strip().lower()
            amenity = (query.get("amenity", [""])[0] or "").strip().lower()
            result = []
            for site in load_campsites():
                if q:
                    searchable = " ".join(str(site.get(key, "")) for key in
                                          ("name", "park", "location", "description")).lower()
                    if q not in searchable:
                        continue
                if amenity and amenity not in [a.lower() for a in site.get("amenities", [])]:
                    continue
                result.append(site)
            return 200, {"campsites": result}
        if path == "/api/saved-campsites":
            ids = [row["campsite_id"] for row in conn.execute(
                "SELECT campsite_id FROM saved_campsites WHERE user_id = ? ORDER BY saved_at DESC, campsite_id", (uid,))]
            sites = [find_campsite_by_id(site_id) for site_id in ids]
            return 200, {"campsites": [site for site in sites if site]}
        if path == "/api/notifications/preferences":
            return 200, {"preferences": _preferences(conn, uid)}
        if path == "/api/notifications":
            unread_count = conn.execute("""
                SELECT COUNT(*) FROM notifications n
                JOIN trip_members m ON m.trip_id = n.trip_id
                    AND m.user_id = n.recipient_user_id
                WHERE n.recipient_user_id = ? AND n.is_read = 0
            """, (uid,)).fetchone()[0]
            rows = conn.execute("""
                SELECT n.*, t.trip_name FROM notifications n
                JOIN trips t ON n.trip_id = t.id
                JOIN trip_members m ON m.trip_id = n.trip_id AND m.user_id = n.recipient_user_id
                WHERE n.recipient_user_id = ? ORDER BY n.id DESC LIMIT 100
            """, (uid,)).fetchall()
            return 200, {
                "unreadCount": unread_count,
                "notifications": [{"id": n["id"], "tripId": n["trip_id"],
                                   "tripName": n["trip_name"], "message": n["message"],
                                   "isRead": bool(n["is_read"]), "createdAt": n["created_at"]}
                                  for n in rows],
            }
        raise APIError(404, "Error: Endpoint not found.")

    def handle_api_write(self, conn, method: str, path: str, data: dict):
        if method == "POST" and path == "/api/dev/reset":
            if not getattr(self.server, "qa_mode", False):
                raise APIError(404, "Error: Endpoint not found.")
            sent_token = self.headers.get("X-CampBuddy-Reset-Token", "")
            if not secrets.compare_digest(sent_token, self.server.reset_token):
                raise APIError(403, "Error: Invalid QA reset token.")
            invite_b = data.get("invite_b", True)
            empty_gear = data.get("empty_t1_gear", False)
            empty_trips = data.get("empty_trips", False)
            preset = data.get("preset", "table1")
            if any(type(flag) is not bool for flag in (invite_b, empty_gear, empty_trips)):
                raise APIError(400, "Error: QA reset options must be true or false.")
            if preset not in ("table1", "ch_sample"):
                raise APIError(400, "Error: Unknown QA fixture preset.")
            result = reset_qa_fixtures(invite_b=invite_b, preset=preset,
                empty_t1_gear=empty_gear, empty_trips=empty_trips, conn=conn)
            return 200, result

        if method == "POST" and path == "/api/auth/register":
            name = data.get("name")
            email = data.get("email")
            password = data.get("password")
            confirm = data.get("confirmPassword")
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
                raise APIError(400, "Error: Name is required to create an account.")
            if not isinstance(email, str) or not is_valid_email(email):
                raise APIError(400, "Error: Enter a valid email address.")
            if not isinstance(password, str) or not 6 <= len(password) <= 256:
                raise APIError(400, "Error: Password must be at least 6 characters.")
            if not isinstance(confirm, str) or password != confirm:
                raise APIError(400, "Error: Passwords do not match.")
            email = email.strip().lower()
            if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
                raise APIError(409, "Error: An account already exists with that email.")
            now = utc_now()
            created = conn.execute("""
                INSERT INTO users (name, email, password_hash, created_at)
                VALUES (?, ?, ?, ?)
            """, (name.strip(), email, hash_password(password), now))
            token = secrets.token_urlsafe(32)
            conn.execute("INSERT INTO sessions (token_hash,user_id,created_at,expires_at) VALUES (?,?,?,?)",
                         (session_token_hash(token), created.lastrowid, now, session_expiry(now)))
            row = conn.execute("SELECT id,name,email FROM users WHERE id = ?", (created.lastrowid,)).fetchone()
            return 201, {"user": serialize_user(row), "token": token}

        if method == "POST" and path == "/api/auth/login":
            email, password = data.get("email"), data.get("password")
            if not isinstance(email, str) or not isinstance(password, str) or len(password) > 256:
                raise APIError(401, "Invalid email or password.")
            row = conn.execute("SELECT * FROM users WHERE email = ?", (email.strip().lower(),)).fetchone()
            # The public error does not identify whether an address exists.
            dummy = "pbkdf2_sha256$00000000000000000000000000000000$0000000000000000000000000000000000000000000000000000000000000000"
            valid = verify_password(password, row["password_hash"] if row else dummy)
            if not row or not valid:
                raise APIError(401, "Invalid email or password.")
            now = utc_now()
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
            token = secrets.token_urlsafe(32)
            conn.execute("INSERT INTO sessions (token_hash,user_id,created_at,expires_at) VALUES (?,?,?,?)",
                         (session_token_hash(token), row["id"], now, session_expiry(now)))
            return 200, {"user": serialize_user(row), "token": token}

        user, token = self.require_auth(conn)
        uid = user["id"]
        if method == "POST" and path == "/api/auth/logout":
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (session_token_hash(token),))
            return 200, {"message": "Logged out successfully."}
        if method == "POST" and path == "/api/notifications/read":
            conn.execute("UPDATE notifications SET is_read = 1 WHERE recipient_user_id = ?", (uid,))
            return 200, {"status": "ok"}
        if method == "PATCH" and path == "/api/notifications/preferences":
            if not data or any(key not in PREF_KEYS or type(value) is not bool
                               for key, value in data.items()):
                raise APIError(400, "Error: Choose valid notification preferences.")
            preferences = _preferences(conn, uid)
            preferences.update(data)
            vals = [int(preferences[k]) for k in PREF_KEYS]
            conn.execute("""
                INSERT INTO notification_preferences
                  (user_id, gear_added, gear_claimed_packed, trip_updates, invitations)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET gear_added = excluded.gear_added,
                    gear_claimed_packed = excluded.gear_claimed_packed,
                    trip_updates = excluded.trip_updates, invitations = excluded.invitations
            """, (uid, *vals))
            return 200, {"preferences": preferences}
        if path.startswith("/api/saved-campsites"):
            if method == "POST" and path == "/api/saved-campsites":
                campsite_id = data.get("campsiteId")
                if not isinstance(campsite_id, str):
                    raise APIError(400, "Error: Choose a valid campsite.")
                campsite = find_campsite_by_id(campsite_id)
                if not campsite:
                    raise APIError(404, "Error: Campsite not found.")
                conn.execute("INSERT OR IGNORE INTO saved_campsites(user_id,campsite_id,saved_at) VALUES(?,?,?)",
                             (uid, campsite_id, utc_now()))
                return 200, {"campsite": campsite, "saved": True}
            match = re.fullmatch(r"/api/saved-campsites/([A-Za-z0-9_-]{1,100})", path)
            if method == "DELETE" and match:
                cursor = conn.execute("DELETE FROM saved_campsites WHERE user_id = ? AND campsite_id = ?",
                                      (uid, match.group(1)))
                if not cursor.rowcount:
                    raise APIError(404, "Error: Saved campsite not found.")
                return 200, {"status": "deleted"}
        if method == "POST":
            return self._write_post(conn, path, data, user)
        if method == "PATCH":
            return self._write_patch(conn, path, data, user)
        if method == "DELETE":
            return self._write_delete(conn, path, user)
        raise APIError(404, "Error: Endpoint not found.")

    def _trip_input(self, data, previous=None):
        previous = previous or {}
        vals = {}
        for key, label, limit in (("tripName", "Trip name", 160),
                                  ("location", "Trip location", 240),
                                  ("startDate", "Start date", 10),
                                  ("endDate", "End date", 10)):
            value = data.get(key, previous.get(key))
            if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
                raise APIError(400, f"Error: {label} is required.")
            vals[key] = value.strip()
        valid, reason = validate_date_range(vals["startDate"], vals["endDate"])
        if not valid:
            raise APIError(400, reason)
        return vals

    def _gear_input(self, data, previous=None):
        previous = previous or {}
        name = data.get("itemName", previous.get("itemName"))
        category = data.get("category", previous.get("category"))
        notes = data.get("notes", previous.get("notes", ""))
        quantity = data.get("quantity", previous.get("quantity"))
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 160:
            raise APIError(400, "Error: Gear item name is required.")
        if not isinstance(notes, str) or len(notes) > 1000:
            raise APIError(400, "Error: Notes must be text (up to 1000 characters).")
        if category not in ALLOWED_GEAR_CATEGORIES:
            raise APIError(400, "Error: Invalid gear category. Choose one of: " +
                           ", ".join(ALLOWED_GEAR_CATEGORIES) + ".")
        qty = _positive_int(quantity, "Quantity")
        return name.strip(), qty, category, notes.strip()

    def _gear_item(self, conn, gear_id, uid, leader_only=False):
        item = conn.execute("SELECT * FROM gear_items WHERE id = ?", (gear_id,)).fetchone()
        if not item:
            raise APIError(404, "Error: Gear item not found.")
        trip = self.get_trip_and_check_member(conn, item["trip_id"], uid, leader_only)
        return item, trip

    def _gear_result(self, conn, item, uid, status=200):
        return status, {"gear": compute_gear_payload(conn, item["trip_id"], current_user_id=uid)}

    def _write_post(self, conn, path: str, data: dict, user):
        uid = user["id"]
        if path == "/api/trips":
            values = self._trip_input(data)
            lat, lng = guess_coordinates(values["location"])
            now = utc_now()
            cur = conn.execute("""
                INSERT INTO trips(trip_name,location,start_date,end_date,leader_id,
                    center_lat,center_lng,created_at) VALUES(?,?,?,?,?,?,?,?)
            """, (values["tripName"], values["location"], values["startDate"],
                  values["endDate"], uid, lat, lng, now))
            conn.execute("INSERT INTO trip_members(trip_id,user_id,role,joined_at) VALUES(?,?,'leader',?)",
                         (cur.lastrowid, uid, now))
            trip = conn.execute("SELECT * FROM trips WHERE id = ?", (cur.lastrowid,)).fetchone()
            return 201, {"trip": serialize_trip_detail(conn, trip, uid)}

        match = re.fullmatch(r"/api/trips/([0-9]+)/members", path)
        if match:
            trip_id = _path_id(match.group(1))
            trip = self.get_trip_and_check_member(conn, trip_id, uid, leader_only=True)
            email = data.get("email")
            if not isinstance(email, str) or not is_valid_email(email):
                raise APIError(400, "Error: Enter a valid member email address.")
            target = conn.execute("SELECT id,name,email FROM users WHERE email = ?",
                                  (email.strip().lower(),)).fetchone()
            if not target:
                raise APIError(404, "Error: No Camp Buddy account found with that email.")
            if conn.execute("SELECT 1 FROM trip_members WHERE trip_id = ? AND user_id = ?",
                            (trip_id, target["id"])).fetchone():
                raise APIError(409, f"Error: {target['name']} is already a member of this trip.")
            conn.execute("INSERT INTO trip_members(trip_id,user_id,role,joined_at) VALUES(?,?,'member',?)",
                         (trip_id, target["id"], utc_now()))
            notify_trip_members(conn, trip_id, uid,
                f'{user["name"]} invited you to "{trip["trip_name"]}".',
                "invitations", target["id"])
            return 201, {"trip": serialize_trip_detail(conn, trip, uid)}

        match = re.fullmatch(r"/api/trips/([0-9]+)/gear", path)
        if match:
            trip_id = _path_id(match.group(1))
            trip = self.get_trip_and_check_member(conn, trip_id, uid)
            name, qty, category, notes = self._gear_input(data)
            cur = conn.execute("""
                INSERT INTO gear_items(trip_id,item_name,quantity,category,notes,status,
                  assigned_user_id,created_by_user_id,created_at)
                VALUES(?,?,?,?,?,'UNASSIGNED',NULL,?,?)
            """, (trip_id, name, qty, category, notes, uid, utc_now()))
            notify_trip_members(conn, trip_id, uid,
                f'[{trip["trip_name"]}] {user["name"]} added gear item "{name}" (qty {qty}).',
                "gear_added")
            return 201, {"id": cur.lastrowid,
                         "gear": compute_gear_payload(conn, trip_id, current_user_id=uid)}

        match = re.fullmatch(r"/api/gear/([0-9]+)/(claim|unclaim|pack|unpack)", path)
        if match:
            gear_id, action = _path_id(match.group(1)), match.group(2)
            item, trip = self._gear_item(conn, gear_id, uid)
            owner_id = item["assigned_user_id"]
            if action == "claim":
                if owner_id is not None:
                    owner = conn.execute("SELECT name FROM users WHERE id = ?", (owner_id,)).fetchone()
                    name = owner["name"] if owner else "another member"
                    raise APIError(409, f"Error: {item['item_name']} is already assigned to {name}.")
                requested = data.get("claimQuantity", item["quantity"])
                qty = _positive_int(requested, "Claim quantity")
                if qty > item["quantity"]:
                    raise APIError(400,
                        f"Error: Claim quantity must be between 1 and {item['quantity']}.")
                if qty < item["quantity"]:
                    updated = conn.execute("""
                        UPDATE gear_items SET quantity = quantity - ?
                        WHERE id = ? AND assigned_user_id IS NULL AND status = 'UNASSIGNED'
                    """, (qty, gear_id))
                    if updated.rowcount != 1:
                        raise APIError(409, "Error: Gear availability changed. Refresh and retry.")
                    conn.execute("""
                        INSERT INTO gear_items(trip_id,item_name,quantity,category,notes,status,
                          assigned_user_id,created_by_user_id,created_at)
                        VALUES(?,?,?,?,?,'ASSIGNED',?,?,?)
                    """, (item["trip_id"], item["item_name"], qty, item["category"],
                          item["notes"], uid, item["created_by_user_id"], utc_now()))
                else:
                    updated = conn.execute("""
                        UPDATE gear_items SET assigned_user_id = ?, status = 'ASSIGNED'
                        WHERE id = ? AND assigned_user_id IS NULL AND status = 'UNASSIGNED'
                    """, (uid, gear_id))
                    if updated.rowcount != 1:
                        raise APIError(409, "Error: Gear availability changed. Refresh and retry.")
                text = f'claimed "{item["item_name"]}" (qty {qty}).'
            elif action == "unclaim":
                if owner_id != uid and trip["leader_id"] != uid:
                    raise APIError(403, "Error: Only the assigned owner or trip leader can unclaim this item.")
                if owner_id is None:
                    raise APIError(409, "Error: This item is already unassigned.")
                updated = conn.execute("""
                    UPDATE gear_items SET assigned_user_id=NULL, status='UNASSIGNED'
                    WHERE id=? AND assigned_user_id=? AND status IN ('ASSIGNED','PACKED')
                """, (gear_id, owner_id))
                if updated.rowcount != 1:
                    raise APIError(409, "Error: Gear assignment changed. Refresh and retry.")
                text = f'released "{item["item_name"]}" back to unassigned.'
            else:
                if owner_id is None:
                    raise APIError(400, "Error: This item must be claimed before it can be marked packed.")
                if owner_id != uid:
                    owner = conn.execute("SELECT name FROM users WHERE id = ?", (owner_id,)).fetchone()
                    name = owner["name"] if owner else "the assigned owner"
                    verb = "mark this item as packed" if action == "pack" else "unpack this item"
                    raise APIError(403, f"Error: Only {name} can {verb}.")
                from_status, to_status = ("ASSIGNED", "PACKED") if action == "pack" else ("PACKED", "ASSIGNED")
                if item["status"] != to_status:
                    updated = conn.execute("""
                        UPDATE gear_items SET status = ?
                        WHERE id = ? AND assigned_user_id = ? AND status = ?
                          AND EXISTS (SELECT 1 FROM trip_members WHERE trip_id = ? AND user_id = ?)
                    """, (to_status, gear_id, uid, from_status, item["trip_id"], uid))
                    if updated.rowcount != 1:
                        raise APIError(409, "Error: Gear assignment changed. Refresh and retry.")
                    text = (f'marked "{item["item_name"]}" as packed.' if action == "pack"
                            else f'marked "{item["item_name"]}" as not packed.')
                else:
                    return self._gear_result(conn, item, uid)
            notify_trip_members(conn, item["trip_id"], uid,
                f'[{trip["trip_name"]}] {user["name"]} {text}', "gear_claimed_packed")
            return self._gear_result(conn, item, uid)

        match = re.fullmatch(r"/api/trips/([0-9]+)/pins", path)
        if match:
            trip_id = _path_id(match.group(1))
            trip = self.get_trip_and_check_member(conn, trip_id, uid)
            title, notes = data.get("title"), data.get("notes", "")
            if not isinstance(title, str) or not title.strip() or len(title.strip()) > 160:
                raise APIError(400, "Error: Pin title is required.")
            if not isinstance(notes, str) or len(notes) > 1000:
                raise APIError(400, "Error: Pin notes must be text (up to 1000 characters).")
            kind = data.get("pointType", "Campsite")
            if kind not in ALLOWED_PIN_TYPES:
                raise APIError(400, "Error: Choose a valid pin type.")
            try:
                lat = strict_finite_float(data.get("latitude"), "Latitude", minimum=-90, maximum=90)
                lng = strict_finite_float(data.get("longitude"), "Longitude", minimum=-180, maximum=180)
            except ValueError as exc:
                raise APIError(400, "Error: Latitude must be between -90 and 90 and longitude must be between -180 and 180.") from exc
            cur = conn.execute("""
                INSERT INTO map_pins(trip_id,title,point_type,latitude,longitude,notes,created_by_user_id,created_at)
                VALUES(?,?,?,?,?,?,?,?)
            """, (trip_id, title.strip(), kind, lat, lng, notes.strip(), uid, utc_now()))
            notify_trip_members(conn, trip_id, uid,
                f'[{trip["trip_name"]}] {user["name"]} shared map pin "{title.strip()}" ({lat:.4f}, {lng:.4f}).',
                "trip_updates")
            pin = conn.execute("""
                SELECT p.*, u.name AS creator_name FROM map_pins p
                JOIN users u ON u.id = p.created_by_user_id WHERE p.id = ?
            """, (cur.lastrowid,)).fetchone()
            return 201, {"pin": {
                "id": pin["id"], "tripId": pin["trip_id"], "title": pin["title"],
                "pointType": pin["point_type"], "latitude": pin["latitude"],
                "longitude": pin["longitude"], "notes": pin["notes"],
                "createdById": pin["created_by_user_id"], "createdByName": pin["creator_name"],
                "createdAt": pin["created_at"],
            }}

        match = re.fullmatch(r"/api/trips/([0-9]+)/offline-areas", path)
        if match:
            trip_id = _path_id(match.group(1))
            self.get_trip_and_check_member(conn, trip_id, uid)
            area_id = data.get("id") or "area_" + secrets.token_hex(16)
            name = data.get("name", "Selected Map Area")
            if not isinstance(area_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", area_id):
                raise APIError(400, "Error: Invalid offline area ID.")
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 160:
                raise APIError(400, "Error: Invalid offline area name.")
            bounds = data.get("bounds")
            if not isinstance(bounds, dict):
                raise APIError(400, "Error: Invalid offline area bounding box parameters.")
            try:
                south = strict_finite_float(bounds.get("south"), "South", minimum=-85.05112878, maximum=85.05112878)
                west = strict_finite_float(bounds.get("west"), "West", minimum=-180, maximum=180)
                north = strict_finite_float(bounds.get("north"), "North", minimum=-85.05112878, maximum=85.05112878)
                east = strict_finite_float(bounds.get("east"), "East", minimum=-180, maximum=180)
                min_zoom = strict_json_int(data.get("minZoom", 11), "Min zoom", minimum=4, maximum=16)
                max_zoom = strict_json_int(data.get("maxZoom", 13), "Max zoom", minimum=4, maximum=16)
                tile_count = strict_json_int(data.get("tileCount", 0), "Tile count", minimum=0, maximum=260)
                size_mb = strict_finite_float(data.get("sizeMb", 0), "Size", minimum=0, maximum=1024)
            except ValueError as exc:
                raise APIError(400, "Error: Invalid offline area bounding box parameters.") from exc
            if south >= north or west >= east or min_zoom > max_zoom:
                raise APIError(400, "Error: Invalid offline area bounding box parameters.")
            status = data.get("status", "Available Offline")
            if status not in ("Available Offline", "Incomplete / Failed"):
                raise APIError(400, "Error: Invalid offline area status.")
            if status == "Available Offline" and tile_count == 0:
                raise APIError(400, "Error: An offline area needs downloaded tiles before completion.")
            conn.execute("""
                INSERT INTO offline_areas(id,trip_id,user_id,name,south,west,north,east,
                  min_zoom,max_zoom,tile_count,size_mb,status,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(user_id,trip_id,id) DO UPDATE SET
                  name=excluded.name, south=excluded.south, west=excluded.west,
                  north=excluded.north, east=excluded.east, min_zoom=excluded.min_zoom,
                  max_zoom=excluded.max_zoom, tile_count=excluded.tile_count,
                  size_mb=excluded.size_mb, status=excluded.status,
                  updated_at=excluded.updated_at
            """, (area_id, trip_id, uid, name.strip(), south, west, north, east,
                  min_zoom, max_zoom, tile_count, size_mb, status, utc_now()))
            return 201, {"status": "saved", "id": area_id}

        match = re.fullmatch(r"/api/trips/([0-9]+)/campsite", path)
        if match:
            trip_id = _path_id(match.group(1))
            trip = self.get_trip_and_check_member(conn, trip_id, uid)
            campsite_id = data.get("campsiteId")
            if not isinstance(campsite_id, str):
                raise APIError(400, "Error: Choose a valid campsite.")
            campsite = find_campsite_by_id(campsite_id)
            if not campsite:
                raise APIError(404, "Error: Campsite not found.")
            conn.execute("""
                UPDATE trips SET attached_campsite_id=?,center_lat=?,center_lng=? WHERE id=?
            """, (campsite["id"], campsite["latitude"], campsite["longitude"], trip_id))
            notify_trip_members(conn, trip_id, uid,
                f'[{trip["trip_name"]}] {user["name"]} attached campsite "{campsite["name"]}" ({campsite["location"]}).',
                "trip_updates")
            updated = conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
            return 200, {"trip": serialize_trip_detail(conn, updated, uid)}
        raise APIError(404, "Error: Endpoint not found.")

    def _write_patch(self, conn, path: str, data: dict, user):
        uid = user["id"]
        match = re.fullmatch(r"/api/trips/([0-9]+)", path)
        if match:
            trip_id = _path_id(match.group(1))
            trip = self.get_trip_and_check_member(conn, trip_id, uid, leader_only=True)
            old = {"tripName": trip["trip_name"], "location": trip["location"],
                   "startDate": trip["start_date"], "endDate": trip["end_date"]}
            values = self._trip_input(data, old)
            changed_dates = values["startDate"] != old["startDate"] or values["endDate"] != old["endDate"]
            conn.execute("""
                UPDATE trips SET trip_name=?,location=?,start_date=?,end_date=? WHERE id=?
            """, (values["tripName"], values["location"], values["startDate"],
                  values["endDate"], trip_id))
            if changed_dates:
                msg = f'[{values["tripName"]}] {user["name"]} updated trip dates to {values["startDate"]} – {values["endDate"]}.'
            else:
                msg = f'[{values["tripName"]}] {user["name"]} updated trip details.'
            notify_trip_members(conn, trip_id, uid, msg, "trip_updates")
            updated = conn.execute("SELECT * FROM trips WHERE id = ?", (trip_id,)).fetchone()
            return 200, {"trip": serialize_trip_detail(conn, updated, uid)}
        match = re.fullmatch(r"/api/gear/([0-9]+)", path)
        if match:
            gear_id = _path_id(match.group(1))
            item, trip = self._gear_item(conn, gear_id, uid, leader_only=True)
            old = {"itemName": item["item_name"], "quantity": item["quantity"],
                   "category": item["category"], "notes": item["notes"]}
            name, qty, category, notes = self._gear_input(data, old)
            conn.execute("""
                UPDATE gear_items SET item_name=?,quantity=?,category=?,notes=? WHERE id=?
            """, (name, qty, category, notes, gear_id))
            notify_trip_members(conn, item["trip_id"], uid,
                f'[{trip["trip_name"]}] {user["name"]} updated gear item "{name}".', "gear_added")
            return self._gear_result(conn, item, uid)
        raise APIError(404, "Error: Endpoint not found.")

    def _write_delete(self, conn, path: str, user):
        uid = user["id"]
        match = re.fullmatch(r"/api/trips/([0-9]+)/members/([0-9]+)", path)
        if match:
            trip_id, target_id = _path_id(match.group(1)), _path_id(match.group(2))
            trip = self.get_trip_and_check_member(conn, trip_id, uid, leader_only=True)
            if target_id == trip["leader_id"]:
                raise APIError(400, "Error: The trip leader cannot remove themselves.")
            exists = conn.execute("SELECT 1 FROM trip_members WHERE trip_id=? AND user_id=?",
                                  (trip_id, target_id)).fetchone()
            if not exists:
                raise APIError(404, "Error: That user is not a member of this trip.")
            conn.execute("""
                UPDATE gear_items SET assigned_user_id=NULL, status='UNASSIGNED'
                WHERE trip_id=? AND assigned_user_id=?
            """, (trip_id, target_id))
            conn.execute("DELETE FROM notifications WHERE trip_id=? AND recipient_user_id=?",
                         (trip_id, target_id))
            conn.execute("DELETE FROM offline_areas WHERE trip_id=? AND user_id=?",
                         (trip_id, target_id))
            conn.execute("DELETE FROM trip_members WHERE trip_id=? AND user_id=?",
                         (trip_id, target_id))
            return 200, {"trip": serialize_trip_detail(conn, trip, uid)}
        match = re.fullmatch(r"/api/gear/([0-9]+)", path)
        if match:
            gear_id = _path_id(match.group(1))
            item, trip = self._gear_item(conn, gear_id, uid, leader_only=True)
            conn.execute("DELETE FROM gear_items WHERE id=?", (gear_id,))
            notify_trip_members(conn, item["trip_id"], uid,
                f'[{trip["trip_name"]}] {user["name"]} removed gear item "{item["item_name"]}".',
                "gear_added")
            return self._gear_result(conn, item, uid)
        match = re.fullmatch(r"/api/pins/([0-9]+)", path)
        if match:
            pin_id = _path_id(match.group(1))
            pin = conn.execute("SELECT * FROM map_pins WHERE id=?", (pin_id,)).fetchone()
            if not pin:
                raise APIError(404, "Error: Pin not found.")
            trip = self.get_trip_and_check_member(conn, pin["trip_id"], uid)
            if trip["leader_id"] != uid and pin["created_by_user_id"] != uid:
                raise APIError(403, "Error: Only the pin creator or trip leader can delete this pin.")
            conn.execute("DELETE FROM map_pins WHERE id=?", (pin_id,))
            return 200, {"status": "deleted"}
        match = re.fullmatch(r"/api/trips/([0-9]+)/offline-areas/([A-Za-z0-9_-]{1,80})", path)
        if match:
            trip_id = _path_id(match.group(1))
            self.get_trip_and_check_member(conn, trip_id, uid)
            cur = conn.execute("DELETE FROM offline_areas WHERE trip_id=? AND user_id=? AND id=?",
                               (trip_id, uid, match.group(2)))
            if not cur.rowcount:
                raise APIError(404, "Error: Offline area not found.")
            return 200, {"status": "deleted"}
        match = re.fullmatch(r"/api/offline-areas/([A-Za-z0-9_-]{1,80})", path)
        if match:
            area_id = match.group(1)
            rows = conn.execute("SELECT trip_id FROM offline_areas WHERE user_id=? AND id=?",
                                (uid, area_id)).fetchall()
            if not rows:
                raise APIError(404, "Error: Offline area not found.")
            if len(rows) > 1:
                raise APIError(409, "Error: Area ID belongs to multiple trips. Choose a trip-specific area URL.")
            self.get_trip_and_check_member(conn, rows[0]["trip_id"], uid)
            conn.execute("DELETE FROM offline_areas WHERE trip_id=? AND user_id=? AND id=?",
                         (rows[0]["trip_id"], uid, area_id))
            return 200, {"status": "deleted"}
        raise APIError(404, "Error: Endpoint not found.")


def ensure_initial_seed() -> None:
    init_db()
    conn = get_connection()
    try:
        count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    finally:
        conn.close()
    if count == 0:
        reset_qa_fixtures(invite_b=True)


def run_server(host: str = "127.0.0.1", port: int = 8000) -> ThreadingHTTPServer:
    if host != "127.0.0.1":
        raise ValueError("Camp Buddy must bind to 127.0.0.1.")
    ensure_initial_seed()
    server = ThreadingHTTPServer((host, port), CampBuddyHandler)
    server.daemon_threads = True
    server.qa_mode = os.environ.get("CAMPBUDDY_QA_MODE") == "1"
    server.reset_token = secrets.token_urlsafe(32)
    return server


if __name__ == "__main__":
    host = os.environ.get("CAMPBUDDY_HOST", "127.0.0.1")
    port = int(os.environ.get("CAMPBUDDY_PORT", "8000"))
    server = run_server(host, port)
    print(f"Camp Buddy running locally at http://{host}:{server.server_port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Camp Buddy server.")
    finally:
        server.server_close()
