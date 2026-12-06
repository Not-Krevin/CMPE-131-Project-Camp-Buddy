"""Camp Buddy stdlib-only integration, security, and concurrency tests.

The original 11 grouped API cases remain. Nine additional suites exercise
schema migration, reset protection, validation, authorization, account-scoped
offline metadata, saved campsites, notification preferences, write races, and
bounded map tile proxy behavior. A real browser offline reload remains a
manual check described in README.md.

Run from the project root: python3 tests/run_tests.py
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend import db
from backend import server as server_module
from backend.server import run_server


class ApiClient:
    def __init__(self, base_url: str):
        self.base_url = base_url

    def req(self, method: str, path: str, body: dict | None = None,
            token: str | None = None, headers: dict | None = None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request_headers = {"Content-Type": "application/json"}
        if token:
            request_headers["Authorization"] = f"Bearer {token}"
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(
            self.base_url + path, data=data, headers=request_headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as err:
            raw = err.read().decode("utf-8")
            try:
                parsed = json.loads(raw) if raw else {}
            except Exception:
                parsed = {"raw": raw}
            return err.code, parsed

    def raw(self, method: str, path: str, body: bytes | None = None,
            headers: dict | None = None) -> tuple[int, bytes, dict]:
        request = urllib.request.Request(self.base_url + path, data=body,
                                         headers=headers or {}, method=method)
        try:
            response = urllib.request.urlopen(request, timeout=10)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, response.read(), dict(response.headers)


def run_all_tests() -> None:
    tmp_dir = tempfile.TemporaryDirectory()
    saved_env = {key: os.environ.get(key) for key in
                 ("CAMPBUDDY_DB", "CAMPBUDDY_QUIET", "CAMPBUDDY_QA_MODE")}
    os.environ["CAMPBUDDY_DB"] = str(Path(tmp_dir.name) / "test_campbuddy.db")
    os.environ["CAMPBUDDY_QUIET"] = "1"
    os.environ["CAMPBUDDY_QA_MODE"] = "1"

    server = run_server("127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    client = ApiClient(f"http://127.0.0.1:{port}")
    results = []

    def check(test_id: str, desc: str, fn):
        try:
            fn()
            results.append((test_id, desc, "PASS", ""))
            print(f"[PASS] {test_id}: {desc}")
        except AssertionError as exc:
            results.append((test_id, desc, "FAIL", str(exc)))
            print(f"[FAIL] {test_id}: {desc} -> {exc}")
        except Exception as exc:
            results.append((test_id, desc, "FAIL", repr(exc)))
            print(f"[FAIL] {test_id}: {desc} -> {exc!r}")

    def reset(invite_b=True, **options):
        token_code, token_data = client.req("GET", "/api/dev/reset-token")
        assert token_code == 200 and token_data.get("resetToken"), token_data
        code, data = client.req("POST", "/api/dev/reset",
            {"invite_b": invite_b, **options}, headers={
                "Origin": client.base_url,
                "X-CampBuddy-Reset-Token": token_data["resetToken"],
            })
        assert code == 200, (code, data)
        return data

    def login(email, password):
        return client.req("POST", "/api/auth/login", {"email": email, "password": password})

    try:
        # ---------- AJ-01 & HT-01 ----------
        def test_aj01_ht01():
            reset(invite_b=True)
            code, data = login("alex.morgan@campbuddy.test", "TrailTest!2026")
            assert code == 200 and data.get("token"), f"Login failed: {code} {data}"
            tok = data["token"]
            code2, trips_data = client.req("GET", "/api/trips", token=tok)
            assert code2 == 200
            names = [t["tripName"] for t in trips_data["trips"]]
            assert "Yosemite Weekend QA" in names, f"Expected T1 in {names}"
            assert "Tahoe Separate Trip" not in names, f"Outsider T2 leaked into {names}"

        check("AJ-01 / HT-01", "Valid login & session returns T1 and not T2", test_aj01_ht01)

        # ---------- AJ-02 & HT-02 ----------
        def test_aj02_ht02():
            reset()
            c1, d1 = login("alex.morgan@campbuddy.test", "WrongPass!2026")
            c2, d2 = login("nobody@campbuddy.test", "TrailTest!2026")
            c3, d3 = login("", "")
            for c, d in ((c1, d1), (c2, d2), (c3, d3)):
                assert c == 401, f"Expected 401, got {c}"
                assert "token" not in d
                assert d.get("error") == "Invalid email or password.", f"Message leaked info: {d}"

        check("AJ-02 / HT-02", "Reject wrong password, unknown email & blanks with generic error", test_aj02_ht02)

        # ---------- HT-03 ----------
        def test_ht03():
            reset()
            _, d = login("alex.morgan@campbuddy.test", "TrailTest!2026")
            tok = d["token"]
            c_before, _ = client.req("GET", "/api/trips/1", token=tok)
            assert c_before == 200
            c_out, _ = client.req("POST", "/api/auth/logout", {}, token=tok)
            assert c_out == 200
            c_after, _ = client.req("GET", "/api/trips/1", token=tok)
            assert c_after == 401, f"Old token still accepted: {c_after}"
            tampered = tok[:-1] + ("A" if tok[-1] != "A" else "B")
            c_tamp, _ = client.req("GET", "/api/trips/1", token=tampered)
            assert c_tamp == 401, f"Tampered token accepted: {c_tamp}"

        check("HT-03", "Logout invalidates session token & rejects tampered token", test_ht03)

        # ---------- AJ-03 ----------
        def test_aj03():
            reset(invite_b=False)
            tok_a = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            tok_b = login("sam.lee@campbuddy.test", "TrailTest!2026")[1]["token"]
            # B initially denied T1
            assert client.req("GET", "/api/trips/1", token=tok_b)[0] == 403
            # A invites B
            c_inv, _ = client.req("POST", "/api/trips/1/members", {"email": "sam.lee@campbuddy.test"}, token=tok_a)
            assert c_inv == 201
            # B can now open T1
            assert client.req("GET", "/api/trips/1", token=tok_b)[0] == 200
            # A removes B (userId=2)
            c_rem, _ = client.req("DELETE", "/api/trips/1/members/2", token=tok_a)
            assert c_rem == 200
            # B can no longer access T1
            assert client.req("GET", "/api/trips/1", token=tok_b)[0] == 403

        check("AJ-03", "Invite and remove trip member updates access immediately", test_aj03)

        # ---------- AJ-04 & AJ-05 ----------
        def test_aj04_aj05():
            reset()
            tok_a = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            # AJ-05: reject qty 0 and -1
            for bad_qty in (0, -1):
                c_bad, _ = client.req(
                    "POST",
                    "/api/trips/1/gear",
                    {"itemName": "Camp Stove", "quantity": bad_qty, "category": "Cooking", "notes": ""},
                    token=tok_a,
                )
                assert c_bad == 400, f"Accepted invalid qty {bad_qty}"
            # AJ-04: create, edit, delete
            c_add, d_add = client.req(
                "POST",
                "/api/trips/1/gear",
                {"itemName": "Test Stove", "quantity": 1, "category": "Cooking", "notes": "Compact stove"},
                token=tok_a,
            )
            assert c_add == 201
            gid = d_add["id"]
            c_edit, d_edit = client.req(
                "PATCH",
                f"/api/gear/{gid}",
                {"itemName": "Portable Stove", "quantity": 2, "category": "Cooking", "notes": "Compact stove"},
                token=tok_a,
            )
            assert c_edit == 200
            edited = [i for i in d_edit["gear"]["items"] if i["id"] == gid][0]
            assert edited["itemName"] == "Portable Stove" and edited["quantity"] == 2
            c_del, d_del = client.req("DELETE", f"/api/gear/{gid}", token=tok_a)
            assert c_del == 200
            assert not any(i["id"] == gid for i in d_del["gear"]["items"])

        check("AJ-04 / AJ-05", "Gear CRUD and nonpositive quantity rejection", test_aj04_aj05)

        # ---------- AJ-06, AJ-07, AJ-08 & CH-08 & Concurrency ----------
        def test_gear_claim_pack_unpack_and_race():
            reset(invite_b=True)
            tok_a = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            tok_b = login("sam.lee@campbuddy.test", "TrailTest!2026")[1]["token"]
            # B claims Tent (id=1)
            c_cl, d_cl = client.req("POST", "/api/gear/1/claim", {}, token=tok_b)
            assert c_cl == 200
            tent = [i for i in d_cl["gear"]["items"] if i["id"] == 1][0]
            assert tent["status"] == "ASSIGNED" and tent["assignedUserName"] == "Sam Lee"
            # AJ-07 / CH-08: A tries to claim same Tent -> 409 Conflict
            c_dup, d_dup = client.req("POST", "/api/gear/1/claim", {}, token=tok_a)
            assert c_dup == 409 and "Sam Lee" in d_dup.get("error", ""), f"Expected 409: {c_dup} {d_dup}"
            # AJ-08: B marks packed -> status PACKED -> B unpacks -> status ASSIGNED
            c_pk, d_pk = client.req("POST", "/api/gear/1/pack", {}, token=tok_b)
            assert c_pk == 200 and d_pk["gear"]["summary"]["packed"] == 1
            c_un, d_un = client.req("POST", "/api/gear/1/unpack", {}, token=tok_b)
            assert c_un == 200 and d_un["gear"]["summary"]["packed"] == 0
            tent2 = [i for i in d_un["gear"]["items"] if i["id"] == 1][0]
            assert tent2["status"] == "ASSIGNED" and tent2["assignedUserName"] == "Sam Lee"

            # Concurrency test: A & B race simultaneously for Camp Stove (id=3)
            race_codes = []
            def racer(tok):
                code, _ = client.req("POST", "/api/gear/3/claim", {}, token=tok)
                race_codes.append(code)
            t1 = threading.Thread(target=racer, args=(tok_a,))
            t2 = threading.Thread(target=racer, args=(tok_b,))
            t1.start(); t2.start(); t1.join(); t2.join()
            assert sorted(race_codes) == [200, 409], f"Race failed atomic lock: {race_codes}"

        check("AJ-06..08 / CH-08", "Claim, duplicate-claim lock, pack/unpack & atomic concurrency", test_gear_claim_pack_unpack_and_race)

        # ---------- CH-01 & CH-02 ----------
        def test_ch01_ch02():
            reset()
            c_bad1, d_bad1 = client.req(
                "POST",
                "/api/auth/register",
                {"name": "Charan QA", "email": "charan.qa@", "password": "CampBuddy!2026", "confirmPassword": "CampBuddy!2026"},
            )
            assert c_bad1 == 400 and "valid email" in d_bad1["error"].lower()
            c_bad2, d_bad2 = client.req(
                "POST",
                "/api/auth/register",
                {"name": "Charan QA", "email": "charan.qa@example.com", "password": "CampBuddy!2026", "confirmPassword": "CampBuddy!2027"},
            )
            assert c_bad2 == 400 and "do not match" in d_bad2["error"].lower()
            c_ok, d_ok = client.req(
                "POST",
                "/api/auth/register",
                {"name": "Charan QA", "email": "charan.qa@example.com", "password": "CampBuddy!2026", "confirmPassword": "CampBuddy!2026"},
            )
            assert c_ok == 201 and d_ok["user"]["profileId"] >= 4
            c_log, _ = login("charan.qa@example.com", "CampBuddy!2026")
            assert c_log == 200

        check("CH-01 / CH-02", "Registration validation & account creation", test_ch01_ch02)

        # ---------- CH-03, CH-04, CH-05, CH-06, CH-07, HT-04, HT-05 ----------
        def test_trips_dashboard_and_gear_validation():
            reset()
            tok_a = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            # HT-05 / CH-04 bad trip payloads
            for bad in (
                {"tripName": "Reversed Dates QA", "location": "Yosemite", "startDate": "2026-11-22", "endDate": "2026-11-20"},
                {"tripName": "Malformed Date QA", "location": "Yosemite", "startDate": "2026-13-45", "endDate": "2026-11-22"},
                {"tripName": "", "location": "Yosemite", "startDate": "2026-11-20", "endDate": "2026-11-22"},
            ):
                c_b, _ = client.req("POST", "/api/trips", bad, token=tok_a)
                assert c_b == 400, f"Accepted invalid trip: {bad}"
            # CH-03 / HT-04 valid trip
            c_tr, d_tr = client.req(
                "POST",
                "/api/trips",
                {"tripName": "New Sierra Trip", "location": "Yosemite National Park, CA", "startDate": "2026-11-20", "endDate": "2026-11-22"},
                token=tok_a,
            )
            assert c_tr == 201 and d_tr["trip"]["isLeader"] is True
            # CH-07 gear validation
            for bad_g in (
                {"itemName": "", "quantity": 1, "category": "Shelter"},
                {"itemName": "Tent", "quantity": 0, "category": "Shelter"},
                {"itemName": "Tent", "quantity": 1, "category": "InvalidCat"},
            ):
                assert client.req("POST", "/api/trips/1/gear", bad_g, token=tok_a)[0] == 400
            # CH-06 dashboard packing math (3 items, 1 packed => 33.3%)
            client.req("POST", "/api/gear/2/claim", {}, token=tok_a)
            client.req("POST", "/api/gear/3/claim", {}, token=tok_a)
            client.req("POST", "/api/gear/3/pack", {}, token=tok_a)
            _, td = client.req("GET", "/api/trips/1", token=tok_a)
            summ = td["trip"]["gear"]["summary"]
            assert summ == {"total": 3, "unassigned": 1, "assigned": 1, "packed": 1, "progressPercent": 33.3}, summ

        check("CH-03..07 / HT-04..05", "Trip creation, date validation, dashboard 33.3% math & gear validation", test_trips_dashboard_and_gear_validation)

        # ---------- HT-06 & HT-07 ----------
        def test_ht06_ht07():
            reset(invite_b=True)
            tok_a = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            tok_b = login("sam.lee@campbuddy.test", "TrailTest!2026")[1]["token"]
            tok_c = login("mia.chen@campbuddy.test", "TrailTest!2026")[1]["token"]
            # HT-06: A denied access to T2 (owned by C)
            assert client.req("GET", "/api/trips/2", token=tok_a)[0] == 403
            assert client.req("GET", "/api/trips/2/gear", token=tok_a)[0] == 403
            assert client.req("GET", "/api/trips/2/pins", token=tok_a)[0] == 403
            assert client.req("PATCH", "/api/trips/2", {"tripName": "Hacked"}, token=tok_a)[0] == 403
            # HT-07: B claims Tent (id=1); C denied claim & pack; A (non-owner) denied pack
            assert client.req("POST", "/api/gear/1/claim", {}, token=tok_b)[0] == 200
            assert client.req("POST", "/api/gear/1/claim", {}, token=tok_c)[0] == 403
            assert client.req("POST", "/api/gear/1/pack", {}, token=tok_c)[0] == 403
            c_ap, d_ap = client.req("POST", "/api/gear/1/pack", {}, token=tok_a)
            assert c_ap == 403 and "Sam Lee" in d_ap.get("error", "")

        check("HT-06 / HT-07", "Cross-trip isolation (T2) and non-owner pack/claim denial", test_ht06_ht07)

        # ---------- HT-08 ----------
        def test_ht08():
            reset(invite_b=True)
            tok_a = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            tok_b = login("sam.lee@campbuddy.test", "TrailTest!2026")[1]["token"]
            tok_c = login("mia.chen@campbuddy.test", "TrailTest!2026")[1]["token"]
            # A adds gear item and updates T1 end date
            assert client.req(
                "POST",
                "/api/trips/1/gear",
                {"itemName": "Lantern", "quantity": 2, "category": "Safety", "notes": "LED"},
                token=tok_a,
            )[0] == 201
            assert client.req(
                "PATCH",
                "/api/trips/1",
                {"endDate": "2026-11-23"},
                token=tok_a,
            )[0] == 200
            nb = client.req("GET", "/api/notifications", token=tok_b)[1]["notifications"]
            nc = client.req("GET", "/api/notifications", token=tok_c)[1]["notifications"]
            assert len(nb) == 2, f"Expected 2 notifications for B, got {nb}"
            assert all("Yosemite Weekend QA" in n["message"] for n in nb)
            assert len(nc) == 0, f"Outsider C should have 0 notifications, got {nc}"

        check("HT-08", "Notifications delivered to trip members only (C gets none)", test_ht08)

        # ---------- KH-02, KH-03, KH-08 ----------
        def test_kh_pins_and_campsites():
            reset(invite_b=True)
            tok_a = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            tok_b = login("sam.lee@campbuddy.test", "TrailTest!2026")[1]["token"]
            # KH-03 invalid coords
            for lat, lng in ((95.0, -119.5), (37.7, -200.0)):
                c_inv, d_inv = client.req(
                    "POST",
                    "/api/trips/1/pins",
                    {"title": "Bad Pin", "latitude": lat, "longitude": lng},
                    token=tok_a,
                )
                assert c_inv == 400 and "-90 and 90" in d_inv["error"] and "-180 and 180" in d_inv["error"]
            # KH-02 valid pin visible to B with creator name
            c_pin, _ = client.req(
                "POST",
                "/api/trips/1/pins",
                {
                    "title": "Upper Pines Basecamp",
                    "pointType": "Campsite",
                    "latitude": 37.7381,
                    "longitude": -119.5668,
                    "notes": "Meet at loop 1",
                },
                token=tok_a,
            )
            assert c_pin == 201
            pins_b = client.req("GET", "/api/trips/1/pins", token=tok_b)[1]["pins"]
            assert len(pins_b) == 1
            assert pins_b[0]["title"] == "Upper Pines Basecamp"
            assert pins_b[0]["createdByName"] == "Alex Morgan"
            # KH-08 campsite search & attach
            cs_data = client.req("GET", "/api/campsites?q=Upper+Pines&amenity=Bear+Lockers", token=tok_a)[1]["campsites"]
            assert any(c["name"] == "Upper Pines Campground" for c in cs_data)
            c_att, d_att = client.req("POST", "/api/trips/1/campsite", {"campsiteId": "cs-upper-pines"}, token=tok_a)
            assert c_att == 200 and d_att["trip"]["attachedCampsite"]["name"] == "Upper Pines Campground"
            trip_b = client.req("GET", "/api/trips/1", token=tok_b)[1]["trip"]
            assert trip_b["attachedCampsite"]["name"] == "Upper Pines Campground"

        check("KH-02 / KH-03 / KH-08", "Map pin sharing, coordinate bounds validation & campsite search/attach", test_kh_pins_and_campsites)

        # ---------- NEW 1: legacy schema migration and session expiry ----------
        def test_migration_and_sessions():
            legacy_path = Path(tmp_dir.name) / "legacy.sqlite3"
            now = db.utc_now()
            raw_token = "legacy-qa-token"
            with closing(sqlite3.connect(str(legacy_path))) as legacy, legacy:
                legacy.executescript("""
                    CREATE TABLE users(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                      email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, created_at TEXT NOT NULL);
                    CREATE TABLE trips(id INTEGER PRIMARY KEY AUTOINCREMENT, trip_name TEXT NOT NULL,
                      location TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
                      leader_id INTEGER NOT NULL, center_lat REAL NOT NULL, center_lng REAL NOT NULL,
                      attached_campsite_id TEXT, created_at TEXT NOT NULL);
                    CREATE TABLE sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
                      created_at TEXT NOT NULL);
                    CREATE TABLE offline_areas(id TEXT PRIMARY KEY, trip_id INTEGER NOT NULL,
                      user_id INTEGER NOT NULL, name TEXT NOT NULL, south REAL NOT NULL,
                      west REAL NOT NULL, north REAL NOT NULL, east REAL NOT NULL,
                      min_zoom INTEGER NOT NULL, max_zoom INTEGER NOT NULL,
                      tile_count INTEGER NOT NULL, size_mb REAL NOT NULL,
                      status TEXT NOT NULL, updated_at TEXT NOT NULL);
                """)
                legacy.execute("INSERT INTO users VALUES(1,?,?,?,?)",
                               ("Alex Morgan", "alex.morgan@campbuddy.test",
                                db.hash_password("TrailTest!2026"), now))
                legacy.execute("INSERT INTO trips VALUES(1,?,?,?,?,?,?,?,?,?)",
                               ("Legacy Yosemite", "Yosemite", "2026-11-20", "2026-11-22",
                                1, 37.74, -119.59, None, now))
                legacy.execute("INSERT INTO sessions VALUES(?,?,?)", (raw_token, 1, now))
                legacy.execute("INSERT INTO offline_areas VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               ("old-area", 1, 1, "Old map", 37.71, -119.63, 37.77,
                                -119.53, 11, 12, 2, 0.1, "Available Offline", now))
            db.init_db(legacy_path)
            db.init_db(legacy_path)  # Idempotent startup on the upgraded database.
            with closing(db.get_connection(legacy_path)) as conn:
                journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
                row = conn.execute("SELECT * FROM sessions").fetchone()
                area = conn.execute("SELECT * FROM offline_areas").fetchone()
                keys = [(r["name"], r["pk"]) for r in conn.execute("PRAGMA table_info(offline_areas)") if r["pk"]]
                assert journal.lower() == "wal", journal
                assert row["token_hash"] == hashlib.sha256(raw_token.encode()).hexdigest()
                assert row["expires_at"] > now and "token" not in row.keys()
                assert area["id"] == "old-area" and area["user_id"] == 1 and area["trip_id"] == 1
                assert keys == [("user_id", 1), ("trip_id", 2), ("id", 3)], keys
            reset()
            token = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            with closing(db.get_connection()) as conn:
                assert conn.execute("SELECT COUNT(*) FROM sessions WHERE token_hash = ?", (token,)).fetchone()[0] == 0
                digest = db.session_token_hash(token)
                assert conn.execute("SELECT user_id FROM sessions WHERE token_hash=?", (digest,)).fetchone()[0] == 1
                conn.execute("UPDATE sessions SET expires_at=? WHERE token_hash=?",
                             ("2000-01-01T00:00:00+00:00", digest))
            assert client.req("GET", "/api/auth/me", token=token)[0] == 401

        check("REG-01", "Legacy WAL migration, hashed bearer tokens and persisted expiry", test_migration_and_sessions)

        # ---------- NEW 2: protected QA reset and selectable fixture modes ----------
        def test_reset_protection_and_presets():
            token_data = client.req("GET", "/api/dev/reset-token")[1]
            issued = token_data["resetToken"]
            payload = {"preset": "table1"}
            assert client.req("POST", "/api/dev/reset", payload)[0] == 403
            assert client.req("POST", "/api/dev/reset", payload,
                headers={"Origin": "http://evil.example", "X-CampBuddy-Reset-Token": issued})[0] == 403
            assert client.req("POST", "/api/dev/reset", payload,
                headers={"Origin": client.base_url, "X-CampBuddy-Reset-Token": "wrong"})[0] == 403
            status, _, _ = client.raw("POST", "/api/dev/reset", b"{}", headers={
                "Origin": client.base_url, "X-CampBuddy-Reset-Token": issued,
                "Content-Type": "text/plain",
            })
            assert status == 415
            server.qa_mode = False
            try:
                assert client.req("GET", "/api/dev/reset-token")[0] == 404
                assert client.req("POST", "/api/dev/reset", payload, headers={
                    "Origin": client.base_url, "X-CampBuddy-Reset-Token": issued,
                })[0] == 404
            finally:
                server.qa_mode = True
            old_session = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            ch = reset(preset="ch_sample")
            assert client.req("GET", "/api/auth/me", token=old_session)[0] == 401
            assert [u["name"] for u in ch["users"]] == ["Alex Morgan", "Jordan", "Taylor"]
            assert len(ch["trips"]) == 1
            alex = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            trip = client.req("GET", "/api/trips/1", token=alex)[1]["trip"]
            assert trip["gear"]["summary"]["progressPercent"] == 33.3
            assert [m["name"] for m in trip["members"]] == ["Alex Morgan", "Jordan", "Taylor"]
            empty = reset(empty_trips=True)
            assert empty["trips"] == []
            alex = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            assert client.req("GET", "/api/trips", token=alex)[1]["trips"] == []
            reset(empty_t1_gear=True, invite_b=False)
            alex = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            assert client.req("GET", "/api/trips/1", token=alex)[1]["trip"]["gear"]["items"] == []
            cli_db = Path(tmp_dir.name) / "cli_fixture.sqlite3"
            completed = subprocess.run([sys.executable, "-m", "backend.seed_qa",
                "--no-invite-b", "--empty-t1-gear"], cwd=str(ROOT_DIR),
                env={**os.environ, "CAMPBUDDY_DB": str(cli_db)},
                capture_output=True, text=True, timeout=15)
            assert completed.returncode == 0, completed.stderr
            with closing(db.get_connection(cli_db)) as conn:
                assert conn.execute("SELECT COUNT(*) FROM trip_members WHERE trip_id=1").fetchone()[0] == 1
                assert conn.execute("SELECT COUNT(*) FROM gear_items").fetchone()[0] == 0
            reset()

        check("SEC-02", "QA mode, same-origin JSON reset token and alternate fixtures", test_reset_protection_and_presets)

        # ---------- NEW 3: malformed requests, strict numbers and static paths ----------
        def test_strict_inputs_and_paths():
            reset()
            alex = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            for quantity in (True, 1.5, "2", 2**40):
                status, _ = client.req("POST", "/api/trips/1/gear", {
                    "itemName": "Strict quantity", "quantity": quantity, "category": "Other",
                }, token=alex)
                assert status == 400, quantity
            for quantity in (True, 1.5, "2", 0, 5):
                status, _ = client.req("POST", "/api/gear/2/claim",
                                       {"claimQuantity": quantity}, token=alex)
                assert status == 400, quantity
            assert client.req("GET", "/api/trips/1/gear", token=alex)[1]["items"][1]["quantity"] == 4
            for latitude in (True, float("nan"), float("inf")):
                status, _ = client.req("POST", "/api/trips/1/pins", {
                    "title": "Bad coordinate", "latitude": latitude, "longitude": -119.55,
                }, token=alex)
                assert status == 400, latitude
            for body in (b'{"email": NaN}', b'{"email": 1e999}', b'{"email": '):
                status, _, _ = client.raw("POST", "/api/auth/login", body,
                                          headers={"Content-Type": "application/json"})
                assert status == 400, body
            for size in ("-1", "abc", str(2**31)):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.putrequest("POST", "/api/auth/login")
                    conn.putheader("Content-Type", "application/json")
                    conn.putheader("Content-Length", size)
                    conn.endheaders()
                    response = conn.getresponse()
                    response.read()
                    assert response.status in (400, 413), (size, response.status)
                finally:
                    conn.close()
            for path in ("/%2e%2e/backend/db.py", "/%2e%2e/README.md"):
                assert client.raw("GET", path)[0] == 404, path
            assert client.req("GET", "/api/trips/1", token=alex)[0] == 200

        check("SEC-03", "Strict JSON and numeric validation, bad HTTP lengths and traversal denial", test_strict_inputs_and_paths)

        # ---------- NEW 4: leader-only gear and trip role enforcement ----------
        def test_leader_roles_and_idor():
            reset()
            alex = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            sam = login("sam.lee@campbuddy.test", "TrailTest!2026")[1]["token"]
            mia = login("mia.chen@campbuddy.test", "TrailTest!2026")[1]["token"]
            assert client.req("PATCH", "/api/gear/1", {"itemName": "Member edit"}, token=sam)[0] == 403
            assert client.req("DELETE", "/api/gear/1", token=sam)[0] == 403
            assert client.req("PATCH", "/api/trips/1", {"tripName": "Member trip edit"}, token=sam)[0] == 403
            assert client.req("POST", "/api/trips/1/members", {"email": "mia.chen@campbuddy.test"}, token=sam)[0] == 403
            assert client.req("DELETE", "/api/trips/1/members/1", token=sam)[0] == 403
            assert client.req("POST", "/api/trips/2/gear", {
                "itemName": "IDOR", "quantity": 1, "category": "Other"}, token=sam)[0] == 403
            assert client.req("POST", "/api/trips/2/pins", {
                "title": "IDOR", "latitude": 37.7, "longitude": -119.5}, token=alex)[0] == 403
            assert client.req("POST", "/api/gear/1/claim", {}, token=mia)[0] == 403
            gear = client.req("GET", "/api/trips/1/gear", token=alex)[1]["items"]
            assert gear[0]["itemName"] == "Tent" and len(gear) == 3
            assert client.req("POST", "/api/trips/1/gear", {
                "itemName": "Member contribution", "quantity": 1, "category": "Other"}, token=sam)[0] == 201
            code, partial = client.req("POST", "/api/gear/2/claim",
                                       {"claimQuantity": 2}, token=sam)
            assert code == 200, partial
            bag_rows = [gear for gear in partial["gear"]["items"]
                        if gear["itemName"] == "Sleeping Bags"]
            assert sorted((g["quantity"], g["status"], g["assignedUserId"])
                          for g in bag_rows) == [(2, "ASSIGNED", 2), (2, "UNASSIGNED", None)]

        check("AUTH-04", "Members can contribute but cannot edit/delete gear or use leader routes", test_leader_roles_and_idor)

        # ---------- NEW 5: offline map IDs cannot cross trips or accounts ----------
        def test_offline_area_scopes():
            reset()
            alex = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            sam = login("sam.lee@campbuddy.test", "TrailTest!2026")[1]["token"]
            mia = login("mia.chen@campbuddy.test", "TrailTest!2026")[1]["token"]
            def area(name):
                return {"id": "same-id", "name": name, "bounds": {
                    "south": 37.71, "west": -119.63, "north": 37.77, "east": -119.53,
                }, "minZoom": 11, "maxZoom": 12, "tileCount": 4, "sizeMb": 0.1,
                    "status": "Available Offline"}
            assert client.req("POST", "/api/trips/1/offline-areas", area("Alex area"), token=alex)[0] == 201
            assert client.req("POST", "/api/trips/1/offline-areas", area("Sam area"), token=sam)[0] == 201
            assert client.req("POST", "/api/trips/2/offline-areas", area("Mia area"), token=mia)[0] == 201
            for tok, trip_id, expected in ((alex, 1, "Alex area"),
                                           (sam, 1, "Sam area"), (mia, 2, "Mia area")):
                found = client.req("GET", f"/api/trips/{trip_id}", token=tok)[1]["trip"]["offlineAreas"]
                assert len(found) == 1 and found[0]["name"] == expected, found
            assert client.req("POST", "/api/trips/2/offline-areas", area("attack"), token=alex)[0] == 403
            assert client.req("DELETE", "/api/trips/1/offline-areas/same-id", token=mia)[0] == 403
            assert client.req("DELETE", "/api/trips/1/offline-areas/same-id", token=alex)[0] == 200
            assert client.req("GET", "/api/trips/1", token=sam)[1]["trip"]["offlineAreas"][0]["name"] == "Sam area"
            assert client.req("GET", "/api/trips/2", token=mia)[1]["trip"]["offlineAreas"][0]["name"] == "Mia area"
            bad = area("bad"); bad["tileCount"] = True
            assert client.req("POST", "/api/trips/1/offline-areas", bad, token=alex)[0] == 400

        check("DATA-05", "Offline areas are scoped by user and trip with collision-safe IDs", test_offline_area_scopes)

        # ---------- NEW 6: saved campsite belongs to one account ----------
        def test_personal_saved_campsites():
            reset()
            alex = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            sam = login("sam.lee@campbuddy.test", "TrailTest!2026")[1]["token"]
            mia = login("mia.chen@campbuddy.test", "TrailTest!2026")[1]["token"]
            site = "cs-upper-pines"
            assert client.req("GET", "/api/saved-campsites", token=alex)[1]["campsites"] == []
            for _ in range(2):
                assert client.req("POST", "/api/saved-campsites", {"campsiteId": site}, token=alex)[0] == 200
            assert [c["id"] for c in client.req("GET", "/api/saved-campsites", token=alex)[1]["campsites"]] == [site]
            assert client.req("GET", "/api/saved-campsites", token=sam)[1]["campsites"] == []
            assert client.req("GET", "/api/saved-campsites", token=mia)[1]["campsites"] == []
            assert client.req("DELETE", f"/api/saved-campsites/{site}", token=sam)[0] == 404
            assert client.req("POST", "/api/saved-campsites", {"campsiteId": "invalid"}, token=alex)[0] == 404
            assert client.req("DELETE", f"/api/saved-campsites/{site}", token=alex)[0] == 200
            assert client.req("GET", "/api/saved-campsites", token=alex)[1]["campsites"] == []

        check("DATA-06", "Saved campsite toggles are personal and idempotent", test_personal_saved_campsites)

        # ---------- NEW 7: all preference categories and removed-member cleanup ----------
        def test_notification_preferences_cleanup():
            reset()
            alex = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            sam = login("sam.lee@campbuddy.test", "TrailTest!2026")[1]["token"]
            off = {"gearAdded": False, "gearClaimedPacked": False,
                   "tripUpdates": False, "invitations": False}
            code, data = client.req("PATCH", "/api/notifications/preferences", off, token=sam)
            assert code == 200 and data["preferences"] == off
            assert client.req("PATCH", "/api/notifications/preferences", {"gearAdded": 1}, token=sam)[0] == 400
            assert client.req("POST", "/api/trips/1/gear", {
                "itemName": "Muted lantern", "quantity": 1, "category": "Safety"}, token=alex)[0] == 201
            assert client.req("POST", "/api/gear/1/claim", {}, token=alex)[0] == 200
            assert client.req("POST", "/api/gear/1/pack", {}, token=alex)[0] == 200
            assert client.req("PATCH", "/api/trips/1", {"endDate": "2026-11-23"}, token=alex)[0] == 200
            assert client.req("POST", "/api/trips/1/pins", {
                "title": "Quiet pin", "latitude": 37.7381, "longitude": -119.5668}, token=alex)[0] == 201
            assert client.req("GET", "/api/notifications", token=sam)[1]["unreadCount"] == 0
            on = {key: True for key in off}
            assert client.req("PATCH", "/api/notifications/preferences", on, token=sam)[0] == 200
            assert client.req("POST", "/api/trips/1/gear", {
                "itemName": "Loud lantern", "quantity": 1, "category": "Safety"}, token=alex)[0] == 201
            assert client.req("POST", "/api/gear/2/claim", {}, token=alex)[0] == 200
            assert client.req("PATCH", "/api/trips/1", {"endDate": "2026-11-24"}, token=alex)[0] == 200
            assert client.req("GET", "/api/notifications", token=sam)[1]["unreadCount"] == 3
            with closing(db.get_connection()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany("""
                    INSERT INTO notifications(trip_id,recipient_user_id,message,is_read,created_at)
                    VALUES (1, 2, ?, 0, ?)
                """, [(f"Extra notice {number}", db.utc_now()) for number in range(101)])
                conn.execute("COMMIT")
            notices = client.req("GET", "/api/notifications", token=sam)[1]
            assert notices["unreadCount"] == 104 and len(notices["notifications"]) == 100
            assert client.req("POST", "/api/notifications/read", {}, token=sam)[0] == 200
            assert client.req("GET", "/api/notifications", token=sam)[1]["unreadCount"] == 0
            assert client.req("DELETE", "/api/trips/1/members/2", token=alex)[0] == 200
            assert client.req("GET", "/api/notifications", token=sam)[1]["notifications"] == []
            assert client.req("GET", "/api/trips/1", token=sam)[0] == 403
            reset(invite_b=False)
            alex = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
            sam = login("sam.lee@campbuddy.test", "TrailTest!2026")[1]["token"]
            assert client.req("PATCH", "/api/notifications/preferences", {"invitations": False}, token=sam)[0] == 200
            assert client.req("POST", "/api/trips/1/members", {"email": "sam.lee@campbuddy.test"}, token=alex)[0] == 201
            assert client.req("GET", "/api/notifications", token=sam)[1]["unreadCount"] == 0
            assert client.req("DELETE", "/api/trips/1/members/2", token=alex)[0] == 200
            assert client.req("PATCH", "/api/notifications/preferences", {"invitations": True}, token=sam)[0] == 200
            assert client.req("POST", "/api/trips/1/members", {"email": "sam.lee@campbuddy.test"}, token=alex)[0] == 201
            notices = client.req("GET", "/api/notifications", token=sam)[1]
            assert notices["unreadCount"] == 1 and "invited" in notices["notifications"][0]["message"]

        check("NOTIF-07", "Notification preferences filter events; removed members lose notices", test_notification_preferences_cleanup)

        # ---------- NEW 8: three write races preserve ownership invariants ----------
        def test_pack_delete_member_races():
            def simultaneous(left, right):
                barrier = threading.Barrier(3)
                outcomes = []
                failures = []
                def runner(request):
                    try:
                        barrier.wait(timeout=5)
                        outcomes.append(request())
                    except Exception as exc:
                        failures.append(exc)
                a = threading.Thread(target=runner, args=(left,))
                b = threading.Thread(target=runner, args=(right,))
                a.start(); b.start(); barrier.wait(timeout=5)
                a.join(timeout=10); b.join(timeout=10)
                assert not a.is_alive() and not b.is_alive() and not failures, failures
                assert len(outcomes) == 2, outcomes
                return outcomes
            for scenario in ("unclaim", "delete", "remove"):
                reset()
                alex = login("alex.morgan@campbuddy.test", "TrailTest!2026")[1]["token"]
                sam = login("sam.lee@campbuddy.test", "TrailTest!2026")[1]["token"]
                assert client.req("POST", "/api/gear/1/claim", {}, token=sam)[0] == 200
                competitor = (
                    (lambda: client.req("POST", "/api/gear/1/unclaim", {}, token=sam)) if scenario == "unclaim"
                    else (lambda: client.req("DELETE", "/api/gear/1", token=alex)) if scenario == "delete"
                    else (lambda: client.req("DELETE", "/api/trips/1/members/2", token=alex))
                )
                outcomes = simultaneous(lambda: client.req("POST", "/api/gear/1/pack", {}, token=sam), competitor)
                statuses = [status for status, _ in outcomes]
                assert any(status == 200 for status in statuses), (scenario, outcomes)
                assert all(status in (200, 400, 403, 404, 409) for status in statuses), (scenario, outcomes)
                items = client.req("GET", "/api/trips/1/gear", token=alex)[1]["items"]
                item = next((gear for gear in items if gear["id"] == 1), None)
                if scenario == "delete":
                    assert item is None, (scenario, item)
                else:
                    assert item and item["status"] == "UNASSIGNED" and item["assignedUserId"] is None, (scenario, item)
                if scenario == "remove":
                    assert client.req("GET", "/api/trips/1", token=sam)[0] == 403

        check("RACE-08", "Pack/unclaim, pack/delete and pack/remove races never orphan packed gear", test_pack_delete_member_races)

        # ---------- NEW 9: validated, capped local tile proxy without network ----------
        def test_tile_proxy_bounds_and_caps():
            for path in ("/api/map/tile/17/0/0", "/api/map/tile/12/0/4096",
                         "/api/map/tile/12/4096/0", "/api/map/tile/12/-1/0"):
                assert client.req("GET", path)[0] == 400, path
            original_opener = server_module.TILE_OPENER
            class Headers:
                def __init__(self, mime="image/png", length=None):
                    self.mime, self.length = mime, length
                def get_content_type(self):
                    return self.mime
                def get(self, key, default=None):
                    return self.length if key == "Content-Length" and self.length is not None else default
            class Response:
                def __init__(self, body, mime="image/png", length=None):
                    self.body, self.headers = body, Headers(mime, length)
                def __enter__(self):
                    return self
                def __exit__(self, *_args):
                    return False
                def read(self, size):
                    assert size == server_module.MAX_TILE_BYTES + 1
                    return self.body[:size]
            class Opener:
                def __init__(self):
                    self.body = b"\x89PNG\r\n\x1a\n" + b"tile-data"
                    self.mime = "image/png"
                    self.length = None
                    self.calls = []
                def open(self, request, timeout):
                    assert timeout <= 8
                    self.calls.append(request.full_url)
                    return Response(self.body, self.mime, self.length)
            fake = Opener()
            server_module.TILE_OPENER = fake
            try:
                status, body, headers = client.raw("GET", "/api/map/tile/12/1583/706")
                assert status == 200 and body == fake.body and headers["Content-Type"] == "image/png"
                assert fake.calls == [server_module.USGS_TILE_TEMPLATE.format(z=12, y=1583, x=706)]
                fake.body = b"\x89PNG\r\n\x1a\n" + b"x" * (server_module.MAX_TILE_BYTES + 1)
                assert client.req("GET", "/api/map/tile/12/1583/706")[0] == 502
                fake.body = b"\x89PNG\r\n\x1a\n" + b"tile-data"
                fake.length = str(server_module.MAX_TILE_BYTES + 1)
                assert client.req("GET", "/api/map/tile/12/1583/706")[0] == 502
                fake.length = None
                fake.mime = "text/html"
                assert client.req("GET", "/api/map/tile/12/1583/706")[0] == 502
                fake.mime = "image/png"
                slots = server_module.TILE_FETCH_SLOTS
                held = 0
                try:
                    for _ in range(6):
                        assert slots.acquire(blocking=False)
                        held += 1
                    assert client.req("GET", "/api/map/tile/12/1583/706")[0] == 503
                finally:
                    for _ in range(held):
                        slots.release()
            finally:
                server_module.TILE_OPENER = original_opener

        check("MAP-09", "Tile coordinates, upstream MIME, byte cap and concurrency slots", test_tile_proxy_bounds_and_caps)

    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        tmp_dir.cleanup()
        for key, old_value in saved_env.items():
            if old_value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_value

    passed = sum(1 for r in results if r[2] == "PASS")
    failed = sum(1 for r in results if r[2] == "FAIL")
    print(f"\n=== Test Summary: {passed} passed, {failed} failed ===")
    if failed > 0:
        sys.exit(1)


if __name__ == "__main__":
    run_all_tests()

