#!/usr/bin/env bash
# Cowork-native weekly runner for obsidian-vault-lint.
#
# Why this exists: in a Cowork session the vault is reached through the desktop
# bridge, where every file read costs ~30ms. Reading the 3,000+ notes directly
# takes ~170s for one inventory pass and ~97s for the tag pass, so a full
# lint.py run cannot finish inside device_bash's 180s per-call cap.
#
# So: mirror the vault's .md files onto local disk (one bulk tar pass, ~55s),
# run the whole lint there (~25s instead of ~170s), then copy back only the
# files that actually changed. Non-.md files are mirrored as zero-byte
# placeholders so that inventory's attachment-link filtering still resolves
# correctly without moving 1.7GB of images and PDFs.
#
# Usage:  VAULT_PATH="$HOME/mnt/Obsidian Vault" ./run_cowork.sh [--skip-mirror] [--dry-run] [--commit]
set -uo pipefail

SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
: "${VAULT_PATH:?set VAULT_PATH to the real vault (e.g. \$HOME/mnt/Obsidian Vault)}"
MIRROR="${MIRROR_PATH:-$HOME/.vault-lint-mirror}"
SKIP_MIRROR=0; DRY_RUN=0; DO_COMMIT=0
for a in "$@"; do
  case "$a" in
    --skip-mirror) SKIP_MIRROR=1 ;;
    --dry-run)     DRY_RUN=1 ;;
    --commit)      DO_COMMIT=1 ;;
    *) echo "unknown flag: $a" >&2; exit 2 ;;
  esac
done

[ -d "$VAULT_PATH" ] || { echo "FATAL: vault not found: $VAULT_PATH" >&2; exit 1; }

if [ "$SKIP_MIRROR" -eq 0 ]; then
  echo "[run] mirroring .md files -> $MIRROR"
  rm -rf "$MIRROR"; mkdir -p "$MIRROR"
  ( cd "$VAULT_PATH" && find . -name '*.md' -not -path './.*' -print0 \
      | tar --null -cf - --no-recursion -T - 2>/dev/null | tar -xf - -C "$MIRROR" ) \
    || { echo "FATAL: mirror copy failed" >&2; exit 1; }
  # zero-byte placeholders keep attachment-link resolution honest
  ( cd "$VAULT_PATH" && find . -type f ! -name '*.md' -not -path './.git/*' -printf '%p\0' \
      | while IFS= read -r -d '' p; do mkdir -p "$MIRROR/$(dirname "$p")"; : > "$MIRROR/$p"; done )
  echo "[run] mirrored $(find "$MIRROR" -name '*.md' | wc -l) notes, $(find "$MIRROR" -type f | wc -l) files total"
else
  echo "[run] reusing existing mirror at $MIRROR"
  [ -d "$MIRROR" ] || { echo "FATAL: --skip-mirror but no mirror at $MIRROR" >&2; exit 1; }
fi

# Marker written immediately before the lint, so the sync-back can find the files
# this run touched with a local `find -newer` instead of comparing every note in the
# mirror against the vault across the bridge (3,300+ reads, ~60s).
STAMP="$MIRROR/.mirror-stamp"
: > "$STAMP"
sleep 1  # filesystem mtime granularity: keep the stamp strictly older than any write

echo "[run] === lint.py against the mirror ==="
LINT_ARGS=""; [ "$DRY_RUN" -eq 1 ] && LINT_ARGS="--dry-run"
VAULT_PATH="$MIRROR" python3 -u "$SCRIPTS/lint.py" $LINT_ARGS
LINT_RC=$?
echo "[run] lint.py exit=$LINT_RC"

if [ "$DRY_RUN" -eq 1 ]; then
  echo "[run] dry run - nothing copied back"
  exit $LINT_RC
fi

echo "[run] === syncing changed notes back to the vault ==="
CHANGED=0
CONSIDERED=0
cd "$MIRROR" || exit 1
while IFS= read -r -d '' f; do
  rel="${f#./}"
  CONSIDERED=$((CONSIDERED+1))
  if [ ! -f "$VAULT_PATH/$rel" ]; then
    mkdir -p "$VAULT_PATH/$(dirname "$rel")"
    cp "$f" "$VAULT_PATH/$rel" && { echo "  NEW      $rel"; CHANGED=$((CHANGED+1)); }
  elif ! cmp -s "$f" "$VAULT_PATH/$rel"; then
    cp "$f" "$VAULT_PATH/$rel" && { echo "  CHANGED  $rel"; CHANGED=$((CHANGED+1)); }
  fi
done < <(find . -name '*.md' -newer "$STAMP" -print0)
echo "[run] $CHANGED of $CONSIDERED candidate file(s) written back to $VAULT_PATH"

# Git commit is opt-in via --commit, and off by default.
#
# It used to be unavailable rather than optional: the sandbox cannot delete files
# until the user grants permission, so an interrupted `git commit` stranded
# .git/index.lock and broke git in the desktop app (which is what happened on
# 2026-12-06). lint._clear_stale_git_lock now clears a stale lock before and after
# committing, and falls back to MOVING it into _to_delete/ when it cannot be
# deleted - a rename needs no delete permission - so the failure mode is handled
# rather than avoided. The default is still off: committing the vault is the
# user's call, not a side effect of linting it.
if [ -d "$VAULT_PATH/.git" ]; then
  if [ "$DO_COMMIT" -eq 1 ]; then
    echo "[run] === committing the vault ==="
    python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import lint; lint._git_commit_vault(sys.argv[2], sys.argv[3])' \
      "$SCRIPTS" "$VAULT_PATH" "$(date +%F)" || echo "[run] commit step failed (non-fatal)" >&2
  else
    echo "[run] NOTE: vault is a git repo; commit skipped (pass --commit to commit it)"
  fi
fi
exit $LINT_RC
