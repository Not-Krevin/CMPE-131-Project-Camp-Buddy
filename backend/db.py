"""SQLite storage, schema migration, and input validation for Camp Buddy.

The database and every user-facing Python module use the standard library only.
Call init_db once before the server starts. Each request opens its own SQLite
connection with foreign keys enabled; the server owns write transactions.
"""
from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "campbuddy.db"
CAMPSITES_PATH = BASE_DIR / "data" / "campsites.json"
SESSION_TTL_SECONDS = 7 * 24 * 60 * 60

ALLOWED_GEAR_CATEGORIES = [
    "Shelter", "Cooking", "Water", "Safety", "Clothing", "Navigation", "Other",
]
ALLOWED_PIN_TYPES = [
    "Campsite", "Trailhead", "Water Source", "Parking", "Emergency",
    "Viewpoint", "Other",
]
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

LOCATION_PRESETS = {
    "yosemite": (37.745570, -119.593604),
    "tahoe": (38.939926, -119.977187),
    "big sur": (36.248500, -121.781900),
    "sequoia": (36.605600, -118.725200),
    "joshua tree": (33.991800, -116.062800),
    "morgan hill": (37.186900, -121.547200),
    "lassen": (40.535700, -121.564800),
    "san jose": (37.338200, -121.886300),
}

# The schema keeps the original Table 1 fixtures and existing user-owned data.
# Sessions and offline areas use new keys after migration below.
_TABLES = (
    """CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        email TEXT NOT NULL UNIQUE COLLATE NOCASE,
        password_hash TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS trips (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trip_name TEXT NOT NULL,
        location TEXT NOT NULL,
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        leader_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        center_lat REAL NOT NULL DEFAULT 37.745570,
        center_lng REAL NOT NULL DEFAULT -119.593604,
        attached_campsite_id TEXT,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS trip_members (
        trip_id INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        role TEXT NOT NULL DEFAULT 'member',
        joined_at TEXT NOT NULL,
        PRIMARY KEY (trip_id, user_id)
    )""",
    """CREATE TABLE IF NOT EXISTS gear_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trip_id INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
        item_name TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (quantity >= 1),
        category TEXT NOT NULL,
        notes TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'UNASSIGNED',
        assigned_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
        created_by_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS map_pins (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trip_id INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
        title TEXT NOT NULL,
        point_type TEXT NOT NULL DEFAULT 'Campsite',
        latitude REAL NOT NULL,
        longitude REAL NOT NULL,
        notes TEXT NOT NULL DEFAULT '',
        created_by_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS offline_areas (
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        trip_id INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
        id TEXT NOT NULL,
        name TEXT NOT NULL,
        south REAL NOT NULL,
        west REAL NOT NULL,
        north REAL NOT NULL,
        east REAL NOT NULL,
        min_zoom INTEGER NOT NULL,
        max_zoom INTEGER NOT NULL,
        tile_count INTEGER NOT NULL DEFAULT 0,
        size_mb REAL NOT NULL DEFAULT 0.0,
        status TEXT NOT NULL DEFAULT 'Incomplete / Failed',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (user_id, trip_id, id)
    )""",
    """CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trip_id INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
        recipient_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        message TEXT NOT NULL,
        is_read INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS saved_campsites (
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        campsite_id TEXT NOT NULL,
        saved_at TEXT NOT NULL,
        PRIMARY KEY (user_id, campsite_id)
    )""",
    """CREATE TABLE IF NOT EXISTS notification_preferences (
        user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        gear_added INTEGER NOT NULL DEFAULT 1 CHECK (gear_added IN (0, 1)),
        gear_claimed_packed INTEGER NOT NULL DEFAULT 1 CHECK (gear_claimed_packed IN (0, 1)),
        trip_updates INTEGER NOT NULL DEFAULT 1 CHECK (trip_updates IN (0, 1)),
        invitations INTEGER NOT NULL DEFAULT 1 CHECK (invitations IN (0, 1))
    )""",
)


