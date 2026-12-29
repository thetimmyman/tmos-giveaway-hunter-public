"""Swallowed cycle errors must reach the log, not only the heartbeat row."""
from giveaway_hunter import worker


class Store:
    def __init__(self):
        self.beats = []

    def heartbeat(self, detail):
        self.beats.append(detail)

    def expire(self):
        pass

    def sources(self):
        return [{"id": 7, "approved": True, "enabled": True, "last_polled": None}]


def boom(exc):
    def raiser(*_args, **_kwargs):
        raise exc
    return raiser


def test_cycle_logs_each_swallowed_error_by_type_only(monkeypatch, caplog):
    monkeypatch.setattr(worker, "poll_source", boom(TimeoutError("https://secret.example/feed")))
    monkeypatch.setattr(worker, "poll_mailbox", boom(PermissionError("password=hunter2")))
    monkeypatch.setattr(worker, "deliver", boom(ConnectionError("token abc")))
    with caplog.at_level("ERROR", logger=worker.__name__):
        detail = worker.cycle(Store())
    assert len(detail["errors"]) == 3
    messages = [r.getMessage() for r in caplog.records]
    assert messages == ["Giveaway worker source 7 failed: TimeoutError",
                        "Giveaway worker mailbox failed: PermissionError",
                        "Giveaway worker notifications failed: ConnectionError"]


def test_clean_cycle_logs_nothing(monkeypatch, caplog):
    monkeypatch.setattr(worker, "poll_source", lambda *a, **k: None)
    monkeypatch.setattr(worker, "poll_mailbox", lambda store: {"enabled": False})
    monkeypatch.setattr(worker, "deliver", lambda store: {})
    with caplog.at_level("ERROR", logger=worker.__name__):
        worker.cycle(Store())
    assert not caplog.records
