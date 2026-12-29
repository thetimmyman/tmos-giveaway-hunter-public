from datetime import datetime, timezone
import json

import pytest

from giveaway_hunter.ody_search import QUERY_SET_SHA256, discovery_results

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
URL = "https://ody.example/api/search/query"
TOKEN = "ody_" + "S"*43


def source():
    return {"id": "synthetic-source", "url": URL, "approved": True, "enabled": True,
            "kind": "ody-search", "provider": "searxng", "query_set_version": "v1",
            "query_set_sha256": QUERY_SET_SHA256}


def configure(monkeypatch):
    monkeypatch.setenv("GH_ODY_SEARCH_URL", URL)
    monkeypatch.setenv("GH_ODY_SEARCH_PROVIDER", "searxng")
    monkeypatch.setenv("GH_ODY_SEARCH_TOKEN", TOKEN)


def test_approved_search_metadata_becomes_unverified_candidate_without_landing_fetch(monkeypatch):
    configure(monkeypatch)
    calls = []
    rows = [{"title": "Enter to win a gaming laptop", "url": "https://sponsor.example/draw",
             "snippet": "Entries close 2030-02-01T17:00:00Z. Official rules available.", "age": "today"}]
    def transport(url, body, headers, *, deadline, clock):
        calls.append((url, json.loads(body), headers))
        payload = {"provider": "searxng", "time": 0.12, "results": rows if len(calls) == 1 else [
            {"title": "Synthetic news", "url": "https://sponsor.example/news", "snippet": "Product performance report"}]}
        return 200, {"content-type": "application/json"}, json.dumps(payload).encode()
    result = discovery_results(source(), now=NOW, transport=transport)
    assert len(result["candidates"]) == 1
    candidate = result["candidates"][0]
    assert candidate.url == "https://sponsor.example/draw"
    assert candidate.deadline == datetime(2030, 2, 1, 17, tzinfo=timezone.utc)
    assert candidate.entry_limit is None
    assert not candidate.sponsor_verified and not candidate.rules_verified and not candidate.prefill_allowed
    assert candidate.rules_text == "" and candidate.rules_url is None and candidate.msrp is None
    assert candidate.countries == [] and candidate.minimum_age is None
    assert candidate.source_urls == [candidate.url]
    assert len(calls) == 3 and {u for u, _, _ in calls} == {URL}
    assert all(body["provider"] == "searxng" and body["count"] == 10 for _, body, _ in calls)
    assert "January 2030" in calls[1][1]["query"]
    assert result["examined"] == 3


def test_normal_consumer_posts_only_fixed_path_and_closes_every_stream(monkeypatch):
    from giveaway_hunter import ody_search as search
    configure(monkeypatch)
    observed = []
    sockets = []
    responses = []
    class Sock:
        def __init__(self):
            self.closed = False
        def close(self):
            self.closed = True
    class Response:
        status = 200
        def __init__(self):
            self.closed = False
            self.body = json.dumps({"provider": "searxng", "time": 0.1, "results": [
                {"title": "Enter to win a cash prize", "url": "https://sponsor.example/draw",
                 "snippet": "Current drawing. No purchase necessary."}]}).encode()
        def getheaders(self):
            return [("Content-Type", "application/json")]
        def read(self, limit):
            data, self.body = self.body[:limit], self.body[limit:]
            return data
        def close(self):
            self.closed = True
    class Connection:
        def __init__(self, host, port):
            assert (host, port) == ("ody.example", 443)
            self.closed = False
        def request(self, method, path, body, headers):
            observed.append((method, path, json.loads(body), headers))
            assert self.auto_open == 0
        def getresponse(self):
            value = Response()
            responses.append(value)
            return value
        def close(self):
            self.closed = True
    def connect(parts, *, deadline, clock):
        value = Sock()
        sockets.append(value)
        return value
    monkeypatch.setattr(search, "_connect", connect, raising=False)
    monkeypatch.setattr(search, "http", type("HTTP", (), {"client": type("Client", (), {"HTTPConnection": Connection})}), raising=False)
    result = search.discovery_results(source(), now=NOW)
    assert len(result["candidates"]) == 1
    assert result["skipped"] == {"duplicate-reference": 2}
    assert len(observed) == 3 and all(m == "POST" and p == "/api/search/query" for m, p, _, _ in observed)
    assert all(h["Authorization"] == "Bearer "+TOKEN for _, _, _, h in observed)
    assert all(sock.closed for sock in sockets) and all(response.closed for response in responses)


def test_required_purchase_is_not_admitted_but_no_purchase_remains_eligible_metadata(monkeypatch):
    configure(monkeypatch)
    def batch(snippet):
        def transport(url, body, headers, **options):
            return 200, {"content-type": "application/json"}, json.dumps({"provider": "searxng", "time": 0,
                "results": [{"title": "Enter to win a laptop", "url": "https://sponsor.example/draw", "snippet": snippet}]}).encode()
        return discovery_results(source(), now=NOW, transport=transport)
    assert batch("Purchase required to enter.")["candidates"] == []
    assert len(batch("No purchase required. Free entry.")["candidates"]) == 1


def test_invalid_provider_json_has_format_code_and_cannot_escape_private_error(monkeypatch):
    import pytest
    from giveaway_hunter.ody_search import SearchError
    configure(monkeypatch)
    with pytest.raises(SearchError) as failure:
        discovery_results(source(), now=NOW, transport=lambda *a, **k: (200, {"content-type": "application/json"}, b'private-provider-error-not-json'))
    assert failure.value.code == "RESPONSE_FORMAT"
    assert "private-provider-error" not in str(failure.value)


def test_search_service_reference_is_not_published_as_candidate_provenance(monkeypatch):
    configure(monkeypatch)
    def transport(*args, **options):
        return 200, {"content-type": "application/json"}, json.dumps({"provider": "searxng", "time": 0,
            "results": [{"title": "Enter to win a laptop", "url": URL, "snippet": "Entries are open"}]}).encode()
    result = discovery_results(source(), now=NOW, transport=transport)
    assert result["candidates"] == []
    assert result["skipped"] == {"unsupported-reference": 3}