def get_db_path() -> Path:
    env_path = os.environ.get("CAMPBUDDY_DB")
    return Path(env_path) if env_path else DEFAULT_DB_PATH


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path if db_path is not None else get_db_path()
    conn = sqlite3.connect(str(path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def session_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def session_expiry(created_at: str | None = None) -> str:
    if created_at is None:
        started = datetime.datetime.now(datetime.timezone.utc)
    else:
        started = datetime.datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        if started.tzinfo is None:
            started = started.replace(tzinfo=datetime.timezone.utc)
    return (started.astimezone(datetime.timezone.utc) +
            datetime.timedelta(seconds=SESSION_TTL_SECONDS)).isoformat(timespec="seconds")


def _migrate_sessions(conn: sqlite3.Connection) -> None:
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(sessions)")}
    if "token" not in columns:
        if "expires_at" not in columns:
            conn.execute("ALTER TABLE sessions ADD COLUMN expires_at TEXT")
            for row in conn.execute("SELECT token_hash, created_at FROM sessions"):
                try:
                    expiry = session_expiry(row["created_at"])
                except (TypeError, ValueError):
                    expiry = "1970-01-01T00:00:00+00:00"
                conn.execute("UPDATE sessions SET expires_at = ? WHERE token_hash = ?",
                             (expiry, row["token_hash"]))
        return

    conn.execute("""CREATE TABLE sessions_migration (
        token_hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL
    )""")
    for row in conn.execute("SELECT token, user_id, created_at FROM sessions"):
        try:
            expiry = session_expiry(row["created_at"])
        except (TypeError, ValueError):
            expiry = "1970-01-01T00:00:00+00:00"
        conn.execute("""INSERT INTO sessions_migration
                        (token_hash, user_id, created_at, expires_at)
                        VALUES (?, ?, ?, ?)""",
                     (session_token_hash(row["token"]), row["user_id"],
                      row["created_at"], expiry))
    conn.execute("DROP TABLE sessions")
    conn.execute("ALTER TABLE sessions_migration RENAME TO sessions")


def _migrate_offline_areas(conn: sqlite3.Connection) -> None:
    primary_key = [row["name"] for row in sorted(
        (r for r in conn.execute("PRAGMA table_info(offline_areas)") if r["pk"]),
        key=lambda r: r["pk"])]
    if primary_key == ["user_id", "trip_id", "id"]:
        return

    conn.execute("""CREATE TABLE offline_areas_migration (
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        trip_id INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
        id TEXT NOT NULL,
        name TEXT NOT NULL,
        south REAL NOT NULL, west REAL NOT NULL,
        north REAL NOT NULL, east REAL NOT NULL,
        min_zoom INTEGER NOT NULL, max_zoom INTEGER NOT NULL,
        tile_count INTEGER NOT NULL DEFAULT 0,
        size_mb REAL NOT NULL DEFAULT 0.0,
        status TEXT NOT NULL DEFAULT 'Incomplete / Failed',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (user_id, trip_id, id)
    )""")
    fields = ("user_id, trip_id, id, name, south, west, north, east, "
              "min_zoom, max_zoom, tile_count, size_mb, status, updated_at")
    conn.execute("INSERT INTO offline_areas_migration (" + fields + ") "
                 "SELECT " + fields + " FROM offline_areas")
    conn.execute("DROP TABLE offline_areas")
    conn.execute("ALTER TABLE offline_areas_migration RENAME TO offline_areas")


def init_db(db_path: Path | None = None) -> None:
    path = Path(db_path) if db_path is not None else get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = get_connection(path)
    try:
        # Journal mode cannot be changed inside a write transaction. Run it
        # once during startup; request connections leave it alone.
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in _TABLES:
                conn.execute(statement)
            _migrate_sessions(conn)
            _migrate_offline_areas(conn)
            conn.execute("CREATE INDEX IF NOT EXISTS sessions_expires ON sessions(expires_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS trip_members_user ON trip_members(user_id, trip_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS gear_trip ON gear_items(trip_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS pins_trip ON map_pins(trip_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS notices_recipient ON notifications(recipient_user_id, id)")
            conn.execute("PRAGMA user_version = 2")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def strict_json_int(value, label: str, minimum: int | None = None,
                    maximum: int | None = None) -> int:
    """Require a JSON integer, excluding booleans, decimals, and strings."""
    if type(value) is not int or (minimum is not None and value < minimum) or (
            maximum is not None and value > maximum):
        if minimum is not None and maximum is not None:
            raise ValueError(f"{label} must be a whole number between {minimum} and {maximum}.")
        if minimum is not None:
            raise ValueError(f"{label} must be a whole number of at least {minimum}.")
        raise ValueError(f"{label} must be a whole number.")
    return value


def strict_finite_float(value, label: str, minimum: float | None = None,
                        maximum: float | None = None) -> float:
    """Require a finite JSON number with optional inclusive bounds."""
    if type(value) not in (int, float):
        raise ValueError(f"{label} must be a finite number.")
    try:
        number = float(value)
    except (OverflowError, ValueError):
        raise ValueError(f"{label} must be a finite number.") from None
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number.")
    if (minimum is not None and number < minimum) or (
            maximum is not None and number > maximum):
        if minimum is not None and maximum is not None:
            raise ValueError(f"{label} must be between {minimum:g} and {maximum:g}.")
        raise ValueError(f"{label} is outside the allowed range.")
    return number


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                salt.encode("utf-8"), 120_000)
    return f"pbkdf2_sha256${salt}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, salt, hex_digest = stored_hash.split("$", 2)
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                     salt.encode("utf-8"), 120_000)
        return hmac.compare_digest(digest.hex(), hex_digest)
    except (AttributeError, UnicodeError, ValueError, TypeError):
        return False


def is_valid_email(email: str) -> bool:
    return isinstance(email, str) and bool(EMAIL_RE.fullmatch(email.strip()))


def validate_date_range(start_date: str, end_date: str) -> tuple[bool, str]:
    if not isinstance(start_date, str) or not isinstance(end_date, str):
        return False, "Error: Dates must use valid YYYY-MM-DD format."
    if not start_date.strip() or not end_date.strip():
        return False, "Error: Start date and end date are required."
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", start_date.strip()) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}", end_date.strip()):
        return False, "Error: Dates must use valid YYYY-MM-DD format."
    try:
        start = datetime.date.fromisoformat(start_date.strip())
        end = datetime.date.fromisoformat(end_date.strip())
    except ValueError:
        return False, "Error: Invalid calendar date provided."
    if end < start:
        return False, "Error: End date cannot be before the start date."
    return True, ""


def guess_coordinates(location: str) -> tuple[float, float]:
    lower = (location or "").lower()
    for key, coords in LOCATION_PRESETS.items():
        if key in lower:
            return coords
    return (37.745570, -119.593604)


def load_campsites() -> list[dict]:
    if not CAMPSITES_PATH.exists():
        return []
    return json.loads(CAMPSITES_PATH.read_text(encoding="utf-8"))


def find_campsite_by_id(campsite_id: str | None) -> dict | None:
    if not campsite_id:
        return None
    for campsite in load_campsites():
        if campsite["id"] == campsite_id:
            return campsite
    return None
