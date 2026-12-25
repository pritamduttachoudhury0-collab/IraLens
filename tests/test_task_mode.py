# -*- coding: utf-8 -*-
"""Task-first behavior: clarification, exact entities, evidence and recovery (offline)."""

import threading
import time

import pytest

from iralens import IraLens, TaskOptions
from iralens.errors import PageUnavailableError
from iralens.model import Artifact
from iralens.search.schema import EngineOutcome, RankedResult, SearchResponse
from iralens.tasks.evidence import evaluate, shipping_support
from iralens.tasks.planner import interpret_task
from iralens.tasks.runner import TaskRunner
from iralens.tasks.schema import TaskReport, TaskRequirement
from iralens.tasks.store import SingleFlight, TaskStore


def hit(url, title="Vendor", snippet="", engine="test"):
    return RankedResult(title, url, url, snippet, 1.0, {}, [engine], {engine: 1}, None, "unknown", [], [])


def response(query, hits=()):
    return SearchResponse(query, list(hits), [], [EngineOutcome("test", "results" if hits else "empty", "ok", len(hits))],
                          [], {}, {}, [], "none" if hits else "no_results")


def report(request, options=None):
    return TaskReport("task-" + "a" * 32, request, interpret_task(request, options))


def artifact(url, title, content, **metadata):
    return Artifact(title, url, "web", content=content, metadata=metadata)


def test_supplier_request_asks_one_question_and_no_search():
    calls = []
    runner = TaskRunner(lambda *a, **k: calls.append(a), lambda *a, **k: calls.append(a))
    result = runner.run(report("Find five suppliers shipping to Assam"), TaskOptions())
    assert result.status == "clarification_needed"
    assert result.plan.question.field == "product"
    assert len([r for r in result.plan.requirements if r.kind == "shipping"]) == 1
    assert result.plan.requirements[0].target == 5
    assert calls == []


def test_product_context_resolves_without_asking_and_routes_are_distinct():
    plan = interpret_task("Find five suppliers shipping to Assam", TaskOptions(context={"product": "solar panels"}))
    assert plan.question is None
    assert plan.entity["product"] == "solar panels"
    assert plan.entity["location"] == "Assam"
    assert len({r["query"] for r in plan.routes}) == len(plan.routes)
    assert any(r["role"] == "directory" for r in plan.routes)
    assert any(r["role"] == "catalog" for r in plan.routes)


def test_five_names_do_not_complete_without_shipping():
    vendors = [hit(f"https://vendor{i}.example/", f"Vendor {i} Solar Panel Supplier", "solar panel supplier") for i in range(5)]
    def search(query, **kwargs):
        return response(query, vendors if "indiamart" in query else [])
    def reader(url, **kwargs):
        return artifact(url, "Solar Panel Supplier", "We manufacture solar panels for industrial customers.")
    result = TaskRunner(search, reader).run(report("Find five solar panel suppliers shipping to Assam"), TaskOptions())
    assert result.status == "could_not_verify"
    assert not result.complete and len(result.candidates) == 5
    assert result.progress["verified"] == 0
    assert result.plan.requirements[0].status != "verified"
    assert any(a["role"] == "policy" for a in result.attempts)


def test_five_suppliers_complete_only_after_primary_shipping_and_identity():
    vendors = [hit(f"https://vendor{i}.example/", f"Vendor {i} Solar Panel Supplier", "solar panel supplier") for i in range(5)]
    def search(query, **kwargs):
        return response(query, vendors if "indiamart" in query else [])
    def reader(url, **kwargs):
        return artifact(url, "Solar Panel Supplier", "We manufacture solar panels for industrial customers. We ship to Assam.")
    result = TaskRunner(search, reader).run(report("Find five solar panel suppliers shipping to Assam"), TaskOptions())
    assert result.status == "complete" and result.complete
    assert result.progress["verified"] == 5
    assert len(result.deliverable()) == 5
    assert all(c["identity_verified"] and c["shipping_status"] == "verified" for c in result.candidates)
    for candidate in result.candidates:
        assert candidate["evidence_ids"]
        assert any(e["passage"] == "We ship to Assam." for e in result.evidence if e["id"] in candidate["evidence_ids"])
    assert all(e["source_type"] == "primary" for e in result.evidence)


