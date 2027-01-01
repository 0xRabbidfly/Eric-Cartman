#!/usr/bin/env python3
"""obsidian-vault-lint-cowork - Cowork-native fork of the weekly vault maintenance pipeline."""
import argparse
import io
import os
import shutil
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

SCRIPT_DIR = Path(__file__).parent.resolve()
sys.path.insert(0, str(SCRIPT_DIR))

from obsidian import Obsidian
from inventory import collect_inventory, LOG_FOLDER, _find_similar_tags
from fixes import apply_fixes
from connections import discover_connections, format_connections_report, apply_connection_proposals
from moc import reorganize_moc, format_moc_proposals
from recommend import recommend_reading, format_recommendations, render_report_section
from rename_tags import process_file, RENAME_MAP, combined_map, build_normalization_map


def main():
    parser = argparse.ArgumentParser(description="obsidian-vault-lint-cowork - weekly vault maintenance (Cowork-native)")
    parser.add_argument("--phase", type=int, choices=[1, 2, 3, 4, 5], metavar="N")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--stale-days", type=int, default=7)
    parser.add_argument("--skip-git", action="store_true",
                        help="Write the report but do not commit the vault "
                             "(run the commit as a separate step)")
    parser.add_argument("--timings", action="store_true", default=True,
                        help="Print elapsed seconds per phase (default on)")
    args = parser.parse_args()

    run_date = date.today().isoformat()
    ob = Obsidian()
    print(f"[lint] Vault: {ob.vault_path}")
    _t0 = time.time()

    def _phase(label):
        """Print a phase banner carrying elapsed time, so a run that gets killed
        shows how far it got and which phase is the slow one."""
        print(f"\n=== {label} ===  [t+{time.time() - _t0:.0f}s]")

    if args.dry_run:
        print("[lint] DRY RUN - no changes will be written to vault")

    if args.phase == 3 and args.apply:
        _apply_connections(ob, run_date, dry_run=args.dry_run, verbose=args.verbose)
        return

    inv = None
    fix_result = None
    moc_result = None
    conn_proposals = []
    rec_result = None

    if args.phase is None or args.phase == 1:
        _phase("Phase 1: Inventory")
        inv = collect_inventory(stale_days=args.stale_days, verbose=args.verbose)
        _print_inventory(inv)
        if args.phase == 1:
            return

    if args.phase is None or args.phase == 2:
        _phase("Phase 2: Autonomous Fixes")

        # Pre-pass: normalize tags via rename_tags before other fixes.
        # The map is RENAME_MAP (hand-curated synonyms) plus the case/separator folds
        # derived from the vault's own tag list - without the second half, duplicates
        # like #MCP/#mcp were reported as "similar" every week and never merged.
        print("  [tags] Running tag rename pass...")
        tag_counts = _tag_counts(ob)
        norm_map = build_normalization_map(tag_counts)
        active_map = combined_map(tag_counts)
        if norm_map:
            canon = len({v for v in norm_map.values()})
            print(f"  [tags] {len(norm_map)} case/separator variants fold into {canon} canonical tags")
        tag_renames_total = 0
        tag_files_changed = 0
        # Only notes that actually carry a mapped tag can change, and the inventory
        # pass already recorded which those are. Opening all ~3k notes to find the
        # ~25 that matter was most of Phase 2's runtime.
        targets = ob.files_with_tags(active_map.keys()) if active_map else []
        if targets is None:
            targets = []
            vault_dir = str(ob.vault_path)
            for root, dirs, files in os.walk(vault_dir):
                dirs[:] = [d for d in dirs if not d.startswith('.')]
                for f in files:
                    if f.endswith('.md'):
                        targets.append(os.path.relpath(os.path.join(root, f), vault_dir))
        print(f"  [tags] {len(targets)} note(s) carry a mapped tag")
        for rel in targets:
            if any(part.startswith('.') for part in rel.replace('\\', '/').split('/')):
                continue
            fm_changes, inline_changes = process_file(
                str(ob._abs(rel)), active_map, apply_changes=not args.dry_run
            )
            if fm_changes + inline_changes > 0:
                tag_files_changed += 1
                tag_renames_total += fm_changes + inline_changes
        verb = "Would rename" if args.dry_run else "Renamed"
        print(f"  [tags] {verb} {tag_renames_total} tags across {tag_files_changed} files")
        if tag_renames_total and not args.dry_run:
            # The tag counts cached from Phase 1 now describe the pre-rename vault.
            # Rather than invalidate (which would force a ~40s graph rebuild for every
            # later phase), derive the post-rename counts: a rename moves occurrences
            # from a variant key to its canonical key and changes nothing else.
            merged = {}
            for tag, count in tag_counts.items():
                target = active_map.get(tag, tag)
                merged[target] = merged.get(target, 0) + count
            ob.prime_tag_counts(merged)
            if inv is not None:
                # Phase 1 measured similarity before the merge; without this the
                # report lists the duplicates Phase 2 just folded as outstanding.
                inv.similar_tags = _find_similar_tags(ob)
                print(f"  [tags] Similar tag pairs after merge: {len(inv.similar_tags)}")

        if inv is None:
            inv = collect_inventory(stale_days=args.stale_days, verbose=args.verbose)
        fix_result = apply_fixes(inv, dry_run=args.dry_run, verbose=args.verbose)
        if tag_renames_total:
            # Prepend so the report lists this in the order it happened.
            fix_result.changes.insert(0, {
                "type": "tag_rename",
                "detail": (f"{verb} {tag_renames_total} tag occurrences across "
                           f"{tag_files_changed} files ({len(norm_map)} case/separator folds)"),
            })
        _print_fixes(fix_result)
        if args.phase == 2:
            return

    if args.phase is None or args.phase == 3:
        _phase("Phase 3: Connection Discovery")
        if inv is None:
            inv = collect_inventory(stale_days=args.stale_days)
        conn_proposals = discover_connections(inv.orphans, dry_run=args.dry_run, verbose=args.verbose)
        if conn_proposals:
            path = f"{LOG_FOLDER}/vault-lint-{run_date}-connections.md"
            content = format_connections_report(conn_proposals, run_date)
            if not args.dry_run:
                ob.create(path=path, content=content, overwrite=True)
                print(f"[lint] Connection proposals written to: {path}")
            else:
                print(f"[lint] [DRY RUN] {len(conn_proposals)} proposals - not written")
        else:
            print("[lint] No connection proposals generated (no xAI key or no Library orphans)")
        if args.phase == 3:
            return

    if args.phase is None or args.phase == 4:
        _phase("Phase 4: MOC Reorganization")
        moc_result = reorganize_moc(dry_run=args.dry_run, verbose=args.verbose)
        _print_moc(moc_result)
        if moc_result.topic_moc_proposals:
            path = f"{LOG_FOLDER}/vault-lint-{run_date}-moc-proposals.md"
            content = format_moc_proposals(moc_result.topic_moc_proposals, run_date)
            if not args.dry_run:
                ob.create(path=path, content=content, overwrite=True)
                print(f"[lint] MOC proposals written to: {path}")
            else:
                print(f"[lint] [DRY RUN] {len(moc_result.topic_moc_proposals)} MOC proposals - not written")
        if args.phase == 4:
            return

    if args.phase is None or args.phase == 5:
        _phase("Phase 5: Reading Recommendations")
        rec_result = recommend_reading(verbose=args.verbose)
        _print_recommendations(rec_result)
        # Reading recommendations are included in the main lint report (Phase 6)
        # but no longer written as a standalone file.
        if args.phase == 5:
            return

    if args.phase is None:
        _phase("Phase 6: Report")
        report = _build_report(run_date, inv, fix_result, moc_result, conn_proposals, rec_result)
        path = f"{LOG_FOLDER}/vault-lint-{run_date}.md"
        if not args.dry_run:
            ob.create(path=path, content=report, overwrite=True)
            print(f"\n[lint] Report saved to: {path}")
            if args.skip_git:
                print("[lint] --skip-git: vault not committed")
            else:
                _git_commit_vault(str(ob.vault_path), run_date)
        else:
            print(f"\n[lint] [DRY RUN] Report not written")
        print(f"\n[lint] Total runtime: {time.time() - _t0:.0f}s")
        print("\n" + report)


