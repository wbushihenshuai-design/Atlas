"""Memory semantic-threshold calibration harness (P03).

The serving ``semantic_min_score`` must be calibrated per embedding profile: the
fake-calibrated 0.12 admits false positives on real BGE-M3 (unrelated Chinese
cosine ~0.32–0.42). This harness embeds a labelled query/relevant/irrelevant
dataset, computes cosine scores, and recommends a separating threshold. It is
adapter-agnostic: run it with the real ONNX profile and a larger Chinese eval set
when the model is available; the fake adapter exercises the logic in tests.

This produces a *recommendation with evidence*, not a silent config change.
"""
from __future__ import annotations

from typing import Any

import numpy as np

from services.memory.embeddings import EmbeddingAdapter


def cosine_scores(adapter: EmbeddingAdapter, query: str, candidates: list[str]) -> list[float]:
    """Cosine of the query against each candidate (adapter rows are L2-normalized)."""
    if not candidates:
        return []
    matrix = adapter.embed([query, *candidates])
    query_vector = matrix[0]
    return [float(np.dot(query_vector, matrix[index + 1])) for index in range(len(candidates))]


def calibrate_threshold(adapter: EmbeddingAdapter, dataset: list[dict[str, Any]]) -> dict[str, Any]:
    """Recommend a semantic_min_score from labelled relevant/irrelevant examples.

    dataset: [{"query": str, "relevant": [str], "irrelevant": [str]}]. When the
    lowest relevant score exceeds the highest irrelevant score the classes are
    separable and the midpoint is recommended; otherwise the recommendation is
    conservative (gate all observed irrelevant) and ``separated`` is False.
    """
    relevant_scores: list[float] = []
    irrelevant_scores: list[float] = []
    for item in dataset:
        relevant = list(item.get("relevant", []))
        irrelevant = list(item.get("irrelevant", []))
        scores = cosine_scores(adapter, item["query"], relevant + irrelevant)
        relevant_scores.extend(scores[: len(relevant)])
        irrelevant_scores.extend(scores[len(relevant):])
    if not relevant_scores or not irrelevant_scores:
        raise ValueError("calibration dataset needs both relevant and irrelevant examples")
    min_relevant = min(relevant_scores)
    max_irrelevant = max(irrelevant_scores)
    separated = min_relevant > max_irrelevant
    threshold = (min_relevant + max_irrelevant) / 2 if separated else max_irrelevant
    return {
        "profile_id": adapter.profile.profile_id,
        "recommended_threshold": round(float(threshold), 4),
        "min_relevant": round(float(min_relevant), 4),
        "max_irrelevant": round(float(max_irrelevant), 4),
        "separated": separated,
        "n_relevant": len(relevant_scores),
        "n_irrelevant": len(irrelevant_scores),
    }
