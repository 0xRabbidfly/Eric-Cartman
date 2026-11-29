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
# Usage:  VAULT_PATH="$HOME/mnt/Obsidian Vault" ./run_cowork.sh [--skip-mirror] [--dry-run]
set -uo pipefail

SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
: "${VAULT_PATH:?set VAULT_PATH to the real vault (e.g. \$HOME/mnt/Obsidian Vault)}"
MIRROR="${MIRROR_PATH:-$HOME/.vault-lint-mirror}"
SKIP_MIRROR=0; DRY_RUN=0
for a in "$@"; do
  case "$a" in
    --skip-mirror) SKIP_MIRROR=1 ;;
    --dry-run)     DRY_RUN=1 ;;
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
cd "$MIRROR" || exit 1
while IFS= read -r -d '' f; do
  rel="${f#./}"
  if [ ! -f "$VAULT_PATH/$rel" ]; then
    mkdir -p "$VAULT_PATH/$(dirname "$rel")"
    cp "$f" "$VAULT_PATH/$rel" && { echo "  NEW      $rel"; CHANGED=$((CHANGED+1)); }
  elif ! cmp -s "$f" "$VAULT_PATH/$rel"; then
    cp "$f" "$VAULT_PATH/$rel" && { echo "  CHANGED  $rel"; CHANGED=$((CHANGED+1)); }
  fi
done < <(find . -name '*.md' -print0)
echo "[run] $CHANGED file(s) written back to $VAULT_PATH"

# Deliberately NO git commit: this sandbox cannot delete files, so git would
# strand .git/index.lock and break git for the desktop app. Commit by hand.
if [ -d "$VAULT_PATH/.git" ]; then
  echo "[run] NOTE: vault is a git repo; commit skipped on purpose (sandbox cannot remove .git/index.lock)"
fi
exit $LINT_RC
