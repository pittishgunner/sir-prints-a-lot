r"""Sir prints-a-lot (code name Printer Share): a password-protected page for one 3D printer, for family and friends.

Who: users and roles live in MariaDB (auth.py); the Configuration tab's login is
the built-in admin. /account is everyone's own page (password, devices) and,
for admins, user management + the activity log. What a user may change is
checked per route (ROUTE_PERMS, queue_op per op); seeing everything below is
the base every logged-in user has. Sessions slide (stay logged in while used).

What a logged-in user can reach:
  /                 the page itself
  /account          own account; users + activity for admins (/api/account, /api/users)
  /api/me           who am I, what may I do (also in /api/status as "me")
  /api/status       a fixed list of printer fields read from Home Assistant
  /api/cover        the current print's cover image
  /api/history      print history and statistics (see history.py)
  /api/filament     filament stock, spending and usage per product (Filament drawer), and the
                    orders with every line and price (2.8, orders.py: "orders" {orders, prices})
  POST /api/note    set/clear the comment on a past print (see stores.py)
  POST /api/run     delete/restore a past run (hidden from the list, costs kept)
  /api/queue        "Up next" list (GET; POST changes it), see stores.py
  POST /api/queue/upload  a .3mf picked on the page (2.13, perm queue.upload): queued, but held until
                    someone who may print presses OK ({"op": "approve"}), see uploads.py
  POST /api/plate   mark the build plate cleared / not cleared (HA helper)
  POST /api/plate/wash  the plate was washed just now {note?} (perm print; plate.py). The wash
                    status ("Plate washed X h / N plates ago", due) is in /api/status as "plate_wash"
  POST /api/autostart  auto-start switch on/off, cancel a countdown (see autostart_* below)
  /api/bridge/...   the print bridge on the PC (token, LAN only), see bridge_* below
  POST /api/fav     star / unstar a past print
  /api/projects     projects (2.4: plates that belong together) with their prints and queue items
  POST /api/project put a past print in a project / take it out, star or rename a project
                    (a queue item's project: /api/queue add/edit "project" = a name)
  POST /api/spool   set a spool's grams left (a correction in its ledger, history.py), or
                    {op: load|unload, spool, slot} from the AMS card's slot menu (2.12.1)
  GET  /api/spool   spools a slot can be given (spools.manage)
  POST /api/grams   set the grams a past print really used (overrides planned x progress)
  POST /api/swap    answer a swap question {id, answer} (spools.manage; swaps.py). The open
                    questions are in /api/status as "swaps" for people who may answer them
  /api/admin/...    Claude sessions via tools/pshare (token, LAN only): queue with
                    file/session, spools (GET/POST), nozzles (GET/POST), swaps (GET/POST), orders (GET/POST), prints,
                    import/print (one print from another printer app, tools/import_app), plate (GET: washes,
                    status, reminders; POST {op: wash, at?, note?, plate?} | {op: delete, id}). The same token also
                    opens every other /api/ endpoint (except pressing print).
Data lives in MariaDB (db.py), read-only JSON copies in /config/printer_share/export.

Print bridge: a script on a PC or Mac that runs Bambu Studio (the repo's
bridge/). A queue item's "Print" button records a request; a bridge polls
/api/bridge/next, copies the item's 3MF from HA's share to its own disk, opens
it in its own Studio window, slices, reads the Send dialog, presses Send and
reports each step. Studio signs the command itself, so the printer stays in
cloud mode. A bridge authenticates with the token in
/config/printer_share/bridge_token.txt (created here; the computer reads it over
Samba) and only from the LAN (no Cloudflare header).
Print files (2.10, printfiles.py): queue items name a .3mf on HA's share
("print_jobs/x.3mf"), which the app reads itself (details, previews, re-prints),
so ANY online bridge can print any item: several computers may run one, each
known by its host name (BRIDGES). A bridge older than BRIDGE_MIN, or one that
can't reach the share, gets no jobs.
  /api/graph        recorder history of temperatures, AMS humidity and plug power (sparklines, charts)
  /api/thumb/NAME   a history thumbnail
  /api/files        the shared print files (see files.py)
  /api/file/PATH    download one shared file
  /api/ws           the printer camera (MSE/HLS only), proxied to go2rtc
  /api/hls/...      HLS segments for Safari/iOS, proxied to go2rtc
  /video-*.js       go2rtc's player scripts (shipped in www/, 2.6.1)

Camera: this app's go2rtc is the ONLY thing that connects to the printer's
camera. It re-streams over RTSP on the host loopback (rtsp://127.0.0.1:18556/
printer, host network), and Home Assistant's dashboards use a Generic Camera
reading that, so the printer serves one connection however many people watch.
(HA's own go2rtc can't be tapped: its API isn't reachable from apps and it
doesn't publish the camera under its entity name.) The go2rtc API listens on
127.0.0.1 only and is limited to the stream paths (WebSocket, HLS).
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import sys
import time
import zipfile
from datetime import datetime
from html import escape as html_escape
from pathlib import Path
from urllib.parse import quote

import aiohttp
from aiohttp import WSMsgType, web

import auth as authmod
import db as dbmod
import stores
from files import SharedFiles
from history import History, NOZZLE_STEADY
from printfiles import PrintFiles, is_share_path
from plate import Plate
import makerworld
import mwfiles
import uploads
from swaps import Swaps

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("printer_share")

OPTIONS = json.loads(Path("/data/options.json").read_text())
# The built-in admin's login (Configuration tab); other users are in MariaDB.
USERNAME = OPTIONS.get("username", "").strip()
PASSWORD = OPTIONS.get("password", "")
ADMIN_NAME = (OPTIONS.get("admin_name") or "Admin").strip()
# The page's name (tab title, login page, home-screen app); option site_name (2.6).
DEFAULT_SITE_NAME = "Sir prints-a-lot"
SITE_NAME = (OPTIONS.get("site_name") or DEFAULT_SITE_NAME).strip()[:40]
PRINTER_IP = OPTIONS.get("printer_ip", "").strip()
ACCESS_CODE = OPTIONS.get("access_code", "")
PREFIX = OPTIONS.get("entity_prefix", "").strip()
END_TIME_ENTITY = (OPTIONS.get("end_time_entity") or "sensor.p2s_end_time_stable").strip()
# The printer's smart plug (Zigbee, power monitoring) - not part of the Bambu
# integration, so it has its own entity id.
POWER_ENTITY = (OPTIONS.get("power_entity") or "sensor.3d_printer_plug_power").strip()
PLATE_ENTITY = (OPTIONS.get("plate_entity") or "input_boolean.printer_plate_clear").strip()
# Auto-start (1.19): the switch and the phone's Cancel button live in Home Assistant
# (automation "3D Printer - Auto-start countdown" sends the notification).
AUTOSTART_ENTITY = (OPTIONS.get("autostart_entity") or "input_boolean.printer_auto_start").strip()
AUTOSTART_CANCEL_ENTITY = (OPTIONS.get("autostart_cancel_entity") or "input_button.printer_auto_start_cancel").strip()
AUTOSTART_SECONDS = 30

HA_API = "http://supervisor/core/api"

BRIDGE_TOKEN_FILE = Path("/homeassistant/printer_share/bridge_token.txt")
# Print bridges (2.10): host name -> {"seen", "version", "studio", "share": bool}. More
# than one computer may run a bridge; any of them that is online, recent enough
# and reaches the share takes the next print.
BRIDGES: dict[str, dict] = {}
BRIDGE = {"plate_auto": None, "watcher": None}     # the camera's last "empty"; the host that watches the plate
BRIDGE_ONLINE_S = 90
BRIDGE_MIN = (1, 6)
# Folder on HA's share for queued print files (printfiles.py); the downloads folder comes second.
PRINT_FOLDER = (OPTIONS.get("print_folder") or "print_jobs").strip().strip("/\\") or "print_jobs"
# MakerWorld downloads (2.11): profiles made for this printer ("P2S", as MakerWorld names it);
# 2.11.2: profiles for another printer too, converted by the print bridge (bridge/convert_3mf.py).
PRINTER_MODEL = (OPTIONS.get("printer_model") or "P2S").strip() or "P2S"
# Bambu Studio's name of it, where it isn't "Bambu Lab <MakerWorld's name>".
STUDIO_MODELS = {"X1C": "Bambu Lab X1 Carbon", "A1M": "Bambu Lab A1 mini", "A1 MINI": "Bambu Lab A1 mini"}
STUDIO_MODEL = STUDIO_MODELS.get(PRINTER_MODEL.upper(), f"Bambu Lab {PRINTER_MODEL}")
BRIDGE_CONVERT = (1, 6, 6)
SHARE = Path("/share")
MW_DIR = f"{PRINT_FOLDER}/makerworld"         # <profile instance id>/<file per plate> + index.json
UPLOAD_DIR = f"{PRINT_FOLDER}/uploads"         # <upload id>/<file per plate>: files sent from the page (2.13)
COLORS_DIR = f"{PRINT_FOLDER}/.colors"         # <item id>/<file name>: recoloured copies the bridges print


def bridge_token() -> str:
    try:
        tok = BRIDGE_TOKEN_FILE.read_text().strip()
        if len(tok) >= 32:
            return tok
    except OSError:
        pass
    tok = secrets.token_hex(32)
    BRIDGE_TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    BRIDGE_TOKEN_FILE.write_text(tok + "\n")
    return tok


def num_option(key: str) -> float | None:
    try:
        return float(OPTIONS.get(key))
    except (TypeError, ValueError):
        return None

HA_TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
APP_VERSION = os.environ.get("APP_VERSION") or None   # Dockerfile: from the Supervisor's BUILD_VERSION
GO2RTC_PORT = 18766  # host network: avoid 1984 (Frigate) and HA's 11984
GO2RTC = f"http://127.0.0.1:{GO2RTC_PORT}"
# RTSP re-stream for Home Assistant's Generic Camera, on the host's loopback
# only: rtsp://127.0.0.1:18556/printer
RTSP_OUT = "127.0.0.1:18556"
GO2RTC_CONFIG = Path("/tmp/go2rtc.yaml")
STREAM = "printer"
PORT = 8766
WWW = Path(__file__).parent / "www"

COOKIE = "ps_sid"
OLD_COOKIE = "ps_session"            # 1.x single-login cookie, removed on sight
# Browsers cap cookies at 400 days; the cookie is re-sent whenever the session
# is used (auth.TOUCH_S), so it never runs out while someone opens the app.
COOKIE_MAX_AGE = 400 * 24 * 3600
MAX_FAILS = 5
FAIL_WINDOW = 15 * 60

# The only Home Assistant entities (and attributes) this app will ever read.
# key -> (entity_id, attributes to include). With attributes, the value sent to
# the browser is {"state": ..., attr: ...}; without, it is just the state.
TRAY_ATTRS = ("name", "type", "color", "remain", "remaining_weight_g", "active", "empty")
FIELDS = {
    "printer_name": (f"sensor.{PREFIX}_printer_name", None),
    "task_name": (f"sensor.{PREFIX}_task_name", None),
    "print_status": (f"sensor.{PREFIX}_print_status", None),
    "current_stage": (f"sensor.{PREFIX}_current_stage", None),
    "progress": (f"sensor.{PREFIX}_print_progress", None),
    "layer": (f"sensor.{PREFIX}_current_layer", None),
    "total_layers": (f"sensor.{PREFIX}_total_layer_count", None),
    "remaining_hours": (f"sensor.{PREFIX}_remaining_time", None),
    "start_time": (f"sensor.{PREFIX}_start_time", None),
    # The integration's end_time briefly jumps to the start time every ~5 min,
    # so the page uses a stable template helper while printing and the raw
    # sensor only for "finished at".
    "end_time": (END_TIME_ENTITY, None),
    "end_time_raw": (f"sensor.{PREFIX}_end_time", None),
    "nozzle": (f"sensor.{PREFIX}_nozzle_temperature", None),
    "nozzle_target": (f"sensor.{PREFIX}_nozzle_target_temperature", None),
    "bed": (f"sensor.{PREFIX}_bed_temperature", None),
    "bed_target": (f"sensor.{PREFIX}_bed_target_temperature", None),
    "chamber": (f"sensor.{PREFIX}_chamber_temperature", None),
    "filament": (f"sensor.{PREFIX}_active_tray", None),
    "weight": (f"sensor.{PREFIX}_print_weight", None),
    "length": (f"sensor.{PREFIX}_print_length", None),
    "bed_type": (f"sensor.{PREFIX}_print_bed_type", None),
    "nozzle_size": (f"sensor.{PREFIX}_nozzle_size", None),
    "nozzle_type": (f"sensor.{PREFIX}_nozzle_type", None),
    "speed": (f"sensor.{PREFIX}_speed_profile", ("modifier",)),
    "skipped": (f"sensor.{PREFIX}_skipped_objects", None),
    "fan_part": (f"sensor.{PREFIX}_cooling_fan_speed", None),
    "fan_aux": (f"sensor.{PREFIX}_aux_fan_speed", None),
    "fan_chamber": (f"sensor.{PREFIX}_chamber_fan_speed", None),
    "fan_heatbreak": (f"sensor.{PREFIX}_heatbreak_fan_speed", None),
    "wifi": (f"sensor.{PREFIX}_wi_fi_signal", None),
    "power": (POWER_ENTITY, None),
    "door": (f"binary_sensor.{PREFIX}_door", None),
    "light": (f"light.{PREFIX}_chamber_light", None),
    "timelapse": (f"binary_sensor.{PREFIX}_timelapse", None),
    "hms": (f"binary_sensor.{PREFIX}_hms_errors", ("Count",)),
    "ams_humidity": (f"sensor.{PREFIX}_ams_1_humidity", None),
    "ams_humidity_index": (f"sensor.{PREFIX}_ams_1_humidity_index", None),
    "ams_temp": (f"sensor.{PREFIX}_ams_1_temperature", None),
    "tray_1": (f"sensor.{PREFIX}_ams_1_tray_1", TRAY_ATTRS),
    "tray_2": (f"sensor.{PREFIX}_ams_1_tray_2", TRAY_ATTRS),
    "tray_3": (f"sensor.{PREFIX}_ams_1_tray_3", TRAY_ATTRS),
    "tray_4": (f"sensor.{PREFIX}_ams_1_tray_4", TRAY_ATTRS),
    "tray_ext": (f"sensor.{PREFIX}_externalspool_external_spool", TRAY_ATTRS),
    "online": (f"binary_sensor.{PREFIX}_online", None),
    "error": (f"binary_sensor.{PREFIX}_print_error", None),
    "cover_version": (f"image.{PREFIX}_cover_image", None),
    # on = plate cleared; turned off when a print ends (automation
    # "3D Printer - Notify print finished or failed"), on again by the page,
    # the phone notification's button or a new print starting.
    "plate_clear": (PLATE_ENTITY, None),
}
COVER_ENTITY = FIELDS["cover_version"][0]

# Messages a viewer may send to go2rtc over the WebSocket.
ALLOWED_WS_TYPES = {"mse", "hls"}


# ---------------------------------------------------------------- sessions

def set_session_cookie(response: web.StreamResponse, request: web.Request, token: str):
    response.set_cookie(COOKIE, token, max_age=COOKIE_MAX_AGE, httponly=True,
                        secure=is_https(request), samesite="Lax", path="/")


def who(request: web.Request) -> str:
    """Name for "by" fields: the user's display name, or claude/bridge for the token."""
    return (request.get("user") or {}).get("name") or "page"


