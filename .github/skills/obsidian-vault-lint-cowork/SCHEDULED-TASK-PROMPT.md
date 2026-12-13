# Scheduled-task prompt — "Obsidian vault weekly lint"

Task id `trig_018cioc4puXmfKkTEouSh3he` · `CRON_TZ=America/Toronto 0 7 * * 0` (Sundays 07:00 Toronto)

Replacement prompt, drafted 2026-11-29, revised 2026-12-06, **revised 2026-12-13**. Paste everything
between the fences into the task's prompt field.

This draft was never applied: the 2026-12-06 run was still the old prompt, with its
`timeout 42` against the mounted vault. That run confirmed both predictions — the
full pipeline was killed with no output, and the git auto-commit timed out and
stranded `.git/index.lock`. The 2026-12-06 revision reflects the fixes made that
day: the pipeline is ~3x faster, the lock failure is handled rather than avoided,
and Phase 2 now folds case/separator tag duplicates (the user asked for this
explicitly, reversing the "report only" line in the 2026-11-29 draft).

Still not applied as of 2026-12-13: that run used the old prompt again (no `request_cowork_directory` tool, wrong vault path, `timeout 42`), so the first full run timed out and had to be recovered by hand. 2026-12-13 revision: never background the run (see step 2), the 15 broken links were fixed (steady state is now 0), and five singular/plural tag merges the user approved were added to `RENAME_MAP`.

A session set to skip all approvals cannot update a device-bound task's prompt itself,
so this has to be pasted by hand (or asked for in a fresh conversation).

