"""MakerWorld links in the queue (Printer Share 1.18).

A queue item added with a MakerWorld link gets the design id (and the print
profile from "#profileId-<n>", else the design's default profile). The public
design API gives name, cover and, per profile, time / grams / filaments:

    GET https://makerworld.com/api/v1/design-service/design/<id>
    -> {title, coverUrl, defaultInstanceId, instances: [{id, profileId, title,
        prediction (s), weight (g), cover, instanceFilaments: [{type, color, usedG}]}]}

(checked 2026-11-18: answers without login or browser headers). The design id
is what ties the item to the real print: Bambu Cloud tasks carry designId even
when the job got another name (history.py matches it at print start).
Only the design id goes out; covers are fetched only from Bambu's image host.

Downloads (2.11). Each profile is made for one printer
(extention.modelInfo.compatibility.devProductName, e.g. "P2S") and lists its
plates (modelInfo.plates: index, name, prediction, weight, filaments with the
project's filament id). The profile's project file comes from Bambu's API with
the account's Bambu Cloud token (the one history.py reads from the Bambu Lab
integration):

    GET https://api.bambulab.com/v1/design-service/instance/<instance id>/f3mf?type=download
        Authorization: Bearer <token>
    -> {name, url}   url = a signed link on makerworld.bblmw.com, valid ~5 min

(not a published API; checked 2026-12-04: 403 "Please log in" without the
token, an unsliced Studio project with it). Studio refuses to send a P1S
project to a P2S ("incompatible with the print file configuration"), and
MakerWorld's converted variants for other printers have no file to download:
when a design has no profile for this printer, the one for another printer is
downloaded and the print bridge converts it (2.11.2, bridge/convert_3mf.py).
"""

import asyncio
import logging
import re
from urllib.parse import urlparse

import aiohttp

log = logging.getLogger("printer_share.makerworld")

LINK = re.compile(r"makerworld\.com/(?:[a-z]{2}(?:-[a-z]{2,4})?/)?models/(\d{1,12})", re.I)
PROFILE = re.compile(r"profileId[-=](\d{1,14})", re.I)
API = "https://makerworld.com/api/v1/design-service/design/{}"
HEADERS = {"User-Agent": "printer-share/1.18 (Home Assistant app)", "Accept": "application/json"}
COVER_HOSTS = (".bblmw.com", ".bambulab.com")
RESIZE = "?x-oss-process=image/resize,w_480/format,webp"


def parse(link: str) -> tuple[int | None, int | None]:
    """(design id, profile id or None) of a MakerWorld link."""
    m = LINK.search(link or "")
    if not m:
        return None, None
    p = PROFILE.search(link)
    return int(m.group(1)), int(p.group(1)) if p else None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _color(v) -> str | None:
    color = str(v or "")
    return color[:7] if re.fullmatch(r"#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", color) else None


def printer_of(inst: dict) -> str | None:
    """The printer a profile was made for ("P2S", "P1S", "H2D", ...)."""
    comp = ((inst.get("extention") or {}).get("modelInfo") or {}).get("compatibility") or {}
    return str(comp.get("devProductName") or "").strip() or None


def plates_of(inst: dict) -> list[dict]:
    """[{index, name, prediction, weight, filaments: [{id, color, name, grams}]}]."""
    out = []
    for p in ((inst.get("extention") or {}).get("modelInfo") or {}).get("plates") or []:
        if not isinstance(p, dict) or not isinstance(p.get("index"), int):
            continue
        fils = []
        for f in p.get("filaments") or []:
            try:
                fid = int(f.get("id"))
            except (TypeError, ValueError):
                continue
            fils.append({"id": fid, "color": _color(f.get("color")), "name": str(f.get("type") or "")[:20] or None,
                         "grams": _num(f.get("usedG"))})
        out.append({"index": p["index"], "name": str(p.get("name") or "").strip()[:80] or None,
                    "prediction": int(_num(p.get("prediction")) or 0) or None, "weight": _num(p.get("weight")),
                    "filaments": fils[:16]})
    return sorted(out, key=lambda p: p["index"])


