"""pshare: change Printer Share data (MariaDB) from this PC, for Claude sessions.

Talks to the app on the LAN (http://HA_HOST:8766) with the token in
\\\\HA_HOST\\config\\printer_share\\bridge_token.txt (a Mac: /Volumes/config/...;
local.json "token_file" or "shares" for another place). HA_HOST = --host HOST,
else ha_host in the repo's local.json (git-ignored, see local.example.json). Prints JSON.
Never presses print: printing stays the owner's decision (the API refuses).

  pshare.py prints [--days N] [--all]          past prints with ids (newest first)
  pshare.py note ID "text"                     set a comment ("" removes it)
  pshare.py fav ID on|off                      star / unstar
  pshare.py run ID delete|restore              hide / show a run (costs stay counted)
  pshare.py grams ID G [--note T]              grams a print really used (overrides planned x progress; "" removes)

  pshare.py queue                              Up next, with file + session
  pshare.py queue add "title" [--file PATH] [--session NAME] [--project NAME] [--minutes N] [--note T] [--link URL]
                                               --project: plates that belong together (2.4), by name; a new name makes a
                                               new project. Shown to everyone (viewers too): no private details, unlike --session
                                               --session: the Claude session the print bridge tells (sent, finished, ...):
                                               "me" = the one running this command, else its name as in the app; a
                                               shortened name is completed, one that isn't running here is refused
  pshare.py queue add --link https://makerworld.com/en/models/123#profileId-456   name, picture, time from MakerWorld;
                                               the print is then matched by its design id even under another name
  pshare.py queue edit ID [--title T] [--file PATH] [--session NAME] [--project NAME|""] [--minutes N] [--note T] [--link URL]
                                               --file (2.10): print files live on HA's share. A local .3mf is copied to
                                               <share>/print_jobs/ (the same file is reused; another file of that name
                                               that a queued item uses gets _2); a path on the share mount or a share
                                               path ("print_jobs/x.3mf") is used as is. Re-slice = run edit --file again
  pshare.py queue remove|done|requeue ID
  pshare.py queue reprint HISTORY_ID           queue a past print again (its .3mf on HA's share is found by name)

  pshare.py projects                           projects with their prints and queue items (a queue item's prints
                                               join its project by themselves when they print)
  pshare.py project assign HISTORY_ID "name"   put a past print in a project ("" takes it out)
  pshare.py project star P1 on|off             star a whole project (history favourites)
  pshare.py project rename P1 "name"

  pshare.py spools [--all]                     spools (on-order ones only with --all), pending slots;
                                               left_g/pct = ledger (start - prints + corrections), ams_pct = AMS hint
  pshare.py spool load S6 A3 [--from ISO]      S6 went into A3 (default: when the app saw the change, else now);
                                               EXT = the external spool (prints sent to it count to S6).
                                               "bambu" in the answer (spools without RFID): what to set on that tray
                                               in Bambu: preset, hex, rgb (R, G, B for Bambu's colour picker), ok =
                                               the tray already shows it
  pshare.py spool unload A3|EXT|S6 [--at ISO]  taken out, kept in storage
  pshare.py spool open S6 [--at ISO]           a sealed spool was opened (a load, its first print or
                                               --left below full do it too)
  pshare.py spool empty S6 [--at ISO]          used up
  pshare.py spool set S6 key=value ...         product, kg, shop, bought, state, rfid, note, opened, emptied
  pshare.py spool set S2 --left 510 [--note T] grams left (e.g. weighed): a correction entry in S2's ledger
  pshare.py spool add "Brand Product" [kg=1] [shop=..] [bought=YYYY-MM-DD] [state=sealed|on_order] [note=..]
  pshare.py spool dismiss A3                   forget a pending "which spool?"

  pshare.py nozzles                            nozzles (prints/hours/grams through each), the one on the printer,
                                               what the printer reports and a lasting mismatch
  pshare.py nozzle add 0.6 [type=hardened_steel|stainless_steel|tungsten_carbide] [flow=standard|high_flow]
                       [bought=YYYY-MM-DD] [shop=..] [note=..]
  pshare.py nozzle install N2 [--from ISO]     N2 went on the printer (default now); the one before came off then
  pshare.py nozzle undo                        drop the latest install (a mistake)
  pshare.py nozzle set N2 key=value ...        size, type, flow, bought, shop, note, state (ok|retired)
  pshare.py nozzle retire N2 [--at ISO]        worn out / broken

  pshare.py orders [O4]                        orders (newest first) with every line, landed prices and checks,
                                               and the price history per product; O4 = that order only
  pshare.py order add FILE.json [--make-spools]  record an order from a JSON file (fields: orders.py docstring;
                                               never names/addresses/phones); --make-spools creates the
                                               missing spools of its filament lines (on order, or sealed)
  pshare.py order set O4 key=value ...         change order fields (shop, order_no, placed, arrived, status,
                                               currency, rate, subtotal, shipping, vat, credit, total, paid, note)
  pshare.py order set O4 --file FILE.json      replace fields/lines from a JSON file
  pshare.py order arrived O4 [--at YYYY-MM-DD] parcel here: its on-order spools become sealed and its
                                               filament_prices.json purchases ("order": "O4") arrived
  pshare.py order delete O4                    remove an order recorded by mistake (its spools stay)

  pshare.py swaps                              open swap questions (what the app decided on its own about
                                               spools/nozzles; also on the page and pushed to the phone)
  pshare.py swap c12 ok|S21|storage|empty|dismiss   answer one: ok = the label matches / in storage,
                                               S21 = the label says S21 (its RFID tag moves to it)
  pshare.py swap nz yes|no                     the nozzle question ("did you swap to N2?")

  pshare.py plate                              plate wash status: last wash, plates / print hours / failed and
                                               paused prints since, due + why, recent washes, reminders sent
  pshare.py plate washed [--at ISO] [--note T] the plate was washed (default now)
  pshare.py plate delete W3                    remove a wash recorded by mistake (or a test)

ISO times need a zone: 2026-11-17T20:15+02:00 or ...Z.
"""

