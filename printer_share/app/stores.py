"""Printer Share's own data, stored in MariaDB (db.py; until 2026-11-17 these
were JSON files in /config/printer_share, imported once and renamed *.migrated).
Claude sessions change it through the token API (tools/pshare), not files.
The data shapes below are what each store's load() returns, unchanged from the
JSON days; read-only copies are exported to /config/printer_share/export.

    /config/printer_share/notes.json    comments on past prints
    /config/printer_share/deleted.json  runs hidden from the history (costs kept)
    /config/printer_share/queue.json    "Up next": prints planned for later

Each file is re-read when its mtime changes, and every write re-reads it
first, so hand edits made in between are not lost.

notes.json   {"notes": {"<id>": {"text": "...", "updated": "<ISO>", "by": "page"}}}
             ("<id>": "text" also accepted)
deleted.json {"deleted": {"<id>": {"title", "start", "used", "cost", "kwh", "result",
                                    "deleted": "<ISO>", "by"}}}
queue.json   {"items": [{"id": "q<ms>", "title", "note", "link", "by", "added", "minutes",
                         "status": "queued"|"printing"|"done", "started", "ended", "result"}]}
             queued items print top to bottom; "by" is free text; "minutes" is the
             estimated print time (optional: the page falls back to the last
             print with the same name). "file" = path of the .3mf on the PC that
             runs the print bridge (one plate per item); "session" = name of the
             Claude session to tell when it is sent / starts / ends.
             "print" = {"state", "at", "by", "message", "details"} while the
             print bridge works on it (see PRINT_STATES).
             "thumb" = preview image name (/api/thumb/<name>): the history
             run's picture for a re-print, else plate_1.png of "file" (the
             bridge sends it). Re-prints (op "reprint", 1.17) also carry
             "from_run" (history id) and "run" = {start, result, duration,
             used, weight, cost, profile, design_title, plate} and
             "filaments" = [{color, name, grams, cost}] of that run.
             "design_id" = MakerWorld design (1.18): from a MakerWorld link or the
             re-printed run; a starting print whose Bambu Cloud task has that
             designId is this item even under another name. "mw" = {title,
             instance_id, profile, prediction, weight, printer} read from MakerWorld;
             2.11: + plate, plates (one item per plate of a downloaded profile),
             no_file (why a profile wasn't downloaded), note; 2.11.2: convert_to
             (Studio printer preset, e.g. "Bambu Lab P2S 0.4 nozzle") and
             converted_from (MakerWorld's printer) for a profile made for another
             printer, converted by the print bridge 1.6.6+. "colors" (2.11) =
             {"<project filament id>": {slot, color, type, name}}: the AMS tray
             each filament prints from (server.py colored_job).
events.json  {"seq": n, "events": [{"seq", "type", "item", "title", "session",
                                    "message", "at"}]}: what the print bridge
             relays to Claude sessions; last 200 kept.

History ids: "c<Bambu Cloud task id>" or "l<unix start>" (local recorder);
an "l" key keeps working after that job is merged with its cloud task.
"""

import copy
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("printer_share.stores")

DIR = Path("/homeassistant/printer_share")
HIST_ID = re.compile(r"^[cl]\d{1,20}$")
MAX_NOTE = 2000
MAX_TITLE = 200
DONE_KEEP = timedelta(days=7)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


DB = None             # db.DB, set by server.py at startup (use())
RECHECK_S = 5         # how often load() asks MariaDB whether a table changed


def use(db) -> None:
    global DB
    DB = db


def _j(value) -> str | None:
    return json.dumps(value, ensure_ascii=False) if value not in (None, {}, []) else None


def _unj(text, default=None):
    try:
        return json.loads(text) if text else default
    except ValueError:
        return default


class JsonFile:
    """One store: a dict cached in memory, kept in MariaDB tables (TABLES).
    load() re-reads when a table changed (row count / newest updated_at,
    checked at most every RECHECK_S; catches edits in phpMyAdmin); write()
    applies mutate() to a copy and saves it in one transaction, so a failed
    mutate or save changes nothing. Subclasses implement _read(cur) and
    _persist(cur, data); clean(raw) turns a legacy JSON file into data
    (import_legacy)."""

    TABLES: tuple[str, ...] = ()

    def __init__(self, path: Path, default):
        self.path = path              # legacy JSON file (imported once)
        self.default = default
        self.data = None
        self.sig = None
        self.checked = 0.0
        self.lock = threading.RLock()

    def _sig(self, cur):
        out = []
        for t in self.TABLES:
            cur.execute(f"SELECT COUNT(*), MAX(updated_at) FROM {t}")
            out.append(cur.fetchone())
        return tuple(out)

    def _read(self, cur):
        raise NotImplementedError

    def _persist(self, cur, data):
        raise NotImplementedError

    def load(self):
        with self.lock:
            if self.data is not None and time.time() - self.checked < RECHECK_S:
                return self.data
            try:
                sig = DB.call(self._sig)
                if sig != self.sig or self.data is None:
                    self.data = DB.call(self._read)
                    self.sig = sig
                self.checked = time.time()
            except Exception as err:  # noqa: BLE001
                if self.data is None:
                    raise
                log.warning("%s: MariaDB read failed (%s); using the last copy", type(self).__name__, err)
                self.checked = time.time()
            return self.data

    def clean(self, raw):
        return raw

    def write(self, mutate):
        """Re-read, apply mutate(copy), save in one transaction. Returns mutate's result."""
        with self.lock:
            self.checked = 0.0
            data = copy.deepcopy(self.load())
            result = mutate(data)
            DB.tx(lambda cur: self._persist(cur, data))
            self.data = data
            self.sig = DB.call(self._sig)
            self.checked = time.time()
            return result

    def empty(self) -> bool:
        return all(c[0] == 0 for c in DB.call(self._sig))

    def import_legacy(self) -> str | None:
        """Imports the old JSON file once (only into empty tables), then
        renames it *.migrated. Returns a log line, or None."""
        if not self.path.is_file():
            return None
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            data = self.clean(raw)
        except (OSError, ValueError, AttributeError, TypeError) as err:
            return f"{self.path.name}: not imported ({err})"
        if not self.empty():
            return f"{self.path.name}: tables not empty, left as is"
        DB.tx(lambda cur: self._persist(cur, data))
        self.data = None
        self.path.rename(self.path.with_name(self.path.name + ".migrated"))
        return f"{self.path.name}: imported, renamed to {self.path.name}.migrated"


# ---------------------------------------------------------------- comments

class Notes(JsonFile):
    TABLES = ("print_notes",)

    def __init__(self):
        super().__init__(DIR / "notes.json", {"notes": {}})

    def _read(self, cur):
        cur.execute("SELECT print_id, text, noted_at, noted_by FROM print_notes")
        return {"notes": {r[0]: {"text": r[1], "updated": r[2], "by": r[3]} for r in cur.fetchall()}}

    def _persist(self, cur, data):
        cur.execute("DELETE FROM print_notes")
        cur.executemany("INSERT INTO print_notes (print_id, text, noted_at, noted_by) VALUES (%s, %s, %s, %s)",
                        [(k, v["text"], v.get("updated"), v.get("by")) for k, v in data["notes"].items()])

    def clean(self, raw):
        notes = raw.get("notes", raw) if isinstance(raw, dict) else {}
        out = {}
        for k, v in notes.items():
            if isinstance(v, str) and v.strip():
                out[k] = {"text": v}
            elif isinstance(v, dict) and str(v.get("text") or "").strip():
                out[k] = v
        return {"notes": out}

    def text(self, *ids) -> str | None:
        notes = self.load()["notes"]
        for i in ids:
            if i and i in notes:
                return str(notes[i]["text"]).strip()
        return None

    def set(self, entry_id: str, text: str, by: str = "page"):
        if not HIST_ID.match(entry_id or ""):
            raise ValueError("bad id")
        text = (text or "").strip()[:MAX_NOTE]

        def mutate(data):
            if text:
                data["notes"][entry_id] = {"text": text, "updated": now_iso(), "by": by}
            else:
                data["notes"].pop(entry_id, None)
        self.write(mutate)


# ---------------------------------------------------------------- deleted runs

