import socket
from datetime import UTC, datetime

import httpx
import pytest

from giveaway_hunter import ingestion
from giveaway_hunter.ingestion import FetchError, PublicFetcher, RobotsDenied, UnsafeURL, parse_feed


def response(*args, **kwargs):
    built = httpx.Response(*args, **kwargs)
    return httpx.Response(built.status_code, headers=built.headers, stream=httpx.ByteStream(built.content))


def public_dns(host, port, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", port))]


def fetcher(handler, **kwargs):
    return PublicFetcher(
        resolver=public_dns,
        transport_factory=lambda: httpx.MockTransport(handler),
        minimum_interval=0,
        **kwargs,
    )


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "http://localhost/",
        "http://printer/",
        "http://127.0.0.1/",
        "http://169.254.169.254/",
        "http://10.0.0.1/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[64:ff9b::7f00:1]/",
        "http://168.63.129.16/",
        "http://host.internal/",
        "http://foo.local/",
        "http://user:password@example.com/",
        "http://example.com:5432/",
        "http://example.com\\@127.0.0.1/",
        "http://example.com/%0d%0aX:x\n",
    ],
)
def test_unsafe_target_never_uses_network(url):
    calls = []
    client = fetcher(lambda request: calls.append(request))
    with pytest.raises(UnsafeURL):
        client.fetch_page(url)
    assert not calls


