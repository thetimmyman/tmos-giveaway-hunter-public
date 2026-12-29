//! Offline integration tests for the Axum HTTP dashboard and JSON API.

use axum::body::Body;
use axum::http::{header, Method, Request, StatusCode};
use chrono::{Duration, Utc};
use gh_core::{Candidate, Profile};
use gh_store::StoreBackend;
use gh_worker::{build_router, HttpFeedPoller, WebConfig};
use http_body_util::BodyExt;
use serde_json::{json, Value};
use tower::ServiceExt;

const TEST_TOKEN: &str = "0123456789abcdef0123456789abcdef01234567";

fn test_app() -> axum::Router {
    let store = StoreBackend::memory();
    let poller = HttpFeedPoller::for_testing().unwrap();
    build_router(
        store,
        poller,
        WebConfig {
            api_token: TEST_TOKEN.to_string(),
            cookie_secure: false,
            static_dir: None,
        },
    )
    .unwrap()
}

async fn read_json(resp: axum::response::Response) -> Value {
    let bytes = resp.into_body().collect().await.unwrap().to_bytes();
    serde_json::from_slice(&bytes).unwrap()
}

fn authed_json(method: Method, uri: &str, body: Value) -> Request<Body> {
    Request::builder()
        .method(method)
        .uri(uri)
        .header(header::AUTHORIZATION, format!("Bearer {TEST_TOKEN}"))
        .header(header::CONTENT_TYPE, "application/json")
        .header("x-actor", "test-operator")
        .body(Body::from(body.to_string()))
        .unwrap()
}

fn authed_get(uri: &str) -> Request<Body> {
    Request::builder()
        .method(Method::GET)
        .uri(uri)
        .header(header::AUTHORIZATION, format!("Bearer {TEST_TOKEN}"))
        .body(Body::empty())
        .unwrap()
}

