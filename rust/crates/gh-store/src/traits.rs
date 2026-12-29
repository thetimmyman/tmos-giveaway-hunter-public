//! Storage, polling, mailbox, and notification traits for offline-testable orchestration.

use std::collections::BTreeMap;

use chrono::{DateTime, Utc};
use gh_core::{Assessment, Candidate, Profile, Ranking};
use serde::{Deserialize, Serialize};

use crate::error::StoreError;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum LifecycleState {
    Discovered,
    Shortlisted,
    Prepared,
    AwaitingHuman,
    SubmittedUnconfirmed,
    Confirmed,
    Won,
    ClaimPending,
    Received,
    Rejected,
    Expired,
}

impl LifecycleState {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Discovered => "discovered",
            Self::Shortlisted => "shortlisted",
            Self::Prepared => "prepared",
            Self::AwaitingHuman => "awaiting-human",
            Self::SubmittedUnconfirmed => "submitted-unconfirmed",
            Self::Confirmed => "confirmed",
            Self::Won => "won",
            Self::ClaimPending => "claim-pending",
            Self::Received => "received",
            Self::Rejected => "rejected",
            Self::Expired => "expired",
        }
    }

    pub fn from_str_opt(s: &str) -> Option<Self> {
        match s {
            "discovered" => Some(Self::Discovered),
            "shortlisted" => Some(Self::Shortlisted),
            "prepared" => Some(Self::Prepared),
            "awaiting-human" => Some(Self::AwaitingHuman),
            "submitted-unconfirmed" => Some(Self::SubmittedUnconfirmed),
            "confirmed" => Some(Self::Confirmed),
            "won" => Some(Self::Won),
            "claim-pending" => Some(Self::ClaimPending),
            "received" => Some(Self::Received),
            "rejected" => Some(Self::Rejected),
            "expired" => Some(Self::Expired),
            _ => None,
        }
    }

    /// Exact state transition table from `store.py::TRANSITIONS`.
    pub fn can_transition_to(self, target: Self) -> bool {
        use LifecycleState::*;
        matches!(
            (self, target),
            (Discovered, Shortlisted | Rejected | Expired)
                | (Shortlisted, Rejected | Expired)
                | (Prepared, AwaitingHuman | Shortlisted | Rejected | Expired)
                | (AwaitingHuman, SubmittedUnconfirmed | Shortlisted | Expired)
                | (SubmittedUnconfirmed, Confirmed | Won | Expired)
                | (Confirmed, Won | Expired)
                | (Won, ClaimPending | Received)
                | (ClaimPending, Received)
                | (Rejected, Discovered)
                | (Expired, Won)
        )
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PublicProfile {
    pub profile: Profile,
    pub available_fields: Vec<String>,
    pub version: u64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CandidateRecord {
    pub id: String,
    pub state: LifecycleState,
    pub version: u64,
    pub created_at: DateTime<Utc>,
    pub updated_at: DateTime<Utc>,
    pub candidate: Candidate,
    pub assessment: Assessment,
    pub ranking: Ranking,
    pub next_review_at: Option<DateTime<Utc>>,
    pub profile_version: u64,
    pub prepared_profile_version: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ReviewCard {
    pub candidate_id: String,
    pub candidate_version: u64,
    pub profile_version: u64,
    pub url: String,
    pub title: String,
    pub sponsor: String,
    pub deadline: Option<DateTime<Utc>>,
    pub useful_value: Option<f64>,
    pub fields: BTreeMap<String, String>,
    pub required_actions: Vec<String>,
    pub consents: Vec<String>,
    pub personal_fields: Vec<String>,
    pub prefill_allowed: bool,
    pub warnings: Vec<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum SubmissionState {
    Reserved,
    SubmittedUnconfirmed,
    Confirmed,
    Cancelled,
}

impl SubmissionState {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::Reserved => "reserved",
            Self::SubmittedUnconfirmed => "submitted-unconfirmed",
            Self::Confirmed => "confirmed",
            Self::Cancelled => "cancelled",
        }
    }

    pub fn from_str_opt(s: &str) -> Option<Self> {
        match s {
            "reserved" => Some(Self::Reserved),
            "submitted-unconfirmed" => Some(Self::SubmittedUnconfirmed),
            "confirmed" => Some(Self::Confirmed),
            "cancelled" => Some(Self::Cancelled),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Submission {
    pub id: String,
    pub candidate_id: String,
    pub state: SubmissionState,
    pub reserved_at: DateTime<Utc>,
    pub submitted_at: Option<DateTime<Utc>>,
    pub confirmed_at: Option<DateTime<Utc>>,
    pub evidence: String,
    pub minutes: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct EventRecord {
    pub seq: u64,
    pub candidate_id: Option<String>,
    pub kind: String,
    pub detail: serde_json::Value,
    pub actor: String,
    pub created_at: DateTime<Utc>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct SourceRecord {
    pub id: String,
    pub url: String,
    pub name: String,
    pub approved: bool,
    pub enabled: bool,
    pub policy_notes: String,
    pub last_polled: Option<DateTime<Utc>>,
    pub last_error: Option<String>,
    pub created_at: DateTime<Utc>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Metrics {
    pub states: BTreeMap<String, usize>,
    pub total: usize,
    pub confirmed_entries: usize,
    pub minutes: f64,
    pub wins: usize,
    pub useful_value_received: f64,
    pub note: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Heartbeat {
    pub updated_at: DateTime<Utc>,
    pub detail: serde_json::Value,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ReceiptRecord {
    pub id: String,
    pub candidate_id: String,
    pub message_id: String,
    pub sender_domain: String,
    pub kind: String,
    pub subject: String,
    pub verified: bool,
    pub created_at: DateTime<Utc>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct HealthStatus {
    pub database: String,
    pub worker: Option<Heartbeat>,
    pub worker_healthy: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct TransitionRequest {
    pub state: LifecycleState,
    pub version: u64,
    pub evidence: String,
    pub confirmed: bool,
    pub actor: String,
    pub minutes: f64,
}

/// Transactional authority for opportunities, review reservations, and profile state.
pub trait Store {
    fn public_profile(&self) -> Result<PublicProfile, StoreError>;
    fn save_profile(
        &mut self,
        profile: Profile,
        actor: &str,
        expected_version: Option<u64>,
    ) -> Result<PublicProfile, StoreError>;

    fn get(&self, id: &str, now: DateTime<Utc>) -> Result<CandidateRecord, StoreError>;
    fn list_candidates(&self, now: DateTime<Utc>) -> Result<Vec<CandidateRecord>, StoreError>;
    fn ingest(
        &mut self,
        candidate: Candidate,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError>;
    fn update(
        &mut self,
        id: &str,
        updated: Candidate,
        expected_version: u64,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError>;

    fn prepare(
        &mut self,
        id: &str,
        expected_version: u64,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<(CandidateRecord, ReviewCard), StoreError>;
    fn review(&self, id: &str, now: DateTime<Utc>) -> Result<ReviewCard, StoreError>;
    fn transition(
        &mut self,
        id: &str,
        req: TransitionRequest,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError>;

    fn submissions(&self, candidate_id: &str) -> Result<Vec<Submission>, StoreError>;
    fn events(&self, candidate_id: Option<&str>) -> Result<Vec<EventRecord>, StoreError>;
    fn metrics(&self) -> Result<Metrics, StoreError>;

    fn sources(&self) -> Result<Vec<SourceRecord>, StoreError>;
    fn add_source(&mut self, source: SourceRecord) -> Result<(), StoreError>;
    fn set_source_enabled(
        &mut self,
        source_id: &str,
        enabled: bool,
        actor: &str,
    ) -> Result<(), StoreError> {
        let _ = (source_id, enabled, actor);
        Err(StoreError::conflict("set_source_enabled not implemented"))
    }
    fn mark_source_polled(&mut self, source_id: &str, now: DateTime<Utc>)
        -> Result<(), StoreError>;

    fn receipts(&self) -> Result<Vec<ReceiptRecord>, StoreError> {
        Ok(Vec::new())
    }
    fn health(&self, now: DateTime<Utc>) -> Result<HealthStatus, StoreError> {
        let worker = self.latest_heartbeat();
        let worker_healthy = worker
            .as_ref()
            .is_some_and(|w| now - w.updated_at < chrono::Duration::minutes(5));
        Ok(HealthStatus {
            database: "ok".to_string(),
            worker,
            worker_healthy,
        })
    }

    fn expire(&mut self, now: DateTime<Utc>) -> Result<usize, StoreError>;
    fn heartbeat(&mut self, detail: serde_json::Value, now: DateTime<Utc>)
        -> Result<(), StoreError>;
    fn latest_heartbeat(&self) -> Option<Heartbeat>;
}

/// Read-only source poller boundary (no network in unit/offline tests).
pub trait SourcePoller {
    fn poll_source(
        &mut self,
        store: &mut dyn Store,
        source_id: &str,
        trigger: &str,
        now: DateTime<Utc>,
    ) -> Result<serde_json::Value, String>;
}

/// Optional read-only mailbox poller boundary.
pub trait MailPoller {
    fn poll_mailbox(&mut self, store: &mut dyn Store, now: DateTime<Utc>)
        -> Result<serde_json::Value, String>;
}

/// Optional notification delivery boundary.
pub trait Notifier {
    fn deliver(&mut self, store: &mut dyn Store, now: DateTime<Utc>)
        -> Result<serde_json::Value, String>;
}
