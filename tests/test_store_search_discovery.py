"""Real transactional discovery regressions; only the guarded disposable DB fixture."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from psycopg.types.json import Jsonb

from giveaway_hunter.extraction import canonical_url, dedup_key
from giveaway_hunter.models import Candidate
from giveaway_hunter.ody_search import QUERY_SET_SHA256
from giveaway_hunter.store import Conflict, Store, utcnow
from test_store import candidate as rich_candidate, prepare


@pytest.fixture
def search(store, monkeypatch):
    monkeypatch.setenv("GH_ODY_SEARCH_URL", "https://ody.example.com/api/search/query")
    monkeypatch.setenv("GH_ODY_SEARCH_PROVIDER", "searxng")
    row = store.add_source("https://ody.example.com/api/search/query", "Synthetic metadata", True,
                           policy_notes="Synthetic test-only approval", kind="ody-search",
                           provider="searxng", query_set_sha256=QUERY_SET_SHA256)
    assert row["enabled"] is False
    store.set_source_enabled(row["id"], True)
    started = store.source_poll_start(row["id"], trigger="worker")
    return row["id"], started["_poll_id"]


def metadata(url="https://prizes.example.com/draw"):
    return Candidate(url=url, title="Enter to win a synthetic monitor", entry_limit=None, source_urls=[url])


def snapshot(store, cid):
    with store.connect() as db:
        return {"row": db.execute("SELECT * FROM gh_candidates WHERE id=%s", (cid,)).fetchone(),
                "events": db.execute("SELECT * FROM gh_events WHERE candidate_id=%s ORDER BY seq", (cid,)).fetchall(),
                "submissions": db.execute("SELECT * FROM gh_submissions WHERE candidate_id=%s", (cid,)).fetchall()}


def next_poll(store, sid, pollid, monkeypatch):
    store.source_poll_end(sid, pollid, error_type="SyntheticDeferred")
    monkeypatch.setattr("giveaway_hunter.store.utcnow", lambda: utcnow_real + timedelta(hours=2))
    return store.source_poll_start(sid, trigger="worker")["_poll_id"]


utcnow_real = utcnow()


def test_search_source_requires_explicit_hash_starts_disabled_and_configuration_survives_restart(store, monkeypatch):
    monkeypatch.setenv("GH_ODY_SEARCH_URL", "https://ody.example.com/api/search/query")
    monkeypatch.setenv("GH_ODY_SEARCH_PROVIDER", "searxng")
    with pytest.raises(Conflict):
        store.add_source("https://ody.example.com/api/search/query", "Synthetic", True,
                         policy_notes="Synthetic", kind="ody-search", provider="searxng")
    row = store.add_source("https://ody.example.com/api/search/query", "Synthetic", True,
                           policy_notes="Synthetic", kind="ody-search", provider="searxng",
                           query_set_sha256=QUERY_SET_SHA256)
    again = next(r for r in Store(store.url, store.profile_key).sources() if r["id"] == row["id"])
    assert again["kind"] == "ody-search" and again["enabled"] is False
    assert again["provider"] == "searxng" and again["query_set_sha256"] == QUERY_SET_SHA256
    with pytest.raises(Conflict):
        store.source_poll_start(row["id"])
    monkeypatch.setenv("GH_ODY_SEARCH_PROVIDER", "brave")
    with pytest.raises(Conflict):
        store.set_source_enabled(row["id"], True)
    store.set_source_enabled(row["id"], False)


def test_missing_or_malformed_search_approval_never_falls_back_to_rss(store, search):
    sid, pollid = search
    with store.connect() as db:
        db.execute("UPDATE gh_events SET detail=detail-'query_set_sha256' WHERE kind='source.approved' "
                   "AND detail->>'id'=%s", (sid,))
    row = next(row for row in store.sources() if row["id"] == sid)
    assert row["kind"] == "unknown"
    with pytest.raises(Conflict):
        store.ingest_search_metadata([metadata()], sid, pollid)
    with pytest.raises(Conflict):
        store.set_source_enabled(sid, True)


def test_explicit_reapproval_recovers_changed_provider_preserving_source_and_history(store, search, monkeypatch):
    sid, pollid = search
    before = [event for event in store.events() if event["detail"].get("id") == sid]
    monkeypatch.setenv("GH_ODY_SEARCH_PROVIDER", "brave")
    assert next(row for row in store.sources() if row["id"] == sid)["kind"] == "unknown"
    row = store.reapprove_source(sid, "https://ody.example.com/api/search/query", "Reviewed provider", True,
                                 policy_notes="New synthetic provider approval", kind="ody-search",
                                 provider="brave", query_set_sha256=QUERY_SET_SHA256)
    assert row["id"] == sid and row["provider"] == "brave" and row["enabled"] is False
    assert row["poll"]["status"] == "unknown"
    after = store.events()
    assert all(event in after for event in before)
    store.set_source_enabled(sid, True)
    with pytest.raises(Conflict):
        store.ingest_search_metadata([metadata()], sid, pollid)
    assert store.metrics()["total"] == 0
    with pytest.raises(Conflict):
        store.reapprove_source(sid, "https://other.example.com/api/search/query", "Wrong endpoint", True,
                               policy_notes="Synthetic", kind="ody-search", provider="brave",
                               query_set_sha256=QUERY_SET_SHA256)


def test_reapproval_invalidates_old_success_even_when_provider_and_hash_unchanged(store, search):
    sid, pollid = search
    store.ingest_search_metadata([metadata()], sid, pollid)
    result = {"kind": "ody-search", "source_id": sid, "examined": 1, "created": 1,
              "duplicate_held": 0, "ambiguous": 0, "skipped_cap": 0, "skipped": {},
              "provider": "searxng", "query_set_version": "v1", "query_set_sha256": QUERY_SET_SHA256}
    store.reapprove_source(sid, "https://ody.example.com/api/search/query", "Reviewed policy", True,
                           policy_notes="New explicit synthetic permission", kind="ody-search",
                           provider="searxng", query_set_sha256=QUERY_SET_SHA256)
    with pytest.raises(Conflict):
        store.source_poll_end(sid, pollid, result=result)
    store.source_poll_end(sid, pollid, error_type="SOURCE_BINDING")
    summary = next(row for row in store.sources() if row["id"] == sid)["poll"]
    assert summary["status"] == "unknown" and summary["result"] is None
    assert store.metrics()["total"] == 1


def test_reapproval_hides_prior_success_until_new_approved_attempt_succeeds(store, search, monkeypatch):
    sid, pollid = search
    result = {"kind": "ody-search", "source_id": sid, "examined": 0, "created": 0,
              "duplicate_held": 0, "ambiguous": 0, "skipped_cap": 0, "skipped": {},
              "provider": "searxng", "query_set_version": "v1", "query_set_sha256": QUERY_SET_SHA256}
    store.ingest_search_metadata([], sid, pollid)
    store.source_poll_end(sid, pollid, result=result)
    assert next(row for row in store.sources() if row["id"] == sid)["poll"]["status"] == "succeeded"
    row = store.reapprove_source(sid, "https://ody.example.com/api/search/query", "Reviewed policy", True,
                                 policy_notes="New explicit synthetic permission", kind="ody-search",
                                 provider="searxng", query_set_sha256=QUERY_SET_SHA256)
    assert row["poll"]["status"] == "unknown" and row["poll"]["result"] is None
    store.set_source_enabled(sid, True)
    monkeypatch.setattr("giveaway_hunter.store.utcnow", lambda: utcnow_real + timedelta(hours=2))
    fresh = store.source_poll_start(sid, trigger="worker")["_poll_id"]
    store.ingest_search_metadata([], sid, fresh)
    store.source_poll_end(sid, fresh, result=result)
    assert next(row for row in store.sources() if row["id"] == sid)["poll"]["status"] == "succeeded"


def test_search_endpoint_aliases_cannot_be_approved_or_retained_as_rss(store, monkeypatch):
    endpoint = "https://ody.example.com/api/search/query"
    monkeypatch.setenv("GH_ODY_SEARCH_URL", "https://other.example.com/api/search/query")
    existing = store.add_source(endpoint, "Previously ordinary RSS", True, policy_notes="Synthetic permission")
    monkeypatch.setenv("GH_ODY_SEARCH_URL", "https://ODY.example.com:443/api/search/query")
    for alias in (endpoint, endpoint + "?format=rss#feed", "https://ODY.example.com:443/api/search/query"):
        with pytest.raises(Conflict):
            store.add_source(alias, "Endpoint alias", True, policy_notes="Synthetic permission")
    current = next(row for row in store.sources() if row["id"] == existing["id"])
    assert current["kind"] == "unknown"
    with pytest.raises(Conflict):
        store.set_source_enabled(existing["id"], True)


def test_metadata_is_unverified_discovered_and_repeat_does_not_edit_it(store, search, monkeypatch):
    sid, pollid = search
    result = store.ingest_search_metadata([metadata()], sid, pollid)[0]
    assert result["created"] == 1
    cid = result["id"]
    record = store.get(cid)
    assert record["state"] == "discovered" and record["version"] == 1
    assert record["candidate"]["rules_verified"] is False
    assert record["candidate"]["sponsor_verified"] is False
    assert record["candidate"]["prefill_allowed"] is False
    before = snapshot(store, cid)
    newpoll = next_poll(store, sid, pollid, monkeypatch)
    repeat = store.ingest_search_metadata([metadata("https://prizes.example.com/draw?utm_source=again")], sid, newpoll)[0]
    assert repeat["duplicate_held"] == 1 and repeat["id"] == cid
    assert snapshot(store, cid) == before


def test_rich_aliases_and_existing_five_lifecycles_are_held_without_edits(store, search):
    sid, pollid = search
    existing = []
    for i in range(5):
        value = rich_candidate(url=f"https://PRIZES.example.com:443/draw-{i}?utm_source=seed#part",
                               rules_url=f"https://rules.example.com/draw-{i}")
        row = store.ingest(value)
        if i == 0:
            row = store.transition(row["id"], "rejected", row["version"])
        existing.append(row["id"])
    before = [snapshot(store, cid) for cid in existing]
    profile = store.public_profile()
    results = store.ingest_search_metadata([metadata(f"https://prizes.example.com/draw-{i}") for i in range(5)], sid, pollid)
    assert [r["id"] for r in results] == existing
    assert all(r["duplicate_held"] == 1 for r in results)
    assert [snapshot(store, cid) for cid in existing] == before
    assert store.public_profile() == profile


def test_rules_reference_match_holds_and_multiple_draw_matches_are_ambiguous(store, search):
    sid, pollid = search
    first = store.ingest(rich_candidate(url="https://directory.example.com/one", rules_url="https://prizes.example.com/shared"))
    store.ingest(rich_candidate(url="https://directory.example.com/two", rules_url="https://prizes.example.com/shared"))
    unique = store.ingest(rich_candidate(url="https://directory.example.com/three", rules_url="https://prizes.example.com/unique"))
    result = store.ingest_search_metadata([metadata("https://prizes.example.com/shared"), metadata("https://prizes.example.com/unique")], sid, pollid)
    assert result[0]["ambiguous"] == 1 and result[0]["id"] is None
    assert result[1]["duplicate_held"] == 1 and result[1]["id"] == unique["id"]
    assert snapshot(store, first["id"])["row"]["version"] == 1


def test_pending_reservation_survives_search_collision(store, search):
    sid, pollid = search
    row = prepare(store, rich_candidate(url="https://prizes.example.com/draw"))
    row = store.transition(row["id"], "awaiting-human", row["version"])
    before = snapshot(store, row["id"])
    result = store.ingest_search_metadata([metadata()], sid, pollid)
    assert result[0]["duplicate_held"] == 1
    assert snapshot(store, row["id"]) == before


def test_batch_cap_and_single_use_attempt_are_transactional(store, search):
    sid, pollid = search
    outcomes = store.ingest_search_metadata([metadata(f"https://prizes.example.com/draw-{i}") for i in range(30)], sid, pollid)
    assert sum(x["created"] for x in outcomes) == 10
    assert sum(x["skipped_cap"] for x in outcomes) == 20
    with pytest.raises(Conflict):
        store.ingest_search_metadata([metadata("https://prizes.example.com/another")], sid, pollid)
    assert store.metrics()["total"] == 10


def test_search_completion_requires_committed_counts_and_survives_restart(store, search):
    sid, pollid = search
    result = {"kind": "ody-search", "source_id": sid, "examined": 1, "created": 1,
              "duplicate_held": 0, "ambiguous": 0, "skipped_cap": 0, "skipped": {},
              "provider": "searxng", "query_set_version": "v1", "query_set_sha256": QUERY_SET_SHA256}
    with pytest.raises(ValueError):
        store.source_poll_end(sid, pollid, result=result)
    store.ingest_search_metadata([metadata()], sid, pollid)
    with pytest.raises(ValueError):
        store.source_poll_end(sid, pollid, result=result | {"created": 2, "examined": 2})
    store.source_poll_end(sid, pollid, result=result)
    summary = next(r for r in Store(store.url, store.profile_key).sources() if r["id"] == sid)["poll"]
    assert summary["status"] == "succeeded" and summary["trigger"] == "worker"
    assert summary["result"] == {key: value for key, value in result.items() if key != "source_id"}


def test_batch_event_failure_rolls_back_every_birth_and_event(store, search, monkeypatch):
    sid, pollid = search
    original = store._event
    def fail(db, cid, kind, detail, actor):
        if kind == "source.search.batch":
            raise RuntimeError("synthetic terminal write failure")
        original(db, cid, kind, detail, actor)
    monkeypatch.setattr(store, "_event", fail)
    with pytest.raises(RuntimeError):
        store.ingest_search_metadata([metadata(), metadata("https://prizes.example.com/second")], sid, pollid)
    assert store.metrics()["total"] == 0
    assert not any(event["kind"] == "candidate.discovered" for event in store.events())


def test_disabled_stale_or_completed_attempt_cannot_insert(store, search, monkeypatch):
    sid, pollid = search
    store.set_source_enabled(sid, False)
    with pytest.raises(Conflict):
        store.ingest_search_metadata([metadata()], sid, pollid)
    store.set_source_enabled(sid, True)
    current = next_poll(store, sid, pollid, monkeypatch)
    with pytest.raises(Conflict):
        store.ingest_search_metadata([metadata()], sid, pollid)
    store.source_poll_end(sid, current, error_type="SyntheticDeferred")
    with pytest.raises(Conflict):
        store.ingest_search_metadata([metadata()], sid, current)
    assert store.metrics()["total"] == 0


def test_rich_after_metadata_requires_explicit_versioned_enrichment(store, search):
    sid, pollid = search
    result = store.ingest_search_metadata([metadata()], sid, pollid)[0]
    with pytest.raises(Conflict):
        store.ingest(rich_candidate(url="https://prizes.example.com/draw"))
    enriched = store.update(result["id"], rich_candidate(url="https://prizes.example.com/draw").model_dump(mode="json"), 1)
    assert enriched["id"] == result["id"] and enriched["version"] == 2
    assert store.metrics()["total"] == 1


@pytest.mark.parametrize("shared_landing", [False, True])
def test_enriched_search_draw_allows_verified_distinct_draw_sharing_generic_rules(
        store, search, monkeypatch, shared_landing):
    sid, pollid = search
    first = store.ingest_search_metadata([metadata("https://prizes.example.com/a")], sid, pollid)[0]
    rich_a = rich_candidate(url="https://prizes.example.com/a", draw_id="draw-A")
    store.update(first["id"], rich_a.model_dump(mode="json"), 1)
    before = snapshot(store, first["id"])
    rich_b = rich_candidate(url=rich_a.url if shared_landing else "https://prizes.example.com/b", draw_id=" draw-B ",
                            rules_url=rich_a.rules_url + "?utm_source=manual#rules",
                            sponsor_domain="WWW.SPONSOR.EXAMPLE.TEST.")
    second = store.ingest(rich_b)
    assert second["id"] != first["id"] and second["version"] == 1
    assert snapshot(store, first["id"]) == before
    fresh = next_poll(store, sid, pollid, monkeypatch)
    outcomes = store.ingest_search_metadata([metadata(rich_a.rules_url), metadata(rich_a.url)], sid, fresh)
    assert outcomes[0]["ambiguous"] == 1 and outcomes[0]["id"] is None
    if shared_landing:
        assert outcomes[1]["ambiguous"] == 1 and outcomes[1]["id"] is None
    else:
        assert outcomes[1]["duplicate_held"] == 1 and outcomes[1]["id"] == first["id"]
    assert snapshot(store, first["id"]) == before


@pytest.mark.parametrize("change_a,change_b", [
    ({"sponsor_verified": False}, {}), ({"rules_verified": False}, {}),
    ({}, {"sponsor_verified": False}), ({}, {"rules_verified": False}),
    ({}, {"draw_id": "draw-A"}), ({}, {"draw_id": "  "}),
    ({"draw_id": None}, {}), ({}, {"sponsor_domain": "other.example.com"}),
    ({}, {"url": "https://prizes.example.com/a", "draw_id": " draw-A "}),
    ({}, {"url": "https://prizes.example.com/a", "rules_url": "https://sponsor.example.test/other-rules"}),
    ({"rules_text": ""}, {}), ({}, {"rules_text": ""}),
])
def test_shared_rules_exception_keeps_unverified_or_ambiguous_pairs_held(store, search, change_a, change_b):
    sid, pollid = search
    first = store.ingest_search_metadata([metadata("https://prizes.example.com/a")], sid, pollid)[0]
    rich_a = rich_candidate(**({"url": "https://prizes.example.com/a", "draw_id": "draw-A"} | change_a))
    store.update(first["id"], rich_a.model_dump(mode="json"), 1)
    before = snapshot(store, first["id"])
    rich_b = rich_candidate(**({"url": "https://prizes.example.com/b", "draw_id": "draw-B"} | change_b))
    with pytest.raises(Conflict):
        store.ingest(rich_b)
    assert snapshot(store, first["id"]) == before
    assert store.metrics()["total"] == 1


def test_same_dedup_key_cannot_bypass_search_origin_hold(store, search):
    sid, pollid = search
    result = store.ingest_search_metadata([metadata()], sid, pollid)[0]
    before = snapshot(store, result["id"])
    richer = Candidate.model_validate(before["row"]["data"] | {
        "title": "Manually richer synthetic title", "useful_value": 500,
        "source_urls": ["https://directory.example.com/new-attribution"],
    })
    assert dedup_key(richer) == before["row"]["dedup_key"]
    with pytest.raises(Conflict):
        store.ingest(richer)
    assert snapshot(store, result["id"]) == before


def test_rich_and_sparse_concurrent_first_insert_cannot_both_create(store, search):
    sid, pollid = search
    gate = Barrier(2)
    def rich():
        gate.wait()
        try:
            return store.ingest(rich_candidate(url="https://prizes.example.com/draw"))["id"]
        except Conflict:
            return None
    def sparse():
        gate.wait()
        return store.ingest_search_metadata([metadata()], sid, pollid)[0]
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(rich), pool.submit(sparse)
        a.result(timeout=10)
        result = b.result(timeout=10)
    assert result["created"] + result["duplicate_held"] == 1
    assert store.metrics()["total"] == 1


def test_identity_edit_racing_metadata_cannot_create_two_matching_references(store, search):
    sid, pollid = search
    row = store.ingest(rich_candidate(url="https://prizes.example.com/old"))
    gate = Barrier(2)
    def edit():
        gate.wait()
        try:
            store.update(row["id"], {"url": "https://prizes.example.com/draw"}, row["version"])
        except Conflict:
            pass
    def sparse():
        gate.wait()
        return store.ingest_search_metadata([metadata()], sid, pollid)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = pool.submit(edit), pool.submit(sparse)
        a.result(timeout=10)
        b.result(timeout=10)
    with store.connect() as db:
        rows = db.execute("SELECT data->>'url' AS url FROM gh_candidates").fetchall()
    assert sum(canonical_url(r["url"]) == "https://prizes.example.com/draw" for r in rows) == 1


def bulk_rows(store, count, *, possible):
    values = []
    for i in range(count):
        url = f"https://prizes.example.com/draw-other-{i}" if possible else f"https://unrelated.example.com/other-{i}"
        c = rich_candidate(url=url, rules_url=None)
        values.append((f"synthetic-bulk-{i}", dedup_key(c), Jsonb(c.model_dump(mode="json"))))
    with store.connect() as db:
        with db.cursor() as cursor:
            cursor.executemany("INSERT INTO gh_candidates(id,dedup_key,data) VALUES(%s,%s,%s)", values)


def test_more_than_ui_limit_unrelated_rows_does_not_stop_new_discovery(store, search):
    sid, pollid = search
    bulk_rows(store, 1001, possible=False)
    assert store.ingest_search_metadata([metadata()], sid, pollid)[0]["created"] == 1
    assert store.metrics()["total"] == 1002


def test_excess_possible_matches_hold_without_assuming_complete_coverage(store, search):
    sid, pollid = search
    bulk_rows(store, 1001, possible=True)
    result = store.ingest_search_metadata([metadata()], sid, pollid)[0]
    assert result["ambiguous"] == 1 and result["reason"] == "reference-scan-cap"
    assert store.metrics()["total"] == 1001
