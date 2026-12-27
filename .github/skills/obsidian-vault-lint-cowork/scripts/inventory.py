"""Phase 1 - Inventory: read-only vault health scan."""
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime
from difflib import SequenceMatcher
from pathlib import Path

_SCRIPT_DIR = Path(__file__).parent.resolve()
sys.path.insert(0, str(_SCRIPT_DIR))
from obsidian import Obsidian, _SKIP_DIRS, clean_link_target

MASTER_MOC_PATH = "Research/Library/00 MOC/\U0001f5fa️ MOC - Research Library.md"
LIBRARY_FOLDER = "Research/Library"
MOC_FOLDER = "Research/Library/00 MOC"
LOG_FOLDER = "Research/Logs"

# Scoping: which folders' broken-link and orphan counts should be reported.
# Other folders are intentionally noisy:
#   - "Personal - Nuno/" - OneNote migration; user does not want forced linking here
#   - "Podcasts/" - importer creates aspirational stubs like [[Companies/Anthropic]]
#   - "Research/Dailies/" - daily notes; orphan by design
# Set to None to disable filtering for that metric.
ORPHAN_SCOPE_FOLDERS = (LIBRARY_FOLDER,)
BROKEN_LINK_SCOPE_FOLDERS = (LIBRARY_FOLDER, "Research/Reports", "Research/Logs")

# Wikilink targets ending in these extensions are attachments, not note links.
# The underlying graph builder only indexes .md files, so attachment links would
# otherwise always appear as "unresolved" even when the file exists.
_ATTACHMENT_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp",
    ".pdf", ".mp4", ".mov", ".webm", ".mp3", ".wav", ".m4a",
    ".xlsx", ".xls", ".docx", ".doc", ".pptx", ".ppt",
    ".zip", ".csv", ".json",
}

# Library bucket folder: "10 Crypto, Tokenomics" -> prefix "10", section "Crypto, Tokenomics".
# The Master MOC's pointer lines name sections WITHOUT the numeric prefix, so the
# section name is what the two sides are matched on.
_BUCKET_DIR_RE = re.compile(r"^(\d+)\s+(.+)$")

_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")
# NOTE: the alias part must tolerate square brackets (e.g. "[[slug|[AINews] Title]]"),
# otherwise those links are invisible and the notes get re-added to the Master MOC every run.
_WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|(?:[^\[\]]|\[[^\[\]]*\])*)?\]\]")
_SECTION_RE = re.compile(r"^(#+)\s+(.+)$")


REFLECTIONS_FOLDER = "Research/Reports/Skill Reflections"


def misplaced_note(path: str):
    """Return where a note belongs if `path` breaks the vault layout, else None.

    Keep in step with "Where Notes Go" in the obsidian skill's SKILL.md, and with obsidian/scripts/obsidian.py.
    """
    rel = path.replace("\\", "/").strip("/")
    name = rel.rsplit("/", 1)[-1]
    stem = name[:-3] if name.lower().endswith(".md") else name
    low = rel.lower()
    m = re.match(r"gmail-daily-briefing-(\d{4})-(\d{2})-\d{2}", stem)
    if m:
        want = f"Research/Dailies/{m[1]}/{m[2]}"
        return None if rel == f"{want}/{name}" else f"{want}/{name}"
    if low.startswith("agent memories/") or (
        stem.startswith("reflection-") and not rel.startswith(REFLECTIONS_FOLDER + "/")
    ):
        return f"{REFLECTIONS_FOLDER}/{name}"
    if low.startswith("research/library/") and not re.match(
        r"Research/Library/\d{2} [^/]+/[^/]+$", rel
    ):
        return f"Research/Library/<NN bucket>/{name}"
    return None


