"""Run with tests/run_tests.ps1. Offline tests for Printer Share 2.0 users/permissions against a throwaway
MariaDB (127.0.0.1:3399, root/testroot). Never touches the live app."""
import asyncio
import json
import pathlib
import sys
from datetime import timedelta
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "printer_share" / "app"
SCRATCH = Path(__file__).resolve().parent / ".scratch"
SCRATCH.mkdir(exist_ok=True)
sys.path.insert(0, str(APP))

import pymysql  # noqa: E402

SVC = {"host": "127.0.0.1", "port": 3399, "username": "root", "password": "testroot"}
root = pymysql.connect(host="127.0.0.1", port=3399, user="root", password="testroot", autocommit=True)
with root.cursor() as c:
    c.execute("DROP DATABASE IF EXISTS printer_share")
    c.execute("DROP USER IF EXISTS 'printer_share'@'%'")
root.close()

import db as dbmod  # noqa: E402
dbmod.CREDS_FILE = SCRATCH / "db.json"
if dbmod.CREDS_FILE.exists():
    dbmod.CREDS_FILE.unlink()
DB = dbmod._setup(SVC)

import auth as A  # noqa: E402

FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


print("== auth.py")
au = A.Auth(DB, "friend", "old-shared-pass", "Admin")
check(not au.admin_shadowed(), "fresh install: no user shadows the config login")
# A 2.0-era database: the friend's old shared login was copied into a user with the config's username.
DB.call(lambda cur: cur.execute("INSERT INTO users (username, name, pw_hash, role, enabled, created_at, created_by)"
                                " VALUES ('friend', 'Sam', %s, 'queue', 1, UTC_TIMESTAMP(), 'migration')",
                                (A.hash_password("old-shared-pass"),)))
check(au.admin_shadowed(), "config username now shadowed by the DB user")
p = au.check_login("Friend ", "old-shared-pass")
check(p and p["name"] == "Sam" and p["role"] == "queue" and not p["builtin"], "old login opens Sam's DB account (role queue)")
check(p["perms"] == {"history.annotate", "queue.edit"}, f"queue perms {p['perms']}")
check(au.check_login("friend", "wrong") is None, "wrong password refused")

# Owner changes the Configuration tab login -> built-in admin.
au = A.Auth(DB, "alex", "new-admin-pass-123", "Alex")
check(not au.admin_shadowed(), "new admin username not shadowed")
adm = au.check_login("alex", "new-admin-pass-123")
check(adm and adm["builtin"] and adm["perms"] == set(A.PERMS), "built-in admin logs in with all perms")
check(au.check_login("alex", "nope") is None, "admin wrong password refused")
check(au.check_login("friend", "old-shared-pass")["name"] == "Sam", "Sam still logs in")

# Sessions
tok = au.create_session(adm, "1.2.3.4", "UA")
pr, touched = au.resolve(tok, "1.2.3.4")
check(pr and pr["builtin"] and not touched, "admin session resolves")
check(au.resolve("garbage")[0] is None and au.resolve(None)[0] is None, "bad tokens refused")
au2 = A.Auth(DB, "alex", "changed-pass-xyz", "Alex")       # config password changed
check(au2.resolve(tok)[0] is None, "changing the config password logs the admin out")

sam = au.check_login("friend", "old-shared-pass")
t1 = au.create_session(sam, "5.6.7.8", "iPhone")
t2 = au.create_session(sam, "5.6.7.9", "Android")
check(au.resolve(t1)[0]["name"] == "Sam", "Sam session resolves")
sid1 = A.Auth.sid_of(t1)
DB.call(lambda cur: cur.execute("UPDATE sessions SET last_seen = last_seen - INTERVAL 1 HOUR WHERE id=%s", (sid1,)))
au.cache.clear()
pr, touched = au.resolve(t1, "9.9.9.9")
check(touched, "session older than TOUCH_S is touched (cookie re-sent)")
DB.call(lambda cur: cur.execute("UPDATE sessions SET last_seen = last_seen - INTERVAL 366 DAY WHERE id=%s", (sid1,)))
au.cache.clear()
check(au.resolve(t1)[0] is None, "session unused > 365 days expires")
DB.call(lambda cur: cur.execute("UPDATE sessions SET last_seen = last_seen - INTERVAL 300 DAY WHERE id=%s", (A.Auth.sid_of(t2),)))
au.cache.clear()
check(au.resolve(t2)[0] is not None, "session unused 300 days still valid (sliding, long)")

