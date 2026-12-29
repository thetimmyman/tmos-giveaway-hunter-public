//! Narrow observations to compare with a source. No observation grants consent.

use std::collections::{HashMap, HashSet};
use std::sync::LazyLock;

use fancy_regex::Regex as FancyRegex;
use regex::Regex;
use serde::{Deserialize, Serialize};

use crate::models::python_utc_isoformat;
use crate::timing::opening_date;

const US_STATES: &[(&str, &str)] = &[
    ("AL", "Alabama"),
    ("AK", "Alaska"),
    ("AZ", "Arizona"),
    ("AR", "Arkansas"),
    ("CA", "California"),
    ("CO", "Colorado"),
    ("CT", "Connecticut"),
    ("DE", "Delaware"),
    ("DC", "District of Columbia"),
    ("FL", "Florida"),
    ("GA", "Georgia"),
    ("HI", "Hawaii"),
    ("ID", "Idaho"),
    ("IL", "Illinois"),
    ("IN", "Indiana"),
    ("IA", "Iowa"),
    ("KS", "Kansas"),
    ("KY", "Kentucky"),
    ("LA", "Louisiana"),
    ("ME", "Maine"),
    ("MD", "Maryland"),
    ("MA", "Massachusetts"),
    ("MI", "Michigan"),
    ("MN", "Minnesota"),
    ("MS", "Mississippi"),
    ("MO", "Missouri"),
    ("MT", "Montana"),
    ("NE", "Nebraska"),
    ("NV", "Nevada"),
    ("NH", "New Hampshire"),
    ("NJ", "New Jersey"),
    ("NM", "New Mexico"),
    ("NY", "New York"),
    ("NC", "North Carolina"),
    ("ND", "North Dakota"),
    ("OH", "Ohio"),
    ("OK", "Oklahoma"),
    ("OR", "Oregon"),
    ("PA", "Pennsylvania"),
    ("RI", "Rhode Island"),
    ("SC", "South Carolina"),
    ("SD", "South Dakota"),
    ("TN", "Tennessee"),
    ("TX", "Texas"),
    ("UT", "Utah"),
    ("VT", "Vermont"),
    ("VA", "Virginia"),
    ("WA", "Washington"),
    ("WV", "West Virginia"),
    ("WI", "Wisconsin"),
    ("WY", "Wyoming"),
];

static STATE_CODES: LazyLock<HashSet<&'static str>> =
    LazyLock::new(|| US_STATES.iter().map(|(code, _)| *code).collect());

static STATE_NAMES: LazyLock<HashMap<String, &'static str>> = LazyLock::new(|| {
    US_STATES
        .iter()
        .map(|(code, name)| (name.to_lowercase(), *code))
        .collect()
});

static STATE_LIST_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\b(?:(open\s+(?:only\s+)?to\s+(?:legal\s+)?residents\s+of)|not\s+open\s+to\s+(?:legal\s+)?residents\s+of|void\s+in|(?:excluding|except)(?:\s+(?:legal\s+)?residents\s+of)?)\s+(?:the\s+states?\s+of\s+)?([^.;\n]{1,600})",
    )
    .expect("valid state list regex")
});

static WHERE_PROHIBITED_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i),?\s+and\s+where\s+prohibited$").expect("valid where prohibited regex")
});

static LIST_SPLIT_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\s*(?:,\s*(?:and\s+)?|\s+and\s+|&)\s*").expect("valid list split regex")
});

static FREE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\b(?:no\s+(?:purchase|payment)(?:\s+or\s+(?:purchase|payment))?\s+(?:is\s+)?|(?:purchase|payment)\s+is\s+not\s+)(?:required|necessary)\b",
    )
    .expect("valid free regex")
});

static NEGATION_BEFORE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:no|not|without|never|don['’]t|excluding|except|ineligible)\s+(?:an?\s+)?$")
        .expect("valid negation regex")
});

static REQUIRED_PURCHASE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\b(?:(?:purchase|payment|entry\s+fee|processing\s+fee)\s+(?:is\s+)?(?:required|necessary)|must\s+(?:buy|purchase)|pay\s+(?:an?\s+)?(?:entry|processing)\s+fee|pay\s+(?:\$\s*\d+(?:\.\d+)?\s+)?to\s+(?:enter|participate))\b",
    )
    .expect("valid required purchase regex")
});