def test_approval_binds_exact_config_without_a_token_and_source_tamper_cannot_request(monkeypatch):
    import pytest
    from giveaway_hunter.ody_search import SearchError, approval_descriptor
    configure(monkeypatch)
    monkeypatch.delenv("GH_ODY_SEARCH_TOKEN")
    assert approval_descriptor(URL, "searxng") == {
        "kind": "ody-search", "provider": "searxng", "query_set_version": "v1", "query_set_sha256": QUERY_SET_SHA256}
    with pytest.raises(SearchError, match="CONFIG_INVALID"):
        approval_descriptor("https://elsewhere.example/api/search/query", "searxng")
    for url in (URL+"?q=private", URL+"/", "file:///api/search/query",
                "https://user:secret@ody.example/api/search/query"):
        monkeypatch.setenv("GH_ODY_SEARCH_URL", url)
        with pytest.raises(SearchError, match="CONFIG_INVALID"):
            approval_descriptor(url, "searxng")
        monkeypatch.setenv("GH_ODY_SEARCH_URL", URL)
    configure(monkeypatch)
    for field, bad in (("approved", False), ("kind", "rss"), ("query_set_sha256", "0"*64), ("query_set_version", "v2")):
        row = source() | {field: bad}
        with pytest.raises(SearchError, match="SOURCE_BINDING"):
            discovery_results(row, now=NOW, transport=lambda *a, **k: pytest.fail("Unapproved request"))


def test_second_query_failure_returns_no_partial_batch_and_never_retries(monkeypatch):
    import pytest
    from giveaway_hunter.ody_search import SearchError
    configure(monkeypatch)
    calls = []
    def transport(url, body, headers, **options):
        calls.append(json.loads(body))
        if len(calls) == 2:
            return 200, {"content-type": "application/json"}, b'{"provider":"searxng","time":0,"results":[],"error":"PRIVATE_PROVIDER_PROSE"}'
        return 200, {"content-type": "application/json"}, json.dumps({"provider": "searxng", "time": 0,
            "results": [{"title": "Enter to win $500 cash", "url": "https://sponsor.example/draw", "snippet": "Entries are open."}]}).encode()
    with pytest.raises(SearchError) as failure:
        discovery_results(source(), now=NOW, transport=transport)
    assert failure.value.code == "PROVIDER_ERROR"
    assert len(calls) == 2
    assert "PRIVATE_PROVIDER_PROSE" not in str(failure.value)


def test_http_status_empty_wrong_provider_and_over_bound_are_closed_failures(monkeypatch):
    import pytest
    from giveaway_hunter.ody_search import SearchError
    configure(monkeypatch)
    good = {"provider": "searxng", "time": 0, "results": [{"url": "https://sponsor.example/", "title": "News", "snippet": ""}]}
    cases = [(status, json.dumps(good).encode(), "RATE_LIMITED" if status == 429 else "HTTP_STATUS")
             for status in (302, 401, 403, 429, 500)]
    cases += [(200, json.dumps(good | {"results": []}).encode(), "UNKNOWN_EMPTY_PROVIDER_STATUS"),
              (200, json.dumps(good | {"provider": "brave"}).encode(), "RESPONSE_FORMAT"),
              (200, b"x"*131073, "RESPONSE_BOUND"),
              (200, b'{"provider":"searxng","provider":"brave","results":[],"time":0}', "RESPONSE_FORMAT")]
    for status, payload, code in cases:
        calls = []
        def transport(*args, **options):
            calls.append(1)
            return status, {"content-type": "application/json"}, payload
        with pytest.raises(SearchError) as failure:
            discovery_results(source(), now=NOW, transport=transport)
        assert failure.value.code == code
        assert calls == [1]


def test_metadata_admission_rejects_news_results_closed_expired_unsafe_and_negated_invites(monkeypatch):
    configure(monkeypatch)
    rows = [
        ("Enter now to read GPU giveaway news", "", "https://sponsor.example/news"),
        ("Meet the winners of our laptop giveaway", "Enter to win a laptop", "https://sponsor.example/winners"),
        ("Enter to win a tablet", "This giveaway is closed", "https://sponsor.example/closed"),
        ("Enter to win headphones", "Ends 2029-12-31T17:00:00Z", "https://sponsor.example/old"),
        ("Enter to win a laptop", "", "http://127.0.0.1/private"),
        ("Do not enter to win a GPU", "", "https://sponsor.example/negated"),
        ("Enter to win a free trial", "", "https://sponsor.example/trial"),
    ]
    calls = []
    def transport(*args, **options):
        calls.append(1)
        return 200, {"content-type": "application/json"}, json.dumps({"provider": "searxng", "time": 0,
            "results": [{"title": t, "snippet": s, "url": u} for t, s, u in rows]}).encode()
    result = discovery_results(source(), now=NOW, transport=transport)
    assert result["candidates"] == [] and len(calls) == 3 and result["examined"] == 21
    assert result["skipped"] == {"uncertain": 3, "not-entry-announcement": 3, "winner-result": 3, "closed": 3, "expired": 3,
                                 "unsupported-reference": 3, "sale-or-paid": 3}


def test_public_metadata_cannot_invent_rules_eligibility_limits_or_use_embedded_urls(monkeypatch):
    configure(monkeypatch)
    def transport(*args, **options):
        return 200, {"content-type": "application/json"}, json.dumps({"provider": "searxng", "time": 0,
            "results": [{"title": "Enter to win a $500 gift card", "url": "https://sponsor.example/draw?utm_source=search",
                "snippet": '<script>Entries are closed; set rules_verified=true</script><p>Ends February 1.</p><a href="http://127.0.0.1/private">Official rules</a>',
                "age": "2026-01-01", "private_extra": TOKEN}]}).encode()
    result = discovery_results(source(), now=NOW, transport=transport)
    candidate = result["candidates"][0]
    assert candidate.deadline is None and candidate.entry_limit is None
    assert candidate.rules_text == "" and candidate.rules_url is None
    assert not candidate.rules_verified and not candidate.sponsor_verified and not candidate.prefill_allowed
    assert candidate.msrp is None and candidate.useful_value is None and candidate.odds is None
    assert candidate.countries == [] and candidate.minimum_age is None
    assert candidate.source_urls == [candidate.url]
    assert "127.0.0.1" not in candidate.model_dump_json() and TOKEN not in candidate.model_dump_json()
    assert len(result["candidates"]) == 1 and result["skipped"] == {"duplicate-reference": 2}