def can(request: web.Request, perm: str) -> bool:
    return perm in ((request.get("user") or {}).get("perms") or ())


def need(request: web.Request, perm: str):
    if not can(request, perm):
        raise web.HTTPForbidden(text=f"You don't have permission to do that ({authmod.PERMS.get(perm, perm).lower()}).")


async def audit(request: web.Request, action: str, detail: str = ""):
    """Activity log (people only; the bridge's polling isn't logged)."""
    user = request.get("user")
    if user and user.get("token"):
        user = {**user, "id": None}
    await asyncio.to_thread(request.app["auth"].audit, user, action, detail, client_ip(request))


def client_ip(request: web.Request) -> str:
    return request.headers.get("CF-Connecting-IP") or request.remote or "?"


def is_https(request: web.Request) -> bool:
    return request.secure or request.headers.get("X-Forwarded-Proto") == "https"


FAILS: dict[str, list[float]] = {}


def too_many_fails(ip: str) -> bool:
    now = time.time()
    recent = [t for t in FAILS.get(ip, []) if now - t < FAIL_WINDOW]
    FAILS[ip] = recent
    return len(recent) >= MAX_FAILS


# ---------------------------------------------------------------- middleware

# Public: the login page and the install-as-app files (phones fetch the
# manifest and icons without the session cookie; they hold nothing private).
PWA_FILES = {"icon-192.png", "icon-512.png", "icon-maskable-512.png", "apple-touch-icon.png", "favicon.png"}
PUBLIC_PATHS = {"/login", "/favicon.ico", "/manifest.webmanifest", "/apple-touch-icon.png"} | {f"/pwa/{f}" for f in PWA_FILES}

SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data: blob:; "
        "media-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self' ws: wss:; frame-ancestors 'none'"
    ),
}


# What the token (print bridge, Claude sessions via tools/pshare) may do on page
# endpoints. Pressing ▶ and switching auto-start on stay refused for it in the
# handlers (request["claude"]); it never manages users.
TOKEN_PERMS = frozenset({"history.annotate", "queue.edit", "history.manage", "spools.manage", "print"})

# Changes that need a permission (method, path) -> perm. /api/queue is checked per op in queue_op.
ROUTE_PERMS = {
    ("POST", "/api/note"): "history.annotate",
    ("POST", "/api/fav"): "history.annotate",
    ("POST", "/api/project"): "history.annotate",
    ("POST", "/api/run"): "history.manage",
    ("POST", "/api/grams"): "history.manage",
    ("POST", "/api/spool"): "spools.manage",
    ("GET", "/api/spool"): "spools.manage",
    ("POST", "/api/swap"): "spools.manage",
    ("POST", "/api/queue/upload"): "queue.upload",
    ("POST", "/api/plate"): "print",
    ("POST", "/api/plate/wash"): "print",
    ("POST", "/api/autostart"): "print",
    ("GET", "/api/users"): "users.manage",
    ("POST", "/api/users"): "users.manage",
}


async def resolve_user(request: web.Request) -> tuple[dict | None, bool, str | None]:
    token = request.cookies.get(COOKIE)
    if not token:
        return None, False, None
    try:
        user, touched = await asyncio.to_thread(request.app["auth"].resolve, token, client_ip(request))
    except Exception as err:  # noqa: BLE001
        log.warning("Session check failed (MariaDB?): %s", err)
        raise web.HTTPServiceUnavailable(text="The database is unavailable, try again in a minute.")
    return user, touched, token


@web.middleware
async def auth_middleware(request: web.Request, handler):
    tok = request.headers.get("X-Bridge-Token", "")
    token_ok = bool(tok) and "CF-Connecting-IP" not in request.headers and hmac.compare_digest(tok, request.app["bridge_token"])
    if request.path.startswith(("/api/bridge/", "/api/admin/")):
        # The print bridge and Claude sessions (tools/pshare): token header,
        # and only straight from the LAN (never through Cloudflare).
        if not token_ok:
            raise web.HTTPForbidden(text="token required (LAN only)")
        request["claude"] = request.path.startswith("/api/admin/")
        request["user"] = {"id": None, "name": "claude" if request["claude"] else "bridge", "role": "token",
                           "perms": TOKEN_PERMS, "token": True}
        return await handler(request)
    if token_ok and request.path.startswith("/api/") and not request.path.startswith(("/api/users", "/api/account", "/api/me")):
        request["claude"] = True      # pshare using a page endpoint (note, fav, run, queue)
        request["user"] = {"id": None, "name": "claude", "role": "token", "perms": TOKEN_PERMS, "token": True}
        perm = ROUTE_PERMS.get((request.method, request.path))
        if perm:
            need(request, perm)
        return await handler(request)
    touched, token = False, None
    if request.path not in PUBLIC_PATHS:
        user, touched, token = await resolve_user(request)
        if not user:
            if request.path.startswith("/api/"):
                raise web.HTTPUnauthorized(text="login required")
            raise web.HTTPFound("/login")
        request["user"] = user
        perm = ROUTE_PERMS.get((request.method, request.path))
        if perm:
            need(request, perm)
    response = await handler(request)
    if not isinstance(response, web.WebSocketResponse):
        response.headers.update(SECURITY_HEADERS)
        if touched and token and not response.prepared:
            set_session_cookie(response, request, token)      # sliding: another 400 days
    return response


# ---------------------------------------------------------------- pages

async def login_page(request: web.Request) -> web.Response:
    user, _, _ = await resolve_user(request)
    if user:
        raise web.HTTPFound("/")
    html = named((WWW / "login.html").read_text(encoding="utf-8"))
    error = request.query.get("e", "")
    messages = {"1": "Wrong username or password.", "2": "Too many attempts. Try again in 15 minutes."}
    html = html.replace("{{error}}", messages.get(error, ""))
    response = web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store", **SECURITY_HEADERS})
    if OLD_COOKIE in request.cookies:
        response.del_cookie(OLD_COOKIE, path="/")
    return response


async def login_submit(request: web.Request) -> web.Response:
    ip = client_ip(request)
    if too_many_fails(ip):
        log.warning("Login blocked for %s (too many failures)", ip)
        raise web.HTTPFound("/login?e=2")
    form = await request.post()
    username = str(form.get("username", ""))[:80]
    auth = request.app["auth"]
    user = await asyncio.to_thread(auth.check_login, username, str(form.get("password", ""))[:200])
    if not user:
        FAILS.setdefault(ip, []).append(time.time())
        log.warning("Failed login for %r from %s", username.strip().lower()[:40], ip)
        await asyncio.to_thread(auth.audit, None, "login failed", username.strip().lower()[:40], ip)
        await asyncio.sleep(1)
        raise web.HTTPFound("/login?e=1")
    FAILS.pop(ip, None)
    token = await asyncio.to_thread(auth.create_session, user, ip, request.headers.get("User-Agent", ""))
    log.info("Login: %s from %s", user["name"], ip)
    await asyncio.to_thread(auth.audit, user, "login", "", ip)
    response = web.Response(status=302, headers={"Location": "/"})
    set_session_cookie(response, request, token)
    response.del_cookie(OLD_COOKIE, path="/")
    return response


async def logout(request: web.Request) -> web.Response:
    user = request.get("user")
    if user and user.get("sid"):
        await asyncio.to_thread(request.app["auth"].end_session, user["sid"])
        await audit(request, "logout")
    response = web.Response(status=302, headers={"Location": "/login"})
    response.del_cookie(COOKIE, path="/")
    return response


# app.js is referenced with a fingerprint of its content, so a deploy is
# picked up at once instead of browsers (or Cloudflare) serving a stale copy.
def named(html: str) -> str:
    """The page's own name (option site_name) in place of the default one."""
    return html.replace(DEFAULT_SITE_NAME, html_escape(SITE_NAME))


APP_JS_VERSION = hashlib.sha256((WWW / "app.js").read_bytes()).hexdigest()[:12]
INDEX_HTML = named((WWW / "index.html").read_text(encoding="utf-8")).replace(
    'src="./app.js"', f'src="./app.js?v={APP_JS_VERSION}"')
# The Filament drawer's and the detailed charts' own files, fingerprinted the same way.
DRAWER_FILES = {"drawer.js": "application/javascript", "drawer.css": "text/css",
                "charts.js": "application/javascript", "charts.css": "text/css",
                "account.js": "application/javascript", "account.css": "text/css"}
ACCOUNT_HTML = named((WWW / "account.html").read_text(encoding="utf-8"))
for _name in DRAWER_FILES:
    _v = hashlib.sha256((WWW / _name).read_bytes()).hexdigest()[:12]
    INDEX_HTML = INDEX_HTML.replace(f'"./{_name}"', f'"./{_name}?v={_v}"')
    ACCOUNT_HTML = ACCOUNT_HTML.replace(f'"./{_name}"', f'"./{_name}?v={_v}"')


async def drawer_file(request: web.Request) -> web.Response:
    name = request.path.lstrip("/")
    return web.FileResponse(WWW / name, headers={"Content-Type": DRAWER_FILES[name],
                                                 "Cache-Control": "private, max-age=31536000, immutable"})


async def index(request: web.Request) -> web.Response:
    return web.Response(text=INDEX_HTML, content_type="text/html", headers={"Cache-Control": "no-store"})


MANIFEST = {**json.loads((WWW / "pwa" / "manifest.webmanifest").read_text(encoding="utf-8")),
            "name": SITE_NAME, "short_name": SITE_NAME}


async def manifest(request: web.Request) -> web.Response:
    return web.Response(text=json.dumps(MANIFEST, ensure_ascii=False), headers={
        "Content-Type": "application/manifest+json", "Cache-Control": "public, max-age=86400"})


async def pwa_file(request: web.Request) -> web.Response:
    name = request.match_info.get("name") or "favicon.png"
    if request.path == "/apple-touch-icon.png":
        name = "apple-touch-icon.png"
    elif request.path == "/favicon.ico":
        name = "favicon.png"
    if name not in PWA_FILES:
        raise web.HTTPNotFound()
    return web.FileResponse(WWW / "pwa" / name, headers={"Content-Type": "image/png",
                                                         "Cache-Control": "public, max-age=86400"})


async def app_js(request: web.Request) -> web.Response:
    return web.FileResponse(WWW / "app.js", headers={"Cache-Control": "private, max-age=31536000, immutable"})


# ---------------------------------------------------------------- HA data

STATUS_CACHE: dict = {"at": 0.0, "data": None}
STATUS_LOCK = asyncio.Lock()


async def fetch_state(http: aiohttp.ClientSession, entity_id: str, attrs):
    try:
        async with http.get(f"{HA_API}/states/{entity_id}", headers={"Authorization": f"Bearer {HA_TOKEN}"},
                            timeout=aiohttp.ClientTimeout(total=5)) as resp:
            if resp.status != 200:
                return None
            data = await resp.json()
    except Exception as err:  # noqa: BLE001
        log.debug("State fetch failed for %s: %s", entity_id, err)
        return None
    state = data.get("state")
    state = None if state in ("unknown", "unavailable") else state
    if not attrs:
        return state
    source = data.get("attributes") or {}
    return {"state": state, **{a: source.get(a) for a in attrs}}


# Series for the sparklines and the detailed charts, from HA's recorder.
GRAPH_SENSORS = {
    "nozzle": f"sensor.{PREFIX}_nozzle_temperature",
    "nozzle_target": f"sensor.{PREFIX}_nozzle_target_temperature",
    "bed": f"sensor.{PREFIX}_bed_temperature",
    "bed_target": f"sensor.{PREFIX}_bed_target_temperature",
    "chamber": f"sensor.{PREFIX}_chamber_temperature",
    "ams_temp": f"sensor.{PREFIX}_ams_1_temperature",
    "ams_humidity": f"sensor.{PREFIX}_ams_1_humidity",
    "power": POWER_ENTITY,
}
GRAPH_HOURS = (1, 6, 24, 72)
GRAPH_POINTS = 720          # per series after thinning
GRAPH_CACHE: dict[int, dict] = {}
GRAPH_LOCK = asyncio.Lock()


