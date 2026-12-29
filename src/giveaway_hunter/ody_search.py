"""GH-owned metadata search through the existing normal Ody API.

Only public fixed queries leave GH. Results are untrusted discovery evidence;
no result page, profile, rules document or entry action is fetched here.
"""
from __future__ import annotations

import calendar
import hashlib
import http.client
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import time
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime, timezone
from urllib.parse import urlsplit

from .extraction import canonical_url, terminal_discovery_reason, visible as _visible
from .ingestion import FetchError, _DNS_CAPACITY, _DNS_EXECUTOR, public_url
from .models import Candidate
from .prizes import listing_only, prize_category, prize_match
from .rules import affirmative, required_purchase
from .timing import closing_date

QUERY_SET_VERSION = "v1"
QUERY_TEMPLATES = (
    'giveaway "official rules" {year} (computer OR gaming OR electronics)',
    'sweepstakes "official rules" "no purchase necessary" "{month} {year}"',
    'giveaway "enter to win" {year} (cash OR "gift card")',
)
QUERY_SET_SHA256 = hashlib.sha256(json.dumps(QUERY_TEMPLATES, separators=(",", ":")).encode()).hexdigest()
PROVIDERS = frozenset(("searxng", "brave", "duckduckgo", "google_pse", "tavily", "serper"))
SKIP_REASONS = frozenset(("unsupported-reference", "closed", "winner-result", "sale-or-paid", "expired",
                          "uncertain", "not-entry-announcement", "duplicate-reference"))
ERROR_CODES = frozenset(("CONFIG_INVALID", "SOURCE_BINDING", "TOKEN_UNAVAILABLE", "HTTP_STATUS",
                         "RATE_LIMITED", "RESPONSE_BOUND", "RESPONSE_FORMAT", "PROVIDER_ERROR",
                         "UNKNOWN_EMPTY_PROVIDER_STATUS", "DEADLINE", "DNS_BUSY", "DNS_TIMEOUT",
                         "DNS_FAILED", "NETWORK_ERROR"))


class SearchError(FetchError):
    """Only a closed safe code, never provider prose, URLs or credentials."""
    def __init__(self, code):
        self.code = code if code in ERROR_CODES else "NETWORK_ERROR"
        super().__init__(self.code)


def _require(condition, code):
    if not condition:
        raise SearchError(code)


def approval_descriptor(url: str, provider: str) -> dict:
    """Bind operator input to deployment configuration; never read a token."""
    configured = os.environ.get("GH_ODY_SEARCH_URL", "")
    chosen = os.environ.get("GH_ODY_SEARCH_PROVIDER", "")
    _require(type(url) is str and len(url) <= 4096 and url == configured and provider == chosen and provider in PROVIDERS,
             "CONFIG_INVALID")
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                 and parsed.path == "/api/search/query" and not parsed.query and not parsed.fragment
                 and parsed.username is None and parsed.password is None
                 and not any(ch.isspace() or ord(ch) < 32 for ch in url)
                 and (parsed.port is None or 0 < parsed.port <= 65535))
    except ValueError:
        valid = False
    _require(valid, "CONFIG_INVALID")
    return {"kind": "ody-search", "provider": provider, "query_set_version": QUERY_SET_VERSION,
            "query_set_sha256": QUERY_SET_SHA256}


