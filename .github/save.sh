#!/usr/bin/env bash
# Commit crawl results for one site. Usage: save.sh <site>
# Runs even when the crawl step failed, so checkpointed progress is kept.
set -euo pipefail
site=$1

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"

# Only this site's files: outputs are per site, web/data holds this site's
# chunks plus the shared index, and each site has its own catalog. The dirs
# may not exist yet on a fresh checkout (a failed run rebuilds nothing), and
# git add -A errors on missing pathspecs.
mkdir -p output web/data
git add -A -- output web/data "state/catalog-$site.json"
if git diff --cached --quiet; then
  echo "no changes for $site"
  exit 0
fi
git commit -m "update $site sources $(date -u +%Y-%m-%d)"
# main may move while the crawl runs (the other site pushes too); rebase
# onto it before pushing so neither site's commit is lost
git pull --rebase origin main
git push
