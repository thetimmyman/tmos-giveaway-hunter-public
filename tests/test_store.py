from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from giveaway_hunter.models import Candidate
from giveaway_hunter.store import Conflict, Store


def candidate(**kw):
    return Candidate(**({"url": "https://sponsor.example.test/draw", "title": "GPU draw",
        "sponsor": "Synthetic sponsor", "sponsor_domain": "sponsor.example.test",
        "rules_url": "https://sponsor.example.test/rules", "rules_text": "Official synthetic rules",
        "sponsor_verified": True, "rules_verified": True, "countries": ["US"], "regions": ["PA"],
        "minimum_age": 18, "deadline": datetime.now(timezone.utc) + timedelta(days=30),
        "useful_value": 500, "category": "gpus", "personal_fields": ["name", "email"],
        "prefill_allowed": True} | kw))


def prepare(store, c=None):
    r = store.ingest(c or candidate())
    r = store.transition(r["id"], "shortlisted", r["version"])
    return store.prepare(r["id"], r["version"])["record"]


def test_intake_deduplicates_and_keeps_attribution(store):
    c = candidate(source_urls=["https://directory.example.test/first"])
    a = store.ingest(c)
    b = store.ingest(c.model_copy(update={"source_urls": ["https://directory.example.test/second"]}))
    assert a["id"] == b["id"]
    assert len(store.list_candidates()) == 1
    assert len(b["candidate"]["source_urls"]) == 2


def test_unknown_profile_never_prepares(store):
    store.save_profile({"verified": False})
    r = store.ingest(candidate())
    with pytest.raises(Conflict):
        store.transition(r["id"], "shortlisted", r["version"])


def test_new_profile_controls_do_not_overwrite_another_devices_edit(store):
    current = store.public_profile()
    changed = store.save_profile({"keywords": ["travel"]}, version=current["version"])
    assert changed["verified"] and changed["available_fields"] == current["available_fields"]
    with pytest.raises(Conflict):
        store.save_profile({"age": 21, "verified": False}, version=current["version"])
    assert store.public_profile() == changed


def test_stale_device_cannot_submit_twice(store):
    r = prepare(store)
    r = store.transition(r["id"], "awaiting-human", r["version"])
    def submit(_):
        try:
            return store.transition(r["id"], "submitted-unconfirmed", r["version"],
                                    evidence="Operator clicked submit", confirmed=True)["state"]
        except Conflict:
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, range(2))) == ["conflict", "submitted-unconfirmed"]
    assert len(store.submissions(r["id"])) == 1
    with pytest.raises(Conflict):
        store.transition(r["id"], "prepared", r["version"] + 1)


def test_ambiguous_handoff_stays_reserved_after_restart(store):
    r = prepare(store)
    r = store.transition(r["id"], "awaiting-human", r["version"])
    other = Store(store.url, store.profile_key)
    with pytest.raises(Conflict):
        other.prepare(r["id"], r["version"])
    assert other.get(r["id"])["state"] == "awaiting-human"


def test_review_exposes_only_requested_permitted_fields_and_profile_is_encrypted(store):
    r = prepare(store)
    assert store.review(r["id"])["fields"] == {
        "name": "Synthetic Person", "email": "synthetic@example.test"}
    assert store.public_profile()["fields"] == {}
    with store.connect() as db:
        raw = str(db.execute("SELECT data, private_fields FROM gh_profile").fetchone())
    assert "synthetic@example.test" not in raw
    assert "synthetic@example.test" not in str(store.events())


def test_edit_after_prepare_invalidates_review(store):
    r = prepare(store)
    changed = store.update(r["id"], {"personal_fields": ["email", "ssn"]}, r["version"])
    assert changed["state"] == "discovered"
    with pytest.raises(Conflict):
        store.transition(r["id"], "awaiting-human", changed["version"])


def test_evidence_and_explicit_confirmation_required_for_win(store):
    r = prepare(store)
    for state in ["awaiting-human", "submitted-unconfirmed", "confirmed"]:
        r = store.transition(r["id"], state, r["version"], evidence="Operator verified", confirmed=True)
    with pytest.raises(Conflict):
        store.transition(r["id"], "won", r["version"], evidence="untrusted message")
    r = store.transition(r["id"], "won", r["version"], evidence="Verified on sponsor site", confirmed=True)
    assert r["state"] == "won"
    assert store.metrics()["wins"] == 1


def test_daily_reentry_obeys_cooldown_and_unknown_rules_do_not_retry(store):
    r = prepare(store, candidate(entry_frequency="rolling-24h"))
    for state in ["awaiting-human", "submitted-unconfirmed", "confirmed"]:
        r = store.transition(r["id"], state, r["version"], evidence="Operator verified", confirmed=True)
    with pytest.raises(Conflict, match="limit|cooldown"):
        store.prepare(r["id"], r["version"])
    [row] = store.list_candidates()
    [submitted] = store.submissions(r["id"])
    assert row["next_review_at"] == r["next_review_at"] == submitted["submitted_at"] + timedelta(hours=24)
    assert "submissions" not in row


def test_observed_submission_can_be_reconciled_after_profile_or_deadline_change(store):
    r = prepare(store)
    r = store.transition(r["id"], "awaiting-human", r["version"])
    store.save_profile({"verified": False})
    # Simulate the official deadline passing after browser handoff.
    with store.connect() as db:
        db.execute("UPDATE gh_candidates SET data=jsonb_set(data,'{deadline}',to_jsonb(%s::text)) WHERE id=%s",
                   ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), r["id"]))
    store.expire()
    assert store.get(r["id"])["state"] == "awaiting-human"
    result = store.transition(r["id"], "submitted-unconfirmed", r["version"],
                              evidence="Operator confirms submission before deadline", confirmed=True)
    assert result["state"] == "submitted-unconfirmed"
    assert result["assessment"]["blocked"] is True


def test_different_directory_alias_cannot_reserve_same_draw_twice(store):
    c = candidate()
    r = prepare(store, c)
    r = store.transition(r["id"], "awaiting-human", r["version"])
    alias = Candidate.model_validate(c.model_dump() | {"url": "https://directory.example.test/alias",
                                                      "sponsor_domain": "WWW.SPONSOR.EXAMPLE.TEST"})
    second = store.ingest(alias)
    second = store.transition(second["id"], "shortlisted", second["version"])
    with pytest.raises(Conflict, match="duplicate draw"):
        store.prepare(second["id"], second["version"])


def test_distinct_aliases_reserving_concurrently_cannot_both_open_handoff(store):
    c = candidate()
    first = prepare(store, c)
    second = prepare(store, c.model_copy(update={"url": "https://directory.example.test/alias"}))
    def reserve(r):
        try:
            return store.transition(r["id"], "awaiting-human", r["version"])["state"]
        except Conflict:
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(reserve, [first, second])) == ["awaiting-human", "conflict"]
