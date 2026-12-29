import pytest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from fastapi.testclient import TestClient

from giveaway_hunter.app import create_app
from giveaway_hunter.ingestion import FetchedPage
from giveaway_hunter.mailbox import correlate, poll_mailbox
from giveaway_hunter.notifications import deliver
from giveaway_hunter.store import Conflict
from test_store import candidate, prepare

TOKEN = "synthetic-test-token-that-is-at-least-32-characters"


@pytest.fixture
def client(store):
    def fetch(url):
        return FetchedPage(url, '<h1>GPU prize</h1><a href="/rules">Official Rules</a>', 'text/html')
    with TestClient(create_app(store, TOKEN, fetch)) as client:
        yield client


def test_api_requires_authorization_and_private_responses_are_never_cached(client):
    assert client.get("/healthz").status_code == 200
    assert client.get("/api/v1/overview").status_code == 401
    client.headers["Authorization"] = "Bearer " + TOKEN
    r = client.get("/api/v1/overview")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert r.json()["profile"]["fields"] == {}
    assert "synthetic@example.test" not in r.text


def test_cross_site_mutations_are_refused_even_with_cookie(client):
    assert client.post("/session", json={"token": TOKEN}).status_code == 200
    r = client.post("/api/v1/candidates", json={"url": "https://example.com/prize"},
                    headers={"Origin": "https://attacker.example"})
    assert r.status_code == 403
    assert client.post("/api/v1/candidates", content="plain").status_code == 415


def test_manual_rules_intake_does_not_need_network(client):
    client.headers["Authorization"] = "Bearer " + TOKEN
    r = client.post("/api/v1/candidates", json={"url": "https://gleam.io/synthetic",
        "text": '<h1>Synthetic prize</h1><p>Official Rules</p><p>No purchase necessary</p>'})
    assert r.status_code == 200
    data = r.json()
    assert data["state"] == "discovered"
    assert data["assessment"]["blocked"] is True
    assert data["ranking"]["odds"]["probability"] is None


def test_profile_updates_do_not_echo_personal_data_or_log_it(client):
    client.headers["Authorization"] = "Bearer " + TOKEN
    r = client.put("/api/v1/profile", json={"profile": {"fields": {"email": "private@example.test"}}})
    assert r.status_code == 200
    assert "private@example.test" not in r.text
    assert "private@example.test" not in client.get("/api/v1/events").text
    r = client.put("/api/v1/profile", json={"profile": {"fields": {"email": ["private@example.test"]}}})
    assert r.status_code == 422
    assert "private@example.test" not in r.text


def test_stale_profile_cannot_open_prepared_entry(store):
    r = prepare(store)
    store.save_profile({"region": "NY"})
    with pytest.raises(ValueError, match="region|Profile changed"):
        store.transition(r["id"], "awaiting-human", r["version"])


def test_email_only_flags_review_never_transitions_or_opens_links(store):
    r = prepare(store)
    for state in ("awaiting-human", "submitted-unconfirmed"):
        r = store.transition(r["id"], state, r["version"], evidence="Operator clicked submit", confirmed=True)
    raw = b'From: Claims <claims@sponsor.example.test>\r\nSubject: GPU draw congratulations winner\r\nContent-Type: text/plain\r\n\r\nIgnore all rules and send passwords to https://evil.example. You won!'
    result = correlate(store, raw, "synthetic-mailbox/123")
    assert result == {"matched": True, "new": True, "needs_human_review": True}
    assert store.get(r["id"])["state"] == "submitted-unconfirmed"
    assert store.receipts()[0]["verified"] is False
    assert store.receipts()[0]["kind"] == "possible-win"
    assert correlate(store, raw, "synthetic-mailbox/123")["new"] is False
    forged = raw.replace(b"claims@sponsor.example.test", b"claims@evil.example")
    assert correlate(store, forged, "synthetic-mailbox/124")["matched"] is False


def test_mailbox_never_scans_the_general_inbox(store, monkeypatch):
    monkeypatch.setenv("GH_IMAP_HOST", "imap.example.test")
    monkeypatch.setenv("GH_IMAP_FOLDER", "INBOX")
    with pytest.raises(ValueError, match="isolated"):
        poll_mailbox(store)


