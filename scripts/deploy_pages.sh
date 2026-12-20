#!/usr/bin/env bash
# Publish site/ (with vendor/) to the gh-pages branch, which GitHub Pages serves.
# Usage: scripts/deploy_pages.sh   (run from anywhere inside the repo)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
[ -f site/vendor/files.json ] || python3 scripts/fetch_vendor.py
REMOTE="$(git remote get-url origin)"
BUILD="$(mktemp -d)"
trap 'rm -rf "$BUILD"' EXIT
cp -R site/. "$BUILD/"
find "$BUILD" -name .DS_Store -delete
touch "$BUILD/.nojekyll"
cd "$BUILD"
git init -q -b gh-pages
git add -A
git -c user.name="$(git -C "$ROOT" config user.name)" -c user.email="$(git -C "$ROOT" config user.email)" \
  commit -qm "Deploy $(git -C "$ROOT" rev-parse --short HEAD)"
git push -qf "$REMOTE" gh-pages
echo "Pushed to gh-pages."