class Deleted(JsonFile):
    """Runs hidden from the history list. What they used and cost is kept
    (the filament really was spent), so totals and stock stay right."""

    TABLES = ("print_deleted",)
    COLS = ("title", "start", "used", "cost", "kwh", "result", "deleted", "by")

    def __init__(self):
        super().__init__(DIR / "deleted.json", {"deleted": {}})

    def _read(self, cur):
        cur.execute("SELECT print_id, title, start_at, used_g, cost, kwh, result, deleted_at, deleted_by FROM print_deleted")
        return {"deleted": {r[0]: dict(zip(self.COLS, r[1:])) for r in cur.fetchall()}}

    def _persist(self, cur, data):
        cur.execute("DELETE FROM print_deleted")
        cur.executemany("INSERT INTO print_deleted (print_id, title, start_at, used_g, cost, kwh, result, deleted_at, deleted_by) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        [(k, *(v.get(c) for c in self.COLS)) for k, v in data["deleted"].items()])

    def clean(self, raw):
        d = raw.get("deleted", {}) if isinstance(raw, dict) else {}
        return {"deleted": {k: (v if isinstance(v, dict) else {}) for k, v in d.items() if isinstance(k, str)}}

    def has(self, *ids) -> bool:
        d = self.load()["deleted"]
        return any(i and i in d for i in ids)

    def delete(self, entry: dict, by: str = "page"):
        keep = {k: entry.get(k) for k in ("title", "start", "used", "cost", "kwh", "result")}

        def mutate(data):
            data["deleted"][entry["id"]] = {**keep, "deleted": now_iso(), "by": by}
        self.write(mutate)

    def restore(self, *ids):
        def mutate(data):
            for i in ids:
                if i:
                    data["deleted"].pop(i, None)
        self.write(mutate)


# ---------------------------------------------------------------- queue

# Print bridge lifecycle of one item. IN_FLIGHT: someone is working on it.
PRINT_STATES = ("requested", "claimed", "opening", "slicing", "ready", "sending",  # in flight
                "sent", "started", "refused", "failed", "cancelled")
IN_FLIGHT = PRINT_STATES[:6]

def norm(title: str) -> str:
    t = re.sub(r"\.(gcode\.)?3mf$|\.stl$", "", (title or "").lower())
    return re.sub(r"[\s_\-]+", " ", re.sub(r"[^\w\s\-]", " ", t)).strip()


class Queue(JsonFile):
    TABLES = ("queue_items",)
    COLS = ("id", "status", "title", "file", "session", "minutes", "added")

    def __init__(self):
        super().__init__(DIR / "queue.json", {"items": []})

    def _read(self, cur):
        cur.execute("SELECT id, status, title, file, session, minutes, added, extra FROM queue_items ORDER BY pos")
        items = []
        for r in cur.fetchall():
            it = {k: v for k, v in zip(self.COLS, r[:7]) if v is not None}
            it.update(_unj(r[7], {}))
            items.append(it)
        return {"items": items}

    def _persist(self, cur, data):
        cur.execute("DELETE FROM queue_items")
        rows = []
        for pos, it in enumerate(data["items"]):
            extra = {k: v for k, v in it.items() if k not in self.COLS}
            rows.append((it["id"], pos, it.get("status") or "queued", it.get("title") or "", it.get("file"),
                         it.get("session"), it.get("minutes"), it.get("added"), _j(extra)))
        cur.executemany("INSERT INTO queue_items (id, pos, status, title, file, session, minutes, added, extra) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)", rows)

    def clean(self, raw):
        items = raw.get("items", []) if isinstance(raw, dict) else raw if isinstance(raw, list) else []
        out = []
        for i, it in enumerate(items):
            if isinstance(it, str):
                it = {"title": it}
            if not isinstance(it, dict) or not str(it.get("title") or "").strip():
                continue
            it = dict(it)
            it.setdefault("id", f"q{int(time.time() * 1000)}{i}")
            it.setdefault("status", "queued")
            out.append(it)
        return {"items": out}

    def items(self) -> list[dict]:
        return self.load()["items"]

    def queued(self) -> list[dict]:
        return [i for i in self.items() if i.get("status") == "queued"]

    def op(self, body: dict, by: str = "page", extra: dict | None = None) -> dict:
        """One change from the page: add, move, remove, done, requeue, edit.
        `extra`: fields the server worked out for an add (MakerWorld details)."""
        op = body.get("op")
        iid = str(body.get("id") or "")

        def text(key, limit):
            return str(body.get(key) or "").strip()[:limit]

        def minutes():
            v = body.get("minutes")
            if v in (None, ""):
                return None
            try:
                m = int(round(float(v)))
            except (TypeError, ValueError):
                raise ValueError("minutes must be a number")
            if not 0 < m <= 14 * 24 * 60:
                raise ValueError("minutes out of range")
            return m

        def mutate(data):
            items = data["items"]
            idx = next((n for n, it in enumerate(items) if it.get("id") == iid), None)
            if op == "add":
                title = text("title", MAX_TITLE)
                if not title:
                    raise ValueError("title required")
                link = text("link", 500)
                if link and not re.match(r"^https?://", link):
                    raise ValueError("link must start with http(s)://")
                item = {"id": f"q{int(time.time() * 1000)}", "title": title, "note": text("note", MAX_NOTE),
                        "link": link, "by": text("by", 40) or by, "added": now_iso(), "status": "queued"}
                for k, limit in (("file", 500), ("session", 80), ("session_host", 80), ("project", 16)):
                    if text(k, limit):
                        item[k] = text(k, limit)
                if minutes():
                    item["minutes"] = minutes()
                # held / upload (2.13): a file sent from the page waits for approve().
                for k in ("design_id", "mw", "filaments", "thumb", "held", "upload"):
                    if (extra or {}).get(k):
                        item[k] = extra[k]
                ids = {i.get("id") for i in items}
                while item["id"] in ids:          # two adds in the same millisecond
                    item["id"] = f"q{int(item['id'][1:]) + 1}"
                items.append(item)
                return
            if op == "order":
                # New order of the queued items (drag and drop); others keep their slots.
                ids = [str(i) for i in body.get("ids") or []]
                slots = [n for n, it in enumerate(items) if it.get("status") == "queued"]
                queued = {it["id"]: it for it in items if it.get("status") == "queued"}
                ordered = [queued[i] for i in ids if i in queued]
                ordered += [it for k, it in queued.items() if k not in ids]
                for n, it in zip(slots, ordered):
                    items[n] = it
                return
            if idx is None:
                raise KeyError("no such item")
            it = items[idx]
            if op == "remove":
                items.pop(idx)
            elif op == "move":
                # Swap with the nearest queued item above/below.
                step = -1 if int(body.get("dir", -1)) < 0 else 1
                j = idx + step
                while 0 <= j < len(items) and items[j].get("status") != "queued":
                    j += step
                if 0 <= j < len(items):
                    items[idx], items[j] = items[j], items[idx]
            elif op == "done":
                it.update(status="done", ended=now_iso(), result=it.get("result") or "marked")
            elif op == "requeue":
                it.update(status="queued")
                if it.get("started"):     # that run still belongs to the item's project (History._link_projects)
                    it["past_starts"] = (it.get("past_starts") or [])[-9:] + [it["started"]]
                for k in ("started", "ended", "result", "print"):
                    it.pop(k, None)
            elif op == "edit":
                if "title" in body and text("title", MAX_TITLE):
                    it["title"] = text("title", MAX_TITLE)
                if "note" in body:
                    it["note"] = text("note", MAX_NOTE)
                if "link" in body:
                    link = text("link", 500)
                    if link and not re.match(r"^https?://", link):
                        raise ValueError("link must start with http(s)://")
                    it["link"] = link
                if text("file", 500):
                    # A new file, or the same name re-sliced: its own previews replace the old ones
                    # (refresh_print_files fills them from the file at once).
                    it.pop("thumb", None)
                    it.pop("thumb_top", None)
                for k, limit in (("file", 500), ("session", 80), ("session_host", 80), ("project", 16)):
                    if k in body:
                        if text(k, limit):
                            it[k] = text(k, limit)
                        else:
                            it.pop(k, None)
                if "session" in body and not text("session", 80):
                    it.pop("session_host", None)     # no session: no computer to tell
                if "minutes" in body:
                    m = minutes()
                    if m:
                        it["minutes"] = m
                    else:
                        it.pop("minutes", None)
            else:
                raise ValueError("bad op")
        self.write(mutate)
        return self.view()

    def add_reprint(self, entry: dict, by: str = "page", file: str | None = None,
                    thumb: str | None = None) -> dict:
        """Queue a past print again: its picture, filaments, time and cost come
        along, so the row shows what will be printed. `file` = the .3mf on the
        PC with the same name (from the bridge's file list), if there is one."""
        def num(v):
            return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
        run = {"start": entry.get("start"), "result": entry.get("result"), "duration": num(entry.get("duration")),
               "used": num(entry.get("used")), "weight": num(entry.get("weight")), "cost": num(entry.get("cost")),
               "profile": entry.get("profile"), "design_title": entry.get("design_title"), "plate": entry.get("plate")}
        fils = [{"color": f.get("color"), "name": f.get("name"), "grams": num(f.get("grams")), "cost": num(f.get("cost"))}
                for f in (entry.get("filaments") or [])[:8] if isinstance(f, dict)]
        item = {"id": f"q{int(time.time() * 1000)}", "title": str(entry.get("title") or "Unknown job")[:MAX_TITLE],
                "note": "", "link": entry.get("makerworld") or "", "by": by, "added": now_iso(), "status": "queued",
                "from_run": entry.get("id"), "run": {k: v for k, v in run.items() if v is not None}}
        if fils:
            item["filaments"] = fils
        if entry.get("design_id"):
            item["design_id"] = int(entry["design_id"])
        if thumb or entry.get("thumb"):
            item["thumb"] = thumb or entry.get("thumb")
        if file:
            item["file"] = file[:500]

        def mutate(data):
            ids = {i.get("id") for i in data["items"]}
            ms = int(time.time() * 1000)
            while f"q{ms}" in ids:        # two clicks in the same millisecond
                ms += 1
            item["id"] = f"q{ms}"
            data["items"].append(item)
            return dict(item)
        return self.write(mutate)

    def set_colors(self, iid: str, colors: dict[str, dict]) -> dict:
        """Colours chosen on the page (2.11): {"<filament id>": {"slot", "color",
        "type", "name"}}, the AMS tray each of the file's filaments prints from
        ({} = as in the file). Only for queued items."""
        def mutate(data):
            it = next((i for i in data["items"] if i.get("id") == iid), None)
            if it is None:
                raise KeyError("no such item")
            if it.get("status") != "queued" or (it.get("print") or {}).get("state") in IN_FLIGHT:
                raise ValueError("only a waiting item's colours can change")
            if colors:
                it["colors"] = colors
            else:
                it.pop("colors", None)
            return it
        return copy.deepcopy(self.write(mutate))

    def set_thumb(self, path: str, name: str | None, top: str | None = None) -> int:
        """A file's previews (from the bridge, now or before): every item with
        that file gets the picture if it has none, and the top view (top_1.png,
        2.4.1) if it has none. Writes only when something changes."""
        def wants(i):
            return i.get("file") == path and ((name and not i.get("thumb")) or (top and not i.get("thumb_top")))
        hits = [i["id"] for i in self.items() if wants(i)]
        if not hits:
            return 0

        def mutate(data):
            for it in data["items"]:
                if it.get("id") in hits:
                    if name and not it.get("thumb"):
                        it["thumb"] = name
                    if top and not it.get("thumb_top"):
                        it["thumb_top"] = top
        self.write(mutate)
        return len(hits)

    def attach_files(self, match) -> int:
        """Re-prints queued before their .3mf was on the PC's list get it now.
        `match(title)` -> path or None. Only re-prints: items a person or a
        Claude session added keep exactly the file they were given."""
        todo = {i["id"]: match(i["title"]) for i in self.items()
                if i.get("status") == "queued" and i.get("from_run") and not i.get("file")}
        todo = {k: v for k, v in todo.items() if v}
        if not todo:
            return 0

        def mutate(data):
            for it in data["items"]:
                if it.get("id") in todo and not it.get("file"):
                    it["file"] = todo[it["id"]]
        self.write(mutate)
        return len(todo)

    # ------------------------------------------------ print bridge

    def in_flight(self) -> dict | None:
        return next((i for i in self.items() if (i.get("print") or {}).get("state") in IN_FLIGHT), None)

    def request_print(self, iid: str, by: str = "page") -> dict:
        def mutate(data):
            it = next((i for i in data["items"] if i.get("id") == iid), None)
            if it is None:
                raise KeyError("no such item")
            if it.get("status") != "queued":
                raise ValueError("only a queued item can be printed")
            if not it.get("file"):
                raise ValueError("this item has no file to print")
            if it.get("held"):
                raise ValueError("this file was sent from outside and waits for an OK first")
            busy = next((i for i in data["items"] if (i.get("print") or {}).get("state") in IN_FLIGHT), None)
            if busy:
                raise ValueError(f"'{busy['title']}' is already being sent")
            it["print"] = {"state": "requested", "at": now_iso(), "by": by}
            return dict(it)
        return self.write(mutate)

    def approve(self, iid: str, by: str) -> dict:
        """Someone who may print looked at a file sent from the page (2.13): it can print now."""
        def mutate(data):
            it = next((i for i in data["items"] if i.get("id") == iid), None)
            if it is None:
                raise KeyError("no such item")
            if not it.pop("held", None):
                raise ValueError("this item isn't waiting for an OK")
            it["upload"] = {**(it.get("upload") or {}), "ok_by": by, "ok_at": now_iso()}
            return dict(it)
        return self.write(mutate)

    def cancel_print(self, iid: str) -> dict:
        def mutate(data):
            it = next((i for i in data["items"] if i.get("id") == iid), None)
            if it is None:
                raise KeyError("no such item")
            if (it.get("print") or {}).get("state") not in ("requested", "claimed"):
                raise ValueError("too late to cancel: the bridge is already working on it")
            it["print"] = {**it["print"], "state": "cancelled", "at": now_iso()}
            return dict(it)
        return self.write(mutate)

    def claim(self, host: str | None = None) -> dict | None:
        """A bridge asks for work: the requested item, now 'claimed' by that
        bridge's host (re-checked inside the write, so two bridges never get the same item)."""
        it = next((i for i in self.items() if (i.get("print") or {}).get("state") == "requested"), None)
        if not it:
            return None
        iid = it["id"]

        def mutate(data):
            for i in data["items"]:
                if i.get("id") == iid and (i.get("print") or {}).get("state") == "requested":
                    i["print"] = {**i["print"], "state": "claimed", "at": now_iso(), "host": host}
                    return dict(i)
            return None
        return self.write(mutate)

    def expire_stale(self, alive) -> list[dict]:
        """Prints a bridge was working on when it stopped answering -> 'failed',
        so they don't block every later print. `alive(host)` -> bool."""
        def stale(i):
            pr = i.get("print") or {}
            return pr.get("state") in IN_FLIGHT[1:] and not alive(pr.get("host"))
        if not any(stale(i) for i in self.items()):
            return []

        def mutate(data):
            out = []
            for i in data["items"]:
                if stale(i):
                    who = i["print"].get("host") or "the computer"
                    i["print"] = {**i["print"], "state": "failed", "at": now_iso(),
                                  "message": f"The print bridge on {who} stopped answering while it worked on this. "
                                             "Check Bambu Studio there before pressing ▶ again."}
                    out.append(dict(i))
            return out
        return self.write(mutate)

    def report(self, iid: str, state: str, message: str = "", details: dict | None = None,
               host: str | None = None) -> dict:
        """A step of a print, from the bridge that claimed it (another bridge's
        report is refused; `host` None = the app itself)."""
        if state not in PRINT_STATES:
            raise ValueError("bad state")

        def mutate(data):
            it = next((i for i in data["items"] if i.get("id") == iid), None)
            if it is None:
                raise KeyError("no such item")
            pr = dict(it.get("print") or {})
            if host and pr.get("host") and pr["host"] != host:
                raise ValueError(f"the print bridge on {pr['host']} is working on this item")
            pr.update(state=state, at=now_iso(), message=str(message or "")[:1000])
            if details:
                pr["details"] = {**(pr.get("details") or {}), **{k: v for k, v in details.items() if k in (
                    "time", "grams", "printer", "warnings", "plate", "send_enabled")}}
            it["print"] = pr
            return dict(it)
        return self.write(mutate)

    # Called by the history recorder (every 15 s).
    def job_matched(self, start: str | None) -> bool:
        return any(i.get("status") == "printing" and i.get("started") == start for i in self.items())

    def job_active(self, title: str | None, start: str | None, design_id: int | None = None) -> dict | None:
        """A print is running: mark its queue item as printing (once per job).
        The item the bridge just sent wins; then the first queued item with the
        print's MakerWorld design (from its cloud task); then the first with the
        same name. Returns the item when it changed.
        One printer, one job: while an item is printing, a new start for the
        running job is that job's real start (the integration fills it in a
        minute after the recorder's first guess), so it re-dates that item and
        claims nothing else (2.13.3)."""
        items = self.items()
        printing = [i for i in items if i.get("status") == "printing"]
        if printing:
            if start and not any(i.get("started") == start for i in printing):
                pid = printing[0]["id"]

                def redate(data):
                    for it in data["items"]:
                        if it.get("id") == pid:
                            it["started"] = start
                            if title:
                                it["job_title"] = title
                self.write(redate)
                log.info("Queue: '%s' started at %s (the printer's own start time)", printing[0]["title"], start)
            return None
        hit = next((i for i in items if i.get("status") == "queued"
                    and (i.get("print") or {}).get("state") in ("sending", "sent")), None)
        if not hit and design_id:
            hit = next((i for i in items if i.get("status") == "queued" and i.get("design_id") == design_id), None)
        if not hit and title:
            t = norm(title)
            hit = next((i for i in items if i.get("status") == "queued" and norm(i["title"])
                        and (norm(i["title"]) in t or t in norm(i["title"]))), None)
        if not hit:
            return None
        hid = hit["id"]

        def mutate(data):
            for it in data["items"]:
                if it.get("id") == hid:
                    it.update(status="printing", started=start, job_title=title)
                    if (it.get("print") or {}).get("state") in ("sending", "sent"):
                        it["print"] = {**it["print"], "state": "started", "at": now_iso()}
                    return dict(it)
        out = self.write(mutate)
        log.info("Queue: '%s' started printing", hit["title"])
        return out

    def job_ended(self, result: str) -> list[dict]:
        if not any(i.get("status") == "printing" for i in self.items()):
            return []

        def mutate(data):
            ended = []
            for it in data["items"]:
                if it.get("status") == "printing":
                    it.update(status="done", ended=now_iso(), result=result)
                    ended.append(dict(it))
            return ended
        return self.write(mutate)

    def prune(self):
        cutoff = datetime.now(timezone.utc) - DONE_KEEP

        def old(it):
            try:
                return it.get("status") == "done" and datetime.fromisoformat(it.get("ended")) < cutoff
            except (TypeError, ValueError):
                return False
        if any(old(i) for i in self.items()):
            self.write(lambda data: data.update(items=[i for i in data["items"] if not old(i)]))

    def view(self) -> dict:
        items = [dict(i) for i in self.items()]
        return {
            "queued": [i for i in items if i.get("status") == "queued"],
            "printing": [i for i in items if i.get("status") == "printing"],
            "done": sorted([i for i in items if i.get("status") == "done"], key=lambda i: i.get("ended") or "",
                           reverse=True)[:10],
        }


# ---------------------------------------------------------------- events

class Events(JsonFile):
    """What happened to queue items, for the print bridge to relay to the
    Claude session named on the item."""
    KEEP = 200

    TABLES = ("events",)

    def __init__(self):
        super().__init__(DIR / "events.json", {"seq": 0, "events": []})

    def _read(self, cur):
        from db import to_iso
        cur.execute("SELECT seq, type, item, title, session, message, at FROM events ORDER BY seq")
        ev = [{"seq": r[0], "type": r[1], "item": r[2], "title": r[3], "session": r[4], "message": r[5],
               "at": to_iso(r[6])} for r in cur.fetchall()]
        return {"seq": ev[-1]["seq"] if ev else 0, "events": ev}

    def _persist(self, cur, data):
        from db import to_dt
        cur.execute("DELETE FROM events")
        cur.executemany("INSERT INTO events (seq, type, item, title, session, message, at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                        [(e["seq"], e.get("type") or "", e.get("item"), e.get("title"), e.get("session"),
                          e.get("message"), to_dt(e.get("at"))) for e in data["events"]])

    def clean(self, raw):
        if not isinstance(raw, dict):
            return {"seq": 0, "events": []}
        return {"seq": int(raw.get("seq") or 0), "events": [e for e in raw.get("events") or [] if isinstance(e, dict)]}

    def add(self, kind: str, item: dict | None, message: str = "") -> None:
        def mutate(data):
            data["seq"] += 1
            data["events"].append({"seq": data["seq"], "type": kind, "item": (item or {}).get("id"),
                                   "title": (item or {}).get("title"), "session": (item or {}).get("session"),
                                   "message": message[:1500], "at": now_iso()})
            data["events"] = data["events"][-self.KEEP:]
        self.write(mutate)

    def after(self, seq: int) -> dict:
        data = self.load()
        return {"seq": data["seq"], "events": [e for e in data["events"] if e.get("seq", 0) > seq]}