def thin(points: list, start: float, span: float, average: bool = False) -> list:
    """At most ~GRAPH_POINTS per series. Default: per time bucket the first,
    min, max and last value (spikes stay visible). average=True: one mean
    per bucket, for the plug power, whose bed-heater cycling (50-250 W)
    would otherwise draw a solid band."""
    if average:
        # Buckets longer than a heater cycle: 90 s, or range/240 when wider.
        size = max(span / 240, 90.0)
    elif len(points) <= GRAPH_POINTS:
        return points
    else:
        size = span / (GRAPH_POINTS / 3)
    out, bucket, key = [], [], None

    def flush():
        if not bucket:
            return
        if average:
            out.append((bucket[0][0], round(sum(v for _, v in bucket) / len(bucket), 1)))
            return
        lo = min(bucket, key=lambda p: p[1])
        hi = max(bucket, key=lambda p: p[1])
        out.extend(sorted({id(p): p for p in (bucket[0], lo, hi, bucket[-1])}.values(), key=lambda p: p[0]))

    for t, v in points:
        k = int((t - start) // size)
        if k != key:
            flush()
            bucket, key = [], k
        bucket.append((t, v))
    flush()
    return out


async def graph_data(app: web.Application, hours: int) -> dict:
    async with GRAPH_LOCK:
        cached = GRAPH_CACHE.get(hours)
        if cached and time.time() - cached["at"] < 60:
            return cached["data"]
        now = time.time()
        start = now - hours * 3600
        out = {k: [] for k in GRAPH_SENSORS}
        try:
            async with app["http"].get(
                    f"{HA_API}/history/period/{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(start))}",
                    params={"filter_entity_id": ",".join(GRAPH_SENSORS.values()),
                            "minimal_response": "", "no_attributes": ""},
                    headers={"Authorization": f"Bearer {HA_TOKEN}"},
                    timeout=aiohttp.ClientTimeout(total=20)) as resp:
                rows = await resp.json() if resp.status == 200 else []
            by_entity = {v: k for k, v in GRAPH_SENSORS.items()}
            for series in rows:
                if not series:
                    continue
                key = by_entity.get(series[0].get("entity_id"))
                if not key:
                    continue
                pts = []
                for point in series:
                    try:
                        t = datetime.fromisoformat(point.get("last_changed").replace("Z", "+00:00")).timestamp()
                        pts.append((max(t, start), float(point.get("state"))))
                    except (TypeError, ValueError, AttributeError):
                        pass
                out[key] = [[round(t * 1000), v] for t, v in thin(pts, start, now - start, key == "power")]
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            log.debug("Graph history failed: %s", err)
        data = {"start": round(start * 1000), "end": round(now * 1000), "hours": hours, "series": out}
        GRAPH_CACHE[hours] = {"at": time.time(), "data": data}
        return data


async def graph(request: web.Request) -> web.Response:
    """Recorder history for the charts: ?hours=1|6|24|72. Times are epoch ms."""
    try:
        hours = int(request.query.get("hours", "1"))
    except ValueError:
        hours = 1
    if hours not in GRAPH_HOURS:
        hours = 1
    return web.json_response(await graph_data(request.app, hours), headers={"Cache-Control": "no-store"})


async def current_status(app: web.Application) -> dict:
    async with STATUS_LOCK:
        if time.time() - STATUS_CACHE["at"] > 2 or STATUS_CACHE["data"] is None:
            http = app["http"]
            values = await asyncio.gather(*(fetch_state(http, e, a) for e, a in FIELDS.values()))
            STATUS_CACHE["data"] = dict(zip(FIELDS.keys(), values))
            STATUS_CACHE["data"]["price_per_kg"] = num_option("filament_price_per_kg")
            STATUS_CACHE["data"]["currency"] = (OPTIONS.get("currency") or "").strip()
            STATUS_CACHE["at"] = time.time()
    return STATUS_CACHE["data"]


async def status(request: web.Request) -> web.Response:
    async with STATUS_LOCK:
        if time.time() - STATUS_CACHE["at"] > 2 or STATUS_CACHE["data"] is None:
            http = request.app["http"]
            values = await asyncio.gather(*(fetch_state(http, e, a) for e, a in FIELDS.values()))
            STATUS_CACHE["data"] = dict(zip(FIELDS.keys(), values))
            STATUS_CACHE["data"]["price_per_kg"] = num_option("filament_price_per_kg")
            STATUS_CACHE["data"]["currency"] = (OPTIONS.get("currency") or "").strip()
            STATUS_CACHE["at"] = time.time()
    # What each AMS slot holds: the spool and its ledger grams/% (the AMS % only as a hint).
    # The nozzle recorded as on the printer (2.2) and a lasting difference to what it reports.
    data = {**STATUS_CACHE["data"], "spools": request.app["history"].slot_info,
            "nozzle_info": request.app["history"].nozzle_info, "app_version": APP_VERSION,
            "autostart": autostart_view(), "me": me_view(request),
            # Plate washes (2.7): last wash, plates/hours since, due (no names or notes).
            "plate_wash": request.app["plate"].view(),
            # Swap questions (2.3) only for people who may answer them.
            "swaps": request.app["swaps"].view() if can(request, "spools.manage") else []}
    return web.json_response(data, headers={"Cache-Control": "no-store"})


async def cover(request: web.Request) -> web.Response:
    http = request.app["http"]
    try:
        async with http.get(f"{HA_API}/image_proxy/{COVER_ENTITY}",
                            headers={"Authorization": f"Bearer {HA_TOKEN}"},
                            timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                raise web.HTTPNotFound()
            body = await resp.read()
            ctype = resp.headers.get("Content-Type", "image/png")
    except aiohttp.ClientError:
        raise web.HTTPNotFound()
    return web.Response(body=body, content_type=ctype.split(";")[0],
                        headers={"Cache-Control": "private, max-age=60"})


async def history(request: web.Request) -> web.Response:
    view = request.app["history"].view()
    files, pf = request.app["files"], request.app["printfiles"]
    queued = {i.get("from_run") for i in request.app["history"].queue.queued() if i.get("from_run")}
    for e in view["entries"]:
        e["file"] = files.match(e.get("title"))
        # Re-print: is the .3mf on HA's share (then ▶ works) and is it queued already?
        e["on_share"] = bool(pf.match(e.get("title")))
        if e.get("id") in queued:
            e["queued"] = True
    return web.json_response(view, headers={"Cache-Control": "no-store"})


async def note(request: web.Request) -> web.Response:
    """Set or clear the comment on one past print: JSON {"id": "c123", "text": "..."}.
    Any logged-in viewer may edit (owner's choice, 2026-11-17). JSON only, so a
    cross-site form cannot post here."""
    body = await json_body(request)
    entry_id, text = str(body.get("id", "")), str(body.get("text") or "")
    hist = request.app["history"]
    known = {i for e in hist.entries() for i in (e.get("id"), e.get("local_id")) if i}
    if entry_id not in known:
        raise web.HTTPNotFound(text="no such print")
    try:
        await asyncio.to_thread(hist.notes.set, entry_id, text, who(request))
    except (ValueError, OSError) as err:
        log.warning("Saving note failed: %s", err)
        raise web.HTTPBadRequest(text="could not save")
    log.info("Note %s on %s by %s (%s)", "set" if text.strip() else "cleared", entry_id, who(request), client_ip(request))
    await audit(request, "comment", f"{entry_id}: {text.strip()[:200] or '(removed)'}")
    asyncio.create_task(hist.publish(force=True))
    return web.json_response({"ok": True, "id": entry_id, "note": hist.notes.text(entry_id)})


async def fav(request: web.Request) -> web.Response:
    """Star or unstar a past print: JSON {"id": "c123", "fav": true}. Anyone logged in."""
    body = await json_body(request)
    hist = request.app["history"]
    entry_id = str(body.get("id", ""))
    entry = next((e for e in hist.entries() if entry_id in (e.get("id"), e.get("local_id"))), None)
    if entry is None:
        raise web.HTTPNotFound(text="no such print")
    on = body.get("fav") is True
    await asyncio.to_thread(hist.favs.set, [entry["id"], entry.get("local_id")], on)
    log.info("Favourite %s %s by %s (%s)", entry["id"], "on" if on else "off", who(request), client_ip(request))
    return web.json_response({"ok": True, "id": entry["id"], "fav": on})


async def projects_get(request: web.Request) -> web.Response:
    """Every project with its prints (ids, newest first) and queue items. Names are public."""
    hist = request.app["history"]
    out = {k: {**v, "prints": [], "queue": []} for k, v in hist.projects.view().items()}
    for e in hist.entries():
        if e.get("project") in out and not e.get("deleted"):
            out[e["project"]]["prints"].append({"id": e["id"], "title": e.get("title"), "start": e.get("start"),
                                                "result": e.get("result")})
    for it in hist.queue.items():
        if it.get("project") in out:
            out[it["project"]]["queue"].append({"id": it["id"], "title": it.get("title"), "status": it.get("status")})
    return web.json_response({"projects": out}, headers={"Cache-Control": "no-store"})


async def project_op(request: web.Request) -> web.Response:
    """Projects (2.4), JSON:
      {"op": "assign", "print": "c123", "project": "Gridfinity drawer"}   put a past print in a project
                                       (made when no project has that name; "" takes the print out)
      {"op": "star", "id": "P1", "on": true}                              star / unstar a whole project
      {"op": "rename", "id": "P1", "name": "..."}"""
    body = await json_body(request)
    hist = request.app["history"]
    op, by = body.get("op"), who(request)
    try:
        if op == "assign":
            pid_ = str(body.get("print") or "")
            entry = next((e for e in hist.entries() if pid_ and pid_ in (e.get("id"), e.get("local_id"))), None)
            if entry is None:
                raise web.HTTPNotFound(text="no such print")
            name = str(body.get("project") or "").strip()
            proj = await asyncio.to_thread(hist.projects.ensure, name, by) if name else None
            await asyncio.to_thread(hist.projects.assign, [entry["id"], entry.get("local_id")], proj, by)
            detail = f"{entry.get('title') or entry['id']} -> {name or '(none)'}"
        elif op == "star":
            pid_ = str(body.get("id") or "")
            await asyncio.to_thread(hist.projects.star, pid_, body.get("on") is True)
            detail = f"{pid_} {'on' if body.get('on') is True else 'off'}"
        elif op == "rename":
            pid_ = str(body.get("id") or "")
            await asyncio.to_thread(hist.projects.rename, pid_, str(body.get("name") or ""))
            detail = f"{pid_} -> {str(body.get('name') or '').strip()[:80]}"
        else:
            raise web.HTTPBadRequest(text="bad op")
    except KeyError:
        raise web.HTTPNotFound(text="no such project")
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err))
    await asyncio.to_thread(hist.projects.drop_unused, hist.queue.items())
    log.info("Project %s by %s (%s): %s", op, by, client_ip(request), detail)
    await audit(request, f"project {op}", detail)
    asyncio.create_task(hist.publish(force=True))
    return web.json_response({"ok": True, "projects": hist.projects.view()})


async def admin_queue(request: web.Request) -> web.Response:
    """The queue with file and session (viewers never get these), and the
    share folder queued files go to (2.10: pshare copies a local file there)."""
    return web.json_response({**request.app["history"].queue.load(), "print_folder": PRINT_FOLDER},
                             headers={"Cache-Control": "no-store"})


async def admin_prints(request: web.Request) -> web.Response:
    """Compact list of all prints (newest first), deleted ones included: ids for notes/favourites."""
    keep = ("id", "local_id", "title", "design_title", "start", "end", "duration", "result", "progress", "used", "used_share",
            "grams_set", "weight", "cost", "kwh",
            "note", "fav", "deleted", "nozzle", "project")
    out = []
    for e in request.app["history"].entries():
        row = {k: e.get(k) for k in keep if e.get(k) is not None}
        row["filaments"] = [{k: f.get(k) for k in ("name", "grams", "spool", "tray")} for f in e.get("filaments") or []]
        out.append(row)
    return web.json_response({"prints": out}, headers={"Cache-Control": "no-store"})


async def admin_spools_get(request: web.Request) -> web.Response:
    hist = request.app["history"]
    trays = await hist.trays(with_empty=True)
    rows = await hist.refresh_spools(trays)
    return web.json_response({"spools": rows, "pending": hist.spools.pending(),
                              "loaded": hist.spools.loaded(), "trays": trays}, headers={"Cache-Control": "no-store"})


async def admin_spools_post(request: web.Request) -> web.Response:
    """Spool changes: see stores.Spools.op (load, unload, empty, set, add, dismiss),
    plus "left" {spool, left, note?} (grams left, see spool_left)."""
    body = await json_body(request)
    if body.get("op") == "left":
        return await spool_left(request, body)
    hist = request.app["history"]
    try:
        out = await asyncio.to_thread(hist.spools.op, body, str(body.get("by") or "claude")[:20])
    except KeyError as err:
        raise web.HTTPNotFound(text=str(err).strip("'"))
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err))
    await hist.refresh_spools()
    asyncio.create_task(hist.publish(force=True))
    if body.get("op") == "load" and out.get("spool"):
        # What to set on that tray in Bambu (spools without RFID), for pshare to print.
        loaded = next((s for s, x in hist.spools.loaded().items() if x["spool"] == out["spool"]), None)
        out["bambu"] = (hist.slot_info["slots"].get(loaded) or {}).get("bambu") if loaded else None
    return web.json_response(out)


async def admin_import_print(request: web.Request) -> web.Response:
    """Import one print from another printer app (tools/import_app, token only):
    {"source", "print": {title, start, end, result, progress, weight}, "photo": base64 | null}.
    See History.import_local."""
    body = await json_body(request)
    photo = None
    if body.get("photo"):
        try:
            photo = base64.b64decode(body["photo"], validate=True)
        except ValueError:
            raise web.HTTPBadRequest(text="photo must be base64")
    hist = request.app["history"]
    try:
        out = await hist.import_local(body.get("print") or {}, photo, str(body.get("source") or "import"))
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err))
    if not out.get("skipped"):
        await audit(request, "import print", f"{out['id']} from {str(body.get('source') or '')[:100]}")
    return web.json_response(out)


async def swaps_get(request: web.Request) -> web.Response:
    sw = request.app["swaps"]
    return web.json_response({"swaps": sw.view(), "notify": sw.notify or None, "listening": sw.listening},
                             headers={"Cache-Control": "no-store"})


async def swap_answer(request: web.Request) -> web.Response:
    """Answer a swap question (swaps.py): {"id": "c12" | "nz", "answer": "ok" | "S21" | "storage" | "empty" |
    "yes" | "no" | "dismiss"}. Page (spools.manage) and pshare."""
    body = await json_body(request)
    try:
        out = await request.app["swaps"].answer(body.get("id"), body.get("answer"), who(request))
    except KeyError as err:
        raise web.HTTPNotFound(text=str(err).strip("'"))
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err))
    return web.json_response(out)


async def admin_nozzles_get(request: web.Request) -> web.Response:
    hist = request.app["history"]
    info = await hist.refresh_nozzles()
    return web.json_response({"nozzles": hist.nozzle_rows(hist.entries()), "info": info},
                             headers={"Cache-Control": "no-store"})


async def admin_nozzles_post(request: web.Request) -> web.Response:
    """Nozzle changes: see stores.Nozzles.op (add, install, undo, set, retire)."""
    body = await json_body(request)
    hist = request.app["history"]
    try:
        out = await asyncio.to_thread(hist.nozzles.op, body, str(body.get("by") or "claude")[:20])
    except KeyError as err:
        raise web.HTTPNotFound(text=str(err).strip("'"))
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err))
    await audit(request, f"nozzle {body.get('op')}", "; ".join(out["lines"])[:500])
    await hist.refresh_nozzles()
    asyncio.create_task(hist.publish(force=True))
    return web.json_response(out)


async def admin_orders_get(request: web.Request) -> web.Response:
    hist = request.app["history"]
    return web.json_response(await asyncio.to_thread(hist.orders.page, hist.prices.currency or ""),
                             headers={"Cache-Control": "no-store"})


async def admin_orders_post(request: web.Request) -> web.Response:
    """Orders (2.8): see orders.Orders.op (add, set, arrived, delete). Token only (pshare)."""
    body = await json_body(request)
    hist = request.app["history"]
    try:
        out = await asyncio.to_thread(hist.orders.op, body, str(body.get("by") or "claude")[:20])
    except KeyError as err:
        raise web.HTTPNotFound(text=str(err).strip("'"))
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err))
    await audit(request, f"order {body.get('op')}", "; ".join(out["lines"])[:500])
    return web.json_response(out)


async def spool_left(request: web.Request, body: dict | None = None) -> web.Response:
    """Set a spool's grams left (e.g. after weighing it): {"spool": "S2", "left": 510, "note"?}.
    Stored as a correction in its ledger (history.set_spool_left)."""
    if body is None:
        body = await json_body(request)
    hist = request.app["history"]
    if body.get("op") in ("load", "unload"):
        return await spool_slot(request, body)
    try:
        out = await asyncio.to_thread(hist.set_spool_left, body.get("spool"), body.get("left"), who(request),
                                      str(body.get("note") or "")[:255])
    except KeyError as err:
        raise web.HTTPNotFound(text=str(err).strip("'"))
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err))
    await audit(request, "spool left", f"{out['spool']}: {out['was_g']:g} g -> {out['left_g']:g} g")
    await hist.refresh_spools()
    asyncio.create_task(hist.publish(force=True))
    return web.json_response(out)


async def spool_slot(request: web.Request, body: dict) -> web.Response:
    """The page's slot menu (2.12.1): {"op": "load", "spool": "S6", "slot": "A4"} (a person
    says which spool is in a slot; answers that slot's open swap questions) or
    {"op": "unload", "slot": "A4"} (taken out, in storage). Returns the slot's
    tray settings for Bambu ("bambu", spools without RFID)."""
    hist = request.app["history"]
    op = {"op": body["op"], "slot": str(body.get("slot") or "")[:4]}
    if body["op"] == "load":
        op["spool"] = str(body.get("spool") or "")[:8]
    try:
        out = await asyncio.to_thread(hist.spools.op, op, who(request)[:20])
    except KeyError as err:
        raise web.HTTPNotFound(text=str(err).strip("'"))
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err))
    await audit(request, f"spool {body['op']}", "; ".join(out.get("lines") or []))
    await hist.refresh_spools()
    asyncio.create_task(hist.publish(force=True))
    slot = op["slot"].upper().replace("EXT", "Ext")
    return web.json_response({**out, "bambu": (hist.slot_info["slots"].get(slot) or {}).get("bambu")})