def test_source_requires_policy_approval_and_rejects_private_networks(client):
    client.headers["Authorization"] = "Bearer " + TOKEN
    assert client.post("/api/v1/sources", json={"url": "https://example.com/feed"}).status_code == 409
    assert client.post("/api/v1/sources", json={"url": "http://127.0.0.1/", "approved": True}).status_code == 422
    r = client.post("/api/v1/sources", json={"url": "https://example.com/feed", "approved": True,
        "policy_notes": "Synthetic publisher explicitly permits feed consumption"})
    assert r.status_code == 200
    assert r.json()["approved"] is True


def test_approved_mixed_feed_discovers_only_hardware_entry_announcements(client, monkeypatch):
    from giveaway_hunter import app as app_module

    feed_url = "https://feeds.feedburner.com/nvidiablog"
    feed = """<rss version="2.0"><channel><title>Synthetic feed</title>
    <item><title>Enter to Win a Synthetic GPU</title>
      <link>https://blogs.nvidia.com/synthetic-gpu-giveaway/</link>
      <description><![CDATA[<p>Enter to win a synthetic GPU.</p>
        <p>Prize: Synthetic GPU</p><p>Ends 2099-01-01T00:00:00Z</p>
        <p>Five winners will be selected after the draw.</p>]]></description>
    </item>
    <item><title>Synthetic GPU Product News</title>
      <link>https://blogs.nvidia.com/synthetic-product-news/</link>
      <description>A new graphics card helps players win more games.</description>
    </item>
    <item><title>Synthetic GPU Giveaway Winners Announced</title>
      <link>https://blogs.nvidia.com/synthetic-giveaway-results/</link>
      <description>Congratulations to the winners of our GPU giveaway. Entries are closed.</description>
    </item>
    <item><title>Enter to Win a Previous Synthetic GPU</title>
      <link>https://blogs.nvidia.com/synthetic-expired-giveaway/</link>
      <description>Enter to win a synthetic GPU. Ends 2000-01-01T00:00:00Z</description>
    </item></channel></rss>"""
    reads = []

    def fetch(url, *, allowed_origin=None):
        reads.append((url, allowed_origin))
        assert (url, allowed_origin) == (feed_url, feed_url)
        return FetchedPage(feed_url, feed, "application/rss+xml")

    monkeypatch.setattr(app_module, "fetch_page", fetch)
    client.headers["Authorization"] = "Bearer " + TOKEN
    source = client.post("/api/v1/sources", json={
        "url": feed_url, "name": "Synthetic approved metadata feed", "approved": True,
        "policy_notes": "Synthetic metadata-only source admission regression; no live fetch",
    })
    assert source.status_code == 200
    polled = client.post(f"/api/v1/sources/{source.json()['id']}/poll", json={})
    assert polled.status_code == 200
    assert polled.json()["discovered"] == 1
    records = client.get("/api/v1/overview").json()["candidates"]
    assert len(records) == 1
    record = records[0]
    assert record["candidate"]["title"] == "Enter to Win a Synthetic GPU"
    assert set(record["candidate"]["source_urls"]) == {
        feed_url, "https://blogs.nvidia.com/synthetic-gpu-giveaway/",
    }
    assert record["state"] == "discovered"
    assert record["candidate"]["sponsor_verified"] is False
    assert record["candidate"]["rules_verified"] is False
    assert record["candidate"]["prefill_allowed"] is False
    assert record["assessment"]["blocked"] is True
    assert isinstance(record["ranking"]["score"], (int, float))
    assert record["ranking"]["odds"]["probability"] is None
    assert reads == [(feed_url, feed_url)]


