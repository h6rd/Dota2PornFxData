#!/usr/bin/env bash
set -euo pipefail

URL="${1:?Usage: clean-history.sh <repo-url> [--push]}"
MODE="${2:-}"
export LC_ALL=C

git filter-repo --version >/dev/null

WORK=$(mktemp -d)
git clone --bare "$URL" "$WORK/repo.git"
cd "$WORK/repo.git"

git for-each-ref --format='%(refname) %(objectname)' refs/heads refs/tags > ../old-refs

while read -r ref _; do
  git ls-tree -r "$ref" | awk '{print $3}'
done < ../old-refs | sort -u > ../keep

git rev-list --objects --all \
  | awk 'tolower($0) ~ /\.(zip|webp)$/ {print $1}' \
  | sort -u > ../media

comm -23 ../media ../keep > ../strip

echo "Old blobs to remove: $(wc -l < ../strip)"
[ -s ../strip ] || exit 0

echo "Size before: $(du -sh . | cut -f1)"
git filter-repo --force --strip-blobs-with-ids ../strip
git gc --prune=now --quiet
echo "Size after: $(du -sh . | cut -f1)"

if [ "$MODE" != "--push" ]; then
  echo "Dry run, nothing pushed. Result: $WORK/repo.git"
  exit 0
fi

ARGS=()
SPECS=()
while read -r ref old; do
  ARGS+=("--force-with-lease=$ref:$old")
  if git show-ref --verify --quiet "$ref"; then
    SPECS+=("$ref:$ref")
  fi
done < ../old-refs

git push --atomic "${ARGS[@]}" "$URL" "${SPECS[@]}"
echo "Done. Delete your old local clone and clone again."