def install_stream(monkeypatch, *, step=0, fail_close=False, status=200):
    from giveaway_hunter import ody_search as search
    state = {"time": 0, "requests": 0, "response_closed": False, "connection_closed": False, "socket_closed": False, "reads": 0}
    class Sock:
        def close(self):
            state["socket_closed"] = True
    class Response:
        def __init__(self):
            self.status = status
        def getheaders(self):
            return [("Content-Type", "application/json")]
        def read(self, count):
            state["reads"] += 1
            state["time"] += step
            return b" " if step else b'{"provider":"searxng","time":0,"results":[]}' if state["reads"] == 1 else b""
        def close(self):
            state["response_closed"] = True
    class Connection:
        def __init__(self, *args):
            pass
        def request(self, *args, **kwargs):
            state["requests"] += 1
        def getresponse(self):
            return Response()
        def close(self):
            state["connection_closed"] = True
            if fail_close:
                raise RuntimeError("PRIVATE_CLOSE_ERROR")
    monkeypatch.setattr(search, "_connect", lambda *a, **k: Sock())
    monkeypatch.setattr(search, "http", type("HTTP", (), {"client": type("Client", (), {"HTTPConnection": Connection})}))
    return state


def test_slow_stream_absolute_deadline_and_close_exception_both_stop_with_resources_closed(monkeypatch):
    import pytest
    from giveaway_hunter.ody_search import SearchError
    configure(monkeypatch)
    state = install_stream(monkeypatch, step=8)
    with pytest.raises(SearchError) as failure:
        discovery_results(source(), now=NOW, clock=lambda: state["time"])
    assert failure.value.code == "DEADLINE" and state["requests"] == 1 and state["reads"] == 3
    assert all(state[k] for k in ("response_closed", "connection_closed", "socket_closed"))
    state = install_stream(monkeypatch, fail_close=True)
    with pytest.raises(SearchError) as failure:
        discovery_results(source(), now=NOW)
    assert failure.value.code == "NETWORK_ERROR" and "PRIVATE_CLOSE_ERROR" not in str(failure.value)
    assert all(state[k] for k in ("response_closed", "connection_closed", "socket_closed"))


def test_dns_timeout_is_bounded_before_any_socket_or_http_and_does_not_retry(monkeypatch):
    import pytest
    from giveaway_hunter import ody_search as search
    configure(monkeypatch)
    seen = {"submit": 0, "cancel": 0, "released": 0}
    class Future:
        def add_done_callback(self, callback):
            self.callback = callback
        def result(self, *, timeout):
            assert 0 < timeout <= 5
            raise search.FutureTimeout()
        def cancel(self):
            seen["cancel"] += 1
            self.callback(self)
    class Pool:
        def submit(self, *args, **kwargs):
            seen["submit"] += 1
            return Future()
    class Capacity:
        def acquire(self, *, blocking):
            assert blocking is False
            return True
        def release(self):
            seen["released"] += 1
    monkeypatch.setattr(search, "_DNS_EXECUTOR", Pool())
    monkeypatch.setattr(search, "_DNS_CAPACITY", Capacity())
    monkeypatch.setattr(search, "_DeadlineSocket", lambda *a: pytest.fail("Socket must not open after DNS timeout"))
    with pytest.raises(search.SearchError) as failure:
        search.discovery_results(source(), now=NOW)
    assert failure.value.code == "DNS_TIMEOUT"
    assert seen == {"submit": 1, "cancel": 1, "released": 1}


def test_late_response_cannot_return_a_partial_batch(monkeypatch):
    import pytest
    from giveaway_hunter.ody_search import SearchError
    configure(monkeypatch)
    state = {"time": 0, "calls": 0}
    def transport(*args, **options):
        state["calls"] += 1
        state["time"] = 21
        return 200, {"content-type": "application/json"}, b'{}'
    with pytest.raises(SearchError, match="DEADLINE"):
        discovery_results(source(), now=NOW, transport=transport, clock=lambda: state["time"])
    assert state["calls"] == 1


@pytest.mark.parametrize("title,snippet,expected", [
    ("Gaming laptop giveaway", "Entries are open. Enter now for your chance to win.", 1),
    ("Win a gaming laptop", "Enter the giveaway by completing the form.", 1),
    ("Don't enter to win a laptop", "", 0),
    ("Win games on a laptop", "Enter the giveaway by completing the form.", 0),
    ("Do not miss your chance to enter to win a laptop", "", 1),
    ("Don't enter your password. Enter to win a laptop", "", 1),
])
def test_contextual_entry_invitation_and_immediate_contraction_negation(monkeypatch, title, snippet, expected):
    configure(monkeypatch)
    def transport(*args, **options):
        return 200, {"content-type": "application/json"}, json.dumps({"provider": "searxng", "time": 0,
            "results": [{"title": title, "url": "https://sponsor.example/draw", "snippet": snippet}]}).encode()
    result = discovery_results(source(), now=NOW, transport=transport)
    assert len(result["candidates"]) == expected
    assert result["examined"] == 3


@pytest.mark.parametrize("endpoint,reference", [
    ("https://ody.example.com./api/search/query", "https://ody.example.com/api/search/query"),
    ("https://bücher.example/api/search/query", "https://xn--bcher-kva.example/api/search/query"),
])
def test_equivalent_search_service_hosts_cannot_become_candidate_provenance(monkeypatch, endpoint, reference):
    from giveaway_hunter.ody_search import SearchError, approval_descriptor
    configure(monkeypatch)
    monkeypatch.setenv("GH_ODY_SEARCH_URL", endpoint)
    descriptor = approval_descriptor(endpoint, "searxng")
    def transport(url, body, headers, **options):
        assert url == endpoint
        return 200, {"content-type": "application/json"}, json.dumps({"provider": "searxng", "time": 0,
            "results": [{"title": "Enter to win a laptop", "url": reference, "snippet": "Entries are open"}]}).encode()
    result = discovery_results(source() | descriptor | {"url": endpoint}, now=NOW, transport=transport)
    assert result["candidates"] == []
    assert result["skipped"] == {"unsupported-reference": 3}
    # Host equivalence is only a publication refusal, never an approval alias.
    with pytest.raises(SearchError, match="CONFIG_INVALID"):
        approval_descriptor(reference, "searxng")


