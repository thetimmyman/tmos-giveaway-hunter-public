"""Synthetic transport and submitted-target regressions; no real mailbox access."""
import ssl

import pytest
from psycopg.types.json import Jsonb

from giveaway_hunter import mailbox
from test_store import candidate, prepare


RAW = (b"From: Claims <claims@sponsor.example.test>\r\n"
       b"Subject: GPU draw congratulations winner\r\n"
       b"Content-Type: text/plain\r\n\r\n"
       b"Synthetic untrusted claim; do not act on https://untrusted.example.")


def submitted(store, facts=None):
    record = prepare(store, facts)
    record = store.transition(record["id"], "awaiting-human", record["version"])
    return store.transition(record["id"], "submitted-unconfirmed", record["version"],
                            evidence="Synthetic operator observed submission", confirmed=True)


class ImapFactory:
    def __init__(self):
        self.sessions = []
        self.validity = b"17"
        self.uids = [b"11"]
        self.messages = {b"11": RAW}
        self.select_status = "OK"
        self.search_status = "OK"
        self.fetch_status = {}

    def __call__(self, host, port, *, timeout, ssl_context):
        assert host == "imap.example.test"
        assert port == 993
        assert timeout == 15
        assert ssl_context.check_hostname is True
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED
        session = ImapSession(self)
        self.sessions.append(session)
        return session


class ImapSession:
    def __init__(self, factory):
        self.factory = factory
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.calls.append(("closed",))

    def login(self, user, password):
        assert (user, password) == ("synthetic-user", "synthetic-password")
        self.calls.append(("login",))
        return "OK", []

    def select(self, folder, *, readonly):
        self.calls.append(("select", folder, readonly))
        return self.factory.select_status, []

    def response(self, name):
        self.calls.append(("response", name))
        assert name == "UIDVALIDITY"
        return "UIDVALIDITY", [self.factory.validity]

    def uid(self, command, *args):
        self.calls.append((command, *args))
        if command == "search":
            assert args == (None, "ALL")
            return self.factory.search_status, [b" ".join(self.factory.uids)]
        assert command == "fetch", "No mailbox mutation or other operation is allowed"
        uid, query = args
        assert query == "(BODY.PEEK[]<0.250001>)"
        return self.factory.fetch_status.get(uid, "OK"), [(b"synthetic-envelope", self.factory.messages.get(uid, RAW))]


@pytest.fixture
def imap(monkeypatch):
    monkeypatch.setenv("GH_IMAP_HOST", "imap.example.test")
    monkeypatch.setenv("GH_IMAP_PORT", "993")
    monkeypatch.setenv("GH_IMAP_USER", "synthetic-user")
    monkeypatch.setenv("GH_IMAP_PASSWORD", "synthetic-password")
    monkeypatch.setenv("GH_IMAP_FOLDER", "Giveaway Receipts")
    factory = ImapFactory()
    monkeypatch.setattr(mailbox.imaplib, "IMAP4_SSL", factory)
    return factory


def test_submitted_entry_remains_correlatable_beyond_dashboard_window(store):
    record = submitted(store)
    noise = candidate(url="https://noise.example.test/draw", title="Synthetic discovery noise",
                      sponsor_domain="noise.example.test").model_dump(mode="json")
    # Fixture-only bulk discovery avoids 1,000 connection round trips. The target
    # itself is entered through public Store operations; no production DB is used.
    with store.connect() as db:
        db.execute("UPDATE gh_candidates SET updated_at=now()-interval '1 day' WHERE id=%s", (record["id"],))
        with db.cursor() as cursor:
            cursor.executemany("INSERT INTO gh_candidates(id,dedup_key,data) VALUES(%s,%s,%s)",
                               [(f"synthetic-noise-{n}", f"synthetic-noise-key-{n}",
                                 Jsonb(noise | {"url": f"https://noise.example.test/draw/{n}"}))
                                for n in range(1000)])
    dashboard = store.list_candidates()
    assert len(dashboard) == 1000
    assert record["id"] not in {row["id"] for row in dashboard}
    before = store.get(record["id"])
    result = mailbox.correlate(store, RAW, "synthetic-old-submitted/11")
    assert result == {"matched": True, "new": True, "needs_human_review": True}
    after = store.get(record["id"])
    assert (after["state"], after["version"]) == (before["state"], before["version"])
    receipt = store.receipts()[0]
    assert receipt["candidate_id"] == record["id"]
    assert receipt["verified"] is False


