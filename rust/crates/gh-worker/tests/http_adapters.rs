//! Offline tests for `HttpFeedPoller` and `NtfyNotifier` against local ephemeral mock HTTP servers.
//! Never contacts any live external API.

use std::sync::{Arc, Mutex};

use axum::extract::State;
use axum::http::{header, HeaderMap, StatusCode};
use axum::response::IntoResponse;
use axum::routing::{get, post};
use axum::Router;
use chrono::{Duration, TimeZone, Utc};
use gh_core::{Candidate, Profile};
use gh_store::{
    InMemoryStore, LifecycleState, SourceRecord, Store, StoreBackend, TransitionRequest,
};
use gh_worker::{
    parse_feed_links, run_cycle, validate_fetch_url, HttpFeedPoller, NoopMailPoller, NtfyNotifier,
};
use tokio::net::TcpListener;

async fn spawn_mock_server(router: Router) -> String {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        axum::serve(listener, router).await.unwrap();
    });
    format!("http://{addr}")
}

#[test]
fn production_url_validator_rejects_private_and_nonstandard_urls() {
    assert!(validate_fetch_url("https://example.com/feed.xml", false).is_ok());
    assert!(validate_fetch_url("http://127.0.0.1/feed.xml", false).is_err());
    assert!(validate_fetch_url("http://localhost/feed.xml", false).is_err());
    assert!(validate_fetch_url("http://169.254.169.254/latest", false).is_err());
    assert!(validate_fetch_url("http://10.0.0.5/feed.xml", false).is_err());
    assert!(validate_fetch_url("https://example.com:8443/feed.xml", false).is_err());
    assert!(validate_fetch_url("https://user:pass@example.com/feed.xml", false).is_err());
    assert!(validate_fetch_url("ftp://example.com/feed.xml", false).is_err());
}