async def spool_choices(request: web.Request) -> web.Response:
    """Spools a slot can be given from the page (spools.manage): not used up,
    not loaded in another slot. Opened ones first, then sealed, then on order."""
    hist = request.app["history"]
    loaded = {x["spool"]: slot for slot, x in hist.spools.loaded().items()}
    left = {r["id"]: r.get("left_g") for r in hist.last_rows or []}
    rank = {"open": 0, "sealed": 1, "on_order": 2}
    out = [{"id": s["id"], "product": s.get("product"), "state": s.get("state"), "left_g": left.get(s["id"]),
            "slot": loaded.get(s["id"])}
           for s in hist.spools.spools() if s.get("state") != "empty"]
    out.sort(key=lambda s: (s["slot"] is None, rank.get(s["state"], 3), s["product"] or "",
                            int(s["id"][1:]) if s["id"][1:].isdigit() else 0))
    return web.json_response({"spools": out}, headers={"Cache-Control": "no-store"})


async def print_grams(request: web.Request) -> web.Response:
    """Grams a past print really used: {"id": "c123", "grams": 12.5, "note"?}; grams null or "" removes it."""
    body = await json_body(request)
    hist = request.app["history"]
    try:
        out = await asyncio.to_thread(hist.set_print_grams, str(body.get("id", "")), body.get("grams"), who(request),
                                      str(body.get("note") or "")[:255])
    except KeyError:
        raise web.HTTPNotFound(text="no such print")
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err))
    await audit(request, "print grams", f"{out['id']}: {out['was_g']} g -> {'planned' if out['grams'] is None else out['grams']}")
    await hist.refresh_spools()
    asyncio.create_task(hist.publish(force=True))
    return web.json_response(out)


async def json_body(request: web.Request) -> dict:
    """JSON-only POST bodies, so a cross-site form cannot post to the API."""
    if request.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType(text="JSON only")
    try:
        body = await request.json()
    except ValueError:
        raise web.HTTPBadRequest(text="bad JSON")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="bad JSON")
    return body


async def run_op(request: web.Request) -> web.Response:
    """Delete or restore a past run: {"id": "c123", "op": "delete"|"restore"}.
    A deleted run leaves the list; its filament and cost still count."""
    body = await json_body(request)
    hist = request.app["history"]
    entry_id, op = str(body.get("id", "")), body.get("op")
    entry = next((e for e in hist.entries() if entry_id in (e.get("id"), e.get("local_id"))), None)
    if entry is None or op not in ("delete", "restore"):
        raise web.HTTPNotFound(text="no such print")
    if op == "delete":
        await asyncio.to_thread(hist.deleted.delete, entry, who(request))
    else:
        await asyncio.to_thread(hist.deleted.restore, entry.get("id"), entry.get("local_id"))
    log.info("Run %s %s by %s (%s)", entry["id"], op + "d", who(request), client_ip(request))
    await audit(request, f"run {op}", f"{entry.get('title') or entry['id']}")
    asyncio.create_task(hist.publish(force=True))
    return web.json_response({"ok": True})


ACTIVE = {"running", "prepare", "pause", "init", "slicing"}


def _version(v: str | None) -> tuple:
    try:
        return tuple(int(x) for x in str(v or "").split(".")[:3])
    except ValueError:
        return ()


def bridge_hosts(now: float | None = None) -> list[dict]:
    """Every print bridge heard from in the last day: online, usable (may take a
    print), and why not when it is online but can't."""
    now = now or time.time()
    out = []
    for host, b in sorted(BRIDGES.items()):
        age = now - b.get("seen", 0)
        if age > 86400:
            continue
        online = age < BRIDGE_ONLINE_S
        why = None
        if _version(b.get("version")) < BRIDGE_MIN:
            why = f"needs print bridge {'.'.join(map(str, BRIDGE_MIN))} or newer (runs {b.get('version') or '?'})"
        elif not b.get("share"):
            why = "can't reach HA's share"
        elif b.get("unable"):
            why = f"can't print right now: {b['unable']}"
        out.append({"host": host, "online": online, "usable": online and not why, "why": why, "dry": bool(b.get("dry")),
                    "claude": b.get("claude", True), "confirm": b.get("confirm", True), "convert": bool(b.get("convert")),
                    "version": b.get("version"), "studio": b.get("studio"), "seen": round(b.get("seen", 0))})
    return out


def _sends(b: dict) -> bool:
    """Would press Send: not in Dry run, and its Studio shows the driver which printer it picked."""
    return not b["dry"] and b["confirm"]


def needs_convert(it: dict | None) -> bool:
    """A MakerWorld profile made for another printer (2.11.2): only a bridge 1.6.6+ converts it."""
    return bool(((it or {}).get("mw") or {}).get("convert_to"))


def can_take(b: dict, it: dict | None) -> bool:
    return b["usable"] and (not needs_convert(it) or b["convert"])


def may_claim(host: str, it: dict | None = None) -> bool:
    """A usable bridge may take the next print (`it`, when known). One that wouldn't send it
    (Dry run: it only checks; or one that can't read the printer Studio picked, like a Mac,
    2.11.1) leaves it to a usable bridge that would, and takes it when no such bridge is online.
    Only bridges that can convert count for a print that needs it (2.11.2)."""
    hosts = {b["host"]: b for b in bridge_hosts() if can_take(b, it)}
    me = hosts.get(host)
    if not me:
        return False
    return _sends(me) or not any(_sends(b) for b in hosts.values())


def usable_bridges() -> list[str]:
    return [b["host"] for b in bridge_hosts() if b["usable"]]


def no_bridge_reason() -> str:
    """What to show when no bridge may take a print."""
    online = [b for b in bridge_hosts() if b["online"]]
    if online:
        return "; ".join(f"the print bridge on {b['host']} {b['why']}" for b in online)
    return "no print bridge is online"


def plate_watcher() -> str | None:
    """The one online bridge that watches the plate on the camera; it keeps the
    job while it stays online, so two computers don't both ask the camera."""
    hosts = bridge_hosts()
    # It runs `claude` (the camera check) and relays the notifications nobody else can: a usable
    # bridge with the CLI first, then any usable one, then any online one.
    pick = ([b["host"] for b in hosts if b["usable"] and b["claude"]] or [b["host"] for b in hosts if b["usable"]]
            or [b["host"] for b in hosts if b["online"]])
    if BRIDGE["watcher"] not in pick:
        BRIDGE["watcher"] = max(pick, key=lambda h: BRIDGES[h]["seen"]) if pick else None
    return BRIDGE["watcher"]


def bridge_info() -> dict:
    hosts = bridge_hosts()
    usable = [b for b in hosts if b["usable"]]
    auto = BRIDGE.get("plate_auto") or {}
    return {"online": bool(usable), "host": ", ".join(b["host"] for b in usable) or None,
            "problem": None if usable else no_bridge_reason(),
            "bridges": [{k: b[k] for k in ("host", "online", "usable", "why", "dry", "claude", "confirm", "convert", "version", "studio")} for b in hosts],
            "version": usable[0]["version"] if usable else None, "studio": usable[0]["studio"] if usable else None,
            "plate_auto_at": round(auto["at"]) if auto.get("at") else None, "plate_auto_reason": auto.get("reason")}


def file_state(pf, path: str | None) -> str | None:
    """A queue item's file: "share" (printable), "missing" (named but not on the
    share), "legacy" (a computer's own path from before 2.10, not published yet)."""
    if not path:
        return None
    if not is_share_path(path):
        return "legacy"
    return "share" if pf.info(path) or pf.exists(path) else "missing"


def file_problem(pf, path: str | None) -> str | None:
    """Why ▶ can't print this item's file (None = it can)."""
    st = file_state(pf, path)
    if st is None:
        return "it has no .3mf on HA's share (start it from Bambu Handy)"
    if st == "legacy":
        return "its file is still on one computer: a print bridge 1.6 there copies it to HA's share by itself"
    if st == "missing":
        return "its file is not on HA's share any more"
    info = pf.info(path)
    if info and (info.get("plates") or 1) > 1:
        return f"the file has {info['plates']} plates and the bridge prints single-plate files only"
    soft = sorted({f["type"] for f in (info or {}).get("filaments") or [] if external_only(f.get("type"))})
    if soft:
        return (f"it prints with {' + '.join(soft)}, which the AMS can't feed: the bridge's send dialog would put it on "
                f"an AMS tray, so print it from Bambu Studio (or Handy) on the external spool")
    return None


def external_only(material) -> bool:
    """A filament that goes on the external spool, never through the AMS: TPU / TPE
    (soft ones jam it; Bambu's "TPU for AMS" is the exception)."""
    m = str(material or "").upper()
    return bool(re.match(r"(TPU|TPE)\b", m)) and "AMS" not in m


def queue_payload(app) -> dict:
    """The queue as viewers see it. Viewers never get the Claude
    session name or the file's folder, which can be private; the bridge gets
    full items through its own API."""
    out = app["history"].queue_view()
    pf = app["printfiles"]
    for key in ("queued", "printing", "done"):
        out[key] = [{**{k: v for k, v in it.items() if k not in ("session", "session_host", "file")},
                     # what a sent file was made for (2.13); not who by id
                     **({"upload": {k: v for k, v in it["upload"].items() if k not in ("id", "user")}} if it.get("upload") else {}),
                     "file_name": it["file"].replace(chr(92), "/").split("/")[-1] if it.get("file") else None,
                     "file_state": file_state(pf, it.get("file")),
                     # plates / time / grams / colours of the .3mf on the share
                     "fileinfo": PrintFiles.public(pf.info(it.get("file")))}
                    for it in out[key]]
    out["projects"] = app["history"].projects.view()
    out["bridge"] = bridge_info()
    out["autostart"] = autostart_view()
    return out


# ---------------------------------------------------------- MakerWorld files (2.11)

def _write_plates(rel_dir: str, name: str, data: bytes) -> dict[int, str]:
    """A downloaded profile on the share: one file per plate (a single-plate
    project as it is), and index.json {plate: share path}. Written to temp
    names and renamed, so a half-written file is never queued."""
    base = SHARE.joinpath(*rel_dir.split("/"))
    base.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"\.3mf$", "", name, flags=re.I).strip() or "makerworld"
    plates = mwfiles.plate_info(data)
    out: dict[int, str] = {}
    for p in plates or [{"index": 1, "name": ""}]:
        n = p["index"]
        if len(plates) > 1:
            label = re.sub(r"[^\w\- ]+", "", p["name"]).strip()[:40]
            fname = f"{stem}_{n:02d}{'_' + label if label else ''}.3mf"
            body = mwfiles.split(data, n)
        else:
            fname, body = f"{stem}.3mf", data
        tmp = base / f".{fname}.part"
        tmp.write_bytes(body)
        os.replace(tmp, base / fname)
        out[n] = f"{rel_dir}/{fname}"
    (base / "index.json").write_text(json.dumps({str(k): v for k, v in out.items()}))
    return out


def _read_plates(rel_dir: str) -> dict[int, str] | None:
    """The files of a profile downloaded before, if they are all still there."""
    try:
        idx = json.loads(SHARE.joinpath(*rel_dir.split("/"), "index.json").read_text())
        out = {int(k): str(v) for k, v in idx.items()}
    except (OSError, ValueError, AttributeError):
        return None
    return out if out and all(SHARE.joinpath(*v.split("/")).is_file() for v in out.values()) else None


def convert_target(path: str) -> str:
    """The Studio printer preset a project made for another printer becomes
    (2.11.2): this printer with the project's nozzle, "Bambu Lab P2S 0.4 nozzle".
    The print bridge checks Studio allows it and converts its copy."""
    with zipfile.ZipFile(SHARE.joinpath(*path.split("/"))) as z:
        ps = json.loads(z.read("Metadata/project_settings.config"))
    nd = (ps.get("nozzle_diameter") or ["0.4"])[0]
    return f"{STUDIO_MODEL} {nd} nozzle"


