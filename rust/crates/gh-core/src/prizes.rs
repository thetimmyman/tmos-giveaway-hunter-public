//! Prize words for discovery and preference matching, never evidence of value.

use std::sync::LazyLock;

use fancy_regex::Regex as FancyRegex;
use regex::Regex;
use url::Url;

pub const PRIZE_CATEGORIES: &[&str] = &[
    "computers",
    "gpus",
    "monitors",
    "peripherals",
    "audio",
    "networking",
    "storage",
    "gaming",
    "electronics",
    "cash",
    "gift-cards",
    "vehicles",
    "travel",
    "events",
    "pets",
    "home",
];

const WORDS: &[(&str, &str)] = &[
    (
        "computers",
        r"laptops?|computers?|(?:gaming\s+)?pcs?|macbooks?|chromebooks?",
    ),
    ("gpus", r"gpus?|graphics\s+cards?|rtx\s*\d{4}"),
    ("monitors", r"monitors?"),
    (
        "peripherals",
        r"keyboards?|(?:gaming|wireless)\s+(?:mouse|mice)",
    ),
    (
        "audio",
        r"headphones|earbuds|headsets?|(?:wireless|bluetooth)\s+speakers?",
    ),
    ("networking", r"routers?|mesh\s+wi[- ]?fi\s+systems?"),
    (
        "storage",
        r"ssds?|hard\s+drives?|solid[- ]state\s+drives?|portable\s+drives?",
    ),
    (
        "gaming",
        r"consoles?|playstation|ps5|xbox|nintendo\s+switch|gaming\s+gear",
    ),
    (
        "electronics",
        r"tablets?|(?:smart|i)?phones?|ipads?|cameras?|televisions?|tvs?",
    ),
    ("cash", r"cash(?!\s+back)"),
    ("gift-cards", r"gift\s*cards?|prepaid\s+cards?"),
    (
        "vehicles",
        r"bicycles?|bikes?|cars?|trucks?|pickups?|suvs?|vehicles?|motorcycles?|rvs?",
    ),
    (
        "travel",
        r"trips?|vacations?|getaways?|cruises?|ski\s+pass(?:es)?|hotel\s+stays?|flights?",
    ),
    (
        "events",
        r"(?:concert|game|festival|super\s+bowl|season)\s+tickets?|tickets?\s+to",
    ),
    ("pets", r"(?:cat|dog|pet)\s+(?:food|supplies|treats|toys)"),
    (
        "home",
        r"(?:dream|new|vacation)\s+home|home\s+(?:credit|makeover|renovation)",
    ),
];

static PRIZE_RE: LazyLock<FancyRegex> = LazyLock::new(|| {
    let body = WORDS
        .iter()
        .map(|(key, pat)| format!("(?P<{}>{})", key.replace('-', "_"), pat))
        .collect::<Vec<_>>()
        .join("|");
    let full = format!(
        r"(?i)\b(?:{})\b(?![-\s]+(?:powered|performance|games?|game\s+keys?|software)\b)",
        body
    );
    FancyRegex::new(&full).expect("valid prize regex")
});

static AMOUNT_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\$\s*\d[\d,]*(?:\.\d\d)?").expect("valid amount regex"));

static LISTING_TITLE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\b(?:how\s+to\s+(?:run|create|host)\s+(?:an?\s+)?(?:giveaway|contest|sweepstakes)|(?:giveaway|contest|sweepstakes)\s+(?:examples|templates|directory|listings)|(?:giveaways|sweepstakes|instant\s+win\s+games)\b.{0,40}\bupdated\s+daily|(?:\d+\+?\s+)?(?:food\s+)?deals\s+near\s+me|giveaways\s+to\s+enter\s+ideas)\b",
    )
    .expect("valid listing regex")
});

/// Find an explicit prize noun or dollar amount in an entry invitation.
pub fn has_prize_match(text: &str) -> bool {
    PRIZE_RE.is_match(text).unwrap_or(false) || AMOUNT_RE.is_match(text)
}

fn find_prize_category(text: &str) -> Option<String> {
    let caps = PRIZE_RE.captures(text).ok()??;
    for (key, _) in WORDS {
        let group = key.replace('-', "_");
        if caps.name(&group).is_some() {
            return Some((*key).to_string());
        }
    }
    None
}

/// Prefer the actual prize over incidental words in the campaign name.
pub fn prize_category(description: &str, title: &str) -> String {
    find_prize_category(description)
        .or_else(|| find_prize_category(title))
        .unwrap_or_else(|| "unknown".to_string())
}

/// An idea board, how-to or collection is not an individual draw.
pub fn listing_only(url_str: &str, title: &str) -> bool {
    let parsed = Url::parse(url_str).ok();
    let host = parsed
        .as_ref()
        .and_then(|u| u.host_str())
        .unwrap_or("")
        .trim_end_matches('.')
        .to_lowercase();
    if host == "pinterest.com" || host.ends_with(".pinterest.com") {
        return true;
    }
    if let Some(ref u) = parsed {
        let last_seg = u
            .path()
            .trim_end_matches('/')
            .to_lowercase()
            .rsplit('/')
            .next()
            .unwrap_or("")
            .to_string();
        if matches!(last_seg.as_str(), "winners" | "past-winners" | "winners-list") {
            return true;
        }
    }
    LISTING_TITLE_RE.is_match(title)
}