def _classify(row, now):
    try:
        url = public_url(row["url"])
    except ValueError:
        return "unsupported-reference", None
    title, snippet = _visible(row["title"]), _visible(row["snippet"])
    text = title + "\n" + snippet
    reason = terminal_discovery_reason(title, snippet, now=now, source="search")
    if reason:
        return reason, None
    if listing_only(url, title):
        return "not-entry-announcement", None
    paid = (r"\b(?:entry\s+fee|buy\b[^.!?\n]{0,60}\bto\s+enter|subscription\s+required"
            r"|free\s+trial|coupon|discount|sale\s+price)\b")
    if required_purchase(text) or affirmative(text, paid):
        return "sale-or-paid", None
    direct = re.compile(r"\benter\s+(?:(?:now|today|below)\s+)?"
                        r"(?:(?:the|this|our)\s+[^.!?\n]{0,96}?\b(?:sweepstakes|giveaway|contest|drawing|draw)\s+)?"
                        r"(?:to\s+win|for\s+(?:a|your)\s+chance\s+to\s+win)"
                        r"\s+([^.!?\n]{1,160})", re.I)
    admitted = False
    description = ""
    def offered_prize(value):
        noun = prize_match(value)
        return noun is not None and not re.search(r"\b(?:on|using|about|games?|software|credits?|keys?)\b",
                                                  value[:noun.end()], re.I)
    title_prize = prize_match(title)
    title_win = re.search(r"\bwin\s+([^.!?\n]{1,160})", title, re.I)
    title_draw = (re.search(r"\b(?:giveaway|sweepstakes|drawing)\b", title, re.I)
                  or title_win and offered_prize(title_win.group(1)))
    # Listings sometimes repeat the whole campaign title (including punctuation)
    # between "Enter the" and the invitation. Compare the words, ignoring decoration.
    invitation = text
    if title_draw and title_prize and len(title) >= 8:
        def collapse(match):
            if re.findall(r"\w+", match[2].casefold()) == re.findall(r"\w+", title.casefold()):
                return match[1] + "giveaway"
            return match[0]
        invitation = title + "\n" + re.sub(
            r"(\benter\s+(?:the|our|this)\s+)(.{8,200}?)(?=\s+for\s+(?:a|your)\s+chance)",
            collapse, snippet, flags=re.I)
    for clause in re.split(r"[.!?\n]+", invitation):
        if re.search(r"\b(?:last\s+(?:year|month)|previously|used\s+to|could\s+enter)\b", clause, re.I):
            continue
        match = direct.search(clause)
        call = re.search(r"\b(?:submit\s+your\s+entry|entries\s+are\s+open)\b"
                         r"|\benter\s+(?:now|today|below)\s*$", clause, re.I)
        def positive(m):
            return m is not None and not re.search(
                r"\b(?:cannot|not|never|no\s+longer|don['’]t|can['’]t)\s*$", clause[:m.start()], re.I)
        if positive(match) and offered_prize(match.group(1)):
            admitted, description = True, match.group(1)
        if positive(call) and re.search(r"\b(?:giveaway|sweepstakes)\b", clause, re.I) and prize_match(clause):
            admitted = True
        context_call = re.search(r"\b(?:entries\s+are\s+open|submit\s+your\s+entry"
                                 r"|enter\s+(?:this|the|our)\s+(?:giveaway|sweepstakes|drawing|draw)"
                                 r"|enter\s+(?:now|today|below)\s+for\s+(?:a|your)\s+chance\s+to\s+win)\b",
                                 clause, re.I)
        if title_prize and title_draw and positive(context_call):
            admitted = True
        if admitted:
            break
    if not admitted:
        return ("uncertain" if direct.search(text) else "not-entry-announcement"), None
    end = closing_date(text)
    if end.elapsed(now):
        return "expired", None
    return "entry-announcement", Candidate(
        url=url, title=title or "Unreviewed giveaway", sponsor_domain=urlsplit(url).hostname or "",
        prize_description=description, category=prize_category(description, title),
        deadline=end.instant, entry_limit=None, observed_at=now,
        source_urls=[url], extraction_notes=[
            "Search metadata only; landing page and official rules were not fetched. Current entry availability is unverified.",
            "Eligibility, deadline completeness, entry limits, sponsor, rules and prior entry require human review.",
        ],
    )


class _DeadlineSocket(socket.socket):
    def _arm(self):
        left = self.deadline-self.clock()
        _require(left > 0, "DEADLINE")
        self.settimeout(left)

    def connect(self, address):
        self._arm()
        return super().connect(address)

    def recv_into(self, *args):
        self._arm()
        return super().recv_into(*args)

    def recv(self, *args):
        self._arm()
        return super().recv(*args)

    def sendall(self, *args):
        self._arm()
        return super().sendall(*args)


class _DeadlineTLS(ssl.SSLSocket):
    _arm = _DeadlineSocket._arm

    def do_handshake(self, *args, **kwargs):
        self._arm()
        return super().do_handshake(*args, **kwargs)

    def recv_into(self, *args):
        self._arm()
        return super().recv_into(*args)

    def recv(self, *args):
        self._arm()
        return super().recv(*args)

    def send(self, *args):
        self._arm()
        return super().send(*args)

    def sendall(self, *args):
        self._arm()
        return super().sendall(*args)


