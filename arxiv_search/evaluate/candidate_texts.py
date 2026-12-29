"""Recover the frozen Decision36 top-50 paper texts without the untracked corpus.

The reranker experiments only read title, abstract and authors for each dev query's
Decision36 top50. When `data/processed/corpus.jsonl` is unavailable, this module asks
arXiv's public API for the version that was current at the 2026-10-20 harvest and
checks it against every frozen GPT-5.4 mini request key. Those keys hash the query,
presentation order, titles, authors and abstracts, so a match proves byte-identical
candidate text; the receipt lists the queries that do not match. Free public metadata;
no model calls.

python -m arxiv_search.evaluate.candidate_texts
"""

from __future__ import annotations

import argparse
import itertools
import json
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from arxiv_search import config, openai_rerank as client
from arxiv_search.evaluate import fusion_experiment as fusion, judge
from arxiv_search.ingest.parse import clean_text

API_URL = "https://export.arxiv.org/api/query"
HARVEST = datetime(2026, 10, 20, tzinfo=timezone.utc)
DEPTH = 50
BATCH = 100
MAX_CHANGES = 2
SOURCE = config.RESULTS_DIR / "llm-score-dev100"
OUTPUT = config.PROCESSED_DIR / "candidate-texts.jsonl"
RECEIPT = config.RESULTS_DIR / "open-reranker-dev" / "text-recovery.json"
CACHE = config.RAW_DIR / "arxiv-api-candidates"
ATOM = {"a": "http://www.w3.org/2005/Atom"}
VERSIONED = re.compile(r"^(?P<id>\d{4}\.\d{4,5})v(?P<version>\d+)$")


def frozen_requests() -> tuple[dict, dict]:
    """Decision36 top50 per dev query and the frozen request keys that hashed its text."""
    base = json.loads((SOURCE / "fusion-shortlist+a=1+d=500.run.json").read_text(encoding="utf-8"))
    provenance = json.loads((SOURCE / "input-provenance.json").read_text(encoding="utf-8"))
    requests = {r["query_id"]: r for r in provenance["requests"]}
    if set(requests) != set(base) or len(base) != 100:
        raise ValueError("Expected one frozen request for each of the 100 dev queries")
    for qid, request in requests.items():
        if sorted(request["presented_ids"]) != sorted(base[qid][:DEPTH]):
            raise ValueError(f"{qid}: frozen request does not present the Decision36 top50")
    return base, requests


def harvest_text(raw: str | None) -> str:
    """Reproduce the original harvest decoding, mojibake included.

    `ingest.download` stored `requests`' `response.text`; arXiv's OAI responses do not
    declare a charset, so their UTF-8 was decoded as ISO-8859-1 ("Ω" became "Î©").
    `parse.clean_text` then collapsed whitespace, including NBSP/NEL produced that way.
    """
    return clean_text((raw or "").encode("utf-8").decode("latin-1"))


def parse_feed(xml_text: str) -> dict[str, dict]:
    """Atom entries keyed by versioned ID, normalized exactly like the frozen corpus."""
    root = ET.fromstring(xml_text)
    entries = {}
    for entry in root.iterfind("a:entry", ATOM):
        raw_id = entry.findtext("a:id", default="", namespaces=ATOM).rsplit("/abs/", 1)[-1]
        match = VERSIONED.match(raw_id)
        if match is None:
            raise ValueError(f"Unexpected arXiv entry ID: {raw_id!r}")
        entries[raw_id] = {
            "arxiv_id": match["id"], "version": int(match["version"]),
            "title": harvest_text(entry.findtext("a:title", default="", namespaces=ATOM)),
            "abstract": harvest_text(entry.findtext("a:summary", default="", namespaces=ATOM)),
            "authors": [harvest_text(a.findtext("a:name", default="", namespaces=ATOM))
                        for a in entry.iterfind("a:author", ATOM)],
            "updated": entry.findtext("a:updated", default="", namespaces=ATOM),
        }
    return entries


def harvest_version(latest: dict, history: dict[int, dict]) -> dict:
    """Newest version dated before the harvest day, given the fetched version history."""
    eligible = [v for v in history.values() if _date(v["updated"]) < HARVEST]
    if not eligible:
        raise ValueError(f"{latest['arxiv_id']}: no version predates the harvest")
    return max(eligible, key=lambda v: v["version"])