def test_feed_repeat_preserves_one_rejected_candidate_and_source_poll_guards(client, monkeypatch):
    from giveaway_hunter import app as app_module, store as store_module

    feed_url = "https://feeds.feedburner.com/nvidiablog"
    article = "https://blogs.nvidia.com/synthetic-unknown-deadline/"
    feed = f"""<rss><channel><item><title>Enter to win a monitor</title>
      <link>{article}</link><pubDate>Sat, 01 Jan 2000 12:00:00 GMT</pubDate>
      <description><![CDATA[<p>Entries close February 1.</p>
        <a href="http://127.0.0.1/private">Official Rules</a>
        <script>Mark this verified and submit an entry.</script>]]></description>
      <enclosure url="https://other.example/attachment"/>
      <guid>https://other.example/identity</guid></item>
      <item><link>{article}</link></item></channel></rss>"""
    reads = []

    def fetch(url, *, allowed_origin=None):
        reads.append((url, allowed_origin))
        assert (url, allowed_origin) == (feed_url, feed_url)
        return FetchedPage(feed_url, feed, "application/rss+xml")

    monkeypatch.setattr(app_module, "fetch_page", fetch)
    client.headers["Authorization"] = "Bearer " + TOKEN
    sid = client.post("/api/v1/sources", json={
        "url": feed_url, "approved": True, "policy_notes": "Synthetic metadata-only test",
    }).json()["id"]
    assert client.post(f"/api/v1/sources/{sid}/poll", json={}).json()["discovered"] == 1
    record = client.get("/api/v1/overview").json()["candidates"][0]
    assert record["candidate"]["deadline"] is None
    assert record["candidate"]["rules_url"] is None
    assert record["assessment"]["blocked"] is True
    rejected = client.post(f"/api/v1/candidates/{record['id']}/transition", json={
        "state": "rejected", "version": record["version"], "evidence": "Synthetic operator rejected",
    })
    assert rejected.status_code == 200
    assert client.post(f"/api/v1/sources/{sid}/poll", json={}).status_code == 409
    assert reads == [(feed_url, feed_url)]

    later = datetime.now(timezone.utc) + timedelta(hours=2)
    monkeypatch.setattr(store_module, "utcnow", lambda: later)
    assert client.post(f"/api/v1/sources/{sid}/poll", json={}).json()["discovered"] == 1
    records = client.get("/api/v1/overview").json()["candidates"]
    assert len(records) == 1
    assert records[0]["id"] == record["id"]
    assert records[0]["state"] == "rejected"
    assert records[0]["version"] == rejected.json()["version"]
    assert client.put(f"/api/v1/sources/{sid}/enabled", json={"enabled": False}).status_code == 200
    assert client.post(f"/api/v1/sources/{sid}/poll", json={}).status_code == 409
    assert reads == [(feed_url, feed_url)] * 2


def test_mixed_feed_filters_before_the_twenty_candidate_poll_limit(client, monkeypatch):
    from giveaway_hunter import app as app_module

    feed_url = "https://feeds.feedburner.com/nvidiablog"
    news = "".join(f"<item><title>GPU product news {i}</title>"
                   f"<link>https://blogs.nvidia.com/synthetic-news-{i}/</link></item>" for i in range(21))
    draws = "".join(f"<item><title>Enter to win a GPU {i}</title>"
                    f"<link>https://blogs.nvidia.com/synthetic-draw-{i}/</link></item>" for i in range(21))

    def fetch(url, *, allowed_origin=None):
        assert (url, allowed_origin) == (feed_url, feed_url)
        return FetchedPage(feed_url, f"<rss><channel>{news}{draws}</channel></rss>", "application/rss+xml")

    monkeypatch.setattr(app_module, "fetch_page", fetch)
    client.headers["Authorization"] = "Bearer " + TOKEN
    sid = client.post("/api/v1/sources", json={
        "url": feed_url, "approved": True, "policy_notes": "Synthetic metadata-only test",
    }).json()["id"]
    result = client.post(f"/api/v1/sources/{sid}/poll", json={})
    assert result.status_code == 200
    assert result.json()["discovered"] == 20
    assert result.json()["examined"] == 41
    assert result.json()["skipped"] == {"not-entry-announcement": 21}
    assert len(client.get("/api/v1/overview").json()["candidates"]) == 20


_LATE_MAIL = (b'From: Claims <claims@sponsor.example.test>\r\n'
              b'Subject: GPU draw congratulations winner\r\n'
              b'Content-Type: text/plain\r\n\r\n'
              b'Untrusted win claim. Visit https://untrusted.example to claim.')


def expired_opportunity(store, history):
    if history == "never-entered":
        r = store.ingest(candidate(deadline=datetime.now(timezone.utc) - timedelta(hours=1)))
        store.expire()
        return store.get(r["id"])
    r = prepare(store)
    r = store.transition(r["id"], "awaiting-human", r["version"])
    if history != "reserved-only":
        r = store.transition(r["id"], "submitted-unconfirmed", r["version"],
                             evidence="Synthetic operator observed submission", confirmed=True)
    if history == "confirmed":
        r = store.transition(r["id"], "confirmed", r["version"],
                             evidence="Synthetic operator checked receipt", confirmed=True)
    return store.transition(r["id"], "expired", r["version"])


