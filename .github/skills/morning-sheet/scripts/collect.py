"""Read the overnight reports from the vault and return plain data.

Nothing here writes to the vault or calls a model. A report that isn't there is
reported as missing, with the date of the latest one, never silently skipped.
"""
from __future__ import annotations

import datetime as dt
import functools
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import quote

SCRIPTS = Path(__file__).resolve().parent
MANIFEST = SCRIPTS.parents[1] / "podcast-to-obsidian" / "config" / "podcast-manifest.json"
STATE_DIR = Path(os.environ.get("MORNING_SHEET_HOME") or Path.home() / ".eric-cartman" / "morning-sheet")


# -- configuration and paths ------------------------------------------------

def load_config(state_dir: Path = STATE_DIR) -> dict:
    """Personal settings (name, to-do note) live outside the public repo."""
    cfg = {"name": "", "todo_note": ""}
    try:
        cfg.update(json.loads((state_dir / "config.json").read_text(encoding="utf-8")))
    except FileNotFoundError:
        pass
    return cfg


def resolve_vault() -> Path:
    env = os.environ.get("OBSIDIAN_VAULT_PATH") or os.environ.get("VAULT_PATH")
    if env and Path(env).is_dir():
        return Path(env)
    cfg = Path(os.environ["APPDATA"]) / "obsidian" / "obsidian.json"
    vaults = json.loads(cfg.read_text(encoding="utf-8")).get("vaults", {}).values()
    rows = [(bool(v.get("open")), v.get("ts", 0), v["path"]) for v in vaults
            if v.get("path") and Path(v["path"]).is_dir()]
    if not rows:
        raise RuntimeError("No Obsidian vault found")
    return Path(max(rows)[2])


def note_url(vault: Path, rel: str) -> str:
    rel = rel[:-3] if rel.endswith(".md") else rel
    return (f"obsidian://open?vault={quote(vault.name, safe='')}"
            f"&file={quote(rel.replace(os.sep, '/'), safe='')}")


# -- small markdown helpers -------------------------------------------------

