#!/usr/bin/env bash
# Every script the card, the sidebar page and the vision page load must parse (needs Node).
set -euo pipefail
cd "$(dirname "$0")/.."
check() { node --input-type=module --check || { echo "does not parse: $1"; exit 1; }; }
for file in custom_components/neighborhood_watch/frontend/*.js vision/*.js; do
  check "$file" < "$file"
done
# The vision page's own script is inside the page.
sed -n '/^<script type="module">/,/^<\/script>/p' vision/ui.html | sed '1d;$d' > /tmp/vision-page.js
test -s /tmp/vision-page.js || { echo "vision/ui.html: script not found"; exit 1; }
check vision/ui.html < /tmp/vision-page.js
echo "scripts parse"
