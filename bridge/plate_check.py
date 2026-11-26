"""Is the build plate empty?

1. Local comparison (free, ~1-3 s): the frame is aligned to each empty-plate
   reference (frames/ref_empty*.jpg) by scale + shift, because the bed stops at
   a different height after every print, then pixels that clearly differ are
   counted inside the plate (minus a margin along its edges), after an erosion
   that drops specks, crumbs and texture noise. Lowest score over the
   references wins.
   Calibrated 2026-11-17 on 13 frames: empty plates and plates with a filament
   crumb -> 0; empty plate with the bed lower than the reference -> 84; parts
   (also dark grey on the dark plate) -> 362..12180; missing plate -> 5253.
      score <= EMPTY_MAX      -> empty
      score >= NOT_EMPTY_MIN  -> not empty
      in between              -> 2.
2. Haiku (`claude -p`, Read tool only) compares the frame with the reference.
   Uses the user's Claude plan; when unavailable (usage limit) the answer is
   "not empty" (the safe side).

Learning: add_reference(frame) keeps up to MAX_REFS extra empty-plate frames
(the bridge adds one when the user marks the plate clear by hand and the frame
scores below NOT_EMPTY_MIN), so the bed heights that occur become known.

    python plate_check.py <frame.jpg> ...   -> {"empty", "reason", "score", "by"}
"""

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps, ImageStat

HERE = os.path.dirname(os.path.abspath(__file__))
FRAMES = os.path.join(HERE, "frames")
REFERENCE = os.path.join(FRAMES, "ref_empty.jpg")     # the original, never pruned
CREATE_NO_WINDOW = 0x08000000

W, H = 480, 270
# Plate outline in the 1920x1080 frame of ref_empty.jpg.
PLATE = [(410, 600), (560, 520), (735, 455), (1300, 520), (1515, 575), (1575, 760), (1595, 1075), (330, 1075), (95, 800)]
DIFF_THRESHOLD = 35
EMPTY_MAX = 40
NOT_EMPTY_MIN = 250
MAX_REFS = 8

_mask = Image.new("L", (W, H), 0)
ImageDraw.Draw(_mask).polygon([(x * W / 1920, y * H / 1080) for x, y in PLATE], fill=255)
_inner = _mask.filter(ImageFilter.MinFilter(21))   # ~40 px margin (full res) along the plate edges
_ref_cache: dict[str, tuple[float, Image.Image]] = {}


def _prep(path: str) -> Image.Image:
    g = ImageOps.grayscale(Image.open(path).convert("RGB").resize((W, H), Image.BILINEAR)).filter(ImageFilter.GaussianBlur(1.2))
    st = ImageStat.Stat(g, _mask)
    m, s = st.mean[0], max(st.stddev[0], 1)
    return g.point(lambda v: max(0, min(255, int((v - m) / s * 40 + 128))))


def references() -> list[str]:
    return sorted(glob.glob(os.path.join(FRAMES, "ref_empty*.jpg")))


def _ref(path: str) -> Image.Image:
    mt = os.path.getmtime(path)
    hit = _ref_cache.get(path)
    if not hit or hit[0] != mt:
        _ref_cache[path] = hit = (mt, _prep(path))
    return hit[1]


def _warp(cur, s, dy, dx):
    ax = W / 2   # scale about the top centre: a lower bed looks smaller and shifted
    return cur.transform((W, H), Image.AFFINE, (s, 0, ax - ax * s + dx, 0, s, dy), resample=Image.BILINEAR)


def _mad(a, b):
    return ImageStat.Stat(ImageChops.difference(a, b), _inner).mean[0]


def _score_against(cur: Image.Image, ref: Image.Image) -> int:
    best = None
    for s in [0.80 + 0.04 * i for i in range(7)]:           # coarse: 0.80..1.04
        for dy in range(-60, 25, 6):
            for dx in (-6, 0, 6):
                v = _mad(_warp(cur, s, dy, dx), ref)
                if best is None or v < best[0]:
                    best = (v, s, dy, dx)
    _, s0, dy0, dx0 = best
    for s in [s0 + 0.01 * i for i in range(-3, 4)]:          # fine, around the best
        for dy in range(dy0 - 5, dy0 + 6):
            for dx in (dx0 - 3, dx0, dx0 + 3):
                v = _mad(_warp(cur, s, dy, dx), ref)
                if v < best[0]:
                    best = (v, s, dy, dx)
    _, s, dy, dx = best
    diff = ImageChops.multiply(ImageChops.difference(_warp(cur, s, dy, dx), ref), _inner)
    binary = diff.point(lambda v: 255 if v > DIFF_THRESHOLD else 0).filter(ImageFilter.MinFilter(3))
    return sum(binary.histogram()[255:])


