#!/usr/bin/env bash
# Full proof run: setup (network, once) -> inside a no-network namespace: launch, doctor, drive, stop services
#                 -> outside it: rerun only the tests the namespace itself broke (ci-gates writes the list) -> cleanup.
# Usage: session.sh [feature ...]   (default: every feature)
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/env.sh"
"$HERE/setup.sh" || exit 1
export EVIDENCE_DIR="$EVIDENCE_ROOT/$(date +%Y%m%d-%H%M%S)"
mkdir -p "$EVIDENCE_DIR"; rm -f "$VERIFY_ROOT/ns-failures.txt"
trap '"$HERE/cleanup.sh"' EXIT
unshare -rn bash -c 'ip link set lo up && exec unshare --user --map-user="$1" --map-group="$2" bash -s -- "${@:3}"' \
  _ "$(id -u)" "$(id -g)" "$HERE" "$@" <<'INNER'
set -uo pipefail
HERE="$1"; shift
trap '"$HERE/cleanup.sh" keep-work' EXIT
"$HERE/launch.sh" || exit 1
"$HERE/doctor.sh" || exit 1
source "$HERE/env.sh"
"$PY" "$HERE/drive.py" "$@"
rc=$?
"$HERE/doctor.sh" | tail -4
exit $rc
INNER
rc=$?
if [[ -s "$VERIFY_ROOT/ns-failures.txt" ]]; then
  echo; echo "== outside the namespace: rerun of the tests it broke =="
  python3 "$HERE/drive.py" --host-rerun || rc=1
fi
exit $rc
