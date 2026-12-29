"""Public browser-handoff stdout must reveal field names, never their values.

The optional Playwright import is a boundary-only trap. This test declines OPEN;
no browser, network, reservation, API or database is used.
"""

import copy
import importlib.util
import json
import os
import sys
from types import ModuleType


def test_cancelled_review_prints_field_names_without_private_values(monkeypatch, capsys):
    def forbidden_browser():
        raise AssertionError("Cancellation must not open a browser")

    playwright = ModuleType("playwright")
    playwright.__path__ = []
    sync_api = ModuleType("playwright.sync_api")
    sync_api.sync_playwright = forbidden_browser
    monkeypatch.setitem(sys.modules, "playwright", playwright)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api)

    # An external snapshot can be selected for RED/GREEN without checkout edits.
    # With no override this is an ordinary test of the installed package API.
    snapshot = os.environ.get("GH_HANDOFF_SNAPSHOT")
    if snapshot:
        spec = importlib.util.spec_from_file_location("giveaway_hunter.handoff", snapshot)
        handoff = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(handoff)
    else:
        from giveaway_hunter import handoff

    review = {
        "url": "https://example.com/synthetic-privacy-draw",
        "prefill_allowed": True,
        "fields": {
            "name": "SYNTHETIC_PRIVATE_NAME_SENTINEL_7a23",
            "email": "SYNTHETIC_PRIVATE_EMAIL_7a23@example.test",
            "city": "SYNTHETIC_PRIVATE_CITY_SENTINEL_7a23",
            "zip": "SYNTHETIC_PRIVATE_POSTCODE_SENTINEL_7a23",
        },
    }
    original = copy.deepcopy(review)
    prompts = []

    def cancel(message):
        prompts.append(message)
        return "CANCEL"

    def forbidden_reservation():
        raise AssertionError("Cancellation must not reserve an entry")

    result = handoff.open_review(
        review, "/unused-synthetic-browser-profile", prompt=cancel,
        reserve=forbidden_reservation,
    )
    captured = capsys.readouterr()
    leaked = any(value in captured.out + captured.err for value in original["fields"].values())
    assert leaked is False, "Profile field values appeared on stdout or stderr"
    displayed = json.loads(captured.out)
    assert displayed["fields"] == ["name", "email", "city", "zip"]
    assert displayed["url"] == "https://example.com/synthetic-privacy-draw"
    assert displayed["prefill_allowed"] is True
    assert review == original
    assert result is None
    assert len(prompts) == 1
    assert captured.err == ""
