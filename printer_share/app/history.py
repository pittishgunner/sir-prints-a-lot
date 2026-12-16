"""Print history for Printer Share.

Two sources, merged into one list kept in /data/history.json:

* Local recorder: watches the printer's Home Assistant entities and records
  every job when it ends (finished, failed or cancelled), with a copy of the
  cover image. Works without any cloud access.
* Bambu Cloud: the same task list the Bambu Lab integration reads
  (/v1/user-service/my/tasks). It adds jobs from before this app existed,
  thumbnails and MakerWorld design ids. The token is read, on every sync, from
  the Bambu Lab integration's own config entry, so it follows that
  integration's re-authentication. The token is never logged or sent anywhere
  except api.bambulab.com.

A cloud job and a local job are the same print when their start times are
within MATCH_SECONDS; the cloud entry is kept and the local one is folded in.

The merged list is also published to Home Assistant as sensor.printer_history,
with thumbnails copied to /config/www/print_history/ (served at
/local/print_history/ under random file names).

Cost: each cloud task lists, per AMS slot, the filament and the grams it
uses (amsDetailMapping). Every slot is priced from the price table
(prices.py) at view time, so editing the table re-prices the whole history.
Bambu reports PLANNED grams: a finished print counts in full, a failed or
cancelled one by the progress the recorder saw when it ended (jobs from
before v1.7, or ones the recorder missed, have no progress and no cost).
Grams set by hand for a print (Ledger "grams", 2.1) replace that count.

Spools (2.1): grams left = start weight - grams the history charges to the
spool + corrections (weighed). The AMS RFID % is only a hint: it resets when
the AMS re-reads a tag, so it never overwrites the ledger (spool_rows).

Nozzles (2.2): each print gets the nozzle whose install covers its start
(stores.Nozzles, installs recorded by people); nozzle_rows sums prints, hours
and grams per nozzle (wear). HA's nozzle_size is only compared, never trusted
to switch nozzles: it sweeps 0.2/0.4/0.6/0.8 when Bambu Studio talks to the
printer (refresh_nozzles, NOZZLE_STEADY).
"""

import asyncio
import json
import logging
import re
import secrets
import shutil
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp

import eta
import stores
from db import to_dt, to_iso
from stores import Deleted, Events, Notes, Queue, norm, Favourites, Spools, Ledger, Nozzles, Projects
from prices import PriceTable, color6
from orders import Orders

log =logging.getLogger("printer_share.history")

DATA = Path("/data")
HISTORY_FILE = DATA / "history.json"
RECORDER_FILE = DATA / "recorder.json"
# Energy per job (kWh), from the plug's energy meter in HA's recorder.
# Computed once and kept: HA purges its state history after ~10 days.
ENERGY_FILE = DATA / "energy.json"
ENERGY_INTERVAL = 10 * 60
ENERGY_BATCH = 10
SPOOL_INTERVAL = 60         # seconds between AMS spool checks
AMS_GAP = 10                # % points between the ledger and the AMS reading that the page points out
EXT_TRAYS = (254, 255)      # a print's "tray" for the external spool (Bambu Cloud: 255 on a P2S, 254 on older printers)


def slot_of(tray) -> str | None:
    """The app's slot of a print filament's tray: AMS trays 0-3 = A1-A4, the external spool = Ext."""
    if isinstance(tray, int) and 0 <= tray <= 3:
        return f"A{tray + 1}"
    return "Ext" if tray in EXT_TRAYS else None


try:
    # Bambu filament id -> the preset name Bambu shows (tools/filament_presets.py, from Studio's profiles).
    PRESETS: dict[str, str] = json.loads((Path(__file__).with_name("filament_presets.json"))
                                         .read_text(encoding="utf-8")).get("presets") or {}
except (OSError, ValueError):
    PRESETS = {}


def tray_hint(want: dict | None, tray: dict | None, recognised=None) -> dict | None:
    """What to set on the AMS tray (or external spool) of a spool without RFID, in
    Bambu (printer screen, Handy, Studio): the preset and its colour as hex and
    R, G, B (Bambu's colour picker takes R, G, B). want = PriceTable.tray_settings.
    ok = the tray already shows them (None: the tray couldn't be read); recognised(tray)
    -> bool, when given, decides instead (any of the product's match rules counts)."""
    if not want:
        return None
    fid, col = want.get("filament_id"), want.get("color")
    if tray is None:
        ok = None
    elif recognised is not None:
        ok = bool(recognised(tray))
    else:
        ok = (not fid or str(tray.get("filament_id") or "").upper() == fid) and (not col or tray.get("color") == col)
    return {"filament_id": fid, "preset": PRESETS.get(fid or "") or fid, "hex": col,
            "rgb": [int(col[i:i + 2], 16) for i in (0, 2, 4)] if col else None, "ok": ok}


def material_word(value) -> str | None:
    """First word of a material ("TPU 90A" -> TPU, "PLA-CF" -> PLA), to compare a print's
    filament type with a spool's product."""
    m = re.match(r"[A-Za-z]+", str(value or "").strip())
    return m.group(0).upper() if m else None


# HA's nozzle_size sweeps 0.2-0.8 when Bambu Studio talks to the printer and
# once sat on 0.8 for 43 min: only a difference lasting this long is shown.
NOZZLE_STEADY = 2 * 3600
EXPORT_DIR = Path("/homeassistant/printer_share/export")
HA_CONFIG = Path("/homeassistant")
# History thumbnails and result photos. In HA's config folder (2.6), not /data: they
# survive reinstalling the app from another repository, and an import can copy files in.
THUMBS = HA_CONFIG / "printer_share" / "thumbs"
OLD_THUMBS = DATA / "thumbs"
CONFIG_ENTRIES = HA_CONFIG / ".storage" / "core.config_entries"
WWW_DIR = HA_CONFIG / "www" / "print_history"
WWW_URL = "/local/print_history"
SENSOR = "sensor.printer_history"

ACTIVE = {"running", "prepare", "pause", "init", "slicing"}
LOCAL_POLL = 15             # seconds between local status checks
CLOUD_INTERVAL = 15 * 60    # seconds between cloud syncs
CLOUD_RETRY = 30 * 60       # after a failed sync
CLOUD_AUTH_RETRY = 60 * 60  # after the token was rejected
CLOUD_AFTER_JOB = 120       # sync this long after a job ends
MATCH_SECONDS = 10 * 60
SENSOR_ENTRIES = 15
THUMB_NAME = re.compile(r"^[a-f0-9]{16}\.(png|jpg|webp)$")

# Bambu Cloud task status -> result. Checked against Home Assistant's own
# print_status history on 2026-11-16 (4 cloud "3" = the 4 HA "failed" jobs).
# Anything else is kept as its raw number and shown as "unknown".
CLOUD_STATUS = {2: "finish", 3: "failed", 4: "running"}
# Only these statuses end a job. The printer drops to "offline" for seconds
# at a time mid-print, which must not end it.
ENDED = {"finish": "finish", "failed": "failed", "idle": "cancelled"}

CLOUD_HEADERS = {
    "User-Agent": "printer-share/1.2 (Home Assistant app)",
    "X-BBL-Client-Name": "printer-share",
    "X-BBL-Client-Type": "homeautomation",
    "X-BBL-Language": "en-US",
    "Accept": "application/json",
}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds") if dt else None


