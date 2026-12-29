"""Read-only, bounded retrieval of approved public feeds and landing pages.

Source permission is an application concern. This module additionally enforces
robots.txt, public network destinations and conservative resource limits. It
never executes JavaScript, submits forms, authenticates, or follows page links.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser
from xml.etree.ElementTree import ParseError

import httpx
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

USER_AGENT = "TMOSGiveawayHunter/1.0"
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".onion", ".invalid", ".test")
_TRANSITION_NETWORKS = tuple(
    ipaddress.ip_network(value)
    for value in (
        "64:ff9b::/96",
        "64:ff9b:1::/48",
        "2002::/16",
        "2001::/32",
    )
)
_CONTENT_TYPES = {
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "application/xml",
    "text/xml",
    "application/rss+xml",
    "application/atom+xml",
    "application/rdf+xml",
}
_REDIRECTS = {301, 302, 303, 307, 308}
_MANUAL_ONLY_HOSTS = {"gleam.io", "rafflecopter.com", "sweepwidget.com"}
_DNS_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="public-dns")
_DNS_CAPACITY = threading.BoundedSemaphore(4)


class FetchError(ValueError):
    """An external resource could not be retrieved safely."""


class UnsafeURL(FetchError):
    """A URL or its DNS records do not identify a public HTTP(S) destination."""


class RobotsDenied(FetchError):
    """robots.txt does not allow this retrieval, or is unavailable."""


@dataclass(frozen=True)
class FetchedPage:
    url: str
    text: str
    content_type: str
    etag: str | None = None
    last_modified: str | None = None


@dataclass(frozen=True)
class FeedEntry:
    url: str
    title: str = ""
    summary: str = ""
    published_at: datetime | None = None


@dataclass(frozen=True)
class _Response:
    status: int
    headers: httpx.Headers
    body: bytes


def _public_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return _public_ip(str(address.ipv4_mapped))
        if any(address in network for network in _TRANSITION_NETWORKS):
            return False
    return (
        address.is_global
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
        and str(address) != "168.63.129.16"
    )


def public_url(url: str) -> str:
    """Validate URL syntax and literal IPs; DNS is checked and pinned on fetch.

    This deliberately does not resolve DNS, so parsing an offline feed does not
    contact every hostname it contains. All actual connections resolve again.
    """
    if not isinstance(url, str) or len(url) > 4096 or re.search(r"[\x00-\x20\x7f\\]", url):
        raise UnsafeURL("URL contains invalid characters or is too long")
    try:
        parts = urlsplit(url)
        if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
            raise UnsafeURL("Only public HTTP(S) URLs are supported")
        if parts.username is not None or parts.password is not None:
            raise UnsafeURL("Credential-bearing URLs are not supported")
        host = parts.hostname.rstrip(".").encode("idna").decode("ascii").lower()
        port = parts.port
        if port not in {None, 80, 443}:
            raise UnsafeURL("Only standard HTTP(S) ports are supported")
    except (ValueError, UnicodeError) as exc:
        raise UnsafeURL("URL is malformed") from exc
    if "%" in host or host == "localhost" or host.endswith(_LOCAL_SUFFIXES):
        raise UnsafeURL("Local and internal hostnames are not supported")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if "." not in host or not re.fullmatch(r"[a-z0-9.-]+", host):
            raise UnsafeURL("A public fully qualified hostname is required")
        if any(
            not label or len(label) > 63 or label.startswith("-") or label.endswith("-")
            for label in host.split(".")
        ):
            raise UnsafeURL("Hostname is malformed")
    else:
        if not _public_ip(host):
            raise UnsafeURL("Non-public network addresses are not supported")
    netloc = f"[{host}]" if ":" in host else host
    scheme = parts.scheme.lower()
    if port is not None and port != (443 if scheme == "https" else 80):
        netloc += f":{port}"
    return urlunsplit((scheme, netloc, parts.path or "/", parts.query, ""))


def _check_origin(url: str, allowed_origin: str | None) -> None:
    if allowed_origin is not None:
        target, permitted = urlsplit(url), urlsplit(allowed_origin)
        if (target.scheme, target.netloc) != (permitted.scheme, permitted.netloc):
            raise FetchError("URL leaves approved source origin; review destination manually")


def _origin_policy(allowed_origin: str | None) -> tuple[str, str] | None:
    if allowed_origin is None:
        return None
    parts = urlsplit(allowed_origin)
    return parts.scheme, parts.netloc


class PublicFetcher:
    """Synchronous fetcher; one bounded cache and rate limiter per process.

    An IP URL is passed to HTTPX after checking every DNS answer, eliminating
    DNS rebinding between validation and connection. Host and TLS SNI retain
    the original hostname, with certificate verification enabled. A fresh
    client per request prevents shared-IP virtual hosts sharing connections.
    Environment proxies and .netrc are disabled; cookies are never persisted.
    """

    def __init__(
        self,
        *,
        resolver: Callable = socket.getaddrinfo,
        transport_factory: Callable[[], httpx.BaseTransport] | None = None,
        minimum_interval: float = 2.0,
        max_bytes: int = 2_000_000,
        cache_seconds: float = 300,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._resolver = resolver
        self._transport_factory = transport_factory
        self.minimum_interval = max(0, minimum_interval)
        self.max_bytes = max_bytes
        self.cache_seconds = cache_seconds
        self._clock, self._sleep = clock, sleep
        self._lock = threading.RLock()
        self._last_request: dict[str, float] = {}
        self._backoff: dict[str, float] = {}
        # A final URL/parser does not retain every contributing redirect or
        # robots dependency. Only reuse results obtained under the same policy.
        self._robots: dict[tuple[str, tuple[str, str] | None], tuple[float, RobotFileParser]] = {}
        self._cache: OrderedDict[tuple[str, tuple[str, str] | None], tuple[float, FetchedPage]] = OrderedDict()

    def _resolve(self, url: str) -> tuple[str, str, str]:
        url = public_url(url)
        parts = urlsplit(url)
        host = parts.hostname
        if any(host == name or host.endswith("." + name) for name in _MANUAL_ONLY_HOSTS):
            raise FetchError("Manual-only source; paste rules text instead")
        port = parts.port or (443 if parts.scheme == "https" else 80)
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            if not _DNS_CAPACITY.acquire(blocking=False):
                raise FetchError("DNS resolver busy; try again later")
            try:
                future = _DNS_EXECUTOR.submit(self._resolver, host, port, type=socket.SOCK_STREAM)
            except RuntimeError as exc:
                _DNS_CAPACITY.release()
                raise FetchError("DNS resolver unavailable") from exc
            future.add_done_callback(lambda _: _DNS_CAPACITY.release())
            try:
                records = future.result(timeout=5)
            except FutureTimeout as exc:
                future.cancel()
                raise FetchError("Public hostname resolution timed out") from exc
            except (OSError, ValueError) as exc:
                raise FetchError("Public hostname could not be resolved") from exc
            addresses = list(dict.fromkeys(record[4][0] for record in records))
        else:
            addresses = [str(literal)]
        if not addresses or any(not _public_ip(address) for address in addresses):
            raise UnsafeURL("DNS includes a non-public network address")
        return url, host, addresses[0]

    def _pace(self, host: str, interval: float = 0) -> None:
        now = self._clock()
        if self._backoff.get(host, 0) > now:
            raise FetchError("Host requested backoff; try again later")
        delay = max(self.minimum_interval, interval)
        wait = self._last_request.get(host, now - delay) + delay - now
        # Long crawl delays defer the job instead of holding a web request open.
        if wait > 30:
            raise FetchError("Host crawl delay requires a later retry")
        if wait > 0:
            self._sleep(wait)
        self._last_request[host] = self._clock()

    def _request(
        self, url: str, *, interval: float = 0, headers: dict | None = None, robots: bool = False
    ) -> _Response:
        url, host, ip = self._resolve(url)
        self._pace(host, interval)
        parsed = urlsplit(url)
        request_headers = {
            "User-Agent": USER_AGENT,
            "Accept-Encoding": "identity",
            "Accept": "text/plain"
            if robots
            else "text/html, application/rss+xml, application/atom+xml, application/xml, text/plain;q=0.5",
            "Host": parsed.netloc,
            **(headers or {}),
        }
        pinned_url = httpx.URL(url).copy_with(host=ip)
        limit = min(self.max_bytes, 256_000) if robots else self.max_bytes
        transport = (
            self._transport_factory()
            if self._transport_factory
            else httpx.HTTPTransport(retries=0, trust_env=False)
        )
        started = self._clock()
        try:
            with (
                httpx.Client(
                    transport=transport,
                    timeout=httpx.Timeout(10, connect=5),
                    trust_env=False,
                    follow_redirects=False,
                ) as client,
                client.stream(
                    "GET", pinned_url, headers=request_headers, extensions={"sni_hostname": host}
                ) as response,
            ):
                if response.status_code in {429, 503}:
                    delay = 300
                    retry = response.headers.get("retry-after", "")
                    try:
                        delay = max(delay, int(retry))
                    except ValueError:
                        try:
                            delay = max(
                                delay,
                                int((parsedate_to_datetime(retry) - datetime.now(UTC)).total_seconds()),
                            )
                        except (TypeError, ValueError, OverflowError):
                            pass
                    # Extremely large Retry-After values disable requests
                    # indefinitely without overflowing float conversion.
                    self._backoff[host] = self._clock() + (delay if delay < 10**12 else float("inf"))
                if (
                    response.status_code in _REDIRECTS
                    or response.status_code == 304
                    or response.status_code >= 400
                ):
                    return _Response(response.status_code, response.headers, b"")
                if response.headers.get("content-encoding", "identity").lower() not in {"", "identity"}:
                    raise FetchError("Unsupported content encoding; compressed responses are refused")
                try:
                    length = int(response.headers.get("content-length", "0"))
                except ValueError:
                    raise FetchError("Invalid response size header") from None
                if length < 0 or length > limit:
                    raise FetchError("Response exceeds size limit")
                body = bytearray()
                for chunk in response.iter_raw():
                    if len(body) + len(chunk) > limit:
                        raise FetchError("Response exceeds size limit")
                    if self._clock() - started > 20:
                        raise FetchError("Response exceeded total read deadline")
                    body.extend(chunk)
                return _Response(response.status_code, response.headers, bytes(body))
        except httpx.HTTPError as exc:
            raise FetchError(f"Public fetch failed ({type(exc).__name__})") from exc

    def _robots_for(self, url: str, *, allowed_origin: str | None = None) -> RobotFileParser:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        cache_key = (origin, _origin_policy(allowed_origin))
        cached = self._robots.get(cache_key)
        if cached and cached[0] > self._clock():
            return cached[1]
        target = origin + "/robots.txt"
        for _ in range(6):
            _check_origin(target, allowed_origin)
            response = self._request(target, robots=True)
            if response.status in _REDIRECTS:
                location = response.headers.get("location")
                if not location:
                    raise RobotsDenied("robots.txt has an invalid redirect")
                target = public_url(urljoin(target, location))
                continue
            parser = RobotFileParser(origin + "/robots.txt")
            if response.status in {404, 410}:
                parser.parse(["User-agent: *", "Allow: /"])
            elif response.status == 200:
                text = response.body.decode("utf-8", errors="replace")
                if text.lstrip().startswith("<"):
                    raise RobotsDenied("robots.txt returned a document instead of rules")
                parser.parse(text.splitlines())
            else:
                raise RobotsDenied("robots.txt unavailable or access denied")
            if len(self._robots) >= 256:
                self._robots.pop(next(iter(self._robots)))
            self._robots[cache_key] = (self._clock() + 900, parser)
            return parser
        raise RobotsDenied("robots.txt redirect limit exceeded")

    def fetch_page(self, url: str, *, allowed_origin: str | None = None) -> FetchedPage:
        url = public_url(url)
        if allowed_origin is not None:
            allowed_origin = public_url(allowed_origin)
        _check_origin(url, allowed_origin)
        # Serializing fetches also serializes DNS/cache/rate decisions; the
        # scheduler is intentionally low volume and does not fan out crawls.
        with self._lock:
            cache_key = (url, _origin_policy(allowed_origin))
            cached = self._cache.get(cache_key)
            if cached and cached[0] > self._clock():
                _check_origin(cached[1].url, allowed_origin)
                self._cache.move_to_end(cache_key)
                return cached[1]
            target = url
            for _ in range(6):
                _check_origin(target, allowed_origin)
                # Validate DNS even before obtaining robots for a target.
                self._resolve(target)
                rules = self._robots_for(target, allowed_origin=allowed_origin)
                if not rules.can_fetch(USER_AGENT, target):
                    raise RobotsDenied("robots.txt disallows this URL")
                interval = float(rules.crawl_delay(USER_AGENT) or 0)
                rate = rules.request_rate(USER_AGENT)
                if rate and rate.requests:
                    interval = max(interval, rate.seconds / rate.requests)
                validators = {}
                if cached and target == cached[1].url:
                    if cached[1].etag:
                        validators["If-None-Match"] = cached[1].etag
                    if cached[1].last_modified:
                        validators["If-Modified-Since"] = cached[1].last_modified
                response = self._request(target, interval=interval, headers=validators)
                if response.status in _REDIRECTS:
                    location = response.headers.get("location")
                    if not location:
                        raise FetchError("Redirect has no destination")
                    next_target = public_url(urljoin(target, location))
                    if urlsplit(target).scheme == "https" and urlsplit(next_target).scheme != "https":
                        raise UnsafeURL("HTTPS downgrade redirects are not supported")
                    target = next_target
                    continue
                if response.status == 304:
                    if not cached or target != cached[1].url or not validators:
                        raise FetchError("HTTP 304 did not validate the cached representation")
                    sent_etag = validators.get("If-None-Match")
                    returned_etag = response.headers.get("etag")
                    if (
                        sent_etag is not None
                        and returned_etag is not None
                        and sent_etag.strip().removeprefix("W/") != returned_etag.strip().removeprefix("W/")
                    ):
                        raise FetchError("HTTP 304 contradicted the cached representation's ETag")
                    _check_origin(cached[1].url, allowed_origin)
                    page = cached[1]
                elif response.status == 200:
                    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    if content_type not in _CONTENT_TYPES:
                        raise FetchError("Unsupported response content type")
                    # HTTPX applies a charset declared in Content-Type but no
                    # network-provided content is ever interpreted as code.
                    decoded = httpx.Response(200, headers=response.headers, content=response.body)
                    page = FetchedPage(
                        target,
                        decoded.text,
                        content_type,
                        response.headers.get("etag"),
                        response.headers.get("last-modified"),
                    )
                else:
                    raise FetchError(f"Public resource returned HTTP {response.status}")
                self._cache[cache_key] = (self._clock() + self.cache_seconds, page)
                self._cache.move_to_end(cache_key)
                while len(self._cache) > 64:
                    self._cache.popitem(last=False)
                return page
            raise FetchError("Redirect limit exceeded")


_default_fetcher = PublicFetcher()


def fetch_page(url: str, *, allowed_origin: str | None = None) -> FetchedPage:
    return _default_fetcher.fetch_page(url, allowed_origin=allowed_origin)


def parse_feed_entries(text: str, base_url: str) -> list[FeedEntry]:
    """Extract up to 50 public article references and bounded untrusted metadata.

    Entities and DTDs are forbidden. Only direct entry fields in the entry's
    namespace supply metadata; full content, media and arbitrary nested links
    are ignored. Title and summary strings may contain untrusted HTML. Nothing
    here is fetched or rendered; each fetch independently validates and pins DNS.
    """
    base_url = public_url(base_url)
    if len(text.encode("utf-8")) > 2_000_000:
        raise FetchError("Feed exceeds size limit")
    try:
        root = ElementTree.fromstring(text, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except (DefusedXmlException, ParseError, ValueError) as exc:
        raise FetchError("Feed is not safe, well-formed XML") from exc

    def local(tag):
        return tag.rsplit("}", 1)[-1]

    if local(root.tag) not in {"rss", "RDF", "feed"}:
        raise FetchError("Document is not an RSS or Atom feed")
    atom = local(root.tag) == "feed"
    entries = []
    seen = set()
    for entry in root.iter():
        if local(entry.tag) != ("entry" if atom else "item"):
            continue
        for child in entry:
            if local(child.tag) != "link":
                continue
            if atom:
                if child.get("rel", "alternate") != "alternate":
                    continue
                value = child.get("href", "")
            else:
                value = child.text or ""
            try:
                link = public_url(urljoin(base_url, value.strip()))
            except UnsafeURL:
                continue
            if value.strip() and link not in seen:
                namespace = entry.tag.rsplit("}", 1)[0] + "}" if entry.tag.startswith("{") else ""

                def field(name):
                    return next((child for child in entry if child.tag == namespace + name), None)

                title = field("title")
                summary = field("summary" if atom else "description")
                date = field("published" if atom else "pubDate")
                if atom and date is None:
                    date = field("updated")
                raw_date = (date.text or "") if date is not None else ""
                published_at = None
                if raw_date and len(raw_date) <= 128:
                    try:
                        try:
                            published_at = datetime.fromisoformat(raw_date.strip())
                        except ValueError:
                            published_at = parsedate_to_datetime(raw_date.strip())
                        if published_at.tzinfo is None or published_at.utcoffset() is None:
                            published_at = None
                        else:
                            published_at = published_at.astimezone(UTC)
                    except (ValueError, TypeError, OverflowError):
                        published_at = None
                entries.append(
                    FeedEntry(
                        url=link,
                        title=_element_text(title)[:1000],
                        summary=_element_text(summary)[:16000],
                        published_at=published_at,
                    )
                )
                seen.add(link)
            break
        if len(entries) >= 50:
            break
    return entries


def _element_text(element) -> str:
    """Own text plus bounded descendant text, so Atom type="xhtml" constructs keep their content."""
    if element is None:
        return ""
    parts, size = [], 0
    for chunk in element.itertext():
        parts.append(chunk)
        size += len(chunk)
        if size > 20000:
            break
    return "".join(parts)


def parse_feed(text: str, base_url: str) -> list[str]:
    """Return the compatible ordered URL projection of safe RSS/RDF/Atom entries."""
    return [entry.url for entry in parse_feed_entries(text, base_url)]
