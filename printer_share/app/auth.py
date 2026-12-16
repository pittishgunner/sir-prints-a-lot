"""People who can open Printer Share: users, roles, sessions, activity log.

- The login in the app's Configuration tab is the built-in admin (id 0). It
  lives in the config, not the database, so it always works, can't be locked
  out from the admin page, and changing it there logs its devices out.
- Everyone else is a row in `users` (MariaDB), added on the /account page.
- A role is a preset of permissions; per user, single permissions can be
  added or taken away (perms_add / perms_remove). Admins always have all.
- Sessions: one row per device (`sessions`, the cookie holds a random token,
  the table only its SHA-256). They slide: every use moves the expiry
  forward, so family and friends stay logged in (owner's wish, 2026-11-19);
  a device unused for IDLE_DAYS has to log in again. Disabling a user,
  resetting their password or "log out" ends sessions at once.
- Passwords: scrypt (Python's hashlib), one salt per user.

All methods are blocking (PyMySQL); server.py calls them via asyncio.to_thread.
"""

import base64
import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger("printer_share.auth")

IDLE_DAYS = 365                 # a device unused this long logs in again
TOUCH_S = 600                   # last_seen is written at most this often per session
CACHE_S = 15                    # resolved sessions are re-checked in the DB this often
AUDIT_KEEP_DAYS = 365
MIN_PASSWORD = 8

# Permissions (seeing the page is the base every user has).
PERMS = {
    "history.annotate": "Comment on and star past prints",
    "queue.edit": "Add, edit, reorder and remove queue items, re-print",
    "queue.upload": "Send .3mf files to the queue (each waits for an OK from someone who may start prints)",
    "print": "Start prints (▶), auto-start, mark the plate clear",
    "history.manage": "Delete and restore past runs",
    "spools.manage": "Change spools and filament",
    "control": "Control the printer (pause, stop, light…), for LAN mode later",
    "users.manage": "Manage users (this page)",
}
ROLES = {
    "viewer": {"label": "Viewer", "about": "Watches: camera, status, history, files. Changes nothing.",
               "perms": []},
    "queue": {"label": "Queue", "about": "Viewer + comments, favourites and the queue. Can't start prints.",
              "perms": ["history.annotate", "queue.edit"]},
    "operator": {"label": "Operator", "about": "Queue + starts prints, auto-start, plate, deletes runs.",
                 "perms": ["history.annotate", "queue.edit", "print", "history.manage"]},
    "admin": {"label": "Admin", "about": "Everything, including managing users.",
              "perms": list(PERMS)},
}
USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,39}$")

SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(dt: datetime | None) -> str | None:
    return dt.replace(tzinfo=timezone.utc).isoformat(timespec="seconds") if dt else None


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, dklen=32, maxmem=64 * 1024 * 1024, **SCRYPT)
    b = lambda x: base64.b64encode(x).decode()        # noqa: E731
    return f"scrypt${SCRYPT['n']}${SCRYPT['r']}${SCRYPT['p']}${b(salt)}${b(h)}"


def verify_password(password: str, stored: str | None) -> bool:
    try:
        kind, n, r, p, salt, h = (stored or "").split("$")
        if kind != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=32, maxmem=64 * 1024 * 1024)
        return hmac.compare_digest(got, base64.b64decode(h))
    except (ValueError, TypeError):
        return False


_DUMMY = hash_password(secrets.token_hex(8))      # same work for unknown usernames


def effective_perms(role: str, add: list[str] | None, remove: list[str] | None) -> set[str]:
    if role == "admin":
        return set(PERMS)
    base = set(ROLES.get(role, ROLES["viewer"])["perms"])
    return {p for p in (base | set(add or [])) - set(remove or []) if p in PERMS}


def _split(text) -> list[str]:
    return [p for p in (text or "").split(",") if p]


def clean_perm_list(values) -> list[str]:
    return sorted({str(v) for v in values or [] if str(v) in PERMS})


