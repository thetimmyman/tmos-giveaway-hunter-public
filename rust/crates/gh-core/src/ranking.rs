//! Explainable utility ranking and evidence-qualified odds calculations.

use std::collections::HashSet;
use std::sync::LazyLock;

use chrono::{DateTime, Datelike, Duration, Utc};
use regex::Regex;
use serde::{Deserialize, Serialize};
use url::Url;

use crate::models::{Candidate, OddsEvidence, OddsKind, PoolType, Profile};
use crate::prizes::{listing_only, prize_category};

static SEASONAL_YEAR_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:for|winter|spring|summer|fall|autumn|holiday)\s+(20\d\d)\b")
        .expect("valid seasonal year regex")
});

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct OddsAssessment {
    pub tier: String,
    pub probability: Option<f64>,
    pub expected_value: Option<f64>,
    pub inputs: serde_json::Value,
    pub caveats: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Ranking {
    pub score: f64,
    pub category: String,
    pub evidence: String,
    pub closing_soon: bool,
    pub held_reason: Option<String>,
    pub odds: OddsAssessment,
    pub why: Vec<String>,
    pub useful_value_per_minute: Option<f64>,
    pub expected_value_per_minute: Option<f64>,
}

fn normalized_host(url_str: &str) -> String {
    Url::parse(url_str)
        .ok()
        .and_then(|u| u.host_str().map(str::to_lowercase))
        .map(|h| h.strip_prefix("www.").unwrap_or(&h).to_string())
        .unwrap_or_default()
}

pub fn assess_odds(candidate: &Candidate) -> OddsAssessment {
    let inputs = candidate
        .odds
        .as_ref()
        .and_then(|ev| serde_json::to_value(ev).ok())
        .unwrap_or_else(|| serde_json::json!({}));

    let mut result = OddsAssessment {
        tier: "unknown".to_string(),
        probability: None,
        expected_value: None,
        inputs,
        caveats: Vec::new(),
    };

    let Some(evidence): Option<&OddsEvidence> = candidate.odds.as_ref() else {
        result.caveats.push(
            "No sourced entry pool is available; no numeric odds or expected value are inferred"
                .to_string(),
        );
        return result;
    };

    if evidence.kind == OddsKind::Unknown {
        result.caveats.push(
            "No sourced entry pool is available; no numeric odds or expected value are inferred"
                .to_string(),
        );
        return result;
    }

    if evidence.kind == OddsKind::WeakIndicator {
        result.tier = "weak-indicator".to_string();
        result.caveats.push(
            "Popularity signals are weak indicators, not ticket counts; no probability or expected value is inferred"
                .to_string(),
        );
        return result;
    }

    if let Some(published_prob) = evidence.published_probability {
        let Some(ref source_url) = evidence.source_url else {
            result
                .caveats
                .push("Published odds require a source URL and observation time".to_string());
            return result;
        };
        if source_url.is_empty() || evidence.observed_at.is_none() {
            result
                .caveats
                .push("Published odds require a source URL and observation time".to_string());
            return result;
        }
        let source_host = normalized_host(source_url);
        let mut official_hosts = HashSet::new();
        let sponsor_host = candidate
            .sponsor_domain
            .to_lowercase()
            .strip_prefix("www.")
            .unwrap_or(&candidate.sponsor_domain.to_lowercase())
            .to_string();
        official_hosts.insert(sponsor_host);
        if let Some(ref rules_url) = candidate.rules_url {
            official_hosts.insert(normalized_host(rules_url));
        }
        let exact = evidence.kind == OddsKind::Exact
            && candidate.sponsor_verified
            && candidate.rules_verified
            && official_hosts.contains(&source_host);
        result.tier = if exact { "exact" } else { "estimated" }.to_string();
        result.probability = Some(published_prob);
        result.caveats.push(
            "Uses the recorded published probability; confirm it applies to the modeled prize and entry method"
                .to_string(),
        );
        if !exact {
            result.caveats.push(
                "The published probability has not been verified against an official sponsor or rules source"
                    .to_string(),
            );
        }
        if let Some(uv) = candidate.useful_value {
            result.expected_value = Some(published_prob * uv);
            result.caveats.push(
                "Expected value uses personal utility of at least one prize; extra wins have no assigned utility"
                    .to_string(),
            );
        }
        result.caveats.extend(evidence.assumptions.iter().cloned());
        return result;
    }

    let (Some(pool), Some(pool_type), Some(ref source_url), Some(_)) = (
        evidence.pool_size.filter(|&s| s > 0),
        evidence.pool_type,
        evidence.source_url.as_ref().filter(|s| !s.is_empty()),
        evidence.observed_at,
    ) else {
        result.caveats.push(
            "Numeric odds require a pool type, positive count, source URL, and observation time"
                .to_string(),
        );
        return result;
    };
    let _ = source_url;

    if pool_type == PoolType::Entrants && (!evidence.equal_chance || evidence.our_entries != 1) {
        result.caveats.push(
            "Entrant counts cannot stand in for tickets unless every entrant has an equal chance and one own entry is modeled"
                .to_string(),
        );
        return result;
    }

    let ours = evidence.our_entries;
    let prizes = evidence.prizes.unwrap_or(candidate.quantity as u64);
    if ours > pool || prizes > pool {
        result
            .caveats
            .push("Pool evidence is inconsistent with the entry or prize count".to_string());
        return result;
    }

    // Probability of at least one prize in a fair draw without replacement.
    let probability = if pool - ours < prizes {
        1.0
    } else {
        let count = ours.min(prizes);
        let other = ours.max(prizes);
        if count > 10_000 {
            result.caveats.push(
                "The modeled combination exceeds the bounded exact calculation; numeric odds require separate review"
                    .to_string(),
            );
            return result;
        }
        let log_miss: f64 = (0..count)
            .map(|index| (-(other as f64) / ((pool - index) as f64)).ln_1p())
            .sum();
        -log_miss.exp_m1()
    };

    result.tier = if evidence.kind == OddsKind::Exact && evidence.final_pool {
        "exact"
    } else {
        "estimated"
    }
    .to_string();
    result.probability = Some(probability);
    if let Some(uv) = candidate.useful_value {
        result.expected_value = Some(probability * uv);
        result.caveats.push(
            "Expected value uses personal utility of at least one prize; extra wins have no assigned utility, before time or tax costs"
                .to_string(),
        );
    } else {
        result
            .caveats
            .push("Expected value is unavailable until useful value is assessed".to_string());
    }
    result
        .caveats
        .push("Assumes a fair draw without replacement and identical modeled prizes".to_string());
    if !evidence.final_pool {
        result.caveats.push(
            "Observed pool is a snapshot, not a final entry count; later entries can reduce the chance"
                .to_string(),
        );
    }
    if !evidence.assumptions.is_empty() {
        result.caveats.extend(evidence.assumptions.iter().cloned());
    }
    result
}

fn compute_hold(
    candidate: &Candidate,
    profile: &Profile,
    category: &str,
    now: DateTime<Utc>,
    state: &str,
) -> Option<String> {
    if matches!(
        state,
        "expired" | "rejected" | "won" | "claim-pending" | "received"
    ) {
        return Some(
            "This draw is in the history of completed or dismissed opportunities".to_string(),
        );
    }
    if candidate.deadline.is_some_and(|d| d <= now) {
        return Some("The recorded deadline has passed".to_string());
    }
    if candidate.purchase_required || !candidate.costs.is_empty() || candidate.gambling {
        return Some("A purchase, cost or gambling restriction is recorded".to_string());
    }
    let text = format!(
        "{} {} {}",
        candidate.title, candidate.prize_description, category
    )
    .to_lowercase();
    let cat_zero = profile.categories.get(category).copied() == Some(0.0);
    let neg_match = profile
        .negative_keywords
        .iter()
        .any(|w| !w.trim().is_empty() && text.contains(&w.to_lowercase()));
    if cat_zero || neg_match {
        return Some("Excluded by your preferences".to_string());
    }
    if !candidate.rules_verified && listing_only(&candidate.url, &candidate.title) {
        return Some("Looks like a collection or example rather than a single drawing".to_string());
    }
    if candidate.deadline.is_none() && !candidate.rules_verified {
        let max_year = SEASONAL_YEAR_RE
            .captures_iter(&candidate.title)
            .filter_map(|c| c.get(1)?.as_str().parse::<i32>().ok())
            .max();
        if let Some(year) = max_year {
            if year < now.year() {
                return Some("Title refers to a previous year and no closing time is known".to_string());
            }
        }
    }
    None
}

fn format_g(v: f64) -> String {
    if (v - v.trunc()).abs() < 1e-12 && v.abs() < 1e15 {
        format!("{}", v as i64)
    } else {
        format!("{v}")
    }
}

/// Compute review priority without rewriting a listing or inferring odds.
pub fn rank(
    candidate: &Candidate,
    profile: &Profile,
    now: DateTime<Utc>,
    state: &str,
    review_hold: Option<&str>,
) -> Ranking {
    let mut category = candidate.category.trim().to_lowercase();
    let inferred = category.is_empty() || category == "unknown";
    if inferred {
        category = prize_category(&candidate.prize_description, &candidate.title);
    }
    let base_pref = profile.categories.get(&category).copied().unwrap_or(0.25);
    let haystack = format!("{} {}", candidate.title, candidate.prize_description).to_lowercase();
    let matches: Vec<&str> = profile
        .keywords
        .iter()
        .filter(|w| !w.trim().is_empty() && haystack.contains(&w.to_lowercase()))
        .map(String::as_str)
        .collect();
    let preference = (base_pref + (matches.len().min(3) as f64) * 0.1).min(1.0);

    let value_factor = match candidate.useful_value {
        None => 0.0,
        Some(v) => v / (v + 500.0),
    };
    let effort_factor = 1.0 / (1.0 + candidate.effort_minutes / 15.0);
    let checked = candidate.rules_url.as_ref().is_some_and(|u| !u.is_empty())
        && !candidate.rules_text.trim().is_empty()
        && candidate.rules_verified;
    let evidence = if checked {
        "rules-checked"
    } else if candidate.rules_url.as_ref().is_some_and(|u| !u.is_empty()) {
        "rules-linked"
    } else if !candidate.rules_text.trim().is_empty() {
        "text-only"
    } else {
        "listing"
    };
    let sponsor = candidate.sponsor_verified
        && !candidate.sponsor.trim().is_empty()
        && !candidate.sponsor_domain.is_empty();
    let dated = candidate.deadline.is_some_and(|d| d > now);
    let soon = dated && candidate.deadline.is_some_and(|d| d <= now + Duration::days(7));

    // A refresh seconds after a poll should not shuffle ties from that poll.
    let elapsed_secs = (now - candidate.observed_at).num_seconds();
    let completed_hours = if elapsed_secs <= 0 {
        0
    } else {
        elapsed_secs / 3600
    };
    let age_days = (completed_hours as f64) / 24.0;
    let freshness = if dated {
        1.0
    } else {
        2.0_f64.powf(-age_days / 10.0)
    };

    let evidence_points: f64 = match evidence {
        "rules-checked" => 10.0,
        "rules-linked" => 5.0,
        "text-only" => 3.0,
        _ => 0.0,
    };
    let bonus_flags = (sponsor as u8 + dated as u8 + soon as u8) as f64;
    let raw_score = freshness
        * (35.0 * preference
            + 25.0 * value_factor
            + 15.0 * effort_factor
            + evidence_points
            + 5.0 * bonus_flags);
    let mut score = (raw_score * 100.0).round_ties_even() / 100.0;

    let mut why = vec![
        format!(
            "Interest in {}{} adds {:.1} of 35 points",
            category,
            if inferred { " (suggested category)" } else { "" },
            35.0 * preference
        ),
        format!(
            "Estimated effort of {} minutes adds {:.1} of 15 points",
            format_g(candidate.effort_minutes),
            15.0 * effort_factor
        ),
        format!(
            "Rules evidence adds {} of 10 points. Sponsor verification adds {} of 5",
            evidence_points as i32,
            5 * (sponsor as i32)
        ),
    ];
    if soon {
        why.push("A recorded deadline within seven days adds 10 points".to_string());
    } else if dated {
        why.push("A future closing time adds 5 points".to_string());
    } else if candidate.deadline.is_none() {
        why.push(format!(
            "No closing time. This lead keeps {:.0}% of its points after {} days",
            freshness * 100.0,
            age_days as i64
        ));
    }
    match candidate.useful_value {
        None => why.push("No personal value recorded. Advertised prices earn no points".to_string()),
        Some(uv) => why.push(format!(
            "Your personal value of {} adds {:.1} of 25 points",
            format_g(uv),
            25.0 * value_factor
        )),
    }
    if !matches.is_empty() {
        why.push(format!("Preferred keywords: {}", matches.join(", ")));
    }

    let held = review_hold
        .map(str::to_string)
        .or_else(|| compute_hold(candidate, profile, &category, now, state));
    if let Some(ref reason) = held {
        score = 0.0;
        why.insert(0, reason.clone());
    }

    let odds = assess_odds(candidate);
    let denom = candidate.effort_minutes.max(1.0);
    let useful_value_per_minute = candidate.useful_value.map(|uv| uv / denom);
    let expected_value_per_minute = odds.expected_value.map(|ev| ev / denom);

    Ranking {
        score,
        category,
        evidence: evidence.to_string(),
        closing_soon: soon,
        held_reason: held,
        odds,
        why,
        useful_value_per_minute,
        expected_value_per_minute,
    }
}
