"""Per-query comparison of two versions with a seeded paired bootstrap interval."""

import math
from random import Random

from ._data import IndexGateError

_METRICS = ("ndcg_at_5", "recall_at_5")
_TIE = 1e-12


def nearest_rank(ordered: list, fraction: float):
    return ordered[max(1, math.ceil(fraction * len(ordered))) - 1]


def _direction(delta: float) -> int:
    return 0 if abs(delta) <= _TIE else 1 if delta > 0 else -1


def compare(
    rows: list[dict], *, seed: int = 0, resamples: int = 10_000, confidence: float = 0.95
) -> dict:
    """Compare evaluation rows. Resampling keeps each query's two scores together."""
    if (
        type(seed) is not int or type(resamples) is not int or resamples < 1
        or not 0 < confidence < 1
    ):
        raise IndexGateError(
            "invalid_input", "seed must be an integer, resamples positive, confidence in (0, 1)"
        )
    count = len(rows)
    deltas = {
        metric: [row["candidate"][metric] - row["baseline"][metric] for row in rows]
        for metric in _METRICS
    }
    means = {metric: [] for metric in _METRICS}
    generator = Random(seed)
    for _ in range(resamples):
        # Both metrics use the same drawn queries. random() is stable across Python versions.
        drawn = [int(generator.random() * count) for _ in range(count)]
        for metric in _METRICS:
            values = deltas[metric]
            means[metric].append(math.fsum(values[i] for i in drawn) / count)

    metrics = {}
    tail = (1 - confidence) / 2
    for metric, values in deltas.items():
        directions = [_direction(value) for value in values]
        ordered = sorted(means[metric])
        metrics[metric] = {
            "wins": directions.count(1),
            "losses": directions.count(-1),
            "ties": directions.count(0),
            "mean_delta": math.fsum(values) / count,
            "interval": [nearest_rank(ordered, tail), nearest_rank(ordered, 1 - tail)],
        }
    changed = [
        {**row, "delta": {metric: deltas[metric][index] for metric in _METRICS}}
        for index, row in enumerate(rows)
        if any(_direction(deltas[metric][index]) for metric in _METRICS)
    ]
    changed.sort(key=lambda row: (*(row["delta"][metric] for metric in _METRICS), row["id"]))
    return {
        "query_count": count,
        "seed": seed,
        "resamples": resamples,
        "confidence": confidence,
        "metrics": metrics,
        "changed_queries": changed,
    }
