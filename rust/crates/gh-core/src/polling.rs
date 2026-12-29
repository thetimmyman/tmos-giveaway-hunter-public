//! Bounded evidence for one correlated source-poll attempt.

use std::collections::{BTreeMap, HashSet};
use std::sync::LazyLock;

use chrono::{DateTime, Utc};
use regex::Regex;
use serde::{Deserialize, Serialize};

use crate::models::ValidationError;

static ID_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[A-Za-z0-9_-]{1,100}$").expect("valid id regex"));
static REASON_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[a-z0-9][a-z0-9_/-]{0,63}$").expect("valid reason regex"));
static ERROR_TYPE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^[A-Za-z_][A-Za-z0-9_]{0,99}$").expect("valid error type regex")
});
static SHA256_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[a-f0-9]{64}$").expect("valid sha256 regex"));

const PROVIDERS: &[&str] = &[
    "searxng",
    "brave",
    "duckduckgo",
    "google_pse",
    "tavily",
    "serper",
];
const SEARCH_SKIP_REASONS: &[&str] = &[
    "unsupported-reference",
    "closed",
    "winner-result",
    "sale-or-paid",
    "expired",
    "uncertain",
    "not-entry-announcement",
    "duplicate-reference",
];

pub fn valid_id(value: &str) -> bool {
    ID_RE.is_match(value)
}

pub fn normalise_error_type(error_type: &str) -> Result<String, ValidationError> {
    if !ERROR_TYPE_RE.is_match(error_type) {
        return Err(ValidationError::msg("Invalid poll error type"));
    }
    Ok(error_type.to_string())
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum PollResult {
    Feed {
        admitted: u32,
        examined: Option<u32>,
        skipped: BTreeMap<String, u32>,
    },
    OdySearch {
        kind: String,
        examined: u32,
        created: u32,
        duplicate_held: u32,
        ambiguous: u32,
        skipped_cap: u32,
        skipped: BTreeMap<String, u32>,
        provider: String,
        query_set_version: String,
        query_set_sha256: String,
    },
}

pub fn normalise_feed_counts(
    admitted: u32,
    examined: Option<u32>,
    skipped: &BTreeMap<String, u32>,
) -> Result<PollResult, ValidationError> {
    if admitted > 20 {
        return Err(ValidationError::msg("Poll counts must be bounded integers"));
    }
    if let Some(ex) = examined {
        if ex > 50 {
            return Err(ValidationError::msg("Poll counts must be bounded integers"));
        }
    }
    if skipped.len() > 50 {
        return Err(ValidationError::msg("Invalid poll skip counts"));
    }
    let mut clean = BTreeMap::new();
    let mut skip_sum: u32 = 0;
    for (reason, &count) in skipped {
        if !REASON_RE.is_match(reason) {
            return Err(ValidationError::msg("Invalid poll skip reason"));
        }
        if count > 50 {
            return Err(ValidationError::msg("Poll counts must be bounded integers"));
        }
        clean.insert(reason.clone(), count);
        skip_sum = skip_sum.saturating_add(count);
    }
    match examined {
        None => {
            if !clean.is_empty() {
                return Err(ValidationError::msg(
                    "Skip counts require an examined count",
                ));
            }
        }
        Some(ex) => {
            if admitted.saturating_add(skip_sum) != ex {
                return Err(ValidationError::msg(
                    "Poll counts do not account for examined entries",
                ));
            }
        }
    }
    Ok(PollResult::Feed {
        admitted,
        examined,
        skipped: clean,
    })
}

#[allow(clippy::too_many_arguments)]
pub fn normalise_search_result(
    examined: u32,
    created: u32,
    duplicate_held: u32,
    ambiguous: u32,
    skipped_cap: u32,
    skipped: &BTreeMap<String, u32>,
    provider: &str,
    query_set_version: &str,
    query_set_sha256: &str,
) -> Result<PollResult, ValidationError> {
    if !PROVIDERS.contains(&provider)
        || query_set_version != "v1"
        || !SHA256_RE.is_match(query_set_sha256)
    {
        return Err(ValidationError::msg("Invalid search poll provenance"));
    }
    if examined > 30 || created > 10 || duplicate_held > 30 || ambiguous > 30 || skipped_cap > 30 {
        return Err(ValidationError::msg("Poll counts must be bounded integers"));
    }
    if skipped.len() > 30 {
        return Err(ValidationError::msg("Invalid search skip counts"));
    }
    let allowed: HashSet<&str> = SEARCH_SKIP_REASONS.iter().copied().collect();
    let mut clean = BTreeMap::new();
    let mut skip_sum: u32 = 0;
    for (reason, &count) in skipped {
        if !allowed.contains(reason.as_str()) {
            return Err(ValidationError::msg("Invalid search skip reason"));
        }
        if count > 30 {
            return Err(ValidationError::msg("Poll counts must be bounded integers"));
        }
        clean.insert(reason.clone(), count);
        skip_sum = skip_sum.saturating_add(count);
    }
    let total = created
        .saturating_add(duplicate_held)
        .saturating_add(ambiguous)
        .saturating_add(skipped_cap)
        .saturating_add(skip_sum);
    if total != examined {
        return Err(ValidationError::msg(
            "Search counts do not account for examined entries",
        ));
    }
    Ok(PollResult::OdySearch {
        kind: "ody-search".to_string(),
        examined,
        created,
        duplicate_held,
        ambiguous,
        skipped_cap,
        skipped: clean,
        provider: provider.to_string(),
        query_set_version: "v1".to_string(),
        query_set_sha256: query_set_sha256.to_string(),
    })
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PollSummary {
    pub status: String,
    pub started_at: Option<DateTime<Utc>>,
    pub completed_at: Option<DateTime<Utc>>,
    pub trigger: Option<String>,
    pub result: Option<PollResult>,
    pub error_type: Option<String>,
}

impl PollSummary {
    pub fn never_polled() -> Self {
        Self {
            status: "never-polled".to_string(),
            started_at: None,
            completed_at: None,
            trigger: None,
            result: None,
            error_type: None,
        }
    }

    pub fn unknown() -> Self {
        Self {
            status: "unknown".to_string(),
            started_at: None,
            completed_at: None,
            trigger: None,
            result: None,
            error_type: None,
        }
    }
}