async def makerworld_files(app, info: dict) -> dict[int, str]:
    """{plate: share path} of a MakerWorld profile, downloaded (once) with the
    account's Bambu Cloud token and split into single-plate files."""
    inst = int(info["instance_id"])
    rel_dir = f"{MW_DIR}/{inst}"
    have = await asyncio.to_thread(_read_plates, rel_dir)
    if have:
        return have
    try:
        creds = await asyncio.to_thread(app["history"]._cloud_credentials)
    except RuntimeError as err:
        raise PermissionError(str(err)) from None
    if not creds:
        raise PermissionError("the Bambu Lab integration has no cloud login (LAN mode)")
    name, data = await makerworld.download(app["http"], creds[0], creds[1], inst)
    files = await asyncio.to_thread(_write_plates, rel_dir, name, data)
    log.info("MakerWorld: profile %s downloaded to the share (%d KB, %d plate file(s))", inst, len(data) // 1024, len(files))
    return files


def _cleanup_files(items: list[dict]):
    """Remove downloaded profiles and uploads no queue item names any more (done items
    leave the queue after 7 days) and recoloured copies older than 2 days."""
    used = {str(i.get("file") or "") for i in items}
    for folder, what in ((MW_DIR, "MakerWorld profile"), (UPLOAD_DIR, "upload")):
        base = SHARE.joinpath(*folder.split("/"))
        for d in (base.iterdir() if base.is_dir() else ()):
            if d.is_dir() and not any(u.startswith(f"{folder}/{d.name}/") for u in used) \
                    and time.time() - d.stat().st_mtime > 24 * 3600:
                for f in d.iterdir():
                    f.unlink(missing_ok=True)
                d.rmdir()
                log.info("Print files: removed the files of %s %s (no queue item uses them)", what, d.name)
    cdir = SHARE.joinpath(*COLORS_DIR.split("/"))
    if cdir.is_dir():
        for d in cdir.iterdir():
            files = list(d.iterdir()) if d.is_dir() else [d]
            if all(time.time() - f.stat().st_mtime > 2 * 24 * 3600 for f in files):
                for f in files:
                    f.unlink(missing_ok=True)
                if d.is_dir():
                    d.rmdir()


def _hex(c) -> str:
    return str(c or "").lstrip("#").upper()[:6]


async def colored_job(app, job: dict) -> dict:
    """A claimed print whose colours were picked on the page: check the AMS
    still holds those filaments, write the recoloured copy, and give the bridge
    that file. ValueError = refuse (with the reason)."""
    colors = job.get("colors") or {}
    if not colors:
        return job
    trays = {t["slot"]: t for t in await app["history"].trays(with_empty=True)}
    want, picked = {}, {}
    for fid, c in colors.items():
        t = trays.get(c.get("slot"))
        if not t or t.get("empty"):
            raise ValueError(f"{c.get('slot')} is empty now: pick the colours again")
        if _hex(t.get("color")) != _hex(c.get("color")) or str(t.get("type") or "") != str(c.get("type") or ""):
            raise ValueError(f"{c['slot']} holds another filament now ({t.get('name') or t.get('type')}): pick the colours again")
        want[int(fid)] = "#" + _hex(t.get("color"))
        picked[int(fid)] = {"filament_id": t.get("filament_id"), "type": t.get("type")}
    src = app["printfiles"].local(job.get("file"))
    # The file keeps its name: Studio names the print job (and so the history entry) after it.
    iid = re.sub(r"[^\w-]", "", str(job["id"]))
    rel = f"{COLORS_DIR}/{iid}/{str(job['file']).split('/')[-1]}"
    dst = SHARE.joinpath(*rel.split("/"))

    def write():
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(f".{dst.name}.part")
        # The tray's preset too: Studio's send dialog matches filament ids before colours (2.13.3).
        changed = mwfiles.recolor(src, tmp, want, picked)
        os.replace(tmp, dst)
        if changed:
            log.info("Picked colours of %s: filament presets %s", job["id"],
                     ", ".join(f"{k} -> {v}" for k, v in sorted(changed.items())))
    try:
        await asyncio.to_thread(write)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as err:
        raise ValueError(f"couldn't apply the picked colours ({type(err).__name__})") from None
    return {**job, "file": rel}


async def queue_colors(request: web.Request, body: dict) -> web.Response:
    """{"op": "colors", "id", "colors": {"<filament id>": "A2", ...}}: the AMS
    tray each filament prints from; {} = as in the file. Each tray once, and
    every filament of the item (Studio maps the rest by itself and may take a
    picked tray otherwise)."""
    hist, pf = request.app["history"], request.app["printfiles"]
    iid = str(body.get("id") or "")
    it = next((i for i in hist.queue.items() if i.get("id") == iid), None)
    if it is None:
        raise web.HTTPNotFound(text="no such item")
    picks = body.get("colors") or {}
    if not isinstance(picks, dict):
        raise web.HTTPBadRequest(text="colors must be an object")
    out = {}
    if picks:
        if not it.get("file"):
            raise web.HTTPBadRequest(text="only an item with a .3mf on the share can get colours")
        fils = item_filaments(it, pf)
        ids = {str(f["id"]) for f in fils if f.get("id")}
        if not ids or set(map(str, picks)) != ids:
            raise web.HTTPBadRequest(text="pick a tray for every filament of the file")
        slots = [str(v) for v in picks.values()]
        if len(set(slots)) != len(slots):
            raise web.HTTPBadRequest(text="each AMS tray once: Studio puts one filament on a tray")
        trays = {t["slot"]: t for t in await hist.trays()}
        for fid, slot in picks.items():
            t = trays.get(str(slot))
            if not t or slot == "Ext":
                raise web.HTTPBadRequest(text=f"{slot} isn't a loaded AMS tray")
            out[str(fid)] = {"slot": t["slot"], "color": _hex(t.get("color")), "type": t.get("type") or "",
                             "name": (t.get("name") or "")[:40]}
    try:
        await asyncio.to_thread(hist.queue.set_colors, iid, out)
    except KeyError:
        raise web.HTTPNotFound(text="no such item")
    except ValueError as err:
        raise web.HTTPConflict(text=str(err))
    who_ = who(request)
    log.info("Queue colours of %s by %s (%s): %s", iid, who_, client_ip(request),
             ", ".join(f"{k}->{v['slot']}" for k, v in out.items()) or "as in the file")
    await audit(request, "queue colours", it.get("title") or iid)
    asyncio.create_task(hist.publish(force=True))
    return web.json_response(queue_payload(request.app))


def item_filaments(it: dict, pf) -> list[dict]:
    """The filaments an item prints with, each with its project filament id:
    MakerWorld's list for that plate, else what the .3mf says."""
    if it.get("file") and any(f.get("id") for f in it.get("filaments") or []):
        return it["filaments"]
    return [f for f in ((pf.info(it.get("file")) or {}).get("filaments") or []) if f.get("id")]


async def print_blockers(app) -> list[str]:
    """Why a print can't be sent right now (empty = OK)."""
    st = await current_status(app)
    why = []
    if not usable_bridges():
        why.append(no_bridge_reason())
    if st.get("online") != "on":
        why.append("the printer is offline")
    if st.get("print_status") in ACTIVE:
        why.append("the printer is busy")
    if st.get("plate_clear") != "on":
        why.append("the plate isn't marked clear")
    return why


async def queue_get(request: web.Request) -> web.Response:
    return web.json_response(queue_payload(request.app), headers={"Cache-Control": "no-store"})


async def queue_op(request: web.Request) -> web.Response:
    """Up next: {"op": "add", "title", "note", "link", "minutes"}, {"op": "order", "ids": [...]},
    {"op": "colors", "id", "colors": {"<filament id>": "A2"}} (2.11, queue_colors)
    {"op": "approve", "id"} (2.13, perm print: a file sent from the page may print)
    or {"op": "move"|"remove"|"done"|"requeue"|"edit", "id", ...}."""
    body = await json_body(request)
    hist = request.app["history"]
    by = who(request)
    pf = request.app["printfiles"]
    body.pop("session_host", None)
    if not request.get("claude"):
        # Only Claude sessions (token) attach a file, a session or their own
        # "by"; from the page, ▶ could otherwise print any file.
        for k in ("file", "session", "by"):
            body.pop(k, None)
    elif body.get("op") in ("add", "edit"):
        if body.get("file"):
            # 2.10: a file on HA's share, by its path there ("print_jobs/x.3mf"); pshare
            # copies a computer's own file there first. Checked now, not at ▶.
            f = str(body["file"]).strip()
            if not is_share_path(f):
                raise web.HTTPBadRequest(text="file must be a .3mf on HA's share, named by its path there "
                                              "(e.g. print_jobs/cube.3mf); pshare.py copies a local file there (update pshare)")
            if f.startswith(UPLOAD_DIR + "/"):
                raise web.HTTPBadRequest(text="a file sent from the page is only queued by its upload (and approved on the page)")
            if not pf.exists(f):
                raise web.HTTPBadRequest(text=f"{f} is not on HA's share")
            body["file"] = f
        if body.get("session"):
            # The computer the Claude session runs on: only its bridge tells it what happened.
            host = str(request.headers.get("X-Bridge-Host") or "").strip()[:80]
            if host:
                body["session_host"] = host
    need(request, "print" if body.get("op") in ("print", "print_cancel", "approve") else "queue.edit")
    if body.get("op") == "approve":
        return await queue_approve(request, body)
    if body.get("op") == "colors":
        return await queue_colors(request, body)
    if body.get("op") == "reprint":
        # {"op": "reprint", "run": "<history id>"}: the past print goes to the end of the queue.
        run = str(body.get("run") or "")
        entry = next((e for e in hist.entries() if run and run in (e.get("id"), e.get("local_id"))), None)
        if entry is None:
            raise web.HTTPNotFound(text="no such print")
        f = pf.match(entry.get("title"))
        item = await asyncio.to_thread(hist.queue.add_reprint, entry, by, f["path"] if f else None,
                                       pf.thumb(f["path"]) if f and not entry.get("thumb") else None)
        log.info("Queue reprint of %s (%s) by %s (%s)", entry["id"], "file on the share" if f else "no file", by, client_ip(request))
        await audit(request, "queue reprint", entry.get("title") or entry["id"])
        asyncio.create_task(hist.publish(force=True))
        return web.json_response({**queue_payload(request.app), "added": item["id"]})
    if body.get("op") in ("print", "print_cancel"):
        if request.get("claude"):
            raise web.HTTPForbidden(text="printing is the owner's decision: press ▶ on the page")
        iid = str(body.get("id") or "")
        try:
            if body["op"] == "print":
                why = await print_blockers(request.app)
                it = next((i for i in hist.queue.items() if i.get("id") == iid), None)
                bad = file_problem(pf, (it or {}).get("file")) if it else None
                if bad:
                    why.append(bad)
                if (it or {}).get("held"):
                    why.append("the file was sent from outside and waits for an OK first")
                if not why and needs_convert(it) and not any(can_take(b, it) for b in bridge_hosts()):
                    why.append(f"it was made for the {it['mw'].get('converted_from') or 'another printer'} and needs a print "
                               f"bridge {'.'.join(map(str, BRIDGE_CONVERT))} or newer to convert it")
                if why:
                    raise web.HTTPConflict(text="Can't print: " + ", ".join(why) + ".")
                item = await asyncio.to_thread(hist.queue.request_print, iid, by)
                await asyncio.to_thread(hist.events.add, "requested", item, f"Print of '{item['title']}' requested on the page by {by}.")
            else:
                item = await asyncio.to_thread(hist.queue.cancel_print, iid)
                await asyncio.to_thread(hist.events.add, "cancelled", item, f"Print request for '{item['title']}' cancelled by {by}.")
        except KeyError:
            raise web.HTTPNotFound(text="no such item")
        except ValueError as err:
            raise web.HTTPConflict(text=str(err))
        log.info("Queue %s %s by %s (%s)", body["op"], iid, by, client_ip(request))
        await audit(request, body["op"].replace("_", " "), item.get("title") or iid)
        return web.json_response(queue_payload(request.app))
    extra = None
    plate_items: list[tuple[dict, dict]] = []      # MakerWorld plates on the share: (body, extra) per item
    if body.get("op") == "add":
        # A MakerWorld link: its design id ties the item to the real print
        # (history.py), and MakerWorld gives name, picture, time and filaments.
        # 2.11: a profile made for this printer is downloaded to the share, one item per plate.
        design, profile = makerworld.parse(str(body.get("link") or ""))
        if design:
            extra = {"design_id": design}
            info = await makerworld.fetch(request.app["http"], design, profile, PRINTER_MODEL)
            if info:
                if not str(body.get("title") or "").strip() and info.get("title"):
                    body["title"] = info["title"]
                extra["mw"] = {k: info[k] for k in ("title", "instance_id", "profile", "prediction", "weight", "printer")
                               if k in info}
                extra["filaments"] = info.get("filaments")
                files, why, convert = None, None, None
                # 2.11.2: no profile for this printer on MakerWorld: one made for another printer,
                # converted by the print bridge (what switching the printer in Studio does).
                other = bool(info.get("printer")) and info["printer"] != PRINTER_MODEL                     and PRINTER_MODEL not in (info.get("for_printer") or [])
                if (info.get("printer") == PRINTER_MODEL or other) and info.get("instance_id"):
                    try:
                        files = await makerworld_files(request.app, info)
                        if other:
                            convert = await asyncio.to_thread(convert_target, files[min(files)])
                    except PermissionError as err:
                        why = str(err)
                    except (RuntimeError, ValueError, KeyError, OSError, zipfile.BadZipFile) as err:
                        why, files = f"the download failed ({str(err)[:120] or type(err).__name__})", None
                        log.warning("MakerWorld: profile %s: %s", info["instance_id"], why)
                elif info.get("printer"):
                    why = f"this profile is made for the {info['printer']}; pick a {PRINTER_MODEL} profile on MakerWorld"
                if info.get("default_printer") and files and not convert:
                    extra["mw"]["note"] = f"the default profile is for the {info['default_printer']}, so the most printed {PRINTER_MODEL} one was taken"
                if convert:
                    extra["mw"].update(convert_to=convert, converted_from=info["printer"],
                                       note=f"made for the {info['printer']}: the print bridge converts it for the "
                                            f"{PRINTER_MODEL} (Bambu Studio slices it again)")
                if why:
                    extra["mw"]["no_file"] = why
                if files:
                    plates = {p["index"]: p for p in info.get("plates") or []}
                    if len(files) > 1 and not str(body.get("project") or "").strip():
                        body["project"] = (info.get("title") or body.get("title") or "MakerWorld")[:80]
                    for n, path in sorted(files.items()):
                        p = plates.get(n) or {}
                        b = {**body, "file": path}
                        if len(files) > 1:
                            b["title"] = f"{body['title'].strip()} · {p.get('name') or f'plate {n}'}"[:200]
                        e = {**extra, "mw": {**extra["mw"], "plate": n, "plates": len(files),
                                             **{k: p[k] for k in ("prediction", "weight") if p.get(k)}},
                             "filaments": p.get("filaments") or extra.get("filaments")}
                        plate_items.append((b, e))
                else:
                    raw = await makerworld.cover(request.app["http"], info.get("covers") or [])
                    extra["thumb"] = await hist._save_thumb(raw) if raw else None
            elif not str(body.get("title") or "").strip():
                raise web.HTTPBadGateway(text="Couldn't read that MakerWorld page right now; type a name and add it again.")
    before = {i.get("id"): i.get("title") for i in hist.queue.items()}
    try:
        if body.get("op") in ("add", "edit") and "project" in body:
            # Projects (2.4) are given by name; a new name makes a new project.
            name = str(body.get("project") or "").strip()
            body["project"] = await asyncio.to_thread(hist.projects.ensure, name, by) if name else ""
        if plate_items:
            for b, e in plate_items:
                await asyncio.to_thread(hist.queue.op, {**b, "project": body.get("project", "")}, by, e)
            body["file"] = plate_items[0][0]["file"]       # previews at once (below)
        else:
            await asyncio.to_thread(hist.queue.op, body, by, extra)
    except KeyError:
        raise web.HTTPNotFound(text="no such item")
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err))
    if body.get("op") in ("add", "edit", "remove"):
        await asyncio.to_thread(hist.projects.drop_unused, hist.queue.items())
    if body.get("file"):
        await refresh_print_files(request.app)       # its details and previews at once
    log.info("Queue %s by %s (%s)", body.get("op"), by, client_ip(request))
    if body.get("op") != "order":     # reordering isn't worth a log line
        await audit(request, f"queue {body.get('op')}", str(body.get("title") or before.get(str(body.get("id") or "")) or ""))
    asyncio.create_task(hist.publish(force=True))
    return web.json_response(queue_payload(request.app))


# ---------------------------------------------------------------- files sent from the page (2.13)

async def _read_upload(request: web.Request, tmp: Path) -> tuple[dict, str]:
    """The form's parts: "meta" (JSON) first, then "file", streamed to `tmp`."""
    too_big = web.HTTPRequestEntityTooLarge(max_size=uploads.MAX_BYTES, actual_size=request.content_length or 0,
                                            text=f"The file is larger than {uploads.MAX_BYTES // 1_000_000} MB.")
    if (request.content_length or 0) > uploads.MAX_BYTES + 100_000:
        raise too_big
    if not request.content_type.startswith("multipart/"):
        raise web.HTTPBadRequest(text="send the file as a form")
    meta, name = {}, None
    reader = await request.multipart()
    while (part := await reader.next()) is not None:
        if not hasattr(part, "read_chunk"):
            raise web.HTTPBadRequest(text="bad form")
        if part.name == "meta":
            raw = b""
            while chunk := await part.read_chunk():
                raw += chunk
                if len(raw) > 20_000:
                    raise web.HTTPBadRequest(text="the note is too long")
            try:
                meta = json.loads(raw)
            except ValueError:
                meta = None
            if not isinstance(meta, dict):
                raise web.HTTPBadRequest(text="bad form")
        elif part.name == "file" and name is None:
            name, size = part.filename or "", 0
            with tmp.open("wb") as out:
                while chunk := await part.read_chunk(1 << 18):
                    size += len(chunk)
                    if size > uploads.MAX_BYTES:
                        raise too_big
                    await asyncio.to_thread(out.write, chunk)
    if name is None:
        raise web.HTTPBadRequest(text="no file")
    return meta, str(meta.get("name") or name)[:200]       # meta's: no doubt about how the form encoded it


