#!/usr/bin/env python3
"""
obsidian-weekly-brain — Weekly intelligence digest from the Obsidian vault.

Performs 7 analysis passes over the vault corpus and produces a single
analytical markdown report combining trends, thesis health, blindspots,
cross-domain bridges, zeitgeist, actionable insights, and predictions.

Usage:
    python brain.py                    # Full weekly digest
    python brain.py --pass trend       # Run only one pass
    python brain.py --dry-run          # Analyze but don't write to vault
    python brain.py --weeks 2          # Lookback window (default 4)
"""

import argparse
import io
import json
import os
import re
import ssl
import subprocess
import sys
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Force UTF-8 encoding for stdout/stderr on Windows
if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

VAULT_PATH = Path(r"C:\Users\nuno_\Documents\Obsidian Vault")
LIBRARY_DIR = VAULT_PATH / "Research" / "Library"
DAILIES_DIR = VAULT_PATH / "Research" / "Dailies"
PODCASTS_DIR = VAULT_PATH / "Podcasts"
CONNECTIONS_FILE = VAULT_PATH / "Research" / "connections.json"
THESES_FILE = VAULT_PATH / "Research" / "theses.json"
PREDICTIONS_FILE = VAULT_PATH / "Research" / "predictions.json"
DISCOVER_FILE = VAULT_PATH / "Research" / "discover.json"
ONE_THING_FILE = VAULT_PATH / "Research" / "one-thing.json"

# Set from --dry-run in main(). Passes that keep their own state files check
# it; main() already skips the report, predictions and One Thing writes.
_DRY_RUN = False
REPORTS_DIR = VAULT_PATH / "Research" / "Reports"

CONFIG_DIR = Path.home() / ".config" / "last30days"
ENV_FILE = CONFIG_DIR / ".env"

XAI_API_URL = "https://api.x.ai/v1/chat/completions"
XAI_MODEL = "grok-4.5"

CLAUDE_CLI = r"C:\Users\nuno_\.local\bin\claude.exe"

PASS_NAMES = ["trend", "thesis", "blindspot", "bridge", "zeitgeist", "predict", "discover", "cost"]

# Path to the daily research pipeline config (for must-follow list)
PIPELINE_MD = Path(r"Z:\Projects\Eric-Cartman\.github\skills\obsidian-daily-research\pipeline.md")

# X accounts whose forecasts are always scored (handles without "@"). The
# predict pass pulls their posts straight from X, because the daily pipeline
# only scans lab accounts and so never brings these into the vault.
# The list is personal, so it lives outside this public repo.
BRAIN_CONFIG = Path.home() / ".eric-cartman" / "weekly-brain" / "config.json"


def load_forecasters(path: Path = BRAIN_CONFIG) -> list[str]:
    """Handles under "tracked_forecasters" in the config file; none if there is no file."""
    try:
        handles = json.loads(path.read_text(encoding="utf-8-sig")).get("tracked_forecasters", [])
        if not isinstance(handles, list) or not all(isinstance(h, str) for h in handles):
            raise ValueError("tracked_forecasters must be a list of handles")
        return handles
    except FileNotFoundError:
        return []
    except (OSError, ValueError, AttributeError) as e:
        print(f"WARNING: no forecasters tracked, could not read {path}: {e}", file=sys.stderr)
        return []


TRACKED_FORECASTERS = load_forecasters()
# Pinned to the daily pipeline's search model (pipeline.md, xai_model): post
# search doesn't need the newer model, which costs ~8x more per call.
FORECASTER_X_MODEL = "grok-4.3"
DAILY_RESEARCH_SCRIPTS = PIPELINE_MD.parent / "scripts"  # vendored xai_x client


# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------

def load_env() -> dict:
    """Load .env file and return dict of key=value pairs."""
    env = {}
    if not ENV_FILE.exists():
        return env
    with open(ENV_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" in line:
                key, _, value = line.partition("=")
                key = key.strip()
                value = value.strip()
                if value and value[0] in ('"', "'") and value[-1] == value[0]:
                    value = value[1:-1]
                if key and value:
                    env[key] = value
    return env


def get_api_key() -> str:
    """Get xAI API key from env file or environment."""
    key = os.environ.get("XAI_API_KEY")
    if key:
        return key
    env = load_env()
    key = env.get("XAI_API_KEY", "")
    if not key:
        print("ERROR: XAI_API_KEY not found in ~/.config/last30days/.env or environment.", file=sys.stderr)
        sys.exit(1)
    return key


class _RunCost:
    """Measures what *this* brain run actually cost, instead of assuming it.

    Claude CLI calls run on the Max subscription and are charged at $0; xAI
    calls report an exact figure. Anything without a reported cost is counted
    as an unpriced call so the report can say so rather than quietly guess.
    """

    def __init__(self):
        self.calls: list[dict] = []

    def record(self, engine: str, model: str, cost: float | None,
               in_tok: int = 0, out_tok: int = 0) -> None:
        self.calls.append({"engine": engine, "model": model, "cost": cost,
                           "in": in_tok, "out": out_tok})

    @property
    def total(self) -> float:
        return sum(c["cost"] or 0.0 for c in self.calls)

    def summary(self) -> str:
        if not self.calls:
            return "no model calls"
        by = Counter(c["engine"] for c in self.calls)
        parts = [f"{n}× {e}" for e, n in by.most_common()]
        unpriced = sum(1 for c in self.calls if c["cost"] is None and c["engine"] != "claude-cli")
        if unpriced:
            parts.append(f"{unpriced} unpriced")
        return ", ".join(parts)


RUN_COST = _RunCost()


def xai_chat(api_key: str, system_prompt: str, user_prompt: str, effort: str = "medium") -> str:
    """Call xAI chat completions API and return the assistant message content."""
    payload = json.dumps({
        "model": XAI_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.4,
        "reasoning_effort": effort,
    }).encode("utf-8")

    req = urllib.request.Request(
        XAI_API_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )

    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, context=ctx, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    # xAI returns the exact charge as cost_in_usd_ticks (1 tick = 1e-10 USD).
    usage = data.get("usage") or {}
    ticks = usage.get("cost_in_usd_ticks")
    RUN_COST.record(
        "xai", XAI_MODEL,
        (ticks / 10_000_000_000) if ticks else None,
        usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0),
    )
    return data["choices"][0]["message"]["content"]


def claude_chat(system_prompt: str, user_prompt: str, web: bool = False) -> str | None:
    """Call Claude via CLI (Max subscription, free). Returns None on failure.

    web=True lets this one call use WebSearch/WebFetch, for checking facts the
    vault doesn't hold (prediction outcomes)."""
    import subprocess
    combined = f"{system_prompt}\n\n{user_prompt}" if system_prompt else user_prompt
    cmd = [CLAUDE_CLI, "--print"]
    if web:
        cmd += ["--tools", "WebSearch", "WebFetch", "--allowedTools", "WebSearch", "WebFetch"]
    try:
        # Prompt goes over stdin: Windows caps a command line at ~32K chars,
        # and the blindspot/zeitgeist prompts are bigger than that.
        result = subprocess.run(
            cmd,
            input=combined,
            capture_output=True, text=True, encoding="utf-8", timeout=900 if web else 300,
        )
        content = result.stdout.strip()
        if content and "Failed to authenticate" not in content:
            print("  [claude] OK")
            RUN_COST.record("claude-cli", "claude", 0.0)  # Max subscription: no per-call charge
            return content
        print(f"  [claude-cli] Failed, falling back to xAI: {result.stderr[:100]}")
    except Exception as e:
        print(f"  [claude-cli] Error ({e}), falling back to xAI")
    return None


_ZEITGEIST_MAX_WORDS = 600


def fit_words(text: str, cap: int, label: str, truncate: bool = True) -> str:
    """Hold a section to its word cap. Prompts alone ran over (One Thing 90/80,
    Zeitgeist 502/450 on 11-03), so: one rewrite at the cap, then, for short
    sections, cut at the last sentence that fits. Essays are never cut
    mid-argument; an essay still over after the rewrite is kept and logged."""
    n = len(text.split())
    if n <= cap:
        return text
    # Rewrites overshoot the number they're given (461 for 450 on 12-27), so
    # ask for a little less than the cap.
    target = int(cap * 0.93)
    rewrite = claude_chat(
        "You are an editor. You cut words, never claims.",
        f"Rewrite the text below in at most {target} words. Keep its bold opening line if it has one, its "
        "claims, its [[wikilinks]] exactly as written, and any closing question. Imperative voice for "
        "instructions; no notes to the editor. Return only the rewritten text.\n\n" + text,
    )
    if rewrite and len(rewrite.split()) <= cap:
        print(f"  {label}: {n} -> {len(rewrite.split())} words (cap {cap})")
        return rewrite.strip()
    best = rewrite.strip() if rewrite and len(rewrite.split()) < n else text
    if truncate:
        kept = []
        for sent in re.split(r"(?<=[.!?])\s+", best):
            if len(" ".join(kept + [sent]).split()) > cap:
                break
            kept.append(sent)
        if kept:
            print(f"  {label}: cut to {len(' '.join(kept).split())} words at a sentence boundary (cap {cap})")
            return " ".join(kept)
    print(f"  WARNING: {label} is {len(best.split())} words (cap {cap}) after one rewrite")
    return best


def _link_resolves(target: str, names: set[str]) -> bool:
    """Whether a wikilink target is a real note. `names` is lowercased:
    Obsidian ignores case when it resolves links."""
    target = target.strip()
    return Path(target).name.lower() in names or (VAULT_PATH / f"{target}.md").exists()


def _note_names(vault: dict) -> set[str]:
    return {n["name"].lower() for n in vault["all_notes"]}


def unlink_broken(text: str, vault: dict) -> str:
    """Turn wikilinks to notes that don't exist into plain text."""
    names = _note_names(vault)

    def _sub(m: re.Match) -> str:
        if _link_resolves(m.group(1), names):
            return m.group(0)
        print(f"  Unlinked (no such note): {m.group(1)}")
        return m.group(2) or m.group(1)

    return re.sub(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]+))?\]\]", _sub, text)


def thesis_parents(theses: list[dict]) -> dict[str, str]:
    """Every thesis id -> the live thesis it counts as: itself, or the one it
    was merged into, following chains."""
    into = {t.get("id", ""): t["merged_into"] for t in theses
            if t.get("status") == "merged" and t.get("merged_into")}
    parents = {}
    for t in theses:
        tid = cur = t.get("id", "")
        seen = {cur}
        while cur in into and into[cur] not in seen:
            cur = into[cur]
            seen.add(cur)
        parents[tid] = cur
    return parents


def live_theses(theses: list[dict]) -> list[dict]:
    return [t for t in theses if not (t.get("status") == "merged" and t.get("merged_into"))]


def parse_frontmatter(text: str) -> dict:
    """Extract YAML-ish frontmatter from a markdown note. Returns dict with common keys."""
    fm = {}
    m = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
    if not m:
        return fm
    block = m.group(1)
    for line in block.split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line:
            key, _, val = line.partition(":")
            key = key.strip().lower()
            val = val.strip()
            if key == "tags":
                # Handle both [tag1, tag2] and tag1, tag2
                val = val.strip("[]")
                fm["tags"] = [t.strip().strip("'\"") for t in val.split(",") if t.strip()]
            elif key == "date" or key == "created":
                fm["date"] = val.strip("'\"")
            elif key == "source" or key == "author":
                fm[key] = val.strip("'\"")
            else:
                fm[key] = val.strip("'\"")
    return fm


def body_after_frontmatter(text: str) -> str:
    """Return the markdown body after the frontmatter block."""
    m = re.match(r"^---\s*\n.*?\n---\s*\n?", text, re.DOTALL)
    if m:
        return text[m.end():]
    return text


def parse_date(date_str: str) -> datetime | None:
    """Try to parse a date string into a datetime. Returns None on failure."""
    if not date_str:
        return None
    date_str = str(date_str).strip().strip('"').strip("'")
    # ISO datetimes with timezone (e.g. 2026-04-29T15:06:09Z, +00:00): keep the
    # date, drop the tz so comparisons with naive datetime.now() work.
    m = re.match(r"^(\d{4}-\d{2}-\d{2})[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?$", date_str)
    if m:
        date_str = m.group(1)
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            continue
    return None


def note_date(fm: dict) -> datetime | None:
    """Best available date for a note. Library notes use date_saved/date_found,
    podcasts use date/published, and a few use plain date."""
    for key in ("date", "date_saved", "date_found", "published", "date_published", "created"):
        dt = parse_date(fm.get(key, ""))
        if dt:
            return dt
    return None


_PUBLISHED_RE = re.compile(r"^\*\*Published\*\*:\s*(\d{4}-\d{2}-\d{2})", re.MULTILINE)


def published_date(fm: dict, body: str) -> datetime | None:
    """When the source itself was published, as opposed to when it was saved.
    Library notes keep this in a `**Published**: YYYY-MM-DD` body line."""
    for key in ("published", "date_published"):
        dt = parse_date(fm.get(key, ""))
        if dt:
            return dt
    m = _PUBLISHED_RE.search(body[:2000])
    return parse_date(m.group(1)) if m else None


def note_when(note: dict) -> str:
    """Date label for prompts. `date` is the capture date, which keeps
    recency windows about what you read; a model shown only that reported
    anthropic-oss-scanner (published 10-08) as 10-20 news."""
    saved, pub = note["date"], note.get("published")
    if pub and saved and pub.date() != saved.date():
        return f"published {pub:%Y-%m-%d}, saved {saved:%Y-%m-%d}"
    return f"{(pub or saved):%Y-%m-%d}" if (pub or saved) else "undated"


def week_key(dt: datetime) -> str:
    """Return ISO year-week string like '2026-W30'."""
    iso = dt.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def load_json_safe(path: Path) -> list | dict:
    """Load a JSON file, returning empty list/dict on missing or invalid file."""
    if not path.exists():
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return []


# ---------------------------------------------------------------------------
# Vault reading
# ---------------------------------------------------------------------------

def read_md_files(directory: Path, recurse: bool = True, skip_dirs: set | None = None) -> list[dict]:
    """Read all .md files from a directory. Returns list of dicts with path, text, frontmatter, body."""
    notes = []
    if not directory.exists():
        return notes
    skip = skip_dirs or set()
    pattern = "**/*.md" if recurse else "*.md"
    for fp in directory.glob(pattern):
        # Skip directories in the skip set
        if any(part.lower() in skip for part in fp.relative_to(directory).parts):
            continue
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fm = parse_frontmatter(text)
        body = body_after_frontmatter(text)
        notes.append({
            "path": fp,
            "name": fp.stem,
            "text": text,
            "frontmatter": fm,
            "body": body,
            "tags": fm.get("tags", []),
            "date": note_date(fm),
            "published": published_date(fm, body),
            "source": fm.get("source", fm.get("author", "")),
        })
    return notes


