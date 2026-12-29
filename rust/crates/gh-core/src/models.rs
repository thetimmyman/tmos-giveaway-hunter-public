//! Validated, serializable domain records shared by discovery, review, and the ledger.

use std::collections::{BTreeMap, HashSet};
use std::sync::LazyLock;

use chrono::{DateTime, Utc};
use regex::Regex;
use serde::{Deserialize, Serialize};
use thiserror::Error;
use url::Url;

pub const MAX_POOL_COUNT: u64 = 1_000_000_000_000;

static DOMAIN_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^[a-z0-9.-]+$").expect("valid regex"));

#[derive(Debug, Error, Clone, PartialEq, Eq)]
pub enum ValidationError {
    #[error("{0}")]
    Invalid(String),
}

impl ValidationError {
    pub fn msg(s: impl Into<String>) -> Self {
        Self::Invalid(s.into())
    }
}

/// Validate an absolute HTTP or HTTPS URL without credentials or whitespace.
pub fn http_url(value: &str) -> Result<String, ValidationError> {
    if value.chars().any(char::is_whitespace) {
        return Err(ValidationError::msg("URLs must not contain whitespace"));
    }
    let parsed = Url::parse(value)
        .map_err(|_| ValidationError::msg("An absolute HTTP or HTTPS URL is required"))?;
    let scheme = parsed.scheme();
    if (scheme != "http" && scheme != "https") || parsed.host_str().is_none() {
        return Err(ValidationError::msg(
            "An absolute HTTP or HTTPS URL is required",
        ));
    }
    // Check both parsed username/password and empty-user `@` authority (e.g. https://@host).
    let after_scheme = value.split_once("://").map(|(_, rest)| rest).unwrap_or("");
    let authority = after_scheme
        .split(['/', '?', '#'])
        .next()
        .unwrap_or("");
    if !parsed.username().is_empty() || parsed.password().is_some() || authority.contains('@') {
        return Err(ValidationError::msg("URLs must not contain credentials"));
    }
    Ok(value.to_string())
}

pub fn normalize_country_code(value: &str) -> Option<String> {
    let trimmed = value.trim();
    if trimmed.is_empty() {
        return None;
    }
    let upper = trimmed.to_uppercase();
    let mapped = match upper.as_str() {
        "USA" | "UNITED STATES" | "UNITED STATES OF AMERICA" => "US".to_string(),
        "CANADA" => "CA".to_string(),
        "UNITED KINGDOM" | "UK" => "GB".to_string(),
        _ => upper,
    };
    Some(mapped)
}

pub fn normalize_countries(values: &[String]) -> Vec<String> {
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    for raw in values {
        if let Some(code) = normalize_country_code(raw) {
            if seen.insert(code.clone()) {
                out.push(code);
            }
        }
    }
    out
}

pub fn normalize_sponsor_domain(value: &str) -> Result<String, ValidationError> {
    let trimmed = value.trim().trim_end_matches('.');
    if trimmed.is_empty() {
        return Ok(String::new());
    }
    let ascii = idna::domain_to_ascii(trimmed).map_err(|_| {
        ValidationError::msg(
            "Sponsor domain must be a hostname, without a URL path or email address",
        )
    })?;
    let lower = ascii.to_lowercase();
    let domain = lower.strip_prefix("www.").unwrap_or(&lower).to_string();
    if !domain.is_empty() && (!domain.contains('.') || !DOMAIN_RE.is_match(&domain)) {
        return Err(ValidationError::msg(
            "Sponsor domain must be a hostname, without a URL path or email address",
        ));
    }
    Ok(domain)
}

pub fn validate_timezone(tz: &str) -> Result<(), ValidationError> {
    if tz.is_empty() || tz.starts_with('/') || tz.contains("..") {
        return Err(ValidationError::msg("Use a recognized IANA entry timezone"));
    }
    jiff::tz::TimeZone::get(tz)
        .map(|_| ())
        .map_err(|_| ValidationError::msg("Use a recognized IANA entry timezone"))
}