# ---------------------------------------------------------------- favourites

class Favourites(JsonFile):
    """favourites.json {"favourites": {"<history id>": "<ISO when starred>"}}"""

    TABLES = ("print_favourites",)

    def __init__(self):
        super().__init__(DIR / "favourites.json", {"favourites": {}})

    def _read(self, cur):
        cur.execute("SELECT print_id, starred_at FROM print_favourites")
        return {"favourites": {r[0]: r[1] for r in cur.fetchall()}}

    def _persist(self, cur, data):
        cur.execute("DELETE FROM print_favourites")
        cur.executemany("INSERT INTO print_favourites (print_id, starred_at) VALUES (%s, %s)",
                        list(data["favourites"].items()))

    def clean(self, raw):
        f = raw.get("favourites", {}) if isinstance(raw, dict) else {}
        if isinstance(f, list):
            f = {k: None for k in f}
        return {"favourites": {k: v for k, v in f.items() if isinstance(k, str) and HIST_ID.match(k)}}

    def has(self, *ids) -> bool:
        f = self.load()["favourites"]
        return any(i and i in f for i in ids)

    def set(self, ids: list[str], on: bool):
        """ids: the entry's id and local id; starring uses the first, unstarring clears all."""
        def mutate(data):
            if on:
                data["favourites"][ids[0]] = now_iso()
            else:
                for i in ids:
                    if i:
                        data["favourites"].pop(i, None)
        self.write(mutate)


# ---------------------------------------------------------------- projects

MAX_PROJECT = 80


def project_key(name: str) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip().casefold()


