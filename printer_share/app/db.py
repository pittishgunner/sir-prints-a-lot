"""MariaDB storage for Printer Share (HA's MariaDB app, core-mariadb).

Bootstrap: the Supervisor's `mysql` service (config.yaml `services: mysql:want`)
hands this app the MariaDB `service` login, which has ALL PRIVILEGES ON *.*.
It is used only here, once per start, to create the `printer_share` database
and a `printer_share` user limited to it (password kept in /data/db.json);
everything else runs as that user, so a bug cannot touch the recorder or any
other database.

One connection, guarded by a lock (PyMySQL connections are not thread safe);
calls come from the event loop and from asyncio.to_thread workers.
"""

import asyncio
import json
import logging
import secrets
import threading
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
import pymysql

log = logging.getLogger("printer_share.db")

DB_NAME = "printer_share"
DB_USER = "printer_share"
CREDS_FILE = Path("/data/db.json")
SCHEMA_VERSION = 8              # 2: users, sessions, audit (2.0.0); 3: spool ledger (2.1.0); 4: nozzles (2.2.0); 5: swap checks (2.3.0)
                                # 6: projects (2.4.0); 7: plate washes (2.7.0); 8: orders (2.8.0)

TS = "updated_at TIMESTAMP(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6)"
SCHEMA = [
    f"""CREATE TABLE IF NOT EXISTS kv (k VARCHAR(64) PRIMARY KEY, v LONGTEXT, {TS})""",
    # Raw print records: Bambu Cloud tasks and the app's own recorder.
    f"""CREATE TABLE IF NOT EXISTS print_cloud (id VARCHAR(32) PRIMARY KEY, start_at DATETIME NULL,
        data LONGTEXT NOT NULL, {TS}, KEY (start_at))""",
    f"""CREATE TABLE IF NOT EXISTS print_local (id VARCHAR(32) PRIMARY KEY, start_at DATETIME NULL,
        data LONGTEXT NOT NULL, {TS}, KEY (start_at))""",
    f"""CREATE TABLE IF NOT EXISTS print_energy (print_id VARCHAR(32) PRIMARY KEY, kwh DOUBLE NULL, {TS})""",
    # What people add to prints.
    f"""CREATE TABLE IF NOT EXISTS print_notes (print_id VARCHAR(32) PRIMARY KEY, text TEXT NOT NULL,
        noted_at VARCHAR(40) NULL, noted_by VARCHAR(40) NULL, {TS})""",
    f"""CREATE TABLE IF NOT EXISTS print_favourites (print_id VARCHAR(32) PRIMARY KEY, starred_at VARCHAR(40) NULL, {TS})""",
    f"""CREATE TABLE IF NOT EXISTS print_deleted (print_id VARCHAR(32) PRIMARY KEY, title VARCHAR(255) NULL,
        start_at VARCHAR(40) NULL, used_g DOUBLE NULL, cost DOUBLE NULL, kwh DOUBLE NULL, result VARCHAR(20) NULL,
        deleted_at VARCHAR(40) NULL, deleted_by VARCHAR(40) NULL, {TS})""",
    # Projects (2.4): plates that belong together. A queue item names its project (in queue_items.extra);
    # a print is linked when its queue item printed, or by hand. project_id '' = taken out by hand
    # (the automatic link then leaves it alone).
    f"""CREATE TABLE IF NOT EXISTS projects (id VARCHAR(16) PRIMARY KEY, name VARCHAR(80) NOT NULL,
        starred_at VARCHAR(40) NULL, created_at VARCHAR(40) NULL, created_by VARCHAR(60) NULL, {TS})""",
    f"""CREATE TABLE IF NOT EXISTS print_projects (print_id VARCHAR(32) PRIMARY KEY, project_id VARCHAR(16) NOT NULL,
        by_who VARCHAR(60) NULL, at VARCHAR(40) NULL, {TS}, KEY (project_id))""",
    # Up next.
    f"""CREATE TABLE IF NOT EXISTS queue_items (id VARCHAR(40) PRIMARY KEY, pos INT NOT NULL, status VARCHAR(16) NOT NULL,
        title VARCHAR(255) NOT NULL, file VARCHAR(500) NULL, session VARCHAR(80) NULL, minutes INT NULL,
        added VARCHAR(40) NULL, extra LONGTEXT NULL, {TS})""",
    f"""CREATE TABLE IF NOT EXISTS events (seq INT PRIMARY KEY, type VARCHAR(20) NOT NULL, item VARCHAR(40) NULL,
        title VARCHAR(255) NULL, session VARCHAR(80) NULL, message TEXT NULL, at DATETIME NULL, {TS})""",
    # Spools.
    f"""CREATE TABLE IF NOT EXISTS spools (id VARCHAR(16) PRIMARY KEY, pos INT NOT NULL, product VARCHAR(120) NULL,
        kg DOUBLE NOT NULL DEFAULT 1, shop VARCHAR(80) NULL, bought VARCHAR(20) NULL, state VARCHAR(12) NOT NULL,
        rfid VARCHAR(64) NULL, note VARCHAR(255) NULL, opened VARCHAR(20) NULL,
        emptied VARCHAR(20) NULL, ams_remain DOUBLE NULL, ams_seen VARCHAR(40) NULL, extra LONGTEXT NULL, {TS},
        UNIQUE KEY (rfid))""",
    f"""CREATE TABLE IF NOT EXISTS spool_loads (id INT AUTO_INCREMENT PRIMARY KEY, spool_id VARCHAR(16) NOT NULL,
        slot VARCHAR(8) NOT NULL, from_at DATETIME NOT NULL, to_at DATETIME NULL, loaded_by VARCHAR(20) NULL, {TS},
        KEY (slot, from_at), KEY (spool_id))""",
    f"""CREATE TABLE IF NOT EXISTS ams_slots (slot VARCHAR(8) PRIMARY KEY, sig VARCHAR(120) NULL, rfid TINYINT NULL,
        since VARCHAR(40) NULL, {TS})""",
    f"""CREATE TABLE IF NOT EXISTS spool_pending (slot VARCHAR(8) PRIMARY KEY, data LONGTEXT NOT NULL, {TS})""",
    # Swap checks (2.3): every spool change the app made on its own (RFID tag bound, guess,
    # "which spool?", a spool taken out) waits here until someone confirms or corrects it.
    f"""CREATE TABLE IF NOT EXISTS spool_checks (id INT PRIMARY KEY, kind VARCHAR(12) NOT NULL, slot VARCHAR(8) NOT NULL,
        spool_id VARCHAR(16) NULL, at VARCHAR(40) NOT NULL, done VARCHAR(40) NULL, data LONGTEXT NULL, {TS}, KEY (done))""",
    # Spool ledger (2.1): left = start weight - grams charged by prints + corrections.
    # A correction stores the difference to the ledger at that moment (delta_g) and
    # what it was set to (set_to_g), so later prints keep counting down from there.
    f"""CREATE TABLE IF NOT EXISTS spool_corrections (id INT AUTO_INCREMENT PRIMARY KEY, spool_id VARCHAR(16) NOT NULL,
        at DATETIME NOT NULL, delta_g DOUBLE NOT NULL, set_to_g DOUBLE NULL, by_who VARCHAR(60) NULL,
        note VARCHAR(255) NULL, {TS}, KEY (spool_id))""",
    # Grams a print really used, when the planned grams x progress are wrong
    # (e.g. a print that "finished" while printing air).
    f"""CREATE TABLE IF NOT EXISTS print_grams (print_id VARCHAR(32) PRIMARY KEY, grams DOUBLE NOT NULL,
        by_who VARCHAR(60) NULL, at DATETIME NULL, note VARCHAR(255) NULL, {TS})""",
    # Nozzles (2.2): every nozzle owned and which one was on the printer when.
    f"""CREATE TABLE IF NOT EXISTS nozzles (id VARCHAR(16) PRIMARY KEY, pos INT NOT NULL, size DOUBLE NOT NULL,
        type VARCHAR(24) NULL, flow VARCHAR(16) NULL, state VARCHAR(12) NOT NULL, bought VARCHAR(20) NULL,
        shop VARCHAR(80) NULL, note VARCHAR(255) NULL, retired VARCHAR(20) NULL, extra LONGTEXT NULL, {TS})""",
    f"""CREATE TABLE IF NOT EXISTS nozzle_installs (id INT AUTO_INCREMENT PRIMARY KEY, nozzle_id VARCHAR(16) NOT NULL,
        from_at DATETIME NOT NULL, to_at DATETIME NULL, by_who VARCHAR(20) NULL, {TS}, KEY (from_at), KEY (nozzle_id))""",
    # Plate washes (2.7, plate.py): when the build plate was washed. "plate" names the plate for a
    # future second one (NULL = the only plate). by_who / note never reach the page.
    f"""CREATE TABLE IF NOT EXISTS plate_washes (id INT AUTO_INCREMENT PRIMARY KEY, at DATETIME NOT NULL,
        by_who VARCHAR(60) NULL, note VARCHAR(255) NULL, plate VARCHAR(40) NULL, {TS}, KEY (at))""",
    # What the printer did to the plate that the history doesn't keep: pauses with an error and failures,
    # with the layer they happened at. adhesion = an adhesion-type error (spaghetti, first layer);
    # early = within the first plate.EARLY_LAYERS layers (the "wash before resending" reminder).
    f"""CREATE TABLE IF NOT EXISTS plate_events (id INT AUTO_INCREMENT PRIMARY KEY, at DATETIME NOT NULL,
        kind VARCHAR(12) NOT NULL, layer INT NULL, code VARCHAR(255) NULL, text VARCHAR(500) NULL,
        adhesion TINYINT NOT NULL DEFAULT 0, early TINYINT NOT NULL DEFAULT 0, job_start VARCHAR(40) NULL, {TS},
        KEY (at))""",
    # Orders (2.8, orders.py): what was bought, from whom, when and for how much (amounts in the
    # order's currency, rate = install currency per 1 of it). No names / addresses / phones.
    f"""CREATE TABLE IF NOT EXISTS orders (id VARCHAR(16) PRIMARY KEY, pos INT NOT NULL, shop VARCHAR(80) NOT NULL,
        order_no VARCHAR(80) NULL, placed VARCHAR(40) NOT NULL, arrived VARCHAR(40) NULL, status VARCHAR(12) NOT NULL,
        currency VARCHAR(8) NULL, rate DOUBLE NULL, subtotal DOUBLE NULL, shipping DOUBLE NULL, vat DOUBLE NULL,
        credit DOUBLE NULL, total DOUBLE NULL, paid DOUBLE NULL, note TEXT NULL, extra LONGTEXT NULL, {TS})""",
    f"""CREATE TABLE IF NOT EXISTS order_lines (order_id VARCHAR(16) NOT NULL, idx INT NOT NULL, kind VARCHAR(16) NOT NULL,
        product VARCHAR(160) NOT NULL, variant VARCHAR(160) NULL, sku VARCHAR(40) NULL, qty INT NOT NULL,
        kg DOUBLE NULL, list_price DOUBLE NULL, discount DOUBLE NULL, price DOUBLE NOT NULL,
        gift TINYINT NOT NULL DEFAULT 0, note VARCHAR(255) NULL, spools VARCHAR(500) NULL, extra LONGTEXT NULL, {TS},
        PRIMARY KEY (order_id, idx))""",
    # AMS RFID readings over time (one row per change).
    """CREATE TABLE IF NOT EXISTS ams_readings (id BIGINT AUTO_INCREMENT PRIMARY KEY, at DATETIME NOT NULL,
        slot VARCHAR(8) NOT NULL, spool_id VARCHAR(16) NULL, remain INT NULL, rfid VARCHAR(64) NULL,
        KEY (spool_id, at), KEY (at))""",
    # Derived, rewritten by the app from the merged history: for phpMyAdmin / Grafana.
    f"""CREATE TABLE IF NOT EXISTS prints (id VARCHAR(32) PRIMARY KEY, local_id VARCHAR(32) NULL, title VARCHAR(255) NULL,
        design_title VARCHAR(255) NULL, profile VARCHAR(255) NULL, start_at DATETIME NULL, end_at DATETIME NULL,
        duration_s INT NULL, result VARCHAR(20) NULL, planned_g DOUBLE NULL, used_g DOUBLE NULL, cost DOUBLE NULL,
        kwh DOUBLE NULL, fav TINYINT NOT NULL DEFAULT 0, deleted TINYINT NOT NULL DEFAULT 0, note TEXT NULL,
        makerworld VARCHAR(255) NULL, nozzle_id VARCHAR(16) NULL, {TS}, KEY (start_at))""",
    """CREATE TABLE IF NOT EXISTS print_filaments (print_id VARCHAR(32) NOT NULL, idx INT NOT NULL, slot VARCHAR(8) NULL,
        spool_id VARCHAR(16) NULL, product VARCHAR(120) NULL, color VARCHAR(8) NULL, grams DOUBLE NULL, cost DOUBLE NULL,
        price_match VARCHAR(12) NULL, PRIMARY KEY (print_id, idx), KEY (spool_id))""",
    # People (2.0, auth.py). The built-in admin (Configuration tab) is user_id 0 and has no row.
    f"""CREATE TABLE IF NOT EXISTS users (id INT AUTO_INCREMENT PRIMARY KEY, username VARCHAR(40) NOT NULL,
        name VARCHAR(60) NULL, pw_hash VARCHAR(255) NOT NULL, role VARCHAR(16) NOT NULL,
        perms_add VARCHAR(255) NULL, perms_remove VARCHAR(255) NULL, enabled TINYINT NOT NULL DEFAULT 1,
        created_at DATETIME NULL, created_by VARCHAR(60) NULL, last_seen DATETIME NULL, pw_changed DATETIME NULL,
        prefs LONGTEXT NULL, {TS}, UNIQUE KEY (username))""",
    # One row per logged-in device; id = SHA-256 of the cookie's token.
    f"""CREATE TABLE IF NOT EXISTS sessions (id CHAR(64) PRIMARY KEY, user_id INT NOT NULL, cred VARCHAR(16) NULL,
        created_at DATETIME NOT NULL, last_seen DATETIME NOT NULL, ip VARCHAR(64) NULL, agent VARCHAR(255) NULL,
        {TS}, KEY (user_id), KEY (last_seen))""",
    """CREATE TABLE IF NOT EXISTS audit (id BIGINT AUTO_INCREMENT PRIMARY KEY, at DATETIME NOT NULL, user_id INT NULL,
        who VARCHAR(60) NULL, action VARCHAR(40) NOT NULL, detail VARCHAR(500) NULL, ip VARCHAR(64) NULL,
        KEY (at), KEY (user_id))""",
]


