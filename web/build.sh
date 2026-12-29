#!/usr/bin/env bash
# Build the lightweight SvelteKit SPA (web/build/) and pack it into ../board-ui.tar.gz
# for k8s ConfigMap deployment (well under the 1 MiB ConfigMap cap).
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -d node_modules ]; then
  if [ -f package-lock.json ]; then
    npm ci --no-audit --no-fund
  else
    npm install --no-audit --no-fund
  fi
fi

npm run build

# Verify zero external network requests in built HTML/CSS (CSP blocks them anyway)
if grep -rnE '@import[[:space:]]|url\(["'\'']?(https?:)?//|(href|src)=["'\''](https?:)?//' build/*.html build/_app/immutable/assets/*.css 2>/dev/null; then
  echo "ERROR: built CSS/HTML contains external network references!" >&2
  exit 1
fi

# Pack build/ into a temp archive, validate budget, then atomically replace ../board-ui.tar.gz
TMP_TAR="$(mktemp ../board-ui.tar.gz.XXXXXX)"
trap 'rm -f "$TMP_TAR"' EXIT
tar -C build -czf "$TMP_TAR" .

BYTES=$(wc -c < "$TMP_TAR")
LIMIT=750000
echo "board-ui.tar.gz built: ${BYTES} bytes (limit ${LIMIT})"
if [ "$BYTES" -ge "$LIMIT" ]; then
  echo "ERROR: board-ui.tar.gz (${BYTES} bytes) exceeds ${LIMIT} byte budget!" >&2
  exit 1
fi
chmod 0644 "$TMP_TAR"
mv -f "$TMP_TAR" ../board-ui.tar.gz