#[test]
fn feed_parser_handles_atom_and_rejects_dtd() {
    let atom = r#"<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <title>Synthetic Feed</title>
      <entry>
        <title>Item 1</title>
        <link rel="alternate" href="/draws/one"/>
      </entry>
      <entry>
        <title>Item 2</title>
        <link href="https://other.example/draw"/>
      </entry>
    </feed>"#;
    let links = parse_feed_links(atom, "https://example.com/atom.xml", false).unwrap();
    assert_eq!(
        links,
        vec![
            "https://example.com/draws/one".to_string(),
            "https://other.example/draw".to_string()
        ]
    );

    let dtd_feed = r#"<!DOCTYPE rss [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
    <rss><channel><item><link>https://example.com/a</link></item></channel></rss>"#;
    assert!(parse_feed_links(dtd_feed, "https://example.com/rss.xml", false).is_err());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn http_feed_poller_fetches_same_origin_and_holds_cross_origin_links() {
    let mock_router = Router::new()
        .route(
            "/feed.xml",
            get(|| async {
                let xml = r#"<?xml version="1.0" encoding="UTF-8"?>
                <rss version="2.0"><channel>
                  <title>Local Test Feed</title>
                  <item><link>/draws/laptop</link></item>
                  <item><link>https://thirdparty.example/external-draw</link></item>
                </channel></rss>"#;
                (
                    [(header::CONTENT_TYPE, "application/rss+xml; charset=utf-8")],
                    xml,
                )
            }),
        )
        .route(
            "/draws/laptop",
            get(|| async {
                let html = r#"<html><title>Mock Laptop Draw</title>
                <h1>Win a Mock Laptop</h1>
                <p>Sponsor: Mock Corp.</p>
                <p>Open to legal residents of the United States, age 18 or older.</p>
                <p>No purchase necessary.</p>
                </html>"#;
                ([(header::CONTENT_TYPE, "text/html; charset=utf-8")], html)
            }),
        );

    let base_url = spawn_mock_server(mock_router).await;
    let feed_url = format!("{base_url}/feed.xml");

    let now = Utc.with_ymd_and_hms(2030, 2, 1, 12, 0, 0).unwrap();
    let store = StoreBackend::memory();
    store
        .add_source(SourceRecord {
            id: "mock-rss".to_string(),
            url: feed_url.clone(),
            name: "Local Mock RSS".to_string(),
            approved: true,
            enabled: true,
            policy_notes: "Offline mock server".to_string(),
            last_polled: None,
            last_error: None,
            created_at: now - Duration::hours(2),
        })
        .await
        .unwrap();

    let poller = HttpFeedPoller::for_testing().unwrap();
    let result = poller
        .poll_source_backend(&store, "mock-rss", now)
        .await
        .unwrap();
    assert_eq!(result["discovered"], 2);

    let candidates = store.list_candidates(now).await.unwrap();
    assert_eq!(candidates.len(), 2);

    let same_origin_rec = candidates
        .iter()
        .find(|r| r.candidate.url.ends_with("/draws/laptop"))
        .expect("same-origin candidate extracted");
    assert_eq!(same_origin_rec.candidate.minimum_age, Some(18));
    assert!(same_origin_rec.candidate.source_urls.contains(&feed_url));

    let cross_origin_rec = candidates
        .iter()
        .find(|r| r.candidate.url == "https://thirdparty.example/external-draw")
        .expect("cross-origin candidate admitted without fetching");
    assert_eq!(
        cross_origin_rec.candidate.title,
        "Linked giveaway — review source manually"
    );

    let sources = store.sources().await.unwrap();
    assert_eq!(sources[0].last_polled, Some(now));
}

#[derive(Debug, Clone)]
struct CapturedNtfy {
    title: String,
    priority: String,
    click: Option<String>,
    body: String,
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn ntfy_notifier_delivers_urgent_win_and_daily_digest_to_mock_server() {
    let captured: Arc<Mutex<Vec<CapturedNtfy>>> = Arc::new(Mutex::new(Vec::new()));
    let state = captured.clone();

    let mock_router = Router::new().route(
        "/giveaway-topic",
        post(
            |State(log): State<Arc<Mutex<Vec<CapturedNtfy>>>>,
             headers: HeaderMap,
             body: String| async move {
                let title = headers
                    .get("title")
                    .and_then(|v| v.to_str().ok())
                    .unwrap_or("")
                    .to_string();
                let priority = headers
                    .get("priority")
                    .and_then(|v| v.to_str().ok())
                    .unwrap_or("")
                    .to_string();
                let click = headers
                    .get("click")
                    .and_then(|v| v.to_str().ok())
                    .map(str::to_string);
                log.lock().unwrap().push(CapturedNtfy {
                    title,
                    priority,
                    click,
                    body,
                });
                StatusCode::OK.into_response()
            },
        ),
    )
    .with_state(state);

    let base_url = spawn_mock_server(mock_router).await;
    let topic_url = format!("{base_url}/giveaway-topic");

    let now = Utc.with_ymd_and_hms(2030, 3, 1, 12, 0, 0).unwrap();
    let mut store = InMemoryStore::new();
    let prof = Profile {
        country: Some("US".to_string()),
        region: Some("CA".to_string()),
        age: Some(30),
        verified: true,
        ..Profile::default()
    };
    store.save_profile(prof, "operator", None).unwrap();

    // Candidate 1: shortlisted (for daily digest)
    let mut c1 = Candidate::new("https://example.com/shortlisted");
    c1.title = "Shortlisted Draw".to_string();
    c1.sponsor = "Example Inc".to_string();
    c1.sponsor_domain = "example.com".to_string();
    c1.rules_url = Some("https://example.com/rules1".to_string());
    c1.rules_text = "No purchase necessary.".to_string();
    c1.countries = vec!["US".to_string()];
    c1.minimum_age = Some(18);
    c1.deadline = Some(now + Duration::days(5));
    c1.sponsor_verified = true;
    c1.rules_verified = true;
    let r1 = store.ingest(c1, "operator", now).unwrap();
    store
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

    // Candidate 2: transitions all the way to Won (urgent alert)
    let mut c2 = Candidate::new("https://example.com/won-draw");
    c2.title = "Won Laptop".to_string();
    c2.sponsor = "Winner Corp".to_string();
    c2.sponsor_domain = "winner.example".to_string();
    c2.rules_url = Some("https://winner.example/rules".to_string());
    c2.rules_text = "No purchase necessary.".to_string();
    c2.countries = vec!["US".to_string()];
    c2.minimum_age = Some(18);
    c2.deadline = Some(now + Duration::days(5));
    c2.sponsor_verified = true;
    c2.rules_verified = true;
    let r2 = store.ingest(c2, "operator", now).unwrap();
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
    let (r2, _) = store.prepare(&r2.id, r2.version, "operator", now).unwrap();
    let r2 = store
        .transition(
            &r2.id,
            TransitionRequest {
                state: LifecycleState::AwaitingHuman,
                version: r2.version,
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
                state: LifecycleState::SubmittedUnconfirmed,
                version: r2.version,
                evidence: "Entered".to_string(),
                confirmed: true,
                actor: "operator".to_string(),
                minutes: 1.0,
            },
            now,
        )
        .unwrap();
    store
        .transition(
            &r2.id,
            TransitionRequest {
                state: LifecycleState::Won,
                version: r2.version,
                evidence: "Official winner notification".to_string(),
                confirmed: true,
                actor: "operator".to_string(),
                minutes: 0.0,
            },
            now,
        )
        .unwrap();

    let mut poller = HttpFeedPoller::for_testing().unwrap();
    let mut mail = NoopMailPoller;
    let mut notifier = NtfyNotifier::new(
        topic_url,
        Some("https://giveaway.example.test".to_string()),
    )
    .unwrap();

    let detail = run_cycle(&mut store, &mut poller, &mut mail, &mut notifier, now).unwrap();
    assert!(detail.errors.is_empty());
    assert_eq!(detail.notifications.as_ref().unwrap()["delivered"], 2);

    let msgs = captured.lock().unwrap().clone();
    assert_eq!(msgs.len(), 2);
    assert_eq!(msgs[0].title, "Giveaway Hunter: claim review");
    assert_eq!(msgs[0].priority, "high");
    assert_eq!(
        msgs[0].click.as_deref(),
        Some("https://giveaway.example.test")
    );
    assert!(msgs[0].body.contains("Winner Corp"));
    assert!(msgs[0].body.contains("winner.example"));

    assert_eq!(msgs[1].title, "Giveaway Hunter daily digest");
    assert_eq!(msgs[1].priority, "low");
    assert!(msgs[1].body.contains("1 shortlisted"));

    // Second cycle 1 hour later must not re-deliver urgent event or daily digest
    let detail2 = run_cycle(
        &mut store,
        &mut poller,
        &mut mail,
        &mut notifier,
        now + Duration::hours(1),
    )
    .unwrap();
    assert_eq!(detail2.notifications.as_ref().unwrap()["delivered"], 0);
    assert_eq!(captured.lock().unwrap().len(), 2);
}
