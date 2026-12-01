"""Plate washes (2.7): when the build plate was last washed, what it went through since,
and reminders to wash it.

A wash is recorded three ways: the page's "Plate washed" button (perm print), pshare
(`plate washed [--at ISO] [--note T]`) and a Home Assistant input_button (option
plate_washed_entity, default input_button.printer_plate_washed) that this module
watches: every press (its state is the press time) is a wash at that time. The last
press seen is kept in kv `plate_button_seen`, so a press while the app restarts still
counts and none counts twice.

"Since the last wash" comes from the print history: plates (prints started after it,
the one printing now included; runs under PRINTED_MIN seconds that made no progress
never touched the plate), print hours, failed/cancelled prints. Pauses are not in the
history: this module records the ones with an adhesion-type error (spaghetti, first
layer, see is_adhesion) in plate_events, and failures with the layer they stopped at.

Due (amber on the page, a line in the ▶ confirmation, never a block):
  * >= options plate_wash_hours print hours or >= plate_wash_plates plates since the
    last wash (a starting guess, not a Bambu rule), or
  * a print failed, or paused with an adhesion error, in its first EARLY_LAYERS layers.
Without any wash recorded nothing is due (there is no baseline).

Reminders, phone pushes via notify_service, each sent once until the next wash
(kv `plate_reminders` remembers which were sent for which wash):
  (a) "due"      when a print ends and the hours/plates limit is reached;
  (b) "adhesion" at once when a print fails (any error but network/AMS ones) or pauses
                 with an adhesion error in its first EARLY_LAYERS layers: wash before
                 resending.
A new wash clears the reminders it answered from the phone.

Published to Home Assistant as sensor.printer_plate (state = print hours since the
last wash; plates, last_wash, due, due_reason ... as attributes).
"""
import asyncio
import json
import logging
import time

import aiohttp

import stores
from stores import _ts, now_iso

log = logging.getLogger("printer_share.plate")

SENSOR = "sensor.printer_plate"
DEFAULT_BUTTON = "input_button.printer_plate_washed"
EARLY_LAYERS = 5            # a failure / adhesion pause up to this layer: "wash before resending"
PRINTED_MIN = 120           # a run shorter than this with no progress never touched the plate
TICK = 5                    # seconds between printer / button checks
REFRESH = 30                # seconds between recomputing the stats (history.entries() isn't free)
REPOST = 300                # re-post the sensor this often (a state set through the API is lost on an HA restart)
ACTIVE = {"running", "prepare", "pause", "init", "slicing"}
ENDED = {"finish", "failed", "idle"}
SEEN_KEY = "plate_button_seen"
REMIND_KEY = "plate_reminders"

# Adhesion-type errors. Codes seen on this printer: the HMS spaghetti warning and the AI print
# monitoring's spaghetti error (both say "Cleaning the build plate ... can reduce the risk").
ADHESION_CODES = ("0C00_0300_0003_0008", "0300_8003")
ADHESION_WORDS = ("spaghetti", "first layer", "adhesion", "warp", "detach")
# Network (0500) and AMS (0700) errors say nothing about the plate: a failure that only had
# these doesn't ask for a wash.
UNRELATED_PREFIXES = ("0500_", "0700_")


# ---------------------------------------------------------------- pure functions

def errors_of(hms: dict | None, print_error: dict | None) -> list[tuple[str, str]]:
    """(code, text) of the errors the printer shows now: binary_sensor *_hms_errors
    ("1-Code"/"1-Error" ...) and binary_sensor *_print_error ("code"/"error")."""
    out = []
    if hms and hms.get("state") == "on":
        a = hms.get("attributes") or {}
        for k, v in a.items():
            if k.endswith("-Code") and v:
                out.append((str(v), str(a.get(k[:-5] + "-Error") or "")))
    if print_error and print_error.get("state") == "on":
        a = print_error.get("attributes") or {}
        if a.get("code") or a.get("error"):
            out.append((str(a.get("code") or ""), str(a.get("error") or "")))
    return out


def _code(c: str) -> str:
    return str(c or "").upper().removeprefix("HMS_")


def is_adhesion(errs) -> bool:
    return any(any(x in _code(c) for x in ADHESION_CODES) or any(w in (t or "").lower() for w in ADHESION_WORDS)
               for c, t in errs)


def unrelated(errs) -> bool:
    """Only network / AMS errors (and at least one): not the plate's fault."""
    return bool(errs) and all(_code(c).startswith(UNRELATED_PREFIXES) for c, _ in errs)


def early(layer) -> bool:
    return layer is not None and 1 <= layer <= EARLY_LAYERS


