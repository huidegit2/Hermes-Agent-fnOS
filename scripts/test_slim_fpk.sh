#!/bin/bash
# Run on the target Linux architecture. Exercise the files actually shipped.
set -euo pipefail
[[ $# == 1 ]] || { echo "Usage: $0 SLIM_FPK" >&2; exit 2; }
export FNOS_TEST_APP
FNOS_TEST_APP="$(mktemp -d)"
trap 'rm -rf -- "$FNOS_TEST_APP"' EXIT
tar -xOf "$1" app.tgz | tar -xz -C "$FNOS_TEST_APP" -f -
test -s "$FNOS_TEST_APP/server/portal_native.py"
tar -tzf "$FNOS_TEST_APP/seed/webapp-dist.tar.gz" dist-webapp/index.html
"$FNOS_TEST_APP/runtime/bin/hermes-fnos" --check
python3 -m unittest discover -s tests -p 'test_native.py' -v
HERMES_APP_DIR="$FNOS_TEST_APP" python3 scripts/bench_catalog.py
