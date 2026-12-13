"""Filament price table for Printer Share.

The table is a JSON file in Home Assistant's config folder
(/config/printer_share/filament_prices.json, here /homeassistant/...), so it
can be edited over Samba without redeploying the app. It is re-read whenever
its modification time changes; a broken edit keeps the last good table and
reports the error.

File shape (see its own "_readme"):

    {"currency": "€", "fallback_price_per_kg": null,
     "products": [{"brand": "Bambu Lab", "name": "PLA Basic Black",
                   "material": "PLA", "filament_id": "GFA00", "color": "000000",
                   "match": [{"filament_id": "GFA00", "color": "000000",
                              "from": "2026-11-01", "to": null}],
                   "purchases": [{"kg": 1, "price": 98.0, ...}]}]}

An AMS slot of a print (filament id, material, tray colour, print date) is
priced, in this order, by:

1. "exact":    products with a match rule that fits (several = their average);
2. "similar":  products whose own filament_id equals the slot's (same Bambu
               line, another colour);
3. "material": products of the same material (PLA, PETG...);
4. "default":  fallback_price_per_kg, else the app's filament_price_per_kg.
"""

import json
import logging
import re
from pathlib import Path

log = logging.getLogger("printer_share.prices")

PRICES_FILE = Path("/homeassistant/printer_share/filament_prices.json")
HEX6 = re.compile(r"^[0-9A-F]{6}$")


def color6(value) -> str | None:
    """'#de4343ff' / 'DE4343FF' / 'de4343' -> 'DE4343'."""
    if not value or not isinstance(value, str):
        return None
    c = value.strip().lstrip("#").upper()[:6]
    return c if HEX6.match(c) else None


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _weighted(products: list[dict]) -> float | None:
    kg = sum(p["kg"] for p in products)
    return sum(p["spent"] for p in products) / kg if kg else None


class PriceTable:
    def __init__(self, default_price: float, default_currency: str, path: Path = PRICES_FILE):
        self.path = path
        self.default_price = default_price or 0
        self.default_currency = default_currency
        self.mtime = None
        self.products: list[dict] = []
        self.fallback = None
        self.currency = default_currency
        self.state = {"file": str(path).replace("/homeassistant/", "/config/"), "ok": None,
                      "error": None, "products": 0}

    # ------------------------------------------------------------ loading

    def refresh(self):
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            if self.mtime is not None or self.state["ok"] is None:
                log.warning("No price table at %s: every print uses %s %s/kg",
                            self.state["file"], self.default_price, self.default_currency)
            self.mtime, self.products, self.fallback = None, [], None
            self.currency = self.default_currency
            self.state.update(ok=False, error="file not found", products=0)
            return
        if mtime == self.mtime:
            return
        self.mtime = mtime
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
            products = [self._product(i, p) for i, p in enumerate(doc.get("products") or [])]
        except (OSError, ValueError, TypeError, AttributeError) as err:
            # Keep the last good table: a half-saved edit must not zero the costs.
            log.warning("Price table %s not loaded (%s); keeping the previous one", self.state["file"], err)
            self.state.update(ok=False, error=f"{type(err).__name__}: {err}")
            return
        self.products = [p for p in products if p["kg"] > 0]
        self.fallback = _num(doc.get("fallback_price_per_kg"))
        self.currency = (doc.get("currency") or self.default_currency or "").strip()
        self.state.update(ok=True, error=None, products=len(self.products))
        log.info("Price table loaded: %d products", len(self.products))

    @staticmethod
    def _product(index: int, p: dict) -> dict:
        purchases = p.get("purchases") or []
        kg = sum(_num(x.get("kg")) or 0 for x in purchases)
        spent = sum(_num(x.get("price")) or 0 for x in purchases)
        rules = []
        for r in p.get("match") or []:
            fid = (r.get("filament_id") or "").strip().upper() or None
            col = color6(r.get("color"))
            if fid or col:
                rules.append({"fid": fid, "color": col, "from": r.get("from") or None, "to": r.get("to") or None})
        name = " ".join(x for x in (p.get("brand"), p.get("name")) if x) or f"product {index + 1}"
        return {
            "name": name,
            "brand": p.get("brand") or None,
            "short": p.get("name") or name,
            # Shop, date, kg and price only: notes stay in the file.
            # "arrived": false = ordered, not delivered: priced, but not stock.
            "purchases": [{"shop": x.get("shop"), "date": x.get("date"), "kg": _num(x.get("kg")) or 0,
                           "price": _num(x.get("price")) or 0, "arrived": x.get("arrived") is not False}
                          for x in purchases],
            "material": (p.get("material") or "").strip().upper() or None,
            "fid": (p.get("filament_id") or "").strip().upper() or None,
            "color": color6(p.get("color")),
            "rules": rules,
            "kg": kg,
            "spent": spent,
            "price": spent / kg if kg else None,
        }

    # ------------------------------------------------------------ pricing

    @staticmethod
    def _rule_fits(rule: dict, fid, color, material, day, product) -> bool:
        if rule["fid"]:
            if fid is None:
                # Slot without a filament id: colour + material decide.
                if not rule["color"] or product["material"] != material:
                    return False
            elif rule["fid"] != fid:
                return False
        elif material and product["material"] and product["material"] != material:
            # A colour-only rule (no filament_id): white PLA must not price white PETG.
            return False
        if rule["color"] and rule["color"] != color:
            return False
        if day and rule["from"] and day < rule["from"]:
            return False
        if day and rule["to"] and day > rule["to"]:
            return False
        return True

    def tray_settings(self, product_name: str | None) -> dict | None:
        """What an AMS tray holding this product (a spool without RFID) should be
        set to so the app recognises it: {filament_id, color} from its current
        match rule (one without an end date, the latest), else the product's own
        filament_id / colour. None when the table doesn't know the product."""
        p = next((x for x in self.products if x["name"] == product_name), None)
        if p is None:
            return None
        rules = sorted((r for r in p["rules"] if not r["to"]), key=lambda r: r["from"] or "", reverse=True)
        r = rules[0] if rules else {}
        fid, col = r.get("fid") or p["fid"], r.get("color") or p["color"]
        if not fid and not col:
            return None
        return {"filament_id": fid, "color": col}

    def price(self, filament_id=None, material=None, color=None, day: str | None = None) -> dict:
        """Price per kg for one slot: {price, match, product, color}."""
        fid = (filament_id or "").strip().upper() or None
        mat = (material or "").strip().upper() or None
        col = color6(color)
        exact = [p for p in self.products
                 if any(self._rule_fits(r, fid, col, mat, day, p) for r in p["rules"])]
        if exact:
            return {"price": _weighted(exact), "match": "exact",
                    "product": " / ".join(p["name"] for p in exact), "color": col or exact[0]["color"]}
        similar = [p for p in self.products if fid and p["fid"] == fid]
        if similar:
            return {"price": _weighted(similar), "match": "similar", "product": None, "color": col}
        same = [p for p in self.products if mat and p["material"] == mat]
        if same:
            return {"price": _weighted(same), "match": "material", "product": None, "color": col}
        return {"price": self.fallback or self.default_price or None, "match": "default", "product": None, "color": col}