async def queue_upload(request: web.Request) -> web.Response:
    """A Bambu Studio project from the page (perms queue.upload + queue.edit): checked,
    stored on the share without its G-code, one held queue item per plate (uploads.py)."""
    need(request, "queue.edit")
    hist, by, uid = request.app["history"], who(request), (request.get("user") or {}).get("id")
    waiting = {(i.get("upload") or {}).get("id") for i in hist.queue.items()
               if i.get("held") and (i.get("upload") or {}).get("user") == uid}
    if len(waiting) >= uploads.MAX_WAITING:
        raise web.HTTPConflict(text=f"{len(waiting)} of your files already wait for an OK. Send more once they are approved or removed.")
    up = secrets.token_hex(6)
    rel_dir = f"{UPLOAD_DIR}/{up}"
    base = SHARE.joinpath(*rel_dir.split("/"))
    queued = False
    try:
        await asyncio.to_thread(base.mkdir, parents=True, exist_ok=True)
        if shutil.disk_usage(base).free < uploads.MIN_FREE:
            raise web.HTTPInsufficientStorage(text="Home Assistant's disk is almost full.")
        tmp = base / ".upload.part"
        meta, name = await _read_upload(request, tmp)
        try:
            async with UPLOAD_LOCK:      # one at a time: a project can take a lot of memory
                info = await asyncio.to_thread(uploads.inspect, tmp)
                sliced = await asyncio.to_thread(uploads.slice_results, tmp)
                files = await asyncio.to_thread(uploads.store, tmp, SHARE, rel_dir, name, info)
        except uploads.Refused as err:
            log.info("Queue upload by %s (%s) refused: %s", by, client_ip(request), err)
            raise web.HTTPUnprocessableEntity(text=f"Not added: {err}.")
        title = str(meta.get("title") or "").strip() or re.sub(r"\.3mf$", "", name, flags=re.I).strip() or "Upload"
        mw = {}
        if info["printer"] and info["printer"] != STUDIO_MODEL:
            # Like a MakerWorld profile for another printer (2.11.2): the bridge converts its copy.
            made_for = info["printer"].removeprefix("Bambu Lab ")
            mw = {"convert_to": f"{STUDIO_MODEL} {info['nozzle'] or 0.4:g} nozzle", "converted_from": made_for,
                  "note": f"made for the {made_for}: the print bridge converts it for the {PRINTER_MODEL} (Bambu Studio slices it again)"}
        project = str(meta.get("project") or "").strip() or (title[:80] if len(files) > 1 else "")
        pid = await asyncio.to_thread(hist.projects.ensure, project, by) if project else ""
        names = {p["index"]: p["name"] for p in info["plates"]}
        for n, path in sorted(files.items()):
            est = sliced.get(n) or {}
            extra = {"held": True, "filaments": est.get("filaments"),
                     "mw": {**mw, **({"weight": est["weight"]} if est.get("weight") else {})},
                     "upload": {"id": up, "user": uid, **{k: info[k] for k in ("nozzle", "flow", "bed", "gcode") if info.get(k)}}}
            body = {"op": "add", "title": title if len(files) == 1 else f"{title} · {names.get(n) or f'plate {n}'}", "file": path,
                    "note": meta.get("note"), "project": pid,
                    "minutes": (meta.get("minutes") if len(files) == 1 else None) or (max(1, round(est["prediction"] / 60)) if est.get("prediction") else None)}
            await asyncio.to_thread(hist.queue.op, body, by, extra)
            queued = True
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err))
    finally:
        if not queued:
            await asyncio.to_thread(shutil.rmtree, base, True)
    await refresh_print_files(request.app)
    log.info("Queue upload by %s (%s): %s, %d plate(s), waits for an OK", by, client_ip(request), name[:100], len(files))
    await audit(request, "queue upload", f"{title} ({len(files)} plate(s))" if len(files) > 1 else title)
    asyncio.create_task(hist.publish(force=True))
    asyncio.create_task(_push_upload(request.app, up, title, by))
    return web.json_response(queue_payload(request.app))


async def queue_approve(request: web.Request, body: dict) -> web.Response:
    """Someone who may print looked at a sent file: ▶ and auto-start may take it now."""
    if request.get("claude"):
        raise web.HTTPForbidden(text="approving a sent file is the owner's decision: press OK on the page")
    hist, by = request.app["history"], who(request)
    try:
        item = await asyncio.to_thread(hist.queue.approve, str(body.get("id") or ""), by)
    except KeyError:
        raise web.HTTPNotFound(text="no such item")
    except ValueError as err:
        raise web.HTTPConflict(text=str(err))
    log.info("Queue approve %s by %s (%s)", item["id"], by, client_ip(request))
    await audit(request, "queue approve", item.get("title") or item["id"])
    asyncio.create_task(hist.publish(force=True))
    return web.json_response(queue_payload(request.app))


async def _push_upload(app, up: str, title: str, by: str):
    """Tells the owner's phone (option notify_service; unset = page only)."""
    service = (OPTIONS.get("notify_service") or "").strip().removeprefix("notify.")
    if not service:
        return
    url = (OPTIONS.get("public_url") or "").strip().rstrip("/")
    await _ha_post(app, f"services/notify/{service}", {
        "title": "📥 A file for the printer", "message": f"{by} sent \"{title}\". It waits in Up next for your OK.",
        "data": {"tag": f"pshare_upload_{up}", "group": "printer_share_uploads", **({"url": url} if url else {})}})


UPLOAD_LOCK = asyncio.Lock()


# ---------------------------------------------------------------- auto-start

# While the switch (AUTOSTART_ENTITY) is on and everything is ready (plate
# clear, printer online and idle, bridge online, nothing being sent), the
# FIRST queued item starts after a 30 s countdown, if it can be printed by
# the bridge (a single-plate .3mf on the PC, last attempt not refused). The
# countdown shows on the page and on the phone; Cancel (page, phone, or the
# HA button) stops it, and that item then waits until the plate is cleared
# again, the first item changes, or the switch is turned off and on.
# The order is respected: an unprintable first item blocks, it isn't skipped. Only
# files sent from the page that still wait for an OK (held, 2.13) are passed over:
# someone else's upload must not stop the owner's queue.
AUTO: dict = {"countdown": None, "skip": None, "plate_epoch": 0, "last_plate": None, "cancel_seen": None,
              "waiting": None, "on": False}


def autostart_view() -> dict:
    cd = AUTO["countdown"]
    return {"on": AUTO["on"], "waiting": AUTO["waiting"], "seconds": AUTOSTART_SECONDS,
            "countdown": {"item": cd["item"], "title": cd["title"], "left": max(0, round(cd["deadline"] - time.time()))}
            if cd else None}


async def _ha_post(app, path: str, payload: dict) -> bool:
    try:
        async with app["http"].post(f"{HA_API}/{path}", headers={"Authorization": f"Bearer {HA_TOKEN}"}, json=payload,
                                    timeout=aiohttp.ClientTimeout(total=10)) as resp:
            return resp.status == 200
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return False


async def _autostart_event(app, phase: str, title: str, reason: str = ""):
    if not await _ha_post(app, "events/printer_share_autostart",
                          {"phase": phase, "title": title, "seconds": AUTOSTART_SECONDS, "reason": reason}):
        log.warning("Auto-start: could not tell Home Assistant (%s)", phase)


async def autostart_cancel(app, reason: str, by_user: bool):
    cd = AUTO["countdown"]
    if not cd:
        return
    AUTO["countdown"] = None
    if by_user:
        AUTO["skip"] = {"item": cd["item"], "epoch": AUTO["plate_epoch"]}
        await asyncio.to_thread(app["history"].db.kv_set, "autostart_skip", AUTO["skip"])
    log.info("Auto-start countdown for '%s' stopped: %s", cd["title"], reason)
    await _autostart_event(app, "cancelled", cd["title"], reason)


def autostart_blockers(item: dict | None, items: list[dict], st: dict, pc) -> list[str]:
    """Why the first queued item can't auto-start now (empty = it can)."""
    if not item:
        return ["the queue is empty" if not any(i.get("held") for i in items) else "the files sent to the queue wait for an OK"]
    why = []
    pr = (item.get("print") or {}).get("state")
    # Files still waiting for an OK are passed over, so the next one may not be the first row.
    top = next((i for i in items if i.get("status") == "queued"), item)
    nr = "#1" if top.get("id") == item.get("id") else f"'{item.get('title')}'"
    bad = file_problem(pc, item.get("file"))
    if bad:
        why.append(f"{nr} can't be printed from here: {bad}" + (", or move a printable one up" if not item.get("file") else ""))
    if pr in ("refused", "failed", "cancelled"):
        why.append(f"{nr}'s last attempt was not sent: press ▶ to try it again")
    if pr in ("sent", "started"):
        why.append(f"{nr} was just sent and hasn't started yet")
    if any((i.get("print") or {}).get("state") in stores.IN_FLIGHT for i in items):
        why.append("a print is being sent")
    if not usable_bridges():
        why.append(no_bridge_reason())
    if st.get("online") != "on":
        why.append("the printer is offline")
    if st.get("print_status") in ACTIVE:
        why.append("the printer is busy")
    if st.get("plate_clear") != "on":
        why.append("the plate isn't marked clear")
    skip = AUTO["skip"]
    if skip and skip.get("item") == item.get("id") and skip.get("epoch") == AUTO["plate_epoch"]:
        why.append("its countdown was cancelled: it waits until the plate is cleared again")
    if time.time() - AUTO.get("last_request", 0) < 180:      # safety net against a double start
        why.append("a print was auto-started less than 3 minutes ago")
    return why


async def autostart_tick(app):
    http = app["http"]
    keys = {"on": AUTOSTART_ENTITY, "cancel": AUTOSTART_CANCEL_ENTITY, "plate_clear": PLATE_ENTITY,
            "online": f"binary_sensor.{PREFIX}_online", "print_status": f"sensor.{PREFIX}_print_status"}
    vals = dict(zip(keys, await asyncio.gather(*(fetch_state(http, e, None) for e in keys.values()))))
    hist = app["history"]
    # Plate cleared again (off -> on) starts a new "epoch": a cancelled item may count down again.
    if AUTO["last_plate"] == "on" and vals["plate_clear"] == "off":
        AUTO["plate_epoch"] += 1
    AUTO["last_plate"] = vals["plate_clear"] or AUTO["last_plate"]
    # The HA Cancel button (phone notification or dashboard) was pressed.
    if AUTO["cancel_seen"] is None:
        AUTO["cancel_seen"] = vals["cancel"] or ""
    elif vals["cancel"] and vals["cancel"] != AUTO["cancel_seen"]:
        AUTO["cancel_seen"] = vals["cancel"]
        await autostart_cancel(app, "cancelled from the phone", True)
    on = vals["on"] == "on"
    if on != AUTO["on"]:
        AUTO["on"] = on
        AUTO["skip"] = None                    # switching it off and on forgets a cancel
        log.info("Auto-start switched %s", "on" if on else "off")
    if not on:
        AUTO["waiting"] = None
        await autostart_cancel(app, "auto-start was switched off", False)
        return
    items = hist.queue.items()
    first = next((i for i in items if i.get("status") == "queued" and not i.get("held")), None)
    why = autostart_blockers(first, items, vals, app["printfiles"])
    AUTO["waiting"] = why[0] if why else None
    cd = AUTO["countdown"]
    if why:
        await autostart_cancel(app, why[0], False)
        return
    if cd and cd["item"] != first["id"]:
        await autostart_cancel(app, "the first item changed", False)
        cd = None
    if not cd:
        AUTO["countdown"] = {"item": first["id"], "title": first["title"], "deadline": time.time() + AUTOSTART_SECONDS}
        log.info("Auto-start: '%s' starts in %d s", first["title"], AUTOSTART_SECONDS)
        await _autostart_event(app, "countdown", first["title"])
        return
    if time.time() < cd["deadline"]:
        return
    # Time's up: check everything once more with fresh data, then press ▶.
    AUTO["countdown"] = None
    STATUS_CACHE["at"] = 0
    late = await print_blockers(app)
    if late:
        log.info("Auto-start: not started at the last check: %s", ", ".join(late))
        await _autostart_event(app, "cancelled", first["title"], late[0])
        return
    try:
        item = await asyncio.to_thread(hist.queue.request_print, first["id"], "auto-start")
    except (KeyError, ValueError) as err:
        log.info("Auto-start: not started: %s", err)
        await _autostart_event(app, "cancelled", first["title"], str(err))
        return
    await asyncio.to_thread(hist.events.add, "requested", item,
                            f"Auto-start: print of '{item['title']}' requested after the {AUTOSTART_SECONDS} s countdown.")
    AUTO["last_request"] = time.time()
    log.info("Auto-start: print of '%s' requested", item["title"])
    await _autostart_event(app, "sent", item["title"])


async def autostart_loop(app):
    try:
        AUTO["skip"] = await asyncio.to_thread(app["history"].db.kv_get, "autostart_skip")
    except Exception as err:  # noqa: BLE001
        log.warning("Auto-start: reading the last cancel failed: %s", err)
    while True:
        try:
            await autostart_tick(app)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Auto-start check failed")
        await asyncio.sleep(1 if AUTO["countdown"] else 4)


async def autostart_op(request: web.Request) -> web.Response:
    """{"op": "set", "on": bool} or {"op": "cancel"}. Anyone logged in (owner's
    choice, 2026-11-18). Claude sessions may cancel or switch off, never on."""
    body = await json_body(request)
    app = request.app
    if body.get("op") == "cancel":
        await autostart_cancel(app, f"cancelled on the page by {who(request)}", True)
        await audit(request, "auto-start cancel")
    elif body.get("op") == "set":
        on = body.get("on") is True
        if on and request.get("claude"):
            raise web.HTTPForbidden(text="switching auto-start on is the owner's decision")
        if not await _ha_post(app, f"services/input_boolean/turn_{'on' if on else 'off'}", {"entity_id": AUTOSTART_ENTITY}):
            raise web.HTTPBadGateway(text="Home Assistant did not answer")
        AUTO["on"] = on
        AUTO["skip"] = None
        if not on:
            AUTO["waiting"] = None
            await autostart_cancel(app, "auto-start was switched off", False)
        log.info("Auto-start switched %s by %s (%s)", "on" if on else "off", who(request), client_ip(request))
        await audit(request, f"auto-start {'on' if on else 'off'}")
    else:
        raise web.HTTPBadRequest(text="bad op")
    return web.json_response(queue_payload(app))


# ---------------------------------------------------------------- print bridge API

def _bridge_seen(request: web.Request) -> str:
    """Heartbeat of one bridge, known by its computer's host name; returns the host.
    A request without one (an older bridge's camera frame, a script) counts for nobody."""
    host = str(request.headers.get("X-Bridge-Host") or "").strip()[:80]
    if not host:
        return "?"
    b = BRIDGES.setdefault(host, {})
    b["seen"] = time.time()
    for k in ("version", "studio"):
        v = request.headers.get(f"X-Bridge-{k.capitalize()}")
        if v:
            b[k] = v[:80]
    # 1.6+: "ok" when its mount of HA's share is there (bridges before 1.6 don't say: no jobs for them).
    b["share"] = request.headers.get("X-Bridge-Share") == "ok"
    # 1.6.2+: why this computer can't run Studio now ("the Mac's screen is locked"), "" = it can.
    b["unable"] = str(request.headers.get("X-Bridge-Unable") or "").strip()[:120]
    # 1.6.3+: Dry run on (checks everything, never presses Send). Older bridges don't say: taken as live.
    b["dry"] = request.headers.get("X-Bridge-Dry") == "1"
    # 1.6.4+: the `claude` CLI is there (notifications, camera plate check). Older bridges don't say: taken as yes.
    b["claude"] = request.headers.get("X-Bridge-Claude", "1") != "0"
    # 1.6.5+: "0" when its Studio didn't show which printer it picked last time (a Mac). Older: yes.
    b["confirm"] = request.headers.get("X-Bridge-Confirm", "1") != "0"
    # 1.6.6+: "1" when it can convert a project made for another printer (its Studio's presets are there).
    b["convert"] = request.headers.get("X-Bridge-Convert") == "1"
    return host


