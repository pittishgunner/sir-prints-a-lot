"""Run with tests/run_tests.ps1. Offline tests for projects (2.4): the store (names, links, hand-made "no project",
stars, renames, clean-up), queue items naming a project, runs joining their queue item's project, schema v6 and the
HTTP routes. Throwaway MariaDB on 127.0.0.1:3399 (root/testroot); never the live app or its data."""
import asyncio
import json
import pathlib
import sys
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

FAILS = []


def check(cond, what):
    print(("  ok   " if cond else "  FAIL ") + what)
    if not cond:
        FAILS.append(what)


def refused(fn, exc, what):
    try:
        fn()
        check(False, what)
    except exc:
        check(True, what)


tables = lambda: DB.call(lambda cur: (cur.execute("SHOW TABLES"), {r[0] for r in cur.fetchall()})[1])  # noqa: E731

# ---------------------------------------------------------------- schema
print("== schema v6")
DB = dbmod._setup(SVC)
check(DB.kv_get("schema_version") == dbmod.SCHEMA_VERSION >= 6, "fresh database is the current schema (6+)")
check({"projects", "print_projects"} <= tables(), "fresh database has projects + print_projects")
DB.call(lambda cur: (cur.execute("DROP TABLE projects"), cur.execute("DROP TABLE print_projects")))
DB.kv_set("schema_version", 5)
DB = dbmod._setup(SVC)
check({"projects", "print_projects"} <= tables() and DB.kv_get("schema_version") == dbmod.SCHEMA_VERSION, "2.3 database (v5) gets the project tables")

import stores  # noqa: E402
stores.use(DB)
import history as H  # noqa: E402

# ---------------------------------------------------------------- store
print("== Projects store")
pr = stores.Projects()
p1 = pr.ensure("Gridfinity  drawer", "claude")
check(p1 == "P1" and pr.projects()["P1"]["name"] == "Gridfinity drawer", "ensure makes P1, spaces tidied")
check(pr.ensure("gridfinity DRAWER") == "P1", "same name in another case -> the same project")
p2 = pr.ensure("AMS dry pods")
check(p2 == "P2", "a second name -> P2")
refused(lambda: pr.ensure("   "), ValueError, "empty name refused")
check(len(pr.ensure("x" * 200)) and max(len(p["name"]) for p in pr.projects().values()) == 80, "long names cut to 80")

pr.assign(["c100", "l100"], "P1", "alex")
check(pr.of("c100") == "P1" and pr.of("l100") is None and pr.of("x", "c100") == "P1", "assign stores the main id")
row = DB.call(lambda cur: (cur.execute("SELECT project_id, by_who FROM print_projects WHERE print_id='c100'"), cur.fetchone())[1])
check(row == ("P1", "alex"), f"print_projects row records who {row}")
pr.assign(["l200"], "P2")
check(pr.of("c200", "l200") == "P2", "a print known only by its local id is found when the cloud id appears")
pr.assign(["c100"], None, "alex")
check(pr.of("c100") is None and pr.known("c100"), "taken out by hand: no project, but remembered")
check(pr.link({"c100": "P1", "c300": "P1"}) == 1 and pr.of("c300") == "P1" and pr.of("c100") is None,
      "automatic link skips prints taken out by hand, links new ones")
check(pr.link({"c300": "P2"}) == 0 and pr.of("c300") == "P1", "automatic link never moves a linked print")
by = DB.call(lambda cur: (cur.execute("SELECT by_who FROM print_projects WHERE print_id='c300'"), cur.fetchone()[0])[1])
check(by == "queue", "automatic links are by 'queue'")
refused(lambda: pr.assign(["c400"], "P99"), KeyError, "unknown project refused")

pr.star("P1", True)
check(pr.view()["P1"].get("starred") is True and "starred" not in pr.view()["P2"], "star a project")
pr.star("P1", False)
check("starred" not in pr.view()["P1"], "unstar")
refused(lambda: pr.rename("P1", "ams DRY pods"), ValueError, "rename onto another project's name refused")
pr.rename("P1", "Gridfinity drawer v2")
check(pr.view()["P1"]["name"] == "Gridfinity drawer v2", "rename")