def test_partial_is_explicit_and_not_accepted_by_default():
    vendors = [hit(f"https://vendor{i}.example/", f"Vendor {i} Solar Panel Supplier", "solar panel supplier") for i in range(3)]
    def search(query, **kwargs):
        return response(query, vendors if "indiamart" in query else [])
    def reader(url, **kwargs):
        return artifact(url, "Solar Panel Supplier", "We manufacture solar panels. We ship to Assam.")
    result = TaskRunner(search, reader).run(report("Find five solar panel suppliers shipping to Assam"), TaskOptions())
    assert result.status == "partial" and not result.complete
    assert result.progress["verified"] == 3
    assert result.next_actions == ["continue", "accept_partial"]


def test_shipping_semantics_reject_keyword_mentions_and_exclusions():
    assert shipping_support("We ship to Assam and Meghalaya.", "Assam") == "positive"
    assert shipping_support("Shipping is available across India.", "Assam") == "positive"
    assert shipping_support("We ship across India except Assam.", "Assam") == "negative"
    assert shipping_support("We do not ship to Assam.", "Assam") == "negative"
    assert shipping_support("We ship across India except Northeast India.", "Assam") == "negative"
    assert shipping_support("Our Assam warehouse stocks solar panels.", "Assam") is None
    assert shipping_support("Shipping policy. Assam is listed in our contact page.", "Assam") is None


def test_directory_is_discovery_only_not_shipping_evidence():
    requirement = TaskRequirement("shipping", "Shipping", "shipping", location="Assam")
    value = artifact("https://www.indiamart.com/vendor", "Vendor", "We ship to Assam.")
    assert evaluate(requirement, value, role="directory", entity={"location": "Assam"}) == []


def test_exact_arxiv_identifier_uses_canonical_url_and_rejects_wrong_paper():
    plan = interpret_task("What does arXiv:1706.03762 say?")
    assert plan.entity["canonical_url"] == "https://arxiv.org/abs/1706.03762"
    assert plan.routes[0] == {"role": "primary", "query": "", "engines": [], "url": "https://arxiv.org/abs/1706.03762", "filters": {}}
    wrong = artifact("https://arxiv.org/abs/9999.99999", "Wrong paper", "This paper cites arXiv 1706.03762 and says something else.")
    assert evaluate(plan.requirements[0], wrong, role="primary", entity=plan.entity) == []
    assert evaluate(plan.requirements[1], wrong, role="primary", entity=plan.entity, request="What does arXiv:1706.03762 say?") == []


def test_airport_resolution_does_not_confuse_iata_question_with_for():
    plan = interpret_task("What is the IATA code for Guwahati airport?")
    assert plan.entity["identifier"] == "GAU"
    assert plan.entity["airport"] == "Lokpriya Gopinath Bordoloi International Airport"
    assert plan.entity["canonical_url"] == "https://www.aai.aero/en/airports/guwahati"
    assert interpret_task("London airport").question.field == "airport"


def test_wrong_airport_search_hit_is_rejected_before_read():
    calls = []
    def search(query, **kwargs):
        return response(query, [hit("https://example.com/shillong", "Shillong Airport", "IATA: SHL")])
    def reader(url, **kwargs):
        calls.append(url)
        raise PageUnavailableError("missing", detail="404")
    result = TaskRunner(search, reader).run(report("What is the IATA code for Guwahati airport?"), TaskOptions())
    assert result.status == "could_not_verify"
    assert "https://example.com/shillong" not in calls


def test_primary_evidence_wins_secondary_conflict_and_conflict_is_shown():
    requirement = TaskRequirement("fact", "Fact", "fact", expected="42")
    primary = artifact("https://agency.gov/data", "Official", "The value is 42.")
    secondary = artifact("https://news.example/data", "News", "The value is not 42.")
    items = evaluate(requirement, primary, role="primary", entity={"canonical_url": "https://agency.gov/data"})
    items += evaluate(requirement, secondary, role="independent", entity={"canonical_url": "https://agency.gov/data"})
    for index, item in enumerate(items):
        item["id"] = f"e{index}"
    from iralens.tasks.evidence import resolve
    status, chosen, conflicts = resolve(items)
    assert status == "verified" and chosen[0]["source_type"] == "primary"
    assert conflicts and "Secondary" in conflicts[0]["explanation"]