STALE_S = 300     # a bridge that worked on a print and hasn't answered for 5 min: the print failed
STARTED = time.time()


def _bridge_alive(host: str | None) -> bool:
    if host is None:          # claimed by a bridge before 1.6 (no host): left alone, as before
        return True
    b = BRIDGES.get(host)
    if not b:                 # the app restarted meanwhile: give the bridge time to be heard again
        return time.time() - STARTED < STALE_S
    return time.time() - b.get("seen", 0) < STALE_S


async def expire_stale_prints(hist):
    for it in await asyncio.to_thread(hist.queue.expire_stale, _bridge_alive):
        msg = it["print"]["message"]
        log.warning("Bridge: %s -> failed: %s", it["id"], msg)
        await asyncio.to_thread(hist.events.add, "failed", it, msg)


async def bridge_status_payload(app) -> dict:
    st = await current_status(app)
    return {k: st.get(k) for k in ("online", "print_status", "current_stage", "task_name", "plate_clear", "progress",
                                   "door", "light")}


async def bridge_next(request: web.Request) -> web.Response:
    """Heartbeat + the next job (a requested print, now claimed by this bridge),
    who watches the plate, and queue items whose file is still on one computer
    (from before 2.10): the bridge that has the file copies it to the share."""
    host = _bridge_seen(request)
    hist, pf = request.app["history"], request.app["printfiles"]
    await expire_stale_prints(hist)
    usable = host in usable_bridges()
    nxt = next((i for i in hist.queue.items() if (i.get("print") or {}).get("state") == "requested"), None)
    job = await asyncio.to_thread(hist.queue.claim, host) if nxt and may_claim(host, nxt) else None
    if job and needs_convert(job):
        job = {**job, "convert_to": job["mw"]["convert_to"]}     # the bridge converts its copy (1.6.6)
    if job:
        why = await print_blockers(request.app)
        bad = file_problem(pf, job.get("file"))
        if bad:
            why.append(bad)
        if not why and job.get("colors"):
            try:
                job = await colored_job(request.app, job)        # 2.11: the copy with the picked colours
            except ValueError as err:
                why.append(str(err))
        if why:
            # Things changed since the button was pressed.
            msg = "Not sent: " + ", ".join(why) + "."
            job = await asyncio.to_thread(hist.queue.report, job["id"], "refused", msg)
            await asyncio.to_thread(hist.events.add, "refused", job, msg)
            job = None
    legacy = [{"id": i["id"], "file": i["file"]} for i in hist.queue.items()
              if usable and i.get("status") != "done" and i.get("file") and not is_share_path(i["file"])]
    return web.json_response({"job": job, "status": await bridge_status_payload(request.app),
                              "events_seq": hist.events.load()["seq"], "host": host, "usable": usable,
                              "plate_watcher": plate_watcher(), "print_folder": PRINT_FOLDER, "legacy_files": legacy})


async def bridge_status(request: web.Request) -> web.Response:
    _bridge_seen(request)
    return web.json_response({**await bridge_status_payload(request.app),
                              "blockers": await print_blockers(request.app), "plate_watcher": plate_watcher()})


async def bridge_report(request: web.Request) -> web.Response:
    """{"id", "state", "message", "details": {time, grams, printer, warnings, send_enabled}}"""
    host = _bridge_seen(request)
    body = await json_body(request)
    hist = request.app["history"]
    try:
        item = await asyncio.to_thread(hist.queue.report, str(body.get("id") or ""), str(body.get("state") or ""),
                                       str(body.get("message") or ""), body.get("details") or None, host)
    except KeyError:
        raise web.HTTPNotFound(text="no such item")
    except ValueError as err:
        raise web.HTTPConflict(text=str(err))
    if item["print"]["state"] in ("sent", "refused", "failed"):
        await asyncio.to_thread(hist.events.add, item["print"]["state"], item, item["print"].get("message") or "")
    log.info("Bridge %s: %s -> %s %s", host, item["id"], item["print"]["state"], item["print"].get("message") or "")
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- print files on the share (2.10)

async def refresh_print_files(app):
    """Re-read the print files on HA's share, then give queue items their
    previews and queued re-prints their file. Every 2 min (print_files_loop),
    and at once when a Claude session gives an item a file."""
    pf, hist = app["printfiles"], app["history"]
    lock = app.get("pf_lock")
    if lock:
        await lock.acquire()
    try:
        n = await asyncio.to_thread(pf.scan)
        lacking = [i for i in hist.queue.items() if i.get("file") and i.get("status") != "done"
                   and (not i.get("thumb") or not i.get("thumb_top"))]
        for path in pf.wanted([i["file"] for i in lacking])[:5]:
            try:
                pic, top = await asyncio.to_thread(pf.previews, path)
            except Exception as err:  # noqa: BLE001 (a broken or half-copied file: try again in 30 min)
                pf.failed[path] = time.time()
                log.info("Print files: no preview for %s (%s)", path, str(err)[:100])
                continue
            name = await hist._save_thumb(pic) if pic else None
            topname = (await hist._save_thumb(top) or "") if top else ""
            await asyncio.to_thread(pf.set_thumb, path, name, topname)
        for path in {i["file"] for i in lacking if pf.thumb(i["file"]) or pf.top(i["file"])}:
            await asyncio.to_thread(hist.queue.set_thumb, path, pf.thumb(path), pf.top(path))
        attached = await asyncio.to_thread(hist.queue.attach_files, lambda t: (pf.match(t) or {}).get("path"))
        if attached:
            log.info("Print files: %d queued re-print(s) got their .3mf", attached)
        return n
    finally:
        if lock:
            lock.release()


async def print_files_loop(app):
    first = True
    while True:
        try:
            n = await refresh_print_files(app)
            if first:
                log.info("Print files: %d .3mf on HA's share (%s, printer_files)", n, PRINT_FOLDER)
                first = False
            await expire_stale_prints(app["history"])      # also when no bridge polls any more
            await asyncio.to_thread(_cleanup_files, app["history"].queue.items())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Reading the print files failed")
        await asyncio.sleep(120)


async def bridge_frame(request: web.Request) -> web.Response:
    """One camera frame (JPEG) for the bridge's empty-plate check."""
    _bridge_seen(request)
    cam = (OPTIONS.get("photo_camera") or "camera.p2s_shared").strip()
    try:
        async with request.app["http"].get(f"{HA_API}/camera_proxy/{cam}", headers={"Authorization": f"Bearer {HA_TOKEN}"},
                                           timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status != 200:
                raise web.HTTPBadGateway(text=f"camera: HTTP {resp.status}")
            body = await resp.read()
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise web.HTTPBadGateway(text="camera unreachable")
    return web.Response(body=body, content_type="image/jpeg", headers={"Cache-Control": "no-store"})


async def bridge_plate(request: web.Request) -> web.Response:
    """The bridge saw an empty plate on the camera: {"clear": true, "reason": "..."}.
    Only marks it clear (never starts anything) and only while the printer is idle."""
    _bridge_seen(request)
    body = await json_body(request)
    st = await current_status(request.app)
    if not body.get("clear"):
        raise web.HTTPBadRequest(text="the bridge can only mark the plate clear")
    if st.get("print_status") in ACTIVE:
        raise web.HTTPConflict(text="printer is busy")
    if st.get("plate_clear") == "on":
        return web.json_response({"ok": True, "already": True})
    async with request.app["http"].post(f"{HA_API}/services/input_boolean/turn_on",
                                        headers={"Authorization": f"Bearer {HA_TOKEN}"}, json={"entity_id": PLATE_ENTITY},
                                        timeout=aiohttp.ClientTimeout(total=10)) as resp:
        if resp.status != 200:
            raise web.HTTPBadGateway(text=f"Home Assistant said {resp.status}")
    BRIDGE["plate_auto"] = {"at": time.time(), "reason": str(body.get("reason") or "")[:300]}
    STATUS_CACHE["at"] = 0
    log.info("Plate marked clear by the camera check: %s", BRIDGE["plate_auto"]["reason"])
    return web.json_response({"ok": True})


async def bridge_events(request: web.Request) -> web.Response:
    """Events after a seq, only those this bridge should relay: an item's
    session runs on the computer that queued it (session_host); items without
    one go to the bridge that watches the plate, so a message is sent once."""
    host = _bridge_seen(request)
    try:
        after = int(request.query.get("after", "0"))
    except ValueError:
        after = 0
    hist = request.app["history"]
    data = hist.events.after(after)
    watcher = plate_watcher()

    def relay_by(item_id):
        # The session's computer, if its bridge runs and has the `claude` CLI; else the watcher.
        it = next((i for i in items if i["id"] == item_id), None) or {}
        sh = it.get("session_host")
        b = BRIDGES.get(sh) if sh else None
        return sh if b and b.get("claude", True) and time.time() - b.get("seen", 0) < STALE_S else watcher
    items = hist.queue.items()
    data["events"] = [e for e in data["events"] if relay_by(e.get("item")) == host]
    return web.json_response(data)


async def plate(request: web.Request) -> web.Response:
    """{"clear": true|false}: sets the plate helper in Home Assistant."""
    body = await json_body(request)
    service = "turn_on" if body.get("clear") else "turn_off"
    try:
        async with request.app["http"].post(f"{HA_API}/services/input_boolean/{service}",
                                            headers={"Authorization": f"Bearer {HA_TOKEN}"},
                                            json={"entity_id": PLATE_ENTITY},
                                            timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                raise web.HTTPBadGateway(text=f"Home Assistant said {resp.status}")
    except aiohttp.ClientError:
        raise web.HTTPBadGateway(text="Home Assistant unreachable")
    STATUS_CACHE["at"] = 0  # the next /api/status shows it
    log.info("Plate marked %s by %s (%s)", "clear" if body.get("clear") else "not clear", who(request), client_ip(request))
    await audit(request, "plate " + ("clear" if body.get("clear") else "not clear"))
    return web.json_response({"ok": True})


async def plate_wash(request: web.Request) -> web.Response:
    """The plate was washed just now: {"note"?}. The page always records "now" (pshare can give a time)."""
    body = await json_body(request)
    row = await request.app["plate"].wash(None, who(request), str(body.get("note") or "")[:255] or None)
    log.info("Plate washed (%s) by %s (%s)", row["id"], who(request), client_ip(request))
    return web.json_response({"ok": True, "plate_wash": request.app["plate"].view()})


async def admin_plate_get(request: web.Request) -> web.Response:
    return web.json_response(await request.app["plate"].admin_view(), headers={"Cache-Control": "no-store"})


async def admin_plate_post(request: web.Request) -> web.Response:
    """pshare: {"op": "wash", "at"?: ISO with zone, "note"?, "plate"?} | {"op": "delete", "id": "W3"}."""
    body = await json_body(request)
    pl = request.app["plate"]
    try:
        if body.get("op") == "wash":
            row = await pl.wash(body.get("at"), who(request), body.get("note"), body.get("plate"))
        elif body.get("op") == "delete":
            row = await pl.delete(body.get("id"), who(request))
        else:
            raise web.HTTPBadRequest(text="op must be wash or delete")
    except KeyError as err:
        raise web.HTTPNotFound(text=str(err).strip("'"))
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err))
    return web.json_response({**await pl.admin_view(), "ok": True, "changed": row})


async def filament(request: web.Request) -> web.Response:
    """Filament drawer: stock, spending and usage per product (history.py)."""
    hist = request.app["history"]
    trays = await hist.trays(with_empty=True)
    await hist.refresh_spools(trays)
    await hist.refresh_nozzles()
    report = hist.filament_report(hist.entries(), [t for t in trays if not t.get("empty")])
    report["orders"] = await asyncio.to_thread(hist.orders.page, report.get("currency") or "")
    return web.json_response(report, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------- people (auth.py)

def me_view(request: web.Request) -> dict | None:
    u = request.get("user")
    if not u:
        return None
    return {"id": u.get("id"), "name": u.get("name"), "username": u.get("username"), "role": u.get("role"),
            "role_label": authmod.ROLES.get(u.get("role"), {}).get("label", u.get("role")),
            "perms": sorted(u.get("perms") or ()), "builtin": bool(u.get("builtin"))}


async def me(request: web.Request) -> web.Response:
    return web.json_response(me_view(request), headers={"Cache-Control": "no-store"})


async def account_page(request: web.Request) -> web.Response:
    return web.Response(text=ACCOUNT_HTML, content_type="text/html", headers={"Cache-Control": "no-store"})


async def account_get(request: web.Request) -> web.Response:
    u, auth = request["user"], request.app["auth"]
    sessions = await asyncio.to_thread(auth.sessions_of, u["id"])
    for s in sessions:
        s["current"] = s["id"] == u["sid"][:12]
    out = {"me": me_view(request), "sessions": sessions, "min_password": authmod.MIN_PASSWORD}
    return web.json_response(out, headers={"Cache-Control": "no-store"})


async def account_post(request: web.Request) -> web.Response:
    """Own account: {"op": "password", "current", "new"} | {"op": "logout_device", "id"} | {"op": "logout_others"}."""
    body = await json_body(request)
    u, auth = request["user"], request.app["auth"]
    op = body.get("op")
    if op == "password":
        if u["builtin"]:
            raise web.HTTPBadRequest(text="The built-in admin's password is set in the app's Configuration tab.")
        if not await asyncio.to_thread(auth.verify_user_password, u["id"], str(body.get("current") or "")[:200]):
            await asyncio.sleep(1)
            raise web.HTTPForbidden(text="The current password is wrong.")
        try:
            await asyncio.to_thread(auth.set_password, u["id"], str(body.get("new") or ""), keep_sid=u["sid"])
        except ValueError as err:
            raise web.HTTPBadRequest(text=str(err))
        await audit(request, "password changed", "own; other devices logged out")
    elif op == "logout_device":
        n = await asyncio.to_thread(auth.end_sessions, u["id"], only=str(body.get("id") or "")[:12] or "-")
        await audit(request, "device logged out", f"{n} session(s)")
    elif op == "logout_others":
        n = await asyncio.to_thread(auth.end_sessions, u["id"], keep=u["sid"])
        await audit(request, "other devices logged out", f"{n} session(s)")
    else:
        raise web.HTTPBadRequest(text="bad op")
    return await account_get(request)


async def users_get(request: web.Request) -> web.Response:
    auth = request.app["auth"]
    users, log_rows, shadowed, admin_sessions = await asyncio.gather(
        asyncio.to_thread(auth.list_users), asyncio.to_thread(auth.recent_audit, 150),
        asyncio.to_thread(auth.admin_shadowed), asyncio.to_thread(auth.sessions_of, 0))
    return web.json_response({
        "users": users, "audit": log_rows,
        "roles": [{"key": k, **v} for k, v in authmod.ROLES.items()],
        "perms": [{"key": k, "label": v} for k, v in authmod.PERMS.items()],
        "admin": {"username": auth.admin_username, "name": auth.admin_name, "shadowed": shadowed,
                  "devices": len(admin_sessions)},
        "me": me_view(request), "min_password": authmod.MIN_PASSWORD,
    }, headers={"Cache-Control": "no-store"})


async def users_post(request: web.Request) -> web.Response:
    """Admins: {"op": "create", username, name, role, password, perms?} |
    {"op": "update", id, name?, role?, perms?, enabled?} | {"op": "password", id, password} |
    {"op": "logout", id} | {"op": "delete", id}. `perms` = the ticked permissions;
    what differs from the role is stored per user."""
    body = await json_body(request)
    u, auth = request["user"], request.app["auth"]
    op = body.get("op")

    def deltas(role):
        if "perms" not in body or role not in authmod.ROLES:
            return None, None
        ticked = set(authmod.clean_perm_list(body.get("perms")))
        base = set(authmod.ROLES[role]["perms"])
        return sorted(ticked - base), sorted(base - ticked)

    try:
        if op == "create":
            role = str(body.get("role") or "viewer")
            add, remove = deltas(role)
            uid = await asyncio.to_thread(auth.create_user, str(body.get("username") or ""), str(body.get("name") or ""),
                                          role, str(body.get("password") or ""), add, remove, u["name"])
            await audit(request, "user added", f"{body.get('name')} ({body.get('username')}), {role}")
            return web.json_response({"ok": True, "id": uid})
        try:
            uid = int(body.get("id"))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="bad id")
        target = await asyncio.to_thread(auth.get_user, uid)
        if not target:
            raise web.HTTPNotFound(text="no such user")
        self_ = uid == u["id"]
        if op == "update":
            role = str(body.get("role") or target["role"])
            add, remove = deltas(role)
            if self_ and (body.get("enabled") is False or "users.manage" not in authmod.effective_perms(
                    role, add if add is not None else target["add"], remove if remove is not None else target["remove"])):
                raise web.HTTPBadRequest(text="You can't disable yourself or take away your own user management.")
            out = await asyncio.to_thread(auth.update_user, uid, name=body.get("name"), role=role, add=add, remove=remove,
                                          enabled=body.get("enabled") if "enabled" in body else None)
            changes = [f"{k}: {target[k]} → {out[k]}" for k in ("name", "role", "enabled") if target[k] != out[k]]
            if target["perms"] != out["perms"]:
                changes.append("permissions: " + (", ".join(out["perms"]) or "view only"))
            await audit(request, "user changed", f"{out['name']}: " + ("; ".join(changes) or "no change"))
        elif op == "password":
            await asyncio.to_thread(auth.set_password, uid, str(body.get("password") or ""),
                                    keep_sid=u["sid"] if self_ else None)
            await audit(request, "password reset", f"{target['name']} (devices logged out)")
        elif op == "logout":
            n = await asyncio.to_thread(auth.end_sessions, uid, keep=u["sid"] if self_ else None)
            await audit(request, "devices logged out", f"{target['name']}: {n}")
        elif op == "delete":
            if self_:
                raise web.HTTPBadRequest(text="You can't delete yourself.")
            await asyncio.to_thread(auth.delete_user, uid)
            await audit(request, "user deleted", f"{target['name']} ({target['username']})")
        else:
            raise web.HTTPBadRequest(text="bad op")
    except ValueError as err:
        raise web.HTTPBadRequest(text=str(err))
    except KeyError:
        raise web.HTTPNotFound(text="no such user")
    return web.json_response({"ok": True})


