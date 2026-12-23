"""Claude sessions on this computer, by name (bridge 1.6.7).

A queue item's `session` is the name of the Claude session to tell. People and
sessions shorten it or drop the diacritics ("Raft carti" for "Raft cărți
Living"), so pshare completes it and writes the real name on the item. The bridge
only forgives diacritics, case and a cut-off end: the session may be closed by
then, and another one whose name merely starts the same must not get its messages.

The names come from Claude Code's own list of running sessions
(~/.claude/sessions/<pid>.json). That isn't a documented format: when it can't be
read there are simply no names here, and the caller uses the name as given.
"""

import glob
import json
import os
import unicodedata

NAME_MAX = 80       # the app stores this much of a session name (stores.py)


def _folder() -> str:
    return os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude"), "sessions")


def running(folder: str | None = None) -> list[dict]:
    """[{"id", "name"}] of the interactive sessions; [] when the list can't be read."""
    rows = []
    for path in sorted(glob.glob(os.path.join(glob.escape(folder or _folder()), "*.json"))):
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and isinstance(d.get("name"), str) and d["name"].strip() \
                and d.get("kind", "interactive") == "interactive":
            rows.append({"id": d.get("sessionId"), "name": d["name"].strip()})
    return rows


def fold(name: str) -> str:
    """For comparing: no diacritics, no case, single spaces."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
    return " ".join(plain.casefold().split())


def match(name: str, names: list[str], shortened: bool = False) -> str | None:
    """The one session meant by `name`: the same name, the same without diacritics and
    case, or (`shortened`) the only one that starts with it, in whole words. None = none or several."""
    name = name.strip()
    if name in names:
        return name
    want = fold(name)
    if not want:
        return None
    hits = {n for n in names if fold(n) == want}
    if not hits and len(name) >= NAME_MAX:       # cut by the app, maybe in the middle of a word
        hits = {n for n in names if fold(n).startswith(want)}
    elif not hits and shortened:
        hits = {n for n in names if fold(n).startswith(want + " ")}
    return hits.pop() if len(hits) == 1 else None


def own_name(sessions: list[dict]) -> str | None:
    """The name of the session this process was started from (Claude Code sets its id)."""
    sid = os.environ.get("CLAUDE_CODE_SESSION_ID")
    return next((s["name"] for s in sessions if sid and s["id"] == sid), None)
