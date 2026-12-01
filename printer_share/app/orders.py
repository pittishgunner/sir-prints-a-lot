"""Orders (2.8): what was bought, from whom, when, and for how much, so past prices can be
looked up later. Everyone logged in sees them in the Filament drawer (/api/filament
"orders"); Claude records them with tools/pshare (`order add <file.json>`, `order arrived`).

    {"orders": [{"id": "O1", "shop": "Bambu Lab store", "order_no": "EN80...",
                 "placed": "2026-11-30T10:39:00+02:00" | "2026-11-30", "arrived": "2026-12-04" | null,
                 "status": "ordered" | "arrived" | "cancelled",
                 "currency": "EUR",            # what the shop charged in
                 "rate": 5.3434,               # install currency per 1 order currency (null = same)
                 "rate_note": "BNR 27.11",
                 "subtotal", "discount", "shipping", "vat", "vat_rate", "credit", "total", "paid",
                 "vat_included": true,         # line prices include VAT (EU shops)
                 "note", ... other keys kept as they are (e.g. "rewards"),
                 "lines": [{"kind": "filament" | "printer" | "hotend" | "accessory" | "part" | "other",
                            "product": "Bambu Lab PLA Basic Cyan",   # filament: the price table's brand + name
                            "variant": "Cyan (10603) / Filament with spool / 1kg", "sku": "10603",
                            "qty": 1, "kg": 1,                        # kg = net filament per piece
                            "list": 20.33,                            # line total before discounts
                            "discount": 9.56, "price": 10.77,         # what the line cost (order currency)
                            "gift": false, "refill": false,
                            "spools": ["S26"],                        # filament lines: the spools (S..)
                            "nozzles": ["N2"], "note"}]}]}            # hotend lines: the nozzles (N..), a kit may hold several

Anything bought can be a line: the printer and AMS, hotends, plates, tools, spare parts. The
price history (page) lists every product, filament or not.

Amounts are in the order's currency as on the receipt; the view adds them in the install's
currency (x rate) and each line's "landed" share: shipping and credits spread over the
lines by price, the same way the price table spreads them. Names, addresses and phone
numbers from a receipt are never stored (there are no fields for them).

Linked spools: `make_spools` on add creates the missing ones (state on_order, or sealed for
an order that already arrived); `arrived` turns its on_order spools sealed and its purchases
in filament_prices.json ("order": "O4") arrived.
"""
import json
import logging
import re
from datetime import date, datetime
from pathlib import Path

import stores
from stores import JsonFile, _j, _unj

log = logging.getLogger("printer_share.orders")

STATUSES = ("ordered", "arrived", "cancelled")
KINDS = ("filament", "printer", "hotend", "accessory", "part", "other")
ORDER_COLS = ("id", "shop", "order_no", "placed", "arrived", "status", "currency", "rate",
              "subtotal", "shipping", "vat", "credit", "total", "paid", "note")
LINE_COLS = ("kind", "product", "variant", "sku", "qty", "kg", "list_price", "discount", "price", "gift", "note")
TEXT = {"shop": 80, "order_no": 80, "currency": 8, "rate_note": 120, "note": 2000}
MONEY = ("rate", "subtotal", "discount", "shipping", "vat", "vat_rate", "credit", "total", "paid")
LINE_TEXT = {"product": 160, "variant": 160, "sku": 40, "note": 255}
TOLERANCE = 0.02            # receipts round per line


def _num(v, key):
    if v is None or v == "":
        return None
    try:
        return round(float(v), 6)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number")


def _when(v, key):
    """ISO date or date-time (a time needs its zone) -> the same string, checked."""
    if v is None or v == "":
        return None
    s = str(v).strip()
    try:
        if len(s) == 10:
            date.fromisoformat(s)
            return s
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{key} must be an ISO date (YYYY-MM-DD) or time")
    if dt.tzinfo is None:
        raise ValueError(f"{key} needs a time zone (e.g. +02:00) or only the date")
    return dt.isoformat(timespec="seconds")


def _bool(v) -> bool:
    return v in (True, 1, "1", "true", "yes", "on")


