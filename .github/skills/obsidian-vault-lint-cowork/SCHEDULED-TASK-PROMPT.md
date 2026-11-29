# Scheduled-task prompt — "Obsidian vault weekly lint"

Task id `trig_018cioc4puXmfKkTEouSh3he` · `CRON_TZ=America/Toronto 0 7 * * 0` (Sundays 07:00 Toronto)

Replacement prompt, drafted 2026-11-29. The old prompt used `timeout 42` against the
mounted vault, which cannot finish — the tag pass alone needs ~97s across the bridge.
Paste everything between the fences into the task's prompt field.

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

That is the whole run. It takes ~90s, which fits inside device_bash's 180s cap — give the call a generous `timeout_ms` (e.g. 178000).

Do NOT call `lint.py` directly against `$VAULT`. Reading the vault through the desktop bridge costs ~30ms per file, so one inventory pass over 3,000+ notes takes ~170s and the tag pass ~97s — a direct run cannot finish in one call. `run_cowork.sh` mirrors the vault's .md files to local disk (bulk tar, ~55s), runs the full lint there (~25s), and copies back only the files that changed. Non-.md files are mirrored as zero-byte placeholders so attachment-link filtering stays correct without moving 1.7GB of attachments. Flags: `--skip-mirror` to reuse the existing mirror, `--dry-run` to change nothing.

If it exits non-zero or prints no "Report saved to:" line, re-run with `--skip-mirror` and add `--phase N` handling by invoking `lint.py` against the mirror at `$HOME/.vault-lint-mirror` directly. Do not fall back to running against `$VAULT`.

Phase 3 skips cleanly when XAI_API_KEY isn't set — that is expected, not an error.

Git auto-commit is intentionally disabled: this sandbox cannot delete files, so `git commit` would strand `.git/index.lock` and break git in the desktop app. Report it as skipped; never work around it by requesting delete permission on an unattended run.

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

**Similar tags:** do NOT auto-merge, even the 100%-ratio case variants (`mcp`/`MCP`, `ai`/`AI`). Report only — tag taxonomy is the user's call.

## 5. Post a six-section summary in chat
1. Vault health snapshot — orphans, broken wikilinks, missing-from-MOC, similar-tag pairs, dead-ends, Library note count
2. Fixes applied (Phase 2 + Phase 4 + anything from step 4)
3. Connection suggestions — auto-applied vs deferred
4. MOC proposals — created/synced/skipped, with resulting note counts
5. Similar tags — up to 10 highest-ratio pairs (review-only)
6. Errors / skipped phases — exact stderr

Keep it scannable; the user reads this Sunday morning. Then send a PushNotification with the summary wrapped in routine_summary tags — lead with the single most important sentence. Nobody is watching the session, so the notification is how the run reaches them. If the week was entirely clean and nothing needed fixing, a short notification is still fine for this task.

## Known-fixed defects (2026-11-29) — don't re-diagnose
1. `inventory._WIKILINK_RE` couldn't match aliases containing square brackets, so those notes looked missing from the MOC and Phase 2 re-inlined the same 13 `ainews-*` notes into the Master MOC every week. Regex widened.
2. `Recently Added` was proposed as a Topic MOC candidate; `NON_TOPIC_SECTIONS` guard added in `moc.py`.
3. `recommend._note_title` fell back to the raw slug for 87% of the Library (407/465 notes have no H1 and no frontmatter `title:`). It now resolves frontmatter `title:` then H1 then the curated wikilink alias harvested from `00 MOC/` then a title-cased slug.

Expected steady state: orphans 0, missing-from-MOC 0, Topic MOC candidates 0, ~28 scoped broken links, ~70 dead-ends, ~465 Library notes. A jump in missing-from-MOC or a reappearing Topic MOC proposal means something regressed — investigate rather than just applying it.
```
