"""Bring the data of another Bambu printer app into Sir prints-a-lot.

Made for the "Printer Share"-style app that serves /api/history, /api/filament,
/api/files and /finish/<id>.jpg behind a form login (POST /login). Two steps,
so the export can be checked before anything is written:

  python import_app.py export https://old-app.example OUTDIR
      Logs in (asks for username + password), saves the JSON, the result
      photos and the shared 3MF/STL files into OUTDIR. Reads only.

  python import_app.py import OUTDIR --host 192.168.1.20 [--dry-run]
      Writes into Sir prints-a-lot on that Home Assistant (LAN, with the token
      in \\\\HOST\\config\\printer_share\\bridge_token.txt):
        - every print as a local record: result photo, failed prints' progress
          (the print list itself comes from Bambu Cloud: the ids match);
        - comments and stars, if the export has any;
        - filament_prices.json, when there is none yet;
        - the spools (S1..), when there are none yet: state, AMS slot, grams left;
        - the shared files, copied into \\\\HOST\\share\\printer_files.
      On a Mac, mount HOST's config and share shares in Finder first (Go ->
      Connect to Server -> smb://HOST/config, smb://HOST/share): /Volumes/...
      Wait until the app shows the Bambu Cloud history before importing, so
      the photos join those prints instead of standing alone.

Python 3.10+, standard library only. Never prints anything on the printer.
"""

import argparse
import base64
import getpass
import http.cookiejar
import json
import os
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SLOTS = {"A1", "A2", "A3", "A4", "Ext"}      # the app's slots (stores.Spools.SLOTS)


# ---------------------------------------------------------------- export

