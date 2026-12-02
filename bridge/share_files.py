"""Print files on Home Assistant's share, seen from a computer (2.10).

Queue items name a .3mf by its path on HA's share ("print_jobs/cube.3mf").
Each computer reaches the share its own way: \\\\<ha_host>\\share on Windows,
/Volumes/share on a Mac (mounted in Finder), or local.json "shares"."share".
Used by the print bridge (prints from the share, copies older items' files
there) and by tools/pshare (queue add --file copies a local file there).
No network or Home Assistant calls here: plain file operations.
"""

import hashlib
import os
import shutil


def share_root(ha_host: str, local: dict, is_win: bool | None = None) -> str:
    """This computer's mount of HA's share ("" when unknown)."""
    root = (local.get("shares") or {}).get("share")
    if root:
        return root
    if os.name == "nt" if is_win is None else is_win:
        return "\\\\" + ha_host + "\\share" if ha_host else ""
    return "/Volumes/share"


def from_share(rel: str, root: str) -> str:
    """A share path ("print_jobs/a.3mf") -> this computer's path to it."""
    return os.path.join(root, *[p for p in rel.replace("\\", "/").split("/") if p])


def to_share(path: str, root: str) -> str | None:
    """A path on this computer's mount of the share -> its share path, else None."""
    if not root:
        return None
    r = os.path.normcase(os.path.normpath(os.path.abspath(root)))
    p = os.path.normcase(os.path.normpath(os.path.abspath(path)))
    if not p.startswith(r.rstrip("\\/") + os.sep):
        return None
    return os.path.relpath(os.path.abspath(path), os.path.abspath(root)).replace(os.sep, "/")


def _sha1(path: str) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def same_file(a: str, b: str) -> bool:
    try:
        return os.path.getsize(a) == os.path.getsize(b) and _sha1(a) == _sha1(b)
    except OSError:
        return False


def publish(src: str, root: str, folder: str, taken=lambda rel: False) -> str:
    """Copy a computer's own .3mf into <share>/<folder>/ and return its share
    path. The same file already there is reused. Another file with that name
    that a queue item still names (`taken(rel)`) is kept, and this one becomes
    <name>_2.3mf (_3, ...); one nothing names any more is replaced (a re-sliced
    job). Copied to a ".part" name first, so the app never reads half a file."""
    if not src.lower().endswith(".3mf"):
        raise ValueError(f"not a .3mf file: {src}")
    if not os.path.isfile(src):
        raise FileNotFoundError(f"file not found: {src}")
    if not root or not os.path.isdir(root):
        raise FileNotFoundError(f"HA's share is not reachable at {root or '(unknown: set ha_host or shares.share in local.json)'}")
    folder = folder.strip("/\\") or "print_jobs"
    target_dir = from_share(folder, root)
    os.makedirs(target_dir, exist_ok=True)
    stem, ext = os.path.splitext(os.path.basename(src))
    n = 1
    while True:
        name = f"{stem}{ext}" if n == 1 else f"{stem}_{n}{ext}"
        rel, dst = f"{folder}/{name}", os.path.join(target_dir, name)
        if not os.path.exists(dst) or not taken(rel):
            break
        if same_file(src, dst):
            return rel
        n += 1
    if os.path.exists(dst) and same_file(src, dst):
        return rel
    tmp = dst + ".part"
    shutil.copyfile(src, tmp)
    if os.path.getsize(tmp) != os.path.getsize(src):
        os.remove(tmp)
        raise OSError(f"copying {os.path.basename(src)} to the share was incomplete")
    os.replace(tmp, dst)
    return rel


def fetch(rel: str, root: str, dest_dir: str) -> str:
    """Copy a share file to this computer (dest_dir/<name>) for Bambu Studio, so a
    network hiccup can't break it while Studio works; returns the local path."""
    src = from_share(rel, root)
    if not os.path.isfile(src):
        raise FileNotFoundError(f"{rel} is not on HA's share ({root})")
    os.makedirs(dest_dir, exist_ok=True)
    dst = os.path.join(dest_dir, os.path.basename(src))
    shutil.copyfile(src, dst + ".part")
    if os.path.getsize(dst + ".part") != os.path.getsize(src):
        os.remove(dst + ".part")
        raise OSError(f"copying {rel} from the share was incomplete")
    os.replace(dst + ".part", dst)
    return dst