def test_poll_uses_verified_tls_readonly_folder_peek_and_uid_scope(imap, monkeypatch):
    imap.uids = [b"11", b"12"]
    seen = []
    def correlate(store, raw, key):
        seen.append((raw, key))
        return {"new": True}
    monkeypatch.setattr(mailbox, "correlate", correlate)
    assert mailbox.poll_mailbox(object()) == {"enabled": True, "new_receipts": 2}
    session = imap.sessions[0]
    assert session.calls == [("login",), ("select", '"Giveaway Receipts"', True),
                             ("response", "UIDVALIDITY"), ("search", None, "ALL"),
                             ("fetch", b"11", "(BODY.PEEK[]<0.250001>)"),
                             ("fetch", b"12", "(BODY.PEEK[]<0.250001>)"), ("closed",)]
    assert [raw for raw, _ in seen] == [RAW, RAW]
    assert seen[0][1].startswith("imap.example.test/Giveaway Receipts/")
    assert seen[0][1].endswith("/11") and seen[1][1].endswith("/12")
    assert seen[0][1] != seen[1][1]


def test_poll_uidvalidity_and_uid_make_receipts_idempotent(store, imap):
    record = submitted(store)
    assert mailbox.poll_mailbox(store) == {"enabled": True, "new_receipts": 1}
    assert mailbox.poll_mailbox(store) == {"enabled": True, "new_receipts": 0}
    imap.validity = b"18"
    assert mailbox.poll_mailbox(store) == {"enabled": True, "new_receipts": 1}
    assert len(store.receipts()) == 2
    assert all(receipt["verified"] is False for receipt in store.receipts())
    current = store.get(record["id"])
    assert (current["state"], current["version"]) == (record["state"], record["version"])


def test_poll_keeps_latest_100_uid_fetch_attempt_bound(imap, monkeypatch):
    # This is a FETCH bound, not exhaustive archive ingestion or a SEARCH byte cap.
    imap.uids = [str(n).encode() for n in range(1, 106)]
    monkeypatch.setattr(mailbox, "correlate", lambda *_: {"new": False})
    assert mailbox.poll_mailbox(object()) == {"enabled": True, "new_receipts": 0}
    fetched = [call[1] for call in imap.sessions[0].calls if call[0] == "fetch"]
    assert fetched == imap.uids[-100:]


def test_oversized_mail_is_rejected_before_any_store_access(imap):
    imap.messages[b"11"] = b"x" * 250001
    assert mailbox.poll_mailbox(object()) == {"enabled": True, "new_receipts": 0}
    assert ("fetch", b"11", "(BODY.PEEK[]<0.250001>)") in imap.sessions[0].calls


@pytest.mark.parametrize("folder", ["", "INBOX", "inbox", "All Mail", "[Gmail]/All Mail",
                                    'bad"folder', "bad\\folder", "bad\nfolder", "bad\rfolder"])
def test_general_or_unsafe_folders_fail_before_connection(imap, monkeypatch, folder):
    monkeypatch.setenv("GH_IMAP_FOLDER", folder)
    with pytest.raises(ValueError, match="isolated"):
        mailbox.poll_mailbox(object())
    assert imap.sessions == []


def test_mailbox_disabled_without_host_never_connects(imap, monkeypatch):
    monkeypatch.delenv("GH_IMAP_HOST")
    assert mailbox.poll_mailbox(object())["enabled"] is False
    assert imap.sessions == []