def export(url: str, out: Path):
    url = url.rstrip("/")
    out.mkdir(parents=True, exist_ok=True)
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    user = input(f"Username on {url}: ").strip()
    pw = getpass.getpass("Password: ")
    form = urllib.parse.urlencode({"username": user, "password": pw}).encode()
    opener.open(urllib.request.Request(f"{url}/login", data=form, method="POST"), timeout=30).read()

    def get(path: str) -> bytes:
        with opener.open(f"{url}{path}", timeout=60) as resp:
            return resp.read()

    def get_json(path: str):
        try:
            body = get(path)
        except urllib.error.HTTPError as err:
            sys.exit(f"{path}: HTTP {err.code} (wrong username or password?)")
        try:
            return json.loads(body)
        except ValueError:
            sys.exit(f"{path} did not return JSON: wrong username or password?")

    data = {"source": url, "exported": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    for name in ("status", "history", "filament", "stats", "files"):
        data[name] = get_json(f"/api/{name}")
        print(f"{name}: ok")
    (out / "export.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

    photos = out / "photos"
    photos.mkdir(exist_ok=True)
    items = data["history"].get("items") or []
    n = 0
    for it in items:
        if it.get("photo") and not (photos / f"{it['id']}.jpg").exists():
            try:
                (photos / f"{it['id']}.jpg").write_bytes(get(it["photo"]))
                n += 1
            except urllib.error.HTTPError as err:
                print(f"  photo {it['id']}: HTTP {err.code}")
    print(f"photos: {n} downloaded ({sum(1 for it in items if it.get('photo'))} prints have one)")

    files = data["files"]
    dl = files.get("dl") or {}
    n = 0
    for group in files.get("groups") or []:
        folder = out / "files" / safe(group["name"])
        folder.mkdir(parents=True, exist_ok=True)
        for f in group.get("files") or []:
            target = folder / safe(f["name"])
            if target.exists():
                continue
            q = urllib.parse.quote(dl.get("token") or "")
            try:
                target.write_bytes(get(f"{dl.get('base') or ''}/files/f/{f['id']}?t={q}"))
                n += 1
            except urllib.error.HTTPError as err:
                print(f"  file {f['name']}: HTTP {err.code}")
    print(f"files: {n} downloaded into {out / 'files'}")
    print(f"\nExport done: {out}. Next: import_app.py import {out} --host <new HA> --dry-run")


def safe(name: str) -> str:
    return "".join("_" if c in '<>:"/\\|?*' else c for c in name).strip() or "unnamed"


# ---------------------------------------------------------------- mapping (pure, tested)

def iso_ms(ms) -> str | None:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="seconds") if ms else None


def print_records(history: dict) -> list[dict]:
    """The old app's history items -> {cloud_id, print (import_local's rec), photo_id, note, fav}."""
    out = []
    for it in history.get("items") or []:
        used = it.get("used") or {}
        result = {"FINISH": "finish", "FAILED": "failed"}.get(str(it.get("result")).upper(), "cancelled")
        planned = used.get("planned") or it.get("weightG")
        progress = None
        if result != "finish" and planned and used.get("g") is not None:
            progress = round(min(100.0, 100.0 * used["g"] / planned), 1)
        out.append({
            "cloud_id": f"c{it['id']}",
            "print": {"title": str(it.get("name") or "").replace("_", " "), "start": iso_ms(it.get("startedAt")),
                      "end": iso_ms(it.get("endedAt")), "result": result, "progress": progress, "weight": planned},
            "photo_id": it["id"] if it.get("photo") else None,
            "note": (it.get("note") or "").strip() or None,
            "fav": bool(it.get("fav")),
        })
    return out


def price_table(filament: dict) -> dict:
    """The old app's spools -> filament_prices.json (one product per name + colour, a purchase per spool line).
    No filament ids are known: colour rules, which the app limits to the product's material."""
    products: dict[tuple, dict] = {}
    for group in filament.get("groups") or []:
        material = group.get("material")
        for sp in group.get("spools") or []:
            color = (sp.get("color") or "").lstrip("#").upper()[:6] or None
            key = (sp["name"], color)
            p = products.setdefault(key, {"name": sp["name"], "material": material, "color": color,
                                          "match": [{"color": color}] if color else [], "purchases": []})
            count = sp.get("count") or 1
            p["purchases"].append({"kg": count, "price": round((sp.get("perKg") or 0) * count, 2),
                                   **({} if sp.get("here", True) else {"arrived": False})})
    return {"_readme": ["Imported from the previous printer app: one purchase line per spool line there,",
                        "1 kg per spool and no shops or dates. Correct freely; see the app's README for the format."],
            "currency": filament.get("currency") or "",
            "fallback_price_per_kg": None,
            "products": list(products.values())}


def spool_plan(filament: dict) -> list[dict]:
    """The old app's spools -> [{product, state, slot, left}] in order (they become S1, S2, ...)."""
    plan = []
    for group in filament.get("groups") or []:
        for sp in group.get("spools") or []:
            for _ in range(sp.get("count") or 1):
                here = sp.get("here", True)
                used = (sp.get("used") or 0) > 0 or bool(sp.get("ams"))
                state = "on_order" if not here else ("open" if used else "sealed")
                slot = sp.get("ams") if sp.get("ams") in SLOTS and (sp.get("count") or 1) == 1 else None
                left = sp.get("left") if here and used and (sp.get("count") or 1) == 1 else None
                plan.append({"product": sp["name"], "state": state, "slot": slot, "left": left})
    return plan


# ---------------------------------------------------------------- import

def share_root(host: str, share: str, mounts: str | None = None) -> Path:
    """Home Assistant's Samba share ("config", "share") as a folder: \\\\host\\share
    on Windows; on a Mac the share mounted in Finder (Go -> Connect to Server ->
    smb://host/share), i.e. /Volumes/share, or <mounts>/share with --mounts."""
    if mounts:
        return Path(mounts) / share
    if os.name == "nt":
        return Path("\\\\" + host + "\\" + share)
    return Path("/Volumes") / share


class App:
    def __init__(self, host: str, token_file: str | None, dry: bool, mounts: str | None = None):
        self.base = f"http://{host}:8766"
        self.host = host
        self.dry = dry
        self.mounts = mounts
        self.token = Path(token_file or share_root(host, "config", mounts) / "printer_share" / "bridge_token.txt").read_text().strip()

    def call(self, method: str, path: str, body: dict | None = None, write: bool = False):
        if write and self.dry:
            return {"ok": True, "dry": True}
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"X-Bridge-Token": self.token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as err:
            raise RuntimeError(f"{method} {path}: HTTP {err.code} {err.read().decode(errors='replace').strip()}")


def do_import(folder: Path, app: App, only: set[str]):
    data = json.loads((folder / "export.json").read_text(encoding="utf-8"))
    source = data.get("source") or "import"
    tag = "[dry run] " if app.dry else ""

    if "prints" in only:
        ours = {p["id"] for p in app.call("GET", "/api/admin/prints")["prints"]}
        recs = print_records(data["history"])
        matched = sum(1 for r in recs if r["cloud_id"] in ours)
        print(f"{tag}prints: {len(recs)} in the export, {matched} already here from Bambu Cloud")
        if matched == 0 and recs:
            print("  none of them is here yet: wait for the Bambu Cloud history (or they stay local-only prints)")
        done = 0
        for r in recs:
            photo = None
            if r["photo_id"] and (folder / "photos" / f"{r['photo_id']}.jpg").is_file():
                photo = base64.b64encode((folder / "photos" / f"{r['photo_id']}.jpg").read_bytes()).decode()
            out = app.call("POST", "/api/admin/import/print", {"source": source, "print": r["print"], "photo": photo},
                           write=True)
            done += 0 if out.get("skipped") else 1
            pid = r["cloud_id"] if r["cloud_id"] in ours else out.get("id")
            if r["note"] and pid:
                app.call("POST", "/api/note", {"id": pid, "text": r["note"]}, write=True)
            if r["fav"] and pid:
                app.call("POST", "/api/fav", {"id": pid, "fav": True}, write=True)
        print(f"{tag}prints: {done} imported, {len(recs) - done} were already recorded; "
              f"{sum(1 for r in recs if r['note'])} comments, {sum(1 for r in recs if r['fav'])} stars")

    if "prices" in only:
        target = share_root(app.host, "config", app.mounts) / "printer_share" / "filament_prices.json"
        table = price_table(data["filament"])
        (folder / "filament_prices.json").write_text(json.dumps(table, ensure_ascii=False, indent=1), encoding="utf-8")
        if target.exists():
            print(f"prices: {target} exists, left alone (the generated one is in {folder})")
        else:
            print(f"{tag}prices: {len(table['products'])} products -> {target}")
            if not app.dry:
                target.write_text(json.dumps(table, ensure_ascii=False, indent=1), encoding="utf-8")

    if "spools" in only:
        have = app.call("GET", "/api/admin/spools").get("spools") or []
        plan = spool_plan(data["filament"])
        if have:
            print(f"spools: the app already has {len(have)}, nothing added")
        else:
            for i, sp in enumerate(plan, 1):
                out = app.call("POST", "/api/admin/spools", {"op": "add", "product": sp["product"], "kg": 1,
                                                             "state": sp["state"], "note": "imported"}, write=True)
                sid = out.get("spool") or f"S{i}"
                if sp["slot"]:
                    app.call("POST", "/api/admin/spools", {"op": "load", "spool": sid, "slot": sp["slot"]}, write=True)
                if sp["left"] is not None:
                    app.call("POST", "/api/admin/spools", {"op": "left", "spool": sid, "left": sp["left"],
                                                           "note": "imported"}, write=True)
                print(f"{tag}  {sid}: {sp['product']} ({sp['state']}{', ' + sp['slot'] if sp['slot'] else ''}"
                      f"{', %g g left' % sp['left'] if sp['left'] is not None else ''})")
            print(f"{tag}spools: {len(plan)} added")

    if "files" in only and (folder / "files").is_dir():
        target = share_root(app.host, "share", app.mounts) / "printer_files"
        n = 0
        for f in (folder / "files").rglob("*"):
            if f.is_file():
                dest = target / f.relative_to(folder / "files")
                if not dest.exists():
                    n += 1
                    if not app.dry:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(f, dest)
        print(f"{tag}files: {n} copied into {target}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("export")
    e.add_argument("url")
    e.add_argument("out", type=Path)
    i = sub.add_parser("import")
    i.add_argument("folder", type=Path)
    i.add_argument("--host", required=True, help="the new Home Assistant's LAN address")
    i.add_argument("--token-file")
    i.add_argument("--mounts", help="folder holding the mounted config and share shares (default: \\\\HOST on Windows, /Volumes on a Mac)")
    i.add_argument("--only", default="prints,prices,spools,files")
    i.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.cmd == "export":
        export(a.url, a.out)
    else:
        do_import(a.folder, App(a.host, a.token_file, a.dry_run, a.mounts), set(a.only.split(",")))


if __name__ == "__main__":
    main()
