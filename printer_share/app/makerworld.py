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


def pick(data: dict, profile: int | None) -> dict:
    """What a queue item keeps of a design: the chosen profile's numbers."""
    insts = [i for i in data.get("instances") or [] if isinstance(i, dict)]
    inst = None
    if profile:
        inst = next((i for i in insts if profile in (i.get("id"), i.get("profileId"))), None)
    inst = inst or next((i for i in insts if i.get("id") == data.get("defaultInstanceId")), None) \
        or (insts[0] if insts else {})
    fils = []
    for f in inst.get("instanceFilaments") or []:
        color = str(f.get("color") or "")
        fils.append({"color": color[:7] if re.fullmatch(r"#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?", color) else None,
                     "name": str(f.get("type") or "")[:20] or None, "grams": _num(f.get("usedG"))})
    out = {
        "design_id": int(data["id"]),
        "title": str(data.get("title") or "").strip()[:200] or None,
        "instance_id": inst.get("id"),
        "profile": str(inst.get("title") or "").strip()[:120] or None,
        "prediction": int(_num(inst.get("prediction")) or 0) or None,
        "weight": _num(inst.get("weight")),
        "filaments": fils[:8],
        "covers": [c for c in (inst.get("cover"), data.get("coverUrl")) if isinstance(c, str) and c],
    }
    return {k: v for k, v in out.items() if v not in (None, [], "")}


async def fetch(http: aiohttp.ClientSession, design_id: int, profile: int | None) -> dict | None:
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
    return pick(data, profile)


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
