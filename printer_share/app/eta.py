"""When the Up next queue is done (2.5): "back to back" and "realistic".

Back to back: every print starts the moment the previous one ends and takes
exactly its estimate (what the page showed before 2.5).

Realistic, learned from the print history (all pure functions, tests/test_eta.py):
- print time: the estimate x a correction factor, the median of actual / estimate
  over finished queue prints (robust to an estimate from another slice). Only
  estimates that come from a slicer (typed minutes, the .3mf, MakerWorld) are
  scaled; an estimate that is already a past print's real time is not.
- after every print: COOL_S for the plate to cool (PLA comes off below ~35 C,
  20-25 min after the finish) plus the plate change itself, the median of the
  short ("attended") gaps between a finished print and the next start.
- starts only when people are around: the local hours in which prints have been
  started over the last HOURS_DAYS days. A plate that is ready outside them
  waits for the next such hour. Auto-start only skips that wait for a print
  that needs no hands: printer idle with the plate already marked clear.
"""
from __future__ import annotations

import os
import statistics
from datetime import datetime, timedelta, timezone

COOL_S = 22 * 60                 # PLA plate below ~35 C
HANDLE_DEFAULT_S = 10 * 60       # plate change when there are too few gaps to learn from
ATTENDED_MAX_S = 60 * 60         # a longer gap means nobody was there
HISTORY_DAYS = 60                # what the gaps and the hours learn from
FACTOR_MIN = 3                   # samples needed before the factor moves off 1.0
GAP_MIN = 3
HOURS_MIN_STARTS = 20            # fewer starts: every hour counts as active
HOUR_MIN_STARTS = 2              # an hour is active with at least this many starts (or 2 % of all)
HOLE_MAX = 2                     # quiet stretches up to this many hours between active ones count as active
FACTOR_RANGE = (0.7, 1.5)
RATIO_SANE = (0.3, 3.0)          # a sample outside this is a wrong match, not a slow print
SAMPLE_KEEP = 60
MATCH_S = 10 * 60                # queue item start vs history start
SCALED = ("set", "file", "makerworld")