import argparse
import json
import os
import platform
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "bridge"))
import claude_sessions  # noqa: E402  (bridge/claude_sessions.py: --session names)
import share_files  # noqa: E402  (bridge/share_files.py: the share's paths, copying a file there)


def _local() -> dict:
    try:
        return json.loads((Path(__file__).resolve().parents[2] / "local.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _ha_host() -> str:
    """--host HOST (anywhere on the command line; taken out of it), else local.json's ha_host."""
    if "--host" in sys.argv:
        i = sys.argv.index("--host")
        host = sys.argv[i + 1] if i + 1 < len(sys.argv) else ""
        del sys.argv[i:i + 2]
        return host
    return LOCAL.get("ha_host") or ""


def token_file(host: str, local: dict) -> str:
    """local.json "token_file", else the token on HA's config share: local.json
    "shares"."config" if set, else \\\\host\\config (Windows) or /Volumes/config
    (a Mac, the share mounted in Finder)."""
    if local.get("token_file"):
        return local["token_file"]
    root = (local.get("shares") or {}).get("config")
    if not root:
        root = "\\\\" + host + "\\config" if os.name == "nt" else "/Volumes/config"
    return os.path.join(root, "printer_share", "bridge_token.txt")


LOCAL = _local()
HA_HOST = _ha_host()
BASE = f"http://{HA_HOST}:8766"
TOKEN_FILE = token_file(HA_HOST, LOCAL)


def call(method: str, path: str, body: dict | None = None):
    if not HA_HOST:
        sys.exit("No Home Assistant address: set ha_host in local.json (repo root, see local.example.json) or pass --host HOST")
    with open(TOKEN_FILE, encoding="utf-8") as f:
        token = f.read().strip()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 # X-Bridge-Host: this computer, so only its print bridge tells a --session what happened
                                 headers={"X-Bridge-Token": token, "Content-Type": "application/json",
                                          "X-Bridge-Host": platform.node()})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as err:
        sys.exit(f"error {err.code}: {err.read().decode(errors='replace').strip()}")
    except urllib.error.URLError as err:
        sys.exit(f"Printer Share not reachable: {err.reason}")


def share_file(path: str, item_id: str | None) -> str:
    """--file -> the file's path on HA's share: a share path or a path on this
    computer's mount of the share as is, a local .3mf copied there first."""
    root = share_files.share_root(HA_HOST, LOCAL)
    if not os.path.isabs(path) and "\\" not in path and path.lower().endswith(".3mf") and not os.path.isfile(path):
        return path.strip("/")                    # already a share path; the app checks it is there
    rel = share_files.to_share(path, root)
    if rel:
        return rel
    q = call("GET", "/api/admin/queue")
    names = {i.get("file") for i in q.get("items", []) if i.get("status") != "done" and i.get("id") != item_id}
    try:
        rel = share_files.publish(path, root, q.get("print_folder") or "print_jobs", lambda r: r in names)
    except (OSError, ValueError) as err:
        sys.exit(str(err))
    print(f"copied to HA's share: {rel}", file=sys.stderr)
    return rel


def session_name(name: str) -> str:
    """--session -> the running Claude session's real name, so the print bridge finds it."""
    name = name.strip()
    if not name:
        return name                              # edit --session "": tell nobody
    sessions = claude_sessions.running()
    if name.lower() == "me":
        return claude_sessions.own_name(sessions) or sys.exit(
            "--session me: can't tell which Claude session this is, give its name")
    if not sessions:
        return name                              # Claude Code's list can't be read here: as given
    found = claude_sessions.match(name, [s["name"] for s in sessions], shortened=True)
    if not found:
        sys.exit(f"no single running Claude session matches --session {name!r} (use --session me for this one). Running:\n  "
                 + "\n  ".join(sorted(s["name"] for s in sessions)))
    if found != name:
        print(f"session: {found}", file=sys.stderr)
    return found


def out(value):
    try:
        sys.stdout.reconfigure(encoding="utf-8")   # Windows consoles default to cp1252
    except (AttributeError, ValueError):
        pass
    print(json.dumps(value, ensure_ascii=False, indent=1))


def kv_pairs(pairs: list[str]) -> dict:
    d = {}
    for p in pairs:
        if "=" not in p:
            sys.exit(f"expected key=value, got {p!r}")
        k, v = p.split("=", 1)
        d[k.strip()] = v
    return d


def main(argv=None):
    ap = argparse.ArgumentParser(prog="pshare", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prints"); p.add_argument("--days", type=int, default=7); p.add_argument("--all", action="store_true")
    p = sub.add_parser("note"); p.add_argument("id"); p.add_argument("text")
    p = sub.add_parser("fav"); p.add_argument("id"); p.add_argument("state", choices=["on", "off"])
    p = sub.add_parser("run"); p.add_argument("id"); p.add_argument("op", choices=["delete", "restore"])
    p = sub.add_parser("grams"); p.add_argument("id"); p.add_argument("grams"); p.add_argument("--note")
    p = sub.add_parser("queue"); p.add_argument("op", nargs="?", choices=["add", "edit", "remove", "done", "requeue", "reprint"])
    p.add_argument("arg", nargs="?")
    for k in ("title", "file", "session", "project", "minutes", "note", "link"):
        p.add_argument(f"--{k}")
    sub.add_parser("projects")
    p = sub.add_parser("project"); p.add_argument("op", choices=["assign", "star", "rename"])
    p.add_argument("id"); p.add_argument("value")
    p = sub.add_parser("spools"); p.add_argument("--all", action="store_true")
    p = sub.add_parser("spool"); p.add_argument("op", choices=["load", "unload", "empty", "open", "set", "add", "dismiss"])
    p.add_argument("args", nargs="*"); p.add_argument("--from", dest="from_"); p.add_argument("--at")
    p.add_argument("--left", type=float); p.add_argument("--note")
    sub.add_parser("nozzles")
    p = sub.add_parser("nozzle"); p.add_argument("op", choices=["add", "install", "undo", "set", "retire"])
    p.add_argument("args", nargs="*"); p.add_argument("--from", dest="from_"); p.add_argument("--at")
    p = sub.add_parser("orders"); p.add_argument("id", nargs="?")
    p = sub.add_parser("order"); p.add_argument("op", choices=["add", "set", "arrived", "delete"])
    p.add_argument("args", nargs="*"); p.add_argument("--at"); p.add_argument("--file")
    p.add_argument("--make-spools", action="store_true")
    sub.add_parser("swaps")
    p = sub.add_parser("swap"); p.add_argument("id"); p.add_argument("answer")
    p = sub.add_parser("plate"); p.add_argument("op", nargs="?", choices=["washed", "delete"]); p.add_argument("id", nargs="?")
    p.add_argument("--at"); p.add_argument("--note"); p.add_argument("--plate")
    a = ap.parse_args(argv)

    if a.cmd == "prints":
        from datetime import datetime, timedelta, timezone
        rows = call("GET", "/api/admin/prints")["prints"]
        if not a.all:
            cut = (datetime.now(timezone.utc) - timedelta(days=a.days)).isoformat()
            rows = [r for r in rows if (r.get("start") or "") >= cut]
        out(rows)
    elif a.cmd == "note":
        out(call("POST", "/api/note", {"id": a.id, "text": a.text}))
    elif a.cmd == "fav":
        out(call("POST", "/api/fav", {"id": a.id, "fav": a.state == "on"}))
    elif a.cmd == "run":
        out(call("POST", "/api/run", {"id": a.id, "op": a.op}))
    elif a.cmd == "grams":
        out(call("POST", "/api/grams", {"id": a.id, "grams": a.grams.strip() or None, "note": a.note}))
    elif a.cmd == "queue":
        if not a.op:
            out(call("GET", "/api/admin/queue"))
            return
        if a.op == "reprint":
            if not a.arg:
                sys.exit("history id required (see: pshare.py prints)")
            res = call("POST", "/api/queue", {"op": "reprint", "run": a.arg})
            item = next((i for i in call("GET", "/api/admin/queue")["items"] if i["id"] == res.get("added")), None)
            out(item)
            return
        body = {"op": a.op}
        fields = {k: getattr(a, k) for k in ("title", "file", "session", "project", "minutes", "note", "link")
                  if getattr(a, k) is not None}
        if fields.get("session"):
            fields["session"] = session_name(fields["session"])
        if fields.get("file"):
            fields["file"] = share_file(fields["file"], None if a.op == "add" else a.arg)
        if a.op == "add":
            body.update(fields, title=a.arg or fields.get("title"))
        else:
            if not a.arg:
                sys.exit("queue item id required (see: pshare.py queue)")
            body.update(fields, id=a.arg)
        call("POST", "/api/queue", body)
        out(call("GET", "/api/admin/queue"))
    elif a.cmd == "projects":
        out(call("GET", "/api/projects"))
    elif a.cmd == "project":
        if a.op == "assign":
            body = {"op": "assign", "print": a.id, "project": a.value}
        elif a.op == "star":
            if a.value not in ("on", "off"):
                sys.exit("usage: project star P1 on|off")
            body = {"op": "star", "id": a.id, "on": a.value == "on"}
        else:
            body = {"op": "rename", "id": a.id, "name": a.value}
        out(call("POST", "/api/project", body))
    elif a.cmd == "spools":
        d = call("GET", "/api/admin/spools")
        keep = ("id", "product", "state", "slot", "pct", "left_g", "used_g", "corrected_g", "prints", "ams_pct", "ams_gap",
                "rfid", "guessed", "note")
        rows = [{k: r.get(k) for k in keep} for r in d["spools"] if a.all or r["state"] != "on_order"]
        out({"spools": rows, "pending": d["pending"],
             "on_order": sum(1 for r in d["spools"] if r["state"] == "on_order")})
    elif a.cmd == "spool":
        x = a.args
        body = {"op": a.op}
        if a.op == "load":
            if len(x) != 2:
                sys.exit("usage: spool load S6 A3|EXT [--from ISO]")
            body.update(spool=x[0], slot=x[1])
            if a.from_:
                body["from"] = a.from_
        elif a.op == "open":
            if len(x) != 1:
                sys.exit("usage: spool open S6 [--at ISO]  (a sealed spool was opened)")
            body["spool"] = x[0]
            if a.at:
                body["at"] = a.at
        elif a.op in ("unload", "empty"):
            if len(x) != 1:
                sys.exit(f"usage: spool {a.op} A3|EXT|S6 [--at ISO]")
            body["spool" if x[0].upper().startswith("S") else "slot"] = x[0]
            if a.at:
                body["at"] = a.at
        elif a.op == "set" and a.left is not None:
            if len(x) != 1:
                sys.exit("usage: spool set S2 --left 510 [--note T]")
            body = {"op": "left", "spool": x[0], "left": a.left, "note": a.note}
        elif a.op == "set":
            if len(x) < 2:
                sys.exit("usage: spool set S6 key=value ...  (or --left G)")
            body.update(kv_pairs(x[1:]), spool=x[0])
        elif a.op == "add":
            if not x:
                sys.exit('usage: spool add "Brand Product" [kg=1] [shop=..] [bought=..] [state=..] [note=..]')
            body.update(kv_pairs(x[1:]), product=x[0])
        elif a.op == "dismiss":
            if len(x) != 1:
                sys.exit("usage: spool dismiss A3")
            body["slot"] = x[0]
        out(call("POST", "/api/admin/spools", body))
    elif a.cmd == "orders":
        d = call("GET", "/api/admin/orders")
        if a.id:
            o = next((x for x in d["orders"] if x["id"] == a.id.upper()), None)
            if not o:
                sys.exit(f"no order {a.id}")
            out(o)
        else:
            out(d)
    elif a.cmd == "order":
        x = a.args
        if a.op == "add":
            if len(x) != 1:
                sys.exit("usage: order add FILE.json [--make-spools]")
            body = json.loads(Path(x[0]).read_text(encoding="utf-8"))
            body.update(op="add", make_spools=a.make_spools)
        elif a.op == "set":
            if not x or (len(x) == 1 and not a.file):
                sys.exit("usage: order set O4 key=value ... | order set O4 --file FILE.json")
            body = json.loads(Path(a.file).read_text(encoding="utf-8")) if a.file else {}
            body.update(kv_pairs(x[1:]), op="set", order=x[0])
        elif a.op == "arrived":
            if len(x) != 1:
                sys.exit("usage: order arrived O4 [--at YYYY-MM-DD]")
            body = {"op": "arrived", "order": x[0], "at": a.at}
        else:
            if len(x) != 1:
                sys.exit("usage: order delete O4")
            body = {"op": "delete", "order": x[0]}
        out(call("POST", "/api/admin/orders", body))
    elif a.cmd == "nozzles":
        out(call("GET", "/api/admin/nozzles"))
    elif a.cmd == "nozzle":
        x = a.args
        body = {"op": a.op}
        if a.op == "add":
            if not x:
                sys.exit("usage: nozzle add 0.6 [type=..] [flow=..] [bought=..] [shop=..] [note=..]")
            body.update(kv_pairs(x[1:]), size=x[0])
        elif a.op == "install":
            if len(x) != 1:
                sys.exit("usage: nozzle install N2 [--from ISO]")
            body["nozzle"] = x[0]
            if a.from_:
                body["from"] = a.from_
        elif a.op == "undo":
            if x:
                sys.exit("usage: nozzle undo")
        elif a.op == "set":
            if len(x) < 2:
                sys.exit("usage: nozzle set N2 key=value ...")
            body.update(kv_pairs(x[1:]), nozzle=x[0])
        elif a.op == "retire":
            if len(x) != 1:
                sys.exit("usage: nozzle retire N2 [--at ISO]")
            body["nozzle"] = x[0]
            if a.at:
                body["at"] = a.at
        out(call("POST", "/api/admin/nozzles", body))
    elif a.cmd == "swaps":
        out(call("GET", "/api/admin/swaps"))
    elif a.cmd == "swap":
        out(call("POST", "/api/admin/swaps", {"id": a.id, "answer": a.answer}))
    elif a.cmd == "plate":
        if a.op == "washed":
            if a.id:
                sys.exit('usage: plate washed [--at ISO] [--note "..."]')
            body = {"op": "wash", "at": a.at, "note": a.note, "plate": a.plate}
        elif a.op == "delete":
            if not a.id:
                sys.exit("usage: plate delete W3 (ids: pshare.py plate)")
            body = {"op": "delete", "id": a.id}
        else:
            d = call("GET", "/api/admin/plate")
            out({k: d.get(k) for k in ("wash", "since", "due", "reasons", "limits", "washes", "events", "reminders",
                                       "button", "notify", "early_layers")})
            return
        d = call("POST", "/api/admin/plate", body)
        out({k: d.get(k) for k in ("changed", "wash", "since", "due", "reasons")})


if __name__ == "__main__":
    main()