async def files_list(request: web.Request) -> web.Response:
    return web.json_response({"files": request.app["files"].listing()}, headers={"Cache-Control": "no-store"})


async def file_download(request: web.Request) -> web.StreamResponse:
    path = request.app["files"].resolve(request.match_info["path"])
    if path is None:
        raise web.HTTPNotFound()
    log.info("Download of %s by %s", path.name, client_ip(request))
    return web.FileResponse(path, headers={
        "Cache-Control": "private, no-store",
        "Content-Type": "application/octet-stream",
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(path.name)}",
    })


async def thumb(request: web.Request) -> web.Response:
    path = History.thumb_path(request.match_info["name"])
    if path is None:
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "private, max-age=86400"})


# ---------------------------------------------------------------- video

async def player_js(request: web.Request) -> web.Response:
    """go2rtc's player scripts, shipped in www/ (copied from www/ of the go2rtc
    version in the Dockerfile, MIT). go2rtc 1.9.15 serves its static files only through one
    handler at "/", which allow_paths drops (listing the script paths there does
    nothing), so asking go2rtc for them gave 404 -> "player not ready" (2.6.1).
    video-stream.js imports ./video-rtc.js unversioned: no-cache, not immutable."""
    return web.FileResponse(WWW / request.match_info["name"], headers={
        "Content-Type": "application/javascript", "Cache-Control": "no-cache"})


async def ws_proxy(request: web.Request) -> web.WebSocketResponse:
    client = web.WebSocketResponse(max_msg_size=0, heartbeat=30)
    await client.prepare(request)
    http = request.app["http"]
    try:
        # The stream name is fixed here, whatever the viewer asked for.
        async with http.ws_connect(f"{GO2RTC}/api/ws?src={STREAM}", max_msg_size=0) as upstream:

            async def viewer_to_go2rtc():
                async for msg in client:
                    if msg.type != WSMsgType.TEXT:
                        break
                    try:
                        if json.loads(msg.data).get("type") not in ALLOWED_WS_TYPES:
                            continue
                    except (ValueError, AttributeError):
                        continue
                    await upstream.send_str(msg.data)

            async def go2rtc_to_viewer():
                try:
                    async for msg in upstream:
                        if msg.type == WSMsgType.TEXT:
                            await client.send_str(msg.data)
                        elif msg.type == WSMsgType.BINARY:
                            await client.send_bytes(msg.data)
                        else:
                            break
                except ConnectionResetError:  # aiohttp ClientConnectionResetError subclasses it
                    pass  # the viewer closed the page

            tasks = [asyncio.create_task(viewer_to_go2rtc()), asyncio.create_task(go2rtc_to_viewer())]
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
    except aiohttp.ClientError as err:
        log.warning("go2rtc WebSocket failed: %s", err)
    finally:
        await client.close()
    return client


async def hls_proxy(request: web.Request) -> web.StreamResponse:
    tail = request.match_info["tail"]
    url = f"{GO2RTC}/api/hls/{tail}"
    try:
        async with request.app["http"].get(url, params=request.query) as resp:
            out = web.StreamResponse(status=resp.status)
            out.content_type = resp.headers.get("Content-Type", "application/octet-stream").split(";")[0]
            out.headers["Cache-Control"] = "no-store"
            out.headers.update(SECURITY_HEADERS)
            await out.prepare(request)
            async for chunk in resp.content.iter_chunked(64 * 1024):
                await out.write(chunk)
            await out.write_eof()
            return out
    except aiohttp.ClientError:
        raise web.HTTPServiceUnavailable()


# ---------------------------------------------------------------- go2rtc process

PROCS: dict = {}

async def run_go2rtc(app: web.Application):
    direct = f"rtspx://bblp:{quote(ACCESS_CODE, safe='')}@{PRINTER_IP}:322/streaming/live/1"
    config = {
        "api": {
            "listen": f"127.0.0.1:{GO2RTC_PORT}",
            "allow_paths": ["/api/ws", "/api/hls/playlist.m3u8", "/api/hls/segment.ts",
                            "/api/hls/init.mp4", "/api/hls/segment.m4s"],
        },
        "rtsp": {"listen": RTSP_OUT},
        "webrtc": {"listen": ""},
        "srtp": {"listen": ""},
        "streams": {STREAM: direct},
    }
    GO2RTC_CONFIG.write_text(json.dumps(config))
    GO2RTC_CONFIG.chmod(0o600)
    while True:
        proc = await asyncio.create_subprocess_exec("/usr/local/bin/go2rtc", "-c", str(GO2RTC_CONFIG))
        PROCS["go2rtc"] = proc
        code = await proc.wait()
        log.warning("go2rtc exited with code %s, restarting in 5 s", code)
        await asyncio.sleep(5)


async def on_startup(app: web.Application):
    app["http"] = aiohttp.ClientSession()
    app["go2rtc_task"] = asyncio.create_task(run_go2rtc(app))
    # Data: MariaDB (waits for it; HA starts MariaDB before apps like this one).
    stores.use(await dbmod.connect(app["http"], HA_TOKEN))
    app["auth"] = authmod.Auth(stores.DB, USERNAME, PASSWORD, ADMIN_NAME)
    if await asyncio.to_thread(app["auth"].admin_shadowed):
        log.warning("Users: a user has the Configuration tab's username (%s) and wins at login; "
                    "set your own admin username/password there", USERNAME)
    pruned = await asyncio.to_thread(app["auth"].prune)
    if any(pruned):
        log.info("Users: removed %d expired session(s), %d old activity line(s)", *pruned)
    global APP_VERSION
    if not APP_VERSION:
        try:
            async with app["http"].get("http://supervisor/addons/self/info", headers={"Authorization": f"Bearer {HA_TOKEN}"},
                                       timeout=aiohttp.ClientTimeout(total=10)) as resp:
                APP_VERSION = ((await resp.json(content_type=None)).get("data") or {}).get("version")
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            pass
    app["files"] = SharedFiles()
    app["printfiles"] = PrintFiles(stores.DB, "/share", (PRINT_FOLDER, "printer_files"), (UPLOAD_DIR,))
    await asyncio.to_thread(stores.DB.kv_delete, "pc_files", "pc_thumbs")   # 2.10: the PC lists are gone
    app["history"] = History(app["http"], HA_API, HA_TOKEN, OPTIONS, PREFIX)
    app["history"].printfiles = app["printfiles"]      # queue estimates from sliced .3mf files
    # Up next "realistic" estimate (2.5): when the running print ends, plate clear, auto-start on
    app["history"].eta_entities = {"end": END_TIME_ENTITY, "plate": PLATE_ENTITY, "autostart": AUTOSTART_ENTITY}
    app["history"].start()
    # Swap questions (2.3): page, and phone pushes via notify_service when set.
    app["swaps"] = Swaps(app["history"], app["http"], HA_API, HA_TOKEN, OPTIONS.get("notify_service") or "",
                         OPTIONS.get("public_url") or "", NOZZLE_STEADY)
    app["swaps"].audit = lambda name, detail: app["auth"].audit({"id": None, "name": name}, "swap answer", detail)
    app["swaps"].start()
    # Plate washes (2.7): HA button, reminders (notify_service), sensor.printer_plate.
    app["plate"] = Plate(app["history"], app["http"], HA_API, HA_TOKEN, OPTIONS, PREFIX)
    app["plate"].audit = lambda name, action, detail: app["auth"].audit({"id": None, "name": name}, action, detail)
    await app["plate"].refresh()
    app["plate"].start()
    app["bridge_token"] = bridge_token()
    app["autostart_task"] = asyncio.create_task(autostart_loop(app))
    app["pf_lock"] = asyncio.Lock()
    app["print_files_task"] = asyncio.create_task(print_files_loop(app))


async def on_cleanup(app: web.Application):
    app["go2rtc_task"].cancel()
    app["autostart_task"].cancel()
    app["print_files_task"].cancel()
    await app["history"].stop()
    await app["swaps"].stop()
    await app["plate"].stop()
    proc = PROCS.get("go2rtc")
    if proc and proc.returncode is None:
        proc.terminate()
    await app["http"].close()


def main():
    problems = []
    if not USERNAME or not PASSWORD:
        problems.append("the admin username and password")
    if not ACCESS_CODE:
        problems.append("access_code")
    if not PRINTER_IP or not PREFIX:
        problems.append("printer_ip and entity_prefix")
    if problems:
        log.error("Not configured: set %s in the app's Configuration tab, then restart.", ", ".join(problems))
        sys.exit(1)
    if len(PASSWORD) < 10:
        log.warning("The admin password is shorter than 10 characters; consider a longer one.")

    # 8 MB: an imported print carries its photo (base64, tools/import_app).
    app = web.Application(middlewares=[auth_middleware], client_max_size=8 * 1024 * 1024)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/login", login_page)
    app.router.add_post("/login", login_submit)
    app.router.add_get("/logout", logout)
    app.router.add_get("/", index)
    app.router.add_get("/account", account_page)
    app.router.add_get("/api/me", me)
    app.router.add_get("/api/account", account_get)
    app.router.add_post("/api/account", account_post)
    app.router.add_get("/api/users", users_get)
    app.router.add_post("/api/users", users_post)
    app.router.add_get("/app.js", app_js)
    for _name in DRAWER_FILES:
        app.router.add_get(f"/{_name}", drawer_file)
    app.router.add_get("/manifest.webmanifest", manifest)
    app.router.add_get("/pwa/{name}", pwa_file)
    app.router.add_get("/apple-touch-icon.png", pwa_file)
    app.router.add_get("/favicon.ico", pwa_file)
    app.router.add_get("/api/status", status)
    app.router.add_get("/api/graph", graph)
    app.router.add_get("/api/cover", cover)
    app.router.add_get("/api/history", history)
    app.router.add_get("/api/filament", filament)
    app.router.add_post("/api/note", note)
    app.router.add_post("/api/run", run_op)
    app.router.add_post("/api/fav", fav)
    app.router.add_get("/api/projects", projects_get)
    app.router.add_post("/api/project", project_op)
    app.router.add_get("/api/spool", spool_choices)
    app.router.add_post("/api/spool", spool_left)
    app.router.add_post("/api/swap", swap_answer)
    app.router.add_get("/api/admin/swaps", swaps_get)
    app.router.add_post("/api/admin/swaps", swap_answer)
    app.router.add_post("/api/grams", print_grams)
    app.router.add_get("/api/admin/queue", admin_queue)
    app.router.add_get("/api/admin/prints", admin_prints)
    app.router.add_post("/api/admin/import/print", admin_import_print)
    app.router.add_get("/api/admin/spools", admin_spools_get)
    app.router.add_post("/api/admin/spools", admin_spools_post)
    app.router.add_get("/api/admin/nozzles", admin_nozzles_get)
    app.router.add_post("/api/admin/nozzles", admin_nozzles_post)
    app.router.add_get("/api/admin/orders", admin_orders_get)
    app.router.add_post("/api/admin/orders", admin_orders_post)
    app.router.add_get("/api/queue", queue_get)
    app.router.add_post("/api/queue", queue_op)
    app.router.add_post("/api/queue/upload", queue_upload)
    app.router.add_post("/api/plate", plate)
    app.router.add_post("/api/plate/wash", plate_wash)
    app.router.add_get("/api/admin/plate", admin_plate_get)
    app.router.add_post("/api/admin/plate", admin_plate_post)
    app.router.add_post("/api/autostart", autostart_op)
    app.router.add_get("/api/bridge/next", bridge_next)
    app.router.add_get("/api/bridge/status", bridge_status)
    app.router.add_post("/api/bridge/report", bridge_report)
    app.router.add_get("/api/bridge/events", bridge_events)
    app.router.add_get("/api/bridge/frame", bridge_frame)
    app.router.add_post("/api/bridge/plate", bridge_plate)
    app.router.add_get("/api/thumb/{name}", thumb)
    app.router.add_get("/api/files", files_list)
    app.router.add_get("/api/file/{path:.+}", file_download)
    app.router.add_get("/api/ws", ws_proxy)
    app.router.add_get("/api/hls/{tail:.*}", hls_proxy)
    app.router.add_get(r"/{name:video-(?:rtc|stream)\.js}", player_js)
    log.info("%s listening on port %s", SITE_NAME, PORT)
    web.run_app(app, host="0.0.0.0", port=PORT, access_log=None, print=None)


if __name__ == "__main__":
    main()