/// Format a UTC `DateTime` identically to Python's `dt.astimezone(timezone.utc).isoformat()`.
pub fn python_utc_isoformat(dt: DateTime<Utc>) -> String {
    let micros = dt.timestamp_subsec_micros();
    if micros == 0 {
        dt.format("%Y-%m-%dT%H:%M:%S+00:00").to_string()
    } else {
        format!("{}.{:06}+00:00", dt.format("%Y-%m-%dT%H:%M:%S"), micros)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "kebab-case")]
pub enum OddsKind {
    Exact,
    Estimate,
    WeakIndicator,
    #[default]
    Unknown,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum PoolType {
    Tickets,
    Entrants,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "kebab-case")]
pub enum EntryFrequency {
    #[default]
    Single,
    #[serde(rename = "rolling-24h")]
    Rolling24h,
    CalendarDay,
    Weekly,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize, Default)]
#[serde(rename_all = "kebab-case")]
pub enum LimitScope {
    #[default]
    Person,
    Household,
}

fn default_one_u64() -> u64 {
    1
}

fn default_one_u32() -> u32 {
    1
}

fn default_entry_limit() -> Option<u32> {
    Some(1)
}

fn default_title() -> String {
    "Untitled giveaway".to_string()
}

fn default_category() -> String {
    "unknown".to_string()
}

fn default_effort_minutes() -> f64 {
    5.0
}

fn default_observed_at() -> DateTime<Utc> {
    Utc::now()
}

