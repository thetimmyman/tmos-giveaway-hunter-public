//! Offline tests for worker cycle orchestration and dashboard overview builder.

use chrono::{DateTime, Duration, TimeZone, Utc};
use gh_core::{Candidate, EntryFrequency};
use gh_store::{InMemoryStore, LifecycleState, SourcePoller, SourceRecord, Store};
use gh_worker::{build_overview, run_cycle, NoopMailPoller, NoopNotifier};

fn now_2030() -> DateTime<Utc> {
    Utc.with_ymd_and_hms(2030, 1, 1, 12, 0, 0).unwrap()
}

struct MockPoller {
    polled: Vec<String>,
    fail_id: Option<String>,
}

impl SourcePoller for MockPoller {
    fn poll_source(
        &mut self,
        _store: &mut dyn Store,
        source_id: &str,
        _trigger: &str,
        _now: DateTime<Utc>,
    ) -> Result<serde_json::Value, String> {
        if self.fail_id.as_deref() == Some(source_id) {
            return Err("TimeoutError".to_string());
        }
        self.polled.push(source_id.to_string());
        Ok(serde_json::json!({ "admitted": 1, "examined": 1, "skipped": {} }))
    }
}

#[test]
fn worker_cycle_respects_approval_cooldown_expiry_and_isolates_errors() {
    let now = now_2030();
    let mut store = InMemoryStore::new();

    // Past-deadline candidate should expire during cycle
    let mut old = Candidate::new("https://example.com/expired");
    old.deadline = Some(now - Duration::hours(1));
    old.observed_at = now - Duration::days(2);
    let old_rec = store.ingest(old, "operator", now).unwrap();

    // Sources: one due, one recently polled, one unapproved, one failing
    store
        .add_source(SourceRecord {
            id: "src-due".to_string(),
            url: "https://example.com/feed1".to_string(),
            name: "Due Feed".to_string(),
            approved: true,
            enabled: true,
            policy_notes: "ok".to_string(),
            last_polled: Some(now - Duration::hours(2)),
            last_error: None,
            created_at: now - Duration::days(1),
        })
        .unwrap();
    store
        .add_source(SourceRecord {
            id: "src-recent".to_string(),
            url: "https://example.com/feed2".to_string(),
            name: "Recent Feed".to_string(),
            approved: true,
            enabled: true,
            policy_notes: "ok".to_string(),
            last_polled: Some(now - Duration::minutes(30)),
            last_error: None,
            created_at: now - Duration::days(1),
        })
        .unwrap();
    store
        .add_source(SourceRecord {
            id: "src-unapproved".to_string(),
            url: "https://example.com/feed3".to_string(),
            name: "Unapproved Feed".to_string(),
            approved: false,
            enabled: true,
            policy_notes: String::new(),
            last_polled: None,
            last_error: None,
            created_at: now - Duration::days(1),
        })
        .unwrap();
    store
        .add_source(SourceRecord {
            id: "src-fail".to_string(),
            url: "https://example.com/feed4".to_string(),
            name: "Failing Feed".to_string(),
            approved: true,
            enabled: true,
            policy_notes: "ok".to_string(),
            last_polled: None,
            last_error: None,
            created_at: now - Duration::days(1),
        })
        .unwrap();

    let mut poller = MockPoller {
        polled: Vec::new(),
        fail_id: Some("src-fail".to_string()),
    };
    let mut mail = NoopMailPoller;
    let mut notifier = NoopNotifier;

    let detail = run_cycle(&mut store, &mut poller, &mut mail, &mut notifier, now).unwrap();
    assert_eq!(detail.expired, 1);
    assert_eq!(detail.sources, 1);
    assert_eq!(poller.polled, vec!["src-due"]);
    assert_eq!(detail.errors.len(), 1);
    assert_eq!(detail.errors[0]["source"], "src-fail");
    assert_eq!(detail.errors[0]["error"], "TimeoutError");

    assert_eq!(store.get(&old_rec.id, now).unwrap().state, LifecycleState::Expired);
    assert!(store.latest_heartbeat().is_some());
}

#[test]
fn dashboard_overview_builds_top_picks_closing_soon_and_daily() {
    let now = now_2030();
    let mut store = InMemoryStore::new();

    // 1. Daily draw closing in 2 days
    let mut daily = Candidate::new("https://example.com/daily");
    daily.title = "Daily Laptop Draw".to_string();
    daily.category = "computers".to_string();
    daily.deadline = Some(now + Duration::days(2));
    daily.entry_frequency = EntryFrequency::CalendarDay;
    daily.entry_timezone = Some("America/New_York".to_string());
    daily.observed_at = now;
    store.ingest(daily, "operator", now).unwrap();

    // 2. Held draw (Pinterest) should not appear in top_picks
    let mut held = Candidate::new("https://www.pinterest.com/pin/999");
    held.title = "Giveaway ideas".to_string();
    held.observed_at = now;
    store.ingest(held, "operator", now).unwrap();

    // 3. Future draw closing in 14 days
    let mut future = Candidate::new("https://example.com/future");
    future.title = "Monitor Draw".to_string();
    future.category = "monitors".to_string();
    future.deadline = Some(now + Duration::days(14));
    future.observed_at = now;
    store.ingest(future, "operator", now).unwrap();

    let overview = build_overview(&store, now).unwrap();
    assert_eq!(overview.candidates.len(), 3);
    assert_eq!(overview.top_picks.len(), 2);
    assert_eq!(overview.top_picks[0].candidate.title, "Daily Laptop Draw");
    assert_eq!(overview.closing_soon.len(), 1);
    assert_eq!(overview.daily.len(), 1);
}