def test_blocked_not_found_and_archive_are_documented():
    checked = []
    def search(query, **kwargs):
        checked.append(("search", query))
        return response(query)
    def reader(url, **kwargs):
        checked.append(("read", url))
        if url.startswith("https://web.archive.org"):
            return artifact(url, "Archive", "The original value is 42.")
        raise PageUnavailableError("missing", detail="404")
    def archive(url, **kwargs):
        checked.append(("archive", url))
        return {"url": "https://web.archive.org/web/20260101/https://agency.gov/data", "timestamp": "20260101000000"}
    options = TaskOptions(context={"url": "https://agency.gov/data", "expected": "42"})
    result = TaskRunner(search, reader, archive=archive).run(report("What is the value?", options), options)
    assert any(a["role"] == "archive" for a in result.attempts)
    assert any(a["status"] == "not_found" for a in result.attempts)
    assert result.status in ("complete", "could_not_verify", "partial")


def test_local_route_and_evidence_cache_respects_ttl(tmp_path):
    now = [1000.0]
    store = TaskStore(tmp_path, clock=lambda: now[0])
    entity = {"product": "solar", "location": "Assam"}
    item = {"id": "e1", "url": "https://vendor.example/shipping", "passage": "We ship to Assam.", "support": "positive", "source_type": "primary"}
    store.remember("commercial", entity, item["url"], "policy")
    store.remember_evidence("commercial", entity, item)
    assert store.evidence("commercial", entity, item["url"])
    assert store.routes("commercial", entity)[0]["uses"] == 1
    now[0] += 86401
    assert not store.evidence("commercial", entity, item["url"])
    assert store.due("commercial", entity)


def test_singleflight_merges_concurrent_duplicate_reads():
    flight = SingleFlight()
    gate = threading.Event()
    calls = []
    def work():
        calls.append(1)
        gate.wait(1)
        return "value"
    first = []
    t = threading.Thread(target=lambda: first.append(flight.run("same", work)))
    t.start()
    while not calls:
        time.sleep(0.001)
    second = []
    t2 = threading.Thread(target=lambda: second.append(flight.run("same", work)))
    t2.start()
    time.sleep(0.02)
    gate.set()
    t.join(1); t2.join(1)
    assert len(calls) == 1
    assert first == [("value", False)] and second == [("value", True)]


def test_facade_clarification_persists_and_can_continue_without_research(tmp_path):
    lens = IraLens()
    first = lens.task("Find five suppliers shipping to Assam")
    assert first.status == "clarification_needed"
    saved = lens.task(task_id=first.task_id, action="status")
    assert saved.plan.question.field == "product"
    # An explicit answer is stored; stop before network with a tiny budget and an injected runner.
    store = lens._task_service.store
    lens._task_service.runner_factory = lambda: TaskRunner(lambda *a, **k: response(a[0]), lambda *a, **k: None, store=store)
    resumed = lens.task(task_id=first.task_id, action="continue", answer="solar panels", options={"max_seconds": 0.1})
    assert resumed.plan.entity["product"] == "solar panels"
    assert resumed.status in ("could_not_verify", "partial", "complete")


def test_summarizer_cannot_mark_verified():
    def summarizer(result):
        result.status = "complete"
        result.complete = True
        return "A model summary"
    result = TaskRunner(lambda *a, **k: response(a[0]), lambda *a, **k: None, summarizer=summarizer).run(report("What is the value?"), TaskOptions())
    # The hook receives a copy so mutation cannot alter certification.
    assert result.status == "could_not_verify" and not result.complete
    assert result.summary == "A model summary"


def test_options_reject_invalid_and_unknown_fields():
    with pytest.raises(ValueError, match="unknown task option"):
        TaskOptions.build({"verified": True})
    with pytest.raises(ValueError, match="max_seconds"):
        TaskOptions(max_seconds=0)


def test_cli_task_clarification_is_json_and_does_not_search(capsys):
    from iralens.cli import main
    assert main(["task", "Find five suppliers shipping to Assam", "--json"]) == 0
    data = capsys.readouterr().out
    payload = __import__("json").loads(data)
    assert payload["status"] == "clarification_needed"
    assert payload["question"]["field"] == "product"


def test_mcp_task_is_advertised_and_dispatches_clarification():
    from iralens.mcp_server import MCPServer
    server = MCPServer()
    listing = server.handle({"id": 1, "method": "tools/list"})
    assert any(tool["name"] == "task" for tool in listing["result"]["tools"])
    result = server.handle({"id": 2, "method": "tools/call", "params": {"name": "task", "arguments": {"request": "Find five suppliers shipping to Assam"}}})
    assert result["result"]["content"]
    payload = __import__("json").loads(result["result"]["content"][0]["text"])
    assert payload["status"] == "clarification_needed"


