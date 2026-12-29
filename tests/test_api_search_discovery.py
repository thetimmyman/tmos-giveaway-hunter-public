"""Automatic discovery through public API/worker paths with synthetic transport."""
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from giveaway_hunter import app as app_module
from giveaway_hunter import ody_search
from giveaway_hunter import worker
from giveaway_hunter.app import create_app
from giveaway_hunter.models import Candidate


TOKEN = "synthetic-discovery-api-token-at-least-32-characters"
ENDPOINT = "http://approved-search-fixture:8760/api/search/query"


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("GH_ODY_SEARCH_URL", ENDPOINT)
    monkeypatch.setenv("GH_ODY_SEARCH_PROVIDER", "brave")
    monkeypatch.setenv("GH_ODY_SEARCH_TOKEN", "ody_synthetic_discovery_fixture")
    return ody_search.approval_descriptor(ENDPOINT, "brave")


def forbidden_fetch(*args, **kwargs):
    pytest.fail("metadata search must not fetch feeds or result landing pages")


def test_search_poll_dispatches_metadata_batch_without_landing_fetch(configured, monkeypatch):
    source = {"id": "source-fixture", "url": ENDPOINT, "approved": True,
              "enabled": True, "_poll_id": "poll-fixture", **configured}
    candidate = Candidate(url="https://sponsor.example.com/draw", title="Synthetic laptop giveaway",
                          entry_limit=None)
    calls = []

    def discover(actual):
        assert actual == source
        calls.append("metadata")
        return {"candidates": [candidate], "examined": 2, "skipped": {"uncertain": 1},
                **{key: configured[key] for key in ("provider", "query_set_version", "query_set_sha256")}}

    def ingest(candidates, sid, poll_id):
        assert candidates == [candidate] and sid == source["id"] and poll_id == "poll-fixture"
        calls.append("atomic-batch")
        return [{"created": 1, "duplicate_held": 0, "ambiguous": 0, "skipped_cap": 0}]

    endings = []
    store = SimpleNamespace(source_poll_start=lambda sid, trigger: source,
                            ingest_search_metadata=ingest,
                            source_poll_end=lambda *args, **kwargs: endings.append((args, kwargs)))
    monkeypatch.setattr(ody_search, "discovery_results", discover)
    monkeypatch.setattr(app_module, "fetch_page", forbidden_fetch)
    result = app_module.poll_source(store, source["id"], trigger="worker")
    assert result == {"kind": "ody-search", "source_id": source["id"], "examined": 2,
                      "created": 1, "duplicate_held": 0, "ambiguous": 0, "skipped_cap": 0,
                      "skipped": {"uncertain": 1}, **{key: configured[key] for key in
                      ("provider", "query_set_version", "query_set_sha256")}}
    assert calls == ["metadata", "atomic-batch"]
    assert endings == [((source["id"], "poll-fixture"), {"result": result})]


@pytest.fixture
def client(store, configured):
    with TestClient(create_app(store, TOKEN)) as client:
        client.headers["Authorization"] = "Bearer " + TOKEN
        yield client


def source_request(configured):
    return {"url": ENDPOINT, "name": "Approved synthetic metadata search", "approved": True,
            "policy_notes": "Synthetic approved integration; public metadata only; no network in tests.",
            "kind": "ody-search", "provider": "brave", "query_set_sha256": configured["query_set_sha256"]}


def test_api_reapproval_reaches_store_authority(configured):
    calls = []

    def reapprove(*args, **kwargs):
        calls.append((args, kwargs))
        return {"id": "source-fixture", "enabled": False}

    store = SimpleNamespace(migrate=lambda: None, reapprove_source=reapprove)
    with TestClient(create_app(store, TOKEN)) as client:
        client.headers["Authorization"] = "Bearer " + TOKEN
        response = client.post("/api/v1/sources/source-fixture/approval", json=source_request(configured))
    assert response.status_code == 200
    assert response.json() == {"id": "source-fixture", "enabled": False}
    assert calls == [(("source-fixture", ENDPOINT, "Approved synthetic metadata search", True, "operator",
                       "Synthetic approved integration; public metadata only; no network in tests."),
                      {"kind": "ody-search", "provider": "brave",
                       "query_set_sha256": configured["query_set_sha256"]})]


def approve_enable(client, configured):
    response = client.post("/api/v1/sources", json=source_request(configured))
    assert response.status_code == 200, response.text
    sid = response.json()["id"]
    enabled = client.put(f"/api/v1/sources/{sid}/enabled", json={"enabled": True})
    assert enabled.status_code == 200, enabled.text
    return sid


