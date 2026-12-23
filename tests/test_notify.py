"""Run with tests/run_tests.ps1 (or alone: python tests/test_notify.py). Offline tests for telling Claude
sessions about their prints (bridge 1.6.7): what counts as delivered, what is tried again, outdated events, session
names. `claude` never runs: subprocess.run is replaced, so no message is sent. No network, no database."""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from contextlib import redirect_stderr
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for sub in ("bridge", "tools/pshare"):
    sys.path.insert(0, str(ROOT / sub))

import bridge  # noqa: E402
import claude_sessions  # noqa: E402
import pshare  # noqa: E402

FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


def call(i, to="Raft"):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": i, "name": "SendMessage", "input": {"to": to, "message": "x"}}]}}


def answer(i, ok=True, error=False, as_text=False):
    body = json.dumps({"success": ok, "message": "in that session's inbox"})
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": i, "is_error": error,
         "content": body if as_text else [{"type": "text", "text": body}]}]}}


def result(text="DONE", error=False):
    return {"type": "result", "subtype": "success", "is_error": error, "result": text}


def stream(*rows):
    return "\n".join(json.dumps(r) for r in ({"type": "system", "subtype": "init"}, *rows))


# ---------------------------------------------------------------- outcome
print("== notify_outcome: the tool calls decide, not Haiku's words")
O = lambda out, code=0: bridge.notify_outcome(out, code)[0]  # noqa: E731
for words in ("DONE", "DONE. The message went to the closest match.", "It is in that session's inbox.", "NOT FOUND"):
    check(O(stream(call("a"), answer("a"), result(words))) == "delivered", f"sent, says {words[:30]!r} -> delivered")
check(O(stream(call("a"), answer("a", as_text=True), result())) == "delivered", "tool answer as plain text")
check(O(stream(call("a"), answer("a"), result("limit", True)), 1) == "delivered", "sent, then the run failed -> delivered")
check(O(stream(call("a"), answer("a")), None) == "delivered", "sent, then timeout -> delivered")
check(O(stream(call("a")), None) == "delivered", "called, stopped before the answer -> not sent again")
check(O(stream(call("a"), answer("a", ok=False), call("b"), answer("b"), result())) == "delivered", "second call worked")
check(O(stream(call("a"), answer("a", ok=False), result("DONE"))) == "refused", "success false, says DONE -> refused")
check(O(stream(call("a"), answer("a", error=True), result())) == "refused", "tool error -> refused")
check(O(stream(result("NOT FOUND"))) == "no_session", "nothing sent, clean run -> no_session")
check(O(stream(result("DONE"))) == "no_session", "says DONE without sending -> not delivered")
check(O(stream(result("You've hit your 5-hour limit", True)), 1) == "failed", "usage limit -> failed")
check(O(stream(result("You've hit your 5-hour limit", True)), 0) == "failed", "usage limit with exit code 0 -> failed")
check(O("", 1) == "failed" and O("some error", 0) == "failed" and O("", None) == "failed", "no output, no JSON, timeout -> failed")
check(O('[1]\n"x"\n{"type":"user","message":"hi"}\n{"type":"assistant","message":{"content":["x"]}}', 1) == "failed",
      "odd lines are skipped")

# ---------------------------------------------------------------- notifier
print("== notifier: once, retries, outdated events")
SESSIONS = ["Raft cărți Living", "Lampa 3D (v2)"]
claude_sessions.running = lambda folder=None: [{"id": str(n), "name": s} for n, s in enumerate(SESSIONS)]


class Stop:
    """The notifier's stop event: ends the loop once the queue is empty or only waits."""
    def __init__(self, b):
        self.b, self.turns = b, 0

    def is_set(self):
        self.turns += 1
        return self.b.notify_q.empty() or self.turns > 50

    def wait(self, _s):
        self.turns = 99


def make(*runs):
    """A Bridge without config, state or network; `runs` = what each `claude` run does."""
    b = bridge.Bridge.__new__(bridge.Bridge)
    b.cfg = {**bridge.DEFAULTS, "claude_exe": sys.executable, "notify_cwd": str(ROOT)}
    b.notify_q, b._sent_recently, b._last_event, b.events_seq = bridge.queue.Queue(), {}, {}, 0
    b.save_state = lambda: None
    b.prompts, runs = [], list(runs)

    def run(cmd, **_kw):
        b.prompts.append(cmd[-1])
        r = runs.pop(0)
        if isinstance(r, Exception):
            raise r
        return subprocess.CompletedProcess(cmd, r[1], r[0], "")
    bridge.subprocess.run = run
    return b


def feed(b, *events):
    rows = [{"seq": s, "type": t, "item": i, "title": "job", "session": "raft carti living", "message": "", "at": "now"}
            for s, t, i in events]
    b.api = lambda *_a, **_k: {"seq": rows[-1]["seq"], "events": rows}
    b.queue_events(rows[-1]["seq"])


def work(b, later=False):
    """Run the notifier until nothing is due; later = the 30 min have passed."""
    if later:
        for ev in b.notify_q.queue:
            ev["_retry_at"] = 0
    b.stop = Stop(b)
    b.notifier()