class Auth:
    def __init__(self, db, admin_username: str, admin_password: str, admin_name: str = "Admin"):
        self.db = db
        self.admin_username = admin_username.strip().lower()
        self.admin_password = admin_password
        self.admin_name = admin_name or "Admin"
        # Changing the config login logs the built-in admin's devices out.
        self.admin_fp = hashlib.sha256(f"{self.admin_username}\0{admin_password}".encode()).hexdigest()[:16]
        self.cache: dict[str, tuple[float, dict]] = {}
        self.lock = threading.Lock()

    # ------------------------------------------------------------ principals

    def _admin_principal(self) -> dict:
        return {"id": 0, "username": self.admin_username, "name": self.admin_name, "role": "admin",
                "perms": set(PERMS), "builtin": True}

    @staticmethod
    def _user_principal(row) -> dict:
        uid, username, name, role, add, remove = row[:6]
        return {"id": uid, "username": username, "name": name or username, "role": role,
                "perms": effective_perms(role, _split(add), _split(remove)), "builtin": False}

    def _forget(self, *, user_id: int | None = None, sid: str | None = None):
        with self.lock:
            if user_id is None and sid is None:
                self.cache.clear()
                return
            for k in [k for k, (_, p) in self.cache.items() if (sid and k == sid) or (user_id is not None and p["id"] == user_id)]:
                del self.cache[k]

    def admin_shadowed(self) -> bool:
        """True while a database user has the config login's username (that user wins at login)."""
        return bool(self.db.call(lambda cur: cur.execute("SELECT 1 FROM users WHERE username=%s", (self.admin_username,))))

    # ------------------------------------------------------------ login / sessions

    def check_login(self, username: str, password: str) -> dict | None:
        username = username.strip().lower()

        def q(cur):
            cur.execute("SELECT id, username, name, role, perms_add, perms_remove, pw_hash, enabled FROM users"
                        " WHERE username=%s", (username,))
            return cur.fetchone()
        row = self.db.call(q) if username else None
        if row:
            # A database user with this name wins, even over the config login.
            if verify_password(password, row[6]) and row[7]:
                return self._user_principal(row)
            return None
        verify_password(password, _DUMMY)
        if (self.admin_username and hmac.compare_digest(username.encode(), self.admin_username.encode())
                and hmac.compare_digest(password.encode(), self.admin_password.encode())):
            return self._admin_principal()
        return None

    def create_session(self, principal: dict, ip: str, agent: str) -> str:
        token = secrets.token_urlsafe(32)
        sid = hashlib.sha256(token.encode()).hexdigest()
        now = _now()

        def q(cur):
            cur.execute("INSERT INTO sessions (id, user_id, cred, created_at, last_seen, ip, agent) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                        (sid, principal["id"], self.admin_fp if principal["builtin"] else None, now, now, ip[:64], agent[:255]))
            if not principal["builtin"]:
                cur.execute("UPDATE users SET last_seen=%s WHERE id=%s", (now, principal["id"]))
        self.db.call(q)
        return token

    @staticmethod
    def sid_of(token: str | None) -> str | None:
        if not token or len(token) > 100:
            return None
        return hashlib.sha256(token.encode()).hexdigest()

    def resolve(self, token: str | None, ip: str = "") -> tuple[dict | None, bool]:
        """Session cookie -> (principal, touched). touched = last_seen was moved
        forward now, so the caller re-sends the cookie (sliding expiry)."""
        sid = self.sid_of(token)
        if not sid:
            return None, False
        with self.lock:
            hit = self.cache.get(sid)
            if hit and time.time() - hit[0] < CACHE_S:
                return hit[1], False

        def q(cur):
            cur.execute("SELECT s.user_id, s.cred, s.last_seen, u.id, u.username, u.name, u.role, u.perms_add,"
                        " u.perms_remove, u.enabled FROM sessions s LEFT JOIN users u ON u.id = s.user_id WHERE s.id=%s", (sid,))
            row = cur.fetchone()
            if not row:
                return None, False
            user_id, cred, last_seen = row[:3]
            now = _now()
            if last_seen < now - timedelta(days=IDLE_DAYS):
                cur.execute("DELETE FROM sessions WHERE id=%s", (sid,))
                return None, False
            if user_id == 0:
                if cred != self.admin_fp:
                    cur.execute("DELETE FROM sessions WHERE id=%s", (sid,))
                    return None, False
                p = self._admin_principal()
            else:
                if row[3] is None or not row[9]:
                    cur.execute("DELETE FROM sessions WHERE id=%s", (sid,))
                    return None, False
                p = self._user_principal(row[3:])
            touched = (now - last_seen).total_seconds() > TOUCH_S
            if touched:
                cur.execute("UPDATE sessions SET last_seen=%s, ip=%s WHERE id=%s", (now, ip[:64], sid))
                if user_id:
                    cur.execute("UPDATE users SET last_seen=%s WHERE id=%s", (now, user_id))
            return p, touched
        p, touched = self.db.call(q)
        if p:
            p = {**p, "sid": sid}
            with self.lock:
                self.cache[sid] = (time.time(), p)
        return p, touched

    def end_session(self, sid: str):
        self.db.call(lambda cur: cur.execute("DELETE FROM sessions WHERE id=%s", (sid,)))
        self._forget(sid=sid)

    def sessions_of(self, user_id: int) -> list[dict]:
        def q(cur):
            cur.execute("SELECT id, created_at, last_seen, ip, agent FROM sessions WHERE user_id=%s ORDER BY last_seen DESC", (user_id,))
            return cur.fetchall()
        return [{"id": r[0][:12], "created": _iso(r[1]), "last_seen": _iso(r[2]), "ip": r[3], "agent": r[4]}
                for r in self.db.call(q)]

    def end_sessions(self, user_id: int, *, only: str | None = None, keep: str | None = None) -> int:
        """Ends one session (only = the 12-char id shown on the page) or all of a
        user's sessions except `keep` (a full sid)."""
        def q(cur):
            if only:
                return cur.execute("DELETE FROM sessions WHERE user_id=%s AND id LIKE %s", (user_id, only[:12] + "%"))
            return cur.execute("DELETE FROM sessions WHERE user_id=%s AND id<>%s", (user_id, keep or ""))
        n = self.db.call(q)
        self._forget(user_id=user_id)
        return n

    # ------------------------------------------------------------ users

    def list_users(self) -> list[dict]:
        def q(cur):
            cur.execute("SELECT u.id, u.username, u.name, u.role, u.perms_add, u.perms_remove, u.enabled, u.created_at,"
                        " u.created_by, u.last_seen, u.pw_changed, COUNT(s.id) FROM users u LEFT JOIN sessions s ON s.user_id=u.id"
                        " GROUP BY u.id ORDER BY u.name")
            return cur.fetchall()
        out = []
        for r in self.db.call(q):
            out.append({"id": r[0], "username": r[1], "name": r[2], "role": r[3], "add": _split(r[4]), "remove": _split(r[5]),
                        "perms": sorted(effective_perms(r[3], _split(r[4]), _split(r[5]))), "enabled": bool(r[6]),
                        "created": _iso(r[7]), "created_by": r[8], "last_seen": _iso(r[9]), "pw_changed": _iso(r[10]),
                        "devices": r[11]})
        return out

    def _check_fields(self, name, role, add, remove):
        if not name or len(name) > 60:
            raise ValueError("Name: 1 to 60 characters.")
        if role not in ROLES:
            raise ValueError("Unknown role.")
        return clean_perm_list(add), clean_perm_list(remove)

    @staticmethod
    def check_password(pw: str):
        if len(pw) < MIN_PASSWORD:
            raise ValueError(f"The password needs at least {MIN_PASSWORD} characters.")
        if len(pw) > 200:
            raise ValueError("The password is too long.")

    def create_user(self, username: str, name: str, role: str, password: str, add=None, remove=None, by: str = "") -> int:
        username = username.strip().lower()
        name = name.strip()
        if not USERNAME_RE.match(username):
            raise ValueError("Username: 2-40 lowercase letters, digits, dot, dash or underscore.")
        if username == self.admin_username:
            raise ValueError("That username is the built-in admin's (Configuration tab).")
        add, remove = self._check_fields(name, role, add, remove)
        self.check_password(password)

        def q(cur):
            cur.execute("SELECT 1 FROM users WHERE username=%s", (username,))
            if cur.fetchone():
                raise ValueError("That username is taken.")
            cur.execute("INSERT INTO users (username, name, pw_hash, role, perms_add, perms_remove, enabled, created_at,"
                        " created_by, pw_changed) VALUES (%s,%s,%s,%s,%s,%s,1,%s,%s,%s)",
                        (username, name, hash_password(password), role, ",".join(add) or None, ",".join(remove) or None,
                         _now(), by[:60], _now()))
            return cur.lastrowid
        return self.db.tx(q)

    def get_user(self, uid: int) -> dict | None:
        return next((u for u in self.list_users() if u["id"] == uid), None)

    def update_user(self, uid: int, *, name=None, role=None, add=None, remove=None, enabled=None):
        u = self.get_user(uid)
        if not u:
            raise KeyError("no such user")
        name = u["name"] if name is None else str(name).strip()
        role = u["role"] if role is None else str(role)
        add = u["add"] if add is None else add
        remove = u["remove"] if remove is None else remove
        add, remove = self._check_fields(name, role, add, remove)
        # Store only real changes against the role.
        base = set(ROLES[role]["perms"])
        add = [p for p in add if p not in base]
        remove = [p for p in remove if p in base]
        enabled = u["enabled"] if enabled is None else bool(enabled)
        self.db.call(lambda cur: cur.execute(
            "UPDATE users SET name=%s, role=%s, perms_add=%s, perms_remove=%s, enabled=%s WHERE id=%s",
            (name, role, ",".join(add) or None, ",".join(remove) or None, int(enabled), uid)))
        if not enabled:
            self.end_sessions(uid)
        self._forget(user_id=uid)
        return self.get_user(uid)

    def set_password(self, uid: int, password: str, *, keep_sid: str | None = None):
        """New password; every other device of that user is logged out."""
        self.check_password(password)
        n = self.db.call(lambda cur: cur.execute("UPDATE users SET pw_hash=%s, pw_changed=%s WHERE id=%s",
                                                 (hash_password(password), _now(), uid)))
        if not n:
            raise KeyError("no such user")
        self.end_sessions(uid, keep=keep_sid)

    def verify_user_password(self, uid: int, password: str) -> bool:
        def q(cur):
            cur.execute("SELECT pw_hash FROM users WHERE id=%s", (uid,))
            return cur.fetchone()
        row = self.db.call(q)
        return bool(row) and verify_password(password, row[0])

    def delete_user(self, uid: int):
        def q(cur):
            cur.execute("DELETE FROM sessions WHERE user_id=%s", (uid,))
            return cur.execute("DELETE FROM users WHERE id=%s", (uid,))
        if not self.db.tx(q):
            raise KeyError("no such user")
        self._forget(user_id=uid)

    # ------------------------------------------------------------ activity log

    def audit(self, principal: dict | None, action: str, detail: str = "", ip: str = ""):
        p = principal or {}
        try:
            self.db.call(lambda cur: cur.execute(
                "INSERT INTO audit (at, user_id, who, action, detail, ip) VALUES (%s,%s,%s,%s,%s,%s)",
                (_now(), p.get("id"), str(p.get("name") or "")[:60], action[:40], detail[:500], ip[:64])))
        except Exception as err:  # noqa: BLE001
            log.warning("Activity log write failed: %s", err)

    def recent_audit(self, limit: int = 150) -> list[dict]:
        def q(cur):
            cur.execute("SELECT at, user_id, who, action, detail, ip FROM audit ORDER BY id DESC LIMIT %s", (limit,))
            return cur.fetchall()
        return [{"at": _iso(r[0]), "user_id": r[1], "who": r[2], "action": r[3], "detail": r[4], "ip": r[5]}
                for r in self.db.call(q)]

    def prune(self) -> tuple[int, int]:
        def q(cur):
            a = cur.execute("DELETE FROM sessions WHERE last_seen < %s", (_now() - timedelta(days=IDLE_DAYS),))
            b = cur.execute("DELETE FROM audit WHERE at < %s", (_now() - timedelta(days=AUDIT_KEEP_DAYS),))
            return a, b
        return self.db.call(q)