static MARKETING_OPTIONAL_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\b(?:newsletter|(?:promotional|marketing)\s+(?:e-?mails?|messages?))\b[^.!?\n]{0,40}\b(?:optional|not required)\b",
    )
    .expect("valid marketing optional regex")
});

static MARKETING_REQUIRED_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\b(?:must|required to)\s+(?:subscribe|sign up|opt[- ]in)[^.!?\n]{0,50}\b(?:newsletter|(?:promotional|marketing)\s+(?:e-?mails?|messages?))\b|\b(?:newsletter|(?:promotional|marketing)\s+(?:e-?mails?|messages?))\s+(?:subscription|opt[- ]in)\s+(?:is\s+)?required\b",
    )
    .expect("valid marketing required regex")
});

static ONLINE_ROUTE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:enter\s+online|online\s+(?:entry|entry\s+form)|online\s+entries)\b")
        .expect("valid online regex")
});

static MAIL_ROUTE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\b(?:mail-in\s+entr(?:y|ies)|enter\s+by\s+mail|mail\s+(?:a|an|your)\s+(?:handwritten\s+)?(?:postcard|entry|index\s+card))\b",
    )
    .expect("valid mail regex")
});

static AUTOMATION_RESTRICT_RE: LazyLock<FancyRegex> = LazyLock::new(|| {
    FancyRegex::new(
        r"(?i)\b(?:automated|automatic|bot[s]?|robotic|scripts?|macros?)\b[^.!?\n]{0,70}\b(?:(?<!not )(?:prohibited|forbidden)|not (?:permitted|allowed|accepted)|will be (?:void|disqualified|rejected))\b",
    )
    .expect("valid automation restrict regex")
});

static AUTOMATION_NO_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\bno\s+(?:automated|automatic|bot[s]?|robotic|scripts?|macros?)\s+entr(?:y|ies)\b")
        .expect("valid automation no regex")
});

static THIRD_PARTY_RESTRICT_RE: LazyLock<FancyRegex> = LazyLock::new(|| {
    FancyRegex::new(
        r"(?i)\b(?:third[- ]part(?:y|ies))\b[^.!?\n]{0,70}\b(?:(?<!not )(?:prohibited|forbidden)|not (?:permitted|allowed|accepted)|will be (?:void|disqualified|rejected))\b",
    )
    .expect("valid third-party restrict regex")
});

static THIRD_PARTY_NO_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\bno\s+(?:third[- ]part(?:y|ies))\s+entr(?:y|ies)\b")
        .expect("valid third-party no regex")
});

static SENSITIVE_REQUEST_PATTERNS: LazyLock<Vec<(&'static str, Regex)>> = LazyLock::new(|| {
    [
        "social security number",
        "SSN",
        "credit card number",
        "bank account number",
    ]
    .into_iter()
    .map(|label| {
        let escaped = regex::escape(label);
        let pat = format!(
            r"(?i)\b(?:must\s+(?:provide|supply|enter)\s+(?:your\s+)?{escaped}\s+to\s+enter|{escaped}\s+(?:is\s+)?required\s+to\s+enter)\b"
        );
        (label, Regex::new(&pat).expect("valid sensitive request regex"))
    })
    .collect()
});

pub fn region_key(region: &str, country: Option<&str>) -> String {
    let key = region.trim().to_lowercase();
    if country == Some("US") {
        STATE_NAMES
            .get(&key)
            .map(|c| (*c).to_string())
            .unwrap_or_else(|| key.to_uppercase())
    } else {
        key
    }
}