def _tag_counts(ob) -> dict:
    """{tag: count} for the vault, via the adapter's cached single pass."""
    counts = {}
    for line in ob.tags(sort="count", format="tsv").lines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[1].strip().isdigit():
            counts[parts[0].strip()] = int(parts[1].strip())
    return counts


# A `git add -A` over a large vault on a network/virtualised mount can take well
# over a minute; the old 30s cap killed it mid-write, which is how the vault ended
# up with a leftover .git/index.lock that blocked every later git command.
_GIT_TIMEOUT = 120
_STALE_LOCK_AGE_SECS = 60


def _git_locks(vault_path: str) -> list:
    """Lock files git can strand in `.git` when the mount refuses deletes."""
    git_dir = Path(vault_path) / ".git"
    candidates = [git_dir / "index.lock", git_dir / "HEAD.lock",
                  git_dir / "objects" / "maintenance.lock"]
    heads = git_dir / "refs" / "heads"
    if heads.is_dir():
        candidates.extend(sorted(heads.rglob("*.lock")))
    return [p for p in candidates if p.exists()]


def _clear_stale_git_lock(vault_path: str, force: bool = False, keep=()) -> None:
    """Clear git lock files left behind by an interrupted or delete-blocked git run.

    Only a lock older than _STALE_LOCK_AGE_SECS is touched, so a genuinely
    concurrent git process (Obsidian Git, a terminal) is never stepped on -
    unless `force`, used right after our own command and the lock is therefore
    taken to be ours. Paths in `keep` are never touched. If a lock cannot be
    deleted (Cowork mounts refuse deletes until the user grants permission),
    moving it aside unblocks git just as well.
    """
    for lock in _git_locks(vault_path):
        if lock in keep:
            continue
        try:
            name = lock.relative_to(vault_path).as_posix()
            age = time.time() - lock.stat().st_mtime
            if not force and age < _STALE_LOCK_AGE_SECS:
                print(f"[lint] {name} is {age:.0f}s old - another git process may be "
                      f"running; leaving it alone", file=sys.stderr)
                continue
            try:
                lock.unlink()
                print(f"[lint] Cleared leftover {name} ({age:.0f}s old)")
            except FileNotFoundError:
                continue
            except OSError as e:
                quarantine = Path(vault_path) / "_to_delete"
                quarantine.mkdir(exist_ok=True)
                target = quarantine / f"git-{lock.name}.stale-{time.time_ns()}"
                lock.replace(target)
                print(f"[lint] Could not delete {name} ({e}); moved it to "
                      f"_to_delete/{target.name}")
        except Exception as e:
            print(f"[lint] Stale git lock check failed (non-fatal): {e}", file=sys.stderr)


