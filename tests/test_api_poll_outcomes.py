"""Durable source outcomes; database cases require the guarded disposable fixture."""

import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from giveaway_hunter import app as app_module
from giveaway_hunter import worker as worker_module
from giveaway_hunter.app import create_app
from giveaway_hunter.extraction import NVIDIA_FEED_URL
from giveaway_hunter.ingestion import FetchError, FetchedPage
from giveaway_hunter.store import Store


TOKEN = "synthetic-poll-outcome-token-at-least-32-characters"


@pytest.fixture
def client(store):
    with TestClient(create_app(store, TOKEN)) as client:
        client.headers["Authorization"] = "Bearer " + TOKEN
        yield client


def add_source(client, url=NVIDIA_FEED_URL):
    response = client.post("/api/v1/sources", json={
        "url": url,
        "name": "Synthetic outcome source",
        "approved": True,
        "policy_notes": "Synthetic source fixture; network boundary is replaced, no live polling.",
    })
    assert response.status_code == 200
    return response.json()["id"]


def overview_source(client, sid):
    response = client.get("/api/v1/overview")
    assert response.status_code == 200
    return next(source for source in response.json()["sources"] if source["id"] == sid)


def reopened_overview(store):
    reopened = Store(store.url, store.profile_key)
    with TestClient(create_app(reopened, TOKEN)) as client:
        client.headers["Authorization"] = "Bearer " + TOKEN
        response = client.get("/api/v1/overview")
        assert response.status_code == 200
        events = client.get("/api/v1/events")
        assert events.status_code == 200
        return response.json(), events.json()


def test_zero_match_poll_is_completed_and_survives_new_store(client, store, monkeypatch):
    sid = add_source(client)
    assert overview_source(client, sid)["poll"] == {
        "status": "never-polled", "started_at": None, "completed_at": None,
        "trigger": None, "result": None, "error_type": None,
    }
    feed = """<rss><channel>
      <item><title>Synthetic GPU product news</title>
        <link>https://blogs.nvidia.com/synthetic-product/</link>
        <description>A faster GPU helps players win more games.</description></item>
      <item><title>Synthetic giveaway winners announced</title>
        <link>https://blogs.nvidia.com/synthetic-results/</link>
        <description>Meet the winners of our GPU giveaway.</description></item>
    </channel></rss>"""
    reads = []

    def fetch(url, *, allowed_origin=None):
        reads.append((url, allowed_origin))
        assert (url, allowed_origin) == (NVIDIA_FEED_URL, NVIDIA_FEED_URL)
        started = next(source for source in store.sources() if source["id"] == sid)["poll"]
        assert started["status"] == "started"
        assert started["trigger"] == "manual"
        assert started["started_at"] is not None
        assert started["completed_at"] is None
        return FetchedPage(url, feed, "application/rss+xml")

    monkeypatch.setattr(app_module, "fetch_page", fetch)
    response = client.post(f"/api/v1/sources/{sid}/poll", json={})
    assert response.status_code == 200
    assert response.json() == {
        "discovered": 0, "source_id": sid, "examined": 2,
        "skipped": {"not-entry-announcement": 1, "winner-result": 1},
    }
    overview, _ = reopened_overview(store)
    poll = next(source for source in overview["sources"] if source["id"] == sid)["poll"]
    assert poll["status"] == "succeeded"
    assert poll["trigger"] == "manual"
    assert poll["started_at"] is not None
    assert poll["completed_at"] >= poll["started_at"]
    assert poll["error_type"] is None
    assert poll["result"] == {
        "admitted": 0, "examined": 2,
        "skipped": {"not-entry-announcement": 1, "winner-result": 1},
    }
    assert overview["candidates"] == []
    assert reads == [(NVIDIA_FEED_URL, NVIDIA_FEED_URL)]


def test_generic_poll_counts_ingest_attempts_not_unique_candidates(client, store, monkeypatch):
    feed_url = "https://publisher.example.com/feed"
    article_url = "https://publisher.example.com/synthetic-draw"
    sid = add_source(client, feed_url)
    reads = []

    def fetch(url, *, allowed_origin=None):
        reads.append((url, allowed_origin))
        assert allowed_origin == feed_url
        if url == feed_url:
            return FetchedPage(url, f"<rss><channel><item><link>{article_url}</link></item></channel></rss>",
                               "application/rss+xml")
        assert url == article_url
        return FetchedPage(url, "<h1>Synthetic GPU draw</h1><p>Prize: Synthetic GPU</p>", "text/html")

    monkeypatch.setattr(app_module, "fetch_page", fetch)
    first = client.post(f"/api/v1/sources/{sid}/poll", json={})
    assert first.status_code == 200
    assert first.json() == {"discovered": 1, "source_id": sid}
    candidate_id = client.get("/api/v1/overview").json()["candidates"][0]["id"]
    with store.connect() as db:
        db.execute("UPDATE gh_sources SET last_polled=now()-interval '2 hours' WHERE id=%s", (sid,))
    second = client.post(f"/api/v1/sources/{sid}/poll", json={})
    assert second.status_code == 200
    assert second.json() == {"discovered": 1, "source_id": sid}
    overview, _ = reopened_overview(store)
    assert [candidate["id"] for candidate in overview["candidates"]] == [candidate_id]
    poll = next(source for source in overview["sources"] if source["id"] == sid)["poll"]
    assert poll["status"] == "succeeded"
    assert poll["result"] == {"admitted": 1, "examined": None, "skipped": {}}
    assert reads == [(feed_url, feed_url), (article_url, feed_url)] * 2


