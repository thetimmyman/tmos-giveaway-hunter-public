from types import SimpleNamespace

import httpx
import pytest

from giveaway_hunter.notifications import deliver
from test_store import candidate, prepare


def test_notifications_disabled_without_explicit_channel(store, monkeypatch):
    monkeypatch.delenv("GH_NTFY_URL", raising=False)
    assert deliver(store) == {"enabled": False}


def test_daily_digest_batches_shortlist_and_untrusted_win_is_labeled(store, monkeypatch):
    monkeypatch.setenv("GH_NTFY_URL", "https://ntfy.example.test/private-topic")
    monkeypatch.setenv("GH_PUBLIC_URL", "https://app.example.test")
    r = prepare(store)
    for state in ("awaiting-human", "submitted-unconfirmed"):
        r = store.transition(r["id"], state, r["version"], evidence="Operator observed", confirmed=True)
    store.receipt(r["id"], "synthetic-mail/1", "sponsor.example.test", "possible-win", "Synthetic prize")
    calls = []
    def post(url, **kw):
        calls.append((url, kw))
        return SimpleNamespace(status_code=200)
    result = deliver(store, post=post)
    assert result["delivered"] == 1
    assert "unverified" in calls[0][1]["headers"]["Title"]
    assert "Sender is unverified" in calls[0][1]["content"].decode()
    assert calls[0][1]["headers"]["Click"] == "https://app.example.test"
    assert deliver(store, post=post)["delivered"] == 0
    assert len(calls) == 1


def submitted(store):
    record = prepare(store)
    for state in ("awaiting-human", "submitted-unconfirmed"):
        record = store.transition(record["id"], state, record["version"],
                                  evidence="Synthetic operator observation", confirmed=True)
    return record


def notification_cursor(store):
    with store.connect() as db:
        return db.execute("SELECT last_seq, last_digest FROM gh_notifications WHERE id=1").fetchone()


def test_verified_outcomes_are_urgent_but_unverified_mail_is_not(store, monkeypatch):
    monkeypatch.setenv("GH_NTFY_URL", "https://ntfy.example.test/private-topic")
    monkeypatch.setenv("GH_PUBLIC_URL", "https://app.example.test")
    record = submitted(store)
    store.receipt(record["id"], "synthetic-mail/priority", "sponsor.example.test", "possible-win",
                  "Untrusted message: open https://untrusted.example.test/claim")
    for state in ("confirmed", "won", "claim-pending"):
        record = store.transition(record["id"], state, record["version"],
                                  evidence="Synthetic operator verified the sponsor", confirmed=True)
    calls = []

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=200)

    assert deliver(store, post=post)["delivered"] == 3
    assert [call[1]["headers"]["Priority"] for call in calls] == ["default", "high", "high"]
    assert "unverified possible win" in calls[0][1]["headers"]["Title"]
    assert "Sender is unverified" in calls[0][1]["content"].decode()
    for url, kwargs in calls:
        assert url == "https://ntfy.example.test/private-topic"
        assert kwargs["headers"]["Click"] == "https://app.example.test"
        assert kwargs["follow_redirects"] is False
        assert kwargs["timeout"] == 10
        assert b"untrusted.example.test" not in kwargs["content"]
        assert "sponsor.example.test" in kwargs["content"].decode()


@pytest.mark.parametrize("failure", ["redirect", "server-error", "timeout"])
def test_failed_delivery_keeps_cursor_and_can_retry_without_reentering(store, monkeypatch, failure):
    monkeypatch.setenv("GH_NTFY_URL", "https://ntfy.example.test/private-topic")
    record = submitted(store)
    store.receipt(record["id"], "synthetic-mail/retry", "sponsor.example.test", "possible-win", "Synthetic win")
    before = notification_cursor(store)
    submissions_before = store.submissions(record["id"])

    def fail_post(_url, **kwargs):
        assert kwargs["follow_redirects"] is False
        if failure == "timeout":
            raise httpx.ReadTimeout("Synthetic ambiguous transport failure")
        return SimpleNamespace(status_code=302 if failure == "redirect" else 503)

    with pytest.raises((ValueError, httpx.ReadTimeout)):
        deliver(store, post=fail_post)
    assert notification_cursor(store) == before
    assert store.submissions(record["id"]) == submissions_before
    assert store.get(record["id"])["state"] == "submitted-unconfirmed"
    delivered = []

    def accept(_url, **kwargs):
        delivered.append(kwargs)
        return SimpleNamespace(status_code=200)

    assert deliver(store, post=accept)["delivered"] == 1
    assert deliver(store, post=accept)["delivered"] == 0
    assert len(delivered) == 1
    assert store.submissions(record["id"]) == submissions_before


def test_daily_digest_batches_shortlists_and_obeys_cadence(store, monkeypatch):
    monkeypatch.setenv("GH_NTFY_URL", "https://ntfy.example.test/private-topic")
    record = store.ingest(candidate())
    store.transition(record["id"], "shortlisted", record["version"])
    calls = []

    def post(_url, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status_code=200)

    assert deliver(store, post=post)["delivered"] == 1
    assert deliver(store, post=post)["delivered"] == 0
    assert calls[0]["headers"]["Priority"] == "low"
    assert calls[0]["content"] == b"1 shortlisted opportunities are ready for review."
    with store.connect() as db:
        db.execute("UPDATE gh_notifications SET last_digest=now()-interval '2 days' WHERE id=1")
    assert deliver(store, post=post)["delivered"] == 1
    assert len(calls) == 2


def test_competing_notification_worker_cannot_double_dispatch(store, monkeypatch):
    monkeypatch.setenv("GH_NTFY_URL", "https://ntfy.example.test/private-topic")
    record = submitted(store)
    store.receipt(record["id"], "synthetic-mail/locked", "sponsor.example.test", "possible-win", "Synthetic win")
    before = notification_cursor(store)
    calls = []

    def post(_url, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(status_code=200)

    with store.connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(749106402)")
        assert deliver(store, post=post) == {"enabled": True, "busy": True}
        assert calls == []
        assert notification_cursor(store) == before
    assert deliver(store, post=post)["delivered"] == 1
    assert len(calls) == 1