def _git_commit_vault(vault_path: str, run_date: str):
    git = shutil.which("git")
    if not git:
        print("[lint] git not on PATH - skipping vault commit", file=sys.stderr)
        return
    if not (Path(vault_path) / ".git").exists():
        print(f"[lint] {vault_path} is not a git repo - skipping commit", file=sys.stderr)
        return

    def run(*args):
        # Auto-maintenance is off because it detaches into the background and
        # strands objects/maintenance.lock on a mount that refuses deletes.
        return subprocess.run([git, "-c", "maintenance.auto=false", "-c", "gc.auto=0", *args],
                              cwd=vault_path, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=_GIT_TIMEOUT)

    _clear_stale_git_lock(vault_path)
    # Whatever is still locked now belongs to another process, not to us.
    others = _git_locks(vault_path)
    try:
        add_result = run("add", "-A")
        if add_result.returncode != 0 and "index.lock" in add_result.stderr:
            # The age check above is advisory and depends on the mount's clock
            # agreeing with ours. Git itself is the authority: if it says the lock
            # is in the way, clear it regardless of what the timestamp claimed and
            # try once more.
            print("[lint] git add blocked by index.lock - clearing it and retrying once")
            index_lock = Path(vault_path) / ".git" / "index.lock"
            others = [p for p in others if p != index_lock]
            _clear_stale_git_lock(vault_path, force=True, keep=others)
            add_result = run("add", "-A")
        if add_result.returncode != 0:
            print(f"[lint] git add failed: {add_result.stderr.strip()}", file=sys.stderr)
            return
        commit_msg = f"vault-lint: automated maintenance {run_date}"
        commit_result = run("commit", "-m", commit_msg)
        if commit_result.returncode == 0:
            print(f"[lint] Git commit successful: {commit_msg}")
            print(f"[lint] {commit_result.stdout.strip()}")
        elif "nothing to commit" in commit_result.stdout:
            print("[lint] Git: nothing to commit (no vault changes)")
        else:
            print(f"[lint] git commit failed: {commit_result.stderr.strip()}", file=sys.stderr)
    except subprocess.TimeoutExpired:
        print(f"[lint] Git command timed out after {_GIT_TIMEOUT}s - skipping vault commit",
              file=sys.stderr)
    except Exception as e:
        print(f"[lint] Git commit failed (non-fatal): {e}", file=sys.stderr)
    finally:
        # Even a successful commit strands HEAD.lock when git cannot delete it, so
        # always tidy up. The short wait lets a concurrent git release its own lock.
        if any(p not in others for p in _git_locks(vault_path)):
            time.sleep(1)
            _clear_stale_git_lock(vault_path, force=True, keep=others)


