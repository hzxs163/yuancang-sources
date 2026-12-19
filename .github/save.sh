#!/usr/bin/env bash
# Commit crawl results for one site. Usage: save.sh <site>
# Runs even when the crawl step failed, so checkpointed progress is kept.
set -euo pipefail
site=$1

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"

for path in output "web/data" "state/catalog-$site.json"; do
  [ -e "$path" ] && git add "$path" || true
done
if git diff --cached --quiet; then
  echo "no changes for $site"
  exit 0
fi
git commit -m "update $site sources $(date -u +%Y-%m-%d)"
# main may move while the crawl runs; rebase onto it before pushing
git pull --rebase origin main
git push
