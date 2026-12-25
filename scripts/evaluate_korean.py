"""Compare the unicode61 and hangul-bigram analyzers on the committed Korean sets."""
import argparse
from collections import defaultdict
import json
import math
from pathlib import Path
import random
import sys
import tempfile

SCRIPTS = Path(__file__).resolve().parent
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS.parent)]

from benchmark import FIXTURES, file_manifest, measure, read_rows, runtime, source_manifest, summarize
from indexgate import quality, regression, retrieval
from indexgate.store import Store

BASELINE, CANDIDATE = "unicode61", "hangul-bigram"
SEED = 20261223
RESAMPLES = 10_000
HELDOUT = FIXTURES / "heldout_ko"
METRICS = ("ndcg_at_5", "recall_at_5")


# Added after the measurement: which query types a bigram analyzer is meant to fix,
# and secondary labels an independent reviewer found doubtful.
POST_HOC_GROUPS = {"표기 차이 `COL`·`KEY`·`MIX`": ("COL", "KEY", "MIX"), "다른 낱말·복수 정답 `SYN`·`MUL`": ("SYN", "MUL")}
DOUBTFUL_LABELS = {("MUL-05", "HR-02"), ("MUL-09", "LOG-03"), ("MUL-10", "UTIL-01")}


def rank_ids(db, query):
    return [hit["doc_id"] for hit in retrieval.rank(db, query, quality.K)]


def build(directory, name, documents):
    paths = {}
    for analyzer in (BASELINE, CANDIDATE):
        path = directory / f"{name}-{analyzer}.sqlite"
        retrieval.write_artifact(path, documents, analyzer)
        paths[analyzer] = (path, retrieval.file_digest(path))
    return paths


def measure_set(paths, suite):
    with retrieval.open_artifact(*paths[BASELINE]) as old, retrieval.open_artifact(*paths[CANDIDATE]) as new:
        result = quality.evaluate(suite, lambda q: rank_ids(new, q), lambda q: rank_ids(old, q))
    rows = result["queries"]
    comparison = regression.compare(rows, seed=SEED, resamples=RESAMPLES)
    comparison.pop("changed_queries")
    groups = defaultdict(list)
    for row in rows:
        groups[row["id"].partition("-")[0]].append(row)
    return {
        BASELINE: result["baseline"],
        CANDIDATE: result["candidate"],
        "comparison": comparison,
        "groups": {
            name: {
                "queries": len(members),
                **{
                    analyzer: {m: math.fsum(row[side][m] for row in members) / len(members) for m in METRICS}
                    for analyzer, side in ((BASELINE, "baseline"), (CANDIDATE, "candidate"))
                },
            }
            for name, members in sorted(groups.items())
        } if len(groups) < len(rows) else {},
        "queries": rows,
    }


def average(rows, dropped=frozenset()):
    """Recompute mean metrics from recorded rankings, optionally without some labels."""
    result = {}
    for side in ("baseline", "candidate"):
        scores = [
            quality.ranked_metrics(
                row[side]["ranked_ids"], [label for label in row["relevant"] if (row["id"], label) not in dropped]
            )
            for row in rows
        ]
        result[side] = {m: math.fsum(score[m] for score in scores) / len(scores) for m in METRICS}
    return result


def breakdown(report):
    """Format the post-hoc split as a Markdown table without measuring again."""
    rows = report["results"]["sets"]["heldout_korean"]["queries"]
    lines = [("전체", rows, frozenset())]
    for name, prefixes in POST_HOC_GROUPS.items():
        lines.append((name, [row for row in rows if row["id"].partition("-")[0] in prefixes], frozenset()))
    lines.append(("전체, 의심 라벨 3개 제외", rows, DOUBTFUL_LABELS))
    table = ["| 새 평가셋 사후 분해 | 질의 | nDCG@5 기본 → 2글자 | Recall@5 기본 → 2글자 |", "| --- | ---: | ---: | ---: |"]
    for name, members, dropped in lines:
        scores = average(members, dropped)
        cells = (f"{scores['baseline'][m]:.3f} → {scores['candidate'][m]:.3f}".replace("0.", ".") for m in METRICS)
        table.append(f"| {name} | {len(members)} | {' | '.join(cells)} |")
    return "\n".join(table)


def measure_no_answer(paths, rows):
    result = {}
    for analyzer, (path, digest) in paths.items():
        with retrieval.open_artifact(path, digest) as db:
            ranked = {row["id"]: rank_ids(db, row["query"]) for row in rows}
        result[analyzer] = {
            "queries": len(rows),
            "queries_with_any_result": sum(bool(ids) for ids in ranked.values()),
            "ranked_ids": ranked,
        }
    return result


