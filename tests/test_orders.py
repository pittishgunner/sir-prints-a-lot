"""Run with tests/run_tests.ps1. Offline tests for orders (2.8): schema v8, the store's ops, the receipt
checks, landed prices, the price history, spools made / sealed on arrival, the price table marked arrived.
Throwaway MariaDB on 127.0.0.1:3399 (root/testroot); never the live app or its data."""
import json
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


print("== schema v8")
DB = dbmod._setup(SVC)
check(DB.kv_get("schema_version") == 8 == dbmod.SCHEMA_VERSION, "fresh database is schema v8")
DB.call(lambda cur: (cur.execute("DROP TABLE order_lines"), cur.execute("DROP TABLE orders")))
DB.kv_set("schema_version", 7)
DB = dbmod._setup(SVC)
tables = DB.call(lambda cur: (cur.execute("SHOW TABLES"), {r[0] for r in cur.fetchall()})[1])
check({"orders", "order_lines"} <= tables and DB.kv_get("schema_version") == 8, "a 2.7 database (v7) gets the order tables")

import stores  # noqa: E402
stores.use(DB)
from orders import Orders, view, price_history, checks  # noqa: E402

spools = stores.Spools()
nozzles = stores.Nozzles()
spools.op({"op": "add", "product": "Bambu Lab PLA Basic Black", "state": "on_order"})          # S1
nozzles.op({"op": "add", "size": "0.6", "type": "hardened_steel"})                            # N1
prices = SCRATCH / "prices_test.json"
prices.write_text(json.dumps({"currency": "lei", "products": [
    {"brand": "Bambu Lab", "name": "PLA Basic Black", "purchases": [
        {"shop": "X", "kg": 1, "price": 50, "order": "O1", "arrived": False},
        {"shop": "Y", "kg": 1, "price": 60, "arrived": False}]}]}, indent=1) + "\n", encoding="utf-8")
od = Orders(spools, prices, nozzles)

ORDER = {
    "shop": "Bambu Lab store", "order_no": "EN1", "placed": "2026-11-30T10:39:00+02:00", "currency": "eur",
    "rate": 5.3434, "rate_note": "BNR 27.11", "subtotal": 61.47, "shipping": 0, "vat": 10.67, "vat_rate": 21,
    "total": 61.47, "paid": 61.47, "rewards": "367 credits",
    "name": "never stored? kept as an extra key: callers must not send it",
    "lines": [
        {"product": "Bambu Lab PLA Basic Black", "variant": "Black (10101)", "sku": "10101", "qty": 1,
         "list": 20.33, "discount": 9.56, "price": 10.77, "spools": ["S1"]},
        {"product": "Bambu Lab PETG Matte Gray", "qty": 3, "list": 57.93, "discount": 27.23, "price": 30.70},
        {"product": "Bambu Lab PETG Matte Gray", "qty": 1, "price": 0, "gift": True},
        {"kind": "hotend", "product": "Bambu Lab Hotend 0.6 HS", "qty": 1, "kg": None, "price": 20.0,
         "nozzles": ["N1"]},
    ]}
ORDER.pop("name")

print("== add")
refused(lambda: od.op({"op": "add", **{**ORDER, "shop": ""}}), ValueError, "shop required")
refused(lambda: od.op({"op": "add", **{**ORDER, "placed": "2026-11-30T10:39"}}), ValueError, "placed time without zone refused")
refused(lambda: od.op({"op": "add", **{**ORDER, "lines": []}}), ValueError, "an order without lines refused")
refused(lambda: od.op({"op": "add", **{**ORDER, "lines": [{"product": "x", "qty": 0, "price": 1}]}}), ValueError, "qty 0 refused")
refused(lambda: od.op({"op": "add", **{**ORDER, "lines": [{"product": "x", "price": 1, "kind": "gadget"}]}}), ValueError,
        "unknown kind refused")
refused(lambda: od.op({"op": "add", **{**ORDER, "lines": [{"product": "x", "price": 1, "spools": ["S9"]}]}}), KeyError,
        "unknown spool refused")
refused(lambda: od.op({"op": "add", **{**ORDER, "lines": [{"product": "x", "price": 1, "nozzles": ["N7"]}]}}), KeyError,
        "unknown nozzle refused")