def test_search_source_requires_explicit_descriptor_and_starts_disabled(client, store, configured, monkeypatch):
    request = source_request(configured)
    for change in ({"query_set_sha256": "0"*64}, {"provider": "serper"},
                   {"url": "http://arbitrary-fixture/api/search/query"}, {"kind": "rss"}):
        assert client.post("/api/v1/sources", json=request | change).status_code in {409, 422}
    assert client.post("/api/v1/sources", json=request | {"kind": "unknown"}).status_code == 422
    assert client.post("/api/v1/sources", json=request | {"unexpected": True}).status_code == 422
    monkeypatch.delenv("GH_ODY_SEARCH_TOKEN")  # Approval never reads or requires credentials.
    response = client.post("/api/v1/sources", json=request)
    assert response.status_code == 200, response.text
    source = response.json()
    assert source["enabled"] is False
    assert source["kind"] == "ody-search" and source["poll"]["status"] == "never-polled"
    assert client.post(f"/api/v1/sources/{source['id']}/poll", json={}).status_code == 409
    monkeypatch.setenv("GH_ODY_SEARCH_PROVIDER", "serper")
    assert client.put(f"/api/v1/sources/{source['id']}/enabled", json={"enabled": True}).status_code == 409
    assert store.list_candidates() == []


def synthetic_transport(reads, *, fail_query=None, empty=False, no_matches=False):
    def transport(url, body, headers, **kwargs):
        assert url == ENDPOINT and headers["Authorization"] == "Bearer ody_synthetic_discovery_fixture"
        payload = json.loads(body)
        reads.append(payload)
        if fail_query == len(reads):
            return 200, {"content-type": "application/json"}, b'{"error":"synthetic-sensitive-provider-text"}'
        rows = [] if empty else [{"url": "https://sponsor.example.com/draw?utm_source=search",
            "title": "Synthetic laptop giveaway" if not no_matches else "Laptop product news",
            "snippet": "Enter to win a laptop. Official rules apply." if not no_matches else "A new laptop is available."}]
        return 200, {"content-type": "application/json"}, json.dumps(
            {"results": rows, "provider": "brave", "time": .01}).encode()
    return transport


def worker_boundaries(monkeypatch, reads, **transport_options):
    monkeypatch.setattr(ody_search, "_normal_transport", synthetic_transport(reads, **transport_options))
    monkeypatch.setattr(app_module, "fetch_page", forbidden_fetch)
    monkeypatch.setattr(worker, "poll_mailbox", lambda store: {"enabled": False})
    monkeypatch.setattr(worker, "deliver", lambda store: {"enabled": False})


def source_overview(client, sid):
    return next(source for source in client.get("/api/v1/overview").json()["sources"] if source["id"] == sid)


def test_compare_then_enrich_a_search_lead_in_place_without_a_second_draw(
        client, store, configured, monkeypatch):
    approve_enable(client, configured)
    reads = []
    worker_boundaries(monkeypatch, reads)
    assert worker.cycle(store)["sources"] == 1
    [before] = client.get("/api/v1/overview").json()["candidates"]
    path = "/api/v1/candidates/" + before["id"]
    data = {"version": before["version"], "url": "https://sponsor.example.com/rules",
            "text": "Sponsor: Example\nLimit one entry per person per day (PT).\n"
                    "Entries close December 15, 2035 at 2:00 pm PT."}
    response = client.post(path + "/rules-preview", json=data)
    assert response.status_code == 200
    preview = response.json()
    assert len(reads) == 3
    [unchanged] = client.get("/api/v1/overview").json()["candidates"]
    assert unchanged["candidate"] == before["candidate"] and unchanged["version"] == before["version"]
    patch = {"version": preview["version"], "candidate": preview["changes"]}
    assert client.patch(path, json=patch).status_code == 200
    assert client.patch(path, json=patch).status_code == 409
    [after] = client.get("/api/v1/overview").json()["candidates"]
    assert after["id"] == before["id"] and after["version"] == before["version"] + 1
    assert after["candidate"]["url"] == before["candidate"]["url"]
    assert after["candidate"]["entry_frequency"] == "calendar-day"
    assert after["candidate"]["entry_timezone"] == "America/Los_Angeles"
    assert after["ranking"]["evidence"] == "rules-linked"
    assert after["assessment"]["blocked"] and not after["candidate"]["rules_verified"]
    assert not client.get(path).json()["submissions"]


