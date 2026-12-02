"""Run with tests/run_tests.ps1. Offline tests for the Up next estimates (2.5, eta.py): the learned print-time
factor, plate-change gap and active hours, the back-to-back and realistic chains, and History.queue_view /
sensor.printer_queue (samples kept in kv, realistic_end). Throwaway MariaDB on 127.0.0.1:3399 (root/testroot);
never the live app or its data."""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "printer_share" / "app"
SCRATCH = Path(__file__).resolve().parent / ".scratch"
SCRATCH.mkdir(exist_ok=True)
sys.path.insert(0, str(APP))

import eta  # noqa: E402

FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


UTC = timezone.utc
TZ = timezone(timedelta(hours=2))          # a fixed local zone (the test venv has no tzdata)
T = lambda s: datetime.fromisoformat(s).replace(tzinfo=UTC) if "+" not in s else datetime.fromisoformat(s)  # noqa: E731
mins = lambda m: timedelta(minutes=m)      # noqa: E731

# ---------------------------------------------------------------- factor
print("== print-time factor")
ratios = [1.05, 1.04, 1.06, 0.97, 1.10, 1.05, 1.02, 1.08, 1.05, 1.03, 1.07, 1.17, 0.71]   # 13, as measured
samples = [{"key": f"k{i}", "started": f"2026-11-{10 + i:02d}T10:00:00+00:00", "est_s": 6000, "actual_s": round(6000 * r)}
           for i, r in enumerate(ratios)]
f, n = eta.factor(samples)
check(n == 13 and abs(f - 1.05) < 0.001, f"median of 13 samples with outliers +17 % / -29 % -> {f}")
check(eta.factor(samples[:2]) == (1.0, 2), "fewer than 3 samples: factor 1.0")
check(eta.factor(samples[:3] + [{"key": "x", "est_s": 600, "actual_s": 6000}])[1] == 3, "a 10x sample (wrong match) is ignored")
check(eta.factor([{"key": str(i), "est_s": 100, "actual_s": 250} for i in range(5)])[0] == 1.5, "clamped to 1.5")

print("== samples from finished queue items")
entries = [
    {"id": "c1", "start": "2026-11-25T10:00:40+00:00", "end": "2026-11-25T11:45:00+00:00", "duration": 6260, "result": "finish"},
    {"id": "c2", "start": "2026-11-25T09:58:00+00:00", "end": "2026-11-25T09:59:00+00:00", "duration": 60, "result": "failed"},
    {"id": "c3", "start": "2026-11-25T14:00:00+00:00", "end": "2026-11-25T14:30:00+00:00", "duration": 1800, "result": "failed"},
    {"id": "c4", "start": "2026-11-25T16:00:00+00:00", "end": "2026-11-25T17:00:00+00:00", "duration": 3600, "result": "finish"},
]
done = [
    {"id": "q1", "status": "done", "result": "finish", "started": "2026-11-25T10:00:00+00:00", "minutes": 100},
    {"id": "q2", "status": "done", "result": "finish", "started": "2026-11-25T14:00:05+00:00", "minutes": 30},   # its run failed
    {"id": "q3", "status": "done", "result": "finish", "started": "2026-11-25T16:00:00+00:00", "est": "history"},
    {"id": "q4", "status": "done", "result": "failed", "started": "2026-11-25T16:00:00+00:00", "minutes": 60},
    {"id": "q5", "status": "done", "result": "finish", "started": "2026-11-26T03:00:00+00:00", "minutes": 60},   # no run near
]
est_of = lambda it: (3600, "history") if it.get("est") == "history" else ((it["minutes"] * 60, "set") if it.get("minutes") else (None, None))  # noqa: E731
got = eta.samples_from(done, entries, est_of)
check([s["key"] for s in got] == ["q1@2026-11-25T10:00:00+00:00"], f"only finished items with a slicer estimate and a finished run {got}")
check(got and got[0]["actual_s"] == 6260 and got[0]["est_s"] == 6000, "closest run wins (not the failed one 2 min earlier)")
old = [{"key": "gone@1", "started": "2026-11-01T10:00:00+00:00", "est_s": 100, "actual_s": 105}]
merged = eta.merge_samples(old, got)
check([s["key"] for s in merged] == ["gone@1", got[0]["key"]], "samples of pruned done items stay, sorted by start")
check(eta.merge_samples(merged, got) == merged, "merging the same sample again changes nothing")
many = [{"key": str(i), "started": f"2026-10-{1 + i % 28:02d}T{i % 24:02d}:00:00+00:00", "est_s": 1, "actual_s": 1} for i in range(100)]
check(len(eta.merge_samples(many, [])) == eta.SAMPLE_KEEP, f"keeps the newest {eta.SAMPLE_KEEP}")