gone = pr.drop_unused([{"id": "q1", "project": "P2"}])
check(gone == ["P3"] and {"P1", "P2"} <= set(pr.projects()), f"only the unused project is removed {gone}")
pr.assign(["c300"], None)
check(pr.drop_unused([{"id": "q1", "project": "P2"}]) == ["P1"] and pr.of("c300") is None,
      "its last print taken out: the project goes")
pr2 = stores.Projects()
check(pr2.load() == pr.load(), "a fresh store reads the same data back from MariaDB")

# ---------------------------------------------------------------- queue + automatic links
print("== queue items and their runs")
q = stores.Queue()
q.op({"op": "add", "title": "riser_01", "project": "P2"}, "claude")
q.op({"op": "add", "title": "riser_02"}, "claude")
items = q.items()
check(items[0].get("project") == "P2" and "project" not in items[1], "add with / without project")
q.op({"op": "edit", "id": items[1]["id"], "project": "P2"})
check(q.items()[1].get("project") == "P2", "edit sets a project")
q.op({"op": "edit", "id": items[1]["id"], "project": ""})
check("project" not in q.items()[1], "edit with '' removes it")

h = H.History.__new__(H.History)
h.queue, h.projects = q, pr
first = q.items()[0]["id"]
q.write(lambda d: d["items"][0].update(status="done", started="2026-11-25T10:00:00+00:00"))
entries = [{"id": "c500", "local_id": "l500", "start": "2026-11-25T10:00:30+00:00"},
           {"id": "c501", "start": "2026-11-25T10:20:00+00:00"},
           {"id": "c502", "start": "2026-11-25T13:00:00+00:00"}]
h._link_projects(entries)
check(pr.of("c500") == "P2" and pr.of("c501") is None, "the run that started with the item joins its project (closest start)")
q.op({"op": "requeue", "id": first})
check(q.items()[0].get("past_starts") == ["2026-11-25T10:00:00+00:00"] and "started" not in q.items()[0],
      "requeue keeps the old start")
q.write(lambda d: d["items"][0].update(status="done", started="2026-11-25T13:00:10+00:00"))
pr.assign(["c500"], None)            # someone took the first run out by hand
h._link_projects(entries)
check(pr.of("c502") == "P2" and pr.of("c500") is None, "the reprint joins too; the hand-made 'no project' stays")
h._link_projects([{"id": "c600", "start": "2026-11-26T09:00:00+00:00"}])
check(pr.of("c600") is None, "runs far from any start stay out")


# ---------------------------------------------------------------- HTTP
print("== server.py routes")
OPTS = json.dumps({"username": "alex", "password": "pw-123456789", "printer_ip": "1.1.1.1", "access_code": "x",
                   "entity_prefix": "p2s", "admin_name": "Alex"})
_orig = pathlib.Path.read_text
pathlib.Path.read_text = lambda self, *a, **k: OPTS if str(self).replace("\\", "/").endswith("/data/options.json") else _orig(self, *a, **k)
import server  # noqa: E402
pathlib.Path.read_text = _orig
import auth as A  # noqa: E402
from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402
from printfiles import PrintFiles  # noqa: E402


class Hist:
    """What the project and queue routes use."""

    def __init__(self):
        self.queue, self.projects = q, pr
        self.raw = [{"id": "c700", "local_id": "l700", "title": "riser_03", "start": "2026-11-25T15:00:00+00:00", "result": "finish"},
                    {"id": "c701", "title": "dustcover", "start": "2026-11-25T16:00:00+00:00", "result": "finish"}]

    def entries(self):
        out = []
        for e in self.raw:
            e = dict(e)
            p = self.projects.of(e["id"], e.get("local_id"))
            if p:
                e["project"] = p
            out.append(e)
        return out

    def queue_view(self):
        return {**self.queue.view(), "total_s": 0, "unknown": 0}

    async def publish(self, force=False):
        return None


