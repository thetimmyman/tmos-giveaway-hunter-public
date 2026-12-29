"""Bounded periodic discovery and receipt checks. Never enters contests."""
import logging
import os
import signal
import threading
from datetime import timedelta

from .app import poll_source
from .mailbox import poll_mailbox
from .notifications import deliver
from .store import utcnow

log = logging.getLogger(__name__)


def cycle(store):
    detail = {"sources": 0, "errors": [], "mailbox": {"enabled": False}}
    store.heartbeat({"stage": "starting-cycle"})
    store.expire()
    for source in store.sources():
        if not source["approved"] or not source["enabled"]:
            continue
        if source["last_polled"] and utcnow() - source["last_polled"] < timedelta(hours=1):
            continue
        try:
            poll_source(store, source["id"], trigger="worker")
            detail["sources"] += 1
        except Exception as e:
            # Error types only: credentials, mailbox bodies and URLs never enter logs.
            detail["errors"].append({"source": source["id"], "error": type(e).__name__})
    try:
        detail["mailbox"] = poll_mailbox(store)
    except Exception as e:
        detail["errors"].append({"mailbox": type(e).__name__})
    try:
        detail["notifications"] = deliver(store)
    except Exception as e:
        detail["errors"].append({"notifications": type(e).__name__})
    for error in detail["errors"]:
        # The heartbeat row alone is invisible outside the dashboard; the log line is what
        # operators and log collection see. Still error types only.
        if "source" in error:
            log.error("Giveaway worker source %s failed: %s", error["source"], error["error"])
        else:
            for part, name in error.items():
                log.error("Giveaway worker %s failed: %s", part, name)
    store.heartbeat(detail)
    return detail


def run(store):
    stopped = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopped.set())
    store.migrate()
    while not stopped.is_set():
        try:
            cycle(store)
        except Exception as e:
            log.error("Giveaway worker cycle failed: %s", type(e).__name__)
        stopped.wait(max(30, int(os.getenv("GH_POLL_SECONDS", "60"))))