# ---------------------------------------------------------------- time helpers

def to_dt(value) -> datetime | None:
    """ISO string -> naive UTC datetime (what DATETIME columns hold)."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def to_iso(value) -> str | None:
    """Naive UTC datetime from a DATETIME column -> ISO string with +00:00."""
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- connection

class DB:
    def __init__(self, host: str, port: int, user: str, password: str, database: str):
        self.args = dict(host=host, port=port, user=user, password=password, database=database, charset="utf8mb4",
                         autocommit=True, connect_timeout=5, read_timeout=30, write_timeout=30)
        self.con = None
        self.lock = threading.Lock()

    def _con(self):
        if self.con is None:
            self.con = pymysql.connect(**self.args)
        else:
            self.con.ping(reconnect=True)
        return self.con

    def call(self, fn):
        """fn(cursor) with autocommit; returns its result."""
        with self.lock:
            try:
                with self._con().cursor() as cur:
                    return fn(cur)
            except pymysql.err.OperationalError:
                self.con = None      # reconnect next time
                raise

    def tx(self, fn):
        """fn(cursor) in one transaction: all of it or nothing."""
        with self.lock:
            con = self._con()
            try:
                con.begin()
                with con.cursor() as cur:
                    out = fn(cur)
                con.commit()
                return out
            except Exception:
                try:
                    con.rollback()
                except pymysql.err.Error:
                    self.con = None
                raise

    def kv_get(self, key: str, default=None):
        def q(cur):
            cur.execute("SELECT v FROM kv WHERE k=%s", (key,))
            row = cur.fetchone()
            return json.loads(row[0]) if row and row[0] is not None else default
        return self.call(q)

    def kv_set(self, key: str, value) -> None:
        self.call(lambda cur: cur.execute("REPLACE INTO kv (k, v) VALUES (%s, %s)",
                                          (key, json.dumps(value, ensure_ascii=False))))

    def kv_delete(self, *keys: str) -> None:
        if keys:
            self.call(lambda cur: cur.execute(f"DELETE FROM kv WHERE k IN ({', '.join(['%s'] * len(keys))})", keys))


# ---------------------------------------------------------------- bootstrap

def _read_creds() -> dict:
    try:
        c = json.loads(CREDS_FILE.read_text())
        if c.get("password"):
            return c
    except (OSError, ValueError):
        pass
    return {"user": DB_USER, "password": secrets.token_urlsafe(32)}


def _setup(svc: dict) -> DB:
    own = _read_creds()
    root = pymysql.connect(host=svc["host"], port=int(svc.get("port") or 3306), user=svc["username"],
                           password=svc["password"], charset="utf8mb4", autocommit=True, connect_timeout=5)
    try:
        with root.cursor() as cur:
            cur.execute(f"CREATE DATABASE IF NOT EXISTS `{DB_NAME}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
            cur.execute(f"CREATE USER IF NOT EXISTS '{DB_USER}'@'%%' IDENTIFIED BY %s", (own["password"],))
            # Re-applied every start: the MariaDB app could recreate users.
            cur.execute(f"ALTER USER '{DB_USER}'@'%%' IDENTIFIED BY %s", (own["password"],))
            cur.execute(f"GRANT ALL PRIVILEGES ON `{DB_NAME}`.* TO '{DB_USER}'@'%'")
    finally:
        root.close()
    tmp = CREDS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(own))
    tmp.replace(CREDS_FILE)
    db = DB(svc["host"], int(svc.get("port") or 3306), DB_USER, own["password"], DB_NAME)

    def schema(cur):
        for ddl in SCHEMA:
            cur.execute(ddl)
    db.call(schema)
    if (db.kv_get("schema_version") or 0) < 3:
        # 3: spools.adjust_g replaced by spool_corrections (it was 0 / empty on every spool).
        def adjust(cur):
            cur.execute("SHOW COLUMNS FROM spools LIKE 'adjust_g'")
            if not cur.fetchone():
                return
            cur.execute("SELECT id, adjust_g FROM spools WHERE adjust_g IS NOT NULL AND adjust_g <> 0")
            for sid, g in cur.fetchall():
                cur.execute("INSERT INTO spool_corrections (spool_id, at, delta_g, by_who, note) "
                            "VALUES (%s, UTC_TIMESTAMP(), %s, 'migration', 'was adjust_g')", (sid, -g))
            cur.execute("ALTER TABLE spools DROP COLUMN IF EXISTS adjust_g")
        db.call(adjust)
    if (db.kv_get("schema_version") or 0) < 4:
        # 4: the derived prints table names the nozzle each print used (nozzles tables: CREATE above).
        db.call(lambda cur: cur.execute("ALTER TABLE prints ADD COLUMN IF NOT EXISTS nozzle_id VARCHAR(16) NULL AFTER makerworld"))
    if db.kv_get("schema_version") != SCHEMA_VERSION:
        db.kv_set("schema_version", SCHEMA_VERSION)
    return db


async def connect(http: aiohttp.ClientSession, token: str) -> DB:
    """Waits (retrying) until MariaDB is usable; the app needs it to run."""
    delay = 5
    while True:
        try:
            async with http.get("http://supervisor/services/mysql", headers={"Authorization": f"Bearer {token}"},
                                timeout=aiohttp.ClientTimeout(total=10)) as resp:
                body = await resp.json(content_type=None)
            svc = body.get("data") or {}
            if resp.status != 200 or not svc.get("username"):
                raise RuntimeError(f"mysql service unavailable (HTTP {resp.status}): {body.get('message')}")
            db = await asyncio.to_thread(_setup, svc)
            log.info("MariaDB ready: %s@%s:%s/%s", DB_USER, svc["host"], svc.get("port") or 3306, DB_NAME)
            return db
        except Exception as err:  # noqa: BLE001
            log.warning("MariaDB not ready (%s); retrying in %d s", err, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)