# Users
mum = au.create_user("mum", "Mum", "viewer", "abcd-efgh-jkmn", by="Alex")
try:
    au.create_user("mum", "Mum again", "viewer", "abcdefghij")
    check(False, "duplicate username refused")
except ValueError:
    check(True, "duplicate username refused")
try:
    au.create_user("MUM", "Mum again", "viewer", "abcdefghij")
    check(False, "duplicate username (case) refused")
except ValueError:
    check(True, "duplicate username (case) refused")
for args, what in ((("alex", "X", "viewer", "abcdefghij"), "admin username refused"),
                   (("x y", "X", "viewer", "abcdefghij"), "bad username refused"),
                   (("bob", "Bob", "viewer", "short"), "short password refused"),
                   (("bob", "Bob", "god", "abcdefghij"), "unknown role refused"),
                   (("bob", "", "viewer", "abcdefghij"), "empty name refused")):
    try:
        au.create_user(*args)
        check(False, what)
    except ValueError:
        check(True, what)
mp = au.check_login("mum", "abcd-efgh-jkmn")
check(mp and mp["perms"] == set(), "viewer has no change perms")
u = au.update_user(mum, role="viewer", add=["history.annotate", "bogus"], remove=[])
check(u["perms"] == ["history.annotate"] and u["add"] == ["history.annotate"], f"per-user add stored as delta {u['add']}")
u = au.update_user(mum, role="operator", add=[], remove=["print"])
check("print" not in u["perms"] and u["remove"] == ["print"], f"per-user remove {u['remove']}")
u = au.update_user(mum, role="admin")
check(set(u["perms"]) == set(A.PERMS), "admin role always all perms")
au.update_user(mum, role="viewer", add=[], remove=[])

tm1 = au.create_session(mp, "a", "a")
tm2 = au.create_session(mp, "b", "b")
mp1 = au.resolve(tm1)[0]
au.set_password(mum, "new-pass-123", keep_sid=mp1["sid"])
check(au.resolve(tm1)[0] is not None and au.resolve(tm2)[0] is None, "password change keeps this device, ends others")
check(au.check_login("mum", "new-pass-123") is not None and au.check_login("mum", "abcd-efgh-jkmn") is None, "new password works, old doesn't")
au.update_user(mum, enabled=False)
check(au.resolve(tm1)[0] is None, "disabling ends sessions at once")
check(au.check_login("mum", "new-pass-123") is None, "disabled user can't log in")
au.update_user(mum, enabled=True)
tm3 = au.create_session(au.check_login("mum", "new-pass-123"), "c", "c")
au.resolve(tm3)
au.update_user(mum, role="operator")
check("print" in au.resolve(tm3)[0]["perms"], "role change takes effect at once (cache cleared)")
check(len(au.sessions_of(mum)) == 1, "sessions_of lists devices")
n = au.end_sessions(mum, only=au.sessions_of(mum)[0]["id"])
check(n == 1 and au.resolve(tm3)[0] is None, "log out one device by its short id")
users = au.list_users()
check([x["name"] for x in users] == ["Mum", "Sam"], f"list_users {[x['name'] for x in users]}")
au.delete_user(mum)
check(au.get_user(mum) is None, "delete user")

au.audit(adm, "test", "detail", "1.1.1.1")
au.audit(None, "login failed", "x", "2.2.2.2")
rows = au.recent_audit()
check(rows[0]["action"] == "login failed" and rows[1]["who"] == "Alex", "audit rows newest first")
DB.call(lambda cur: cur.execute("UPDATE audit SET at = at - INTERVAL 400 DAY WHERE action='test'"))
check(au.prune()[1] == 1, "prune drops activity older than a year")
check(A.verify_password("x", "garbage") is False and A.verify_password("pw", A.hash_password("pw")), "hash/verify")


# ---------------------------------------------------------------- HTTP through server.py
print("== server.py (middleware + handlers, fake printer)")
OPTS = json.dumps({"username": "alex", "password": "changed-pass-xyz", "printer_ip": "1.1.1.1", "access_code": "x",
                   "entity_prefix": "p2s", "admin_name": "Alex"})
_orig = pathlib.Path.read_text
pathlib.Path.read_text = lambda self, *a, **k: OPTS if str(self).replace("\\", "/").endswith("/data/options.json") else _orig(self, *a, **k)
import server  # noqa: E402
pathlib.Path.read_text = _orig

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402