```markdown
Run the weekly Obsidian vault lint using the Cowork-native fork.

Vault: C:\Users\nuno_\Documents\Obsidian Vault
Skill (fork): Z:\Projects\Eric-Cartman\.github\skills\obsidian-vault-lint-cowork

## Continuation rule (do not bail)
This task always runs to completion. If the harness sends "Continue from where you left off" or any similar continuation prompt, NEVER answer "No response requested" or stop — resume the next unfinished step below. The job is done only after the step-5 summary is posted AND a PushNotification is sent. If you must stop early for a real blocker, write a one-line reason in chat and send the notification anyway.

## 1. Find the mounts
The folders are already attached to this task — do NOT request folder access, and there is no `request_cowork_directory` tool.

Work through `mcp__remote-devices__device_bash`. Connected folders mount under `$HOME/mnt/`:
  ls $HOME/mnt/
Expect `Obsidian Vault` and `Projects`. So:
  VAULT="$HOME/mnt/Obsidian Vault"
  SKILL="$HOME/mnt/Projects/Eric-Cartman/.github/skills/obsidian-vault-lint-cowork"
Always derive these from `$HOME` at runtime. NEVER hardcode a `/sessions/<id>/` path from an earlier transcript — the id changes every session.

## 2. Run the lint
  VAULT_PATH="$VAULT" "$SKILL/scripts/run_cowork.sh"

That is the whole run: **~45s**, comfortably inside device_bash's 180s cap. Give the call a generous `timeout_ms` (e.g. 178000) anyway. Run it in the foreground: each device_bash call is a fresh shell, and anything started with `nohup ... &` is killed the moment the call returns (2026-12-13 lost a half-built mirror that way). If the mirror step itself ever runs out of time, build it resumably — copy only the .md files not yet in `$HOME/.vault-lint-mirror`, stopping after ~160s and repeating until the count matches the vault — then create the non-.md placeholders and run with `--skip-mirror`. The mirror copy is ~40s of it; the lint itself takes ~5s. Add `--commit` and it becomes ~127s, because `git add -A` across the bridge costs ~80s.

Prefer `run_cowork.sh` over calling `lint.py` directly against `$VAULT`. Reading the vault through the desktop bridge costs ~30ms per file, so every full read pass of the 3,000+ notes costs ~40s. `run_cowork.sh` mirrors the vault's .md files to local disk in one bulk tar pass, runs the lint there, and copies back only the files that changed. Non-.md files are mirrored as zero-byte placeholders so attachment-link filtering stays correct without moving 1.7GB of attachments. Flags: `--skip-mirror` (reuse the existing mirror, ~6s total), `--dry-run`, `--commit`.

A direct run against `$VAULT` now also works — ~155s since the 2026-12-06 optimizations — but it leaves little margin under the 180s cap. Use it only to diagnose something mirror-specific.

If the run exits non-zero or prints no "Report saved to:" line, re-run with `--skip-mirror`, or invoke `lint.py --phase N` against the mirror at `$HOME/.vault-lint-mirror` for individual phases. Every phase banner now prints elapsed time (`=== Phase 1: Inventory ===  [t+0s]`), so a killed run shows how far it got. If you do have to run phases separately, the report is Phase 6 and needs Phase 1's in-process inventory — synthesize it with `lint._build_report(run_date, inv, fix_result, moc_result, [], rec_result)` rather than leaving no report behind.

Phase 3 skips cleanly when XAI_API_KEY isn't set — that is expected, not an error.

Git auto-commit: under `run_cowork.sh` the lint runs against the mirror, which has no `.git`, so Phase 6 skips the commit. Pass `--commit` to commit the real vault after the sync-back. This is now safe — `lint._clear_stale_git_lock` clears a stale `.git/index.lock` before and after the commit, retries once when git itself reports the lock is in the way, and falls back to *moving* the lock into `_to_delete/` when it cannot be deleted (a rename needs no delete permission). Do not request delete permission on an unattended run just to clear a lock; the fallback handles it.

**Scoping (unchanged):**
- Orphan count is scoped to `Research/Library/` only. 20+ years of migrated OneNote material lives in `Personal - Nuno/` and is intentionally unlinked. Daily notes in `Research/Dailies/` are orphans and dead-ends by design.
- Broken-link count is scoped to `Research/Library/`, `Research/Reports/`, `Research/Logs/`. The ~7,000 unresolved links in `Podcasts/` are aspirational importer stubs, not bugs.
- Broken links are report-only; Phase 2 does not strip brackets (that was destructive).
- The report shows both the scoped count and the filtered noise count.

## 3. Read the report
  cat "$VAULT/Research/Logs/vault-lint-$(date +%Y-%m-%d).md"
Plus any companion files from today: `...-connections.md`, `...-moc-proposals.md`.

## 4. Apply proposals autonomously (no permission needed)
The user has authorized proactive changes. Make them without asking.

**MOC proposals (Phase 4).** For each Topic MOC proposed:
- Before applying, check whether the section is structural. A section that other phases read in place must stay inline in the Master MOC — `Recently Added` is read by `inventory._find_stale_recently_added` and pruned by `fixes.apply_fixes`, so extracting it breaks Phase 2. `moc.py` now has a `NON_TOPIC_SECTIONS` guard covering these, so such a proposal should no longer appear; if one does, skip it and say why.
- If the Topic MOC already exists in `Research/Library/00 MOC/` (pattern `MOC - <Section Name>.md` with the pin emoji prefix), MERGE: append only entries not already present, preserve existing ones, never overwrite. Update the `*Last updated:*` footer **only if entries actually changed**.
- If it doesn't exist, create it with a header, a parent link to the Research Library master MOC, the full entry list from the Master MOC section, and a `*Last updated: YYYY-MM-DD*` footer.
- In the Master MOC, replace the section's inline entry list with one `See:` line pointing at the Topic MOC plus `— N notes`, N = the Topic MOC's note total excluding `Podcasts/...` entries. Keep the section heading and its "Use for ..." description. Leave one blank line before and after the `See:` line.
- Add/update the entry in the Master MOC's `## Topic MOCs` section and `### 00 MOC` subsection.
- Match by section name, not by the proposal's suggested path: the proposal strips punctuation (e.g. "01 Agent Harnesses  Architecture"), while the canonical file drops the number prefix and keeps the ampersand ("MOC - Agent Harnesses & Architecture.md").
- If every proposed entry already exists in the Topic MOC, the Master MOC section was re-inlined in error — collapse it to the `See:` pointer and add nothing.

**Connection suggestions (Phase 3):** if a connections file exists, run `VAULT_PATH="$HOME/.vault-lint-mirror" python3 "$SKILL/scripts/lint.py" --phase 3 --apply`, then copy changed notes back. If XAI_API_KEY is unset, skip silently.

**Tag normalization (Phase 2, automatic since 2026-12-06):** case and separator duplicates ARE now merged automatically — `#MCP`→`#mcp`, `#AI`→`#ai`, `#MachineLearning`→`#machine-learning`. Obsidian already treats these as one tag, the map is derived from the vault's own tag list, and the pass is idempotent. Nothing to do here; just report what it folded.

