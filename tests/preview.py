"""Local preview of the login + account pages on http://127.0.0.1:8799 (test DB on :3399; run_tests.ps1 -Preview)."""
import json
import pathlib
import sys
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "printer_share" / "app"
SCRATCH = Path(__file__).resolve().parent / ".scratch"
SCRATCH.mkdir(exist_ok=True)
sys.path.insert(0, str(APP))
import db as dbmod  # noqa: E402
dbmod.CREDS_FILE = SCRATCH / "db.json"
DB = dbmod._setup({"host": "127.0.0.1", "port": 3399, "username": "root", "password": "testroot"})
import auth as A  # noqa: E402

OPTS = json.dumps({"username": "alex", "password": "changed-pass-xyz", "printer_ip": "1.1.1.1", "access_code": "x",
                   "entity_prefix": "p2s", "admin_name": "Alex"})
_orig = pathlib.Path.read_text
pathlib.Path.read_text = lambda self, *a, **k: OPTS if str(self).replace("\\", "/").endswith("/data/options.json") else _orig(self, *a, **k)
import server  # noqa: E402
pathlib.Path.read_text = _orig
from aiohttp import web  # noqa: E402

app = web.Application(middlewares=[server.auth_middleware])
app["auth"] = A.Auth(DB, "alex", "changed-pass-xyz", "Alex")
app["bridge_token"] = "T" * 64
for path, h in (("/login", server.login_page), ("/account", server.account_page), ("/api/me", server.me),
                ("/api/account", server.account_get), ("/api/users", server.users_get), ("/logout", server.logout),
                ("/account.js", server.drawer_file), ("/account.css", server.drawer_file),
                ("/manifest.webmanifest", server.manifest), ("/pwa/{name}", server.pwa_file)):
    app.router.add_get(path, h)
app.router.add_get("/", lambda r: web.HTTPFound("/account"))
app.router.add_post("/login", server.login_submit)
app.router.add_post("/api/account", server.account_post)
app.router.add_post("/api/users", server.users_post)
web.run_app(app, host="127.0.0.1", port=8799)
