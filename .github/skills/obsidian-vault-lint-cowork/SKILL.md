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
- Phase 2 — Autonomous fixes: prune stale, add missing-to-MOC, alphabetical sort, reconcile per-bucket MOC pointer counts (broken wikilinks are report-only; the demote-to-plain-text behavior was removed as destructive)
- Phase 3 — Connection discovery: xAI API call for orphaned Library notes (requires `XAI_API_KEY` env var; `keyring` not used in sandbox)
- Phase 4 — MOC reorganization: dead-entry removal, intra-section dedup, Topic-MOC proposals for sections >12 entries, excluding the structural sections in `moc.NON_TOPIC_SECTIONS` (`Recently Added` and friends are read in place by Phase 1/2 and must stay inline)
- Phase 5 — Reading recommendations (read-only): ranks the newest `Research/Library` notes by how well their tags match your demonstrated research interests (tag frequency across the Library), favors unread notes, and emits the top 3. Written into the main report and a companion file `Research/Logs/vault-lint-YYYY-MM-DD-reading.md`
- Phase 6 — Report at `Research/Logs/vault-lint-YYYY-MM-DD.md`, then `git add -A && git commit` if a `.git` is present and `git` is on PATH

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
file read costs ~30ms. Over 3,000+ notes that means ~170s for one inventory pass
and ~97s for the tag-rename pass, so a direct `lint.py` run cannot finish inside
`device_bash`'s 180s per-call cap — it dies partway through Phase 2.

`run_cowork.sh` works around that: it mirrors the vault's `.md` files to local
disk in one bulk tar pass (~55s), runs the full lint there (~25s instead of
~170s), then copies back only the files that actually changed. Non-`.md` files
are mirrored as zero-byte placeholders so `inventory._is_attachment_link` still
resolves correctly without moving ~1.7GB of images and PDFs. Total ~90s.

Flags: `--skip-mirror` (reuse the mirror at `$HOME/.vault-lint-mirror`),
`--dry-run` (change nothing). Mirror location overridable via `MIRROR_PATH`.

Git auto-commit is intentionally suppressed on this path: the Cowork sandbox
cannot delete files, so `git commit` strands `.git/index.lock` and breaks git
for the desktop app. Commit the vault by hand.

Scheduled-task prompt: see `SCHEDULED-TASK-PROMPT.md` in this folder.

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
