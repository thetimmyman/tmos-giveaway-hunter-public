//! Unified async-capable store backend wrapping `InMemoryStore` or `PgStore`.

use std::sync::{Arc, Mutex};

use chrono::{DateTime, Utc};
use gh_core::{Candidate, Profile};

use crate::error::StoreError;
use crate::memory::InMemoryStore;
use crate::pg::PgStore;
use crate::traits::{
    CandidateRecord, EventRecord, HealthStatus, Heartbeat, Metrics, PublicProfile, ReceiptRecord,
    ReviewCard, SourceRecord, Store, Submission, TransitionRequest,
};

#[derive(Debug, Clone)]
pub enum StoreBackend {
    Memory(Arc<Mutex<InMemoryStore>>),
    Postgres(PgStore),
}

impl StoreBackend {
    pub fn memory() -> Self {
        Self::Memory(Arc::new(Mutex::new(InMemoryStore::new())))
    }

    pub fn from_memory(store: InMemoryStore) -> Self {
        Self::Memory(Arc::new(Mutex::new(store)))
    }

    pub fn from_postgres(store: PgStore) -> Self {
        Self::Postgres(store)
    }

    pub async fn health(&self, now: DateTime<Utc>) -> Result<HealthStatus, StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().health(now),
            Self::Postgres(pg) => pg.health_async(now).await,
        }
    }

    pub async fn public_profile(&self) -> Result<PublicProfile, StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().public_profile(),
            Self::Postgres(pg) => pg.public_profile_async().await,
        }
    }

    pub async fn save_profile(
        &self,
        profile: Profile,
        actor: &str,
        expected_version: Option<u64>,
    ) -> Result<PublicProfile, StoreError> {
        match self {
            Self::Memory(m) => m
                .lock()
                .unwrap()
                .save_profile(profile, actor, expected_version),
            Self::Postgres(pg) => pg.save_profile_async(profile, actor, expected_version).await,
        }
    }

    pub async fn get(&self, id: &str, now: DateTime<Utc>) -> Result<CandidateRecord, StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().get(id, now),
            Self::Postgres(pg) => pg.get_async(id, now).await,
        }
    }

    pub async fn list_candidates(
        &self,
        now: DateTime<Utc>,
    ) -> Result<Vec<CandidateRecord>, StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().list_candidates(now),
            Self::Postgres(pg) => pg.list_candidates_async(now).await,
        }
    }

    pub async fn ingest(
        &self,
        candidate: Candidate,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().ingest(candidate, actor, now),
            Self::Postgres(pg) => pg.ingest_async(candidate, actor, now).await,
        }
    }

    pub async fn update(
        &self,
        id: &str,
        updated: Candidate,
        expected_version: u64,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError> {
        match self {
            Self::Memory(m) => m
                .lock()
                .unwrap()
                .update(id, updated, expected_version, actor, now),
            Self::Postgres(pg) => {
                pg.update_async(id, updated, expected_version, actor, now)
                    .await
            }
        }
    }

    pub async fn prepare(
        &self,
        id: &str,
        expected_version: u64,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<(CandidateRecord, ReviewCard), StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().prepare(id, expected_version, actor, now),
            Self::Postgres(pg) => pg.prepare_async(id, expected_version, actor, now).await,
        }
    }

    pub async fn review(&self, id: &str, now: DateTime<Utc>) -> Result<ReviewCard, StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().review(id, now),
            Self::Postgres(pg) => pg.review_async(id, now).await,
        }
    }

    pub async fn transition(
        &self,
        id: &str,
        req: TransitionRequest,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().transition(id, req, now),
            Self::Postgres(pg) => pg.transition_async(id, req, now).await,
        }
    }

    pub async fn submissions(&self, candidate_id: &str) -> Result<Vec<Submission>, StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().submissions(candidate_id),
            Self::Postgres(pg) => pg.submissions_async(candidate_id).await,
        }
    }

    pub async fn events(
        &self,
        candidate_id: Option<&str>,
    ) -> Result<Vec<EventRecord>, StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().events(candidate_id),
            Self::Postgres(pg) => pg.events_async(candidate_id).await,
        }
    }

    pub async fn metrics(&self) -> Result<Metrics, StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().metrics(),
            Self::Postgres(pg) => pg.metrics_async().await,
        }
    }

    pub async fn sources(&self) -> Result<Vec<SourceRecord>, StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().sources(),
            Self::Postgres(pg) => pg.sources_async().await,
        }
    }

    pub async fn add_source(&self, source: SourceRecord) -> Result<(), StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().add_source(source),
            Self::Postgres(pg) => pg.add_source_async(source).await,
        }
    }

    pub async fn set_source_enabled(
        &self,
        source_id: &str,
        enabled: bool,
        actor: &str,
    ) -> Result<(), StoreError> {
        match self {
            Self::Memory(m) => m
                .lock()
                .unwrap()
                .set_source_enabled(source_id, enabled, actor),
            Self::Postgres(pg) => {
                pg.set_source_enabled_async(source_id, enabled, actor)
                    .await
            }
        }
    }

    pub async fn mark_source_polled(
        &self,
        source_id: &str,
        now: DateTime<Utc>,
    ) -> Result<(), StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().mark_source_polled(source_id, now),
            Self::Postgres(pg) => pg.mark_source_polled_async(source_id, now).await,
        }
    }

    pub async fn receipts(&self) -> Result<Vec<ReceiptRecord>, StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().receipts(),
            Self::Postgres(pg) => pg.receipts_async().await,
        }
    }

    pub async fn expire(&self, now: DateTime<Utc>) -> Result<usize, StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().expire(now),
            Self::Postgres(pg) => pg.expire_async(now).await,
        }
    }

    pub async fn heartbeat(
        &self,
        detail: serde_json::Value,
        now: DateTime<Utc>,
    ) -> Result<(), StoreError> {
        match self {
            Self::Memory(m) => m.lock().unwrap().heartbeat(detail, now),
            Self::Postgres(pg) => pg.heartbeat_async(detail, now).await,
        }
    }

    pub async fn latest_heartbeat(&self) -> Result<Option<Heartbeat>, StoreError> {
        match self {
            Self::Memory(m) => Ok(m.lock().unwrap().latest_heartbeat()),
            Self::Postgres(pg) => pg.latest_heartbeat_async().await,
        }
    }
}