fn default_true() -> bool {
    true
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct OddsEvidence {
    #[serde(default)]
    pub kind: OddsKind,
    #[serde(default)]
    pub published_probability: Option<f64>,
    #[serde(default)]
    pub pool_type: Option<PoolType>,
    #[serde(default)]
    pub pool_size: Option<u64>,
    #[serde(default = "default_one_u64")]
    pub our_entries: u64,
    #[serde(default)]
    pub prizes: Option<u64>,
    #[serde(default)]
    pub observed_at: Option<DateTime<Utc>>,
    #[serde(default)]
    pub source_url: Option<String>,
    #[serde(default)]
    pub final_pool: bool,
    #[serde(default)]
    pub equal_chance: bool,
    #[serde(default)]
    pub assumptions: Vec<String>,
    #[serde(default)]
    pub indicators: Vec<String>,
}

impl Default for OddsEvidence {
    fn default() -> Self {
        Self {
            kind: OddsKind::Unknown,
            published_probability: None,
            pool_type: None,
            pool_size: None,
            our_entries: 1,
            prizes: None,
            observed_at: None,
            source_url: None,
            final_pool: false,
            equal_chance: false,
            assumptions: Vec::new(),
            indicators: Vec::new(),
        }
    }
}

impl OddsEvidence {
    pub fn validate(&self) -> Result<(), ValidationError> {
        if let Some(p) = self.published_probability {
            if !p.is_finite() || !(0.0..=1.0).contains(&p) {
                return Err(ValidationError::msg(
                    "published_probability must be finite and between 0 and 1",
                ));
            }
        }
        if let Some(size) = self.pool_size {
            if size == 0 || size > MAX_POOL_COUNT {
                return Err(ValidationError::msg(
                    "pool_size must be between 1 and 1_000_000_000_000",
                ));
            }
        }
        if self.our_entries == 0 || self.our_entries > MAX_POOL_COUNT {
            return Err(ValidationError::msg(
                "our_entries must be between 1 and 1_000_000_000_000",
            ));
        }
        if let Some(prizes) = self.prizes {
            if prizes == 0 || prizes > MAX_POOL_COUNT {
                return Err(ValidationError::msg(
                    "prizes must be between 1 and 1_000_000_000_000",
                ));
            }
        }
        if let Some(ref url) = self.source_url {
            if !url.is_empty() {
                http_url(url)?;
            }
        }
        Ok(())
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Candidate {
    #[serde(default)]
    pub id: Option<String>,
    pub url: String,
    #[serde(default = "default_title")]
    pub title: String,
    #[serde(default)]
    pub sponsor: String,
    #[serde(default)]
    pub sponsor_domain: String,
    #[serde(default)]
    pub rules_url: Option<String>,
    #[serde(default)]
    pub rules_text: String,
    #[serde(default = "default_category")]
    pub category: String,
    #[serde(default)]
    pub prize_description: String,
    #[serde(default = "default_one_u32")]
    pub quantity: u32,
    #[serde(default)]
    pub msrp: Option<f64>,
    #[serde(default)]
    pub useful_value: Option<f64>,
    #[serde(default)]
    pub currency: Option<String>,
    #[serde(default)]
    pub deadline: Option<DateTime<Utc>>,
    #[serde(default)]
    pub countries: Vec<String>,
    #[serde(default)]
    pub regions: Vec<String>,
    #[serde(default)]
    pub excluded_regions: Vec<String>,
    #[serde(default)]
    pub minimum_age: Option<u8>,
    #[serde(default)]
    pub entry_frequency: EntryFrequency,
    #[serde(default)]
    pub entry_timezone: Option<String>,
    #[serde(default)]
    pub limit_scope: LimitScope,
    #[serde(default = "default_entry_limit")]
    pub entry_limit: Option<u32>,
    #[serde(default)]
    pub required_actions: Vec<String>,
    #[serde(default)]
    pub personal_fields: Vec<String>,
    #[serde(default)]
    pub consents: Vec<String>,
    #[serde(default)]
    pub costs: Vec<String>,
    #[serde(default)]
    pub purchase_required: bool,
    #[serde(default)]
    pub gambling: bool,
    #[serde(default)]
    pub sponsor_verified: bool,
    #[serde(default)]
    pub rules_verified: bool,
    #[serde(default)]
    pub prefill_allowed: bool,
    #[serde(default = "default_effort_minutes")]
    pub effort_minutes: f64,
    #[serde(default)]
    pub odds: Option<OddsEvidence>,
    #[serde(default)]
    pub source_urls: Vec<String>,
    #[serde(default = "default_observed_at")]
    pub observed_at: DateTime<Utc>,
    #[serde(default)]
    pub draw_id: Option<String>,
    #[serde(default)]
    pub extraction_notes: Vec<String>,
}

impl Candidate {
    pub fn new(url: impl Into<String>) -> Self {
        Self {
            id: None,
            url: url.into(),
            title: default_title(),
            sponsor: String::new(),
            sponsor_domain: String::new(),
            rules_url: None,
            rules_text: String::new(),
            category: default_category(),
            prize_description: String::new(),
            quantity: 1,
            msrp: None,
            useful_value: None,
            currency: None,
            deadline: None,
            countries: Vec::new(),
            regions: Vec::new(),
            excluded_regions: Vec::new(),
            minimum_age: None,
            entry_frequency: EntryFrequency::Single,
            entry_timezone: None,
            limit_scope: LimitScope::Person,
            entry_limit: Some(1),
            required_actions: Vec::new(),
            personal_fields: Vec::new(),
            consents: Vec::new(),
            costs: Vec::new(),
            purchase_required: false,
            gambling: false,
            sponsor_verified: false,
            rules_verified: false,
            prefill_allowed: false,
            effort_minutes: 5.0,
            odds: None,
            source_urls: Vec::new(),
            observed_at: Utc::now(),
            draw_id: None,
            extraction_notes: Vec::new(),
        }
    }

    /// Normalize and validate all candidate fields, matching `models.Candidate`.
    pub fn validated(mut self) -> Result<Self, ValidationError> {
        http_url(&self.url)?;
        if let Some(ref rules_url) = self.rules_url {
            if !rules_url.is_empty() {
                http_url(rules_url)?;
            }
        }
        self.sponsor_domain = normalize_sponsor_domain(&self.sponsor_domain)?;
        if let Some(ref tz) = self.entry_timezone {
            validate_timezone(tz)?;
        }
        for src in &self.source_urls {
            http_url(src)?;
        }
        self.countries = normalize_countries(&self.countries);
        if self.quantity < 1 {
            return Err(ValidationError::msg("quantity must be at least 1"));
        }
        if let Some(msrp) = self.msrp {
            if !msrp.is_finite() || msrp < 0.0 {
                return Err(ValidationError::msg("msrp must be finite and >= 0"));
            }
        }
        if let Some(uv) = self.useful_value {
            if !uv.is_finite() || uv < 0.0 {
                return Err(ValidationError::msg("useful_value must be finite and >= 0"));
            }
        }
        if let Some(age) = self.minimum_age {
            if age > 120 {
                return Err(ValidationError::msg("minimum_age must be <= 120"));
            }
        }
        if let Some(limit) = self.entry_limit {
            if limit < 1 {
                return Err(ValidationError::msg("entry_limit must be >= 1"));
            }
        }
        if !self.effort_minutes.is_finite() || self.effort_minutes < 0.0 {
            return Err(ValidationError::msg("effort_minutes must be finite and >= 0"));
        }
        if let Some(ref odds) = self.odds {
            odds.validate()?;
        }
        Ok(self)
    }
}

pub fn default_categories() -> BTreeMap<String, f64> {
    BTreeMap::from([
        ("audio".to_string(), 0.8),
        ("computers".to_string(), 1.0),
        ("electronics".to_string(), 1.0),
        ("gaming".to_string(), 0.8),
        ("gpus".to_string(), 1.0),
        ("home".to_string(), 0.5),
        ("monitors".to_string(), 1.0),
        ("networking".to_string(), 0.8),
        ("peripherals".to_string(), 0.9),
        ("storage".to_string(), 0.9),
    ])
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Profile {
    #[serde(default)]
    pub country: Option<String>,
    #[serde(default)]
    pub region: Option<String>,
    #[serde(default)]
    pub age: Option<u8>,
    #[serde(default)]
    pub verified: bool,
    #[serde(default)]
    pub fields: BTreeMap<String, String>,
    #[serde(default = "default_categories")]
    pub categories: BTreeMap<String, f64>,
    #[serde(default)]
    pub keywords: Vec<String>,
    #[serde(default)]
    pub negative_keywords: Vec<String>,
    #[serde(default)]
    pub min_useful_value: f64,
    #[serde(default = "default_true")]
    pub include_unknown_odds: bool,
}

impl Default for Profile {
    fn default() -> Self {
        Self {
            country: None,
            region: None,
            age: None,
            verified: false,
            fields: BTreeMap::new(),
            categories: default_categories(),
            keywords: Vec::new(),
            negative_keywords: Vec::new(),
            min_useful_value: 0.0,
            include_unknown_odds: true,
        }
    }
}

impl Profile {
    pub fn validated(mut self) -> Result<Self, ValidationError> {
        self.country = self
            .country
            .as_deref()
            .and_then(normalize_country_code);
        if let Some(age) = self.age {
            if age > 120 {
                return Err(ValidationError::msg("age must be <= 120"));
            }
        }
        if !self.min_useful_value.is_finite() || self.min_useful_value < 0.0 {
            return Err(ValidationError::msg(
                "min_useful_value must be finite and >= 0",
            ));
        }
        let mut normalized = BTreeMap::new();
        for (k, weight) in self.categories {
            if !weight.is_finite() || !(0.0..=1.0).contains(&weight) {
                return Err(ValidationError::msg(
                    "Category preferences must be finite weights between zero and one",
                ));
            }
            normalized.insert(k.to_lowercase(), weight);
        }
        self.categories = normalized;
        Ok(self)
    }
}