def test_http_task_route_and_status(tmp_path):
    import http.client
    import threading
    from iralens.api import APIService, create_server
    lens = IraLens()
    service = APIService(lens)
    server = create_server("127.0.0.1", 0, api_key="test-token", service=service)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    def request(method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=3)
        data = __import__("json").dumps(body).encode() if body is not None else None
        conn.request(method, path, body=data, headers={"X-API-Key": "test-token", "Content-Type": "application/json"})
        response = conn.getresponse()
        value = __import__("json").loads(response.read())
        status = response.status
        conn.close()
        return status, value
    try:
        status, payload = request("POST", "/v1/tasks", {"request": "Find five suppliers shipping to Assam"})
        assert status == 200 and payload["status"] == "clarification_needed"
        status, saved = request("GET", "/v1/tasks/" + payload["task_id"])
        assert status == 200 and saved["task_id"] == payload["task_id"]
    finally:
        server.shutdown(); server.server_close(); thread.join(1); service.close()


def test_arxiv_exact_backend_uses_id_list_not_title_search(monkeypatch):
    from iralens.search.engines import arxiv
    from iralens.search.schema import SearchFilters
    seen = []
    def fetch(url, **kwargs):
        seen.append(url)
        return '<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>https://arxiv.org/abs/1706.03762v1</id><title>Attention Is All You Need</title></entry></feed>'
    monkeypatch.setattr(arxiv, "fetch_url_text", fetch)
    result = arxiv.ArxivBackend().search("arXiv:1706.03762", SearchFilters(), 5, None)
    assert "id_list=1706.03762" in seen[0] and "search_query" not in seen[0]
    assert len(result) == 1 and result[0].url.endswith("1706.03762v1")


def test_crossref_exact_backend_uses_work_endpoint(monkeypatch):
    from iralens.search.engines import crossref
    from iralens.search.schema import SearchFilters
    seen = []
    def fetch(url, **kwargs):
        seen.append(url)
        return '{"message":{"DOI":"10.1234/example","title":["Example"],"URL":"https://doi.org/10.1234/example"}}'
    monkeypatch.setattr(crossref, "fetch_url_text", fetch)
    result = crossref.CrossrefBackend().search("DOI:10.1234/example", SearchFilters(), 5, None)
    assert seen[0] == "https://api.crossref.org/works/10.1234/example"
    assert len(result) == 1


def test_embedded_arxiv_company_and_natural_date_are_resolved():
    assert interpret_task("What is 1706.03762 about?").entity["identifier"] == "1706.03762"
    company = interpret_task("Does Acme ship to Assam?")
    assert company.kind == "commercial" and company.entity["company"] == "Acme"
    dated = interpret_task("What did Microsoft announce on December 1, 2026?")
    assert dated.entity["company"] == "Microsoft" and dated.entity["date"] == "2026-12-01"


def test_airport_clarification_answer_resolves_alias():
    plan = interpret_task("London airport", answer="Heathrow")
    assert plan.question is None
    assert plan.entity["identifier"] == "LHR"
    assert plan.entity["canonical_url"] == "https://www.heathrow.com/"


def test_generic_keywords_do_not_verify_an_unrelated_passage():
    requirement = TaskRequirement("fact", "Establish the requested fact from a supporting passage, not a keyword match", "fact")
    value = artifact("https://agency.gov/data", "Official", "Assam is a state. The capital is not mentioned here.")
    assert evaluate(requirement, value, role="primary", entity={"canonical_url": "https://agency.gov/data"}, request="What is the capital of Assam?") == []
    value = artifact("https://agency.gov/data", "Official", "The capital of Assam is Dispur.")
    assert evaluate(requirement, value, role="primary", entity={"canonical_url": "https://agency.gov/data"}, request="What is the capital of Assam?")


def test_expected_value_requires_an_assertion_not_a_keyword():
    requirement = TaskRequirement("fact", "Establish the requested fact from a supporting passage, not a keyword match", "fact", expected="42")
    value = artifact("https://agency.gov/data", "Official", "The report lists 42 unrelated references.")
    assert evaluate(requirement, value, role="primary", entity={"canonical_url": "https://agency.gov/data"}, request="What is the value?") == []