class Projects(JsonFile):
    """Projects (2.4): plates that belong together ("Gridfinity drawer").
    {"projects": {"P1": {"name", "starred", "created", "by"}}, "prints": {"<print id>": "P1" | ""}}
    A queue item names its project (item["project"] = "P1"); its prints are
    linked when it printed (History._link_projects), or by hand from the
    comment box. "" = taken out of its project by hand, so the automatic link
    leaves that print alone. Names are shown to everyone (viewers too), unlike a
    queue item's Claude session. A project nothing points to any more (no
    print, no queue item) is removed (drop_unused)."""

    TABLES = ("projects", "print_projects")

    def __init__(self):
        super().__init__(DIR / "projects.json", {"projects": {}, "prints": {}})

    def _read(self, cur):
        cur.execute("SELECT id, name, starred_at, created_at, created_by FROM projects")
        projects = {r[0]: {k: v for k, v in zip(("name", "starred", "created", "by"), r[1:]) if v is not None}
                    for r in cur.fetchall()}
        cur.execute("SELECT print_id, project_id FROM print_projects")
        return {"projects": projects, "prints": {r[0]: r[1] for r in cur.fetchall()}}

    def _persist(self, cur, data):
        by = data.pop("_by", None) or {}
        cur.execute("DELETE FROM projects")
        cur.executemany("INSERT INTO projects (id, name, starred_at, created_at, created_by) VALUES (%s, %s, %s, %s, %s)",
                        [(k, p["name"], p.get("starred"), p.get("created"), p.get("by")) for k, p in data["projects"].items()])
        # print_projects keeps who linked a print and when: only the rows that changed are written.
        cur.execute("SELECT print_id, project_id FROM print_projects")
        old = {r[0]: r[1] for r in cur.fetchall()}
        for pid in set(old) - set(data["prints"]):
            cur.execute("DELETE FROM print_projects WHERE print_id=%s", (pid,))
        for pid, proj in data["prints"].items():
            if old.get(pid) != proj:
                cur.execute("REPLACE INTO print_projects (print_id, project_id, by_who, at) VALUES (%s, %s, %s, %s)",
                            (pid, proj, by.get(pid), now_iso()))

    def clean(self, raw):
        return raw if isinstance(raw, dict) else {"projects": {}, "prints": {}}

    def projects(self) -> dict:
        return self.load()["projects"]

    def of(self, *ids) -> str | None:
        """The project of a print (its id and local id), None when it has none."""
        prints = self.load()["prints"]
        return next((prints[i] for i in ids if i and prints.get(i)), None)

    def known(self, *ids) -> bool:
        """Has the print a project, or was it taken out of one by hand?"""
        prints = self.load()["prints"]
        return any(i and i in prints for i in ids)

    def find(self, name: str) -> str | None:
        key = project_key(name)
        return next((k for k, p in self.projects().items() if project_key(p["name"]) == key), None) if key else None

    @staticmethod
    def _new_id(projects: dict) -> str:
        n = max((int(k[1:]) for k in projects if re.match(r"^P\d+$", k)), default=0) + 1
        return f"P{n}"

    @staticmethod
    def _clean_name(name) -> str:
        name = re.sub(r"\s+", " ", str(name or "")).strip()[:MAX_PROJECT]
        if not name:
            raise ValueError("project name required")
        return name

    def ensure(self, name: str, by: str = "page") -> str:
        """The id of the project with this name (any case); a new project when there is none."""
        name = self._clean_name(name)

        def mutate(data):
            hit = next((k for k, p in data["projects"].items() if project_key(p["name"]) == project_key(name)), None)
            if hit:
                return hit
            pid = self._new_id(data["projects"])
            data["projects"][pid] = {"name": name, "created": now_iso(), "by": by[:60]}
            return pid
        return self.find(name) or self.write(mutate)

    def assign(self, ids: list[str], project: str | None, by: str = "page") -> None:
        """Put a print (its id and local id) in a project (an id), or take it out (None)."""
        ids = [i for i in ids if i]
        if not ids:
            raise ValueError("print id required")
        if project and project not in self.projects():
            raise KeyError("no such project")

        def mutate(data):
            data["prints"][ids[0]] = project or ""
            for i in ids[1:]:
                data["prints"].pop(i, None)     # one row per print, under its main id
            data["_by"] = {ids[0]: by[:60]}
        self.write(mutate)

    def link(self, found: dict[str, str]) -> int:
        """Automatic links {print id: project id} for prints that have no row yet."""
        todo = {k: v for k, v in found.items() if not self.known(k) and v in self.projects()}
        if not todo:
            return 0

        def mutate(data):
            data["prints"].update(todo)
            data["_by"] = {k: "queue" for k in todo}
        self.write(mutate)
        return len(todo)

    def star(self, pid: str, on: bool) -> None:
        if pid not in self.projects():
            raise KeyError("no such project")

        def mutate(data):
            if on:
                data["projects"][pid]["starred"] = now_iso()
            else:
                data["projects"][pid].pop("starred", None)
        self.write(mutate)

    def rename(self, pid: str, name: str) -> None:
        name = self._clean_name(name)
        if pid not in self.projects():
            raise KeyError("no such project")
        other = self.find(name)
        if other and other != pid:
            raise ValueError(f"there is already a project called '{self.projects()[other]['name']}'")

        def mutate(data):
            data["projects"][pid]["name"] = name
        self.write(mutate)

    def drop_unused(self, queue_items: list[dict]) -> list[str]:
        """Remove projects that no print and no queue item points to."""
        used = ({v for v in self.load()["prints"].values() if v}
                | {i.get("project") for i in queue_items if i.get("project")})
        gone = [k for k in self.projects() if k not in used]
        if gone:
            def mutate(data):
                for k in gone:
                    data["projects"].pop(k, None)
            self.write(mutate)
        return gone

    def view(self) -> dict:
        """{id: {name, starred?}} for the page."""
        return {k: {"name": p["name"], **({"starred": True} if p.get("starred") else {})}
                for k, p in self.projects().items()}


# ---------------------------------------------------------------- spools

SPOOL_STATES = ("on_order", "sealed", "open", "empty")
AMS_JUMP = 10         # % the AMS remain may rise (same tag, no spool change) before it is logged as a jump


