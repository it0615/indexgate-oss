#!/bin/sh
set -eu

image="${1:-indexgate:0.2.0.dev0}"
fixtures="$(cd "$(dirname "$0")/../fixtures" && pwd)"
volume="$(docker volume create)"
server=""

cleanup() {
    rc=$?
    if [ -n "$server" ]; then
        if [ "$rc" -ne 0 ]; then
            docker logs "$server" >&2 || true
        fi
        docker rm -f "$server" >/dev/null || true
    fi
    docker volume rm "$volume" >/dev/null || true
}
trap cleanup EXIT

run_cli() {
    docker run --rm --network none -v "$volume:/var/lib/indexgate" \
        -v "$fixtures:/fixtures:ro" "$image" "$@"
}

server="$(docker run --detach --network none -v "$volume:/var/lib/indexgate" "$image" serve)"
test "$(docker inspect --format '{{.HostConfig.NetworkMode}}' "$server")" = none
docker exec -i "$server" /opt/indexgate/bin/python - <<'PY'
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener

assert os.getuid() != 0
opener = build_opener(ProxyHandler({}))
base = "http://127.0.0.1:8080"
for attempt in range(50):
    try:
        with opener.open(f"{base}/healthz", timeout=1) as response:
            assert response.status == 200 and json.load(response)["status"] == "ok"
            break
    except URLError:
        if attempt == 49:
            raise
        time.sleep(0.1)
try:
    opener.open(f"{base}/readyz", timeout=1)
except HTTPError as error:
    with error:
        assert error.code == 503 and "error" in json.load(error)
else:
    raise AssertionError("fresh state was ready before activation")
PY

run_cli init --suite /fixtures/queries.jsonl
built="$(run_cli build --corpus /fixtures/baseline.jsonl)"
candidate="$(printf '%s' "$built" | python3 -c 'import json, sys; print(json.load(sys.stdin)["content_id"])')"
evaluated="$(run_cli evaluate --candidate "$candidate")"
report="$(printf '%s' "$evaluated" | python3 -c 'import json, sys; r=json.load(sys.stdin); assert r["passed"]; print(r["report_id"])')"
run_cli promote --report "$report" --expect-generation 0
run_cli init --suite /fixtures/queries.jsonl

query="$(python3 -c 'import json, sys; print(json.loads(sys.stdin.readline())["query"])' < "$fixtures/queries.jsonl")"
search="$(run_cli search --query "$query")"
docker exec -i "$server" /opt/indexgate/bin/python - "$candidate" "$query" "$search" <<'PY'
import json
import sys
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener

active, query, cli_result = sys.argv[1:]
opener = build_opener(ProxyHandler({}))
base = "http://127.0.0.1:8080"
with opener.open(f"{base}/readyz", timeout=2) as response:
    ready = json.load(response)
    assert response.status == 200 and ready["active_id"] == active and ready["generation"] == 1, ready
with opener.open(f"{base}/v1/search?{urlencode({'q': query})}", timeout=2) as response:
    search = json.load(response)
    assert response.status == 200 and search == json.loads(cli_result), search
print("Container CLI and TCP HTTP share the active generation with --network none.")
PY
