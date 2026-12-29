from datetime import datetime, timezone

import pytest

from giveaway_hunter.polling import normalise_result, poll_summary

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


def start(poll_id="attempt-a", trigger="worker"):
    return {"created_at": NOW, "detail": {"poll_id": poll_id, "trigger": trigger}}


def finish(poll_id="attempt-a", **detail):
    return {"created_at": NOW, "detail": {"poll_id": poll_id, **detail}}


def test_normalised_counts_distinguish_matches_from_new_unique_records():
    assert normalise_result({"source_id": "source-a", "discovered": 2, "examined": 5,
                             "skipped": {"not-hardware": 3}}) == {
        "admitted": 2, "examined": 5, "skipped": {"not-hardware": 3}}
    assert normalise_result({"source_id": "source-a", "discovered": 0}) == {
        "admitted": 0, "examined": None, "skipped": {}}


def test_search_counts_distinguish_created_held_ambiguous_and_cap():
    result = {"kind": "ody-search", "source_id": "source-a", "examined": 7,
              "created": 1, "duplicate_held": 2, "ambiguous": 1, "skipped_cap": 1,
              "skipped": {"not-entry-announcement": 2}, "provider": "searxng",
              "query_set_version": "v1", "query_set_sha256": "a" * 64}
    assert normalise_result(result) == {key: value for key, value in result.items() if key != "source_id"}


@pytest.mark.parametrize("change", [
    {"created": True}, {"created": 11}, {"examined": 31}, {"query_set_sha256": "bad"},
    {"provider": "synthetic bearer secret"}, {"skipped": {"not-entry-announcement": 1}},
    {"private": "must-not-persist"},
])
def test_search_counts_reject_incoherence_or_private_fields(change):
    result = {"kind": "ody-search", "examined": 1, "created": 1,
              "duplicate_held": 0, "ambiguous": 0, "skipped_cap": 0, "skipped": {},
              "provider": "searxng", "query_set_version": "v1", "query_set_sha256": "a" * 64}
    with pytest.raises(ValueError):
        normalise_result(result | change)


@pytest.mark.parametrize("data", [
    {"discovered": True}, {"discovered": 21}, {"discovered": -1},
    {"discovered": 0, "private": "never-persist"},
    {"discovered": 0, "examined": 51},
    {"discovered": 1, "examined": 2, "skipped": {}},
    {"discovered": 0, "examined": 1, "skipped": {"private@example.invalid": 1}},
])
def test_invalid_or_private_outcome_payload_cannot_be_persisted(data):
    with pytest.raises(ValueError):
        normalise_result(data)


def test_never_polled_legacy_and_incomplete_attempt_are_distinct():
    assert poll_summary(None, None, None)["status"] == "never-polled"
    assert poll_summary(NOW, None, None)["status"] == "unknown"
    summary = poll_summary(NOW, start(), None)
    assert summary["status"] == "started"
    assert summary["trigger"] == "worker"
    assert summary["completed_at"] is None
    assert summary["result"] is None


def test_zero_match_completion_has_durable_success_evidence():
    result = {"admitted": 0, "examined": 3, "skipped": {"not-entry-invitation": 3}}
    summary = poll_summary(NOW, start(), finish(status="succeeded", result=result, error_type=None))
    assert summary == {"status": "succeeded", "started_at": NOW, "completed_at": NOW,
                       "trigger": "worker", "result": result, "error_type": None}


def test_failure_is_typed_and_does_not_invent_success_counts():
    summary = poll_summary(NOW, start(trigger="manual"),
                           finish(status="failed", result=None, error_type="FetchError"))
    assert summary["status"] == "failed"
    assert summary["error_type"] == "FetchError"
    assert summary["result"] is None
    assert summary["trigger"] == "manual"


def test_unmatched_old_or_malformed_completion_cannot_claim_current_success():
    old = finish("old-attempt", status="succeeded", result={"admitted": 1, "examined": None, "skipped": {}})
    assert poll_summary(NOW, start(), old)["status"] == "started"
    malformed = finish(status="succeeded", result={"private": "never-display"})
    summary = poll_summary(NOW, start(), malformed)
    assert summary["status"] == "unknown"
    assert summary["result"] is None
