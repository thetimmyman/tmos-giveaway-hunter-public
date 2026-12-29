from copy import deepcopy
from datetime import timedelta

import pytest

from giveaway_hunter import worker


class CycleStore:
    def __init__(self, sources, calls):
        self.configured_sources = sources
        self.calls = calls
        self.heartbeats = []

    def heartbeat(self, detail):
        self.heartbeats.append(deepcopy(detail))

    def expire(self):
        self.calls.append("expire")

    def sources(self):
        return self.configured_sources


@pytest.mark.parametrize("failing_stage", ["discovery", "mailbox", "notifications"])
def test_cycle_isolates_integrations_and_never_logs_private_exception_text(monkeypatch, failing_stage):
    calls = []
    now = worker.utcnow()
    store = CycleStore([
        {"id": "unapproved", "approved": False, "enabled": True, "last_polled": None},
        {"id": "disabled", "approved": True, "enabled": False, "last_polled": None},
        {"id": "recent", "approved": True, "enabled": True, "last_polled": now - timedelta(minutes=5)},
        {"id": "due", "approved": True, "enabled": True, "last_polled": now - timedelta(hours=2)},
        {"id": "first-poll", "approved": True, "enabled": True, "last_polled": None},
    ], calls)

    def poll_source(_store, source_id, *, trigger):
        assert trigger == "worker"
        calls.append(source_id)
        if failing_stage == "discovery" and source_id == "due":
            raise ValueError("SYNTHETIC_PRIVATE_ERROR_TEXT")

    def poll_mailbox(_store):
        calls.append("mailbox")
        if failing_stage == "mailbox":
            raise PermissionError("SYNTHETIC_PRIVATE_ERROR_TEXT")
        return {"enabled": True, "new_receipts": 0}

    def deliver(_store):
        calls.append("notifications")
        if failing_stage == "notifications":
            raise TimeoutError("SYNTHETIC_PRIVATE_ERROR_TEXT")
        return {"enabled": True, "delivered": 0}

    monkeypatch.setattr(worker, "poll_source", poll_source)
    monkeypatch.setattr(worker, "poll_mailbox", poll_mailbox)
    monkeypatch.setattr(worker, "deliver", deliver)
    detail = worker.cycle(store)
    assert calls == ["expire", "due", "first-poll", "mailbox", "notifications"]
    assert detail["sources"] == (1 if failing_stage == "discovery" else 2)
    expected_error = {"discovery": {"source": "due", "error": "ValueError"},
                      "mailbox": {"mailbox": "PermissionError"},
                      "notifications": {"notifications": "TimeoutError"}}[failing_stage]
    assert detail["errors"] == [expected_error]
    assert store.heartbeats[0] == {"stage": "starting-cycle"}
    assert store.heartbeats[-1] == detail
    assert "SYNTHETIC_PRIVATE_ERROR_TEXT" not in str(store.heartbeats)