def _apply_connections(ob, run_date, dry_run, verbose):
    log_files = ob.files(folder=LOG_FOLDER, ext="md").lines()
    proposal_files = sorted([f for f in log_files if "connections" in f])
    if not proposal_files:
        print("[lint] No connection proposal files found in Research/Logs")
        return
    latest = proposal_files[-1]
    print(f"[lint] Applying proposals from: {latest}")
    count = apply_connection_proposals(latest, dry_run=dry_run, verbose=verbose)
    verb = "Would apply" if dry_run else "Applied"
    print(f"[lint] {verb} connections to {count} notes")


def _print_inventory(inv):
    orphan_noise = inv.orphans_unscoped_count - inv.orphan_count
    broken_noise = inv.broken_links_unscoped_count - len(inv.broken_links)
    print(f"  Orphans:              {inv.orphan_count}" + (f"  (filtered {orphan_noise} out-of-scope as noise)" if orphan_noise else ""))
    print(f"  Library notes:        {inv.library_note_count}")
    print(f"  Misplaced notes:      {len(inv.misplaced)}")
    for path, want in inv.misplaced:
        print(f"  ⚠ {path} -> {want}")
    print(f"  Missing from MOC:     {len(inv.missing_from_moc)}")
    print(f"  Broken links:         {len(inv.broken_links)} in {len({b['file'] for b in inv.broken_links})} files" + (f"  (filtered {broken_noise} out-of-scope as noise)" if broken_noise else ""))
    print(f"  Dead-ends (Research): {inv.deadend_count}")
    print(f"  Stale Recently Added: {len(inv.stale_recently_added)}")
    print(f"  Similar tag pairs:    {len(inv.similar_tags)}")


def _print_fixes(fix_result):
    if fix_result.changes:
        for c in fix_result.changes:
            print(f"  ✓ {c['detail']}")
    else:
        print("  No changes needed")
    # Health metric: printed every run, including 0, so a clean MOC is visible as clean.
    print(f"  MOC count drift:      {fix_result.moc_counts_corrected} corrected")
    for section in fix_result.moc_count_unmatched:
        print(f"  ⚠ MOC pointer '{section}' matches no Research/Library bucket - count left as-is")
    for section in fix_result.moc_count_uncovered:
        print(f"  ⚠ Library bucket '{section}' has no 'See: ... — N notes' pointer - nothing created")


def _print_moc(moc_result):
    if moc_result.changes:
        for c in moc_result.changes:
            print(f"  ✓ {c}")
    else:
        print("  No autonomous changes needed")
    if moc_result.topic_moc_proposals:
        for p in moc_result.topic_moc_proposals:
            print(f"  ⚠ Proposal: new Topic MOC for '{p['section']}' ({p['entry_count']} entries)")


