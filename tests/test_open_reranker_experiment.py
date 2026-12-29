import json

import pytest

from arxiv_search.evaluate import open_reranker_experiment as ox
from arxiv_search.evaluate.llm_score_safeguard import fuse


def test_frozen_preregistration_matches_plan_and_pays_nothing():
    frozen = json.loads((ox.OUT / "preregistration.json").read_text(encoding="utf-8"))
    assert frozen == json.loads(json.dumps(ox.plan()))
    assert frozen["paid_calls"] is False and frozen["automatic_promotion"] is False
    assert all(len(spec["revision"]) == 40 for spec in frozen["models"].values())


def test_build_runs_reorders_only_the_top50_and_safeguard_uses_rrf():
    base = {"q": [str(i) for i in range(100)]}
    scores = {"minilm-l6": {"q": {p: float(i) for i, p in enumerate(base["q"][:50])}}}
    runs = ox.build_runs(base, scores)
    sort = runs["open-minilm-l6+d=50"]["q"]
    assert set(runs) == {"open-minilm-l6+d=50", "open-minilm-l6+d=50+rrf-baseline+c=30"}
    assert sort[:50] == list(reversed(base["q"][:50])) and sort[50:] == base["q"][50:]
    assert runs["open-minilm-l6+d=50+rrf-baseline+c=30"]["q"] == fuse(base["q"], sort, 50, 30)
    with pytest.raises(ValueError, match="every dev query"):
        ox.build_runs({**base, "q2": base["q"]}, scores)


def test_llm_latency_runs_passes_in_parallel_and_stages_in_sequence():
    latencies = {"mini50": {"q": [2.0, 3.0]}, "gpt54-20": {"q": [1.0, 4.0]}}
    assert ox.llm_latency({"mini50": 1}, latencies) == {"q": 2.0}
    assert ox.llm_latency({"mini50": 2, "gpt54-20": 2}, latencies) == {"q": 7.0}


def test_frontier_ignores_incomplete_points_and_drops_dominated_ones():
    points = [
        {"key": "free", "cost": 0.0, "y": 0.5, "complete": True},
        {"key": "paid", "cost": 0.05, "y": 0.7, "complete": True},
        {"key": "worse", "cost": 0.03, "y": 0.4, "complete": True},
        {"key": "tie", "cost": 0.06, "y": 0.7, "complete": True},
        {"key": "provisional", "cost": 0.0, "y": 0.9, "complete": False},
    ]
    assert ox.frontier(points, "cost") == ["free", "paid"]


def test_verify_inputs_uses_saved_scores_for_queries_without_a_key_match(tmp_path):
    saved = {"k": {"a": 1.0, "b": 2.0}, "s": {"a": 1.0, "b": 2.0},
             "u": {"a": 1.0, "b": 2.0}, "m": {"a": 1.0}}
    for q, scores in saved.items():
        (tmp_path / f"{q}.json").write_text(json.dumps({"scores": scores}))
    minilm = {"k": {"a": 1.0, "b": 2.0}, "s": {"a": 1.00001, "b": 2.0},
              "u": {"a": 1.0, "b": 2.5}, "m": {"a": 1.0, "b": 2.0}}
    result = ox.verify_inputs(minilm, ["k"], list(saved), tmp_path)
    assert result["status"] == {"k": "request_key", "s": "cross_encoder_scores",
                                "u": "unverified", "m": "unverified"}
    assert result["mismatched_pairs"] == {"u": {"b": 0.5}}
    assert result["unchecked_pairs"] == {"m": ["b"]}
    with pytest.raises(ValueError, match="scored differently"):
        ox.verify_inputs(minilm, ["u"], ["u"], tmp_path)


def test_cost_chart_axis_follows_cost_not_latency_whiskers():
    def point(key, cost, p50, p95):
        return {"key": key, "short": key, "family": "llm", "cost": cost, "p50": p50,
                "p95": p95, "ndcg": 0.8, "low": 0.75, "high": 0.85, "condensed": 0.8,
                "complete": True, "source_mrr": 0.7}
    points = [point("cheap", 0.0, 0.0, 0.0), point("paid", 0.05, 5.0, 8.0)]
    cost = ox.chart(points, "cost", "USD", "note")
    assert "$0.054" in cost and "8.64" not in cost
    assert "8.64" in ox.chart(points, "p50", "s", "note")