def clean_line(raw: dict, i: int) -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f"line {i + 1} must be an object")
    kind = str(raw.get("kind") or "filament").strip().lower()
    if kind not in KINDS:
        raise ValueError(f"line {i + 1}: kind must be one of {', '.join(KINDS)}")
    product = str(raw.get("product") or "").strip()[:LINE_TEXT["product"]]
    if not product:
        raise ValueError(f"line {i + 1}: product required")
    try:
        qty = int(raw.get("qty") if raw.get("qty") not in (None, "") else 1)
    except (TypeError, ValueError):
        raise ValueError(f"line {i + 1}: qty must be a whole number")
    if qty < 1:
        raise ValueError(f"line {i + 1}: qty must be at least 1")
    line = {"kind": kind, "product": product, "qty": qty}
    for k in ("variant", "sku", "note"):
        if raw.get(k) not in (None, ""):
            line[k] = str(raw[k]).strip()[:LINE_TEXT[k]]
    kg = _num(raw.get("kg"), f"line {i + 1}: kg")
    if kg is None and kind == "filament":
        kg = 1.0
    if kg is not None:
        if kg < 0:
            raise ValueError(f"line {i + 1}: kg can't be negative")
        line["kg"] = kg
    for k in ("list", "discount", "price"):
        v = _num(raw.get(k), f"line {i + 1}: {k}")
        if v is not None:
            line[k] = v
    if "price" not in line:
        raise ValueError(f"line {i + 1}: price required (what the line cost, 0 for a gift)")
    for k in ("gift", "refill"):
        if _bool(raw.get(k)):
            line[k] = True
    spools_ = raw.get("spools") or []
    if isinstance(spools_, str):
        spools_ = [x for x in re.split(r"[\s,]+", spools_) if x]
    spools_ = [str(x).strip().upper() for x in spools_]
    if any(not re.fullmatch(r"S\d+", x) for x in spools_):
        raise ValueError(f"line {i + 1}: spools must be spool ids (S26, ...)")
    if len(spools_) > qty:
        raise ValueError(f"line {i + 1}: {len(spools_)} spools for qty {qty}")
    if spools_:
        line["spools"] = spools_
    noz = raw.get("nozzles") or []
    if isinstance(noz, str):
        noz = [x for x in re.split(r"[\s,]+", noz) if x]
    noz = [str(x).strip().upper() for x in noz]
    if any(not re.fullmatch(r"N\d+", x) for x in noz):
        raise ValueError(f"line {i + 1}: nozzles must be nozzle ids (N2, ...)")
    # No count check against qty: one kit (qty 1) can hold several hotends.
    if noz:
        line["nozzles"] = noz
    extra = {k: v for k, v in raw.items() if k not in line and k not in (*LINE_TEXT, "kind", "qty", "kg", "list",
                                                                      "discount", "price", "gift", "refill", "spools",
                                                                      "nozzles")}
    line.update(extra)
    return line


def clean_order(raw: dict, current: dict | None = None) -> dict:
    """Checked order from an API body (merged over `current` for a set)."""
    if not isinstance(raw, dict):
        raise ValueError("order must be an object")
    o = dict(current or {})
    for k, v in raw.items():
        if k in ("op", "order", "by", "make_spools", "id"):
            continue
        if k in TEXT:
            v = str(v or "").strip()[:TEXT[k]]
            o[k] = v or None
        elif k in MONEY:
            o[k] = _num(v, k)
        elif k in ("placed", "arrived"):
            o[k] = _when(v, k)
        elif k == "status":
            if v not in STATUSES:
                raise ValueError(f"status must be one of {', '.join(STATUSES)}")
            o[k] = v
        elif k == "vat_included":
            o[k] = _bool(v)
        elif k == "lines":
            if not isinstance(v, list) or not v:
                raise ValueError("lines must be a non-empty list")
            o[k] = [clean_line(x, i) for i, x in enumerate(v)]
        else:
            o[k] = v                    # anything else from the receipt (rewards, payment method ...)
    if not o.get("shop"):
        raise ValueError("shop required")
    if not o.get("placed"):
        raise ValueError("placed required (when the order was placed)")
    if not o.get("lines"):
        raise ValueError("lines required")
    o["currency"] = (o.get("currency") or "").upper() or None
    o["status"] = o.get("status") or ("arrived" if o.get("arrived") else "ordered")
    if o["status"] == "arrived" and not o.get("arrived"):
        raise ValueError("an arrived order needs its arrived date")
    o.setdefault("vat_included", True)
    return {k: v for k, v in o.items() if v is not None}