class FakeQueue:
    def __init__(self):
        self.calls = []

    def items(self):
        return [{"id": "q1", "title": "Cube", "status": "queued"}]

    def queued(self):
        return []

    def op(self, body, by, extra):
        self.calls.append((dict(body), by))
        if body.get("op") == "remove" and body.get("id") != "q1":
            raise KeyError("no such item")

    def request_print(self, iid, by="page"):
        self.calls.append(({"op": "print", "id": iid}, by))
        return {"id": iid, "title": "Cube"}

    def set_thumb(self, path, name, top=None):
        return 0

    def attach_files(self, match):
        return 0


class FakeNotes:
    def __init__(self):
        self.set_calls = []

    def set(self, i, t, by):
        self.set_calls.append((i, t, by))

    def text(self, i):
        return "t"


class FakeProjects:
    def view(self):
        return {}

    def ensure(self, name, by="page"):
        return "P1"

    def drop_unused(self, items):
        return []


class FakeHist:
    def __init__(self):
        self.queue = FakeQueue()
        self.notes = FakeNotes()
        self.projects = FakeProjects()

    def entries(self):
        return [{"id": "c1", "title": "Cube"}]

    async def _save_thumb(self, body):
        return None

    def queue_view(self):
        return {"queued": [], "printing": [], "done": []}

    async def publish(self, force=False):
        return None


