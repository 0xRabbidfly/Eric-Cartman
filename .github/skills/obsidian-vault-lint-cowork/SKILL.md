---
name: obsidian-vault-lint-cowork
description: Cowork-native fork of obsidian-vault-lint. Weekly maintenance pipeline (broken-link cleanup, MOC coverage, alphabetical sort, xAI-assisted connection discovery, Topic-MOC proposals, plus a top-3 reading-recommendation phase that surfaces the newest Library notes matching your research interests) that runs without the Obsidian CLI dependency. Pure-Python over the vault's markdown filesystem — safe to invoke from a Cowork scheduled task in the Linux sandbox. Schedule weekly for a self-maintaining knowledge base.
argument-hint: "--dry-run | --phase N | --phase 3 --apply | --verbose"
user-invocable: true
disable-model-invocation: false
metadata:
  author: 0xrabbidfly
  version: "1.0.0-cowork"
  forked-from: obsidian-vault-lint v1.1.0
---

# obsidian-vault-lint-cowork

Cowork-native fork of `obsidian-vault-lint`. Same five phases, same logic, same output files — but no dependency on the Windows Obsidian binary, so it can run end-to-end inside a Cowork scheduled task.

## Why a fork

The original skill calls `obsidian.com` (Obsidian's Windows CLI) for every vault read/write/graph query. That works great under Windows Task Scheduler but cannot run in Cowork's Linux sandbox because the binary is a Windows `.exe`. This fork replaces the CLI with direct filesystem operations against the vault's `.md` files — same observable behavior, zero external binary dependencies (other than Python and optionally `git`).

## What runs in the Cowork sandbox

- Phase 1 — Inventory (read-only): orphan detection via wikilink graph walk, broken-link scan, dead-end detection, MOC coverage check, stale-Recently-Added detection, similar-tag detection
- Phase 2 — Autonomous fixes: tag renames + case/separator normalization, prune stale, add missing-to-MOC, alphabetical sort, reconcile per-bucket MOC pointer counts (broken wikilinks are report-only; the demote-to-plain-text behavior was removed as destructive)
- Phase 3 — Connection discovery: xAI API call for orphaned Library notes (requires `XAI_API_KEY` env var; `keyring` not used in sandbox)
- Phase 4 — MOC reorganization: dead-entry removal, intra-section dedup, Topic-MOC proposals for sections >12 entries, excluding the structural sections in `moc.NON_TOPIC_SECTIONS` (`Recently Added` and friends are read in place by Phase 1/2 and must stay inline)
- Phase 5 — Reading recommendations (read-only): ranks the newest `Research/Library` notes by how well their tags match your demonstrated research interests (tag frequency across the Library), favors unread notes, and emits the top 3. Written into the main report and a companion file `Research/Logs/vault-lint-YYYY-MM-DD-reading.md`
- Phase 6 — Report at `Research/Logs/vault-lint-YYYY-MM-DD.md`, then `git add -A && git commit` if a `.git` is present and `git` is on PATH (suppress with `--skip-git`)

## Configuration

| Env var | Default | Purpose |
|---------|---------|---------|
| `VAULT_PATH` | auto-discovered | Absolute path to the vault root. Auto-discovery checks: Windows `C:/Users/nuno_/Documents/Obsidian Vault`, then Linux sandbox mount `/sessions/*/mnt/Documents/Obsidian Vault`. In Cowork the vault mounts at `$HOME/mnt/Obsidian Vault` — set this explicitly rather than relying on discovery, and never hardcode a `/sessions/<id>/` path |
| `XAI_API_KEY` | unset | xAI key for Phase 3. If unset, Phase 3 is skipped with a warning |
| `XAI_MODEL` | `grok-3` | Model for connection scoring |

## Running in Cowork (read this first)

**Use `scripts/run_cowork.sh`. Do not call `lint.py` directly against the mounted vault.**

```bash
VAULT_PATH="$HOME/mnt/Obsidian Vault" scripts/run_cowork.sh
```

In a Cowork session the vault is reached through the desktop bridge, where each
file read costs ~30ms. Over 3,000+ notes a single read pass of the whole vault
costs ~40s, so the fewer passes the better — and a direct `lint.py` run against
the mount lands at ~155s, inside `device_bash`'s 180s cap but with little margin.

`run_cowork.sh` removes the margin problem: it mirrors the vault's `.md` files to
local disk in one bulk tar pass, runs the full lint there (**~5s**), then copies
back only the files that actually changed. Non-`.md` files are mirrored as
zero-byte placeholders so `inventory._is_attachment_link` still resolves
correctly without moving ~1.7GB of images and PDFs.

Measured on this vault (3,320 notes, 6,592 files):

| Invocation | Wall |
|---|---|
| `run_cowork.sh` (default) | **45s** — mirror 40s, lint 5s, sync-back ~0s |
| `run_cowork.sh --skip-mirror` | **6s** |
| `run_cowork.sh --commit` | **127s** — `git add -A` over the bridge is ~80s of it |
| `lint.py` direct against the mount | **155s** |

The sync-back only considers files written *after* a stamp file dropped just before
the lint runs (`find -newer`). It used to `cmp` all 3,320 mirrored notes against the
vault across the bridge, which cost ~60s to discover that one file had changed.

Flags: `--skip-mirror` (reuse the mirror at `$HOME/.vault-lint-mirror`),
`--dry-run` (change nothing), `--commit` (commit the real vault after syncing
back). Mirror location overridable via `MIRROR_PATH`.

Git auto-commit is off by default on this path and opt-in via `--commit`. It used
to be impossible rather than optional: the sandbox cannot delete files until the
user grants permission, so an interrupted `git commit` stranded `.git/index.lock`
and broke git for the desktop app. `lint._clear_stale_git_lock` now clears a
stale lock before and after committing, retries once when git itself reports the
lock is in the way (which also covers a lock whose mtime is skewed into the
future), and falls back to *moving* the lock into `_to_delete/` when it cannot be
deleted — a rename needs no delete permission. Under `run_cowork.sh` the lint
runs against the mirror, which has no `.git`, so Phase 6 skips the commit there
regardless.

Scheduled-task prompt: see `SCHEDULED-TASK-PROMPT.md` in this folder.

## Performance notes (2026-12-06)

One full read pass of the vault is the unit of cost here. The pipeline used to make
three of them plus an O(n²) comparison; it now makes one.

| Step | Before | After | How |
|------|--------|-------|-----|
| `Obsidian.tags()` | 45s | 0s | Tags are harvested during the graph pass, which already reads and code-strips every note. It also did its own two full read passes internally; now one, cached and shared process-wide. |
| `inventory._find_similar_tags` | 62s | ~1s | Was `SequenceMatcher.ratio()` over all 1.1M ordered tag pairs. Now: exact folded duplicates are grouped (ratio 1.0 by definition), then only distinct folded forms are compared, pruned by the length bound that makes the threshold unreachable and by `real_quick_ratio`/`quick_ratio` before paying for a real ratio. Verified to return an identical pair set. |
| Phase 2 tag pass | ~100s | ~0s | Opened all ~3.3k notes to find the ~25 carrying a mapped tag. The graph pass now records a tag → files index, so it opens only those. |
| `_vault_basenames` | 6s | 0s | Shares `Obsidian.all_filenames()` instead of walking the tree again. |
| **Phase 1 total** | **106s** | **46s** | |
| **Full pipeline (mounted vault)** | **timed out >165s** | **155s** | |
| **Full pipeline (local mirror)** | ~25s | **5s** | |

After Phase 2 renames tags, the cached counts are rebuilt by *remapping* them
(a rename moves occurrences from a variant key to its canonical key and changes
nothing else) rather than by invalidating the cache, which would force every later
phase to rebuild the graph.

## CLI usage

```bash
# From the vault root (or anywhere — VAULT_PATH env var or auto-discovery handles it):
python .github/skills/obsidian-vault-lint-cowork/scripts/lint.py
python .github/skills/obsidian-vault-lint-cowork/scripts/lint.py --dry-run
python .github/skills/obsidian-vault-lint-cowork/scripts/lint.py --phase 1
python .github/skills/obsidian-vault-lint-cowork/scripts/lint.py --phase 3 --apply
python .github/skills/obsidian-vault-lint-cowork/scripts/lint.py --phase 5          # reading recommendations only
python .github/skills/obsidian-vault-lint-cowork/scripts/lint.py --verbose
```

`recommend.py` is also runnable on its own for a quick reading list (supports `--top`, `--window`, `--verbose`):

```bash
python .github/skills/obsidian-vault-lint-cowork/scripts/recommend.py --top 3
```

## Scheduling via Cowork

This fork is designed to be triggered by a Cowork scheduled task. The task's prompt should:

1. Ensure `C:\Users\nuno_\Documents` is connected (`request_cowork_directory` if needed)
2. Ensure `Z:\Projects` is connected (so the script files are reachable)
3. Run the script via bash, reading the resulting report file
4. Post a summary in chat

A working scheduled-task setup ships with this fork; see the chat history when the fork was created, or the `Scheduled` sidebar entry `obsidian-vault-weekly-lint`.

## Vault constants

```python
MASTER_MOC_PATH = "Research/Library/00 MOC/\U0001f5fa️ MOC - Research Library.md"
LIBRARY_FOLDER  = "Research/Library"
MOC_FOLDER      = "Research/Library/00 MOC"
LOG_FOLDER      = "Research/Logs"
```

## Files

```
.github/skills/obsidian-vault-lint-cowork/
├── SKILL.md           — this file
└── scripts/
    ├── __init__.py    — package marker
    ├── obsidian.py    — pure-Python vault adapter (Cowork-native replacement for the Obsidian CLI wrapper)
    ├── lint.py        — main entry point (orchestrator)
    ├── inventory.py   — Phase 1: read-only vault health scan
    ├── fixes.py       — Phase 2: autonomous safe writes
    ├── connections.py — Phase 3: xAI-assisted link discovery
    ├── moc.py         — Phase 4: MOC dead-entry cleanup + proposals
    └── recommend.py   — Phase 5: top-3 reading recommendations (interest-ranked, read-only)
```

### Reading recommendations (Phase 5)

Interpretation locked with the user (2026-06-06): **interests = tag frequency across `Research/Library`** (no manual upkeep; adapts as tagging shifts), and the **candidate pool = the newest Library notes** (a fresh reading list), ranked by interest overlap with a boost for notes still marked `status: unread`. Tunables live at the top of `recommend.py`: `DEFAULT_TOP_N` (3), `DEFAULT_RECENT_WINDOW` (25 newest notes form the pool), `TOP_INTEREST_TAGS` (20), `UNREAD_BOOST` (1.3×). Note dates are resolved from frontmatter `date_saved` → `date_found` → `date`/`created` → a `YYYY-MM-DD` in the filename → file mtime.

### Tag normalization (Phase 2)

`RENAME_MAP` in `rename_tags.py` is a hand-curated list of exact synonym strings
(`ai-agents` → `agents`). Because it matches exact strings and nothing folded case,
duplicates that differ only in case or separators survived every run: `#MCP`/`#mcp`,
`#AI`/`#ai`, `#MachineLearning`/`#machine-learning`. They showed up as 100%-similar
pairs in the report week after week and were never merged. Obsidian treats tags as
case-insensitive for search, so these were already the same tag to the app while
appearing as two entries everywhere else.

`rename_tags.build_normalization_map()` now derives the missing half of the map from
whatever the vault actually contains. Tags are grouped by `normalization_key()`
(lowercased, `-` and `_` removed) and any group with more than one member is folded
to a single canonical form, chosen in this order:

1. an already-all-lowercase variant wins;
2. then the variant with the most separators, so `machine-learning` beats
   `MachineLearning` and `tesla-spacex-merger` beats `teslaspacex-merger`;
3. then the most-used variant;
4. then alphabetically, so the result is deterministic.

The winner is lowercased, which is what resolves a group where no variant is
already lowercase (`CHIKARA`/`Chikara` → `chikara`). Tags already covered by
`RENAME_MAP` are excluded — an explicit decision beats a mechanical fold — and the
canonical form is itself resolved through `RENAME_MAP`, so folding can never
reintroduce a tag the rename map exists to remove.

First run on this vault: 18 variants folded into 17 canonical tags, 39 tag
occurrences rewritten across 25 notes. The pass is idempotent — a second run finds
0 notes carrying a mapped tag.

**Semantic** near-duplicates (`agents`/`sub-agents`, `models`/`modal`,
`brain-computer-interface`/`brain-computer-interfaces`) are still never merged
automatically. They are reported for review, now sorted by ratio and labelled
`kind: "fuzzy"` to distinguish them from the `kind: "case"` folds.

### MOC pointer-count reconciliation (Phase 2)

Each folder section of the Master MOC carries a pointer line to its topic MOC with a declared note count:

```
See: [[📍 MOC - Crypto, Tokenomics]] — 39 notes
```

Nothing verified those numbers, so they drifted every time a note was added, moved or deleted, and the drift was logged as "known" run after run (reconciled by hand 2026-12-05: Agent Harnesses & Architecture 153→150, SDLC, Workflow & Strategy 59→60, Health & Longevity 6→5, Crypto, Tokenomics 40→39). `fixes._reconcile_moc_counts` now rewrites a drifted count in place and reports it as an autonomous fix, with the total under **MOC count drift** in the health metrics.

- The actual count comes from `inventory.bucket_note_counts`, derived from the same `content_notes` list as `library_note_count` — so the reconciliation can never disagree with the lint's own definition of a note. In particular **dot-prefixed files are not notes**: a leftover `.placeholder.md` is why `10 Crypto, Tokenomics` declared 40 against an actual 39.
- Sections are matched on the name **after** the numeric folder prefix (`10 Crypto, Tokenomics` → `Crypto, Tokenomics`), taken whole out of the wikilink so `&` and `,` in names survive.
- Nothing is ever created or guessed. A pointer whose section has no bucket folder, and a bucket with no pointer line, are both reported under **MOC Pointer Counts (Review Manually)** and left alone — several buckets (`05`, `08`, `11`, `12`) use a `Key notes:` list instead of a topic-MOC pointer by design, which `obsidian-linked-research` treats the same way.
- Idempotent: once counts agree, a second run reports `0 corrected` and writes nothing. `--dry-run` reports the drift without writing.

## Differences from the original

- No subprocess to `obsidian.com`. All vault operations are `pathlib` + `re`.
- `orphans()` / `unresolved` / `deadends` are computed from a wikilink graph built in memory by scanning all `.md` files once per run.
- Tag detection parses `#tag-name` patterns from note content (excludes fenced code blocks).
- Git commit uses `git` from PATH, not the hardcoded Windows path.
- `keyring` is optional. If unavailable, Phase 3 reads `XAI_API_KEY` from env only.
- Default vault path auto-discovers between Windows and Linux-sandbox locations.

The phase logic itself — what counts as a stale entry, how MOC sections are sorted, how the xAI prompt is composed — is unchanged.

This fork additionally adds a **reading-recommendation phase** (Phase 5) that does not exist in the original skill; the original's Phase 5 (Report) is Phase 6 here.