nozzles.op({"op": "add", "size": "0.2"})                                                       # N2
from orders import clean_line  # noqa: E402
check(clean_line({"kind": "hotend", "product": "Kit 0.2 + 0.6", "qty": 1, "price": 36.59, "nozzles": "N1, N2"}, 0)["nozzles"] == ["N1", "N2"],
      "a kit (qty 1) may hold several nozzles")
refused(lambda: od.op({"op": "add", **{**ORDER, "lines": [{"product": "x", "price": 1, "spools": ["S1", "S1"], "qty": 2}]}}),
        ValueError, "a spool listed twice refused")
check(od.orders() == [], "nothing stored after refusals")
out = od.op({"op": "add", **ORDER, "make_spools": True})
check(out["order"] == "O1", f"first order is O1 {out}")
check(out["warnings"] == [], f"receipt adds up, no warnings {out['warnings']}")
o = od.orders()[0]
check(o["currency"] == "EUR" and o["status"] == "ordered" and o["rewards"] == "367 credits", "currency upper-cased, status ordered, extra key kept")
gray = [s for s in spools.load()["spools"] if s["product"] == "Bambu Lab PETG Matte Gray"]
check(len(gray) == 4 and all(s["state"] == "on_order" and s["shop"] == "Bambu Lab store" and s["bought"] == "2026-11-30"
                             for s in gray), f"make_spools made 3 + 1 gift gray spools on order {gray}")
check(sum(1 for s in gray if s.get("note") == "free gift spool") == 1, "the gift spool carries its note")
check(o["lines"][0]["spools"] == ["S1"] and len(o["lines"][1]["spools"]) == 3 and len(o["lines"][2]["spools"]) == 1,
      "lines name their spools; S1 reused, not doubled")
check(not o["lines"][3].get("spools") and o["lines"][3]["nozzles"] == ["N1"] and o["lines"][3]["kind"] == "hotend",
      "hotend line: no spools made, nozzle linked")
check(o["lines"][0]["list"] == 20.33 and o["lines"][2].get("gift") is True, "list price and gift survive the round trip")
refused(lambda: od.op({"op": "add", **ORDER}), ValueError, "the same shop + order number twice refused")
refused(lambda: od.op({"op": "add", **{**ORDER, "order_no": "EN2", "lines": [{"product": "x", "price": 1, "spools": ["S1"]}]}}),
        ValueError, "a spool of another order refused")

print("== checks / view / price history")
w = checks({**o, "subtotal": 70})
check(len(w) == 2 and "subtotal says 70.00" in w[0], f"lines vs subtotal and total mismatch reported {w}")
LEY = {"vat_included": False, "subtotal": 3463.16, "vat": 727.26, "total": 4190.42, "discount": 548.13, "paid": 3642.29,
       "lines": [{"kind": "printer", "product": "P2S", "qty": 1, "price": 3150.0}, {"kind": "filament", "product": "x", "qty": 1, "kg": 1, "price": 313.16}]}
check(checks(LEY) == [], "invoice for the full amount, discount at payment: adds up")
check(checks({**LEY, "paid": 4190.42}) == ["total - discount - credit = 3642.29, paid says 4190.42"], "wrong paid after a discount reported")
check(checks({**LEY, "total": 3642.29}) == [], "discount already in the total, paid = total: adds up")
lv = view({**LEY, "shop": "L", "placed": "2026-11-12"}, "lei")
check(lv["discount_after_total"] and lv["charged"] == 3642.29 and abs(lv["lines"][0]["landed"] - round(3150 * 3642.29 / 3463.16, 2)) < 0.011,
      "view: discount after the total, landed spreads VAT and the discount over the lines")
check(not view({**LEY, "shop": "L", "placed": "2026-11-12", "total": 3642.29}, "lei")["discount_after_total"], "discount in the total: not after")
check(checks({**LEY, "total": None}) == [], "no total: paid checked against subtotal + VAT - discount")
check(len(checks({**LEY, "total": 4000})) >= 1, "a total that fits neither way reported")
check(checks({**o, "lines": [{**o["lines"][0], "price": 11}] + o["lines"][1:], "subtotal": None, "total": None, "paid": None}) ==
      ["Bambu Lab PLA Basic Black: 20.33 - 9.56 != 11.00"], "line list - discount != price reported")