/// Only literal lists, never infer coverage from a sponsor address.
pub fn state_lists(text: &str) -> (Vec<String>, Vec<String>) {
    let mut included = Vec::new();
    let mut excluded = Vec::new();
    for caps in STATE_LIST_RE.captures_iter(text) {
        let Some(list_m) = caps.get(2) else {
            continue;
        };
        // Enforce lookahead `(?=[.;\n]|$)`
        let after = &text[list_m.end()..];
        if !after.is_empty() && !after.starts_with(['.', ';', '\n']) {
            continue;
        }
        let trimmed = list_m.as_str().trim();
        let literal = WHERE_PROHIBITED_RE.replace(trimmed, "");
        let items: Vec<&str> = LIST_SPLIT_RE.split(&literal).collect();
        let mut codes: Vec<String> = Vec::with_capacity(items.len());
        let mut all_valid = !items.is_empty();
        for item in items {
            if STATE_CODES.contains(item) {
                codes.push(item.to_string());
            } else if let Some(&code) = STATE_NAMES.get(&item.to_lowercase()) {
                codes.push(code.to_string());
            } else {
                all_valid = false;
                break;
            }
        }
        if all_valid && !(codes.len() == 1 && codes[0] == "GA" && literal.eq_ignore_ascii_case("georgia")) {
            let target = if caps.get(1).is_some() {
                &mut included
            } else {
                &mut excluded
            };
            target.extend(codes);
        }
    }
    (dedup_preserve_order(included), dedup_preserve_order(excluded))
}

fn dedup_preserve_order(items: Vec<String>) -> Vec<String> {
    let mut seen = HashSet::new();
    items
        .into_iter()
        .filter(|item| seen.insert(item.clone()))
        .collect()
}

fn slice_before_chars(text: &str, byte_end: usize, max_chars: usize) -> &str {
    let prefix = &text[..byte_end];
    let start = prefix
        .char_indices()
        .rev()
        .nth(max_chars.saturating_sub(1))
        .map(|(idx, _)| idx)
        .unwrap_or(0);
    &prefix[start..]
}

pub fn affirmative_re(text: &str, re: &Regex) -> bool {
    for m in re.find_iter(text) {
        let before = slice_before_chars(text, m.start(), 40);
        if !NEGATION_BEFORE_RE.is_match(before) {
            return true;
        }
    }
    false
}

pub fn affirmative(text: &str, pattern: &str) -> bool {
    let pat = format!("(?i){pattern}");
    let Ok(re) = Regex::new(&pat) else {
        return false;
    };
    affirmative_re(text, &re)
}

pub fn required_purchase(text: &str) -> bool {
    let cleaned = FREE_RE.replace_all(text, " ");
    affirmative_re(&cleaned, &REQUIRED_PURCHASE_RE)
}

pub fn sensitive_requests(text: &str) -> Vec<String> {
    let mut requests = Vec::new();
    for (label, re) in SENSITIVE_REQUEST_PATTERNS.iter() {
        if re.is_match(text) {
            requests.push((*label).to_string());
        }
    }
    requests
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RuleSignals {
    pub start: Option<String>,
    pub purchase: String,
    pub route: String,
    pub marketing: String,
    pub automation: String,
    pub third_party: String,
}

/// Only source text counts. A free alternative need not be an online method.
pub fn rule_signals(text: &str) -> RuleSignals {
    let begins = opening_date(text);
    let optional = MARKETING_OPTIONAL_RE.is_match(text);
    let required = affirmative_re(text, &MARKETING_REQUIRED_RE);
    let free = FREE_RE.is_match(text);
    let online = ONLINE_ROUTE_RE.is_match(text);
    let mail = MAIL_ROUTE_RE.is_match(text);

    let automation = if AUTOMATION_RESTRICT_RE.is_match(text).unwrap_or(false)
        || AUTOMATION_NO_RE.is_match(text)
    {
        "prohibited"
    } else {
        "unknown"
    };
    let third_party = if THIRD_PARTY_RESTRICT_RE.is_match(text).unwrap_or(false)
        || THIRD_PARTY_NO_RE.is_match(text)
    {
        "prohibited"
    } else {
        "unknown"
    };

    RuleSignals {
        start: begins.instant.map(python_utc_isoformat),
        purchase: if required_purchase(text) {
            "required"
        } else if free {
            "no purchase required"
        } else {
            "unknown"
        }
        .to_string(),
        route: if online && mail {
            "online and mail mentioned"
        } else if online {
            "online mentioned"
        } else if mail {
            "mail mentioned"
        } else {
            "unknown"
        }
        .to_string(),
        marketing: if optional && required {
            "conflicting"
        } else if required {
            "required"
        } else if optional {
            "optional"
        } else {
            "unknown"
        }
        .to_string(),
        automation: automation.to_string(),
        third_party: third_party.to_string(),
    }
}
