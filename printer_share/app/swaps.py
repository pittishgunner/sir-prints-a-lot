"""Swap questions (2.3): what the app did on its own about spools and nozzles,
asked back to a person so it can be confirmed or corrected without Claude.

Spools: stores.Spools keeps a "check" for every change it made itself (an
RFID tag bound to a spool, a guess from the tray settings, a "which spool?",
a spool taken out). Nozzles: when the printer has reported, for longer than
history.NOZZLE_STEADY, a size that only one spare nozzle has, "did you swap to
N2?" (kept in the kv table as nozzle_ask).

The questions show on the page under the AMS (spools.manage) and, when the
option notify_service is set (e.g. mobile_app_my_phone), as a phone
push with answer buttons once a change has lasted SETTLE seconds (a spool
re-seated within that time asks nothing). A button press comes back as HA's
mobile_app_notification_action event (action PSHARE_<question>_<answer>),
which this module hears on HA's WebSocket API. Answered questions are
removed from the phone (clear_notification).
"""
import asyncio
import json
import logging
import time

import aiohttp

import stores
from stores import now_iso

log = logging.getLogger("printer_share.swaps")

SETTLE = 90          # seconds a change must last before it is pushed to the phone
TICK = 30            # seconds between checks
NOZZLE_KEY = "nozzle_ask"
BAMBU_KEY = "bambu_pushes"   # kv: slot -> {key, push} of the "set this tray in Bambu" pushes (2.12.1)
BAMBU_RECENT = 2 * 3600      # only loads this recent get that push (not old ones after an update)
STATE_RANK = {"open": 0, "sealed": 1, "on_order": 2}


def bambu_text(slot: str, info: dict) -> str:
    """'A4 · S6 (Professional Lab PLA Pastel Green): pick Generic PLA, colour R 140 G 196 B 63 (#8CC43F).'"""
    b = info.get("bambu") or {}
    col = f", colour R {b['rgb'][0]} G {b['rgb'][1]} B {b['rgb'][2]} (#{b['hex']})" if b.get("rgb") else ""
    return (f"{slot} · {info.get('id')} ({info.get('product') or '?'}): pick {b.get('preset') or 'its filament'}{col}"
            f" on that {'external spool' if slot == 'Ext' else 'tray'}.")