v = view({**o, "paid": 30.735, "shipping": None}, "lei")       # paid half: shipping/credit spread by price
l0 = v["lines"][0]
check(abs(l0["landed"] - round(10.77 * 0.5 * 5.3434, 2)) < 0.011, f"landed = price x paid/lines x rate {l0['landed']}")
check(v["lines"][2]["landed_per_kg"] is None and v["lines"][3]["landed_per_kg"] is None, "no per kg for a gift or a hotend")
check(abs(v["lines"][1]["landed_per_kg"] - round(30.70 * 0.5 * 5.3434 / 3, 2)) < 0.011, "per kg over 3 kg")
check(v["kg"] == 5 and v["pieces"] == 6, f"5 kg filament, 6 pieces {v['kg']} {v['pieces']}")
od.op({"op": "add", "shop": "Leykom", "placed": "2026-11-12", "currency": "RON", "arrived": "2026-11-12",
       "lines": [{"product": "Bambu Lab PLA Basic Black", "price": 98}, {"kind": "printer", "product": "P2S Combo", "price": 4000}]})
ph = price_history(od.orders(), "lei")
black = next(p for p in ph if p["product"] == "Bambu Lab PLA Basic Black")
check([b["order"] for b in black["buys"]] == ["O1", "O2"] and black["buys"][1]["each"] == 98, "price history newest first per product")
check([p["kind"] for p in ph] == ["filament", "filament", "printer", "hotend"] and not any(p["product"] == "Bambu Lab PETG Matte Gray" and len(p["buys"]) > 1 for p in ph),
      "printer listed after filament, gifts left out")
check(od.orders()[1]["status"] == "arrived", "an order with an arrived date is arrived")
page = od.page("lei")
check([x["id"] for x in page["orders"]] == ["O1", "O2"], "page lists newest placed first")

print("== set / arrived / delete")
out = od.op({"op": "set", "order": "o1", "note": "Black Friday", "subtotal": "61.47"})
check(od.orders()[0]["note"] == "Black Friday" and od.orders()[0]["lines"][0]["spools"] == ["S1"], "set keeps lines")
od.op({"op": "set", "order": "O1", "note": ""})
check("note" not in od.orders()[0], "an empty value clears a field")
refused(lambda: od.op({"op": "set", "order": "O1", "status": "lost"}), ValueError, "unknown status refused")
refused(lambda: od.op({"op": "set", "order": "O9", "note": "x"}), KeyError, "unknown order refused")
spools.op({"op": "set", "spool": gray[0]["id"], "state": "open"})            # loaded before the order was marked
out = od.op({"op": "arrived", "order": "O1", "at": "2026-12-04"})
st = {s["id"]: s["state"] for s in spools.load()["spools"]}
check(od.orders()[0]["status"] == "arrived" and od.orders()[0]["arrived"] == "2026-12-04", "O1 arrived 4 Dec")
check(st["S1"] == "sealed" and st[gray[0]["id"]] == "open" and all(st[s["id"]] == "sealed" for s in gray[1:]),
      f"on-order spools sealed, an opened one left open {st}")
pt = json.loads(prices.read_text(encoding="utf-8"))["products"][0]["purchases"]
check("arrived" not in pt[0] and pt[0]["date_arrived"] == "2026-12-04" and pt[1]["arrived"] is False,
      f"only the order's price-table purchase arrived {pt}")
check(any("price table: 1" in x for x in out["lines"]), "arrival reports the price table change")
out = od.op({"op": "arrived", "order": "O1", "at": "2026-12-04"})
check(not any("price table" in x for x in out["lines"]), "arriving again changes nothing more")
od.op({"op": "delete", "order": "O2"})
check([x["id"] for x in od.orders()] == ["O1"] and "S1" in st, "delete removes the order, spools stay")
out = od.op({"op": "add", "shop": "Z", "placed": "2026-12-01", "lines": [{"product": "x", "price": 1}]})
check(out["order"] == "O2", "ids continue from the highest left")
refused(lambda: od.op({"op": "nope"}), ValueError, "unknown op refused")

od2 = Orders(spools, prices, nozzles)
check(od2.orders()[0]["lines"][3]["nozzles"] == ["N1"] and od2.orders()[0]["rewards"] == "367 credits",
      "a fresh store reads the same from MariaDB")

prices.unlink()
print()
print(f"{len(FAILS)} failed" if FAILS else "all passed")
sys.exit(1 if FAILS else 0)