class Spools(JsonFile):
    """spools.json: every physical roll of filament and where it was when.

    {"spools": [{"id": "S1", "product": "<price table product name>", "kg": 1,
                 "shop", "bought", "state": "on_order"|"sealed"|"open"|"empty",
                 "rfid": "<AMS tray_uuid>"|null, "note",
                 "opened", "emptied", "ams_remain", "ams_seen"}],
     "loads":   [{"spool": "S1", "slot": "A1", "from": "<ISO>", "to": "<ISO>"|null,
                  "by": "rfid"|"guess"|"claude"|...}],
     "slots":   {"A1": {"sig": "...", "rfid": bool, "since": "<ISO>"}},   (app: last seen tray)
     "pending": {"A3": {"since", "filament_id", "color", "type", "product", "guesses"}},
     "checks":  [{"id": 7, "kind": "load"|"pending"|"removed", "slot", "spool", "by", "at",
                  "done": "<ISO>"|null, "answer", "who", "push": null|"sent"|"cleared", ...}]}

    A print's grams go to the spool whose load covers the print's slot at its
    start, so a load written later with an earlier "from" re-attributes the
    prints in between. Loaded = an open load (to null). The app watches the
    AMS: a known RFID spool is followed automatically; an unknown RFID spool
    is bound to an unbound spool of that product (sealed ones are identical);
    a spool without RFID whose tray settings changed to another product closes
    the old load and is guessed when only one spool fits, otherwise it waits
    in "pending" until someone says which spool it is.

    Swap checks (2.3): whatever the app did on its own is asked back to a
    person (page, phone push, pshare): a new RFID tag bound to a spool or a
    guess ("load": confirm, or name the spool whose label it is), a "which
    spool?" ("pending") and a spool taken out ("removed": storage or used up).
    A check answers itself when the situation is gone (the spool came back,
    someone loaded the slot through pshare, ...): see _settle.
    """

    TABLES = ("spools", "spool_loads", "ams_slots", "spool_pending", "spool_checks")
    CHECK_KEEP = 100      # answered checks kept (open ones always are)
    COLS = ("id", "product", "kg", "shop", "bought", "state", "rfid", "note", "opened", "emptied",
            "ams_remain", "ams_seen")

    def __init__(self):
        super().__init__(DIR / "spools.json", {"spools": [], "loads": [], "slots": {}, "pending": {}, "checks": []})

    def _read(self, cur):
        from db import to_iso
        cur.execute(f"SELECT {', '.join(self.COLS)}, extra FROM spools ORDER BY pos")
        spools = []
        for r in cur.fetchall():
            sp = dict(zip(self.COLS, r[:-1]))
            sp.update(_unj(r[-1], {}))
            spools.append({k: v for k, v in sp.items() if v is not None or k in ("rfid",)})
        cur.execute("SELECT spool_id, slot, from_at, to_at, loaded_by FROM spool_loads ORDER BY id")
        loads = [{"spool": r[0], "slot": r[1], "from": to_iso(r[2]), "to": to_iso(r[3]), "by": r[4]} for r in cur.fetchall()]
        cur.execute("SELECT slot, sig, rfid, since FROM ams_slots")
        slots = {r[0]: {"sig": r[1], "rfid": bool(r[2]), "since": r[3]} for r in cur.fetchall()}
        cur.execute("SELECT slot, data FROM spool_pending")
        pending = {r[0]: _unj(r[1], {}) for r in cur.fetchall()}
        cur.execute("SELECT id, kind, slot, spool_id, at, done, data FROM spool_checks ORDER BY id")
        checks = [{**_unj(r[6], {}), "id": r[0], "kind": r[1], "slot": r[2], "spool": r[3], "at": r[4], "done": r[5]}
                  for r in cur.fetchall()]
        return {"spools": spools, "loads": loads, "slots": slots, "pending": pending, "checks": checks}

    def _persist(self, cur, data):
        from db import to_dt
        for t in self.TABLES:
            cur.execute(f"DELETE FROM {t}")
        rows = []
        for pos, sp in enumerate(data["spools"]):
            extra = {k: v for k, v in sp.items() if k not in self.COLS}
            rows.append((pos, *(sp.get(c) for c in self.COLS), _j(extra)))
        cur.executemany(f"INSERT INTO spools (pos, {', '.join(self.COLS)}, extra) VALUES "
                        f"({', '.join(['%s'] * (len(self.COLS) + 2))})", rows)
        cur.executemany("INSERT INTO spool_loads (id, spool_id, slot, from_at, to_at, loaded_by) VALUES (%s, %s, %s, %s, %s, %s)",
                        [(n + 1, x["spool"], x["slot"], to_dt(x.get("from")) or to_dt("2000-01-01T00:00:00+00:00"),
                          to_dt(x.get("to")), x.get("by")) for n, x in enumerate(data["loads"])])
        cur.executemany("INSERT INTO ams_slots (slot, sig, rfid, since) VALUES (%s, %s, %s, %s)",
                        [(k, v.get("sig"), 1 if v.get("rfid") else 0, v.get("since")) for k, v in data["slots"].items()])
        cur.executemany("INSERT INTO spool_pending (slot, data) VALUES (%s, %s)",
                        [(k, json.dumps(v, ensure_ascii=False)) for k, v in data["pending"].items()])
        core = ("id", "kind", "slot", "spool", "at", "done")
        cur.executemany("INSERT INTO spool_checks (id, kind, slot, spool_id, at, done, data) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                        [(c["id"], c["kind"], c["slot"], c.get("spool"), c["at"], c.get("done"),
                          json.dumps({k: v for k, v in c.items() if k not in core}, ensure_ascii=False))
                         for c in data["checks"]])

    def clean(self, raw):
        raw = raw if isinstance(raw, dict) else {}
        spools = [dict(s) for s in raw.get("spools") or [] if isinstance(s, dict) and s.get("id")]
        for s in spools:
            s["id"] = str(s["id"])
            if s.get("state") not in SPOOL_STATES:
                s["state"] = "sealed"
            try:
                s["kg"] = float(s.get("kg") or 1)
            except (TypeError, ValueError):
                s["kg"] = 1.0
        loads = [dict(x) for x in raw.get("loads") or [] if isinstance(x, dict) and x.get("spool") and x.get("slot")]
        return {"spools": spools, "loads": loads,
                "slots": raw.get("slots") if isinstance(raw.get("slots"), dict) else {},
                "pending": raw.get("pending") if isinstance(raw.get("pending"), dict) else {},
                "checks": [dict(c) for c in raw.get("checks") or [] if isinstance(c, dict) and c.get("id")]}

    def spools(self) -> list[dict]:
        return self.load()["spools"]

    def checks(self, open_only: bool = False) -> list[dict]:
        return [c for c in self.load()["checks"] if not (open_only and c.get("done"))]

    def mark_push(self, ids, value: str) -> None:
        """Phone push state of checks: "sent" once notified, "cleared" once removed from the phone."""
        ids = set(ids)
        if ids:
            self.write(lambda d: [c.update(push=value) for c in d["checks"] if c["id"] in ids])

    def loads(self) -> list[dict]:
        return self.load()["loads"]

    def pending(self) -> dict:
        return self.load()["pending"]

    def spool_at(self, slot: str, when: str | None) -> str | None:
        """Spool id loaded in slot at ISO time `when` (now when None)."""
        t = _ts(when) if when else time.time()
        for x in self.loads():
            if x["slot"] == slot and _ts(x.get("from")) <= t and (not x.get("to") or t < _ts(x["to"])):
                return x["spool"]
        return None

    def loaded(self) -> dict[str, dict]:
        """slot -> open load"""
        return {x["slot"]: x for x in self.loads() if not x.get("to")}

    SLOTS = ("A1", "A2", "A3", "A4", "Ext")
    EDITABLE = {"product": 120, "shop": 80, "bought": 20, "rfid": 64, "note": 255, "opened": 20, "emptied": 20}

    def op(self, body: dict, by: str = "claude") -> dict:
        """Changes made by people (through Claude / the API):
          load    {spool, slot, from?}   spool went into slot (from: ISO; default the
                                         pending change's time for that slot, else now)
          unload  {slot | spool, at?}    taken out (stays "open" = in storage)
          empty   {spool, at?}           used up
          open    {spool, at?}           a sealed (or on order) spool was opened (also done by
                                         a load, its first print, or grams left below full)
          set     {spool, product?, kg?, shop?, bought?, state?, rfid?, note?, opened?, emptied?}
                  (grams left: History.set_spool_left, a correction in the ledger)
          add     {product, kg?, shop?, bought?, state?, note?}  -> new id
          dismiss {slot}                 forget a pending "which spool?"
          answer  {check, answer}        a swap check: "ok" (load: the label matches;
                                         removed: in storage), "<spool id>" (load: the label
                                         says this one, its RFID tag moves to it; pending:
                                         this one), "storage" / "empty" (removed), "dismiss"
        Returns {"ok", "spool"?, "check"?, "lines"}."""
        op = body.get("op")
        lines: list[str] = []
        out: dict = {}

        def when(key):
            v = body.get(key)
            if not v:
                return None
            try:
                dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            except ValueError:
                raise ValueError(f"{key} must be an ISO time")
            if dt.tzinfo is None:
                raise ValueError(f"{key} needs a time zone (e.g. +02:00 or Z)")
            return dt.astimezone(timezone.utc).isoformat(timespec="seconds")

        def mutate(data):
            by_id = {x["id"]: x for x in data["spools"]}

            def spool(key="spool"):
                sid = str(body.get(key) or "").strip().upper()
                if sid not in by_id:
                    raise KeyError(f"no spool {sid or '?'}")
                return by_id[sid]

            def close_where(pred, at, why):
                for x in data["loads"]:
                    if not x.get("to") and pred(x):
                        if _ts(at) < _ts(x["from"]):
                            raise ValueError(f"{x['spool']} went into {x['slot']} at {x['from']}, after {at}")
                        x["to"] = at
                        lines.append(f"{x['spool']} left {x['slot']} at {at} ({why})")

            def do_load(sp, slot, at, settle_slot=True):
                if sp["state"] == "empty":
                    raise ValueError(f"{sp['id']} is marked empty")
                close_where(lambda x: x["slot"] == slot or x["spool"] == sp["id"], at, f"{sp['id']} loaded")
                # A later load of this slot already recorded? Then this one ends there.
                nxt = sorted((x["from"] for x in data["loads"] if x["slot"] == slot and _ts(x["from"]) > _ts(at)), key=_ts)
                data["loads"].append({"spool": sp["id"], "slot": slot, "from": at, "to": nxt[0] if nxt else None, "by": by})
                if sp["state"] in ("on_order", "sealed"):
                    sp["state"] = "open"
                if not sp.get("opened"):
                    sp["opened"] = at[:10]
                data["pending"].pop(slot, None)
                lines.append(f"{sp['id']} ({sp.get('product')}) in {slot} from {at}")
                out["spool"] = sp["id"]
                # A person said what is in this slot: its open questions are answered.
                for c in data["checks"] if settle_slot else ():
                    if not c.get("done") and c["slot"] == slot and c["kind"] in ("load", "pending"):
                        c.update(done=now_iso(), answer=sp["id"], who=by)

            def give_tag(sp, c):
                """The RFID tag of check c belongs to spool sp (its label says so)."""
                if not c.get("tag"):
                    return
                if sp.get("rfid") and sp["rfid"] != c["tag"]:
                    raise ValueError(f"{sp['id']} already has another RFID tag")
                for x in data["spools"]:
                    if x is not sp and x.get("rfid") == c["tag"]:
                        x["rfid"] = None
                if not sp.get("rfid") and sp["state"] in ("on_order", "sealed") and c.get("tag_kg"):
                    sp["kg"] = c["tag_kg"]          # a new spool: start from its tag's net weight
                sp["rfid"] = c["tag"]

            if op == "load":
                sp = spool()
                slot = str(body.get("slot") or "").strip().upper().replace("EXT", "Ext")
                if slot not in self.SLOTS:
                    raise ValueError(f"slot must be one of {', '.join(self.SLOTS)}")
                pend = data["pending"].get(slot) or {}
                do_load(sp, slot, when("from") or pend.get("since") or now_iso())
            elif op == "answer":
                try:
                    cid = int(str(body.get("check") or "").lstrip("cC"))
                except ValueError:
                    raise KeyError("no such check")
                c = next((x for x in data["checks"] if x["id"] == cid), None)
                if c is None:
                    raise KeyError(f"no check c{cid}")
                if c.get("done"):
                    raise ValueError(f"c{cid} was already answered ({c.get('answer')}, {c.get('who')})")
                ans = str(body.get("answer") or "").strip()
                low = ans.lower()
                if low == "dismiss":
                    lines.append(f"c{cid} dismissed")
                elif c["kind"] == "removed":
                    sp = by_id.get(c.get("spool"))
                    if low in ("ok", "storage", "yes"):
                        low = "storage"
                        lines.append(f"{c['spool']} is in storage")
                    elif low == "empty":
                        if sp is None:
                            raise KeyError(f"no spool {c.get('spool')}")
                        sp["state"], sp["emptied"] = "empty", c["at"][:10]
                        lines.append(f"{sp['id']} used up")
                    else:
                        raise ValueError("answer storage, empty or dismiss")
                elif c["kind"] == "load":
                    wrong = by_id.get(c.get("spool"))
                    sp = wrong if low in ("ok", "yes") else by_id.get(ans.upper())
                    if sp is None:
                        raise KeyError(f"no spool {ans or '?'}")
                    if sp is wrong:
                        low = "ok"
                        lines.append(f"{sp['id']} in {c['slot']} confirmed")
                    else:
                        if sp["state"] == "empty":
                            raise ValueError(f"{sp['id']} is marked empty")
                        if c.get("tag") and sp.get("rfid") and sp["rfid"] != c["tag"]:
                            raise ValueError(f"{sp['id']} already has another RFID tag")
                        ld = next((x for x in data["loads"] if x["spool"] == c.get("spool") and x["slot"] == c["slot"]
                                   and x["from"] == c["at"]), None)
                        if ld is None:
                            raise ValueError(f"the load of {c.get('spool')} in {c['slot']} changed since; use spool load")
                        data["loads"].remove(ld)          # it never was in the slot
                        if wrong is not None:
                            for k, v in (c.get("prev") or {}).items():
                                if v is None:
                                    wrong.pop(k, None) if k != "rfid" else wrong.update(rfid=None)
                                else:
                                    wrong[k] = v
                        give_tag(sp, c)
                        do_load(sp, c["slot"], c["at"], settle_slot=False)
                        lines.append(f"{c['slot']}: {sp['id']}, not {c.get('spool')}")
                        low = sp["id"]
                else:                                     # pending: which spool?
                    sp = by_id.get(ans.upper())
                    if sp is None:
                        raise KeyError(f"no spool {ans or '?'}")
                    give_tag(sp, c)
                    pend = data["pending"].get(c["slot"]) or {}
                    do_load(sp, c["slot"], pend.get("since") or c["at"], settle_slot=False)
                    low = sp["id"]
                c.update(done=now_iso(), answer=low, who=by)
                out["check"] = cid
            elif op == "unload":
                at = when("at") or now_iso()
                if body.get("spool"):
                    sp = spool()
                    close_where(lambda x: x["spool"] == sp["id"], at, "taken out")
                else:
                    slot = str(body.get("slot") or "").strip().upper().replace("EXT", "Ext")
                    close_where(lambda x: x["slot"] == slot, at, "taken out")
                    data["pending"].pop(slot, None)
            elif op == "empty":
                sp = spool()
                at = when("at") or now_iso()
                close_where(lambda x: x["spool"] == sp["id"], at, "used up")
                sp["state"], sp["emptied"] = "empty", at[:10]
                lines.append(f"{sp['id']} used up")
            elif op == "open":
                sp = spool()
                if sp["state"] == "empty":
                    raise ValueError(f"{sp['id']} is marked empty")
                at = when("at") or now_iso()
                if sp["state"] in ("on_order", "sealed"):
                    lines.append(f"{sp['id']} opened ({sp['state'].replace('_', ' ')} until {at[:10]})")
                    sp["state"] = "open"
                if not sp.get("opened"):
                    sp["opened"] = at[:10]
                out["spool"] = sp["id"]
            elif op == "set":
                sp = spool()
                for k, limit in self.EDITABLE.items():
                    if k in body:
                        v = str(body[k] or "").strip()[:limit] or None
                        if k == "rfid" and v:
                            v = v.upper()
                            if any(x.get("rfid") == v and x is not sp for x in data["spools"]):
                                raise ValueError("another spool has that RFID tag")
                        sp[k] = v
                if "kg" in body:
                    try:
                        sp["kg"] = float(body["kg"]) if body["kg"] not in (None, "") else 1.0
                    except (TypeError, ValueError):
                        raise ValueError("kg must be a number")
                    if not 0 < sp["kg"] <= 10:
                        raise ValueError("kg must be between 0 and 10")
                if "state" in body:
                    if body["state"] not in SPOOL_STATES:
                        raise ValueError(f"state must be one of {', '.join(SPOOL_STATES)}")
                    sp["state"] = body["state"]
                lines.append(f"{sp['id']} updated")
                out["spool"] = sp["id"]
            elif op == "add":
                product = str(body.get("product") or "").strip()[:120]
                if not product:
                    raise ValueError("product required (the price table's brand + name)")
                n = max([int(x["id"][1:]) for x in data["spools"] if re.fullmatch(r"S\d+", x["id"])] or [0]) + 1
                state = body.get("state") or "sealed"
                if state not in SPOOL_STATES:
                    raise ValueError(f"state must be one of {', '.join(SPOOL_STATES)}")
                sp = {"id": f"S{n}", "product": product, "kg": float(body.get("kg") or 1), "state": state, "rfid": None}
                for k in ("shop", "bought", "note"):
                    if body.get(k):
                        sp[k] = str(body[k]).strip()[:self.EDITABLE[k]]
                data["spools"].append(sp)
                lines.append(f"added {sp['id']} ({product}, {state})")
                out["spool"] = sp["id"]
            elif op == "dismiss":
                slot = str(body.get("slot") or "").strip().upper().replace("EXT", "Ext")
                if not data["pending"].pop(slot, None):
                    raise KeyError(f"nothing pending for {slot}")
                lines.append(f"pending {slot} dismissed")
            else:
                raise ValueError("op must be load, unload, empty, open, set, add, dismiss or answer")
            _settle(data, now_iso(), self.CHECK_KEEP)
        self.write(mutate)
        for line in lines:
            log.info("Spools (%s): %s", by, line)
        return {"ok": True, **out, "lines": lines}

    def observe(self, trays: list[dict], product_of) -> list[str]:
        """trays: [{slot, empty, uuid, filament_id, color, type, remain, tray_weight}] for
        every slot. product_of(tray) -> product name or None. Returns log
        lines; writes only when something changed."""
        data = self.load()
        if not data["spools"]:
            return []
        if not _plan(json.loads(json.dumps(data)), trays, product_of)["changed"]:
            return []
        lines: list[str] = []
        self.write(lambda d: lines.extend(_plan(d, trays, product_of)["lines"]))
        return lines