def release_gate(state):
    """Promote unicode61, then let the gate judge hangul-bigram over the same documents."""
    store = Store(state)
    store.init(FIXTURES / "queries.jsonl")
    corpus = FIXTURES / "candidate.jsonl"
    first = store.evaluate(store.build(corpus, BASELINE)["content_id"])
    store.promote(first["report_id"], 0)
    second = store.evaluate(store.build(corpus, CANDIDATE)["content_id"])
    return {key: second[key] for key in ("passed", "baseline", "candidate", "delta", "checks")}


def korean_padding(documents, size):
    """Shuffle existing sentences into more documents. For size and latency only."""
    generator = random.Random(SEED)
    sentences = [part.strip() + "." for row in documents for part in row["text"].split(". ")]
    titles = [row["title"] for row in documents]
    return documents + [
        {"id": f"PAD-{n:05d}", "title": titles[int(generator.random() * len(titles))],
         "text": " ".join(sentences[int(generator.random() * len(sentences))] for _ in range(3))}
        for n in range(size - len(documents))
    ]


def measure_cost(directory, documents, queries, repeats):
    collections = []
    for size in (len(documents), 10_000):
        paths = build(directory, f"size-{size}", korean_padding(documents, size))
        samples = {analyzer: [] for analyzer in paths}

        def search(analyzer, query):
            with retrieval.open_artifact(*paths[analyzer]) as db:
                return rank_ids(db, query)

        for repeat in range(repeats + 1):
            for query in queries:
                for analyzer in paths:
                    # The first pass is a warm-up.
                    measure(samples[analyzer] if repeat else [], search, analyzer, query)
        collections.append({
            "documents": size,
            **{
                analyzer: {"artifact_bytes": path.stat().st_size, "search": summarize(samples[analyzer])}
                for analyzer, (path, _) in paths.items()
            },
        })
    return {
        "scope": "In-process index checksum, open and rank. Registry, CLI start and HTTP are excluded.",
        "unit": "ms", "statistic": "nearest-rank percentiles", "repeats": repeats,
        "cache_policy": "One warm-up pass; OS caches were not reset",
        "collections": collections,
    }


def evaluate():
    documents = retrieval.read_corpus(FIXTURES / "candidate.jsonl")
    combined = sorted(documents + retrieval.read_corpus(HELDOUT / "documents.jsonl"), key=lambda row: row["id"])
    inputs = [FIXTURES / name for name in ("candidate.jsonl", "queries.jsonl", "challenge.jsonl")]
    inputs += sorted(HELDOUT.glob("*.jsonl"))
    with tempfile.TemporaryDirectory(prefix="indexgate-korean-") as temporary:
        directory = Path(temporary)
        original = build(directory, "original", documents)
        extended = build(directory, "extended", combined)
        return combined, {
            "inputs": {str(path.relative_to(FIXTURES)): file_manifest(path) for path in inputs},
            "k": quality.K,
            "sets": {
                "release": measure_set(original, quality.read_suite(FIXTURES / "queries.jsonl")),
                "old_korean": measure_set(original, quality.read_suite(FIXTURES / "challenge.jsonl")),
                "heldout_korean": measure_set(extended, quality.read_suite(HELDOUT / "queries.jsonl")),
            },
            "no_answer": measure_no_answer(extended, read_rows(HELDOUT / "no_answer.jsonl")),
            "release_gate": release_gate(directory / "state"),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--output", type=Path, help="measure everything and write JSON here")
    action.add_argument("--check", type=Path, help="recompute rankings and compare with this JSON")
    action.add_argument("--breakdown", type=Path, help="print the post-hoc split of this recorded JSON")
    parser.add_argument("--repeats", type=int, default=5, help="timed query passes (default: 5)")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be positive")
    if args.breakdown:
        print(breakdown(json.loads(args.breakdown.read_text(encoding="utf-8"))))
        return 0
    documents, result = evaluate()
    if args.check:
        recorded = json.loads(args.check.read_text(encoding="utf-8"))["results"]
        if json.loads(json.dumps(result)) != recorded:
            print("Recomputed Korean results differ from the recorded file.", file=sys.stderr)
            return 1
        print("Recomputed Korean results match the recorded file.")
        return 0
    queries = [row["query"] for row in read_rows(HELDOUT / "queries.jsonl")]
    with tempfile.TemporaryDirectory(prefix="indexgate-korean-cost-") as temporary:
        cost = measure_cost(Path(temporary), documents, queries, args.repeats)
    report = {
        "schema_version": 1, "runtime": runtime(),
        "source_sha256": {**source_manifest(), "scripts/evaluate_korean.py": file_manifest(Path(__file__))["sha256"]},
        "results": result, "cost": cost,
    }
    encoded = json.dumps(report, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    args.output.write_text(encoded, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
