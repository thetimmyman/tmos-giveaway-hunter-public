//! Live PostgreSQL integration test for `PgStore`.
//!
//! Marked `#[ignore]` so `cargo test --workspace` stays 100% offline.
//! Run against an ephemeral `postgres:16-alpine` container with:
//! `GH_TEST_DATABASE_URL=postgres://... cargo test -p gh-store --test pg_live -- --ignored`

use chrono::{Duration, TimeZone, Utc};
use gh_core::{Candidate, Profile};
use gh_store::{
    FernetCipher, LifecycleState, PgStore, SourceRecord, Store, StoreError, TransitionRequest,
};

fn verified_profile() -> Profile {
    let mut p = Profile {
        country: Some("US".to_string()),
        region: Some("CA".to_string()),
        age: Some(30),
        verified: true,
        ..Profile::default()
    };
    p.fields
        .insert("name".to_string(), "Alex Synthetic".to_string());
    p.fields
        .insert("email".to_string(), "alex@example.com".to_string());
    p.fields
        .insert("secret_note".to_string(), "never-prefill".to_string());
    p.validated().unwrap()
}

fn eligible_candidate(url: &str, deadline: chrono::DateTime<Utc>) -> Candidate {
    let mut c = Candidate::new(url);
    c.title = "PG Smoke Laptop Draw".to_string();
    c.sponsor = "Example Corp".to_string();
    c.sponsor_domain = "example.com".to_string();
    c.rules_url = Some("https://example.com/rules".to_string());
    c.rules_text = "No purchase necessary.".to_string();
    c.countries = vec!["US".to_string()];
    c.minimum_age = Some(18);
    c.deadline = Some(deadline);
    c.sponsor_verified = true;
    c.rules_verified = true;
    c.useful_value = Some(500.0);
    c.personal_fields = vec!["name".to_string(), "email".to_string()];
    c.source_urls = vec![url.to_string()];
    c.observed_at = deadline - Duration::days(10);
    c.validated().unwrap()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
#[ignore = "requires ephemeral PostgreSQL via GH_TEST_DATABASE_URL"]
async fn pg_store_migrations_lifecycle_and_smoke() {
    let db_url = std::env::var("GH_TEST_DATABASE_URL")
        .expect("GH_TEST_DATABASE_URL must be set for pg_live test");
    let key = FernetCipher::generate_key();
    let store = PgStore::connect(&db_url, &key).await.unwrap();

    // Idempotent migrations
    store.migrate().await.unwrap();
    store.migrate().await.unwrap();

    let now = Utc.with_ymd_and_hms(2030, 1, 1, 12, 0, 0).unwrap();

    // Profile save + Fernet encryption + optimistic locking
    let prof = store
        .save_profile_async(verified_profile(), "operator", Some(1))
        .await
        .unwrap();
    assert_eq!(prof.version, 2);
    assert!(prof.profile.fields.is_empty());
    assert_eq!(
        prof.available_fields,
        vec!["email", "name", "secret_note"]
    );
    assert!(matches!(
        store
            .save_profile_async(verified_profile(), "operator", Some(1))
            .await,
        Err(StoreError::Conflict(_))
    ));

    // Ingest + dedup merge
    let dl = now + Duration::days(5);
    let rec = store
        .ingest_async(eligible_candidate("https://example.com/draw", dl), "operator", now)
        .await
        .unwrap();
    let dup = store
        .ingest_async(
            eligible_candidate("https://example.com/draw?utm_source=pg", dl),
            "operator",
            now,
        )
        .await
        .unwrap();
    assert_eq!(dup.id, rec.id);
    assert_eq!(dup.candidate.source_urls.len(), 2);

    // Full lifecycle: shortlist -> prepare -> review -> awaiting-human -> submitted -> confirmed
    let rec = store
        .transition_async(
            &rec.id,
            TransitionRequest {
                state: LifecycleState::Shortlisted,
                version: rec.version,
                evidence: String::new(),
                confirmed: false,
                actor: "operator".to_string(),
                minutes: 0.0,
            },
            now,
        )
        .await
        .unwrap();
    let (rec, card) = store
        .prepare_async(&rec.id, rec.version, "operator", now)
        .await
        .unwrap();
    assert_eq!(rec.state, LifecycleState::Prepared);
    assert_eq!(
        card.fields.get("name").map(String::as_str),
        Some("Alex Synthetic")
    );
    assert!(!card.fields.contains_key("secret_note"));

    let rec = store
        .transition_async(
            &rec.id,
            TransitionRequest {
                state: LifecycleState::AwaitingHuman,
                version: rec.version,
                evidence: String::new(),
                confirmed: false,
                actor: "operator".to_string(),
                minutes: 0.0,
            },
            now,
        )
        .await
        .unwrap();
    let rec = store
        .transition_async(
            &rec.id,
            TransitionRequest {
                state: LifecycleState::SubmittedUnconfirmed,
                version: rec.version,
                evidence: "PG smoke screenshot".to_string(),
                confirmed: true,
                actor: "operator".to_string(),
                minutes: 4.5,
            },
            now,
        )
        .await
        .unwrap();
    let rec = store
        .transition_async(
            &rec.id,
            TransitionRequest {
                state: LifecycleState::Confirmed,
                version: rec.version,
                evidence: "PG smoke confirmation".to_string(),
                confirmed: true,
                actor: "operator".to_string(),
                minutes: 0.0,
            },
            now,
        )
        .await
        .unwrap();
    assert_eq!(rec.state, LifecycleState::Confirmed);

    // Single-entry cooldown blocks re-prepare
    assert!(matches!(
        store
            .prepare_async(&rec.id, rec.version, "operator", now + Duration::days(1))
            .await,
        Err(StoreError::Conflict(_))
    ));

    // Metrics, submissions, events, receipts
    let metrics = store.metrics_async().await.unwrap();
    assert_eq!(metrics.total, 1);
    assert_eq!(metrics.confirmed_entries, 1);
    assert!((metrics.minutes - 4.5).abs() < 1e-6);

    let subs = store.submissions_async(&rec.id).await.unwrap();
    assert_eq!(subs.len(), 1);

    let events = store.events_async(Some(&rec.id)).await.unwrap();
    assert!(events.len() >= 5);

    assert!(store.receipts_async().await.unwrap().is_empty());

    // Sources + heartbeat + expiry + sync Store trait check
    store
        .add_source_async(SourceRecord {
            id: "pg-src-1".to_string(),
            url: "https://example.com/feed.xml".to_string(),
            name: "PG Test Feed".to_string(),
            approved: true,
            enabled: true,
            policy_notes: "Approved in PG test".to_string(),
            last_polled: None,
            last_error: None,
            created_at: now,
        })
        .await
        .unwrap();
    store.mark_source_polled_async("pg-src-1", now).await.unwrap();
    store
        .set_source_enabled_async("pg-src-1", false, "operator")
        .await
        .unwrap();
    let sources = store.sources_async().await.unwrap();
    assert_eq!(sources.len(), 1);
    assert!(!sources[0].enabled);

    store
        .heartbeat_async(serde_json::json!({ "stage": "pg-smoke" }), now)
        .await
        .unwrap();
    let health = store.health_async(now + Duration::seconds(10)).await.unwrap();
    assert_eq!(health.database, "ok");
    assert!(health.worker_healthy);

    // Verify sync Store trait delegation works too
    let sync_list = Store::list_candidates(&store, now).unwrap();
    assert_eq!(sync_list.len(), 1);

    // Expiry check on a past-deadline candidate
    let mut expired_c = Candidate::new("https://example.com/old-draw");
    expired_c.deadline = Some(now - Duration::hours(1));
    expired_c.observed_at = now - Duration::days(2);
    let old = store.ingest_async(expired_c, "operator", now).await.unwrap();
    let expired_count = store.expire_async(now).await.unwrap();
    assert_eq!(expired_count, 1);
    assert_eq!(
        store.get_async(&old.id, now).await.unwrap().state,
        LifecycleState::Expired
    );

    // Notification cursor roundtrip
    let cursor = store.notification_cursor_async().await.unwrap();
    assert_eq!(cursor.last_seq, 0);
    store
        .update_notification_cursor_async(42, Some(now))
        .await
        .unwrap();
    let cursor2 = store.notification_cursor_async().await.unwrap();
    assert_eq!(cursor2.last_seq, 42);
    assert_eq!(cursor2.last_digest, Some(now));
}
