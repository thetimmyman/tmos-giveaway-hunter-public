//! Worker cycle runner, dashboard overview builder, live HTTP/ntfy adapters,
//! and Axum web dashboard/API server.

pub mod http_adapters;
pub mod web;

use chrono::{DateTime, Duration, Utc};
use gh_core::EntryFrequency;
use gh_store::{
    CandidateRecord, Heartbeat, LifecycleState, MailPoller, Metrics, Notifier, PublicProfile,
    SourcePoller, SourceRecord, Store, StoreError,
};
use serde::{Deserialize, Serialize};

pub use http_adapters::{
    parse_feed_links, validate_fetch_url, FetchedPage, HttpFeedPoller, HttpFetcher, NtfyNotifier,
};
pub use web::{build_router, WebConfig};

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WorkerCycleDetail {
    pub sources: usize,
    pub expired: usize,
    pub errors: Vec<serde_json::Value>,
    pub mailbox: serde_json::Value,
    pub notifications: Option<serde_json::Value>,
}

/// Run one bounded discovery, expiry, mailbox, and notification cycle.
/// Mirrors `worker.py::cycle` without ever submitting entries.
pub fn run_cycle(
    store: &mut dyn Store,
    source_poller: &mut dyn SourcePoller,
    mail_poller: &mut dyn MailPoller,
    notifier: &mut dyn Notifier,
    now: DateTime<Utc>,
) -> Result<WorkerCycleDetail, StoreError> {
    store.heartbeat(serde_json::json!({ "stage": "starting-cycle" }), now)?;
    let expired = store.expire(now)?;

    let mut detail = WorkerCycleDetail {
        sources: 0,
        expired,
        errors: Vec::new(),
        mailbox: serde_json::json!({ "enabled": false }),
        notifications: None,
    };

    let sources = store.sources()?;
    for source in sources {
        if !source.approved || !source.enabled {
            continue;
        }
        if let Some(last) = source.last_polled {
            if now - last < Duration::hours(1) {
                continue;
            }
        }
        match source_poller.poll_source(store, &source.id, "worker", now) {
            Ok(_) => {
                let _ = store.mark_source_polled(&source.id, now);
                detail.sources += 1;
            }
            Err(err_kind) => {
                // Record error type only; never log credentials, mailbox bodies, or URLs.
                detail.errors.push(serde_json::json!({
                    "source": source.id,
                    "error": err_kind,
                }));
            }
        }
    }

    match mail_poller.poll_mailbox(store, now) {
        Ok(mb) => detail.mailbox = mb,
        Err(err_kind) => detail
            .errors
            .push(serde_json::json!({ "mailbox": err_kind })),
    }

    match notifier.deliver(store, now) {
        Ok(notif) => detail.notifications = Some(notif),
        Err(err_kind) => detail
            .errors
            .push(serde_json::json!({ "notifications": err_kind })),
    }

    let detail_json = serde_json::to_value(&detail).unwrap_or_else(|_| serde_json::json!({}));
    store.heartbeat(detail_json, now)?;
    Ok(detail)
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DashboardOverview {
    pub top_picks: Vec<CandidateRecord>,
    pub closing_soon: Vec<CandidateRecord>,
    pub daily: Vec<CandidateRecord>,
    pub candidates: Vec<CandidateRecord>,
    pub profile: PublicProfile,
    pub metrics: Metrics,
    pub sources: Vec<SourceRecord>,
    pub heartbeat: Option<Heartbeat>,
}

/// Build the bounded dashboard overview at a single evaluation instant.
pub fn build_overview(
    store: &dyn Store,
    now: DateTime<Utc>,
) -> Result<DashboardOverview, StoreError> {
    let candidates = store.list_candidates(now)?;
    let top_picks: Vec<CandidateRecord> = candidates
        .iter()
        .filter(|r| {
            matches!(
                r.state,
                LifecycleState::Discovered | LifecycleState::Shortlisted
            ) && r.ranking.held_reason.is_none()
        })
        .take(5)
        .cloned()
        .collect();

    let mut closing_soon: Vec<CandidateRecord> = candidates
        .iter()
        .filter(|r| r.ranking.closing_soon)
        .cloned()
        .collect();
    closing_soon.sort_by_key(|r| r.candidate.deadline);

    let daily: Vec<CandidateRecord> = candidates
        .iter()
        .filter(|r| {
            matches!(
                r.candidate.entry_frequency,
                EntryFrequency::CalendarDay | EntryFrequency::Rolling24h
            )
        })
        .cloned()
        .collect();

    Ok(DashboardOverview {
        top_picks,
        closing_soon,
        daily,
        candidates,
        profile: store.public_profile()?,
        metrics: store.metrics()?,
        sources: store.sources()?,
        heartbeat: store.latest_heartbeat(),
    })
}

/// No-op mock poller/notifier implementations for offline testing and demos.
#[derive(Debug, Default)]
pub struct NoopSourcePoller;

impl SourcePoller for NoopSourcePoller {
    fn poll_source(
        &mut self,
        _store: &mut dyn Store,
        _source_id: &str,
        _trigger: &str,
        _now: DateTime<Utc>,
    ) -> Result<serde_json::Value, String> {
        Ok(serde_json::json!({ "admitted": 0, "examined": 0, "skipped": {} }))
    }
}

#[derive(Debug, Default)]
pub struct NoopMailPoller;

impl MailPoller for NoopMailPoller {
    fn poll_mailbox(
        &mut self,
        _store: &mut dyn Store,
        _now: DateTime<Utc>,
    ) -> Result<serde_json::Value, String> {
        Ok(serde_json::json!({ "enabled": false }))
    }
}

#[derive(Debug, Default)]
pub struct NoopNotifier;

impl Notifier for NoopNotifier {
    fn deliver(
        &mut self,
        _store: &mut dyn Store,
        _now: DateTime<Utc>,
    ) -> Result<serde_json::Value, String> {
        Ok(serde_json::json!({ "sent": 0 }))
    }
}