@pytest.mark.parametrize("stage", ["select", "search"])
def test_failed_folder_or_search_does_not_fetch_messages(imap, stage):
    setattr(imap, stage + "_status", "NO")
    with pytest.raises(ValueError):
        mailbox.poll_mailbox(object())
    assert not any(call[0] == "fetch" for call in imap.sessions[0].calls)
    assert imap.sessions[0].calls[-1] == ("closed",)


def test_one_failed_fetch_does_not_skip_later_uid(imap, monkeypatch):
    imap.uids = [b"11", b"12"]
    imap.fetch_status[b"11"] = "NO"
    seen = []
    def correlate(store, raw, key):
        seen.append(key)
        return {"new": True}
    monkeypatch.setattr(mailbox, "correlate", correlate)
    assert mailbox.poll_mailbox(object()) == {"enabled": True, "new_receipts": 1}
    assert len(seen) == 1 and seen[0].endswith("/12")


def test_two_older_submitted_matches_stay_ambiguous_beyond_dashboard_window(store):
    first = submitted(store, candidate(url="https://sponsor.example.test/draw-a", draw_id="DRAW-A"))
    second = submitted(store, candidate(url="https://sponsor.example.test/draw-b", draw_id="DRAW-B"))
    ids = {first["id"], second["id"]}
    noise = candidate().model_dump(mode="json")
    with store.connect() as db:
        db.execute("UPDATE gh_candidates SET updated_at=now()-interval '1 day' WHERE id=ANY(%s)",
                   (list(ids),))
        with db.cursor() as cursor:
            cursor.executemany("INSERT INTO gh_candidates(id,dedup_key,data) VALUES(%s,%s,%s)",
                               [(f"synthetic-ambiguous-noise-{n}", f"synthetic-ambiguous-key-{n}",
                                 Jsonb(noise | {"url": f"https://sponsor.example.test/noise/{n}"}))
                                for n in range(1000)])
    assert ids.isdisjoint({row["id"] for row in store.list_candidates()})
    assert {row["id"] for row in store.submitted_mail_targets("sponsor.example.test")} == ids
    before = {cid: store.get(cid) for cid in ids}
    assert mailbox.correlate(store, RAW, "synthetic-ambiguous/11")["matched"] is False
    assert store.receipts() == []
    for cid in ids:
        after = store.get(cid)
        assert (after["state"], after["version"]) == (before[cid]["state"], before[cid]["version"])


def test_mail_target_scope_and_correlation_do_not_read_private_profile(store, monkeypatch):
    entered = submitted(store, candidate(draw_id="ENTERED"))
    submitted(store, candidate(url="https://other.example.test/draw", sponsor_domain="other.example.test",
                               rules_url="https://other.example.test/rules", draw_id="OTHER"))
    reserved = prepare(store, candidate(url="https://sponsor.example.test/reserved", draw_id="RESERVED"))
    reserved = store.transition(reserved["id"], "awaiting-human", reserved["version"])
    store.transition(reserved["id"], "expired", reserved["version"])
    store.ingest(candidate(url="https://sponsor.example.test/not-entered", draw_id="NOT-ENTERED"))

    def private_profile_forbidden(*_):
        pytest.fail("Mailbox correlation must not decrypt private profile fields")

    monkeypatch.setattr(store, "_profile", private_profile_forbidden)
    targets = store.submitted_mail_targets("SPONSOR.EXAMPLE.TEST")
    assert {row["id"] for row in targets} == {entered["id"]}
    assert all(set(row) == {"id", "state", "candidate"} for row in targets)
    assert store.submitted_mail_targets("unrelated.example.test") == []
    assert mailbox.correlate(store, RAW, "synthetic-scoped/11") == {
        "matched": True, "new": True, "needs_human_review": True}
    assert store.receipts()[0]["verified"] is False