# ---------------------------------------------------------------- gaps and hours
print("== plate-change gap")
NOW = T("2026-11-26T12:00:00")


def run(start, dur_min, result="finish"):
    s = start if isinstance(start, datetime) else T(start)
    return {"start": s.isoformat(), "end": (s + mins(dur_min)).isoformat(), "duration": dur_min * 60, "result": result}


hist = [run("2026-11-25T08:00:00", 60), run("2026-11-25T09:05:00", 60),      # gap 5
        run("2026-11-25T10:15:00", 30, "failed"),   # gap 10: a plate change before a print that failed
        run("2026-11-25T10:47:00", 60),          # right after the failure: not a plate change
        run("2026-11-25T12:00:00", 60),                                         # gap 13
        run("2026-11-25T13:30:00", 60),                                         # gap 30
        run("2026-11-25T20:00:00", 60),                                         # gap 330: nobody there
        run("2026-08-01T10:00:00", 60), run("2026-08-01T11:02:00", 60)]         # too old
h, n = eta.handle_time(hist, NOW)
check((h, n) == (690, 4), f"median of attended gaps after finished prints, last 60 days -> {h // 60} min of {n}")
check(eta.handle_time(hist[:3], NOW) == (eta.HANDLE_DEFAULT_S, 2), "too few gaps: the default")

print("== active hours")
starts = []
for d in range(10):                     # 08:00-02:59 local (UTC+2): no starts 03-07
    day = T("2026-11-10T00:00:00+02:00") + timedelta(days=d)
    for hh in (8, 10, 13, 16, 19, 21, 23, 1 + 24, 2 + 24):
        starts.append(run(day + timedelta(hours=hh, minutes=10), 30))
starts.append(run(T("2026-11-15T04:30:00+02:00"), 10))   # one 04:30 start: below the threshold
hours, n = eta.active_hours(starts, NOW, TZ)
check(n == 91 and hours == [0, 1, 2] + list(range(8, 24)),
      f"hours with >= 2 starts, local time, holes up to 2 h filled (the 03-07 night stays) {hours}")
three = [r for r in starts if datetime.fromisoformat(r["start"]).astimezone(TZ).hour != 13]  # 11:00-15:59 quiet
check(eta.active_hours(three, NOW, TZ)[0] == [0, 1, 2, 8, 9, 10, 16, 17, 18, 19, 20, 21, 22, 23],
      "a 3-hour quiet stretch stays out")
check(eta.active_hours(starts[:19], NOW, TZ) == (None, 19), "fewer than 20 starts: every hour")
check(eta.ranges([8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 0, 1, 2]) == [[8, 3]], "range across midnight")
check(eta.ranges([1, 2, 5]) == [[1, 3], [5, 6]] and eta.ranges(None) == [] and eta.ranges(list(range(24))) == [], "ranges")
import os  # noqa: E402
os.environ.pop("TZ", None)
check(eta.load_tz("No/Such_Zone") is UTC and eta.load_tz(None) is UTC, "unknown zone: UTC")

DAY = [h for h in range(24) if h >= 8 or h < 3]           # 08:00-03:00 local
check(eta.next_active(T("2026-11-26T10:00:00+02:00"), DAY, TZ) == T("2026-11-26T10:00:00+02:00"), "inside: unchanged")
check(eta.next_active(T("2026-11-26T03:20:00+02:00"), DAY, TZ) == T("2026-11-26T08:00:00+02:00"), "03:20 waits until 08:00")
check(eta.next_active(T("2026-11-26T03:20:00+02:00"), None, TZ) == T("2026-11-26T03:20:00+02:00"), "no hours known: no wait")

