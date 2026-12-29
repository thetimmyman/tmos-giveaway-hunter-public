"""Narrow observations to compare with a source. No observation grants consent."""

import re

from .timing import opening_date


_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
_STATE_NAMES = {name.casefold(): code for code, name in _STATES.items()}


def region_key(region: str, country: str | None) -> str:
    key = region.strip().casefold()
    return _STATE_NAMES.get(key, key.upper()) if country == "US" else key


def state_lists(text: str) -> tuple[list[str], list[str]]:
    """Only literal lists, never infer coverage from a sponsor address."""
    included, excluded = [], []
    for match in re.finditer(
        r"\b(?:(open\s+(?:only\s+)?to\s+(?:legal\s+)?residents\s+of)|"
        r"not\s+open\s+to\s+(?:legal\s+)?residents\s+of|void\s+in|"
        r"(?:excluding|except)(?:\s+(?:legal\s+)?residents\s+of)?)\s+"
        r"(?:the\s+states?\s+of\s+)?([^.;\n]{1,600})(?=[.;\n]|$)", text, re.I,
    ):
        literal = re.sub(r",?\s+and\s+where\s+prohibited$", "", match[2].strip(), flags=re.I)
        items = re.split(r"\s*(?:,\s*(?:and\s+)?|\s+and\s+|&)\s*", literal, flags=re.I)
        codes = [item if item in _STATES else _STATE_NAMES.get(item.casefold()) for item in items]
        if all(codes) and not (codes == ["GA"] and literal.casefold() == "georgia"):
            (included if match[1] else excluded).extend(codes)
    return list(dict.fromkeys(included)), list(dict.fromkeys(excluded))


_FREE = re.compile(
    r"\b(?:no\s+(?:purchase|payment)(?:\s+or\s+(?:purchase|payment))?\s+(?:is\s+)?"
    r"|(?:purchase|payment)\s+is\s+not\s+)(?:required|necessary)\b", re.I)


def affirmative(text: str, pattern: str) -> bool:
    for match in re.finditer(pattern, text, re.I):
        before = text[max(0, match.start() - 40):match.start()]
        if not re.search(r"\b(?:no|not|without|never|don['’]t|excluding|except|ineligible)\s+(?:an?\s+)?$",
                         before, re.I):
            return True
    return False


def required_purchase(text: str) -> bool:
    return affirmative(
        _FREE.sub(" ", text),
        r"\b(?:(?:purchase|payment|entry\s+fee|processing\s+fee)\s+(?:is\s+)?(?:required|necessary)"
        r"|must\s+(?:buy|purchase)|pay\s+(?:an?\s+)?(?:entry|processing)\s+fee"
        r"|pay\s+(?:\$\s*\d+(?:\.\d+)?\s+)?to\s+(?:enter|participate))\b",
    )


def sensitive_requests(text: str) -> list[str]:
    requests = []
    for label in ("social security number", "SSN", "credit card number", "bank account number"):
        if re.search(rf"\b(?:must\s+(?:provide|supply|enter)\s+(?:your\s+)?{label}\s+to\s+enter"
                     rf"|{label}\s+(?:is\s+)?required\s+to\s+enter)\b", text, re.I):
            requests.append(label)
    return requests


def _restriction(text: str, subject: str) -> str:
    if re.search(rf"\b(?:{subject})\b[^.!?\n]{{0,70}}\b"
                 r"(?:(?<!not )(?:prohibited|forbidden)|not (?:permitted|allowed|accepted)"
                 r"|will be (?:void|disqualified|rejected))\b", text, re.I):
        return "prohibited"
    if re.search(rf"\bno\s+(?:{subject})\s+entr(?:y|ies)\b", text, re.I):
        return "prohibited"
    return "unknown"


def rule_signals(text: str) -> dict:
    """Only source text counts. A free alternative need not be an online method."""
    begins = opening_date(text)
    marketing = r"(?:newsletter|(?:promotional|marketing)\s+(?:e-?mails?|messages?))"
    optional = re.search(rf"\b{marketing}\b[^.!?\n]{{0,40}}\b(?:optional|not required)\b", text, re.I)
    required = affirmative(text, rf"\b(?:must|required to)\s+(?:subscribe|sign up|opt[- ]in)[^.!?\n]{{0,50}}\b{marketing}\b"
                                 rf"|\b{marketing}\s+(?:subscription|opt[- ]in)\s+(?:is\s+)?required\b")
    free = _FREE.search(text)
    online = re.search(r"\b(?:enter\s+online|online\s+(?:entry|entry\s+form)|online\s+entries)\b", text, re.I)
    mail = re.search(r"\b(?:mail-in\s+entr(?:y|ies)|enter\s+by\s+mail|mail\s+(?:a|an|your)\s+"
                     r"(?:handwritten\s+)?(?:postcard|entry|index\s+card))\b", text, re.I)
    return {
        "start": begins.instant.isoformat() if begins.instant else None,
        "purchase": ("required" if required_purchase(text) else "no purchase required" if free else "unknown"),
        "route": ("online and mail mentioned" if online and mail else "online mentioned" if online
                  else "mail mentioned" if mail else "unknown"),
        "marketing": ("conflicting" if optional and required else "required" if required
                      else "optional" if optional else "unknown"),
        "automation": _restriction(text, r"automated|automatic|bot[s]?|robotic|scripts?|macros?"),
        "third_party": _restriction(text, r"third[- ]part(?:y|ies)"),
    }