async def http_tests():
    app = web.Application(middlewares=[server.auth_middleware])
    app["auth"] = A.Auth(DB, "alex", "changed-pass-xyz", "Alex")
    app["bridge_token"] = "T" * 64
    app["history"] = FakeHist()
    import zipfile
    from printfiles import PrintFiles
    share = SCRATCH / "share_auth"
    (share / "print_jobs").mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(share / "print_jobs" / "job.3mf", "w") as z:
        z.writestr("Metadata/plate_1.png", b"x")
    app["printfiles"] = PrintFiles(DB, share)
    for path, h in (("/login", server.login_page), ("/account", server.account_page), ("/api/me", server.me),
                    ("/api/account", server.account_get), ("/api/users", server.users_get), ("/logout", server.logout),
                    ("/", server.index), ("/account.js", server.drawer_file), ("/api/queue", server.queue_get)):
        app.router.add_get(path, h)
    app.router.add_post("/login", server.login_submit)
    for path, h in (("/api/account", server.account_post), ("/api/users", server.users_post), ("/api/note", server.note),
                    ("/api/queue", server.queue_op), ("/api/plate", server.plate), ("/api/autostart", server.autostart_op),
                    ("/api/run", server.run_op)):
        app.router.add_post(path, h)

    async def client():
        c = TestClient(TestServer(app))
        await c.start_server()
        return c

    async def login(c, u, p):
        r = await c.post("/login", data={"username": u, "password": p}, allow_redirects=False)
        return r.status, r.headers.get("Location"), r.cookies

    anon = await client()
    r = await anon.get("/", allow_redirects=False)
    check(r.status == 302 and r.headers["Location"] == "/login", "anonymous / -> /login")
    r = await anon.get("/api/me")
    check(r.status == 401, "anonymous API -> 401")
    r = await anon.get("/login", cookies={"ps_session": "old.cookie"})
    check(r.status == 200 and "ps_session" in r.cookies and r.cookies["ps_session"].value == "", "old 1.x cookie removed on /login")
    st, loc, _ = await login(anon, "alex", "nope")
    check(loc == "/login?e=1", "wrong admin password -> e=1")
    await anon.close()

    adm = await client()
    st, loc, ck = await login(adm, "Alex", "changed-pass-xyz")
    sid_cookie = ck.get("ps_sid")
    check(loc == "/" and sid_cookie is not None, "admin login sets ps_sid")
    check(int(sid_cookie["max-age"]) == 400 * 86400 and sid_cookie["httponly"], f"cookie max-age {sid_cookie['max-age']} + httponly")
    me = await (await adm.get("/api/me")).json()
    check(me["builtin"] and "users.manage" in me["perms"], "admin /api/me")
    r = await adm.get("/account")
    body = await r.text()
    check(r.status == 200 and "account.js?v=" in body and "account.css?v=" in body, "/account served with fingerprinted files")
    r = await adm.get("/")
    check("me-link" in await r.text(), "index has the account link")
    # Users API
    r = await adm.post("/api/users", json={"op": "create", "username": "Bunica", "name": "Bunica", "role": "viewer",
                                            "password": "abcd-efgh-jkmn", "perms": ["history.annotate"]})
    check(r.status == 200, f"create user via API ({r.status} {await r.text()})")
    data = await (await adm.get("/api/users")).json()
    b = next(u for u in data["users"] if u["username"] == "bunica")
    check(b["perms"] == ["history.annotate"] and b["add"] == ["history.annotate"], "ticks stored as delta vs role")
    check(data["admin"]["username"] == "alex" and not data["admin"]["shadowed"], "admin info in /api/users")
    check(any(a["action"] == "user added" for a in data["audit"]), "activity logs user added")
    r = await adm.post("/api/users", json={"op": "create", "username": "x", "name": "X", "role": "viewer", "password": "abcdefghij"})
    check(r.status == 400, "1-char username refused (400)")
    r = await adm.post("/api/users", data="op=create", headers={"Content-Type": "application/x-www-form-urlencoded"})
    check(r.status == 415, "form posts refused (JSON only)")

    viewer = await client()
    st, loc, _ = await login(viewer, "bunica", "abcd-efgh-jkmn")
    check(loc == "/", "new user logs in")
    r = await viewer.get("/api/users")
    check(r.status == 403, "non-admin can't list users")
    r = await viewer.post("/api/users", json={"op": "delete", "id": b["id"]})
    check(r.status == 403, "non-admin can't change users")
    r = await viewer.post("/api/queue", json={"op": "add", "title": "x"})
    check(r.status == 403, "viewer+annotate can't add to queue")
    r = await viewer.post("/api/plate", json={"clear": True})
    check(r.status == 403, "viewer can't mark the plate")
    r = await viewer.post("/api/autostart", json={"op": "set", "on": True})
    check(r.status == 403, "viewer can't switch auto-start")
    r = await viewer.post("/api/run", json={"id": "c1", "op": "delete"})
    check(r.status == 403, "viewer can't delete runs")
    r = await viewer.post("/api/note", json={"id": "c1", "text": "nice"})
    check(r.status == 200 and app["history"].notes.set_calls[-1] == ("c1", "nice", "Bunica"), "annotate tick allows notes, by = name")
    r = await viewer.get("/api/account")
    acc = await r.json()
    check(len(acc["sessions"]) == 1 and acc["sessions"][0]["current"], "own devices list, current marked")
    r = await viewer.post("/api/account", json={"op": "password", "current": "wrong", "new": "abcdefghijk"})
    check(r.status == 403, "password change needs the current password")
    r = await viewer.post("/api/account", json={"op": "password", "current": "abcd-efgh-jkmn", "new": "short"})
    check(r.status == 400, "short new password refused")

    # Second device for bunica, then admin changes her role to operator.
    dev2 = await client()
    await login(dev2, "bunica", "abcd-efgh-jkmn")
    r = await viewer.post("/api/account", json={"op": "password", "current": "abcd-efgh-jkmn", "new": "brand-new-pass"})
    check(r.status == 200, "own password change ok")
    r = await dev2.get("/api/me")
    check(r.status == 401, "other device logged out after password change")
    r = await viewer.get("/api/me")
    check(r.status == 200, "this device stays logged in")

    r = await adm.post("/api/users", json={"op": "update", "id": b["id"], "role": "operator",
                                            "perms": A.ROLES["operator"]["perms"]})
    check(r.status == 200, "admin changes role to operator")
    me = await (await viewer.get("/api/me")).json()
    check("print" in me["perms"], "role change reaches the logged-in user at once")
    r = await viewer.post("/api/queue", json={"op": "add", "title": "Box", "file": r"C:\evil.3mf", "session": "s", "by": "fake"})
    call, by = app["history"].queue.calls[-1]
    check(r.status == 200 and "file" not in call and "session" not in call and "by" not in call and by == "Bunica",
          "page add: file/session/by stripped, by = user name")
    r = await viewer.post("/api/queue", json={"op": "remove", "id": "nope"})
    check(r.status == 404, "queue op after permission check reaches the store (404 for unknown id)")

    # Queue role can't print.
    sam = await client()
    await login(sam, "friend", "old-shared-pass")
    r = await sam.post("/api/queue", json={"op": "print", "id": "q1"})
    check(r.status == 403, "queue role can't press ▶")
    r = await sam.post("/api/queue", json={"op": "edit", "id": "q1", "file": r"C:\evil.3mf"})
    call, by = app["history"].queue.calls[-1]
    check(r.status == 200 and "file" not in call and by == "Sam", "queue role edit: file stripped")

    # Token (pshare): keeps file, can't print, can't touch users.
    tokh = {"X-Bridge-Token": "T" * 64}
    tc = await client()
    r = await tc.post("/api/queue", json={"op": "add", "title": "Job", "file": "print_jobs/job.3mf", "session": "s1"},
                      headers={**tokh, "X-Bridge-Host": "PC-1"})
    call, by = app["history"].queue.calls[-1]
    check(r.status == 200 and call.get("file") == "print_jobs/job.3mf" and by == "claude" and call.get("session_host") == "PC-1",
          "token add keeps a share file and the session's computer, by = claude")
    n = len(app["history"].queue.calls)
    r = await tc.post("/api/queue", json={"op": "add", "title": "Job", "file": r"E:\Bambu\print_jobs\job.3mf"}, headers=tokh)
    check(r.status == 400 and "share" in await r.text() and len(app["history"].queue.calls) == n,
          "2.10: a computer's own path is refused (pshare copies it to the share first)")
    r = await tc.post("/api/queue", json={"op": "add", "title": "Job", "file": "print_jobs/nope.3mf"}, headers=tokh)
    check(r.status == 400 and "not on HA's share" in await r.text(), "a share file that isn't there is refused")
    r = await tc.post("/api/queue", json={"op": "add", "title": "Job", "file": "../etc/x.3mf"}, headers=tokh)
    check(r.status == 400, "no way out of the share")
    r = await viewer.post("/api/queue", json={"op": "add", "title": "Box", "session_host": "fake"})
    check("session_host" not in app["history"].queue.calls[-1][0], "the page can't set session_host")
    r = await tc.post("/api/queue", json={"op": "print", "id": "q1"}, headers=tokh)
    check(r.status == 403, "token can't press ▶")
    r = await tc.get("/api/users", headers=tokh)
    check(r.status == 401, "token can't use /api/users (needs a session)")
    r = await tc.post("/api/queue", json={"op": "add", "title": "Job"}, headers={**tokh, "CF-Connecting-IP": "8.8.8.8"})
    check(r.status == 401, "token through Cloudflare ignored")

    # Admin guards
    r = await adm.post("/api/users", json={"op": "update", "id": b["id"], "enabled": False})
    check(r.status == 200, "admin blocks a user")
    r = await viewer.get("/api/me")
    check(r.status == 401, "blocked user is logged out at once")
    st, loc, _ = await login(viewer, "bunica", "brand-new-pass")
    check(loc == "/login?e=1", "blocked user can't log in")

    # A DB admin can't lock themselves out.
    r = await adm.post("/api/users", json={"op": "create", "username": "alex2", "name": "Alex 2", "role": "admin",
                                            "password": "abcdefghijkl"})
    a2 = await client()
    await login(a2, "alex2", "abcdefghijkl")
    me2 = await (await a2.get("/api/me")).json()
    r = await a2.post("/api/users", json={"op": "update", "id": me2["id"], "role": "viewer", "perms": []})
    check(r.status == 400, "admin can't take away own user management")
    r = await a2.post("/api/users", json={"op": "delete", "id": me2["id"]})
    check(r.status == 400, "admin can't delete themselves")
    r = await a2.post("/api/users", json={"op": "delete", "id": b["id"]})
    check(r.status == 200, "DB admin can delete another user")

    # Logout
    r = await adm.get("/logout", allow_redirects=False)
    check(r.status == 302, "logout")
    r = await adm.get("/api/me")
    check(r.status == 401, "after logout the session is gone")
    acts = [a["action"] for a in app["auth"].recent_audit()]
    for want in ("login", "login failed", "logout", "user changed", "password changed", "queue add", "comment"):
        check(want in acts, f"activity has '{want}'")
    for c in (viewer, dev2, sam, tc, a2):
        await c.close()
    await adm.close()



asyncio.run(http_tests())
print(f"\n{len(FAILS)} failure(s)" + (": " + "; ".join(FAILS) if FAILS else ""))
sys.exit(1 if FAILS else 0)
