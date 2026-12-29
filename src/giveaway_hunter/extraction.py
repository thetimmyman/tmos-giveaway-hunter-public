"""Deterministic intake helpers. Extracted text is evidence to review, not trust."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from html import escape
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Literal
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

from .models import Candidate, http_url
from .prizes import prize_category
from .rules import affirmative, required_purchase, sensitive_requests, state_lists
from .timing import closing_date, entry_limit

if TYPE_CHECKING:
    from .ingestion import FeedEntry


NVIDIA_FEED_URL = "https://feeds.feedburner.com/nvidiablog"


@dataclass(frozen=True)
class FeedDiscoveryDecision:
    reason: Literal["entry-announcement", "not-entry-announcement", "winner-result", "closed",
                    "expired", "unsupported-reference", "uncertain"]
    candidate: Candidate | None = None


class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.title: list[str] = []
        self.headings: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._skip = 0
        self._title = False
        self._heading = False
        self._anchor: str | None = None
        self._anchor_text: list[str] = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag in {"script", "style", "noscript", "template"}:
            self._skip += 1
        if self._skip:
            return
        if tag == "br":
            self.text.append("\x01")  # an explicit line break: inline for discovery, a label boundary for extraction
        elif tag in {"p", "div", "li", "h1", "h2", "h3", "section", "article", "tr"}:
            self.text.append("\x02")  # a parsed block boundary, distinct from source whitespace
        if tag == "title":
            self._title = True
        if tag == "h1":
            self._heading = True
        if tag == "a" and values.get("href"):
            self._anchor = values["href"]
            self._anchor_text = []

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript", "template"}:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return
        if tag == "title":
            self._title = False
        if tag == "h1":
            self._heading = False
        if tag == "a" and self._anchor is not None:
            self.links.append((self._anchor, " ".join(self._anchor_text)))
            self._anchor = None
        if tag in {"p", "div", "li", "h1", "h2", "h3", "section", "article", "tr"}:
            self.text.append("\x02")

    def handle_data(self, data):
        if self._skip:
            return
        self.text.append(data)
        if self._title:
            self.title.append(data)
        if self._heading:
            self.headings.append(data)
        if self._anchor is not None:
            self._anchor_text.append(data)


def canonical_url(url: str) -> str:
    """Remove tracking aliases while retaining parameters that identify a draw."""
    parsed = urlsplit(http_url(url))
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if port and not (parsed.scheme == "http" and port == 80 or parsed.scheme == "https" and port == 443):
        host += f":{port}"
    if ":" in (parsed.hostname or ""):
        host = f"[{parsed.hostname}]" + (f":{port}" if port else "")
    query = sorted((key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                   if not key.lower().startswith("utm_") and key.lower() not in {"fbclid", "gclid", "mc_cid", "mc_eid"})
    return urlunsplit((parsed.scheme.lower(), host, parsed.path or "/", urlencode(query), ""))


def dedup_key(candidate: Candidate) -> str:
    """Do not merge independent promotions sharing a sponsor's generic rules."""
    sponsor = candidate.sponsor_domain.strip().lower().removeprefix("www.") or candidate.sponsor.strip().casefold()
    rules = canonical_url(candidate.rules_url) if candidate.rules_url else ""
    draw = candidate.draw_id.strip() if candidate.draw_id else canonical_url(candidate.url)
    # Reused landing pages also host recurring draws; a closing instant distinguishes them.
    deadline = candidate.deadline.astimezone(timezone.utc).isoformat() if candidate.deadline else "unknown-deadline"
    raw = "\x1f".join([sponsor, rules, draw, deadline])
    return hashlib.sha256(raw.encode()).hexdigest()


def _line(pattern: str, text: str) -> str:
    match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
    return re.sub(r"\s+", " ", match.group(1)).strip() if match else ""


def _safe_link(base: str, relative: str) -> str | None:
    try:
        return http_url(urljoin(base, relative))
    except ValueError:
        return None


def extract_candidate(url: str, html: str) -> Candidate:
    """Extract explicit, narrow facts without networking or interpreting page commands.

    No extraction, domain match, or absence of warning text marks a giveaway safe.
    Official rules and the sponsor always require a separate human review.
    """
    http_url(url)
    page = _Page()
    page.feed(html)
    text = "\n".join(line.strip() for line in re.sub(r"[\x01\x02]", "\n", "".join(page.text)).splitlines() if line.strip())
    title = " ".join(page.headings or page.title).strip() or "Untitled giveaway"
    sponsor = _line(r"^\s*(?:sponsor|sponsored by)\s*:\s*([^\n]{1,250})", text)
    rules_url = None
    sponsor_domain = ""
    for href, label in page.links:
        link = _safe_link(url, href)
        if not link:
            continue
        if rules_url is None and re.search(r"\b(?:official\s+rules|sweepstakes\s+rules|giveaway\s+rules|terms\s+(?:and|&)\s+conditions)\b", label, re.I):
            rules_url = link
        if re.fullmatch(r"\s*(?:sponsor(?:\s+website)?|sponsored by\s+.+)\s*", label, re.I):
            sponsor_domain = (urlsplit(link).hostname or "").removeprefix("www.")
    if rules_url is None and re.search(r"^\s*official rules\s*$", text, re.I | re.M):
        rules_url = url
    prize = _line(r"^\s*(?:(?:grand\s+)?prize(?:\s+description)?)\s*:\s*([^\n]{1,1000})", text)
    country_names = [(r"United States(?: of America)?|U\.?S\.?A?\.?", "US"),
                     (r"Canada", "CA"), (r"United Kingdom|UK", "GB"), (r"Australia", "AU"),
                     (r"New Zealand", "NZ")]
    countries: list[str] = []
    for name, code in country_names:
        if affirmative(text, r"\b(?:open\s+(?:only\s+)?to|(?:legal\s+)?residents\s+of)"
                       r"\s+(?:(?:legal\s+)?residents\s+of\s+)?(?:the\s+)?"
                       r"(?:(?:fifty\s+\(50\)|50)\s+)?(?:" + name + r")\b"):
            countries.append(code)
    regions, excluded_regions = state_lists(text)
    if regions and not countries:
        countries.append("US")
    if re.search(r"\b(?:open worldwide|worldwide eligibility)\b", text, re.I) and not re.search(r"\b(?:except|excluding|excluded)\b", text, re.I):
        countries = ["*"]
    ages = {int(m[1] or m[2]) for m in re.finditer(
        r"\b(?:(?:age[ds]?\s+|at least\s+|must be\s+)(\d{1,2})\s*"
        r"(?:years(?:\s+of\s+age)?\s*)?(?:or older|and older|\+|years of age)"
        r"|(\d{1,2})\s+years\s+of\s+age\s+(?:or|and)\s+older\b)", text, re.I)}
    minimum_age = ages.pop() if len(ages) == 1 else None
    arv = re.search(r"\b(?:MSRP|ARV|approximate retail value)\s*(?:of|:|is)?\s*(?:US\s*)?\$\s*([\d,]+(?:\.\d{1,2})?)", text, re.I)
    quantity_match = re.search(r"\b(\d{1,4})\s+(?:identical\s+)?(?:prizes|winners)\b", text, re.I)
    end = closing_date(text)
    limit = entry_limit(text)
    actions: list[str] = []
    for pattern, label in [(r"\b(?:must|required to)\s+(?:subscribe|sign up).{0,50}newsletter", "newsletter subscription"),
                           (r"\b(?:must|required to)\s+follow\b", "social follow"),
                           (r"\b(?:must|required to)\s+(?:download|install).{0,30}app\b", "app installation"),
                           (r"\b(?:must|required to)\s+(?:tag|refer).{0,30}friend", "refer or tag friends")]:
        if affirmative(text, pattern):
            actions.append(label)
    purchase_required = required_purchase(text)
    costs: list[str] = []
    for pattern, label in [(r"\b(?:entry|processing)\s+fee\s*(?:of|:|is)?\s*\$", "entry or processing fee"),
                           (r"\b(?:winner|entrant|you)\s+(?:must|will)\s+pay\s+(?:for\s+)?shipping\b", "shipping charge")]:
        if re.search(pattern, text, re.I):
            costs.append(label)
    category = prize_category(prize, title)
    notes = ["Unverified visible page text; verify the sponsor, official rules, eligibility, and requested actions before preparation"]
    if end.instant is None:
        notes.append("No unambiguous closing time and timezone were found")
    if limit["entry_limit"] is None:
        notes.append("Check the entry limit and reset period in the official rules")
    return Candidate(url=url, title=title, sponsor=sponsor, sponsor_domain=sponsor_domain,
                     rules_url=rules_url, rules_text=text, category=category,
                     prize_description=prize, quantity=int(quantity_match.group(1)) if quantity_match else 1,
                     msrp=float(arv.group(1).replace(",", "")) if arv else None,
                     countries=countries, minimum_age=minimum_age, deadline=end.instant, **limit,
                     regions=regions, excluded_regions=excluded_regions,
                     required_actions=actions, purchase_required=purchase_required, personal_fields=sensitive_requests(text),
                     gambling=bool(re.search(r"\b(?:paid raffle|sports betting|casino wagering)\b", text, re.I)),
                     costs=costs, source_urls=[url], extraction_notes=notes)


def visible(value: str) -> str:
    """Return visible markup text with the original block boundaries."""
    page = _Page()
    page.feed(value)
    page.close()
    # A line break tag stays inside the sentence, and so does the source
    # whitespace right after it; a break that touches a parsed block boundary
    # never erases that boundary.
    text = re.sub(r"(?:\s*\x01)+\s*", " ", "".join(page.text))
    return "\n".join(line.strip() for line in text.replace("\x02", "\n").splitlines() if line.strip())


# --- Product-level terminal admission policy ---------------------
# One shared classifier decides "closed" and "winner-result" for both discovery
# readers. The following rules apply to each source.
# A1: an explicit intake pause ("closed to new entries", whatever reason is
#     stated) closes the promotion for everyone;
# B1/C1: "closed to <people>" with a group, "by"/"from" or possessive qualifier
#     only restricts eligibility and never closes intake; bare people objects do;
# E1: a dated announcement ("on or about February 2, 2030", 02/02/30) is a
#     schedule, and only a completed announcement is a winner result;
# D:  measured ambiguous announcement phrases ("winners announced" followed by
#     an agent, venue or model-number noun phrase, or a modal claim rule) keep
#     each reader's recorded disposition (feed open, search winner-result).
#     Retiring D needs surrounding source copy and contemporaneous entry status.
_TERMINAL_CLOSURE = re.compile(
    r"\b(?:entries\s+(?:(?:are|have(?:\s+been)?)\s+)?(?:(?:now|officially|already)\s+)*closed"
    r"|(?:giveaway|sweepstakes|contest|entry\s+period)\s+"
    r"(?:(?:is|has(?:\s+been)?)\s+)?(?:(?:now|officially|already)\s+)*(?:closed|ended|over)"
    r"|entries\s+are\s+no\s+longer\s+open|no\s+longer\s+accepting\s+entries)\b", re.I)
_ENTRY_OBJECT = re.compile(
    r"(?:(?:all|any|more|new|further|additional)\s+)*"
    r"(entries|entry|submissions|applications|entrants|participants|applicants)\b", re.I)
_PURPOSE_CLOSURE = re.compile(
    r"(?:select|choose|pick|draw|announce|determine)\s+(?:(?:a|the|our)\s+)?winners?\b"
    r"|in\s+order\s+to\b", re.I)
# A colon fragment that begins with a property or restriction marker still
# qualifies the people group; anything else reads as its own clause.
_QUALIFIER_FRAGMENT = re.compile(
    r"\s*(?:\d|under\b|over\b|above\b|below\b|outside\b|within\b|inside\b"
    r"|except\b|excluding\b|not\b|ages?\b|aged\b|residing\b|living\b|working\b|employed\b"
    r"|with\b|without\b|of\b|from\b|by\b|younger\b|older\b)", re.I)
# Passive participles that directly qualify a bare people object without a colon
# ("participants prohibited by law"); kept separate from post-colon qualifiers so
# pre-nominal modifiers before a finite clause ("registered entrants must claim")
# never short-circuit _RESTRICTED_GROUP + _group_has_finite_predicate.
_POST_OBJECT_PARTICIPLE = re.compile(
    r"\s*(?:prohibited|barred|banned|blocked|disqualified|excluded|restricted"
    r"|ineligible|located|based|domiciled|affiliated|associated|related|connected)\b", re.I)
# A locative "in <place>" qualifier directly after a people object ("entrants in
# Quebec", "entrants in the U.S.", "entrants in restricted jurisdictions") —
# never temporal, status, event or discourse idioms ("in the meantime", "in late
# February", "in advance of the drawing", "in order to", "In Review", "In Progress",
# "in the Contest", "IN EFFECT IMMEDIATELY").
_NON_PLACE_IN = (
    r"(?:order|meantime|advance|fact|addition|general|particular|short|summary"
    r"|closing|conclusion|total|turn|case|return|response|light|view|honor|honour"
    r"|celebration|support|memory|time|full|part|early|mid|late|next|last|this"
    r"|review|progress|effect|accordance|compliance|preparation|other|our|that"
    r"|pending|final|winner|winners|process|transit|verification|judging|selection|evaluation|audit"
    r"|contest|giveaway|sweepstakes|draw|drawing|raffle|promotion|campaign"
    r"|event|round|phase|series|error"
    r"|spring|summer|fall|autumn|winter"
    r"|jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?"
    r"|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
    r"|mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?|r)?|fri(?:day)?"
    r"|sat(?:urday)?|sun(?:day)?)"
)
_GEO_UPPER_CODE = (
    r"(?:U\.[SK](?:\.|\b)|(?:USA|US|UK|EU|EEA|UAE|DC|PR|CA|NY|TX|FL|IL|WA|NJ|VA|GA|NC|MI"
    r"|PA|OH|AZ|CO|MN|MO|WI|MD|TN|SC|KY|NV|UT|CT|IA|KS|AR|MS|NE|NM|WV|NH|RI|MT|SD|ND"
    r"|AK|VT|WY|QC|ON|BC|AB|MB|SK|NS|NB|NL|PE|NT|NU|YT|NSW|VIC|QLD|NZ|AU|GB|FR|JP|KR)\b)"
)
_LOCATIVE_IN_PROPER = re.compile(
    rf"\s*[iI][nN]\s+(?:[tT][hH][eE]\s+)?(?!(?i:{_NON_PLACE_IN})\b)"
    rf"(?:{_GEO_UPPER_CODE}|[A-Z][a-z][a-zA-Z-]*\b)")
_LOCATIVE_IN_NOUN = re.compile(
    r"\s*in\s+(?:(?:the|any|certain|some|all|other|eligible|ineligible|participating"
    r"|non-participating|restricted|prohibited|excluded|listed|specified|local)\s+)*"
    r"(?:jurisdictions?|territories|territory|states?|provinces?|countries|country"
    r"|regions?|areas?|locations?|zones?|counties|county|cities|city|markets?)\b", re.I)
# Parenthetical eligibility fragments that still qualify a people object after a
# comma ("entrants, residing in Quebec", "entrants, under 18"), while blocking
# separate clauses (", with winners announced tomorrow", ", in fact...").
_COMMA_ELIGIBILITY_FRAGMENT = re.compile(
    r"\s*(?:except\b|excluding\b|residing\b|living\b|working\b|employed\b|affiliated\b"
    r"|under\s+\d|over\s+\d|below\s+\d|above\s+\d|aged?\b|outside\b"
    r"|from\b|within\b|inside\b|without\b"
    r"|not\s+(?:residents?|eligible|residing|living|working|employed)\b"
    r"|prohibited\b|excluded\b|restricted\b|ineligible\b)", re.I)
# Temporal, notice and attendant-circumstance phrases that look like a "from",
# "within", "without" or "with" qualifier but state when or how intake closes
# for everyone ("from now on", "within 24 hours", "without further notice",
# "with winners announced tomorrow"). Checked before any qualifier, with or
# without a comma, so a separate clause never reads as an eligibility group.
_TIME_UNIT = (
    r"(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|h|days?|weeks?|wks?|fortnights?|months?"
    r"|quarters?|years?|yrs?|moments?)"
)
# A modifier between a count and the unit ("3 business days", "a few short
# minutes") still states elapsed time; without a count ("within business
# hours") it names a schedule window, and a distance unit ("10 miles") never
# states elapsed time.
_TIME_UNIT_MOD = (
    r"(?:(?:business|working|calendar|school|bank|banking|full|short|long|brief|whole|entire"
    r"|more|additional|extra|further|consecutive|remaining|few)\s+){0,3}"
)
# An approximator before the count ("within about 24 hours", "within up to 48
# hours", "within less than a day") still states elapsed time.
_TIME_APPROX = (
    r"(?:(?:about|around|approximately|approx\.?|roughly|nearly|almost|just|only|some"
    r"|under|over|up\s+to|at\s+(?:most|least)|(?:no\s+)?(?:less|more|fewer)\s+than)\s+)?"
)
# Cardinal number words, including hyphenated or spaced compounds ("fifteen",
# "twenty-four", "forty eight"), as well as indefinite counts ("a few", "several").
_CARDINAL_WORD = (
    r"(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)"
    r"(?:[-\s](?:one|two|three|four|five|six|seven|eight|nine)\b)?"
    r"|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen"
    r"|one|two|three|four|five|six|seven|eight|nine|ten|hundred|dozens?(?:\s+of)?|a|an|few|several"
    r"|couple(?:\s+of)?"
    # The calendar reader drops "of", so "a matter hours" counts too.
    r"|half(?:\s+an?\b)?|(?:a\s+)?(?:matter|handful)(?:\s+of)?)"
)
# A count may carry a written fraction ("one and a half hours", "2 and a
# quarter days", "one-and-a-half hours", "one and three quarters hours") or
# a numeric one ("1 1/2 hours").
_COUNT_FRACTION = r"(?:[-\s]+and[-\s]+(?:a|one|three)[-\s]+(?:half|quarters?)\b)"
_TIME_COUNT = (
    rf"(?:(?:\d+(?:\.\d+|\s+[13]/[24](?!\d))?|(?:a\s+)?{_CARDINAL_WORD}){_COUNT_FRACTION}?)"
)
# Department nouns that are also everyday means gerunds ("by training in
# Canada" is a team, "by testing the beta" a method): before an object they
# are a means, elsewhere a passive agent.
_VERBAL_DEPARTMENT = (
    r"(?:training|testing|leasing|lending|banking|trading|mining|hosting|routing|booking|cleaning"
    r"|packaging|printing)"
)
# Department and team nouns name a group of staff ("by marketing", "from the
# marketing team"), never a means gerund or a sign-off.
_ING_DEPARTMENT = (
    r"(?:marketing|engineering|accounting|advertising|recruiting|staffing|consulting|publishing"
    r"|manufacturing|purchasing|billing|shipping|branding|programming|planning|licensing"
    r"|ticketing|catering|housekeeping|merchandising|fundraising|underwriting|receiving|auditing"
    rf"|nursing|sourcing|{_VERBAL_DEPARTMENT})"
)
_DEPARTMENT = (
    rf"(?:{_ING_DEPARTMENT}|sales|design|support|legal|finance|hr|it|product|research|operations"
    r"|ops|security|communications|comms|creative|editorial|social|media|pr|customer|service"
    r"|executive|leadership|management|admin|development|dev|data|analytics|compliance|events"
    r"|partnerships?|growth|retail|logistics|procurement|payroll|qa|web|digital|content|brand)"
)
# A count or a count range ("24-48", "1–2", "two to three", "between 2 and
# 3", "between 1-2", "from 2 to 3", "1.5") before the unit. A "between" or
# "from" range may give its first endpoint a unit of its own ("between 45
# minutes and 1 hour", "from 30 mins. to one hour"); the second endpoint's
# unit then follows the range like a shared one.
# A counted unit may also be the month abbreviation ("1 mo.", "2 mos."),
# which alone ("within MO") is the Missouri code, never a time unit.
_COUNTED_TIME_UNIT = rf"(?:{_TIME_UNIT}|mos?|mths?|qtrs?)"
# After the unit a span may carry its fraction ("an hour and a half") or a
# smaller unit ("one hour and 30 minutes", "2 hrs. & 15 mins."), modified
# ("one hour and 30 extra minutes", "one hour plus 30 minutes"); a span
# lists at most four units ("one day, two hours and 30 minutes"), so the
# tail repeats at most three times.
_COUNT_UNIT_TAIL = (
    rf"(?:{_COUNT_FRACTION}|\s*,?\s*(?:(?:and|&|plus)\s+)?{_TIME_COUNT}\s*(?:-\s*)?{_TIME_UNIT_MOD}"
    rf"{_COUNTED_TIME_UNIT}\b\.?)"
)
# An inverted range or hedge may close the span after its unit ("an hour or
# two", "a day or so", "a week or more", "a minute or two").
_COUNT_UNIT_ALTERNATIVE = (
    r"(?:\s+or\s+(?:two|three|four|five|[2-5]|so|more|longer|less|fewer)\b)"
)
_COUNT_UNIT_TAILS = rf"(?:{_COUNT_UNIT_TAIL}){{0,3}}{_COUNT_UNIT_ALTERNATIVE}?"
_RANGE_START = rf"{_TIME_COUNT}(?:\s*(?:-\s*)?{_TIME_UNIT_MOD}{_COUNTED_TIME_UNIT}\b\.?)?"
_TIME_COUNT_RANGE = (
    rf"(?:between\s+{_RANGE_START}\s*(?:and|&|-{{1,2}}|[–—])\s*{_TIME_COUNT}|from\s+{_RANGE_START}\s+to\s+{_TIME_COUNT}"
    # An unprefixed range may give its first endpoint a unit too ("45 minutes
    # to one hour", "30 mins. - 1 hr."); a unit-bearing endpoint must then be
    # followed by the second count.
    rf"|{_TIME_COUNT}\s*(?:-\s*)?{_TIME_UNIT_MOD}{_COUNTED_TIME_UNIT}\b\.?\s*(?:-{{1,2}}|[–—]|to|or)\s*{_TIME_COUNT}"
    rf"(?=\s*(?:-\s*)?{_TIME_UNIT_MOD}{_COUNTED_TIME_UNIT}\b)"
    rf"|{_TIME_COUNT}(?:\s*(?:-{{1,2}}|[–—]|to|or)\s*{_TIME_COUNT}|\s+(?:through|thru)\s+{_TIME_COUNT})?)"
)
# A distance or course span ("within the last 10 miles of the route", "within
# the next two blocks") is a place restriction, never elapsed time.
_DISTANCE_UNIT = (
    r"(?:miles?|mi|km|kms|kilomet(?:er|re)s?|met(?:er|re)s?|m|feet|foot|ft|yards?|yds?"
    r"|blocks?|stops?|exits?|laps?|stages?|legs?|holes?|kilos?)"
)
# Venue, institution and settlement nouns that a travel time can be measured
# to ("within 30 minutes of our university", "of the hospital").
_TRAVEL_PLACE = (
    r"(?:stores?|venues?|locations?|offices?|shops?|campus(?:es)?|stadiums?|arenas?|branch(?:es)?"
    r"|restaurants?|city|cities|towns?|downtown|headquarters|hq|airports?|stations?|malls?"
    r"|universit(?:y|ies)|colleges?|hospitals?|borders?|studios?|warehouses?"
    r"|clinics?|librar(?:y|ies)|museums?|theat(?:er|re)s?|plazas?|depots?)"
)
# Place nouns that also head ordinary event or schedule phrases ("the site
# relaunch", "the school semester", "the park's reopening") only name a place
# when the phrase ends there or continues with a preposition or conjunction.
_TRAVEL_PLACE_BARE = (
    r"(?:schools?|parks?|facilit(?:y|ies)|sites?|bases?|hubs?|cent(?:er|re)s?)"
    r"(?=\s*(?:$|[.,;:!?)\]]|(?:in|on|at|of|near|and|or|only|area|grounds|where|for|to)\b))"
)
# Event nouns shared by the event grammar and the landmark exclusion: a
# multi-word name ending in one ("the Homecoming Dance", "the Senior Prom",
# "the Awards Banquet") is an occasion, never a landmark. The venue and named
# event grammars (_VENUE_EVENT_WORD, _NAMED_EVENT_WORD) only use nouns listed
# here, which a drift test checks.
_EVENT_NOUN = (
    r"(?:dance|prom|ball|banquet|party|mixer|reunion|rally|ceremony|parade|festival|fest|gala"
    r"|concert|show|tournament|marathon|race|walk|run|expo|fair|summit|forum|conference"
    r"|convention|symposium|workshop|seminar|webinar|briefing|orientation|graduation"
    r"|commencement|convocation|induction|premiere|opening|reopening|closing|closure|finale"
    r"|kickoff|kick-off|launch|relaunch|release|drop|sale|auction|showcase|lighting|musical"
    r"|recital|screening|matinee|performance|vigil|fireworks|countdown|exhibition|reception"
    r"|registration|check-in|fundraiser|competition|carnival|meetup|hackathon|playoff"
    r"|championship|homecoming|anniversary|celebration|game|match|keynote|deadline|cutoff"
    r"|cut-off|event|visit|tour|update|redesign|announcement|maintenance|outage|draw|drawing"
    r"|raffle|semester|term|year|season)"
)
# A place noun that modifies an event ("within 24 hours of the store opening",
# "of the stadium's reopening") dates the closure rather than naming a place.
_PLACE_EVENT_WORD = (
    r"(?:launch(?:es)?|relaunch(?:es)?|opening|reopening|closing|closure|event|sale|visit|tour"
    r"|game|match|show|ceremony|release|update|redesign|announcement|maintenance|outage"
    r"|anniversary|party|celebration|going|semester|term|year|season|graduation|commencement"
    r"|convocation|deadline|draw|drawing|raffle|premiere|finale|reunion|homecoming|orientation)"
)
# The event may follow a modifier run inside the venue phrase ("the
# university music festival", "the university's annual student music
# festival", "the university's 10th anniversary"), ordinals included; a
# function word ends the phrase ("our store this season", "the venue in June").
_VENUE_EVENT_WORD = (
    rf"(?:{_PLACE_EVENT_WORD}|fairs?|festivals?|fests?|galas?|concerts?|conferences?|expos?"
    r"|fundraisers?|tournaments?|competitions?|exhibitions?|recitals?|performances?|carnivals?"
    r"|parades?|fireworks|banquets?|dances?|prom|meetups?|hackathons?|summits?|playoffs?"
    r"|showcases?|championships?)"
)
# The event noun must end the venue phrase: "the downtown concert hall" or
# "the university conference room" still names a place. Only a noun that is
# always a place may follow after up to two more words ("the stadium's game
# day parking lot"); one that also names an event or a phase ("open house",
# "group stage", "main stage set") must follow the event noun directly, and a
# preposition ("festival in Central Park") keeps the event reading.
_EVENT_PLACE_ONLY = (
    rf"(?:{_TRAVEL_PLACE}|halls?|rooms?|trailheads?|grounds?|buildings?|cent(?:er|re)s?|lots?"
    r"|tents?|pavilions?|rinks?|pools?|gyms?|auditoriums?|amphitheat(?:er|re)s?|complex(?:es)?"
    r"|routes?|parking|desks?|counters?|booths?|kiosks?|box(?:es)?|lobb(?:y|ies)|entrances?|floors?"
    r"|zones?|points?)"
)
_EVENT_PLACE_AMBIGUOUS = (
    r"(?:studios?|sites?|parks?|spaces?|areas?|stages?|houses?|courts?|fields?|bowls?)"
)
# A function word ends the modifier run unless it opens a hyphenated
# compound ("in-person", "after-school", "all-star").
_EVENT_MODIFIER_STOP = (
    r"(?!(?:of|in|on|at|to|for|from|near|by|with|and|or|but|the|a|an|this"
    r"|that|these|those|next|last|every|each|during|until|till|before|after|where|when|while"
    r"|only|our|your|their|its)\b(?![-\u2010\u2011]))"
)
_EVENT_NOT_PLACE = (
    rf"(?![-\s]+(?:{_EVENT_PLACE_ONLY}|{_EVENT_PLACE_AMBIGUOUS})\b"
    rf"|[-\s]+(?:(?!(?:of|in|on|at|to|for|from|near|by|with|and|or|the|a|an)\b)[a-z]+[-\s]+){{1,2}}"
    rf"{_EVENT_PLACE_ONLY}\b)"
)
_PLACE_EVENT_TAIL = (
    rf"(?:['’]s)?(?:[-\s]+{_EVENT_MODIFIER_STOP}(?:\d{{1,3}}(?:st|nd|rd|th)\b|[a-z]+)){{0,4}}[-\s]+"
    rf"{_VENUE_EVENT_WORD}\b{_EVENT_NOT_PLACE}"
)
# A capitalized holiday, shopping or calendar event ("Cyber Monday", "Black
# Friday", "Boxing Day", "Super Bowl Sunday", "New Year's") is a date, never a
# place, so elapsed time measured from it still closes intake.
_CAPITALIZED_EVENT = (
    r"(?:(?-i:[A-Z])[A-Za-z'\u2019.-]*\s+){0,3}"
    r"(?i:(?:mon|tues|wednes|thurs|fri|satur|sun)day|day|eve|weekend|week|super\s+bowl|christmas"
    r"|thanksgiving|halloween|easter|hanukkah|diwali|kwanzaa|new\s+year(?:['\u2019]s)?|holidays?"
    r"|sale|festival|launch|premiere|finale|keynote|showcase)\b"
    # An edition numeral or year after the event ("Super Bowl LX", "Black
    # Friday 2030") still names the event.
    r"(?:\s+(?-i:[IVXLC]+|\d{4})(?![A-Za-z0-9'\u2019.-]))?"
    # A timezone after the event ("Cyber Monday EST") still dates it; any other
    # capitalized word ("Sunday River") continues a place name.
    r"(?!\s+(?!(?-i:(?:[ECMPA][SD]?T|AE[SD]T|AK[SD]T|NZ[SD]T|N[SD]T|[CWE]ES?T|UTC|GMT|BST|IST|JST"
    r"|KST|HST)\b))(?-i:[A-Z]))"
)
# A named venue's own event ("Stanford University's 10th anniversary", "Lake
# Arena's annual festival") dates the closure like "the university's 10th
# anniversary"; the bare name ("of Stanford University") or a place it owns
# ("Stanford University's campus") stays a travel destination. Without the
# possessive the name may still modify its event directly ("Stanford
# University graduation", "the University of California spring commencement"):
# up to two lowercase modifiers, then an occasion noun that only names an
# event (never "year", "season" or "tour", which also follow a plain place:
# "Portland year-round"). The occasion noun is lowercase there: a
# capitalized one ("Breckenridge Summit", "Paris Expo") ends a place name.
#
# A proper name runs over capitalized words joined by spaces, a comma, an
# ampersand or lowercase name connectors ("the University of California, Los
# Angeles", "the Museum of Modern Art", "Barnes & Noble"), up to eight words.
# Connectors are lowercase and name words capitalized, so every split is unique.
_PROPER_NAME_WORD = r"(?-i:[A-Z])[A-Za-z.&-]*"
_PROPER_NAME_LINK = (
    r"(?:,?\s+(?:(?-i:of|at|in|for|and|on|upon|the|de|la|le|del|der|du|des|di|da|von|van|y)\s+"
    r"|&\s+){0,2})"
)
_NAMED_EVENT_WORD = (
    r"(?:graduations?|commencements?|convocations?|anniversar(?:y|ies)|festivals?|fests?|galas?"
    r"|ceremon(?:y|ies)|conferences?|tournaments?|homecomings?|openings?|reopenings?|launch(?:es)?"
    r"|finales?|expos?|symposi(?:um|a)|concerts?|games?|match(?:es)?|parades?|celebrations?|shows?"
    r"|premieres?|reunions?|fairs?|championships?|summits?|playoffs?|banquets?|fundraisers?|recitals?"
    # Scheduled sessions and releases ("Stanford University freshman
    # orientation", "Acme spring product release") date the closure too; a
    # hyphenated compound ("the Main Street drop-off") stays a place noun.
    r"|orientations?|registrations?|check-ins?|briefings?|inductions?|keynotes?|workshops?"
    r"|seminars?|webinars?|kick-?offs?|receptions?|showcases?|auctions?|sales?|drops?"
    r"|releases?"
    # A named body's own time limit ("Stanford University application
    # deadline", "Acme enrollment window") dates the closure too; a window
    # or period needs a scheduling modifier, since "ticket window" or
    # "service window" is a place.
    r"|deadlines?|cut-?offs?|(?:application|enrol?lment|registration|entry|submission|voting"
    r"|nomination|admissions?|booking|sign-?up|grace|filing|bidding|claim|open|redemption"
    r"|promotion(?:al)?|contest|giveaway|sweepstakes)[-\s]+(?:windows?|periods?))(?!-)"
)
# Up to four lowercase modifiers may precede the event noun ("Stanford
# University annual new student orientation"), the same budget as the
# possessive form.
_NAMED_EVENT_MODIFIERS = 4
# After an institution or venue head ("Stanford University", "Lincoln
# Center") the event may be title-cased too ("Stanford University New Student
# Orientation", "Stanford University Graduation"): up to four capitalized
# modifiers, then a capitalized event noun. Without such a head a capitalized
# occasion noun ("Breckenridge Summit", "Paris Expo") still ends a place name.
_INSTITUTION_HEAD_END = (
    r"(?:(?<=University)|(?<=College)|(?<=School)|(?<=Institute)|(?<=Academy)|(?<=Hospital)"
    r"|(?<=Center)|(?<=Centre)|(?<=Museum)|(?<=Arena)|(?<=Stadium))"
)
_TITLED_EVENT_TAIL = (
    rf"{_INSTITUTION_HEAD_END}(?:\s+(?-i:[A-Z][a-z]*(?:-[A-Za-z]+)*|\d{{1,3}}(?:st|nd|rd|th)\b)){{0,{_NAMED_EVENT_MODIFIERS}}}"
    # The event word must end the proper name: a further capitalized word
    # ("Kennedy Space Center Launch Pad", "Mercy Hospital Gala Ballroom")
    # makes it a modifier of a place.
    rf"\s+(?=(?-i:[A-Z])){_NAMED_EVENT_WORD}\b(?![-\s]+(?-i:[A-Z])){_EVENT_NOT_PLACE}"
)
_NAMED_EVENT_TAIL = (
    rf"(?:['\u2019]s{_PLACE_EVENT_TAIL}"
    rf"|(?:[-\s]+{_EVENT_MODIFIER_STOP}(?-i:\d{{1,3}}(?:st|nd|rd|th)\b|[a-z]+)){{0,{_NAMED_EVENT_MODIFIERS}}}"
    rf"[-\s]+(?-i:{_NAMED_EVENT_WORD})\b{_EVENT_NOT_PLACE}|{_TITLED_EVENT_TAIL})"
)
_PROPER_NAME_CONTINUATION = rf"(?:{_PROPER_NAME_LINK}{_PROPER_NAME_WORD}){{1,7}}"
# After a capitalized place noun and its name ("the University of Michigan",
# "the City of New York") a capitalized ceremony or gathering ending the name
# ("... Commencement", "... Marathon", "... Gala") dates the closure. Nouns
# that also end place names ("River Walk", "Boat Launch", "Bull Run", "Horse
# Guards Parade", "Four Seasons") stay out.
_TITLED_EVENT_NOUN = (
    r"(?:graduation|commencement|convocation|ceremony|gala|festival|fest|concert|marathon"
    r"|tournament|championship|conference|convention|symposium|expo|banquet|prom|reunion"
    r"|homecoming|orientation|induction|premiere|recital|fundraiser|auction|carnival|celebration"
    r"|reception|workshop|seminar|briefing|kickoff|kick-off|finale|anniversary|hackathon"
    r"|keynote|webinar|screening|matinee|vigil|fireworks|countdown)"
)
_TITLED_EVENT_END = (
    rf"\s+(?=(?-i:[A-Z]))(?:[A-Za-z&]+-)*(?i:{_TITLED_EVENT_NOUN})s?(?![A-Za-z&'\u2019-])"
    r"(?!,?\s+(?-i:[A-Z]))"
)
_NAMED_VENUE_EVENT = (
    rf"{_PROPER_NAME_WORD}(?:{_PROPER_NAME_LINK}{_PROPER_NAME_WORD}){{0,7}}{_NAMED_EVENT_TAIL}"
)
# Without a count only a linear distance unit ("the last mile", "the next
# block") marks a place; "the next stage" or "the last leg" may be a phase.
_LINEAR_DISTANCE_UNIT = r"(?:miles?|km|kilomet(?:er|re)s?|met(?:er|re)s?|blocks?|yards?|feet|foot)"
# Travel time to a place ("within 30 minutes of our store", "within a day's
# drive") is a distance restriction, not elapsed time.
# A dotted place abbreviation ("D.C.", "L.A.", "N.Y.C.", "the U.S.") is a
# travel destination only when the phrase ends with it; any other dotted
# acronym ("A.M.", "R.S.V.P.") or one that modifies an event ("the U.S. Open",
# "the U.S. election") dates the closure.
_DOTTED_PLACE = (
    r"(?:D\.C|L\.A|N\.Y(?:\.C)?|S\.F|U\.S(?:\.A)?|U\.K|N\.J|N\.Z|P\.R|B\.C|U\.A\.E)\b\.?"
    r"(?=\s*(?:$|[,;:)\]]|(?i:area|metro|region|and|or|only)\b))"
)
# A definite landmark or place name ("the Eiffel Tower", "the Empire State
# Building", "the Statue of Liberty", "the Las Vegas Strip") is a travel
# destination: a proper name with a capitalized landmark head, continued
# after the head only through a lowercase connector ("the Eiffel Tower in
# Paris"). A capitalized word right after the head ("the Kennedy Center
# Honors") or an event after the whole name ("the Eiffel Tower light show",
# "the Hall of Fame induction", "the White House's annual gala") dates the
# closure, and a name with no landmark head ("the Super Bowl", "the U.S. Open", "the Grand
# Final") stays an event.
_LANDMARK_HEAD = (
    r"(?:Towers?|Building|Bridge|House|Statue|Canyon|Strip|Park|Square|Mall|Plaza|Museum"
    r"|Gardens?|Zoo|Airport|Station|Terminal|Pier|Boardwalk|Beach|Lake|River|Mountains?|Falls"
    r"|Coast|Bay|Harbou?r|Islands?|Valley|Hills?|Palace|Castle|Cathedral|Monument|Memorial"
    r"|Capitol|Pentagon|Arena|Stadium|Coliseum|Colosseum|Dome|Hall|Library|Campus|Village"
    r"|Avenue|Boulevard|Street|Highway|Wall|Gate|Center|Centre|Needle|Arch|Pyramids?|Tunnel"
    r"|Dam|Lighthouse|Observatory|Aquarium|Fort|Base|Peaks?|Glacier|Desert|Forest|Woods"
    r"|Shore|Peninsula|Basin|Delta|Gorge|Ridge|Outback|Strait|Cave)"
)
# Plural, regional and coastal or upland heads ("the Florida Keys", "the
# Great Plains", "the Scottish Highlands", "the Outer Banks", "the Norfolk
# Broads", "the Yorkshire Dales", "the Great Lakes") name a place only after
# plain name words: a connector before the head ("the Festival of the Lakes",
# "the Duel in the Dunes", "the Rumble in the Marsh") makes an event title.
_REGION_HEAD = (
    r"(?:Keys|Plains|Shores|Beaches|Everglades|Badlands|Highlands|Lowlands|Midlands|Wetlands|Lakes"
    r"|Banks|Shoals|Reefs|Bluffs|Cliffs|Dunes|Flats|Barrens|Marsh(?:es)?|Swamps?|Coves|Inlets"
    r"|Straits|Narrows|Reaches|Spurs|Buttes|Mesas|Canyons|Glades|Moors|Fens|Downs|Wolds|Dales"
    r"|Fells|Broads|Isles|Caves|Hollows"
    # Mountain ranges and archipelagos named by a plural ("the Canadian
    # Rockies", "the Swiss Alps", "the Outer Hebrides", "the Bahamas").
    r"|Rockies|Alps|Andes|Appalachians|Himalayas|Pyrenees|Ozarks|Smokies|Catskills|Berkshires"
    r"|Adirondacks|Sierras|Cascades|Poconos|Cotswolds|Hebrides|Orkneys|Bahamas|Maldives|Antilles"
    r"|Azores|Canaries|Balkans|Baltics|Dolomites|Carpathians|Urals|Pennines|Grampians|Cyclades"
    r"|Philippines|Seychelles|Hamptons)"
)
# The whole name must be read and must end the phrase: any other word after
# it ("the Wall Street deadline", "the Central Park marathon", "the Navy Pier
# fireworks") may name an event, so only an end of phrase, a coordinator,
# "near", "area", a travel mode ("by car", "via the metro", "on foot"), a
# parenthesis or a place-only noun ("the Eiffel Tower parking lot") keeps the
# place reading.
_PLACE_NAME_END = (
    rf"(?=\s*(?:$|[.,;:!?()\]]|(?:and|or|near|only|area|where|in|by|via|from|on\s+foot)\b"
    rf"|{_EVENT_PLACE_ONLY}\b))"
)
# A well-known landmark named by one word after "the" ("the Louvre", "the
# Kremlin", "the Vatican") is a travel place too when the phrase ends there.
# The list is closed: an open capitalized word ("the Promotion", "the
# Purchase", "the Inauguration", "the Draft") may be a defined term or an
# event, so it still dates the closure.
_SINGLE_WORD_LANDMARK = (
    r"the\s+(?-i:Louvre|Colosseum|Coliseum|Parthenon|Kremlin|Strip|Pentagon|Acropolis|Vatican"
    r"|Alhambra|Prado|Uffizi|Hermitage|Reichstag|Pantheon|Alamo|Smithsonian|Guggenheim|Rijksmuseum"
    r"|Presidio|Embarcadero|Bund|Shard|Duomo|Capitol|Mall|Eye|Gherkin|Sphere"
    # Districts, boroughs and regions named with "the" ("the Bronx", "the
    # Loop", "the Hamptons", "the Cotswolds", "the Hague").
    r"|Bronx|Loop|Mission|Castro|Heights|Marina|Valley|Keys|Hamptons|Berkshires|Catskills|Rockies"
    r"|Smokies|Everglades|Bay|Hague|Strand|Midlands|Cotswolds|Highlands|Ozarks|Poconos|Adirondacks"
    r"|Badlands|Rockaways|Riviera|Algarve)"
    rf"(?![A-Za-z&'\u2019-]){_PLACE_NAME_END}"
)
# A definite name of two or more capitalized words that ends the phrase ("the
# London Eye", "the Sydney Opera House", "the Golden Gate") is a landmark
# whatever its head noun, unless its last word names an occasion, a defined
# term or a count ("the U.S. Open", "the Super Bowl", "the Kremlin Cup", "the
# Grand Final", "the Final Four") or is a plural, which mostly names an event
# ("the Golden Globes", "the Highland Games", "the Academy Awards"; a plural
# landmark head such as "the Twin Towers" takes _LANDMARK_NAME). A lowercase
# word after the name ("the Wall Street deadline") fails _PLACE_NAME_END.
_OCCASION_HEAD = (
    rf"(?:{_EVENT_NOUN}|open|bowl|cup|classic|series|prix|derby|marathon|race|run|walk|ride|tour|festival|fest"
    r"|expo|show|fair|gala|summit|conference|convention|con|forum|symposium|workshop|webinar"
    r"|seminar|hackathon|jam|bash|carnival|jamboree|rally|regatta|rodeo|stakes|slam|final"
    r"|semifinal|challenge|championship|competition|tournament|invitational|playoff|match|game"
    r"|trophy|league|season|draft|combine|showdown|week|weekend|day|night|eve|year|month|hour"
    r"|holiday|break|term|semester|quarter|round|stage|leg|edition|episode|broadcast|stream"
    r"|livestream|telethon|countdown|sale|launch|premiere|finale|keynote|showcase|draw|drawing"
    r"|reveal|unveiling|debut"
    r"|raffle|lottery|giveaway|contest|sweepstakes|promotion|offer|deal|event|ceremony"
    r"|celebration|parade|concert|ball|party|reunion|homecoming|orientation|graduation"
    r"|commencement|convocation|election|primary|caucus|debate|session|hearing|meeting|release"
    r"|update|announcement|opening|reopening|closing|auction|drop|jubilee|anniversary"
    r"|centennial|bicentennial|coronation|inauguration|deadline|cutoff|period|window|kickoff"
    r"|kick-off|(?:mon|tues|wednes|thurs|fri|satur|sun)day|christmas|thanksgiving|halloween"
    r"|easter|hanukkah|diwali|kwanzaa|one|two|three|four|five|six|seven|eight|nine|ten|eleven"
    r"|twelve|thirteen|fourteen|fifteen|sixteen|twenty|hundred|thousand"
    # Calendar and schedule terms ("the Kickoff Date", "the Contest End") and
    # one-off occasions ("the Holiday Special", "the Solar Eclipse").
    r"|date|time|end|start|begin|beginning|close|phase|selection|notification|verification"
    r"|confirmation|fulfil?lment|qualifier|special|hunt|eclipse|solstice|equinox|direct|signing"
    r"|vote|tally|count|recount|review|audit|cycle|run-off|runoff|morning|afternoon"
    r"|evening|weekender|sprint|crawl|cruise|trek|meetup|mixer|social|luncheon"
    r"|brunch|dinner|lunch|breakfast|feast|picnic|barbecue|bbq|cookout|potluck|fundraiser"
    r"|benefit|telecast|address|speech|briefing|presentation|demo|demonstration"
    # Game-day moments, game and product releases and one-off spectacles
    # ("the Home Opener", "the Final Whistle", "the Open Beta", "the Royal
    # Wedding", "the Grand National", "the Blood Moon", "... Night Live").
    r"|opener|pitch|bell|whistle|buzzer|horn|half|call|tipoff|tip-off|faceoff|face-off|beta|alpha"
    r"|access|test|playtest|reset|maintenance|restock|patch|expansion|wipe|wedding|national"
    r"|madness|moon|live"
    # Performances, sales and spectacles ("the Christmas Tree Lighting", "the
    # Spring Musical", "the VIP Pre-Sale", "the Candlelight Vigil").
    r"|lighting|musical|presale|play|recital|screening|matinee|performance|vigil|march|fireworks"
    r"|singalong|sing-along|panto|pantomime|revue|gig|tasting|induction)"
)
# A name word that is not an occasion noun, a hyphenated compound read by its
# last part ("Pre-Sale").
_NOT_OCCASION_WORD = rf"(?!(?:[A-Za-z&]+-)*(?i:{_OCCASION_HEAD})(?![A-Za-z&'\u2019-]))"
_LANDMARK_NAME = (
    rf"the\s+(?:(?:{_PROPER_NAME_WORD}{_PROPER_NAME_LINK}){{0,7}}(?-i:{_LANDMARK_HEAD})"
    rf"|(?:{_PROPER_NAME_WORD}\s+){{0,7}}(?-i:{_REGION_HEAD}))(?![A-Za-z&-])"
    # After the head the name continues only through a lowercase connector
    # ("the Statue of Liberty", "the Eiffel Tower in Paris").
    rf"(?:\s+(?-i:of|in|at|on|de|la|du|del|des|di|da|von|van)\s+(?:(?-i:the)\s+)?"
    # An occasion ending a longer "of" name ("the Hall of Fame Induction")
    # dates the closure; a one-word name is the landmark's own ("the Museum
    # of Play", "the House of Dance").
    rf"(?:(?:{_PROPER_NAME_WORD}{_PROPER_NAME_LINK}){{1,5}}{_NOT_OCCASION_WORD})?{_PROPER_NAME_WORD})?"
    rf"(?![A-Za-z&-])"
    # The whole name must be read and must end the phrase (_PLACE_NAME_END).
    rf"(?!{_PROPER_NAME_LINK}{_PROPER_NAME_WORD}){_PLACE_NAME_END}"
)
# "Opera", "Ballet" and "Cabaret" name a company or venue ("the Vienna State
# Opera", "the Bolshoi Ballet") unless a season or occasion word modifies them
# ("the Spring Opera", "the Holiday Ballet", "the Student Cabaret").
_PERFORMANCE_OCCASION = (
    r"(?:(?:spring|summer|fall|autumn|winter|holiday|christmas|easter|halloween|student|school"
    r"|senior|junior|youth|kids|children['\u2019]s|family|gala|benefit|charity|outdoor|free"
    r"|matinee|evening|midsummer|nutcracker)\s+(?:opera|ballet|cabaret))"
    # It must end the name: "the Youth Ballet Academy" is a place.
    r"(?![A-Za-z&'\u2019-])(?!\s+(?-i:[A-Z]))"
)
# Official rules capitalize their defined terms ("the Promotion End Date",
# "the Drawing Date", "the Winner Selection"); a name with any such word is a
# defined term, never a landmark.
_RULES_TERM = (
    r"(?:promotions?|promotional|sweepstakes|contests?|giveaways?|entry|entries|prizes?|winners?"
    r"|drawings?|draws?|claims?|official|random|eligibility|redemption|submissions?|registration"
    r"|voting|nominations?|offers?|sponsors?|participants?|entrants?|rules|terms|program|campaign"
    # A schedule or sequence word anywhere in the name ("the First Pitch",
    # "the Season Reset", "the Weekly Restock", "the March Madness") marks an
    # occasion too.
    r"|first|second|third|fourth|final|last|early|opening|closing|season|seasonal|weekly|daily"
    r"|monthly|annual|yearly|server|january|february|march|april|june|july|august|september"
    r"|october|november|december)"
)
_MULTI_WORD_LANDMARK = (
    rf"the\s+(?!(?:{_PROPER_NAME_WORD}\s+){{0,4}}(?i:{_RULES_TERM})(?![A-Za-z&'\u2019-]))"
    rf"(?!(?:{_PROPER_NAME_WORD}\s+){{0,3}}(?i:{_PERFORMANCE_OCCASION}))"
    rf"(?:{_PROPER_NAME_WORD}\s+){{1,4}}"
    # A hyphenated compound is read by its last part ("the VIP Pre-Sale").
    rf"{_NOT_OCCASION_WORD}"
    # An acronym or a Roman numeral ending the name ("the Apple WWDC", "the
    # Super Bowl LX") names an event edition, never a landmark.
    rf"(?!(?-i:[A-Z]{{2,}}|[IVXLC]+)(?![A-Za-z&'\u2019.-]))"
    rf"(?-i:[A-Z])[A-Za-z&-]*(?<![^sS][sS])(?![A-Za-z&'\u2019.-]){_PLACE_NAME_END}"
)
# An architectural, geographic or administrative head right after "the" with
# an "of" name, plural ("the Houses of Parliament", "the Cliffs of Moher") or
# singular ("the District of Columbia", "the Isle of Skye", "the Palace of
# Westminster"), names one landmark or place. Only this exact shape counts, so
# a head inside an event name ("the Festival of Lakes", "the Open Houses")
# stays an event; an event noun is never a head ("the Festival of Lights",
# "the Battle of Britain"); and the name's last word must not be an occasion
# ("the Houses of Parliament Reopening", "the Halls of Fame Induction").
_PLURAL_LANDMARK_HEAD = (
    r"(?:Houses|Halls|Cliffs|Caves|Gardens|Palaces|Castles|Temples|Tombs|Baths|Springs|Steps"
    r"|Walls|Gates|Lakes|Rivers|Ruins|Rocks|Fjords|Lochs|Dunes|Rapids|Falls|Pillars|Towers)"
)
_SINGULAR_LANDMARK_HEAD = (
    r"(?:District|City|Town|Village|County|Province|Territory|Commonwealth|Republic"
    r"|Kingdom|Isle|Island|Bay|Gulf|Strait|Cape|Port|Bridge|Tower|Palace|Castle|Cathedral"
    r"|Basilica|Temple|Shrine|Museum|Library|University|College|School|Institute|Hospital"
    r"|Cent(?:er|re)|Hall|House|Arch|Wall|Gate|Square|Park|Garden)"
)
def _of_landmark_name(head: str, plural_name: bool) -> str:
    """Pattern for "the <Head> of <Name>" ending the phrase; ``plural_name``
    lets the name end in a plural ("the Commonwealth of Massachusetts")."""
    return (
        rf"the\s+(?-i:{head})\s+(?-i:of)\s+(?:(?-i:the)\s+)?"
        # The name runs through name connectors ("the University of California,
        # Los Angeles") and must be read whole: a longer name owning an event
        # ("... Los Angeles's 10th anniversary") is not this landmark.
        rf"(?:{_PROPER_NAME_WORD}{_PROPER_NAME_LINK}){{0,3}}"
        rf"{_NOT_OCCASION_WORD}"
        # An acronym or a Roman numeral names an edition ("the Gates of Fire III").
        rf"(?!(?-i:[A-Z]{{2,}}|[IVXLC]+)(?![A-Za-z&'\u2019.-]))"
        rf"{_PROPER_NAME_WORD}{'' if plural_name else '(?<![^sS][sS])'}(?![A-Za-z&'\u2019-])"
        rf"(?!{_PROPER_NAME_LINK}{_PROPER_NAME_WORD}){_PLACE_NAME_END}"
    )


# A plural head keeps a singular last name word, since a plural there mostly
# names an event; a singular head may take a plural name ("the Commonwealth
# of Massachusetts", "the Republic of the Philippines").
_US_STATE = (
    r"(?:Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|Florida|Georgia"
    r"|Hawaii|Idaho|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts"
    r"|Michigan|Minnesota|Mississippi|Missouri|Montana|Nebraska|Nevada|New\s+Hampshire|New\s+Jersey"
    r"|New\s+Mexico|New\s+York|North\s+Carolina|North\s+Dakota|Ohio|Oklahoma|Oregon|Pennsylvania"
    r"|Rhode\s+Island|South\s+Carolina|South\s+Dakota|Tennessee|Texas|Utah|Vermont|Virginia"
    r"|Washington|West\s+Virginia|Wisconsin|Wyoming|Israel|Qatar|Kuwait|Palestine|Eritrea|Libya)"
)
# "The State of <Name>" is a place only for a state or country name ("the
# State of Texas"); otherwise it titles an address, a keynote, a game or a
# condition ("the State of the Union", "the State of Unreal", "the State of
# Decay").
_PLURAL_LANDMARK_NAME = (
    rf"(?:{_of_landmark_name(_PLURAL_LANDMARK_HEAD, False)}"
    rf"|{_of_landmark_name(_SINGULAR_LANDMARK_HEAD, True)}"
    rf"|the\s+(?-i:State\s+of\s+{_US_STATE})(?![A-Za-z&'\u2019-])"
    rf"(?!{_PROPER_NAME_LINK}{_PROPER_NAME_WORD}){_PLACE_NAME_END})"
)
# A country or territory named with "the" ("the United States", "the
# Netherlands", "the Cayman Islands") is a travel destination when the phrase
# ends there. The list is closed because most such names are plural, which
# the open landmark grammars read as events ("the Golden Globes"); a word
# after the name ("the United States Grand Prix") still dates the closure.
_DEFINITE_COUNTRY_NAMES = (
    "United States of America", "United States", "United Arab Emirates", "United Kingdom",
    "Netherlands", "Philippines", "Czech Republic", "Dominican Republic", "Central African Republic",
    "Bahamas", "Maldives", "Seychelles", "Comoros", "Gambia", "Marshall Islands", "Solomon Islands",
    "Cayman Islands", "Virgin Islands", "British Virgin Islands", "Canary Islands", "Falkland Islands",
    "Faroe Islands", "Channel Islands", "Cook Islands", "Turks and Caicos Islands")
# The undotted codes of the same names ("the US", "the USA", "the UK", "the
# EU", "the UAE") are travel destinations on the same terms; a following
# capitalized word ("the US Open") still names an event.
_DEFINITE_COUNTRY_CODES = ("USA", "US", "UK", "EU", "UAE")
_DEFINITE_COUNTRY = (
    rf"the\s+(?-i:{'|'.join(name.replace(' ', r'\s+') for name in _DEFINITE_COUNTRY_NAMES + _DEFINITE_COUNTRY_CODES)})"
    rf"(?![A-Za-z&'\u2019-])(?!{_PROPER_NAME_LINK}{_PROPER_NAME_WORD}){_PLACE_NAME_END}"
)
# An abbreviated unit keeps its period ("within 30 mins. of our store", "2
# hrs. from the venue").
# A numbered place ("Terminal II", "Building IV", "Lot XI") or the Virgin
# Islands code ("St. Thomas VI") keeps its numeral.
_NUMBERED_PLACE_HEADS = (
    "Building", "Terminal", "Lot", "District", "Section", "Tower", "Gate", "Hall", "Wing", "Block", "Zone",
    "Ward", "Level", "Unit", "Phase", "Station", "Camp", "Site", "Area", "Sector", "Floor", "Pier", "Plaza",
    "Route", "Highway", "Hwy", "Interstate", "Exit", "Platform", "Room", "Suite", "Dock", "Hangar",
    "Pavilion", "Court", "Field", "Track", "Door", "Entrance", "Junction", "Precinct", "Studio", "Store",
    "Road", "Rd", "Street", "Avenue", "Lane", "Bay", "Berth", "Apartment", "Apt", "Mile", "Line")
_NOT_NUMBERED_PLACE = "".join(rf"(?<!{head}\s)" for head in _NUMBERED_PLACE_HEADS)
_EDITION_NUMERAL = (
    _NOT_NUMBERED_PLACE
    + r"(?-i:(?!VI\b)(?=[IVXLC]{2,}\b)C{0,3}(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3}))"
)
# An Arabic edition number or year names an event edition only after a
# brand-shaped name word, one with an inner capital ("WrestleMania 40",
# "TwitchCon 2025") or a capitalized hyphenated compound ("Comic-Con 2025").
# After a plain capitalized word a number is a place: a numbered place
# ("Terminal 2", "Route 66", "Area 51"), a postcode ("Sydney 2000", "Vienna
# 1010"), a district ("Dublin 2") or an address ("Hauptstrasse 5"). A longer
# number or a decimal is never an edition.
#
# A street name is a place whatever its shape: a compound ending in a street
# word ("Karl-Marx-Strasse 5", "Martin-Luther-King-Avenue 5") or a name after
# a leading street word ("Rue Saint-Denis 5") is an address, never a brand.
# Only the last word of the name counts ("Way-Out-West 2026", "Drive-In
# 2026" and "Square-Enix 2026" stay brands), and a fused German street word
# is lowercase ("Hauptstrasse", "Kurf\u00fcrstendamm", but "HotWeg 2026").
_STREET_SUFFIX = (
    r"(?:(?<![^\W\d_])(?i:street|st|avenue|ave|road|rd|boulevard|blvd|lane|ln|drive|dr|way|place|pl"
    r"|court|ct|square|sq|terrace|rue|via|calle|quai|chemin|stra(?:ss|\u00df)e|str|gasse|allee|platz|weg"
    r"|damm|ring|ufer)"
    r"|(?-i:stra(?:ss|\u00df)e|str|gasse|allee|platz|weg|damm|ufer))(?![^\W\d_])(?!\S)"
)
_STREET_PREFIX = (
    r"(?:Rue|Via|Viale|Calle|Carrer|Avenida|Avenue|Boulevard|Rua|Piazza|Plaza|Place|Paseo|Strada|Quai"
    r"|Chemin|Chauss\u00e9e|Chaussee|Allee)\b"
)
_NOT_STREET_NAME = rf"(?!\S*?{_STREET_SUFFIX})"
_BRAND_NAME_WORD = (
    # A Mc/Mac surname ("McDonald", "MacArthur") is no brand.
    rf"{_NOT_STREET_NAME}"
    r"(?-i:(?!Ma?c[A-Z])[A-Z][a-z]+[A-Z][A-Za-z]*|[A-Z][A-Za-z]*-[A-Z][A-Za-z-]*)(?![A-Za-z&'\u2019.-])"
)
# A convention brand ends in "Con" ("Comic-Con", "TwitchCon", "BlizzCon") and
# names its event even without an edition.
_CONVENTION_BRAND = r"(?-i:[A-Z][A-Za-z]*(?:-|(?<=[a-z]))Con)(?![A-Za-z&'\u2019.-])"
# An all-capital acronym is a brand only from a closed list of event
# acronyms ("UFC 300", "CES 2026", "SXSW 2026"), with a three-digit edition
# or a year. Capital letters alone cannot tell a brand from a code: a region,
# canton, route or school code or a postcode district ("Zurich ZH 8001",
# "Seattle SR 520", "Brooklyn JHS 278", "Msida MSD 2080", "Brisbane QLD 4000")
# stays a place.
_ACRONYM_BRAND = (
    r"(?-i:UFC|CES|SXSW|WWDC|PAX|GDC|MWC|IFA|NAB|WWE|AEW|NXT|EVO|TGS|IEM|ESL|BLAST|MLG|NAMM|VMA"
    r"|NBA|NFL|NHL|MLB|MLS|WNBA|NCAA|PGA|LPGA|NASCAR)(?![A-Za-z0-9&'\u2019.-])"
)
_ACRONYM_EDITION = rf"{_NOT_NUMBERED_PLACE}(?:\d{{3}}|(?:19|20)\d{{2}})(?!\.?\d)"
# A four-digit number is an edition only as a year ("Way-Out-West 2026");
# any other ("Biel-Bienne 2502") is a postcode.
_EDITION_NUMBER = rf"{_NOT_NUMBERED_PLACE}(?:\d{{1,3}}|(?:19|20)\d{{2}})(?!\.?\d)"
# A single-letter Roman numeral is an edition only after a brand-shaped word
# ("WrestleMania X", "WrestleMania V").
_BRAND_LETTER_NUMERAL = r"(?-i:[IVX])"
# Up to three leading name words, such as a host city ("Las Vegas UFC 300",
# "San Diego Comic-Con"), may precede a brand; a street word never does.
_EDITION_LEAD = rf"(?:(?!(?-i:{_STREET_PREFIX})){_PROPER_NAME_WORD}\s+){{0,3}}"
_BRANDED_EDITION = (
    rf"(?:{_BRAND_NAME_WORD}\s+(?:{_EDITION_NUMBER}|{_BRAND_LETTER_NUMERAL})|{_CONVENTION_BRAND}(?:\s+{_EDITION_NUMBER})?"
    rf"|{_ACRONYM_BRAND}\s+{_ACRONYM_EDITION})"
)
# An edition must end the name ("WrestleMania 40 Arena" is a place).
# A place noun after it ("the San Diego TwitchCon venue", "the WrestleMania
# 40 grounds") makes the edition a modifier of a place.
# ("the San Diego TwitchCon venue") when the phrase ends with the noun; any
# continuation ("TwitchCon 2026 venue opening", "venue's opening", "box
# office opening", "venue reveal") or a dash aside ("- venue staff
# excluded") keeps the edition.
_EDITION_END = (
    rf"(?![A-Za-z0-9&'\u2019.-])(?!,?\s+(?-i:[A-Z0-9]))"
    rf"(?!\s+{_EVENT_PLACE_ONLY}(?=\s*(?:$|[.,;:!?)\]]|(?:in|near|and|or|only|where)\b)))"
)
# A travel word after a time measures a distance ("an hour's drive", "1 hr.'s
# walk"), shared by the travel-time reader and the unit-period masker.
_TRAVEL_WORD = r"(?:drive|walk|ride|commute|travel|flight|trip|distance)"
# A second, smaller unit after the first ("within one hour and 30 minutes of
# our store", "1 hr 30 min from the venue", "2 hours & 15 minutes' drive")
# completes one mixed-unit duration.
_COUNT_UNIT_COMPOUND = (
    rf"(?:\s*,?\s*(?:and|&)\s*|\s*,\s*|\s+){_TIME_COUNT}\s*{_TIME_UNIT}\b\.?"
)
# A fraction compound's own unit ("a quarter-hour", "a quarter hour", "a
# quarter of an hour", "three quarters of an hour", whose "quarter" reads as
# a unit) or a second endpoint with its own unit ("30 minutes to one hour",
# "30 minutes or one hour", "30 minutes up to one hour", "45 mins - 1 hr")
# completes the span too.
_COUNT_UNIT_FRACTION_HEAD = (
    r"(?:(?<=quarter)|(?<=quarters))(?:[-\u2010-\u2015\u2212]|\s+(?:of\s+an?\s+)?)(?:hours?|hrs?|minutes?|mins?)\b\.?"
)
_COUNT_UNIT_RANGE_END = (
    rf"\s*(?:(?:up\s+)?to|or|-{{1,2}}|[\u2013\u2014])\s*{_TIME_COUNT}\s*{_TIME_UNIT}\b\.?"
)
# The tail a travel span may carry after its unit: a fraction, an inverted
# range or hedge, a second unit, a fraction compound's unit or a range end.
_TRAVEL_SPAN_TAIL = (
    rf"(?:{_COUNT_FRACTION}|{_COUNT_UNIT_ALTERNATIVE}|{_COUNT_UNIT_COMPOUND}"
    rf"|{_COUNT_UNIT_FRACTION_HEAD}|{_COUNT_UNIT_RANGE_END})"
)
# A fraction head before a linear distance ("a quarter of a mile", "a
# quarter-mile", "three quarters of a kilometre") measures a distance, so
# its "quarter" is no time unit.
_FRACTION_DISTANCE_HEAD = (
    rf"(?:(?<=quarter)|(?<=quarters))(?:\s+of\s+an?\s+|[-\u2010-\u2015\u2212]|\s+){_LINEAR_DISTANCE_UNIT}\b"
)
# An inverted range or hedge after the unit ("within an hour or two of our
# store", "a minute or two from the venue") still measures the travel time.
_TRAVEL_TIME = (
    rf"(?!{_FRACTION_DISTANCE_HEAD})"
    rf"(?!\.?(?:{_TRAVEL_SPAN_TAIL}?\s*['’]s?\s+{_TRAVEL_WORD}\b"
    rf"|{_TRAVEL_SPAN_TAIL}?\s+{_TRAVEL_WORD}\b"
    rf"|{_TRAVEL_SPAN_TAIL}?\s+(?:away\s+)?(?:of|from)\s+(?:(?:our|the|a|an|any|your|this|their)\s+)?"
    r"(?:(?:[a-z]\.){2,3}\s*|[a-z]+\s+)?"
    # A place noun that heads a longer proper name owning an event ("the
    # University of California's 10th anniversary", "the Museum of Modern
    # Art's annual gala") dates the closure like the bare noun does.
    # A capitalized place noun ending a proper name takes the named-event
    # tail too ("Stanford University keynote").
    # A branded edition after a city name ("Atlantic City WrestleMania 40",
    # "Kansas City Comic-Con") names the event held there.
    rf"(?:(?=(?-i:[A-Z])){_TRAVEL_PLACE}\b(?!{_PLACE_EVENT_TAIL}|{_NAMED_EVENT_TAIL}"
    rf"|{_PROPER_NAME_CONTINUATION}(?:{_NAMED_EVENT_TAIL}|{_TITLED_EVENT_END})"
    rf"|\s+{_BRANDED_EDITION}{_EDITION_END})"
    rf"|(?=(?-i:[a-z])){_TRAVEL_PLACE}\b(?!{_PLACE_EVENT_TAIL})|{_TRAVEL_PLACE_BARE})"
    rf"|{_TRAVEL_SPAN_TAIL}?\s+(?:away\s+)?(?:of|from)\s+(?!{_CAPITALIZED_EVENT}|{_NAMED_VENUE_EVENT}"
    rf"|(?i:{_NON_PLACE_IN}|notification|entry|entries|receipt"
    r"|selection|announcement|submission|purchase|registration|delivery|request|today|tomorrow"
    r"|tonight|noon|midnight|now|then|closing|close|end|start|launch|publication|posting|post"
    r"|opening|kick-?off|release|episode|stream|livestream|broadcast|show|game|match|race|award"
    r"|confirmation|contact|claim|payment|shipment|signup|sign-up|enrollment|enrolment|arrival"
    r"|redemption|activation|acceptance|approval|christmas|thanksgiving|halloween|easter"
    r"|hanukkah|diwali|holidays?|new\s+year)\b"
    # A capitalized name ending in a Roman edition numeral ("WrestleMania XL",
    # "Super Bowl LX") names an event edition, never a place. The numeral must
    # be well formed and not a region code ("Chicago IL"), and must end the
    # name: "Louis XIV Park" and "King Charles III Stadium" are places.
    rf"|(?:(?:{_PROPER_NAME_WORD}\s+){{1,4}}(?!{_GEO_UPPER_CODE}){_EDITION_NUMERAL}"
    # A definite article may open a branded edition ("the San Diego TwitchCon").
    rf"|(?:the\s+)?{_EDITION_LEAD}{_BRANDED_EDITION}){_EDITION_END})"
    # Any other whole capitalized word names a place ("Sunderland").
    rf"(?-i:{_GEO_UPPER_CODE}|[A-Z][^\W\d_A-Z][\w&'\u2019-]*|(?:the\s+)?{_DOTTED_PLACE}|{_LANDMARK_NAME}|{_SINGLE_WORD_LANDMARK}"
    rf"|{_MULTI_WORD_LANDMARK}|{_PLURAL_LANDMARK_NAME}|{_DEFINITE_COUNTRY})))"
)
_ELAPSED_TIME = (
    rf"(?:{_TIME_APPROX}{_TIME_COUNT_RANGE}\s*(?:-\s*)?{_TIME_UNIT_MOD})?{_TIME_UNIT}\b{_TRAVEL_TIME}"
)
_WEEKDAY_OR_MONTH = (
    r"(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?|r)?|fri(?:day)?"
    r"|sat(?:urday)?|sun(?:day)?|weekend"
    r"|jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?"
    r"|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
# An ordinal before an administrative or building unit ("from the 5th
# District", "from the 3rd Floor") names where the group comes from, never a date.
_ORDINAL_PLACE = (
    r"(?:district|ward|precinct|county|region|zone|circuit|division|sector|borough|parish|state"
    r"|province|floor|building|congressional|avenue|street|st|ave|grade|battalion|regiment"
    r"|squadron|brigade|fleet|army|corps)s?"
)
# Up to four modifier words, hyphenated compounds included, may sit between
# the ordinal and the unit ("the 2nd School District", "the 11th North-West
# Regional School District"); a date word, preposition, conjunction or
# "annual", alone or as any part of a compound ("mid-year"), never does ("the
# 3rd of the month", "the 15th when school starts", "the 2nd annual Long Beach
# school district gala"),
# and a unit that modifies an event or period ("the 3rd annual district fair",
# "the 1st district holiday") dates the closure instead.
_ORDINAL_PLACE_STOP = (
    r"(?!(?:of|to|until|till|thru|through|and|or|at|in|on|by|for|from|the|a|an|this|next"
    r"|when|while|whenever|as|after|before|once|if|unless|since|annual|yearly|biennial|inaugural"
    rf"|onwards?|forward|{_TIME_UNIT})\b)"
)
# Any hyphen or dash joins a compound ("North-West", "North\u2011West",
# "North\u2013West"); a modifier may be a dotted abbreviation ("U.S.", "N.Y.",
# "St.", "Mt.").
_HYPHEN = r"[-\u2010-\u2015\u2212]"
# Right after an ordinal only a hyphen ("3rd-party", "3rd\u2011party") forms a
# compound adjective; a dash ("the 3rd\u2014the draw is complete") ends the date.
_COMPOUND_HYPHEN = r"[-\u2010\u2011]"
_ORDINAL_PLACE_WORD = rf"{_ORDINAL_PLACE_STOP}(?:(?:[a-z]\.){{1,3}}|[a-z]+\.?)"
_ORDINAL_PLACE_LEAD = (
    rf"(?:\s+{_ORDINAL_PLACE_WORD}(?:{_HYPHEN}{_ORDINAL_PLACE_STOP}[a-z]+)*){{0,4}}\s+{_ORDINAL_PLACE}\b"
    rf"(?!(?:{_HYPHEN}|\s)+(?:{_VENUE_EVENT_WORD}|{_TIME_UNIT}|holidays?|elections?|meetings?|races?)\b)"
)
_POSSESSIVE_MODIFIER_STOP = (
    r"(?:and|or|but|nor|the|a|an|of|to|until|till|through|thru|at|in|on|by|for|from|before|after"
    r"|since|during|with|without|is|are|was|were)\b"
)
_DEADLINE_MODIFIED_EVENT = (
    r"(?:ceremony|ceremonies|party|parties|sales?|events?|giveaways?|contests?|sweepstakes|draws?|drawings?"
    r"|raffles?|streams?|livestreams?|shows?|celebrations?|specials?|promos?|promotions?|nights?"
    rf"|{_VENUE_EVENT_WORD})"
)
# The rest of a possessive time phrase that owns the deadline ("tomorrow's
# 5pm cutoff", "Friday's deadline", "tomorrow's end of day"): up to three
# modifiers, then a deadline noun that does not modify an event or sale
# ("closing ceremony", "closing night draw", "end of summer giveaway").
_POSSESSED_DEADLINE = (
    r"(?:\s+(?!" + _POSSESSIVE_MODIFIER_STOP + r")[\w:.]+(?:[-\u2010\u2011][\w:.]+)*){0,3}?"
    r"\s+(?:deadline|cutoff|cut[-\u2010\u2011\s]off|close|closing|end)\b(?![-\u2010\u2011]\w)"
    r"(?!(?:\s+of\s+(?:the\s+)?(?!(?:the|a|an)\b)\w+|\s+(?:night|day|week|weekend|season))?\s+"
    + _DEADLINE_MODIFIED_EVENT + r"\b)"
)
# A possessive event phrase followed by an onset ("from Friday's livestream
# onwards", "until further notice", "through Sunday", "at 8pm onwards") states
# when intake closes, not where the group comes from. "At" before a number
# and any "through" date the onset unless a place or channel follows: a
# street address ("at 100 Main St."), a count of places ("at 3 locations"), a
# channel noun ("through our partner app", "through email") or a name that
# is no date ("through Discord", "through YouTube").
# Keep uppercase "CT" (Central Time / Connecticut) out of street abbreviations
# so clock onsets like "at 9 CT." and "at 8 Friday CT." never parse as Court.
_STREET_ABBREVIATION = r"(?:st|ave|rd|blvd|ln|dr|pl|(?-i:[Cc]t)|pkwy|hwy|sq)"
_ONSET_STREET = (
    r"(?:street|avenue|road|boulevard|lane|drive|way|place|plaza|loop|court|parkway|highway|square"
    r"|terrace|circle|crescent|alley|mall|" + _STREET_ABBREVIATION + r")"
)
_ONSET_PLACE_COUNT = (
    r"(?:locations?|stores?|venues?|sites?|shops?|branch(?:es)?|outlets?|cities|city|events?|booths?"
    r"|stations?|spots?|places?|malls?|campus(?:es)?|schools?|offices?|partners?|retailers?)"
)
# Explicit allowlist of standard timezone abbreviations so uppercase street
# words ("100 FIRST Ave.", "100 SAINT Paul St.", "100 WEST Main St.") are never
# mistaken for clock zones.
_TIMEZONE_ABBREV = (
    r"(?:EST|EDT|ET|CST|CDT|CT|MST|MDT|MT|PST|PDT|PT|AST|ADT|NST|NDT"
    r"|AKST|AKDT|AKT|HST|HDT|HAST|HADT|CHST|BST|IST|WET|CET|CEST|EET|EEST"
    r"|TRT|GST|PKT|JST|KST|HKT|SGT|PHT|AEST|AEDT|ACST|ACDT|AWST|NZST|NZDT"
    r"|BRT|BRST|CLT|COT|SAST|UTC|GMT)"
)
# A clock suffix or a preposition after the number makes it an hour ("at 9
# AM Main Street", "at 8 pm in stores", "at 9 on our site").
_ONSET_CLOCK_WORD = (
    r"(?:[ap]\.?m\b\.?|o['\u2019]?clock\b|(?-i:" + _TIMEZONE_ABBREV + r")\b|utc\b|gmt\b|noon\b|midnight\b|sharp\b"
    r"|(?:in|at|on|across|for|to|by|from|via|with|through|thru|within|throughout|after|before|until|till)"
    r"(?![\w-]))"  # "at 3 in-store locations" holds a modifier
)
_ONSET_ADDRESS = (
    # "100 Main St", "9 St. James Place", "10 Downing Street", "1 Infinite
    # Loop", "350 5th Ave", "20 W 34th St", "2 and 4 Main St". Require at least
    # one street-name token so bare clock phrases ("at 9 CT", "at 9 way before
    # midnight") never match as street addresses.
    r"\d{1,5}[a-z]?(?:\s+(?:and|&|to)\s+\d{1,5}[a-z]?)?\s+"
    r"(?:(?!" + _ONSET_CLOCK_WORD + r")(?:(?-i:[A-Z])[\w'\u2019]*|\d{1,3}(?:st|nd|rd|th))\.?\s+){1,4}?"
    + _ONSET_STREET + r"\b"
    # "3 locations", "3 participating stores", "3 of our stores"; the words
    # between are a closed set, since any other ("at 6 when the event
    # closes") may open a clause after a clock.
    r"|\d{1,5}\s+(?:(?:of\s+(?:our|the|their|its|these)|participating|partner|select|selected|retail|local"
    r"|different|separate|official|pop-up|physical|regional|nearby|major|in-store|on-site|our|their)\s+){0,2}?"
    + _ONSET_PLACE_COUNT + r"\b"
    # A number before a bare name stays a clock: "at 1250 Broadway" reads
    # like "at 1700 Friday" or "at 1700 London", so only a street word or a
    # place count makes it an address.
)
# A clock hour in words ("at eight", "at ten p.m.", "at nine sharp") needs a
# time word after it, unlike a numeral ("at one location").
_ONSET_HOUR_WORD = r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
_ONSET_WORD_CLOCK = (
    r"(?:noon|midnight)\b|(?:a\s+)?(?:half|quarter)\s+(?:past|to|after)\s+(?:\d|" + _ONSET_HOUR_WORD + r")"
    r"|" + _ONSET_HOUR_WORD
    + r"(?:\s*(?:[ap]\.?\s?m\b|o['\u2019]?\s?clock\b)|\b(?=\s*(?:$|[,.;:!?]|sharp\b|onwards?\b"
    r"|(?:this|that|in\s+the)\s+(?:morning|afternoon|evening|night)\b|(?:at\s+night|tonight)\b"
    r"|\((?:\s*(?-i:" + _TIMEZONE_ABBREV + r")|\s*utc|\s*gmt)\b|(?-i:" + _TIMEZONE_ABBREV + r")\b|(?:utc|gmt)\b"
    r"|(?:eastern|central|mountain|pacific|atlantic|alaska|hawaii)\b"
    r"(?:\s+(?:standard|daylight)(?:\s+time)?\b|\s+time\b"
    r"|(?=\s*(?:$|[,.;:!?)]|(?:on|in|for|until|till|through|thru|to|sharp|onwards?)\b(?![-\u2010\u2011])))))))"
)
# A channel is a channel noun or a named platform ("through Discord",
# "through the app", "through 3 partner channels"); any other name is a date
# or an event ("through Sunday", "through Season 4", "through BlizzCon").
_ONSET_CHANNEL_NOUN = (
    r"(?:apps?|websites?|sites?|pages?|portals?|channels?|servers?|platforms?|accounts?|links?|forms?"
    r"|e-?mails?|mail|newsletters?|partners?|sponsors?|affiliates?|retailers?|stores?|shops?|feeds?|drops"
    r"|hashtags?|posts?|social|media|dms?|messages?|texts?|sms|phone|chat|discord|twitch|youtube|twitter"
    r"|instagram|facebook|tiktok|reddit|steam|telegram|kick|patreon|whatsapp|snapchat|bluesky|mastodon"
    r"|linkedin|pinterest|gleam|eventbrite|kiosks?)"
)
# What may follow a channel: the end, a list or a purpose ("through Discord
# and Twitch", "through Discord to enter").
_ONSET_CHANNEL_END = (
    r"\s*(?:$|[.,;:!?)]|(?:and|or|only|to|with|using|for|in|at|from|who|within|across|outside|inside"
    r"|on(?!\s+(?:" + _WEEKDAY_OR_MONTH + r"|\d)))\b)"
)
# What may modify a channel noun ("our partner app", "the in-app store",
# "the draw entry page", "the Steam launch page"). The set is closed: any
# other modifier may date an issue or an event ("the December newsletter",
# "the 5 pm post", "the winners post", "the second newsletter"), so it keeps
# the onset reading.
_ONSET_CHANNEL_MODIFIER = (
    r"(?:partners?|official|mobile|web|online|social|private|public|community|members?|vip|creator|brand|sponsor"
    r"|fan|support|friends?|team|in-app|in-game|on-site|in-store|first-party|(?:third|3rd)[-\s]party"
    r"|draw|entry|entries|giveaway|contest|sweepstakes|launch|landing|sign-?up|registration"
    r"|" + _ONSET_CHANNEL_NOUN[3:-1] + r")(?![\w'\u2019-])"
)
_ONSET_CHANNEL = (
    r"(?:(?:the|our|your|their|its|his|her|a|an|\d{1,3})\s+)?"
    r"(?:" + _ONSET_CHANNEL_MODIFIER + r"\s+){0,3}?"
    + _ONSET_CHANNEL_NOUN + r"\b"
    # The channel ends the phrase, alone or with one more channel word ("the
    # Discord server", "text message", "Discord Nitro"); any other noun makes
    # it a platform's own event ("the Twitch stream", "the YouTube premiere",
    # "the Steam Summer Sale"), a time.
    + r"(?=(?:\s+(?:" + _ONSET_CHANNEL_NOUN[3:-1] + r"|nitro|premium|plus|prime)\b)?" + _ONSET_CHANNEL_END + r")"
)
# A place or a channel still leaves a later onset to date the closure
# ("at 3 of our stores until further notice", "through Discord and Twitch
# until Sunday"); the window is bounded.
_ONSET_LIMIT = r"(?:onwards?|forward|until|till|through|thru)\b"
_ONSET_FROM_TIME_TAIL = (
    r"(?:now|today|tonight|tomorrow|midnight|noon|here|henceforth"
    + r"|(?:this|next)\s+(?:" + _TIME_UNIT + r"|" + _WEEKDAY_OR_MONTH + r"|morning|afternoon|evening|night)"
    + r"|" + _WEEKDAY_OR_MONTH
    + r"\b(?=\s*(?:$|[,.;:!?\-\u2013\u2014)]|\d|(?:onwards?|forward|at|through|thru|until|till|to|and|or|morning|afternoon|evening|night)\b))"
    + r"|\d{1,2}(?::\d{2})?\s*[ap]\.?\s?m|\d{1,2}(?:st|nd|rd|th)?\s+" + _WEEKDAY_OR_MONTH
    + r"|\d{1,2}/\d{1,2})\b(?!['\u2019]s\b)"
)
_ONSET_LIMIT_LATER = (
    r"(?:(?:onwards?|forward|until|till)\b"
    + r"|(?:through|thru)\b(?!\s+" + _ONSET_CHANNEL + r")"
    + r"|from\s+" + _ONSET_FROM_TIME_TAIL
    + r"|at\s+(?:(?!" + _ONSET_ADDRESS + r")\d|" + _ONSET_WORD_CLOCK + r"))"
)
_ONSET_LATER = r"(?![^.;!?]{0,80}?\b" + _ONSET_LIMIT_LATER + r")"
# "100 Main St. until Sunday", "100 Main St., Toronto, until Sunday",
# "350 5th Ave., Suite 200, until Sunday", and "500 Congress Blvd. in Austin at
# 8 pm" have a same-sentence address continuation leading to a lowercase onset
# limit; never merge a bare state code ("CT.", "FL."), a channel ("through
# Discord"), or a new capitalized sentence ("100 Main Ave. Doors open until
# Sunday.").
_ADDRESS_UNIT_LETTER_FOLLOW = (
    r"(?=[,)]|\s+(?:in|at|on|near|of|by|behind|above|below|under|across|next"
    r"|until|till|through|thru|onwards?|forward|from)\b)"
)
_ADDRESS_UNIT_PERIOD = re.compile(
    r"\b(?:(ste|apt|rm|bldg)\.(?=\s*(?:#?\d|(?-i:[A-Z])\d*\b" + _ADDRESS_UNIT_LETTER_FOLLOW + r"))"
    r"|(?<!\d(?:st|nd|rd|th)\s)((?-i:[Ff]l))\.(?=\s*#?\d)"
    r"|(\d{1,3}(?:st|nd|rd|th)\s+(?-i:[Ff]l))\.(?=[,)]|\s+(?-i:[a-z])))",
    re.I,
)
# Dotted place prefixes after comma/locative (", St. Louis", ", Ft. Worth",
# "in Mt. Pleasant") and multi-letter initialisms followed by a same-sentence
# continuation ("Washington, D.C., until", "U.S., until") stay inside the
# address span without merging a trailing street suffix before a new sentence.
_ADDRESS_MID_PLACE_PERIOD = re.compile(
    r"((?:,\s+|\b(?:in|near)\s+)(?-i:St|Ft|Mt|Pt|Mtn))\.(?=\s+(?-i:[A-Z]))",
    re.I,
)
_ADDRESS_MID_INITIALISM_PERIOD = re.compile(
    r"((?:,\s+|\b(?:in|near)\s+)(?:the\s+)?(?-i:(?:[A-Z]\.){2,}))(?=(?:,|\s*\)|\s+(?-i:[a-z])))",
    re.I,
)


def _replace_address_mid_periods(text: str, repl: str) -> str:
    text = _ADDRESS_MID_PLACE_PERIOD.sub(r"\1" + repl, text)
    return _ADDRESS_MID_INITIALISM_PERIOD.sub(lambda match: match[1].replace(".", repl), text)


def _strip_address_unit_period(match: re.Match[str]) -> str:
    return match[1] or match[2] or match[3]


_STREET_CONTINUATION_START = (
    r"(?:,|\s*\(|\s*[\u2013\u2014]|\s+-|\s+(?:(?-i:[a-z])"
    r"|(?:suite|ste|apt|unit|floor|(?-i:[Ff]l)|room|rm|bldg|building)\b"
    r"|\d{1,3}(?:st|nd|rd|th)\s+(?:(?-i:[Ff]l)\.?|floor)\b|#))"
)
_STREET_LOWER_ONSET_LIMIT = (
    r"(?:(?-i:onwards?|forward|until|till)\b"
    + r"|(?-i:through|thru)\b(?!\s+" + _ONSET_CHANNEL + r")"
    + r"|(?-i:at)\s+(?:(?!" + _ONSET_ADDRESS + r")\d|" + _ONSET_WORD_CLOCK + r")"
    + r"|(?-i:from)\s+" + _ONSET_FROM_TIME_TAIL + r")"
)
_STREET_LIMIT_PERIOD = re.compile(
    r"(\b\d{1,5}[a-z]?(?:\s+(?:and|&|to)\s+\d{1,5}[a-z]?)?\s+"
    + r"(?:(?!" + _ONSET_CLOCK_WORD + r")[A-Za-z0-9'\u2019-]+\.?\s+){1,4}?" + _STREET_ABBREVIATION
    + r")\.(?=(?=" + _STREET_CONTINUATION_START + r")[^.;!?]{0,80}?\b"
    + _STREET_LOWER_ONSET_LIMIT + r")",
    re.I,
)
_POSSESSED_ONSET = (
    r"(?:\s+(?!" + _POSSESSIVE_MODIFIER_STOP + r")[\w:.]+(?:[-\u2010\u2011][\w:.]+)*){0,3}?"
    r"\s+(?:(?:onwards?|forward|until|till)\b|(?:through|thru)\b(?!\s+(?:" + _ONSET_CHANNEL + r")" + _ONSET_LATER + r")"
    + r"|at\s+(?:(?!(?:" + _ONSET_ADDRESS + r")" + _ONSET_LATER + r")\d|" + _ONSET_WORD_CLOCK + r")|on(?=\s*(?:$|[.,;:!?])))"
)
_SEPARATE_CLAUSE_LEAD = re.compile(
    r"\s*(?:from\s+(?:now|today|tonight|tomorrow|yesterday|midnight|noon|here|then|henceforth"
    r"|(?:this|that|today['\u2019]?s?|tomorrow|yesterday|next|last)\s+(?:morning|afternoon|evening|night)"
    r"|(?:this|that)\s+(?:point|moment|day|date|time)"
    r"|(?:next|last|this|coming)\s+(?:" + _TIME_UNIT + r"|" + _WEEKDAY_OR_MONTH + r")"
    r"|the\s+(?:start|beginning|outset|moment|date|day|time|end|deadline)|start|beginning"
    r"|all\s+of\s+us|everyone\s+at)\b"
    # A possessive time phrase names where the group comes from ("from last
    # year's giveaway", "from yesterday's stream") unless it owns the deadline.
    # Up to three modifiers may sit in between ("tomorrow's 5pm cutoff"), but a
    # conjunction, article, preposition or copula ends the possessive phrase
    # ("last year's contest until end of March"), and a hyphen continues a
    # compound rather than naming the deadline ("end-of-year giveaway").
    r"(?!['\u2019]s\b(?!" + _POSSESSED_DEADLINE + r"))"
    # "the first", "the team" and a weekday or month only lead a separate
    # clause when the phrase ends there or continues as a date/sign-off ("from
    # the first of March", "from the whole team, thanks", "from Monday at noon");
    # "from the first round", "from the Team Canada roster" and "from June Lake"
    # name where the group comes from.
    r"|from\s+(?:the\s+first|the\s+(?:whole\s+|entire\s+)?team|the\s+weekend"
    r"|(?:(?:mid|early|late)[-\s]+)?" + _WEEKDAY_OR_MONTH + r")\b"
    # A possessive weekday or month only leads one when it owns the deadline
    # or an onset follows ("from Friday's deadline", "from Friday's stream
    # onwards"); "from Friday's livestream" names an origin.
    r"(?=\s*(?:$|[,.;:!?\-\u2013\u2014(]|['\u2019]s\b(?:" + _POSSESSED_DEADLINE + r"|" + _POSSESSED_ONSET
    + r")|\d|(?:of|on|onwards?|forward|at|through|thru|until"
    r"|till|to|and|or|morning|afternoon|evening|night|here|behind|while|as|so|for|first|day|week"
    r"|month|weekend)\b))"
    # Sign-offs ("from your friends at Acme", "from the Acme team.", "from Acme
    # with love") and vague onsets ("from early next week", "from mid-December").
    r"|from\s+(?:(?:your|our|all\s+your)\s+)?(?:friends|pals|folks|buddies|team)\s+at\b"
    r"|from\s+(?:the\s+)?(?!" + _DEPARTMENT + r"\s)[a-z0-9&'\u2019.-]+\s+team\b(?=\s*(?:$|[,.;:!?\-\u2013\u2014]))"
    r"|from\s+[a-z0-9&'\u2019.-]+(?:\s+team)?\s+with\s+(?:love|thanks|gratitude|appreciation)\b"
    r"|from\s+(?:mid|early|late)[-\s]+(?:next|this|the)\b"
    r"|from\s+\d{1,2}(?::\d{2})?\s*[ap]\.?\s?m\b"
    # An ordinal or year joined by a hyphen is a compound adjective ("3rd-party").
    r"|from\s+(?:the\s+)?\d{1,2}(?:st|nd|rd|th)\b(?!" + _COMPOUND_HYPHEN + r"[a-z]|" + _ORDINAL_PLACE_LEAD + r")"
    r"|from\s+\d{1,2}/\d{1,2}\b"
    r"|from\s+\d{1,2}\s+" + _WEEKDAY_OR_MONTH + r"\b|from\s+(?:19|20)\d\d\b(?!-[a-z])"
    # "the next/coming/past/last" always opens a time span; "the first" only
    # with a time unit ("the first hour", not "the first 10 miles").
    r"|within\s+(?:(?:the\s+)?(?:next|coming|last|past)\b(?!\s+(?:" + _TIME_COUNT_RANGE
    + r"\s*(?:-\s*)?" + _DISTANCE_UNIT + r"|" + _LINEAR_DISTANCE_UNIT + r")\b)"
    r"|(?:the\s+)?first\s+" + _TIME_UNIT_MOD + _ELAPSED_TIME
    + r"|the\s+(?:hour|day|week|month|quarter|year)\b|" + _ELAPSED_TIME + r")"
    r"|without\s+(?:(?:any|further|prior|advance|additional|more|new)\s+)*(?:notice|warning|exceptions?|delay"
    r"|(?:entries|entrants|submissions|applications|participants)\s+(?:being\s+)?"
    r"(?:accepted|allowed|permitted|admitted|considered))\b"
    r"|effective\s+(?:immediately|now|today|tonight|at\s+once|as\s+of)\b"
    r"|with\s+(?:(?:the|all|our|any)\s+)?(?:winners?|results?|immediate\s+effect|effect\s+from"
    r"|that\s+(?:being\s+)?said|no\s+(?:further|more|exceptions?)\b))", re.I)
# A relative clause directly after the people object ("who are under 18",
# "that are under 18") describes the group. "that" only binds directly after the
# object (no comma/semicolon break) and excludes contractions ("that's") and
# discourse markers ("that being said").
_RELATIVE_QUALIFIER = re.compile(r"\s*(?:who|whose|which)\b", re.I)
_DIRECT_THAT_QUALIFIER = re.compile(
    r"\s+that\b(?!['\u2019]s\b|\s+(?:being\s+)?said\b)", re.I)
# Words that cannot head the possessed noun right after a possessive apostrophe;
# after an opened single quote they indicate the apostrophe closed the quote instead.
_POSSESSIVE_NON_HEAD_WORDS = (
    r"without|after|before|until|since|during|because|per|for|from|with"
    r"|and|or|but|so|yet|while|when|if|unless|although|though|once|as|by|in|on|at|to|of"
    # Finite auxiliaries and copulas ("'Awards' are pending") start a predicate,
    # so the apostrophe before them closed a quote rather than marking a possessive.
    r"|am|is|are|was|were|be|been|will|would|shall|should|can|could|may|might|must"
    r"|have|has|had|do|does|did|cannot"
    r"|(?:is|are|was|were|has|have|had|do|does|did|ca|wo|sha|should|could|would|must)n['\u2019]t"
    r"|remain|remains|remained|stay|stays|stayed|seem|seems|seemed|appear|appears|appeared"
    r"|begin|begins|began|apply|applies|applied"
)
_POSSESSIVE_NON_HEAD = re.compile(rf"^(?:{_POSSESSIVE_NON_HEAD_WORDS})$", re.I)
_OPEN_SINGLE_QUOTE = re.compile(r"(?:^|[\s(\[:\-\u2013\u2014\"\u201c])['\u2018](?=\S|$)")
# A closing single quote ends a quotation; a bare apostrophe after a word ending
# in 's' followed immediately by a possessed noun ("winners’ names") is a plural
# possessive in outside prose, whereas followed by a preposition/conjunction
# ("relatives’ per official rules") or delimiter it closes the quotation.
_CLOSE_SINGLE_QUOTE = re.compile(
    r"(?:(?<=[.,!?])['\u2019](?=$|[\s.,;:!?)}\]\x22\u201d\-\u2013\u2014])"
    r"|(?<=\w)['\u2019](?=$|[.,;:!?)}\]\x22\u201d\-\u2013\u2014]|\s+[\-\u2013\u2014(\[]"
    rf"|\s+(?i:{_POSSESSIVE_NON_HEAD_WORDS})\b)"
    r"|(?<=\w)(?<![sS])['\u2019](?=\s))")
# The first word after a colon can start either a restriction or a separate
# clause: a discourse marker, a thanks or a forward-looking clause is separate
# even when a later word looks restrictive ("With that said, thank you..."),
# while a fragment naming the restricted group continues the qualifier
# ("anyone under 18", "employees of the sponsor").
_COLON_SEPARATE_CLAUSE = re.compile(
    r"\s*(?:with\s+that\s+(?:being\s+)?said|that\s+(?:being\s+)?said\b"
    r"|thank(?:s|\s+you)\b|check\s+back\b|stay\s+tuned\b"
    r"|we\s+(?:will|are)\b|winners?\s+(?:will|are|has|have)\b)", re.I)
# A fragment that opens by addressing the reader is an instruction of its own,
# never a description of the restricted group.
_IMPERATIVE_FRAGMENT = re.compile(
    r"\s*(?:contact|email|message|notify|check|follow|visit|see|reach|watch|read|stay"
    r"|remind|remember|note|ensure|share|subscribe|click|join|enter|keep|make|dm)\b", re.I)
# Pre-nominal modifiers allowed before a restricted-group head noun ("Rhode
# Island residents", "Sponsor's immediate family", "U.S. residents", "United
# States of America residents"), excluding prepositions, clause-opening notices
# or greetings, pronouns, possessive determiners, temporal adverbs, auxiliaries
# and verbs (including progressive -ing forms) so separate clauses stay closed.
_GROUP_MOD_WORD = (
    r"(?!(?:i|we|you|they|he|she|it|who|that|which|there|here"
    r"|my|our|your|his|her|their|its"
    r"|now|currently|still|already|soon|today|tomorrow|yesterday|recently|just|presently"
    r"|to|for|from|of|with|without|by|at|on|in|out|about|into|onto|over|under"
    r"|among|between|per|as|than|and|or|but|nor|so|yet"
    r"|all|any|some|each|every|both|either|neither|this|these|those|the|a|an"
    r"|congratulations|congrats|good|best|luck|cheers|kudos|sorry|please|stop"
    r"|no|not|none|more|further|additional|update|updates|notice|notices|reminder|reminders"
    r"|winner|winners|prize|prizes|result|results|entry|entries|submission|submissions"
    r"|giveaway|sweepstakes|contest|draw|drawing|raffle|welcome"
    r"|is|are|was|were|be|been|being|have|has|had|do|does|did"
    r"|will|would|shall|should|can|could|may|might|must|cannot"
    r"|thank(?:s|ed|ing)?|appreciat(?:e|es|ed|ing)|contact(?:s|ed|ing)?|notif(?:y|ies|ied|ying)|email(?:s|ed|ing)?"
    r"|select(?:s|ed|ing)?|chos(?:e|en)|choos(?:e|es|ing)|pick(?:s|ed|ing)?|announc(?:e|es|ed|ing)|award(?:s|ed|ing)?"
    r"|clos(?:e|es|ed|ing)|end(?:s|ed|ing)?|receiv(?:e|es|ed|ing)|submit(?:s|ted|ting)?"
    r"|draw(?:n|s|ing)?|drew|ship(?:s|ped|ping)?|shar(?:e|es|ed|ing)|review(?:s|ed|ing)?|evaluat(?:e|es|ed|ing)|reach(?:es|ed|ing)?"
    r"|messag(?:e|es|ed|ing)|updat(?:e|es|ed|ing)|finaliz(?:e|es|ed|ing)|distribut(?:e|es|ed|ing)|send(?:s|ing)?"
    r"|process(?:es|ed|ing)?|check(?:s|ed|ing)?|count(?:s|ed|ing)?|judg(?:e|es|ed|ing)|screen(?:s|ed|ing)?|vet(?:s|ted|ting)?"
    r"|won|sent|told|asked|inform(?:s|ed|ing)?|confirm(?:s|ed|ing)?|complet(?:e|es|ed|ing)|finish(?:es|ed|ing)?"
    r"|await(?:s|ed|ing)?|wait(?:s|ed|ing)?|congratulat(?:e|es|ed|ing)|celebrat(?:e|es|ed|ing)"
    r"|salut(?:e|es|ed|ing)|honor(?:s|ed|ing)?|honour(?:s|ed|ing)?"
    r"|disqualif(?:y|ies|ied|ying)|remov(?:e|es|ed|ing)|verif(?:y|ies|ied|ying))\b)"
    r"(?:u\.[sk]\.?|[a-z][a-z-]*['\u2019]s?|[a-z][a-z-]*)"
)
_GROUP_HEAD_NOUN = (
    r"(?:anyone|anybody|employees?|entrants?|participants?|applicants?|subscribers?"
    r"|members?|followers?|residents?|individuals?|persons?|people|adults?|minors?"
    r"|students?|customers?|users?|famil(?:y|ies)|relatives?|households?|children|readers?|viewers?)"
)
_GROUP_COMPOUND_PLACE = r"(?:united\s+states(?:\s+of\s+america)?|district\s+of\s+columbia)"
_RESTRICTED_GROUP = re.compile(
    r"\s*(?:(?:all|any|only|the|our|their|its|new|current|former|present|prior|past"
    r"|local|legal|permanent|registered|enrolled|eligible|ineligible|interested"
    r"|verified|unverified|disqualified|selected)\s+)*"
    rf"(?:{_GROUP_COMPOUND_PLACE}\s+|(?:{_GROUP_MOD_WORD}\s+){{0,3}})(?:non-)?{_GROUP_HEAD_NOUN}"
    r"(?:\s+(?:members?|relatives?|employees?|residents?|staff|personnel))?\b", re.I)
# A group noun right after the colon with a finite predicate of its own ("entrants
# must claim...", "participants will be contacted...") is the subject of a
# separate clause; a bare group description ("under 18", "of the sponsor")
# continues the restriction. An adverb between the subject and its predicate
# ("entrants still must claim...") keeps the fragment a clause of its own.
_GROUP_ADVERB = re.compile(r"\s*(?:still|now|then|also|again|already)\b[,:]?\s*", re.I)
_COMPLETION_ADVERB = re.compile(r"\s*(?:already|now)\b", re.I)
# A counted fragment that states a numeric eligibility bound ("18 years or
# older", "18 yrs or older", "21 and over", "18 years of age", "18-year-olds",
# "13-17 years old") is the restriction itself, not an update with a subject of its own.
_AGE_QUALIFIER = re.compile(
    r"\s*\d[\d,]*\s+(?:(?:years?|yrs?\.?|months?|mos?\.?|weeks?|wks?\.?|days?|hours?|hrs?\.?)\s+"
    r"(?:of\s+age\b|old\b|or\s+(?:older|younger|over|under|above|below|more|less)\b"
    r"|and\s+(?:older|younger|over|under|above|below|more|less|up)\b)"
    r"|and\s+(?:older|younger|over|under|above|below|up)\b"
    r"|or\s+(?:older|younger|over|under|above|below)\b|(?:years?|yrs?\.?)\s+old\b"
    r"|(?:years?|yrs?\.?)\s+(?:minimum|maximum|min|max)\b)", re.I)
_COUNTED_FRAGMENT = re.compile(
    r"\s*(?:(at\s+least|at\s+most|over|under|below|above|more\s+than|fewer\s+than|less\s+than)\s+)?"
    r"(\d[\d,]*)(?:(\+)|\b)(.*)", re.I)
# What may follow "at least N" / "at most N" for it to be a bound rather than a
# counted subject: the end, "only", or an explicit year unit followed by the
# end, "only" or a parenthetical/punctuation aside ("At least 18 years (proof
# of age required)"). A bare number before a parenthesis stays a count.
_BOUND_TAIL = re.compile(
    r"\s*(?:(?:years?|yrs?\.?)\s*(?:[(\[]|only\b|$)|only\b|$)", re.I)
# A year unit and a comma after the bound ("at least 18 yrs., US residents",
# "at least 18 years, void where prohibited") keep it a bound unless the text
# after the comma has a main predicate ("at least 18 yrs., winners notified",
# "at least 18 years, who entered received prizes").
_BOUND_COMMA = re.compile(r"\s*(?:years?|yrs?\.?)\s*,", re.I)
# A whole age bound before a comma ("at least 18 years old, ...", "18 years
# of age, ...", "18 years or older, ...") stays eligibility unless a result
# subject opens the comma clause with its notice participle ("winners
# informed by email"); any other clause ("registered with Steam", "teens
# excluded") still describes the group.
_AGED_BOUND_COMMA = re.compile(
    r"\s*(?:(?:years?|yrs?\.?)\s+(?:old|of\s+age)"
    r"|(?:(?:years?|yrs?\.?)\s+)?(?:or|and)\s+(?:older|over|more|up))\s*,", re.I)
# After "18+" the unit is optional ("18+, winners notified", "18+ years,").
_PLUS_BOUND_COMMA = re.compile(r"\s*(?:(?:years?|yrs?\.?)(?:\s+(?:old|of\s+age))?\s*)?,", re.I)
# A restrictive participle used predicatively after an age bound ("Under 18
# prohibited by law", "18+ barred from entry", "Under 18 excluded."); an
# attributive participle before a noun ("Over 50 excluded entries were...")
# heads a counted update instead.
_PREDICATIVE_RESTRICTION = re.compile(
    r"\s*(?:prohibited|barred|banned|forbidden|excluded|restricted|ineligible)"
    r"(?=\s*(?:$|[;(\[]|only\b|by\s+(?:law|statute|regulation)\b|under\s+(?:law|statute)\b"
    r"|from\s+(?:entry|entering|participati(?:on|ng)|this|the\s+(?:contest|giveaway|sweepstakes|promotion))\b"
    r"|(?:in|unless|without|per|pursuant|except)\b))", re.I)
# An origin or relative clause attached to an age bound ("under 18 from
# Canada", "under 18 who live in Canada") describes the restricted group; a
# main predicate after it ("Over 50 from Canada were notified", "over 50 who
# entered must claim...", "over 90 from 12 countries took part") makes the
# number a count. The relative clause's own verb, with its auxiliaries and
# negation, belongs to the group description and is skipped first; a "whose"
# clause first names its possessed noun ("whose parents have not consented"),
# which never ends in -ed and is never an auxiliary.
_RELATIVE_AUX = (
    r"(?:are|were|is|was|have|has|had|do|does|did|not"
    r"|(?:are|were|is|was|have|has|had|do|does|did|wo|ca|could|would|should|must|might|sha)n['’]t"
    # Adverbs inside the verb group ("have not yet consented", "never consented").
    r"|currently|still|already|also|now|yet|never|ever|even|just|both)"
)
_PAST_VERB_WORD = (
    r"(?:won|took|got|made|came|went|sent|gave|ran|held|paid|lost"
    r"|kept|left|met|chose|drew|began|became|found|told|said|sold|bought|brought)"
)
# After the possessed noun a modal also opens the clause's verb group ("whose
# parents can consent"); it never marks a modifier-noun pair ("whose entries
# qualify will receive prizes" keeps "qualify" as the clause verb).
_RELATIVE_MODAL = r"(?:can|could|may|might|must|will|would|shall|should)"
# Inside the clause's verb group a manner or degree adverb ("have not
# expressly consented", "has not formally agreed") and a passive or perfect
# chain ("has not been notified", "cannot be reached", "will not be told") come
# before the verb itself. Verbs that end in -ly ("rely", "apply", "reply") are
# never adverbs, so "whose parents do not apply" keeps "apply" as the verb.
# One -ly lexicon: a word ending in -ly is a manner or degree adverb unless it
# is a common -ly noun ("family", "ally", "supply"), adjective ("early",
# "elderly", "weekly") or verb ("apply", "rely", "reapply").
_LY_NOUN = (
    r"(?:famil|all|assembl|rall|suppl|repl|jell|lil|butterfl|firefl|dragonfl|bell|monopol|anomal"
    r"|ital|sicil)y"
)
_LY_ADJECTIVE = (
    r"(?:early|elderly|likely|unlikely|friendly|unfriendly|lonely|lovely|ugly|costly|orderly"
    r"|disorderly|holy|jolly|silly|daily|weekly|monthly|yearly|nightly|hourly|quarterly"
    r"|deadly|lively|timely|untimely|sickly|worldly|scholarly|stately|homely|curly|surly|burly"
    r"|chilly|hilly|bubbly|wobbly|neighbou?rly|brotherly|sisterly|motherly|fatherly|heavenly"
    r"|leisurely|manly|womanly|cowardly|ghostly|beastly)"
)
_LY_VERB = r"(?:apply|comply|imply|rely|multiply|tally|bully|sully|dally|fly)"
_LY_ADVERB = (
    rf"(?!(?:{_LY_NOUN}|{_LY_ADJECTIVE}|(?:re|pre|mis|over|under|out)?{_LY_VERB})\b)[a-z]{{3,}}ly"
)
# A manner adverb before a verb or participle: any -ly adverb of the lexicon
# or one of the short ones it leaves out ("duly signed", "failed to duly
# sign", "completed and duly signed"), shared by the verb-group
# and consent regexes and the word scans.
_SHORT_LY_ADVERBS = ("duly", "idly")
_MANNER_ADVERB = rf"(?:{'|'.join(_SHORT_LY_ADVERBS)}|{_LY_ADVERB})"
_MANNER_ADVERB_WORD = re.compile(_MANNER_ADVERB)
# Non -ly adverbs that sit before the clause verb ("have not first explicitly
# consented", "have not previously agreed", "had prior approved"). They are
# kept out of _RELATIVE_AUX because a possessed noun phrase may open with one
# ("whose first entry...").
_PRE_VERB_ADVERB_WORDS = frozenset((
    "first", "prior", "once", "again", "since", "together", "ever", "never", "even", "both", "still",
    "already", "yet", "also", "previously", "jointly"))
_PRE_VERB_ADVERB = r"(?:first|prior|once|again|since|together)"
_RELATIVE_VERB_AUX = (
    rf"(?:{_RELATIVE_AUX}|{_RELATIVE_MODAL}|cannot|be|been|being|{_PRE_VERB_ADVERB}"
    rf"|{_MANNER_ADVERB}(?:\s+(?:and|or)\s+{_MANNER_ADVERB})?)"  # "formally and expressly", "duly"
)
_LY_ADVERB_WORD = re.compile(_LY_ADVERB)
# A possessed-noun word after "whose" is never an auxiliary, a coordinator, a
# past form or an irregular past verb.
_POSSESSED_WORD = (
    rf"(?!{_RELATIVE_AUX}\b|(?:and|or|nor)\b|[a-z]+ed\b|{_PAST_VERB_WORD}\b)[a-z]+(?:-[a-z]+)*"
)
# A possessed noun names who the clause is about; its verb group follows.
# Either noun of the phrase may carry one modifier ("legal parent or guardian",
# "parent or legal guardian", "physics teacher") only when an auxiliary or a
# negated modal opens the verb group right after the phrase ("has not
# consented", "cannot provide consent"); an affirmative modal or a bare verb
# never does, so the clause verb is never read as a noun ("whose entries
# qualify will receive prizes", "whose photo or video qualifies will..."). A
# negated modal is no auxiliary agreement cue, so before it a word ending in
# a plural -s (not -ss or -us) is never taken as the modifier ("whose entries
# qualify will not...").
_POSSESSED_PLAIN_MODIFIER = rf"(?![a-z-]*[a-rtv-z]s\b){_POSSESSED_WORD}"
_NEGATED_MODAL = rf"(?:cannot|{_RELATIVE_MODAL}\s+not)"
# A finite refusal verb is a third verb-group cue: it never reads as a noun,
# so "whose legal guardian (expressly) refused", "whose legal guardian
# declined", "whose legal guardian withheld consent" keep "legal guardian" as
# the possessed phrase. Pre-verb and -ly adverbs may come first.
_REFUSAL_WORD = (
    r"(?:refused|declined|objected|withheld|withdrew|denied|revoked"
    r"|rejected|vetoed|forbade|forbid|opposed|disallowed|disapproved)"
)
# A consent object takes a determiner or possessive ("their", "his", "my")
# and closed-class modifiers, four words at most ("has withheld their
# consent", "has not given his signed parental consent").
# A participle that describes how the document was made ("a duly executed
# waiver", "his notarized release") and an -ly adverb before it ("duly",
# "properly", "electronically") are modifiers too; the attached-group scan
# reads the same participles.
_CONSENT_DOCUMENT_PARTICIPLES = (
    "signed", "executed", "notarized", "notarised", "completed", "countersigned", "witnessed",
    "certified", "dated", "stamped", "initialed", "initialled")
# A phrasal participle ("filled out", "filled in", "signed off") is one
# document modifier too, alone or coordinated.
_CONSENT_FILLED_PARTICIPLES = (("filled", "out"), ("filled", "in"), ("signed", "off"))
_CONSENT_FILLED_PATTERN = "|".join(rf"{verb}\s+{particle}" for verb, particle in _CONSENT_FILLED_PARTICIPLES)
_CONSENT_OBJECT_SINGLE_MODIFIER = (
    r"(?:his\s+or\s+her|her\s+or\s+his|his/her|her/his|their|his|her|its|our|your|my|the|a|an|any"
    r"|such|written|parental|formal|prior"
    r"|express|explicit|verifiable|verified|required|necessary|proper|full|legal|guardian"
    rf"|advance|documented|{_CONSENT_FILLED_PATTERN}|{'|'.join(_CONSENT_DOCUMENT_PARTICIPLES)}|{_MANNER_ADVERB})"
)
# Two document participles may be coordinated into one modifier ("the
# completed and signed parental consent form", "a signed and dated waiver",
# "the filled out and signed release"), the second one with its own manner
# adverb ("the completed and duly signed form"); the attached-group scan
# skips the same pairs (_skip_coordinated_consent_participle).
_CONSENT_COORDINABLE_PARTICIPLE = (
    rf"(?:{'|'.join(_CONSENT_DOCUMENT_PARTICIPLES)}"
    rf"|{_CONSENT_FILLED_PATTERN})"
)
_CONSENT_OBJECT_MODIFIER = (
    rf"(?:{_CONSENT_COORDINABLE_PARTICIPLE}\s+(?:and|or|&)\s+(?:{_MANNER_ADVERB}\s+)?"
    rf"{_CONSENT_COORDINABLE_PARTICIPLE}"
    rf"|{_CONSENT_OBJECT_SINGLE_MODIFIER})"
)
# Verbs that hand a consent document over ("has not returned his signed
# parental waiver", "has not mailed the consent form"), shared by the negated
# consent regex and the attached-group scan.
_CONSENT_HANDOVER_VERBS = (
    "sign", "signs", "signed", "give", "gives", "given", "gave", "provide", "provides", "provided",
    "grant", "grants", "granted", "submit", "submits", "submitted", "return", "returns", "returned",
    "complete", "completes", "completed", "send", "sends", "sent", "execute", "executes", "executed",
    "file", "files", "filed", "deliver", "delivers", "delivered", "mail", "mails", "mailed",
    "upload", "uploads", "uploaded", "furnish", "furnishes", "furnished", "supply", "supplies",
    "supplied", "present", "presents", "presented", "produce", "produces", "produced", "forward",
    "forwards", "forwarded", "hand", "hands", "handed", "obtain", "obtains", "obtained")
# Phrasal hand-over verbs ("has not filled out the signed waiver", "has not
# turned in his consent form", "has not signed off on the release"): each
# verb form with its particle, shared by the consent regex and the backward
# attached-group scan so a particle never hides the verb from either.
_CONSENT_PHRASAL_HANDOVERS = (
    (("fill", "fills", "filled"), ("out", "in")), (("turn", "turns", "turned"), ("in", "over")),
    (("hand", "hands", "handed"), ("in", "over", "back")), (("send", "sends", "sent"), ("in", "back")),
    (("mail", "mails", "mailed"), ("in", "back")), (("drop", "drops", "dropped"), ("off",)),
    (("put", "puts"), ("in",)), (("bring", "brings", "brought"), ("in", "back")),
    (("give", "gives", "gave", "given"), ("back",)), (("sign", "signs", "signed"), ("off on",)))
_CONSENT_PHRASAL_PATTERN = "|".join(
    rf"(?:{'|'.join(verbs)})\s+(?:{'|'.join(p.replace(' ', r'\s+') for p in particles)})"
    for verbs, particles in _CONSENT_PHRASAL_HANDOVERS)
_CONSENT_PHRASAL_WORDS = frozenset(
    (verb, *particle.split()) for verbs, particles in _CONSENT_PHRASAL_HANDOVERS
    for verb in verbs for particle in particles)
_CONSENT_PHRASAL_MAX_WORDS = max(len(words) for words in _CONSENT_PHRASAL_WORDS)
_CONSENT_HANDOVER_VERB_WORDS = frozenset(_CONSENT_HANDOVER_VERBS)
# The base forms of the hand-over verbs, which follow an infinitive "to"
# after a failure or refusal ("has failed to fill out the signed waiver",
# "refused to sign the parental consent form", "declined to provide his
# consent").
_CONSENT_HANDOVER_BASES = (
    "sign", "give", "provide", "grant", "submit", "return", "complete", "send", "execute", "file",
    "deliver", "mail", "upload", "furnish", "supply", "present", "produce", "forward", "hand", "obtain")
_CONSENT_INFINITIVE_HANDOVER = "|".join(
    [*(rf"{verbs[0]}\s+(?:{'|'.join(p.replace(' ', r'\s+') for p in particles)})"
       for verbs, particles in _CONSENT_PHRASAL_HANDOVERS), *_CONSENT_HANDOVER_BASES])
# A present-tense refusal ("whose legal guardian refuses to consent",
# "declines", "withholds consent") or a failure to consent ("fails to
# consent", "failed to sign") is the same cue only before a consent
# complement, since an -s form may also be a plural noun ("rejects").
# A signed document counts as a consent object only when a consent qualifier
# names it ("a parental waiver", "the liability release", "a permission
# slip"); a bare document ("releases", "a waiver") may be anything the group
# signed.
#
# One canonical consent noun set, shared by the consent-object regex and the
# attached-group predicate scan so they cannot drift apart: a consent noun
# stands alone ("their consent"); a document noun needs a qualifier in the
# regex ("the liability release") and an attributive participle after a
# transfer verb in the scan ("has withheld his signed liability release").
_CONSENT_HEAD_NOUNS = ("consent", "permission", "approval", "authorization", "authorisation")
_CONSENT_DOCUMENT_NOUNS = ("waiver", "release", "form", "agreement", "slip", "document")
_CONSENT_DOCUMENT = (
    r"(?:(?:parental|guardian|eligibility|entry|liability|minor|consent|release|permission)\s+"
    rf"(?:{'|'.join(_CONSENT_DOCUMENT_NOUNS)})s?|(?:waiver|release)\s+forms?)\b"
)
# The one canonical consent object, shared by the refusal and the negated
# signing rules so they cannot drift apart: a determiner and closed-class
# modifiers, four words at most, before a consent noun or a qualified
# document ("their consent", "his signed parental consent", "a parental
# waiver").
_CONSENT_OBJECT = (
    rf"(?:{_CONSENT_OBJECT_MODIFIER}\s+){{0,4}}"
    rf"(?:(?:{'|'.join(_CONSENT_HEAD_NOUNS)})\b|{_CONSENT_DOCUMENT})"
)
# Two hand-over verbs may be coordinated before one consent object ("has not
# signed and returned the form", "failed to sign and return the waiver",
# "has not filled out and duly returned the release"), the second with its
# own manner adverb; the attached-group scan skips the same pairs
# (_coordinated_handover_end).
_CONSENT_HANDOVER_COORDINATOR = ("and", "or", "&")


# A preparatory verb may open the pair ("has not read and signed the form",
# "failed to print and sign the waiver"); the last verb must hand the
# document over.
_CONSENT_PREPARE_VERBS = ("read", "reads", "review", "reviews", "reviewed", "print", "prints", "printed")


def _coordinated_handover(verb: str, lead: str = "|".join(_CONSENT_PREPARE_VERBS)) -> str:
    """``verb`` alone, or a ``verb`` or ``lead`` word coordinated with a
    second ``verb``."""
    adverb = rf"(?:{_MANNER_ADVERB}\s+)?"
    return (rf"(?:(?:(?:{lead})\b|{verb})\s+(?:{'|'.join(_CONSENT_HANDOVER_COORDINATOR)})\s+"
            rf"{adverb}(?:{verb})|{verb})")


_CONSENT_COMPLEMENT = (
    # A manner adverb may split the infinitive ("failed to duly consent",
    # "refused to properly approve").
    rf"(?=\s+(?:to\s+(?:{_MANNER_ADVERB}\s+)?"
    r"(?:consent|sign|give|provide|grant|allow|permit|approve|authori[sz]e|let)\b"
    # Any hand-over verb before a consent object ("failed to fill out the
    # signed waiver", "refused to return his parental release", "failed to
    # properly sign the parental consent form", "failed to duly sign").
    rf"|to\s+(?:{_MANNER_ADVERB}\s+)?{_coordinated_handover(_CONSENT_INFINITIVE_HANDOVER)}\s+{_CONSENT_OBJECT}"
    rf"|{_CONSENT_OBJECT}"
    r"|parental\b|participation\b))"
)
_REFUSAL_PRESENT_WORD = (
    r"(?:refuses|declines|objects|withholds|withdraws|denies|revokes|rejects|vetoes|forbids"
    rf"|opposes|disallows|disapproves|fails|failed|neglects|neglected)\b{_CONSENT_COMPLEMENT}"
)
_REFUSAL_VERB = (
    rf"(?:(?:(?:{_MANNER_ADVERB}|{_PRE_VERB_ADVERB})\s+)*(?:{_REFUSAL_WORD}|{_REFUSAL_PRESENT_WORD}))"
)
# After an auxiliary or modal chain a refusal verb in any form ("has
# refused", "will refuse", "had withheld"), or a consent verb under negation
# ("has not consented", "cannot consent", "did not agree", "has never signed"),
# is the same strong cue. An affirmative consent or status verb ("were given
# prizes", "have signed releases", "have agreed to publicity", "have received
# prizes") may be the main predicate after a shorter subject, so it never
# stretches one.
_REFUSAL_FORM = (
    r"(?:(?:refuse[ds]?|decline[ds]?|object(?:s|ed)?|withh(?:old|olds|eld)|withdr(?:aw|aws|ew|awn)"
    r"|den(?:y|ies|ied)|revoke[ds]?|reject(?:s|ed)?|veto(?:es|ed)?|forb(?:id|ids|ade|idden)"
    r"|oppose[ds]?|disallow(?:s|ed)?|disapprove[ds]?|omit(?:s|ted)?)\b"
    # After an auxiliary the refusal must concern consent ("has refused to
    # consent", "had withheld permission") or end the clause; one with any
    # other object ("have declined prizes") is a main predicate.
    rf"(?:{_CONSENT_COMPLEMENT}|(?=\s*(?:[.,;:!?)]|$)))"
    # A failure ("has failed to consent") always takes a consent complement.
    rf"|(?:fail|neglect)(?:s|ed)?\b{_CONSENT_COMPLEMENT})"
)
_CONSENT_FORM = (
    r"(?:(?:consent(?:s|ed)?|agree[ds]?|approve[ds]?|authori[sz]e[ds]?)\b"
    # A transfer or signing verb only counts with a consent object ("has not
    # given consent", "has never signed the consent form"); with any other
    # object ("did not provide proof", "have not signed releases") it is a
    # main predicate.
    rf"|{_coordinated_handover(rf'(?:{_CONSENT_PHRASAL_PATTERN}|' + '|'.join(_CONSENT_HANDOVER_VERBS) + r')\b')}"
    rf"(?=\s+{_CONSENT_OBJECT}))"
)
_NEGATION = r"(?:not|never|cannot|[a-z]+n['\u2019]t)"
# The consent verb must be active: a passive chain ("were not given prizes",
# "were not allowed to claim prizes") reports what happened to the group.
_ACTIVE_VERB_AUX = rf"(?!(?:are|were|is|was|be|been|being|aren|weren|isn|wasn)\b){_RELATIVE_VERB_AUX}"
_AUX_ASSENT_VERB = (
    rf"(?:(?:{_ACTIVE_VERB_AUX}\s+){{1,4}}{_REFUSAL_FORM}"
    rf"|(?:{_ACTIVE_VERB_AUX}\s+){{0,3}}(?!(?:aren|weren|isn|wasn)\b){_NEGATION}\s+"
    rf"(?:{_ACTIVE_VERB_AUX}\s+){{0,3}}{_CONSENT_FORM})"
)
# Before a refusal or consent verb a participle adjective may modify the
# possessed noun ("whose designated legal parent or guardian refused", "whose
# designated legal guardian has refused"); only an auxiliary, a modal, a
# coordinator or the refusal verb itself never does.
_REFUSAL_MODIFIER = (
    rf"(?!{_RELATIVE_AUX}\b|{_RELATIVE_MODAL}\b|cannot\b|(?:and|or|nor)\b|{_REFUSAL_WORD}\b)"
    r"[a-z]+(?:-[a-z]+)*"
)


# Coordinated possessed nouns share the verb ("whose parent or guardian",
# "whose parent & legal guardian", "whose parent&guardian"); an ampersand,
# spaced or not, coordinates like "and".
_POSSESSED_COORDINATOR = r"(?:and/or|or|and|&)"
_POSSESSED_JOIN = rf"(?:\s+{_POSSESSED_COORDINATOR}\s+|\s*&\s*)"


def _possessed_modified_phrase(modifier: str, follow: str, modifiers: int = 1) -> str:
    """A possessed noun phrase whose nouns carry up to ``modifiers`` modifiers
    each, followed by the verb-group cue ``follow``."""
    run = rf"(?:{modifier}\s+){{1,{modifiers}}}"
    conjunct = rf"(?:{modifier}\s+){{0,{modifiers}}}{_POSSESSED_WORD}"
    return (rf"(?:{conjunct}{_POSSESSED_JOIN}{conjunct}|{run}{_POSSESSED_WORD})"
            rf"(?=\s+{follow}\b)")


# A refusal or consent verb, bare ("refused") or after an auxiliary or modal
# chain ("has refused", "has not consented"), is a strong enough cue that a
# longer modifier run stays in the possessed phrase ("whose adult legal
# guardian refused", "whose designated legal guardian has refused", "whose
# designated legal parent or guardian has not consented"). Both the direct and
# the auxiliary-led form share one modifier budget.
_REFUSAL_MODIFIERS = 3
_POSSESSED_PHRASE = (
    rf"(?:{_possessed_modified_phrase(_REFUSAL_MODIFIER, rf'(?:{_REFUSAL_VERB}|{_AUX_ASSENT_VERB})', _REFUSAL_MODIFIERS)}"
    rf"|{_possessed_modified_phrase(_POSSESSED_WORD, _RELATIVE_AUX)}"
    rf"|{_possessed_modified_phrase(_POSSESSED_PLAIN_MODIFIER, _NEGATED_MODAL)}"
    rf"|{_POSSESSED_WORD}(?:{_POSSESSED_JOIN}{_POSSESSED_WORD})?)"
)
# A condition right after the age bound ("under 18 unless accompanied by a
# parent", "under 18 while attending school") attaches to the group; the scan
# past the condition then decides whether a main verb follows it ("Over 50
# unless disqualified received prizes").
_AGE_CONDITION_LEAD = r"(?=(unless|if|except|provided|providing|while|until)\b)"
_AGE_ATTACHED_QUALIFIER = re.compile(
    r"\s*(?:(?:years?|yrs?\.?)\s+)?(?:(from)\b|(?:who|that"
    rf"|whose\s+{_POSSESSED_PHRASE})\b"
    rf"(?:\s+{_RELATIVE_VERB_AUX}\b)*\s+(?!(?:and|or)\b)[a-z]+\b"
    rf"|{_AGE_CONDITION_LEAD}"
    # An age-at-time qualifier ("under 18 at the time of entry", "under 18 as
    # of January 1", "under 18 on the date of entry", "under 18 old").
    r"|(at\s+(?:the\s+)?(?:time|date|start|beginning)\s+of|at\s+(?:entry|registration|signup)"
    r"|as\s+of|(?:on|by)\s+(?:the\s+)?(?:date|day)\s+of|upon\s+(?:entry|entering|registration)"
    r"|when\s+(?:entering|registering)|of\s+age|old)\b)", re.I)
# Inside an attached group description, a coordinated verb group ("who live
# in Canada or have Canadian citizenship") continues the description; the
# auxiliaries, modals and adverbs before its verb are skipped with it.
_ATTACHED_SKIP_AFTER = frozenset(("and", "or", "nor", "but", "who", "whose", "that", "which"))
# A condition or comparison ("unless accompanied by a guardian", "as defined by
# provincial law", "if enrolled in school") still describes the group, so the
# scan for a main predicate stops there.
_ATTACHED_CONDITION = frozenset((
    "unless", "if", "except", "excluding", "where", "wherever", "as", "provided", "providing",
    "whether", "until", "while", "per", "pursuant", "subject"))
# A "while" or "until" with a subject and finite verb of its own ("who entered
# while registration was open received...", "who waited until registration
# opened received...") is an embedded time clause, so the scan for the main
# predicate resumes after its verb; one before a gerund or a verbless phrase
# ("while attending school", "until age 18") stays a condition.
_SUBORDINATE_TIME = frozenset(("while", "until"))
# Any other adverbial subordinator ("who entered because registration was
# open may enter", "who entered before registration closed were notified")
# opens an embedded clause whose finite verb is never the main predicate, so
# the scan resumes after it. A time preposition's own object ("before
# Friday", "after the deadline passed") is read as "until" reads it, and a
# verbless phrase ("because of the ad", "before Friday") is skipped word by
# word as before.
_SUBORDINATE_ADVERBIAL = frozenset((
    "because", "since", "when", "whenever", "after", "before", "once", "although", "though", "whereas"))
_SUBORDINATE_TIME_PREPOSITION = frozenset(("since", "after", "before"))
_COPULA = frozenset(("is", "are", "was", "were", "be", "been", "being"))
# Punctuation that ends the clause after a skipped adverbial clause.
_CLAUSE_BREAK = re.compile(r"[,;:()]|\s[-\u2013\u2014]\s")
_SUBORDINATE_FINITE = frozenset((
    "is", "are", "was", "were", "has", "have", "had", "did", "remained", "stayed"))
# A modal in a subordinate clause ("unless a guardian can consent") takes a
# bare verb, which belongs to the clause too.
_SUBORDINATE_MODAL = frozenset((
    "can", "could", "may", "might", "must", "will", "would", "shall", "should", "cannot"))
# A gerund subject ("until voting started") takes only a singular verb.
_GERUND_SUBJECT_FINITE = frozenset(("is", "was", "has", "had"))
_SUBORDINATE_SUBJECT_WORDS = 3
_SUBJECT_COORDINATOR = frozenset(("and", "or", "nor"))
# A time or date object of "until" ("until Friday", "until March 3", "until
# next week") ends the phrase; it has no verb of its own.
_UNTIL_TIME_WORD = frozenset((
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "weekend",
    "january", "february", "march", "april", "may", "june", "july", "august", "september",
    "october", "november", "december", "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep",
    "sept", "oct", "nov", "dec", "noon", "midnight", "today", "tomorrow", "tonight", "yesterday",
    "then", "now", "later", "recently", "dawn", "dusk", "midday", "sunset", "sunrise", "sundown",
    "daybreak", "nightfall", "lunchtime", "teatime", "suppertime", "dinnertime", "bedtime"))
# A clock time in words ("half past five", "a quarter to six", "ten past 5",
# "twenty-five after six", "five o'clock", "5 o'clock") is a time object too:
# a minute count or "half"/"quarter", a relation word and an hour, or an hour
# and "o'clock".
_CLOCK_HOUR_WORD = frozenset((
    "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
    "twelve"))
_CLOCK_MINUTE_WORD = _CLOCK_HOUR_WORD | frozenset((
    "half", "quarter", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen",
    "nineteen", "twenty"))
# Spoken minutes after an hour ("six thirty pm", "ten fifteen a.m.", "four
# forty-five pm", "nine oh five pm"): a teen or a tens word with an optional
# digit word, or "oh" and a digit word.
_CLOCK_DIGIT_WORD = frozenset((
    "one", "two", "three", "four", "five", "six", "seven", "eight", "nine"))
_CLOCK_TEEN_WORD = frozenset((
    "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
    "eighteen", "nineteen"))
_CLOCK_TENS_WORD = frozenset(("twenty", "thirty", "forty", "fifty"))
_CLOCK_MINUTE_UNIT = frozenset(("minute", "minutes", "min", "mins"))
_CLOCK_RELATION = frozenset(("past", "to", "after", "till", "til"))
_CLOCK_OCLOCK = frozenset(("o'clock", "o\u2019clock", "oclock"))
_CLOCK_MERIDIEM = frozenset(("am", "pm"))
_UNTIL_RELATIVE = frozenset(("next", "last", "this", "that"))
# A relative modifier before a bare date or a named date ("last Friday", "this
# Christmas", "past Monday", "coming Labor Day") belongs to the time object.
_UNTIL_DATE_MODIFIER = _UNTIL_RELATIVE | frozenset(("past", "coming", "following", "previous"))
# A phase word before a date or a day part ("early Friday", "late December",
# "mid-December", "early morning") belongs to the time object too.
_UNTIL_PHASE = frozenset(("early", "late", "mid"))
# Bare clock words ("midnight", "noon") stay in _UNTIL_TIME_WORD, which a time
# zone or adverb may follow ("until midnight ET received prizes").
# Holidays, shopping days and business-day boundaries name a date or time
# ("until Christmas", "until New Year's Eve", "until close of business", "until
# COB"); the longest listed phrase wins. Apostrophes are matched straight.
_UNTIL_NAMED_DATE = tuple(sorted({tuple(phrase.split()) for phrase in (
    "christmas", "christmas eve", "christmas day", "xmas", "thanksgiving", "thanksgiving day",
    "new year", "new years", "new year's", "new year's day", "new year's eve", "new years day",
    "new years eve", "easter", "easter sunday", "easter monday", "good friday", "halloween",
    "memorial day", "labor day", "labour day", "independence day", "the fourth of july",
    "fourth of july", "4th of july", "july 4th", "black friday", "cyber monday", "boxing day",
    "valentine's day", "valentines day", "valentine's", "mother's day", "mothers day",
    "father's day", "fathers day", "veterans day", "veteran's day", "presidents day",
    "president's day", "columbus day", "mlk day", "canada day",
    "victoria day", "remembrance day", "st patrick's day", "saint patrick's day", "hanukkah",
    "chanukah", "diwali", "kwanzaa", "closing", "close of business",
    "close of play", "end of business", "end of day", "end of play", "cob", "eod", "eob",
    "the holidays", "the new year", "super bowl sunday", "prime day", "singles day")},
    key=len, reverse=True))
_UNTIL_NAMED_DATE_BY_FIRST: dict[str, tuple[tuple[str, ...], ...]] = {}
for _phrase in _UNTIL_NAMED_DATE:
    _UNTIL_NAMED_DATE_BY_FIRST[_phrase[0]] = _UNTIL_NAMED_DATE_BY_FIRST.get(_phrase[0], ()) + (_phrase,)
del _phrase
_UNTIL_UNIT = frozenset((
    "week", "month", "year", "day", "weekend", "morning", "afternoon", "evening", "night",
    "season", "quarter", "spring", "summer", "fall", "autumn", "winter", "time"))
# A definite time noun ("until the deadline", "until the last minute", "until
# the end of Friday") is a time object too; a boundary noun takes an "of"
# object ("the end of the week", "the close of voting").
_UNTIL_DEFINITE_NOUN = _UNTIL_UNIT | frozenset((
    "deadline", "cutoff", "minute", "hour", "moment", "end", "start", "beginning", "close",
    "middle", "conclusion", "finish", "draw", "drawing", "launch", "opening", "closing", "finale"))
# A definite time noun may follow up to three modifiers ("the official entry
# deadline", "the final submission deadline", "the extended entry cutoff").
_UNTIL_DEFINITE_MODIFIERS = 3
# A demonstrative or possessive determiner opens a definite time noun like
# "the" does ("until this deadline", "until our deadline", "until their
# official entry deadline").
_UNTIL_DEFINITE_DETERMINER = frozenset((
    "the", "this", "that", "our", "their", "your", "its", "my", "his", "her"))
# An approximate or prepositional lead-in before the time object ("until just
# before noon", "until shortly after midnight", "until around Friday", "until
# close to midnight", "until after Christmas").
_UNTIL_APPROX_LEAD = frozenset((
    "around", "about", "approximately", "approx", "roughly", "nearly", "almost", "circa", "sometime",
    "before", "after"))
_UNTIL_DISJUNCT_PREPOSITION = frozenset(("at", "on"))
_UNTIL_DISJUNCT_RELATION = frozenset(("around", "about", "near", "before", "after"))
_UNTIL_LEAD_ADVERB = frozenset((
    "just", "shortly", "right", "well", "soon", "immediately", "long", "sometime", "directly"))
# The hedge stacked before a clock, shared by the second clock of a range
# ("5 p.m. - just a little after 6 p.m.") and a standalone "until" clock
# ("until just a little after 6 p.m."): an optional adverb, an optional
# degree ("a little", "a bit") and the relation word.
_CLOCK_HEDGE_ADVERB = (
    "just", "shortly", "right", "slightly", "only", "about", "around", "roughly", "approximately")
_CLOCK_HEDGE_DEGREE = (("a", "little", "bit"), ("a", "little"), ("a", "bit"), ("a", "tad"))
_CLOCK_HEDGE_RELATION = ("before", "after", "around", "past")
_CLOCK_HEDGE_DEGREE_PATTERN = "|".join(r"\s+".join(degree) for degree in _CLOCK_HEDGE_DEGREE)
# A measured offset may stand where the degree does ("a few minutes before
# 6 p.m.", "half an hour after", "fifteen minutes before", "10 mins past"):
# a count phrase, a spelled or numeric count, then a clock unit.
_CLOCK_OFFSET_COUNT = (
    ("a", "few"), ("a", "couple", "of"), ("a", "couple"), ("several",), ("half", "an"), ("an",),
    ("a",), ("a", "quarter", "of", "an"),
    # A fraction compound ("a half-hour before", "quarter-hour after"), which
    # the tokenizer splits at its hyphen.
    ("a", "half"), ("a", "quarter"), ("half",), ("quarter",))
_CLOCK_OFFSET_UNIT = ("seconds", "second", "minutes", "minute", "mins", "min", "hours", "hour",
                      "hrs", "hr", "moments", "moment")
# A plural unit may stand without a count ("minutes before", "moments
# after"), and a fraction or inverted range may close the unit ("an hour and
# a half before", "a minute or two before", "an hour or so before").
_CLOCK_OFFSET_BARE_UNIT = ("seconds", "minutes", "hours", "moments")
_CLOCK_OFFSET_TAIL = (("and", "a", "half"), ("and", "a", "quarter"), ("or", "two"), ("or", "so"))
_CLOCK_OFFSET_NUMBER_WORD = tuple(sorted(
    _CLOCK_DIGIT_WORD | _CLOCK_TEEN_WORD | _CLOCK_TENS_WORD, key=len, reverse=True))
_CLOCK_OFFSET_COUNT_PATTERN = "|".join(
    r"\s+".join(count) for count in sorted(_CLOCK_OFFSET_COUNT, key=len, reverse=True))
_CLOCK_OFFSET_FRACTION = ("and", "a", "half")
_CLOCK_OFFSET = (
    rf"(?:(?:{_CLOCK_OFFSET_COUNT_PATTERN}|\d{{1,3}}"
    rf"|(?:{'|'.join(sorted(_CLOCK_TENS_WORD))})(?:{_HYPHEN}|\s+)(?:{'|'.join(sorted(_CLOCK_DIGIT_WORD))})"
    rf"|{'|'.join(_CLOCK_OFFSET_NUMBER_WORD)})(?:\s+{r'\s+'.join(_CLOCK_OFFSET_FRACTION)})?"
    rf"(?:\s+|{_HYPHEN})(?:{'|'.join(_CLOCK_OFFSET_UNIT)})"
    rf"|(?:{'|'.join(_CLOCK_OFFSET_BARE_UNIT)}))"
    rf"(?:\s+(?:{'|'.join(r'\s+'.join(tail) for tail in _CLOCK_OFFSET_TAIL)}))?"
)
_CLOCK_HEDGE = (
    rf"(?:(?:{'|'.join(_CLOCK_HEDGE_ADVERB)})\s+)?(?:(?:{_CLOCK_HEDGE_DEGREE_PATTERN}|{_CLOCK_OFFSET})\s+)?"
    rf"(?:{'|'.join(_CLOCK_HEDGE_RELATION)})"
)
_UNTIL_OF_DETERMINER = frozenset((
    "the", "this", "that", "next", "last", "our", "their", "its", "each", "every"))
# After a definite time noun only these words, a status verb or a verb group
# may follow; any other word ("the minute hand moved", "the day winners were
# picked") shows the noun was a modifier or opened an embedded clause.
_UNTIL_OBJECT_FOLLOW = frozenset((
    "for", "in", "on", "at", "to", "and", "or", "nor", "but", "with", "by", "from", "before", "after",
    "when", "while", "then", "so", "because", "as", "only"))
# After a lead-in a bare number is a time only at the end or before a clock or
# date word ("around 5 pm", "about 10 ET", "just before 11 on Friday").
_UNTIL_CLOCK_FOLLOW = frozenset((
    "am", "pm", "a", "p", "o", "oclock", "et", "est", "edt", "pt", "pst", "pdt", "ct", "cst", "cdt",
    "mt", "mst", "mdt", "utc", "gmt", "bst", "on", "or", "and", "local", "tonight", "today",
    "tomorrow")) | _UNTIL_OBJECT_FOLLOW | _UNTIL_TIME_WORD
# A time object ends at its own noun: a following verb is the counted group's
# main predicate ("until Friday got confirmation emails", "until the deadline
# reached the finals", "until the deadline were notified") unless it is one the
# time noun itself takes. A time noun only takes an intransitive elapse verb
# ("until the deadline passed", "neared", "until Friday arrived"), a motion verb
# with a nearness complement ("got closer", "drew near", "drew to a close"),
# "took place", or a singular auxiliary chain ("has passed", "was extended").
_UNTIL_ELAPSE_VERB = frozenset((
    "passed", "ended", "closed", "expired", "elapsed", "lapsed", "neared", "approached", "arrived",
    "came", "loomed", "finished", "concluded", "hit", "struck", "started", "began", "opened"))
# A verb after "had" or "did" (which a plural group takes too: "until Friday
# had received prizes") only belongs to the time noun when it is an elapse
# form ("had passed", "had come and gone", "did pass") or, after "had been", a
# scheduling participle ("had been extended").
_UNTIL_ELAPSE_PARTICIPLE = _UNTIL_ELAPSE_VERB | frozenset((
    "come", "gone", "pass", "end", "close", "expire", "elapse", "lapse", "arrive", "near",
    "approach", "finish", "conclude", "begun", "start", "begin", "open"))
_UNTIL_SCHEDULE_PARTICIPLE = frozenset((
    "extended", "postponed", "delayed", "moved", "pushed", "reached", "set", "changed",
    "rescheduled", "lifted", "closed", "passed", "reset"))
_UNTIL_AUX_ADVERB = frozenset(("not", "never", "yet", "finally", "already", "just", "nearly",
                               "almost", "officially", "actually", "really", "since", "long",
                               "all", "but"))  # "had all but passed"
# An aspectual verb with an elapse gerund ("started approaching", "kept
# looming") is the time noun's own; with any other gerund ("started receiving
# prizes") it is the counted group's.
_UNTIL_ASPECT_VERB = frozenset(("started", "began", "kept", "continued"))
_UNTIL_ELAPSE_GERUND = frozenset((
    "approaching", "nearing", "looming", "closing", "ending", "expiring", "winding", "drawing",
    "creeping", "getting", "coming", "passing", "running"))
# Particles that complete an intransitive phrasal verb ("wrapped up", "ran out").
_UNTIL_PARTICLE = frozenset(("up", "down", "out", "off", "over", "by", "around", "in"))
_UNTIL_MOTION_VERB = frozenset((
    "got", "get", "gets", "drew", "draws", "grew", "grows", "came", "comes", "crept", "creeps",
    "edged", "inched", "rolled", "ran", "runs", "wound"))
_UNTIL_NEARNESS = frozenset((
    "closer", "nearer", "near", "close", "nigh", "here", "around", "round", "out", "down", "on"))
_UNTIL_SINGULAR_AUX = frozenset(("is", "was", "has", "does"))
_UNTIL_SHARED_AUX = frozenset(("had", "did"))
# Words that open an object noun phrase: an elapse verb before one is
# transitive ("until Friday closed their accounts"), so it is the main predicate.
_UNTIL_OBJECT_OPENER = frozenset((
    "the", "a", "an", "their", "our", "his", "her", "its", "my", "your", "this", "that", "these",
    "those", "some", "any", "all", "every", "each", "no"))
# Every word that can open the time noun's own verb group; any other word right
# after a definite time noun ("the minute hand moved") shows the noun opened an
# embedded clause instead.
_UNTIL_SUBJECT_AGREEMENT = (_UNTIL_SINGULAR_AUX | _UNTIL_SHARED_AUX | _UNTIL_MOTION_VERB
                            | frozenset(("took", "kicked")))
_ATTACHED_AUX = frozenset((
    "are", "were", "is", "was", "be", "been", "being", "have", "has", "had", "do", "does", "did",
    "not", "can", "could", "may", "might", "must", "will", "would", "shall", "should", "cannot",
    "currently", "still", "already", "also", "now", "otherwise", "then"))
# A past participle after a determiner, preposition or "not" ("from the listed
# countries", "in restricted areas") is attributive, and one before "by" is a
# passive ("areas affected by the ban"); any other past form ("from Canada
# confirmed their entries", "who entered reached the finals", "from Canada
# collected prizes") is the main predicate.
_ATTRIBUTIVE_BEFORE = frozenset((
    "the", "a", "an", "any", "all", "some", "certain", "other", "these", "those", "this", "their",
    "our", "your", "its", "his", "her", "non", "in", "on", "at", "of", "from", "to", "for", "with",
    "by", "within", "outside", "inside", "into", "across", "throughout", "under", "over", "not"))
# A status participle after a determiner or preposition modifies the noun
# that follows ("who have not submitted a signed consent form", "with the
# selected entries"), so it is no main predicate. Possessive pronouns that are
# also objects ("her", "his") are left out: "who called her received prizes".
_STATUS_PARTICIPLE = frozenset((
    "entered", "joined", "applied", "submitted", "signed", "claimed", "received", "removed",
    "notified", "contacted", "emailed", "selected", "chosen", "drawn", "picked", "announced",
    "awarded", "disqualified", "excluded", "rejected", "flagged", "qualified"))
_ATTRIBUTIVE_STATUS_BEFORE = _ATTRIBUTIVE_BEFORE - frozenset(("his", "her", "not"))
# A status participle that opens the object of a transfer verb ("has not
# given signed written parental consent") or of a withholding verb ("has
# withheld his signed consent", "lacks her signed consent") modifies the
# consent noun within three words; without such a verb ("who entered signed
# consent forms") it stays a main predicate.
_CONSENT_TRANSFER_VERB = frozenset((
    "give", "gives", "gave", "given", "provide", "provides", "provided", "grant", "grants",
    "granted", "obtain", "obtains", "obtained", "submit", "submits", "submitted",
    "withhold", "withholds", "withheld", "refuse", "refuses", "refused", "decline", "declines",
    "declined", "deny", "denies", "denied", "revoke", "revokes", "revoked", "lack", "lacks",
    "lacked", "omit", "omits", "omitted")) | frozenset(_CONSENT_HANDOVER_VERBS)
# A participle that describes how a consent document was made ("a duly
# executed waiver", "his notarized release") opens its object like "signed";
# the consent-object regex reads the same list (_CONSENT_DOCUMENT_PARTICIPLES).
_CONSENT_OBJECT_PARTICIPLE = _STATUS_PARTICIPLE | frozenset(_CONSENT_DOCUMENT_PARTICIPLES)
_CONSENT_NOUN = frozenset(
    form for noun in _CONSENT_HEAD_NOUNS + _CONSENT_DOCUMENT_NOUNS for form in (noun, noun + "s"))
_CONSENT_OBJECT_REACH = 3
# A result subject before a notice or decision participle and "by" ("winners
# informed by email", "results posted by the sponsor") states a completed
# update; any other participle ("entrants referred by a member", "entries
# countersigned by a guardian") keeps the passive restriction.
_TERMINAL_SUBJECT = frozenset((
    "winner", "winners", "draw", "drawing", "results", "result", "finalists", "finalist", "prizes",
    "prize", "recipient", "recipients", "awardee", "awardees", "honoree", "honorees", "champ",
    "champs", "champion", "champions", "victor", "victors", "medalist", "medalists", "medallist",
    "medallists"))
# The result subject must open the text, after a determiner at most; inside
# a clause with its own verb ("who are past winners verified by the sponsor")
# it is a predicate noun, never the subject of a completed update.
# A determiner may come with a count or a result adjective ("the five
# winners", "all 10 winners", "the lucky winners", "grand prize winners"), up
# to four words; a distributive determiner or an indefinite article opens it
# too ("each winner", "every recipient", "a winner", "an awardee").
# A quantifier or count may take a partitive "of" ("each of the winners",
# "two of our finalists", "all of the 10 winners").
_RESULT_QUANTIFIER = frozenset((
    "all", "any", "both", "each", "several", "many", "some", "most", "half", "none", "one", "two",
    "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "twenty",
    "fifty", "hundred"))
_RESULT_SUBJECT_LEAD = _RESULT_QUANTIFIER | frozenset((
    "the", "a", "an", "single", "our", "every", "these", "those",
    "selected", "lucky", "grand", "prize", "top", "final", "chosen", "winning", "remaining",
    "first", "second", "third", "main", "runner", "up"))
_RESULT_SUBJECT_LEAD_WORDS = 6
# A result subject may be a hyphenated "runner-up" or "runners-up", and
# result subjects may be coordinated ("winners and finalists", "winners or
# runners-up"); the coordination adds at most four words to the subject.
_RUNNER_UP_HEAD = frozenset(("runner", "runners"))
_RESULT_COORDINATOR = frozenset(("and", "or"))
_RESULT_COORDINATED_WORDS = 4
_RESULT_CONJUNCT_LEAD_WORDS = 3
# An adverb may stand between the result subject and its participle
# ("winners already informed by email", "winners all notified by phone").
_RESULT_ADVERB = frozenset((
    "already", "now", "recently", "officially", "privately", "directly", "individually",
    "promptly", "just", "all", "each", "personally", "since", "also", "soon", "shortly", "currently"))
_RESULT_ADVERBS = 2
_RESULT_PASSIVE_AUX = frozenset(("were", "was", "are", "is"))
_RESULT_PERFECT_AUX = frozenset(("have", "has", "had"))
# A future modal before a passive "be" ("winners will be reached", "winners
# may be contacted"); a periphrastic future needs its own lead ("are going to
# be", "have yet to be"), and "should" states an expectation ("winners
# should be notified soon"). Only a contact participle reports the update
# there: an obligation ("winners must be notified") or any other participle
# ("winners will be verified by ID", "winners may be disqualified") states a
# rule.
_RESULT_MODAL_AUX = frozenset(("will", "shall", "may", "might", "should"))
# A "get" passive reads like its "be" form ("a winner got notified", "winners
# have gotten their emails", "winners are getting notified", "winners will
# get notified"); a bare present "get" is a "be" that still needs its modal.
_RESULT_GET_AS_BE = {"got": "was", "gets": "is", "get": "be", "gotten": "been", "getting": "being"}
# A present simple passive after a result subject ("a winner is selected",
# "winners are drawn", "a winner gets notified") before a schedule in its own
# clause describes the drawing still to come, never a completed update: a
# future or recurring time ("tomorrow", "weekly", "next week", "each month",
# "on Friday"), a duration ("within 3 days"), a pending event ("after the
# deadline", "at the end of the month", "once the contest ends", "when
# entries close") or an eligible pool ("from eligible entries"). Punctuation,
# a bracket or a spaced dash ends the clause ("winners are notified, see you
# next week" stays an update), and so does a clause opener ("so", "then",
# "thanks", a pronoun) or a coordinator before anything but a second
# participle ("winners are notified and prizes ship next week"; but "a
# winner is selected and notified next week"). A dated "on December 2" may
# be past, so only a weekday counts after "on".
_RESULT_PRESENT_AUX = frozenset(("is", "are", "gets"))
_RESULT_SCHEDULE_WORD = frozenset(("tomorrow", "tonight", "later", "whenever"))
# A frequency word is a schedule only as an adverb ("winners are drawn
# weekly", "drawn weekly from eligible entries"); before a noun it is an
# adjective ("announced in our weekly newsletter").
_RESULT_SCHEDULE_FREQUENCY = frozenset((
    "weekly", "monthly", "daily", "hourly", "nightly", "yearly", "annually", "biweekly", "quarterly"))
_RESULT_SCHEDULE_ADVERB_FOLLOW = frozenset((
    "from", "by", "at", "on", "in", "via", "until", "through", "during", "after", "before", "among"))
# A past time anywhere in the window ("after the draw yesterday", "drawn
# last week") dates the update as done, and so does a past verb before the
# schedule, unless it is a coordinated or attributive participle ("from the
# drawing held on Friday"; but "selected and notified next week", "selected
# from verified entries next week", "drawn weekly from entries received").
_RESULT_SCHEDULE_PAST = frozenset(("yesterday", "ago", "last", "earlier", "previously"))
# A past or perfect verb after the event noun ("after the giveaway was
# over", "after the deadline had passed") makes it done, not pending.
_RESULT_SCHEDULE_PAST_AUX = frozenset(("was", "were", "had", "has", "have"))
_RESULT_EVENT_DATING_REACH = 5
# Words that say an event is over ("the draw, now complete", "the giveaway
# that is now over", "the draw this past Friday", "the contest wound down");
# only an aside that opens with one, a relative pronoun or a completion verb
# is read for the event's dating ("(no purchase required)" is not).
_RESULT_EVENT_OVER = frozenset((
    "past", "over", "complete", "completed", "finished", "done", "wound", "shut", "concluded", "ended",
    "closed", "expired", "passed", "held", "took", "ran", "happened", "occurred", "wrapped"))
_RESULT_EVENT_ASIDE = re.compile(
    rf"(?:,|\(|\s*(?:-+|[\u2013\u2014]))\s*(?=(?:which|that|now|already|{'|'.join(sorted(_RESULT_EVENT_OVER))})\b)",
    re.I)
# A completion adverb before the participle ("winners are now notified",
# "are already drawn") reports the update, whatever schedule follows.
_RESULT_COMPLETION_ADVERB = frozenset(("now", "already", "just", "finally", "officially"))
_RESULT_SCHEDULE_PERIOD = frozenset((
    "week", "weekend", "month", "year", "day", "morning", "evening", "quarter", "round",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"))
_RESULT_SCHEDULE_LEAD = frozenset(("next", "each", "every", "following"))
_RESULT_SCHEDULE_EVENT = frozenset((
    "deadline", "close", "closing", "contest", "giveaway", "promotion", "sweepstakes", "entry",
    "entries", "draw", "drawing", "period", "campaign", "event", "voting", "registration"))
_RESULT_SCHEDULE_COUNT = frozenset((
    "a", "an", "one", "two", "three", "four", "five", "six", "seven", "ten", "fourteen", "thirty",
    "few", "several"))
_RESULT_SCHEDULE_REACH = 8
_RESULT_SCHEDULE_WEEKDAY = frozenset((
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"))
_RESULT_SCHEDULE_LEAD_DET = frozenset(("the", "each", "every", "this", "next"))
# A weekday or a current period after "this" or "coming" ("this Friday",
# "this coming weekend", "this month") still dates a present passive ahead;
# "this past Friday" does not.
_RESULT_SCHEDULE_UPCOMING = _RESULT_SCHEDULE_WEEKDAY | frozenset(("weekend", "week", "month"))
# Punctuation, a bracket or a spaced dash ends the clause, and so does a word
# that opens a new one ("so come back tomorrow", "then prizes ship", "thanks,
# see you next week").
_RESULT_SCHEDULE_CLAUSE = re.compile(r"[,;:!?()\[\]\u2013\u2014]|\s-+\s|\.(?:\s|$)")
_RESULT_SCHEDULE_STOP = frozenset((
    "and", "or", "nor", "but", "so", "then", "thanks", "thank", "see", "stay", "come", "check", "please",
    "we", "you", "they", "i", "with", "while", "for"))
_WEEKDAY_OR_MONTH_WORD = re.compile(_WEEKDAY_OR_MONTH)
_RESULT_AUX_WORDS = 4  # "have been", "were", "are being", "will be", "are going to be"
# Every spelling of a direct-message participle ("DMed", "DM'd", "DM-ed",
# "PM'd"), shared by the notice and contact participle sets.
_MESSAGE_PARTICIPLE = frozenset(
    spelling for verb in ("dm", "pm") for spelling in (f"{verb}ed", f"{verb}'d", f"{verb}\u2019d", f"{verb}-ed"))
_NOTICE_PARTICIPLE = _MESSAGE_PARTICIPLE | frozenset((
    "informed", "advised", "alerted", "messaged", "texted", "phoned", "called", "mailed", "confirmed",
    "reached", "telephoned", "pinged",
    "posted", "published", "revealed", "determined", "decided", "verified", "shipped", "delivered",
    "dispatched", "credited"))
_RESULT_CONTACT_PARTICIPLE = _MESSAGE_PARTICIPLE | frozenset((
    "notified", "contacted", "emailed", "e-mailed", "direct-messaged", "informed", "advised", "alerted", "messaged", "texted",
    "phoned", "called", "reached", "telephoned", "pinged"))
_HYPHENATED_CONTACT_PARTICIPLE = frozenset(("e-mailed", "direct-messaged"))
# A determiner or possessive may open the consent object before the
# participle ("has not given his signed parental consent"), and closed-class
# modifiers may follow it ("has withheld his prior signed consent", "has
# withheld her prior written signed consent").
_CONSENT_OBJECT_DETERMINER = frozenset((
    "their", "his", "her", "its", "our", "your", "my", "the", "a", "an", "any"))
_CONSENT_OBJECT_ADJECTIVE = frozenset((
    "prior", "written", "signed", "express", "explicit", "formal", "notarized", "notarised",
    "parental", "guardian", "advance", "verifiable", "verified", "required", "necessary", "proper",
    "full", "legal", "documented", "such")) | frozenset(_CONSENT_DOCUMENT_PARTICIPLES)
_CONSENT_OBJECT_LEAD_WORDS = 4
_DESCRIPTIVE_PARTICIPLE = frozenset((
    "prohibited", "barred", "banned", "restricted", "located", "based", "domiciled", "affiliated",
    "associated", "related", "connected", "employed", "required", "permitted", "allowed",
    "authorized", "authorised", "licensed", "aged", "listed", "named", "specified", "designated",
    "excepted", "united", "limited", "detailed", "described", "stated", "outlined", "married",
    "emancipated", "accompanied", "unaccompanied", "supervised", "unsupervised", "enrolled",
    "incarcerated", "sponsored", "invited", "unemployed", "retired", "disabled", "naturalized",
    "naturalised", "documented", "undocumented", "licenced", "certified"))
_IRREGULAR_PAST = frozenset((
    "won", "took", "got", "made", "came", "went", "sent", "gave", "saw", "left", "met", "wrote",
    "drew", "ran", "became", "began", "bought", "brought", "caught", "chose", "found", "held",
    "heard", "kept", "knew", "led", "lost", "paid", "said", "sold", "spent", "stood", "told",
    "threw", "grew", "flew", "showed", "beat", "hit", "rode", "spoke", "swam", "wore"))
_AS_WELL_AS = re.compile(r"\bas\s+well\s+as\b", re.I)
# A colon clock time ("5:30", "11:59") is one word, so a lead-in reads it as
# a time ("until around 5:30 pm") rather than two bare counts.
# A messaging participle spelled with a hyphen ("DM-ed", "PM-ed") stays one
# word, as "DM'd" does; the listed contact participles carry each spelling.
_HYPHENATED_MESSAGE_PARTICIPLE = ("dm", "pm")
_ATTACHED_WORD = re.compile(
    rf"\d{{1,2}}:\d{{2}}\b|(?:{'|'.join(_HYPHENATED_MESSAGE_PARTICIPLE)})-ed\b|[a-z0-9]+(?:['’][a-z]+)?", re.I)
# A day of the month or a four-digit year after "May" makes it the month,
# not the modal ("as of May 1, 2030", "as of May 2030").
_DATE_AFTER_MAY = re.compile(r"(?:0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?|(?:19|20)\d{2}", re.I)
_YEAR_AFTER_MAY = re.compile(r"(?:19|20)\d{2}")
_RELATIVE_YEAR_LEAD = frozenset(("this", "next", "last", "that", "the"))
# A day-first date ("as of 15 May", "on the 15th of May") puts its day before
# "May"; the day must itself follow a date preposition, "as of" or an article,
# so a counted subject before the modal ("who turned 15 may enter", "up to 15
# may enter", "a maximum of 15 may enter") is no date. The month is
# capitalized there, so a lowercase modal after a day ("who entered by the
# 15th may claim prizes") keeps its verb reading.
_DAY_BEFORE_MAY = re.compile(r"(?:0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?", re.I)
_DATE_PREPOSITION = frozenset((
    "on", "by", "until", "till", "til", "before", "after", "since", "from", "through", "thru"))


def _day_precedes_may(words: list[str], index: int, before: str = "") -> bool:
    """True when a day of the month leads "may" at ``index`` ("as of 15 May",
    "by 15th May", "the 15th of May"). ``before`` is the word just ahead of
    ``words``: the "of" ending an age-at-time qualifier ("under 18 as of",
    "at the time of") leads a date as "as of" does."""
    day = index - 1
    if day >= 1 and words[day] == "of" and words[day - 1][-2:] in ("st", "nd", "rd", "th"):
        day -= 1  # "the 15th of May"
    if day < 0 or not _DAY_BEFORE_MAY.fullmatch(words[day]):
        return False
    if day == 0:
        return before == "of"
    lead = words[day - 1]
    # After "the" only an ordinal is a day ("the 15th May"; "among the 15 May
    # claim prizes" counts people).
    return (lead in _DATE_PREPOSITION or (lead == "the" and not words[day].isdigit())
            or (lead == "of" and (words[day - 2] == "as" if day >= 2 else before == "as")))


# A month phase before a capitalized "May" ("as of late May", "by mid-May",
# "in early May", "as of the end of May") names a part of the month. Like a
# day, the phase must follow a date preposition, "in" or "as of", so a
# shouted "WHO ENTERED LATE MAY CLAIM" keeps the modal.
_MONTH_PHASE_WORD = frozenset(("early", "mid", "late"))
_MONTH_PHASE_NOUN = frozenset(("end", "middle", "beginning", "start"))
_MONTH_PHASE_LEAD = _DATE_PREPOSITION | frozenset(("in", "at", "around", "toward", "towards", "during"))


def _phase_precedes_may(words: list[str], index: int, before: str = "") -> bool:
    """True when a month phase leads "May" at ``index`` ("late May",
    "mid-May", "the end of May") after a date lead."""
    if index >= 1 and words[index - 1] in _MONTH_PHASE_WORD:
        phase = index - 1
    elif index >= 2 and words[index - 1] == "of" and words[index - 2] in _MONTH_PHASE_NOUN:
        phase = index - 2
        if phase >= 1 and words[phase - 1] == "the":
            phase -= 1
    else:
        return False
    if phase == 0:
        return before == "of" or before in _MONTH_PHASE_LEAD
    lead = words[phase - 1]
    return lead in _MONTH_PHASE_LEAD or (
        lead == "of" and (words[phase - 2] == "as" if phase >= 2 else before == "as"))


def _may_opens_a_date(words: list[str], index: int, before: str = "", capitalized: bool = False) -> bool:
    """True when "may" at ``index`` is the month of a date: a day follows it
    ("May 1"), a capitalized "May" follows a day ("15 May", "the 15th of
    May"), a year follows ("May 2030"), or "of" and a four-digit or relative
    year ("May of 2030", "May of this year", "May of the following year").
    ``before`` is the word just ahead of ``words``."""
    if capitalized and (_day_precedes_may(words, index, before) or _phase_precedes_may(words, index, before)):
        return True
    following = words[index + 1:index + 5]
    if following and _DATE_AFTER_MAY.fullmatch(following[0]):
        return True
    if len(following) < 2 or following[0] != "of":
        return False
    if _YEAR_AFTER_MAY.fullmatch(following[1]):
        return True
    if following[1] not in _RELATIVE_YEAR_LEAD:
        return False
    year = following[2:4] if following[1] == "the" else following[2:3]
    return bool(year) and year[-1] == "year" and (
        len(year) == 1 or year[0] in ("following", "next", "previous", "same", "current"))
_COUNTED_STATUS = re.compile(
    r"\b(?:were|was|is|are|has|have|had|got|get|gets|took|won|entered|joined|applied|participated"
    r"|submitted|signed|claimed|received|removed|notified|contacted|emailed|selected|chosen"
    r"|drawn|picked|announced|awarded|disqualified|excluded|rejected|flagged|qualified"
    r"|must|will|would|shall|should|can|could|may|might|need|needs|cannot|did|do|does)\b", re.I)
# A present restrictive predicate after the attached group ("under 18 from
# Canada are not eligible", "under 18 who live abroad cannot enter") still
# states the restriction.
_RESTRICTIVE_PREDICATE = re.compile(
    r"\b(?:(?:are|is)\s+(?:not\s+(?:eligible|allowed|permitted)|ineligible|excluded|prohibited|barred"
    r"|restricted)|(?:cannot|can['’]t|may\s+not|must\s+not)\s+(?:enter|participate|apply|win))\b",
    re.I)
_HYPHEN_AGE_GROUP = re.compile(
    r"\s*(?:(?:under|over|below|above)\s+)?\d+(?:-\d+)?[-\s](?:years?|yrs?)[-\s]olds?\b", re.I)
# Unambiguously finite predicates (auxiliaries, modals, intransitive/simple-past
# verbs) that turn a restricted-group noun into the subject of a separate clause.
_GROUP_PREDICATE = re.compile(
    r"\s*(?:must|will|would|shall|should|can|could|may|might|are|is|was|were"
    r"|have|has|had|do|does|did|need|needs|agree|please|cannot"
    r"|(?:ca|wo|sha|do|does|did|is|are|was|were|has|have|had|can|could|will|would"
    r"|shall|should|may|might|must|need)n['\u2019]t"
    r"|got|won|chose|drew|took|gave|began|ended|closed|completed|finished|claimed)\b", re.I)
# Transitive past-or-participle status verbs: active or bare/adverbial updates
# ("applicants selected a winner", "applicants received a confirmation email",
# "applicants already contacted", "applicants notified.", "applicants chosen.")
# close intake, while an explicit restrictive participle complement ("employees
# selected by the sponsor only", "residents notified of ineligibility only",
# "members chosen as judges") restricts the group.
_PAST_STATUS_VERB = re.compile(
    r"\s*(?:received|submitted|notified|contacted|emailed|messaged|reached|informed|confirmed"
    r"|selected|chosen|drawn|picked|announced|awarded|sent|made)\b", re.I)
# After "submitted" a department gerund with an object ("by shipping their
# completed forms", "by purchasing a qualifying product", "by shipping this
# form") is the submission method; a time phrase after it ("by staffing this
# month", "by recruiting the previous year") keeps the department as agent.
# A period unit may carry a calendar qualifier ("business day", "fiscal year");
# the qualifier alone ("the next business plan") names no period.
_PERIOD_QUALIFIER = (
    r"(?:(?:business|work|working|calendar|school|fiscal|financial|academic|tax|bank|banking)\s+)?"
)
# Day parts, weekdays and calendar spans name a period like a clock unit
# ("each night", "every weekday", "every Friday", "this Friday", "the past
# decade"); after a count they take a plural ("the past two years", "every 2
# weeks", "the last few nights"). A weekday stays out of the plural list, which
# also names an entry object ("register for the Friday livestream").
# A weekday may be abbreviated, with or without its period ("every Fri.",
# "this Thurs"), and may carry a day part ("every Friday afternoon", "this
# Monday morning"); a month names a period too ("this December", "every
# October", "next Jan."). Abbreviations and "May" must be capitalized, so a
# lowercase word ("sat", "mar", "may") keeps its ordinary reading. An
# abbreviation always takes its own period, so the period phrase must still
# end after it ("every Fri. at noon"); a noun, number or hyphen there ("every
# Fri. build", "every Dec. 1 build", "every Mon.-Fri. build") shows the
# abbreviation modifies what follows.
_WEEKDAY_FULL = r"(?:mon|tues|wednes|thurs|fri|satur|sun)day"
_WEEKDAY_ABBREV = r"(?-i:(?:Mon|Tues?|Wed|Thu(?:rs?)?|Fri|Sat|Sun)\b(?:\.|(?!\.)))"
# One weekday pattern, full or abbreviated, serves every schedule phrase
# ("every Fri.", "the first Fri. of the month").
_WEEKDAY_NAME = rf"(?:{_WEEKDAY_FULL}|{_WEEKDAY_ABBREV})"
# A day part may follow any day noun, named or generic ("every Friday
# afternoon", "every weekday afternoon", "each weekend morning").
_DAY_PART = r"(?:\s+(?:morning|afternoon|evening|night))?"
_PERIOD_WEEKDAY = rf"{_WEEKDAY_NAME}{_DAY_PART}"
_PERIOD_MONTH = (
    r"(?:january|february|march|april|june|july|august|september|october|november|december"
    r"|(?-i:May)|(?-i:(?:Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\b(?:\.|(?!\.))))"
)
_PERIOD_NOUN_BASE = (
    rf"(?:{_TIME_UNIT}|season|semester|trimester|term|spring|summer|fall|autumn|winter|weekend"
    r"|weekday|weeknight|morning|afternoon|evening|night|noon|midnight|decade"
    rf"|(?:{_WEEKDAY_FULL}|week(?:day|end)|day){_DAY_PART})"
)
_PERIOD_NOUN = rf"(?:{_PERIOD_NOUN_BASE}|{_PERIOD_WEEKDAY}|{_PERIOD_MONTH})"
_PERIOD_NOUNS = (
    rf"(?:{_TIME_UNIT}|seasons?|semesters?|trimesters?|terms?|springs?|summers?|falls?|autumns?"
    r"|winters?|weekends?|weekdays?|weeknights?|mornings?|afternoons?|evenings?|nights?|decades?)"
)
# The unit must end the phrase. A possessive, a hyphenated compound or a
# following noun makes it part of the gerund's object ("each year's builds",
# "each year-end build", "the next year model"); nouns are an open class, so
# the phrase ends only before punctuation, a closed-class word (preposition,
# conjunction, auxiliary, modal, pronoun, adverb) or a participle ("the
# previous month are not eligible", "this year starting in March").
_PERIOD_END = (
    r"(?=\s*(?:$|[^\w\s'\u2019-]|-(?![a-z])|['\u2019](?!s?\b|\s+[a-z])|[a-z]+n['\u2019]t\b"
    # A participle ends the phrase, but a day part in -ing ("every Friday
    # morning build") is a noun that continues it.
    r"|(?!(?:morning|evening)\b)[a-z]+ing\b"
    r"|(?:in|on|at|for|from|to|of|with|by|during|before|after|until|till|via|through|across|under"
    r"|over|per|since|following|and|or|but|nor|so|then|unless|once|if|when|where|while|whereas"
    r"|because|though|although|as|than|whether|are|is|was|were|be|been|being|have|has|had|do|does"
    r"|did|can|cannot|could|may|might|must|will|would|shall|should|need|needs|not|they|we|he|she"
    r"|it|who|which|that|those|these|only|ago|again|too|also|instead|still|now|already|just"
    r"|onwards?|forward|here|there|even|ever|never)\b))"
)
# A compound period unit ("pay period", "billing cycle", "work week") names
# a period like a clock unit. The one list serves every schedule branch: a
# single period unit after a relative or demonstrative word ("the next pay
# period", "this billing cycle") or a recurring quantifier ("each pay
# period"), a count ("every two pay periods") and an ordinal ("the first
# week of the pay period").
_COMPOUND_PERIOD = (
    r"(?:(?:pay|payroll|billing|reporting|grading|accounting)\s+(?:period|cycle)|work\s*week)"
)
# A trailing abbreviation period ("Fri.") ends the word like a boundary.
_PERIOD_UNIT = (
    rf"(?:{_PERIOD_QUALIFIER}{_PERIOD_NOUN}(?:(?<=\.)|\b)|{_COMPOUND_PERIOD}\b){_PERIOD_END}"
)
# Right after "the" a month or weekday abbreviation is a name ("printing the
# Sun", "hosting the March"); only a relative word makes it a period ("the
# next Sun", "the following March").
_PERIOD_UNIT_AFTER_THE = (
    rf"(?:{_PERIOD_QUALIFIER}{_PERIOD_NOUN_BASE}|{_COMPOUND_PERIOD})\b{_PERIOD_END}"
)
# A counted period ("two years", "2 weeks", "a few nights", "two pay
# periods", "3 business days"); a count before any other noun ("the next two
# builds", "every two builds") stays an object.
_COUNTED_PERIOD = (
    rf"{_TIME_COUNT}\s+(?:{_PERIOD_QUALIFIER}{_PERIOD_NOUNS}|{_COMPOUND_PERIOD}s?)\b{_PERIOD_END}"
)
# After "this", "that", "these" or "those" a relative word alone marks a
# period ("this past ..."); after "the" a whole period phrase must follow, and
# "first" only opens a counted one ("the first two weeks", not "the first day").
_RELATIVE_PERIOD_BASE = r"(?:previous|last|next|past|following|same|current)"
_RELATIVE_PERIOD_WORD = rf"(?:{_RELATIVE_PERIOD_BASE}|prior|coming|upcoming)"
# After a demonstrative, a relative word that may also modify a thing
# ("this coming build", "this upcoming release") marks a period only before
# a period unit ("this upcoming pay period", "this coming work week").
# A plural demonstrative takes a counted or plural period after the relative
# word ("these upcoming two pay periods", "those past few weeks", "these
# coming pay periods").
_PLURAL_PERIOD = rf"(?:{_PERIOD_QUALIFIER}{_PERIOD_NOUNS}|{_COMPOUND_PERIOD}s)\b{_PERIOD_END}"
_SCHEDULE_WORD = (
    rf"(?:{_RELATIVE_PERIOD_BASE}\b|{_COUNTED_PERIOD}|{_PERIOD_UNIT}"
    rf"|{_RELATIVE_PERIOD_WORD}\s+(?:{_PERIOD_UNIT}|{_COUNTED_PERIOD}|{_PLURAL_PERIOD}))"
)
# After "the", a bare relative adjective is no time adverbial ("the last
# prototype"); only a whole period phrase is ("the previous year", "the next
# business day", "the past two years").
# An ordinal weekday ("the first Monday in May", "the last Friday of the
# month", "the 2nd Tuesday of each month") is a schedule too, with or without
# a day part ("the first Friday afternoon of each month", "the first Fri.
# afternoon"); a noun after the day part ("the first Friday afternoon build")
# still makes it the object.
# Coordinated ordinals share the day noun ("the first and third Friday of
# each month", "the 1st and 15th day of each month", "the first, third and
# fifth Monday"), and a bare "day" is an ordinal schedule only with its
# "of"/"in" period ("the first day of each month", not "the first day").
_ORDINAL = r"(?:first|second|third|fourth|fifth|last|final|penultimate|\d{1,2}(?:st|nd|rd|th))"
# Ordinals may be listed ("the first and third Monday", "every 1st, 2nd and
# 3rd Friday"), shared by the ordinal weekday and the recurring period.
_ORDINAL_LIST = rf"{_ORDINAL}(?:\s*,\s*{_ORDINAL}|\s*,?\s+(?:and|or|&)\s+(?:the\s+)?{_ORDINAL}){{0,3}}"
# A calendar span may carry a qualifier ("the school year", "the fiscal
# year", "each business week", "the pay period", "each billing cycle"); the
# same spans may follow the ordinal too ("the first week of each month", "the
# second quarter of the fiscal year").
_ORDINAL_SPAN = (
    r"(?:(?:(?:business|work|working|calendar|school|fiscal|financial|academic|tax|bank|banking)\s+)?"
    r"(?:month|year|quarter|week|semester|trimester|term|season)"
    rf"|{_COMPOUND_PERIOD})"
)
# A recurring period may skip or count its spans ("the first day of every
# other month", "of every second month", "of every two months").
_ORDINAL_OF_PERIOD = (
    rf"\s+(?:of|in)\s+(?:(?:the|each|this|next|that)\s+|every\s+(?:(?:other|{_ORDINAL}|{_TIME_COUNT})\s+)?)?"
    rf"(?:{_ORDINAL_SPAN}s?"
    r"|jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b"
)
_ORDINAL_WEEKDAY = (
    rf"{_ORDINAL_LIST}\s+"
    rf"(?:(?:(?:{_WEEKDAY_FULL}|weekday|weekend|(?:business|working|calendar|school|bank|banking)\s+day)s?\b"
    rf"|{_WEEKDAY_ABBREV})"
    rf"{_DAY_PART}(?:{_ORDINAL_OF_PERIOD})?"
    # A bare "day" or a calendar span is a schedule only with its period
    # ("the first day of the school year", "the first week of each month").
    rf"|days?\b{_DAY_PART}{_ORDINAL_OF_PERIOD}|{_ORDINAL_SPAN}s?\b{_ORDINAL_OF_PERIOD})"
    rf"{_PERIOD_END}"
)
_SCHEDULE_PHRASE = (
    rf"(?:(?:{_RELATIVE_PERIOD_WORD}|first)\s+{_COUNTED_PERIOD}|{_RELATIVE_PERIOD_WORD}\s+{_PERIOD_UNIT}"
    rf"|{_PERIOD_UNIT_AFTER_THE}"
    rf"|{_ORDINAL_WEEKDAY})"
)
# A relative past time ("a week ago", "an hour ago", "a few days ago") dates
# the training rather than opening its object.
# A compound period counts too ("a pay period ago", "a billing cycle ago").
# A qualified unit counts too ("a business day ago", "a calendar day ago",
# "a business week ago").
# An inverted count after the unit ("a week or two ago", "a month or so
# ago") dates it the same way, and so does a fraction after the unit ("an
# hour and a half ago", "a day and a quarter ago"), or a fraction before it
# ("one and a half hours ago", "a half-hour ago", "a quarter of an hour ago").
_PRE_UNIT_FRACTION = (
    r"(?:and[-\u2010\u2011\s]+(?:a|one|three)[-\u2010\u2011\s]+(?:half|quarters?)[-\u2010\u2011\s]+"
    r"(?:(?:or|to)\s+(?:two|three|four|five|six|seven|eight|nine|ten|\d{1,3})\s+)?"
    r"|(?:half|quarters?)(?:\s+of\s+an?\s+|[-\u2010\u2011\s]+))"
)
_RELATIVE_PAST = (
    rf"(?:few\s+|couple\s+(?:of\s+)?|{_PRE_UNIT_FRACTION})?(?:{_PERIOD_QUALIFIER}{_PERIOD_NOUNS}|{_COMPOUND_PERIOD}s?)"
    rf"{_COUNT_FRACTION}?{_COUNT_UNIT_ALTERNATIVE}?\s+ago\b"
)
# A pre-unit range after the first count ("one or two weeks ago", "one to
# two weeks ago", "one or 2 pay periods ago") dates it too.
_RELATIVE_PAST_RANGE = r"(?:(?:or|to)\s+(?:two|three|four|five|six|seven|eight|nine|ten|\d{1,3})\s+)?"
# A recurring period ("each year", "every other month", "all summer", "every
# two weeks") is a time adverbial too; before any other noun ("each build",
# "every two builds") the quantifier opens the gerund's object.
_RECURRING_PERIOD = (
    # "each pay period", "every billing cycle" and "each work week" are single
    # period units.
    # A relative or demonstrative period after "all" ("all last week", "all
    # this week", "all this past month") and an ordinal weekday, day or unit
    # after a recurring quantifier ("every first Monday", "each second Friday
    # afternoon", "every last pay period") are periods too, with "of" after
    # "all" ("all of last week", "all of the past week") and listed ordinals
    # ("every first and third Monday").
    rf"(?:each|every|all)\b(?!(?:(?<=all)\s+of(?:\s+the(?=\s+{_RELATIVE_PERIOD_WORD}\b))?)?\s+(?:other\s+|single\s+|{_ORDINAL_LIST}\s+"
    rf"|(?:this|that)\s+(?:{_RELATIVE_PERIOD_WORD}\s+)?|{_RELATIVE_PERIOD_WORD}\s+)?"
    rf"(?:{_COUNTED_PERIOD}|{_PERIOD_UNIT})"
    # A whole span after "all ... long" ("all week long", "all summer long",
    # "all season long"), spaced or hyphenated ("all year-round").
    rf"|(?<=all)\s+(?:the\s+)?{_PERIOD_QUALIFIER}{_PERIOD_NOUN_BASE}(?:\s+|{_COMPOUND_HYPHEN})(?:long|round)\b"
    rf"{_PERIOD_END}"
    # "each and every week".
    rf"|(?<=each)\s+and\s+every\s+{_PERIOD_UNIT}"
    # A partitive over a relative counted or plural span ("each of the past
    # two weeks", "every one of the last 3 pay periods", "each of the next
    # few months").
    # Weekdays count too ("each of the past two Fridays"), and a
    # demonstrative needs no relative word ("each of those two weeks").
    rf"|(?:(?<=each)|(?<=every))(?:(?:\s+single)?\s+one)?\s+of\s+"
    rf"(?:the\s+{_RELATIVE_PERIOD_WORD}|(?:these|those)(?:\s+{_RELATIVE_PERIOD_WORD})?)\s+"
    rf"(?:(?:{_TIME_COUNT}\s+)?{_WEEKDAY_FULL}s\b{_PERIOD_END}|{_COUNTED_PERIOD}|{_PLURAL_PERIOD}))"
)
_SUBMISSION_VERB = re.compile(r"\s*submitted\b", re.I)
# A bare submitted-item object, optionally with one modifier ("by shipping
# completed forms", "by printing entry forms"), is a method too, unlike a bare
# agent noun ("by recruiting agencies", "by marketing staff").
_SUBMITTED_ITEM = (
    r"(?:[a-z]+\s+)?(?:forms?|entries|entry|applications?|paperwork|documents?|documentation"
    r"|receipts?|photos?|pictures?|videos?|proofs?|ballots?|cards?|letters?|packages?|parcels?"
    r"|coupons?|codes?|tickets?|submissions?|materials?|samples?|products?|items?|labels?"
    r"|envelopes?|copies|records?|files?|essays?|portfolios?|resumes?|transcripts?)\b"
)
_SUBMISSION_MEANS = re.compile(
    r"\s*by\s+" + _ING_DEPARTMENT + r"\s+(?:(?:the|this|that|these|those)\s+(?!" + _SCHEDULE_WORD
    + r")|(?:a|an|our|your|their|its|his|her|my|out|up|off)\b|" + _SUBMITTED_ITEM + r")", re.I)
_PARTICIPLE_COMPLEMENT = re.compile(
    r"^\s*(?:"
    # A gerund before a particle or a determiner is a means ("by printing out
    # the form", "by editing their profile", "by mailing in the form"). A
    # department noun ("by marketing in Canada", "by marketing this year", "by
    # marketing through regional offices") is the passive agent unless a
    # particle follows ("by printing out the form") or, for a department that
    # is also an everyday gerund, an object ("by testing the beta"); otherwise
    # only after a submission verb can it be a method (see _SUBMISSION_MEANS).
    # "Out of <place>" ("by marketing out of Toronto") and a time adverbial
    # ("by training the previous year") keep the department reading.
    r"by\b(?!\s+(?:" + _ING_DEPARTMENT + r"\s+(?:out\b(?!\s+of\b)|up\b|off\b)"
    r"|" + _VERBAL_DEPARTMENT + r"\s+(?:(?:a|an|one)\b(?![-\s]+" + _RELATIVE_PAST_RANGE + _RELATIVE_PAST + r")"
    r"|(?:our|your|their|its|his|her|my)\b|" + _RECURRING_PERIOD
    + r"|the\s+(?!" + _SCHEDULE_PHRASE + r")|(?:this|that|these|those)\s+(?!" + _SCHEDULE_WORD + r"))"
    r"|(?!" + _ING_DEPARTMENT + r"\b)(?-i:[a-z]+ing)\s+(?:out|through|the|a|an|our|your"
    r"|their|this|that|its|his|her|my|each|every|all|one|in|up|on)\b|(?:means|way)\s+of\b|\d|(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?|r)?"
    r"|fri(?:day)?|sat(?:urday)?|sun(?:day)?|tomorrow|tonight|noon|midnight"
    r"|jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?"
    r"|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
    r"|next|this|e-?mail|mail|dms?|direct\s+message|phone|sms|text|message"
    r"|(?:(?:the|a|an)\s+)?(?:end|close|deadline|cutoff|random|lottery|draw(?:ing)?|raffle))\b))"
    r"|as\b(?!\s+(?:(?:a|the|our)\s+)?(?:(?:(?:grand\s+)?prize\s+)?winners?|finalists?|recipients?)\b)"
    r"|of\b(?!\s+(?:(?:the|our|their)\s+)?(?:results?|winners?|prizes?|outcomes?|wins?|selection|drawing|draw)\b)"
    r"|only\b)", re.I)
_WINNER_RESULT = re.compile(
    r"\b(?:meet\s+the\s+winners?|congratulations\s+to\b[^.!?\n]{0,100}\bwinners?"
    r"|winners?\s+(?:has|have)\s+been\s+(?:selected|chosen|announced))\b", re.I)
_ANNOUNCED = re.compile(r"\bwinners?\s+announced\b", re.I)
_SCHEDULED_TAIL = re.compile(
    r"^(?:soon|later|tomorrow|next\s+(?:week|month|year)"
    r"|in\s+(?:\d+|one|two|three|four|five|six|seven|a|an)\s+(?:days?|weeks?|months?|years?|hours?)"
    r"|within\s+(?:\d+|one|two|three|four|five|six|seven|a|an)\s+(?:days?|weeks?|months?))\b", re.I)
_VENUE_TAIL = re.compile(
    r"^(?:(?:in|on)\s+(?:(?:the|our)\s+)?(?:comments?|website|site|post|page)\b(?:\s+below\b)?)[.,!]?\s*",
    re.I)
_AMBIGUOUS_TAIL = re.compile(
    r"^(?:on\b|by\b|in\b|soon\b|later\b|may\b|might\b|will\b|shall\b|could\b|\d|[a-z]+\.?\s+\d)", re.I)
# A recognized clock-time suffix ("10 AM", "9:30 p.m.", "10 AM ET") is part of
# the schedule, meridiem and optional timezone included; a bare number such as
# "980 Ti" is a model number, not a time.
_CLOCK_TIME_TAIL = re.compile(
    r"^\s*(?:at\s+)?(?:\d{1,2}:\d{2}(?:\s*[ap]\.?\s?m\.?\b)?|\d{1,2}\s*[ap]\.?\s?m\b)"
    r"(?:\s+(?:[ecmp][sd]?t|utc|gmt)\b)?", re.I)
# Hardware/event tokens that follow a model number rather than an ordinary
# counted subject ("4090 GPUs", "980 Ti Giveaway", "2080 Laptop", "2020 Series").
_HARDWARE_TAIL_WORD = (
    r"(?:ti|super|xt|xtx|oc|se|pro|max|ultra|gb|tb|mb|x3d"
    r"|rtx|gtx|gpus?|cpus?|graphics|cards?|founders|laptops?|notebooks?"
    r"|desktops?|workstations?|pcs?|monitors?|series|models?|editions?"
    r"|giveaways?|sweepstakes|contests?|draws?|raffles?)"
)
# A 4-digit year placed after a clock time: comma-introduced (", 2031, live on
# Twitch", ", 2025, winners were emailed") is marked with \x03 before commas are
# stripped, while an unpunctuated 4-digit year must end the phrase or continue
# only with punctuation, timezone, or a separate numeric sentence (keeping
# "10 AM 2080 in our giveaway" / "10 AM 2080 for gamers" in Model D).
_COMMA_CLOCK_YEAR_MARK = re.compile(
    r"((?:\d{1,2}:\d{2}(?:\s*[ap]\.?\s?m\.?)?|\d{1,2}\s*[ap]\.?\s?m\.?)"
    r"(?:\s+(?:[ecmp][sd]?t|utc|gmt))?)\s*,\s*(\d{4})\b(,?)", re.I)
_COMMA_POST_CLOCK_YEAR = re.compile(
    rf"\s*\x03(\d{{4}})\b(?:(\x04)|(?!\s*{_HARDWARE_TAIL_WORD}\b))", re.I)
_POST_CLOCK_YEAR = re.compile(r"\s*(\d{4})\b", re.I)
_POST_YEAR_CONTINUATION = re.compile(
    r"^\s*(?:$|[;:(\[\-\u2013\u2014]|(?:[ecmp][sd]?t|utc|gmt)\b)", re.I)
# A number followed by a time unit is a countdown phrase that starts its own
# sentence after a clock time ("10 a.m. 24 hours remain"); it is not a model
# number hiding inside the date phrase ("9:30 p.m. 980 Ti").
_COUNTDOWN_TAIL = re.compile(
    r"\s*\d+\s+(?:hours?|hrs?|minutes?|mins?|seconds?|secs?|days?|weeks?|months?|years?)\b", re.I)
# An entry limit after a consumed clock time states its own rule ("10 a.m.
# 1 entry per person"), so the schedule stands.
_ENTRY_LIMIT_TAIL = re.compile(
    r"\s*\d[\d,]*\s+(?:(?:entr(?:y|ies)|entrants?|winners?|prizes?|submissions?"
    r"|applications?|tickets?)\b|per\b)", re.I)
# A coordinator right after a number ("2025 and entrants were notified", "2025
# but winners...") joins a new clause to the phrase the number ends, so the
# number is no counted subject of that clause; a quantity phrase ("50 and more
# residents can still enter") still counts its subject.
_CLAUSE_CONJUNCTION = (
    r"(?:and|or|but|nor|so|yet|then)\b(?!\s+(?:more|fewer|less|up|over|under|so)\b)"
)
# An ordinary counted clause after a consumed clock time ("10 a.m. 50 local
# residents can still enter") starts its own sentence with a finite predicate,
# unlike a hardware/product tail ("10 AM 4090 GPUs", "10 a.m. 980 Ti Giveaway").
# A coordinator inside the run ("2025 on Twitch and winners were notified")
# joins a new clause, so its predicate never makes the number a count; nor does
# a "where" clause reporting the winners ("2025 on Twitch where winners were
# notified"). A coordinator between modifiers of the counted noun ("2025
# Canadian and American residents can still enter") stays inside the subject:
# it is followed by a further word before the predicate, never by a determiner.
_COUNTED_VERB = (
    r"(?:can|could|may|might|will|shall|should|must|are|were|have|has"
    r"|remain|remains|still|qualify|enter|receive|get|win)\b"
)
# Only an open, present or modal predicate counts a coordinated subject; "2025
# US and Canadian winners were notified" reports a completed result.
_COUNTED_OPEN_VERB = (
    r"(?:can|could|may|might|will|shall|should|must|are|remain|remains|still|qualify|enter"
    r"|receive|get|win)\b"
)
_COUNTED_RUN_WORD = (
    rf"(?!{_HARDWARE_TAIL_WORD}\b|{_CLAUSE_CONJUNCTION}"
    r"|where\s+(?:(?:the|all|our)\s+)?(?:winners?|entrants?|finalists?|recipients?)\s+"
    r"(?:were|was|have\s+been|has\s+been|got)\b)"
    r"[a-z][a-z-]*\s+"
)
_COUNTED_RUN_COORDINATOR = (
    r"(?:and|or|and/or)\s+(?!(?:the|a|an|our|their|its|all|some|any|these|those|this|that|we|they"
    rf"|he|she|it|you|i)\b|{_HARDWARE_TAIL_WORD}\b)(?=[a-z][a-z-]*\s+(?!{_COUNTED_VERB})[a-z])"
)
# Coordinated counted nouns ("50 Canadians and Americans can still enter")
# may meet an entry predicate directly, but only when every conjunct is a content
# word: a preposition, determiner, venue phrase or timezone ("2025 on Twitch
# and winners can claim", "2025 EST and prizes will ship") or a result noun
# ("2025 Canadian and runners-up can claim") opens a new clause instead.
_COUNTED_FUNCTION_WORD = (
    r"(?:on|in|at|by|for|from|to|of|with|via|into|onto|over|under|during|after|before|through"
    r"|across|live|the|a|an|our|their|its|all|some|any|these|those|this|that|we|they|he|she|it"
    r"|you|i|where|when|while)\b"
)
# Result and award nouns report the draw rather than count who may enter.
_COUNTED_RESULT_NOUN = (
    r"(?:(?:prize-?)?winners?|runners?-up|recipients?|finalists?|champions?|awardees?|laureates?"
    r"|medall?ists?|victors?|nominees?|honou?rees?|placers?|prizes?|results?|awards?)\b"
)
# Adverbs and indefinite pronouns ("2025 online and fans...", "2025 everyone
# and anyone...") never head a counted noun phrase. A word ending in -ly is
# usually a manner adverb ("2025 quickly and fans..."), but the -ly nouns in
# _LY_NOUN ("friends and family", "allies and supply partners") still head a
# conjunct.
_COUNTED_NON_NOUN = (
    rf"(?:(?!{_LY_NOUN}\b)[a-z]+ly|online|offline|everywhere|anywhere|worldwide|nationwide|abroad|here|there"
    r"|every(?:one|body)|any(?:one|body)|some(?:one|body)|no(?:-?one|body)|[ecmp][sd]?t|utc|gmt)\b"
)
_COUNTED_CONJUNCT = (
    rf"(?!{_COUNTED_FUNCTION_WORD}|{_COUNTED_RESULT_NOUN}|{_COUNTED_NON_NOUN})"
    rf"{_COUNTED_RUN_WORD}"
)
# Without a modifier run to mark a counted noun phrase, coordinated names
# ("2025 Mike and Sarah can claim prizes", "2025 Names and photos will be
# posted") only count entrants before an entry or eligibility predicate.
# "Apply" is left out: "shipping and handling will apply" and "terms and
# conditions still apply" state that rules remain in force.
# An entry verb whose object is some other thing ("register their prizes",
# "sign up for the livestream", "participate in the awards ceremony",
# "register for prize delivery") is no entry; any other tail ("enter to win",
# "enter for free", "enter daily", "enter the weekly drawing", "enter on our
# website") keeps it one. A determiner phrase only names the contest or an
# entry channel when one of these nouns ends it within four words.
_ENTRY_OBJECT_NOUN = (
    r"(?:giveaways?|contests?|sweepstakes|draws?|drawings?|raffles?|competitions?|promotions?"
    r"|challenges?|rounds?|chances?|shots?|games?|lotter(?:y|ies)|events?|websites?|sites?|pages?"
    r"|apps?|comments?|names?|e-?mails?|details|info|information|forms?|links?|accounts?|profiles?"
    r"|feeds?|posts?|stor(?:y|ies)|channels?|newsletters?|stores?|entr(?:y|ies)|codes?|tickets?)"
)


def _entry_verb_guard(object_noun: str) -> str:
    """Reject an entry verb whose determiner phrase object ends in no listed
    noun within four words, or whose object is a prize used as a modifier
    ("for prize delivery"). A modifier may be a number ("the 2030 giveaway",
    "the 2nd round")."""
    return (
        r"(?!\s+(?:(?:for|in|into|to|on|up\s+for)\s+)?(?:the|their|our|your|his|her|its|my|this|that"
        r"|these|those|a|an|some|any)\s+(?!(?:[a-z0-9'\u2019-]+\s+){0,3}?"
        rf"(?:{object_noun}|{_PERIOD_NOUNS})\b)"
        r"|\s+(?:for|in)\s+prizes?\s+(?!(?:and|or|but|now|today|online|here|too|also|while"
        r"|if|unless|before|until|by|via|at|on|in)\b)[a-z])"
    )


# Entering or qualifying for a prize is entry ("enter for prizes", "qualify
# for the grand prize"); registering or signing up for one claims it
# ("register their prizes").
_ENTRY_VERB = (
    rf"(?:(?:enter|participate|qualify)\b{_entry_verb_guard(rf'(?:{_ENTRY_OBJECT_NOUN}|prizes?)')}"
    rf"|(?:join|register|sign\s+up)\b{_entry_verb_guard(_ENTRY_OBJECT_NOUN)})"
)
# Hedges before a counted span ("about", "at least", "only", "another").
_COUNT_HEDGE = (
    r"(?:about|around|approximately|approx\.?|appr\.?|ca\.?|roughly|nearly|almost|over|under|only|just|barely"
    r"|merely|another"
    r"|(?:no\s+)?(?:more|less|fewer)\s+than|up\s+to|at\s+(?:least|most)|an?\s+(?:additional|extra))"
)
# The count of a span to enter: a hedged count or range ("about 24", "two to
# three"), "another" counting one unit itself ("another hour", "another few
# days"), or a hyphenated fraction joined to its unit ("a half-hour", "a
# quarter-hour", "a quarter hour", "half-day", "another half-hour", "an extra half-hour"), which
# takes the same hedges as a count ("about a half-hour", "only a
# quarter-hour", "approx. another half-hour").
_ENTRY_SPAN_COUNT = (
    rf"(?:(?:{_COUNT_HEDGE}\s+){{0,2}}{_TIME_COUNT_RANGE}\s+|(?:{_COUNT_HEDGE}\s+)?(?:another|one\s+more)\s+"
    rf"|(?:{_COUNT_HEDGE}\s+){{0,2}}(?:(?:an?|another)\s+(?:(?:extra|additional)\s+)?)?(?:half|quarter)"
    rf"(?:{_COMPOUND_HYPHEN}|\s+)"
    r"(?=(?:hour|day|week|month|year)s?\b))"
)
# A compound duration modifies a window noun ("another 30-minute window", "a
# 24-hour window", "a 2-day period", "only one 48-hour chance"): an optional
# hedge, an article, "another" or "one", an optional "extra", then a count
# hyphenated (or spaced) to a singular unit.
_ENTRY_WINDOW_NOUN = r"(?:window|period|chance|opportunity|shot|grace\s+period)"
_ENTRY_WINDOW_UNIT = r"(?:seconds?|minutes?|mins?|hours?|hrs?|days?|weeks?|months?|years?)"
_ENTRY_WINDOW_SPAN = (
    rf"(?:{_COUNT_HEDGE}\s+)?(?:an?|another|one(?:\s+more)?|the)\s+"
    r"(?:(?:extra|additional|last|final|further|short|brief)\s+)?"
    # A counted unit or count range ("30-minute", "7 days", "24-48 hour"), a fraction compound ("a
    # quarter-hour", "a three-quarter-hour", "another half-hour", whose
    # "quarter" no count covers) or
    # a "-long" unit ("an hour-long window").
    rf"(?:(?:{_TIME_COUNT}(?:\s*(?:-{{1,2}}|[\u2013\u2014]|to|or)\s*{_TIME_COUNT})?"
    rf"|(?:three{_COMPOUND_HYPHEN})?quarter)(?:{_COMPOUND_HYPHEN}|\s+){_ENTRY_WINDOW_UNIT}"
    rf"|{_ENTRY_WINDOW_UNIT}{_COMPOUND_HYPHEN}long)"
    rf"\s+(?:(?:entry|registration|sign-?up)\s+)?{_ENTRY_WINDOW_NOUN}\b"
)
_COUNTED_ENTRY_PREDICATE = (
    r"(?:(?:still|now|also)\s+)?(?:(?:can|could|may|might|will|shall|should|must)\s+"
    rf"(?:(?:still|now|also)\s+)?)?(?:{_ENTRY_VERB}"
    r"|(?:be|are|remain)\s+(?:(?:still|now|also)\s+)?eligible\b"
    # Time, a chance or the ability to enter ("still have time to enter", "have
    # a chance to enter", "are still able to enter") is an open entry predicate.
    # The calendar reader drops "of" before matching, so "plenty time" counts too.
    # "Left" or "remaining" may follow ("have time left to enter", "have plenty
    # of time remaining to enter").
    r"|(?:have|has)\s+(?:(?:still|now|also)\s+)?(?:(?:plenty(?:\s+of)?|enough|some|the|more|little"
    r"|a\s+little|less|extra|additional)\s+)?time\s+(?:(?:left|remaining)\s+)?to\s+"
    rf"{_ENTRY_VERB}"
    # A counted span ("have 24 hours to enter", "have two days left to enter",
    # "still have only a few more days remaining to enter") is time to enter
    # too, hedged ("have about 24 hours", "have at least two days", "have only
    # about 48 hours") or ranged ("have two to three days", "have 2-3 days").
    # The fraction may follow the unit ("have an hour and a half to enter").
    rf"|(?:have|has)\s+(?:(?:still|now|also)\s+)?{_ENTRY_SPAN_COUNT}{_TIME_UNIT_MOD}{_COUNTED_TIME_UNIT}\.?{_COUNT_UNIT_TAILS}\s+(?:(?:left|remaining)\s+)?to\s+{_ENTRY_VERB}"
    rf"|(?:have|has)\s+(?:(?:still|now|also)\s+)?{_ENTRY_WINDOW_SPAN}\s+(?:(?:left|remaining)\s+)?to\s+{_ENTRY_VERB}"
    r"|(?:have|has)\s+(?:(?:still|now|also)\s+)?(?:a|the|another|one\s+more)\s+(?:(?:last|final"
    rf"|second|new|fresh)\s+)?(?:chance|opportunity|shot)\s+to\s+{_ENTRY_VERB}"
    r"|(?:are|is|remain)\s+(?:(?:still|now|also)\s+)?(?:able|allowed|permitted|welcome|invited"
    rf"|eligible)\s+to\s+{_ENTRY_VERB}"
    # An explicit entry deadline ("have until midnight to enter", "still have
    # until Friday at noon to register", "have until 11:59 p.m. ET on December
    # 31 to enter", "have until 2030-12-31 to enter", "have until 12/31/2030 to
    # enter") is an open entry predicate too; the time object is at most eight
    # words.
    r"|(?:have|has)\s+(?:(?:still|now|also)\s+)?(?:until|till|through|thru)\s+"
    r"(?:[a-z0-9:.,/'\u2019-]+\s+){1,8}?to\s+"
    rf"(?!join\b){_ENTRY_VERB})"
)
_COUNTED_CLAUSE_TAIL = re.compile(
    rf"\s*\d[\d,]*\s+(?:(?:{_COUNTED_RUN_WORD}){{1,4}}{_COUNTED_VERB}"
    # The noun right before the predicate must not report a result ("2025 US
    # and Canadian winners can still claim prizes").
    rf"|{_COUNTED_RUN_WORD}(?:(?:{_COUNTED_RUN_WORD}|{_COUNTED_RUN_COORDINATOR}){{0,2}}"
    rf"(?!{_COUNTED_RESULT_NOUN}){_COUNTED_RUN_WORD})?(?:{_COUNTED_OPEN_VERB}|{_COUNTED_ENTRY_PREDICATE})"
    rf"|(?:{_COUNTED_CONJUNCT}){{1,2}}(?:and|or|and/or)\s+(?!{_HARDWARE_TAIL_WORD}\b)"
    rf"(?:{_COUNTED_CONJUNCT}){{1,2}}{_COUNTED_ENTRY_PREDICATE})",
    re.I)
# An unpunctuated post-clock year joined to a new clause by a coordinator
# ("10 AM 2025 and entrants were notified") is the year of the date; a
# coordinator before another number or a hardware word ("2080 and 3080 GPUs",
# "2080 and RTX cards") keeps the model-number reading.
_POST_YEAR_CLAUSE = re.compile(
    rf"\s+{_CLAUSE_CONJUNCTION}\s+(?!{_HARDWARE_TAIL_WORD}\b)[a-z]", re.I)
# "Sept." and friends are date abbreviations, never sentence ends; "may" stays
# unmasked because it is the modal, not an abbreviation, in measured copy. The
# period only stops a sentence when no calendar date follows it, so "Sat.
# February 2", "Dec., 2029", "Dec. of 2029" and "every Fri. build" stay whole
# while "on Monday. Entries close" cuts.
_ABBREV_PERIOD = re.compile(
    r"\b(jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec"
    r"|mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)"
    r"\.(?=\s*(?:,\s*)?(?:of\s+)?(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sept|sep|oct|nov|dec)[a-z]*\b|\d)"
    # A lowercase word or a range hyphen after the period continues the
    # sentence ("every Fri. build", "Mon.-Fri.").
    # A comma after the period ("Fri., six o'clock") never follows a sentence end.
    r"|\s+(?-i:[a-z])|-|,)", re.I)
# The periods inside a dotted clock time ("10 a.m.", "9:30 p.m.", "six p.m.",
# "six thirty p.m.", "ten fifteen a.m.") are part of the time, never sentence
# ends; the hour or spoken-minute lookbehind keeps a bare "a.m." out (a
# minute word alone, as in "thirty p.m.", reads as a clock too). A compound
# minute ("four forty-five p.m.", "nine oh five p.m.") ends in a digit word
# already.
_CLOCK_HOUR_BEHIND = (
    r"(?:(?<=\d)|(?<=\b(?:one|two|six|ten))|(?<=\b(?:four|five|nine))|(?<=\b(?:three|seven|eight))"
    r"|(?<=\b(?:eleven|twelve))|(?<=\b(?:forty|fifty))|(?<=\b(?:twenty|thirty))"
    r"|(?<=\b(?:fifteen|sixteen))|(?<=\b(?:thirteen|fourteen|eighteen|nineteen))|(?<=\bseventeen))"
)
_CLOCK_ABBREV_PERIOD = re.compile(rf"{_CLOCK_HOUR_BEHIND}\s*[ap]\.\s?m\.?", re.I)
# Inside a closure qualifier the final period of "p.m." stays a sentence end
# before a new capitalized sentence ("until 5 p.m. Winners were notified"); a
# time zone ("p.m. ET", "p.m. Eastern", "p.m. Pacific Time"), a weekday or a
# month ("p.m. Friday", "p.m. Dec. 3"), a bracket, a comma, a lowercase word
# (a "to", "until" or "through" range included) or a dash before a second
# time ("5:30 p.m. - 6:00 p.m.", "5 p.m.\u2013six p.m.") continues it.
_CLOCK_CONTINUATION_NAME = (
    r"(?-i:(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day\b"
    r"|(?:Mon|Tues?|Wed|Thu(?:rs?)?|Fri|Sat|Sun)\b\.?"
    # A month needs its day ("p.m. December 3", "p.m. Dec. 3").
    r"|(?:January|February|March|April|May|June|July|August|September|October|November|December"
    r"|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)[.\x00]?\s*\d"
    r"|(?:Eastern|Central|Mountain|Pacific|Atlantic|Alaska|Hawaii|Greenwich|Coordinated|Universal"
    r"|Local|Standard|Daylight)\b"
    # A named day or time zone ("p.m. New Year's Eve", "p.m. Labor Day",
    # "p.m. Japan Standard Time", "p.m. Noon") or a dotted abbreviation
    # ("p.m. U.K. time").
    r"|(?:[A-Z][A-Za-z'\u2019]*\s+){0,3}(?:Day|Eve|Time|Christmas|Thanksgiving|Halloween|Easter"
    r"|Noon|Midnight|Today|Tonight|Tomorrow)\b"
    r"|[A-Z]\.[A-Z]\.)"
)
# The second time of a clock range: a clock with a meridiem or minutes ("6
# p.m.", "6:00", "six thirty pm"), an o'clock hour ("6 o'clock", "six
# o'clock"), noon, midday or midnight ("12 noon"). A bare count after a
# dash ("6 p.m. - 3 days left") starts a new clause.
_RANGE_HOUR_WORD = r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)"
_RANGE_CLOCK = (
    r"(?:(?:(?:12|twelve)\s+)?(?:noon|midday|midnight)\b"
    rf"|(?:\d{{1,2}}|{_RANGE_HOUR_WORD})\s*o['\u2019]?clock\b"
    r"|\d{1,2}(?::\d{2}\b|\s*[ap]\.?\s?m\b)"
    rf"|{_RANGE_HOUR_WORD}"
    r"(?:[-\s]+(?:oh|o['\u2019]|[a-z]+ty|ten|eleven|twelve|[a-z]+teen)(?:[-\s]+[a-z]+)?)?\s*[ap]\.?\s?m\b"
    # A spoken fraction of an hour ("half past six", "half-past 6", "a quarter
    # to 7"); "half" only ever takes "past".
    rf"|(?:half[-\s]+past|(?:a\s+)?quarter[-\s]+(?:past|after|to|till|of))\s+(?:\d{{1,2}}|{_RANGE_HOUR_WORD})\b)"
)
# The second time of a range may carry its own weekday or date ("9:00 a.m. -
# Friday 5:00 p.m.", "9 a.m. - Fri., Jan. 3 5 p.m.").
_RANGE_MONTH = (
    r"(?:january|february|march|april|may|june|july|august|september|october|november|december"
    r"|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\b[.\x00]?"
)
_RANGE_CLOCK_DAY = (
    r"(?:(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday"
    r"|mon|tues?|wed|thu(?:rs?)?|fri|sat|sun)\b[.\x00]?,?\s+)?"
    # A month-first, day-first or numeric date, optionally with its year
    # ("Jan. 3", "January 3rd, 2030", "3 December", "12/3").
    # A day-first date ends on its month, whose own boundary sits before an
    # abbreviation's period ("3 Dec. 5:00 p.m."), so no boundary follows it.
    rf"(?:(?:{_RANGE_MONTH}\s*\d{{1,2}}(?:st|nd|rd|th)?\b|\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_RANGE_MONTH}"
    r"|\d{1,2}/\d{1,2}(?:/\d{2}(?:\d{2})?)?\b)(?:,?\s+\d{4}\b)?,?\s+)?"
    r"(?:at\s+)?"
    # An approximate second clock ("5 p.m. - around 6 p.m.", "- approx. 6 p.m.").
    # A multi-word hedge may lead it ("a little after 6 p.m.", "a bit before",
    # "right around", "just around", "shortly after").
    r"(?:(?:around|about|roughly|nearly|almost|approximately|approx[.\x00]?|circa|ca[.\x00]|~"
    # Hedges stack ("just a little after", "right a bit before", "only a
    # little after", "about a little after", "a little bit after").
    rf"|{_CLOCK_HEDGE})\s*)?"
)
# Only a time-zone abbreviation continues the clock ("5 p.m. ET", "5 p.m.
# AET"): a listed zone or a three- or four-letter capital word ending in "T"
# that is no shouted word; any other capitalized word ("5 p.m. US residents",
# "5 p.m. UK entrants") starts a new sentence.
_TIME_ZONE_ABBREV = (
    r"(?-i:(?:ET|EST|EDT|CT|CST|CDT|MT|MST|MDT|PT|PST|PDT|UTC|GMT|BST|CET|CEST|IST|JST|AEST|AEDT"
    r"|AKST|AKDT|HST|AST|ADT|NST|NDT|SGT|HKT|KST|PHT|ICT|WIB|PKT|NZST|NZDT|AWST|ACST|ACDT|EET|EEST"
    r"|WET|MSK|BRT|SAST|SST"
    r"|(?!(?:ACT|NOT|BUT|OUT|GET|SET|PUT|LET|MEET|LAST|JUST|MUST|BEST|NEXT|EAST|POST|TEST|FAST|VISIT"
    r"|START|ALT)\b)[A-Z]{2,3}T)\b)"
)
_CLOSURE_CLOCK_PERIOD = re.compile(
    rf"{_CLOCK_HOUR_BEHIND}\s*[ap]\.\s?m"
    rf"(?:\.(?=\s*(?:$|[,;:()\[\]]|(?-i:[a-z])|{_TIME_ZONE_ABBREV}"
    rf"|(?:-{{1,2}}|[\u2013\u2014])\s*{_RANGE_CLOCK_DAY}{_RANGE_CLOCK}"
    rf"|{_CLOCK_CONTINUATION_NAME})))?", re.I)
# A period after a single-letter word ("U.S.") is part of the abbreviation,
# never a sentence end. A letter right after a masked period is the tail of a
# dotted abbreviation already read ("5 p.m. Adults can enter"), whose final
# period was deliberately left as a sentence end.
# A capital Roman numeral word ending the text ("WrestleMania X.", "Super Bowl
# V.") is an edition whose period ends the sentence.
_SINGLE_LETTER_PERIOD = re.compile(
    # A comma never follows a sentence end ("the U.S., and the U.K.").
    r"(?<!\x00)\b(?!(?<=\s)(?-i:[IVX])\.\s*$)([a-z])\.(?=\s*(?:[a-z]|$|,))", re.I)
# Before a new capitalized sentence only a brand-shaped word or "Bowl" marks
# the letter as an edition ("WrestleMania X. Thanks!", "Super Bowl V.
# Winners notified"); after a name it is an initial ("the Louis V. Gerstner
# Center"). A capitalized word that continues a name ("Jean-Paul V. Sartre
# Hall", "DeWitt V. Clinton Park", "Winston-Salem V. A. Medical Center")
# keeps the initial: the next sentence's first word must be followed by a
# lowercase word, punctuation or the end. A one-letter sentence starter ("A
# reminder follows", "I hope", "I'm") must be followed by a lowercase word or
# a contraction, so a second initial ("V. A. Medical Center") stays a name.
# An initialism may open the sentence instead, after an article or before a
# lowercase word ("Super Bowl X. An NFL fan won", "WrestleMania X. The WWE
# crowd cheered", "Super Bowl X. NFL fans cheered", "The U.S. crowd"); a
# dotted initialism needs no article ("Super Bowl X. U.S. fans won").
# A known event name ("Super Bowl", "WrestleMania", "SummerSlam", a "-Con"
# convention; a bare "Bowl" may be a surname, as in "the Rose Bowl V. Smith
# Pavilion") never takes a middle initial, so its edition's period ends the
# sentence before any capitalized word ("Super Bowl X. New York fans won",
# "WrestleMania X. Las Vegas hosted").
# The period becomes a plain sentence end the masks leave alone.
_EVENT_EDITION_NAME = (
    r"(?-i:Super\s+Bowl|WrestleMania|SummerSlam|StarrCade|DreamHack|[A-Z][A-Za-z]*(?:-|(?<=[a-z]))Con)"
)
_EDITION_LETTER_PERIOD = re.compile(
    rf"(?<![A-Za-z])({_EVENT_EDITION_NAME}\s+(?-i:[IVX])(?=\.\s+(?-i:[A-Z0-9]))"
    r"|(?-i:(?!Ma?c[A-Z])[A-Z][a-z]+[A-Z][A-Za-z]*|[A-Z][A-Za-z]*-[A-Z][A-Za-z-]*|Bowl)"
    r"\s+(?-i:[IVX])(?=\.\s+(?-i:[A-Z][a-z]+(?:\s+[a-z]|[!?,;:.]|\s*$)"
    r"|(?:(?:An?|The)\s+)?[A-Z]{2,}(?=\s+[a-z])|(?:An?|The)\s+[A-Z]{2,}(?![A-Za-z.])"
    r"|(?:(?:An?|The)\s+)?(?:[A-Z]\.){2,}\s+[a-z]"
    r"|[AI]\s+[a-z]|I['\u2019][a-z])))\.")
# A place-name abbreviation before a capitalized name ("St. Louis", "Mt.
# Vernon", "Ft. Worth") keeps its period inside the qualifier.
_PLACE_ABBREV_PERIOD = re.compile(r"\b((?i:st|mt|ft|pt|mtn))\.(?=\s+[A-Z])")
_SENTENCE_END = re.compile(r"[.!?]")
# A decimal point ("1.5 hours") or the period of a hedge abbreviation ("approx.
# 24 hours") sits inside its sentence, never at its end.
# The period of a unit abbreviation after a count ("24 hrs. to enter", "two
# hrs. left", "1 mo. to enter", "18 yrs., winners notified") sits inside its
# sentence too when a comma, a lowercase word or a range connector and a
# second count ("30 mins. - 1 hr.", "30 mins. - one hour", "30 mins. -- one
# hour", "30 mins. & 1 hr.", "30 mins. to an hour") follows; before a capital or at the end of the text
# it still ends the sentence.
_UNIT_ABBREV = r"(?:hrs?|mins?|secs?|wks?|mos?|mths?|qtrs?|yrs?)"
_INLINE_PERIOD = re.compile(
    r"(?<=\d)\.(?=\d)|\b(?:approx|appr|ca)\.(?=\s*(?:\d|(?-i:[a-z])))"
    # A unit modifier may sit between the count and the unit ("24 business hrs.").
    # A written fraction may stand before it ("one and a quarter hrs.").
    rf"|(?:\d\s*|\b{_CARDINAL_WORD}\s+|\bquarters?\s+){_TIME_UNIT_MOD}{_UNIT_ABBREV}\.(?=\s*,|\s+(?-i:[a-z])"
    # A possessive before a travel word ("1 hr.'s drive") continues it too.
    rf"|['\u2019]s?\s+{_TRAVEL_WORD}\b"
    # A lowercase connector ("to", "and") is a lowercase word already.
    rf"|\s*(?:-{{1,2}}|[\u2013\u2014&])\s*(?:\d|{_CARDINAL_WORD}\b)"
    # A second counted unit completes a mixed-unit span ("1 hr. 30 min.").
    rf"|\s+\d{{1,3}}\s*{_TIME_UNIT}\b)", re.I)


def _mask_inline_periods(text: str) -> str:
    """Replace periods that never end a sentence with a NUL placeholder."""
    return _INLINE_PERIOD.sub(lambda match: match[0].replace(".", "\x00"), text)

# Feed and search evidence use English month names regardless of the process locale.
_MONTHS = {month: number for number, month in enumerate((
    "january", "february", "march", "april", "may", "june", "july", "august",
    "september", "october", "november", "december"), start=1)}
for _abbrev, _number in (("jan", 1), ("feb", 2), ("mar", 3), ("apr", 4), ("jun", 6),
                         ("jul", 7), ("aug", 8), ("sep", 9), ("oct", 10), ("nov", 11), ("dec", 12)):
    _MONTHS[_abbrev] = _number
_MONTHS["sept"] = 9
_MIN_YEAR, _MAX_YEAR = 1970, 2099


def _is_locative_in(text: str) -> bool:
    """True when text begins with a locative 'in <place/jurisdiction>' qualifier
    rather than a temporal or discourse idiom ('in the meantime', 'in late
    February', 'in advance of the drawing')."""
    return bool(_LOCATIVE_IN_PROPER.match(text) or _LOCATIVE_IN_NOUN.match(text))


def _is_intra_quote_plural_possessive(lead: str, index: int, prev: str, nxt: str) -> bool:
    """True when an apostrophe after 's' + whitespace inside an opened single
    quote introduces a possessed noun rather than closing the quote before
    punctuation or a preposition/conjunction."""
    if prev.lower() != "s" or not nxt.isspace():
        return False
    j = index + 1
    while j < len(lead) and lead[j].isspace():
        j += 1
    if j >= len(lead) or not lead[j].isalpha():
        return False
    word = re.match(r"[a-z]+(?:['\u2019][a-z]+)?", lead[j:j + 32], re.I)  # "aren't", "won’t"
    return not (word and _POSSESSIVE_NON_HEAD.match(word[0]))


def _has_unclosed_single_quote(lead: str) -> bool:
    """True when a single quote opened earlier on the line remains unclosed."""
    opened = False
    for i, ch in enumerate(lead):
        if ch not in {"'", "\u2018", "\u2019"}:
            continue
        prev = lead[i - 1] if i > 0 else ""
        nxt = lead[i + 1] if i + 1 < len(lead) else ""
        if prev.isalnum() and nxt.isalnum():
            continue  # intra-word apostrophe ("don't", "Sponsor's")
        if ch == "\u2018":
            opened = True
        elif ch == "\u2019":
            if opened and not _is_intra_quote_plural_possessive(lead, i, prev, nxt):
                opened = False
        else:
            if not opened and (not prev or prev in " \t([:-\u2013\u2014\"\u201c"):
                opened = True
            elif opened and prev and not prev.isspace():
                if not _is_intra_quote_plural_possessive(lead, i, prev, nxt):
                    opened = False
    return opened


def _is_subordinate_past(words: list[str], index: int) -> bool:
    """True when a word inside an embedded time clause is its simple-past verb
    ("registration ran", "registration opened") rather than an attributive or
    descriptive participle ("while in restricted areas", "while enrolled")."""
    word = words[index]
    if words[index - 1] in _ATTRIBUTIVE_BEFORE or word in _DESCRIPTIVE_PARTICIPLE:
        return False
    return word in _IRREGULAR_PAST or (len(word) > 4 and word.endswith("ed") and not word.endswith("eed"))


def _verb_group_end(words: list[str], index: int) -> int | None:
    """Index just past the subordinate verb group starting at ``index`` (a
    finite verb with its auxiliaries and participle, a modal with its bare
    verb, or a simple past), or None when ``index`` holds no such verb."""
    word = words[index]
    if word in _SUBORDINATE_MODAL:
        end = index + 1
        while end < len(words) and (words[end] in _ATTACHED_AUX or words[end] in {"yet", "never"}):
            end += 1
        return min(end + 1, len(words))  # the modal's bare verb
    if word in _SUBORDINATE_FINITE:
        end = index + 1
        while end < len(words) and (words[end] in _ATTACHED_AUX or words[end] in {"yet", "never"}
                                    or (len(words[end]) > 3 and words[end].endswith("ly"))):
            end += 1
        if end < len(words) and (words[end].endswith(("ed", "ing", "en"))
                                 or words[end] in _IRREGULAR_PAST):
            end += 1  # the subordinate verb's own participle
        return end
    if _is_subordinate_past(words, index):
        return index + 1  # a simple past takes no participle of its own
    return None


# A verbless clause head ("while eligible", "when still eligible", "while
# abroad", "once no longer underage") is a predicate adjective or adverb with
# its degree words; it ends before a finite verb, which is the main
# predicate, never the clause's own ("who entered while still eligible were
# notified"). Before a noun it is attributive ("when eligible players
# registered").
_VERBLESS_CLAUSE_HEAD = frozenset((
    "eligible", "ineligible", "abroad", "overseas", "away", "possible", "available", "underage", "present",
    "home", "online", "able", "allowed", "permitted", "invited", "applicable", "required", "needed"))
_VERBLESS_CLAUSE_DEGREE = frozenset((
    "still", "not", "yet", "already", "no", "longer", "fully", "legally", "otherwise", "then", "once", "again"))
_VERBLESS_DEGREE_WORDS = 3
_PARTICIPANT_HEAD = frozenset(form for noun in (
    "user", "member", "entrant", "applicant", "customer", "participant", "player", "guest", "student",
    "employee", "reader", "subscriber", "fan", "visitor", "account", "team",
    "resident", "citizen", "person", "winner", "finalist", "attendee", "shopper", "buyer", "viewer",
    "follower", "household", "minor", "adult", "parent", "guardian",
) for form in (noun, noun + "s")) | frozenset(("people", "child", "children", "family", "families"))


def _adjective_clause_end(words: list[str], start: int) -> int | None:
    """End of a clause beginning with a status adjective or adverb.
    Skip a participant subject and its predicate together when present."""
    index = start
    while index < min(len(words), start + _VERBLESS_DEGREE_WORDS) and words[index] in _VERBLESS_CLAUSE_DEGREE:
        index += 1
    if index >= len(words) or words[index] not in _VERBLESS_CLAUSE_HEAD:
        return None
    end = index + 1
    # "while eligible registered users/residents/Canadian users were waiting"
    # or "... could wait" has its own participant subject + finite predicate
    # after an attributive -ed modifier; never enter this branch on a claim
    # verb ("received their shipped prizes").
    if (end + 2 < len(words) and words[end].endswith("ed")
            and words[end] not in _PAST_CLAIM_VERB
            and words[end + 1] not in _PRIZE_OBJECT_LEAD):
        for head_idx in (end + 1, end + 2):
            if head_idx + 1 >= len(words):
                break
            if head_idx == end + 2 and (
                    words[end + 1] in _ATTACHED_COORDINATOR or words[end + 1] in _ATTACHED_RELATIVE
                    or words[end + 1] in _ATTACHED_AUX or words[end + 1] in _SUBORDINATE_MODAL):
                break
            if words[head_idx] in _PARTICIPANT_HEAD:
                verb_idx = head_idx + 1
                if (words[verb_idx] in _SUBORDINATE_FINITE or words[verb_idx] in _SUBORDINATE_MODAL
                        or _is_past_form(words[verb_idx])):
                    return _verb_group_end(words, verb_idx)
                break
    # A short prepositional complement on a verbless head ("while still
    # eligible for the draw were notified") stays inside the embedded clause;
    # stop only at a finite auxiliary, modal, or claim verb (never at an
    # attributive/post-nominal participle like "shipped" or "featured").
    if end < len(words) and words[end] in _CLAUSE_TAIL_PREPOSITION:
        for comp_end in range(end + 2, min(len(words), end + 7)):
            if words[comp_end - 1] in _ATTACHED_COORDINATOR or words[comp_end - 1] in _ATTACHED_RELATIVE:
                break
            if (words[comp_end] in _ATTACHED_AUX or words[comp_end] in _SUBORDINATE_MODAL
                    or (words[comp_end] in _PAST_CLAIM_VERB and _prize_object_follows(words, comp_end + 1))
                    or (words[comp_end] == "got" and comp_end + 1 < len(words)
                        and words[comp_end + 1] in (_OUTCOME_STATUS_PARTICIPLE | _NOTICE_PARTICIPLE))):
                return comp_end
    if end < len(words) and not (words[end] in _ATTACHED_AUX or words[end] in _SUBORDINATE_MODAL
                                 or _is_past_form(words[end])):
        return None
    return end


def _subordinate_clause_end(words: list[str], start: int) -> int | None:
    """Index just past an embedded time clause's subject, finite verb and that
    verb's own participle ("registration was open", "their parents are stationed
    abroad" stops after "stationed", "registration ran" stops after "ran", "a
    guardian can consent" stops after "consent"), or None when the clause has no
    finite verb of its own within a short subject ("attending school", "their
    parents work")."""
    if start >= len(words):
        return None
    if (head := _adjective_clause_end(words, start)) is not None:
        return head  # "while still eligible" ends before "were notified"
    if words[start].endswith("ing"):
        # A gerund subject ("until voting started", "until voting was open")
        # needs a singular or past verb right after it; "while attending
        # school" and "while attending were notified" have none.
        following = start + 1
        if following < len(words) and (words[following] in _GERUND_SUBJECT_FINITE
                                       or _is_subordinate_past(words, following)):
            return _verb_group_end(words, following)
        return None
    limit = start + 1 + _SUBORDINATE_SUBJECT_WORDS
    if _SUBJECT_COORDINATOR.intersection(words[start + 1:limit]):
        limit += 2  # a coordinated subject ("a parent or legal guardian has consented")
    for index in range(start + 1, min(len(words), limit)):
        end = _verb_group_end(words, index)
        if end is not None:
            return end
    return None


def _until_simple_time_end(words: list[str], start: int) -> int | None:
    """Index just past a bare date or time ("Friday", "March 3", "next
    week", "early Friday", "late December", "early morning"), or None when
    none starts at ``start``."""
    if start >= len(words):
        return None
    if words[start] in _UNTIL_PHASE and start + 1 < len(words):
        # A phase word ("early Friday", "late next week", "mid-December",
        # "early morning") opens the same time object; a bare unit after it
        # must end the object like a definite one ("until early morning
        # shoppers left" keeps the embedded clause).
        if words[start + 1] in _UNTIL_UNIT:
            end = start + 2
            return end if end >= len(words) or _until_object_may_end(words, end) else None
        return _until_relative_time_end(words, start + 1)
    return _until_relative_time_end(words, start)


def _until_relative_time_end(words: list[str], start: int) -> int | None:
    """``_until_simple_time_end`` after any phase word."""
    if start >= len(words):
        return None
    definite = (words[start] == "the" and start + 2 < len(words)
                and words[start + 1] in _UNTIL_DATE_MODIFIER and words[start + 1] not in {"this", "that"})
    if definite:
        start += 1  # "the following Friday"
    if words[start] in _UNTIL_DATE_MODIFIER and start + 1 < len(words):
        if words[start + 1] in _UNTIL_UNIT:
            end = start + 2  # "next week", "this weekend", "the following week"
        elif words[start + 1][0].isdigit():
            return None
        else:
            end = _until_bare_date_end(words, start + 1)  # "last Friday", "this Christmas"
        if definite and end is not None and end < len(words) and not _until_object_may_end(words, end):
            return None  # "until the last Friday rush ended": a modifier of a clause subject
        return end
    return _until_bare_date_end(words, start)


def _is_clock_number(word: str, words: frozenset[str], limit: int) -> bool:
    """True when ``word`` is a number word in ``words`` or a numeral from 1 to ``limit``."""
    return word in words or (word.isdigit() and 1 <= int(word) <= limit)


def _clock_meridiem_end(words: list[str], start: int) -> int | None:
    """Index just past "am"/"pm" or a dotted "a.m."/"p.m." (tokenized as two
    words) at ``start``, or None."""
    word = words[start] if start < len(words) else ""
    if word in _CLOCK_MERIDIEM:
        return start + 1
    if word in ("a", "p") and start + 1 < len(words) and words[start + 1] == "m":
        return start + 2
    return None


def _spoken_minutes_end(words: list[str], start: int) -> int | None:
    """Index just past spoken minutes after an hour ("thirty", "forty-five",
    "fifteen", "oh five"), tokenized as words, or None."""
    word = words[start] if start < len(words) else ""
    if word in _CLOCK_TEEN_WORD:
        return start + 1
    if word in _CLOCK_TENS_WORD:
        return start + 1 + (start + 1 < len(words) and words[start + 1] in _CLOCK_DIGIT_WORD)
    if word in ("oh", "o") and start + 1 < len(words) and words[start + 1] in _CLOCK_DIGIT_WORD:
        return start + 2
    return None


def _until_word_clock_end(words: list[str], start: int) -> int | None:
    """Index just past a clock time written in words ("half past five", "a
    quarter to six", "twenty-five past 5", "five o'clock"), or None."""
    index = start + (start + 1 < len(words) and words[start] == "a" and words[start + 1] == "quarter")
    if index >= len(words):
        return None
    if index + 1 < len(words) and _is_clock_number(words[index], _CLOCK_HOUR_WORD, 12):
        if words[index + 1] in _CLOCK_OCLOCK:
            return index + 2  # "five o'clock", "5 o'clock"
        if (meridiem := _clock_meridiem_end(words, index + 1)) is not None:
            return meridiem  # "six pm", "ten a.m."
        if (words[index] in _CLOCK_HOUR_WORD
                and (minutes := _spoken_minutes_end(words, index + 1)) is not None
                and (meridiem := _clock_meridiem_end(words, minutes)) is not None):
            return meridiem  # "six thirty pm", "ten fifteen a.m.", "four forty-five pm"
    if not _is_clock_number(words[index], _CLOCK_MINUTE_WORD, 59):
        return None
    index += 1
    if words[index - 1] == "twenty" and index < len(words) and words[index] in _CLOCK_HOUR_WORD:
        index += 1  # "twenty-five", tokenized as two words
    if index < len(words) and words[index] in _CLOCK_MINUTE_UNIT:
        index += 1  # "ten minutes past five"
    if not (index + 1 < len(words) and words[index] in _CLOCK_RELATION
            and _is_clock_number(words[index + 1], _CLOCK_HOUR_WORD, 12)):
        return None
    end = index + 2
    if end < len(words) and words[end] in _CLOCK_OCLOCK:
        return end + 1
    if end < len(words) and not (words[end] in _UNTIL_CLOCK_FOLLOW or _until_object_may_end(words, end)):
        return None  # "until ten to twelve people had entered": a count range, not a clock time
    return end


def _until_bare_date_end(words: list[str], start: int) -> int | None:
    """Index just past a date or time with no relative modifier ("Friday",
    "March 3", "Christmas Eve 2030", "half past five"), or None."""
    if start >= len(words):
        return None
    word = words[start]
    end = named = _until_named_date_end(words, start)
    if end is None:
        end = _until_word_clock_end(words, start)
    if end is None:
        if word not in _UNTIL_TIME_WORD and not word[0].isdigit():
            return None
        end = start + 1
    base = end
    while end < len(words) and end - base < 2 and (words[end][0].isdigit()
                                                   or words[end] in _UNTIL_TIME_WORD
                                                   or words[end] in _UNTIL_UNIT):
        end += 1  # "March 3", "Friday 5pm", "3 March 2026", "Christmas 2030", "Friday night"
    if named is not None and end < len(words) and not _until_object_may_end(words, end):
        return None  # "until Christmas shopping ended": the holiday modifies a clause subject
    return end


def _until_object_may_end(words: list[str], end: int) -> bool:
    """True when the word after a time noun can follow a whole time object: a
    function word, a status verb or a verb group ("until Christmas received
    prizes", "until the deadline passed"); False for a bare noun ("until
    Christmas shopping ended", "until the minute hand moved") that shows the
    time noun modified an embedded clause's subject instead."""
    return (words[end] in _UNTIL_OBJECT_FOLLOW or bool(_COUNTED_STATUS.fullmatch(words[end]))
            or _verb_group_end(words, end) is not None or words[end] in _UNTIL_SUBJECT_AGREEMENT)


def _until_named_date_end(words: list[str], start: int) -> int | None:
    """Index just past a holiday or business-day boundary ("Christmas", "New
    Year's Eve", "Memorial Day", "close of business", "COB"), or None."""
    if start >= len(words):
        return None
    for phrase in _UNTIL_NAMED_DATE_BY_FIRST.get(words[start].replace("\u2019", "'"), ()):
        stop = start + len(phrase)
        if stop <= len(words) and tuple(
                word.replace("\u2019", "'") for word in words[start:stop]) == phrase:
            return stop
    return None


_UNTIL_AT_CLOCK = re.compile(r"\d{1,2}(?::\d{2})?(?:[ap]m)?|noon|midnight", re.I)
# A clock token that is never a count ("5:30", "17:30", "6pm", "noon").
_UNTIL_EXPLICIT_CLOCK = re.compile(r"\d{1,2}(?::\d{2}|[ap]m)|\d{1,2}:\d{2}[ap]m|noon|midnight", re.I)


def _until_lead_end(words: list[str], start: int) -> int:
    """Index just past an approximate or prepositional lead-in to the time
    object ("just before", "shortly after", "around", "close to", the "early
    on" of "early on Friday", the "late in" of "late in December", the "late
    at" of "late at night"), or ``start`` when none opens there. A spoken
    clock ("ten minutes past five") is the time object itself, never a
    measured offset lead. A preposition "at" may open an approximate lead
    ("at approximately 6 p.m.", "at around noon", "at just after five") or
    lead straight to a clock ("at 6:00 p.m.", "at noon")."""
    if _until_word_clock_end(words, start) is not None:
        return start
    # A disjunctive preposition ("at or around 6 p.m.", "on or before May 3",
    # "at or after noon", "at or just before 6 p.m.") is one lead to the time
    # object.
    if start + 2 < len(words) and words[start] in _UNTIL_DISJUNCT_PREPOSITION and words[start + 1] == "or":
        relation = start + 2 + (words[start + 2] in _UNTIL_LEAD_ADVERB)
        if relation < len(words) and words[relation] in _UNTIL_DISJUNCT_RELATION:
            return relation + 1
    if start + 1 < len(words) and words[start] == "at":
        lead = _until_lead_end(words, start + 1)
        if lead > start + 1:
            return lead
        if _UNTIL_AT_CLOCK.fullmatch(words[start + 1]) or _until_word_clock_end(words, start + 1) is not None:
            return start + 1
    if start + 1 < len(words):
        pair = (words[start], words[start + 1])
        if ((pair[0] in _UNTIL_PHASE and pair[1] in {"on", "in", "at"})
                or (pair[0] in _UNTIL_LEAD_ADVERB and pair[1] in {"before", "after"})
                or pair == ("close", "to")):
            return start + 2
    hedge = _clock_hedge_end(words, start)
    if hedge > start:
        return hedge
    if start < len(words) and words[start] in _UNTIL_APPROX_LEAD:
        return start + 1
    return start


def _clock_hedge_end(words: list[str], start: int) -> int:
    """Index just past a stacked hedge before a clock ("just a little after",
    "right a bit before", "a little bit after", "only after"), read from the
    same lists as the second clock of a range, or ``start`` when none opens
    there. An adverb or a degree must lead the relation word."""
    index = start
    if index < len(words) and words[index] in _CLOCK_HEDGE_ADVERB:
        index += 1
    for degree in _CLOCK_HEDGE_DEGREE:
        if tuple(words[index:index + len(degree)]) == degree:
            index += len(degree)
            break
    else:
        index = _clock_offset_end(words, index)
    if index > start and index < len(words) and words[index] in _CLOCK_HEDGE_RELATION:
        return index + 1
    return start


def _clock_offset_end(words: list[str], start: int) -> int:
    """Index just past a measured offset before a clock relation ("a few
    minutes", "half an hour", "fifteen minutes", "forty five mins", "10
    minutes"), read from the same lists as ``_CLOCK_OFFSET``, or ``start``."""
    counts = [start + len(count) for count in _CLOCK_OFFSET_COUNT
              if tuple(words[start:start + len(count)]) == count]
    if start < len(words):
        word = words[start]
        if word.isdigit() and len(word) <= 3:
            counts.append(start + 1)
        elif word in _CLOCK_TENS_WORD and start + 1 < len(words) and words[start + 1] in _CLOCK_DIGIT_WORD:
            counts.append(start + 2)
        if word in _CLOCK_OFFSET_NUMBER_WORD:
            counts.append(start + 1)
    end = None
    # A count may carry its fraction before the unit ("two and a half hours").
    counts += [count + len(_CLOCK_OFFSET_FRACTION) for count in counts
               if tuple(words[count:count + len(_CLOCK_OFFSET_FRACTION)]) == _CLOCK_OFFSET_FRACTION]
    for count in sorted(counts, reverse=True):
        if count < len(words) and words[count] in _CLOCK_OFFSET_UNIT:
            end = count + 1
            break
    if end is None:
        if start < len(words) and words[start] in _CLOCK_OFFSET_BARE_UNIT:
            end = start + 1
        else:
            return start
    for tail in _CLOCK_OFFSET_TAIL:
        if tuple(words[end:end + len(tail)]) == tail:
            return end + len(tail)
    return end


def _until_clock_endpoint(words: list[str], start: int) -> bool:
    """True when a clock time opens at ``start`` ("5:30", "6 p.m.", "noon",
    "half past five"): a short numeral or clock word followed by a clock or
    date word, a function word or the end, never a counted noun ("10 and 20
    people")."""
    if start >= len(words):
        return False
    if _until_word_clock_end(words, start) is not None or _UNTIL_EXPLICIT_CLOCK.fullmatch(words[start]):
        return True  # "half past five", "5:30", "6pm", "noon"
    return (bool(_UNTIL_AT_CLOCK.fullmatch(words[start])) or words[start] in _CLOCK_HOUR_WORD) and (
        start + 1 >= len(words) or words[start + 1] in _UNTIL_CLOCK_FOLLOW)


def _until_object_end(words: list[str], start: int) -> int | None:
    """Index just past a time or date object of "until" ("until Friday",
    "until March 3", "until next week", "until the deadline", "until our
    deadline", "until the end of Friday", "until the deadline passed", "until
    just before noon", "until early on Friday"), or None when none starts at
    ``start``. A lead-in must lead to a time object of its own. A clock range
    ("until between 5:30 and 6:00 p.m.") ends past its second clock."""
    if start < len(words) and words[start] == "between" and _until_clock_endpoint(words, start + 1):
        first = _until_object_end(words, start + 1)
        if first is None and words[start + 1] in _CLOCK_HOUR_WORD:
            first = start + 2  # "between five and six"
        if first is not None:
            first = _clock_meridiem_end(words, first) or first  # "between 5:30 p.m. and 6:00 p.m."
        if first is None or first + 1 >= len(words) or words[first] not in {"and", "&"}:
            return None
        if _until_clock_endpoint(words, first + 1):
            return _until_object_end(words, first + 1)
        # After an explicit first clock ("5:30", "5 p.m.", "noon") a bare
        # second hour abbreviates the clock ("between 5:30 and 6 received
        # emails") unless a noun follows it ("and 6 people").
        second, end = first + 1, first + 2
        if end < len(words) and words[end] == "sharp":
            end += 1
        if (_is_clock_number(words[second], _CLOCK_HOUR_WORD, 23)
                and (_until_word_clock_end(words, start + 1) is not None
                     or any(_UNTIL_EXPLICIT_CLOCK.fullmatch(word) or _clock_meridiem_end(words, index) is not None
                            for index, word in enumerate(words[start + 1:first], start + 1)))
                and (end >= len(words) or _until_object_may_end(words, end))):
            return _until_own_verb_end(words, end)
        return None
    lead = _until_lead_end(words, start)
    if lead > start and lead < len(words) and words[lead].isdigit() and not (
            lead + 1 >= len(words) or words[lead + 1] in _UNTIL_CLOCK_FOLLOW
            or _until_word_clock_end(words, lead) is not None):
        return None  # "until about 100 people had entered": a counted clause, not a time
    if (lead > start and lead < len(words) and words[lead] in _UNTIL_UNIT
            and _until_word_clock_end(words, lead) is None):  # not "around quarter past six"
        # A bare day part after a lead-in ("late at night", "around
        # midday") is the whole time noun; like a definite one it must end
        # the object ("until late at night shifts ended" keeps the clause).
        end = lead + 1
        if end < len(words) and not _until_object_may_end(words, end):
            return None
        return _until_own_verb_end(words, end)
    index = start = lead
    while True:
        end = _until_simple_time_end(words, index)
        definite = False
        if end is None and index < len(words) and words[index] in _UNTIL_DEFINITE_DETERMINER:
            head = _until_definite_head(words, index + 1)
            if head is not None:
                end, definite = head + 1, True
        if end is None:
            if index == start:
                return None
            # An "of" object that names an event ("the end of voting", "the
            # close of the contest") is one noun with an optional determiner.
            if index < len(words) and words[index] in _UNTIL_OF_DETERMINER:
                index += 1
            end = min(index + 1, len(words))
            break
        if not (definite and end + 1 < len(words) and words[end] == "of"):
            break
        index = end + 1  # "the end of Friday", "the end of the week"
    if definite and end < len(words) and not _until_object_may_end(words, end):
        return None  # "until the minute hand moved": an embedded clause, not a time object
    return _until_own_verb_end(words, end)


def _until_definite_head(words: list[str], start: int) -> int | None:
    """Index of the definite time noun after "the" ("the deadline", "the last
    minute", "the official entry deadline", "the extended entry cutoff"), past
    at most three modifiers, or None. A function word, an auxiliary or a word
    that opens a verb group ("the store closed that day") ends the search,
    so an embedded clause is never read as a modifier run."""
    for head in range(start, min(len(words), start + _UNTIL_DEFINITE_MODIFIERS + 1)):
        word = words[head]
        if word in _UNTIL_DEFINITE_NOUN:
            return head
        if (word in _UNTIL_OBJECT_FOLLOW or word in _UNTIL_OBJECT_OPENER or word in _ATTACHED_AUX
                or word in _UNTIL_SUBJECT_AGREEMENT or word in _SUBORDINATE_MODAL
                or word in _IRREGULAR_PAST):
            return None
    return None


def _until_own_verb_end(words: list[str], end: int) -> int:
    """Index just past the verb group a time object takes itself ("passed",
    "has passed", "got closer", "drew to a close", "took place"), or ``end``
    when the next word starts the counted group's main predicate ("got
    confirmation emails", "reached the finals", "were notified")."""
    if end >= len(words):
        return end
    word = words[end]
    following = words[end + 1] if end + 1 < len(words) else ""
    if word in _UNTIL_SINGULAR_AUX:
        return _verb_group_end(words, end) or end + 1  # "has passed", "was extended"
    if word in _UNTIL_SHARED_AUX:
        index = end + 1
        while index < len(words) and words[index] in _UNTIL_AUX_ADVERB:
            index += 1
        participles = _UNTIL_ELAPSE_PARTICIPLE
        if index < len(words) and words[index] == "been":
            index, participles = index + 1, _UNTIL_SCHEDULE_PARTICIPLE
        if index < len(words) and words[index] in participles:
            return index + 1  # "had passed", "did pass", "had been extended"
        return end  # "had received prizes": the counted group's own predicate
    if word in _UNTIL_MOTION_VERB:
        if following in _UNTIL_NEARNESS:
            return end + 2  # "got closer", "drew near", "rolled around"
        if (following == "to" and end + 3 < len(words) and words[end + 2] in {"a", "an", "its"}
                and words[end + 3] in {"close", "end"}):
            return end + 4  # "drew to a close", "came to an end"
    if (word, following) in {("took", "place"), ("kicked", "off")}:
        return end + 2
    if word in _UNTIL_ASPECT_VERB and following in _UNTIL_ELAPSE_GERUND:
        return end + 2  # "started approaching", "kept looming"
    if (word in _UNTIL_ELAPSE_VERB and following not in _UNTIL_OBJECT_OPENER
            and not following.endswith("ing")):
        return end + 1  # "passed", "neared", not "closed their accounts" or "started receiving"
    if (len(word) > 4 and word.endswith("ed") and not word.endswith("eed")
            and not _COUNTED_STATUS.fullmatch(word)):
        # Any other intransitive past verb that ends the clause ("the draw
        # happened", "Friday dawned", "the season wrapped up") is the time
        # noun's own; one with an object ("reached the finals") is not.
        if following in _UNTIL_PARTICLE:
            return end + 2
        if (not following or following in _UNTIL_OBJECT_FOLLOW or following in _UNTIL_TIME_WORD
                or following in _UNTIL_RELATIVE or following == "ago"):
            return end + 1  # "the draw happened", "happened yesterday", "occurred last week"
    return end


# Predicate adjectives that open a verbless condition ("if eligible", "while
# abroad"), never the subject of a clause of its own.
_CONDITION_ADJECTIVE = frozenset((
    "eligible", "ineligible", "abroad", "away", "present", "absent", "active", "inactive", "online",
    "offline", "available", "unavailable", "resident", "underage", "minors", "possible", "applicable",
    "necessary", "required", "able", "unable"))


def _condition_has_main_predicate(remainder: str, origin: bool = False) -> bool:
    """True when a main predicate follows a condition that opens the attached
    group description ("Over 50 unless disqualified received prizes", "under
    18 while attending school were notified"); False when the text only states
    the condition ("unless accompanied by a parent", "unless their parents
    consented", "while attending school")."""
    spans = list(_ATTACHED_WORD.finditer(remainder))
    words = [span[0].lower() for span in spans]
    condition, words = (words[0] if words else ""), words[1:]  # past the condition word
    if not words:
        return False
    first, skipped = words[0], 0
    if condition == "until" and (end := _until_object_end(words, 0)) is not None:
        skipped = end  # "Over 50 until Friday received prizes"
    elif (first.endswith(("ing", "ed")) or first in _DESCRIPTIVE_PARTICIPLE
            or first in _IRREGULAR_PAST or first in _CONDITION_ADJECTIVE):
        skipped = 1  # the condition's own gerund, participle or adjective
    elif (end := _subordinate_clause_end(words, 0)) is not None:
        skipped = end  # the condition's own subject and finite verb
    # The rest keeps its punctuation, which ends a clause for the schedule
    # reader ("unless disqualified, winners are notified, next round opens
    # Friday").
    rest = remainder[spans[1 + skipped].start():] if 1 + skipped < len(spans) else ""
    return _attached_group_has_main_predicate(rest, False)


_INFINITIVE_AUX = frozenset(("be", "been", "being", "have", "having"))


def _is_infinitive_adverb(word: str) -> bool:
    return (word in {"not", "never"} or word in _PRE_VERB_ADVERB_WORDS
            or bool(_MANNER_ADVERB_WORD.fullmatch(word)))


def _infinitive_end(words: list[str], start: int) -> int:
    """Index just past the verb group after "to" ("to have", "to first
    have", "to not be selected", "to have been notified", "to have already
    been notified", "to be formally approved"): its adverbs, its auxiliaries
    with any adverbs between them, and the one verb they lead to. "To" before
    a noun ("moved to Canada") skips that noun, which is never a main
    predicate either."""
    end = start
    while end < len(words) and _is_infinitive_adverb(words[end]):
        end += 1
    if end >= len(words) or words[end] not in _INFINITIVE_AUX:
        return min(end + 1, len(words))
    while end < len(words) and (words[end] in _INFINITIVE_AUX or _is_infinitive_adverb(words[end])
                                or (words[end] in {"and", "or"} and end + 1 < len(words)
                                    and _is_infinitive_adverb(words[end - 1])
                                    and _is_infinitive_adverb(words[end + 1]))):
        end += 1  # "to be formally and expressly approved"
    # A participle after the auxiliaries belongs to the infinitive ("to be
    # selected"); any other word is the object ("to have parental consent").
    if end < len(words) and (words[end].endswith(("ed", "en")) or words[end] in _IRREGULAR_PAST
                             or _COUNTED_STATUS.fullmatch(words[end])):
        end += 1
    return end


_SPACED_AMPERSAND = re.compile(r"(?<=\s)&(?=\s)")
# A dollar amount is a cash prize, as the search reader admits it ("receive
# $500"); the tokenizer would otherwise drop the sign and leave a bare count.
_MONEY_AMOUNT = re.compile(r"\$\s*\d[\d,]*(?:\.\d\d)?")
# A present-tense claim or receipt verb before a prize object ("who entered in
# late May claim prizes", "who entered receive their prizes today") is the
# group's finite predicate; it never states who may enter. The first word
# after the group is left out unless a past relative verb stands before it
# ("who entered claim prizes"), since it may be the relative clause's own verb.
_PRESENT_CLAIM_VERB = frozenset(("claim", "receive", "win", "collect", "redeem", "accept", "get"))
_PAST_CLAIM_VERB = frozenset(("claimed", "received", "won", "collected", "redeemed", "accepted", "got"))
_PRIZE_OBJECT_LEAD = frozenset((
    "their", "the", "a", "an", "his", "her", "its", "our", "your", "all", "these", "those", "some"))
# Any prize, reward or delivery object a claim verb may take ("receive a
# voucher", "collect their gift cards", "receive confirmation emails"),
# including every prize the discovery readers admit ("receive a laptop",
# "collect their GeForce RTX cards", "receive cash").
_PRIZE_OBJECT_NOUN = frozenset(form for noun in (
    "prize", "award", "reward", "voucher", "coupon", "code", "key", "credit", "bundle", "item",
    "ticket", "gpu", "card", "console", "pc", "confirmation", "email",
    "laptop", "computer", "monitor", "keyboard", "tablet", "phone", "camera", "workstation", "desktop",
    "notebook", "headset", "earbud", "headphone", "bicycle", "bike", "car", "trip", "vacation", "television",
    "tv", "geforce", "rtx", "gtx", "dgx", "jetson")
    for form in (noun, noun + "s")) | frozenset((
        "pass", "passes", "trophy", "trophies", "winnings", "merch", "merchandise", "swag", "cash",
        "founders"))
_PRIZE_OBJECT_REACH = 3


# Frequency adverbs that may stand between a coordinator and its verb ("and
# never win prizes", "but seldom claim them").
_FREQUENCY_ADVERB = frozenset((
    "never", "always", "seldom", "often", "sometimes", "usually", "not", "rarely", "typically", "generally"))


def _opens_phrasal_handover(words: list[str], start: int) -> bool:
    """True when a phrasal hand-over verb opens at ``start`` ("filled out",
    "turned in", "signed off on")."""
    return any(tuple(words[start:start + size]) in _CONSENT_PHRASAL_WORDS
               for size in range(2, _CONSENT_PHRASAL_MAX_WORDS + 1))


def _claim_verb_opens_predicate(words: list[str], index: int) -> bool:
    """True when no coordinator before the claim verb at ``index``, past any
    adverbs, makes it a second verb of the relative clause ("who entered and
    never win prizes", "who registered but seldom claim them"). The caller
    rules out an earlier relative pronoun still awaiting its verb ("who in
    past years claim prizes")."""
    before = index - 1
    while before >= 0 and (words[before] in _FREQUENCY_ADVERB or words[before] in _PRE_VERB_ADVERB_WORDS
                           or _MANNER_ADVERB_WORD.fullmatch(words[before])):
        before -= 1
    return before < 0 or words[before] not in _ATTACHED_COORDINATOR


_ATTACHED_RELATIVE = frozenset(("who", "whose", "that", "which"))
_ATTACHED_COORDINATOR = frozenset(("and", "or", "nor", "but"))


# A preposition that opens a verb's own complement ("agreed in writing",
# "consented to the terms", "agreed by email").
_VERB_COMPLEMENT_PREPOSITION = frozenset(("in", "to", "by", "via", "on", "at", "for", "under", "upon", "with"))
# A bare complement ("agreed online", "agreed verbally today") is short, and
# a prepositional one ends within a few words ("in writing at the store on
# Main Street"); the bound also keeps the attached-group scan linear.
_BARE_COMPLEMENT_WORDS = 2
_PREPOSITIONAL_COMPLEMENT_WORDS = 8


_RELATIVE_PAST_PARTICIPLE = frozenset((
    "given", "written", "taken", "drawn", "shown", "chosen", "proven"))
_COORDINATED_ENTRY_OR_CONSENT_VERB = frozenset((
    "consented", "agreed", "approved", "authorized", "authorised", "confirmed", "permitted",
    "signed", "submitted", "returned", "completed", "verified", "acknowledged", "executed",
    "provided", "granted", "given", "delivered", "filed", "uploaded", "mailed", "sent",
    "registered", "enrolled", "applied", "entered", "joined", "subscribed", "participated",
)) | frozenset(_CONSENT_DOCUMENT_PARTICIPLES)
_EXPERIENCE_CLAIM_ADVERB = frozenset((
    "not", "never", "ever", "once", "previously", "before", "prior", "first"))
_ORDINAL_DAY = re.compile(r"\d{1,2}(?:st|nd|rd|th)?")


def _relative_verb_complement(words: list[str], end: int) -> bool:
    """True when ``words[:end]`` is empty or a verbless complement of the
    relative clause's verb, prepositional ("in writing", "to the terms
    approved by us", "to the terms and conditions"), a consent/document noun
    phrase ("the parental consent form", "prior written consent"), or short
    ("online"), so a coordinator at ``end`` follows that verb's own phrase."""
    if end and words[0] in _VERB_COMPLEMENT_PREPOSITION:
        return end <= _PREPOSITIONAL_COMPLEMENT_WORDS
    if end <= _BARE_COMPLEMENT_WORDS:
        return True
    return end <= _BARE_COMPLEMENT_WORDS + 2 and bool(_CONSENT_NOUN.intersection(words[:end]))


def _is_relative_past(verb: str) -> bool:
    """True for a past verb or participle of a relative clause, "agreed" and "given" included."""
    return verb in _IRREGULAR_PAST or verb in _RELATIVE_PAST_PARTICIPLE or (len(verb) > 4 and verb.endswith("ed"))


def _is_clause_tail_adverb(word: str) -> bool:
    return (word in _ATTACHED_AUX or word in _CLAUSE_TAIL_ADVERB
            or bool(_MANNER_ADVERB_WORD.fullmatch(word)))


# Bare place and time adverbs and phrasal particles an embedded clause verb
# may take ("when they could register online", "after registration opened
# today", "when they could sign up online").
_CLAUSE_TAIL_ADVERB = frozenset((
    "again", "online", "offline", "here", "there", "abroad", "overseas", "home", "early", "late", "today",
    "tonight", "yesterday", "together", "earlier", "later", "first", "anyway", "up", "out", "off", "down",
    "back"))
# A preposition opening an embedded clause verb's own complement ("closed on
# Friday", "opened at noon", "ran for a week"); the complement is short.
_CLAUSE_TAIL_PREPOSITION = frozenset((
    "on", "at", "in", "for", "by", "during", "with", "via", "through", "from", "to", "of", "until"))
_CLAUSE_TAIL_COMPLEMENT_WORDS = 6


# A bare time adverbial or age an embedded clause verb may take ("after the
# draw was held last year", "when they turned 18", "once registration opened
# this morning").
_CLAUSE_TAIL_TIME = re.compile(
    rf"(?:last|this|next|that|each|every)\s+{_PERIOD_NOUN}|\d{{1,3}}(?:\s+(?:years?\s+old|again))?"
    # "closed Friday", "opened March 3", "was held a year ago"
    rf"|{_WEEKDAY_OR_MONTH}(?:\s+\d{{1,2}}(?:st|nd|rd|th)?)?"
    rf"|(?:a|an|one|two|three|few|couple\s+of|\d{{1,2}})\s+{_PERIOD_NOUNS}\s+ago", re.I)


def _is_time_or_time_pp(tokens: list[str]) -> bool:
    """True when ``tokens`` is a bare time/age phrase or one followed by a
    short prepositional complement ("last week in Canada", "18 in Canada")."""
    if not tokens:
        return False
    if _CLAUSE_TAIL_TIME.fullmatch(" ".join(tokens)):
        return True
    for split in range(1, len(tokens)):
        if (tokens[split] in _CLAUSE_TAIL_PREPOSITION
                and len(tokens) - split <= _CLAUSE_TAIL_COMPLEMENT_WORDS
                and _CLAUSE_TAIL_TIME.fullmatch(" ".join(tokens[:split]))):
            return True
    return False


def _clause_tail_complement(words: list[str], tail: int, found: int) -> bool:
    """True when ``words[tail:found]``, between a skipped clause's verb and
    the main predicate at ``found``, holds only adverbs, a short prepositional
    complement ("early on Friday", "on March 3rd, 2030"), or an age/time phrase
    optionally followed by a time or short prepositional complement ("last week
    in Canada", "18 in Canada", "18 last year")."""
    between = words[tail:found]
    if all(_is_clause_tail_adverb(word) for word in between):
        return True
    idx = 0
    while idx < len(between) and _is_clause_tail_adverb(between[idx]):
        idx += 1
    rest = between[idx:]
    if not rest:
        return True
    if rest[0] in _CLAUSE_TAIL_PREPOSITION and len(rest) <= _CLAUSE_TAIL_COMPLEMENT_WORDS:
        return True
    if _is_time_or_time_pp(rest):
        return True
    # Age followed by a time phrase or short PP ("18 last year", "18 in Canada").
    if rest[0].isdigit() and len(rest[0]) <= 3 and len(rest) >= 2:
        pp = 1
        if pp + 1 < len(rest) and rest[pp] in ("year", "years") and rest[pp + 1] == "old":
            pp += 2
        if pp < len(rest) and (
                (rest[pp] in _CLAUSE_TAIL_PREPOSITION and len(rest) - pp <= _CLAUSE_TAIL_COMPLEMENT_WORDS)
                or _is_time_or_time_pp(rest[pp:])):
            return True
    return False



def _is_past_form(verb: str) -> bool:
    return verb in _IRREGULAR_PAST or (len(verb) > 4 and verb.endswith("ed") and not verb.endswith("eed"))


def _prize_object_follows(words: list[str], start: int) -> bool:
    """True when a prize noun follows ``start`` after at most a determiner
    and one modifier ("prizes", "their prizes", "the grand prizes")."""
    index = start + (start < len(words) and words[start] in _PRIZE_OBJECT_LEAD)
    return any(word in _PRIZE_OBJECT_NOUN for word in words[index:min(start + _PRIZE_OBJECT_REACH, index + 2)])


def _normalize_attached(remainder: str) -> str:
    """The attached-group text as its main-predicate scan reads it."""
    remainder = _AS_WELL_AS.sub(" and ", remainder)  # a coordinator, not a condition
    # A spaced ampersand coordinates like "and" ("has not signed & returned
    # the form"); the tokenizer would otherwise drop it.
    remainder = _SPACED_AMPERSAND.sub(" and ", remainder)
    return _MONEY_AMOUNT.sub("cash", remainder)  # "receive $500", "a $100 gift card"


def _attached_group_has_main_predicate(remainder: str, origin: bool, verb: str = "", dated: bool = False) -> bool:
    """True when the text after an attached age-group description carries a
    finite main predicate; see ``_attached_group_main_predicate``."""
    return _attached_group_main_predicate(remainder, origin, verb, dated) is not None


def _attached_group_main_predicate(remainder: str, origin: bool, verb: str = "", dated: bool = False) -> int | None:
    """Index of the word (in the text normalized by ``_normalize_attached``)
    that opens the main predicate, or None. An adverbial clause is skipped
    only when a main predicate follows it directly, in the same clause;
    otherwise its own verb is read as before ("Over 50 who entered before the
    2nd may claim prizes", whose "the 2nd may claim" only looks like a
    clause; "who entered once again were notified, and those who ... may
    enter", where the skip took the predicate)."""
    main = _scan_attached_main_predicate(remainder, origin, verb, dated, True)
    return main if main is not None else _scan_attached_main_predicate(remainder, origin, verb, dated, False)


def _scan_attached_main_predicate(remainder: str, origin: bool, verb: str, dated: bool,
                                  adverbial: bool, skipped: list[tuple[int, int, bool]] | None = None) -> int | None:
    """Index of the main predicate when the text after an attached age-group
    description carries a finite one ("Over 50 from Canada were notified", "Over 50 who
    entered reached the finals"), making the number a count. ``origin`` marks
    a "from" attachment, whose first word names the place, never the verb;
    ``verb`` is the relative clause's own verb, read just before the text;
    ``dated`` marks an age-at-time qualifier ("as of", "at the time of")
    whose date object the text opens with, so no relative verb is pending;
    ``adverbial`` skips an embedded adverbial clause (see
    _SUBORDINATE_ADVERBIAL); ``skipped`` collects the character spans of
    the embedded clauses skipped, each marked True for an adverbial or time
    clause and False for a nested relative clause's verb group ("a draw that
    was held")."""
    remainder = _normalize_attached(remainder)
    spans = list(_ATTACHED_WORD.finditer(remainder))
    cased = [span[0] for span in spans]
    words = [word.lower() for word in cased]
    skipping = verb_group_opened = relative_seen = clause_skipped = False
    resume = 0
    nested: int | None = None  # where a nested relative clause being skipped opens
    tail: int | None = None  # where the last skipped clause ends, unless on a copula

    def accept(found: int) -> int | None:
        # A clause verb group not ending on a copula ("was open") takes no
        # complement, so only adverbs may stand before the main predicate; a
        # noun ("while eligible may enter the draw scheduled for May") means
        # the skip took the predicate.
        # A clause verb may also keep a short prepositional complement ("before
        # registration closed on Friday may enter").
        if tail is not None and not _clause_tail_complement(words, tail, found):
            return None
        return found

    for index, word in enumerate(words):
        relative_seen = relative_seen or word in _ATTACHED_RELATIVE
        if clause_skipped and index >= resume and (
                word in _ATTACHED_COORDINATOR or word in _ATTACHED_RELATIVE
                or (_CLAUSE_BREAK.search(remainder, spans[index - 1].end(), spans[index].start())
                    # A lone comma closing the skipped clause or its
                    # complement right before a finite auxiliary or modal
                    # sets the clause off ("while registration was open, may
                    # enter again", "before registration closed on Friday,
                    # may enter again"); the tail check vets the words between.
                    and not (((word in _ATTACHED_AUX or word in {"need", "needs"} or _is_past_form(word))
                              or (re.fullmatch(r"(?:19|20)\d{2}", word) and index >= 2
                                  and bool(_ORDINAL_DAY.fullmatch(words[index - 1]))
                                  and words[index - 2] in _UNTIL_TIME_WORD))
                             and remainder[spans[index - 1].end():spans[index].start()].strip() == ","))):
            # The main predicate follows a skipped clause directly; a new
            # clause first ("once again were notified, and those who
            # registered late may enter") means the skip took the predicate.
            return None
        if skipping:
            # An adverb is one only inside a verb group an auxiliary opened
            # ("or have not expressly consented", "or have not first explicitly
            # consented"); after a bare coordinator an -ly word is a noun or the
            # clause ends ("with friends and family received prizes", "in
            # France or Italy were notified").
            # A manner adverb right before a coordinated hand-over verb ("has
            # not signed and duly returned the form") belongs to that verb.
            # A phrasal hand-over verb counts too ("has not signed and duly
            # filled out the form", "and duly turned in").
            # A coordinator right after the relative clause's own verb, or
            # after a short prepositional complement of it, joins a second
            # verb of that clause, which may take its own adverb ("whose
            # parent has not agreed or formally consented", "has not agreed
            # in writing or formally consented").
            in_verb_group = verb_group_opened or (
                index + 1 < len(words) and (
                    words[index + 1] in _CONSENT_HANDOVER_VERB_WORDS
                    or _opens_phrasal_handover(words, index + 1)
                    or (_relative_verb_complement(words, index - 1)
                        and _is_relative_past(verb)
                        and (words[index + 1] in _COORDINATED_ENTRY_OR_CONSENT_VERB
                             or (words[index + 1] in _PAST_CLAIM_VERB
                                 and word in _EXPERIENCE_CLAIM_ADVERB)))))
            verb_group_opened = word in _ATTACHED_AUX or (in_verb_group and (
                word in _PRE_VERB_ADVERB_WORDS or bool(_MANNER_ADVERB_WORD.fullmatch(word))))
            if not verb_group_opened:
                skipping = False  # this word is the coordinated verb itself
                if nested is not None and skipped is not None:
                    skipped.append((nested, spans[index].end(), False))
            continue
        if index < resume:
            continue
        if word == "to":
            # An infinitive is never finite ("who are required to have parental
            # consent", "eligible to be selected"): skip its verb group.
            resume = _infinitive_end(words, index + 1)
            continue
        if word in _SUBORDINATE_TIME:
            resume = ((_until_object_end(words, index + 1) if word == "until" else None)
                      or _subordinate_clause_end(words, index + 1))
            if resume is None:
                return None
            clause_skipped = clause_skipped or adverbial
            tail = resume if adverbial and words[resume - 1] not in _COPULA else None
            if skipped is not None:
                skipped.append((spans[index].start(), spans[resume - 1].end(), True))
            continue
        if adverbial and word in _SUBORDINATE_ADVERBIAL:
            following = words[index + 1] if index + 1 < len(words) else ""
            if (following in ("of", "again") or following in _ATTACHED_AUX or following in _SUBORDINATE_FINITE
                    or following in _IRREGULAR_PAST
                    or (_is_past_form(following)
                        and not (following in _VERBLESS_CLAUSE_HEAD
                                 and _adjective_clause_end(words, index + 1) is not None))):
                continue  # "because of the ad", "once again", "who have won before were notified": no clause
            resume = ((_until_object_end(words, index + 1) if word in _SUBORDINATE_TIME_PREPOSITION else None)
                      or _subordinate_clause_end(words, index + 1) or 0)
            if resume > index:
                clause_skipped = True
                tail = resume if words[resume - 1] not in _COPULA else None
                if skipped is not None:
                    skipped.append((spans[index].start(), spans[resume - 1].end(), True))
            continue
        if word in _ATTACHED_CONDITION:
            return None
        if word in _ATTACHED_SKIP_AFTER:
            skipping, verb_group_opened = True, False
            nested = spans[index].start() if word in _ATTACHED_RELATIVE else None
            continue
        if ((word in _NOTICE_PARTICIPLE or word in _STATUS_PARTICIPLE) and not verb
                and _opens_with_result_subject(words, index, _schedule_follows(remainder, spans[index].end()))):
            return accept(index)  # "winners (already) informed by email" reports a completed update
        previous = words[index - 1] if index else ""
        if previous in _ATTRIBUTIVE_STATUS_BEFORE and word in _STATUS_PARTICIPLE:
            continue  # an attributive participle: "submitted a signed consent form"
        if (word in _CONSENT_OBJECT_PARTICIPLE and _consent_object_transfer(words, index, verb)
                and _consent_object_noun_follows(words, index)):
            continue  # "given signed written parental consent", "given his signed consent"
        if (index + 1 < len(words) and (word, words[index + 1]) in _CONSENT_FILLED_PARTICIPLES
                and _consent_object_transfer(words, index, verb)
                and _consent_object_noun_follows(words, index + 1)):
            continue  # "provided the duly filled out and signed parental waiver"
        if word == "may" and _may_opens_a_date(words, index, verb, not cased[index].islower()):
            continue  # the month of a date ("as of May 1, 2030", "as of May (of) 2030"), never the modal
        if (word in _PRESENT_CLAIM_VERB and (index or _is_past_form(verb))
                and (dated or verb not in _ATTRIBUTIVE_BEFORE)  # "who in past years claim prizes": no verb yet
                and not relative_seen and _claim_verb_opens_predicate(words, index)
                and _prize_object_follows(words, index + 1)):
            return accept(index)  # "who entered in late May claim (their) prizes": a finite present predicate
        if (word in _RESULT_PRESENT_AUX and index + 1 < len(words) and not verb
                and (words[index + 1] in _STATUS_PARTICIPLE or words[index + 1] in _NOTICE_PARTICIPLE)
                and _opens_with_result_subject(words, index + 1)
                and _schedule_follows(remainder, spans[index + 1].end())):
            resume = index + 2  # "a winner is selected next week": a result subject's drawing still to come
            continue
        if _COUNTED_STATUS.fullmatch(word):
            return accept(index)
        if index == 0 and origin:
            continue
        if previous in _ATTRIBUTIVE_BEFORE or word in _DESCRIPTIVE_PARTICIPLE:
            continue
        if word in _IRREGULAR_PAST:
            return accept(index)
        if len(word) > 4 and word.endswith("ed") and not word.endswith("eed"):
            following = words[index + 1] if index + 1 < len(words) else ""
            if following != "by":
                return accept(index)
    return None


def _opens_with_result_update(text: str) -> bool:
    """True when ``text`` opens with a result subject and its notice or
    status participle ("winners informed by email", "the runners-up already
    notified"), the same reading the attached-group scan gives it."""
    reach = _RESULT_SUBJECT_LEAD_WORDS + _RESULT_COORDINATED_WORDS + 2 * _RESULT_ADVERBS + _RESULT_AUX_WORDS + 2
    spans = list(_ATTACHED_WORD.finditer(text[:256]))[:reach]
    words = [span[0].lower() for span in spans]
    return any((word in _NOTICE_PARTICIPLE or word in _STATUS_PARTICIPLE)
               and _opens_with_result_subject(words, index, _schedule_follows(text, spans[index].end()))
               for index, word in enumerate(words))


def _skip_result_adverbs(words: list[str], end: int) -> int:
    """Index of the last word before at most two result adverbs ending at
    ``end`` ("already", "now", "duly and promptly")."""
    subject, adverbs = end, 0
    # A manner adverb ("duly", "promptly", "quickly") reads like a listed one,
    # and two adverbs may be coordinated ("duly and promptly").
    while subject >= 0 and adverbs < _RESULT_ADVERBS and _is_result_adverb(words[subject]):
        subject, adverbs = subject - 1, adverbs + 1
        if (adverbs < _RESULT_ADVERBS and subject >= 1 and words[subject] in _RESULT_COORDINATOR
                and _is_result_adverb(words[subject - 1])):
            subject -= 1
    return subject


def _is_result_adverb(word: str) -> bool:
    return word in _RESULT_ADVERB or bool(_MANNER_ADVERB_WORD.fullmatch(word))


def _skip_result_passive_aux(words: list[str], end: int, participle: str) -> int:
    """Index of the last word before a passive auxiliary chain ending at
    ``end``: a finite ("were", "have already been"), progressive ("are
    being") or, before a contact ``participle``, future ("will be", "are
    going to be", "have yet to be") passive. Any other word leaves ``end``
    unchanged."""
    if end < 0:
        return end
    word = _RESULT_GET_AS_BE.get(words[end], words[end])
    lead = _skip_result_adverbs(words, end - 1)
    if words[end] == "got" and lead >= 0 and words[lead] in _RESULT_PERFECT_AUX:
        word = "been"  # a British perfect: "the winner has got notified"
    if word in _RESULT_PASSIVE_AUX:
        return lead
    if lead < 0:
        return end
    if word == "been" and words[lead] in _RESULT_PERFECT_AUX:
        modal = _skip_result_adverbs(words, lead - 1)
        # A future perfect before a contact participle ("winners will have
        # been informed", "may have been contacted") reports the update too.
        if (words[lead] == "have" and modal >= 0 and words[modal] in _RESULT_MODAL_AUX
                and participle in _RESULT_CONTACT_PARTICIPLE):
            return _skip_result_adverbs(words, modal - 1)
        return modal
    if word == "being" and words[lead] in _RESULT_PASSIVE_AUX:
        return _skip_result_adverbs(words, lead - 1)
    if word == "be" and participle in _RESULT_CONTACT_PARTICIPLE:
        if words[lead] in _RESULT_MODAL_AUX:
            return _skip_result_adverbs(words, lead - 1)
        # "are going to be", "have yet to be"
        if words[lead] == "to" and lead >= 2 and (
                (words[lead - 1] == "going" and words[lead - 2] in _RESULT_PASSIVE_AUX)
                or (words[lead - 1] == "yet" and words[lead - 2] in _RESULT_PERFECT_AUX)):
            return _skip_result_adverbs(words, lead - 3)
    return end


def _opens_with_result_subject(words: list[str], index: int, scheduled: bool = False) -> bool:
    """True when the words before the participle at ``index`` are only a
    result subject ("winners", "the five winners", "grand prize winners")
    and adverbs ("already", "now"), so the participle reports its update.
    ``scheduled`` marks a schedule after the participle, which a present
    simple passive turns into a drawing still to come."""
    participle, first = words[index], index
    # The tokenizer splits a hyphenated participle ("e-mailed", "direct-
    # messaged"); its first part belongs to it, never to the subject.
    if index >= 1 and f"{words[index - 1]}-{participle}" in _HYPHENATED_CONTACT_PARTICIPLE:
        participle, first = f"{words[index - 1]}-{participle}", index - 1
    subject = _skip_result_adverbs(words, first - 1)
    if (scheduled and 0 <= subject and words[subject] in _RESULT_PRESENT_AUX
            and not _RESULT_COMPLETION_ADVERB.intersection(words[subject + 1:first])):
        return False  # "a winner is selected from eligible entries next week": a drawing still to come
    # A finite passive auxiliary may stand before the participle ("the
    # winners were reached by phone", "winners have already been notified").
    subject = _skip_result_passive_aux(words, subject, participle)
    # The subject opens the text, so only a short lead is ever read.
    if not 0 <= subject <= _RESULT_SUBJECT_LEAD_WORDS + _RESULT_COORDINATED_WORDS:
        return False
    start = _result_subject_start(words, subject)
    # Coordinated result subjects ("winners and finalists", "winners &
    # finalists", whose ampersand the tokenizer drops, "the winners and the
    # lucky finalists") share the participle; a later conjunct may carry its
    # own short lead.
    while start > 0:
        before = start - 1
        while (before >= 0 and start - before <= _RESULT_CONJUNCT_LEAD_WORDS
               and (words[before] in _RESULT_SUBJECT_LEAD or words[before].isdigit()
                    # A partitive "of" after a quantifier ("each of the runners-up").
                    or (words[before] == "of" and before > 0
                        and (words[before - 1] in _RESULT_QUANTIFIER or words[before - 1].isdigit())))):
            before -= 1
        before -= before >= 0 and words[before] in _RESULT_COORDINATOR
        earlier = _result_subject_start(words, before) if before >= 0 else -1
        if earlier < 0:
            break
        start = earlier
    if not 0 <= start <= _RESULT_SUBJECT_LEAD_WORDS:
        return False
    lead = words[:start]
    return all(word in _RESULT_SUBJECT_LEAD or word.isdigit()
               # A partitive "of" only follows a quantifier or a count.
               or (word == "of" and position > 0
                   and (lead[position - 1] in _RESULT_QUANTIFIER or lead[position - 1].isdigit()))
               for position, word in enumerate(lead))


def _schedule_follows(text: str, start: int = 0) -> bool:
    """True when a schedule qualifier (see _RESULT_PRESENT_AUX) opens within
    a short reach of ``text[start:]``, the words after a participle, before
    its clause ends."""
    text = text[start:start + 160]
    end = _RESULT_SCHEDULE_CLAUSE.search(text)
    window = [word.lower() for word in _ATTACHED_WORD.findall(text[:end.start()] if end else text)]
    window = window[:_RESULT_SCHEDULE_REACH]
    # An aside after the clause end may date the event: a non-restrictive
    # relative or participle clause ("after the deadline, which passed on
    # Friday", "after the draw, held yesterday") or a bracketed or dashed one
    # ("after the draw (held yesterday)", "after the deadline - which passed
    # Friday"); any other clause does not ("after the deadline, as stated in
    # the rules").
    tail = window
    aside = _RESULT_EVENT_ASIDE.match(text, end.start()) if end else None
    if aside:
        stop = _RESULT_SCHEDULE_CLAUSE.search(text, aside.end())
        tail = window + [word.lower() for word in _ATTACHED_WORD.findall(
            text[aside.end():stop.start() if stop else len(text)])][:_RESULT_EVENT_DATING_REACH]
    if _RESULT_SCHEDULE_PAST.intersection(window):
        return False  # "after the draw yesterday", "from entries drawn last week"
    if any(window[position - 1] in _ATTACHED_COORDINATOR and _completed_predicate_at(window, position)
           for position in range(1, len(window))):
        return False  # a completed second predicate: "from eligible entries and were notified"
    for position, word in enumerate(window):
        if _dates_as_past(window, position):
            return False  # "from the drawing held on Friday"; not "from verified entries next week"
        following = window[position + 1:position + 3]
        if word in _RESULT_SCHEDULE_STOP and not (
                word in _ATTACHED_COORDINATOR and following[:1]
                and (following[0] in _STATUS_PARTICIPLE or following[0] in _NOTICE_PARTICIPLE)):
            return False  # a new clause: "winners are notified and prizes ship next week", "so come back"
        if word in _RESULT_SCHEDULE_WORD:
            return True
        if word in _RESULT_SCHEDULE_FREQUENCY and (not following or following[0] in _RESULT_SCHEDULE_ADVERB_FOLLOW):
            return True  # "drawn weekly (from eligible entries)"; not "our weekly newsletter"
        if word == "within" and following[:1] and (
                following[0].isdigit() or following[0] in _RESULT_SCHEDULE_COUNT or following == ["the", "next"]):
            return True  # "within 3 days", "within the next week"; not "within our community"
        if word in _RESULT_SCHEDULE_LEAD and following[:1] and following[0] in _RESULT_SCHEDULE_PERIOD:
            return True  # "next week", "each month", "every Friday"
        if word in ("this", "coming") and following[:1] and following[0] in _RESULT_SCHEDULE_UPCOMING:
            return True  # "this Friday", "this coming weekend"; not "this past Friday"
        if (word == "on" and following[:1] and following[0] in _RESULT_SCHEDULE_WEEKDAY
                and not _past_within(tail, position + 2)):
            return True  # "on Friday"; not "on Friday was completed", "on Friday, which already happened"
        if word in ("after", "once", "when") and _pending_event_at(tail, position + 1):
            return True  # "after the deadline", "once the contest ends"; not "after the deadline passed"
        if window[position:position + 4] == ["at", "the", "end", "of"]:
            period = position + 4 + (position + 4 < len(window) and window[position + 4] in _RESULT_SCHEDULE_LEAD_DET)
            if period < len(window) and (window[period] in _RESULT_SCHEDULE_PERIOD
                                         or window[period] in _RESULT_SCHEDULE_EVENT):
                return True  # "at the end of each month", "at the end of the contest"; not "of this post"
        if word == "from" and "eligible" in following:
            return True  # "from (all) eligible entries"
    return False


def _completed_predicate_at(words: list[str], index: int) -> bool:
    """True when a past passive or perfect opens at ``index`` ("were
    notified", "have already been contacted", "had received"); a possessive
    "have" ("have 48 hours to respond") is none."""
    word = words[index]
    if word in ("was", "were"):
        return True
    if word not in _RESULT_PERFECT_AUX:
        return False
    verb = index + 1  # past at most two adverbs: "have already been", "has now received"
    while verb < min(len(words), index + 1 + _RESULT_ADVERBS) and (
            words[verb] in _RESULT_ADVERB or _MANNER_ADVERB_WORD.fullmatch(words[verb])):
        verb += 1
    return verb < len(words) and (words[verb] == "been" or _is_past_form(words[verb]) or words[verb] in _IRREGULAR_PAST)


def _pending_event_at(words: list[str], index: int) -> bool:
    """True when an event noun opens at ``index`` after an optional "the"
    and nothing in the next few words dates it as past: a past verb, a past
    auxiliary or a past time ("the deadline", "entries close"; not "the
    deadline passed", "the giveaway was over", "the draw that we held", "the
    deadline already passed", "the deadline, which passed on Friday"). A
    calendar date ("the draw on December 1") may lie either side of now, so
    it dates nothing here."""
    index += index < len(words) and words[index] == "the"
    if index >= len(words) or words[index] not in _RESULT_SCHEDULE_EVENT:
        return False
    return not _past_within(words, index + 1)


def _dates_as_past(words: list[str], index: int) -> bool:
    """True when the word at ``index`` is a past verb or past auxiliary that
    is neither a coordinated nor an attributive participle ("held", "was";
    not "and notified", "from verified entries")."""
    word, previous = words[index], words[index - 1] if index else ""
    return ((_is_past_form(word) or word in _IRREGULAR_PAST or word in _RESULT_SCHEDULE_PAST_AUX)
            and previous not in _ATTACHED_COORDINATOR and previous not in _ATTRIBUTIVE_BEFORE)


def _past_within(words: list[str], start: int) -> bool:
    """True when a past time, an "over" word (see _RESULT_EVENT_OVER) or a
    past verb (see ``_dates_as_past``) stands within the dating reach from
    ``start``."""
    return any(words[index] in _RESULT_SCHEDULE_PAST or _dates_as_past(words, index)
               # "this past Friday"; an attributive "from completed entries" dates nothing
               or (words[index] in _RESULT_EVENT_OVER
                   and (words[index] == "past" or not index or words[index - 1] not in _ATTRIBUTIVE_BEFORE))
               for index in range(start, min(len(words), start + _RESULT_EVENT_DATING_REACH)))


def _result_subject_start(words: list[str], end: int) -> int:
    """Index of the first word of a result subject ending at ``end``: a
    result noun ("winners") or a hyphenated "runner-up" or "runners-up"
    (tokenized "runners up"); -1 when no result subject ends there."""
    if words[end] in _TERMINAL_SUBJECT:
        return end
    if words[end] == "up" and end > 0 and words[end - 1] in _RUNNER_UP_HEAD:
        return end - 1
    return -1


def _skip_coordinated_consent_participle(words: list[str], end: int) -> int:
    """Index before a coordinated document participle and its conjunction
    ending at ``end`` ("completed and" before "signed", "filled out and"
    before "signed", "completed and duly" before "signed"), the pairs the
    consent-object regex reads as one modifier; any other word leaves
    ``end`` unchanged."""
    adverb = end
    if end >= 1 and words[end - 1] in ("and", "or") and _MANNER_ADVERB_WORD.fullmatch(words[end]):
        end -= 1  # "completed and duly signed"
    if end < 1 or words[end] not in ("and", "or"):
        return adverb
    if words[end - 1] in _CONSENT_DOCUMENT_PARTICIPLES:
        return end - 2
    if end >= 2 and (words[end - 2], words[end - 1]) in _CONSENT_FILLED_PARTICIPLES:
        return end - 3
    return adverb


def _consent_object_noun_follows(words: list[str], index: int) -> bool:
    """True when a consent noun follows the participle at ``index`` within
    the object reach, after its coordinated partner if any ("completed and
    signed parental consent")."""
    start = index + 1
    if start < len(words) and words[start] in ("and", "or"):
        if start + 1 < len(words) and _MANNER_ADVERB_WORD.fullmatch(words[start + 1]):
            start += 1  # "completed and duly signed"
        partner = words[start + 1:start + 3]
        if partner[:1] and partner[0] in _CONSENT_DOCUMENT_PARTICIPLES:
            start += 2
        elif tuple(partner) in _CONSENT_FILLED_PARTICIPLES:
            start += 3
    return bool(_CONSENT_NOUN.intersection(words[start:start + _CONSENT_OBJECT_REACH]))


def _consent_object_transfer(words: list[str], index: int, verb: str) -> bool:
    """True when the participle at ``index`` opens the object of a consent
    transfer verb, directly or after a determiner ("given signed consent",
    "given his signed consent", "given his or her signed consent"); ``verb``
    stands before the first word."""
    before = _skip_coordinated_consent_participle(words, index - 1)
    start = before
    # "prior", "prior written" or an adverb ("duly", "properly", "legally")
    # between the determiner and the participle.
    while before >= 0 and start - before < _CONSENT_OBJECT_LEAD_WORDS and (
            words[before] in _CONSENT_OBJECT_ADJECTIVE
            or (words[before] not in _CONSENT_OBJECT_DETERMINER and _MANNER_ADVERB_WORD.fullmatch(words[before]))):
        before -= 1
    # "his", "his or her", "his/her" (tokenized "his her").
    lead = before
    while before >= 0 and lead - before < 3 and (
            words[before] in _CONSENT_OBJECT_DETERMINER or words[before] == "or"):
        before -= 1
    head = words[before] if before >= 0 else verb
    if head in _CONSENT_TRANSFER_VERB:
        return True
    # A phrasal verb ends in its particle ("filled out", "signed off on").
    for size in range(2, _CONSENT_PHRASAL_MAX_WORDS + 1):
        start = before - size + 1
        phrase = ([verb] if start == -1 else []) + words[max(start, 0):before + 1]
        if start >= -1 and tuple(phrase) in _CONSENT_PHRASAL_WORDS:
            return True
    return False


def _age_tail_is_eligibility(num_str: str, rest_after_num: str) -> bool:
    """True when the tail after an age-bound token ('18+', 'Under 18', 'Over 21')
    continues an eligibility restriction rather than a counted status clause."""
    if _AGE_QUALIFIER.match(num_str + rest_after_num):
        return True  # "18+ years old", "18+ years or older", "Under 18 years of age"
    attached = _AGE_ATTACHED_QUALIFIER.match(rest_after_num) if len(num_str) <= 2 else None
    if attached:
        remainder = rest_after_num[attached.end():]
        if attached[2]:
            has_main = _condition_has_main_predicate(remainder, bool(attached[1]))
        else:
            verb = re.search(r"[a-z]+$", attached[0], re.I)
            # "Over 50 as of late May receive prizes": the date object, then
            # the group's own finite predicate.
            has_main = _attached_group_has_main_predicate(
                remainder, bool(attached[1]), verb[0].lower() if verb else "", dated=bool(attached[3]))
        if _RESTRICTIVE_PREDICATE.search(remainder) or not has_main:
            return True  # "under 18 from Canada", "under 18 who live in Canada"
        return False  # "over 50 who entered must claim...", "over 90 from 12 countries took part"
    if re.match(
            r"^\s*(?:(?:years?|yrs?\.?)\b\s*)?"
            r"(?:only\b|of\s+age\b|\(|$|residing\b|living\b|working\b|employed\b"
            r"|outside\b|within\b|inside\b|without\b|with\b"
            r"|not\s+(?:eligible|residing|living|in|permitted|allowed|residents?)\b)",
            rest_after_num, re.I):
        return True
    after_years = re.sub(r"^\s*(?:years?|yrs?\.?)\b", "", rest_after_num, count=1, flags=re.I)
    if _is_locative_in(after_years):
        return True  # "18+ in Quebec", "Under 18 years in Quebec"
    if len(num_str) <= 2 and _PREDICATIVE_RESTRICTION.match(after_years):
        return True  # "Under 18 prohibited by law", "18+ barred from entry"
    group = _RESTRICTED_GROUP.match(rest_after_num)
    if group and not _group_has_finite_predicate(rest_after_num[group.end():]):
        return True  # "18+ US residents", "Under 18 residents only"
    return False


def _group_has_finite_predicate(predicate: str) -> bool:
    """True when a restricted-group noun heads its own finite or completed status
    clause rather than an explicit restrictive passive participle ("employees
    selected by the sponsor only", "residents notified of ineligibility only")."""
    adverb = _GROUP_ADVERB.match(predicate)
    tail = predicate[adverb.end():] if adverb else predicate
    if _GROUP_PREDICATE.match(tail):
        return True
    verb = _PAST_STATUS_VERB.match(tail)
    if verb:
        if adverb and _COMPLETION_ADVERB.match(adverb[0]):
            return True  # "applicants already contacted" / "applicants now notified"
        return not _participle_restricts(verb, tail)
    return False


def _participle_restricts(verb: re.Match, text: str) -> bool:
    """True when the complement after a status participle restricts the group
    ("employees selected by marketing this year") rather than stating how the
    update happened ("applicants submitted by shipping this form")."""
    after = text[verb.end():]
    if _SUBMISSION_VERB.match(verb[0]) and _SUBMISSION_MEANS.match(after):
        return False
    return bool(_PARTICIPLE_COMPLEMENT.match(after))


def _counted_fragment_is_eligibility(fragment: str) -> bool | None:
    """Classify a fragment that opens with a number or numeric bound after the
    people object. None when it is not counted; True when it states an age or
    numeric eligibility bound ("18 years or older", "At least 18 years (proof
    of age required)", "Under 18 prohibited by law"); False when the number is
    the subject of its own update ("At least 18 applicants received...")."""
    hyphen_age = _HYPHEN_AGE_GROUP.match(fragment)
    if hyphen_age:
        rem = fragment[hyphen_age.end():]
        if (comma := re.match(r"\s*,", rem)) and _opens_with_result_update(rem[comma.end():]):
            return False  # "18 years old, winners informed by email"
        if (group := _RESTRICTED_GROUP.match(rem)):
            rem = rem[group.end():]
        return not _group_has_finite_predicate(rem)  # "Under 18-year-olds." vs "18-year-olds must claim..."
    counted = _COUNTED_FRAGMENT.match(fragment)
    if not counted:
        return None
    prefix = (counted[1] or "").lower()
    plus = bool(counted[3])
    rest_after_num = counted[4]
    # A whole age bound before a comma, with or without "at least" ("18
    # years old, winners informed by email", "18+, winners notified"), is a
    # status update only when a result subject opens the comma clause.
    aged = _AGED_BOUND_COMMA.match(rest_after_num) or (_PLUS_BOUND_COMMA.match(rest_after_num) if plus else None)
    if aged and _opens_with_result_update(rest_after_num[aged.end():]):
        return False  # "at least 18 years old, winners informed by email"
    if _AGE_QUALIFIER.match(counted[2] + (counted[3] or "") + rest_after_num):
        return True  # "18 years or older", "18 yrs or older", "at least 18 years old"
    if plus or prefix in {"under", "below", "over", "above"}:
        return _age_tail_is_eligibility(counted[2], rest_after_num)
    if prefix in {"at least", "at most"} and _BOUND_TAIL.match(rest_after_num):
        return True  # "At least 18." / "At least 18 only." / "At least 18 years (proof of age required)"
    if prefix in {"at least", "at most"} and (comma := _BOUND_COMMA.match(rest_after_num)):
        after_comma = rest_after_num[comma.end():]
        if _SEPARATE_CLAUSE_LEAD.match(after_comma):
            return False  # "at least 18 years, with immediate effect": a closure clause
        return not _attached_group_has_main_predicate(after_comma, False)
    return False  # a counted update has a subject of its own


def _closure_complement(phrase: str, tail: str, lead: str = "") -> bool:
    """True when the closure ends intake for everyone; False when it only
    restricts eligibility for a group."""
    if not phrase.lower().endswith("closed"):
        return True
    match = re.match(r"\s*to\b", tail, re.I)
    if not match:
        return True
    rest = tail[match.end():].lstrip()
    if _PURPOSE_CLOSURE.match(rest):
        return True
    obj = _ENTRY_OBJECT.match(rest)
    if not obj:
        return False  # employees, family, residents and unlisted groups: eligibility
    noun = obj[1].lower()
    raw_after_obj = rest[obj.end():]
    # A qualifier only binds within its own sentence; later prose cannot name
    # the restricted group or reopen the stated closure.
    sentence = _ABBREV_PERIOD.sub(lambda match: match[1] + "\x00", raw_after_obj[:512])
    # Strip street-abbreviation periods before dotted-clock masking so
    # "100 Main St. at eight p.m." and "100 Main St. from 9 a.m." match raw
    # meridiem punctuation before _CLOSURE_CLOCK_PERIOD masks "." -> "\x00".
    # Mask mid-address unit designator periods ("Ste. 200", "Apt. 4B") first
    # and run up to two passes so coordinated addresses ("100 Main St. and 200
    # Oak Ave. until Sunday") preserve the trailing limit in linear time.
    sentence = _ADDRESS_UNIT_PERIOD.sub(_strip_address_unit_period, sentence)
    sentence = _replace_address_mid_periods(sentence, "\x00")
    updated = _STREET_LIMIT_PERIOD.sub(r"\1", sentence)
    if updated != sentence:
        sentence = _STREET_LIMIT_PERIOD.sub(r"\1", updated)
    # A dotted clock time ("until around 5:30 p.m. (ET) received") stays whole,
    # read before the single-letter rule so its final period is masked too.
    sentence = _CLOSURE_CLOCK_PERIOD.sub(lambda match: match[0].replace(".", "\x00"), sentence)
    sentence = _EDITION_LETTER_PERIOD.sub(lambda match: match[1] + "!", sentence)
    sentence = _SINGLE_LETTER_PERIOD.sub(lambda match: match[1] + "\x00", sentence)
    sentence = _PLACE_ABBREV_PERIOD.sub(lambda match: match[1] + "\x00", sentence)
    sentence = re.sub(r"\b(yrs?)\.(?=\s*(?:old|or|and|of|min|max|\+))", lambda match: match[1] + "\x00", sentence, flags=re.I)
    sentence = _mask_inline_periods(sentence)  # "1.5 hours", "approx. 24 hours"
    qualifier = re.split(r"[.!?]", sentence, maxsplit=1)[0].replace("\x00", ".")
    # A closing delimiter right after the object ends it: outside prose is a
    # separate statement and never a restriction. An apostrophe followed by a
    # word is a possessive that names the group the object belongs to.
    if re.match(r"\s*[\"\u201d)\]]", qualifier):
        return True
    if re.match(r"\s*['\u2019]", qualifier):
        poss = re.match(r"\s*['\u2019](s?)\s+([a-z]+(?:-[a-z]+)*)", qualifier, re.I)
        if not poss:
            return True  # a closing single quote ends the object
        if poss[1]:
            return False  # "'s" after a noun is always a possessive, never a closing quote
        if not noun.endswith("s"):
            return True  # singular nouns do not take a bare-apostrophe possessive
        if _has_unclosed_single_quote(lead):
            # When a single quote opened earlier on the line, a bare apostrophe
            # is a possessive only if the quote closes later on the line before
            # any new single quote opens, and the next token can head a noun phrase.
            if _POSSESSIVE_NON_HEAD.match(poss[2]):
                return True
            after_poss = raw_after_obj[poss.start(2):]
            close_m = _CLOSE_SINGLE_QUOTE.search(after_poss)
            open_m = _OPEN_SINGLE_QUOTE.search(after_poss)
            if close_m and (open_m is None or close_m.start() < open_m.start()):
                return False
            return True
        return False  # unquoted or double-quoted possessive names the group
    if noun in {"entries", "entry", "submissions", "applications"}:
        if re.match(r"\s*(?:by|from)\b", qualifier, re.I):
            return False  # restricted to a submitting group or origin
        return True  # the intake mechanism itself is paused, whatever the stated reason
    # A bare people object closes intake: a colon introducing a separate clause,
    # a semicolon, or a closing quote ends the object, while a genuine eligibility
    # qualifier — before or after the colon — keeps it open.
    # A clock colon ("5:30 pm", "11:59 p.m.") is part of the time, not a break.
    masked = re.sub(r"(?<=\d):(?=\d{2}\b)", "\x01", qualifier)
    before, colon, after = (part.replace("\x01", ":") for part in masked.partition(":"))
    if re.match(r"\s*;", before):
        return True  # semicolon introduces a separate clause ("...; that's a wrap!")
    comma_break = bool(re.match(r"\s*,", before))
    stripped = re.sub(r"^[\s.,;:!)\]'\u2019\u201d\"]+", "", before)
    if stripped:
        # Checked before the colon so "from now on: thanks!" still ends intake,
        # while "from today: residents of Quebec" still names a restricted group.
        if _SEPARATE_CLAUSE_LEAD.match(_replace_address_mid_periods(stripped, "")):
            # "from now on", "with winners announced tomorrow": intake ends for everyone
            return _colon_after_closes(after) if colon else True
        if colon or re.match(r"[(\[{\u201c]", stripped) or _RELATIVE_QUALIFIER.match(stripped):
            return False
        if comma_break and (counted := _counted_fragment_is_eligibility(stripped)) is not None:
            return not counted  # ", at least 18 years (...)" vs ", 50 winners were notified"
        if not comma_break and (
                _QUALIFIER_FRAGMENT.match(stripped)
                or _POST_OBJECT_PARTICIPLE.match(stripped)
                or _is_locative_in(stripped)
                or _DIRECT_THAT_QUALIFIER.match(before)
                or re.match(r"\s*at\s+least\s+\d", stripped, re.I)
                or ((verb := _PAST_STATUS_VERB.match(stripped))
                    and _participle_restricts(verb, stripped))):
            return False  # the attached fragment restricts the group
        if comma_break and _COMMA_ELIGIBILITY_FRAGMENT.match(stripped):
            return False
        return True  # prose outside a closing quote or clause break; the bare object stands
    return _colon_after_closes(after) if colon else True


# "those under 18", "those living outside the US", "those without parental
# consent": a pronoun-headed group description after a colon still states who
# is restricted, unless it is the subject of its own finite clause ("those in
# the draw have been notified").
_PRONOUN_GROUP = re.compile(
    r"\s*those\s+(under|over|aged?|younger|older|living|residing|based|located|from|in|outside|inside"
    r"|within|without|lacking|not)\b", re.I)
# A negated description that names the draw's outcome ("those without a
# prize", "those not among the winners", "those not winning") consoles the
# entrants after a draw, and one that names entry or progress status ("those
# not yet registered", "those without an existing entry", "those not
# shortlisted") turns away newcomers; neither restricts who may enter. A
# consent qualifier ("those without prior parental consent") stays a
# restriction.
_NEGATED_GROUP_LEAD = frozenset(("not", "without", "lacking"))
_DRAW_OUTCOME_WORD = re.compile(
    r"\b(?:win|wins|winning|winners?|won|prizes?|selected|chosen|drawn|picked|lucky"
    r"|registered|registrations?|entered|entry|entries|signed\s+up|sign[-\s]?ups?"
    r"|shortlist(?:ed)?|short[-\s]listed|qualified|finalists?|finals?)\b", re.I)
# A modifier that dates or targets a consent or age restriction by the entry
# itself ("without parental consent for entry", "not 18 at the time of entry",
# "without guardian approval prior to registration") names no entry status
# of the group.
_ENTRY_REFERENCE_NOUN = r"(?:entry|entries|entering|registration|registering|sign[-\s]?ups?|signing\s+up)\b"
_ENTRY_REFERENCE = re.compile(
    r"\b(?:for|at|upon|on|by|before|during|when|prior\s+to|as\s+of)\s+(?:(?:the|their|this|that|your|each|his|her)\s+)?"
    r"(?:(?:time|date|day|point|moment|start|beginning|purposes?)\s+of\s+(?:(?:the|their|this|that|your|each|his|her)\s+)?)?"
    + _ENTRY_REFERENCE_NOUN
    # A coordinated entry noun is the same reference ("at entry or
    # registration", "for registration and entry").
    + r"(?:\s+(?:and/or|or|and|&)\s+" + _ENTRY_REFERENCE_NOUN + r")?"
    # A time noun after it still dates the restriction ("as of the entry
    # date", "at the registration deadline"); any other noun makes the entry
    # a modifier of that noun ("not on the entry list", "not at the
    # registration stage"), an entry status itself.
    r"(?:\s+(?:date|day|time|deadline|period|window)\b"
    r"|(?![-\u2010\u2011]|\s+(?!(?:and|or|but|nor|for|in|on|at|of|to|with|from|by|before|after|during|unless"
    r"|if|as|so|into|until|without|only|is|are|was|were|has|have|had|must|may|can|will|should|who|which|that)\b)\w))",
    re.I)


# A list or pool noun right before the entry reference ("not on the list for
# entry", "not in the queue at the time of entry") names the entry status
# itself, so the reference stays.
_ENTRY_COLLECTION_BEFORE = re.compile(
    r"\b(?:list|lists|roster|rosters|pool|pools|queue|queues|shortlist|lineup|register|waitlist|whitelist|ballot|draw"
    r"|running"
    # A negated admission status ("not approved for entry", "not accepted at
    # registration") is the entry status itself.
    r"|approved|accepted|cleared|admitted|confirmed|validated|verified|processed)\s*$", re.I)
_ENTRY_COLLECTION_REACH = 16
_PARENTAL_APPROVAL_FOLLOW = (
    r"(?!\s+by\s+(?:(?:his\s+or\s+her|her\s+or\s+his|his/her|her/his"
    r"|a|an|their|your|his|her|one['\u2019]s|legal|adult)\s+){0,2}(?:parents?|guardians?)\b)"
)
_ADMISSION_STATUS_TERM = (
    r"(?:(?:approved|accepted|cleared|admitted|confirmed|validated|verified|processed"
    r"|authori[sz]ed|listed|whitelisted|preapproved)\b" + _PARENTAL_APPROVAL_FOLLOW
    + r"(?!\s+(?:id|identification|proof|documentation|consent|approval|permission|age|residence|residency|citizenship)\b)"
    r"|on\s+(?:the\s+)?(?:whitelist|list|roster|ballot)\b|in\s+(?:the\s+)?(?:raffle|draw|pool|queue|running)\b)"
)
_NEGATED_CLAUSE_SPLIT = re.compile(r"\b(?:or|and|nor)\s+(?=(?:not|without|lacking)\b)", re.I)
_NEGATED_CLAUSE_SPLIT_NOT = re.compile(
    r"\b(?:or|and|nor)\s+(?=(?:not|without|lacking)\b|(?:yet\s+)?" + _ADMISSION_STATUS_TERM + r")",
    re.I,
)
_NEGATED_ADMISSION_CLAUSE = re.compile(
    r"\bnot\s+(?:yet\s+)?" + _ADMISSION_STATUS_TERM,
    re.I,
)
_NEGATED_ADMISSION_CLAUSE_HEAD = re.compile(
    r"(?:^\s*(?:not\s+)?|\bnot\s+)(?:yet\s+)?" + _ADMISSION_STATUS_TERM,
    re.I,
)
# Only a consent, identity, age or residence restriction is dated by the
# entry ("without parental consent for entry", "not 18 at the time of
# entry", "not residing in Canada at registration"); any other negated
# status keeps it ("not authorized for entry", "not listed for entry").
_RESTRICTION_HEAD = re.compile(
    # An age is a number opening the negated description ("those not 18") or
    # after an age bound ("not under 18", "at least 18"), never a rank ("not
    # in the top 10", "not in Round 2").
    r"^\s*(?:not\s+)?(?:yet\s+)?\d{1,3}\b|\b(?:under|over|least|than|aged?)\s+\d{1,3}\b"
    r"|\b(?:consent|approval|permission|id|identification|proof|documentation|guardians?|parental|parents?"
    r"|age|aged|old|residing|living|residents?|citizens?|citizenship|located|based|present|domiciled)\b",
    re.I)


def _negated_head(description: str, lead: str = "") -> str:
    """A pronoun group's negated description without an entry reference
    modifier (see ``_ENTRY_REFERENCE``). Runs in O(N) time across clauses."""
    splitter = _NEGATED_CLAUSE_SPLIT_NOT if lead == "not" else _NEGATED_CLAUSE_SPLIT
    admission_re = _NEGATED_ADMISSION_CLAUSE_HEAD if lead == "not" else _NEGATED_ADMISSION_CLAUSE
    clause_starts = [0] + [m.end() for m in splitter.finditer(description)]
    clause_bounds = [(clause_starts[i], clause_starts[i + 1] if i + 1 < len(clause_starts) else len(description))
                     for i in range(len(clause_starts))]
    adm_pos: list[int | None] = []
    res_pos: list[int | None] = []
    for start, end in clause_bounds:
        seg = description[start:end]
        m_adm = admission_re.search(seg)
        adm_pos.append(start + m_adm.start() if m_adm else None)
        m_res = _RESTRICTION_HEAD.search(seg)
        res_pos.append(start + m_res.start() if m_res else None)
    clause_idx = 0

    def strip(match: re.Match) -> str:
        nonlocal clause_idx
        pos = match.start()
        before = description[max(0, pos - _ENTRY_COLLECTION_REACH):pos]
        if _ENTRY_COLLECTION_BEFORE.search(before):
            return match[0]
        while clause_idx + 1 < len(clause_starts) and clause_starts[clause_idx + 1] <= pos:
            clause_idx += 1
        a = adm_pos[clause_idx]
        if a is not None and a < pos:
            return match[0]
        r = res_pos[clause_idx]
        if r is None or r >= pos:
            return match[0]
        return " "
    return _ENTRY_REFERENCE.sub(strip, description)


# An open or obligating predicate after a relative clause ("who registered
# may enter", "who entered are eligible to win", "who entered must provide
# consent", "who signed up are welcome to enter") restates who may enter; a
# capitalized "May" is the month ("who entered in May received prizes").
_RELATIVE_OPEN_ADJECTIVE = frozenset((
    "eligible", "ineligible", "welcome", "able", "allowed", "permitted", "invited", "required", "encouraged"))
_BARE_ADJECTIVE_FOLLOWER = frozenset(("and", "but"))
_OUTCOME_STATUS_PARTICIPLE = frozenset((
    "selected", "chosen", "drawn", "picked", "notified", "contacted", "awarded", "shortlisted"))
_OUTCOME_RECEIPT_ONLY = frozenset((
    "confirmation", "confirmations", "email", "emails", "code", "codes", "coupon", "coupons"))
# A clause opener after a bare adjective needs a subject of its own ("eligible
# because they were invited"); before a participle ("eligible once
# registered may enter") it is the adjective's condition.
_BARE_ADJECTIVE_CLAUSE = frozenset(("because", "since", "as", "when", "while", "once", "after", "before", "if"))
_CLAUSE_SUBJECT = frozenset((
    "they", "we", "he", "she", "it", "you", "i", "their", "the", "a", "an", "our", "his", "her", "your", "its",
    "registration", "entry", "entries"))
_RELATIVE_OPEN_PREDICATE = re.compile(
    r"\b(?:can|could|(?-i:may)|might|will|would|shall|should|must|need|needs|cannot"
    rf"|{'|'.join(_RELATIVE_OPEN_ADJECTIVE)})\b", re.I)
# A determiner or possessive before an open adjective makes it attributive.
_OPEN_ADJECTIVE_DETERMINER = frozenset((
    "the", "a", "an", "any", "all", "some", "these", "those", "this", "that", "their", "our", "your",
    "its", "his", "her", "my", "every", "each", "no"))


def _relative_group_reports_update(remainder: str, verb: str) -> bool:
    """True when the text after a pronoun group's relative clause carries a
    completed update as its main predicate ("were notified by email", "have
    been contacted", "received prizes", "receive a laptop"); an open or
    obligating predicate ("may enter", "are eligible to win", "must provide
    consent") or none keeps the group a restriction. An open predicate after
    the update ("were notified and will receive a laptop") does not; a past
    verb coordinated into the relative clause ("who entered and registered
    may enter") is no update."""
    # A verb or open word inside an embedded clause ("who entered while
    # registration was open may enter again", "when they were eligible were
    # notified", "a draw that was held last year") is neither the update nor
    # a veto; with no clause skipped the whole text is read.
    remainder = _normalize_attached(remainder)
    skipped: list[tuple[int, int, bool]] = []
    main = _scan_attached_main_predicate(remainder, False, verb, False, True, skipped)
    first = main  # the update is the main predicate or follows it
    if main is None:
        if _scan_attached_main_predicate(remainder, False, verb, False, False) is None:
            return False
        skipped, first = [], 0  # no main predicate directly past the clause: read the whole text
    spans = list(_ATTACHED_WORD.finditer(remainder))
    words = [span[0].lower() for span in spans]
    if skipped and skipped[-1][2]:
        # Nothing separates the last skipped clause from the main predicate,
        # so the words between are the clause's own ("while they were eligible").
        skipped[-1] = (skipped[-1][0], spans[main].start(), True)

    def embedded(position: int) -> bool:
        return any(start <= position < end for start, end, _ in skipped)

    # The update is the main predicate itself or follows it; a past verb or
    # auxiliary before it ("who entered while registration was open may
    # enter", "whose guardian has not agreed or formally consented cannot
    # enter") belongs to the relative clause.
    def attributive(index: int) -> bool:
        # A bare "-ed" form after an infinitive claim verb modifies the next
        # noun when a finite predicate follows that noun directly ("eligible
        # to receive shipped prizes may enter again", "shipped gift cards
        # must"); otherwise it is the update ("who entered to win received
        # prizes", "... received prizes that will ship soon", "able to attend
        # received prizes").
        if not (words[index] not in _IRREGULAR_PAST and _is_relative_past(words[index])
                and index >= 2 and words[index - 2] == "to" and words[index - 1] in _PRESENT_CLAIM_VERB):
            return False
        for predicate in range(index + 2, min(index + 4, len(words))):
            if words[predicate] in _ATTACHED_AUX or words[predicate] in _SUBORDINATE_MODAL:
                between = remainder[spans[index].end():spans[predicate].start()]
                return not re.search(r"[^\w\s'\u2019-]|\s-|-\s", between) and not any(
                    word in _ATTACHED_COORDINATOR or word in _ATTACHED_RELATIVE for word in words[index + 1:predicate])
        return False

    def outcome_status(index: int) -> bool:
        # A draw outcome coordinated into the relative clause ("who entered
        # and were selected must reply") is the update even before the main
        # predicate. Negated or prior-experience outcomes ("were not selected",
        # "were never notified", "ever/once/previously won") and entry receipts
        # ("received a confirmation email/code") are not draw outcomes.
        before = index - 1
        while before >= max(0, index - _RESULT_ADVERBS) and (
                words[before] in ("then", "later") or words[before] in _EXPERIENCE_CLAIM_ADVERB
                or _is_result_adverb(words[before])):
            if words[before] in _EXPERIENCE_CLAIM_ADVERB:
                return False
            before -= 1
        if before < 0 or words[before] not in _ATTACHED_COORDINATOR:
            return False
        if words[index] in _PAST_CLAIM_VERB:
            obj_start = index + 1 + (index + 1 < len(words) and words[index + 1] in _PRIZE_OBJECT_LEAD)
            obj_words = words[obj_start:min(index + 1 + _PRIZE_OBJECT_REACH, obj_start + 2)]
            return any(w in _PRIZE_OBJECT_NOUN and w not in _OUTCOME_RECEIPT_ONLY for w in obj_words)
        tail_words = words[index + 1:index + 3]
        if any(w in ("not", "never") for w in tail_words):
            return False
        return (words[index] in _ATTACHED_AUX and _completed_predicate_at(words, index)
                and any(word in _OUTCOME_STATUS_PARTICIPLE for word in tail_words))

    completed_from_outcome = False
    completed = None
    for index, word in enumerate(words):
        pos = spans[index].start()
        if embedded(pos) or attributive(index):
            continue
        if index >= first and (
                _completed_predicate_at(words, index) or _dates_as_past(words, index)
                or (word in _PRESENT_CLAIM_VERB and _prize_object_follows(words, index + 1))):
            completed = pos
            break
        if outcome_status(index):
            completed = pos
            completed_from_outcome = True
            break
    if completed is None:
        return False
    if completed_from_outcome and any(not embedded(m.start()) for m in _RESTRICTIVE_PREDICATE.finditer(remainder)):
        return False
    starts = {span.start(): index for index, span in enumerate(spans)}

    def opens_nothing(position: int) -> bool:
        # An open adjective that modifies a noun of the relative clause ("who
        # submitted the required forms", "who submitted required forms") or
        # states a past condition of it ("who entered and were eligible") is
        # no open predicate of the group.
        index = starts.get(position)
        if index is None or words[index] not in _RELATIVE_OPEN_ADJECTIVE:
            return False
        previous = words[index - 1] if index else verb
        if previous in ("was", "were") or (previous == "been" and index >= 2 and words[index - 2] == "had"):
            return True
        return previous in _OPEN_ADJECTIVE_DETERMINER or (
            previous not in _ATTACHED_AUX and previous not in _COPULA and _is_past_form(previous))

    vetoes = [match.start() for pattern in (_RELATIVE_OPEN_PREDICATE, _RESTRICTIVE_PREDICATE)
              for match in pattern.finditer(remainder)
              if not embedded(match.start()) and not opens_nothing(match.start())]
    if main is not None:
        # An open word only inside the relative clause, before a completed
        # main predicate ("who live there and are eligible because they were
        # invited received prizes", "who are eligible have been notified and
        # must reply"), describes the group the update names; an open
        # predicate in place of the update, or an open adjective taking an
        # infinitive ("who are eligible to receive shipped prizes may enter
        # again"), still restricts.
        def describes_group(position: int) -> bool:
            index = starts.get(position)
            if not (position < spans[main].start() and index is not None
                    and words[index] in _RELATIVE_OPEN_ADJECTIVE):
                return False
            # The adjective stands alone: the main predicate, a coordinator or
            # a clause opener follows it ("who are eligible have been notified").
            if (index + 1 == main or words[index + 1] in _BARE_ADJECTIVE_FOLLOWER
                    or (words[index + 1] in _BARE_ADJECTIVE_CLAUSE and index + 2 < len(words)
                        and words[index + 2] in _CLAUSE_SUBJECT)):
                return True
            # When the adjective opened the relative clause itself ("who are
            # eligible to win received prizes", "who are eligible for the draw
            # were notified and must reply"), it describes the group before a
            # real completed main predicate (auxiliary or claim verb with a
            # prize object), never before a passive/post-nominal participle
            # ("eligible for prizes shipped last week", "invited to the event
            # held last week").
            if index == 0 and (words[1] == "to" or words[1] in _CLAUSE_TAIL_PREPOSITION):
                if completed != spans[main].start():
                    return False
                if (words[main] in _ATTACHED_AUX
                        or (words[main] in (_PAST_CLAIM_VERB | _PRESENT_CLAIM_VERB)
                            and _prize_object_follows(words, main + 1))
                        or (words[main] == "got" and any(
                            w in (_OUTCOME_STATUS_PARTICIPLE | _NOTICE_PARTICIPLE)
                            for w in words[main + 1 : main + 3]))
                        or (words[main] in ("reached", "qualified", "advanced")
                            and any(w in ("final", "finals", "semifinal", "semifinals", "shortlist")
                                    for w in words[main + 1 : main + 5]))):
                    return True
                return False
            return False
        vetoes = [veto for veto in vetoes if not describes_group(veto)]
    return not vetoes or completed < min(vetoes)


_PRONOUN_GROUP_END = re.compile(
    r"\b(?:who|whom|whose|that|which|where|wherever|whereby|when|whenever|because"
    r"|since|if|unless|until|till|while|though|although|whereas|as(?!\s+of\b)"
    r"|we|you|they|he|she|it)\b|[,;(]|\s[-\u2013\u2014]\s", re.I)
_LOCATIVE_GROUP_LEAD = frozenset((
    "living", "residing", "based", "located", "from", "in", "outside", "inside"))
# One more place of a list after a comma or a coordinator: a capitalized name
# of up to four words, optionally after "the" ("the US", "New Zealand").
# A place name runs on past its first word only after a known first word
# ("New Zealand", "South Africa") or into a known last word ("the United
# Kingdom", "the Cayman Islands"); any other capitalized word starts a new
# sentence ("the US Winners were notified").
_PLACE_NAME_FIRST = (
    r"(?:new|north|south|east|west|northern|southern|eastern|western|united|great|saudi|costa|puerto|sri|hong"
    r"|el|san|santa|los|las|st\.?|saint|cape|sierra|papua|trinidad|bosnia|antigua|czech|dominican|ivory"
    r"|central|british|french|american|virgin|isle|rhode)"
)
_PLACE_NAME_LAST = (
    r"(?:islands?|republic|kingdom|states|emirates|territories|territory|coast|rica|rico|lanka|kong|arabia"
    r"|zealand|africa|guinea|leone|city|columbia|scotia|brunswick|ireland|britain|korea|macedonia|sudan)"
)
_PLACE_LIST_ITEM = re.compile(
    r"\s*(?:,\s*(?:(and|or|&)\s+)?|(and|or|&)\s+)(?:the\s+)?"
    r"(?:(?-i:[A-Z])[\w'\u2019-]*(?:\s+(?-i:[A-Z])[\w'\u2019-]*){0,2}?\s+(?=(?-i:[A-Z]))" + _PLACE_NAME_LAST
    + r"\b|(?=(?-i:[A-Z]))" + _PLACE_NAME_FIRST + r"\s+(?-i:[A-Z])[\w'\u2019-]*(?:\s+(?=(?-i:[A-Z]))"
    + _PLACE_NAME_LAST + r")?\b"
    # A word ending in a period ends the item ("the U.S. Winners were
    # notified" starts a new sentence).
    r"|(?-i:[A-Z])[\w.'\u2019-]*(?:\b|(?<=\.)))", re.I)


# A state or province after a city's comma ("Toronto, Ontario", "Austin,
# Texas", "Vancouver, BC") completes one place, unlike any other capitalized
# word ("Canada, Winners were notified").
_REGION_AFTER_CITY = re.compile(
    r",\s*(?:(?-i:(?:A[BKLRZ]|BC|C[AOT]|D[CE]|FL|GA|HI|I[ADLN]|K[SY]|LA|M[ABDEINOST]|N[BCDEHJLMSTUVY]|O[HKNR]"
    r"|P[AEQR]|QC|RI|S[CDK]|T[NX]|UT|V[AT]|W[AIVY]|YT)\b(?!\.?\s*(?-i:[A-Z])[a-z])"
    r"|(?:Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|Florida|Georgia|Hawaii|Idaho"
    r"|Illinois|Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota"
    r"|Mississippi|Missouri|Montana|Nebraska|Nevada|New\s+Hampshire|New\s+Jersey|New\s+Mexico|New\s+York"
    r"|North\s+Carolina|North\s+Dakota|Ohio|Oklahoma|Oregon|Pennsylvania|Rhode\s+Island|South\s+Carolina"
    r"|South\s+Dakota|Tennessee|Texas|Utah|Vermont|Virginia|Washington|West\s+Virginia|Wisconsin|Wyoming"
    r"|Alberta|British\s+Columbia|Manitoba|New\s+Brunswick|Newfoundland(?:\s+and\s+Labrador)?|Nova\s+Scotia"
    r"|Ontario|Prince\s+Edward\s+Island|Quebec|Qu\u00e9bec|Saskatchewan|Yukon|Nunavut"
    r"|Northwest\s+Territories)\b))")


_CLOSING_COMMA_LOWER = re.compile(r",\s*(?=[a-z])")
_COUNTRY_AFTER_REGION = re.compile(
    r",\s*(?:(?:the\s+)?(?:United\s+States(?:\s+of\s+America)?|United\s+Kingdom|U\.S\.A\.?|U\.S\.?|USA|U\.K\.?"
    r"|(?:US|UK)(?!\.?\s*(?-i:[A-Z])[a-z]))"
    r"|Canada|Mexico|Australia|New\s+Zealand|Ireland|France|Germany|Spain|Italy|Japan|India|Brazil)\b"
)
_PLACE_LIST_WINNER_PREDICATE = re.compile(
    r"^\s*(?:are|is)\s+(?:the\s+|our\s+)?(?:(?:grand|first|second|third|top|final|lucky|official|selected|chosen|prize)\s+){0,2}"
    r"(?:winners?|finalists?|recipients?)\b"
    r"(?!\s+(?:of|from)\s+(?!this\b|the\s+(?:current|present)\b))",
    re.I,
)
_PLACE_LIST_CLAIM_PREDICATE = re.compile(
    r"^(?!.{0,80}\b(?:to|when|before)\s+enter(?:ing)?\b)"
    r"\s*(?:must|should|need\s+to|will|have\s+to|can|may)\s+"
    r"(?:(?:claim|redeem|collect)\s+(?:their\s+|the\s+|your\s+|a\s+|an\s+|all\s+)?(?:(?:grand|first|second|third|winning|prize)\s+)?"
    r"(?:prizes?|rewards?|winnings?|codes?|vouchers?|coupons?|gift\s+cards?|cards?|keys?|tickets?|items?|merch(?:andise)?|laptops?|consoles?|bundles?|cash)\b"
    r"|(?:reply|respond|confirm)\s+(?:(?:with|to\s+claim)\s+)?"
    r"(?:their\s+|your\s+|the\s+)?(?:shipping|delivery|mailing|prize|winner|claim|contact|email\s+address|address)\b"
    r"|(?:reply|respond)\s+(?:within|by|before)\b)",
    re.I,
)


def _place_list_end(group: str, comma: int) -> int | None:
    """End of a coordinated list of places whose second item follows the
    comma at ``comma`` ("Canada, the US, and the UK", "Canada, Mexico or the
    US", "Austin, Texas, and Vancouver, BC") or of a city and its region
    (with optional country: "Toronto, Ontario", "Toronto, Ontario, Canada");
    None unless a coordinator joins its last item or a region completes the city."""
    position = comma
    if region := _REGION_AFTER_CITY.match(group, comma):
        position = region.end()
        if country := _COUNTRY_AFTER_REGION.match(group, position):
            position = country.end()
        if not _PLACE_LIST_ITEM.match(group, position):
            return position + (1 if _CLOSING_COMMA_LOWER.match(group, position) else 0)
    while item := _PLACE_LIST_ITEM.match(group, position):
        position = item.end()
        if item_region := _REGION_AFTER_CITY.match(group, position):
            position = item_region.end()
            if item_country := _COUNTRY_AFTER_REGION.match(group, position):
                position = item_country.end()
        if item[1] or item[2]:
            return position + (1 if _CLOSING_COMMA_LOWER.match(group, position) else 0)
    return None


_ADMISSION_AS_PARTICIPLE = frozenset((
    "verified", "approved", "accepted", "cleared", "admitted", "confirmed", "validated",
    "listed", "registered", "selected", "chosen", "identified", "designated", "marked", "recognized",
))


def _colon_after_closes(after: str) -> bool:
    """True when the text after a closure's colon is a separate clause, so the
    bare object stands; False when it continues the eligibility restriction."""
    if _IMPERATIVE_FRAGMENT.match(after) or _COLON_SEPARATE_CLAUSE.match(after):
        return True  # an instruction or discourse clause of its own
    if (counted := _counted_fragment_is_eligibility(after)) is not None:
        return not counted
    if pronoun := _PRONOUN_GROUP.match(after):
        # A relative clause ("those under 18 who have entered") still describes the group.
        # A subordinate clause ("where it is prohibited", "unless a parent has
        # consented", "as shipping is limited" but not "as of today"), a contact
        # clause ("countries we have excluded"), a comma, a semicolon, a
        # parenthesis and a spaced dash also end the description.
        group = after[pronoun.end():]
        end = _PRONOUN_GROUP_END.search(group)
        if (pronoun[1].lower() == "not"
                and _NEGATED_ADMISSION_CLAUSE_HEAD.match(group)
                and not _RESTRICTIVE_PREDICATE.search(group)):
            while end and end[0].lower() == "as":
                prev_word = re.search(r"([a-z]+)\s*$", group[max(0, end.start() - 32):end.start()], re.I)
                if prev_word and prev_word[1].lower() in _ADMISSION_AS_PARTICIPLE:
                    end = _PRONOUN_GROUP_END.search(group, end.end())
                else:
                    break
        listed = None
        if end and end[0] == "," and pronoun[1].lower() in _LOCATIVE_GROUP_LEAD:
            # A coordinated list of places ("those from Canada, the US, and
            # the UK") is one description; the clause ends after it.
            listed = _place_list_end(group, end.start())
            if listed is not None:
                end = _PRONOUN_GROUP_END.search(group, listed)
        description = group[:end.start()] if end else group
        # A capitalized word after the list opens a new sentence ("... and
        # the U.S. Winners were notified"), as after a single place's comma.
        if listed is not None and re.match(r"\s*(?-i:[A-Z])", description[listed:]):
            description = description[:listed]
        if listed is not None and (predicate := description[listed:]).strip():
            # A predicate right after the list closes only as a completed or
            # winner-claim update ("... and the UK have been notified", "... are
            # winners", "... must claim prizes"); a restriction ("... and the UK
            # must be 18") keeps the list a restriction.
            if any(_group_has_finite_predicate(predicate[word.start():])
                   for word in re.finditer(r"\s+\w", predicate)):
                return (
                    _relative_group_reports_update(predicate, "")
                    or bool(_PLACE_LIST_WINNER_PREDICATE.match(predicate))
                    or bool(_PLACE_LIST_CLAIM_PREDICATE.match(predicate))
                )
        if any(_group_has_finite_predicate(description[word.start():])
               for word in re.finditer(r"\s+\w", description)):
            return True
        if pronoun[1].lower() in _NEGATED_GROUP_LEAD and _DRAW_OUTCOME_WORD.search(
                _negated_head(description, pronoun[1].lower())):
            return True  # "those not among the winners", "those not yet registered": no restriction
        # A completed update past the relative clause ("those from Canada who
        # entered were notified by email") closes, read like an attached age
        # group's ("Over 50 who entered received emails").
        if end and end[0].lower() in {"who", "that", "whose"}:
            relative = _AGE_ATTACHED_QUALIFIER.match(group[end.start():])
            if relative and not relative[1] and not relative[2] and not relative[3]:
                remainder = group[end.start() + relative.end():]
                verb = re.search(r"[a-z]+$", relative[0], re.I)
                verb_str = verb[0].lower() if verb else ""
                if verb_str in _RELATIVE_OPEN_ADJECTIVE:
                    past_adj = bool(re.search(r"\b(?:was|were|had\s+been)\s+[a-z]+$", relative[0], re.I))
                    return _relative_group_reports_update(verb_str + remainder, "were" if past_adj else "")
                return _relative_group_reports_update(remainder, verb_str)
        return False
    if _QUALIFIER_FRAGMENT.match(after) or _is_locative_in(after):
        return False  # the fragment after the colon still states the restriction
    group = _RESTRICTED_GROUP.match(after)
    if group:
        if _group_has_finite_predicate(after[group.end():]):
            return True  # the group noun is the subject of its own clause
        return False  # a bare group description continues the restriction
    return True  # the colon introduces a separate clause


def _numeric_tail_is_separate(remainder: str, clock: re.Match | None) -> bool:
    """True when a number after a consumed clock time starts its own numeric
    sentence (a countdown, an entry limit or an ordinary counted clause), so
    the schedule stands; False when it hides a model number inside the same
    date phrase — with or without a clock time."""
    if not clock:
        return False
    if _COUNTDOWN_TAIL.match(remainder):
        return True
    if _ENTRY_LIMIT_TAIL.match(remainder):
        return True
    if _COUNTED_CLAUSE_TAIL.match(remainder):
        return True
    # Anything else after the clock hides a model or product number in the same
    # phrase ("10 AM 4090 GPUs"): only a countdown, entry limit or finite
    # counted clause is a sentence of its own.
    return False


def _consume_post_date_tail(remainder: str) -> tuple[str | None, bool]:
    """Consume an optional clock time and post-clock year after a year-less
    month/day date. Returns (year_or_none, tail_is_valid)."""
    clock = _CLOCK_TIME_TAIL.match(remainder)
    if clock:
        remainder = remainder[clock.end():]
        comma_year = _COMMA_POST_CLOCK_YEAR.match(remainder)
        if comma_year and _MIN_YEAR <= int(comma_year[1]) <= _MAX_YEAR:
            has_closing_comma = bool(comma_year[2])
            plain = remainder.replace("\x03", "").replace("\x04", "")
            if has_closing_comma or not _numeric_tail_is_separate(plain, clock):
                return comma_year[1], True
        remainder = remainder.replace("\x03", "").replace("\x04", "")
        if _numeric_tail_is_separate(remainder, clock):
            return None, True
        post_year = _POST_CLOCK_YEAR.match(remainder)
        if post_year and _MIN_YEAR <= int(post_year[1]) <= _MAX_YEAR:
            after_year = remainder[post_year.end():]
            if (_POST_YEAR_CONTINUATION.match(after_year) or _POST_YEAR_CLAUSE.match(after_year)
                    or _numeric_tail_is_separate(after_year, clock)):
                return post_year[1], True
    else:
        remainder = remainder.replace("\x03", "").replace("\x04", "")
    if re.match(r"\s*\d", remainder) and not _numeric_tail_is_separate(remainder, clock):
        return None, False
    return None, True


# What may follow the fraction of a decimal count for it to count time: an
# optional range end, numeric or written ("1.5 to 2 more days", "1.5 to two
# hours", "between 1.5 and two hours"), unit modifiers and a time unit ("1.5
# hours"). The unit list and the written endpoint ("1.5 to a couple of mos.",
# "1.5 to two and a half hours") are the counted entry parser's own, month
# abbreviations included ("1.5 to two mos."), so the two cannot drift apart.
_DECIMAL_SPAN_TAIL = (
    rf"(?:\s*(?:-{{1,2}}|[\u2013\u2014&])\s*{_TIME_COUNT}\b"
    rf"|\s*(?:and|to|or)\s*\d+(?:\.\d+)?|\s+(?:and|to|or|through|thru)\s+{_TIME_COUNT}\b)?"
    rf"(?:\s*|{_COMPOUND_HYPHEN}){_TIME_UNIT_MOD}{_COUNTED_TIME_UNIT}\b"
)


def _calendar_verdict(text: str, today: date, prefixed: bool) -> bool | None:
    """Compare the latest plausible day; an unrecognized phrase has no verdict.
    True = scheduled (today or later, or no year), False = completed."""
    text = text.replace("\x03", " ").replace("\x04", " ").lower().strip()
    text = re.sub(r"^(?:or\s+(?:about|around)\s+)", "", text)
    text = re.sub(r"^(?:on|by|in)\s+", "", text)
    text = re.sub(r"^(?:or\s+(?:about|around)\s+)", "", text)
    text = re.sub(r"^(?:mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?|r)?|fri(?:day)?"
                  r"|sat(?:urday)?|sun(?:day)?)\b[.,]?\s*", "", text)
    text = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", text)
    text = _COMMA_CLOCK_YEAR_MARK.sub(
        lambda match: f"{match[1]} \x03{match[2]}" + ("\x04" if match[3] else ""), text)
    text = re.sub(r"\b([a-z]+)\.(?=\s)", r"\1", text)
    text = re.sub(r"\bof\b", " ", text)
    # A decimal count before a time unit ("1.5 hours", "1.5-hour") keeps its point; any
    # other period or comma ("December 2.2025") separates words.
    text = re.sub(rf",|\.(?!(?<=\d\.)\d{{1,3}}(?!\d){_DECIMAL_SPAN_TAIL})", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    try:
        if (iso := re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})\b", text)):
            if not _MIN_YEAR <= int(iso[1]) <= _MAX_YEAR:
                return None  # a number outside the policy years is not a date
            return date(*map(int, iso.groups())) >= today
        if (numeric := re.match(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4}|\d{2})\b", text)):
            left, right, year = int(numeric[1]), int(numeric[2]), int(numeric[3])
            year += 2000 if year < 70 else 1900 if year < 100 else 0
            if not _MIN_YEAR <= year <= _MAX_YEAR:
                return None  # a number outside the policy years is not a date
            possibilities = [date(year, month, day) for month, day in ((left, right), (right, left))
                             if 1 <= month <= 12]
            days = [day for day in possibilities if 1 <= day.day <= 31]
            if not days:
                return None  # two invalid readings are not a date; never fabricate December 31
            return max(days) >= today
        month_first = re.match(r"([a-z]+)\b(?: (\d{1,2})\b)?(?: (\d{4})\b)?", text)
        day_first = re.match(r"(\d{1,2}) ([a-z]+)\b(?: (\d{4})\b)?", text)
        if month_first and (month := _MONTHS.get(month_first[1])):
            day, year = month_first[2], month_first[3]
            if year and not _MIN_YEAR <= int(year) <= _MAX_YEAR:
                return None  # a number that is no year, such as a GPU model number
            if day and not 1 <= int(day) <= 31:
                return None  # an out-of-range day token, such as "64 GB"
            if not year:
                year, ok = _consume_post_date_tail(text[month_first.end():])
                if not ok:
                    return None  # an unconsumed number after the date, such as "December 2 980 Ti"
            if not year and not day and not prefixed:
                return None  # a bare month token that is not date-marked, such as modal "may claim"
        elif day_first and (month := _MONTHS.get(day_first[2])):
            day, year = day_first[1], day_first[3]
            if year and not _MIN_YEAR <= int(year) <= _MAX_YEAR:
                return None  # a number that is no year, such as a GPU model number
            if day and not 1 <= int(day) <= 31:
                return None  # an out-of-range day token, such as "64 December"
            if not year:
                year, ok = _consume_post_date_tail(text[day_first.end():])
                if not ok:
                    return None  # an unconsumed number after the month, such as "980 Ti"
        elif (year_only := re.match(r"(\d{4})\b", text)) and _MIN_YEAR <= int(year_only[1]) <= _MAX_YEAR:
            return int(year_only[1]) >= today.year
        else:
            return None
        if not year:
            return True
        if not day:
            return (int(year), month) >= (today.year, today.month)
        return date(int(year), month, int(day)) >= today
    except ValueError:
        return True  # An invalid calendar date cannot establish completion.


def _announcement_is_terminal(tail: str, today: date, *, source: Literal["feed", "search"]) -> bool:
    tail = tail.strip()
    if _SCHEDULED_TAIL.match(tail):
        return False
    working = _VENUE_TAIL.sub("", tail, count=1)
    if _SCHEDULED_TAIL.match(working):
        return False
    prefixed = bool(re.match(r"^(?:on|by|in)\b", working, re.I))
    verdict = _calendar_verdict(working, today, prefixed)
    if verdict is not None:
        return not verdict
    if _AMBIGUOUS_TAIL.match(working):
        return source == "search"
    return True


def _first_sentence(tail: str) -> str:
    """Stop the announced tail at its own sentence; date abbreviations keep
    their periods so "Sept. 10" is read whole, and so do the periods inside a
    dotted clock time so "10 a.m. ET" is read whole, and so do a decimal point
    and a hedge abbreviation ("1.5 hours", "approx. 24 hours")."""
    masked = _ABBREV_PERIOD.sub(lambda match: match[1] + "\x00", tail)
    masked = _CLOCK_ABBREV_PERIOD.sub(lambda match: match[0].replace(".", "\x00"), masked)
    masked = _mask_inline_periods(masked)  # "1.5 hours", "approx. 24 hours"
    return _SENTENCE_END.split(masked, maxsplit=1)[0].replace("\x00", ".")


def terminal_discovery_reason(title: str, summary: str, *, now: datetime,
                              source: Literal["feed", "search"]
                              ) -> Literal["closed", "winner-result"] | None:
    """Give explicit closure precedence, then a completed winner announcement.
    Scheduled or ambiguous announcements leave the decision to each reader's
    admission rules; an announced tail never reaches past its visible line."""
    today = now.date()
    text = title + "\n" + summary
    for closed in _TERMINAL_CLOSURE.finditer(text):
        line_start = text.rfind("\n", 0, closed.start()) + 1
        line_end = text.find("\n", closed.end())
        line_tail = text[closed.end():] if line_end == -1 else text[closed.end():line_end]
        if _closure_complement(closed[0], line_tail, text[line_start:closed.start()]):
            return "closed"
    if _WINNER_RESULT.search(text):
        return "winner-result"
    for announced in _ANNOUNCED.finditer(text):
        line_end = text.find("\n", announced.end())
        limit = announced.end() + 192
        if line_end != -1:
            limit = min(limit, line_end)
        tail = _first_sentence(text[announced.end():limit])
        if _announcement_is_terminal(tail, today, source=source):
            return "winner-result"
    return None


def classify_nvidia_entry(entry: FeedEntry, *, now: datetime) -> FeedDiscoveryDecision:
    """Admit explicit hardware entry invitations from this feed's metadata only.

    This is discovery admission, never verification or proof that entry is open.
    Embedded HTML is reduced to visible evidence; no embedded link is consumed.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must include a timezone")
    try:
        reference = urlsplit(canonical_url(entry.url))
    except ValueError:
        return FeedDiscoveryDecision("unsupported-reference")
    if (reference.scheme, reference.netloc) != ("https", "blogs.nvidia.com"):
        return FeedDiscoveryDecision("unsupported-reference")

    title = visible(entry.title[:1000])
    summary = visible(entry.summary[:16000])
    reason = terminal_discovery_reason(title, summary, now=now, source="feed")
    if reason:
        return FeedDiscoveryDecision(reason)
    text = title + "\n" + summary

    hardware = re.compile(r"\b(?:gpus?|graphics\s+cards?|laptops?|computers?|(?:gaming\s+)?pcs?"
                          r"|monitors?|keyboards?|headphones|earbuds|tablets?|phones?|cameras?|consoles?"
                          r"|geforce(?!\s+now\b)|rtx|gtx|founders\s+edition|dgx|jetson|workstations?|desktops?|notebooks?)\b"
                          r"(?![-\s]+(?:powered|performance|games?|keys?|codes?|software|credits?|bundles?)\b)", re.I)
    direct = re.compile(r"\benter\s+(?:(?:now|today|below)\s+)?(?:to\s+win|for\s+a\s+chance\s+to\s+win)"
                        r"\s+([^.!?\n]{1,160})", re.I)
    # Imperative entry actions: "Create a plug-in for a chance to win ...".
    chance = re.compile(r"\b(?:enter|submit|create|share|post|upload|register|build|design|show)\b[^.!?\n]{0,120}?"
                        r"\bfor\s+a\s+chance\s+to\s+win\s+([^.!?\n]{1,160})", re.I)
    invitation = re.compile(r"\b(?:enter\s+(?:now|today|below)|submit\s+your\s+entry|entries\s+are\s+open)\b", re.I)

    def negated(clause, match):
        # Negate this invitation, not unrelated advice such as "do not miss".
        return re.search(r"\b(?:do\s+not|cannot|never|must\s+not|should\s+not|will\s+not|(?:can|may)\s+no\s+longer"
                         r"|no\s+longer|(?:don|can|won|shouldn|mustn)['\u2019]?t)\s*$",
                         clause[:match.start()], re.I) is not None

    admitted = False
    for clause in re.split(r"[.!?\n]+", text):
        if re.search(r"\b(?:last\s+(?:year|month)|previously|used\s+to|could\s+enter|were\s+able\s+to\s+enter)\b",
                     clause, re.I):
            continue
        match = direct.search(clause) or chance.search(clause)
        if match and not negated(clause, match):
            prize = match.group(1)
            noun = hardware.search(prize)
            # A GPU used to play a prize game is not itself the prize.
            if noun and not re.search(r"\b(?:on|using|with|about|games?|software|credits?|keys?)\b",
                                      prize[:noun.end()], re.I):
                admitted = True
        entry_call = re.search(r"\b(?:submit\s+your\s+entry|entries\s+are\s+open)\b"
                               r"|\benter\s+(?:now|today|below)\s*$", clause, re.I)
        if (re.search(r"\b(?:giveaway|sweepstakes)\b", clause, re.I)
                and entry_call and not negated(clause, entry_call) and hardware.search(clause)):
            admitted = True
        elif (entry_call and not negated(clause, entry_call) and not re.search(r"[a-z]", clause[:entry_call.start()], re.I)
                and re.search(r"\b(?:giveaway|sweepstakes)\b", title, re.I) and hardware.search(title)):
            # A standalone call to action ("Enter now.") under a hardware giveaway title.
            admitted = True
        if admitted:
            break
    if not admitted:
        return FeedDiscoveryDecision("uncertain" if direct.search(text) or chance.search(text) or invitation.search(text)
                                     else "not-entry-announcement")

    candidate = extract_candidate(entry.url, f"<h1>{escape(title)}</h1><p>{escape(summary)}</p>")
    if candidate.deadline is not None and candidate.deadline <= now:
        return FeedDiscoveryDecision("expired")
    # A plain "Official Rules" label in an excerpt is not a rules document.
    candidate.rules_url = None
    candidate.category = "electronics"
    # The feed carries no entry allowance; "single" is only the model default.
    candidate.entry_limit = None
    candidate.observed_at = now
    candidate.source_urls = sorted({entry.url, NVIDIA_FEED_URL})
    candidate.extraction_notes.append(
        "Feed metadata only; article and official rules were not fetched. Current entry availability is unverified")
    if entry.published_at is not None:
        candidate.extraction_notes.append(
            f"Feed publication: {entry.published_at.isoformat()} (not an entry deadline)")
    return FeedDiscoveryDecision("entry-announcement", candidate)