def load_vault(weeks: int = 4) -> dict:
    """Load all relevant vault data. Returns a context dict."""
    print("  Loading vault data...")
    cutoff = datetime.now() - timedelta(weeks=weeks)
    cutoff_8w = datetime.now() - timedelta(weeks=8)

    library = read_md_files(LIBRARY_DIR)
    # Email briefings share the month folders; they hold private mail and must
    # never reach the prompts sent to the model API.
    dailies = [n for n in read_md_files(DAILIES_DIR)
               if not n["name"].startswith("gmail-daily-briefing")]
    podcasts = read_md_files(PODCASTS_DIR, skip_dirs={"transcripts"})
    connections = load_json_safe(CONNECTIONS_FILE)
    theses = load_json_safe(THESES_FILE)
    predictions = load_json_safe(PREDICTIONS_FILE)

    all_notes = library + dailies + podcasts

    # Notes within the lookback window
    recent = [n for n in all_notes if n["date"] and n["date"] >= cutoff]
    recent_2w = [n for n in all_notes if n["date"] and n["date"] >= datetime.now() - timedelta(weeks=2)]

    print(f"  Loaded {len(library)} library, {len(dailies)} dailies, {len(podcasts)} podcasts")
    print(f"  {len(recent)} notes in last {weeks} weeks, {len(recent_2w)} in last 2 weeks")

    return {
        "library": library,
        "dailies": dailies,
        "podcasts": podcasts,
        "all_notes": all_notes,
        "recent": recent,
        "recent_2w": recent_2w,
        "connections": connections if isinstance(connections, list) else connections.get("connections", []),
        "theses": theses if isinstance(theses, list) else theses.get("theses", []),
        "predictions": predictions if isinstance(predictions, list) else predictions.get("predictions", []),
        "cutoff": cutoff,
        "cutoff_8w": cutoff_8w,
        "weeks": weeks,
    }


# ---------------------------------------------------------------------------
# Shared: structural vs topic tags
# ---------------------------------------------------------------------------

_STRUCTURAL_TAGS = {"research", "podcast", "library", "daily", "research-note",
                    "synthesis", "article", "x", "reference", "report"}


def structural_tags(vault: dict) -> set[str]:
    """Tags that describe the note rather than its topic: note types, and
    podcast show names slugified from the `show:` field. Cached on the vault."""
    if "_structural_tags" in vault:
        return vault["_structural_tags"]
    tags = set(_STRUCTURAL_TAGS)
    for n in vault["podcasts"]:
        show = n["frontmatter"].get("show", "")
        if show:
            tags.add(re.sub(r"[^a-z0-9]+", "-", show.lower()).strip("-"))
            # tag may be a truncated slug ("no-priors" for "No Priors: Artificial…")
            tags.add(re.sub(r"[^a-z0-9]+", "-", show.split(":")[0].lower()).strip("-"))
    vault["_structural_tags"] = tags
    return tags


def note_voice(note: dict) -> str:
    """Independent voice behind a note: podcast show, else author, else the
    note itself. `source:` is a *type* (x/article/podcast) and would make three
    X posts by the same person look like three independent sources."""
    fm = note["frontmatter"]
    who = (fm.get("show") or fm.get("author") or "").strip()
    if not who:
        return note["name"]
    # Collapse variants: "swyx / Latent Space" == "swyx (Shawn Wang) / Latent Space"
    who = re.sub(r"\(.*?\)", "", who)
    who = re.split(r"\s*[/|:]\s*", who)[0]
    return who.strip().lower().lstrip("@")


def is_daily(note: dict) -> bool:
    """Path-separator-safe check (str(path) has backslashes on Windows, so
    '"Research/Dailies" in str(path)' never matched)."""
    return "Dailies" in note["path"].parts