@dataclass
class InventoryResult:
    misplaced: list = field(default_factory=list)
    orphans: list = field(default_factory=list)
    broken_links: list = field(default_factory=list)
    deadend_research: list = field(default_factory=list)
    missing_from_moc: list = field(default_factory=list)
    stale_recently_added: list = field(default_factory=list)
    similar_tags: list = field(default_factory=list)
    # Section name (no numeric prefix) -> content-note count for that Library bucket.
    # Consumed by fixes._reconcile_moc_counts; counted from the same `content_notes`
    # list as library_note_count so the two can never disagree about what a note is.
    bucket_note_counts: dict = field(default_factory=dict)
    library_note_count: int = 0
    orphan_count: int = 0
    deadend_count: int = 0
    orphans_unscoped_count: int = 0
    broken_links_unscoped_count: int = 0


def _in_scope(path: str, scope_folders) -> bool:
    if scope_folders is None:
        return True
    return any(path.startswith(folder.rstrip("/") + "/") for folder in scope_folders)


_VAULT_BASENAMES_CACHE: dict = {}


def _vault_basenames(vault_path: Path) -> set:
    """Set of every filename in the vault, walked once per vault path and cached.

    Replaces a per-link `rglob` (which walked the entire tree once for every
    broken attachment link — O(links x tree) and the dominant cost on large
    vaults). Building the set once is O(tree); lookups are then O(1).

    Delegates to Obsidian.all_filenames(), whose cache is shared process-wide, so
    the walk happens at most once per run instead of once per phase.
    """
    key = str(vault_path)
    cached = _VAULT_BASENAMES_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        names = Obsidian().all_filenames()
    except Exception:
        names = set()
        for root, dirs, files in os.walk(vault_path):
            dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
            names.update(files)
    _VAULT_BASENAMES_CACHE[key] = names
    return names


def _is_attachment_link(link: str, vault_path: Path) -> bool:
    """Return True if `link` is an attachment reference whose target file exists in the vault."""
    ext = os.path.splitext(link)[1].lower()
    if ext not in _ATTACHMENT_EXTS:
        return False
    return os.path.basename(link) in _vault_basenames(vault_path)


def collect_inventory(stale_days: int = 7, verbose: bool = False) -> InventoryResult:
    ob = Obsidian()
    result = InventoryResult()

    if verbose:
        print("[inventory] Collecting orphans...")
    orphan_lines = ob.orphans().lines()
    result.orphans_unscoped_count = len(orphan_lines)
    result.orphans = [o for o in orphan_lines if _in_scope(o, ORPHAN_SCOPE_FOLDERS)]
    result.orphan_count = len(result.orphans)

    if verbose:
        print(f"[inventory] Orphans (scoped): {result.orphan_count} / {result.orphans_unscoped_count} unscoped")
        print("[inventory] Collecting library notes...")

    result.misplaced = [
        (n, want) for n in ob.files(ext="md").lines()
        if not n.rsplit("/", 1)[-1].startswith(".") and (want := misplaced_note(n))
    ]

    library_notes = ob.files(folder=LIBRARY_FOLDER, ext="md").lines()
    content_notes = [
        n for n in library_notes
        # A dot-prefixed file is not a note. A leftover `.placeholder.md` left behind in
        # a bucket would otherwise inflate this count AND the Master MOC's per-bucket
        # pointer counts - that file is exactly why the `10 Crypto, Tokenomics` pointer
        # read 40 against an actual 39. Phase 2 reconciles those pointers against
        # `bucket_note_counts` below, which is derived from this same list.
        if not n.startswith(MOC_FOLDER) and not n.rsplit("/", 1)[-1].startswith(".")
    ]
    result.library_note_count = len(content_notes)
    result.bucket_note_counts = _collect_bucket_counts(ob, content_notes)
    content_slugs = {n.rsplit("/", 1)[-1].replace(".md", ""): n for n in content_notes}

    if verbose:
        print(f"[inventory] Library notes: {result.library_note_count}")
        print(f"[inventory] Library buckets: {len(result.bucket_note_counts)}")
        print("[inventory] Checking Master MOC coverage...")

    try:
        moc_content = ob.read(path=MASTER_MOC_PATH)
        # Coverage: a Library note is "in the MOC system" if any file in the
        # 00 MOC folder references it (Master MOC OR any Topic MOC).
        all_moc_slugs = set()
        for moc_path in ob.files(folder=MOC_FOLDER, ext="md").lines():
            try:
                all_moc_slugs |= _extract_wikilink_slugs(ob.read(path=moc_path))
            except Exception:
                pass
        result.missing_from_moc = [
            path for slug, path in content_slugs.items() if slug not in all_moc_slugs
        ]
        result.stale_recently_added = _find_stale_recently_added(moc_content, stale_days)
    except Exception as e:
        print(f"[inventory] Could not read Master MOC: {e}", file=sys.stderr)

    if verbose:
        print(f"[inventory] Missing from MOC: {len(result.missing_from_moc)}")
        print("[inventory] Collecting broken links...")

    unresolved_text = ob.unresolved(verbose=True).text
    all_broken = _parse_unresolved(unresolved_text)
    # Filter out attachment links that actually resolve to a file (graph only indexes .md)
    vault_root = Path(ob.vault_path)
    all_broken = [b for b in all_broken if not _is_attachment_link(b["link"], vault_root)]
    result.broken_links_unscoped_count = len(all_broken)
    result.broken_links = [b for b in all_broken if _in_scope(b["file"], BROKEN_LINK_SCOPE_FOLDERS)]

    if verbose:
        print(f"[inventory] Broken links (scoped): {len(result.broken_links)} / {result.broken_links_unscoped_count} unscoped")
        print("[inventory] Collecting dead-ends in Research/...")

    deadend_lines = ob.deadends().lines()
    result.deadend_research = [n for n in deadend_lines if n.startswith("Research/")]
    result.deadend_count = len(result.deadend_research)

    if verbose:
        print(f"[inventory] Dead-ends in Research: {result.deadend_count}")
        print("[inventory] Checking tag similarity...")

    result.similar_tags = _find_similar_tags(ob)

    if verbose:
        print(f"[inventory] Similar tag pairs: {len(result.similar_tags)}")

    return result


