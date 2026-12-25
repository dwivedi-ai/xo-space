#!/usr/bin/env bash
# For the tests on GitHub: builds the web pages that ui-build.json names and puts them into the downloads in RELEASES.
# xo-coworker has no licence yet, so nothing with its files in it may leave the machine this runs on.
#
#   add-ui-for-test.sh RELEASES        needs git, Node and Python; ui-build.json and build.py are beside this file

set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
releases=$(cd "$1" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export COPYFILE_DISABLE=1                   # no ._ files from the tar of macOS

read -r repository commit version < <(python3 -c 'import json, sys
build = json.load(open(sys.argv[1]))
print(build["repository"], build["commit"], build["version"])' "$here/ui-build.json")

git init -q "$work/source"
cd "$work/source"
git fetch -q --depth 1 "$repository" "$commit"
git checkout -q FETCH_HEAD
npm ci --no-audit --no-fund --loglevel=error
npm run build
built=$(head -n 1 dist/current)
if [ "$built" != "$version" ]; then
  echo "::error::commit $commit builds version $built of the web pages, but ui-build.json names $version"
  exit 1
fi
mkdir -p "$work/add/xo-space"
cp -R dist "$work/add/xo-space/ui"

for folder in "$releases"/v*; do
  archive=$(echo "$folder"/xo-space-*.tar.gz)
  gunzip -c "$archive" >"$work/all.tar"
  tar -rf "$work/all.tar" -C "$work/add" xo-space/ui
  gzip -1 -c "$work/all.tar" >"$archive"
  python3 "$here/build.py" --release "$folder" --version "${folder##*/v}"
done
echo "web pages $version are in the downloads"