def parse(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds") if dt else None


def load_tz(name: str | None):
    """Home Assistant's time zone (needs tzdata in the image); UTC when unknown."""
    for n in (name, os.environ.get("TZ")):
        if not n:
            continue
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(n)
        except Exception:  # noqa: BLE001  (ZoneInfoNotFoundError, ValueError, missing tzdata)
            continue
    return timezone.utc


# ---------------------------------------------------------------- learning

def samples_from(done: list[dict], entries: list[dict], est_of) -> list[dict]:
    """Finished queue items -> {"key", "started", "est_s", "actual_s"}. The real
    time is the matching history run's (closest start within MATCH_S, finished);
    est_of(item) -> (seconds, source) as the queue estimates it."""
    out = []
    for it in done:
        st = parse(it.get("started"))
        if it.get("result") != "finish" or not st:
            continue
        est, src = est_of(it)
        if not est or src not in SCALED:
            continue
        best, hit = MATCH_S + 1, None
        for e in entries:
            es = parse(e.get("start"))
            gap = abs((es - st).total_seconds()) if es else best
            if gap < best:
                best, hit = gap, e
        if not hit or hit.get("result") != "finish" or not hit.get("duration"):
            continue
        out.append({"key": f"{it.get('id')}@{iso(st)}", "started": iso(st), "est_s": int(est),
                    "actual_s": int(hit["duration"])})
    return out


def merge_samples(old: list[dict], new: list[dict]) -> list[dict]:
    """Done items leave the queue after 7 days; their samples stay (newest SAMPLE_KEEP)."""
    by = {s["key"]: s for s in (old or []) if isinstance(s, dict) and s.get("key")}
    by.update({s["key"]: s for s in new})
    return sorted(by.values(), key=lambda s: s.get("started") or "")[-SAMPLE_KEEP:]


def factor(samples: list[dict]) -> tuple[float, int]:
    ratios = [s["actual_s"] / s["est_s"] for s in samples if s.get("est_s") and s.get("actual_s")]
    ratios = [r for r in ratios if RATIO_SANE[0] <= r <= RATIO_SANE[1]]
    if len(ratios) < FACTOR_MIN:
        return 1.0, len(ratios)
    return round(min(FACTOR_RANGE[1], max(FACTOR_RANGE[0], statistics.median(ratios))), 3), len(ratios)


def _recent(entries: list[dict], now: datetime) -> list[tuple[datetime, datetime | None, dict]]:
    since = now - timedelta(days=HISTORY_DAYS)
    out = []
    for e in entries:
        s = parse(e.get("start"))
        if s and since <= s <= now:
            out.append((s, parse(e.get("end")), e))
    return sorted(out, key=lambda r: r[0])


def handle_time(entries: list[dict], now: datetime) -> tuple[int, int]:
    """Median gap from a finished print's end to the next start, counting only
    gaps up to ATTENDED_MAX_S (someone was there). -> (seconds, samples)."""
    rows = _recent(entries, now)
    gaps = []
    for (_, end, prev), (start, _, _) in zip(rows, rows[1:]):
        if prev.get("result") != "finish" or not end:
            continue
        g = (start - end).total_seconds()
        if 0 <= g <= ATTENDED_MAX_S:
            gaps.append(g)
    if len(gaps) < GAP_MIN:
        return HANDLE_DEFAULT_S, len(gaps)
    return int(statistics.median(gaps)), len(gaps)


def active_hours(entries: list[dict], now: datetime, tz) -> tuple[list[int] | None, int]:
    """Local hours in which prints were started (HISTORY_DAYS). None = too few
    starts to tell, every hour counts. -> (hours, starts)."""
    rows = _recent(entries, now)
    if len(rows) < HOURS_MIN_STARTS:
        return None, len(rows)
    count = [0] * 24
    for s, _, _ in rows:
        count[s.astimezone(tz).hour] += 1
    need = max(HOUR_MIN_STARTS, -(-len(rows) * 2 // 100))
    on = [count[h] >= need for h in range(24)]
    # A quiet hour or two between busy ones is chance (16:00 with 1 start), not an absence: fill it.
    if any(on):
        for h in range(24):
            if on[h] or not on[(h - 1) % 24]:
                continue
            run = 1
            while run <= HOLE_MAX and not on[(h + run) % 24]:
                run += 1
            if run <= HOLE_MAX:
                for k in range(run):
                    on[(h + k) % 24] = True
    hours = [h for h in range(24) if on[h]]
    return (hours or None), len(rows)


def ranges(hours: list[int] | None) -> list[list[int]]:
    """[8, 9, ..., 23, 0, 1, 2] -> [[8, 3]] (start hour, end hour exclusive), wrapping midnight."""
    if not hours or len(hours) == 24:
        return []
    hs = set(hours)
    starts = [h for h in range(24) if h in hs and (h - 1) % 24 not in hs]
    out = []
    for a in starts:
        b = a
        while (b + 1) % 24 in hs:
            b = (b + 1) % 24
        out.append([a, (b + 1) % 24])
    return out


def model(entries: list[dict], samples: list[dict], now: datetime, tz) -> dict:
    f, fn = factor(samples)
    h, hn = handle_time(entries, now)
    hours, starts = active_hours(entries, now, tz)
    return {"factor": f, "factor_n": fn, "handle_s": h, "gap_n": hn, "cool_s": COOL_S,
            "hours": hours, "hour_ranges": ranges(hours), "starts_n": starts,
            "tz": getattr(tz, "key", None) or "UTC", "days": HISTORY_DAYS}


# ---------------------------------------------------------------- the chain

def next_active(dt: datetime, hours: list[int] | None, tz) -> datetime:
    """dt itself if people start prints at that hour, else the start of the next such hour."""
    if not hours:
        return dt
    hs = set(hours)
    loc = dt.astimezone(tz)
    if loc.hour in hs:
        return dt
    for _ in range(24):
        loc = (loc.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)).astimezone(tz)
        if loc.hour in hs:
            return loc.astimezone(timezone.utc)
    return dt


def chain(queued: list[dict], now: datetime, m: dict, tz, *, busy: bool, end: datetime | None = None,
          plate_clear: bool = False, autostart: bool = False, last_end: datetime | None = None
          ) -> list[tuple[datetime | None, datetime | None]]:
    """(back to back, realistic) done time of each queued item, in order. Both
    are None from the first item without an estimate on.
    busy/end: a print is running and ends at `end` (None: unknown, taken as now).
    plate_clear/autostart: when idle, the first print needs no plate change, and
    with auto-start it needs nobody at all. last_end: when idle, the end of the
    last print (its plate may still be cooling)."""
    hours = m.get("hours")
    cool = timedelta(seconds=m.get("cool_s", COOL_S))
    handle = timedelta(seconds=m.get("handle_s", HANDLE_DEFAULT_S))
    b2b = max(now, end) if busy and end else now
    prev = b2b if busy else None          # end of the print before the next one
    out: list[tuple[datetime | None, datetime | None]] = []
    known = True
    for i, it in enumerate(queued):
        est = it.get("est_s")
        if not est or not known:
            known = False
            out.append((None, None))
            continue
        b2b = b2b + timedelta(seconds=est)
        if i == 0 and not busy and plate_clear:
            start = now if autostart else next_active(now, hours, tz)
        else:
            if prev is None:              # idle, plate not clear: its print ended at last_end (or long ago)
                ready = max(now, last_end + cool) if last_end else now
            else:
                ready = max(now, prev + cool)
            start = next_active(ready, hours, tz) + handle
        scale = m.get("factor", 1.0) if it.get("est_src") in SCALED else 1.0
        prev = start + timedelta(seconds=est * scale)
        out.append((b2b, prev))
    return out
