//! Core domain logic for TMOS Giveaway Hunter.
//!
//! Pure, offline, deterministic modules for validation, eligibility screening,
//! preference ranking, calendar/rolling entry limits, URL canonicalization and
//! deduplication, HTML fact extraction, and bounded poll evidence.

pub mod dedup;
pub mod extraction;
pub mod models;
pub mod polling;
pub mod prizes;
pub mod ranking;
pub mod rules;
pub mod screening;
pub mod timing;

pub use dedup::{canonical_url, dedup_key, distinct_verified_draws, is_possible_draw_alias};
pub use extraction::extract_candidate;
pub use models::{
    Candidate, EntryFrequency, LimitScope, OddsEvidence, OddsKind, PoolType, Profile,
    ValidationError,
};
pub use ranking::{assess_odds, rank, OddsAssessment, Ranking};
pub use rules::{region_key, rule_signals, RuleSignals};
pub use screening::{assess, Assessment};
pub use timing::{closing_date, entry_limit, next_review_at, opening_date, EntryDate};
