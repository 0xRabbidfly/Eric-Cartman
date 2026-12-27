"""Move a to-do to the board's Done column, and put it back.

The board is the user's own note, so every change re-reads the file, keeps a
backup, touches only the item's own lines, and refuses if the item has changed.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import tempfile
from pathlib import Path

OPEN_COLUMNS = ("TO DOs", "In Progress")
ITEM = re.compile(r"- \[ \] ?")


class ItemChanged(Exception):
    """The item isn't in the file as it was shown, so nothing was written."""


def _lines(path: Path) -> list[str]:
    return path.read_bytes().decode("utf-8").splitlines(keepends=True)


def _column(lines: list[str], name: str) -> tuple[int, int] | None:
    """Line range of a column's body, or None."""
    for i, line in enumerate(lines):
        if line.startswith("## ") and line[3:].strip().lower() == name.lower():
            for j in range(i + 1, len(lines)):
                if lines[j].startswith("## ") or lines[j].rstrip() in ("***", "%% kanban:settings"):
                    return i + 1, j
            return i + 1, len(lines)
    return None


def _blocks(lines: list[str], start: int, end: int, item: re.Pattern = ITEM):
    """Yield (first, last+1) for each top-level item and its indented lines."""
    i = start
    while i < end:
        if item.match(lines[i]):
            j = last = i + 1
            while j < end and (lines[j][0] in " \t" or not lines[j].strip()):
                if lines[j].strip():
                    last = j + 1
                j += 1
            yield i, last
            i = last
        else:
            i += 1


def list_open(path: Path) -> list[dict]:
    lines, out = _lines(path), []
    for col in OPEN_COLUMNS:
        if span := _column(lines, col):
            for a, b in _blocks(lines, *span):
                raw = "".join(lines[a:b])
                n = sum(o["raw"] == raw for o in out)  # identical items stay distinct
                out.append({"id": hashlib.sha1(f"{raw}#{n}".encode()).hexdigest()[:12],
                            "column": col, "raw": raw,
                            "text": ITEM.sub("", lines[a], count=1).strip(),
                            "sub": [s.strip() for s in lines[a + 1:b] if s.strip()]})
    return out


def _write(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".todo-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def complete(path: Path, raw: str, backups: Path, now: dt.datetime | None = None) -> dict:
    """Move the item whose exact text is `raw` to Done. Returns an undo record."""
    now = now or dt.datetime.now()
    before = path.read_bytes()
    lines = before.decode("utf-8").splitlines(keepends=True)
    hit = next(((a, b, col) for col in OPEN_COLUMNS if (s := _column(lines, col))
                for a, b in _blocks(lines, *s) if "".join(lines[a:b]) == raw), None)
    if not hit or not _column(lines, "Done"):
        raise ItemChanged("That to-do has changed in Obsidian")
    a, b, col = hit
    eol = "\r\n" if lines[a].endswith("\r\n") else "\n"
    first = ITEM.sub("- [x] ", lines[a].rstrip("\r\n"), count=1).rstrip()
    done = [f"{first} ✅ {now:%Y-%m-%d}{eol}", *lines[a + 1:b]]
    if not done[-1].endswith("\n"):
        done[-1] += eol
    prev = next(("".join(lines[x:y]) for x, y in _blocks(lines, *_column(lines, col)) if y == a), None)
    rest = lines[:a] + lines[b:]
    start, end = _column(rest, "Done")
    at = next((i + 1 for i in range(start, end) if rest[i].strip() == "**Complete**"), None)
    if at is None:
        at = start + 1 if start < end and not rest[start].strip() else start
    after = "".join(rest[:at] + done + rest[at:]).encode("utf-8")

    backups.mkdir(parents=True, exist_ok=True)
    backup = backups / f"todo-{now:%Y%m%d-%H%M%S-%f}.md"
    backup.write_bytes(before)
    for old in sorted(backups.glob("todo-*.md"))[:-50]:
        old.unlink()
    if path.read_bytes() != before:
        raise ItemChanged("The to-do list was being edited, try again")
    _write(path, after)
    return {"backup": str(backup), "after": hashlib.sha256(after).hexdigest(),
            "raw": raw, "done": "".join(done), "column": col, "prev": prev}


def undo(path: Path, rec: dict) -> None:
    now = path.read_bytes()
    if hashlib.sha256(now).hexdigest() == rec["after"]:
        _write(path, Path(rec["backup"]).read_bytes())  # untouched since: exact restore
        return
    # Edited since: move only this item back, leaving the other edits alone.
    lines = now.decode("utf-8").splitlines(keepends=True)
    span = _column(lines, "Done")
    done = re.compile(r"- \[x\] ")
    hit = next(((a, b) for a, b in _blocks(lines, *span, item=done)
                if "".join(lines[a:b]) == rec["done"]), None) if span else None
    if not hit or not _column(lines, rec["column"]):
        raise ItemChanged("That to-do has changed in Obsidian")
    rest = lines[:hit[0]] + lines[hit[1]:]
    start, end = _column(rest, rec["column"])
    blocks = list(_blocks(rest, start, end))
    at = next((b for a, b in blocks if "".join(rest[a:b]) == rec["prev"]), None)
    if at is None:
        at = blocks[0][0] if blocks else (start + 1 if start < end and not rest[start].strip() else start)
    raw = rec["raw"] if rec["raw"].endswith("\n") else rec["raw"] + "\n"
    _write(path, "".join(rest[:at] + [raw] + rest[at:]).encode("utf-8"))