# ---------------------------------------------------------------- the chain
print("== chain")
M = {"factor": 1.05, "handle_s": 10 * 60, "cool_s": 22 * 60, "hours": DAY}
q = [{"est_s": 3600, "est_src": "set"}, {"est_s": 6000, "est_src": "file"}, {"est_s": 1200, "est_src": "history"}]
now = T("2026-11-26T12:00:00+02:00")
out = eta.chain(q, now, M, TZ, busy=True, end=T("2026-11-26T13:00:00+02:00"))
b2b = [o[0] for o in out]
check(b2b == [T("2026-11-26T14:00:00+02:00"), T("2026-11-26T15:40:00+02:00"), T("2026-11-26T16:00:00+02:00")],
      "back to back = the old page: estimates chained from the current end")
r1 = T("2026-11-26T13:00:00+02:00") + mins(32) + timedelta(seconds=3600 * 1.05)
r2 = r1 + mins(32) + timedelta(seconds=6000 * 1.05)
r3 = r2 + mins(32) + mins(20)                               # a past print's real time: not scaled
check([o[1] for o in out] == [r1, r2, r3], "realistic: +5 % on slicer estimates, 22 min cooling + 10 min change each")
check(eta.chain(q, now, M, TZ, busy=True, end=T("2026-11-26T11:00:00+02:00"))[0][0] == T("2026-11-26T13:00:00+02:00"),
      "an end time in the past counts from now")

late = eta.chain([{"est_s": 3600, "est_src": "set"}], now, M, TZ, busy=True, end=T("2026-11-27T02:50:00+02:00"))
check(late[0][1] == T("2026-11-27T08:10:00+02:00") + timedelta(seconds=3780),
      "a plate ready at 03:12 waits for 08:00, then the change")
check(late[0][0] == T("2026-11-27T03:50:00+02:00"), "back to back ignores the night")

gap = eta.chain([{"est_s": 600, "est_src": "set"}, {"title": "no time"}, {"est_s": 600, "est_src": "set"}], now, M, TZ,
                busy=True, end=now + mins(10))
check(gap[0][0] and gap[1][0] is None and gap[2] == (None, None), "no estimate: nothing from that item on (as before)")

night = T("2026-11-27T04:00:00+02:00")
one = [{"est_s": 3600, "est_src": "set"}]
check(eta.chain(one, night, M, TZ, busy=False, plate_clear=True, autostart=True)[0][1] == night + timedelta(seconds=3780),
      "idle, plate clear, auto-start on: starts now, even at 04:00")
check(eta.chain(one, night, M, TZ, busy=False, plate_clear=True)[0][1] == T("2026-11-27T08:00:00+02:00") + timedelta(seconds=3780),
      "idle, plate clear, auto-start off: waits for someone to press print (08:00), no plate change")
check(eta.chain(one, now, M, TZ, busy=False, plate_clear=False, last_end=now - mins(5))[0][1]
      == now + mins(17) + mins(10) + timedelta(seconds=3780), "idle, plate not clear, just finished: rest of the cooling + change")
check(eta.chain(one, now, M, TZ, busy=False, plate_clear=False, last_end=now - timedelta(hours=5))[0][1]
      == now + mins(10) + timedelta(seconds=3780), "idle, plate not clear, finished long ago: only the change")
two = eta.chain(one * 2, night, M, TZ, busy=False, plate_clear=True, autostart=True)
check(two[1][1] == T("2026-11-27T05:03:00+02:00").replace(hour=8, minute=10) + timedelta(seconds=3780),
      "auto-start doesn't clear plates: the second print still waits for 08:00")
check(eta.chain([], now, M, TZ, busy=False) == [], "empty queue")

# ---------------------------------------------------------------- History.queue_view + sensor (MariaDB)
print("== History.queue_view and sensor.printer_queue")
import pymysql  # noqa: E402

root = pymysql.connect(host="127.0.0.1", port=3399, user="root", password="testroot", autocommit=True)
with root.cursor() as c:
    c.execute("DROP DATABASE IF EXISTS printer_share")
    c.execute("DROP USER IF EXISTS 'printer_share'@'%'")
root.close()
import db as dbmod  # noqa: E402
dbmod.CREDS_FILE = SCRATCH / "db.json"
if dbmod.CREDS_FILE.exists():
    dbmod.CREDS_FILE.unlink()
DB = dbmod._setup({"host": "127.0.0.1", "port": 3399, "username": "root", "password": "testroot"})
import stores  # noqa: E402
stores.use(DB)
import history as H  # noqa: E402