@pytest.mark.parametrize("error_type", [FetchError, ValueError, RuntimeError])
def test_poll_failure_persists_type_without_message_and_reraises(
    client, store, monkeypatch, error_type,
):
    sid = add_source(client)
    private_message = "synthetic-sensitive-text https://private.example.test/token?secret=fixture"
    failure = error_type(private_message)

    def fetch(url, *, allowed_origin=None):
        assert (url, allowed_origin) == (NVIDIA_FEED_URL, NVIDIA_FEED_URL)
        raise failure

    monkeypatch.setattr(app_module, "fetch_page", fetch)
    with pytest.raises(error_type) as raised:
        app_module.poll_source(store, sid)
    assert raised.value is failure
    overview, events = reopened_overview(store)
    poll = next(source for source in overview["sources"] if source["id"] == sid)["poll"]
    assert poll["status"] == "failed"
    assert poll["trigger"] == "manual"
    assert poll["started_at"] is not None
    assert poll["completed_at"] >= poll["started_at"]
    assert poll["result"] is None
    assert poll["error_type"] == error_type.__name__
    persisted = json.dumps({"overview": overview, "events": events})
    for marker in ("synthetic-sensitive-text", "private.example.test", "secret=fixture"):
        assert marker not in persisted


def test_worker_cycle_persists_worker_trigger_even_when_no_entries_match(client, store, monkeypatch):
    sid = add_source(client)

    def fetch(url, *, allowed_origin=None):
        assert (url, allowed_origin) == (NVIDIA_FEED_URL, NVIDIA_FEED_URL)
        return FetchedPage(url, """<rss><channel><item><title>Synthetic GPU release news</title>
          <link>https://blogs.nvidia.com/synthetic-release/</link>
          <description>A new GPU is available.</description></item></channel></rss>""", "application/rss+xml")

    monkeypatch.setattr(app_module, "fetch_page", fetch)
    monkeypatch.setattr(worker_module, "poll_mailbox", lambda store: {"enabled": False})
    monkeypatch.setattr(worker_module, "deliver", lambda store: {"enabled": False})
    cycle = worker_module.cycle(store)
    assert cycle["sources"] == 1
    assert cycle["errors"] == []
    overview, _ = reopened_overview(store)
    poll = next(source for source in overview["sources"] if source["id"] == sid)["poll"]
    assert poll["status"] == "succeeded"
    assert poll["trigger"] == "worker"
    assert poll["result"] == {
        "admitted": 0, "examined": 1, "skipped": {"not-entry-announcement": 1},
    }
    assert overview["candidates"] == []


def test_success_completion_write_failure_is_not_retried_as_a_failed_poll(monkeypatch):
    failure = RuntimeError("Synthetic completion write failure")
    endings = []

    def end(sid, poll_id, **outcome):
        endings.append((sid, poll_id, outcome))
        raise failure

    store = SimpleNamespace(
        source_poll_start=lambda sid, trigger: {"url": NVIDIA_FEED_URL, "_poll_id": "synthetic-attempt"},
        source_poll_end=end,
    )
    monkeypatch.setattr(app_module, "fetch_page", lambda url, **kwargs:
                        FetchedPage(url, "<rss><channel/></rss>", "application/rss+xml"))
    with pytest.raises(RuntimeError) as raised:
        app_module.poll_source(store, "synthetic-source")
    assert raised.value is failure
    assert endings == [("synthetic-source", "synthetic-attempt", {"result": {
        "source_id": "synthetic-source", "discovered": 0, "examined": 0, "skipped": {},
    }})]


def test_source_error_is_preserved_when_recording_its_failure_also_fails(monkeypatch):
    source_error = FetchError("Synthetic source failure")
    recording_error = RuntimeError("Synthetic completion write failure")
    endings = []

    def fetch(url, *, allowed_origin=None):
        raise source_error

    def end(sid, poll_id, **outcome):
        endings.append((sid, poll_id, outcome))
        raise recording_error

    store = SimpleNamespace(
        source_poll_start=lambda sid, trigger: {"url": NVIDIA_FEED_URL, "_poll_id": "synthetic-attempt"},
        source_poll_end=end,
    )
    monkeypatch.setattr(app_module, "fetch_page", fetch)
    with pytest.raises(FetchError) as raised:
        app_module.poll_source(store, "synthetic-source")
    assert raised.value is source_error
    assert raised.value.__cause__ is recording_error
    assert endings == [("synthetic-source", "synthetic-attempt", {"error_type": "FetchError"})]