def _print_recommendations(rec_result):
    if not rec_result.recommendations:
        print("  No recommendations (no dated Library notes matched interests)")
        return
    for i, r in enumerate(rec_result.recommendations, 1):
        matched = ", ".join(r.matched_interests) if r.matched_interests else "-"
        print(f"  {i}. {r.title}  [{r.date_saved} · {r.status}]")
        print(f"       interests: {matched}")


def _build_report(run_date, inv, fix_result, moc_result, conn_proposals, rec_result=None):
    lines = [f"# Vault Lint - {run_date}", "", "## Health Metrics"]
    if inv:
        orphan_noise = inv.orphans_unscoped_count - inv.orphan_count
        broken_noise = inv.broken_links_unscoped_count - len(inv.broken_links)
        orphan_suffix = f" *(scoped; {orphan_noise} out-of-scope filtered)*" if orphan_noise else ""
        broken_suffix = f" *(scoped; {broken_noise} out-of-scope filtered)*" if broken_noise else ""
        lines += [
            f"- Orphans: {inv.orphan_count}{orphan_suffix}",
            f"- Library notes: {inv.library_note_count}",
            f"- Misplaced notes: {len(inv.misplaced)}",
            f"- Missing from Master MOC: {len(inv.missing_from_moc)}",
            f"- Broken links: {len(inv.broken_links)} across {len({b['file'] for b in inv.broken_links})} files{broken_suffix}",
            f"- Dead-ends in Research: {inv.deadend_count}",
            f"- Stale Recently Added entries: {len(inv.stale_recently_added)}",
            f"- Similar tag pairs flagged: {len(inv.similar_tags)}",
        ]
    if fix_result:
        lines.append(f"- MOC count drift: {fix_result.moc_counts_corrected} corrected")

    if inv and inv.misplaced:
        lines += ["", "## Misplaced Notes (Move These)"]
        lines += [f"- `{path}` → `{want}`" for path, want in inv.misplaced]

    lines += ["", "## Autonomous Changes"]
    all_changes = []
    if fix_result:
        all_changes += [c["detail"] for c in fix_result.changes]
    if moc_result:
        all_changes += moc_result.changes
    if all_changes:
        for c in all_changes:
            lines.append(f"- {c}")
    else:
        lines.append("- None")

    lines += ["", "## Pending Review"]
    pending = []
    if conn_proposals:
        pending.append(f"- `vault-lint-{run_date}-connections.md` ({len(conn_proposals)} proposed connections)")
    if moc_result and moc_result.topic_moc_proposals:
        pending.append(f"- `vault-lint-{run_date}-moc-proposals.md` ({len(moc_result.topic_moc_proposals)} Topic MOC candidates)")
    if pending:
        lines += pending
    else:
        lines.append("- None")

    if rec_result and rec_result.recommendations:
        lines += render_report_section(rec_result)

    if fix_result and (fix_result.moc_count_unmatched or fix_result.moc_count_uncovered):
        lines += ["", "## MOC Pointer Counts (Review Manually)"]
        for section in fix_result.moc_count_unmatched:
            lines.append(f"- Pointer `{section}` matches no `Research/Library/<NN> {section}/` bucket - count left as-is")
        for section in fix_result.moc_count_uncovered:
            lines.append(f"- Bucket `{section}` has no `See: ... — N notes` pointer line - nothing created (these buckets use a `Key notes:` list instead)")

    if inv and inv.similar_tags:
        case_pairs = [t for t in inv.similar_tags if t.get("kind") == "case"]
        fuzzy = [t for t in inv.similar_tags if t.get("kind") != "case"]
        lines += ["", "## Similar Tags (Review Manually)"]
        if case_pairs:
            lines.append(f"- {len(case_pairs)} case/separator duplicate(s) still present "
                         f"(Phase 2 normalization should have folded these - worth a look):")
            for t in case_pairs[:10]:
                lines.append(f"  - `{t['t1']}` ↔ `{t['t2']}`")
        for t in fuzzy[:15]:
            lines.append(f"- `{t['t1']}` ↔ `{t['t2']}` ({t['ratio']:.0%} similar)")

    return "\n".join(lines)


if __name__ == "__main__":
    main()