def checks(o: dict) -> list[str]:
    """Where the receipt's numbers don't add up (shown as warnings, never refused)."""
    out = []
    lines_sum = round(sum(x.get("price") or 0 for x in o["lines"]), 2)
    if o.get("subtotal") is not None and abs(lines_sum - o["subtotal"]) > TOLERANCE:
        out.append(f"lines add up to {lines_sum:.2f}, subtotal says {o['subtotal']:.2f}")
    # A discount / credit is either in the total (shops' "Grand total") or taken off after it
    # (an invoice for the full amount, a discount at payment): then paid = total - discount - credit.
    base = o.get("subtotal") if o.get("subtotal") is not None else lines_sum
    gross = base + (o.get("shipping") or 0) + (0 if o.get("vat_included", True) else o.get("vat") or 0)
    off = (o.get("discount") or 0) + (o.get("credit") or 0)
    near = lambda a, b: abs(round(a, 2) - b) <= TOLERANCE  # noqa: E731
    vat = "" if o.get("vat_included", True) else " + VAT"
    if o.get("total") is not None:
        if near(gross - off, o["total"]):
            after = 0.0                     # the discount is already in the total
        elif near(gross, o["total"]):
            after = off                     # taken off after the total
        else:
            after = 0.0
            out.append(f"subtotal + shipping{vat}{' - discount - credit' if off else ''} = {gross - off:.2f}, "
                       f"total says {o['total']:.2f}")
        if o.get("paid") is not None and not near(o["total"] - after, o["paid"]):
            out.append(f"total{' - discount - credit' if after else ''} = {o['total'] - after:.2f}, "
                       f"paid says {o['paid']:.2f}")
    elif o.get("paid") is not None and not near(gross - off, o["paid"]):
        out.append(f"subtotal + shipping{vat} - discount - credit = {gross - off:.2f}, paid says {o['paid']:.2f}")
    for x in o["lines"]:
        if x.get("list") is not None and x.get("discount") is not None and \
                abs(x["list"] - x["discount"] - x["price"]) > TOLERANCE:
            out.append(f"{x['product']}: {x['list']:.2f} - {x['discount']:.2f} != {x['price']:.2f}")
    return out


def view(o: dict, currency: str = "") -> dict:
    """An order for the page: + amounts in the install currency and each line's landed share."""
    rate = o.get("rate") or 1.0
    lines_sum = sum(x.get("price") or 0 for x in o["lines"])
    paid = o.get("paid") if o.get("paid") is not None else o.get("total")
    if paid is None:
        paid = lines_sum                # no totals on record: what the lines cost
    factor = paid / lines_sum if paid is not None and lines_sum else 1.0
    lines = []
    for x in o["lines"]:
        kg = (x.get("kg") or 0) * x["qty"]
        landed = (x.get("price") or 0) * factor * rate
        lines.append({**x, "each": round((x.get("price") or 0) / x["qty"], 4),
                      "local": round((x.get("price") or 0) * rate, 2), "landed": round(landed, 2),
                      "landed_per_kg": round(landed / kg, 2) if kg and not x.get("gift") else None,
                      "kg_total": round(kg, 3)})
    base = o.get("subtotal") if o.get("subtotal") is not None else lines_sum
    gross = base + (o.get("shipping") or 0) + (0 if o.get("vat_included", True) else o.get("vat") or 0)
    after = bool(o.get("total") is not None and (o.get("discount") or o.get("credit"))
                 and abs(round(gross, 2) - o["total"]) <= TOLERANCE)
    return {**o, "lines": lines, "local_currency": currency, "charged": round(paid, 2), "discount_after_total": after,
            "paid_local": round(paid * rate, 2),
            "kg": round(sum(x["kg_total"] for x in lines if x["kind"] == "filament"), 3),
            "pieces": sum(x["qty"] for x in lines), "warnings": checks(o)}


def price_history(orders: list[dict], currency: str = "") -> list[dict]:
    """Per product, what one piece cost in each order (newest first): for checking past prices."""
    by: dict[str, dict] = {}
    for o in orders:
        if o.get("status") == "cancelled":
            continue
        v = view(o, currency)
        for x in v["lines"]:
            if x.get("gift"):
                continue
            p = by.setdefault(x["product"], {"product": x["product"], "kind": x["kind"], "buys": []})
            p["buys"].append({"order": o["id"], "shop": o["shop"], "placed": o["placed"], "qty": x["qty"],
                              "currency": o.get("currency"), "each": x["each"],
                              "list_each": round(x["list"] / x["qty"], 4) if x.get("list") is not None else None,
                              "landed_each": round(x["landed"] / x["qty"], 2), "refill": bool(x.get("refill")),
                              "variant": x.get("variant")})
    for p in by.values():
        p["buys"].sort(key=lambda b: b["placed"], reverse=True)
    return sorted(by.values(), key=lambda p: (KINDS.index(p["kind"]), p["product"]))


