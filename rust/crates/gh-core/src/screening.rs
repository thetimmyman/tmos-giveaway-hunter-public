//! Conservative review gates; eligibility never implies permission to submit.

use std::collections::HashSet;
use std::sync::LazyLock;

use chrono::{DateTime, Utc};
use regex::Regex;
use serde::{Deserialize, Serialize};

use crate::models::{Candidate, EntryFrequency, OddsKind, Profile};
use crate::ranking::assess_odds;
use crate::rules::{region_key, rule_signals, RuleSignals};

static ACTION_PAY_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:purchase|payment)\s+required\b|\bpay\b.{0,30}\b(?:fee|charge)\b")
        .expect("valid action pay regex")
});

static SENSITIVE_FIELD_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\b(?:ssn|social security|passport|card|credit|debit|bank|routing|account number|tax id|national id|government id|driver.?s? licen[cs]e|password|birth ?date|date of birth|dob|medical|income|precise location|geolocation|contacts|maiden name)\b",
    )
    .expect("valid sensitive field regex")
});

static SEP_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[_-]+").expect("valid separator regex"));

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Assessment {
    pub eligibility: String,
    pub blocked: bool,
    pub review_hold: Option<String>,
    pub rule_signals: RuleSignals,
    pub reasons: Vec<String>,
    pub flags: Vec<String>,
    pub confidence: String,
}