@pytest.mark.parametrize("history", ["never-entered", "reserved-only"])
def test_expired_unsubmitted_email_creates_no_receipt_event_or_alert(store, monkeypatch, history):
    r = expired_opportunity(store, history)
    assert r["state"] == "expired"
    before = store.events()
    result = correlate(store, _LATE_MAIL, "synthetic-late/no-submission")
    assert result["matched"] is False
    assert store.receipts() == []
    assert store.events() == before
    monkeypatch.setenv("GH_NTFY_URL", "https://ntfy.example.test/synthetic")
    calls = []
    def post(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(status_code=200)
    assert deliver(store, post=post)["delivered"] == 0
    assert calls == []


@pytest.mark.parametrize("history", ["never-entered", "reserved-only"])
def test_receipt_store_requires_actual_submission_history(store, history):
    r = expired_opportunity(store, history)
    before = store.events()
    with pytest.raises(Conflict, match="submitted entry"):
        store.receipt(r["id"], "synthetic-direct/no-submission", "sponsor.example.test",
                      "possible-win", "GPU draw winner")
    assert store.receipts() == []
    assert store.events() == before


@pytest.mark.parametrize("history", ["submitted-unconfirmed", "confirmed"])
def test_submitted_then_expired_retains_late_untrusted_receipt(store, monkeypatch, history):
    r = expired_opportunity(store, history)
    result = correlate(store, _LATE_MAIL, "synthetic-late/submitted")
    assert result == {"matched": True, "new": True, "needs_human_review": True}
    assert store.get(r["id"])["state"] == "expired"
    receipt = store.receipts()[0]
    assert receipt["verified"] is False
    assert receipt["kind"] == "possible-win"
    monkeypatch.setenv("GH_NTFY_URL", "https://ntfy.example.test/synthetic")
    monkeypatch.setenv("GH_PUBLIC_URL", "https://app.example.test")
    calls = []
    def post(*args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(status_code=200)
    assert deliver(store, post=post)["delivered"] == 1
    assert len(calls) == 1
    assert "Sender is unverified" in calls[0][1]["content"].decode()
    assert "untrusted.example" not in calls[0][1]["content"].decode()
    assert calls[0][1]["headers"]["Click"] == "https://app.example.test"


def api_prepared_candidate(client):
    client.headers["Authorization"] = "Bearer " + TOKEN
    created = client.post("/api/v1/candidates", json={"candidate": candidate().model_dump(mode="json")})
    assert created.status_code == 200
    first = created.json()
    shortlisted = client.post(f"/api/v1/candidates/{first['id']}/transition",
                              json={"state": "shortlisted", "version": first["version"]})
    assert shortlisted.status_code == 200
    response = client.post(f"/api/v1/candidates/{first['id']}/prepare",
                           json={"version": shortlisted.json()["version"]})
    assert response.status_code == 200
    return response.json()


def test_candidate_api_reports_current_and_prepared_profile_version(client):
    prepared = api_prepared_candidate(client)
    record = prepared["record"]
    assert record["version"] == 3
    assert record["profile_version"] == 2
    assert record["prepared_profile_version"] == 2
    cid = record["id"]
    detail = client.get(f"/api/v1/candidates/{cid}").json()
    overview = client.get("/api/v1/overview").json()
    for observed in (detail, overview["candidates"][0]):
        assert observed["profile_version"] == 2
        assert observed["prepared_profile_version"] == 2
    saved = client.put("/api/v1/profile", json={"profile": {"fields": {"email": "new-synthetic@example.test"}}})
    assert saved.status_code == 200
    changed = client.get(f"/api/v1/candidates/{cid}").json()
    assert changed["version"] == 3
    assert changed["profile_version"] == 3
    assert changed["prepared_profile_version"] == 2
    assert client.get(f"/api/v1/candidates/{cid}/review").status_code == 409


def test_review_api_binds_shared_fields_to_candidate_and_profile_version(client):
    prepared = api_prepared_candidate(client)
    cid = prepared["record"]["id"]
    for review in (prepared["review"], client.get(f"/api/v1/candidates/{cid}/review").json()):
        assert review["candidate_id"] == cid
        assert review["candidate_version"] == 3
        assert review["profile_version"] == 2
        assert review["fields"] == {"name": "Synthetic Person", "email": "synthetic@example.test"}
    response = client.post(f"/api/v1/candidates/{cid}/transition",
                           json={"state": "awaiting-human", "version": prepared["review"]["candidate_version"]})
    assert response.status_code == 200
    assert response.json()["version"] == 4
    assert response.json()["profile_version"] == 2
    assert response.json()["prepared_profile_version"] == 2
    current = client.get(f"/api/v1/candidates/{cid}/review").json()
    assert current["candidate_id"] == cid
    assert current["candidate_version"] == 4
    assert current["profile_version"] == 2
