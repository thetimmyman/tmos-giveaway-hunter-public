"""Transactional poll ledger regressions; run only against the guarded test database."""

import json
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from giveaway_hunter.store import Conflict, Store


def source(store):
    return store.add_source(
        "https://publisher.example.com/synthetic-feed", "Synthetic poll ledger", True,
        policy_notes="Synthetic Store fixture; no network requests are made.",
    )["id"]


def reopened_source(store, sid):
    reopened = Store(store.url, store.profile_key)
    return next(row for row in reopened.sources() if row["id"] == sid)


def test_concurrent_poll_starts_accept_only_one_attempt(store):
    sid = source(store)

    def begin(_):
        reopened = Store(store.url, store.profile_key)
        try:
            return "accepted", reopened.source_poll_start(sid)["_poll_id"]
        except Conflict:
            return "conflict", None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(begin, range(2)))
    assert sorted(status for status, _ in outcomes) == ["accepted", "conflict"]
    accepted_id = next(poll_id for status, poll_id in outcomes if status == "accepted")
    starts = [event for event in store.events() if event["kind"] == "source.poll.started"]
    assert len(starts) == 1
    assert starts[0]["detail"] == {"id": sid, "poll_id": accepted_id, "trigger": "manual"}
    assert reopened_source(store, sid)["poll"]["status"] == "started"


def test_start_event_failure_rolls_back_source_timestamp_and_error(store):
    sid = source(store)
    with store.connect() as db:
        db.execute("UPDATE gh_sources SET last_error='SyntheticError' WHERE id=%s", (sid,))
        db.execute("ALTER TABLE gh_events ADD CONSTRAINT synthetic_reject_poll_start "
                   "CHECK (kind <> 'source.poll.started')")
    with pytest.raises(psycopg.errors.CheckViolation):
        store.source_poll_start(sid)
    after = reopened_source(store, sid)
    assert after["last_polled"] is None
    assert after["last_error"] == "SyntheticError"
    assert after["poll"]["status"] == "never-polled"
    assert not any(event["kind"] == "source.poll.started" for event in store.events())


def test_terminal_event_failure_rolls_back_error_and_can_be_completed_later(store):
    sid = source(store)
    poll_id = store.source_poll_start(sid, trigger="worker")["_poll_id"]
    with store.connect() as db:
        db.execute("ALTER TABLE gh_events ADD CONSTRAINT synthetic_reject_poll_end "
                   "CHECK (kind <> 'source.poll.completed')")
    with pytest.raises(psycopg.errors.CheckViolation):
        store.source_poll_end(sid, poll_id, error_type="FetchError")
    after = reopened_source(store, sid)
    assert after["last_error"] is None
    assert after["poll"]["status"] == "started"
    assert not any(event["kind"] == "source.poll.completed" for event in store.events())
    with store.connect() as db:
        db.execute("ALTER TABLE gh_events DROP CONSTRAINT synthetic_reject_poll_end")
    store.source_poll_end(sid, poll_id, error_type="FetchError")
    after = reopened_source(store, sid)
    assert after["last_error"] == "FetchError"
    assert after["poll"]["status"] == "failed"
    assert after["poll"]["trigger"] == "worker"
    assert after["poll"]["error_type"] == "FetchError"


def test_stale_and_duplicate_completions_cannot_replace_latest_attempt(store):
    sid = source(store)
    old_id = store.source_poll_start(sid)["_poll_id"]
    with store.connect() as db:
        db.execute("UPDATE gh_sources SET last_polled=now()-interval '2 hours' WHERE id=%s", (sid,))
    current_id = store.source_poll_start(sid, trigger="worker")["_poll_id"]
    assert current_id != old_id
    with pytest.raises(Conflict):
        store.source_poll_end(sid, old_id, result={"source_id": sid, "discovered": 2})
    assert reopened_source(store, sid)["poll"]["status"] == "started"
    store.source_poll_end(sid, current_id, error_type="RuntimeError")
    with pytest.raises(Conflict):
        store.source_poll_end(sid, current_id, result={"source_id": sid, "discovered": 0})
    after = reopened_source(store, sid)
    assert after["last_error"] == "RuntimeError"
    assert after["poll"]["status"] == "failed"
    assert after["poll"]["result"] is None
    assert after["poll"]["error_type"] == "RuntimeError"
    completions = [event for event in store.events() if event["kind"] == "source.poll.completed"]
    assert len(completions) == 1
    assert completions[0]["detail"]["poll_id"] == current_id


def test_disabling_source_after_start_does_not_erase_completion_evidence(store):
    sid = source(store)
    poll_id = store.source_poll_start(sid)["_poll_id"]
    with store.connect() as db:
        db.execute("UPDATE gh_sources SET enabled=false WHERE id=%s", (sid,))
    store.source_poll_end(sid, poll_id, result={"source_id": sid, "discovered": 0,
                                              "examined": 0, "skipped": {}})
    after = reopened_source(store, sid)
    assert after["enabled"] is False
    assert after["poll"]["status"] == "succeeded"
    assert after["poll"]["result"] == {"admitted": 0, "examined": 0, "skipped": {}}
    with pytest.raises(Conflict):
        store.source_poll_start(sid)


def test_invalid_terminal_payload_never_enters_the_ledger(store):
    sid = source(store)
    poll_id = store.source_poll_start(sid)["_poll_id"]
    private = "synthetic-private-outcome-marker"
    with pytest.raises(ValueError):
        store.source_poll_end(sid, poll_id, result={"source_id": sid, "discovered": 0, "private": private})
    with pytest.raises(ValueError):
        store.source_poll_end(sid, poll_id, error_type="FetchError " + private)
    after = reopened_source(store, sid)
    assert after["last_error"] is None
    assert after["poll"]["status"] == "started"
    assert private not in json.dumps(store.events(), default=str)
    assert not any(event["kind"] == "source.poll.completed" for event in store.events())


def test_legacy_poll_timestamp_does_not_become_success_evidence(store):
    sid = source(store)
    with store.connect() as db:
        db.execute("UPDATE gh_sources SET last_polled=now(),last_error=NULL WHERE id=%s", (sid,))
    assert reopened_source(store, sid)["poll"] == {
        "status": "unknown", "started_at": None, "completed_at": None,
        "trigger": None, "result": None, "error_type": None,
    }


def _start(store, sid):
    return store.source_poll_start(sid)["_poll_id"]


def synthetic_candidate(name):
    from giveaway_hunter.models import Candidate
    return Candidate(url=f"https://publisher.example.com/{name}", title=f"Synthetic {name}")


def test_feed_writes_are_bound_to_the_current_poll_attempt(store):
    sid = source(store)
    poll_id = _start(store, sid)
    store.source_poll_current(sid, poll_id)
    store.ingest(synthetic_candidate("first"), actor="approved-feed", poll=(sid, poll_id))
    assert store.metrics()["total"] == 1
    # Reapproval pauses the source, so the running attempt can no longer write.
    store.reapprove_source(sid, "https://publisher.example.com/synthetic-feed", "Reapproved", True,
                           policy_notes="Synthetic reapproval")
    with pytest.raises(Conflict):
        store.source_poll_current(sid, poll_id)
    with pytest.raises(Conflict):
        store.ingest(synthetic_candidate("second"), actor="approved-feed", poll=(sid, poll_id))
    assert store.metrics()["total"] == 1
    # Re-enabling does not revive the attempt that began under the earlier approval.
    store.set_source_enabled(sid, True)
    with pytest.raises(Conflict):
        store.ingest(synthetic_candidate("third"), actor="approved-feed", poll=(sid, poll_id))
    assert store.metrics()["total"] == 1