pub fn assess(candidate: &Candidate, profile: &Profile, now: DateTime<Utc>) -> Assessment {
    let mut flags: Vec<String> = Vec::new();
    let mut unknown: Vec<String> = Vec::new();
    let mut failures: Vec<String> = Vec::new();
    let mut policy: Vec<String> = Vec::new();
    let mut review: Vec<String> = Vec::new();

    let signals = rule_signals(&candidate.rules_text);
    if let Some(ref start_iso) = signals.start {
        if let Ok(start_dt) = DateTime::parse_from_rfc3339(start_iso) {
            if now < start_dt.with_timezone(&Utc) {
                failures.push("The recorded entry period has not started".to_string());
            }
        }
    }

    let action_text = candidate.required_actions.join(" ").to_lowercase();
    if candidate.purchase_required
        || signals.purchase == "required"
        || ACTION_PAY_RE.is_match(&action_text)
    {
        policy.push("Purchase or payment is required".to_string());
    }
    if !candidate.costs.is_empty() {
        policy.push(format!(
            "Entry or prize costs are disclosed: {}",
            candidate.costs.join("; ")
        ));
    }
    if candidate.gambling {
        policy.push("Gambling is excluded by policy".to_string());
    }

    if candidate.sponsor.trim().is_empty()
        || candidate.sponsor_domain.trim().is_empty()
        || !candidate.sponsor_verified
    {
        review.push("Sponsor identity and domain require verification".to_string());
    }
    if candidate
        .rules_url
        .as_deref()
        .is_none_or(str::is_empty)
        || candidate.rules_text.trim().is_empty()
        || !candidate.rules_verified
    {
        review.push("Official rules require retrieval and verification".to_string());
    }
    if !profile.verified {
        unknown.push("The eligibility profile has not been verified".to_string());
    }
    match candidate.deadline {
        None => unknown.push("The entry deadline and timezone are unknown".to_string()),
        Some(dl) if dl <= now => failures.push("The entry deadline has passed".to_string()),
        Some(_) => {}
    }

    if candidate.countries.is_empty() {
        unknown.push("Eligible countries are unknown".to_string());
    } else if profile.country.as_deref().is_none_or(str::is_empty) {
        unknown.push("Your country is unknown".to_string());
    } else if !candidate.countries.iter().any(|c| c == "*")
        && !candidate
            .countries
            .iter()
            .any(|c| Some(c.as_str()) == profile.country.as_deref())
    {
        failures.push("Your country is not eligible".to_string());
    }

    match candidate.minimum_age {
        None => unknown.push("The minimum age is unknown".to_string()),
        Some(min_age) => match profile.age {
            None => unknown.push("Your age is unknown".to_string()),
            Some(age) if age < min_age => {
                failures.push("You do not meet the minimum age".to_string())
            }
            Some(_) => {}
        },
    }

    if !candidate.regions.is_empty() || !candidate.excluded_regions.is_empty() {
        match profile.region.as_deref().filter(|r| !r.is_empty()) {
            None => {
                unknown.push("Your region is needed to check regional restrictions".to_string())
            }
            Some(prof_region) => {
                let country = profile.country.as_deref();
                let region = region_key(prof_region, country);
                let excluded_set: HashSet<String> = candidate
                    .excluded_regions
                    .iter()
                    .map(|r| region_key(r, country))
                    .collect();
                if excluded_set.contains(&region) {
                    failures.push("Your region is excluded".to_string());
                } else if !candidate.regions.is_empty() {
                    let included_set: HashSet<String> = candidate
                        .regions
                        .iter()
                        .map(|r| region_key(r, country))
                        .collect();
                    if !included_set.contains(&region) {
                        failures.push("Your region is not eligible".to_string());
                    }
                }
            }
        }
    }

    let text = format!(
        "{} {} {}",
        candidate.title, candidate.prize_description, candidate.category
    )
    .to_lowercase();
    let excluded: Vec<&str> = profile
        .negative_keywords
        .iter()
        .filter(|w| !w.trim().is_empty() && text.contains(&w.to_lowercase()))
        .map(String::as_str)
        .collect();
    if !excluded.is_empty() {
        policy.push(format!(
            "Excluded preference matches: {}",
            excluded.join(", ")
        ));
    }

    match candidate.useful_value {
        None => {
            flags.push("Useful value has not been assessed; MSRP is not useful value".to_string());
            if profile.min_useful_value > 0.0 {
                review.push(
                    "Assess useful value before applying the minimum value preference".to_string(),
                );
            }
        }
        Some(uv) if uv < profile.min_useful_value => {
            policy.push("Useful value is below your minimum".to_string());
        }
        Some(_) => {}
    }

    let sensitive_fields: Vec<&str> = candidate
        .personal_fields
        .iter()
        .filter(|field| {
            let normalized = SEP_RE.replace_all(field, " ");
            SENSITIVE_FIELD_RE.is_match(&normalized)
        })
        .map(String::as_str)
        .collect();
    if !sensitive_fields.is_empty() {
        policy.push(format!(
            "Sensitive or excessive personal data is requested: {}",
            sensitive_fields.join(", ")
        ));
    }
    if candidate.personal_fields.len() > 8 {
        policy.push(
            "Excessive personal data is requested; limit collection before preparing an entry"
                .to_string(),
        );
    }
    if !candidate.personal_fields.is_empty() {
        flags.push(format!(
            "Review requested personal fields: {}",
            candidate.personal_fields.join(", ")
        ));
    }
    if !candidate.consents.is_empty() {
        flags.push(format!(
            "Review consent requirements: {}",
            candidate.consents.join(", ")
        ));
    }
    if !candidate.required_actions.is_empty() {
        flags.push(format!(
            "Review required actions: {}",
            candidate.required_actions.join(", ")
        ));
    }
    if !candidate.prefill_allowed {
        flags.push("Prefill is not authorized by the reviewed rules".to_string());
    } else if signals.automation == "prohibited" || signals.third_party == "prohibited" {
        review.push(
            "The source restricts automated or third-party entries. Disable prefill and review manually"
                .to_string(),
        );
    }
    if candidate.entry_limit.is_none() {
        review.push("Confirm the entry limit in the official rules".to_string());
    }
    if candidate.entry_frequency == EntryFrequency::CalendarDay
        && candidate.entry_timezone.as_deref().is_none_or(str::is_empty)
    {
        flags.push("Recurring entry timezone must be confirmed".to_string());
        review.push("Recurring entry timing requires a verified timezone".to_string());
    }
    if !candidate.extraction_notes.is_empty() {
        flags.push("Extracted facts require comparison with the official rules".to_string());
    }
    if candidate
        .odds
        .as_ref()
        .is_some_and(|o| o.kind == OddsKind::WeakIndicator)
    {
        flags.push(
            "Weak popularity signals do not establish entry totals or winning odds".to_string(),
        );
    }
    let odds_tier = assess_odds(candidate).tier;
    if odds_tier == "unknown" || odds_tier == "weak-indicator" {
        flags.push("Odds are unknown".to_string());
        if !profile.include_unknown_odds {
            policy.push("Unknown odds are excluded by your preferences".to_string());
        }
    }

    let eligibility = if !failures.is_empty() {
        "ineligible"
    } else if !unknown.is_empty() {
        "unknown"
    } else {
        "eligible"
    }
    .to_string();

    let review_hold = failures
        .first()
        .or_else(|| policy.first())
        .cloned();
    let blocked =
        !failures.is_empty() || !unknown.is_empty() || !policy.is_empty() || !review.is_empty();
    let confidence = if candidate.rules_verified
        && candidate.sponsor_verified
        && profile.verified
        && unknown.is_empty()
    {
        "high"
    } else {
        "low"
    }
    .to_string();

    let mut reasons = Vec::new();
    reasons.extend(failures);
    reasons.extend(unknown);
    reasons.extend(policy);
    reasons.extend(review);
    if reasons.is_empty() {
        reasons.push(
            "Verified rules and profile meet the recorded free-entry eligibility requirements"
                .to_string(),
        );
    }

    Assessment {
        eligibility,
        blocked,
        review_hold,
        rule_signals: signals,
        reasons,
        flags,
        confidence,
    }
}