def test_dns_private_and_mixed_answers_are_rejected():
    def mixed(host, port, **kwargs):
        return public_dns(host, port) + [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fd00::1", port))]

    client = PublicFetcher(resolver=mixed, minimum_interval=0)
    with pytest.raises(UnsafeURL):
        client.fetch_page("https://example.com/")


@pytest.mark.parametrize("host", ["gleam.io", "www.gleam.io", "www.rafflecopter.com", "sweepwidget.com"])
def test_manual_only_platforms_are_never_fetched(host):
    calls = []
    client = fetcher(lambda request: calls.append(request))
    with pytest.raises(FetchError, match="Manual-only source"):
        client.fetch_page(f"https://{host}/campaign")
    assert not calls


def test_dns_rebinding_cannot_change_the_connection_target():
    answers = 0
    calls = []

    def rebind(host, port, **kwargs):
        nonlocal answers
        answers += 1
        return (
            public_dns(host, port)
            if answers == 1
            else [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
        )

    client = PublicFetcher(
        resolver=rebind, transport_factory=lambda: httpx.MockTransport(lambda request: calls.append(request))
    )
    with pytest.raises(UnsafeURL):
        client.fetch_page("https://example.com/")
    assert not calls


def test_expired_cache_uses_conditional_request():
    now = [0.0]
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/robots.txt":
            return response(404)
        if request.headers.get("if-none-match") == '"v1"':
            return response(304)
        return response(200, text="prize", headers={"Content-Type": "text/plain", "ETag": '"v1"'})

    client = fetcher(handler, cache_seconds=5, clock=lambda: now[0])
    original = client.fetch_page("https://example.com/prize")
    now[0] = 10
    assert client.fetch_page("https://example.com/prize") == original
    assert len(calls) == 3


def test_expired_redirected_cache_cannot_return_other_origin_on_304():
    now = [0.0]
    calls = []

    def handler(request):
        calls.append((request.headers["host"], request.url.path))
        if request.url.path == "/robots.txt":
            return response(404)
        if request.headers["host"] == "example.com":
            if now[0]:
                assert "if-none-match" not in request.headers
                return response(304)
            return response(302, headers={"Location": "https://third-party.com/prize"})
        return response(200, text="Other origin", headers={"Content-Type": "text/plain", "ETag": '"v1"'})

    client = fetcher(handler, cache_seconds=5, clock=lambda: now[0])
    assert client.fetch_page("https://example.com/prize").url == "https://third-party.com/prize"
    first_calls = len(calls)
    now[0] = 10
    with pytest.raises(FetchError):
        client.fetch_page("https://example.com/prize", allowed_origin="https://example.com/feed")
    assert all(host == "example.com" for host, _ in calls[first_calls:])


@pytest.mark.parametrize("redirected", [False, True], ids=["no-validator", "different-representation"])
def test_unsolicited_304_cannot_reuse_an_unvalidated_cache_entry(redirected):
    now = [0.0]

    def handler(request):
        if request.url.path == "/robots.txt":
            return response(404)
        if now[0]:
            assert "if-none-match" not in request.headers
            assert "if-modified-since" not in request.headers
            return response(304)
        if redirected and request.url.path == "/prize":
            return response(302, headers={"Location": "/different-prize"})
        headers = {"Content-Type": "text/plain"}
        if redirected:
            headers["ETag"] = '"v1"'
        return response(200, text="Cached representation", headers=headers)

    client = fetcher(handler, cache_seconds=5, clock=lambda: now[0])
    client.fetch_page("https://example.com/prize", allowed_origin="https://example.com/feed")
    now[0] = 10
    with pytest.raises(FetchError):
        client.fetch_page("https://example.com/prize", allowed_origin="https://example.com/feed")


@pytest.mark.parametrize("round_trip", [False, True], ids=["external-policy", "round-trip-policy"])
def test_restricted_fetch_cannot_reuse_unrestricted_robots_policy(round_trip):
    calls = []

    def handler(request):
        host, path = request.headers["host"], request.url.path
        calls.append((host, path))
        if path == "/robots.txt":
            return response(302, headers={"Location": "https://third-party.com/policy"})
        if host == "third-party.com" and round_trip:
            return response(302, headers={"Location": "https://example.com/policy"})
        if path == "/policy":
            return response(200, text="User-agent: *\nAllow: /")
        return response(200, text="Prize", headers={"Content-Type": "text/plain"})

    client = fetcher(handler)
    client.fetch_page("https://example.com/first")
    first_calls = len(calls)
    with pytest.raises(FetchError, match="approved source origin"):
        client.fetch_page("https://example.com/second", allowed_origin="https://example.com/feed")
    assert all(host == "example.com" for host, _ in calls[first_calls:])
    assert ("example.com", "/second") not in calls


@pytest.mark.parametrize("crossing", ["page", "robots"])
def test_restricted_page_cache_cannot_hide_prior_redirect_scope(crossing):
    calls = []

    def handler(request):
        host, path = request.headers["host"], request.url.path
        calls.append((host, path))
        if path == "/robots.txt":
            if crossing == "robots" and host == "example.com":
                return response(302, headers={"Location": "https://third-party.com/policy"})
            return response(404)
        if path == "/policy":
            if host == "third-party.com":
                return response(302, headers={"Location": "https://example.com/policy"})
            return response(200, text="User-agent: *\nAllow: /")
        if crossing == "page":
            if path == "/prize":
                return response(302, headers={"Location": "https://third-party.com/bounce"})
            if path == "/bounce":
                return response(302, headers={"Location": "https://example.com/final"})
        return response(200, text="Prize", headers={"Content-Type": "text/plain"})

    client = fetcher(handler)
    assert client.fetch_page("https://example.com/prize").url.startswith("https://example.com/")
    first_calls = len(calls)
    with pytest.raises(FetchError, match="approved source origin"):
        client.fetch_page("https://example.com/prize", allowed_origin="https://example.com/feed")
    assert all(host == "example.com" for host, _ in calls[first_calls:])


def test_restricted_cache_policy_normalizes_source_paths_to_the_same_origin():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/robots.txt":
            return response(404)
        return response(200, text="Prize", headers={"Content-Type": "text/plain"})

    client = fetcher(handler)
    first = client.fetch_page("https://example.com/prize", allowed_origin="https://example.com/feeds/one")
    assert client.fetch_page("https://example.com/prize", allowed_origin="https://example.com/feeds/two") == first
    assert calls == ["/robots.txt", "/prize"]


def test_last_modified_can_revalidate_the_same_representation():
    now = [0.0]
    modified = "Wed, 14 Oct 2026 12:00:00 GMT"

    def handler(request):
        if request.url.path == "/robots.txt":
            return response(404)
        if now[0]:
            assert request.headers["if-modified-since"] == modified
            return response(304)
        return response(200, text="Prize", headers={"Content-Type": "text/plain", "Last-Modified": modified})

    client = fetcher(handler, cache_seconds=5, clock=lambda: now[0])
    first = client.fetch_page("https://example.com/prize", allowed_origin="https://example.com/feed")
    now[0] = 10
    assert client.fetch_page("https://example.com/prize", allowed_origin="https://example.com/feed") == first


def test_304_with_contradictory_etag_cannot_reuse_cached_representation():
    now = [0.0]

    def handler(request):
        if request.url.path == "/robots.txt":
            return response(404)
        if now[0]:
            assert request.headers["if-none-match"] == '"v1"'
            return response(304, headers={"ETag": '"v2"'})
        return response(200, text="Prize", headers={"Content-Type": "text/plain", "ETag": '"v1"'})

    client = fetcher(handler, cache_seconds=5, clock=lambda: now[0])
    client.fetch_page("https://example.com/prize")
    now[0] = 10
    with pytest.raises(FetchError):
        client.fetch_page("https://example.com/prize")


@pytest.mark.parametrize("cached_etag,returned_etag", [('"v1"', 'W/"v1"'), ('W/"v1"', '"v1"')])
def test_304_with_weakly_matching_etag_revalidates_same_representation(cached_etag, returned_etag):
    now = [0.0]

    def handler(request):
        if request.url.path == "/robots.txt":
            return response(404)
        if now[0]:
            assert request.headers["if-none-match"] == cached_etag
            return response(304, headers={"ETag": returned_etag})
        return response(200, text="Prize", headers={"Content-Type": "text/plain", "ETag": cached_etag})

    client = fetcher(handler, cache_seconds=5, clock=lambda: now[0])
    first = client.fetch_page("https://example.com/prize")
    now[0] = 10
    assert client.fetch_page("https://example.com/prize") == first


def test_retry_after_defers_all_requests_to_host():
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == "/robots.txt":
            return response(404)
        return response(429, headers={"Retry-After": "3600"})

    client = fetcher(handler)
    with pytest.raises(FetchError, match="HTTP 429"):
        client.fetch_page("https://example.com/prize")
    with pytest.raises(FetchError, match="backoff"):
        client.fetch_page("https://example.com/another")
    assert len(calls) == 2


def test_robots_crawl_delay_increases_the_host_interval():
    now = [0.0]
    calls = []

    def sleep(seconds):
        now[0] += seconds

    def handler(request):
        calls.append((request.url.path, now[0]))
        if request.url.path == "/robots.txt":
            return response(200, text="User-agent: *\nCrawl-delay: 10\nAllow: /")
        return response(200, text="prize", headers={"Content-Type": "text/plain"})

    client = PublicFetcher(
        resolver=public_dns,
        transport_factory=lambda: httpx.MockTransport(handler),
        clock=lambda: now[0],
        sleep=sleep,
    )
    client.fetch_page("https://example.com/first")
    client.fetch_page("https://example.com/second")
    assert calls == [("/robots.txt", 0), ("/first", 10), ("/second", 20)]


def test_chunked_response_size_limit():
    def handler(request):
        if request.url.path == "/robots.txt":
            return response(404)
        return httpx.Response(200, headers={"Content-Type": "text/plain"}, stream=httpx.ByteStream(b"x" * 33))

    with pytest.raises(FetchError, match="size"):
        fetcher(handler, max_bytes=32).fetch_page("https://example.com/prize")


def test_pins_public_dns_preserves_host_and_sni_and_caches():
    calls = []

    def handler(request):
        calls.append(request)
        assert request.url.host == "93.184.215.14"
        assert request.headers["host"] == "example.com"
        assert request.extensions["sni_hostname"] == "example.com"
        if request.url.path == "/robots.txt":
            return response(
                200, text="User-agent: *\nDisallow: /private", headers={"Content-Type": "text/plain"}
            )
        return response(200, text="<h1>Prize</h1>", headers={"Content-Type": "text/html", "ETag": '"v1"'})

    client = fetcher(handler)
    page = client.fetch_page("https://example.com/prize#fragment")
    assert page.url == "https://example.com/prize"
    assert page.text == "<h1>Prize</h1>"
    assert page.etag == '"v1"'
    assert client.fetch_page("https://example.com/prize") == page
    assert len(calls) == 2


def test_robots_denial_is_enforced_and_cannot_redirect_into_denied_path():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/robots.txt":
            return response(200, text="User-agent: *\nDisallow: /private")
        return response(302, headers={"Location": "/private"})

    with pytest.raises(RobotsDenied):
        fetcher(handler).fetch_page("https://example.com/public")
    assert calls == ["/robots.txt", "/public"]


def test_every_redirect_is_revalidated_before_connecting():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == "/robots.txt":
            return response(404)
        return response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"})

    with pytest.raises(UnsafeURL):
        fetcher(handler).fetch_page("https://example.com/public")
    assert calls == ["/robots.txt", "/public"]


def test_robots_redirect_is_also_revalidated():
    def handler(request):
        return response(302, headers={"Location": "http://127.0.0.1/robots.txt"})

    with pytest.raises(UnsafeURL):
        fetcher(handler).fetch_page("https://example.com/public")


@pytest.mark.parametrize("redirect_robots", [False, True])
def test_approved_source_redirect_cannot_leave_origin(redirect_robots):
    calls = []

    def handler(request):
        calls.append(request.headers["host"])
        if request.url.path == "/robots.txt" and not redirect_robots:
            return response(404)
        return response(302, headers={"Location": "https://third-party.com/resource"})

    client = fetcher(handler)
    with pytest.raises(FetchError, match="approved source origin"):
        client.fetch_page("https://example.com/feed", allowed_origin="https://example.com/feed")
    assert set(calls) == {"example.com"}


def test_approved_source_cannot_reuse_cross_origin_cached_response():
    def handler(request):
        if request.url.path == "/robots.txt":
            return response(404)
        if request.headers["host"] == "example.com":
            return response(302, headers={"Location": "https://third-party.com/prize"})
        return response(200, text="prize", headers={"Content-Type": "text/plain"})

    client = fetcher(handler)
    assert client.fetch_page("https://example.com/prize").url == "https://third-party.com/prize"
    with pytest.raises(FetchError, match="approved source origin"):
        client.fetch_page("https://example.com/prize", allowed_origin="https://example.com/")


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_unavailable_robots_fails_closed(status):
    def handler(request):
        assert request.url.path == "/robots.txt"
        return response(status)

    with pytest.raises(FetchError):
        fetcher(handler).fetch_page("https://example.com/")


def test_size_and_compression_limits():
    def handler(request):
        if request.url.path == "/robots.txt":
            return response(404)
        return response(200, content=b"x" * 33, headers={"Content-Type": "text/html"})

    with pytest.raises(FetchError, match="size"):
        fetcher(handler, max_bytes=32).fetch_page("https://example.com/")

    def compressed(request):
        if request.url.path == "/robots.txt":
            return response(404)
        return response(200, headers={"Content-Encoding": "gzip"})

    with pytest.raises(FetchError, match="encoding"):
        fetcher(compressed).fetch_page("https://example.com/")


def test_no_binary_downloads():
    def handler(request):
        if request.url.path == "/robots.txt":
            return response(404)
        return response(200, content=b"pdf", headers={"Content-Type": "application/pdf"})

    with pytest.raises(FetchError, match="content type"):
        fetcher(handler).fetch_page("https://example.com/")


def test_rss_atom_rdf_relative_links_and_public_filtering():
    rss = """<rss><channel><item><link>https://example.com/prize</link></item>
    <item><link>/other</link></item><item><link>http://127.0.0.1/</link></item>
    <item><link>javascript:alert(1)</link></item><item><link>https://example.com/prize</link></item>
    </channel></rss>"""
    assert parse_feed(rss, "https://example.com/feed") == [
        "https://example.com/prize",
        "https://example.com/other",
    ]
    atom = """<feed xmlns="http://www.w3.org/2005/Atom"><entry>
    <link rel="self" href="/api/1"/><link rel="alternate" href="/prize"/>
    </entry></feed>"""
    assert parse_feed(atom, "https://example.com/feed") == ["https://example.com/prize"]
    rdf = """<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/">
    <item><link>https://example.com/prize</link></item></rdf:RDF>"""
    assert parse_feed(rdf, "https://example.com/feed") == ["https://example.com/prize"]


def test_feed_rejects_entities_and_html_instead_of_interpreting_links():
    xml = '<!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss><channel><item><link>&xxe;</link></item></channel></rss>'
    with pytest.raises(FetchError):
        parse_feed(xml, "https://example.com/feed")
    with pytest.raises(FetchError):
        parse_feed('<html><a href="/prize">prize</a></html>', "https://example.com/feed")


def test_feed_entries_preserve_untrusted_announcement_metadata():
    rss = """<rss xmlns:content="http://purl.org/rss/1.0/modules/content/">
    <channel><item>
      <title>Enter to win a graphics card</title>
      <link>/prize</link>
      <description><![CDATA[<p>Enter our synthetic giveaway. <a href="http://127.0.0.1/rules">Rules</a></p>]]></description>
      <pubDate>Sat, 17 Oct 2026 18:00:00 GMT</pubDate>
      <content:encoded>Full article content must not replace the summary.</content:encoded>
      <guid>https://example.com/not-an-article-link</guid>
      <enclosure url="https://example.com/prize.jpg"/>
    </item></channel></rss>"""
    assert parse_feed(rss, "https://example.com/feed") == ["https://example.com/prize"]

    parse_entries = getattr(ingestion, "parse_feed_entries", None)
    assert callable(parse_entries), "Approved-feed discovery needs the bounded feed-entry metadata API"
    entries = parse_entries(rss, "https://example.com/feed")
    assert [(entry.url, entry.title, entry.summary, entry.published_at) for entry in entries] == [
        (
            "https://example.com/prize",
            "Enter to win a graphics card",
            '<p>Enter our synthetic giveaway. <a href="http://127.0.0.1/rules">Rules</a></p>',
            datetime(2026, 10, 17, 18, 0, tzinfo=UTC),
        )
    ]


def test_feed_entries_bound_direct_metadata_and_ignore_other_namespaces():
    rss = f"""<rss xmlns:media="http://search.yahoo.com/mrss/"
      xmlns:content="http://purl.org/rss/1.0/modules/content/">
    <channel><item>
      <link>/prize</link><media:title>Wrong title</media:title>
      <title>{'T' * 1001}</title><description>{'S' * 16001}</description>
      <content:encoded><title>Nested title</title><link>/nested</link></content:encoded>
      <pubDate>{' ' * 100}Sat, 17 Oct 2026 18:00:00 GMT</pubDate>
    </item></channel></rss>"""
    entry, = ingestion.parse_feed_entries(rss, "https://example.com/feed")
    assert (entry.url, entry.title, entry.summary, entry.published_at) == (
        "https://example.com/prize", "T" * 1000, "S" * 16000, None
    )


@pytest.mark.parametrize(
    "dates,expected",
    [
        (
            "<published>2026-10-17T20:00:00+02:00</published><updated>2026-10-18T00:00:00Z</updated>",
            datetime(2026, 10, 17, 18, 0, tzinfo=UTC),
        ),
        ("<updated>2026-10-17T18:00:00Z</updated>", datetime(2026, 10, 17, 18, 0, tzinfo=UTC)),
        ("<published>invalid</published><updated>2026-10-17T18:00:00Z</updated>", None),
        ("<published/><updated>2026-10-17T18:00:00Z</updated>", None),
        ("<published>2026-10-17T18:00:00</published><updated>2026-10-17T18:00:00Z</updated>", None),
        ("<published>2026-02-30T18:00:00Z</published>", None),
        ("<updated>2026-10-17T18:00:00</updated>", None),
    ],
)
def test_atom_entry_dates_require_timezone_and_only_fallback_when_published_absent(dates, expected):
    atom = f"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
    <link rel="self" href="/ignored"/><link href="/prize"/>
    <title>Literal title</title><summary>&lt;p&gt;Literal summary&lt;/p&gt;</summary>{dates}
    </entry></feed>"""
    entry, = ingestion.parse_feed_entries(atom, "https://example.com/feed")
    assert (entry.url, entry.title, entry.summary, entry.published_at) == (
        "https://example.com/prize", "Literal title", "<p>Literal summary</p>", expected
    )


def test_feed_entries_preserve_first_reference_order_deduplication_and_fifty_entry_limit():
    rss = """<rss><channel>
    <item><link>http://127.0.0.1/</link><link>/first</link><title>First occurrence</title></item>
    <item><link>/first</link><link>/not-a-fallback-for-duplicate</link><title>Duplicate</title></item>
    <item><link/><link>/not-a-fallback-for-empty</link></item>
    """ + "".join(f"<item><link>/{number}</link></item>" for number in range(52)) + "</channel></rss>"
    expected = ["https://example.com/first"] + [f"https://example.com/{number}" for number in range(49)]
    entries = ingestion.parse_feed_entries(rss, "https://example.com/feed")
    assert [entry.url for entry in entries] == expected
    assert entries[0].title == "First occurrence"
    assert parse_feed(rss, "https://example.com/feed") == expected


def test_feed_entries_keep_document_byte_limit():
    oversized = "<rss><channel><title>" + "é" * 1_000_000 + "</title></channel></rss>"
    with pytest.raises(FetchError, match="Feed exceeds size limit"):
        ingestion.parse_feed_entries(oversized, "https://example.com/feed")


def test_atom_xhtml_text_constructs_keep_their_nested_text():
    atom = """<feed xmlns="http://www.w3.org/2005/Atom" xmlns:x="http://www.w3.org/1999/xhtml"><entry>
    <link href="/prize"/><title type="xhtml"><x:div>Synthetic <x:b>GPU</x:b> giveaway</x:div></title>
    <summary type="xhtml"><x:div><x:p>Enter to win a GPU</x:p></x:div></summary>
    </entry></feed>"""
    entry, = ingestion.parse_feed_entries(atom, "https://example.com/feed")
    assert (entry.title, entry.summary) == ("Synthetic GPU giveaway", "Enter to win a GPU")
