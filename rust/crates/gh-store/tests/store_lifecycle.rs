//! Integration tests for `InMemoryStore` lifecycle, optimistic locking,
//! profile invalidation, deduplication, draw-alias protection, and cooldowns.

use chrono::{DateTime, Duration, TimeZone, Utc};
use gh_core::{Candidate, EntryFrequency, Profile};
use gh_store::{InMemoryStore, LifecycleState, Store, StoreError, TransitionRequest};

fn t(y: i32, m: u32, d: u32, h: u32) -> DateTime<Utc> {
    Utc.with_ymd_and_hms(y, m, d, h, 0, 0).unwrap()
}

fn verified_profile() -> Profile {
    let mut p = Profile {
        country: Some("US".to_string()),
        region: Some("CA".to_string()),
        age: Some(30),
        verified: true,
        ..Profile::default()
    };
    p.fields.insert("name".to_string(), "Alex Synthetic".to_string());
    p.fields.insert("email".to_string(), "alex@example.com".to_string());
    p.fields.insert("secret_note".to_string(), "should-never-prefill".to_string());
    p.validated().unwrap()
}

fn eligible_candidate(url: &str, deadline: DateTime<Utc>) -> Candidate {
    let mut c = Candidate::new(url);
    c.title = "Synthetic Laptop Draw".to_string();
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
    c.observed_at = deadline - Duration::days(30);
    c.validated().unwrap()
}