def _collect_bucket_counts(ob: Obsidian, content_notes: list) -> dict:
    """Content-note count per `Research/Library/<NN> <Section>/` bucket.

    Keyed by the section name with the numeric prefix stripped, because that is how
    the Master MOC's pointer lines name a bucket:

        See: [[\U0001f4cd MOC - Crypto, Tokenomics]] — 39 notes

    Every bucket directory gets an entry (even an empty one), so Phase 2 can tell a
    pointer whose section has no bucket from a bucket that has no pointer. `00 MOC`
    is not a content bucket and is excluded, matching fixes._add_missing_to_moc.

    Counts come from `content_notes`, so the definition of a note is inventory's own:
    `.md`, outside `00 MOC`, not dot-prefixed. Only files at the top level of a bucket
    are counted - buckets are flat today, and a nested note would belong to whatever
    structure introduced it rather than silently to the parent bucket's pointer.
    """
    counts: dict = {}
    library_root = Path(ob.vault_path) / LIBRARY_FOLDER
    try:
        bucket_dirs = sorted(p.name for p in library_root.iterdir() if p.is_dir())
    except OSError as e:
        print(f"[inventory] Could not list Library buckets: {e}", file=sys.stderr)
        return counts

    section_by_folder = {}
    for name in bucket_dirs:
        if name.startswith("00"):
            continue
        m = _BUCKET_DIR_RE.match(name)
        if not m:
            continue
        section = m.group(2).strip()
        section_by_folder[name] = section
        counts[section] = 0

    for path in content_notes:
        parts = path.split("/")
        if len(parts) != 4 or parts[:2] != ["Research", "Library"]:
            continue
        section = section_by_folder.get(parts[2])
        if section is not None:
            counts[section] += 1

    return counts


def _extract_wikilink_slugs(content: str) -> set:
    """Note names a MOC file points at. Uses the same target cleaner as the graph,
    so a MOC entry written inside a table is not read as a different note."""
    return {
        t for t in (clean_link_target(m.group(1).strip())
                    for m in _WIKILINK_RE.finditer(content))
        if t
    }