class Swaps:
    def __init__(self, hist, http: aiohttp.ClientSession, ha_api: str, token: str, notify: str, public_url: str,
                 steady: float):
        self.hist = hist
        self.http = http
        self.ha_api = ha_api
        self.token = token
        self.notify = (notify or "").strip().removeprefix("notify.")
        self.public_url = (public_url or "").strip().rstrip("/")
        self.steady = steady
        self.audit = None            # callable(who, detail): the activity log (server.py sets it)
        self.cached: list[dict] = []
        self.listening = False
        self.tasks: list[asyncio.Task] = []
        self.lock = asyncio.Lock()
        self.bambu_bad: dict[str, float] = {}     # "S6|<load from>" -> when its tray was first seen unset

    def start(self):
        self.tasks = [asyncio.create_task(self._loop())]
        if self.notify:
            self.tasks.append(asyncio.create_task(self._listen()))

    async def stop(self):
        for t in self.tasks:
            t.cancel()

    def view(self) -> list[dict]:
        """The open questions for the page (no push bookkeeping)."""
        return [{k: v for k, v in q.items() if k != "push"} for q in self.cached]

    # ------------------------------------------------------------ questions

    def _choices(self, product: str | None, tag: str | None, exclude: str | None, first=()) -> list[dict]:
        """Spools the answer could be: not used up, not in another slot, without
        another RFID tag. Same product first, then the app's guesses."""
        loaded = {x["spool"] for x in self.hist.spools.loaded().values()}
        out = [s for s in self.hist.spools.spools()
               if s.get("state") != "empty" and s["id"] not in loaded and s["id"] != exclude
               and not (s.get("rfid") and s["rfid"] != tag)]
        first = list(first)
        out.sort(key=lambda s: (s.get("product") != product, s["id"] not in first,
                                STATE_RANK.get(s.get("state"), 3), int(s["id"][1:]) if s["id"][1:].isdigit() else 0))
        return [{"value": s["id"], "label": f"{s['id']} {s.get('product') or '?'}"
                 + ("" if s.get("state") == "open" else f" ({s.get('state', '').replace('_', ' ')})")} for s in out]

    def build(self) -> list[dict]:
        spools = {s["id"]: s for s in self.hist.spools.spools()}
        left = {r["id"]: r.get("left_g") for r in self.hist.last_rows or []}

        def name(sid):
            sp = spools.get(sid)
            return f"{sid} ({sp.get('product') or '?'})" if sp else str(sid)

        out = []
        for c in self.hist.spools.checks(open_only=True):
            sid, slot = c.get("spool"), c["slot"]
            q = {"id": f"c{c['id']}", "kind": c["kind"], "slot": slot, "spool": sid, "at": c["at"],
                 "push": c.get("push"), "options": [], "choices": []}
            if c["kind"] == "removed":
                g = left.get(sid)
                q["title"] = f"{sid} came out of {slot}"
                q["text"] = (f"{name(sid)} came out of {slot}" + (f" with about {round(g)} g left" if g is not None else "")
                             + ". Back in storage, or used up?")
                q["options"] = [{"value": "storage", "label": "In storage"}, {"value": "empty", "label": "Used up"}]
            elif c["kind"] == "load":
                how = "from its RFID tag" if c.get("by") == "rfid" else "from the tray settings (only one spool fits)"
                q["title"] = f"{slot}: {sid}?"
                q["text"] = f"{slot}: the app took the new spool for {name(sid)} {how}. Is {sid} the number on its label?"
                q["options"] = [{"value": "ok", "label": f"Yes, {sid}"}]
                q["choices"] = self._choices((spools.get(sid) or {}).get("product"), c.get("tag"), sid)
            else:
                what = c.get("product") or c.get("type") or "unknown filament"
                q["title"] = f"{slot}: which spool?"
                q["text"] = (f"{slot}: a new spool ({what}{', RFID' if c.get('tag') else ', no RFID'}) went in. "
                             "Which one is it?")
                q["choices"] = self._choices(c.get("product"), c.get("tag"), None, c.get("guesses") or ())
                guesses = [g for g in c.get("guesses") or [] if any(x["value"] == g for x in q["choices"])]
                q["options"] = [{"value": g, "label": g} for g in guesses[:2]]
            out.append(q)
        ask = self.hist.db.kv_get(NOZZLE_KEY)
        if ask and not ask.get("done"):
            out.append({"id": "nz", "kind": "nozzle", "slot": None, "spool": None, "at": ask["at"], "push": ask.get("push"),
                        "title": f"Nozzle {ask['nozzle']}?",
                        "text": (f"The printer has reported a {ask['size']:g} mm nozzle for over {self.steady / 3600:g} hours, "
                                 f"but {ask['was']} is recorded as on it. Did you swap to {ask['nozzle']}?"),
                        "options": [{"value": "yes", "label": f"Yes, {ask['nozzle']}"}, {"value": "no", "label": "No"}],
                        "choices": []})
        return out

    def _nozzle_update(self) -> None:
        """Opens, replaces or closes the nozzle question from history.nozzle_info."""
        info = self.hist.nozzle_info or {}
        inst, pr = info.get("installed"), info.get("printer") or {}
        want = None
        size, since = pr.get("size"), pr.get("since")
        if (inst and size is not None and since and round(size, 2) != round(inst["size"], 2)
                and time.time() - stores._ts(since) >= self.steady):
            spares = [n for n in self.hist.nozzles.nozzles()
                      if n.get("state") == "ok" and n["id"] != inst["id"] and round(n["size"], 2) == round(size, 2)]
            if len(spares) == 1:
                want = {"key": f"{size:g}|{since}", "nozzle": spares[0]["id"], "size": size, "from": since, "was": inst["id"]}
        ask = self.hist.db.kv_get(NOZZLE_KEY)
        if want and (not ask or ask.get("key") != want["key"]):
            # A new reading replaces any older question (its push has the same tag, so it is replaced too).
            self.hist.db.kv_set(NOZZLE_KEY, {**want, "at": now_iso(), "done": None, "push": None})
        elif not want and ask and not ask.get("done"):
            ask.update(done=now_iso(), answer="auto", who="printer and record agree")
            self.hist.db.kv_set(NOZZLE_KEY, ask)

    # ------------------------------------------------------------ answers

    async def answer(self, qid: str, value: str, who: str) -> dict:
        qid, value = str(qid or "").strip().lower(), str(value or "").strip()
        async with self.lock:
            if qid == "nz":
                ask = self.hist.db.kv_get(NOZZLE_KEY)
                if not ask or ask.get("done"):
                    raise KeyError("no open nozzle question")
                if value.lower() == "yes":
                    out = await asyncio.to_thread(self.hist.nozzles.op,
                                                  {"op": "install", "nozzle": ask["nozzle"], "from": ask["from"]}, who)
                elif value.lower() in ("no", "dismiss"):
                    out = {"ok": True, "lines": [f"not swapped to {ask['nozzle']}"]}
                else:
                    raise ValueError("answer yes or no")
                ask.update(done=now_iso(), answer=value.lower(), who=who)
                await asyncio.to_thread(self.hist.db.kv_set, NOZZLE_KEY, ask)
                await self.hist.refresh_nozzles()
            else:
                out = await asyncio.to_thread(self.hist.spools.op, {"op": "answer", "check": qid, "answer": value}, who)
                await self.hist.refresh_spools()
            asyncio.create_task(self.hist.publish(force=True))
            if self.audit:
                await asyncio.to_thread(self.audit, who, f"{qid} {value}: " + "; ".join(out.get("lines") or []))
            await self._refresh()
        return out

    # ------------------------------------------------------------ loop + push

    async def _loop(self):
        await asyncio.sleep(25)
        while True:
            try:
                async with self.lock:
                    await self._refresh()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Swap questions check failed")
            await asyncio.sleep(TICK)

    async def _refresh(self):
        await asyncio.to_thread(self._nozzle_update)
        self.cached = await asyncio.to_thread(self.build)
        if not self.notify:
            return
        now = time.time()
        sent = []
        for q in self.cached:
            if q.get("push") is None and now - stores._ts(q["at"]) >= SETTLE and await self._push(q):
                sent.append(q["id"])
                q["push"] = "sent"
        cleared = []
        for c in self.hist.spools.checks():
            if c.get("done") and c.get("push") == "sent" and await self._clear(f"c{c['id']}"):
                cleared.append(c["id"])
        await asyncio.to_thread(self.hist.spools.mark_push, [int(i[1:]) for i in sent if i.startswith("c")], "sent")
        await asyncio.to_thread(self.hist.spools.mark_push, cleared, "cleared")
        await self._bambu_pushes(now)
        ask = await asyncio.to_thread(self.hist.db.kv_get, NOZZLE_KEY)
        if ask and ("nz" in sent or (ask.get("done") and ask.get("push") == "sent" and await self._clear("nz"))):
            ask["push"] = "sent" if "nz" in sent else "cleared"
            await asyncio.to_thread(self.hist.db.kv_set, NOZZLE_KEY, ask)

    async def _bambu_pushes(self, now: float):
        """2.12.1: a spool without RFID a person put in a slot (a "which spool?"
        answered, the page's slot menu, pshare) whose tray still doesn't show its
        filament and colour after SETTLE seconds: one push saying what to set in
        Bambu, R, G, B included (Bambu's colour picker takes those). Removed from
        the phone once the tray is set, or the spool leaves the slot."""
        loaded = self.hist.spools.loaded()
        state = await asyncio.to_thread(self.hist.db.kv_get, BAMBU_KEY) or {}
        changed, bad = False, {}
        for slot, info in (self.hist.slot_info.get("slots") or {}).items():
            b, ld = info.get("bambu"), loaded.get(slot)
            if not b or not ld or b.get("ok") is not False or ld.get("by") in ("guess", "rfid"):
                continue
            key = f"{info['id']}|{ld['from']}"
            bad[key] = self.bambu_bad.get(key, now)
            st = state.get(slot) or {}
            if (st.get("key") != key and now - bad[key] >= SETTLE and now - stores._ts(ld["from"]) <= BAMBU_RECENT
                    and await self._notify({"title": f"🧵 {slot}: set it in Bambu", "message": bambu_text(slot, info),
                                            "data": {"tag": f"pshare_bambu_{slot}", "group": "printer_share_swaps",
                                                     **({"url": self.public_url} if self.public_url else {})}})):
                log.info("Pushed the Bambu settings of %s in %s", info["id"], slot)
                state[slot] = {"key": key, "push": "sent"}
                changed = True
        self.bambu_bad = bad
        for slot, st in list(state.items()):
            info = (self.hist.slot_info.get("slots") or {}).get(slot) or {}
            ld = loaded.get(slot)
            still = ld and f"{info.get('id')}|{ld['from']}" == st.get("key") and (info.get("bambu") or {}).get("ok") is False
            if st.get("push") == "sent" and not still and await self._clear(f"bambu_{slot}"):
                state[slot] = {**st, "push": "cleared"}
                changed = True
        if changed:
            await asyncio.to_thread(self.hist.db.kv_set, BAMBU_KEY, state)

    async def _notify(self, payload: dict) -> bool:
        try:
            async with self.http.post(f"{self.ha_api}/services/notify/{self.notify}", json=payload,
                                      headers={"Authorization": f"Bearer {self.token}"},
                                      timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status == 200:
                    return True
                log.warning("Push via notify.%s refused: HTTP %s", self.notify, resp.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            log.warning("Push via notify.%s failed: %s", self.notify, err)
        return False

    async def _push(self, q: dict) -> bool:
        link = f"{self.public_url}/#swap-{q['id']}" if self.public_url else None
        actions = [{"action": f"PSHARE_{q['id']}_{o['value']}", "title": o["label"]} for o in q["options"][:3]]
        if link and q["kind"] != "nozzle":
            actions.append({"action": "URI", "title": "Other…" if q["choices"] else "Open", "uri": link})
        data = {"tag": f"pshare_{q['id']}", "group": "printer_share_swaps", "actions": actions}
        if link:
            data["url"] = link
        ok = await self._notify({"title": "🔧 Nozzle" if q["kind"] == "nozzle" else f"🧵 {q['title']}",
                                 "message": q["text"], "data": data})
        if ok:
            log.info("Pushed %s: %s", q["id"], q["text"])
        return ok

    async def _clear(self, qid: str) -> bool:
        return await self._notify({"message": "clear_notification", "data": {"tag": f"pshare_{qid}"}})

    async def _listen(self):
        """Phone button presses: HA's mobile_app_notification_action events."""
        url = self.ha_api.removesuffix("/api") + "/websocket"
        while True:
            try:
                async with self.http.ws_connect(url, heartbeat=55) as ws:
                    await ws.receive_json(timeout=10)                       # auth_required
                    await ws.send_json({"type": "auth", "access_token": self.token})
                    if (await ws.receive_json(timeout=10)).get("type") != "auth_ok":
                        raise RuntimeError("Home Assistant refused the WebSocket login")
                    await ws.send_json({"id": 1, "type": "subscribe_events", "event_type": "mobile_app_notification_action"})
                    self.listening = True
                    async for msg in ws:
                        if msg.type != aiohttp.WSMsgType.TEXT:
                            break
                        ev = json.loads(msg.data)
                        action = str((((ev.get("event") or {}).get("data")) or {}).get("action") or "")
                        if ev.get("type") == "event" and action.startswith("PSHARE_"):
                            _, qid, value = (action.split("_", 2) + ["", ""])[:3]
                            try:
                                out = await self.answer(qid, value, "phone")
                                log.info("Phone answered %s %s: %s", qid, value, "; ".join(out.get("lines") or []))
                            except (KeyError, ValueError) as err:
                                log.warning("Phone answer %s %s refused: %s", qid, value, err)
                                await self._notify({"title": "Not saved", "message": f"{err}".strip("'"),
                                                    "data": {"tag": f"pshare_{qid}", "group": "printer_share_swaps"}})
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                log.warning("Phone answers: WebSocket to Home Assistant lost (%s), retrying", err)
            self.listening = False
            await asyncio.sleep(15)
