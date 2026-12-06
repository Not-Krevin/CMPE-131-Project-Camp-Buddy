"""Reset Camp Buddy to a repeatable course QA scenario.

The default scenario is Table 1 of the Camp Buddy test-case PDF. Optional
scenarios prepare the separate CH console example or leave a trip empty for
cases that must create their own trips or gear. None alter the default fixture.

Run from the project root with ``python3 -m backend.seed_qa --help``.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from backend.db import get_connection, hash_password, init_db, utc_now


QA_PASSWORD = "TrailTest!2026"
TABLE1_USERS = (
    ("Alex Morgan", "alex.morgan@campbuddy.test"),
    ("Sam Lee", "sam.lee@campbuddy.test"),
    ("Mia Chen", "mia.chen@campbuddy.test"),
)
CH_SAMPLE_USERS = (
    ("Alex Morgan", "alex.morgan@campbuddy.test"),
    ("Jordan", "jordan.ch@campbuddy.test"),
    ("Taylor", "taylor.ch@campbuddy.test"),
)


def _insert_users(conn, now: str, users: tuple) -> list[dict]:
    password_hash = hash_password(QA_PASSWORD)
    result = []
    for name, email in users:
        created = conn.execute(
            "INSERT INTO users (name, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
            (name, email, password_hash, now),
        )
        result.append({"id": created.lastrowid, "name": name, "email": email})
    return result


def _insert_trip(
    conn,
    name: str,
    location: str,
    start_date: str,
    end_date: str,
    leader_id: int,
    center: tuple,
    now: str,
) -> dict:
    created = conn.execute(
        """
        INSERT INTO trips
        (trip_name, location, start_date, end_date, leader_id,
         center_lat, center_lng, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (name, location, start_date, end_date, leader_id, center[0], center[1], now),
    )
    trip_id = created.lastrowid
    conn.execute(
        """
        INSERT INTO trip_members (trip_id, user_id, role, joined_at)
        VALUES (?, ?, 'leader', ?)
        """,
        (trip_id, leader_id, now),
    )
    return {"id": trip_id, "tripName": name}


