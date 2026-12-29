"""Contained CLI/API/PostgreSQL/headed-browser integration; no real entry occurs.

Uses the approved routed browser fixture and synthetic verified profile. No HTTP
listener, sponsor request, consent, social action or final submission is created.
This is synthetic integration evidence, not real operator acceptance.
"""
import json
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from giveaway_hunter import cli, handoff
from giveaway_hunter.app import create_app
from giveaway_hunter.store import Store
from test_handoff_browser import FIELDS, FORM_URL
from test_handoff_browser import browser_fixture as browser_fixture
from test_store import candidate

TOKEN = "synthetic-integration-token-only-at-least-32-characters"


def test_cli_real_api_store_prefill_and_truthful_no_submission_outcome(
        store, browser_fixture, monkeypatch, capsys):
    fixture = browser_fixture
    real_client, real_review = httpx.Client, handoff.open_review
    calls, completions = [], []

    def no_fetch(*_):
        pytest.fail("Structured synthetic intake must not fetch an external page")

    with TestClient(create_app(store, TOKEN, no_fetch)) as api:
        api.headers.update({"Authorization": "Bearer " + TOKEN, "X-Actor": "synthetic-operator"})

        def request(method, path, payload=None):
            response = api.request(method, path, json=payload)
            assert response.status_code == 200
            return response.json()

        facts = candidate(url=FORM_URL, title="Synthetic integration giveaway", sponsor_domain="example.com",
                          rules_url="https://example.com/est192-rules").model_dump(mode="json")
        record = request("POST", "/api/v1/candidates", {"candidate": facts})
        cid = record["id"]
        path = f"/api/v1/candidates/{cid}"
        record = request("POST", path + "/transition", {"state": "shortlisted", "version": record["version"]})
        prepared = request("POST", path + "/prepare", {"version": record["version"]})
        assert prepared["review"]["url"] == FORM_URL
        assert prepared["review"]["fields"] == FIELDS
        assert prepared["review"]["prefill_allowed"] is True
        prepared_version = prepared["record"]["version"]
        persisted = Store(store.url, store.profile_key)

        def reserved_before_launch():
            current = persisted.get(cid)
            rows = persisted.submissions(cid)
            assert current["state"] == "awaiting-human" and current["version"] == prepared_version + 1
            assert len(rows) == 1 and rows[0]["state"] == "reserved"
            assert rows[0]["submitted_at"] is None and rows[0]["confirmed_at"] is None

        fixture.before_launch = reserved_before_launch

        def forward(incoming):
            assert incoming.url.host == "giveaway-api.example.test" and not incoming.url.query
            assert incoming.headers["Authorization"] == "Bearer " + TOKEN
            assert incoming.headers["X-Actor"] == "giveaway-hunter-cli"
            calls.append((incoming.method, incoming.url.path))
            assert calls == [("GET", path), ("GET", path + "/review"),
                             ("POST", path + "/transition"), ("GET", path)][:len(calls)]
            if incoming.method == "POST":
                assert json.loads(incoming.content) == {"state": "awaiting-human", "version": prepared_version}
            response = api.request(incoming.method, incoming.url.path,
                                   content=incoming.content, headers=dict(incoming.headers))
            return httpx.Response(response.status_code, content=response.content,
                                  headers=response.headers, request=incoming)

        def client(**kwargs):
            return real_client(**kwargs, transport=httpx.MockTransport(forward), trust_env=False)

        def prompt(message):
            if "Type OPEN" in message:
                return "OPEN"
            if "Type FILL" in message:
                return "FILL"
            assert message.startswith("Press Enter when finished")
            fixture.assert_manual_session(filled=True)
            reserved_before_launch()
            completions.append(True)
            return ""

        def interactive_review(data, browser_dir, reserve):
            return real_review(data, browser_dir, prompt=prompt, reserve=reserve)

        monkeypatch.setattr(cli.httpx, "Client", client)
        monkeypatch.setattr(handoff, "open_review", interactive_review)
        monkeypatch.setenv("GH_URL", "https://giveaway-api.example.test")
        monkeypatch.setenv("GH_API_TOKEN", TOKEN)
        monkeypatch.setattr(sys, "argv", ["giveaway-hunter", "handoff", cid,
                                         "--browser-dir", str(fixture.profile)])
        cli.main()
        assert completions == [True] and fixture.context_closed and fixture.launches == 1
        reserved_before_launch()
        with pytest.raises(SystemExit, match="Reconcile"):
            cli.main()
        assert fixture.launches == 1 and calls[-1] == ("GET", path)
        assert len(calls) == 4
        certificate = "Synthetic operator confirms no submission occurred; no consent or submit was clicked."
        current = request("GET", path)
        cancelled = request("POST", path + "/transition", {
            "state": "shortlisted", "version": current["version"], "confirmed": True, "evidence": certificate})
        assert cancelled["state"] == "shortlisted"
        durable = Store(store.url, store.profile_key)
        assert durable.get(cid)["state"] == "shortlisted"
        rows = durable.submissions(cid)
        assert len(rows) == 1 and rows[0]["state"] == "cancelled"
        assert rows[0]["submitted_at"] is None and rows[0]["confirmed_at"] is None
        assert rows[0]["evidence"] == certificate
        outcome = durable.events(cid)[0]
        assert outcome["kind"] == "state.changed" and outcome["actor"] == "synthetic-operator"
        assert outcome["detail"] == {"from": "awaiting-human", "to": "shortlisted",
                                     "evidence": certificate, "operator_confirmed": True}
        metrics = durable.metrics()
        assert metrics["confirmed_entries"] == 0 and metrics["wins"] == 0
        assert durable.receipts() == []
    output = capsys.readouterr().out
    assert all(value not in output for value in FIELDS.values())