def last_report_section(today: datetime, heading: str) -> str:
    """Body of `## <heading>…` from the most recent weekly-brain report before
    today, or '' if none. Used to give passes week-over-week continuity."""
    if not REPORTS_DIR.exists():
        return ""
    candidates = []
    for fp in REPORTS_DIR.glob("weekly-brain-*.md"):
        m = re.search(r"(\d{4}-\d{2}-\d{2})", fp.name)
        dt = parse_date(m.group(1)) if m else None
        if dt and dt.date() < today.date():
            candidates.append((dt, fp))
    if not candidates:
        return ""
    _, fp = max(candidates)
    try:
        text = fp.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    m = re.search(rf"^## {re.escape(heading)}[^\n]*\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    return m.group(1).strip() if m else ""


# ---------------------------------------------------------------------------
# Pass 1: Trend Momentum
# ---------------------------------------------------------------------------

_TREND_UBIQUITOUS = 0.12  # tags on more of the corpus than this are background, not trends
_TREND_MIN_NOTES = 3      # notes a tag needs in a half to count as rising or cooling


def pass_trend(vault: dict, api_key: str) -> str:
    """Topics rising and cooling as a share of what you save."""
    print("\n[Pass 1/8] Trend Momentum...")
    now = datetime.now()

    # Build tag frequency per week for the last 8 weeks
    # Exclude dailies: they all share the same 5 tags (agents, skills, models,
    # sdd, sdlc), drowning out the more specific Library/Podcast tags.
    trend_notes = vault["library"] + vault["podcasts"]

    # Skip structural tags so "research" and "raoul-pal-the-journey-man"
    # don't show up as rising topics.
    _skip = structural_tags(vault)

    def _is_topic_tag(tag: str) -> bool:
        return tag.lower() not in _skip

    # Tags already on a large share of the corpus (agents, workflow-design…)
    # rise and converge every week and tell you nothing new.
    corpus_tag_freq = Counter(t for n in trend_notes for t in n["tags"])
    ubiquitous = {t for t, c in corpus_tag_freq.items() if c / max(len(trend_notes), 1) > _TREND_UBIQUITOUS}

    # Two 4-week halves by save date. Ranking on raw count growth put the
    # biggest tag first every week (agents 37 -> 50 above tokenomics 1 -> 11)
    # and rose with total volume, so compare each tag's SHARE of the notes
    # saved in each half instead.
    late_start = now - timedelta(weeks=4)
    early = [n for n in trend_notes if n["date"] and vault["cutoff_8w"] <= n["date"] < late_start]
    late = [n for n in trend_notes if n["date"] and n["date"] >= late_start]
    if not early or not late:
        return "_Not enough data in the last 8 weeks to detect trends._\n"

    def _counts(notes: list[dict]) -> Counter:
        return Counter(t for n in notes for t in set(n["tags"])
                       if _is_topic_tag(t) and t not in ubiquitous)

    early_c, late_c = _counts(early), _counts(late)
    n_e, n_l = len(early), len(late)

    def _lift(tag: str) -> float:
        # +1 smoothing so a 0 -> 3 tag ranks below a 0 -> 11 one
        return ((late_c[tag] + 1) / (n_l + 1)) / ((early_c[tag] + 1) / (n_e + 1))

    rising = sorted(
        (t for t in late_c if late_c[t] >= _TREND_MIN_NOTES and _lift(t) >= 1.5),
        key=lambda t: (_lift(t), late_c[t]), reverse=True,
    )[:5]
    cooling = sorted(
        (t for t in early_c if early_c[t] >= _TREND_MIN_NOTES and _lift(t) <= 0.5),
        key=lambda t: (_lift(t), -early_c[t]),
    )[:3]

    def _change(tag: str) -> str:
        e, l = early_c[tag], late_c[tag]
        if e == 0:
            return "new"
        if l == 0:
            return "gone"
        return f"×{(l / n_l) / (e / n_e):.1f}"

    # "Convergent Discoveries" (tags with 3+ voices in 2 weeks) used to print
    # here as tag + names with no claim and no links, overlapping the rising
    # list, and its downstream use (Do This Week) was dropped too.

    # Format output
    lines = [
        f"_Share of saved Library and podcast notes carrying each tag: weeks 5–8 ago "
        f"({n_e} notes) vs the last 4 weeks ({n_l}). Tags on more than "
        f"{_TREND_UBIQUITOUS:.0%} of all notes are left out._\n"
    ]
    if rising:
        for tag in rising:
            newest = sorted((n for n in late if tag in n["tags"]), key=lambda n: n["date"], reverse=True)[:3]
            links = ", ".join(f"[[{n['name']}]]" for n in newest)
            lines.append(f"- **{tag}** — {_change(tag)} · {early_c[tag]} → {late_c[tag]} notes · {links}")
    else:
        lines.append("- _No rising topics in the last 4 weeks._")
    if cooling:
        lines.append("\n**Cooling:** " + " · ".join(
            f"{tag} ({_change(tag)}, {early_c[tag]} → {late_c[tag]})" for tag in cooling))

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Pass 2: Thesis Health Check
# ---------------------------------------------------------------------------

TRACKER_SCRIPT = Path(r"Z:\Projects\Eric-Cartman\.github\skills\obsidian-thesis-tracker\scripts\tracker.py")
THESIS_REFRESH_DAYS = 6       # re-cluster if theses.json is older than this
THESIS_FULL_DETAIL_MAX = 8    # theses shown with change, dates and best read; rest as one-liners


def refresh_theses_if_stale(vault: dict) -> None:
    """Run the thesis tracker if theses.json is older than THESIS_REFRESH_DAYS.

    The tracker is what turns connections.json into theses; without this the
    weekly brain only ever re-reads whatever was last written by hand.
    Fail-soft: any error leaves the existing theses in place.
    """
    if not TRACKER_SCRIPT.exists():
        return
    try:
        age_days = (datetime.now() - datetime.fromtimestamp(THESES_FILE.stat().st_mtime)).days \
            if THESES_FILE.exists() else 10**6
    except OSError:
        age_days = 10**6
    if age_days < THESIS_REFRESH_DAYS:
        return
    if _DRY_RUN:
        print(f"  theses.json is {age_days}d old — dry run, not refreshing it")
        return
    print(f"  theses.json is {age_days}d old — running thesis tracker...")
    try:
        r = subprocess.run(
            [sys.executable, str(TRACKER_SCRIPT)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=1800,
        )
        tail = "\n".join(r.stdout.strip().splitlines()[-3:])
        print(f"  tracker exit {r.returncode}: {tail}")
        if r.returncode == 0:
            fresh = load_json_safe(THESES_FILE)
            vault["theses"] = fresh if isinstance(fresh, list) else fresh.get("theses", [])
    except (subprocess.SubprocessError, OSError) as e:
        print(f"  WARNING: thesis tracker failed ({e}); using existing theses.json", file=sys.stderr)


SUMMARY_CACHE = Path(__file__).resolve().parent.parent / ".cache" / "thesis-summaries.json"
_CONTRA = ("contradict", "against", "challenge")


def _is_contra(rel: str) -> bool:
    return any(k in rel.lower() for k in _CONTRA)


def thesis_summaries(theses: list[dict], api_key: str) -> dict[str, str]:
    """One plain-English line per thesis. Statements run ~60 words, too long to
    scan, so ask once per statement and cache by its hash (gitignored .cache/).
    Falls back to the statement's opening words if the model call fails."""
    import hashlib
    cache = load_json_safe(SUMMARY_CACHE)
    cache = cache if isinstance(cache, dict) else {}
    out, todo = {}, []
    for t in theses:
        stmt = (t.get("statement") or "").strip()
        h = hashlib.sha1(stmt.encode("utf-8")).hexdigest()[:12]
        hit = cache.get(t["id"])
        if hit and hit.get("hash") == h:
            out[t["id"]] = hit["summary"]
        elif stmt:
            todo.append((t["id"], h, stmt))
    if todo:
        prompt = (
            "Summarize each research thesis below in one plain sentence of at most 18 words: "
            "the claim itself, no hedging, no 'this thesis argues'. Return only a JSON object "
            "mapping each id to its summary.\n\n"
            + "\n\n".join(f"{tid}: {stmt}" for tid, _, stmt in todo)
        )
        system = "You compress research theses into one-line claims."
        raw = claude_chat(system, prompt) or xai_chat(api_key, system, prompt, effort="low")
        try:
            got = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
        except (ValueError, AttributeError):
            got = {}
        for tid, h, stmt in todo:
            s = (got.get(tid) or "").strip()
            if s:
                cache[tid] = {"hash": h, "summary": s}
                out[tid] = s
            else:
                out[tid] = " ".join(stmt.split()[:18]) + "…"
        try:
            SUMMARY_CACHE.parent.mkdir(parents=True, exist_ok=True)
            SUMMARY_CACHE.write_text(json.dumps(cache, indent=2, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass
    return out


def pass_thesis(vault: dict, api_key: str) -> str:
    """Per thesis: what it claims, how its evidence is moving, key dates, and
    the one note to read."""
    print("\n[Pass 2/8] Thesis Health Check...")
    refresh_theses_if_stale(vault)
    theses = vault["theses"]
    connections = vault["connections"]

    if not theses:
        return "_No theses tracked yet (Research/theses.json not found or empty)._\n"

    now = datetime.now()
    week_ago, w4, w8 = now - timedelta(days=7), now - timedelta(weeks=4), now - timedelta(weeks=8)

    # A merged thesis's notes now live in another thesis's cluster, so its
    # evidence is counted there; list it once, under its host.
    merged: dict[str, list[str]] = {}
    for thesis in theses:
        if thesis.get("status") == "merged" and thesis.get("merged_into"):
            merged.setdefault(thesis["merged_into"], []).append(thesis.get("id", "?"))
    live = live_theses(theses)
    summaries = thesis_summaries(live, api_key)
    expl = {(c.get("source"), c.get("target")): c.get("explanation", "") for c in connections}

    rows = []
    for thesis in live:
        tid = thesis.get("id", "?")
        notes = set(thesis.get("notes", []))
        conns = thesis.get("connections", [])
        supporting = sum(1 for c in conns if not _is_contra(c.get("relationship", "")))
        contradicting = len(conns) - supporting
        # New challenges must come from the same edges as the total. Counting
        # any edge that touched the cluster gave "6 new" against 4 in all.
        contra_pairs = {frozenset((c.get("source"), c.get("target")))
                        for c in conns if _is_contra(c.get("relationship", ""))}

        # Evidence movement from the vault graph's detection dates.
        this_week = last4 = prev4 = 0
        latest = None
        new_by_pair: dict[frozenset, dict] = {}
        for c in connections:
            if c.get("source") not in notes and c.get("target") not in notes:
                continue
            dt = parse_date((c.get("detected_at") or c.get("date") or "")[:10])
            if not dt:
                continue
            if _is_contra(c.get("relationship", "")):
                pair = frozenset((c.get("source"), c.get("target")))
                if dt >= w4 and pair in contra_pairs:
                    new_by_pair[pair] = c
                continue
            latest = dt if latest is None or dt > latest else latest
            if dt >= week_ago:
                this_week += 1
            if dt >= w4:
                last4 += 1
            elif dt >= w8:
                prev4 += 1

        new_challenges = list(new_by_pair.values())

        if last4 == 0:
            trend = "Quiet"
        elif prev4 == 0 or last4 >= 1.5 * prev4:
            trend = "Gaining"
        elif last4 <= 0.5 * prev4:
            trend = "Slowing"
        else:
            trend = "Steady"
        contested = contradicting >= 2 and contradicting / max(len(conns), 1) >= 0.2
        icon = "❌" if contested else {"Gaining": "📈", "Steady": "✅", "Slowing": "📉", "Quiet": "💤"}[trend]
        if thesis.get("status") == "orphaned":
            icon, trend = "🪦", "Orphaned"

        # Best read: the thesis's own report if it has one, else the
        # best-connected non-daily note in its cluster.
        report_path = (thesis.get("report_path") or "").replace("\\", "/")
        if report_path:
            rel = report_path.split("Obsidian Vault/", 1)[-1]
            best = f"Report: [[{Path(rel).with_suffix('').as_posix()}]]"
        else:
            degree: Counter = Counter()
            for c in conns:
                for p in (c.get("source", ""), c.get("target", "")):
                    if p and "/Dailies/" not in p:
                        degree[p] += 1
            best = f"Best read: [[{Path(degree.most_common(1)[0][0]).name}]]" if degree else ""

        summary = summaries.get(tid) or (thesis.get("statement") or "")[:140]
        change = f"{trend}: +{this_week} links this week, +{last4} in 4 weeks ({prev4} the 4 before)"
        if new_challenges:
            c = max(new_challenges, key=lambda c: c.get("detected_at", ""))
            why = (expl.get((c.get("source"), c.get("target"))) or "").strip()
            why = (why[:117].rsplit(" ", 1)[0].rstrip(" ,;:") + "…") if len(why) > 120 else why
            change += (f"; {len(new_challenges)} new challenge{'s' if len(new_challenges) > 1 else ''}: "
                       f"[[{Path(c['source']).name}]] ⟂ [[{Path(c['target']).name}]]"
                       + (f" — {why}" if why else ""))
        dates = [f"Tracked since {thesis.get('first_detected', '?')}"]
        if latest:
            dates.append(f"last evidence {latest:%Y-%m-%d} ({(now - latest).days}d ago)")
        if thesis.get("statement_changed"):
            dates.append(f"claim rewritten {thesis['statement_changed']}")
        dates.append(f"{supporting} supporting / {contradicting} challenging")

        detail = [f"- {icon} **{tid}** — {summary}", f"  {change}", "  " + " · ".join(dates)]
        if best:
            detail.append(f"  {best}")
        if merged.get(tid):
            detail.append(f"  Absorbed: {', '.join(sorted(merged[tid]))}")
        quiet_since = f" since {latest:%m-%d}" if latest else ""
        one_liner = f"- {icon} **{tid}** — {summary} · {trend.lower()}{quiet_since if trend == 'Quiet' else ''}"
        rows.append((last4, this_week, detail, one_liner))

    # Where the evidence is moving now comes first.
    rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
    full, rest = rows[:THESIS_FULL_DETAIL_MAX], rows[THESIS_FULL_DETAIL_MAX:]
    lines = [f"**{len(live)} theses** · most active first · "
             "📈 gaining · ✅ steady · 📉 slowing · 💤 quiet · ❌ contested · 🪦 orphaned\n"]
    for *_, detail, _ in full:
        lines.extend(detail)
    if rest:
        lines.append("\n**Also tracked:**")
        lines.extend(r[3] for r in rest)
    if merged:
        pairs = " · ".join(f"{', '.join(sorted(ids))} → {host}" for host, ids in sorted(merged.items()))
        lines.append(f"\n**Merged** (cluster absorbed by another thesis): {pairs}")

    stale = [t for t in theses if t.get("last_updated") and
             (parse_date(t["last_updated"]) or now) < now - timedelta(weeks=4)]
    if stale and len(stale) == len(theses):
        lines.append(
            f"\n_⚠️ theses.json last updated {max(t['last_updated'] for t in stale)} — "
            f"run `obsidian-thesis-tracker` to refresh clusters._"
        )

    return "\n".join(lines) + "\n"



# ---------------------------------------------------------------------------
# Pass 3: Blindspot Detection
# ---------------------------------------------------------------------------
#
# Goal (from SKILL.md): "missing subtopics, high consumption-to-synthesis
# ratios" — i.e. what do you keep *reading about* that your Library has no
# considered view on?  Word-count heuristics can't tell a topic from a phrase
# (and "open source 60x, 0 notes" is false when 26 notes are tagged
# open-weight-models), so this pass hands the model the actual evidence:
# recent reading vs Library coverage vs theses, and asks for judgement.

_BLINDSPOT_WEEKS = 3
_URL_RE = re.compile(r"https?://\S+")
_WIKILINK_RE = re.compile(r"\[\[[^\]]*\]\]")


def _daily_reading_items(note: dict, max_items: int = 14) -> list[str]:
    """Pull the headline-level items out of a daily research note: the POW
    paragraph, must-follow tweets, prominent-voice posts, news titles."""
    body = note["body"]
    pow_idx = body.find("## Today's POW")
    if pow_idx > 0:
        body = body[pow_idx:]
    items: list[str] = []

    # POW summary paragraph
    m = re.search(r"## Today's POW\s*\n+(.+?)(?:\n\s*\n|\n##)", body, re.DOTALL)
    if m:
        items.append("POW: " + m.group(1).strip().replace("\n", " ")[:400])

    pending_handle: str | None = None  # newer format: header line, text on next line
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith(("#", ">", "|---", "| Author")):
            pending_handle = None
            continue
        # newer format (Sep 2026+): "- **@handle** · 64127❤ · [open](url)" then
        # an indented line with the post text
        m = re.match(r"^-\s*\*\*(@\w+)\*\*", s)
        if m:
            pending_handle = m.group(1)
            continue
        if pending_handle and not s.startswith(("-", "|", "1", "2", "3", "4", "5", "6", "7", "8", "9")):
            txt = _URL_RE.sub("", s).strip()
            if len(txt) > 15:
                items.append(f"{pending_handle}: {txt[:160]}")
            pending_handle = None
            continue
        pending_handle = None
        # older format: "- @handle (date): text [123❤️](url)"
        m = re.match(r"^-\s*(@\w+)\s*\([\d-]+\):\s*(.+?)\s*\[\d+", s)
        if m:
            items.append(f"{m.group(1)}: {m.group(2)[:160]}")
            continue
        # prominent-voices table rows: "| @handle | text | 123❤️ | [→](url) |"
        if s.startswith("|"):
            cells = [c.strip() for c in s.strip("|").split("|")]
            if len(cells) >= 2 and cells[0].startswith("@"):
                txt = _URL_RE.sub("", cells[1]).strip()
                if len(txt) > 15:
                    items.append(f"{cells[0]}: {txt[:160]}")
            continue
        # news items: "1. [Title - domain](url) — domain, date"
        m = re.match(r"^\d+\.\s*\[(.+?)\]\(", s)
        if m:
            items.append("news: " + m.group(1)[:160])
            continue
        # deep dives / other bullets with a link
        m = re.match(r"^-\s*(?:\[[ x]\]\s*)?\[(.+?)\]\(", s)
        if m:
            items.append("item: " + m.group(1)[:160])
        if len(items) >= max_items:
            break
    return items[:max_items]


_BLINDSPOT_HISTORY_REPORTS = 6
_NOTE_TO_WRITE_RE = re.compile(
    r"\*\*Note to write:\*\*\s*(?:`([^`]+)`|\*\"([^\"]+)\"\*|\*([^*]+)\*|\"([^\"]+)\")")


def _past_blindspots(today: datetime) -> list[dict]:
    """Blindspots from recent reports, oldest first, with whether the suggested
    note has since been written. Without this the pass re-found the same gap
    every week under a new name: agent identity/containment ran 09-27 to 11-01
    as six differently-named notes, none written."""
    reports = []
    for fp in REPORTS_DIR.glob("weekly-brain-*.md"):
        m = re.search(r"(\d{4}-\d{2}-\d{2})", fp.name)
        dt = parse_date(m.group(1)) if m else None
        if dt and dt.date() < today.date():
            reports.append((dt, fp))
    past = []
    for dt, fp in sorted(reports)[-_BLINDSPOT_HISTORY_REPORTS:]:
        text = fp.read_text(encoding="utf-8", errors="replace")
        sec = re.search(r"^## Blindspots[^\n]*\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
        if not sec:
            continue
        for block in re.split(r"^### ", sec.group(1), flags=re.MULTILINE)[1:]:
            topic = block.splitlines()[0].strip()
            m = _NOTE_TO_WRITE_RE.search(block)
            note = next((g for g in m.groups() if g), "").strip() if m else ""
            written = _note_exists_since(note, f"{dt:%Y-%m-%d}") if note else None
            past.append({"date": f"{dt:%Y-%m-%d}", "topic": topic, "note": note, "written": written})
    return past


def pass_blindspot(vault: dict, api_key: str) -> str:
    """What you keep reading that the Library has no considered view on."""
    print("\n[Pass 3/8] Blindspot Detection...")
    past = _past_blindspots(datetime.now())
    past_lines = [
        f"- {p['date']}: {p['topic']} -> note `{p['note'] or '?'}` — "
        + (f"WRITTEN ({p['written']})" if p["written"] else "not written")
        for p in past
    ]
    library = vault["library"]
    dailies = vault["dailies"]
    podcasts = vault["podcasts"]
    theses = vault.get("theses", [])
    cutoff = datetime.now() - timedelta(weeks=_BLINDSPOT_WEEKS)

    # ---- 1. What you've been reading -------------------------------------
    recent_dailies = sorted(
        [n for n in dailies if n["date"] and n["date"] >= cutoff],
        key=lambda n: n["date"],
    )
    reading_lines: list[str] = []
    for n in recent_dailies:
        items = _daily_reading_items(n)
        if items:
            reading_lines.append(f"[{n['date']:%Y-%m-%d}]")
            reading_lines.extend(f"  - {it}" for it in items)
    recent_pods = [n for n in podcasts if n["date"] and n["date"] >= cutoff]
    if recent_pods:
        reading_lines.append("[podcasts]")
        reading_lines.extend(
            f"  - {n['frontmatter'].get('show', '')}: {n['name'][:120]}" for n in recent_pods[:20]
        )
    if not reading_lines:
        return f"_No daily notes in the last {_BLINDSPOT_WEEKS} weeks to compare against the Library._\n"

    # ---- 2. What the Library covers --------------------------------------
    by_folder: dict[str, list[str]] = defaultdict(list)
    for n in library:
        try:
            folder = n["path"].relative_to(LIBRARY_DIR).parts[0] if n["path"].parent != LIBRARY_DIR else "(root)"
        except ValueError:
            folder = "(root)"
        by_folder[folder].append(n["name"])
    coverage_lines: list[str] = []
    for folder in sorted(by_folder):
        names = sorted(by_folder[folder])
        coverage_lines.append(f"{folder} ({len(names)} notes): " + "; ".join(names[:60]))
    tag_freq = Counter(t for n in library for t in n["tags"])
    tag_line = ", ".join(f"{t} ({c})" for t, c in tag_freq.most_common(45))

    # ---- 3. Theses --------------------------------------------------------
    # Merged theses are left out: gaps kept citing ids that no longer exist.
    thesis_lines = [f"- {t.get('id')}: {t.get('statement', '')}"
                    for t in live_theses(theses) if t.get("statement")]

    # ---- 4. Stat hint: recurring phrases in dailies (evidence, not output) --
    phrase_counts: Counter = Counter()
    for n in recent_dailies:
        text = " ".join(_daily_reading_items(n, max_items=40))
        text = _WIKILINK_RE.sub(" ", _URL_RE.sub(" ", text))
        words = re.findall(r"[a-zA-Z][a-zA-Z0-9.-]{3,}", text.lower())
        for i in range(len(words) - 1):
            phrase_counts[f"{words[i]} {words[i+1]}"] += 1
    phrase_hint = ", ".join(f"{p} ({c})" for p, c in phrase_counts.most_common(30) if c >= 3)

    prompt = (
        f"You are auditing a personal research vault for BLINDSPOTS: subjects the owner keeps "
        f"reading about (last {_BLINDSPOT_WEEKS} weeks of daily research digests and podcasts) "
        f"that the Library has no considered, synthesised view on.\n\n"
        "A blindspot is NOT:\n"
        "- a subject already covered by Library notes or tags below (check titles AND tags before claiming a gap);\n"
        "- a one-off news item; it must recur across several days or sources;\n"
        "- a pipeline artefact, a person's handle, or a generic phrase.\n\n"
        "Return at most 3 blindspots, ordered by how much reading attention they get.\n\n"
        "PAST BLINDSPOTS are listed below with whether their note was written. If a gap you find "
        "is the same subject as a past unwritten one, it is NOT new: reuse the MOST RECENT past "
        "note name for that subject exactly (other sections track it by that name), put "
        "`Open since <the subject's first date>` after the heading, and replace the Signal line "
        "with one line on what's new since then. Never rename an open gap or split it into a "
        "variant. If it has been open 4+ weeks, make the Note line its smallest first step "
        "(one table, one section). Do not re-raise a gap whose note was WRITTEN unless the new "
        "reading goes beyond it.\n\n"
        "For each blindspot use exactly this shape, one line each, at most 70 words per blindspot:\n\n"
        "### <short topic name>\n"
        "- **Signal:** what keeps coming up, citing 2-3 dated items from the reading list.\n"
        "- **Gap:** the closest Library notes/tags and what they miss (or 'none').\n"
        "- **Note to write:** `note-name` — one-line scope.\n\n"
        "Then one final line: **Not blindspots:** 2-4 hot topics already covered, each with its "
        "covering note in [[wikilink]] form, comma-separated, no explanations.\n\n"
        "Prefer gaps that sit next to the tracked theses (a thesis with a hole in its evidence is more valuable "
        "than an unrelated curiosity). Be concrete and terse; no preamble.\n\n"
        "=== PAST BLINDSPOTS (oldest first) ===\n" + ("\n".join(past_lines) or "(none)") + "\n\n"
        "=== READING (recent) ===\n" + "\n".join(reading_lines) + "\n\n"
        "=== RECURRING PHRASES IN READING (counts; treat as hints, not truth) ===\n" + phrase_hint + "\n\n"
        "=== LIBRARY COVERAGE: folders and note titles ===\n" + "\n".join(coverage_lines) + "\n\n"
        "=== LIBRARY TAGS (count) ===\n" + tag_line + "\n\n"
        "=== TRACKED THESES ===\n" + ("\n".join(thesis_lines) if thesis_lines else "(none)") + "\n"
    )

    system = "You are a research librarian who is ruthless about distinguishing 'read about' from 'understood'."
    result = claude_chat(system, prompt)
    if result is None:
        result = xai_chat(api_key, system, prompt, effort="high")
    else:
        print("  [claude] Used for blindspot synthesis")
    # Zeitgeist reads these so it doesn't make the same subject its essay.
    vault["_blindspot_topics"] = re.findall(r"^###\s+(.+)$", result or "", re.MULTILINE)
    return (result or "_Blindspot synthesis failed._").strip() + "\n"


# ---------------------------------------------------------------------------
# Pass 4: Cross-Domain Bridges
# ---------------------------------------------------------------------------
#
# Source: the `bridges` edges the connection detector already writes to
# connections.json (note-level, with confidence + explanation + detected_at).
# Only edges detected since the last weekly report count, so each week's
# bridges are new. The old tag-co-occurrence heuristic was structurally
# "agents x <rare tag>" because `agents` is on ~345 notes; it's gone.

_BRIDGE_MAX = 3


def _last_report_date(today: datetime) -> datetime | None:
    """Date of the most recent weekly-brain report before today, if any."""
    if not REPORTS_DIR.exists():
        return None
    dates = []
    for fp in REPORTS_DIR.glob("weekly-brain-*.md"):
        m = re.search(r"(\d{4}-\d{2}-\d{2})", fp.name)
        if m:
            dt = parse_date(m.group(1))
            if dt and dt.date() < today.date():
                dates.append(dt)
    return max(dates) if dates else None


def _note_index(vault: dict) -> dict[str, dict]:
    """Map vault-relative slug (as used in connections.json) -> note."""
    idx: dict[str, dict] = {}
    for n in vault["all_notes"]:
        try:
            rel = n["path"].relative_to(VAULT_PATH).with_suffix("").as_posix()
        except ValueError:
            continue
        idx[rel] = n
        idx[n["name"]] = n  # fallback: bare name
    return idx


def _note_excerpt(note: dict | None, slug: str, chars: int = 800) -> str:
    if not note:
        return f"(note not found: {slug})"
    body = note["body"]
    # skip a leading H1 and blank lines
    body = re.sub(r"^\s*#\s.*\n", "", body, count=1)
    body = re.sub(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]", r"\1", body)  # unwrap wikilinks
    body = re.sub(r"https?://\S+", "", body)
    text = " ".join(body.split())[:chars]
    tags = ", ".join(note["tags"][:6])
    return f"[{tags}] {text}"


def pass_bridge(vault: dict, api_key: str) -> str:
    """New cross-domain bridges since the last report, from connections.json."""
    print("\n[Pass 4/8] Cross-Domain Bridges...")
    now = datetime.now()
    conns = vault["connections"]
    bridges = [c for c in conns if c.get("relationship") == "bridges"]
    if not bridges:
        return "_No bridge connections in connections.json yet (run obsidian-connection-detector)._\n"

    def _detected(c: dict) -> datetime | None:
        s = (c.get("detected_at") or c.get("date") or "")[:10]
        return parse_date(s) if s else None

    since = _last_report_date(now)
    window_label = f"since last report ({since:%Y-%m-%d})" if since else "last 2 weeks"
    if not since:
        since = now - timedelta(weeks=2)
    # Only new bridges. Backfilling from the last 4 weeks when fewer than 2
    # were new re-showed last week's bridges under a "new" header.
    new = [b for b in bridges if (d := _detected(b)) and d >= since]

    if not new:
        return f"_No new bridges detected {window_label}._\n"

    # A merged thesis counts as the one that absorbed it.
    theses = vault.get("theses", [])
    parents = thesis_parents(theses)
    thesis_of: dict[str, set[str]] = defaultdict(set)
    for t in theses:
        for slug in t.get("notes", []):
            thesis_of[slug].add(parents[t.get("id", "")])

    # Two notes already in one thesis aren't a cross-domain bridge. A note
    # with no thesis can still bridge to anything.
    cross = [b for b in new
             if not (thesis_of.get(b.get("source", ""), set()) & thesis_of.get(b.get("target", ""), set()))]
    same = len(new) - len(cross)
    if not cross:
        return f"_No new cross-cluster bridges {window_label} ({same} new, all within one thesis)._\n"

    # Highest confidence first; hand the model a few extra to choose from.
    cross.sort(key=lambda b: -float(b.get("confidence", 0)))
    shortlist = cross[: _BRIDGE_MAX * 2]

    idx = _note_index(vault)

    blocks = []
    for i, b in enumerate(shortlist, 1):
        s, t = b.get("source", ""), b.get("target", "")
        ns, nt = idx.get(s), idx.get(t)
        ts, tt = (", ".join(sorted(thesis_of.get(x, ()))) or "-" for x in (s, t))
        blocks.append(
            f"--- Bridge {i} (confidence {b.get('confidence')}, detected {(_detected(b) or now):%Y-%m-%d}) ---\n"
            f"A: {Path(s).name}  [thesis: {ts}]\n   {_note_excerpt(ns, s)}\n"
            f"B: {Path(t).name}  [thesis: {tt}]\n   {_note_excerpt(nt, t)}\n"
            f"Detector's explanation: {b.get('explanation', '').strip()}\n"
        )
    thesis_lines = [f"- {t.get('id')}: {t.get('statement', '')[:220]}"
                    for t in live_theses(theses) if t.get("statement")]

    prompt = (
        f"Below are cross-domain BRIDGES newly detected in a personal research vault: pairs of notes from "
        f"different domains that a connection detector judged to be linked. You have each note's opening "
        f"text and the detector's reasoning.\n\n"
        f"Pick the {_BRIDGE_MAX} most insightful (drop any that are coincidental or where the link is "
        f"trivial). For each, use exactly this shape:\n\n"
        "### <A short name> ⟷ <B short name>\n"
        "- **What each says:** one sentence per note, from the text given — not a guess.\n"
        "- **The bridge:** what follows from putting them together that neither says alone.\n"
        "- **Thesis link:** which tracked thesis this strengthens, challenges, or connects (name the id), "
        "or 'none'. A bridge between two thesis clusters is the most valuable kind — say so if it is.\n"
        "- **Do:** one concrete action — a note to write (give a title), a question to test, or a source to read.\n\n"
        "Use [[wikilinks]] with the exact note names given for A and B. Be terse; no preamble, no honourable mentions. "
        "Never comment on the list itself: its size, quality, confidence scores or what you dropped.\n\n"
        "=== TRACKED THESES ===\n" + ("\n".join(thesis_lines) if thesis_lines else "(none)") + "\n\n"
        "=== BRIDGES ===\n" + "\n".join(blocks)
    )

    system = "You are a research analyst who only asserts what the provided text supports."
    result = claude_chat(system, prompt)
    if result is None:
        result = xai_chat(api_key, system, prompt, effort="high")
    else:
        print("  [claude] Used for bridge synthesis")

    shown = len(re.findall(r"^### ", result or "", re.MULTILINE))
    header = (f"_{len(new)} new bridge{'s' if len(new) != 1 else ''} detected {window_label}"
              + (f"; {same} within one thesis left out" if same else "")
              + (f"; top {shown} shown" if 0 < shown < len(cross) else "") + "._\n\n")
    return header + (result or "_Bridge synthesis failed._").strip() + "\n"


# ---------------------------------------------------------------------------
# Pass 5: Zeitgeist Snapshot
# ---------------------------------------------------------------------------

def pass_zeitgeist(vault: dict, api_key: str) -> str:
    """Synthesize the current mood and direction of the vault's sources."""
    print("\n[Pass 5/8] Zeitgeist Snapshot...")
    now = datetime.now()
    four_weeks_ago = now - timedelta(weeks=4)
    # Newest first, so the cap keeps the most recent material rather than
    # whatever happened to come first in directory order.
    recent_2w = sorted(vault["recent_2w"], key=lambda n: n["date"], reverse=True)

    if not recent_2w:
        return "_No notes from the last 2 weeks to generate a zeitgeist._\n"

    # Collect summaries from recent notes. Dailies go through the same
    # headline extractor Blindspots uses (POW + prominent voices + news) —
    # a 300-char slice from the POW heading threw away the strongest signal.
    note_summaries = []
    for note in recent_2w[:80]:  # Cap to avoid token overflow
        tags_str = ", ".join(t for t in note["tags"][:5]) if note["tags"] else "untagged"
        if "Dailies" in note["path"].parts:
            items = _daily_reading_items(note, max_items=8)
            if not items:
                continue
            note_summaries.append(f"- DAILY [[{note['name']}]]:\n" + "\n".join(f"    {it}" for it in items))
        else:
            body = re.sub(r"^\s*#\s.*\n", "", note["body"], count=1)
            body = re.sub(r"https?://\S+", "", body)
            snippet = " ".join(body.split())[:500]
            source = note["frontmatter"].get("show") or note["source"] or note["name"]
            note_summaries.append(f"- [[{note['name']}]] [{tags_str}] ({source}, {note_when(note)}): {snippet}")

    # Six essays in a row (09-27 to 11-01) were on agents at the door:
    # identity, gates, attestation, surface. Show the recent central claims and
    # what the other sections already cover, so the essay picks its subject
    # instead of inheriting it.
    past_claims = []
    for fp in sorted(REPORTS_DIR.glob("weekly-brain-*.md"))[-4:]:
        m = re.search(r"(\d{4}-\d{2}-\d{2})", fp.name)
        if not m or m.group(1) >= f"{now:%Y-%m-%d}":
            continue
        text = fp.read_text(encoding="utf-8", errors="replace")
        sec = re.search(r"^## Zeitgeist[^\n]*\n+\s*\*\*(.+?)\*\*", text, re.MULTILINE | re.DOTALL)
        if sec:
            past_claims.append(f"- {m.group(1)}: {' '.join(sec.group(1).split())}")
    elsewhere = list(vault.get("_blindspot_topics", []))
    ledger = load_json_safe(ONE_THING_FILE)
    if isinstance(ledger, list) and ledger and ledger[-1].get("status") == "open":
        elsewhere.append(f"{ledger[-1]['note']} (The One Thing)")

    # Topics that were hot 4-6 weeks ago and have gone quiet. Structural/show
    # tags excluded; "now <= 1" rather than "now == 0" because 6 -> 1 is the
    # interesting case and exactly-zero is brittle.
    skip = structural_tags(vault)
    old_window = [
        n for n in vault["all_notes"]
        if n["date"] and four_weeks_ago - timedelta(weeks=2) <= n["date"] < four_weeks_ago
    ]
    old_tags = Counter(t for n in old_window for t in n["tags"] if t.lower() not in skip)
    recent_tags = Counter(t for n in recent_2w for t in n["tags"] if t.lower() not in skip)
    faded = [
        f"{tag} ({count} → {recent_tags.get(tag, 0)})"
        for tag, count in old_tags.most_common(30)
        if count >= 3 and recent_tags.get(tag, 0) <= 1
    ]

    # Last week's read, for continuity
    previous = last_report_section(now, "Zeitgeist")
    prev_block = (
        "=== YOUR ESSAY FROM LAST WEEK (for reference only; you are not continuing it) ===\n"
        + previous + "\n\n"
        if previous else ""
    )
    rotation_block = (
        ("=== YOUR RECENT CENTRAL CLAIMS (oldest first) ===\n" + "\n".join(past_claims) + "\n\n"
         if past_claims else "")
        + ("=== ALREADY COVERED THIS WEEK BY OTHER SECTIONS ===\n"
           + "\n".join(f"- {t}" for t in elsewhere) + "\n\n" if elsewhere else "")
    )
    faded_block = (
        f"Topics that were active 4-6 weeks ago and have gone quiet (tag, then → now): {', '.join(faded[:6])}. "
        "Use this only if it tells you something about the main argument; otherwise ignore it.\n\n"
        if faded else ""
    )

    prompt = (
        "You are writing the weekly Zeitgeist essay for a researcher's private vault. The reader has "
        "already seen the raw material below — they do not need it summarised back to them. What they "
        "want is thinking: what does this fortnight actually mean, and what should they believe "
        "differently because of it?\n\n"
        "Choosing the subject:\n"
        "- Look at YOUR RECENT CENTRAL CLAIMS. If they share a subject, pick a different one this "
        "week, unless that subject clearly dominates the raw material more than anything else; if "
        "you stay, say in the opening paragraph why it still beats the alternatives.\n"
        "- Do not make anything under ALREADY COVERED THIS WEEK your central idea. The reader gets "
        "those elsewhere in the same digest.\n"
        "- The vault spans AI, agents, crypto, macro, markets and compute economics. The best subject "
        "is the one the fortnight's material most changes the reader's mind about.\n\n"
        f"Write an ESSAY of 350-{_ZEITGEIST_MAX_WORDS} words:\n"
        "- Open with one bold sentence stating the fortnight's central idea — a claim, not a topic.\n"
        "- Then 2-3 paragraphs of continuous argument developing ONE idea. Choose the "
        "questions the week genuinely forces, and reason about them: what follows if this is true, what "
        "would have to be true for it to be wrong, where the second-order effects land, what it changes "
        "about how the reader should act or think. Depth over coverage.\n"
        "- Close with one open question worth sitting with for the coming week.\n\n"
        "Rules of the form:\n"
        "- This is not an audit. Do NOT inventory the week, enumerate items, or walk through sources. "
        "If a paragraph reads as 'X said A, then Y said B, then Z reported C', it is wrong — rewrite it "
        "as an argument.\n"
        "- Attribute sparingly. Name a person only when their specific claim carries the argument; "
        "aim for no more than 5 attributions in the whole essay, and never inline dates.\n"
        "- Link the 3-5 notes the argument actually rests on, as the [[wikilinks]] given in the raw "
        "material, inline where the claim is made. Every factual claim you build on should be "
        "traceable to one of them. Do not invent links.\n"
        "- No bullet points, no per-paragraph headers or bold lead-ins after the opening sentence, no "
        "'what everyone is talking about' / 'the mood is' scaffolding.\n"
        "- Leave out whatever doesn't serve the central idea, however interesting. Anything you drop is "
        "still in the vault.\n"
        "- If the argument implies a forecast, state it once, plainly, with a checkable outcome and a "
        "date (\"by mid-2027, ...\"). The digest scores its own calls like anyone else's.\n"
        + ("- If you stay on last week's subject, say in one sentence where this week changes your "
           "position. If you move on, don't mention last week at all.\n" if previous else "")
        + "\n" + faded_block
        + rotation_block
        + prev_block
        + f"=== RAW MATERIAL: recent notes ({len(note_summaries)}) ===\n"
        + "\n".join(note_summaries)
    )

    system = ("You are an essayist and analyst. You think in arguments, not lists. You would rather say "
              "one thing that changes the reader's mind than ten things they already know.")
    result = claude_chat(system, prompt)
    if result is None:
        result = xai_chat(api_key, system, prompt, effort="high")
    else:
        print("  [claude] Used for zeitgeist synthesis")
    if result:
        result = fit_words(result, _ZEITGEIST_MAX_WORDS, "essay", truncate=False)
        result = unlink_broken(result, vault)
    vault["_zeitgeist_text"] = result or ""  # pass_predict scores the essay's own forecasts
    return (result or "_Zeitgeist synthesis failed._").strip() + "\n"


# ---------------------------------------------------------------------------
# Pass 6: Prediction Extraction + Resolution
# ---------------------------------------------------------------------------
#
# predictions.json entries:
#   id, prediction, who, timeframe (as stated), due (ISO date or null),
#   category, source_note, extracted_date, status
#   (open | resolved-true | resolved-false | unverifiable | expired),
#   resolved_date, resolution_note, corroborations (int)
#
# Extraction only scans notes newer than the last extraction, and the model
# is shown the open list so it skips duplicates (and marks corroborations
# instead). Resolution judges anything due within 2 weeks, or overdue,
# against the recent reading. Overdue-with-no-signal expires after 90 days.

_PREDICT_RESOLVE_HORIZON_DAYS = 14
_PREDICT_EXPIRE_DAYS = 90
_PREDICT_MAX_NOTES = 60


def _parse_json_block(raw: str | None):
    """Pull the first JSON array/object out of a model response."""
    if not raw:
        return None
    m = re.search(r"```(?:json)?\s*(.*?)```", raw, re.DOTALL)
    text = m.group(1) if m else raw
    m = re.search(r"[\[{].*[\]}]", text, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group())
    except json.JSONDecodeError:
        return None


def _next_pred_id(preds: list[dict]) -> str:
    n = 0
    for p in preds:
        m = re.match(r"p-(\d+)$", str(p.get("id", "")))
        if m:
            n = max(n, int(m.group(1)))
    return f"p-{n + 1:03d}"


def _normalize_predictions(preds: list[dict]) -> bool:
    """Give legacy entries ids/status. Returns True if anything changed."""
    changed = False
    for p in preds:
        if not p.get("id"):
            p["id"] = _next_pred_id(preds)
            changed = True
        if not p.get("status"):
            p["status"] = "open"
            changed = True
        p.setdefault("due", None)
        p.setdefault("corroborations", 0)
    return changed


def _reading_lines(vault: dict, since: datetime, max_notes: int) -> list[str]:
    """Compact, newest-first view of notes dated after `since`."""
    notes = sorted(
        [n for n in vault["all_notes"] if n["date"] and n["date"] > since],
        key=lambda n: n["date"], reverse=True,
    )[:max_notes]
    out = []
    for n in notes:
        if is_daily(n):
            items = _daily_reading_items(n, max_items=12)
            if items:
                out.append(f"[[{n['name']}]] ({n['date']:%Y-%m-%d}, daily):\n" + "\n".join(f"    {it}" for it in items))
        else:
            body = re.sub(r"^\s*#\s.*\n", "", n["body"], count=1)
            body = re.sub(r"https?://\S+", "", body)
            excerpt = " ".join(body.split())[:600]
            out.append(f"[[{n['name']}]] ({note_when(n)}, {note_voice(n)}): {excerpt}")
    return out


def _resolution_reading(vault: dict, candidates: list[dict], now: datetime,
                        per_candidate: int = 8, recent: int = 30) -> list[str]:
    """Notes from [due-10d, due+14d] for each candidate, plus the newest notes
    from the last 2 weeks. Deduplicated, oldest first so the model reads
    chronologically."""
    picked: dict[str, dict] = {}
    dated = [n for n in vault["all_notes"] if n["date"]]
    for p in candidates:
        due = parse_date(p.get("due") or "")
        if not due:
            continue
        lo, hi = due - timedelta(days=10), due + timedelta(days=14)
        # nearest to the due date first, so the cap keeps the notes most likely to hold the outcome
        window = sorted((n for n in dated if lo <= n["date"] <= hi), key=lambda n: abs(n["date"] - due))
        for n in window[:per_candidate]:
            picked[n["name"]] = n
    for n in sorted((n for n in dated if n["date"] >= now - timedelta(weeks=2)),
                    key=lambda n: n["date"], reverse=True)[:recent]:
        picked[n["name"]] = n
    fake = {"all_notes": list(picked.values())}
    return _reading_lines(fake, datetime.min, len(picked))[::-1]


def _forecaster_reading(api_key: str, since: datetime, now: datetime) -> tuple[list[str], dict[str, str]]:
    """Posts by TRACKED_FORECASTERS since the last extraction, as reading
    entries. Returns (lines, {entry key: post URL}). Fail-soft: on any error
    the pass carries on with vault notes alone."""
    handles = [h.lstrip("@") for h in TRACKED_FORECASTERS]
    if not handles:
        return [], {}
    lines: list[str] = []
    urls: dict[str, str] = {}
    try:
        if str(DAILY_RESEARCH_SCRIPTS) not in sys.path:
            sys.path.insert(0, str(DAILY_RESEARCH_SCRIPTS))
        from vendor.last30days import xai_x
        for i in range(0, len(handles), 10):  # allowed_x_handles caps at 10
            chunk = handles[i:i + 10]
            raw = xai_x.search_x_must_follow_batch(
                api_key, FORECASTER_X_MODEL, chunk,
                f"{since:%Y-%m-%d}", f"{now:%Y-%m-%d}", depth="quick",
            )
            usage = raw.get("usage") or {}
            ticks = usage.get("cost_in_usd_ticks")
            RUN_COST.record(
                "xai", FORECASTER_X_MODEL,
                (ticks / 10_000_000_000) if ticks else None,
                usage.get("input_tokens") or usage.get("prompt_tokens") or 0,
                usage.get("output_tokens") or usage.get("completion_tokens") or 0,
            )
            allowed = {h.lower() for h in chunk}
            for it in xai_x.parse_x_response(raw):
                handle = str(it.get("author_handle", "")).lstrip("@")
                url = str(it.get("url", ""))
                m = re.search(r"/status/(\d+)", url)
                text = " ".join(str(it.get("text", "")).split())
                if handle.lower() not in allowed or not m or not text:
                    continue
                key = f"x-{handle}-{m.group(1)}"
                if key in urls:
                    continue
                urls[key] = url
                lines.append(f"[[{key}]] ({it.get('date') or '?'}, X post by @{handle}): {text[:1200]}")
        print(f"  tracked forecasters: {len(lines)} posts from "
              + ", ".join("@" + h for h in handles) + f" since {since:%Y-%m-%d}")
    except Exception as e:
        print(f"  WARNING: tracked-forecaster fetch failed ({e}); extracting from vault notes only",
              file=sys.stderr)
    return lines, urls


def _extract_predictions(api_key: str, reading: list[str], open_preds: list[dict], today: str) -> tuple[list[dict], dict[str, int]]:
    """One model call. Returns (new predictions, {existing_id: corroboration_count})."""
    open_list = "\n".join(f"- {p['id']}: {p['prediction'][:160]} ({p.get('who','?')})" for p in open_preds[:60])
    prompt = (
        "Scan these research notes for explicit PREDICTIONS: claims about what will happen, with an "
        "implicit or explicit timeframe ('will', 'by 2027', 'within months', 'I expect', 'is going to').\n\n"
        "Return ONLY a JSON object of the form:\n"
        '{"new": [ {"prediction": "...", "who": "...", "timeframe": "<as stated>", '
        f'"due": "<YYYY-MM-DD best-estimate resolution date, or null if truly open-ended; today is {today}>", '
        '"category": "<model-release|capability|market|policy|company|other>", '
        '"source_note": "<exact note name from the [[...]] given>"} ],\n'
        ' "corroborations": [ {"id": "<existing id>", "by": "<who>"} ] }\n\n'
        "Rules:\n"
        "- Skip anything that duplicates an ALREADY-OPEN prediction below (same claim, any wording). If a "
        "different person makes the same claim, list it under corroborations instead of new.\n"
        "- Keep a claim ONLY if all three hold: (1) a named source: a person or organisation, not "
        "'developers', 'a host citing rumors' or 'the note'; (2) a checkable outcome someone could later "
        "call true or false: a release, a number, an event, a decision; (3) a due date.\n"
        "- Skip vague aspiration ('X will enable a new generation of ...'), directional claims with no "
        "threshold ('the harness will shrink'), and anything already true when said.\n"
        "- 'due' is the date by which the claim can be judged. Infer it from the timeframe: a release "
        "'in 3-4 weeks' from a post dated 08-13 is due ~09-10; 'next year' is that year's 12-31; 'soon' "
        "is +90 days; 'by the end of the decade' is 2029-12-31. If no date can be inferred, skip it.\n"
        "- Attribute to the person, not the note. Forecasts in the Weekly Brain's own essay (the "
        "[[weekly-brain-...]] entry) are attributed to \"Weekly Brain\".\n"
        "- An entry marked 'X post by @handle' comes from a tracked forecaster: set who to that @handle "
        "exactly and source_note to the entry's [[x-...]] key. A price or level target with a date is a "
        "checkable outcome. Skip giveaways, promotions and advice with no outcome.\n\n"
        "=== ALREADY-OPEN PREDICTIONS ===\n" + (open_list or "(none)") + "\n\n"
        "=== NOTES ===\n" + "\n".join(reading)
    )
    system = "You are a prediction extractor. Return only valid JSON."
    raw = claude_chat(system, prompt)
    if raw is None:
        raw = xai_chat(api_key, system, prompt, effort="medium")
    else:
        print("  [claude] Used for prediction extraction")
    data = _parse_json_block(raw) or {}
    new = data.get("new", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    corr: dict[str, int] = defaultdict(int)
    if isinstance(data, dict):
        for c in data.get("corroborations", []):
            if isinstance(c, dict) and c.get("id"):
                corr[c["id"]] += 1
    cleaned = []
    for p in new:
        if not isinstance(p, dict) or not p.get("prediction"):
            continue
        due = p.get("due")
        # 13 of the first 54 had no due date and so could never be judged.
        if not (isinstance(due, str) and parse_date(due)):
            continue
        p["source_note"] = str(p.get("source_note", "")).strip("[] ")
        cleaned.append(p)
    return cleaned, corr


def _date_undated(api_key: str, undated: list[dict], today: str) -> dict[str, str | None]:
    """One call for open predictions with no due date: infer one, or None when
    the claim can't be judged at all (they then become 'untestable')."""
    if not undated:
        return {}
    items = "\n".join(f"- {p['id']} (said {p.get('extracted_date', '?')}, timeframe "
                      f"\"{p.get('timeframe') or 'none'}\", by {p.get('who', '?')}): {p['prediction']}"
                      for p in undated)
    prompt = (
        f"Today is {today}. Each prediction below has no due date. For each, give the date by which it "
        "could be judged true or false, inferred from its timeframe ('next year' = that year's 12-31, "
        "'soon' = +90 days from when it was said). Return null if it has no checkable outcome at all "
        "(vague aspiration, a directional claim with no threshold, or already true when said).\n\n"
        'Return ONLY a JSON object: {"<id>": "YYYY-MM-DD" or null}\n\n' + items
    )
    system = "You date forecasts so they can be scored. Return only valid JSON."
    raw = claude_chat(system, prompt) or xai_chat(api_key, system, prompt, effort="low")
    data = _parse_json_block(raw)
    if not isinstance(data, dict):
        return {}
    return {k: (v if isinstance(v, str) and parse_date(v) else None) for k, v in data.items()}


def _resolve_predictions(api_key: str, candidates: list[dict], reading: list[str], today: str) -> list[dict]:
    """One model call. Returns [{id, verdict, evidence}]."""
    if not candidates:
        return []
    cand = "\n".join(
        f"- {p['id']} (due {p.get('due') or 'n/a'}, by {p.get('who','?')}): {p['prediction']}"
        for p in candidates
    )
    prompt = (
        f"Today is {today}. Judge each prediction below.\n\n"
        "Return ONLY a JSON array: [{\"id\": \"...\", \"verdict\": \"resolved-true|resolved-false|still-open|unverifiable\", "
        "\"evidence\": \"<one sentence citing the [[note]] or the URL>\", \"via\": \"vault|web\"}]\n\n"
        "Rules:\n"
        "- First check the notes below. If they settle it, cite the [[note]] and set via 'vault'.\n"
        "- If the notes don't settle it and the due date has passed, use web search to find the outcome. "
        "Cite the URL in evidence and set via 'web'. Prefer primary sources (the company, the filing, "
        "the official account) over commentary.\n"
        "- 'resolved-true/false' only with a cited note or URL, never from memory alone.\n"
        "- 'still-open' if the due date hasn't passed or the outcome is genuinely pending.\n"
        "- 'unverifiable' only if neither the notes nor the web can settle it (e.g. private metrics).\n\n"
        "=== PREDICTIONS TO JUDGE ===\n" + cand + "\n\n"
        "=== RECENT NOTES ===\n" + "\n".join(reading)
    )
    system = "You are a careful forecast resolver. Return only valid JSON."
    # Vault-only resolution left 4 of the first 9 verdicts 'unverifiable'
    # because no note happened to mention the outcome; this call may search.
    raw = claude_chat(system, prompt, web=True)
    if raw is None:
        raw = xai_chat(api_key, system, prompt, effort="medium")
    else:
        print("  [claude] Used for prediction resolution (web allowed)")
    data = _parse_json_block(raw)
    return [d for d in (data or []) if isinstance(d, dict) and d.get("id")]


def pass_predict(vault: dict, api_key: str):
    """Extract new predictions, resolve due ones, report the track record."""
    print("\n[Pass 6/8] Prediction Extraction...")
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    preds: list[dict] = vault["predictions"]
    if _normalize_predictions(preds):
        vault["_predictions_dirty"] = True

    # ---- window: only notes newer than the last extraction ----------------
    last_extracted = max((parse_date(p.get("extracted_date", "")) for p in preds if p.get("extracted_date")),
                         default=None)
    since = max(filter(None, [last_extracted, now - timedelta(weeks=2)]))
    reading = _reading_lines(vault, since, _PREDICT_MAX_NOTES)
    # The digest's own forecasts get scored like anyone else's.
    if vault.get("_zeitgeist_text"):
        essay = " ".join(re.sub(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]", r"\1", vault["_zeitgeist_text"]).split())
        reading.append(f"[[weekly-brain-{today}]] ({today}, Weekly Brain's own essay): {essay}")
    # Tracked forecasters' posts never reach the vault, so fetch them here.
    fc_lines, fc_urls = _forecaster_reading(api_key, since, now)
    reading.extend(fc_lines)
    open_preds = [p for p in preds if p.get("status") == "open"]

    # Open predictions with no due date can never be judged: date them or
    # retire them as untestable.
    undated = [p for p in open_preds if not p.get("due")]
    if undated:
        for pid, due in _date_undated(api_key, undated, today).items():
            p = next((x for x in undated if x["id"] == pid), None)
            if not p:
                continue
            if due:
                p["due"] = due
            else:
                p["status"] = "untestable"
                p["resolved_date"] = today
                p["resolution_note"] = "No checkable outcome or date."
            vault["_predictions_dirty"] = True
        open_preds = [p for p in preds if p.get("status") == "open"]

    # ---- 1. extract (only if there is unscanned material) -------------------
    new_preds: list[dict] = []
    corr: dict[str, int] = {}
    if reading:
        new_preds, corr = _extract_predictions(api_key, reading, open_preds, today)
    else:
        print(f"  no notes newer than last extraction ({since:%Y-%m-%d}); skipping extraction")
    for p in new_preds:
        p["id"] = _next_pred_id(preds + new_preds[: new_preds.index(p)])
        p["extracted_date"] = today
        p["status"] = "open"
        p.setdefault("corroborations", 0)
        # A tracked forecaster's post isn't a vault note: keep its URL instead
        # of a wikilink that would never resolve.
        if p.get("source_note") in fc_urls:
            p["source_url"] = fc_urls[p["source_note"]]
            p["source_note"] = ""
    by_id = {p["id"]: p for p in preds}
    for pid, n in corr.items():
        if pid in by_id:
            by_id[pid]["corroborations"] = by_id[pid].get("corroborations", 0) + n
            vault["_predictions_dirty"] = True

    # ---- 2. resolve ---------------------------------------------------------
    horizon = now + timedelta(days=_PREDICT_RESOLVE_HORIZON_DAYS)
    candidates = []
    for p in open_preds:
        due = parse_date(p.get("due") or "")
        if due and due <= horizon:
            candidates.append(p)
    resolved_now: list[tuple[dict, str, str]] = []
    if candidates:
        # Evidence for a prediction clusters around its due date, which may be
        # weeks back: read a window around each due date plus the last 2 weeks.
        res_reading = _resolution_reading(vault, candidates, now)
        for r in _resolve_predictions(api_key, candidates, res_reading, today):
            p = by_id.get(r["id"])
            verdict = r.get("verdict", "still-open")
            if not p or verdict == "still-open":
                continue
            p["status"] = verdict
            p["resolved_date"] = today
            p["resolution_note"] = r.get("evidence", "")
            p["resolved_via"] = r.get("via", "vault")
            resolved_now.append((p, verdict, p["resolution_note"]))
            vault["_predictions_dirty"] = True
    # expire long-overdue open predictions with no signal
    expired_now = []
    for p in open_preds:
        due = parse_date(p.get("due") or "")
        if p.get("status") == "open" and due and (now - due).days > _PREDICT_EXPIRE_DAYS:
            p["status"] = "expired"
            p["resolved_date"] = today
            p["resolution_note"] = f"No evidence either way {_PREDICT_EXPIRE_DAYS}+ days past due."
            expired_now.append(p)
            vault["_predictions_dirty"] = True

    # ---- 3. report ----------------------------------------------------------
    all_preds = preds + new_preds
    counts = Counter(p.get("status") for p in all_preds)
    still_open = [p for p in all_preds if p.get("status") == "open"]
    overdue = [p for p in still_open if (d := parse_date(p.get("due") or "")) and d < now]
    due_soon = [p for p in still_open if (d := parse_date(p.get("due") or "")) and now <= d <= now + timedelta(days=30)]
    judged = counts["resolved-true"] + counts["resolved-false"]

    icon = {"resolved-true": "✅", "resolved-false": "❌", "unverifiable": "❔", "expired": "⌛"}

    def _fmt(p: dict, extra: str = "") -> str:
        src = p.get("source_note", "")
        link = f" ([[{src}]])" if src else (f" ([post]({p['source_url']}))" if p.get("source_url") else "")
        due = f", due {p['due']}" if p.get("due") else ""
        corr_s = f" · corroborated ×{p['corroborations']}" if p.get("corroborations") else ""
        return f"- {p['prediction']} — _{p.get('who', '?')}_{due}{corr_s}{link}{extra}"

    lines = [
        f"**Track record:** {counts['resolved-true']} ✅ · {counts['resolved-false']} ❌"
        + (f" ({counts['resolved-true'] / judged:.0%} right)" if judged else "")
        + f" · {counts['unverifiable']} unverifiable · {counts['expired']} expired"
        + (f" · {counts['untestable']} untestable" if counts["untestable"] else "")
        + f" · **{len(still_open)} open** ({len(overdue)} overdue)"
    ]

    # Who's been right: the point of tracking calls at all. Names are
    # normalised ("Cathie Wood (ARK Invest)" -> "Cathie Wood") so a source's
    # calls pool; shown once a source has 2+ judged calls.
    def _who(p: dict) -> str:
        return re.sub(r"\s*\(.*?\)", "", p.get("who") or "?").strip()
    score: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for p in all_preds:
        if p.get("status") in ("resolved-true", "resolved-false"):
            s = score[_who(p)]
            s[0] += p["status"] == "resolved-true"
            s[1] += 1
    board = sorted(((w, r, n) for w, (r, n) in score.items() if n >= 2),
                   key=lambda x: (x[1] / x[2], x[2]), reverse=True)
    if board:
        lines.append("\n**Who's been right** (2+ judged calls): "
                     + " · ".join(f"{w} {r}/{n}" for w, r, n in board))
    # Tracked forecasters always get a line, even before they have 2 judged calls.
    tracked = []
    for h in TRACKED_FORECASTERS:
        name = "@" + h.lstrip("@")
        right, n = next((v for w, v in score.items() if w.lower() == name.lower()), (0, 0))
        n_open = sum(1 for p in still_open if _who(p).lower() == name.lower())
        tracked.append(f"{name} {right}/{n} right, {n_open} open")
    if tracked:
        lines.append("\n**Tracked forecasters:** " + " · ".join(tracked))
    wb = score.get("Weekly Brain")
    wb_open = sum(1 for p in still_open if _who(p) == "Weekly Brain")
    if wb or wb_open:
        lines.append(f"_Weekly Brain's own calls: {wb[0] if wb else 0}/{wb[1] if wb else 0} right, {wb_open} open._")

    if resolved_now or expired_now:
        lines.append("\n**Resolved this week:**")
        for p, verdict, ev in resolved_now:
            via = " (web)" if p.get("resolved_via") == "web" else ""
            lines.append(f"- {icon.get(verdict, '•')} {p['prediction']} — _{p.get('who', '?')}_\n  ↳ {ev}{via}")
        for p in expired_now:
            lines.append(f"- ⌛ {p['prediction']} — _{p.get('who', '?')}_ (expired, no signal)")
    if new_preds:
        lines.append(f"\n**{len(new_preds)} new this week:**")
        lines.extend(_fmt(p) for p in new_preds)
    else:
        lines.append("\n_No new predictions in notes since the last extraction._")
    if corr:
        lines.append("\n**Corroborated this week:** " + ", ".join(
            f"{by_id[i]['id']} (+{n})" for i, n in corr.items() if i in by_id))
    if overdue:
        lines.append("\n**Overdue, unresolved** (judge manually or wait for evidence):")
        lines.extend(_fmt(p) for p in sorted(overdue, key=lambda p: p["due"])[:8])
    if due_soon:
        lines.append("\n**Due in the next 30 days:**")
        lines.extend(_fmt(p) for p in sorted(due_soon, key=lambda p: p["due"])[:8])

    return "\n".join(lines) + "\n", new_preds


# ---------------------------------------------------------------------------
# One Thing synthesis + Report assembly
# ---------------------------------------------------------------------------

# The One Thing had no memory: from 09-20 to 11-01 it asked for roughly the
# same agent-security note six times under six names, and none got written.
# one-thing.json records each ask, and the next run checks whether a note by
# that name now exists, so an unfinished ask carries over instead of mutating.

_ONE_THING_MAX_WORDS = 80
_ONE_THING_MAX_WEEKS = 4  # asked this many weeks and still undone: pick something else
_NOTE_LINE_RE = re.compile(r"^\s*NOTE:\s*(.+?)\s*$", re.MULTILINE | re.IGNORECASE)


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _note_exists_since(note: str, since: str) -> str | None:
    """Path of a Research note created on/after `since` whose filename or H1
    matches the asked-for note, or None. Containment either way, so
    `agent-control-plane-map` still counts for `agent-control-plane-market-map-2026`
    only if one name holds the other whole."""
    want = _slugify(note)
    if len(want) < 8:
        return None
    cutoff = (parse_date(since) or datetime.now()).timestamp()
    for fp in (VAULT_PATH / "Research").rglob("*.md"):
        if fp.name.startswith(("weekly-brain", "weekly-costs")):
            continue
        try:
            if fp.stat().st_ctime < cutoff:
                continue
            names = {_slugify(fp.stem)}
            m = re.search(r"^#\s+(.+)$", fp.read_text(encoding="utf-8", errors="replace")[:3000], re.MULTILINE)
            if m:
                names.add(_slugify(m.group(1)))
        except OSError:
            continue
        for have in names:
            if len(have) >= 8 and (have == want or want in have or have in want):
                return str(fp.relative_to(VAULT_PATH))
    return None


def load_one_thing_ledger() -> list[dict]:
    """Past asks, newest last, with open asks re-checked for completion."""
    ledger = load_json_safe(ONE_THING_FILE)
    ledger = ledger if isinstance(ledger, list) else []
    for entry in ledger:
        if entry.get("status") == "open" and entry.get("note"):
            hit = _note_exists_since(entry["note"], entry.get("first_date", ""))
            if hit:
                entry["status"] = "done"
                entry["done_note"] = hit
                print(f"  One Thing done: {entry['note']} -> {hit}")
    return ledger


def _same_ask(a: str, b: str) -> bool:
    """Same note name, allowing for one being a shortened form of the other."""
    a, b = _slugify(a), _slugify(b)
    return a == b or (min(len(a), len(b)) >= 8 and (a in b or b in a))


def _one_thing_note(result: str) -> str | None:
    m = _NOTE_LINE_RE.search(result or "")
    return m.group(1).strip().strip("`*\"'") if m else None


def synthesize_one_thing(api_key: str, sections: dict) -> tuple[str, list[dict]]:
    """Pick this week's one action from the action/blindspot passes.

    Returns the report text and the updated ledger; main() saves the ledger
    unless this is a dry run. Claude CLI first, xAI as fallback.
    """
    print("\n  Synthesizing The One Thing...")
    today = datetime.now().strftime("%Y-%m-%d")
    ledger = load_one_thing_ledger()
    # A same-day re-run (manual, or the second Sunday launch) redoes today's
    # pick rather than counting as another week.
    if ledger and ledger[-1].get("first_date") == today:
        ledger.pop()
    for e in ledger:
        if e.get("replaced_on") == today:
            e["status"] = "open"
            e.pop("replaced_on", None)
        if e.get("last_date") == today and e.get("weeks", 1) > 1:
            e["weeks"] -= 1
            e["last_date"] = e.pop("prev_last_date", e.get("first_date"))
    prior = ledger[-1] if ledger and ledger[-1].get("status") == "open" else None

    # An ask left undone for four weeks isn't going to be done by asking again.
    # It stays out for good, or it would return next week as a "new" pick.
    parked = [e["note"] for e in ledger if e.get("note") and e.get("status") in ("open", "replaced")
              and e.get("weeks", 1) >= _ONE_THING_MAX_WEEKS]

    # The One Thing picks from [blindspot] and [bridge]; the other passes are
    # there to judge which pick matters most this week.
    _BUDGET = {"blindspot": 3000, "bridge": 2500, "zeitgeist": 1500, "thesis": 800}
    combined = ""
    for name, content in sections.items():
        limit = _BUDGET.get(name, 500)
        snippet = content[:limit].replace("\n", " ").strip()
        combined += f"\n[{name}]: {snippet}\n"

    history = "\n".join(
        f"- {e.get('first_date')}: {e.get('note')} — {e.get('status')}"
        + (f" ({e.get('weeks', 1)} weeks)" if e.get("weeks", 1) > 1 else "")
        for e in ledger[-8:]
    ) or "- (none yet)"
    if parked:
        carry = (
            "These were asked for weeks and never done, so they are OFF THE LIST: "
            + "; ".join(f'"{n}"' for n in parked)
            + ". Pick a DIFFERENT Blindspot or Bridge, not these under any name, and don't mention them.\n\n"
        )
    else:
        carry = ""
    if prior and prior["note"] not in parked:
        carry += (
            f"Last week's One Thing is still undone after {prior.get('weeks', 1)} week(s): "
            f"\"{prior['note']}\". If it is still the most important thing, carry it over "
            "under the SAME NOTE name and shrink it to its next small step. Otherwise pick "
            "something else and say in a few words why the old ask no longer matters.\n\n"
        )

    prompt = (
        f"Below are outputs from the analysis passes of a weekly digest over a personal "
        f"research vault. Write \"The One Thing\": the single action the reader should "
        f"take this week.\n\n"
        f"Past One Things and whether the reader did them:\n{history}\n\n"
        f"{carry}"
        "Rules:\n"
        "- Pick ONE item that already appears as a \"Note to write\" in [blindspot] or as a "
        "\"Do:\" in [bridge], and name it as it appears there. Do not invent a new task.\n"
        "- Do not re-ask an undone past item under a new name. Carry it over by its old name "
        "or leave it.\n"
        "- It must fit in under two hours. If the full note is bigger, ask only for its first "
        "step (for example the comparison table, or one section) and say so.\n"
        f"- At most 3 sentences and {_ONE_THING_MAX_WORDS} words: the action, then why now. "
        "No lists of sources; the linked section has them.\n"
        "- Do NOT restate raw counts, and do NOT comment on the pipeline's data quality.\n"
        "- End with one line on its own: NOTE: <the note's name, exactly as the reader "
        "should title it>\n\n"
        f"{combined}"
    )

    system = "You are a research advisor choosing one small, finishable action for the week."
    result = claude_chat(system, prompt)
    if result is None:
        result = xai_chat(api_key, system, prompt, effort="high")
    else:
        print("  [claude] Used for One Thing synthesis")

    note = _one_thing_note(result)
    if note and any(_same_ask(note, n) for n in parked):
        print(f"  One Thing: re-asked parked item {note!r}; asking again")
        retry_prompt = prompt + f"\n\nYou just picked \"{note}\", which is off the list. Pick a different item."
        retry = claude_chat(system, retry_prompt) or xai_chat(api_key, system, retry_prompt, effort="high")
        retry_note = _one_thing_note(retry)
        if retry_note and not any(_same_ask(retry_note, n) for n in parked):
            result, note = retry, retry_note
        else:
            print(f"  WARNING: One Thing still picks {note!r} after {_ONE_THING_MAX_WEEKS}+ weeks")
    text = fit_words(_NOTE_LINE_RE.sub("", result).strip(), _ONE_THING_MAX_WORDS, "One Thing")

    if note and prior and _slugify(note) == _slugify(prior["note"]):
        prior["weeks"] = prior.get("weeks", 1) + 1
        prior["prev_last_date"] = prior.get("last_date")
        prior["last_date"] = today
        prior["text"] = text
        text = f"_Carried over, week {prior['weeks']}._ {text}"
    else:
        if prior:
            prior["status"] = "replaced"
            prior["replaced_on"] = today
        if note:
            ledger.append({"note": note, "first_date": today, "last_date": today,
                           "weeks": 1, "status": "open", "text": text})
        else:
            print("  WARNING: One Thing had no NOTE line; not tracked")
    return text, ledger


# ---------------------------------------------------------------------------
# Pass 8: Cost Tracking (ledger constants)
# ---------------------------------------------------------------------------

COST_LEDGER_PATH = VAULT_PATH / "Research" / "Reports" / "weekly-costs.md"
USD_TO_CAD = 1.37  # approximate; updated manually if needed


# ---------------------------------------------------------------------------
# Pass 7: Account Discovery
# ---------------------------------------------------------------------------
#
# Handles are ranked by WHERE they appear, not how often. A handle in the
# daily "Prominent Voices" table is just the scraper's own leaderboard —
# those posts already reach the vault every day at 500+ likes, so "discovering"
# them is circular. A handle cited inside a Library note or podcast is someone
# the reader (or a trusted source) chose to reference. That's a real signal.
#
# Recommendations are remembered in Research/discover.json so a handle isn't
# proposed twice, and a rejected one is never proposed again.

_DISCOVER_MAX = 3
_DISCOVER_MAX_REPEATS = 2  # @teortaxesTex was suggested 6 times
_DISCOVER_MIN_SCORE = 4

# Groups that exist in pipeline.md. Lab groups get a dedicated X scan; the
# rest only earn a relevance boost + Prominent Voices coverage.
_PIPELINE_LAB_GROUPS = {"Anthropic", "OpenAI", "Google", "SpaceXAI", "Mistral", "Meta", "Moonshot"}
_PIPELINE_OTHER_GROUPS = {"Thought Leaders", "Researcher", "Tool Builder"}

_HANDLE_STOPLIST = {
    "x", "com", "ai", "the", "http", "https", "www", "bot", "grok", "claude",
    "chatgpt", "openai_", "here", "you", "me", "it", "gmail", "example",
}


def _load_discover_log() -> dict:
    """{handle: {status: suggested|added|rejected, first_suggested, times}}"""
    data = load_json_safe(DISCOVER_FILE)
    if isinstance(data, dict):
        return data.get("handles", data) if "handles" in data else data
    return {}


def _save_discover_log(log: dict) -> None:
    if _DRY_RUN:
        return  # dry runs bumped "times" and auto-rejected handles after 3
    DISCOVER_FILE.parent.mkdir(parents=True, exist_ok=True)
    DISCOVER_FILE.write_text(json.dumps({"handles": log}, indent=2, ensure_ascii=False), encoding="utf-8")


def _daily_section_of(body: str, idx: int) -> str:
    """Which '## Section' of a daily note position `idx` falls in."""
    head = body.rfind("\n## ", 0, idx)
    if head < 0:
        return "other"
    line = body[head + 4: body.find("\n", head + 4)]
    return re.sub(r"[^A-Za-z ]", "", line).strip() or "other"


def _load_must_follow_handles() -> set:
    """Read pipeline.md and extract current must-follow handles."""
    handles = set()
    if not PIPELINE_MD.exists():
        return handles
    try:
        text = PIPELINE_MD.read_text(encoding="utf-8")
        for line in text.split("\n"):
            line = line.strip()
            if line.startswith("- @"):
                handle = line[3:].split(" ")[0].split("—")[0].split("–")[0].split("-")[0].strip()
                if handle:
                    handles.add(handle.lower())
    except Exception:
        pass
    return handles


def _extract_handles_from_text(text: str) -> list:
    """Extract @handles from note text."""
    return re.findall(r'@(\w{2,30})', text)


def pass_discover(vault: dict, api_key: str) -> str:
    """Discover X accounts worth following, weighted by where they're cited."""
    print("\n[Pass 7/8] Account Discovery...")
    now = datetime.now()
    followed = _load_must_follow_handles()
    log = _load_discover_log()
    print(f"  Currently following {len(followed)}; {len(log)} handles previously seen")

    # score weights by provenance
    W_LIBRARY, W_PODCAST, W_DAILY_BODY, W_PROMINENT = 4, 4, 2, 1

    score: Counter = Counter()
    notes_for: dict[str, set] = defaultdict(set)
    quotes: dict[str, list] = defaultdict(list)
    provenance: dict[str, Counter] = defaultdict(Counter)

    for note in vault["recent"]:
        text, body = note["text"], note["body"]
        daily = is_daily(note)
        # authors of Library notes count as strong citations
        author = note["frontmatter"].get("author", "")
        for m in re.finditer(r"@(\w{2,30})", text):
            h = m.group(1).lower()
            if h in followed or h in _HANDLE_STOPLIST or h.isdigit():
                continue
            if log.get(h, {}).get("status") in ("added", "rejected"):
                continue
            # suggested twice and still not added = passed on; stop repeating
            if log.get(h, {}).get("times", 0) >= _DISCOVER_MAX_REPEATS:
                continue
            if daily:
                sec = _daily_section_of(body, m.start())
                if "Prominent Voices" in sec or "Lab Pulse" in sec:
                    w, tag = W_PROMINENT, "prominent-voices"
                else:
                    w, tag = W_DAILY_BODY, "daily-body"
            elif "Podcasts" in note["path"].parts:
                w, tag = W_PODCAST, "podcast"
            else:
                w, tag = W_LIBRARY, "library"
            score[h] += w
            provenance[h][tag] += 1
            notes_for[h].add(note["name"])
            if len(quotes[h]) < 4:
                s, e = max(0, m.start() - 160), min(len(text), m.start() + 260)
                snip = " ".join(text[s:e].split())
                snip = re.sub(r"https?://\S+", "", snip)
                quotes[h].append(f"({note['name']}, {note['date']:%m-%d}) …{snip}…")
            if author and h in author.lower():
                score[h] += 3
                provenance[h]["note-author"] += 1

    candidates = [
        h for h, s in score.most_common(40)
        if s >= _DISCOVER_MIN_SCORE and len(notes_for[h]) >= 2
        and provenance[h].get("prominent-voices", 0) < sum(provenance[h].values())  # not *only* the scraper table
    ]
    if not candidates:
        return "_No handles cleared the bar this week (need 2+ notes and a citation outside the Prominent Voices table)._\n"

    blocks = []
    for h in candidates[:12]:
        prov = ", ".join(f"{k}×{v}" for k, v in provenance[h].most_common())
        seen_before = log.get(h, {})
        prior = (f" [previously suggested {seen_before.get('first_suggested')}, "
                 f"{seen_before.get('times', 1)}x]") if seen_before else ""
        blocks.append(
            f"@{h} — score {score[h]}, {len(notes_for[h])} notes, provenance: {prov}{prior}\n"
            + "\n".join(f"    {q}" for q in quotes[h])
        )

    prompt = (
        "You are recommending X/Twitter accounts for an AI practitioner to follow. Their interests: "
        "AI agents and harnesses, SDLC transformation, frontier models, evals, MCP, crypto/macro, space economy.\n\n"
        "Below are handles that appeared in their research vault recently and are NOT already followed. "
        "Provenance matters more than volume:\n"
        "- `library` / `podcast` / `note-author` = cited inside curated notes. Strong signal: someone chose to reference them.\n"
        "- `prominent-voices` = they appeared in the daily scraper's high-engagement table. Weak signal: "
        "the reader already sees these posts daily, so following adds little.\n\n"
        f"Pick at most {_DISCOVER_MAX} — fewer, or none, if nothing is genuinely worth it. Zero is a valid answer.\n\n"
        "Reject: bots, brand accounts with no original content, news aggregators, engagement-bait, and anyone "
        "whose only provenance is `prominent-voices`. Do not invent identities — 'unidentified' is fine.\n\n"
        "Return ONLY a JSON object:\n"
        '{"picks": [{"handle": "...", "name": "<display name>", "who": "<what they are, max 8 words>", '
        '"why": "<what they add that the follow list lacks, max 15 words>", '
        '"note": "<the one note name (from the quotes) that best shows why>", '
        '"group": "Thought Leaders|Researcher|Tool Builder|<lab name if they post as that org>", '
        '"org": true|false}],\n'
        ' "skip": ["<handle>", ...]}\n\n'
        "=== CANDIDATES ===\n" + "\n\n".join(blocks)
    )

    system = "You are a research assistant recommending high-signal X accounts. You never invent identities."
    raw = claude_chat(system, prompt)
    if raw is None:
        raw = xai_chat(api_key, system, prompt, effort="medium")
    else:
        print("  [claude] Used for account discovery")
    data = _parse_json_block(raw)
    if not isinstance(data, dict):
        return "_Could not evaluate candidates._\n"

    picked = []
    for p in data.get("picks", [])[:_DISCOVER_MAX]:
        h = str(p.get("handle", "")).lstrip("@").strip()
        if h.lower() in candidates:
            picked.append({**p, "handle": h})

    # One line per pick; the old per-pick Who/Why/Group/org block plus prose
    # ran ~450 words for three handles.
    if picked:
        lines = [
            f"- **@{p['handle']}** — {p.get('name') or 'unidentified'} · {p.get('who', '')} · "
            f"{p.get('why', '')}" + (f" · [[{p['note']}]]" if p.get("note") else "")
            for p in picked
        ]
        by_group: dict[str, list] = defaultdict(list)
        for p in picked:
            by_group[p.get("group") or "Thought Leaders"].append(
                f"- @{p['handle']} — {p.get('name') or p['handle']}{' (org)' if p.get('org') else ''}")
        lines.append("\n```markdown\n" + "\n\n".join(
            f"## {g}\n" + "\n".join(ls) for g, ls in by_group.items()) + "\n```")
        out = "\n".join(lines) + "\n"
    else:
        out = "_No new accounts worth following this week._\n"

    # remember, so next week doesn't repeat these
    today = now.strftime("%Y-%m-%d")
    for p in picked:
        entry = log.setdefault(p["handle"].lower(), {"status": "suggested", "first_suggested": today, "times": 0})
        entry["times"] = entry.get("times", 0) + 1
        entry["last_suggested"] = today
    picked_handles = {p["handle"].lower() for p in picked}
    for h in data.get("skip", []):
        h = str(h).lstrip("@").strip().lower()
        if h and h not in picked_handles:
            entry = log.setdefault(h, {"first_suggested": today, "times": 0})
            entry["status"] = "rejected"
            entry["last_suggested"] = today
    _save_discover_log(log)
    return out


def _ledger_rows() -> list[dict]:
    """Parse historical rows out of weekly-costs.md: [{date, usd, cad, breakdown}]."""
    rows = []
    if not COST_LEDGER_PATH.exists():
        return rows
    for line in COST_LEDGER_PATH.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\|\s*(\d{4}-\d{2}-\d{2})\s*\|\s*\$?([\d.]+)\s*\|\s*\$?([\d.]+)\s*\|(.*)\|", line)
        if m:
            rows.append({"date": m.group(1), "usd": float(m.group(2)),
                         "cad": float(m.group(3)), "breakdown": m.group(4).strip()})
    return rows


def track_weekly_costs(vault: dict, today: str) -> str:
    """Report what the knowledge system actually cost this week.

    Every figure is either measured (parsed from a tool's own recorded spend)
    or explicitly marked as an estimate. The previous version hardcoded the
    brain's cost at $0.05 and priced connections at a flat $0.01 each, which
    produced $10-14 spikes for weeks that in fact ran free on the Claude CLI.
    """
    now = datetime.strptime(today, "%Y-%m-%d")
    week_start = now - timedelta(days=7)
    cost_re = re.compile(r"\*\*\$(\d+\.\d+)\*\*")
    estimates: list[str] = []

    # 1. Daily research — exact: each daily note records its own API spend.
    research_cost, research_days = 0.0, 0
    for note in vault.get("dailies", []):
        if not note["date"] or note["date"] <= week_start:
            continue
        m = cost_re.search(note["text"][:1500])  # cost header sits just under frontmatter
        if m:
            research_cost += float(m.group(1))
            research_days += 1

    # 2. This brain run — measured via RUN_COST (claude-cli calls are $0 on Max).
    brain_cost = RUN_COST.total
    brain_detail = RUN_COST.summary()

    # 3. Connection detector — sum its recorded per-call cost when present.
    conn_cost, conn_calls, conn_engines = 0.0, 0, Counter()
    conn_priced = True
    raw = load_json_safe(CONNECTIONS_FILE)
    raw = raw if isinstance(raw, dict) else {"connections": raw}
    runs = raw.get("run_costs") or []
    week_iso = week_start.strftime("%Y-%m-%d")
    if runs:
        for r in runs:
            if str(r.get("at", ""))[:10] > week_iso:
                conn_calls += 1
                conn_engines[r.get("engine", "?")] += 1
                if r.get("cost_usd") is None:
                    conn_priced = False
                else:
                    conn_cost += r["cost_usd"]
    else:
        # Legacy data: no per-call record. Count kept connections and flag it.
        recent = [c for c in raw.get("connections", []) if str(c.get("detected_at", ""))[:10] > week_iso]
        for c in recent:
            conn_calls += 1
            conn_engines[c.get("engine", "unrecorded")] += 1
            if c.get("cost_usd") is not None:
                conn_cost += c["cost_usd"]
            else:
                conn_priced = False
        if recent and not conn_priced:
            estimates.append(
                f"Connections: {len(recent)} edges have no recorded cost (detector ran before cost "
                f"logging); shown as $0.00 rather than guessed. Re-run the detector to start tracking."
            )

    # 4. Synthesis reports — count files *created* this week, not merely touched.
    report_cost, report_files = 0.0, []
    if REPORTS_DIR.exists():
        for f in REPORTS_DIR.glob("*.md"):
            if f.name.startswith(("weekly-brain", "weekly-costs")):
                continue
            try:
                head = f.read_text(encoding="utf-8", errors="replace")[:600]
            except OSError:
                continue
            cm = re.search(r"^created:\s*(\d{4}-\d{2}-\d{2})", head, re.MULTILINE)
            created = parse_date(cm.group(1)) if cm else None
            if created and created > week_start:
                report_files.append(f.stem)
                report_cost += 0.15
    if report_files:
        estimates.append(f"Reports: {len(report_files)} × $0.15 assumed (obsidian-vault-report records no spend)")

    total_usd = research_cost + brain_cost + conn_cost + report_cost
    total_cad = total_usd * USD_TO_CAD

    # ---- trend against the ledger ----
    history = [r for r in _ledger_rows() if r["date"] < today]
    prev = history[-1] if history else None
    last4 = history[-4:]
    avg4 = sum(r["usd"] for r in last4) / len(last4) if last4 else None
    month = [r for r in history if r["date"][:7] == today[:7]]
    mtd = sum(r["usd"] for r in month) + total_usd

    trend = ""
    if prev:
        delta = total_usd - prev["usd"]
        pct = (delta / prev["usd"] * 100) if prev["usd"] else 0
        arrow = "▲" if delta > 0.005 else ("▼" if delta < -0.005 else "▬")
        trend = f" · {arrow} ${abs(delta):.2f} ({pct:+.0f}%) vs {prev['date']}"

    breakdown = [f"Research ${research_cost:.2f} ({research_days}d)"]
    breakdown.append(f"Brain ${brain_cost:.2f} ({brain_detail})")
    if conn_calls:
        eng = ", ".join(f"{n}× {e}" for e, n in conn_engines.most_common(2))
        breakdown.append(f"Connections ${conn_cost:.2f} ({conn_calls} calls: {eng})")
    if report_cost:
        breakdown.append(f"Reports ~${report_cost:.2f}")

    lines = [f"**${total_usd:.2f} USD / ${total_cad:.2f} CAD**{trend}", "", " · ".join(breakdown)]
    tail = []
    if avg4:
        tail.append(f"4-week average ${avg4:.2f}")
    tail.append(f"{today[:7]} to date ${mtd:.2f}")
    if research_days:
        tail.append(f"${research_cost / research_days:.3f}/day research")
    lines.append("")
    lines.append("_" + " · ".join(tail) + "_")
    if estimates:
        lines.append("")
        lines.append("**Estimated, not measured:** " + "; ".join(estimates))

    print(f"  Weekly cost: ${total_usd:.2f} USD (${total_cad:.2f} CAD) — {brain_detail}")
    track_weekly_costs._last = {
        "usd": total_usd, "cad": total_cad,
        "breakdown": " · ".join(breakdown),
    }
    return "\n".join(lines)


track_weekly_costs._last = None


def append_cost_ledger(today: str, cost_section: str):
    """Upsert this week's row in weekly-costs.md (re-running on the same day
    replaces the row rather than appending a duplicate)."""
    data = track_weekly_costs._last
    if not data:
        return

    header = (
        "---\n"
        "type: cost-tracker\n"
        "tags: [cost-tracker, weekly]\n"
        "status: published\n"
        "---\n\n"
        "# Weekly Cost Ledger\n\n"
        "> Automated cost tracking for the Obsidian knowledge system.\n"
        "> Updated every Sunday by the weekly brain digest.\n\n"
        "| Week | USD | CAD | Breakdown |\n"
        "|------|-----|-----|-----------|\n"
    )
    if not COST_LEDGER_PATH.exists():
        COST_LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
        COST_LEDGER_PATH.write_text(header, encoding="utf-8")
        print(f"  Created cost ledger: {COST_LEDGER_PATH}")

    row = f"| {today} | ${data['usd']:.2f} | ${data['cad']:.2f} | {data['breakdown']} |"
    text = COST_LEDGER_PATH.read_text(encoding="utf-8")
    lines = text.splitlines()
    out, replaced = [], False
    for line in lines:
        if line.startswith(f"| {today} |"):
            if not replaced:
                out.append(row)
                replaced = True
            continue  # drop any duplicates of the same week
        out.append(line)
    if not replaced:
        out.append(row)
    COST_LEDGER_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"  {'Updated' if replaced else 'Appended'} ledger row: ${data['usd']:.2f} USD")


# ---------------------------------------------------------------------------
# Report rendering
# ---------------------------------------------------------------------------

def build_report(date_str: str, sections: dict, one_thing: str, vault: dict) -> str:
    """Assemble the final markdown report."""
    total_notes = len(vault["all_notes"])
    connections_count = len(vault["connections"])
    theses_count = len(vault["theses"])

    report = f"""---
type: weekly-brain
date: {date_str}
tags: [weekly-brain, report]
status: published
---

# Weekly Brain Digest — {date_str}

> Your vault analyzed {total_notes} notes this week. Here's what it's thinking.

---

## The One Thing

{one_thing}

---

## Trend Momentum 📈

{sections.get('trend', '_Skipped._')}

## Thesis Health 🧬

{sections.get('thesis', '_Skipped._')}

## Blindspots 🔍

{sections.get('blindspot', '_Skipped._')}
"""
    return report


def build_report_part2(sections: dict, vault: dict) -> str:
    """Second half of the report."""
    total_notes = len(vault["all_notes"])
    connections_count = len(vault["connections"])
    theses_count = len(vault["theses"])

    report = f"""
## Cross-Domain Bridges 🌉

{sections.get('bridge', '_Skipped._')}

## Zeitgeist 🌊

{sections.get('zeitgeist', '_Skipped._')}

## Predictions 🔮

{sections.get('predict', '_Skipped._')}

## Discover 🔭

{sections.get('discover', '_Skipped._')}

## Weekly Cost 💰

{sections.get('cost', '_Skipped._')}

---

> Generated from {total_notes} vault notes, {connections_count} connections, {theses_count} tracked theses.
"""
    return report


# ---------------------------------------------------------------------------
# Self-review: skill-reflection on this run, against SKILL.md's Section goals
# ---------------------------------------------------------------------------

SKILL_MD = Path(__file__).resolve().parent.parent / "SKILL.md"
REFLECTION_SKILL_MD = Path(__file__).resolve().parents[2] / "skill-reflection" / "SKILL.md"
REFLECTIONS_DIR = REPORTS_DIR / "Skill Reflections"
_FRICTION_RE = re.compile(r"^\s*(ERROR|WARNING|Traceback|\[claude-cli\])|falling back to xAI")


class _FrictionTee:
    """Pass output through unchanged, keeping the lines that signal trouble so
    the self-review sees what went wrong in this run."""

    def __init__(self, stream, sink: list[str]):
        self._stream, self._sink, self._buf = stream, sink, ""

    def write(self, s):
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if _FRICTION_RE.search(line):
                self._sink.append(line.strip())
        return self._stream.write(s)

    def flush(self):
        self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _words(text: str) -> int:
    text = re.sub(r"```.*?```", " ", text or "", flags=re.DOTALL)
    return len(text.split())


_RECS_RE = re.compile(r"^[#*\s]*Prioriti[sz]ed recommendations\b", re.MULTILINE | re.IGNORECASE)


def _past_recommendations(text: str) -> str:
    """The recommendations onward from a past reflection. The first 3,000
    characters used to be sent, which cut off before them."""
    m = _RECS_RE.search(text)
    return (text[m.start():] if m else text).strip()


def _section_metrics(report: str, sections: dict, one_thing: str, vault: dict,
                     ledger: list[dict] | None, new_predictions: list[dict], today: str) -> list[str]:
    """Numbers the goals can be checked against, measured rather than judged.

    `ledger` and `new_predictions` are this run's: neither is on disk yet."""
    label = re.compile(r"^_Carried over, week \d+\._\s*")
    m = [f"- The One Thing: {_words(label.sub('', one_thing))} words; carried over: {'yes' if 'Carried over' in one_thing else 'no'}"]
    if ledger is None:
        ledger = load_json_safe(ONE_THING_FILE)
    if isinstance(ledger, list) and ledger:
        done = sum(1 for e in ledger if e.get("status") == "done")
        longest = max((e.get("weeks", 1) for e in ledger if e.get("status") == "open"), default=0)
        m.append(f"  One Thing history: {len(ledger)} asks, {done} done, longest open {longest} week(s)")
    t = sections.get("thesis", "")
    m.append(f"- Thesis Health: {len(re.findall(r'^- \S+ \*\*thesis-', t, re.MULTILINE))} theses listed; "
             f"merged line: {'yes' if '**Merged**' in t else 'no'}; "
             f"fallback summaries (ending in …): {len(re.findall(r'thesis-\d+\*\* — [^\n]*…', t))}")
    b = sections.get("blindspot", "")
    m.append(f"- Blindspots: {_words(b)} words; {len(re.findall(r'^### ', b, re.MULTILINE))} gaps; "
             f"{b.count('Open since')} marked Open since")
    z = sections.get("zeitgeist", "")
    names = _note_names(vault)
    zl = re.findall(r"\[\[([^\]|#]+)", z)
    m.append(f"- Zeitgeist: {_words(z)} words; {len(zl)} links, {sum(1 for l in zl if not _link_resolves(l, names))} broken")
    preds = vault.get("predictions", []) + new_predictions
    sc = Counter(p.get("status") for p in preds)
    this_run = Counter(p.get("status") for p in preds if p.get("resolved_date") == today)
    overdue = sum(1 for p in preds if p.get("status") == "open" and (p.get("due") or "9999") < today)
    web = sum(1 for p in preds if p.get("resolved_via") == "web")
    m.append(f"- Predictions, this run: {len(new_predictions)} new; closed: {dict(this_run) or 'none'}")
    m.append(f"  Predictions, all time: {dict(sc)}; open and overdue: {overdue}; web-resolved so far: {web}; undated open: "
             f"{sum(1 for p in preds if p.get('status') == 'open' and not p.get('due'))}")
    d = sections.get("discover", "")
    m.append(f"- Discover: {_words(d)} words; {len(re.findall(r'^- \*\*@', d, re.MULTILINE))} accounts")
    all_links = re.findall(r"\[\[([^\]|#]+)", report)
    broken = sorted({l for l in all_links if not _link_resolves(l, names)
                     and not l.startswith("weekly-brain-")})
    m.append(f"- Whole report: {_words(report)} words; {len(all_links)} links, {len(broken)} broken"
             + (f" (e.g. {', '.join(broken[:3])})" if broken else ""))
    return m


def run_self_review(today: str, report: str, sections: dict, one_thing: str,
                    vault: dict, friction: list[str], api_key: str,
                    ledger: list[dict] | None, new_predictions: list[dict]) -> tuple[str, str]:
    """Run skill-reflection on this run. Returns (full reflection, short report section)."""
    print("\n[Self-review] skill-reflection against Section goals...")
    try:
        reflection_skill = REFLECTION_SKILL_MD.read_text(encoding="utf-8")
        own_skill = SKILL_MD.read_text(encoding="utf-8")
    except OSError as e:
        print(f"  WARNING: self-review skipped, can't read skill files ({e})")
        return "", ""
    steps = [f"{i}. {name} - " + ("FAIL" if str(sections.get(name, "")).startswith("_Error")
                                   else "PASS" if name in sections else "SKIPPED")
             for i, name in enumerate(PASS_NAMES, 1)]
    history = []
    if REFLECTIONS_DIR.exists():
        past = [fp for fp in sorted(REFLECTIONS_DIR.glob("obsidian-weekly-brain-*.md")) if today not in fp.name]
        for fp in past[-2:]:
            history.append(f"--- {fp.stem} ---\n"
                           + _past_recommendations(fp.read_text(encoding="utf-8", errors="replace")))
    prompt = (
        "You are running the skill-reflection skill (instructions below) for `obsidian-weekly-brain`, "
        "at the end of an unattended run. All inputs are provided; do not ask questions.\n\n"
        "Judge the run against the calling skill's Purpose and its `## Section goals` table: for each "
        "section, compare the MEASURED METRICS and the report text with that section's 'Working when' "
        "column. Treat a goal missed in this run and in a previous reflection as repeat friction.\n\n"
        "Use the skill's output format, with these limits: at most 5 prioritized recommendations, each "
        "naming the section and the goal it serves, and each a concrete change to brain.py or SKILL.md; "
        "whole reflection under 400 words. Advisory only.\n\n"
        "After the reflection, end with a line `SUMMARY:` followed by 1-3 lines starting `- `, each at "
        "most 20 words: the most important recommendations, for the bottom of the report.\n\n"
        "=== skill-reflection SKILL.md (your instructions) ===\n" + reflection_skill + "\n\n"
        "=== obsidian-weekly-brain SKILL.md (calling skill) ===\n" + own_skill + "\n\n"
        "=== STEPS ===\n" + "\n".join(steps) + "\n\n"
        "=== MEASURED METRICS ===\n" + "\n".join(
            _section_metrics(report, sections, one_thing, vault, ledger, new_predictions, today)) + "\n\n"
        "=== FRICTION (ERROR/WARNING lines from this run) ===\n"
        + ("\n".join(dict.fromkeys(friction)) or "(none)") + "\n\n"
        "=== PREVIOUS REFLECTIONS (recommendations only) ===\n" + ("\n\n".join(history) or "(none yet)") + "\n\n"
        "=== THIS RUN'S REPORT ===\n" + report
    )
    system = "You are a skill reviewer. You measure a run against its stated goals and recommend specific fixes."
    raw = claude_chat(system, prompt)
    if raw is None:
        raw = xai_chat(api_key, system, prompt, effort="medium")
    else:
        print("  [claude] Used for self-review")
    if not raw:
        return "", ""
    full, _, summary = raw.partition("SUMMARY:")
    bullets = [l.strip() for l in summary.splitlines() if l.strip().startswith("- ")][:3]
    link = f"[[Research/Reports/Skill Reflections/obsidian-weekly-brain-{today}|full reflection]]"
    short = ("\n".join(bullets) or "- No recommendations this week.") + f"\n\n_Advisory; see {link}._\n"
    return full.strip(), short


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

PASS_FUNCS = {
    "trend": pass_trend,
    "thesis": pass_thesis,
    "blindspot": pass_blindspot,
    "bridge": pass_bridge,
    "zeitgeist": pass_zeitgeist,
    "predict": pass_predict,
    "discover": pass_discover,
}


def main():
    parser = argparse.ArgumentParser(description="Obsidian Weekly Brain Digest")
    parser.add_argument("--pass", dest="single_pass", choices=PASS_NAMES, default=None,
                        help="Run only a single analysis pass")
    parser.add_argument("--dry-run", action="store_true",
                        help="Analyze but don't write report to vault")
    parser.add_argument("--weeks", type=int, default=4,
                        help="Lookback window in weeks (default: 4)")
    args = parser.parse_args()
    global _DRY_RUN
    _DRY_RUN = args.dry_run
    friction: list[str] = []
    sys.stdout = _FrictionTee(sys.stdout, friction)
    sys.stderr = _FrictionTee(sys.stderr, friction)

    today = datetime.now().strftime("%Y-%m-%d")
    print(f"=== Obsidian Weekly Brain Digest — {today} ===\n")

    # Load API key
    api_key = get_api_key()

    # Load vault
    vault = load_vault(weeks=args.weeks)

    # Determine which passes to run
    if args.single_pass:
        passes_to_run = [args.single_pass]
    else:
        passes_to_run = PASS_NAMES

    # Run passes
    sections = {}
    new_predictions = []

    for pass_name in passes_to_run:
        if pass_name == "cost":
            continue  # handled separately after other passes
        func = PASS_FUNCS.get(pass_name)
        if not func:
            continue
        try:
            result = func(vault, api_key)
            # pass_predict returns a tuple (text, predictions_list)
            if pass_name == "predict" and isinstance(result, tuple):
                sections[pass_name] = result[0]
                new_predictions = result[1]
            else:
                sections[pass_name] = result
        except Exception as e:
            print(f"  ERROR in {pass_name}: {e}", file=sys.stderr)
            sections[pass_name] = f"_Error during {pass_name} analysis: {e}_\n"

    # Synthesize "The One Thing" (only if multiple passes ran)
    one_thing = ""
    one_thing_ledger = None
    if len(sections) >= 3:
        try:
            one_thing, one_thing_ledger = synthesize_one_thing(api_key, sections)
        except Exception as e:
            print(f"  ERROR synthesizing One Thing: {e}", file=sys.stderr)
            one_thing = "_Could not synthesize — see individual sections below._"
    elif len(sections) == 1:
        one_thing = list(sections.values())[0][:300]

    # Pass 8: Cost Tracking
    run_all = not args.single_pass
    if "cost" in passes_to_run or run_all:
        print("\n[Pass 8/8] Cost Tracking...")
        try:
            cost_summary = track_weekly_costs(vault, today)
            sections["cost"] = cost_summary
        except Exception as e:
            print(f"  ERROR in cost tracking: {e}", file=sys.stderr)

    # Build report
    report = build_report(today, sections, one_thing, vault)
    report += build_report_part2(sections, vault)

    # Self-review last, so it sees the finished report (full runs only).
    reflection = ""
    if run_all:
        try:
            reflection, review = run_self_review(today, report, sections, one_thing, vault, friction, api_key,
                                                 one_thing_ledger, new_predictions)
            if review:
                report = report.replace("\n---\n\n> Generated from", f"\n## Self-Review 🔧\n\n{review}\n---\n\n> Generated from", 1)
        except Exception as e:
            print(f"  ERROR in self-review: {e}", file=sys.stderr)

    if args.dry_run:
        print("\n--- DRY RUN — Report preview ---\n")
        print(report)
        print("--- End of dry run ---")
        if reflection:
            print("\n--- Self-review (not written) ---\n" + reflection)
    else:
        # Write report to vault
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        report_path = REPORTS_DIR / f"weekly-brain-{today}.md"
        report_path.write_text(report, encoding="utf-8")
        print(f"\n  Report written to: {report_path}")
        if reflection:
            REFLECTIONS_DIR.mkdir(parents=True, exist_ok=True)
            rp = REFLECTIONS_DIR / f"obsidian-weekly-brain-{today}.md"
            rp.write_text("---\ntype: skill-reflection\nskill: obsidian-weekly-brain\n"
                          f"date: {today}\ntags: [skill-reflection]\n---\n\n"
                          f"# SKILL REFLECTION — obsidian-weekly-brain — {today}\n\n{reflection}\n", encoding="utf-8")
            print(f"  Self-review written to: {rp}")

        # Update predictions.json if anything changed (new, resolved, corroborated)
        if new_predictions or vault.get("_predictions_dirty"):
            all_predictions = vault["predictions"] + new_predictions
            PREDICTIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(PREDICTIONS_FILE, "w", encoding="utf-8") as f:
                json.dump(all_predictions, f, indent=2, ensure_ascii=False)
            print(f"  predictions.json: +{len(new_predictions)} new, {len(all_predictions)} total")

        if one_thing_ledger is not None:
            with open(ONE_THING_FILE, "w", encoding="utf-8") as f:
                json.dump(one_thing_ledger, f, indent=2, ensure_ascii=False)
            print(f"  one-thing.json: {len(one_thing_ledger)} asks tracked")

        # Append cost row to weekly-costs.md ledger
        if "cost" in sections:
            try:
                append_cost_ledger(today, sections["cost"])
            except Exception as e:
                print(f"  ERROR appending cost ledger: {e}", file=sys.stderr)

    print(f"\n=== Done. {len(sections)} passes completed. ===")


if __name__ == "__main__":
    main()