def _insert_gear(
    conn,
    trip_id: int,
    name: str,
    quantity: int,
    category: str,
    notes: str,
    creator_id: int,
    now: str,
    status: str = "UNASSIGNED",
    assigned_user_id: int | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO gear_items
        (trip_id, item_name, quantity, category, notes, status,
         assigned_user_id, created_by_user_id, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (trip_id, name, quantity, category, notes, status,
         assigned_user_id, creator_id, now),
    )


def _clear_fixtures(conn) -> None:
    # User-dependent records are deleted first to make a reset work with
    # foreign_keys=ON, including on databases created by earlier versions.
    for table in (
        "saved_campsites",
        "notification_preferences",
        "notifications",
        "offline_areas",
        "map_pins",
        "gear_items",
        "trip_members",
        "trips",
        "sessions",
        "users",
    ):
        conn.execute("DELETE FROM " + table)
        conn.execute("DELETE FROM sqlite_sequence WHERE name = ?", (table,))


def _seed_table1(conn, users: list[dict], now: str, invite_b: bool,
                 empty_t1_gear: bool, empty_trips: bool) -> list[dict]:
    if empty_trips:
        return []

    # Table 1 exact T1 and T2. Alex and Sam are never invited to Mia's T2.
    t1 = _insert_trip(
        conn, "Yosemite Weekend QA", "Yosemite National Park, CA",
        "2026-11-20", "2026-11-22", users[0]["id"],
        (37.745570, -119.593604), now,
    )
    t2 = _insert_trip(
        conn, "Tahoe Separate Trip", "South Lake Tahoe, CA",
        "2026-11-27", "2026-11-29", users[2]["id"],
        (38.939926, -119.977187), now,
    )
    if invite_b:
        conn.execute(
            """
            INSERT INTO trip_members (trip_id, user_id, role, joined_at)
            VALUES (?, ?, 'member', ?)
            """,
            (t1["id"], users[1]["id"], now),
        )

    if not empty_t1_gear:
        # Exact G1–G3 values and ordering from the shared Table 1 fixture.
        _insert_gear(conn, t1["id"], "Tent", 1, "Shelter",
                     "Four-person tent", users[0]["id"], now)
        _insert_gear(conn, t1["id"], "Sleeping Bags", 4, "Shelter",
                     "One per camper", users[0]["id"], now)
        _insert_gear(conn, t1["id"], "Camp Stove", 1, "Cooking",
                     "Compact stove", users[0]["id"], now)
    return [t1, t2]


def _seed_ch_sample(conn, users: list[dict], now: str,
                    empty_t1_gear: bool, empty_trips: bool) -> list[dict]:
    if empty_trips:
        return []

    # This separate preset reproduces the console MVP used in CH-05/06/08.
    trip = _insert_trip(
        conn, "Yosemite Weekend", "Upper Pines Campground, Yosemite National Park",
        "2026-10-17", "2026-10-19", users[0]["id"],
        (37.745570, -119.593604), now,
    )
    for user in users[1:]:
        conn.execute(
            """
            INSERT INTO trip_members (trip_id, user_id, role, joined_at)
            VALUES (?, ?, 'member', ?)
            """,
            (trip["id"], user["id"], now),
        )

    if not empty_t1_gear:
        _insert_gear(conn, trip["id"], "Four-Person Tent", 1, "Shelter",
                     "Bring tent stakes and rain fly.", users[0]["id"], now)
        _insert_gear(conn, trip["id"], "First Aid Kit", 1, "Safety",
                     "Check expiration dates.", users[0]["id"], now,
                     "ASSIGNED", users[2]["id"])
        _insert_gear(conn, trip["id"], "Water Bottles", 6, "Water",
                     "At least two liters per person.", users[1]["id"], now,
                     "PACKED", users[1]["id"])
    return [trip]


def reset_qa_fixtures(
    db_path: Path | None = None,
    invite_b: bool = True,
    preset: str = "table1",
    empty_t1_gear: bool = False,
    empty_trips: bool = False,
    conn=None,
) -> dict:
    """Atomically replace app data with the selected resettable QA fixture.

    With ``conn``, the caller has already initialized the schema and started
    BEGIN IMMEDIATE. The caller owns commit, rollback, and connection close.
    Without it, this function initializes the schema and owns the transaction.
    """
    if preset == "ch-console":
        preset = "ch_sample"
    if preset not in ("table1", "ch_sample"):
        raise ValueError("Unknown QA fixture preset.")
    if not all(type(option) is bool for option in (invite_b, empty_t1_gear, empty_trips)):
        raise ValueError("QA fixture options must be true or false.")

    owns_connection = conn is None
    if owns_connection:
        init_db(db_path)
        conn = get_connection(db_path)
        conn.execute("BEGIN IMMEDIATE")
    elif not conn.in_transaction:
        raise ValueError("The caller must begin a write transaction before resetting QA fixtures.")

    try:
        now = utc_now()
        _clear_fixtures(conn)
        users = _insert_users(
            conn, now, TABLE1_USERS if preset == "table1" else CH_SAMPLE_USERS
        )
        if preset == "table1":
            trips = _seed_table1(conn, users, now, invite_b, empty_t1_gear, empty_trips)
        else:
            trips = _seed_ch_sample(conn, users, now, empty_t1_gear, empty_trips)
        result = {
            "status": "reset",
            "invite_b": invite_b,
            "users": users,
            "trips": trips,
            "preset": preset,
            "empty_t1_gear": empty_t1_gear,
            "empty_trips": empty_trips,
        }
        if owns_connection:
            conn.execute("COMMIT")
        return result
    except Exception:
        if owns_connection and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        if owns_connection:
            conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Reset Camp Buddy QA database fixtures.")
    parser.add_argument(
        "--no-invite-b", action="store_true",
        help="Leave Sam Lee out of T1 for AJ-03 (Table 1 preset).",
    )
    parser.add_argument(
        "--preset", choices=("table1", "ch_sample", "ch-console"),
        default="table1", help="Select Table 1 or the separate CH console sample.",
    )
    parser.add_argument(
        "--empty-t1-gear", action="store_true",
        help="Keep the chosen preset's trip but skip its gear for fresh-item cases.",
    )
    parser.add_argument(
        "--empty-trips", action="store_true",
        help="Keep user accounts but start without trips or gear (CH-03 Trip ID 1).",
    )
    args = parser.parse_args()
    summary = reset_qa_fixtures(
        invite_b=not args.no_invite_b, preset=args.preset,
        empty_t1_gear=args.empty_t1_gear, empty_trips=args.empty_trips,
    )
    print("Camp Buddy QA database reset complete:", summary)


if __name__ == "__main__":
    main()
