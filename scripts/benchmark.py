"""Run the offline quality, release-control, and latency scenarios."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
import tempfile
import threading
from time import perf_counter_ns

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
# The source archive can be used without installing the project into Python.
sys.path.insert(0, str(ROOT))

from indexgate.store import IndexGateError, Store


def read_rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def write_rows(path, rows):
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")


def file_manifest(path):
    data = path.read_bytes()
    return {"records": len(data.splitlines()), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def source_manifest():
    files = [Path(__file__), *sorted((ROOT / "indexgate").rglob("*.py"))]
    return {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest() for path in files}


def runtime():
    cpu = platform.processor() or platform.machine()
    if sys.platform == "darwin":
        result = subprocess.run(
            ["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True, timeout=5
        )
        if result.returncode == 0 and result.stdout.strip():
            cpu = result.stdout.strip()
    elif Path("/proc/cpuinfo").is_file():
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("model name"):
                cpu = line.partition(":")[2].strip()
                break
    return {
        "cpu": cpu,
        "logical_cpus": os.cpu_count(),
        "architecture": platform.machine(),
        "os": platform.system(),
        "os_release": platform.release(),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
    }


def measure(samples, operation, *args):
    started = perf_counter_ns()
    result = operation(*args)
    samples.append((perf_counter_ns() - started) / 1_000_000)
    return result


def summarize(samples):
    ordered = sorted(samples)
    return {
        "sample_count": len(samples),
        "p50_ms": ordered[math.ceil(0.50 * len(ordered)) - 1],
        "p95_ms": ordered[math.ceil(0.95 * len(ordered)) - 1],
        "samples_ms": samples,
    }


def rankings(store, queries, samples=None):
    result = {}
    for row in queries:
        if samples is None:
            found = store.search(row["query"])
        else:
            found = measure(samples, store.search, row["query"])
        result[row["id"]] = [hit["doc_id"] for hit in found["results"]]
    return result


def snapshot(store):
    return {"status": store.status(), "history": store.history()}


def capture_rejection(store, action, *args):
    previous = snapshot(store)
    try:
        action(*args)
    except IndexGateError as error:
        return {"code": error.code, "unchanged": snapshot(store) == previous}
    return {"code": None, "unchanged": snapshot(store) == previous}


def reopen_process(state, suite):
    program = """import json
from pathlib import Path
import sys
from indexgate.store import Store