def local_score(frame: str) -> int:
    """Changed pixels on the plate vs the closest empty reference (0 = identical)."""
    cur = _prep(frame)
    best = None
    for path in references():
        sc = _score_against(cur, _ref(path))
        best = sc if best is None else min(best, sc)
        if best <= EMPTY_MAX:
            break
    return best if best is not None else 10 ** 6


def add_reference(frame: str) -> str:
    """Keep this frame as another empty-plate reference (newest MAX_REFS kept)."""
    dst = os.path.join(FRAMES, f"ref_empty_{time.strftime('%Y%m%d_%H%M%S')}.jpg")
    shutil.copyfile(frame, dst)
    extra = [p for p in references() if p != REFERENCE]
    for p in extra[:-MAX_REFS]:
        try:
            os.remove(p)
        except OSError:
            pass
    return dst


PROMPT = """You check whether a 3D printer's build plate is empty so the next print can start.
Use the Read tool to look at two images:
1. REFERENCE (the plate known to be EMPTY): {ref}
2. CURRENT camera frame: {cur}
The plate is the dark textured sheet in the lower half; the bed may sit higher or lower than in the reference. Ignore faint light outlines/rectangles etched or ghosted on its surface (they are in the reference too), reflections, lighting/brightness differences, the toolhead, walls, and anything outside the plate (the room on the right). Also ignore tiny crumbs or specks of filament (a few pixels, smaller than a fingernail): they don't block a print.
Answer EMPTY only if (a) the textured build plate is in place, as in the reference (dark sheet with a fine speckled texture; if instead you see the bare smooth black heatbed with printed white text like "Bambu Lab" or "CAUTION", the plate is MISSING) and (b) nothing that matters is lying on it. Any printed part (even dark grey or black ones on the dark plate, check outlines and shadows), piece bigger than a crumb, purge line, or object = NOT EMPTY. Plate missing = NOT EMPTY. Too dark, blurry or blocked to tell = NOT EMPTY.
Reply with exactly one line of JSON and nothing else: {{"empty": true|false, "reason": "<max 15 words>"}}"""


def ask_claude(frame: str, claude_exe: str, model: str = "haiku", timeout: int = 180) -> dict:
    prompt = PROMPT.format(ref=REFERENCE, cur=os.path.abspath(frame))
    try:
        out = subprocess.run([claude_exe, "-p", "--model", model, "--permission-mode", "dontAsk",
                              "--allowedTools", "Read", "--no-session-persistence", prompt],
                             cwd=HERE, capture_output=True, text=True, timeout=timeout,
                             encoding="utf-8", errors="replace", creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError) as err:
        return {"empty": False, "reason": f"Claude check failed: {err}", "error": True}
    text = (out.stdout or "").strip()
    m = re.search(r"\{[^{}]*\"empty\"[^{}]*\}", text)
    if not m:
        return {"empty": False, "reason": f"Claude unavailable: {(text or out.stderr)[-120:]}", "error": True}
    try:
        res = json.loads(m.group(0))
    except ValueError:
        return {"empty": False, "reason": f"unclear answer: {m.group(0)[:120]}", "error": True}
    return {"empty": res.get("empty") is True, "reason": str(res.get("reason") or "")[:200]}


def check(frame: str, claude_exe: str, model: str = "haiku") -> dict:
    if not os.path.isfile(REFERENCE):
        return {"empty": False, "reason": "no reference photo of the empty plate", "error": True}
    try:
        score = local_score(frame)
    except (OSError, ValueError) as err:
        return {"empty": False, "reason": f"bad camera frame: {err}", "error": True}
    if score <= EMPTY_MAX:
        return {"empty": True, "reason": f"matches the empty plate (score {score})", "score": score, "by": "local"}
    if score >= NOT_EMPTY_MIN:
        return {"empty": False, "reason": f"something on the plate (score {score})", "score": score, "by": "local"}
    res = ask_claude(frame, claude_exe, model)
    return {**res, "score": score, "by": "claude"}


if __name__ == "__main__":
    exe = os.path.expanduser(r"~\.local\bin\claude.exe")
    for f in sys.argv[1:]:
        t0 = time.time()
        print(os.path.basename(f), json.dumps({"local_score": local_score(f), "secs": round(time.time() - t0, 1)}))