def test_negative_shipping_answer_is_complete_but_not_an_eligible_supplier():
    url = "https://acme.example/"
    options = TaskOptions(context={"url": url, "company": "Acme"})
    def reader(target, **kwargs):
        return artifact(target, "Acme", "We do not ship to Assam.")
    result = TaskRunner(lambda *a, **k: response(a[0]), reader).run(report("Does Acme ship to Assam?", options), options)
    assert result.status == "complete" and result.complete
    assert result.deliverable()[0]["answer"] == "no"
    assert result.deliverable()[0]["shipping_status"] == "contradicted"


def test_evidence_cache_is_scoped_to_request(tmp_path):
    store = TaskStore(tmp_path)
    entity = {"canonical_url": "https://agency.gov/data"}
    item = {"id": "e1", "url": entity["canonical_url"], "passage": "The value is 42.", "support": "positive", "source_type": "primary"}
    store.remember_evidence("general", entity, item, request="What is the value?")
    assert store.evidence("general", entity, item["url"], request="What is the value?")
    assert not store.evidence("general", entity, item["url"], request="What is the date?")


def test_latest_release_passage_wins_when_dates_differ():
    url = "https://github.com/python/cpython/releases"
    options = TaskOptions(context={"url": url})
    def reader(target, **kwargs):
        return artifact(target, "Releases · python/cpython", "CPython 3.13.0 was released on 2024-10-07. CPython 3.14.2 was released on 2026-12-01.")
    result = TaskRunner(lambda *a, **k: response(a[0]), reader).run(report("Monitor releases from https://github.com/python/cpython", options), options)
    assert result.status == "complete"
    release = next(r for r in result.plan.requirements if r.kind == "release")
    selected = [e for e in result.evidence if e["id"] in release.evidence_ids]
    assert selected and selected[0]["published_at"] == "2026-12-01"


def test_search_outcomes_distinguish_blocked_from_empty():
    def search(query, **kwargs):
        return SearchResponse(query, [], [], [EngineOutcome("bing", "failed", "captcha", 0)], [], {}, {}, [], "engines_failed")
    result = TaskRunner(search, lambda *a, **k: None).run(report("What is the value?"), TaskOptions())
    assert result.verification_status == "blocked"
    assert any(a.get("status") == "blocked" for a in result.attempts)


def test_search_task_alias_and_planner_cannot_certify(capsys):
    from iralens.cli import main
    assert main(["search", "Find five suppliers shipping to Assam", "--task", "--json"]) == 0
    assert __import__("json").loads(capsys.readouterr().out)["status"] == "clarification_needed"
    plan = interpret_task("What is the value?", planner=lambda *a: {"requirements": [{"text": "Value", "status": "verified", "kind": "fact"}]})
    assert plan.requirements[0].status == "pending"


def test_fast_discovery_route_does_not_wait_for_slow_independent_route():
    vendors = [hit(f"https://vendor{i}.example/", f"Vendor {i} Solar Supplier") for i in range(5)]
    def search(query, **kwargs):
        if "indiamart" in query:
            return response(query, vendors)
        time.sleep(0.8)
        return response(query)
    def reader(url, **kwargs):
        return artifact(url, "Solar Panel Supplier", "We manufacture solar panels. We ship to Assam.")
    started = time.monotonic()
    result = TaskRunner(search, reader).run(report("Find five solar panel suppliers shipping to Assam"), TaskOptions(concurrency=6, max_seconds=3))
    assert result.status == "complete" and time.monotonic() - started < 0.6


def test_streaming_finishes_when_target_is_ready_not_after_slow_candidate():
    vendors = [hit("https://fast.example/", "Fast Solar Supplier"), hit("https://slow.example/", "Slow Solar Supplier")]
    def search(query, **kwargs):
        return response(query, vendors if "indiamart" in query else [])
    def reader(url, **kwargs):
        if "slow" in url:
            time.sleep(0.8)
        return artifact(url, "Solar Panel Supplier", "We manufacture solar panels. We ship to Assam.")
    started = time.monotonic()
    result = TaskRunner(search, reader).run(report("Find one solar panel supplier shipping to Assam"), TaskOptions(concurrency=2, max_seconds=3))
    assert result.status == "complete" and time.monotonic() - started < 0.6
    assert any(c.get("status") == "not_checked" for c in result.candidates)
