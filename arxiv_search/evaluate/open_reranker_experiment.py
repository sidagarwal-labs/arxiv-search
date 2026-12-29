"""Open-source cross-encoders vs the paid GPT rerankers: quality, cost and latency.

Issue #11. Every open model reorders the same frozen Decision36 top-50 that the GPT
rerankers saw, through sentence-transformers' `CrossEncoder` on a local CPU. All systems
are scored with the shared labels and scoring code, next to their API cost and
per-search reranking latency. Dev queries only; no paid inference, labeling or
embedding. Labels are mostly GPT-5.4 mini judgments, which may favour GPT rerankers.

python -m arxiv_search.evaluate.candidate_texts   # once, when corpus.jsonl is absent
python -m arxiv_search.evaluate.open_reranker_experiment
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import time
from pathlib import Path

import numpy as np

from arxiv_search import config
from arxiv_search.evaluate import candidate_texts, fusion_experiment as fusion, judge, metrics
from arxiv_search.evaluate import results_catalog as catalog
from arxiv_search.evaluate import cross_encoder_experiment as ce
from arxiv_search.evaluate.cross_encoder_experiment import freeze
from arxiv_search.evaluate.llm_score_safeguard import fuse
from arxiv_search.evaluate.rank_score_experiment import screen
from arxiv_search.search.rerank import rerank_prefix
from arxiv_search.search.text import paper_text

OUT = config.RESULTS_DIR / "open-reranker-dev"
DOC = config.PROJECT_ROOT / "docs" / "11-open-rerankers.md"
DEPTH = candidate_texts.DEPTH
MAX_LENGTH = 512
RRF_C = config.WORKING_BASELINE_RRF_C
RETRIEVAL = config.WORKING_BASELINE_SYSTEM
MODELS = {
    "minilm-l6": {
        "model": "cross-encoder/ms-marco-MiniLM-L6-v2",
        "revision": "233902d25c440f23af6f7d6e94d2946bac0bee0a", "license": "Apache-2.0",
        "parameters": "23M", "architecture": "BERT (6 layers)",
        "training": "MS MARCO passages; already regressed here (findings 24), kept as reference"},
    "gte-modernbert": {
        "model": "Alibaba-NLP/gte-reranker-modernbert-base",
        "revision": "f7481e6055501a30fb19d090657df9ec1f79ab2c", "license": "Apache-2.0",
        "parameters": "149M", "architecture": "ModernBERT base",
        "training": "General-domain English text-ranking mixture"},
    "bge-base": {
        "model": "BAAI/bge-reranker-base",
        "revision": "2cfc18c9415c912f9d8155881c133215df768a70", "license": "MIT",
        "parameters": "278M", "architecture": "XLM-RoBERTa base",
        "training": "Chinese/English retrieval mixture"},
    "bge-v2-m3": {
        "model": "BAAI/bge-reranker-v2-m3",
        "revision": "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e", "license": "Apache-2.0",
        "parameters": "568M", "architecture": "XLM-RoBERTa large (BGE-M3)",
        "training": "Multilingual retrieval mixture"},
}
SAFEGUARD = f"rrf-baseline+c={RRF_C}"
# Saved GPT systems on the same candidates; stages run in sequence, passes in parallel.
LLM_SYSTEMS = {
    "llm-mini-score-pilot+d=50": {
        "label": "GPT-5.4 mini top-50 scores, 1 pass, no safeguard",
        "path": "llm-score-dev100/llm-mini-score-pilot+d=50.run.json",
        "stages": {"mini50": 1}},
    f"llm-mini-score-pilot+d=50+{SAFEGUARD}": {
        "label": "D45: GPT-5.4 mini top-50, 1 pass + RRF safeguard",
        "path": f"llm-score-dev100/llm-mini-score-pilot+d=50+{SAFEGUARD}.run.json",
        "stages": {"mini50": 1}},
    f"llm-mini-score-pilot+d=50+avg2+{SAFEGUARD}": {
        "label": "D46: GPT-5.4 mini top-50, 2 passes + RRF safeguard",
        "path": f"llm-score-pass2/llm-mini-score-pilot+d=50+avg2+{SAFEGUARD}.run.json",
        "stages": {"mini50": 2}},
    config.RERANK_BASELINE_SYSTEM: {
        "label": "D47: D46 + GPT-5.4 mini top-20 refinement",
        "path": f"{config.RERANK_BASELINE_RUN_DIR}/{config.RERANK_BASELINE_SYSTEM}.run.json",
        "stages": {"mini50": 2, "mini20": 2}},
    "llm-gpt54-refine20+d=20+avg2+scores+pin1-d46": {
        "label": "D50 (approved): D46 + GPT-5.4 top-20 refinement",
        "path": "top20-confirm/llm-gpt54-refine20+d=20+avg2+scores+pin1-d46.run.json",
        "stages": {"mini50": 2, "gpt54-20": 2}},
}
D46 = f"llm-mini-score-pilot+d=50+avg2+{SAFEGUARD}"
D50 = "llm-gpt54-refine20+d=20+avg2+scores+pin1-d46"
# Folders whose saved responses are the passes of each stage.
STAGE_RESPONSES = {
    "mini50": [("llm-score-pilot", "llm-score-dev100"), ("llm-score-repeat", "llm-score-pass2")],
    "mini20": [("llm-score-refine",)],
    "gpt54-20": [("top20-model-pilot", "top20-confirm")],
}
JUDGE_FILL_REPORTS = ("llm-score-dev100", "llm-score-pass2", "llm-score-refine-pin")
LAYERS = ("d47", "completion")
# Saved MiniLM-L6 scores on the original corpus text: a per-pair title + abstract check.
REFERENCE_CACHE = config.RESULTS_DIR / "cross-encoder-dev" / "score-cache"
SCORE_TOLERANCE = 1e-4


def settings() -> dict[str, dict]:
    names = {}
    for key in MODELS:
        names[f"open-{key}+d={DEPTH}"] = {"model": key, "safeguard": False}
        names[f"open-{key}+d={DEPTH}+{SAFEGUARD}"] = {"model": key, "safeguard": True}
    return names


def plan() -> dict:
    return {
        "issue": "sidagarwal-labs/arxiv-search#11: reranker cost vs quality vs latency",
        "hypothesis": "Open cross-encoders trained for retrieval reranking reorder the "
                      "Decision36 top-50 better than retrieval order and close part of the "
                      "gap to the GPT-5.4 mini top-50 rerankers at zero API cost.",
        "candidates": "Decision36 top-50 per dev query: the papers in the frozen GPT-5.4 "
                      "mini requests, with their harvest-day text (see input_verification); "
                      "ranks 51-100 unchanged",
        "input_verification": (
            "Exact frozen request-key match (title, authors, abstract) where possible. "
            "Otherwise every top-50 pair's MiniLM-L6 score on the recovered title + abstract "
            "must match the saved corpus-text score in cross-encoder-dev/score-cache within "
            f"{SCORE_TOLERANCE:g}. Pairs failing both are listed, not dropped."),
        "analysis_sets": {
            "primary": "all 100 dev queries",
            "sensitivity": "dev queries whose open-model input passes input_verification",
        },
        "models": MODELS, "settings": settings(),
        "setting_rules": {
            "sort": "order the top-50 by cross-encoder score",
            "safeguard": f"equal-weight RRF c={RRF_C} of that order with retrieval order "
                         "(the Decision45/46 safeguard rule, `llm_score_safeguard.fuse`)",
        },
        "input": "query paired with title + abstract (`paper_text`); no authors, labels "
                 "or source identities",
        "inference": {
            "library": "sentence-transformers CrossEncoder", "device": "cpu",
            "dtype": "float32", "max_length": MAX_LENGTH, "trust_remote_code": False,
            "weights": "safetensors at the pinned revisions",
            "score": "raw relevance logit (identity activation); only order is used",
        },
        "comparisons": {
            "llm_systems": {n: s["label"] for n, s in LLM_SYSTEMS.items()},
            "retrieval_baseline": RETRIEVAL,
            "paired": "each open setting minus retrieval, D46 and D50; query-bootstrap 95% "
                      "intervals; nDCG@10 differences only when both top-10s are fully judged",
        },
        "label_layers": {
            "d47": "shared-labels/labels-d47.json: the leaderboard layer (primary)",
            "completion": "top20-label-completion: D47 + 99 AI-assisted labels; the only "
                          "layer where the approved D50 top-10 is fully judged (charts)",
        },
        "metrics": {
            "primary": "nDCG@10; valid only where every top-10 result is judged",
            "label_free": "source MRR@10 and source Recall@10/20 (single-target proxy)",
            "diagnostic": "nDCG@10 with unjudged as zero, and condensed nDCG@10 "
                          "(unjudged results removed); neither is a bound",
            "cost": "USD per search from saved API accounting; open models $0 API",
            "latency": "p50/p95 seconds per search added by reranking. Open models: local "
                       "CPU wall time for 50 pairs after warm-up, excluding model load. "
                       "GPT: saved per-call API latency; passes in parallel, stages in "
                       "sequence (an estimate, not a production measurement)",
        },
        "screen": "existing rank-score screen against the retrieval baseline (D47 labels)",
        "unjudged_policy": "No labels are added in this run. Missing top-10 pairs are "
                           "listed with a judge-fill cost estimate for owner approval.",
        "scope": "100 dev queries; held-out test untouched; exploratory after dev tuning",
        "decision": "Descriptive: report the cost and latency Pareto frontiers with intervals. "
                    "No threshold promotes anything. A label fill, test-set run or production "
                    "change needs a new preregistration and explicit owner approval.",
        "paid_calls": False, "automatic_promotion": False,
    }


def stage_latencies(base: dict, qids: list[str], root: Path = config.RESULTS_DIR) -> dict:
    """Per query and stage, the saved API latencies of each parallel pass."""
    top50 = {q: frozenset(base[q][:DEPTH]) for q in qids}
    calls = {stage: {q: [[] for _ in folders] for q in qids}
             for stage, folders in STAGE_RESPONSES.items()}
    for stage, passes in STAGE_RESPONSES.items():
        for index, folders in enumerate(passes):
            for folder in folders:
                for path in sorted((root / folder / "responses").glob("*.json")):
                    saved = json.loads(path.read_text(encoding="utf-8"))
                    if stage == "gpt54-20":
                        qid = path.stem.rsplit("-pass", 1)[0]
                        owners = [qid] if qid in top50 else []
                    else:
                        presented = set(saved["presented_ids"])
                        size = DEPTH if stage == "mini50" else config.RERANK_REFINE_DEPTH
                        if len(presented) != size:
                            continue
                        owners = [q for q in qids if presented <= top50[q]]
                    if len(owners) != 1:
                        raise ValueError(f"{path}: cannot map response to one dev query")
                    calls[stage][owners[0]][index].append(saved["usage"]["latency_seconds"])
    flat = {}
    for stage, by_query in calls.items():
        flat[stage] = {}
        for q, passes in by_query.items():
            values = [v for group in passes for v in group]
            expected = 2 if stage != "mini50" else None
            if stage == "mini50" and [len(g) for g in passes] != [1, 1]:
                raise ValueError(f"{q}: expected one saved call per top-50 pass")
            if expected and len(values) != expected:
                raise ValueError(f"{q}: expected {expected} saved {stage} calls")
            flat[stage][q] = values
    return flat


def llm_latency(stages: dict, latencies: dict) -> dict[str, float]:
    """Sequential stages; parallel passes finish with their slowest call."""
    qids = next(iter(latencies.values()))
    return {q: sum(max(latencies[stage][q][:passes]) for stage, passes in stages.items())
            for q in qids}


def percentiles(values: list[float]) -> dict:
    p50, p95 = np.percentile(values, [50, 95])
    return {"p50": float(p50), "p95": float(p95), "mean": float(np.mean(values)),
            "n": len(values)}


def llm_costs(root: Path = config.RESULTS_DIR) -> dict[str, float]:
    single = json.loads((root / config.RERANK_SINGLE_PASS_DIR / "report.json")
                        .read_text(encoding="utf-8"))["reranker_accounting"]
    one = single["accounted_usd"] / single["requests"]
    d46 = catalog._folder_cost_per_query(root, config.DECISION46_RUN_DIR)
    confirm = json.loads((root / "top20-confirm" / "report.json").read_text(encoding="utf-8"))
    costs = {
        "llm-mini-score-pilot+d=50": one, f"llm-mini-score-pilot+d=50+{SAFEGUARD}": one,
        D46: d46,
        config.RERANK_BASELINE_SYSTEM: catalog._folder_cost_per_query(
            root, config.RERANK_BASELINE_RUN_DIR),
        D50: d46 + confirm["usd_per_query"]["two_pass"],
    }
    if set(costs) != set(LLM_SYSTEMS) or any(v is None for v in costs.values()):
        raise ValueError("Missing saved accounting for a GPT system")
    return costs


def judge_cost_per_pair(root: Path = config.RESULTS_DIR) -> dict:
    usd = calls = 0
    for folder in JUDGE_FILL_REPORTS:
        report = json.loads((root / folder / "report.json").read_text(encoding="utf-8"))
        spend = report.get("judge_accounting") or report["accounting"]["judge"]
        usd += spend["usd"]
        calls += spend["calls"]
    return {"usd_per_pair": usd / calls, "pairs": calls,
            "source": [f"{f}/report.json" for f in JUDGE_FILL_REPORTS]}


def label_layers(root: Path = config.RESULTS_DIR) -> dict:
    _, raw, d47, _ = catalog.load_shared_labels(root, catalog.SHARED_LABELS_D47)
    completion_raw = (root / "top20-label-completion" / "labels.json").read_bytes()
    completion = json.loads(completion_raw)
    if completion["parent_sha256"] != hashlib.sha256(raw).hexdigest():
        raise ValueError("Completion labels were built on a different D47 layer")
    if set(completion["labels"]) != set(d47["labels"]) or any(
            completion["labels"][q].get(p) != g
            for q, grades in d47["labels"].items() for p, g in grades.items()):
        raise ValueError("Completion labels must preserve every D47 grade")
    return {
        "d47": {"snapshot": d47, "sha256": hashlib.sha256(raw).hexdigest(),
                "path": catalog.SHARED_LABELS_D47.as_posix()},
        "completion": {"snapshot": {"labels": completion["labels"],
                                    "query_ids": d47["query_ids"]},
                       "sha256": hashlib.sha256(completion_raw).hexdigest(),
                       "path": "top20-label-completion/labels.json"},
    }


def cache_key(spec: dict, query: str, ids: list[str], papers: dict) -> str:
    return fusion.fingerprint({
        "model": spec["model"], "revision": spec["revision"], "max_length": MAX_LENGTH,
        "dtype": "float32", "activation": "identity", "query": query,
        "papers": [[p, paper_text(papers[p])] for p in ids],
    })


def read_scores(path: Path, expected: str, ids: list[str]) -> dict | None:
    if not path.exists():
        return None
    value = json.loads(path.read_text(encoding="utf-8"))
    if value["input_sha256"] != expected:
        raise ValueError(f"{path}: cached cross-encoder inputs changed")
    scores = value["scores"]
    if (set(scores) != set(ids) or value["pairs"] != len(ids)
            or any(type(s) not in (int, float) or not np.isfinite(s) for s in scores.values())):
        raise ValueError(f"{path}: invalid or incomplete cross-encoder cache")
    return value


class CpuCrossEncoder:
    def __init__(self, spec: dict, threads: int):
        import torch
        from sentence_transformers import CrossEncoder

        torch.set_num_threads(threads)
        self.model = CrossEncoder(
            spec["model"], revision=spec["revision"], device="cpu", max_length=MAX_LENGTH,
            trust_remote_code=False, activation_fn=torch.nn.Identity(),
            model_kwargs={"dtype": torch.float32, "use_safetensors": True})
        self.tokenizer = self.model.tokenizer
        self.special = self.tokenizer.num_special_tokens_to_add(pair=True)
        self.versions = {p: importlib.metadata.version(p) for p in (
            "torch", "transformers", "tokenizers", "sentence-transformers")}
        self.model.predict([("warm-up query", "warm-up document")], show_progress_bar=False)

    def score(self, query: str, texts: list[str], batch_size: int) -> tuple[list[float], int, float]:
        query_length = len(self.tokenizer.encode(query, add_special_tokens=False))
        if query_length + self.special >= MAX_LENGTH:
            raise ValueError("Query exceeds the pair budget")
        lengths = self.tokenizer(texts, add_special_tokens=False, truncation=False,
                                 verbose=False)["input_ids"]
        truncated = sum(query_length + len(ids) + self.special > MAX_LENGTH for ids in lengths)
        start = time.perf_counter()
        scores = self.model.predict([(query, t) for t in texts], batch_size=batch_size,
                                    show_progress_bar=False, convert_to_numpy=True)
        seconds = time.perf_counter() - start
        scores = np.asarray(scores, dtype=np.float64).reshape(-1)
        if scores.shape != (len(texts),) or not np.isfinite(scores).all():
            raise ValueError("Invalid cross-encoder outputs")
        return [float(s) for s in scores], truncated, seconds


def verify_inputs(minilm: dict[str, dict], key_verified: list[str], qids: list[str],
                  reference: Path = REFERENCE_CACHE) -> dict:
    """Which queries' title + abstract inputs are proven equal to the frozen corpus text.

    A request-key match proves it outright. Otherwise MiniLM-L6 must reproduce the saved
    corpus-text score of every top-50 pair. A key-verified query that fails the score
    check means the scoring path itself differs, so that is an error.
    """
    status, mismatched, unchecked, worst = {}, {}, {}, 0.0
    compared = 0
    for q in qids:
        saved = json.loads((reference / f"{q}.json").read_text(encoding="utf-8"))["scores"]
        diffs = {p: abs(s - saved[p]) for p, s in minilm[q].items() if p in saved}
        compared += len(diffs)
        bad = sorted(p for p, d in diffs.items() if d > SCORE_TOLERANCE)
        missing = sorted(set(minilm[q]) - set(diffs))
        if q in key_verified and bad:
            raise ValueError(f"{q}: proven-identical text scored differently {bad}")
        worst = max([worst, *(d for p, d in diffs.items() if p not in bad)])
        if bad:
            mismatched[q] = {p: diffs[p] for p in bad}
        if missing:
            unchecked[q] = missing
        status[q] = ("request_key" if q in key_verified else
                     "cross_encoder_scores" if not bad and not missing else "unverified")
    return {"status": status, "compared_pairs": compared,
            "max_abs_difference_matched": worst, "tolerance": SCORE_TOLERANCE,
            "mismatched_pairs": mismatched, "unchecked_pairs": unchecked,
            "counts": {k: sum(v == k for v in status.values())
                       for k in ("request_key", "cross_encoder_scores", "unverified")}}


def subset_rows(rows: dict, qids: list[str]) -> dict:
    keep = set(qids)
    return {n: [r for r in per_query if r["query_id"] in keep] for n, per_query in rows.items()}


def mean_field(rows: list[dict], field: str) -> float | None:
    values = [r[field] for r in rows if r[field] is not None]
    return sum(values) / len(values) if values else None


def build_runs(base: dict, scores: dict[str, dict]) -> dict:
    """Both preregistered settings for every scored model; tails stay in retrieval order."""
    runs = {}
    for name, opts in settings().items():
        by_query = scores.get(opts["model"])
        if by_query is None:
            continue
        if set(by_query) != set(base):
            raise ValueError(f"{opts['model']}: scores must cover every dev query")
        sort = {q: rerank_prefix(base[q], by_query[q], DEPTH) for q in base}
        runs[name] = ({q: fuse(base[q], sort[q], DEPTH, RRF_C) for q in base}
                      if opts["safeguard"] else sort)
    return runs


def condensed_ndcg(ranked: list[str], grades: dict) -> float | None:
    return metrics.ndcg_at_k([p for p in ranked if p in grades], grades)


def score_layers(runs: dict, layers: dict, members: dict, queries: dict, qids: list[str]) -> dict:
    entries = {n: {"run": r, "paths": [], "metadata": {}} for n, r in runs.items()}
    scored = {}
    for layer, value in layers.items():
        labels = value["snapshot"]["labels"]
        results = catalog.score_catalog(entries, value["snapshot"], members, queries, qids,
                                        RETRIEVAL)
        for name, result in results.items():
            ndcg = [r["ndcg@10"] for r in result["per_query"] if r["ndcg@10"] is not None]
            condensed = [v for q in qids
                         if (v := condensed_ndcg(runs[name][q], labels[q])) is not None]
            mean, low, high = metrics.bootstrap_ci(ndcg)
            result["ndcg_ci95"] = [low, high]
            result["condensed_ndcg@10"] = sum(condensed) / len(condensed)
            result["missing_top10"] = {
                q: [p for p in runs[name][q][:10] if p not in labels[q]] for q in qids}
            result["missing_top10"] = {q: v for q, v in result["missing_top10"].items() if v}
        scored[layer] = results
    return scored


def paired(rows: dict, control: str, name: str, complete: bool) -> dict:
    fields = ["source_mrr@10", "source_recall@10", "source_recall@20"]
    if complete:
        fields.insert(0, "ndcg@10")
    return {f: {k: v for k, v in fusion.paired_rows(rows[control], rows[name], f).items()
                if k != "per_query_difference"} for f in fields}


def frontier(points: list[dict], x: str) -> list[str]:
    """Pareto set among fully judged points: nothing cheaper/faster is at least as good."""
    complete = [p for p in points if p["complete"]]
    keep = []
    for p in complete:
        if not any(o is not p and o[x] <= p[x] and o["y"] >= p["y"]
                   and (o[x] < p[x] or o["y"] > p["y"]) for o in complete):
            keep.append(p["key"])
    return keep


def _svg_panel(points: list[dict], x: str, xmax: float, ymin: float, ymax: float,
               left: float, title: str, xlabel: str, ylabel: str, y_field: str) -> list[str]:
    width, height, top, pad = 430, 300, 50, 50
    sx = lambda v: left + pad + v / xmax * (width - pad - 20)  # noqa: E731
    sy = lambda v: top + (ymax - v) / (ymax - ymin) * height  # noqa: E731
    parts = [f'<text x="{left + width / 2 + 15:.0f}" y="25" text-anchor="middle" '
             f'font-size="14" font-weight="bold">{title}</text>',
             f'<line x1="{sx(0):.1f}" y1="{sy(ymin):.1f}" x2="{sx(xmax):.1f}" '
             f'y2="{sy(ymin):.1f}" stroke="#333"/>',
             f'<line x1="{sx(0):.1f}" y1="{sy(ymin):.1f}" x2="{sx(0):.1f}" '
             f'y2="{sy(ymax):.1f}" stroke="#333"/>']
    for i in range(6):
        xv, yv = xmax * i / 5, ymin + (ymax - ymin) * i / 5
        parts += [
            f'<line x1="{sx(xv):.1f}" y1="{sy(ymin):.1f}" x2="{sx(xv):.1f}" y2="{sy(ymax):.1f}" '
            'stroke="#eee"/>',
            f'<text x="{sx(xv):.1f}" y="{sy(ymin) + 15:.1f}" text-anchor="middle" '
            f'font-size="10">{f"${xv:.3f}" if x == "cost" else f"{xv:.3g}"}</text>',
            f'<line x1="{sx(0):.1f}" y1="{sy(yv):.1f}" x2="{sx(xmax):.1f}" y2="{sy(yv):.1f}" '
            'stroke="#eee"/>',
            f'<text x="{sx(0) - 5:.1f}" y="{sy(yv) + 3:.1f}" text-anchor="end" '
            f'font-size="10">{yv:.2f}</text>']
    parts += [f'<text x="{sx(xmax / 2):.0f}" y="{sy(ymin) + 35:.0f}" text-anchor="middle" '
              f'font-size="11">{xlabel}</text>',
              f'<text x="{left + 12:.0f}" y="{sy((ymin + ymax) / 2):.0f}" text-anchor="middle" '
              f'font-size="11" transform="rotate(-90 {left + 12:.0f} '
              f'{sy((ymin + ymax) / 2):.0f})">{ylabel}</text>']
    panel = [{**p, "y": p[y_field], "complete": p["complete"] or y_field == "source_mrr"}
             for p in points]
    best = frontier(panel, x)
    line = sorted((p for p in panel if p["key"] in best), key=lambda p: p[x])
    if len(line) > 1:
        parts.append('<polyline fill="none" stroke="#2a7" stroke-width="2" points="' + " ".join(
            f"{sx(p[x]):.1f},{sy(p['y']):.1f}" for p in line) + '"/>')
    placed: list[tuple[float, float, float]] = []
    dots = [(sx(p[x]), sy(p["y"]), p["key"]) for p in panel]
    labels = {}
    for p in sorted(panel, key=lambda p: (sy(p["y"]), sx(p[x]))):
        cx, cy = sx(p[x]), sy(p["y"])
        w = 5.8 * len(p["short"])
        for step in range(40):
            dy = 11 * ((step + 1) // 2) * (1 if step % 2 else -1)
            lx, ly = cx + (6 if step == 0 else 16), cy - 6 + dy
            if top + 8 <= ly <= top + height + 2 and not any(
                    lx < ox + ow + 3 and ox < lx + w + 3 and abs(ly - oy) < 11
                    for ox, ow, oy in placed) and not any(
                    k != p["key"] and lx - 5 < px < lx + w + 5 and ly - 13 < py < ly + 5
                    for px, py, k in dots):
                break
        placed.append((lx, w, ly))
        labels[p["key"]] = (lx, ly)
    for p in panel:
        color = {"open": "#d62", "llm": "#36c", "retrieval": "#555"}[p["family"]]
        cx, cy = sx(p[x]), sy(p["y"])
        lx, ly = labels[p["key"]]
        if y_field == "ndcg" and p["complete"]:
            parts.append(f'<line x1="{cx:.1f}" y1="{sy(p["low"]):.1f}" x2="{cx:.1f}" '
                         f'y2="{sy(p["high"]):.1f}" stroke="{color}"/>')
        if y_field == "ndcg" and not p["complete"]:
            parts.append(f'<line x1="{cx:.1f}" y1="{cy:.1f}" x2="{cx:.1f}" '
                         f'y2="{sy(p["condensed"]):.1f}" stroke="{color}" '
                         'stroke-dasharray="3,3"/>')
        if x == "p50" and p.get("p95", 0) > p["p50"]:
            parts.append(f'<line x1="{cx:.1f}" y1="{cy:.1f}" x2="{sx(p["p95"]):.1f}" '
                         f'y2="{cy:.1f}" stroke="{color}" stroke-opacity="0.5"/>')
        if lx - cx > 10:
            parts.append(f'<line x1="{cx + 4:.1f}" y1="{cy:.1f}" x2="{lx - 2:.1f}" '
                         f'y2="{ly - 3:.1f}" stroke="{color}" stroke-opacity="0.7"/>')
        fill = color if p["complete"] else "white"
        parts += [f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="4.5" fill="{fill}" '
                  f'stroke="{color}" stroke-width="1.5"/>',
                  f'<text x="{lx:.1f}" y="{ly:.1f}" font-size="10" '
                  f'fill="{color}">{p["short"]}</text>']
    return parts


def chart(points: list[dict], x: str, xlabel: str, layer_note: str) -> str:
    reach = (lambda p: p.get("p95", p[x])) if x == "p50" else (lambda p: p[x])  # noqa: E731
    xmax = max(max(reach(p) for p in points) * 1.08, 1e-9)
    ndcg = [v for p in points for v in (p["ndcg"], p.get("high", p["ndcg"]), p["condensed"])]
    lo = [v for p in points for v in (p["ndcg"], p.get("low", p["ndcg"]))]
    ymin, ymax = np.floor(min(lo) * 20) / 20, min(1.0, np.ceil(max(ndcg) * 20) / 20)
    smin = np.floor(min(p["source_mrr"] for p in points) * 20) / 20
    smax = min(1.0, np.ceil(max(p["source_mrr"] for p in points) * 20) / 20)
    ymin, smin = min(ymin, ymax - 0.05), min(smin, smax - 0.05)
    body = (_svg_panel(points, x, xmax, ymin, ymax, 0, f"nDCG@10 vs {xlabel}", xlabel,
                       "nDCG@10", "ndcg")
            + _svg_panel(points, x, xmax, smin, smax, 470, f"Source MRR@10 vs {xlabel}",
                         xlabel, "Source MRR@10 (label-free)", "source_mrr"))
    legend = [
        "Filled: every top-10 result judged (bar: 95% bootstrap CI). Hollow: provisional; "
        "dashed to condensed nDCG.",
        "Green line: Pareto frontier among fully judged systems. Orange: open models; "
        "blue: GPT; grey: retrieval only.",
        layer_note,
    ]
    if x == "p50":
        legend.insert(1, "Horizontal whisker: p95 latency.")
    body += [f'<text x="10" y="{403 + 15 * i}" font-size="11">{line}</text>'
             for i, line in enumerate(legend)]
    height = 418 + 15 * len(legend)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="920" height="{height}" '
            f'viewBox="0 0 920 {height}" font-family="Arial, sans-serif">'
            f'<rect width="100%" height="100%" fill="white"/>' + "".join(body) + "</svg>\n")


def short_name(name: str) -> str:
    for key in MODELS:
        if name.startswith(f"open-{key}+"):
            return key + ("+rrf" if SAFEGUARD in name else "")
    return {RETRIEVAL: "D36 retrieval", "llm-mini-score-pilot+d=50": "mini sort",
            f"llm-mini-score-pilot+d=50+{SAFEGUARD}": "D45", D46: "D46",
            config.RERANK_BASELINE_SYSTEM: "D47", D50: "D50"}.get(name, name)


def chart_points(report: dict, layer: str) -> list[dict]:
    points = []
    for name, row in report["systems"].items():
        result = report["layers"][layer][name]
        points.append({
            "key": name, "short": short_name(name), "family": row["family"],
            "cost": row["usd_per_search"], "p50": row["latency"]["p50"],
            "p95": row["latency"]["p95"], "ndcg": result["ndcg@10"],
            "low": result["ndcg_ci95"][0], "high": result["ndcg_ci95"][1],
            "condensed": result["condensed_ndcg@10"], "complete": result["fully_judged"],
            "source_mrr": result["source_mrr@10"],
        })
    return points


def _fmt(value: float | None, digits: int = 4) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def summary_lines(report: dict) -> list[str]:
    """Plain facts from report.json; interpretation belongs in docs/03-findings.md."""
    systems, comp, d47 = report["systems"], report["layers"]["completion"], report["layers"]["d47"]
    open_names = [n for n, s in systems.items() if s["family"] == "open"]
    tag = lambda n: "" if comp[n]["fully_judged"] else " (provisional)"  # noqa: E731
    best = max(open_names, key=lambda n: comp[n]["condensed_ndcg@10"])
    best_src = max(open_names, key=lambda n: d47[n]["source_mrr@10"])
    src = report["paired"][best_src][D50]["source_mrr@10"]
    points = chart_points(report, "completion")
    labelled = [{**p, "y": p["ndcg"]} for p in points]
    label_free = [{**p, "y": p["source_mrr"], "complete": True} for p in points]
    names = lambda keys: ", ".join(f"`{short_name(k)}`" for k in keys)  # noqa: E731
    lat = [systems[n]["latency"]["p50"] for n in open_names]
    lat_text = (f"{min(lat):.2f}" if f"{min(lat):.2f}" == f"{max(lat):.2f}"
                else f"{min(lat):.2f}-{max(lat):.2f}")
    v = report["input_verification"]["counts"]
    return [
        f"- Best open setting by condensed nDCG@10: `{short_name(best)}`, nDCG@10 "
        f"{comp[best]['ndcg@10']:.4f}{tag(best)}, condensed {comp[best]['condensed_ndcg@10']:.4f}. "
        f"D50: {comp[D50]['ndcg@10']:.4f}; D46: {comp[D46]['ndcg@10']:.4f}{tag(D46)}; "
        f"retrieval only: {comp[RETRIEVAL]['ndcg@10']:.4f}{tag(RETRIEVAL)}.",
        f"- Best open setting by source MRR@10 (label-free): `{short_name(best_src)}` at "
        f"{d47[best_src]['source_mrr@10']:.4f} vs D50 {d47[D50]['source_mrr@10']:.4f} "
        f"(paired {src['difference']:+.4f} [{src['ci95'][0]:+.4f}, {src['ci95'][1]:+.4f}]).",
        f"- Pareto frontier, fully judged nDCG@10: cost {names(frontier(labelled, 'cost'))}; "
        f"latency {names(frontier(labelled, 'p50'))}.",
        f"- Pareto frontier, source MRR@10: cost {names(frontier(label_free, 'cost'))}; "
        f"latency {names(frontier(label_free, 'p50'))}.",
        f"- Open models: $0 API; CPU reranking p50 {lat_text} s per search. "
        f"D50: ${systems[D50]['usd_per_search']:.4f} and about "
        f"{systems[D50]['latency']['p50']:.2f} s p50 per search.",
        f"- Inputs: {v['request_key']} queries match the frozen request keys exactly, "
        f"{v['cross_encoder_scores']} more reproduce saved corpus-text scores, "
        f"{v['unverified']} unverified (sensitivity analysis below).",
    ]


def markdown(report: dict) -> tuple[str, str]:
    """(results-folder report, docs write-up); both are regenerated from report.json."""
    systems = report["systems"]
    order = sorted(systems, key=lambda n: (systems[n]["family"] != "retrieval",
                                           systems[n]["family"] != "llm", n))
    hw = report["hardware"]
    rows = [
        "| System | Family | $/search (API) | Rerank latency p50 / p95 s | "
        "nDCG@10 D47 | nDCG@10 completion | Condensed nDCG@10 | Judged@10 | "
        "Source MRR@10 | R@10 | R@20 |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name in order:
        s, d47, comp = systems[name], report["layers"]["d47"][name], \
            report["layers"]["completion"][name]
        flag = lambda r: _fmt(r["ndcg@10"]) + ("" if r["fully_judged"] else "*")  # noqa: E731
        rows.append(
            f"| `{short_name(name)}` | {s['family']} | ${s['usd_per_search']:.4f} | "
            f"{s['latency']['p50']:.2f} / {s['latency']['p95']:.2f} | {flag(d47)} | "
            f"{flag(comp)} | {_fmt(comp['condensed_ndcg@10'])} | "
            f"{comp['judged@10']:.1%} | {_fmt(d47['source_mrr@10'])} | "
            f"{d47['source_recall@10']:.0%} | {d47['source_recall@20']:.0%} |")
    fill = report["judge_fill"]
    open_names = [n for n in order if systems[n]["family"] == "open"]
    compare = [
        "| Open system | vs | Source MRR@10 Δ [95% CI] | R@10 Δ | nDCG@10 Δ (completion) |",
        "|---|---|---|---|---|",
    ]
    for name in open_names:
        for ref in (RETRIEVAL, D46, D50):
            p = report["paired"][name][ref]
            ndcg = p.get("ndcg@10")
            compare.append(
                f"| `{short_name(name)}` | {short_name(ref)} | "
                f"{p['source_mrr@10']['difference']:+.4f} "
                f"[{p['source_mrr@10']['ci95'][0]:+.4f}, {p['source_mrr@10']['ci95'][1]:+.4f}] | "
                f"{p['source_recall@10']['difference']:+.3f} | "
                + ("withheld: incomplete judgments" if ndcg is None else
                   f"{ndcg['difference']:+.4f} [{ndcg['ci95'][0]:+.4f}, {ndcg['ci95'][1]:+.4f}]")
                + " |")
    models = ["| Model | Revision | License | Size | Truncated docs | CPU seconds (100 queries) |",
              "|---|---|---|---|---|---|"]
    for key, run in report["inference"].items():
        spec = MODELS[key]
        models.append(f"| [`{spec['model']}`](https://huggingface.co/{spec['model']}) | "
                      f"`{spec['revision'][:10]}` | {spec['license']} | {spec['parameters']} | "
                      f"{run['truncated_documents']} | {run['seconds']:.0f} |")
    screens = ["| Open system | Screen vs retrieval (D47 labels) | Failed checks |",
               "|---|---|---|"]
    for name in open_names:
        check = report["screens"][name]
        screens.append(f"| `{short_name(name)}` | {'PASS' if check['passes'] else 'not passed'} | "
                       + (", ".join(k for k, v in check["checks"].items() if not v) or "—")
                       + " |")
    method = [
        "## Method", "",
        "- Candidates: the frozen Decision36 top-50 for each of the 100 dev queries, the same "
        "papers the GPT-5.4 mini requests presented. Ranks 51-100 stay in retrieval order.",
        f"- Two preregistered settings per model: sort the top-50 by cross-encoder score, or "
        f"the Decision45/46 safeguard (equal-weight RRF c={RRF_C} with retrieval order).",
        "- Open models run through `sentence_transformers.CrossEncoder` at pinned revisions, "
        f"safetensors, no remote code, float32, {MAX_LENGTH}-token pairs.",
        f"- Hardware: {hw['cpu']}; {hw['threads']} PyTorch threads, batch size "
        f"{hw['batch_size']}, below-normal priority on a shared machine "
        f"({hw['contention']}). Latency is local wall time per search for 50 pairs after a "
        "warm-up, excluding model load and retrieval; no score cache in the timed path.",
        "- GPT systems: `mini sort` sorts the top-50 by one GPT-5.4 mini scoring pass; D45 "
        "fuses that pass with retrieval order (the safeguard); D46 averages two passes before "
        "fusing; D47 adds two GPT-5.4 mini passes that refine the top 20, keeping rank 1; "
        "D50 (production) instead has two GPT-5.4 passes re-score the top 20, keeping rank 1.",
        "- GPT latency is estimated from each saved call's measured API latency: passes in "
        "parallel, stages in sequence. Those calls ran on other days, so network and provider "
        "load differ. Cost comes from the saved accounting.",
        "- Labels: GPT-5.4 mini judged the pooled pairs (100 grades are overridden by the "
        "GPT-6 ASTRA reference), and GPT-5.4 mini is also the D45-D47 reranker, so these "
        "labels may favour GPT rerankers. The completion layer adds 99 labels "
        "owner-attributed to GPT-6 Terra, the only layer where D50's top-10 is fully judged.",
    ]
    caveats = [
        "## Caveats", "",
        "- `*` marks provisional nDCG: some top-10 results are unjudged and count as zero. "
        "Condensed nDCG drops unjudged results instead. Neither is a bound on the filled value.",
        "- Source metrics are label-free but single-target: broad queries can have many good "
        "papers besides the source.",
        "- 100 synthetic dev queries; intervals are exploratory after repeated dev tuning. "
        "The 300 held-out queries were not read.",
        "- Candidate text came from the arXiv API because the corpus file is not tracked. It "
        "reproduces the original harvest's mojibake (UTF-8 decoded as ISO-8859-1, so \"Ω\" "
        "reads \"Î©\"), which the GPT requests also saw; Input verification shows how "
        "closely each query's text matches.",
        "- No promotion. Promotion is a separate decision after a judge fill.",
    ]
    v = report["input_verification"]
    recovery = v["text_recovery"]
    overrides = recovery.get("version_overrides", {})
    mismatch = "; ".join(f"`{q}`: " + ", ".join(f"{p} (score Δ {d:.3f})" for p, d in pairs.items())
                         for q, pairs in v["mismatched_pairs"].items()) or "none"
    verification = [
        "## Input verification", "",
        f"- {v['counts']['request_key']} of 100 queries reproduce the frozen GPT-5.4 mini "
        "request keys exactly (SHA-256 over query, order, titles, authors and abstracts)."
        + (f" {len(overrides)} of those needed an older arXiv version than the harvest-date "
           "rule picks (OAI metadata lagged a revision); each override was kept only on an "
           "exact key match." if overrides else ""),
        f"- {v['counts']['cross_encoder_scores']} more reproduce the saved MiniLM-L6 scores "
        f"on the original corpus text for all 50 pairs (|Δ| ≤ {v['tolerance']:g}; largest "
        f"matched |Δ| {v['max_abs_difference_matched']:.1e} over {v['compared_pairs']} pairs). "
        "Their title + abstract, the only open-model input, therefore matches; the key "
        "difference is presumably in author strings.",
        f"- {v['counts']['unverified']} unverified"
        + (f". Mismatched pairs: {mismatch}. No fetched arXiv version reproduces the saved "
           "score (possibly a metadata-only edit), so the harvest-rule version was used."
           if v["mismatched_pairs"] else "."),
    ]
    sens = report["sensitivity_verified_inputs"]
    sensitivity = [
        f"Primary results use all 100 queries. On the {len(sens['query_ids'])} queries "
        "with verified inputs:", "",
        "| Open system | nDCG@10 (completion) | Source MRR@10 | vs D50 source MRR@10 Δ [95% CI] |",
        "|---|---|---|---|",
    ]
    for name in open_names:
        means, p = sens["means"][name], sens["paired"][name][D50]["source_mrr@10"]
        sensitivity.append(
            f"| `{short_name(name)}` | {_fmt(means['ndcg@10'])} | {_fmt(means['source_mrr@10'])} | "
            f"{p['difference']:+.4f} [{p['ci95'][0]:+.4f}, {p['ci95'][1]:+.4f}] |")
    summary = summary_lines(report)
    next_steps = [
        "## Next step needing approval", "",
        f"Open systems leave **{fill['missing_pairs']}** top-10 pairs unjudged on the completion "
        f"layer, across {fill['queries']} queries. At the saved GPT-5.4 mini judge cost "
        f"(${fill['usd_per_pair']:.5f} per pair over {fill['basis_pairs']} fills), an "
        f"additive fill costs about **${fill['estimated_usd']:.2f}**. That makes every open "
        "nDCG final instead of provisional. It needs explicit owner approval and a hard cap.",
    ]
    report_md = "\n".join([
        "# Open-source rerankers vs GPT rerankers (dev)", "",
        "Generated by `python -m arxiv_search.evaluate.open_reranker_experiment`; "
        "write-up: [docs/11-open-rerankers.md](../../../docs/11-open-rerankers.md).", "",
        "## Summary", "", *summary, "",
        *method, "", "## All systems", "", *rows, "", "## Paired comparisons", "",
        "Candidate minus reference; query-bootstrap 95% intervals.", "", *compare, "",
        "## Sensitivity: verified inputs only", "", *sensitivity, "",
        "## Screens", "", *screens, "", "## Models", "", *models, "",
        *verification, "", *caveats, "", *next_steps, "",
    ])
    doc = "\n".join([
        "# Open-source rerankers: cost vs quality vs latency", "",
        "> Generated by `python -m arxiv_search.evaluate.open_reranker_experiment` from "
        "[report.json](../data/results/open-reranker-dev/report.json). Do not edit by hand.", "",
        "Can a free, local [Sentence Transformers](https://sbert.net) cross-encoder replace "
        "the paid GPT reranker? Each open model reorders exactly the top-50 candidates the GPT "
        "rerankers saw, and every system is scored on the same labels ([issue #11]"
        "(https://github.com/sidagarwal-labs/arxiv-search/issues/11)).", "",
        "## Summary", "", *summary, "",
        "![nDCG@10 and source MRR@10 vs cost per search]"
        "(../data/results/open-reranker-dev/quality-vs-cost.svg)", "",
        "![nDCG@10 and source MRR@10 vs reranking latency]"
        "(../data/results/open-reranker-dev/quality-vs-latency.svg)", "",
        "## Results", "", *rows, "",
        "`*` provisional (unjudged top-10 results count as zero). Judged@10 is on the "
        "completion layer. Source metrics need no labels.", "",
        "## Paired comparisons", "", *compare, "",
        "## Sensitivity: verified inputs only", "", *sensitivity, "",
        *method, "", "## Models", "", *models, "", *verification, "", *caveats, "",
        *next_steps, "",
        "Full tables, screens and per-query rows: "
        "[report.md](../data/results/open-reranker-dev/report.md), "
        "[report.json](../data/results/open-reranker-dev/report.json).", "",
    ])
    return report_md, doc


def _recovery_summary() -> dict:
    if (config.PROCESSED_DIR / "corpus.jsonl").exists():
        return {"source": "data/processed/corpus.jsonl"}
    raw = candidate_texts.RECEIPT.read_bytes()
    receipt = json.loads(raw)
    return {"source": receipt["source"], "receipt": "text-recovery.json",
            "receipt_sha256": hashlib.sha256(raw).hexdigest(),
            **{k: receipt[k] for k in ("verified_queries", "failed_queries",
                                       "version_overrides", "unavailable_versions")}}


def hardware(threads: int, batch_size: int, contention: str) -> dict:
    return {"cpu": os.environ.get("ARXIV_SEARCH_CPU_NAME") or platform.processor(),
            "logical_cpus": os.cpu_count(), "threads": threads, "batch_size": batch_size,
            "contention": contention, "platform": platform.platform()}


def below_normal_priority() -> None:
    if os.name == "nt":
        import ctypes

        kernel = ctypes.windll.kernel32
        kernel.SetPriorityClass(kernel.GetCurrentProcess(), 0x00004000)
    else:
        os.nice(5)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--threads", type=int, default=6)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--models", nargs="+", choices=list(MODELS), default=list(MODELS))
    parser.add_argument("--contention", default="no other heavy CPU job recorded",
                        help="free-text note on concurrent load, recorded with the timings")
    parser.add_argument("--report-only", action="store_true",
                        help="rebuild reports from caches; never load a model")
    args = parser.parse_args(argv)
    if not 1 <= args.threads <= 16 or not 1 <= args.batch_size <= 64:
        parser.error("threads must be 1..16 and batch size 1..64")
    below_normal_priority()
    OUT.mkdir(parents=True, exist_ok=True)
    freeze(OUT / "preregistration.json", plan())
    split = json.loads((config.EVAL_DIR / "split.json").read_text(encoding="utf-8"))
    qids = sorted(split["dev"])
    if len(qids) != 100 or set(qids) & set(split["test"]):
        raise ValueError("Expected 100 dev queries and a disjoint held-out test")
    queries = {q["query_id"]: q for q in judge.load_jsonl(config.EVAL_DIR / "queries.jsonl")}
    base, _ = candidate_texts.frozen_requests()
    papers, key_verified = candidate_texts.load_candidates()
    reference = (ce.MODEL, ce.REVISION, ce.MAX_LENGTH)
    if reference != (MODELS["minilm-l6"]["model"], MODELS["minilm-l6"]["revision"], MAX_LENGTH):
        raise ValueError("Saved cross-encoder scores no longer match the MiniLM-L6 setup")
    layers = label_layers()
    runs = {RETRIEVAL: base}
    for name, spec in LLM_SYSTEMS.items():
        run = json.loads((config.RESULTS_DIR / spec["path"]).read_text(encoding="utf-8"))
        for q in qids:
            if set(run[q][:DEPTH]) != set(base[q][:DEPTH]) or run[q][DEPTH:] != base[q][DEPTH:]:
                raise ValueError(f"{name}/{q}: not a reorder of the Decision36 top-50")
        runs[name] = run
    keys = {k: {q: cache_key(spec, queries[q]["query"], base[q][:DEPTH], papers) for q in qids}
            for k, spec in MODELS.items()}
    freeze(OUT / "input-provenance.json", {
        "retrieval_run_sha256": fusion.fingerprint(base),
        "llm_run_sha256": {n: fusion.fingerprint(runs[n]) for n in LLM_SYSTEMS},
        "label_layers": {k: {"path": v["path"], "sha256": v["sha256"]} for k, v in layers.items()},
        "candidate_text_sha256": fusion.fingerprint(
            {p: paper_text(papers[p]) for p in sorted({p for q in qids for p in base[q][:DEPTH]})}),
        "request_key_verified_queries": key_verified,
        "query_ids": qids, "cache_keys": keys,
    })
    scores, inference = {}, {}
    for key in MODELS:
        cache_dir = OUT / "score-cache" / key
        cache_dir.mkdir(parents=True, exist_ok=True)
        scorer, cached = None, {}
        for i, q in enumerate(qids, 1):
            ids = base[q][:DEPTH]
            path = cache_dir / f"{q}.json"
            value = read_scores(path, keys[key][q], ids)
            if value is None:
                if args.report_only or key not in args.models:
                    break
                if scorer is None:
                    scorer = CpuCrossEncoder(MODELS[key], args.threads)
                values, truncated, seconds = scorer.score(
                    queries[q]["query"], [paper_text(papers[p]) for p in ids], args.batch_size)
                value = {"input_sha256": keys[key][q], "scores": dict(zip(ids, values)),
                         "pairs": len(ids), "truncated_documents": truncated,
                         "seconds": seconds, "versions": scorer.versions,
                         "hardware": hardware(args.threads, args.batch_size, args.contention)}
                temp = path.with_suffix(".tmp")
                fusion._write_json(temp, value)
                temp.replace(path)
                print(f"{key} {i}/{len(qids)} {q}: {seconds:.2f}s", flush=True)
            cached[q] = value
        if len(cached) != len(qids):
            print(f"{key}: {len(cached)}/{len(qids)} cached queries; skipped", flush=True)
            continue
        scores[key] = {q: v["scores"] for q, v in cached.items()}
        inference[key] = {
            "seconds": sum(v["seconds"] for v in cached.values()),
            "pairs": sum(v["pairs"] for v in cached.values()),
            "truncated_documents": sum(v["truncated_documents"] for v in cached.values()),
            "latency": percentiles([v["seconds"] for v in cached.values()]),
            "hardware": sorted({json.dumps(v["hardware"], sort_keys=True)
                                for v in cached.values()}),
            "versions": sorted({json.dumps(v["versions"], sort_keys=True)
                                for v in cached.values()}),
        }
    if "minilm-l6" not in scores:
        raise SystemExit("Score minilm-l6 first: it verifies the candidate text")
    verification = verify_inputs(scores["minilm-l6"], key_verified, qids)
    verified = sorted(q for q, s in verification["status"].items() if s != "unverified")
    open_runs = build_runs(base, scores)
    runs.update(open_runs)
    members = {p: {} for r in runs.values() for ids in r.values() for p in ids}
    for value in layers.values():
        members.update({p: {} for grades in value["snapshot"]["labels"].values() for p in grades})
    members.update({queries[q]["source_arxiv_id"]: {} for q in qids})
    for name, run in runs.items():
        fusion.validate_run(name, run, qids, members, exact_depth=100)
    for name, run in open_runs.items():
        fusion._write_json(OUT / f"{name}.run.json", run)
    scored = score_layers(runs, layers, members, queries, qids)
    latencies = stage_latencies(base, qids)
    costs = llm_costs()
    systems = {}
    for name in runs:
        if name == RETRIEVAL:
            family, usd, latency = "retrieval", 0.0, {q: 0.0 for q in qids}
        elif name in LLM_SYSTEMS:
            family, usd = "llm", costs[name]
            latency = llm_latency(LLM_SYSTEMS[name]["stages"], latencies)
        else:
            key = settings()[name]["model"]
            family, usd = "open", 0.0
            latency = {q: v["seconds"] for q, v in
                       ((q, json.loads((OUT / "score-cache" / key / f"{q}.json")
                                       .read_text(encoding="utf-8"))) for q in qids)}
        systems[name] = {"family": family, "usd_per_search": usd,
                         "latency": percentiles(list(latency.values())),
                         "label": LLM_SYSTEMS.get(name, {}).get("label", name)}
    layer_rows = {}
    for layer, results in scored.items():
        layer_rows[layer] = {
            name: {"ndcg@10": r["all"]["ndcg@10"]["mean"], "ndcg_ci95": r["ndcg_ci95"],
                   "condensed_ndcg@10": r["condensed_ndcg@10"],
                   "fully_judged": r["top10_fully_judged"],
                   "judged@10": r["all"]["judged@10"]["mean"],
                   "precision@10": r["all"]["precision@10"]["mean"],
                   **{f: r["all"][f]["mean"] for f in (
                       "source_mrr@10", "source_recall@10", "source_recall@20")},
                   "by_query_type": {k: r["by_query_type"][k]["ndcg@10"]["mean"]
                                     for k in catalog.QUERY_TYPES},
                   "missing_top10_pairs": sum(map(len, r["missing_top10"].values()))}
            for name, r in results.items()}
    completion = scored["completion"]
    rows = {n: r["per_query"] for n, r in completion.items()}
    comparisons = {
        name: {ref: paired(rows, ref, name, completion[name]["top10_fully_judged"]
                           and completion[ref]["top10_fully_judged"])
               for ref in (RETRIEVAL, D46, D50)}
        for name in open_runs}
    verified_rows = subset_rows(rows, verified)
    sensitivity = {
        "query_ids": verified,
        "means": {n: {f: mean_field(r, f) for f in ("ndcg@10", "source_mrr@10")}
                  for n, r in verified_rows.items()},
        "paired": {name: {ref: paired(verified_rows, ref, name,
                                      completion[name]["top10_fully_judged"]
                                      and completion[ref]["top10_fully_judged"])
                          for ref in (D46, D50)} for name in open_runs},
    }
    labels47 = layers["d47"]["snapshot"]["labels"]
    screens = {n: screen(scored["d47"][n], scored["d47"][RETRIEVAL], runs[n], base,
                         queries, labels47) for n in open_runs}
    missing = {}
    for name in open_runs:
        for q, ids in completion[name]["missing_top10"].items():
            missing.setdefault(q, set()).update(ids)
    judge_cost = judge_cost_per_pair()
    pairs = sum(map(len, missing.values()))
    report = {
        "issue": 11, "promoted": False, "paid_calls": 0, "query_ids": qids,
        "systems": systems, "layers": layer_rows, "paired": comparisons, "screens": screens,
        "input_verification": {**verification, "text_recovery": _recovery_summary()},
        "sensitivity_verified_inputs": sensitivity,
        "inference": inference,
        "hardware": hardware(args.threads, args.batch_size, args.contention),
        "judge_fill": {"missing_pairs": pairs, "queries": len(missing),
                       "pairs": {q: sorted(v) for q, v in sorted(missing.items())},
                       "usd_per_pair": judge_cost["usd_per_pair"],
                       "basis_pairs": judge_cost["pairs"], "basis": judge_cost["source"],
                       "estimated_usd": pairs * judge_cost["usd_per_pair"]},
        "per_query": {layer: {n: r["per_query"] for n, r in results.items()}
                      for layer, results in scored.items()},
        "run_fingerprints": {n: fusion.fingerprint(r) for n, r in runs.items()},
    }
    if inference:
        report["hardware"] = json.loads(next(iter(inference.values()))["hardware"][0])
    fusion._write_json(OUT / "report.json", report)
    note = ("Labels: completion layer (D47 + 99 GPT-6 Terra). GPT-5.4 mini labels may "
            "favour GPT rerankers.")
    points = chart_points(report, "completion")
    (OUT / "quality-vs-cost.svg").write_text(
        chart(points, "cost", "USD per search (API)", note), encoding="utf-8")
    (OUT / "quality-vs-latency.svg").write_text(
        chart(points, "p50", "Reranking latency p50 (s)", note), encoding="utf-8")
    report_md, doc = markdown(report)
    (OUT / "report.md").write_text(report_md, encoding="utf-8")
    DOC.write_text(doc, encoding="utf-8")
    print(f"Scored {len(open_runs)} open settings and {len(LLM_SYSTEMS)} GPT systems; "
          f"{pairs} unjudged open top-10 pairs (~${report['judge_fill']['estimated_usd']:.2f} "
          "to fill); zero paid calls.", flush=True)


if __name__ == "__main__":
    main()
