"""Fixed query suite, binary ranking metrics, and release gate v1."""

from collections.abc import Callable, Sequence
import math
from pathlib import Path

from ._data import IndexGateError, read_records, validate_text

K = 5
POLICY_ID = "v1"
_ABSOLUTE_MINIMUMS = {"ndcg_at_5": 0.80, "recall_at_5": 0.85}
_MAX_REGRESSION = 0.02


def read_suite(path: Path) -> list[dict]:
    queries = read_records(path, "suite", {"id", "query", "relevant"})
    for record in queries:
        validate_text(record["query"], "query")
        labels = record["relevant"]
        if not isinstance(labels, list) or not labels:
            raise IndexGateError("invalid_input", "relevant must be a nonempty list")
        unique = {validate_text(label, "relevant document ID") for label in labels}
        if len(unique) != len(labels):
            raise IndexGateError("invalid_input", "relevant must not contain duplicate IDs")
        record["relevant"] = sorted(unique)
    return queries


def ranked_metrics(ranked_ids: Sequence[str], relevant: Sequence[str]) -> dict[str, float]:
    targets = set(relevant)
    hits = set()
    gain = 0.0
    for rank, doc_id in enumerate(ranked_ids[:K], 1):
        if doc_id in targets and doc_id not in hits:
            hits.add(doc_id)
            gain += 1.0 / math.log2(rank + 1)
    ideal_gain = sum(1.0 / math.log2(rank + 1) for rank in range(1, min(K, len(targets)) + 1))
    return {
        "ndcg_at_5": gain / ideal_gain,
        "recall_at_5": len(hits) / len(targets),
    }


def _check(metric: str, kind: str, value: float, minimum: float) -> dict:
    return {
        "metric": metric,
        "kind": kind,
        "value": value,
        "minimum": minimum,
        "passed": value >= minimum,
    }


def assess(
    candidate: dict[str, float], baseline: dict[str, float] | None
) -> dict:
    checks = [
        _check(metric, "absolute", candidate[metric], minimum)
        for metric, minimum in _ABSOLUTE_MINIMUMS.items()
    ]
    delta = None
    if baseline is not None:
        delta = {metric: candidate[metric] - baseline[metric] for metric in _ABSOLUTE_MINIMUMS}
        # Compare against the minimum candidate value to preserve the inclusive
        # boundary when subtraction rounds the observed delta below -0.02.
        checks.extend(
            _check(metric, "relative", candidate[metric], baseline[metric] - _MAX_REGRESSION)
            for metric in _ABSOLUTE_MINIMUMS
        )
    return {"passed": all(check["passed"] for check in checks), "delta": delta, "checks": checks}


def _measure(ranked_ids: list[str], relevant: list[str]) -> dict:
    return {"ranked_ids": ranked_ids, **ranked_metrics(ranked_ids, relevant)}


def _macro(rows: list[dict], key: str) -> dict:
    return {
        metric: math.fsum(row[key][metric] for row in rows) / len(rows)
        for metric in _ABSOLUTE_MINIMUMS
    }


def evaluate(
    suite: list[dict],
    rank_candidate: Callable[[str], list[str]],
    rank_baseline: Callable[[str], list[str]] | None,
) -> dict:
    rows = []
    for record in suite:
        query = record["query"]
        relevant = record["relevant"]
        rows.append(
            {
                **record,
                "candidate": _measure(rank_candidate(query), relevant),
                "baseline": (
                    _measure(rank_baseline(query), relevant)
                    if rank_baseline is not None
                    else None
                ),
            }
        )
    candidate = _macro(rows, "candidate")
    baseline = _macro(rows, "baseline") if rank_baseline is not None else None
    return {
        "candidate": candidate,
        "baseline": baseline,
        "queries": rows,
        **assess(candidate, baseline),
    }
