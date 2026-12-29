"""Preview reads only. A confirmed, versioned facts edit remains the only write."""
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from giveaway_hunter.app import create_app
from giveaway_hunter.ingestion import FetchedPage
from giveaway_hunter.models import Candidate


TOKEN = "synthetic-preview-token-at-least-32-characters"
AUTH = {"Authorization": "Bearer " + TOKEN}
RULES = "https://issuer.example/terms"
ENTRY = "https://platform.example/draw"
PATH = "/api/v1/candidates/123/rules-preview"
TEXT = """Official Rules
Sponsor: Example, Inc.
Grand Prize: One new laptop.
Open to residents of the United States, age 18 or older.
Entries close on January 5, 2030 at 11:59 PM ET.
Limit one entry per household per day (ET).
No purchase necessary. Automated entries are prohibited."""


def preview_client(*, state="discovered", reads=None, page_text=TEXT):
    existing = Candidate(url=ENTRY, title="Winter draw", entry_limit=None, source_urls=[ENTRY],
                         category="computers", sponsor_domain="platform.example", useful_value=200,
                         rules_verified=True, sponsor_verified=True, prefill_allowed=True)
    store = SimpleNamespace(migrate=lambda: None, get=lambda cid: {
        "id": cid, "state": state, "candidate": existing.model_dump(mode="json"), "version": 7})

    def fetch(url, *, allowed_origin):
        if reads is None:
            pytest.fail("Unexpected network access")
        reads.append((url, allowed_origin))
        return FetchedPage(url, page_text, "text/html")

    return TestClient(create_app(store, TOKEN, fetch))


def test_pasted_rules_return_a_scoped_unverified_preview_without_saving():
    with preview_client() as client:
        request = {"version": 7, "url": RULES, "text": TEXT}
        assert client.post(PATH, json=request).status_code == 401
        response = client.post(PATH, headers=AUTH, json=request)
        assert response.status_code == 200
        result = response.json()
        assert result["id"] == "123" and result["version"] == 7
        assert result["rule_signals"]["automation"] == "prohibited"
        changes = result["changes"]
        assert changes["rules_url"] == RULES and changes["rules_text"] == TEXT
        assert set(changes["source_urls"]) == {ENTRY, RULES}
        assert "url" not in changes and "title" not in changes and "useful_value" not in changes
        assert changes["sponsor"] == "Example, Inc."
        assert changes["deadline"] == "2030-01-06T04:59:00Z"
        assert changes["entry_frequency"] == "calendar-day" and changes["limit_scope"] == "household"
        assert changes["minimum_age"] == 18 and changes["countries"] == ["US"]
        assert not (changes["rules_verified"] or changes["sponsor_verified"] or changes["prefill_allowed"])


def test_one_explicit_public_read_is_constrained_to_the_named_origin():
    reads = []
    with preview_client(reads=reads) as client:
        req = {"version": 7, "url": RULES}
        for bad in (req, req | {"text": "  "}, req | {"read_public": "true"},
                    req | {"read_public": True, "text": TEXT},
                    req | {"read_public": True, "url": "http://localhost/test"}):
            assert client.post(PATH, json=bad, headers=AUTH).status_code == 422
        assert not reads
        response = client.post(PATH, json=req | {"read_public": True}, headers=AUTH)
        assert response.status_code == 200 and response.json()["changes"]["rules_url"] == RULES
        assert reads == [(RULES, RULES)]


@pytest.mark.parametrize("state,version", [("discovered", 6), ("prepared", 7),
                                           ("awaiting-human", 7), ("confirmed", 7)])
def test_no_read_for_stale_or_reserved_records(state, version):
    with preview_client(state=state) as client:
        req = {"version": version, "url": RULES, "read_public": True}
        assert client.post(PATH, json=req, headers=AUTH).status_code == 409


def test_listing_inspection_finds_a_rules_reference_without_following_or_saving_it():
    reads = []
    html = '<p>Enter the Winter Giveaway.</p><a href="https://issuer.example/terms">Official rules</a>'
    with preview_client(reads=reads, page_text=html) as client:
        req = {"version": 7, "url": ENTRY, "read_public": True, "listing": True}
        response = client.post(PATH, json=req, headers=AUTH)
        assert response.status_code == 200
        assert response.json()["suggested_rules_url"] == RULES
        assert "changes" not in response.json()
        assert client.post(PATH, json=req | {"url": RULES}, headers=AUTH).status_code == 422
    assert reads == [(ENTRY, ENTRY)]


def test_a_listing_without_rules_is_not_a_rules_document():
    with preview_client(reads=[], page_text="<p>Enter today.</p>") as client:
        req = {"version": 7, "url": ENTRY, "read_public": True, "listing": True}
        result = client.post(PATH, json=req, headers=AUTH).json()
        assert result["suggested_rules_url"] is None and "changes" not in result