#[test]
fn full_entry_lifecycle_and_profile_redaction() {
    let now = t(2030, 1, 1, 12);
    let mut store = InMemoryStore::new();
    let pub_prof = store
        .save_profile(verified_profile(), "operator", Some(1))
        .unwrap();
    assert_eq!(pub_prof.version, 2);
    assert!(pub_prof.profile.fields.is_empty());
    assert_eq!(pub_prof.available_fields, vec!["email", "name", "secret_note"]);

    // Version conflict on stale profile version
    assert!(matches!(
        store.save_profile(verified_profile(), "operator", Some(1)),
        Err(StoreError::Conflict(_))
    ));

    let rec = store
        .ingest(
            eligible_candidate("https://example.com/draw", now + Duration::days(5)),
            "operator",
            now,
        )
        .unwrap();
    assert_eq!(rec.state, LifecycleState::Discovered);

    // Dedup ingest with tracking params merges source_urls into the same record
    let dup = store
        .ingest(
            eligible_candidate(
                "https://example.com/draw?utm_source=rss",
                now + Duration::days(5),
            ),
            "operator",
            now,
        )
        .unwrap();
    assert_eq!(dup.id, rec.id);
    assert_eq!(dup.candidate.source_urls.len(), 2);

    // Shortlist -> Prepare -> Review -> AwaitingHuman -> SubmittedUnconfirmed -> Confirmed
    let rec = store
        .transition(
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
        .unwrap();
    let (rec, card) = store.prepare(&rec.id, rec.version, "operator", now).unwrap();
    assert_eq!(rec.state, LifecycleState::Prepared);
    assert_eq!(card.fields.get("name").map(String::as_str), Some("Alex Synthetic"));
    assert!(!card.fields.contains_key("secret_note"));

    let rec = store
        .transition(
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
        .unwrap();

    // Unconfirmed submission without evidence is refused
    assert!(matches!(
        store.transition(
            &rec.id,
            TransitionRequest {
                state: LifecycleState::SubmittedUnconfirmed,
                version: rec.version,
                evidence: String::new(),
                confirmed: true,
                actor: "operator".to_string(),
                minutes: 3.0,
            },
            now,
        ),
        Err(StoreError::Conflict(_))
    ));

    let rec = store
        .transition(
            &rec.id,
            TransitionRequest {
                state: LifecycleState::SubmittedUnconfirmed,
                version: rec.version,
                evidence: "Confirmation page screenshot #1".to_string(),
                confirmed: true,
                actor: "operator".to_string(),
                minutes: 3.5,
            },
            now,
        )
        .unwrap();

    let rec = store
        .transition(
            &rec.id,
            TransitionRequest {
                state: LifecycleState::Confirmed,
                version: rec.version,
                evidence: "Receipt email matched".to_string(),
                confirmed: true,
                actor: "operator".to_string(),
                minutes: 0.0,
            },
            now,
        )
        .unwrap();
    assert_eq!(rec.state, LifecycleState::Confirmed);

    // Single-entry draw cannot be prepared again
    assert!(matches!(
        store.prepare(&rec.id, rec.version, "operator", now + Duration::days(2)),
        Err(StoreError::Conflict(_))
    ));

    let metrics = store.metrics().unwrap();
    assert_eq!(metrics.confirmed_entries, 1);
    assert!((metrics.minutes - 3.5).abs() < 1e-9);
}

#[test]
fn calendar_day_dst_and_rolling_cooldowns_enforce_resets() {
    let mut store = InMemoryStore::new();
    store
        .save_profile(verified_profile(), "operator", None)
        .unwrap();

    // March 10, 2030 is DST spring-forward in America/New_York (23h day).
    let submit_time = t(2030, 3, 10, 5);
    let mut c = eligible_candidate("https://example.com/daily", submit_time + Duration::days(10));
    c.entry_frequency = EntryFrequency::CalendarDay;
    c.entry_timezone = Some("America/New_York".to_string());

    let rec = store.ingest(c, "operator", submit_time).unwrap();
    let rec = store
        .transition(
            &rec.id,
            TransitionRequest {
                state: LifecycleState::Shortlisted,
                version: rec.version,
                evidence: String::new(),
                confirmed: false,
                actor: "operator".to_string(),
                minutes: 0.0,
            },
            submit_time,
        )
        .unwrap();
    let (rec, _) = store.prepare(&rec.id, rec.version, "operator", submit_time).unwrap();
    let rec = store
        .transition(
            &rec.id,
            TransitionRequest {
                state: LifecycleState::AwaitingHuman,
                version: rec.version,
                evidence: String::new(),
                confirmed: false,
                actor: "operator".to_string(),
                minutes: 0.0,
            },
            submit_time,
        )
        .unwrap();
    let rec = store
        .transition(
            &rec.id,
            TransitionRequest {
                state: LifecycleState::SubmittedUnconfirmed,
                version: rec.version,
                evidence: "Entered".to_string(),
                confirmed: true,
                actor: "operator".to_string(),
                minutes: 2.0,
            },
            submit_time,
        )
        .unwrap();
    let rec = store
        .transition(
            &rec.id,
            TransitionRequest {
                state: LifecycleState::Confirmed,
                version: rec.version,
                evidence: "Confirmed".to_string(),
                confirmed: true,
                actor: "operator".to_string(),
                minutes: 0.0,
            },
            submit_time,
        )
        .unwrap();

    // At 03:59 UTC on March 11 (23:59 EDT on March 10), still blocked!
    let before_midnight = Utc.with_ymd_and_hms(2030, 3, 11, 3, 59, 0).unwrap();
    assert!(matches!(
        store.prepare(&rec.id, rec.version, "operator", before_midnight),
        Err(StoreError::Conflict(_))
    ));

    // At 04:00 UTC on March 11 (00:00 EDT on March 11), reset!
    let after_midnight = Utc.with_ymd_and_hms(2030, 3, 11, 4, 0, 0).unwrap();
    let (prepared_again, _) = store
        .prepare(&rec.id, rec.version, "operator", after_midnight)
        .unwrap();
    assert_eq!(prepared_again.state, LifecycleState::Prepared);
}

#[test]
fn draw_alias_blocks_duplicate_entry_across_different_landing_urls() {
    let now = t(2030, 1, 1, 12);
    let dl = now + Duration::days(10);
    let mut store = InMemoryStore::new();
    store
        .save_profile(verified_profile(), "operator", None)
        .unwrap();

    let c1 = eligible_candidate("https://directory-a.example/promo", dl);
    let c2 = eligible_candidate("https://directory-b.example/promo", dl);

    let r1 = store.ingest(c1, "operator", now).unwrap();
    let r2 = store.ingest(c2, "operator", now).unwrap();
    assert_ne!(r1.id, r2.id);

    let r1 = store
        .transition(
            &r1.id,
            TransitionRequest {
                state: LifecycleState::Shortlisted,
                version: r1.version,
                evidence: String::new(),
                confirmed: false,
                actor: "operator".to_string(),
                minutes: 0.0,
            },
            now,
        )
        .unwrap();
    let (r1, _) = store.prepare(&r1.id, r1.version, "operator", now).unwrap();
    let _r1 = store
        .transition(
            &r1.id,
            TransitionRequest {
                state: LifecycleState::AwaitingHuman,
                version: r1.version,
                evidence: String::new(),
                confirmed: false,
                actor: "operator".to_string(),
                minutes: 0.0,
            },
            now,
        )
        .unwrap();

    let r2 = store
        .transition(
            &r2.id,
            TransitionRequest {
                state: LifecycleState::Shortlisted,
                version: r2.version,
                evidence: String::new(),
                confirmed: false,
                actor: "operator".to_string(),
                minutes: 0.0,
            },
            now,
        )
        .unwrap();

    // Preparing alias r2 while r1 has a reservation must fail!
    let err = store.prepare(&r2.id, r2.version, "operator", now).unwrap_err();
    assert!(matches!(err, StoreError::Conflict(ref m) if m.contains("Possible duplicate draw")));
}

#[test]
fn profile_change_invalidates_prepared_review() {
    let now = t(2030, 1, 1, 12);
    let mut store = InMemoryStore::new();
    store
        .save_profile(verified_profile(), "operator", None)
        .unwrap();

    let rec = store
        .ingest(
            eligible_candidate("https://example.com/draw", now + Duration::days(5)),
            "operator",
            now,
        )
        .unwrap();
    let rec = store
        .transition(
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
        .unwrap();
    let (rec, _) = store.prepare(&rec.id, rec.version, "operator", now).unwrap();

    // Editing profile invalidates review & handoff
    store
        .save_profile(verified_profile(), "operator", None)
        .unwrap();
    assert!(matches!(
        store.review(&rec.id, now),
        Err(StoreError::Conflict(_))
    ));
    assert!(matches!(
        store.transition(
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
        ),
        Err(StoreError::Conflict(_))
    ));
}