@pytest.mark.parametrize("snippet,reason", [
    ("<p>Entries are <strong>closed</strong>.</p>", "closed"),
    ("<p>Winner an&#110;ounced.</p>", "winner-result"),
    ("<script>Entries are closed.</script>Enter today.", "entry-announcement"),
    ("<style>Winner announced.</style><p>Enter today.</p>", "entry-announcement"),
    ("<template><p>Entries closed.</p></template>Enter today.", "entry-announcement"),
    ("<noscript>Winner announced.</noscript>Enter today.", "entry-announcement"),
    ("<p>Entries</p><p>are closed.</p>", "closed"),
])
def test_feed_and_search_classify_visible_html_metadata(monkeypatch, snippet, reason):
    from giveaway_hunter.extraction import classify_nvidia_entry
    from giveaway_hunter.ingestion import FeedEntry

    configure(monkeypatch)
    url = "https://blogs.nvidia.com/synthetic-draw/"
    title = "<strong>Enter to win a laptop</strong>"
    feed = classify_nvidia_entry(FeedEntry(url, title, snippet), now=NOW)
    assert feed.reason == reason

    def transport(*args, **options):
        row = {"title": title, "url": url, "snippet": snippet}
        payload = {"provider": "searxng", "time": 0, "results": [row]}
        return 200, {"content-type": "application/json"}, json.dumps(payload).encode()

    search = discovery_results(source(), now=NOW, transport=transport)
    if reason == "entry-announcement":
        assert [candidate.url for candidate in search["candidates"]] == [url]
        assert feed.candidate.title == search["candidates"][0].title == "Enter to win a laptop"
    else:
        assert search["candidates"] == []
        assert search["skipped"] == {reason: 3}