def pick(data: dict, profile: int | None, printer: str | None = None) -> dict:
    """What a queue item keeps of a design: the chosen profile's numbers.
    No profile in the link and a default made for another printer: the
    most printed profile made for `printer`, if there is one."""
    insts = [i for i in data.get("instances") or [] if isinstance(i, dict)]
    inst = None
    if profile:
        inst = next((i for i in insts if profile in (i.get("id"), i.get("profileId"))), None)
    default = next((i for i in insts if i.get("id") == data.get("defaultInstanceId")), None) or (insts[0] if insts else {})
    switched = None
    if inst is None and printer and printer_of(default) != printer:
        mine = [i for i in insts if printer_of(i) == printer]
        if mine:
            inst = max(mine, key=lambda i: _num(i.get("printCount")) or 0)
            switched = printer_of(default)
    inst = inst or default
    fils = [{"color": _color(f.get("color")), "name": str(f.get("type") or "")[:20] or None, "grams": _num(f.get("usedG"))}
            for f in inst.get("instanceFilaments") or []]
    out = {
        "design_id": int(data["id"]),
        "title": str(data.get("title") or "").strip()[:200] or None,
        "instance_id": inst.get("id"),
        "profile": str(inst.get("title") or "").strip()[:120] or None,
        "prediction": int(_num(inst.get("prediction")) or 0) or None,
        "weight": _num(inst.get("weight")),
        "filaments": fils[:8],
        "covers": [c for c in (inst.get("cover"), data.get("coverUrl")) if isinstance(c, str) and c],
        "printer": printer_of(inst),
        "plates": plates_of(inst),
        "default_printer": switched,        # the default profile's printer when another profile was picked
        "for_printer": sorted({p for p in map(printer_of, insts) if p}),
    }
    return {k: v for k, v in out.items() if v not in (None, [], "")}


DOWNLOAD = "https://{host}/v1/design-service/instance/{inst}/f3mf?type=download"
FILE_HOSTS = (".bblmw.com",)
MAX_FILE = 300_000_000


async def download(http: aiohttp.ClientSession, token: str, host: str, instance_id: int) -> tuple[str, bytes]:
    """(file name, bytes) of a profile's project file. Raises PermissionError
    when Bambu refuses the token, RuntimeError for anything else."""
    headers = {**HEADERS, "Authorization": f"Bearer {token}", "X-BBL-Client-Name": "printer-share",
               "X-BBL-Client-Type": "homeautomation"}
    try:
        async with http.get(DOWNLOAD.format(host=host, inst=int(instance_id)), headers=headers,
                            timeout=aiohttp.ClientTimeout(total=20)) as resp:
            if resp.status in (401, 403):
                raise PermissionError(f"Bambu refused the download (HTTP {resp.status}): is the Bambu Lab integration signed in?")
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status}")
            meta = await resp.json(content_type=None)
        url = str((meta or {}).get("url") or "")
        u = urlparse(url)
        if u.scheme != "https" or not (u.hostname or "").endswith(FILE_HOSTS):
            raise RuntimeError("no download link in Bambu's answer")
        async with http.get(url, timeout=aiohttp.ClientTimeout(total=300)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"file HTTP {resp.status}")
            if (resp.content_length or 0) > MAX_FILE:
                raise RuntimeError("the file is too large")
            body = bytearray()
            async for chunk in resp.content.iter_chunked(1 << 16):
                body += chunk
                if len(body) > MAX_FILE:
                    raise RuntimeError("the file is too large")
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
        raise RuntimeError(type(err).__name__) from None
    name = re.sub(r"[^\w.\- ]+", "_", str(meta.get("name") or f"{instance_id}.3mf"))[:120]
    return name, bytes(body)


async def fetch(http: aiohttp.ClientSession, design_id: int, profile: int | None, printer: str | None = None) -> dict | None:
    try:
        async with http.get(API.format(int(design_id)), headers=HEADERS, timeout=aiohttp.ClientTimeout(total=12)) as resp:
            if resp.status != 200:
                log.info("MakerWorld design %s: HTTP %s", design_id, resp.status)
                return None
            data = await resp.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
        log.info("MakerWorld design %s: %s", design_id, type(err).__name__)
        return None
    if not isinstance(data, dict) or data.get("id") != int(design_id):
        return None
    return pick(data, profile, printer)


async def cover(http: aiohttp.ClientSession, urls: list[str]) -> bytes | None:
    """The first cover that downloads as an image (the history thumb saver
    rejects GIFs, so a GIF design cover falls back to the next one)."""
    tries = []
    for url in urls:
        u = urlparse(url)
        if u.scheme != "https" or not (u.hostname or "").endswith(COVER_HOSTS) or u.query:
            continue
        # The image host resizes on request (checked 2026-11-18: a 1 MB JPEG -> 25 KB
        # WebP), which also turns a GIF cover into a still; the original is the fallback.
        tries.append(url + RESIZE)
        if not u.path.lower().endswith(".gif"):
            tries.append(url)
    for url in tries:
        try:
            async with http.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status == 200:
                    body = await resp.read()
                    if body and len(body) <= 5_000_000 and _is_image(body):
                        return body
        except (aiohttp.ClientError, asyncio.TimeoutError):
            continue
    return None


def _is_image(b: bytes) -> bool:
    return b.startswith(bytes([0x89]) + b"PNG") or b.startswith(bytes([0xFF, 0xD8])) or (b[:4] == b"RIFF" and b[8:12] == b"WEBP")
