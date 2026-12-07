#!/usr/bin/env sh
# release.sh — Maintainer helper to verify tests, bump VERSION, and tag a Harness Doctor release.
#
# Usage:
#   ./scripts/release.sh 0.2.0 --dry-run
#   ./scripts/release.sh 0.2.0

set -eu

usage() {
  echo "Usage: $0 X.Y.Z [--dry-run] [--allow-branch]" >&2
  exit 2
}

[ "$#" -ge 1 ] || usage
NEW_VERSION="$1"
shift
DRY_RUN=0
ALLOW_BRANCH=0
for option do
  case "$option" in
    --dry-run) DRY_RUN=1 ;;
    --allow-branch) ALLOW_BRANCH=1 ;;
    *) usage ;;
  esac
done

if ! printf '%s\n' "$NEW_VERSION" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$'; then
  echo "error: version must use X.Y.Z" >&2
  exit 2
fi

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
REPO_ROOT="$(dirname -- "$SCRIPT_DIR")"
cd "$REPO_ROOT"

if [ "$ALLOW_BRANCH" = "0" ] && [ "$(git branch --show-current)" != "main" ]; then
  echo "error: release from main or pass --allow-branch." >&2
  exit 1
fi

echo "Verifying a clean tree, changelog entry, and available tag..."
if [ -n "$(git status --porcelain)" ]; then
  echo "error: working tree has uncommitted changes. Commit or stash before releasing." >&2
  exit 1
fi

TAG="v$NEW_VERSION"
if ! awk -v version="$NEW_VERSION" '
  $1 == "##" && ($2 == version || $2 == "[" version "]") { found=1 }
  END { exit !found }
' CHANGELOG.md; then
  echo "error: add a CHANGELOG.md heading for $NEW_VERSION." >&2
  exit 1
fi
if git show-ref --verify --quiet "refs/tags/$TAG"; then
  echo "error: git tag $TAG already exists." >&2
  exit 1
fi

previous_version=$(cat VERSION)
if [ "$DRY_RUN" = "0" ] && [ "$previous_version" != "$NEW_VERSION" ]; then
  trap 'printf "%s\n" "$previous_version" > VERSION' EXIT
  trap 'exit 1' HUP INT TERM
  printf '%s\n' "$NEW_VERSION" > VERSION
fi

echo "Running strict test suite (-W error)..."
python3 -W error -m unittest discover -s tests -v

if [ "$DRY_RUN" = "1" ]; then
  if [ "$previous_version" != "$NEW_VERSION" ]; then
    echo "[dry-run] Would update VERSION and rerun the suite before committing"
  fi
  echo "[dry-run] Would tag $TAG"
  exit 0
fi

if [ "$previous_version" != "$NEW_VERSION" ]; then
  git add VERSION
  if ! git commit -m "chore(release): $TAG"; then
    git restore --staged -- VERSION
    exit 1
  fi
  trap - EXIT HUP INT TERM
fi
git tag -a "$TAG" -m "Harness Doctor $TAG"

echo ""
echo "Tagged $TAG locally. Next steps:"
echo "  1. Push:    git push origin main \"$TAG\""
echo "  2. Publish: gh release create $TAG --title \"$TAG\" --generate-notes"
