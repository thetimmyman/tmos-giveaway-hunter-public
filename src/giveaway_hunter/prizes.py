"""Prize words for discovery and preference matching, never evidence of value."""

import re
from urllib.parse import urlsplit


_WORDS = {
    "computers": r"laptops?|computers?|(?:gaming\s+)?pcs?|macbooks?|chromebooks?",
    "gpus": r"gpus?|graphics\s+cards?|rtx\s*\d{4}",
    "monitors": r"monitors?",
    "peripherals": r"keyboards?|(?:gaming|wireless)\s+(?:mouse|mice)",
    "audio": r"headphones|earbuds|headsets?|(?:wireless|bluetooth)\s+speakers?",
    "networking": r"routers?|mesh\s+wi[- ]?fi\s+systems?",
    "storage": r"ssds?|hard\s+drives?|solid[- ]state\s+drives?|portable\s+drives?",
    "gaming": r"consoles?|playstation|ps5|xbox|nintendo\s+switch|gaming\s+gear",
    "electronics": r"tablets?|(?:smart|i)?phones?|ipads?|cameras?|televisions?|tvs?",
    "cash": r"cash(?!\s+back)",
    "gift-cards": r"gift\s*cards?|prepaid\s+cards?",
    "vehicles": r"bicycles?|bikes?|cars?|trucks?|pickups?|suvs?|vehicles?|motorcycles?|rvs?",
    "travel": r"trips?|vacations?|getaways?|cruises?|ski\s+pass(?:es)?|hotel\s+stays?|flights?",
    "events": r"(?:concert|game|festival|super\s+bowl|season)\s+tickets?|tickets?\s+to",
    "pets": r"(?:cat|dog|pet)\s+(?:food|supplies|treats|toys)",
    "home": r"(?:dream|new|vacation)\s+home|home\s+(?:credit|makeover|renovation)",
}
PRIZE_CATEGORIES = tuple(_WORDS)
_PRIZE = re.compile(
    r"\b(?:" + "|".join(f"(?P<{key.replace('-', '_')}>{pattern})" for key, pattern in _WORDS.items())
    + r")\b(?![-\s]+(?:powered|performance|games?|game\s+keys?|software)\b)", re.I,
)
_AMOUNT = re.compile(r"\$\s*\d[\d,]*(?:\.\d\d)?")


def prize_match(text: str) -> re.Match | None:
    """Find an explicit prize noun or dollar amount in an entry invitation."""
    return _PRIZE.search(text) or _AMOUNT.search(text)


def prize_category(description: str, title: str) -> str:
    """Prefer the actual prize over incidental words in the campaign name."""
    match = _PRIZE.search(description) or _PRIZE.search(title)
    return match.lastgroup.replace("_", "-") if match else "unknown"


def listing_only(url: str, title: str) -> bool:
    """An idea board, how-to or collection is not an individual draw."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").rstrip(".").lower()
    return (host == "pinterest.com" or host.endswith(".pinterest.com")
            or parsed.path.rstrip("/").lower().rsplit("/", 1)[-1] in {"winners", "past-winners", "winners-list"}
            or bool(re.search(
                r"\b(?:how\s+to\s+(?:run|create|host)\s+(?:an?\s+)?(?:giveaway|contest|sweepstakes)"
                r"|(?:giveaway|contest|sweepstakes)\s+(?:examples|templates|directory|listings)"
                r"|(?:giveaways|sweepstakes|instant\s+win\s+games)\b.{0,40}\bupdated\s+daily"
                r"|(?:\d+\+?\s+)?(?:food\s+)?deals\s+near\s+me"
                r"|giveaways\s+to\s+enter\s+ideas)\b", title, re.I)))