**Similar tags:** do NOT auto-merge the *semantic* pairs (`agents`/`sub-agents`, `models`/`modal`, most singular/plural pairs). Report only — that part of the taxonomy is the user's call. Merges the user has approved go into `RENAME_MAP` in `scripts/rename_tags.py`, and Phase 2 applies them from then on (2026-12-13: `open-weights-models`, `brain-computer-interface`, `neocloud`, `virtual-cell`, `tpu`). If a 100%-ratio case pair still appears in the report, the normalization pass did not run or did not take; say so rather than merging by hand.

## 5. Post a six-section summary in chat
1. Vault health snapshot — orphans, broken wikilinks, missing-from-MOC, similar-tag pairs, dead-ends, Library note count
2. Fixes applied (Phase 2 + Phase 4 + anything from step 4)
3. Connection suggestions — auto-applied vs deferred
4. MOC proposals — created/synced/skipped, with resulting note counts
5. Similar tags — up to 10 highest-ratio pairs (review-only)
6. Errors / skipped phases — exact stderr

Keep it scannable; the user reads this Sunday morning. Then send a PushNotification with the summary wrapped in routine_summary tags — lead with the single most important sentence. Nobody is watching the session, so the notification is how the run reaches them. If the week was entirely clean and nothing needed fixing, a short notification is still fine for this task.

## Known-fixed defects (2026-12-06) — don't re-diagnose
1. **The pipeline could not finish.** Phase 1 took 106s of a ~165s budget: `Obsidian.tags()` made two full read passes of its own (45s) on top of the graph's, `_find_similar_tags` ran SequenceMatcher over all 1.1M tag pairs (62s), and `_vault_basenames` walked the tree a third time. Tags and filenames are now harvested during the single graph pass; similarity groups folded duplicates and prunes the rest. Phase 1 is 46s, the full mounted run 155s, the mirrored run 5s.
2. **The Phase 2 tag pass opened all ~3.3k notes** to find the ~25 carrying a mapped tag. The graph pass records a tag → files index; the pass now opens only those.
3. **Git auto-commit stranded `.git/index.lock`.** Its internal timeout was 30s, which a `git add -A` over this vault exceeds; the killed process left the lock, and every later git command failed with "File exists". Timeout raised to 120s, with stale-lock clearing before/after, a retry when git reports the lock, and a move-aside fallback. Two older stranded locks are still parked in `_to_delete/` from previous weeks.
4. **13 of 28 "broken links" were a parser bug.** Inside a Markdown table the pipe of `[[note|alias]]` must be escaped as `[[note\|alias]]`; the backslash landed at the end of the captured target, so every wikilink in a table read as a link to a note named `note\` — counted broken, while the real note lost an incoming link and drifted toward looking orphaned. `obsidian.clean_link_target()` is now the single target cleaner used by the graph, inventory, moc and fixes. Scoped broken links: 28 → 15, all 15 genuine.
5. **Tag renames never reached the report.** Phase 2 printed them to stdout only, so a run that renamed tags showed "Autonomous Changes: None". They are now a `fix_result.changes` entry.

## Known-fixed defects (2026-11-29) — don't re-diagnose
1. `inventory._WIKILINK_RE` couldn't match aliases containing square brackets, so those notes looked missing from the MOC and Phase 2 re-inlined the same 13 `ainews-*` notes into the Master MOC every week. Regex widened.
2. `Recently Added` was proposed as a Topic MOC candidate; `NON_TOPIC_SECTIONS` guard added in `moc.py`.
3. `recommend._note_title` fell back to the raw slug for 87% of the Library (407/465 notes have no H1 and no frontmatter `title:`). It now resolves frontmatter `title:` then H1 then the curated wikilink alias harvested from `00 MOC/` then a title-cased slug.

Expected steady state (as of 2026-12-13): orphans 0, missing-from-MOC 0, Topic MOC candidates 0, **0** scoped broken links (all 15 fixed by hand 2026-12-13; any new one is from a recently added note), ~72 dead-ends, ~507 Library notes, ~726 similar tag pairs of which **0 are case duplicates**, MOC count drift 0. A jump in missing-from-MOC, a reappearing Topic MOC proposal, or any case-duplicate pair reappearing means something regressed — investigate rather than just applying it.

The four Library buckets without a `See: ... — N notes` pointer (`Economics`, `Knowledge, RAG & Memory`, `Org Design & AI Transformation`, `UI & Product Design`) are expected: they are all under the 12-entry Topic MOC threshold and keep their entries inline. The warning is informational — do not create Topic MOCs for them.
```