#[tokio::test]
async fn security_headers_auth_and_session_cookie_flow() {
    let app = test_app();

    // Rejects short API token at construction
    assert!(build_router(
        StoreBackend::memory(),
        HttpFeedPoller::for_testing().unwrap(),
        WebConfig {
            api_token: "too-short".to_string(),
            cookie_secure: false,
            static_dir: None,
        }
    )
    .is_err());

    // /healthz works unauthenticated and carries security headers
    let resp = app
        .clone()
        .oneshot(Request::get("/healthz").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    assert_eq!(resp.headers().get(header::CACHE_CONTROL).unwrap(), "no-store");
    assert_eq!(
        resp.headers().get(header::X_CONTENT_TYPE_OPTIONS).unwrap(),
        "nosniff"
    );
    assert_eq!(
        resp.headers().get(header::REFERRER_POLICY).unwrap(),
        "no-referrer"
    );
    assert!(resp.headers().contains_key(header::CONTENT_SECURITY_POLICY));
    assert_eq!(read_json(resp).await, json!({ "ok": true }));

    // / returns fallback HTML dashboard
    let resp = app
        .clone()
        .oneshot(Request::get("/").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);

    // /api/v1/overview requires authentication
    let resp = app
        .clone()
        .oneshot(Request::get("/api/v1/overview").body(Body::empty()).unwrap())
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::UNAUTHORIZED);

    // Non-JSON POST is rejected with 415
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/session")
                .header(header::CONTENT_TYPE, "text/plain")
                .body(Body::from("hello"))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::UNSUPPORTED_MEDIA_TYPE);

    // Cross-origin POST is rejected with 403
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/session")
                .header(header::CONTENT_TYPE, "application/json")
                .header(header::HOST, "giveaway.local:8761")
                .header(header::ORIGIN, "https://evil.example")
                .body(Body::from(json!({ "token": TEST_TOKEN }).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::FORBIDDEN);

    // Login via /session sets HttpOnly SameSite=Strict cookie
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::POST)
                .uri("/session")
                .header(header::CONTENT_TYPE, "application/json")
                .body(Body::from(json!({ "token": TEST_TOKEN }).to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let set_cookie = resp
        .headers()
        .get(header::SET_COOKIE)
        .unwrap()
        .to_str()
        .unwrap()
        .to_string();
    assert!(set_cookie.contains("gh_session="));
    assert!(set_cookie.contains("HttpOnly"));
    assert!(set_cookie.contains("SameSite=Strict"));

    // Cookie authenticates /api/v1/overview
    let cookie_pair = set_cookie.split(';').next().unwrap();
    let resp = app
        .clone()
        .oneshot(
            Request::builder()
                .method(Method::GET)
                .uri("/api/v1/overview")
                .header(header::COOKIE, cookie_pair)
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let body = read_json(resp).await;
    assert_eq!(body["policy"], "Operator completes every contest submission.");
}

#[tokio::test]
async fn full_api_lifecycle_profile_intake_prepare_review_and_sources() {
    let app = test_app();

    // 1. Save verified profile
    let mut prof = Profile {
        country: Some("US".to_string()),
        region: Some("CA".to_string()),
        age: Some(30),
        verified: true,
        ..Profile::default()
    };
    prof.fields
        .insert("name".to_string(), "Alex Synthetic".to_string());
    prof.fields
        .insert("email".to_string(), "alex@example.com".to_string());
    prof.fields
        .insert("private_note".to_string(), "never-prefill".to_string());

    let resp = app
        .clone()
        .oneshot(authed_json(
            Method::PUT,
            "/api/v1/profile",
            json!({ "profile": prof, "version": 1 }),
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let prof_json = read_json(resp).await;
    assert_eq!(prof_json["version"], 2);
    assert_eq!(prof_json["profile"]["fields"], json!({}));

    // 2. Intake candidate with verified rules
    let dl = Utc::now() + Duration::days(7);
    let mut c = Candidate::new("https://example.com/draw");
    c.title = "Synthetic Monitor Giveaway".to_string();
    c.sponsor = "Example Corp".to_string();
    c.sponsor_domain = "example.com".to_string();
    c.rules_url = Some("https://example.com/rules".to_string());
    c.rules_text = "No purchase necessary. Open to US residents 18+.".to_string();
    c.countries = vec!["US".to_string()];
    c.minimum_age = Some(18);
    c.deadline = Some(dl);
    c.sponsor_verified = true;
    c.rules_verified = true;
    c.useful_value = Some(400.0);
    c.personal_fields = vec!["name".to_string(), "email".to_string()];

    let resp = app
        .clone()
        .oneshot(authed_json(
            Method::POST,
            "/api/v1/candidates",
            json!({ "candidate": c }),
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let rec = read_json(resp).await;
    let cid = rec["id"].as_str().unwrap().to_string();
    assert_eq!(rec["state"], "discovered");

    // 3. Rules preview on pasted text
    let resp = app
        .clone()
        .oneshot(authed_json(
            Method::POST,
            &format!("/api/v1/candidates/{cid}/rules-preview"),
            json!({
                "version": rec["version"],
                "url": "https://example.com/rules",
                "text": "Official Rules: Open to US residents age 18+. Void in NY. No purchase necessary."
            }),
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let preview = read_json(resp).await;
    assert_eq!(preview["id"], cid);
    assert!(preview["rule_signals"].is_object());

    // 4. Shortlist -> Prepare -> Review -> AwaitingHuman -> SubmittedUnconfirmed -> Confirmed
    let resp = app
        .clone()
        .oneshot(authed_json(
            Method::POST,
            &format!("/api/v1/candidates/{cid}/transition"),
            json!({ "state": "shortlisted", "version": rec["version"] }),
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let rec = read_json(resp).await;

    let resp = app
        .clone()
        .oneshot(authed_json(
            Method::POST,
            &format!("/api/v1/candidates/{cid}/prepare"),
            json!({ "version": rec["version"] }),
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let prepared = read_json(resp).await;
    assert_eq!(prepared["record"]["state"], "prepared");
    assert_eq!(prepared["review"]["fields"]["name"], "Alex Synthetic");
    assert!(prepared["review"]["fields"].get("private_note").is_none());

    let resp = app
        .clone()
        .oneshot(authed_get(&format!("/api/v1/candidates/{cid}/review")))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);

    let resp = app
        .clone()
        .oneshot(authed_json(
            Method::POST,
            &format!("/api/v1/candidates/{cid}/transition"),
            json!({ "state": "awaiting-human", "version": prepared["record"]["version"] }),
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let rec = read_json(resp).await;

    let resp = app
        .clone()
        .oneshot(authed_json(
            Method::POST,
            &format!("/api/v1/candidates/{cid}/transition"),
            json!({
                "state": "submitted-unconfirmed",
                "version": rec["version"],
                "confirmed": true,
                "evidence": "Screenshot saved",
                "minutes": 2.5
            }),
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let rec = read_json(resp).await;

    let resp = app
        .clone()
        .oneshot(authed_json(
            Method::POST,
            &format!("/api/v1/candidates/{cid}/transition"),
            json!({
                "state": "confirmed",
                "version": rec["version"],
                "confirmed": true,
                "evidence": "Confirmation receipt"
            }),
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);

    // 5. Detail endpoint includes events & submissions
    let resp = app
        .clone()
        .oneshot(authed_get(&format!("/api/v1/candidates/{cid}")))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let detail = read_json(resp).await;
    assert_eq!(detail["state"], "confirmed");
    assert_eq!(detail["submissions"].as_array().unwrap().len(), 1);
    assert!(!detail["events"].as_array().unwrap().is_empty());

    // 6. Sources endpoint enforces approval + policy_notes
    let resp = app
        .clone()
        .oneshot(authed_json(
            Method::POST,
            "/api/v1/sources",
            json!({ "url": "https://example.com/rss.xml", "name": "Unapproved", "approved": false }),
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::CONFLICT);

    let resp = app
        .clone()
        .oneshot(authed_json(
            Method::POST,
            "/api/v1/sources",
            json!({
                "url": "https://example.com/rss.xml",
                "name": "Example Feed",
                "approved": true,
                "policy_notes": "Public RSS terms checked"
            }),
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);
    let src = read_json(resp).await;
    let sid = src["id"].as_str().unwrap();

    let resp = app
        .clone()
        .oneshot(authed_json(
            Method::PUT,
            &format!("/api/v1/sources/{sid}/enabled"),
            json!({ "enabled": false }),
        ))
        .await
        .unwrap();
    assert_eq!(resp.status(), StatusCode::OK);

    // 7. Schema, events, and receipts endpoints
    for path in ["/api/v1/schema", "/api/v1/events", "/api/v1/receipts"] {
        let resp = app.clone().oneshot(authed_get(path)).await.unwrap();
        assert_eq!(resp.status(), StatusCode::OK, "failed GET {path}");
    }
}