def _ts(value) -> float:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _plan(data: dict, trays: list[dict], product_of) -> dict:
    """Applies to `data` the changes the AMS state implies (call it on a copy
    to only ask whether anything would change)."""
    now = now_iso()
    lines: list[str] = []
    changed = False
    by_id = {s["id"]: s for s in data["spools"]}
    loaded = {x["slot"]: x for x in data["loads"] if not x.get("to")}
    in_use = {x["spool"] for x in loaded.values()}

    checks = data.setdefault("checks", [])

    def add_check(kind, slot, spool=None, by=None, **extra):
        n = max([c["id"] for c in checks] or [0]) + 1
        checks.append({"id": n, "kind": kind, "slot": slot, "spool": spool, "by": by, "at": now,
                       "done": None, "answer": None, "who": None, "push": None, **extra})

    def close(slot, why):
        x = loaded.pop(slot, None)
        if x:
            x["to"] = now
            in_use.discard(x["spool"])
            lines.append(f"{x['spool']} left {slot} ({why})")
            if not why.startswith("moved"):
                add_check("removed", slot, x["spool"], why)       # storage or used up?

    def open_(spool, slot, by):
        sp = by_id[spool]
        for s2, x in list(loaded.items()):      # an RFID spool moved to another slot
            if x["spool"] == spool:
                close(s2, f"moved to {slot}")
        x = {"spool": spool, "slot": slot, "from": now, "to": None, "by": by}
        data["loads"].append(x)
        loaded[slot] = x
        in_use.add(spool)
        if sp["state"] in ("on_order", "sealed"):
            sp["state"] = "open"
            sp.setdefault("opened", now[:10])
        lines.append(f"{spool} ({sp.get('product')}) loaded in {slot} ({by})")

    def candidates(product, material, rfid):
        """Free spools that could be this one: open ones first, then sealed,
        then still on order (it may have arrived unannounced)."""
        free = [s for s in data["spools"] if s["id"] not in in_use and s["state"] != "empty"
                and not s.get("rfid")]     # a spool with a known tag would show it
        if product:
            hit = [s for s in free if s.get("product") == product]
        else:
            hit = [s for s in free if material and f" {material.upper()} " in f" {str(s.get('product') or '').upper()} "]
        rank = {"open": 0, "sealed": 1, "on_order": 2}
        return sorted(hit, key=lambda s: (rank.get(s["state"], 3), s["id"]))

    def interchangeable(c):
        """True when the first candidate is as good as any: one candidate, or
        only sealed / on-order spools of one product (they are identical)."""
        return len(c) == 1 or (c and all(x["state"] in ("sealed", "on_order") and x.get("product") == c[0].get("product")
                                         for x in c))

    def wait(slot, t, product, c, why):
        data["pending"][slot] = {"since": now, "product": product, "filament_id": t.get("filament_id"),
                                 "color": t.get("color"), "type": t.get("type"), "rfid": t.get("uuid"),
                                 "guesses": [x["id"] for x in c][:8]}
        add_check("pending", slot, None, "rfid" if t.get("uuid") else "settings", tag=t.get("uuid"),
                  tag_kg=t["tray_weight"] / 1000 if t.get("tray_weight") else None, product=product,
                  type=t.get("type"), color=t.get("color"), guesses=[x["id"] for x in c][:8])
        lines.append(f"{slot}: {why} ({product or t.get('type') or '?'}), which spool? guesses {[x['id'] for x in c][:8]}")

    for t in trays:
        slot = t["slot"]
        cur = loaded.get(slot)
        cur_sp = by_id.get(cur["spool"]) if cur else None
        seen = data["slots"].get(slot) or {}
        if t.get("empty"):
            if cur or slot in data["pending"] or seen.get("sig") != "empty":
                changed = True
                close(slot, "tray empty")
                data["pending"].pop(slot, None)
                data["slots"][slot] = {"sig": "empty", "rfid": False, "since": now}
            continue
        uuid = t.get("uuid")
        sig = uuid or f"{t.get('filament_id') or ''}|{t.get('color') or ''}|{t.get('type') or ''}"
        product = product_of(t)

        if uuid:
            sp = next((s for s in data["spools"] if s.get("rfid") == uuid), None)
            if sp is None and seen.get("sig") == sig and slot in data["pending"]:
                continue                                          # still waiting for an answer
            if sp is None:
                if cur_sp and not cur_sp.get("rfid") and cur_sp.get("product") == product:
                    sp = cur_sp                                   # the spool we had here: learn its tag
                else:
                    c = candidates(product, t.get("type"), True) if product else []
                    if interchangeable(c):
                        sp = c[0]
                    else:
                        changed = True
                        close(slot, "unknown RFID spool")
                        wait(slot, t, product, c, "unknown RFID spool")
                        data["slots"][slot] = {"sig": sig, "rfid": True, "since": now}
                        continue
            remain = t.get("remain")
            old = sp.get("ams_remain")
            if (remain is not None and old is not None and sp.get("rfid") == uuid and cur and cur["spool"] == sp["id"]
                    and remain >= old + AMS_JUMP):
                # The AMS re-read the tag (restart, reseated cable) and reset its
                # estimate. Only a hint: the ledger (History.spool_rows) is kept.
                lines.append(f"{sp['id']}: AMS remain went up {old:g}% -> {remain:g}% without a spool change: ignored")
            if (sp.get("rfid") != uuid or not cur or cur["spool"] != sp["id"] or slot in data["pending"]
                    or (remain is not None and sp.get("ams_remain") != remain) or seen.get("sig") != sig):
                changed = True
                new_tag = not sp.get("rfid")
                prev = {k: sp.get(k) for k in ("state", "kg", "opened", "rfid")}
                if not sp.get("rfid") and sp["state"] in ("on_order", "sealed") and t.get("tray_weight"):
                    sp["kg"] = t["tray_weight"] / 1000        # a new spool: start from its tag's net weight
                sp["rfid"] = uuid
                if not cur or cur["spool"] != sp["id"]:
                    close(slot, "another spool")
                    open_(sp["id"], slot, "rfid")
                    if new_tag:     # the app picked which spool this tag is: does the label agree?
                        add_check("load", slot, sp["id"], "rfid", prev=prev, tag=uuid,
                                  tag_kg=t["tray_weight"] / 1000 if t.get("tray_weight") else None)
                if remain is not None:
                    sp["ams_remain"], sp["ams_seen"] = remain, now
                data["pending"].pop(slot, None)
                data["slots"][slot] = {"sig": sig, "rfid": True, "since": now}
            continue

        # No RFID: only the tray settings (filament, colour) tell a change.
        if seen.get("sig") == sig:
            continue
        changed = True
        if not seen and cur:
            data["slots"][slot] = {"sig": sig, "rfid": False, "since": now}       # first look
            continue
        if (cur_sp and not cur_sp.get("rfid") and not seen.get("rfid") and seen.get("sig") != "empty"
                and product is not None and cur_sp.get("product") == product):
            # Same product (e.g. the tray colour re-set in the AMS): same spool.
            data["slots"][slot] = {"sig": sig, "rfid": False, "since": now}
            lines.append(f"{slot} tray settings changed, same product: kept {cur_sp['id']}")
            continue
        close(slot, "tray settings changed")
        c = candidates(product, t.get("type"), False)
        if product and interchangeable(c):
            prev = {k: c[0].get(k) for k in ("state", "kg", "opened")}
            open_(c[0]["id"], slot, "guess")
            add_check("load", slot, c[0]["id"], "guess", prev=prev)
            data["pending"].pop(slot, None)
        else:
            wait(slot, t, product, c, "new spool without RFID")
        data["slots"][slot] = {"sig": sig, "rfid": False, "since": now}
    if _settle(data, now, Spools.CHECK_KEEP):
        changed = True
    return {"changed": changed, "lines": lines}