qs = stores.Queue()
for t, m in (("plate_a", 100), ("plate_b", 60), ("plate_c", None)):
    qs.op({"op": "add", "title": t, **({"minutes": m} if m else {})}, "claude")
a = qs.items()[0]["id"]
qs.write(lambda d: d["items"][0].update(status="done", result="finish", started="2026-11-25T10:00:00+00:00",
                                         ended="2026-11-25T11:45:00+00:00"))
hh = H.History.__new__(H.History)
hh.queue, hh.db, hh.printfiles = qs, DB, None
hh.tz, hh.live = TZ, {"status": "running", "end": (datetime.now(UTC) + mins(30)).isoformat(), "plate": "off", "autostart": "off"}
hh._eta_model, hh._eta_at, hh._eta_samples = None, 0.0, None
hh.entries = lambda: [dict(e) for e in entries]
v = hh.queue_view()
check([i["title"] for i in v["queued"]] == ["plate_b", "plate_c"], "queued items")
b = v["queued"][0]
check(b["est_s"] == 3600 and b["eta"] and b["eta_real"] and b["eta_real"] > b["eta"], "an item with an estimate gets both times, realistic later")
check(v["queued"][1].get("eta") is None and v["estimate"]["end"] is None, "the last item has no estimate: no 'all done'")
est = v["estimate"]
check(est["factor"] == 1.0 and est["factor_n"] == 1 and est["busy"] is True and est["cool_s"] == 22 * 60,
      f"model in the payload (1 sample so far: factor 1.0) {est['factor_n']}")
check(DB.kv_get("eta_samples")[0]["key"].startswith(a), "the sample is stored in kv eta_samples")
qs.write(lambda d: d["items"].pop(0))                     # pruned after 7 days
hh._eta_model, hh._eta_samples = None, None
hh.queue_view()
check(len(DB.kv_get("eta_samples")) == 1 and hh._eta_model["factor_n"] == 1, "the sample outlives its queue item")

qs.op({"op": "edit", "id": qs.items()[1]["id"], "minutes": 20})
v = hh.queue_view()
check(v["estimate"]["end"] == v["queued"][1]["eta"] and v["estimate"]["end_real"] == v["queued"][1]["eta_real"],
      "estimate.end / end_real are the last item's times")


class Resp:
    status = 200
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False


class Http:
    def __init__(self): self.posts = []
    def post(self, url, headers=None, json=None, timeout=None):
        self.posts.append(json)
        return Resp()


async def sensor():
    hh.http, hh.ha_api, hh.ha_headers = Http(), "http://ha/api", {}
    await hh._publish_queue(True)
    at = hh.http.posts[-1]["attributes"]
    check(at["realistic_end"] == hh.queue_view()["estimate"]["end_real"] and at["total_minutes"] == 80,
          "sensor: total_minutes as before (60 + 20), realistic_end added")
    hh.live = {**hh.live, "end": (datetime.now(UTC) + mins(31)).isoformat()}
    await hh._publish_queue(False)
    check(len(hh.http.posts) == 1, "a moved realistic_end alone doesn't re-post within 5 minutes")
    qs.op({"op": "edit", "id": qs.items()[1]["id"], "minutes": 25})
    await hh._publish_queue(False)
    check(len(hh.http.posts) == 2 and hh.http.posts[-1]["attributes"]["realistic_end"], "a real change re-posts, with the new end")

asyncio.run(sensor())

started = datetime.now(UTC) - mins(30)
qs.write(lambda d: d["items"][0].update(status="printing", started=started.isoformat(timespec="seconds")))
hh.live = {}                                                # right after a restart: nothing read from HA yet
v = hh.queue_view()
first = datetime.fromisoformat(v["queued"][0]["eta"])
want = started.replace(microsecond=0) + mins(60) + mins(25)  # printing plate_b (60 min) from its start, then 25 min
check(v["estimate"]["busy"] and abs((first - want).total_seconds()) <= 1,
      f"end time unknown while printing: the printing item's start + estimate, not now ({first} vs {want})")

print(f"\n{len(FAILS)} failure(s)" + (": " + "; ".join(FAILS) if FAILS else ""))
sys.exit(1 if FAILS else 0)