async def http_tests():
    app = web.Application(middlewares=[server.auth_middleware])
    app["auth"] = au = A.Auth(DB, "alex", "pw-123456789", "Alex")
    app["bridge_token"] = "T" * 64
    app["history"] = Hist()
    app["printfiles"] = PrintFiles(DB, SCRATCH / "share")
    app.router.add_post("/login", server.login_submit)
    app.router.add_get("/api/projects", server.projects_get)
    app.router.add_post("/api/project", server.project_op)
    app.router.add_post("/api/queue", server.queue_op)
    TOK = {"X-Bridge-Token": "T" * 64}

    c = TestClient(TestServer(app))
    await c.start_server()
    r = await c.post("/api/project", json={"op": "star", "id": "P2", "on": True})
    check(r.status in (401, 403), f"not logged in: refused ({r.status})")
    await c.post("/login", data={"username": "alex", "password": "pw-123456789"}, allow_redirects=False)

    r = await c.post("/api/project", json={"op": "assign", "print": "l700", "project": "Gridfinity drawer"})
    body = await r.json()
    new = next((k for k, v in body.get("projects", {}).items() if v["name"] == "Gridfinity drawer"), None)
    check(r.status == 200 and new and pr.of("c700") == new, f"page: assign by local id makes the project, links the main id ({new})")
    r = await c.post("/api/project", json={"op": "assign", "print": "c999", "project": "X"})
    check(r.status == 404, "unknown print -> 404")
    r = await c.post("/api/project", json={"op": "star", "id": new, "on": True})
    check(r.status == 200 and (await r.json())["projects"][new].get("starred"), "page: star a project")
    r = await c.post("/api/project", json={"op": "rename", "id": new, "name": "AMS dry pods"})
    check(r.status == 400, "rename onto an existing name -> 400")
    r = await c.post("/api/project", json={"op": "star", "id": "P77", "on": True})
    check(r.status == 404, "unknown project -> 404")
    r = await c.post("/api/project", json={"op": "nope"})
    check(r.status == 400, "bad op -> 400")

    r = await c.post("/api/queue", json={"op": "add", "title": "riser_04", "project": "gridfinity DRAWER"})
    body = await r.json()
    added = next(i for i in body["queued"] if i["title"] == "riser_04")
    check(r.status == 200 and added.get("project") == new and new in body["projects"], "page: queue add by name -> existing project")
    check(all("session" not in i and "file" not in i for i in body["queued"]), "queue payload still hides session and file")
    r = await c.post("/api/queue", json={"op": "add", "title": "box", "project": "Kitchen boxes"})
    kb = next(k for k, v in (await r.json())["projects"].items() if v["name"] == "Kitchen boxes")
    box = next(i for i in q.items() if i["title"] == "box")
    r = await c.post("/api/queue", json={"op": "remove", "id": box["id"]})
    check(kb not in (await r.json())["projects"], "removing the only item of a project removes the project")

    r = await c.post("/api/project", json={"op": "assign", "print": "c700", "project": ""})
    r = await c.get("/api/projects", headers=TOK)
    body = (await r.json())["projects"]
    check(new in body and [x["title"] for x in body[new]["queue"]] == ["riser_04"] and body[new]["prints"] == [],
          "pshare: projects lists prints and queue items; a project with a queue item stays")
    r = await c.post("/api/project", json={"op": "assign", "print": "c701", "project": "Dustcovers"}, headers=TOK)
    check(r.status == 200 and pr.of("c701"), "pshare: assign with the token")
    acts = [a["action"] for a in au.recent_audit()]
    check("project assign" in acts and "project star" in acts, f"activity log has project ops {acts[:4]}")
    await c.close()


asyncio.run(http_tests())
print(f"\n{len(FAILS)} failure(s)" + (": " + "; ".join(FAILS) if FAILS else ""))
sys.exit(1 if FAILS else 0)