def _date(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _returned(requested: str, entries: dict[str, dict]) -> bool:
    if VERSIONED.match(requested):
        return requested in entries
    return any(e["arxiv_id"] == requested for e in entries.values())


class Api:
    """Polite arXiv API client; raw Atom replies are kept under the untracked data/raw."""

    def __init__(self, delay: float, cache: Path = CACHE):
        import requests

        self.session = requests.Session()
        self.session.headers["User-Agent"] = "arxiv-search-reranker-experiment/0.1"
        self.delay = delay
        self.cache = cache
        self.calls = 0
        self._last = 0.0

    def _get(self, ids: list[str]) -> dict[str, dict]:
        path = self.cache / f"{fusion.fingerprint(ids)}.xml"
        if path.exists():
            return parse_feed(path.read_text(encoding="utf-8"))
        for attempt in range(1, 6):
            wait = self._last + self.delay - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()
            self.calls += 1
            response = self.session.get(API_URL, params={
                "id_list": ",".join(ids), "max_results": len(ids)}, timeout=120)
            if response.status_code == 200:
                entries = parse_feed(response.text)
                if all(_returned(i, entries) for i in ids):
                    self.cache.mkdir(parents=True, exist_ok=True)
                    path.write_text(response.text, encoding="utf-8")
                return entries
            time.sleep(self.delay * 2 ** attempt)
        raise RuntimeError(f"arXiv API kept failing for {len(ids)} requested entries")

    def fetch(self, ids: list[str]) -> tuple[dict[str, dict], list[str]]:
        """Entries for `ids`; the API sometimes drops entries from large lists, so
        re-ask for the missing ones in smaller groups, then one at a time."""
        entries: dict[str, dict] = {}
        missing = list(ids)
        for size in (len(ids), 10, 1):
            pending, missing = missing, []
            for start in range(0, len(pending), size):
                chunk = pending[start:start + size]
                got = self._get(chunk)
                entries.update(got)
                missing += [i for i in chunk if not _returned(i, got)]
            if not missing:
                break
        return entries, missing


def recover(ids: list[str], api: Api) -> tuple[dict, dict, list[str]]:
    """Harvest-day text per paper plus every fetched version of multi-version papers."""
    latest = {}
    for start in range(0, len(ids), BATCH):
        found, missing = api.fetch(ids[start:start + BATCH])
        if missing:
            raise RuntimeError(f"arXiv API has no current record for {missing}")
        for entry in found.values():
            latest[entry["arxiv_id"]] = entry
        print(f"latest {min(start + BATCH, len(ids))}/{len(ids)}", flush=True)
    histories = {pid: {latest[pid]["version"]: latest[pid]} for pid in ids
                 if latest[pid]["version"] > 1}
    wanted = [f"{pid}v{v}" for pid, h in histories.items() for v in range(1, max(h))]
    unavailable = []
    for start in range(0, len(wanted), BATCH):
        found, missing = api.fetch(wanted[start:start + BATCH])
        unavailable += missing
        for entry in found.values():
            histories[entry["arxiv_id"]][entry["version"]] = entry
        print(f"history {min(start + BATCH, len(wanted))}/{len(wanted)}", flush=True)
    papers = {pid: harvest_version(latest[pid], histories[pid]) if pid in histories
              else latest[pid] for pid in ids}
    return papers, histories, sorted(unavailable)


def verify(papers: dict, queries: dict, requests: dict) -> dict[str, bool]:
    return {
        qid: client.request_key(client.encode_score_payload(
            queries[qid]["query"], r["presented_ids"], papers)) == r["request_key"]
        for qid, r in sorted(requests.items())
    }


def resolve_versions(papers: dict, histories: dict, queries: dict, requests: dict,
                     max_changes: int = MAX_CHANGES) -> dict[str, int]:
    """Version overrides that make failing request keys reproduce exactly.

    OAI-PMH metadata can lag a new version, so the harvest sometimes held an older
    version than its date suggests. For each failing query, try other fetched versions
    of up to `max_changes` papers that no verified query pins, and keep a combination
    only if the SHA-256 request key matches; a hash match proves the exact text.
    """
    checks = verify(papers, queries, requests)
    pinned = {p for q, ok in checks.items() if ok for p in requests[q]["presented_ids"]}
    overrides: dict[str, int] = {}
    for qid in sorted(q for q, ok in checks.items() if not ok):
        request = requests[qid]
        free = [p for p in request["presented_ids"]
                if len(histories.get(p, {})) > 1 and p not in pinned and p not in overrides]
        alternatives = {p: [e for v, e in sorted(histories[p].items())
                            if v != papers[p]["version"]] for p in free}
        match = _search(qid, free, alternatives, papers, queries, request, max_changes)
        if match:
            for entry in match:
                overrides[entry["arxiv_id"]] = entry["version"]
                papers[entry["arxiv_id"]] = entry
            pinned.update(request["presented_ids"])
    return overrides


def _search(qid, free, alternatives, papers, queries, request, max_changes):
    for size in range(1, max_changes + 1):
        for combo in itertools.combinations(free, size):
            for choice in itertools.product(*(alternatives[p] for p in combo)):
                trial = {**papers, **{e["arxiv_id"]: e for e in choice}}
                payload = client.encode_score_payload(
                    queries[qid]["query"], request["presented_ids"], trial)
                if client.request_key(payload) == request["request_key"]:
                    return list(choice)
    return None


def load_candidates() -> tuple[dict[str, dict], list[str]]:
    """Corpus or recovered texts, and the dev queries whose frozen request key reproduces.

    The key covers title, authors and abstract; callers must verify the remaining
    queries' title + abstract some other way before relying on them.
    """
    corpus = config.PROCESSED_DIR / "corpus.jsonl"
    path = corpus if corpus.exists() else OUTPUT
    if not path.exists():
        raise FileNotFoundError(
            "Need data/processed/corpus.jsonl or run "
            "`python -m arxiv_search.evaluate.candidate_texts` first")
    papers = {p["arxiv_id"]: p for p in judge.load_jsonl(path)}
    queries = {q["query_id"]: q for q in judge.load_jsonl(config.EVAL_DIR / "queries.jsonl")}
    _, requests = frozen_requests()
    checks = verify(papers, queries, requests)
    return papers, sorted(q for q, ok in checks.items() if ok)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delay", type=float, default=config.REQUEST_DELAY_SECONDS)
    args = parser.parse_args(argv)
    if args.delay < config.REQUEST_DELAY_SECONDS:
        parser.error("arXiv asks for at least three seconds between API requests")
    base, requests = frozen_requests()
    queries = {q["query_id"]: q for q in judge.load_jsonl(config.EVAL_DIR / "queries.jsonl")}
    ids = sorted({p for run in base.values() for p in run[:DEPTH]})
    api = Api(args.delay)
    papers, histories, unavailable = recover(ids, api)
    rule = {pid: papers[pid]["version"] for pid in histories}
    overrides = resolve_versions(papers, histories, queries, requests)
    checks = verify(papers, queries, requests)
    config.PROCESSED_DIR.mkdir(parents=True, exist_ok=True)
    temp = OUTPUT.with_suffix(".tmp")
    with temp.open("w", encoding="utf-8") as handle:
        for pid in ids:
            p = papers[pid]
            handle.write(json.dumps({k: p[k] for k in (
                "arxiv_id", "version", "title", "abstract", "authors")},
                ensure_ascii=False) + "\n")
    temp.replace(OUTPUT)
    RECEIPT.parent.mkdir(parents=True, exist_ok=True)
    fusion._write_json(RECEIPT, {
        "source": API_URL, "harvest_before": HARVEST.isoformat(), "depth": DEPTH,
        "papers": len(ids), "api_requests": api.calls,
        "version_rule": "newest version dated before the harvest day",
        "multi_version_papers": len(histories),
        "revised_after_harvest": sorted(
            pid for pid, h in histories.items() if _date(h[max(h)]["updated"]) >= HARVEST),
        "version_overrides": {pid: {"rule_version": rule[pid], "used_version": v}
                              for pid, v in sorted(overrides.items())},
        "override_search": f"other fetched versions of up to {MAX_CHANGES} unpinned papers "
                           "per failing query; kept only on an exact request-key match",
        "unavailable_versions": unavailable,
        "verified_queries": sum(checks.values()),
        "failed_queries": sorted(q for q, ok in checks.items() if not ok),
        "failed_note": "These keys also hash author strings; the experiment checks their "
                       "title + abstract against saved cross-encoder scores",
        "text_sha256": fusion.fingerprint({p: [papers[p]["title"], papers[p]["abstract"],
                                               papers[p]["authors"]] for p in ids}),
        "verification": "GPT-5.4 mini Decision46 first-pass request keys "
                        "(llm-score-dev100/input-provenance.json)",
        "text_file": "data/processed/candidate-texts.jsonl (untracked)",
    })
    print(f"{sum(checks.values())}/100 dev queries reproduce frozen request keys; "
          f"{len(overrides)} version overrides; {api.calls} API requests.", flush=True)


if __name__ == "__main__":
    main()