def since(entries: list[dict], wash_at: str | None, job: dict | None, events: list[dict], now: float) -> dict:
    """What the plate went through since `wash_at` (None: no wash recorded, nothing counted)."""
    out = {"plates": 0, "hours": 0.0, "failed": 0, "paused": 0, "early": 0, "printing": False}
    if not wash_at:
        return out
    t0 = _ts(wash_at)
    secs = 0.0
    for e in entries:
        s = _ts(e.get("start"))
        if not s or s < t0:
            continue
        dur = e.get("duration")
        if dur is None and e.get("end"):
            dur = max(0.0, _ts(e["end"]) - s)
        dur = float(dur or 0)
        if dur < PRINTED_MIN and not (e.get("progress") or 0) and e.get("result") != "finish":
            continue
        out["plates"] += 1
        secs += dur
        if e.get("result") in ("failed", "cancelled"):
            out["failed"] += 1
    if job and job.get("start") and _ts(job["start"]) >= t0:
        out["plates"] += 1
        out["printing"] = True
        secs += max(0.0, now - _ts(job["start"]))
    out["hours"] = round(secs / 3600, 1)
    out["paused"] = len({e.get("job_start") or e["at"] for e in events if e["kind"] == "pause" and e.get("adhesion")})
    out["early"] = sum(1 for e in events if e.get("early"))
    return out


def due_reasons(stats: dict, has_wash: bool, hours_limit: float, plates_limit: int) -> list[str]:
    if not has_wash:
        return []
    why = []
    if hours_limit and stats["hours"] >= hours_limit:
        why.append(f"{stats['hours']:g} print hours")
    if plates_limit and stats["plates"] >= plates_limit:
        why.append(f"{stats['plates']} plates")
    if stats["early"]:
        why.append("a print failed or paused in its first layers")
    return why


# ---------------------------------------------------------------- the watcher