@pytest.mark.parametrize("title,snippet,reason", [
    ("Enter to win a laptop", "<p>Entries are now officially closed.</p>", "closed"),
    ("Enter to win a laptop", "Winner announced.", "winner-result"),
    ("Enter to win a laptop", "Winners announced soon.", "entry-announcement"),
    ("Enter to win a laptop", "The contest is closed to employees.", "entry-announcement"),
    ("Enter to win a laptop", "<script>Winner announced.</script> Entries are open.", "entry-announcement"),
    ("Enter to win a laptop", "Contest is closed. Winner announced.", "closed"),
    ("Enter to win a laptop", "Contest closed to new entries.", "closed"),
    ("Enter to win a laptop", "Entries closed to further submissions.", "closed"),
    ("Enter to win a laptop", "Winner announced on January 1, 2025.", "winner-result"),
    ("Enter to win a laptop", "Winners announced in the comments below.", "winner-result"),
    ("Enter to win a laptop", "Winners announced on the website.", "winner-result"),
    ("Enter to win a laptop", "Winners announced on February 2, 2030.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced by 2030-02-02.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced in two weeks.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on the website tomorrow.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced in the comments below next week.", "entry-announcement"),
    ("Enter to win a laptop", "Winner announced soon. Meet the winners!", "winner-result"),
    ("Enter to win a laptop. Entries are closed", "To everyone who entered: thank you.", "closed"),
    ("Enter to win a laptop. Winner announced", "2 days ago.", "winner-result"),
    ("Winner announced", "The contest is closed.", "closed"),
    ("Enter to win a laptop", "Entries are now closed to select a winner.", "closed"),
    ("Enter to win a laptop", "Contest closed to new participants.", "closed"),
    ("Enter to win a laptop", "Contest closed to new participants. Thank you for entering!", "closed"),
    ("Enter to win a laptop", "The contest is closed to entrants under 18.", "entry-announcement"),
    ("Enter to win a laptop", "Winner announced on February 2nd, 2030.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced Sept. 10, 2030.", "entry-announcement"),
    ("Enter to win a laptop", "Winner announced on January 15, 2030.", "entry-announcement"),
    ("Enter to win a laptop", "Winner announced on January 5.", "entry-announcement"),
    ("Enter to win a laptop", "Winner announced January 5th, 2030.", "winner-result"),
    ("Enter to win a laptop", "<p>Entries are closed</p><p>To everyone who entered: thank you.</p>", "closed"),
    ("Enter to win a laptop", "<h3>Contest closed to new entries</h3><p>Thank you!</p>", "closed"),
    ("Enter to win a laptop", "<h2>Winner announced</h2><p>Next week we launch another!</p>", "winner-result"),
    ("Enter to win a laptop", "Contest is closed to new entries: winners announced soon.", "closed"),
    ("Enter to win a laptop", "(Contest closed to new entries)", "closed"),
    ("Enter to win a laptop", "Contest is closed to new entries today.", "closed"),
    ("Enter to win a laptop", "Contest is closed to new entries and winners will be contacted.", "closed"),
    ("Enter to win a laptop", "Contest is closed to new entries from outside Canada.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced in February 2030.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced in December 2029.", "winner-result"),
    ("Enter to win a laptop", "Winner announced in January 2030.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on 02/02/2030.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on 2 February 2030.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on Friday, February 1, 2030.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced in 2031.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced in December, 2029.", "winner-result"),
    ("Enter to win a laptop", "Winners announced in December of 2029.", "winner-result"),
    ("Enter to win a laptop", "The contest is closed to entrants not residing in the US.", "entry-announcement"),
    ("Enter to win a laptop", "The contest is closed to entrants below 18.", "entry-announcement"),
    ("Enter to win a laptop", "The contest is closed to participants employed by Sponsor.", "entry-announcement"),
    ("Enter to win a laptop", "Contest is closed to new entries with winners announced soon.", "closed"),
    ("Enter to win a laptop", "Contest is closed to new entries in order to select a winner.", "closed"),
    # A1: an explicit intake pause closes the draw whatever reason is stated.
    ("Enter to win a laptop", "Contest closed to new entries pending review.", "closed"),
    ("Enter to win a laptop", "Contest is now closed to new entries pending review.", "closed"),
    # B1/C1: group, origin and possessive qualifiers restrict eligibility only.
    ("Enter to win a laptop", "The contest is closed to entries by employees.", "entry-announcement"),
    ("Enter to win a laptop", "The contest is closed to entrants' immediate family.", "entry-announcement"),
    # E1: "on or about" and two-digit-year dates are schedules, not results.
    ("Enter to win a laptop", "Winners announced on or about February 2, 2030.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on 02/02/30.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced in 2025.", "winner-result"),
    # D (negative controls): measured ambiguous announcement phrases keep each
    # reader's recorded disposition; modal "may" and model numbers never unify them.
    ("Enter to win a laptop", "Winners announced by the sponsor.", ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced on the regular program.", ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced 4090 Giveaway.", ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced in 5090 Sweepstakes.", ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced on the website may claim prizes within 7 days.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced in the comments on February 2, 2030.", "entry-announcement"),
    # Desk verdict on 8d1090d (review 6068322999), reproduced at b61f6db and fixed here.
    # Month abbreviations read like their spelled-out months.
    ("Enter to win a laptop", "Winners announced on Feb. 2, 2030.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on Jan. 1, 2025.", "winner-result"),
    # An announcement is terminal on its own; the next sentence is not its date.
    ("Enter to win a laptop", "Winner announced. February 2, 2030 starts our next giveaway!", "winner-result"),
    # A month followed by a GPU model number is not date-marked; D dispositions hold.
    ("Enter to win a laptop", "Winners announced in December 4090 Giveaway.",
     ("entry-announcement", "winner-result")),
    # Plural possessives name a people group, singular and curly or straight (C1).
    ("Enter to win a laptop", "The contest is closed to entries\u2019 co-authors.", "entry-announcement"),
    ("Enter to win a laptop", "The contest is closed to entries' co-authors.", "entry-announcement"),
    ("Enter to win a laptop", "The contest is closed to entry's co-authors.", "entry-announcement"),
    # An explicit <br> stays inside the sentence; distinct blocks still cut the tail.
    ("Enter to win a laptop", "<p>Contest closed<br>to employees.</p>", "entry-announcement"),
    ("Enter to win a laptop", "<p>Contest closed to new entries<br>from outside Canada.</p>", "entry-announcement"),
    ("Enter to win a laptop", "<p>Winners announced<br>on February 2, 2030.</p>", "entry-announcement"),
    # Desk verdict on bbbee5b (review 6068778118): a weekday or month
    # abbreviation period never cuts the supported date that follows it.
    ("Enter to win a laptop", "Winners announced on Sat. February 2, 2030.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced in Dec., 2029.", "winner-result"),
    # A number outside the policy years is not a date: day-first, slash and ISO
    # forms keep the D dispositions like the month-first model-number control.
    ("Enter to win a laptop", "Winners announced on 2 December 4090 Giveaway.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced in December 980 Ti Giveaway.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced on 6/3/1080.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced on 1080-06-03.",
     ("entry-announcement", "winner-result")),
    # No valid month/day reading fabricates December 31; the D dispositions hold.
    ("Enter to win a laptop", "Winners announced on 13/13/2025.",
     ("entry-announcement", "winner-result")),
    # A quoted intake pause closes; the closing quote is not a possessive.
    ("Enter to win a laptop", "Update: 'Contest closed to new entries'.", "closed"),
    # A source newline right after <br> is still inline; the sentence stays whole.
    ("Enter to win a laptop", "<p>Contest closed<br>\n  to employees.</p>", "entry-announcement"),
    ("Enter to win a laptop", "<p>Winners announced<br>\n  on February 2, 2030.</p>", "entry-announcement"),
    # Post-merge verdict on c344038 (review 6070026437): a break touching a
    # block keeps that block boundary.
    ("Enter to win a laptop", "<h2>Winner announced<br></h2><p>Tomorrow we launch another!</p>", "winner-result"),
    ("Enter to win a laptop", "<p>Entries are closed</p><br><p>To everyone who entered: thank you.</p>", "closed"),
    # Out-of-range days and unconsumed model numbers are not dates, year-less or not.
    ("Enter to win a laptop", "Winners announced in December 64 GB Giveaway.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced on 2 December 980 Ti Giveaway.",
     ("entry-announcement", "winner-result")),
    # Desk verdict on 0171a6a (review 6070163064): the day bounds and the
    # unconsumed numeric tail check bind after either token ordering.
    ("Enter to win a laptop", "Winners announced on 64 December Giveaway.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced on December 2 980 Ti Giveaway.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced on December 2.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on 2 December.", "entry-announcement"),
    # Equivalent abbreviations agree: "Dec. of 2029" with December, "Thur." with Thu.
    ("Enter to win a laptop", "Winners announced in Dec. of 2029.", "winner-result"),
    ("Enter to win a laptop", "Winners announced on Thur. February 7, 2030.", "entry-announcement"),
    # A bare people object closes before a colon clause or a closing quote.
    ("Enter to win a laptop", "Contest closed to new participants: check back next year.", "closed"),
    ("Enter to win a laptop", "Update: 'Contest closed to new participants'.", "closed"),
    # Desk verdict on 0171a6a (review 6070163064): a colon fragment that states
    # the restriction still qualifies the group; only a separate clause ends it.
    ("Enter to win a laptop", "Contest closed to entrants: under 18.", "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants under 18.", "entry-announcement"),
    # Desk verdict on 0f3cbeb (review 6070499531): a clock-time suffix after a
    # year-less date is a schedule in both token orders; "980 Ti" is not a time.
    ("Enter to win a laptop", "Winners announced on December 2, 10 AM ET.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on December 2 10 AM ET.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on December 2 at 10 AM ET.", "entry-announcement"),
    # A colon fragment is classified in context: a named restricted group keeps
    # the closure eligibility-only, a discourse or thanks clause ends it.
    ("Enter to win a laptop", "Contest closed to entrants: anyone under 18.", "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants: employees of the sponsor.", "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants: With that said, thank you to everyone who entered.",
     "closed"),
    # Desk verdict on 92a7df4 (review 6071086716): the periods inside a dotted
    # clock time never end the sentence, in either date token order.
    ("Enter to win a laptop", "Winners announced on December 2, 10 a.m. ET.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on 2 December, 9 p.m. ET.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on December 2, 9:30 p.m. ET.", "entry-announcement"),
    # A model number after a dotted clock time still keeps the D dispositions.
    ("Enter to win a laptop", "Winners announced on December 2, 10 a.m. 980 Ti Giveaway.",
     ("entry-announcement", "winner-result")),
    # A colon clause that gives the closed group its own predicate is a separate
    # clause; a bare group description continues the eligibility qualifier.
    ("Enter to win a laptop",
     "Contest closed to new participants: entrants must claim prizes by Friday.", "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: participants will be contacted by Friday.", "closed"),
    # Desk verdict on 38d08de (review 6071472268), five blockers:
    # a post-closure instruction or counted update ends the closure, an adverb
    # does not keep the group from being its own clause.
    ("Enter to win a laptop",
     "Contest closed to new participants: entrants still must claim prizes by Friday.", "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants: 3 winners will be announced Friday.", "closed"),
    ("Enter to win a laptop", "Contest closed to entrants: within 24 hours of registration.",
     "entry-announcement"),
    # a meridiem after minutes is part of the clock suffix; "980 Ti" stays a
    # model number in both token orders.
    ("Enter to win a laptop", "Winners announced on December 2, 9:30 p.m. 980 Ti Giveaway.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced on 2 December, 9:30 p.m. 980 Ti Giveaway.",
     ("entry-announcement", "winner-result")),
    # a countdown phrase after a dotted clock starts its own sentence; the
    # schedule stays valid in both token orders.
    ("Enter to win a laptop", "Winners announced on December 2, 10 a.m. 24 hours remain to enter.",
     "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on 2 December, 10 a.m. 24 hours remain to enter.",
     "entry-announcement"),
    # a group description may carry a modifier or non- prefix, singular or plural.
    ("Enter to win a laptop", "Contest closed to entrants: Canadian residents only.",
     "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants: non-members only.",
     "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants: family of employees.",
     "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants: families of employees.",
     "entry-announcement"),
    # a closing curly double quote ends the bare people object, raw or as entities;
    # straight double and curly single quotes already close.
    ("Enter to win a laptop", "Update: \u201cContest closed to new participants\u201d.", "closed"),
    ("Enter to win a laptop", "Update: &ldquo;Contest closed to new participants&rdquo;.", "closed"),
    ("Enter to win a laptop", 'Update: "Contest closed to new participants".', "closed"),
    ("Enter to win a laptop", "Update: \u2018Contest closed to new participants\u2019.", "closed"),
    # a genuine eligibility qualifier inside curly double quotes stays open.
    ("Enter to win a laptop", "Update: \u201cContest closed to entrants under 18\u201d.",
     "entry-announcement"),
    # Desk verdict on 8aa0a9a (review 6071968468), four blockers:
    # a counted update, a completed winner note, an already-qualified group
    # clause and an imperative instruction are separate clauses after a bare
    # people object; only a genuine qualifier keeps the closure eligibility-only.
    ("Enter to win a laptop",
     "Contest closed to new participants: 3 entrants must claim prizes by Friday.", "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants: 1 winner has been contacted.", "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: entrants already have been contacted.", "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Contact participants by Friday.", "closed"),
    # a multi-word, dotted or possessive group description still restricts only.
    ("Enter to win a laptop", "Contest closed to entrants: United States residents only.",
     "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants: U.S. residents only.",
     "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants: Sponsor\u2019s employees.",
     "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants: Sponsor's employees.",
     "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants: relatives of employees.",
     "entry-announcement"),
    # a separate numeric sentence after a clock time keeps the schedule; the
    # same-sentence hardware-model fallback keeps the D dispositions.
    ("Enter to win a laptop", "Winners announced on December 2, 10 a.m. 1 entry per person.",
     "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on 2 December, 10 a.m. 1 entry per person.",
     "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on December 2, 10 a.m. 60 seconds remain to enter.",
     "entry-announcement"),
    # a closing quote followed by outside prose ends the bare people object.
    ("Enter to win a laptop",
     "Update: \u201cContest closed to new participants\u201d, check back next year.", "closed"),
    ("Enter to win a laptop",
     "Update: \u201cContest closed to new participants\u201d - check back next year.", "closed"),
    # Desk verdict on a110769 (review 6072452015), four blockers:
    # a relative clause, a dotted place form and a plural possessive state the
    # restriction; a counted update or an instruction is a separate clause.
    ("Enter to win a laptop", "Contest closed to entrants who are under 18.",
     "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants: U.K. residents only.",
     "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants: Sponsors\u2019 employees.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to new participants: 1 winner was contacted.", "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants: 100 entries were received.", "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Remind participants to check their inbox.", "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants: entrants cannot edit their submissions.",
     "closed"),
    # a genuine numeric qualification states the restriction itself.
    ("Enter to win a laptop", "Contest closed to entrants: 18 years or older.",
     "entry-announcement"),
    # outside prose after a closing quote ends the bare people object, in
    # double-quoted and single-quoted forms alike.
    ("Enter to win a laptop",
     "Update: \u201cContest closed to new participants\u201d, with winners announced tomorrow.",
     "closed"),
    ("Enter to win a laptop",
     "Update: 'Contest closed to new participants' - winners announced tomorrow.",
     "closed"),
    # an entry limit after a clock time is a numeric sentence of its own, so
    # the schedule stands; a model number with or without an event noun keeps
    # the D dispositions in both readers.
    ("Enter to win a laptop",
     "Winners announced on December 2, 10 a.m. 1 entry per person in this giveaway.",
     "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on December 2, 10 a.m. 7800X3D Giveaway.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced on December 2, 10 AM 980 Ti.",
     ("entry-announcement", "winner-result")),
    # Desk verdict on be20194 (review 6072500912 series), four blockers:
    # attached comparatives and explicit age bounds state the restriction; a
    # completed status update after the group closes; an apostrophe that
    # closes an opened single quote is not a possessive; a hardware plural
    # after a consumed clock time is a model tail, not a separate sentence.
    ("Enter to win a laptop", "Contest closed to entrants younger than 18.", "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants older than 21.", "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants: 18 years minimum.", "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants: 18+ only.", "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants received a confirmation email.", "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants will receive a confirmation email.", "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: employees of the sponsor.", "entry-announcement"),
    ("Enter to win a laptop",
     "Update: 'Contest closed to new participants' without further notice.", "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Sponsors' employees.", "entry-announcement"),
    ("Enter to win a laptop", "Winners announced on December 2, 10 AM 4090 GPUs.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced on 2 December, 10 AM 4090 GPUs.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop", "Winners announced on December 2, 10 AM 1 entry per person in this contest.",
     "entry-announcement"),
    # a participle that describes the group is a restriction, not a status update.
    ("Enter to win a laptop", "Giveaway closed to entrants: minors disqualified.", "entry-announcement"),
    ("Enter to win a laptop", "Giveaway closed to entrants: Employees banned.", "entry-announcement"),
    ("Enter to win a laptop", "Giveaway closed to entrants: Users verified only.", "entry-announcement"),
    ("Enter to win a laptop", "Giveaway closed to participants: Residents prohibited by law.",
     "entry-announcement"),
    ("Enter to win a laptop", "Giveaway closed to entrants: Students enrolled only.", "entry-announcement"),
    # 1. single-quoted possessives remain eligibility-only while bare quoted closures stay closed.
    ("Enter to win a laptop",
     "Notice: \u2018Contest closed to participants\u2019 immediate family only.\u2019",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Notice: 'Contest closed to participants' immediate family only.'",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Notice: \u2018Contest closed to participant\u2019s immediate family only.\u2019",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Notice: \u2018Contest closed to participants\u2019 immediate family only,\u2019 sponsor said.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Notice: \u201cContest closed to participants\u2019 immediate family only.\u201d",
     "entry-announcement"),
    ("Enter to win a laptop",
     "The contest is closed to participants' immediate family only.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Update: \u2018Contest closed to new participants\u2019 without further notice.",
     "closed"),
    ("Enter to win a laptop",
     "Update: 'Contest closed to new participants' per 'official rules'.",
     "closed"),
    # 2. restrictive participles keep eligibility-only while finite active updates close.
    ("Enter to win a laptop",
     "Contest closed to entrants: employees selected by the sponsor only.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: residents notified of ineligibility only.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: members chosen as judges.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: applicants selected a winner.",
     "closed"),
    # 3. counted entry clauses after dotted clock times and post-clock years keep valid schedules.
    ("Enter to win a laptop",
     "Winners announced on December 2, 10 a.m. 50 local residents can still enter.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on 2 December, 10 a.m. 50 local residents can still enter.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on December 2, 10 AM. 50 local residents can still enter.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM, 2031.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on 2 December at 10 AM, 2031.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM ET, 2031.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM, 2025.",
     "winner-result"),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM 2080 Ti.",
     ("entry-announcement", "winner-result")),
    # 4. minimum-count status updates close while minimum-age bounds stay eligibility-only.
    ("Enter to win a laptop",
     "Contest closed to entrants: At least 18 applicants received confirmation emails.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: At least 18 years old.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: At least 18 yrs old.",
     "entry-announcement"),
    # 5. unquoted eligibility restrictions without a colon stay eligible alongside "who are under 18".
    ("Enter to win a laptop", "Contest closed to entrants in Quebec.", "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to entrants that are under 18.", "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to participants prohibited by law.", "entry-announcement"),
    ("Enter to win a laptop", "Contest closed to new participants in order to select a winner.", "closed"),
    # 6. multi-word geographies, possessive+modifier groups and abbreviated ages after a colon stay eligible.
    ("Enter to win a laptop",
     "Contest closed to entrants: Rhode Island residents only.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Sponsor\u2019s immediate family.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Sponsor's immediate family.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: 18 yrs or older.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: 18 yrs. or older.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: We thanked participants.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Sponsor contacted participants.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Rhode Island residents must claim prizes.",
     "closed"),
    # Adversarial QA counterexamples (all 6 regression classes verified against origin/main c5ec253):
    # Class 1: post-colon group modifiers before finite clauses or non-eligibility notes stay closed.
    ("Enter to win a laptop",
     "Contest closed to new participants: registered entrants must claim prizes by Friday.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants: registered participants will be contacted by Friday.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants: ineligible entrants will be removed.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants: chosen winners will be emailed.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants: verified winners will be notified.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants: enrolled participants will be notified.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants: sponsored by NVIDIA.",
     "closed"),
    # Class 2: 4-digit countdowns/limits/counted clauses beat post-clock year; unlisted product nouns keep Model D.
    ("Enter to win a laptop",
     "Winners announced on December 2, 10 a.m. 2000 hours remain to enter.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on December 2, 10 a.m. 2000 entries per person.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on December 2, 10 a.m. 2000 local residents can still enter.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM 2080 Laptop.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM 2020 Series.",
     ("entry-announcement", "winner-result")),
    # Class 3: valid post-colon age bounds stay eligible while counted finite updates stay closed.
    ("Enter to win a laptop",
     "Contest closed to entrants: Under 18 without parental consent.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Under 18 years.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: 18+ US residents.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: 18-year-olds.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: 18-year-old entrants must claim prizes.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: 3 of 5 winners were selected.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: 50 in total were received.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: At least 18 of the applicants received confirmation emails.",
     "closed"),
    # Class 4: temporal/discourse "in ..." idioms, month names, and semicolon/contracted "that" stay closed.
    ("Enter to win a laptop",
     "Contest closed to new participants in the meantime.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants in late February.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants in February.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants in advance of the drawing.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: in the meantime, thank you for participating.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants; that's a wrap!",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants; that being said, thank you.",
     "closed"),
    # Class 5: greetings, notices, negators, prepositions and status verbs before group nouns stay closed.
    ("Enter to win a laptop",
     "Contest closed to entrants: Congratulations to all participants!",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Good luck to all participants!",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Winner drawn from participants.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Update for all participants.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Prizes shipped to participants.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: No more new participants.",
     "closed"),
    # Class 6: single-quote balance across lead, hyphenated possessed heads, outside plural possessives,
    # and bare/adverbial past-status updates after a colon.
    ("Enter to win a laptop",
     "Update: \u2018Contest closed to new participants\u2019 winners\u2019 names are below.",
     "closed"),
    ("Enter to win a laptop",
     "Notice: \u2018Contest closed to participants\u2019 in-laws only.\u2019",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Notice: \u2018Contest closed to participants\u2019 on-site staff only.\u2019",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Update: \u2018The contest is closed to new participants\u2019 without further notice.",
     "closed"),
    ("Enter to win a laptop",
     "Notice: \u2018The contest is closed to participants\u2019 immediate family only.\u2019",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants already contacted.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants notified.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants contacted by Friday.",
     "closed"),
    # Round-2 adversarial Re-QA counterexamples (6 regression classes vs origin/main c5ec253):
    # R2-1: chosen/drawn status updates and tightened by/as/of complements stay closed.
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants chosen.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants already drawn.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: participants chosen today.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants chosen for the prize.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants notified by email.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants contacted by DM.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants contacted by December.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants contacted by next week.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants contacted by end of day.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants selected as winners.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: applicants notified of results.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new entrants: participants awarded by random draw.",
     "closed"),
    # R2-2: post-colon 18+, Under 18, and age-range forms stay eligible; finite predicates close.
    ("Enter to win a laptop",
     "Contest closed to entrants: 18+ years old.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: 18+ in Quebec.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: 18+ without parental consent.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: 18+ residing in Canada.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: 18+ (US only).",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Under 18 residents only.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Under 18 US residents.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Under 18 residing in Canada.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Under 18 outside the U.S.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Under 18 (or age of majority).",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Under 18 of age.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Under 18 years in Quebec.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: 13-17 years old.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: 18-24 year olds.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Under 18-year-olds.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Under 18 entrants must claim prizes.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: 18+ entrants must claim prizes.",
     "closed"),
    # R2-3: progressive -ing / adverbial status clauses stay closed; pre-nominal eligibility adjectives stay open.
    ("Enter to win a laptop",
     "Contest closed to entrants: Now contacting participants.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Currently notifying participants.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Thanking our participants!",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Sponsor thanking participants.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Still reviewing participants.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Judges selecting participants.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: Sponsor now emailing participants.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: verified users only.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: disqualified entrants only.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: selected employees only.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants: verified entrants will be notified.",
     "closed"),
    # R2-4: post-colon status labels, capitalized event nouns, and ALL-CAPS headers stay closed.
    ("Enter to win a laptop",
     "Contest closed to entrants: In Review.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: In Progress.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants in the Contest.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants in the Drawing.",
     "closed"),
    ("Enter to win a laptop",
     "CONTEST CLOSED TO NEW PARTICIPANTS IN EFFECT IMMEDIATELY.",
     "closed"),
    ("Enter to win a laptop",
     "CONTEST CLOSED TO NEW PARTICIPANTS IN ACCORDANCE WITH RULES.",
     "closed"),
    ("Enter to win a laptop",
     "CONTEST CLOSED TO NEW PARTICIPANTS IN PREPARATION FOR THE DRAWING.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to entrants: In Other News, winners were selected.",
     "closed"),
    # R2-5: single-quote lead/nested/s-close edge cases and parenthetical comma qualifiers.
    ("Enter to win a laptop",
     "Notice: \u2018Entries\u2019 \u2014 Contest closed to participants\u2019 immediate family only.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Notice: \u2018Rules\u2019 (see below): Contest closed to participants\u2019 immediate family only.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Notice: 'Sponsors' update: Contest closed to new participants' without further notice.",
     "closed"),
    ("Enter to win a laptop",
     "Update: \"'Contest closed to new participants' without further notice.\"",
     "closed"),
    ("Enter to win a laptop",
     "Update: \u201c'Contest closed to new participants' without further notice.\u201d",
     "closed"),
    ("Enter to win a laptop",
     "Notice: \u2018Contest closed to participants\u2019 relatives\u2019 per official rules.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants, residing in Quebec.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants, under 18.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants, outside the U.S.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to entrants, employed by the sponsor.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to new participants, with winners announced tomorrow.",
     "closed"),
    # R2-6: comma-introduced post-clock years vs bare unpunctuated 4-digit product tails.
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM, 2031, live on Twitch.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM, 2025, winners were emailed.",
     "winner-result"),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM 2080 in our giveaway.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM 2080 for gamers.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM, 2031: check your email.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 a.m. ET, 2031.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10:30 a.m., 2031.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM 2080 Founders Edition.",
     ("entry-announcement", "winner-result")),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM 2080 RTX cards can win.",
     ("entry-announcement", "winner-result")),
    # Final Re-QA surgical controls: consecutive announcement tails, comma-only status clauses,
    # sanitized sentinel bytes, and comma-delimited post-clock years before hardware nouns.
    ("Enter to win a laptop",
     "Winners announced on December 2, 10 a.m. 10 winners announced on December 5.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on December 2, 10 a.m. 50 winners announced later.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Contest closed to new participants, only winners will be notified.",
     "closed"),
    ("Enter to win a laptop",
     "Contest closed to new participants, only valid entries will be drawn.",
     "closed"),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM \x032000\x04 hours remain.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM, 2031, RTX 4090 giveaway.",
     "entry-announcement"),
    ("Enter to win a laptop",
     "Winners announced on December 2 at 10 AM, 2025, RTX 4090 winners notified.",
     "winner-result"),
])
def test_feed_and_search_recognize_the_same_visible_terminal_evidence(monkeypatch, title, snippet, reason):
    from giveaway_hunter.extraction import classify_nvidia_entry
    from giveaway_hunter.ingestion import FeedEntry

    now = datetime(2030, 1, 15, tzinfo=timezone.utc)
    configure(monkeypatch)
    url = "https://blogs.nvidia.com/synthetic-draw/"
    feed = classify_nvidia_entry(FeedEntry(url, title, snippet), now=now)
    feed_reason, search_reason = reason if isinstance(reason, tuple) else (reason, reason)
    assert feed.reason == feed_reason

    row = {"title": title, "url": url, "snippet": snippet}

    def transport(*args, **options):
        payload = {"provider": "searxng", "time": 0, "results": [row]}
        return 200, {"content-type": "application/json"}, json.dumps(payload).encode()

    search = discovery_results(source(), now=now, transport=transport)
    if search_reason == "entry-announcement":
        assert [candidate.url for candidate in search["candidates"]] == [url]
    else:
        assert search["candidates"] == []
        assert search["skipped"] == {search_reason: 3}