def _resolve(host, port, *, deadline, clock):
    """Reuse existing bounded DNS capacity, without PublicFetcher URL exceptions."""
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        _require(deadline-clock() > 0, "DEADLINE")
        _require(_DNS_CAPACITY.acquire(blocking=False), "DNS_BUSY")
        try:
            future = _DNS_EXECUTOR.submit(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
        except Exception:
            _DNS_CAPACITY.release()
            raise SearchError("DNS_FAILED") from None
        future.add_done_callback(lambda _: _DNS_CAPACITY.release())
        try:
            records = future.result(timeout=min(5, max(0, deadline-clock())))
        except FutureTimeout:
            future.cancel()
            raise SearchError("DNS_TIMEOUT") from None
        except Exception:
            raise SearchError("DNS_FAILED") from None
        _require(clock() < deadline, "DEADLINE")
        _require(bool(records), "DNS_FAILED")
        family, kind, protocol, _, address = records[0]
        _require(family in (socket.AF_INET, socket.AF_INET6) and kind == socket.SOCK_STREAM,
                 "DNS_FAILED")
        return family, kind, protocol, address
    family = socket.AF_INET6 if literal.version == 6 else socket.AF_INET
    return family, socket.SOCK_STREAM, 0, (str(literal), port)


def _connect(parts, *, deadline, clock):
    port = parts.port or (443 if parts.scheme == "https" else 80)
    family, kind, protocol, address = _resolve(parts.hostname, port, deadline=deadline, clock=clock)
    sock = _DeadlineSocket(family, kind, protocol)
    sock.deadline, sock.clock = deadline, clock
    try:
        sock.connect(address)
        if parts.scheme == "https":
            context = ssl.create_default_context()
            context.sslsocket_class = _DeadlineTLS
            wrapped = context.wrap_socket(sock, server_hostname=parts.hostname, do_handshake_on_connect=False)
            sock = wrapped
            sock.deadline, sock.clock = deadline, clock
            sock.do_handshake()
        _require(clock() < deadline, "DEADLINE")
        return sock
    except Exception:
        sock.close()
        raise


def _normal_transport(url, body, headers, *, deadline, clock):
    """No environment proxy, redirect, cookie, provider retry or DNS fallback."""
    parts = urlsplit(url)
    sock = connection = response = None
    try:
        sock = _connect(parts, deadline=deadline, clock=clock)
        connection = http.client.HTTPConnection(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
        connection.auto_open = 0
        connection.sock = sock
        connection.request("POST", parts.path, body=body, headers=headers)
        response = connection.getresponse()
        response_headers = {key.lower(): value for key, value in response.getheaders()}
        _require(sum(len(k)+len(v) for k, v in response_headers.items()) <= 8192, "RESPONSE_BOUND")
        _require(response_headers.get("content-encoding", "identity").lower() in {"", "identity"}, "RESPONSE_FORMAT")
        try:
            length = int(response_headers.get("content-length", "0"))
        except ValueError:
            raise SearchError("RESPONSE_FORMAT") from None
        _require(0 <= length <= 131072, "RESPONSE_BOUND")
        raw = bytearray()
        if response.status == 200:
            while True:
                _require(clock() < deadline, "DEADLINE")
                chunk = response.read(min(4096, 131073-len(raw)))
                _require(clock() < deadline, "DEADLINE")
                if not chunk:
                    break
                raw.extend(chunk)
                _require(len(raw) <= 131072, "RESPONSE_BOUND")
        return response.status, response_headers, bytes(raw)
    except SearchError:
        raise
    except (TimeoutError, socket.timeout):
        raise SearchError("DEADLINE") from None
    except Exception:
        raise SearchError("NETWORK_ERROR") from None
    finally:
        try:
            try:
                try:
                    if response is not None:
                        response.close()
                finally:
                    if connection is not None:
                        connection.close()
            finally:
                if sock is not None:
                    sock.close()
        except Exception:
            raise SearchError("NETWORK_ERROR") from None


def _unique_pairs(items):
    value = {}
    for key, item in items:
        _require(key not in value, "RESPONSE_FORMAT")
        value[key] = item
    return value


def _normalized_host(host):
    return host.rstrip(".").encode("idna").decode("ascii").lower()


def discovery_results(source: dict, *, now=None, transport=None, clock=time.monotonic) -> dict:
    """Fetch the complete bounded batch before returning candidates to Store."""
    _require(type(source) is dict and source.get("approved") is True, "SOURCE_BINDING")
    descriptor = approval_descriptor(source.get("url"), source.get("provider"))
    _require(all(source.get(k) == value for k, value in descriptor.items()), "SOURCE_BINDING")
    token = os.environ.get("GH_ODY_SEARCH_TOKEN", "")
    _require(re.fullmatch(r"ody_[A-Za-z0-9_-]{8,96}", token) is not None, "TOKEN_UNAVAILABLE")
    now = now or datetime.now(timezone.utc)
    _require(isinstance(now, datetime) and now.tzinfo is not None and now.utcoffset() is not None,
             "CONFIG_INVALID")
    now = now.astimezone(timezone.utc)
    started = clock()
    exchange = transport or _normal_transport
    rows = []
    try:
        for template in QUERY_TEMPLATES:
            _require(clock()-started < 90, "DEADLINE")
            query = template.format(year=now.year, month=calendar.month_name[now.month])
            body = json.dumps({"query": query, "provider": descriptor["provider"], "count": 10},
                              separators=(",", ":")).encode()
            deadline = min(started+90, clock()+20)
            status, headers, raw = exchange(source["url"], body,
                {"Authorization": "Bearer "+token, "Content-Type": "application/json", "Accept": "application/json",
                 "Accept-Encoding": "identity", "Connection": "close"}, deadline=deadline, clock=clock)
            _require(clock() < deadline, "DEADLINE")
            _require(status != 429, "RATE_LIMITED")
            _require(type(status) is int and status == 200, "HTTP_STATUS")
            _require(type(raw) is bytes and len(raw) <= 131072, "RESPONSE_BOUND")
            _require(type(headers) is dict and headers.get("content-type", "").split(";", 1)[0].strip().lower() == "application/json", "RESPONSE_FORMAT")
            _require(headers.get("content-encoding", "identity").lower() in {"", "identity"}, "RESPONSE_FORMAT")
            try:
                value = json.loads(raw, object_pairs_hook=_unique_pairs)
            except (ValueError, UnicodeError):
                raise SearchError("RESPONSE_FORMAT") from None
            _require(type(value) is dict, "RESPONSE_FORMAT")
            _require("error" not in value, "PROVIDER_ERROR")
            _require(value.get("provider") == descriptor["provider"] and type(value.get("results")) is list,
                     "RESPONSE_FORMAT")
            elapsed = value.get("time")
            _require(type(elapsed) in (int, float) and math.isfinite(elapsed) and elapsed >= 0, "RESPONSE_FORMAT")
            results = value["results"]
            _require(0 < len(results) <= 10, "UNKNOWN_EMPTY_PROVIDER_STATUS" if not results else "RESPONSE_BOUND")
            for row in results:
                _require(type(row) is dict and all(type(row.get(k)) is str for k in ("url", "title", "snippet")), "RESPONSE_FORMAT")
                _require(len(row["url"]) <= 4096 and len(row["title"]) <= 512 and len(row["snippet"]) <= 2048, "RESPONSE_BOUND")
                rows.append({key: row[key] for key in ("url", "title", "snippet")})
        candidates, skipped, seen = [], {}, set()
        for row in rows:
            reason, candidate = _classify(row, now)
            if candidate is not None and _normalized_host(urlsplit(candidate.url).hostname) == _normalized_host(urlsplit(source["url"]).hostname):
                reason, candidate = "unsupported-reference", None
            if candidate is not None:
                reference = canonical_url(candidate.url)
                if reference in seen:
                    reason = "duplicate-reference"
                else:
                    seen.add(reference)
                    candidates.append(candidate)
                    continue
            skipped[reason] = skipped.get(reason, 0)+1
        _require(clock()-started < 90, "DEADLINE")
        return {"candidates": candidates, "examined": len(rows), "skipped": skipped,
                "provider": descriptor["provider"], "query_set_version": QUERY_SET_VERSION,
                "query_set_sha256": QUERY_SET_SHA256}
    except SearchError:
        raise
    except Exception:
        raise SearchError("NETWORK_ERROR") from None
    finally:
        token = None