class Plate:
    def __init__(self, hist, http: aiohttp.ClientSession, ha_api: str, token: str, options: dict, prefix: str):
        self.hist = hist
        self.http = http
        self.ha_api = ha_api
        self.headers = {"Authorization": f"Bearer {token}"}
        self.notify = (options.get("notify_service") or "").strip().removeprefix("notify.")
        self.public_url = (options.get("public_url") or "").strip().rstrip("/")
        self.button = (options.get("plate_washed_entity") or DEFAULT_BUTTON).strip()
        self.hours_limit = _num(options.get("plate_wash_hours"), 20.0)
        self.plates_limit = int(_num(options.get("plate_wash_plates"), 10))
        self.prefix = prefix
        self.store = stores.Washes()
        self.audit = None                   # callable(who, action, detail): the activity log (server.py sets it)
        self.status = None                  # last print status seen (None until the first tick)
        self.job: dict | None = None        # {"start", "max_layer", "errs": [...], "pause_logged"}
        self.cached: dict = {}
        self.cached_at = 0.0
        self.published = (None, 0.0)
        self.lock = asyncio.Lock()
        self.tasks: list[asyncio.Task] = []

    def start(self):
        self.tasks = [asyncio.create_task(self._loop())]

    async def stop(self):
        for t in self.tasks:
            t.cancel()

    # ------------------------------------------------------------ views

    def compute(self) -> dict:
        wash = self.store.last()
        events = self.store.events(wash["at"]) if wash else []
        st = since(self.hist.entries(), wash["at"] if wash else None, (self.hist.recorder or {}).get("job"),
                   events, time.time())
        why = due_reasons(st, bool(wash), self.hours_limit, self.plates_limit)
        return {"wash": wash, "since": st, "due": bool(why), "reasons": why,
                "limits": {"hours": self.hours_limit, "plates": self.plates_limit}, "events": events}

    async def refresh(self) -> dict:
        self.cached = await asyncio.to_thread(self.compute)
        self.cached_at = time.time()
        return self.cached

    def view(self) -> dict:
        """For the page (everyone logged in): no names, no notes."""
        c = self.cached
        if not c:
            return {}
        return {"last": (c["wash"] or {}).get("at"), **c["since"], "due": c["due"], "reasons": c["reasons"],
                "limits": c["limits"]}

    async def admin_view(self) -> dict:
        c = await self.refresh()
        return {**c, "washes": await asyncio.to_thread(self.store.washes, 20),
                "reminders": await asyncio.to_thread(self.hist.db.kv_get, REMIND_KEY),
                "button": {"entity": self.button, "seen": await asyncio.to_thread(self.hist.db.kv_get, SEEN_KEY)},
                "notify": self.notify or None, "early_layers": EARLY_LAYERS}

    # ------------------------------------------------------------ washes

    async def wash(self, at=None, by: str = "page", note: str | None = None, plate: str | None = None) -> dict:
        async with self.lock:
            return await self._record(at, by, note, plate)

    async def _record(self, at, by: str, note: str | None = None, plate: str | None = None) -> dict:
        """A wash; the caller holds self.lock (the loop does while it ticks: asyncio locks don't nest)."""
        row = await asyncio.to_thread(self.store.add, at, by, note, plate)
        await self._after_change()
        if self.audit:
            await asyncio.to_thread(self.audit, by, "plate washed", f"{row['id']} at {row['at']}" + (f": {row['note']}" if row["note"] else ""))
        return row

    async def delete(self, wash, by: str) -> dict:
        async with self.lock:
            row = await asyncio.to_thread(self.store.delete, wash)
            await self._after_change()
        if self.audit:
            await asyncio.to_thread(self.audit, by, "plate wash deleted", f"{row['id']} at {row['at']}")
        return row

    async def _after_change(self):
        await self.refresh()
        await self._reminder_state()
        await self.publish(force=True)

    # ------------------------------------------------------------ reminders

    async def _reminder_state(self) -> dict:
        """The sent reminders for the current last wash; a different last wash starts afresh
        (and clears what the phone still shows from before)."""
        wid = ((self.cached or {}).get("wash") or {}).get("id")
        st = await asyncio.to_thread(self.hist.db.kv_get, REMIND_KEY) or {}
        if st.get("wash", "-") != wid:
            for kind in ("due", "adhesion"):
                if st.get(kind):
                    await self._notify({"message": "clear_notification", "data": {"tag": f"pshare_plate_{kind}"}})
            st = {"wash": wid, "due": None, "adhesion": None}
            await asyncio.to_thread(self.hist.db.kv_set, REMIND_KEY, st)
        return st

    async def _remind(self, kind: str, title: str, message: str) -> bool:
        st = await self._reminder_state()
        if st.get(kind):
            return False
        if not self.notify:
            log.info("Plate reminder (%s) not pushed (no notify_service): %s", kind, message)
            return False
        data = {"tag": f"pshare_plate_{kind}", "group": "printer_share_plate"}
        if self.public_url:
            data["url"] = self.public_url
            data["actions"] = [{"action": "URI", "title": "Open", "uri": self.public_url}]
        if not await self._notify({"title": title, "message": message, "data": data}):
            return False
        st[kind] = now_iso()
        await asyncio.to_thread(self.hist.db.kv_set, REMIND_KEY, st)
        log.info("Plate reminder (%s) pushed: %s", kind, message)
        return True

    async def _notify(self, payload: dict) -> bool:
        if not self.notify:
            return False
        try:
            async with self.http.post(f"{self.ha_api}/services/notify/{self.notify}", json=payload, headers=self.headers,
                                      timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status == 200:
                    return True
                log.warning("Plate push via notify.%s refused: HTTP %s", self.notify, resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            log.warning("Plate push via notify.%s failed: %s", self.notify, err)
        return False

    # ------------------------------------------------------------ printer + button

    async def _state(self, entity_id: str) -> dict | None:
        try:
            async with self.http.get(f"{self.ha_api}/states/{entity_id}", headers=self.headers,
                                     timeout=aiohttp.ClientTimeout(total=5)) as resp:
                return await resp.json() if resp.status == 200 else None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None

    async def tick(self):
        p = self.prefix
        names = {"status": f"sensor.{p}_print_status", "layer": f"sensor.{p}_current_layer",
                 "start": f"sensor.{p}_start_time", "hms": f"binary_sensor.{p}_hms_errors",
                 "error": f"binary_sensor.{p}_print_error", "button": self.button}
        raw = dict(zip(names, await asyncio.gather(*(self._state(e) for e in names.values()))))
        val = {k: (None if not v or v.get("state") in ("unknown", "unavailable") else v.get("state")) for k, v in raw.items()}
        await self._button(val["button"])
        await self._printer(val["status"], _int(val["layer"]), val["start"], errors_of(raw["hms"], raw["error"]))

    async def _button(self, pressed: str | None):
        """input_button state = the last press (ISO). A new one is a wash at that time."""
        seen = await asyncio.to_thread(self.hist.db.kv_get, SEEN_KEY)
        if seen is None:
            # First run with this feature: remember the button as it is, record nothing.
            await asyncio.to_thread(self.hist.db.kv_set, SEEN_KEY, pressed or "")
            return
        if not pressed or pressed == seen:
            return
        await asyncio.to_thread(self.hist.db.kv_set, SEEN_KEY, pressed)
        try:
            at = self.store._when(pressed)
        except ValueError:
            at = now_iso()
        row = await self._record(at, "HA button")       # inside the loop's lock
        log.info("Plate washed: Home Assistant button pressed at %s (%s)", pressed, row["id"])

    async def _printer(self, status: str | None, layer: int | None, start: str | None, errs: list):
        if status is None:
            return                              # HA restarting / printer offline: decide nothing
        self.status = status
        if status in ACTIVE:
            if self.job is None or (start and self.job.get("start") and start != self.job["start"]):
                self.job = {"start": start, "max_layer": 0, "errs": [], "pause_logged": False}
            job = self.job
            job["start"] = job.get("start") or start
            if layer is not None and status != "prepare":
                job["max_layer"] = max(job["max_layer"], layer)
            for e in errs:
                if list(e) not in job["errs"]:
                    job["errs"].append(list(e))
            if status != "pause":
                job["pause_logged"] = False     # a later pause is a new one
            elif not job["pause_logged"] and is_adhesion(errs):
                job["pause_logged"] = True
                lay = job["max_layer"] or layer
                code = ", ".join(c for c, _ in errs if c)
                await asyncio.to_thread(self.store.add_event, "pause", lay, code, "; ".join(t for _, t in errs if t),
                                        True, early(lay), job.get("start"))
                await self.refresh()
                if early(lay):
                    await self._remind("adhesion", "🧽 Wash the plate before resending",
                                       f"The print paused at layer {lay} ({_short(errs)}). Wash the plate with dish soap "
                                       "and water before you resend it.")
                await self.publish(force=True)
            return
        # Only an end state ends the job: the printer drops to "offline" for seconds mid-print.
        if status in ENDED and self.job:
            job, self.job = self.job, None
            lay = job["max_layer"]
            if status == "failed":
                errs_all = [tuple(e) for e in job["errs"]] + [e for e in errs if list(e) not in job["errs"]]
                remind = early(lay) and not unrelated(errs_all)
                ev = await asyncio.to_thread(self.store.add_event, "failed", lay, ", ".join(c for c, _ in errs_all if c),
                                             "; ".join(t for _, t in errs_all if t), is_adhesion(errs_all),
                                             remind, job.get("start"))
                if remind:
                    await self.refresh()
                    await self._remind("adhesion", "🧽 Wash the plate before resending",
                                       f"The print failed at layer {lay}. Wash the plate with dish soap and water "
                                       "before you resend it.")
                log.debug("Plate: failure recorded %s", ev)
            await self.refresh()
            c = self.cached
            why = [r for r in due_reasons({**c["since"], "early": 0}, bool(c["wash"]), self.hours_limit, self.plates_limit)]
            if why:
                await self._remind("due", "🧽 Time to wash the plate",
                                   f"{' and '.join(why)} since the last wash. Wash the plate with dish soap and water "
                                   "before the next print, then press Plate washed.")
            await self.publish(force=True)

    # ------------------------------------------------------------ loop + sensor

    async def _loop(self):
        await asyncio.sleep(20)
        while True:
            try:
                async with self.lock:
                    await self.tick()
                    if time.time() - self.cached_at >= REFRESH:
                        await self.refresh()
                        await self.publish()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Plate check failed")
            await asyncio.sleep(TICK)

    def sensor_body(self) -> dict:
        c = self.cached or {}
        st, wash = c.get("since") or {}, c.get("wash")
        return {"state": str(st.get("hours", 0)) if wash else "unknown", "attributes": {
            "friendly_name": "Printer plate", "icon": "mdi:spray-bottle", "unit_of_measurement": "h",
            "plates": st.get("plates"), "hours": st.get("hours"), "failed": st.get("failed"), "paused": st.get("paused"),
            "early_failures": st.get("early"), "printing": st.get("printing"),
            "last_wash": wash["at"] if wash else None,
            "due": c.get("due", False), "due_reason": ", ".join(c.get("reasons") or []) or None,
            "limit_hours": self.hours_limit, "limit_plates": self.plates_limit, "button": self.button}}

    async def publish(self, force: bool = False):
        if not self.cached:
            return
        body = self.sensor_body()
        digest = hash(json.dumps(body, sort_keys=True))
        if not force and digest == self.published[0] and time.time() - self.published[1] < REPOST:
            return
        try:
            async with self.http.post(f"{self.ha_api}/states/{SENSOR}", headers=self.headers, json=body,
                                      timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status in (200, 201):
                    self.published = (digest, time.time())
                else:
                    log.warning("Publishing %s failed: HTTP %s", SENSOR, resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            log.warning("Publishing %s failed: %s", SENSOR, err)


def _num(v, default):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def _short(errs) -> str:
    t = next((t for _, t in errs if t), "")
    return (t.split(".")[0] if t else "error").strip()[:80]