def _settle(data: dict, now: str, keep: int) -> bool:
    """Answers the open swap checks whose situation is gone, and drops the
    oldest answered ones past `keep`. Returns True when it changed anything."""
    checks = data.setdefault("checks", [])
    loaded = {x["slot"]: x["spool"] for x in data["loads"] if not x.get("to")}
    states = {s["id"]: s.get("state") for s in data["spools"]}
    changed = False
    for c in checks:
        if c.get("done"):
            continue
        why = None
        if c["kind"] == "load" and loaded.get(c["slot"]) != c.get("spool"):
            why = "spool left the slot"
        elif c["kind"] == "pending" and (data["pending"].get(c["slot"]) or {}).get("since") != c["at"]:
            why = "slot answered or changed"
        elif c["kind"] == "removed" and c.get("spool") in loaded.values():
            why = "spool back in the AMS"
        elif c["kind"] == "removed" and states.get(c.get("spool")) in ("empty", None):
            why = "spool marked empty"
        if why:
            c.update(done=now, answer="auto", who=why)
            changed = True
    done = [c for c in checks if c.get("done")]
    if len(done) > keep:
        drop = {c["id"] for c in sorted(done, key=lambda c: c["id"])[:len(done) - keep]}
        data["checks"] = [c for c in checks if c["id"] not in drop]
        changed = True
    return changed


# ---------------------------------------------------------------- spool ledger (2.1)

class Ledger(JsonFile):
    """Corrections to spools' grams left and per-print gram overrides.

    {"corrections": [{"id", "spool", "at": "<ISO>", "delta_g", "set_to_g", "by", "note"}],
     "grams":       {"<history id>": {"grams", "at", "by", "note"}}}

    A spool's grams left (History.spool_rows) = start weight (kg) - grams the
    history charges to it + the corrections' delta_g. The AMS % is only a hint.
    """

    TABLES = ("spool_corrections", "print_grams")

    def __init__(self):
        super().__init__(DIR / "ledger.json", {"corrections": [], "grams": {}})   # never a file: MariaDB only

    def _read(self, cur):
        from db import to_iso
        cur.execute("SELECT id, spool_id, at, delta_g, set_to_g, by_who, note FROM spool_corrections ORDER BY id")
        corr = [{"id": r[0], "spool": r[1], "at": to_iso(r[2]), "delta_g": r[3], "set_to_g": r[4], "by": r[5], "note": r[6]}
                for r in cur.fetchall()]
        cur.execute("SELECT print_id, grams, at, by_who, note FROM print_grams")
        grams = {r[0]: {"grams": r[1], "at": to_iso(r[2]), "by": r[3], "note": r[4]} for r in cur.fetchall()}
        return {"corrections": corr, "grams": grams}

    def _persist(self, cur, data):
        from db import to_dt
        for t in self.TABLES:
            cur.execute(f"DELETE FROM {t}")
        cur.executemany("INSERT INTO spool_corrections (id, spool_id, at, delta_g, set_to_g, by_who, note) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                        [(c["id"], c["spool"], to_dt(c["at"]), c["delta_g"], c.get("set_to_g"), c.get("by"), c.get("note"))
                         for c in data["corrections"]])
        cur.executemany("INSERT INTO print_grams (print_id, grams, at, by_who, note) VALUES (%s, %s, %s, %s, %s)",
                        [(k, v["grams"], to_dt(v.get("at")), v.get("by"), v.get("note")) for k, v in data["grams"].items()])

    def corrections(self, spool_id: str) -> list[dict]:
        return [c for c in self.load()["corrections"] if c["spool"] == spool_id]

    def correct(self, spool_id: str, delta_g: float, set_to_g: float | None, by: str, note: str | None = None) -> dict:
        def mutate(data):
            c = {"id": max([x["id"] for x in data["corrections"]] or [0]) + 1, "spool": spool_id, "at": now_iso(),
                 "delta_g": round(float(delta_g), 2), "set_to_g": None if set_to_g is None else round(float(set_to_g), 2),
                 "by": (by or "")[:60] or None, "note": (note or "").strip()[:255] or None}
            data["corrections"].append(c)
            return c
        return self.write(mutate)

    def grams_of(self, *ids) -> dict | None:
        g = self.load()["grams"]
        return next((g[i] for i in ids if i and i in g), None)

    def set_grams(self, print_id: str, grams: float | None, by: str, note: str | None = None):
        """grams None removes the override."""
        def mutate(data):
            if grams is None:
                data["grams"].pop(print_id, None)
            else:
                data["grams"][print_id] = {"grams": round(float(grams), 2), "at": now_iso(), "by": (by or "")[:60] or None,
                                           "note": (note or "").strip()[:255] or None}
        self.write(mutate)


# ---------------------------------------------------------------- nozzles (2.2)

NOZZLE_STATES = ("ok", "retired")
NOZZLE_TYPES = ("hardened_steel", "stainless_steel", "tungsten_carbide")
NOZZLE_FLOWS = ("standard", "high_flow")
NOZZLE_SIZES = (0.2, 0.4, 0.6, 0.8)