SENT = (stream(call("a"), answer("a"), result("The closest match was ..., delivered.")), 0)
LIMIT = (stream(result("You've hit your 5-hour limit", True)), 1)
REFUSED = (stream(call("a"), answer("a", ok=False), result("NOT FOUND")), 0)
real_run = subprocess.run
try:
    b = make(SENT)
    feed(b, (1, "sent", "q1"))
    work(b)
    check(len(b.prompts) == 1 and b.notify_q.empty(), "delivered: told once, not queued again")
    check('named "Raft cărți Living"' in b.prompts[0], "the prompt has the session's real name")

    b = make(LIMIT, SENT)
    feed(b, (1, "finished", "q1"))
    work(b)
    wait = b.notify_q.queue[0]["_retry_at"] - time.time()
    check(len(b.prompts) == 1 and 1700 < wait <= 1800, "usage limit: waits 30 min")
    work(b)
    check(len(b.prompts) == 1, "not tried again before that")
    work(b, later=True)
    check(len(b.prompts) == 2 and b.notify_q.empty(), "then delivered, once")

    for err in (OSError("no exe"), subprocess.TimeoutExpired("claude", 240)):
        b = make(err)
        feed(b, (1, "finished", "q1"))
        work(b)
        check(b.notify_q.qsize() == 1, f"{type(err).__name__}: tried again later")
    b = make(subprocess.TimeoutExpired("claude", 240, output=SENT[0].encode()))
    feed(b, (1, "finished", "q1"))
    work(b)
    check(b.notify_q.empty(), "timeout after the message went (output as bytes): not again")

    for outcome, run in (("failed", LIMIT), ("refused", REFUSED), ("no_session", (stream(result("NOT FOUND")), 0))):
        b = make(*[run] * 20)
        feed(b, (1, "finished", "q1"))
        for _ in range(20):
            work(b, later=True)
        check(len(b.prompts) == bridge.NOTIFY_TRIES[outcome] and b.notify_q.empty(),
              f"{outcome}: given up after {bridge.NOTIFY_TRIES[outcome]} tries")

    b = make(LIMIT, SENT, SENT)
    feed(b, (1, "sent", "q1"))
    work(b)
    feed(b, (2, "sent", "q2"), (3, "finished", "q1"))
    work(b, later=True)
    check(len(b.prompts) == 3 and b.notify_q.empty() and sum("FINISHED" in p for p in b.prompts) == 1
          and sum("(q1): SENT" in p for p in b.prompts) == 1, "a waiting 'sent' is dropped once the job finished, others stay")

    b = make(SENT)
    feed(b, (1, "sent", "q1"), (2, "started", "q1"))
    work(b)
    check(len(b.prompts) == 1 and "SENT" in b.prompts[0], "'started' right after 'sent' is skipped and doesn't outdate it")
    b = make(SENT, SENT)
    feed(b, (1, "sent", None), (2, "finished", None))
    work(b)
    check(len(b.prompts) == 2, "events without an item never outdate each other")
finally:
    subprocess.run = real_run

# ---------------------------------------------------------------- names
print("== session names")
def M(name, names):  # noqa: N802
    return claude_sessions.match(name, names, shortened=True)


check(claude_sessions.match("Lampa", SESSIONS) is None and claude_sessions.match("lampa 3d (V2)", SESSIONS) == SESSIONS[1],
      "the bridge's lookup: no guess from a shortened name (its session may be closed), case is fine")
check(M("Raft carti", SESSIONS) == SESSIONS[0], "no diacritics, shortened")
check(M("lampa", SESSIONS) == SESSIONS[1] and M("Lampa 3D (v2)", SESSIONS) == SESSIONS[1], "shortened, exact")
check(M("Lam", SESSIONS) is None and M("", SESSIONS) is None and M("Living", SESSIONS) is None,
      "half a word, nothing, another part of the name: no match")
check(M("Lampa", ["Lampa one", "Lampa two"]) is None and M("Lampa", ["Lampa", "Lampa two"]) == "Lampa",
      "several: none, unless one is exact")
check(M("x" * 80, ["x" * 90]) == "x" * 90, "a name the app cut at 80 characters")
with tempfile.TemporaryDirectory() as tmp:
    real = __import__("importlib").reload(claude_sessions).running
    rows = {"1": {"sessionId": "s1", "name": "Raft cărți", "kind": "interactive"}, "2": {"name": "bg", "kind": "bg"},
            "3": {"name": None}, "4": ["x"]}
    for n, row in rows.items():
        Path(tmp, n + ".json").write_text(json.dumps(row, ensure_ascii=False), encoding="utf-8")
    Path(tmp, "5.json").write_text("{", encoding="utf-8")
    check(real(tmp) == [{"id": "s1", "name": "Raft cărți"}], "reads Claude Code's list, skips the rest")
    check(real(os.path.join(tmp, "none")) == [], "no list -> no names")


def named(name, sessions, sid=None):
    claude_sessions.running = lambda folder=None: sessions
    os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
    if sid:
        os.environ["CLAUDE_CODE_SESSION_ID"] = sid
    try:
        with redirect_stderr(io.StringIO()):
            return pshare.session_name(name)
    except SystemExit as err:
        return f"exit: {err}"


rows = [{"id": str(n), "name": s} for n, s in enumerate(SESSIONS)]
check(named("Raft carti", rows) == SESSIONS[0], "pshare completes the name")
check(named("me", rows, "1") == SESSIONS[1], "pshare --session me")
check(named("me", rows).startswith("exit") and named("me", [], "1").startswith("exit"), "--session me outside a session is refused")
got = named("Garden", rows)
check(got.startswith("exit") and SESSIONS[0] in got, "an unknown name is refused with the running ones")
check(named("Garden", []) == "Garden" and named("", rows) == "", "no list: as given; \"\" clears it")

print()
print("FAILED: " + "; ".join(FAILS) if FAILS else "All notification tests passed.")
sys.exit(1 if FAILS else 0)