def read(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig", errors="replace").replace("\r\n", "\n")


def frontmatter(text: str) -> dict:
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    out = {}
    for line in (m[1].splitlines() if m else []):
        k = re.match(r"([\w-]+):\s*(.*)$", line)
        if k:
            out[k[1]] = k[2].strip().strip("'\"")
    return out


def sections(text: str, level: int = 2) -> list[tuple[str, str]]:
    parts = re.split(rf"^{'#' * level} (.+)$", text, flags=re.M)
    return [(parts[i].strip(), parts[i + 1].strip("\n")) for i in range(1, len(parts), 2)]


def section(text: str, name: str) -> str:
    return "\n".join(b for t, b in sections(text) if t.lower().startswith(name.lower()))


def plain(s: str) -> str:
    """Markdown to plain text: links, wikilinks, emphasis and code marks go."""
    s = re.sub(r"\[\[([^\]|]+)\|([^\]]+)\]\]", r"\2", s)
    s = re.sub(r"\[\[([^\]]+)\]\]", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\((?:[^()]|\([^)]*\))*\)", r"\1", s)
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", s, flags=re.S)
    s = re.sub(r"(?<![\w*])[*_](?=\S)(.+?)(?<=\S)[*_](?![\w*])", r"\1", s, flags=re.S)
    return re.sub(r"\s+", " ", s.replace("`", "")).strip()


def topic_name(slug: str) -> str:
    """"ai-safety" as a person would write it."""
    words = {"ai": "AI", "openai": "OpenAI", "llm": "LLM", "llms": "LLMs", "mcp": "MCP", "api": "API", "gpu": "GPU",
             "rag": "RAG", "ui": "UI", "ux": "UX", "deepmind": "DeepMind", "github": "GitHub", "xai": "xAI"}
    s = " ".join(words.get(w.lower(), w) for w in slug.replace("-", " ").split())
    return s if s.split(" ")[0] in words.values() else s[:1].upper() + s[1:]


def bullets(body: str) -> list[str]:
    """Top-level '- ' or '1. ' items, each with its indented lines."""
    out: list[str] = []
    for line in body.splitlines():
        if re.match(r"(?:[-*]|\d+\.) ", line):
            out.append(re.sub(r"^(?:[-*]|\d+\.) +", "", line))
        elif out and line[:1] in " \t" and line.strip():
            out[-1] += "\n" + line.strip()
        elif line.strip():
            out.append("") if out else None  # prose ends the current item
    return [b for b in out if b.strip()]


def bold_paragraphs(body: str) -> list[str]:
    """Items written as paragraphs that open with a bold title, each with the plain paragraphs under it."""
    out: list[str] = []
    for para in re.split(r"\n\s*\n", body):
        para = para.strip()
        if para.startswith("**"):
            m = re.match(r"\*\*ongoing since (\d{4}-\d\d-\d\d)\s*[:.—-]*\s*", para, re.I)
            if m:  # the date opens the title; put it where parse_email_item looks
                rest = para[m.end():]
                rest = rest[2:].strip() if rest.startswith("**") else "**" + rest
                para = f"{rest} (*ongoing since {m[1]}*)"
            out.append(para)
        elif out and para and not re.fullmatch(r"[-*_ ]{3,}", para):
            out[-1] += "\n" + para
    return out


def first_sentence(text: str, limit: int = 150) -> str:
    text = plain(text)
    m = re.match(r"(.+?[.!?…][\"”’')]?)\s+(?=[\"“‘'(@A-Z0-9])", text)
    s = m[1] if m and len(m[1]) > 15 else text
    if len(s) > limit:
        s = s[:limit].rsplit(" ", 1)[0].rstrip(",;:.–—- ") + "…"
    return s


def written_at(path: Path) -> str:
    t = dt.datetime.fromtimestamp(path.stat().st_mtime)
    return t.isoformat(timespec="minutes")


# -- each report ------------------------------------------------------------

def dailies(vault: Path) -> Path:
    return vault / "Research" / "Dailies"


def _latest(vault: Path, prefix: str, day: dt.date) -> str | None:
    pat = re.compile(re.escape(prefix) + r"(\d{4}-\d\d-\d\d)\.md$")
    found = [m[1] for p in dailies(vault).glob("*/*/*.md") if (m := pat.match(p.name))]
    found = [d for d in found if d < day.isoformat()]
    return max(found) if found else None


def daily_path(vault: Path, day: dt.date, prefix: str = "") -> Path:
    return dailies(vault) / f"{day:%Y}" / f"{day:%m}" / f"{prefix}{day}.md"


EMAIL = "gmail-daily-briefing-"


def parse_email_item(raw: str) -> dict:
    ongoing = re.search(r"ongoing since (\d{4}-\d\d-\d\d)", raw)
    raw = re.sub(r"\s*\(\*[^)]*ongoing since[^)]*\*\)", "", raw)
    m = (re.match(r"\*\*(.+?)\*\*\s*(\([^)]*\))?\s*[:.—-]*\s*(.*)$", raw, re.S)
         or re.match(r"\*([^*]+?):?\*\s*()[:.—-]*\s*(.*)$", raw, re.S))
    if m and m[3].strip():
        title, note, text = plain(m[1]), (m[2] or ""), plain(m[3])
        title = re.sub(r"\s*\((?:Gmail|Outlook)[^)]*\)", "", title).rstrip(":. ")
        if note and not re.match(r"\((?:Gmail|Outlook)", note):
            title += " " + note
    else:
        title, text = "", plain(raw)
    return {"title": title, "text": text, "ongoing": ongoing[1] if ongoing else None}


def collect_email(vault: Path, day: dt.date) -> dict:
    path = daily_path(vault, day, EMAIL)
    if not path.exists():
        return {"status": "missing", "latest": _latest(vault, EMAIL, day)}
    text = re.sub(r"^## \d+\. ", "## ", read(path), flags=re.M)  # some number their headings

    def items(name: str) -> list[dict]:
        seen, out = set(), []
        body = section(text, name)  # a day can hold two runs
        for raw in bullets(body) or bold_paragraphs(body):
            it = parse_email_item(raw)
            key = (it["title"] or it["text"]).lower()
            if key not in seen and not re.match(r"(none|no )\b", key):
                seen.add(key)
                out.append(it)
        return out

    actions, asked = items("Action Items"), plain(re.sub(r"^-{3,}$", "", section(text, "Action Items"), flags=re.M))
    return {"status": "ok", "url": note_url(vault, str(path.relative_to(vault))),
            "written": written_at(path), "actions": actions, "replies": items("Emails Requiring a Response"),
            # there is text, but not in a shape read here: never call that "nothing"
            "unread": bool(asked and not actions and not re.match(r"\W*(none|no|nothing)\b", asked, re.I))}


def collect_research(vault: Path, day: dt.date) -> dict:
    path = daily_path(vault, day)
    if not path.exists():
        return {"status": "missing", "latest": _latest(vault, "", day)}
    text = read(path)
    voices, news = [], []
    for raw in bullets(section(text, "Prominent Voices")):
        head, _, body = raw.partition("\n")
        m = re.match(r"\*\*(@?[^*]+)\*\*", head)
        url = re.search(r"\]\((https?://[^)\s]+)\)", head)
        if m and url and len(plain(body)) >= 40:
            voices.append({"title": m[1], "text": plain(body), "url": url[1]})
    for raw in bullets(section(text, "News")):
        m = re.match(r"\[(.+)\]\((https?://[^)\s]+)\)(?:\s*—\s*(.*))?$", raw, re.S)
        if m:
            src = re.sub(r",[^,]*$", "", m[3] or "").strip()
            title = plain(m[1])
            if src and title.endswith(" - " + src):
                title = title[:-len(src) - 3]
            news.append({"title": title, "text": src, "url": m[2]})
    return {"status": "ok", "url": note_url(vault, str(path.relative_to(vault))),
            "written": written_at(path), "summary": plain(section(text, "Today's POW")),
            "voices": voices, "news": news}


def _podcast(vault: Path, show: str, ep: dict) -> dict | None:
    rel = ep.get("note_path") or ""
    path = vault / rel
    if not rel or not path.exists():
        return None
    text = read(path)
    m = re.search(r"^> \[!\w+\][+-]? TL;DR.*\n((?:>.*\n?)+)", text, re.M)
    tldr = plain(re.sub(r"^> ?", "", m[1], flags=re.M)) if m else ""
    mins = None
    if t := re.match(r"(\d+):(\d\d):\d\d$", frontmatter(text).get("duration", "")):
        mins = int(t[1]) * 60 + int(t[2])
    return {"title": ep["title"], "show": show.split(":")[0], "minutes": mins,
            "text": tldr, "url": note_url(vault, rel)}


def collect_podcasts(vault: Path, start: dt.datetime, end: dt.datetime,
                     manifest: Path = MANIFEST) -> dict:
    if not manifest.exists():
        return {"status": "missing", "latest": None, "new": [], "recent": []}
    rows = []
    for show in json.loads(manifest.read_text(encoding="utf-8"))["shows"].values():
        for ep in show.get("episodes", {}).values():
            if ep.get("processed_at") and ep.get("status") == "completed":
                t = dt.datetime.fromisoformat(ep["processed_at"].replace("Z", "+00:00"))
                rows.append((t.astimezone().replace(tzinfo=None), show["name"], ep))
    rows = sorted((r for r in rows if r[0] <= end), key=lambda r: r[0], reverse=True)
    new = [p for t, s, e in rows if t > start and (p := _podcast(vault, s, e))]
    recent: list[dict] = []
    if not new:
        for _, s, e in rows[:10]:
            if (p := _podcast(vault, s, e)) and len(recent) < 2:
                recent.append(p)
    return {"status": "ok", "new": new, "recent": recent,
            "written": rows[0][0].isoformat(timespec="minutes") if new else None}


def collect_library(vault: Path, day: dt.date) -> list[dict]:
    """Articles saved yesterday or today (the notes carry a date, not a time)."""
    days = {day.isoformat(), (day - dt.timedelta(days=1)).isoformat()}
    out = []
    for path in sorted((vault / "Research" / "Library").rglob("*.md")):
        with path.open(encoding="utf-8", errors="replace") as f:
            head = f.read(3000)
        if (d := frontmatter(head.replace("\r\n", "\n")).get("date_saved", "")[:10]) not in days:
            continue
        text = read(path)
        h1 = re.search(r"^# (.+)$", text, re.M)
        title = plain(h1[1]) if h1 else path.stem.replace("-", " ").capitalize()
        out.append({"title": title, "text": plain(section(text, "Core Thesis"))[:1500],
                    "url": note_url(vault, str(path.relative_to(vault))), "saved": d})
    return out


# -- weekly brain -----------------------------------------------------------

def weekly_path(vault: Path, day: dt.date) -> Path:
    return vault / "Research" / "Reports" / f"weekly-brain-{day}.md"


def collect_weekly(vault: Path, day: dt.date) -> dict | None:
    path = weekly_path(vault, day)
    if not path.exists():
        return None
    text = read(path)
    w: dict = {"date": day.isoformat(), "written": written_at(path),
               "url": note_url(vault, str(path.relative_to(vault)))}
    grab = lambda pat, body: (m[1] if (m := re.search(pat, body)) else None)  # noqa: E731
    w["notes"] = grab(r"analyzed ([\d,]+) notes", text)
    w["cost"] = grab(r"\*\*(\$[\d.,]+) USD", section(text, "Weekly Cost"))

    one = section(text, "The One Thing").split("\n---")[0].strip()
    w["one_thing_weeks"] = int(grab(r"_Carried over, week (\d+)", one) or 1)
    w["one_thing"] = plain(re.sub(r"^_Carried over[^_]*_\s*", "", one))

    health = section(text, "Thesis Health")
    w["theses"] = grab(r"\*\*(\d+) theses\*\*", health)
    w["evidence"] = []
    for raw in bullets(health):
        m = re.match(r"\S+ \*\*thesis-\d+\*\* — (.+)", raw)
        n = re.search(r"\+(\d+) links this week", raw)
        if m and n and int(n[1]):
            claim = re.sub(r"\s*·\s*[^·.]*$", "", m[1])
            w["evidence"].append({"title": "", "text": plain(claim), "n": int(n[1])})
    w["evidence"] = sorted(w["evidence"], key=lambda e: -e["n"])[:5]

    w["blindspots"] = []
    for title, body in sections(section(text, "Blindspots"), 3):
        name, _, since = title.partition(" — Open since ")
        body = body.split("**Not blindspots")[0]
        w["blindspots"].append({"title": plain(name), "since": since.strip() or None,
                                "text": plain(re.sub(r"^- ", "", body, flags=re.M))})

    essay = section(text, "Zeitgeist").strip().split("\n\n")
    w["idea"] = {"title": "", "text": plain(essay[0]) if essay else ""}
    w["idea_context"] = plain(" ".join(essay[1:4]))

    w["topics"] = []
    for m in re.finditer(r"^- \*\*(.+?)\*\* — \S+ · (\d+) → (\d+) notes",
                         section(text, "Trend Momentum"), re.M):
        w["topics"].append({"name": topic_name(m[1]),
                            "before": int(m[2]), "now": int(m[3])})
    w["topics"] = w["topics"][:5]

    pred = section(text, "Predictions")
    track = re.search(r"\*\*Track record:\*\* (\d+) ✅ · (\d+) ❌", pred)
    w["right"], w["wrong"] = (int(track[1]), int(track[2])) if track else (0, 0)
    w["open"] = grab(r"\*\*(\d+) open\*\*", pred)
    w["due"] = []
    due = pred.split("**Due in the next 30 days:**")
    for m in re.finditer(r"^- (.+?) — _.*?, due (\d{4}-\d\d-\d\d)", due[1] if len(due) > 1 else "", re.M):
        w["due"].append({"title": "", "text": plain(m[1]), "due": m[2]})
    return w


def note_key(name: str) -> str:
    return " ".join(name.lower().split())


@functools.lru_cache(maxsize=1)
def note_paths(vault: Path, stamp: tuple) -> dict:
    """Note name -> path in the vault, the note itself winning over a transcript of the same name.
    `stamp` changes when a report does, so the vault is walked once per report, not once per redraw."""
    out: dict = {}
    files = [p.relative_to(vault) for p in vault.rglob("*.md")]
    for f in sorted(files, key=lambda f: ("transcripts" in f.parts, len(f.parts), f.as_posix())):
        if not f.parts[0].startswith("."):
            out.setdefault(note_key(f.stem), f.as_posix()[:-3])
    return out


def find_note(paths: dict, name: str) -> str:
    """The path for a link's name, allowing for changed spacing or a name cut short with dots."""
    key = note_key(name)
    if key in paths:
        return paths[key]
    if key.endswith(("...", "…")):
        start = key.rstrip(".… ")
        hits = [p for k, p in paths.items() if k.startswith(start)]
        if len(start) > 10 and len(hits) == 1:
            return hits[0]
    return name


def week_tabs(vault: Path, day: dt.date) -> dict:
    """The essay in full and every prediction as it stands now. Read when the sheet is drawn, never sent
    to Claude. None means the source couldn't be read."""
    out: dict = {"essay": None, "predictions": None, "find": None}
    try:
        reports = sorted((vault / "Research" / "Reports").glob("weekly-brain-*.md"))  # all: flipping weeks costs no walk
        stamp = tuple(p.stat().st_mtime_ns for p in (*reports, vault / "Research" / "predictions.json") if p.exists())
        out["find"] = functools.partial(find_note, note_paths(vault, stamp))
    except OSError:
        pass  # links fall back to the name as written
    try:
        essay = section(read(weekly_path(vault, day)), "Zeitgeist")
        out["essay"] = [p.strip() for p in re.split(r"\n\s*\n", essay) if p.strip(" \n-")]
    except OSError:
        pass  # the tab says so; this runs every second, so no logging
    try:
        rows = json.loads((vault / "Research" / "predictions.json").read_text(encoding="utf-8-sig"))
        rows = rows.get("predictions", []) if isinstance(rows, dict) else rows
        out["predictions"] = [r for r in rows if isinstance(r, dict) and r.get("prediction")]
    except (OSError, ValueError, TypeError):
        pass  # the tab says so; this runs every second, so no logging
    return out


# -- everything for one morning --------------------------------------------

def collect_day(vault: Path, day: dt.date, now: dt.datetime | None = None,
                manifest: Path = MANIFEST) -> dict:
    now = now or dt.datetime.now()
    start = dt.datetime.combine(day - dt.timedelta(days=1), dt.time(6))
    return {"date": day.isoformat(), "email": collect_email(vault, day),
            "research": collect_research(vault, day),
            "podcasts": collect_podcasts(vault, start, now, manifest),
            "library": collect_library(vault, day)}


def past_dates(vault: Path) -> dict[str, list[str]]:
    """Every date with a daily or a weekly report, oldest first."""
    find = lambda files, pat: sorted({m[1] for p in files if (m := re.fullmatch(pat, p.name))})  # noqa: E731
    return {"day": find(dailies(vault).glob("*/*/*.md"), rf"(?:{EMAIL})?(\d{{4}}-\d\d-\d\d)\.md"),
            "week": find((vault / "Research" / "Reports").glob("*.md"), r"weekly-brain-(\d{4}-\d\d-\d\d)\.md")}


def main() -> None:
    """collect.py [YYYY-MM-DD]: print one day's data, for checking."""
    sys.stdout.reconfigure(encoding="utf-8")
    day = dt.date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else dt.date.today()
    vault = resolve_vault()
    print(json.dumps({"day": collect_day(vault, day), "week": collect_weekly(vault, day)},
                     indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