class Nozzles(JsonFile):
    """Every nozzle owned and which one was on the printer when.

    {"nozzles":  [{"id": "N1", "size": 0.4, "type": "hardened_steel"|...|null,
                   "flow": "standard"|"high_flow"|null, "state": "ok"|"retired",
                   "bought", "shop", "note", "retired"}],
     "installs": [{"nozzle": "N1", "from": "<ISO>", "to": "<ISO>"|null, "by"}]}

    A print used the nozzle whose install covers its start. Installs are
    recorded by people (through Claude): Home Assistant's nozzle_size is not
    trusted to switch them, because it sweeps 0.2/0.4/0.6/0.8 and can sit on a
    wrong size for 40+ minutes when Bambu Studio talks to the printer. The app
    only points out a lasting difference (History.refresh_nozzles).
    """

    TABLES = ("nozzles", "nozzle_installs")
    COLS = ("id", "size", "type", "flow", "state", "bought", "shop", "note", "retired")
    EDITABLE = {"bought": 20, "shop": 80, "note": 255}

    def __init__(self):
        super().__init__(DIR / "nozzles.json", {"nozzles": [], "installs": []})   # never a file: MariaDB only

    def _read(self, cur):
        from db import to_iso
        cur.execute(f"SELECT {', '.join(self.COLS)}, extra FROM nozzles ORDER BY pos")
        nozzles = []
        for r in cur.fetchall():
            n = dict(zip(self.COLS, r[:-1]))
            n.update(_unj(r[-1], {}))
            nozzles.append({k: v for k, v in n.items() if v is not None or k in ("type", "flow")})
        cur.execute("SELECT nozzle_id, from_at, to_at, by_who FROM nozzle_installs ORDER BY from_at, id")
        installs = [{"nozzle": r[0], "from": to_iso(r[1]), "to": to_iso(r[2]), "by": r[3]} for r in cur.fetchall()]
        return {"nozzles": nozzles, "installs": installs}

    def _persist(self, cur, data):
        from db import to_dt
        for t in self.TABLES:
            cur.execute(f"DELETE FROM {t}")
        rows = []
        for pos, n in enumerate(data["nozzles"]):
            extra = {k: v for k, v in n.items() if k not in self.COLS}
            rows.append((pos, *(n.get(c) for c in self.COLS), _j(extra)))
        cur.executemany(f"INSERT INTO nozzles (pos, {', '.join(self.COLS)}, extra) VALUES "
                        f"({', '.join(['%s'] * (len(self.COLS) + 2))})", rows)
        cur.executemany("INSERT INTO nozzle_installs (id, nozzle_id, from_at, to_at, by_who) VALUES (%s, %s, %s, %s, %s)",
                        [(i + 1, x["nozzle"], to_dt(x["from"]), to_dt(x.get("to")), x.get("by"))
                         for i, x in enumerate(sorted(data["installs"], key=lambda x: _ts(x["from"])))])

    def nozzles(self) -> list[dict]:
        return self.load()["nozzles"]

    def installs(self) -> list[dict]:
        return self.load()["installs"]

    def nozzle_at(self, when: str | None) -> str | None:
        """Nozzle id on the printer at ISO time `when` (now when None)."""
        t = _ts(when) if when else time.time()
        for x in self.installs():
            if _ts(x["from"]) <= t and (not x.get("to") or t < _ts(x["to"])):
                return x["nozzle"]
        return None

    def installed(self) -> dict | None:
        """The nozzle on the printer now (with its open install's "since")."""
        cur = next((x for x in self.installs() if not x.get("to")), None)
        if not cur:
            return None
        n = next((n for n in self.nozzles() if n["id"] == cur["nozzle"]), None)
        return {**n, "since": cur["from"]} if n else None

    @staticmethod
    def _size(v) -> float:
        try:
            size = round(float(str(v).strip().lower().removesuffix("mm").strip()), 2)
        except (TypeError, ValueError):
            raise ValueError("size must be a number of mm, e.g. 0.6")
        if size not in NOZZLE_SIZES:
            raise ValueError(f"size must be one of {', '.join(map(str, NOZZLE_SIZES))} mm")
        return size

    @staticmethod
    def _choice(key, v, allowed):
        v = str(v or "").strip().lower().replace(" ", "_").replace("-", "_") or None
        if v is not None and v not in allowed:
            raise ValueError(f"{key} must be one of {', '.join(allowed)} (or empty = unknown)")
        return v

    def op(self, body: dict, by: str = "claude") -> dict:
        """Changes made by people (through Claude / the API):
          add     {size, type?, flow?, bought?, shop?, note?}  -> new id (N1, N2, ...)
          install {nozzle, from?}   it went on the printer (from: ISO, default now); the one on
                                    before comes off then. An install recorded later still ends it.
          undo    {}                drop the latest install (a mistake); the one before is on again
          set     {nozzle, size?, type?, flow?, bought?, shop?, note?, state?}
          retire  {nozzle, at?}     worn out / broken (not while it is on the printer)
        Returns {"ok", "nozzle"?, "lines"}."""
        op = body.get("op")
        lines: list[str] = []
        out: dict = {}

        def when(key):
            v = body.get(key)
            if not v:
                return None
            try:
                dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            except ValueError:
                raise ValueError(f"{key} must be an ISO time")
            if dt.tzinfo is None:
                raise ValueError(f"{key} needs a time zone (e.g. +02:00 or Z)")
            return dt.astimezone(timezone.utc).isoformat(timespec="seconds")

        def label(n):
            return f"{n['id']} ({n['size']:g} mm{' ' + n['type'].replace('_', ' ') if n.get('type') else ''})"

        def mutate(data):
            by_id = {x["id"]: x for x in data["nozzles"]}

            def nozzle():
                nid = str(body.get("nozzle") or "").strip().upper()
                if nid not in by_id:
                    raise KeyError(f"no nozzle {nid or '?'}")
                return by_id[nid]

            if op == "add":
                num = max([int(x["id"][1:]) for x in data["nozzles"] if re.fullmatch(r"N\d+", x["id"])] or [0]) + 1
                n = {"id": f"N{num}", "size": self._size(body.get("size")),
                     "type": self._choice("type", body.get("type"), NOZZLE_TYPES),
                     "flow": self._choice("flow", body.get("flow"), NOZZLE_FLOWS), "state": "ok"}
                for k, limit in self.EDITABLE.items():
                    if body.get(k):
                        n[k] = str(body[k]).strip()[:limit]
                data["nozzles"].append(n)
                lines.append(f"added {label(n)}")
                out["nozzle"] = n["id"]
            elif op == "install":
                n = nozzle()
                if n["state"] == "retired":
                    raise ValueError(f"{n['id']} is retired")
                at = when("from") or now_iso()
                # The install covering `at` (another nozzle) ends there.
                for x in data["installs"]:
                    if _ts(x["from"]) <= _ts(at) and (not x.get("to") or _ts(at) < _ts(x["to"])):
                        if x["nozzle"] == n["id"]:
                            raise ValueError(f"{n['id']} is already on the printer at {at} (since {x['from']})")
                        if _ts(x["from"]) == _ts(at):
                            raise ValueError(f"{x['nozzle']} went on at that exact time; use undo first")
                        x["to"] = at
                        lines.append(f"{x['nozzle']} came off at {at}")
                nxt = sorted((x["from"] for x in data["installs"] if _ts(x["from"]) > _ts(at)), key=_ts)
                data["installs"].append({"nozzle": n["id"], "from": at, "to": nxt[0] if nxt else None, "by": by})
                lines.append(f"{label(n)} on the printer from {at}" + (f" until {nxt[0]}" if nxt else ""))
                out["nozzle"] = n["id"]
            elif op == "undo":
                if not data["installs"]:
                    raise ValueError("no installs recorded")
                last = max(data["installs"], key=lambda x: _ts(x["from"]))
                data["installs"].remove(last)
                prev = [x for x in data["installs"] if x.get("to") and _ts(x["to"]) == _ts(last["from"])]
                for x in prev:
                    x["to"] = last.get("to")
                lines.append(f"dropped {last['nozzle']} from {last['from']}" +
                             (f"; {prev[0]['nozzle']} is on again" if prev else ""))
            elif op == "set":
                n = nozzle()
                if "size" in body:
                    n["size"] = self._size(body["size"])
                if "type" in body:
                    n["type"] = self._choice("type", body["type"], NOZZLE_TYPES)
                if "flow" in body:
                    n["flow"] = self._choice("flow", body["flow"], NOZZLE_FLOWS)
                for k, limit in self.EDITABLE.items():
                    if k in body:
                        v = str(body[k] or "").strip()[:limit]
                        if v:
                            n[k] = v
                        else:
                            n.pop(k, None)
                if "state" in body:
                    if body["state"] not in NOZZLE_STATES:
                        raise ValueError(f"state must be one of {', '.join(NOZZLE_STATES)}")
                    if body["state"] == "retired" and any(x["nozzle"] == n["id"] and not x.get("to") for x in data["installs"]):
                        raise ValueError(f"{n['id']} is on the printer: install the one that replaces it first")
                    n["state"] = body["state"]
                    if n["state"] == "retired":
                        n["retired"] = n.get("retired") or now_iso()[:10]
                    else:
                        n.pop("retired", None)
                lines.append(f"{label(n)} updated")
                out["nozzle"] = n["id"]
            elif op == "retire":
                n = nozzle()
                if any(x["nozzle"] == n["id"] and not x.get("to") for x in data["installs"]):
                    raise ValueError(f"{n['id']} is on the printer: install the one that replaces it first")
                n["state"], n["retired"] = "retired", (when("at") or now_iso())[:10]
                lines.append(f"{label(n)} retired")
                out["nozzle"] = n["id"]
            else:
                raise ValueError("op must be add, install, undo, set or retire")
        self.write(mutate)
        for line in lines:
            log.info("Nozzles (%s): %s", by, line)
        return {"ok": True, **out, "lines": lines}


class Washes:
    """Plate washes and plate events (2.7, plate.py): plain rows, read straight from MariaDB.

    wash  {"id": "W3", "at": "<ISO>", "by", "note", "plate"}       plate None = the only plate
    event {"id", "at", "kind": "pause"|"failed", "layer", "code", "text", "adhesion", "early", "job_start"}
    """

    MAX_NOTE = 255

    @staticmethod
    def _when(value) -> str:
        """ISO time with a zone -> UTC ISO; None/"" = now. Times in the future are refused."""
        if not value:
            return now_iso()
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("at must be an ISO time, e.g. 2026-12-01T02:05+02:00")
        if dt.tzinfo is None:
            raise ValueError("at needs a time zone (e.g. +02:00 or Z)")
        if dt.timestamp() > time.time() + 300:
            raise ValueError("at is in the future")
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds")

    @staticmethod
    def wash_id(value) -> int:
        s = str(value or "").strip().upper().removeprefix("W")
        if not s.isdigit():
            raise KeyError(f"no wash {value or '?'}")
        return int(s)

    def add(self, at=None, by: str = "page", note: str | None = None, plate: str | None = None) -> dict:
        from db import to_dt
        at = self._when(at)
        note = (str(note or "").strip()[:self.MAX_NOTE]) or None
        plate = (str(plate or "").strip()[:40]) or None

        def q(cur):
            cur.execute("INSERT INTO plate_washes (at, by_who, note, plate) VALUES (%s, %s, %s, %s)",
                        (to_dt(at), str(by or "")[:60] or None, note, plate))
            return cur.lastrowid
        wid = DB.call(q)
        log.info("Plate washed at %s (W%s) by %s", at, wid, by)
        return {"id": f"W{wid}", "at": at, "by": by, "note": note, "plate": plate}

    def delete(self, wash) -> dict:
        wid = self.wash_id(wash)
        row = next((w for w in self.washes(limit=None) if w["id"] == f"W{wid}"), None)
        if row is None:
            raise KeyError(f"no wash W{wid}")
        DB.call(lambda cur: cur.execute("DELETE FROM plate_washes WHERE id=%s", (wid,)))
        log.info("Plate wash W%s (%s) deleted", wid, row["at"])
        return row

    def washes(self, limit: int | None = 20, plate: str | None = None) -> list[dict]:
        """Newest first."""
        from db import to_iso

        def q(cur):
            sql = "SELECT id, at, by_who, note, plate FROM plate_washes"
            args: list = []
            if plate is not None:
                sql += " WHERE plate <=> %s"
                args.append(plate or None)
            sql += " ORDER BY at DESC, id DESC" + (f" LIMIT {int(limit)}" if limit else "")
            cur.execute(sql, args)
            return [{"id": f"W{r[0]}", "at": to_iso(r[1]), "by": r[2], "note": r[3], "plate": r[4]} for r in cur.fetchall()]
        return DB.call(q)

    def last(self, plate: str | None = None) -> dict | None:
        rows = self.washes(limit=1, plate=plate or "")
        return rows[0] if rows else None

    def add_event(self, kind: str, layer: int | None, code: str | None, text: str | None, adhesion: bool, early: bool,
                  job_start: str | None, at: str | None = None) -> dict:
        from db import to_dt
        at = at or now_iso()
        ev = {"at": at, "kind": kind, "layer": layer, "code": (code or "")[:255] or None, "text": (text or "")[:500] or None,
              "adhesion": bool(adhesion), "early": bool(early), "job_start": job_start}

        def q(cur):
            cur.execute("INSERT INTO plate_events (at, kind, layer, code, text, adhesion, early, job_start) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                        (to_dt(at), kind, layer, ev["code"], ev["text"], int(ev["adhesion"]), int(ev["early"]), job_start))
            return cur.lastrowid
        ev["id"] = DB.call(q)
        log.info("Plate event: %s at layer %s%s%s", kind, layer, " (adhesion)" if adhesion else "", f" {code}" if code else "")
        return ev

    def events(self, since: str | None = None) -> list[dict]:
        """Oldest first; since = ISO (after it), None = all."""
        from db import to_dt, to_iso

        def q(cur):
            sql = "SELECT id, at, kind, layer, code, text, adhesion, early, job_start FROM plate_events"
            args = []
            if since:
                sql += " WHERE at > %s"         # an event in the same second as the wash came before it
                args.append(to_dt(since))
            cur.execute(sql + " ORDER BY at, id", args)
            return [{"id": r[0], "at": to_iso(r[1]), "kind": r[2], "layer": r[3], "code": r[4], "text": r[5],
                     "adhesion": bool(r[6]), "early": bool(r[7]), "job_start": r[8]} for r in cur.fetchall()]
        return DB.call(q)
