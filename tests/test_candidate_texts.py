import pytest

from arxiv_search import openai_rerank as client
from arxiv_search.evaluate import candidate_texts as ct

FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">{}</feed>"""
ENTRY = """<entry><id>http://arxiv.org/abs/{id}</id><updated>{updated}</updated>
<title>{title}</title><summary> An  abstract
 about {title}. </summary><author><name>Ada Lovelace</name></author></entry>"""


def feed(*entries):
    return FEED.format("".join(ENTRY.format(**e) for e in entries))


def entry(pid, version, updated="2026-09-01T00:00:00Z", title="Ω-nets"):
    return {"arxiv_id": pid, "version": version, "updated": updated, "title": title,
            "abstract": f"Abstract of {title} v{version}", "authors": ["Ada Lovelace"]}


def test_parse_feed_reproduces_the_harvest_decoding_and_whitespace():
    parsed = ct.parse_feed(feed({"id": "2601.00001v2", "updated": "2026-09-01T00:00:00Z",
                                 "title": "Ω-nets"}))
    paper = parsed["2601.00001v2"]
    assert (paper["arxiv_id"], paper["version"]) == ("2601.00001", 2)
    assert paper["title"] == "Î©-nets"
    assert paper["abstract"] == "An abstract about Î©-nets."
    assert paper["authors"] == ["Ada Lovelace"]


def test_harvest_version_is_newest_version_before_the_harvest_day():
    history = {1: entry("p", 1, "2026-05-01T00:00:00Z"),
               2: entry("p", 2, "2026-10-19T23:59:59Z"),
               3: entry("p", 3, "2026-10-20T00:00:00Z")}
    assert ct.harvest_version(history[3], history)["version"] == 2
    with pytest.raises(ValueError, match="predates"):
        ct.harvest_version(history[3], {3: history[3]})


class FlakySession:
    """Drops the last entry of any multi-ID request, like the arXiv API sometimes does."""

    def __init__(self):
        self.requests = []

    def get(self, url, params, timeout):
        ids = params["id_list"].split(",")
        self.requests.append(ids)
        kept = ids[:-1] if len(ids) > 1 else ids
        text = feed(*({"id": i, "updated": "2026-09-01T00:00:00Z", "title": i} for i in kept))
        return type("Response", (), {"status_code": 200, "text": text})()


def test_fetch_retries_dropped_ids_and_caches_only_complete_replies(tmp_path):
    api = ct.Api(0, cache=tmp_path)
    api.session = FlakySession()
    ids = [f"2601.{i:05d}v1" for i in range(12)]
    entries, missing = api.fetch(ids)
    assert missing == [] and set(entries) == set(ids)
    assert [len(r) for r in api.session.requests] == [12, 1]
    assert len(list(tmp_path.glob("*.xml"))) == 1
    again = ct.Api(0, cache=tmp_path)
    again.session = FlakySession()
    assert again.fetch(ids[-1:])[0].keys() == {ids[-1]}
    assert again.session.requests == []


def test_resolve_versions_keeps_only_exact_key_matches_and_respects_verified_papers():
    fill = [f"f{i}" for i in range(9)]
    papers = {"a": entry("a", 2), "b": entry("b", 2), **{f: entry(f, 1) for f in fill}}
    histories = {"a": {1: entry("a", 1), 2: papers["a"]}, "b": {1: entry("b", 1), 2: papers["b"]}}
    queries = {"q1": {"query": "nets"}, "q2": {"query": "pins b"}, "q3": {"query": "needs b1"}}

    def request(qid, ids, text):
        payload = client.encode_score_payload(queries[qid]["query"], ids, text)
        return {"presented_ids": ids, "request_key": client.request_key(payload)}

    requests = {"q1": request("q1", ["a", *fill], {**papers, "a": histories["a"][1]}),
                "q2": request("q2", ["b", *fill], papers),
                "q3": request("q3", [*fill, "b"], {**papers, "b": histories["b"][1]})}
    assert ct.resolve_versions(papers, histories, queries, requests) == {"a": 1}
    assert papers["a"]["version"] == 1 and papers["b"]["version"] == 2
    assert ct.verify(papers, queries, requests) == {"q1": True, "q2": True, "q3": False}