def _find_stale_recently_added(moc_content: str, stale_days: int) -> list:
    stale = []
    lines = moc_content.splitlines()
    in_recently_added = False
    today = date.today()

    for i, line in enumerate(lines):
        if re.match(r"^#+\s+Recently Added", line, re.IGNORECASE):
            in_recently_added = True
            continue
        if in_recently_added and re.match(r"^#+\s+", line):
            break
        if not in_recently_added:
            continue

        link_match = _WIKILINK_RE.search(line)
        if not link_match:
            continue
        date_match = _DATE_RE.search(line)
        if not date_match:
            continue

        slug = link_match.group(1).strip()
        try:
            entry_date = datetime.strptime(date_match.group(1), "%Y-%m-%d").date()
        except ValueError:
            continue
        age_days = (today - entry_date).days

        if age_days > stale_days:
            stale.append({
                "line_index": i,
                "slug": slug,
                "date": str(entry_date),
                "age_days": age_days,
                "raw_line": line,
            })

    return stale


def _parse_unresolved(text: str) -> list:
    broken = []
    current_file = None
    for line in text.splitlines():
        if not line.strip():
            continue
        if not (line.startswith(" ") or line.startswith("\t")):
            current_file = line.strip()
        else:
            link = line.strip()
            if link and current_file:
                broken.append({"file": current_file, "link": link})
    return broken


SIMILAR_TAG_THRESHOLD = 0.7


def tag_norm_key(tag: str) -> str:
    """Fold a tag to the form used for similarity grouping: case + separators."""
    return tag.lower().replace("-", "").replace("_", "").replace("#", "")


def _find_similar_tags(ob: Obsidian) -> list:
    """Tag pairs worth a human look, each tagged with WHY it is a pair.

    `kind` is "case" when the two tags are the same word once case and separators
    are folded (`MCP`/`mcp`, `MachineLearning`/`machine-learning`) - those are
    duplicates, and Phase 2's normalization pass merges them. "fuzzy" pairs are
    merely similar (`agents`/`sub-agents`) and always need judgment.

    The old implementation ran SequenceMatcher.ratio() over every ordered pair of
    tag names - 1508 tags = 1.1M comparisons, 61s, the single largest cost in the
    whole pipeline. This version groups exact folded duplicates first (no ratio
    needed, they are 1.0 by definition), then compares only distinct folded forms,
    pruning by the length bound that makes the threshold unreachable and by
    SequenceMatcher's own cheap upper bounds before paying for a real ratio.
    """
    tag_names = []
    for line in ob.tags(sort="count", format="tsv").lines():
        parts = line.split("\t")
        if parts and parts[0].strip():
            tag_names.append(parts[0].strip())

    groups: dict = {}
    for t in tag_names:
        groups.setdefault(tag_norm_key(t), []).append(t)

    similar = []
    # Exact duplicates after folding: every pair within a group.
    for members in groups.values():
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                similar.append({
                    "t1": members[i], "t2": members[j], "ratio": 1.0, "kind": "case",
                })

    # Near-misses between distinct folded forms.
    thresh = SIMILAR_TAG_THRESHOLD
    keys = sorted(groups)
    sm = SequenceMatcher(None, "", "", autojunk=False)
    for i, k1 in enumerate(keys):
        l1 = len(k1)
        sm.set_seq1(k1)
        for k2 in keys[i + 1:]:
            l2 = len(k2)
            # ratio = 2*matches/(l1+l2) <= 2*min(l1,l2)/(l1+l2); skip when that
            # ceiling is already at or below the threshold.
            if 2 * min(l1, l2) <= thresh * (l1 + l2):
                continue
            sm.set_seq2(k2)
            if sm.real_quick_ratio() <= thresh or sm.quick_ratio() <= thresh:
                continue
            ratio = sm.ratio()
            if ratio > thresh:
                similar.append({
                    "t1": groups[k1][0], "t2": groups[k2][0],
                    "ratio": ratio, "kind": "fuzzy",
                })

    similar.sort(key=lambda p: -p["ratio"])
    return similar
