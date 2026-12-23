#!/bin/sh
set -eu

indexgate_python="${INDEXGATE_PYTHON:-python3}"
repo="$(cd "$(dirname "$0")/.." && pwd)"
wheel="$("$indexgate_python" -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve(strict=True))' "$1")"
workdir="$(mktemp -d "${TMPDIR:-/tmp}/indexgate-wheel.XXXXXXXX")"
trap 'rm -rf "$workdir"' EXIT

cd "$workdir"
unset PYTHONPATH
"$indexgate_python" -m venv .venv
.venv/bin/python -m pip --disable-pip-version-check --no-cache-dir install --no-index --no-deps "$wheel"
.venv/bin/python -m pip --disable-pip-version-check --no-cache-dir check

.venv/bin/indexgate --state state init --suite "$repo/fixtures/queries.jsonl"
built="$(.venv/bin/python -m indexgate --state state build --corpus "$repo/fixtures/baseline.jsonl")"
candidate="$(printf '%s' "$built" | .venv/bin/python -c 'import json, sys; print(json.load(sys.stdin)["content_id"])')"
evaluated="$(.venv/bin/indexgate --state state evaluate --candidate "$candidate")"
report="$(printf '%s' "$evaluated" | .venv/bin/python -c 'import json, sys; r=json.load(sys.stdin); assert r["passed"]; print(r["report_id"])')"
.venv/bin/indexgate --state state promote --report "$report" --expect-generation 0

status="$(.venv/bin/python -m indexgate --state state status)"
.venv/bin/python - "$status" "$candidate" <<'PY'
import json
import sys

status = json.loads(sys.argv[1])
assert status["active_id"] == sys.argv[2] and status["generation"] == 1, status
print("Fresh wheel installation and CLI activation passed with --no-index.")
PY

built="$(.venv/bin/indexgate --state state build --corpus "$repo/fixtures/candidate.jsonl" --analyzer hangul-bigram)"
candidate="$(printf '%s' "$built" | .venv/bin/python -c 'import json, sys; print(json.load(sys.stdin)["content_id"])')"
evaluated="$(.venv/bin/indexgate --state state evaluate --candidate "$candidate")"
report="$(printf '%s' "$evaluated" | .venv/bin/python -c 'import json, sys; r=json.load(sys.stdin); assert r["passed"]; print(r["report_id"])')"
.venv/bin/indexgate --state state compare --report "$report" | .venv/bin/python -c '
import json, sys
r = json.load(sys.stdin)
assert (r["baseline"]["analyzer"], r["candidate"]["analyzer"]) == ("unicode61", "hangul-bigram"), r
print("Analyzer comparison passed from the installed wheel.")'
.venv/bin/indexgate --state state promote --report "$report" --expect-generation 1