def test_worker_birth_and_due_refresh_hold_duplicate_without_candidate_mutation(
        client, store, configured, monkeypatch):
    sid = approve_enable(client, configured)
    reads = []
    worker_boundaries(monkeypatch, reads)
    assert worker.cycle(store)["sources"] == 1
    assert len(reads) == 3
    records = store.list_candidates()
    assert len(records) == 1
    cid = records[0]["id"]
    before = deepcopy(store.get(cid))
    before_events = store.events(cid)
    assert before["state"] == "discovered" and before["version"] == 1
    assert before["candidate"]["entry_limit"] is None
    assert before["candidate"]["rules_verified"] is False
    assert before["candidate"]["sponsor_verified"] is False
    first = source_overview(client, sid)["poll"]
    assert first["status"] == "succeeded" and first["trigger"] == "worker"
    assert first["result"]["created"] == 1
    assert first["result"]["skipped"] == {"duplicate-reference": 2}
    assert worker.cycle(store)["sources"] == 0 and len(reads) == 3
    # Time changes are confined to this disposable fixture. Runtime acceptance
    # must observe a naturally due recurrence, never backdate production.
    with store.connect() as db:
        db.execute("UPDATE gh_sources SET last_polled=now()-interval '2 hours' WHERE id=%s", (sid,))
    assert worker.cycle(store)["sources"] == 1 and len(reads) == 6
    second = source_overview(client, sid)["poll"]
    assert second["status"] == "succeeded" and second["trigger"] == "worker"
    assert second["started_at"] > first["started_at"]
    assert second["result"]["created"] == 0 and second["result"]["duplicate_held"] == 1
    assert store.get(cid) == before and store.events(cid) == before_events
    assert store.submissions(cid) == []
    assert len(store.list_candidates()) == 1
    assert client.put(f"/api/v1/sources/{sid}/enabled", json={"enabled": False}).status_code == 200
    assert worker.cycle(store)["sources"] == 0 and len(reads) == 6


@pytest.mark.parametrize("options,error", [({"empty": True}, "UNKNOWN_EMPTY_PROVIDER_STATUS"),
                                          ({"fail_query": 2}, "PROVIDER_ERROR")])
def test_worker_failure_is_durable_without_partial_births_or_provider_prose(
        client, store, configured, monkeypatch, options, error):
    sid = approve_enable(client, configured)
    reads = []
    worker_boundaries(monkeypatch, reads, **options)
    cycle = worker.cycle(store)
    assert cycle["sources"] == 0 and cycle["errors"] == [{"source": sid, "error": "SearchError"}]
    poll = source_overview(client, sid)["poll"]
    assert poll["status"] == "failed" and poll["error_type"] == error and poll["result"] is None
    assert store.list_candidates() == []
    persisted = json.dumps(client.get("/api/v1/overview").json()) + json.dumps(client.get("/api/v1/events").json())
    assert "synthetic-sensitive-provider-text" not in persisted
    assert "ody_synthetic_discovery_fixture" not in persisted


def test_successful_nonempty_search_with_no_qualifying_rows_is_verified_zero(
        client, store, configured, monkeypatch):
    sid = approve_enable(client, configured)
    reads = []
    worker_boundaries(monkeypatch, reads, no_matches=True)
    assert worker.cycle(store)["sources"] == 1 and len(reads) == 3
    poll = source_overview(client, sid)["poll"]
    assert poll["status"] == "succeeded"
    assert poll["result"]["examined"] == 3 and poll["result"]["created"] == 0
    assert poll["result"]["skipped"] == {"not-entry-announcement": 3}
    assert store.list_candidates() == []


def test_changed_provider_can_be_explicitly_reapproved_without_losing_source_history(
        client, store, configured, monkeypatch):
    sid = approve_enable(client, configured)
    reads = []
    worker_boundaries(monkeypatch, reads, no_matches=True)
    assert worker.cycle(store)["sources"] == 1
    before_events = store.events()
    monkeypatch.setenv("GH_ODY_SEARCH_PROVIDER", "serper")
    assert client.put(f"/api/v1/sources/{sid}/enabled", json={"enabled": True}).status_code == 409
    request = source_request(configured) | {"provider": "serper"}
    assert client.post("/api/v1/sources", json=request).status_code == 409
    response = client.post(f"/api/v1/sources/{sid}/approval", json=request)
    assert response.status_code == 200, response.text
    source = response.json()
    assert source["id"] == sid and source["provider"] == "serper" and source["enabled"] is False
    assert source["poll"]["status"] == "unknown"
    after_events = store.events()
    assert all(event in after_events for event in before_events)
    assert len(after_events) == len(before_events)+1
    assert client.put(f"/api/v1/sources/{sid}/enabled", json={"enabled": True}).status_code == 200
    assert store.list_candidates() == []
    assert client.post(f"/api/v1/sources/{sid}/approval", json=request | {
        "url": "http://different-fixture/api/search/query"}).status_code == 409