def num(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


class History:
    def __init__(self, http: aiohttp.ClientSession, ha_api: str, ha_token: str, options: dict, prefix: str):
        self.http = http
        self.ha_api = ha_api
        self.ha_headers = {"Authorization": f"Bearer {ha_token}"}
        self.prefix = prefix
        # Result photo source: HA's Generic Camera fed by this app's own
        # go2rtc, so taking it adds no connection to the printer.
        self.photo_camera = (options.get("photo_camera") or "camera.p2s_shared").strip()
        self.serial = prefix.split("_", 1)[-1].upper()
        self.cloud_enabled = bool(options.get("cloud_history", True))
        self.prices = PriceTable(num(options.get("filament_price_per_kg"), 0) or 0,
                                 (options.get("currency") or "").strip())
        self.prices.refresh()
        self.notes = Notes()
        self.deleted = Deleted()
        self.queue = Queue()
        self.events = Events()
        self.favs = Favourites()
        # Projects (2.4): plates that belong together, linked from their queue items.
        self.projects = Projects()
        # Every physical spool and which AMS slot it was in when (spools.json).
        self.spools = Spools()
        # Grams-left corrections per spool and per-print gram overrides (2.1).
        self.ledger = Ledger()
        self.slot_info: dict = {"slots": {}, "pending": {}}
        self.last_rows: list[dict] = []      # spool_rows of the last refresh (swap questions: grams left)
        # Every nozzle and which one was on the printer when (2.2).
        self.nozzles = Nozzles()
        self.nozzle_info: dict = {}
        # What was bought, when and for how much (2.8, orders.py); arriving updates spools + price table.
        self.orders = Orders(self.spools, self.prices.path, self.nozzles)
        # The printer's smart plug energy meter (kWh, ever increasing).
        self.energy_entity = (options.get("energy_entity") or "sensor.3d_printer_plug_energy").strip()
        THUMBS.mkdir(parents=True, exist_ok=True)
        self._move_old_thumbs()
        self.db = stores.DB
        self._import_legacy()
        self.energy: dict[str, float | None] = self.db.call(self._read_energy)
        self.cloud: dict[str, dict] = self.db.call(lambda cur: self._read_prints(cur, "print_cloud"))
        self.local: dict[str, dict] = self.db.call(lambda cur: self._read_prints(cur, "print_local"))
        self.recorder = self.db.kv_get("recorder", {"job": None})
        self._derived_hash = None
        # Up next estimates (2.5, eta.py): printer state for the chain, HA's time zone, learned model.
        self.eta_entities: dict[str, str] = {}   # {"end", "plate", "autostart"}: set by server.py
        self.live: dict = {}
        self.tz = timezone.utc
        self._tz_loaded = False
        self._eta_model: dict | None = None
        self._eta_at = 0.0
        self._eta_samples: list | None = None
        self._export_hashes: dict[str, int] = {}
        self._last_reading: dict[str, tuple] = {}
        self.cloud_state = {"enabled": self.cloud_enabled, "ok": None, "last_sync": None, "error": None}
        self.next_cloud = 0.0
        self._last_job_sync = 0.0
        self.published_hash = None
        self.published_at = 0.0
        self.tasks: list[asyncio.Task] = []

    # ------------------------------------------------------------ lifecycle

    def start(self):
        self.tasks = [asyncio.create_task(self._local_loop()), asyncio.create_task(self._cloud_loop()),
                      asyncio.create_task(self._energy_loop()), asyncio.create_task(self._spool_loop())]

    async def stop(self):
        for task in self.tasks:
            task.cancel()

    # ------------------------------------------------------------ MariaDB

    @staticmethod
    def _read_prints(cur, table: str) -> dict[str, dict]:
        cur.execute(f"SELECT id, data FROM {table}")
        return {r[0]: json.loads(r[1]) for r in cur.fetchall()}

    @staticmethod
    def _read_energy(cur) -> dict:
        cur.execute("SELECT print_id, kwh FROM print_energy")
        return {r[0]: r[1] for r in cur.fetchall()}

    def save(self):
        """Raw print records (cloud tasks + local recorder) to MariaDB."""
        def tx(cur):
            for table, rows in (("print_cloud", self.cloud), ("print_local", self.local)):
                cur.execute(f"DELETE FROM {table}")
                cur.executemany(f"INSERT INTO {table} (id, start_at, data) VALUES (%s, %s, %s)",
                                [(k, to_dt(v.get("start")), json.dumps(v, ensure_ascii=False)) for k, v in rows.items()])
        self.db.tx(tx)

    def _save_energy(self):
        def tx(cur):
            cur.execute("DELETE FROM print_energy")
            cur.executemany("INSERT INTO print_energy (print_id, kwh) VALUES (%s, %s)", list(self.energy.items()))
        self.db.tx(tx)

    def _save_recorder(self):
        self.db.kv_set("recorder", self.recorder)

    def _import_legacy(self):
        """Once: the JSON files of versions before 1.16 into MariaDB. /data
        files are renamed *.migrated; /config/printer_share ones likewise
        (by each store)."""
        if self.db.kv_get("migrated_from_json"):
            return
        lines = []
        def counts(cur):
            out = []
            for t in ("print_cloud", "print_local", "print_energy"):
                cur.execute(f"SELECT COUNT(*) FROM {t}")
                out.append(cur.fetchone()[0])
            return out
        rows = self.db.call(counts)
        if HISTORY_FILE.is_file() and not any(rows[:2]):
            stored = read_json(HISTORY_FILE, {})
            self.cloud, self.local = stored.get("cloud", {}), stored.get("local", {})
            self.save()
            lines.append(f"history.json: {len(self.cloud)} cloud + {len(self.local)} local records")
        if ENERGY_FILE.is_file() and not rows[2]:
            self.energy = read_json(ENERGY_FILE, {})
            self._save_energy()
            lines.append(f"energy.json: {len(self.energy)} jobs")
        if RECORDER_FILE.is_file() and self.db.kv_get("recorder") is None:
            self.recorder = read_json(RECORDER_FILE, {"job": None})
            self._save_recorder()
            lines.append("recorder.json")
        for f in (HISTORY_FILE, ENERGY_FILE, RECORDER_FILE):
            if f.is_file():
                f.rename(f.with_name(f.name + ".migrated"))
        for store in (self.notes, self.deleted, self.queue, self.events, self.favs, self.spools):
            line = store.import_legacy()
            if line:
                lines.append(line)
        self.db.kv_set("migrated_from_json", {"at": iso(utcnow()), "what": lines})
        for line in lines:
            log.info("Imported into MariaDB: %s", line)

    def _write_derived(self, entries: list[dict]):
        """prints + print_filaments: the merged history as plain tables for
        phpMyAdmin / Grafana. Rewritten only when something changed."""
        rows, fil = [], []
        for e in entries:
            rows.append((e["id"], e.get("local_id"), (e.get("title") or "")[:255], (e.get("design_title") or None),
                         (e.get("profile") or None), to_dt(e.get("start")), to_dt(e.get("end")), e.get("duration"),
                         e.get("result"), e.get("weight"), e.get("used"), e.get("cost"), e.get("kwh"),
                         1 if e.get("fav") else 0, 1 if e.get("deleted") else 0, e.get("note"), e.get("makerworld"),
                         (e.get("nozzle") or {}).get("id")))
            for n, f in enumerate(e.get("filaments") or []):
                fil.append((e["id"], n, slot_of(f.get("tray")),
                            f.get("spool"), f.get("name"), (f.get("color") or "").lstrip("#")[:8] or None,
                            f.get("grams"), f.get("cost"), f.get("match")))
        digest = hash(json.dumps([rows, fil], default=str))
        if digest == self._derived_hash:
            return

        def tx(cur):
            cur.execute("DELETE FROM print_filaments")
            cur.execute("DELETE FROM prints")
            cur.executemany("INSERT INTO prints (id, local_id, title, design_title, profile, start_at, end_at, duration_s, "
                            "result, planned_g, used_g, cost, kwh, fav, deleted, note, makerworld, nozzle_id) VALUES "
                            "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", rows)
            cur.executemany("INSERT INTO print_filaments (print_id, idx, slot, spool_id, product, color, grams, cost, "
                            "price_match) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)", fil)
        self.db.tx(tx)
        self._derived_hash = digest

    def _log_readings(self, trays: list[dict]):
        """ams_readings: one row whenever an RFID spool's % changes."""
        rows = []
        for t in trays:
            if t.get("empty") or not t.get("uuid") or t.get("remain") is None:
                continue
            key = (t["uuid"], t["remain"])
            if self._last_reading.get(t["slot"]) == key:
                continue
            self._last_reading[t["slot"]] = key
            rows.append((to_dt(iso(utcnow())), t["slot"], self.spools.spool_at(t["slot"], None), int(t["remain"]), t["uuid"]))
        if not rows:
            return

        def q(cur):
            # Skip what the last row per slot already says (after a restart).
            out = []
            for r in rows:
                cur.execute("SELECT remain, rfid FROM ams_readings WHERE slot=%s ORDER BY id DESC LIMIT 1", (r[1],))
                last = cur.fetchone()
                if not last or (last[0], last[1]) != (r[3], r[4]):
                    out.append(r)
            if out:
                cur.executemany("INSERT INTO ams_readings (at, slot, spool_id, remain, rfid) VALUES (%s, %s, %s, %s, %s)", out)
        self.db.call(q)

    def _export(self, entries: list[dict]):
        """Read-only JSON copies in /config/printer_share/export (Samba), written
        when changed. Changes go through the API (tools/pshare)."""
        files = {
            "prints.json": entries,
            "notes.json": self.notes.load(), "deleted.json": self.deleted.load(),
            "favourites.json": self.favs.load(), "queue.json": self.queue.load(),
            "events.json": self.events.load(), "spools.json": self.spools.load(), "ledger.json": self.ledger.load(),
            "nozzles.json": self.nozzles.load(), "projects.json": self.projects.load(),
            "orders.json": self.orders.load(),
        }
        try:
            EXPORT_DIR.mkdir(parents=True, exist_ok=True)
            readme = EXPORT_DIR / "README.txt"
            if not readme.exists():
                readme.write_text("Read-only copies of Printer Share's data, rewritten by the app when it changes.\n"
                                  "The data lives in MariaDB (database printer_share). Edits here are overwritten:\n"
                                  "change things on the page or with the repo's tools/pshare/pshare.py.\n")
            for name, data in files.items():
                text = json.dumps(data, ensure_ascii=False, indent=1, default=str)
                h = hash(text)
                if self._export_hashes.get(name) != h:
                    tmp = EXPORT_DIR / (name + ".tmp")
                    tmp.write_text(text, encoding="utf-8")
                    tmp.replace(EXPORT_DIR / name)
                    self._export_hashes[name] = h
        except OSError as err:
            log.warning("Export to %s failed: %s", EXPORT_DIR, err)
        self._merge_strays()

    def _merge_strays(self):
        """A session that still follows the old instructions may write e.g.
        /config/printer_share/notes.json again: merge what it added, then
        rename the file *.merged-<time> so it is not read twice."""
        stamp = utcnow().strftime("%Y%m%d%H%M%S")
        for store, merge in ((self.notes, "notes"), (self.favs, "favourites"), (self.deleted, "deleted"),
                             (self.queue, "items"), (self.spools, None), (self.events, None)):
            f = store.path
            if not f.is_file():
                continue
            try:
                new = store.clean(json.loads(f.read_text(encoding="utf-8")))
            except (OSError, ValueError, AttributeError, TypeError) as err:
                log.warning("Stray %s unreadable: %s", f.name, err)
                new = None
            if new is not None and merge == "items":
                def add(data, new=new):
                    known = {i["id"] for i in data["items"]}
                    data["items"].extend(i for i in new["items"] if i["id"] not in known)
                store.write(add)
            elif new is not None and merge:
                store.write(lambda data, new=new, k=merge: data[k].update(new[k]))
            else:
                log.warning("Stray %s not merged (edit spools/events through the API)", f.name)
            f.rename(f.with_name(f"{f.name}.merged-{stamp}"))
            log.info("Merged stray %s into MariaDB", f.name)

    # ------------------------------------------------------------ HA access

    async def _state(self, entity_id: str):
        try:
            async with self.http.get(f"{self.ha_api}/states/{entity_id}", headers=self.ha_headers,
                                     timeout=aiohttp.ClientTimeout(total=5)) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None
        state = data.get("state")
        return None if state in ("unknown", "unavailable", None) else state

    async def _full_state(self, entity_id: str) -> dict | None:
        try:
            async with self.http.get(f"{self.ha_api}/states/{entity_id}", headers=self.ha_headers,
                                     timeout=aiohttp.ClientTimeout(total=5)) as resp:
                return await resp.json() if resp.status == 200 else None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None

    async def trays(self, with_empty: bool = False) -> list[dict]:
        """What is loaded now: AMS trays 1-4 and the external spool. With
        with_empty, empty slots too (empty=True); unreadable ones are left out."""
        p = self.prefix
        ids = [(f"A{i}", f"sensor.{p}_ams_1_tray_{i}") for i in range(1, 5)]
        ids.append(("Ext", f"sensor.{p}_externalspool_external_spool"))
        states = await asyncio.gather(*(self._full_state(e) for _, e in ids))
        out = []
        for (label, _), st in zip(ids, states):
            a = (st or {}).get("attributes") or {}
            if not st or st.get("state") in ("unavailable", "unknown"):
                continue
            if a.get("empty") or st.get("state") == "Empty":
                if with_empty:
                    out.append({"slot": label, "empty": True})
                continue
            remain = num(a.get("remain"))
            weight = num(a.get("tray_weight"))
            uuid = str(a.get("tray_uuid") or "").strip().upper()
            out.append({"slot": label, "name": a.get("name") or st.get("state"), "type": a.get("type"),
                        "filament_id": a.get("filament_id") or None, "color": color6(a.get("color")),
                        "remain": remain if remain is not None and remain >= 0 else None,
                        "uuid": uuid if uuid.strip("0") else None,
                        "tray_weight": weight if uuid.strip("0") and weight and 100 <= weight <= 5000 else None,
                        "active": bool(a.get("active"))})
        return out

    # ------------------------------------------------------------ spools

    async def _spool_loop(self):
        await asyncio.sleep(20)
        while True:
            try:
                await self.refresh_spools()
                await self.refresh_nozzles()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Spool check failed")
            await asyncio.sleep(SPOOL_INTERVAL)

    def _product_of(self, t: dict) -> str | None:
        p = self.prices.price(t.get("filament_id"), t.get("type"), t.get("color"), utcnow().date().isoformat())
        return p["product"] if p["match"] == "exact" and " / " not in (p["product"] or "") else None

    async def refresh_spools(self, trays: list[dict] | None = None):
        """Follow AMS changes in the spools tables, then cache what each slot
        holds (for the AMS card: the ledger's grams/%, the AMS % as a hint)."""
        if trays is None:
            trays = await self.trays(with_empty=True)
        self.prices.refresh()
        if trays:
            ams = [t for t in trays if t["slot"] != "Ext"]
            for line in await asyncio.to_thread(self.spools.observe, ams, self._product_of):
                log.info("Spools: %s", line)
            await asyncio.to_thread(self._log_readings, ams)
        rows = self.spool_rows(self.entries(), trays)
        # A sealed (or still on order) spool the history already charges prints to was opened
        # by its first print: the external spool has no tray change that would have said so.
        for r in rows:
            if r["state"] in ("sealed", "on_order") and r["prints"] and r["first_used"]:
                res = await asyncio.to_thread(self.spools.op, {"op": "open", "spool": r["id"], "at": r["first_used"]},
                                              "first print")
                for line in res["lines"]:
                    log.info("Spools: %s", line)
                r["state"], r["opened"] = "open", r["opened"] or r["first_used"][:10]
        self.last_rows = rows
        by_slot = {t["slot"]: t for t in trays or [] if not t.get("empty")}
        slots = {}
        for r in rows:
            if r["slot"]:
                slots[r["slot"]] = {k: r[k] for k in ("id", "product", "pct", "left_g", "ams_pct", "ams_gap", "guessed")}
                if not r["rfid"]:      # the AMS reads an RFID spool's settings itself
                    # "set" = the app's own matching takes the tray for this product (what observe() uses)
                    slots[r["slot"]]["bambu"] = tray_hint(self.prices.tray_settings(r["product"]), by_slot.get(r["slot"]),
                                                          lambda t, prod=r["product"]: self._product_of(t) == prod)
        self.slot_info = {
            "slots": slots,
            "pending": {k: {"since": v.get("since"), "product": v.get("product"), "guesses": v.get("guesses") or []}
                        for k, v in self.spools.pending().items()},
        }
        return rows

    def _attribute(self, fil: list[dict], start: str | None):
        """Which spool each slot of a print came from (AMS tray 0-3 = A1-A4, the
        external spool = Ext). Nothing follows the external spool by itself (no
        RFID, no tray change the app could see), so a load there that was
        forgotten could swallow other prints: an Ext print only goes to the Ext
        spool when their materials agree (or one of them is unknown)."""
        prods = {p["name"]: p for p in self.prices.products}
        spools = None
        for f in fil:
            slot = slot_of(f.get("tray"))
            sid = self.spools.spool_at(slot, start) if slot else None
            if not sid:
                continue
            if spools is None:
                spools = {sp["id"]: prods.get(sp.get("product")) for sp in self.spools.spools()}
            p = spools.get(sid) or {}
            if slot == "Ext":
                want, have = material_word(f.get("type")), material_word(p.get("material"))
                if want and have and want != have:
                    continue
            f["spool"] = sid
            if f.get("match") != "exact" and p.get("name"):
                # The tray's colour or id missed the price table (the printer's own setting for the
                # external spool, say): the spool says which product it was. The price stays.
                f["name"], f["color"] = p["name"], f"#{p['color']}" if p.get("color") else f.get("color")

    def spool_rows(self, entries: list[dict], trays: list[dict] | None = None) -> list[dict]:
        """Every spool with what it has left, from its ledger: start weight
        (kg) - the grams the history charges to it + corrections (set left
        after weighing). The AMS RFID % is only a hint (ams_pct; ams_gap when
        it differs from the ledger by more than AMS_GAP points): it resets
        when the AMS re-reads a tag, so it never overwrites the ledger."""
        used: dict[str, dict] = {}
        for e in entries:   # deleted runs too: the filament was spent
            for f in e.get("filaments") or []:
                if f.get("spool"):
                    u = used.setdefault(f["spool"], {"g": 0.0, "cost": 0.0, "prints": 0, "first": None, "last": None})
                    u["g"] += f["grams"]
                    u["cost"] += f.get("cost") or 0
                    u["prints"] += 1
                    st = e.get("start") or ""
                    u["first"] = min(u["first"] or st, st) or None
                    u["last"] = max(u["last"] or "", st) or None
        tray_by_slot = {t["slot"]: t for t in trays or [] if not t.get("empty")}
        loads = self.spools.loads()
        open_loads = {x["spool"]: x for x in loads if not x.get("to")}
        prices = {p["name"]: p for p in self.prices.products}
        rows = []
        for sp in self.spools.spools():
            u = used.get(sp["id"], {"g": 0.0, "cost": 0.0, "prints": 0, "first": None, "last": None})
            full = sp["kg"] * 1000
            corr = self.ledger.corrections(sp["id"])
            delta = sum(c["delta_g"] for c in corr)
            ledger = full - u["g"] + delta              # unclamped: what set_spool_left corrects from
            ld = open_loads.get(sp["id"])
            slot = ld["slot"] if ld else None
            t = tray_by_slot.get(slot) if slot else None
            live = t.get("remain") if t and t.get("uuid") and t.get("uuid") == sp.get("rfid") else None
            ams = live if live is not None else (num(sp.get("ams_remain")) if sp.get("rfid") else None)
            left = 0.0 if sp["state"] == "empty" else max(0.0, ledger)
            pct = round(100 * left / full) if full else None
            p = prices.get(sp.get("product")) or {}
            rows.append({
                "id": sp["id"], "product": sp.get("product"), "short": p.get("short"), "material": p.get("material"),
                "color": f"#{p['color']}" if p.get("color") else None,
                "kg": sp["kg"], "shop": sp.get("shop"), "bought": sp.get("bought"), "state": sp["state"],
                "opened": sp.get("opened"), "emptied": sp.get("emptied"), "note": sp.get("note"),
                "slot": slot, "active": bool(t and t.get("active")), "guessed": bool(ld and ld.get("by") == "guess"),
                "rfid": bool(sp.get("rfid")),
                "left_g": round(left), "ledger_g": round(ledger, 1), "pct": pct,
                "ams_pct": ams, "ams_live": live is not None,
                "ams_gap": bool(ams is not None and pct is not None and sp["state"] not in ("empty", "on_order")
                                and abs(ams - pct) > AMS_GAP),
                "corrected_g": round(delta, 1),
                "corrections": [{k: c.get(k) for k in ("at", "delta_g", "set_to_g")} for c in corr],   # no names: viewers see it
                "used_g": round(u["g"], 1), "used_cost": round(u["cost"], 2), "prints": u["prints"],
                "first_used": u["first"], "last_used": u["last"],
                "price_per_kg": round(p["price"], 2) if p.get("price") else None,
                "loads": [{k: x.get(k) for k in ("slot", "from", "to", "by")} for x in loads if x["spool"] == sp["id"]],
            })
        return rows

    def set_spool_left(self, spool_id: str, left_g, by: str, note: str | None = None) -> dict:
        """Grams left on a spool (e.g. weighed): stored as a correction (the
        difference to the ledger now), so the ledger stays auditable."""
        sid = str(spool_id or "").strip().upper()
        try:
            left = float(left_g)
        except (TypeError, ValueError):
            raise ValueError("left must be a number of grams")
        row = next((r for r in self.spool_rows(self.entries()) if r["id"] == sid), None)
        if row is None:
            raise KeyError(f"no spool {sid or '?'}")
        if row["state"] in ("empty", "on_order"):
            raise ValueError(f"{sid} is {row['state'].replace('_', ' ')}")
        if not 0 <= left <= row["kg"] * 1000 * 1.2:
            raise ValueError(f"left must be between 0 and {round(row['kg'] * 1200)} g")
        delta = left - row["ledger_g"]
        c = self.ledger.correct(sid, delta, left, by, note)
        if row["state"] == "sealed" and left < row["kg"] * 1000 - 0.5:
            self.spools.op({"op": "open", "spool": sid}, by)      # filament gone: no longer sealed
        log.info("Spool %s set to %g g left by %s (ledger was %g g, correction %+g g)", sid, left, by, row["ledger_g"], delta)
        return {"ok": True, "spool": sid, "was_g": row["ledger_g"], "left_g": round(left, 1), "correction": c}

    def set_print_grams(self, entry_id: str, grams, by: str, note: str | None = None) -> dict:
        """Grams a print really used (None / "" removes the override)."""
        entry = next((e for e in self.entries() if entry_id in (e.get("id"), e.get("local_id"))), None)
        if entry is None:
            raise KeyError("no such print")
        if grams in (None, ""):
            value = None
        else:
            try:
                value = float(grams)
            except (TypeError, ValueError):
                raise ValueError("grams must be a number")
            if not 0 <= value <= 5000:
                raise ValueError("grams must be between 0 and 5000")
        if entry.get("local_id") and entry["local_id"] != entry["id"]:
            self.ledger.set_grams(entry["local_id"], None, by)      # one key per print: the merged id
        self.ledger.set_grams(entry["id"], value, by, note)
        log.info("Print %s grams %s by %s (was %s g)", entry["id"], "cleared" if value is None else f"{value:g}", by,
                 entry.get("used"))
        return {"ok": True, "id": entry["id"], "was_g": entry.get("used"), "grams": value}

    # ------------------------------------------------------------ nozzles (2.2)

    def _nozzle_entry(self, e: dict):
        """The nozzle on the printer when the print started."""
        nid = self.nozzles.nozzle_at(e["start"]) if e.get("start") else None
        n = next((x for x in self.nozzles.nozzles() if x["id"] == nid), None) if nid else None
        if n:
            e["nozzle"] = {"id": n["id"], "size": n["size"], "type": n.get("type")}

    def nozzle_rows(self, entries: list[dict]) -> list[dict]:
        """Every nozzle with its use (wear): prints, print hours and grams
        pushed through it, from the prints whose start falls in its installs."""
        use: dict[str, dict] = {}
        for e in entries:          # deleted runs too: the nozzle printed them
            nid = (e.get("nozzle") or {}).get("id")
            if not nid:
                continue
            u = use.setdefault(nid, {"prints": 0, "s": 0, "g": 0.0, "first": None, "last": None})
            u["prints"] += 1
            u["s"] += e.get("duration") or 0
            u["g"] += e.get("used") or 0
            st = e.get("start") or ""
            u["first"] = min(u["first"] or st, st) or None
            u["last"] = max(u["last"] or "", st) or None
        installs = self.nozzles.installs()
        rows = []
        for n in self.nozzles.nozzles():
            u = use.get(n["id"], {"prints": 0, "s": 0, "g": 0.0, "first": None, "last": None})
            mine = [{k: x.get(k) for k in ("from", "to", "by")} for x in installs if x["nozzle"] == n["id"]]
            rows.append({
                "id": n["id"], "size": n["size"], "type": n.get("type"), "flow": n.get("flow"), "state": n["state"],
                "bought": n.get("bought"), "shop": n.get("shop"), "note": n.get("note"), "retired": n.get("retired"),
                "installed": any(not x["to"] for x in mine), "installs": mine,
                "prints": u["prints"], "print_s": u["s"], "used_g": round(u["g"], 1),
                "first_used": u["first"], "last_used": u["last"],
            })
        return rows

    async def refresh_nozzles(self):
        """What the printer reports vs the nozzle recorded as on it. HA's
        nozzle_size glitches (see NOZZLE_STEADY), so a difference counts only
        once the reported value has held that long; installs never change here."""
        p = self.prefix
        size_st, type_st = await asyncio.gather(self._full_state(f"sensor.{p}_nozzle_size"),
                                                self._full_state(f"sensor.{p}_nozzle_type"))
        self.nozzle_info = await asyncio.to_thread(self._nozzle_check, size_st, type_st, time.time())
        return self.nozzle_info

    def _nozzle_check(self, size_st: dict | None, type_st: dict | None, now: float) -> dict:
        def reading(st):
            if not st or st.get("state") in (None, "unknown", "unavailable"):
                return None, None
            return st["state"], stores._ts(st.get("last_changed"))
        size_v, size_t = reading(size_st)
        type_v, type_t = reading(type_st)
        size = num(size_v)
        inst = self.nozzles.installed()
        info = {"installed": {k: inst.get(k) for k in ("id", "size", "type", "flow", "since")} if inst else None,
                "printer": {"size": size, "type": type_v,
                            "since": datetime.fromtimestamp(size_t, timezone.utc).isoformat(timespec="seconds") if size_t else None},
                "mismatch": None}
        if not self.nozzles.nozzles():
            return info
        if not inst:
            info["mismatch"] = "No nozzle is recorded as on the printer."
            return info
        what = []
        if size is not None and round(size, 2) != round(inst["size"], 2) and size_t and now - size_t >= NOZZLE_STEADY:
            what.append(f"{size:g} mm")
        if type_v and inst.get("type") and type_v != inst["type"] and type_t and now - type_t >= NOZZLE_STEADY:
            what.append(type_v.replace("_", " "))
        if what:
            info["mismatch"] = (f"The printer reports {' '.join(what)}, but {inst['id']} "
                                f"({inst['size']:g} mm{' ' + inst['type'].replace('_', ' ') if inst.get('type') else ''}) "
                                "is recorded as on it.")
        return info


    # ------------------------------------------------------------ energy per job

    async def _energy_loop(self):
        await asyncio.sleep(60)
        while True:
            try:
                await self._fill_energy()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Energy lookup failed")
            await asyncio.sleep(ENERGY_INTERVAL)

    async def _fill_energy(self):
        now = utcnow()
        todo = []
        for e in self.entries():
            start = parse_time(e.get("start"))
            end = parse_time(e.get("end")) or (start + timedelta(seconds=e["duration"]) if start and e.get("duration") else None)
            # Wait a few minutes after the end: the meter reports in steps.
            if e["id"] in self.energy or not start or not end or end <= start or now - end < timedelta(minutes=5):
                continue
            todo.append((e["id"], start, end))
        if not todo:
            return
        found = 0
        for key, start, end in todo[:ENERGY_BATCH]:
            kwh = await self._energy_between(start, end)
            if kwh is False:
                return  # HA unreachable: try again next round
            self.energy[key] = kwh
            found += kwh is not None
        self._save_energy()
        log.info("Energy per job: %d looked up, %d with data, %d left", min(len(todo), ENERGY_BATCH), found,
                 max(0, len(todo) - ENERGY_BATCH))

    async def _energy_between(self, start: datetime, end: datetime):
        """kWh the plug meter counted between start and end; None when HA has
        no history for it (purged), False when HA could not be asked."""
        url = f"{self.ha_api}/history/period/{start.astimezone(timezone.utc).isoformat()}"
        params = {"end_time": end.astimezone(timezone.utc).isoformat(), "filter_entity_id": self.energy_entity,
                  "minimal_response": "", "no_attributes": ""}
        try:
            async with self.http.get(url, headers=self.ha_headers, params=params,
                                     timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status != 200:
                    return False
                data = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return False
        rows = data[0] if data else []
        # HA puts the state at `start` first, stamped with `start`; when the
        # first row is later, the meter did not exist yet (plug added mid-job).
        first = parse_time(rows[0].get("last_changed")) if rows else None
        if not first or first > start + timedelta(minutes=2):
            return None
        values = [num(s.get("state")) for s in rows]
        values = [v for v in values if v is not None]
        if not values:
            return None
        kwh = values[-1] - values[0]  # one row: the meter did not step (< 0.01 kWh)
        return round(kwh, 3) if 0 <= kwh < 50 else None  # a meter reset is not usage

    async def _save_thumb(self, body: bytes) -> str | None:
        # Detect the format from the bytes: Bambu's image host does not always
        # send an image/* content type.
        if body.startswith(bytes([0x89]) + b"PNG"):
            ext = "png"
        elif body.startswith(bytes([0xFF, 0xD8])):
            ext = "jpg"
        elif body[:4] == b"RIFF" and body[8:12] == b"WEBP":
            ext = "webp"
        else:
            return None
        if len(body) > 5_000_000:
            return None
        name = f"{secrets.token_hex(8)}.{ext}"
        (THUMBS / name).write_bytes(body)
        return name

    async def import_local(self, rec: dict, photo: bytes | None, source: str) -> dict:
        """Import one print from another printer app (tools/import_app): a local record, as if
        this app had recorded the job, so its result photo and (failed prints) its progress
        join the Bambu Cloud entry with the same start. rec: {title, start, end, result
        (finish|failed|cancelled), progress (%), weight (planned g)}. A print that already has
        a local record (within MATCH_SECONDS) is left alone."""
        start, end = parse_time(rec.get("start")), parse_time(rec.get("end"))
        if not start:
            raise ValueError("start (ISO time) required")
        result = rec.get("result")
        if result not in ("finish", "failed", "cancelled"):
            raise ValueError("result must be finish, failed or cancelled")
        for e in self.local.values():
            ls = parse_time(e.get("start"))
            if ls and abs((ls - start).total_seconds()) <= MATCH_SECONDS:
                return {"ok": True, "id": e["id"], "skipped": "already recorded"}
        entry = {
            "id": f"l{int(start.timestamp())}",
            "source": "local",
            "title": str(rec.get("title") or "Unknown job")[:255],
            "start": iso(start),
            "end": iso(end) if end else None,
            "duration": int((end - start).total_seconds()) if end and end > start else None,
            "weight": num(rec.get("weight")),
            "result": result,
            "progress": 100.0 if result == "finish" else num(rec.get("progress")),
            "thumb": None,
            "photo": await self._save_thumb(photo) if photo else None,
            "imported": source[:120],
        }
        self.local[entry["id"]] = entry
        self.save()
        return {"ok": True, "id": entry["id"], "photo": bool(entry["photo"])}

    async def _capture_photo(self) -> str | None:
        """One camera frame of the finished plate."""
        try:
            async with self.http.get(f"{self.ha_api}/camera_proxy/{self.photo_camera}",
                                     headers=self.ha_headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status != 200:
                    log.info("Result photo failed: HTTP %s from %s", resp.status, self.photo_camera)
                    return None
                return await self._save_thumb(await resp.read())
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            log.info("Result photo failed: %s", type(err).__name__)
            return None

    async def _capture_cover(self) -> str | None:
        try:
            async with self.http.get(f"{self.ha_api}/image_proxy/image.{self.prefix}_cover_image",
                                     headers=self.ha_headers, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    return None
                return await self._save_thumb(await resp.read())
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None

    # ------------------------------------------------------------ local recorder

    async def _local_loop(self):
        await asyncio.sleep(5)
        while True:
            try:
                await self._local_tick()
                await self.publish()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("History recorder tick failed")
            await asyncio.sleep(LOCAL_POLL)

    async def _refresh_live(self, status):
        """What the Up next chain needs to know about the printer right now."""
        if not self._tz_loaded:
            try:
                async with self.http.get(f"{self.ha_api}/config", headers=self.ha_headers,
                                         timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status == 200:
                        self.tz = eta.load_tz((await resp.json()).get("time_zone"))
                        self._tz_loaded = True
                        self._eta_at = 0
                        log.info("Up next estimates use the time zone %s", getattr(self.tz, "key", "UTC"))
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                pass
        keys = [k for k in ("end", "plate", "autostart") if self.eta_entities.get(k)]
        vals = await asyncio.gather(*(self._state(self.eta_entities[k]) for k in keys))
        self.live = {"status": status, **dict(zip(keys, vals))}

    async def _local_tick(self):
        p = self.prefix
        status = await self._state(f"sensor.{p}_print_status")
        await self._refresh_live(status)
        if status is None:
            return  # HA restarting or printer offline: decide nothing
        job = self.recorder.get("job")

        if status in ACTIVE:
            title, start, weight, length, progress = await asyncio.gather(
                self._state(f"sensor.{p}_task_name"), self._state(f"sensor.{p}_start_time"),
                self._state(f"sensor.{p}_print_weight"), self._state(f"sensor.{p}_print_length"),
                self._state(f"sensor.{p}_print_progress"))
            start_dt = parse_time(start)
            if job is None:
                job = {"start": iso(start_dt or utcnow())}
                log.info("Recording a new job")
            # The integration fills these in over the first minutes of a job.
            if title:
                job["title"] = title
            if start_dt:
                job["start"] = iso(start_dt)
            if num(weight):
                job["weight"] = num(weight)
            if num(length):
                job["length"] = num(length)
            # Last progress seen while printing: what a failed job used.
            if num(progress) is not None and status != "prepare":
                job["progress"] = max(0.0, min(100.0, num(progress)))
            if self.recorder.get("job") != job:
                self.recorder["job"] = job
                self._save_recorder()
            try:
                item = self.queue.job_active(job.get("title"), job.get("start"), self._running_design(job.get("start")))
                if item:
                    self.events.add("started", item, f"'{item['title']}' started printing (printer job '{job.get('title') or '?'}').")
                else:
                    self._sync_for_design(job.get("start"))
            except (OSError, ValueError) as err:
                log.warning("Queue update failed: %s", err)
            return

        if job is None or status not in ENDED:
            return
        result = ENDED[status]
        end = utcnow()
        start = parse_time(job.get("start")) or end
        entry = {
            "id": f"l{int(start.timestamp())}",
            "source": "local",
            "title": job.get("title") or "Unknown job",
            "start": iso(start),
            "end": iso(end),
            "duration": int((end - start).total_seconds()),
            "weight": job.get("weight"),
            "length": job.get("length"),
            "result": result,
            "progress": 100.0 if result == "finish" else job.get("progress"),
            "thumb": await self._capture_cover(),
            "photo": await self._capture_photo(),
        }
        self.local[entry["id"]] = entry
        self.recorder["job"] = None
        self._save_recorder()
        self.save()
        log.info("Recorded job '%s' (%s, %d min)", entry["title"], result, entry["duration"] // 60)
        try:
            for item in self.queue.job_ended(result):
                words = {"finish": "finished", "failed": "FAILED", "cancelled": "was cancelled"}.get(result, result)
                self.events.add(result if result in ("failed", "cancelled") else "finished", item,
                                f"'{item['title']}' {words} after {entry['duration'] // 60} min"
                                + (f" at {entry['progress']:.0f}%" if result != "finish" and entry.get("progress") is not None else "")
                                + f" (history id {entry['id']}; add a comment in notes.json if something went wrong).")
        except (OSError, ValueError) as err:
            log.warning("Queue update failed: %s", err)
        self.next_cloud = min(self.next_cloud, time.time() + CLOUD_AFTER_JOB)

    def _running_design(self, start: str | None) -> int | None:
        """MakerWorld design id of the print running now, from its Bambu Cloud
        task (the job name alone can differ from the design's)."""
        js = parse_time(start)
        if not js:
            return None
        for e in self.cloud.values():
            cs = parse_time(e.get("start"))
            if e.get("result") == "running" and e.get("design_id") and cs                     and abs((cs - js).total_seconds()) <= MATCH_SECONDS:
                return int(e["design_id"])
        return None

    def _sync_for_design(self, start: str | None):
        """A print started that no queue item claimed yet, and a queued item has
        a MakerWorld design: ask Bambu Cloud early (every 2.5 min for the first
        20 min of the print) so the design id can match it."""
        if not self.cloud_enabled or self.queue.job_matched(start):
            return
        if not any(i.get("design_id") for i in self.queue.queued()):
            return
        js = parse_time(start)
        if not js or (utcnow() - js).total_seconds() > 20 * 60 or time.time() - self._last_job_sync < 150:
            return
        self._last_job_sync = time.time()
        self.next_cloud = min(self.next_cloud, time.time())

    # ------------------------------------------------------------ Bambu Cloud

    def _cloud_credentials(self) -> tuple[str, str] | None:
        """(token, api host) from the Bambu Lab integration's config entry."""
        try:
            entries = json.loads(CONFIG_ENTRIES.read_text())["data"]["entries"]
        except (OSError, ValueError, KeyError) as err:
            raise RuntimeError(f"cannot read Home Assistant config entries: {type(err).__name__}") from None
        for entry in entries:
            if entry.get("domain") != "bambu_lab":
                continue
            if str(entry.get("data", {}).get("serial", "")).upper() != self.serial:
                continue
            options = entry.get("options", {})
            token = options.get("auth_token") or ""
            if not token:
                return None
            host = "api.bambulab.cn" if options.get("region") == "China" else "api.bambulab.com"
            return token, host
        raise RuntimeError(f"no Bambu Lab config entry for printer {self.serial}")

    async def _cloud_loop(self):
        await asyncio.sleep(20)
        while True:
            if self.cloud_enabled and time.time() >= self.next_cloud:
                try:
                    await self.sync_cloud()
                    self.next_cloud = time.time() + CLOUD_INTERVAL
                except asyncio.CancelledError:
                    raise
                except PermissionError as err:
                    self._cloud_failed(str(err), CLOUD_AUTH_RETRY)
                except Exception as err:  # noqa: BLE001
                    self._cloud_failed(f"{type(err).__name__}: {err}", CLOUD_RETRY)
                await self.publish(force=True)
            await asyncio.sleep(10)

    def _cloud_failed(self, message: str, retry: int):
        log.warning("Bambu Cloud sync failed: %s (retrying in %d min)", message, retry // 60)
        self.cloud_state.update(ok=False, error=message)
        self.next_cloud = time.time() + retry

    async def sync_cloud(self):
        creds = self._cloud_credentials()
        if creds is None:
            raise PermissionError("the Bambu Lab integration has no cloud login (LAN mode)")
        token, host = creds
        url = f"https://{host}/v1/user-service/my/tasks"
        headers = {**CLOUD_HEADERS, "Authorization": f"Bearer {token}"}
        async with self.http.get(url, params={"deviceId": self.serial, "limit": "100"}, headers=headers,
                                 timeout=aiohttp.ClientTimeout(total=20)) as resp:
            text = await resp.text()
            if resp.status in (401, 403):
                hint = " (Cloudflare block)" if "cloudflare" in text.lower() else ""
                raise PermissionError(f"Bambu Cloud refused the request: HTTP {resp.status}{hint}")
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            data = json.loads(text)

        hits = [t for t in data.get("hits") or [] if str(t.get("deviceId", "")).upper() == self.serial]
        new = 0
        for task in hits:
            key = f"c{task.get('id')}"
            old = self.cloud.get(key, {})
            entry = self._cloud_entry(task, old)
            if not entry.get("thumb") and task.get("cover") and entry["thumb_tries"] < 3:
                entry["thumb"] = await self._download_cover(task["cover"])
                if not entry["thumb"]:
                    entry["thumb_tries"] += 1
            if key not in self.cloud:
                new += 1
            self.cloud[key] = entry
        self.save()
        statuses = Counter(str(t.get("status")) for t in hits)
        log.info("Bambu Cloud sync: %d tasks for this printer (%d new, total on account %s), statuses %s",
                 len(hits), new, data.get("total"), dict(statuses))
        self.cloud_state.update(ok=True, error=None, last_sync=iso(utcnow()))

    def _cloud_entry(self, task: dict, old: dict) -> dict:
        start, end = parse_time(task.get("startTime")), parse_time(task.get("endTime"))
        duration = int((end - start).total_seconds()) if start and end and end > start else None
        if duration is None and num(task.get("costTime")):
            duration = int(num(task["costTime"]))
        status = task.get("status")
        colors = []
        for m in task.get("amsDetailMapping") or []:
            c = str(m.get("sourceColor") or m.get("targetColor") or "")
            if re.fullmatch(r"[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", c):
                colors.append("#" + c[:6])
        design = int(num(task.get("designId"), 0) or 0)
        slots = self._cloud_slots(task)
        # One-filament task without AMS details (external spool): one slot
        # with the task total, priced by material.
        if not slots and num(task.get("weight")):
            slots = [{"tray": None, "filament_id": None, "type": (task.get("material") or None),
                      "color": None, "grams": num(task.get("weight"))}]
        return {
            "id": f"c{task.get('id')}",
            "source": "cloud",
            "title": task.get("title") or task.get("designTitle") or "Unknown job",
            "design_title": task.get("designTitle") or None,
            # MakerWorld print profile ("0.2mm layer, 2 walls, 25% infill").
            "profile": (task.get("instanceTitle") or "").strip() or None,
            "design_id": design or None,
            "start": iso(start),
            "end": iso(end),
            "duration": duration,
            "weight": num(task.get("weight")),
            "length": (num(task.get("length")) or 0) / 100 or None,
            "status_raw": status,
            "result": CLOUD_STATUS.get(status, "unknown"),
            "plate": task.get("plateIndex"),
            "colors": colors[:4],
            "slots": slots,
            "thumb": old.get("thumb"),
            "thumb_tries": old.get("thumb_tries", 0),
        }

    @staticmethod
    def _cloud_slots(task: dict) -> list[dict]:
        """Per AMS slot: the spool actually used (tray + tray colour) and its grams.

        sourceColor is the colour in the model; targetColor is the tray it was
        mapped to, i.e. the real spool. filamentId is empty for many MakerWorld
        jobs; then the slicer preset chosen for that tray (filamentSettingIds,
        indexed like amsMapping) gives it: GFSA00_11 -> GFA00.
        """
        mapping = task.get("amsMapping") or []
        settings = task.get("filamentSettingIds") or []
        out = []
        for m in task.get("amsDetailMapping") or []:
            grams = num(m.get("weight"))
            if not grams:
                continue
            tray = m.get("ams")
            fid = (m.get("filamentId") or "").strip().upper() or None
            if not fid and tray in mapping:
                i = mapping.index(tray)
                hit = re.match(r"GFS([A-Z])(\d\d)", str(settings[i]) if i < len(settings) else "")
                if hit:
                    fid = f"GF{hit.group(1)}{hit.group(2)}"
            out.append({
                "tray": tray,
                "filament_id": fid,
                "type": (m.get("filamentType") or m.get("targetFilamentType") or None),
                "color": color6(m.get("targetColor")) or color6(m.get("sourceColor")),
                "grams": grams,
            })
        return out

    async def _download_cover(self, url: str) -> str | None:
        if not url.startswith("https://"):
            return None
        try:
            async with self.http.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                body = await resp.read()
                if resp.status != 200:
                    log.info("Cover download failed: HTTP %s", resp.status)
                    return None
                name = await self._save_thumb(body)
                if not name:
                    log.info("Cover download not an image: %s, %d bytes, starts %r",
                             resp.headers.get("Content-Type"), len(body), body[:12])
                return name
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            log.info("Cover download failed: %s", type(err).__name__)
            return None

    # ------------------------------------------------------------ merged view

    def entries(self) -> list[dict]:
        cloud = sorted(self.cloud.values(), key=lambda e: e.get("start") or "", reverse=True)
        merged = [dict(e) for e in cloud]
        for local in sorted(self.local.values(), key=lambda e: e.get("start") or "", reverse=True):
            ls = parse_time(local.get("start"))
            match = None
            if ls:
                # The closest start wins: back-to-back jobs (a failed one and
                # its reprint minutes later) both fall inside MATCH_SECONDS.
                best = MATCH_SECONDS + 1
                for e in merged:
                    cs = parse_time(e.get("start"))
                    gap = abs((cs - ls).total_seconds()) if cs else best
                    if gap < best and not e.get("_local"):
                        match, best = e, gap
            if match:
                match["_local"] = True
                match["source"] = "both"
                match["local_id"] = local.get("id")
                match["thumb"] = match.get("thumb") or local.get("thumb")
                match["photo"] = local.get("photo")
                match["progress"] = local.get("progress")
                # The cloud entry can lag: still "running" for a job the
                # recorder already saw end.
                if match.get("result") in ("unknown", "running"):
                    match["result"] = local["result"]
                    match["end"] = local.get("end")
                    match["duration"] = local.get("duration")
                if not match.get("duration"):
                    match["duration"] = local.get("duration")
            else:
                merged.append(dict(local))
        # The job printing right now shows in the cloud list too; leave it out.
        merged = [e for e in merged if e.get("result") != "running"]
        job = self.recorder.get("job")
        if job:
            js = parse_time(job.get("start"))
            merged = [e for e in merged if not (js and parse_time(e.get("start")) and
                                                abs((parse_time(e["start"]) - js).total_seconds()) <= MATCH_SECONDS)]
        self.prices.refresh()
        for e in merged:
            e.pop("_local", None)
            e.pop("thumb_tries", None)
            if e.get("design_id"):
                e["makerworld"] = f"https://makerworld.com/en/models/{e['design_id']}"
            if self.energy.get(e.get("id")) is not None:
                e["kwh"] = self.energy[e["id"]]
            note = self.notes.text(e.get("id"), e.get("local_id"))
            if note:
                e["note"] = note
            if self.deleted.has(e.get("id"), e.get("local_id")):
                e["deleted"] = True
            if self.favs.has(e.get("id"), e.get("local_id")):
                e["fav"] = True
            project = self.projects.of(e.get("id"), e.get("local_id"))
            if project:
                e["project"] = project
            self._price_entry(e)
            self._nozzle_entry(e)
        merged.sort(key=lambda e: e.get("start") or "", reverse=True)
        return merged

    @staticmethod
    def _used_share(e: dict) -> float | None:
        """Share of the planned filament the job used: 1 when finished, the
        last progress when it failed or was cancelled, None when unknown."""
        if e.get("result") == "finish":
            return 1.0
        if e.get("result") in ("failed", "cancelled") and num(e.get("progress")) is not None:
            return max(0.0, min(1.0, num(e["progress"]) / 100))
        return None

    def _price_slots(self, slots: list[dict], share: float, day: str | None) -> list[dict]:
        out = []
        for s in slots:
            p = self.prices.price(s.get("filament_id"), s.get("type"), s.get("color"), day)
            grams = (s.get("grams") or 0) * share
            label = p["product"] or " ".join(x for x in (s.get("type") or "Filament",
                                                         f"#{p['color']}" if p["color"] else None) if x)
            out.append({
                "name": label,
                "color": f"#{p['color']}" if p["color"] else None,
                "grams": round(grams, 2),
                "price_per_kg": round(p["price"], 2) if p["price"] else None,
                "cost": round(grams / 1000 * p["price"], 2) if p["price"] else None,
                "match": p["match"],
                "tray": s.get("tray"),
                "filament_id": s.get("filament_id"),
                "type": s.get("type"),
            })
        return out

    def _price_entry(self, e: dict):
        """Adds used (grams), cost and filaments (per slot) to a merged entry."""
        slots = e.pop("slots", None) or []
        if not slots and e.get("weight"):
            slots = [{"tray": None, "filament_id": None, "type": None, "color": None, "grams": e["weight"]}]
        share = self._used_share(e)
        fix = self.ledger.grams_of(e.get("id"), e.get("local_id"))
        if fix is not None:
            # Grams set by hand: the planned grams scaled to that total.
            planned = sum(x.get("grams") or 0 for x in slots)
            if not planned:
                slots = [{"tray": None, "filament_id": None, "type": None, "color": None, "grams": fix["grams"]}]
                planned = fix["grams"]
            share = fix["grams"] / planned if planned else 0.0
            e["grams_set"] = {"grams": fix["grams"]}          # who/why stay in the database (viewers see entries)
        if share is None or not slots:
            return
        day = (e.get("start") or "")[:10] or None
        fil = self._price_slots(slots, share, day)
        self._attribute(fil, e.get("start"))
        e["used"] = round(sum(f["grams"] for f in fil), 2)
        e["filaments"] = fil
        costs = [f["cost"] for f in fil]
        if all(c is not None for c in costs):
            e["cost"] = round(sum(costs), 2)
        if share < 1 or fix is not None:
            e["used_share"] = round(share, 3)

    def current(self) -> dict | None:
        """Cost estimate for the job printing now, from its running cloud task."""
        job = self.recorder.get("job")
        if not job:
            return None
        js = parse_time(job.get("start"))
        for e in self.cloud.values():
            cs = parse_time(e.get("start"))
            if e.get("result") == "running" and js and cs and abs((cs - js).total_seconds()) <= MATCH_SECONDS:
                self.prices.refresh()
                fil = self._price_slots(e.get("slots") or [], 1.0, (e.get("start") or "")[:10] or None)
                self._attribute(fil, e.get("start"))
                costs = [f["cost"] for f in fil]
                return {"start": e.get("start"), "filaments": fil, "profile": e.get("profile"),
                        "design_title": e.get("design_title"), "makerworld": f"https://makerworld.com/en/models/{e['design_id']}" if e.get("design_id") else None,
                        "cost": round(sum(costs), 2) if fil and all(c is not None for c in costs) else None}
        return None

    def stats(self, entries: list[dict]) -> dict:
        now = utcnow()
        out = {}
        for name, days in (("week", 7), ("month", 30), ("all", None)):
            since = now - timedelta(days=days) if days else None
            # Deleted runs: not counted as prints, but the filament they used
            # (and its cost) still counts.
            spent = [e for e in entries if not since or (parse_time(e.get("start")) or now) >= since]
            sel = [e for e in spent if not e.get("deleted")]
            gone = [e for e in spent if e.get("deleted")]
            done = [e for e in sel if e.get("result") in ("finish", "failed", "cancelled")]
            ok = sum(1 for e in done if e["result"] == "finish")
            grams = sum(e.get("used") or 0 for e in spent)
            costed = [e for e in spent if e.get("cost") is not None]
            names = Counter((e.get("design_title") or e.get("title") or "").strip() for e in sel)
            by_fil: dict[str, dict] = {}
            for e in spent:
                for f in e.get("filaments") or []:
                    agg = by_fil.setdefault(f["name"], {"name": f["name"], "color": f["color"], "grams": 0.0,
                                                        "cost": 0.0, "match": f["match"]})
                    agg["grams"] += f["grams"]
                    agg["cost"] += f["cost"] or 0
            out[name] = {
                "prints": len(sel),
                "hours": round(sum(e.get("duration") or 0 for e in sel) / 3600, 1),
                "grams": round(grams),
                "cost": round(sum(e["cost"] for e in costed), 2) if costed else None,
                # Failed/cancelled jobs counted by progress (filament wasted).
                "failed_grams": round(sum(e.get("used") or 0 for e in spent if e.get("result") != "finish")),
                "failed_cost": round(sum(e["cost"] for e in costed if e.get("result") != "finish"), 2),
                "success": round(100 * ok / len(done)) if done else None,
                # Plug energy of the jobs it is known for (HA history kept).
                "kwh": round(sum(e["kwh"] for e in spent if e.get("kwh") is not None), 2),
                "kwh_prints": sum(1 for e in spent if e.get("kwh") is not None),
                "deleted": {"runs": len(gone), "grams": round(sum(e.get("used") or 0 for e in gone)),
                            "cost": round(sum(e.get("cost") or 0 for e in gone), 2),
                            "kwh": round(sum(e.get("kwh") or 0 for e in gone), 2)},
                "top": [{"title": t, "count": c} for t, c in names.most_common(3) if t and c > 1],
                "filaments": [{**f, "grams": round(f["grams"], 1), "cost": round(f["cost"], 2)}
                              for f in sorted(by_fil.values(), key=lambda f: -f["grams"])],
            }
        return out

    def filament_report(self, entries: list[dict], trays: list[dict]) -> dict:
        """Stock, spending and usage per filament product for the page's
        Filament drawer. Per-day charts and records are built in the browser
        from /api/history; this adds what only the price table knows.

        Stock left = kg bought - grams the history used of that product.
        The history starts with the first cloud task, so filament used before
        (or printed while the cloud was unreachable) is not subtracted."""
        self.prices.refresh()
        used: dict[str, dict] = {}
        other_g = other_cost = 0.0
        for e in entries:
            for f in e.get("filaments") or []:
                if f["match"] != "exact":
                    other_g += f["grams"]
                    other_cost += f["cost"] or 0
                    continue
                u = used.setdefault(f["name"], {"g": 0.0, "cost": 0.0, "prints": 0, "last": None})
                u["g"] += f["grams"]
                u["cost"] += f["cost"] or 0
                u["prints"] += 1
                u["last"] = max(u["last"] or "", e.get("start") or "") or None

        loaded: dict[str, list[dict]] = {}
        tray_out = []
        for t in trays:
            p = self.prices.price(t["filament_id"], t["type"], t["color"], utcnow().date().isoformat())
            product = p["product"] if p["match"] == "exact" else None
            tray_out.append({**t, "color": f"#{t['color']}" if t["color"] else None, "product": product,
                             "price_per_kg": round(p["price"], 2) if p["price"] else None, "match": p["match"]})
            if product:
                loaded.setdefault(product, []).append({"slot": t["slot"], "remain": t["remain"], "active": t["active"]})

        # Spools (spools.json) know what is here, on order and loaded; a
        # product without registered spools falls back to the price table
        # ("arrived") minus the history's usage.
        spool_rows = self.spool_rows(entries, trays)
        by_product: dict[str, list[dict]] = {}
        for r in spool_rows:
            by_product.setdefault(r["product"], []).append(r)
        stock = []
        for p in self.prices.products:
            u = used.get(p["name"], {"g": 0.0, "cost": 0.0, "prints": 0, "last": None})
            mine = by_product.get(p["name"])
            if mine:
                here = [r for r in mine if r["state"] != "on_order"]
                here_kg = sum(r["kg"] for r in here)
                on_order = sum(r["kg"] for r in mine if r["state"] == "on_order")
                left_g = sum(r["left_g"] for r in here)
                loaded[p["name"]] = [{"slot": r["slot"], "spool": r["id"], "active": r["active"],
                                      "pct": r["pct"], "left_g": r["left_g"], "ams_pct": r["ams_pct"], "ams_gap": r["ams_gap"],
                                      "guessed": r["guessed"]} for r in mine if r["slot"]]
                spools_here = {st: sum(1 for r in mine if r["state"] == st) for st in ("sealed", "open", "empty", "on_order")}
            else:
                here_kg = sum(x["kg"] for x in p["purchases"] if x["arrived"])
                on_order = p["kg"] - here_kg
                left_g = max(0.0, here_kg * 1000 - u["g"])
                spools_here = None
            stock.append({
                "name": p["name"], "short": p["short"], "brand": p["brand"], "material": p["material"],
                "color": f"#{p['color']}" if p["color"] else None,
                "price_per_kg": round(p["price"], 2) if p["price"] else None,
                "bought_kg": p["kg"], "spent": round(p["spent"], 2),
                "here_kg": here_kg, "on_order_kg": round(on_order, 3), "spools": spools_here,
                "used_g": round(u["g"], 1), "used_cost": round(u["cost"], 2),
                "left_g": round(left_g), "left_value": round(left_g / 1000 * (p["price"] or 0), 2),
                "prints": u["prints"], "last_used": u["last"],
                "loaded": loaded.get(p["name"], []),
                "purchases": p["purchases"],
            })
        # Material groups (most bought first); inside: loaded, then in stock,
        # then on the way.
        mat_kg: dict[str, float] = {}
        for s in stock:
            mat_kg[s["material"] or "?"] = mat_kg.get(s["material"] or "?", 0) + s["bought_kg"]
        stock.sort(key=lambda s: (-mat_kg[s["material"] or "?"], s["material"] or "", not s["loaded"],
                                  not s["here_kg"], -s["used_g"], -s["left_g"]))

        shops: dict[str, dict] = {}
        materials: dict[str, dict] = {}
        for p in self.prices.products:
            for x in p["purchases"]:
                sh = shops.setdefault(x["shop"] or "Unknown", {"shop": x["shop"] or "Unknown", "kg": 0.0,
                                                               "spent": 0.0, "lines": 0, "dates": set()})
                sh["kg"] += x["kg"]
                sh["spent"] += x["price"]
                sh["lines"] += 1
                if x["date"]:
                    sh["dates"].add(x["date"])
        for s in stock:
            m = materials.setdefault(s["material"] or "?", {"material": s["material"] or "?", "bought_kg": 0.0,
                                                            "spent": 0.0, "used_g": 0.0, "left_g": 0.0, "products": 0,
                                                            "on_order_kg": 0.0})
            m["bought_kg"] += s["bought_kg"]
            m["on_order_kg"] += s["on_order_kg"]
            m["spent"] += s["spent"]
            m["used_g"] += s["used_g"]
            m["left_g"] += s["left_g"]
            m["products"] += 1

        costed = [e for e in entries if e.get("cost") is not None]
        hours = sum(e.get("duration") or 0 for e in costed) / 3600
        with_kwh = [e for e in entries if e.get("kwh") is not None]
        kwh_hours = sum(e.get("duration") or 0 for e in with_kwh) / 3600
        kwh = sum(e["kwh"] for e in with_kwh)
        used_g = sum(e.get("used") or 0 for e in entries)
        used_cost = sum(e["cost"] for e in costed)
        spent = sum(p["spent"] for p in self.prices.products)
        bought = sum(p["kg"] for p in self.prices.products)
        left_g = sum(s["left_g"] for s in stock)
        failed = [e for e in entries if e.get("result") in ("failed", "cancelled")]
        starts = sorted(e["start"] for e in entries if e.get("start"))
        return {
            "currency": self.prices.currency,
            "price_table": self.prices.state,
            "totals": {
                "since": starts[0] if starts else None,
                "bought_kg": round(bought, 2), "spent": round(spent, 2),
                "avg_paid_per_kg": round(spent / bought, 2) if bought else None,
                "used_g": round(used_g, 1), "used_cost": round(used_cost, 2),
                "used_pct": round(100 * used_g / (bought * 1000), 1) if bought else None,
                "left_g": round(left_g), "left_value": round(sum(s["left_value"] for s in stock), 2),
                "on_order_kg": round(sum(s["on_order_kg"] for s in stock), 2),
                "on_order_value": round(sum(s["on_order_kg"] * (s["price_per_kg"] or 0) for s in stock), 2),
                "avg_used_per_kg": round(used_cost / used_g * 1000, 2) if used_g else None,
                "prints_costed": len(costed),
                "cost_per_print": round(used_cost / len(costed), 2) if costed else None,
                "cost_per_hour": round(used_cost / hours, 2) if hours else None,
                "grams_per_hour": round(used_g / hours, 1) if hours else None,
                "kwh": round(kwh, 2), "kwh_prints": len(with_kwh),
                "kwh_per_print": round(kwh / len(with_kwh), 3) if with_kwh else None,
                "avg_watts": round(kwh * 1000 / kwh_hours) if kwh_hours else None,
                "failed": len(failed),
                "failed_g": round(sum(e.get("used") or 0 for e in failed), 1),
                "failed_cost": round(sum(e.get("cost") or 0 for e in failed), 2),
                "failed_uncounted": sum(1 for e in failed if e.get("used") is None),
                "other_g": round(other_g, 1), "other_cost": round(other_cost, 2),
            },
            "stock": stock,
            "trays": tray_out,
            "spools": spool_rows,
            "pending": self.spools.pending(),
            "nozzles": self.nozzle_rows(entries),
            "nozzle_info": self.nozzle_info,
            "materials": [{**m, "bought_kg": round(m["bought_kg"], 2), "spent": round(m["spent"], 2),
                           "on_order_kg": round(m["on_order_kg"], 2),
                           "used_g": round(m["used_g"], 1), "left_g": round(m["left_g"])}
                          for m in sorted(materials.values(), key=lambda m: -m["bought_kg"])],
            "shops": [{"shop": s["shop"], "kg": round(s["kg"], 2), "spent": round(s["spent"], 2),
                       "per_kg": round(s["spent"] / s["kg"], 2) if s["kg"] else None, "lines": s["lines"],
                       "dates": sorted(s["dates"])}
                      for s in sorted(shops.values(), key=lambda s: -s["spent"])],
        }

    def unpriced(self, entries: list[dict]) -> list[dict]:
        """Slots that matched no product rule: what to add to the price table."""
        seen: dict[tuple, dict] = {}
        for e in entries:
            for f in e.get("filaments") or []:
                if f["match"] == "exact":
                    continue
                key = (f.get("filament_id"), f.get("color"))
                agg = seen.setdefault(key, {"filament_id": key[0], "color": key[1], "priced_as": f["match"],
                                            "prints": 0, "grams": 0.0, "last": None})
                agg["prints"] += 1
                agg["grams"] = round(agg["grams"] + f["grams"], 1)
                agg["last"] = max(agg["last"] or "", e.get("start") or "") or None
        return sorted(seen.values(), key=lambda a: a["last"] or "", reverse=True)

    def view(self) -> dict:
        everything = self.entries()
        return {
            "entries": [e for e in everything if not e.get("deleted")],
            "deleted_entries": [e for e in everything if e.get("deleted")],
            "stats": self.stats(everything),
            "currency": self.prices.currency,
            "cloud": self.cloud_state,
            "current": self.current(),
            "projects": self.projects.view(),
        }

    def _link_projects(self, entries: list[dict]):
        """A queue item with a project printed: its run (closest start, as the
        recorder matches cloud and local records) joins that project. Runs
        that already have a project, or were taken out of one by hand, stay."""
        found: dict[str, str] = {}
        for it in self.queue.items():
            if not it.get("project"):
                continue
            starts = list(it.get("past_starts") or [])
            if it.get("status") in ("printing", "done") and it.get("started"):
                starts.append(it["started"])
            for s in starts:
                st = parse_time(s)
                if not st:
                    continue
                best, hit = MATCH_SECONDS + 1, None
                for e in entries:
                    es = parse_time(e.get("start"))
                    gap = abs((es - st).total_seconds()) if es else best
                    if gap < best:
                        best, hit = gap, e
                if hit and not self.projects.known(hit.get("id"), hit.get("local_id")):
                    found[hit["id"]] = it["project"]
        if found:
            n = self.projects.link(found)
            if n:
                log.info("Projects: linked %d print(s) from the queue", n)

    @staticmethod
    def _move_old_thumbs():
        """2.6: thumbnails moved from /data/thumbs to /config/printer_share/thumbs (once)."""
        if not OLD_THUMBS.is_dir():
            return
        n = 0
        for f in OLD_THUMBS.iterdir():
            if f.is_file():
                target = THUMBS / f.name
                if not target.exists():
                    shutil.copyfile(f, target)
                f.unlink()
                n += 1
        try:
            OLD_THUMBS.rmdir()
        except OSError:
            pass
        log.info("Moved %d thumbnail(s) from /data/thumbs to %s", n, THUMBS)

    @staticmethod
    def thumb_path(name: str) -> Path | None:
        if not THUMB_NAME.match(name or ""):
            return None
        path = THUMBS / name
        return path if path.is_file() else None

    # ------------------------------------------------------------ Home Assistant sensor

    def _last_durations(self, entries: list[dict]) -> dict[str, int]:
        last: dict[str, int] = {}
        for e in entries:  # newest first
            if e.get("result") == "finish" and e.get("duration"):
                for t in (e.get("title"), e.get("design_title")):
                    if t and norm(t) and norm(t) not in last:
                        last[norm(t)] = int(e["duration"])
        return last

    def _estimate(self, item: dict, last: dict[str, int] | None) -> tuple[int | None, str | None]:
        """(seconds, source): its own minutes, a re-printed run's time, the sliced .3mf,
        the MakerWorld profile, else (with `last`) how long a print with the same name took."""
        if item.get("minutes"):
            return int(item["minutes"]) * 60, "set"
        run = item.get("run") or {}
        if run.get("result") == "finish" and run.get("duration"):   # a re-print: that run's time
            return int(run["duration"]), "history"
        pc = getattr(self, "printfiles", None)                    # the sliced .3mf's time (printfiles.py)
        info = pc.info(item.get("file")) if pc else None
        if info and info.get("prediction"):
            return int(info["prediction"]), "file"
        if (item.get("mw") or {}).get("prediction"):                # MakerWorld profile's time
            return int(item["mw"]["prediction"]), "makerworld"
        if last is not None:
            t = norm(item.get("title"))
            hit = last.get(t) or next((d for k, d in last.items() if t and (t in k or k in t)), None)
            if hit:
                return hit, "history"
        return None, None

    def eta_model(self, entries: list[dict], done: list[dict]) -> dict:
        """The learned realistic-estimate model (eta.py), redone every 10 min. Samples
        (estimate vs real time of finished queue prints) are kept in kv `eta_samples`,
        since done items leave the queue after 7 days."""
        if self._eta_model and time.time() - self._eta_at < 600:
            return self._eta_model
        if self._eta_samples is None:
            self._eta_samples = self.db.kv_get("eta_samples", []) or []
        new = eta.samples_from(done, entries, lambda it: self._estimate(it, None))
        merged = eta.merge_samples(self._eta_samples, new)
        if merged != self._eta_samples:
            self.db.kv_set("eta_samples", merged)
            self._eta_samples = merged
        self._eta_model = eta.model(entries, merged, utcnow(), self.tz)
        self._eta_at = time.time()
        return self._eta_model

    def queue_view(self) -> dict:
        """The queue, each item with an estimate (_estimate) and, queued ones, when they
        would be done back to back (`eta`) and realistically (`eta_real`, eta.py)."""
        q = self.queue.view()
        entries = self.entries()
        last = self._last_durations(entries)
        for item in q["queued"] + q["printing"]:
            est, src = self._estimate(item, last)
            if est:
                item["est_s"], item["est_src"] = est, src
        q["total_s"] = sum(i.get("est_s") or 0 for i in q["queued"])
        q["unknown"] = sum(1 for i in q["queued"] if not i.get("est_s"))
        # done items of the last 7 days, all of them (view() keeps only 10)
        done = [i for i in self.queue.items() if i.get("status") == "done"]
        m = self.eta_model(entries, done)
        lv = self.live
        busy = lv.get("status") in ACTIVE or bool(q["printing"])
        newest = next((e for e in entries if e.get("end")), None)
        now = utcnow()
        end = parse_time(lv.get("end")) if busy else None
        if busy and not end and q["printing"]:
            # End time not read yet (the first seconds after a restart) or HA not answering:
            # the printing item's start + its estimate, not "now" (hours too early).
            p0 = q["printing"][0]
            st = parse_time(p0.get("started"))
            if st and p0.get("est_s"):
                end = st + timedelta(seconds=p0["est_s"] * (m["factor"] if p0.get("est_src") in eta.SCALED else 1))
        times = eta.chain(q["queued"], now, m, self.tz, busy=busy, end=end,
                          plate_clear=lv.get("plate") == "on",
                          # auto-start sends only an item with a .3mf on the PC (server.autostart_blockers)
                          autostart=lv.get("autostart") == "on" and bool(q["queued"] and q["queued"][0].get("file") and not q["queued"][0].get("held")),
                          last_end=parse_time(newest.get("end")) if newest and newest.get("result") == "finish" else None)
        for item, (b2b, real) in zip(q["queued"], times):
            item["eta"], item["eta_real"] = eta.iso(b2b), eta.iso(real)
        q["estimate"] = {**m, "autostart": lv.get("autostart") == "on", "busy": busy,
                         "end": eta.iso(times[-1][0]) if times else None,
                         "end_real": eta.iso(times[-1][1]) if times else None}
        return q

    async def _publish_queue(self, force: bool):
        """sensor.printer_queue: queued count; next title for notifications."""
        q = self.queue_view()
        plain = lambda i: {k: i.get(k) for k in ("id", "title", "note", "link", "by", "added", "minutes", "est_s",
                                                 "est_src", "status", "started", "ended", "result")}
        body = {"state": str(len(q["queued"])), "attributes": {
            "friendly_name": "Printer queue", "icon": "mdi:format-list-numbered",
            "next": q["queued"][0]["title"] if q["queued"] else None,
            "printing": q["printing"][0]["title"] if q["printing"] else None,
            "queued": [plain(i) for i in q["queued"]],
            "done": [plain(i) for i in q["done"]],
            "total_minutes": round(q["total_s"] / 60),
            "realistic_end": q["estimate"]["end_real"],
            "unknown_estimates": q["unknown"],
            "file": "/config/printer_share/queue.json",
        }}
        # realistic_end moves with the clock while the printer is idle: it alone doesn't
        # re-post (the 5-minute re-post carries it), or HA would record it every 15 s.
        digest = hash(json.dumps({**body, "attributes": {**body["attributes"], "realistic_end": None}}, sort_keys=True))
        if not force and digest == getattr(self, "_queue_hash", None) and time.time() - getattr(self, "_queue_at", 0) < 300:
            return
        try:
            async with self.http.post(f"{self.ha_api}/states/sensor.printer_queue", headers=self.ha_headers, json=body,
                                      timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status in (200, 201):
                    self._queue_hash, self._queue_at = digest, time.time()
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            log.warning("Publishing sensor.printer_queue failed: %s", err)

    def _sync_www(self, names: set[str]):
        try:
            WWW_DIR.mkdir(parents=True, exist_ok=True)
            for name in names:
                target = WWW_DIR / name
                if not target.exists() and (THUMBS / name).is_file():
                    shutil.copyfile(THUMBS / name, target)
            for f in WWW_DIR.iterdir():
                if f.is_file() and f.name not in names:
                    f.unlink()
        except OSError as err:
            log.warning("Could not update %s: %s", WWW_DIR, err)

    async def publish(self, force: bool = False):
        view = self.view()
        self.queue.prune()
        await self._publish_queue(force)
        everything = view["entries"] + view["deleted_entries"]
        for step in (self._link_projects, self._write_derived, self._export):
            try:
                await asyncio.to_thread(step, everything)
            except Exception as err:  # noqa: BLE001
                log.warning("%s failed: %s", step.__name__, err)
        recent = view["entries"][:SENSOR_ENTRIES]
        items = []
        for e in recent:
            items.append({
                "id": e.get("id"),
                "title": e.get("title"),
                "note": e.get("note"),
                "profile": e.get("profile"),
                "start": e.get("start"),
                "end": e.get("end"),
                "duration_min": round(e["duration"] / 60) if e.get("duration") else None,
                "weight": round(e["weight"], 1) if e.get("weight") else None,
                "used": round(e["used"], 1) if e.get("used") is not None else None,
                "cost": e.get("cost"),
                "kwh": e.get("kwh"),
                "filaments": [{k: f[k] for k in ("name", "color", "grams", "cost", "match")}
                              for f in e.get("filaments") or []],
                "result": e.get("result"),
                "thumb": f"{WWW_URL}/{e['thumb']}" if e.get("thumb") else None,
                "photo": f"{WWW_URL}/{e['photo']}" if e.get("photo") else None,
                "makerworld": e.get("makerworld"),
            })
        attrs = {
            "friendly_name": "Printer history",
            "icon": "mdi:history",
            "entries": items,
            "stats": view["stats"],
            "currency": view["currency"],
            "current_cost": (view["current"] or {}).get("cost"),
            "price_table": self.prices.state,
            "unpriced": self.unpriced(view["entries"])[:10],
            "cloud_ok": self.cloud_state["ok"],
            "last_cloud_sync": self.cloud_state["last_sync"],
        }
        body = {"state": str(len(view["entries"])), "attributes": attrs}
        digest = hash(json.dumps(body, sort_keys=True))
        # Re-post every 5 minutes as well: a state set through the API is lost
        # when Home Assistant restarts.
        if not force and digest == self.published_hash and time.time() - self.published_at < 300:
            return
        await asyncio.to_thread(self._sync_www, {e[k] for e in recent for k in ("thumb", "photo") if e.get(k)})
        try:
            async with self.http.post(f"{self.ha_api}/states/{SENSOR}", headers=self.ha_headers, json=body,
                                      timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status in (200, 201):
                    self.published_hash = digest
                    self.published_at = time.time()
                else:
                    log.warning("Publishing %s failed: HTTP %s", SENSOR, resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            log.warning("Publishing %s failed: %s", SENSOR, err)