def mark_price_table(path: Path, order_id: str, arrived: str) -> int:
    """The order's purchases in filament_prices.json ("order": id) arrived: drop "arrived": false,
    add date_arrived. Returns how many changed; leaves the file alone when none (or it won't parse)."""
    try:
        raw = path.read_text(encoding="utf-8")
        doc = json.loads(raw)
    except (OSError, ValueError) as err:
        log.warning("Price table not updated for %s: %s", order_id, err)
        return 0
    n = 0
    for p in doc.get("products") or []:
        for x in p.get("purchases") or []:
            if x.get("order") == order_id and (x.get("arrived") is False or not x.get("date_arrived")):
                x.pop("arrived", None)
                x["date_arrived"] = arrived[:10]
                n += 1
    if n:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=1, ensure_ascii=False) + ("\n" if raw.endswith("\n") else ""),
                       encoding="utf-8", newline="\n")
        tmp.replace(path)
    return n


class Orders(JsonFile):
    TABLES = ("orders", "order_lines")

    def __init__(self, spools=None, prices_file: Path | None = None, nozzles=None):
        super().__init__(stores.DIR / "orders.json", {"orders": []})      # never a file: MariaDB only
        self.spools = spools
        self.nozzles = nozzles
        self.prices_file = prices_file

    # ------------------------------------------------------------ storage

    def _read(self, cur):
        cur.execute(f"SELECT {', '.join(ORDER_COLS)}, extra FROM orders ORDER BY pos")
        orders = []
        for r in cur.fetchall():
            o = {k: v for k, v in zip(ORDER_COLS, r[:-1]) if v is not None}
            o.update(_unj(r[-1], {}))
            o["lines"] = []
            orders.append(o)
        by_id = {o["id"]: o for o in orders}
        cur.execute(f"SELECT order_id, {', '.join(LINE_COLS)}, spools, extra FROM order_lines ORDER BY order_id, idx")
        for r in cur.fetchall():
            o = by_id.get(r[0])
            if not o:
                continue
            x = {k: v for k, v in zip(LINE_COLS, r[1:-2]) if v is not None}
            if "list_price" in x:
                x["list"] = x.pop("list_price")
            if x.pop("gift", 0):
                x["gift"] = True
            if r[-2]:
                x["spools"] = r[-2].split(",")
            x.update(_unj(r[-1], {}))
            o["lines"].append(x)
        return {"orders": orders}

    def _persist(self, cur, data):
        for t in self.TABLES:
            cur.execute(f"DELETE FROM {t}")
        orows, lrows = [], []
        for pos, o in enumerate(data["orders"]):
            extra = {k: v for k, v in o.items() if k not in ORDER_COLS and k != "lines"}
            orows.append((pos, *(o.get(c) for c in ORDER_COLS), _j(extra)))
            for idx, x in enumerate(o["lines"]):
                row = {**x, "list_price": x.get("list"), "gift": 1 if x.get("gift") else 0}
                lextra = {k: v for k, v in x.items() if k not in LINE_COLS and k not in ("list", "spools")}
                lrows.append((o["id"], idx, *(row.get(c) for c in LINE_COLS), ",".join(x.get("spools") or []) or None,
                              _j(lextra)))
        cur.executemany(f"INSERT INTO orders (pos, {', '.join(ORDER_COLS)}, extra) VALUES "
                        f"({', '.join(['%s'] * (len(ORDER_COLS) + 2))})", orows)
        cur.executemany(f"INSERT INTO order_lines (order_id, idx, {', '.join(LINE_COLS)}, spools, extra) VALUES "
                        f"({', '.join(['%s'] * (len(LINE_COLS) + 4))})", lrows)

    # ------------------------------------------------------------ reading

    def orders(self) -> list[dict]:
        return self.load()["orders"]

    def page(self, currency: str = "") -> dict:
        """Everyone logged in: orders newest first + per-product price history."""
        orders = sorted(self.orders(), key=lambda o: o["placed"], reverse=True)
        return {"orders": [view(o, currency) for o in orders], "prices": price_history(orders, currency)}

    # ------------------------------------------------------------ changes

    def _spool_ids(self) -> set[str]:
        return {s["id"] for s in self.spools.load()["spools"]} if self.spools else set()

    def _check_spools(self, o: dict, others: list[dict]):
        known = self._spool_ids()
        taken = {s: x["id"] for x in others for ln in x["lines"] for s in ln.get("spools") or []}
        seen = set()
        for ln in o["lines"]:
            for s in ln.get("spools") or []:
                if self.spools and s not in known:
                    raise KeyError(f"no spool {s}")
                if s in taken:
                    raise ValueError(f"{s} already belongs to order {taken[s]}")
                if s in seen:
                    raise ValueError(f"{s} is listed twice")
                seen.add(s)
        if self.nozzles:
            known_n = {n["id"] for n in self.nozzles.nozzles()}
            for ln in o["lines"]:
                for n in ln.get("nozzles") or []:
                    if n not in known_n:
                        raise KeyError(f"no nozzle {n}")

    def op(self, body: dict, by: str = "claude") -> dict:
        """add      {shop, order_no?, placed, arrived?, currency?, rate?, ... lines: [...], make_spools?}
           set      {order, <any order field>, lines?}   (lines replace all lines)
           arrived  {order, at?}    status arrived (at: date, default today); its on_order spools
                                    become sealed, its price-table purchases arrived
           delete   {order}         (its spools stay)
        Returns {"ok", "order"?, "lines", "warnings"}."""
        op = body.get("op")
        lines: list[str] = []
        out: dict = {"ok": True}
        data = self.load()

        def find(oid):
            oid = str(oid or "").strip().upper()
            o = next((x for x in data["orders"] if x["id"] == oid), None)
            if not o:
                raise KeyError(f"no order {oid or '?'}")
            return o

        if op == "add":
            o = clean_order(body)
            self._check_spools(o, data["orders"])
            if o.get("order_no") and any(x.get("order_no") == o["order_no"] and x["shop"] == o["shop"]
                                         for x in data["orders"]):
                raise ValueError(f"{o['shop']} order {o['order_no']} is already recorded")
            if _bool(body.get("make_spools")) and self.spools:
                state = "sealed" if o["status"] == "arrived" else "on_order"
                for ln in o["lines"]:
                    if ln["kind"] != "filament":
                        continue
                    have = ln.get("spools") or []
                    for _ in range(ln["qty"] - len(have)):
                        note = "free gift spool" if ln.get("gift") else "refill" if ln.get("refill") else None
                        r = self.spools.op({"op": "add", "product": ln["product"], "kg": ln.get("kg") or 1,
                                            "shop": o["shop"], "bought": o["placed"][:10], "state": state,
                                            **({"note": note} if note else {})}, by)
                        have.append(r["spool"])
                    if have:
                        ln["spools"] = have
                        lines.append(f"{ln['product']}: spools {', '.join(have)}")

            def mutate(d):
                n = max([int(x["id"][1:]) for x in d["orders"] if re.fullmatch(r"O\d+", x["id"])] or [0]) + 1
                o["id"] = f"O{n}"
                d["orders"].append(o)
                return o["id"]
            oid = self.write(mutate)
            lines.insert(0, f"added {oid} ({o['shop']}, {o['placed'][:10]}, {len(o['lines'])} lines)")
            out["order"] = oid
            out["warnings"] = checks(o)
        elif op == "set":
            cur = find(body.get("order"))
            o = clean_order(body, cur)
            o["id"] = cur["id"]
            self._check_spools(o, [x for x in data["orders"] if x["id"] != cur["id"]])

            def mutate(d):
                d["orders"] = [o if x["id"] == cur["id"] else x for x in d["orders"]]
            self.write(mutate)
            lines.append(f"{o['id']} updated")
            out["order"] = o["id"]
            out["warnings"] = checks(o)
        elif op == "arrived":
            cur = find(body.get("order"))
            at = _when(body.get("at"), "at") or date.today().isoformat()

            def mutate(d):
                for x in d["orders"]:
                    if x["id"] == cur["id"]:
                        x["status"], x["arrived"] = "arrived", at
            self.write(mutate)
            lines.append(f"{cur['id']} arrived {at[:10]}")
            if self.spools:
                states = {s["id"]: s["state"] for s in self.spools.load()["spools"]}
                for ln in cur["lines"]:
                    for s in ln.get("spools") or []:
                        if states.get(s) == "on_order":
                            self.spools.op({"op": "set", "spool": s, "state": "sealed"}, by)
                            lines.append(f"{s} sealed (was on order)")
            if self.prices_file:
                n = mark_price_table(self.prices_file, cur["id"], at)
                if n:
                    lines.append(f"price table: {n} purchase(s) arrived")
            out["order"] = cur["id"]
        elif op == "delete":
            cur = find(body.get("order"))
            self.write(lambda d: d.update(orders=[x for x in d["orders"] if x["id"] != cur["id"]]))
            lines.append(f"{cur['id']} deleted (its spools stay)")
        else:
            raise ValueError("op must be add, set, arrived or delete")
        for line in lines:
            log.info("Orders (%s): %s", by, line)
        out["lines"] = lines
        out.setdefault("warnings", [])
        return out