store = Store(Path(sys.argv[1]))
queries = (json.loads(line) for line in Path(sys.argv[2]).read_text(encoding="utf-8").splitlines())
rankings = {
    row["id"]: [hit["doc_id"] for hit in store.search(row["query"])["results"]]
    for row in queries
}
print(json.dumps({"status": store.status(), "history": store.history(), "rankings": rankings}))
"""
    result = subprocess.run(
        [sys.executable, "-c", program, str(state), str(suite)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError(f"recovery subprocess failed: {result.stderr.strip()}")
    return json.loads(result.stdout)


def provision(state):
    store = Store(state)
    store.init(FIXTURES / "queries.jsonl")
    baseline = store.build(FIXTURES / "baseline.jsonl")
    report = store.evaluate(baseline["content_id"])
    store.promote(report["report_id"], 0)
    return store


def contender_corpus(base):
    path = base / "contender.jsonl"
    rows = read_rows(FIXTURES / "candidate.jsonl")
    target = next(row for row in rows if row["id"] == "ACC-02")
    target["text"] += " 인솔자가 바뀐 날에는 안내 데스크에도 이름을 알려 준다."
    write_rows(path, rows)
    return path


def search_release(state, queries, timings, search_samples, contender=None):
    store = Store(state)
    store.init(FIXTURES / "queries.jsonl")
    reports = {}
    for name in ("baseline", "candidate", "regressed", "relative_only"):
        document = measure(timings[f"build_{name}"], store.build, FIXTURES / f"{name}.jsonl")
        report = measure(timings[f"evaluate_{name}"], store.evaluate, document["content_id"])
        reports[name] = report
        if name == "baseline":
            measure(timings["promote_baseline"], store.promote, report["report_id"], 0)
    baseline_ranking = rankings(store, queries)
    rankings(store, queries, search_samples["baseline"])

    operations = {}
    if contender is not None:
        operations["regressed_rejection"] = capture_rejection(
            store, store.promote, reports["regressed"]["report_id"], 1
        )
        operations["relative_only_rejection"] = capture_rejection(
            store, store.promote, reports["relative_only"]["report_id"], 1
        )
        third_id = store.build(contender)["content_id"]
        third_report = store.evaluate(third_id)
        operations["contender_at_generation_one"] = {
            "candidate_id": third_id,
            "report_id": third_report["report_id"],
            "baseline_id": third_report["baseline_id"],
            "baseline_generation": third_report["baseline_generation"],
            "passed": third_report["passed"],
        }
    measure(timings["promote_candidate"], store.promote, reports["candidate"]["report_id"], 1)
    active_ranking = rankings(store, queries)
    rankings(store, queries, search_samples["candidate"])

    if contender is not None:
        third_report_id = third_report["report_id"]
        operations["stale_expected_generation"] = capture_rejection(store, store.promote, third_report_id, 1)
        operations["stale_report"] = capture_rejection(store, store.promote, third_report_id, 2)
        recovered = reopen_process(state, FIXTURES / "queries.jsonl")
        recovered_rankings = recovered.pop("rankings")
        operations["recovery"] = {
            "separate_process": True,
            "status_and_history_match": recovered == snapshot(store),
            "rankings_match": recovered_rankings == active_ranking,
            "generation": recovered["status"]["generation"],
            "active_id": recovered["status"]["active_id"],
            "query_count": len(recovered_rankings),
        }
    rollback = measure(timings["rollback"], store.rollback, 2)
    restored = rankings(Store(state), queries)
    restored_count = sum(baseline_ranking[id_] == restored[id_] for id_ in baseline_ranking)
    if contender is not None:
        operations["aba_stale_report"] = capture_rejection(store, store.promote, third_report_id, 3)
        operations["rollback"] = {
            "baseline_rankings": baseline_ranking,
            "restored_rankings": restored,
            "matched_queries": restored_count,
            "generation": rollback["generation"],
            "active_id": rollback["active_id"],
        }
        operations["history"] = store.history()
    return reports, operations, restored_count == len(queries)


def race(state, contender):
    store = provision(state)
    expected = store.status()["generation"]
    prior_events = len(store.history()["events"])
    reports = [
        store.evaluate(store.build(corpus)["content_id"])
        for corpus in (FIXTURES / "candidate.jsonl", contender)
    ]
    simultaneous_start = threading.Barrier(2)

    def run_promotion(report):
        writer = Store(state)
        simultaneous_start.wait(timeout=10)
        try:
            writer.promote(report["report_id"], expected)
        except IndexGateError as error:
            return error.code
        return "promoted"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(run_promotion, reports))
    return {
        "actors": 2,
        "synchronization": "threading.Barrier; independent Store and SQLite connections",
        "candidate_ids": [report["candidate_id"] for report in reports],
        "report_ids": [report["report_id"] for report in reports],
        "both_reports_passed": all(report["passed"] for report in reports),
        "expect_generation": expected,
        "outcomes": outcomes,
        "event_delta": len(store.history()["events"]) - prior_events,
        "final_generation": store.status()["generation"],
        "active_id": store.status()["active_id"],
    }


def corrupt_candidate(state):
    store = provision(state)
    candidate = store.build(FIXTURES / "candidate.jsonl")["content_id"]
    report = store.evaluate(candidate)
    # Alter only a disposable benchmark artifact after the passing report was recorded.
    artifact = state / "artifacts" / f"{candidate}.sqlite"
    with artifact.open("r+b") as handle:
        last_byte = handle.seek(-1, os.SEEK_END)
        original = handle.read(1)
        handle.seek(last_byte)
        handle.write(bytes([original[0] ^ 0x01]))
    return {
        "passing_report_before_corruption": report["passed"],
        "mutated_byte_offset": last_byte,
        **capture_rejection(store, store.promote, report["report_id"], 1),
    }


def diagnostic(state):
    store = Store(state)
    store.init(FIXTURES / "challenge.jsonl")
    # No diagnostic report is promoted. Sample the same ranker for each version
    # via evaluate while the challenge state has no active index.
    reports = {
        name: store.evaluate(store.build(FIXTURES / f"{name}.jsonl")["content_id"])
        for name in ("baseline", "candidate", "regressed")
    }
    examples = []
    for row in reports["candidate"]["queries"]:
        if row["candidate"]["recall_at_5"] == 0.0:
            examples.append(
                {
                    "id": row["id"],
                    "query": row["query"],
                    "expected_relevant_ids": row["relevant"],
                    "ranked_ids": row["candidate"]["ranked_ids"],
                    "explanation": (
                        "No shared indexed tokens returned a match"
                        if not row["candidate"]["ranked_ids"]
                        else "The returned token matches did not include any judged answer"
                    ),
                }
            )
    return {"gating": False, "quality": reports, "failure_examples": examples[:4]}


def scaling(base, queries, repeats):
    original = read_rows(FIXTURES / "baseline.jsonl")
    collections = []
    for size in (len(original), 1000, 10000):
        state = base / f"scale-{size}"
        corpus = base / f"corpus-{size}.jsonl"
        extras = [
            {
                "id": f"PAD-{i:05d}",
                "title": f"Botanical specimen cabinet {i:05d}",
                "text": f"Pressed sunflower label {i:05d}; petal count, herbarium shelf, and bloom observation.",
            }
            for i in range(size - len(original))
        ]
        write_rows(corpus, original + extras)
        store = Store(state)
        store.init(FIXTURES / "queries.jsonl")
        build = store.build(corpus)
        content_id = build["content_id"]
        report = store.evaluate(content_id)
        store.promote(report["report_id"], 0)
        rankings(store, queries)
        samples = []
        for _ in range(repeats):
            rankings(store, queries, samples)
        artifact = state / "artifacts" / f"{content_id}.sqlite"
        collections.append(
            {
                "document_count": build["document_count"],
                "content_id": content_id,
                "artifact_bytes": artifact.stat().st_size,
                "corpus": file_manifest(corpus),
                "suite_id": report["suite_id"],
                "metrics": report["candidate"],
                "search": {"warmup_queries": len(queries), **summarize(samples)},
            }
        )
    return {"padding": "Deterministic off-topic English herbarium records; FTS corpus statistics may still shift.", "collections": collections}


def run(repeats, scale):
    queries = read_rows(FIXTURES / "queries.jsonl")
    timings = defaultdict(list)
    search_samples = defaultdict(list)
    repeat_quality_match = True
    rollback_ranking_matches = []
    with tempfile.TemporaryDirectory(prefix="indexgate-benchmark-") as directory:
        base = Path(directory)
        contender = contender_corpus(base)
        for iteration in range(repeats):
            reports, observations, restored = search_release(
                base / f"main-{iteration}", queries, timings, search_samples,
                contender if iteration == 0 else None,
            )
            rollback_ranking_matches.append(restored)
            if iteration == 0:
                quality, operations = reports, observations
            else:
                repeat_quality_match = repeat_quality_match and reports == quality
        operations["rollback_matched_every_trial"] = all(rollback_ranking_matches)
        operations["race"] = [race(base / f"race-{trial}", contender) for trial in range(3)]
        operations["corrupt_candidate"] = corrupt_candidate(base / "corruption")
        result = {
            "schema_version": 1,
            "runtime": runtime(),
            "source_sha256": source_manifest(),
            "workload": {
                "fixtures": {path.name: file_manifest(path) for path in sorted(FIXTURES.glob("*.jsonl"))},
                "generated_contender": file_manifest(contender),
                "k": 5,
            },
            "quality": quality,
            "repeat_quality_match": repeat_quality_match,
            "diagnostic": diagnostic(base / "diagnostic"),
            "operations": operations,
            "latency": {
                "unit": "ms",
                "statistic": "nearest-rank percentiles",
                "clock": "perf_counter_ns",
                "search_scope": "In-process Store.search including registry lookup and artifact verification",
                "warmup": "One complete query pass per version and fresh state",
                "cache_policy": "OS and storage caches were not reset; no cold-cache measurements",
                "repeats": repeats,
                "search": {
                    key: {"warmup_queries": len(queries) * repeats, **summarize(values)}
                    for key, values in search_samples.items()
                },
                "operations": {key: summarize(values) for key, values in timings.items()},
            },
        }
        if scale:
            result["scaling"] = scaling(base, queries, repeats)
        return result


def passed(result):
    quality = result["quality"]
    ops = result["operations"]
    rejections = {
        "regressed_rejection": "quality_gate_failed",
        "relative_only_rejection": "quality_gate_failed",
        "stale_expected_generation": "conflict",
        "stale_report": "conflict",
        "aba_stale_report": "conflict",
        "corrupt_candidate": "integrity_error",
    }
    return (
        quality["baseline"]["passed"] and quality["candidate"]["passed"]
        and not quality["regressed"]["passed"] and not quality["relative_only"]["passed"]
        and {check["kind"] for check in quality["relative_only"]["checks"] if not check["passed"]} == {"relative"}
        and result["repeat_quality_match"] and ops["rollback_matched_every_trial"]
        and ops["contender_at_generation_one"]["passed"]
        and ops["recovery"]["status_and_history_match"] and ops["recovery"]["rankings_match"]
        and ops["corrupt_candidate"]["passing_report_before_corruption"]
        and all(ops[key]["unchanged"] and ops[key]["code"] == code for key, code in rejections.items())
        and all(
            trial["both_reports_passed"] and sorted(trial["outcomes"]) == ["conflict", "promoted"]
            and trial["event_delta"] == 1 and trial["final_generation"] == trial["expect_generation"] + 1
            for trial in ops["race"]
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, default=5, help="independent rebuilds and timed query passes (default: 5)")
    parser.add_argument("--output", type=Path, help="write JSON here instead of stdout")
    parser.add_argument("--scale", action="store_true", help="also measure deterministic synthetic collection sizes")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    result = run(args.repeats, args.scale)
    result["passed"] = passed(result)
    encoded = json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(encoded, encoding="utf-8")
    else:
        sys.stdout.write(encoded)
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
