//! Axum HTTP dashboard and JSON API matching `src/giveaway_hunter/app.py`.
//!
//! No contest submission endpoint exists: the operator completes every submission.

use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::Arc;

use axum::body::Body;
use axum::extract::{DefaultBodyLimit, Path, State};
use axum::http::{header, HeaderMap, HeaderValue, Method, Request, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{Html, IntoResponse, Response};
use axum::routing::{get, post, put};
use axum::{Json, Router};
use chrono::Utc;
use gh_core::{extract_candidate, rule_signals, Candidate, EntryFrequency, Profile};
use gh_store::{LifecycleState, SourceRecord, StoreBackend, StoreError, TransitionRequest};
use serde::Deserialize;
use serde_json::{json, Value};
use subtle::ConstantTimeEq;
use tower_http::services::ServeDir;
use url::Url;
use uuid::Uuid;

use crate::http_adapters::{validate_fetch_url, HttpFeedPoller};

const MAX_BODY_BYTES: usize = 1_000_000;
const CSP_HEADER: &str = "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'";
const FALLBACK_INDEX_HTML: &str = r#"<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>TMOS Giveaway Hunter</title></head>
<body>
  <main>
    <h1>TMOS Giveaway Hunter</h1>
    <p>Operator completes every contest submission. Authenticate via <code>/session</code> or <code>Authorization: Bearer</code> to access <code>/api/v1/overview</code>.</p>
  </main>
</body>
</html>
"#;

#[derive(Debug, Clone)]
pub struct WebConfig {
    pub api_token: String,
    pub cookie_secure: bool,
    pub static_dir: Option<PathBuf>,
}

#[derive(Clone)]
pub struct AppState {
    pub store: StoreBackend,
    pub token: Arc<String>,
    pub cookie_secure: bool,
    pub poller: HttpFeedPoller,
    pub static_dir: Option<PathBuf>,
}

pub struct ApiError {
    status: StatusCode,
    detail: Value,
}

impl ApiError {
    fn new(status: StatusCode, detail: impl Into<String>) -> Self {
        Self {
            status,
            detail: Value::String(detail.into()),
        }
    }
}

impl From<StoreError> for ApiError {
    fn from(err: StoreError) -> Self {
        match err {
            StoreError::Conflict(msg) => Self::new(StatusCode::CONFLICT, msg),
            StoreError::Missing(_) => {
                Self::new(StatusCode::NOT_FOUND, "Opportunity or source not found")
            }
            StoreError::Validation(v) => Self::new(StatusCode::UNPROCESSABLE_ENTITY, v.to_string()),
            StoreError::Database(msg) => Self::new(StatusCode::INTERNAL_SERVER_ERROR, msg),
        }
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        (self.status, Json(json!({ "detail": self.detail }))).into_response()
    }
}

fn ct_eq(a: &str, b: &str) -> bool {
    let ab = a.as_bytes();
    let bb = b.as_bytes();
    ab.len() == bb.len() && ab.ct_eq(bb).unwrap_u8() == 1
}

fn extract_cookie<'a>(headers: &'a HeaderMap, name: &str) -> Option<&'a str> {
    let cookie_header = headers.get(header::COOKIE)?.to_str().ok()?;
    for part in cookie_header.split(';') {
        let trimmed = part.trim();
        if let Some((k, v)) = trimmed.split_once('=') {
            if k.trim() == name {
                return Some(v.trim());
            }
        }
    }
    None
}

fn authenticate(headers: &HeaderMap, state: &AppState) -> Result<String, ApiError> {
    let supplied = headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.strip_prefix("Bearer "))
        .or_else(|| extract_cookie(headers, "gh_session"))
        .unwrap_or("");
    if !ct_eq(supplied, &state.token) {
        return Err(ApiError::new(
            StatusCode::UNAUTHORIZED,
            "Sign in to Giveaway Hunter",
        ));
    }
    let actor = headers
        .get("x-actor")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("operator")
        .chars()
        .take(100)
        .collect();
    Ok(actor)
}

async fn security_middleware(req: Request<Body>, next: Next) -> Response {
    let is_mutating = matches!(
        *req.method(),
        Method::POST | Method::PUT | Method::PATCH | Method::DELETE
    );
    if is_mutating {
        let content_type = req
            .headers()
            .get(header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .split(';')
            .next()
            .unwrap_or("")
            .trim();
        if content_type != "application/json" {
            return apply_security_headers(
                (
                    StatusCode::UNSUPPORTED_MEDIA_TYPE,
                    Json(json!({ "detail": "JSON requests are required" })),
                )
                    .into_response(),
            );
        }

        if let Some(origin) = req
            .headers()
            .get(header::ORIGIN)
            .and_then(|v| v.to_str().ok())
        {
            let host = req
                .headers()
                .get(header::HOST)
                .and_then(|v| v.to_str().ok())
                .unwrap_or("");
            let origin_netloc = Url::parse(origin).ok().map(|u| match u.port() {
                Some(p) => format!("{}:{p}", u.host_str().unwrap_or("")),
                None => u.host_str().unwrap_or("").to_string(),
            });
            if origin_netloc.as_deref() != Some(host) {
                return apply_security_headers(
                    (
                        StatusCode::FORBIDDEN,
                        Json(json!({ "detail": "Cross-origin changes are refused" })),
                    )
                        .into_response(),
                );
            }
        }

        if let Some(cl) = req
            .headers()
            .get(header::CONTENT_LENGTH)
            .and_then(|v| v.to_str().ok())
        {
            match cl.parse::<usize>() {
                Ok(n) if n <= MAX_BODY_BYTES => {}
                _ => {
                    return apply_security_headers(
                        (
                            StatusCode::PAYLOAD_TOO_LARGE,
                            Json(json!({ "detail": "Request too large" })),
                        )
                            .into_response(),
                    );
                }
            }
        }
    }

    let response = next.run(req).await;
    apply_security_headers(response)
}

fn apply_security_headers(mut response: Response) -> Response {
    let headers = response.headers_mut();
    headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    headers.insert(
        header::X_CONTENT_TYPE_OPTIONS,
        HeaderValue::from_static("nosniff"),
    );
    headers.insert(
        header::REFERRER_POLICY,
        HeaderValue::from_static("no-referrer"),
    );
    headers.insert(
        header::CONTENT_SECURITY_POLICY,
        HeaderValue::from_static(CSP_HEADER),
    );
    response
}

/// Build the Axum router matching the standalone Giveaway Hunter web surface.
pub fn build_router(
    store: StoreBackend,
    poller: HttpFeedPoller,
    config: WebConfig,
) -> Result<Router, String> {
    if config.api_token.len() < 32 {
        return Err("GH_API_TOKEN must contain at least 32 characters".to_string());
    }
    let static_dir = config.static_dir.clone();
    let state = AppState {
        store,
        token: Arc::new(config.api_token),
        cookie_secure: config.cookie_secure,
        poller,
        static_dir: static_dir.clone(),
    };

    let mut router = Router::new()
        .route("/", get(index))
        .route("/healthz", get(healthz))
        .route("/session", post(login).delete(logout))
        .route("/api/v1/overview", get(overview))
        .route("/api/v1/candidates", post(intake_candidate))
        .route(
            "/api/v1/candidates/{id}",
            get(candidate_detail).patch(update_candidate),
        )
        .route("/api/v1/candidates/{id}/transition", post(transition_candidate))
        .route("/api/v1/candidates/{id}/prepare", post(prepare_candidate))
        .route("/api/v1/candidates/{id}/review", get(review_candidate))
        .route("/api/v1/candidates/{id}/rules-preview", post(rules_preview))
        .route("/api/v1/profile", get(get_profile).put(save_profile))
        .route("/api/v1/schema", get(get_schema))
        .route("/api/v1/sources", get(list_sources).post(add_source))
        .route("/api/v1/sources/{id}/enabled", put(set_source_enabled))
        .route("/api/v1/sources/{id}/poll", post(poll_source))
        .route("/api/v1/events", get(list_events))
        .route("/api/v1/receipts", get(list_receipts));

    if let Some(dir) = static_dir {
        if dir.is_dir() {
            router = router.nest_service("/static", ServeDir::new(dir));
        }
    }

    Ok(router
        .layer(DefaultBodyLimit::max(MAX_BODY_BYTES))
        .layer(middleware::from_fn(security_middleware))
        .with_state(state))
}

async fn index(State(state): State<AppState>) -> Response {
    if let Some(ref dir) = state.static_dir {
        let index_path = dir.join("index.html");
        if let Ok(contents) = tokio::fs::read_to_string(&index_path).await {
            return Html(contents).into_response();
        }
    }
    Html(FALLBACK_INDEX_HTML.to_string()).into_response()
}

async fn healthz(State(state): State<AppState>) -> Result<Json<Value>, ApiError> {
    let _ = state.store.health(Utc::now()).await?;
    Ok(Json(json!({ "ok": true })))
}

#[derive(Deserialize)]
struct LoginRequest {
    #[serde(default)]
    token: String,
}

async fn login(
    State(state): State<AppState>,
    Json(payload): Json<LoginRequest>,
) -> Result<Response, ApiError> {
    if !ct_eq(&payload.token, &state.token) {
        return Err(ApiError::new(
            StatusCode::UNAUTHORIZED,
            "Invalid access token",
        ));
    }
    let secure_attr = if state.cookie_secure { "; Secure" } else { "" };
    let cookie = format!(
        "gh_session={}; HttpOnly; SameSite=Strict; Max-Age=28800; Path=/{}",
        state.token, secure_attr
    );
    let mut resp = Json(json!({ "ok": true })).into_response();
    resp.headers_mut().insert(
        header::SET_COOKIE,
        HeaderValue::from_str(&cookie)
            .map_err(|_| ApiError::new(StatusCode::INTERNAL_SERVER_ERROR, "Invalid cookie"))?,
    );
    Ok(resp)
}

async fn logout() -> Response {
    let mut resp = Json(json!({ "ok": true })).into_response();
    resp.headers_mut().insert(
        header::SET_COOKIE,
        HeaderValue::from_static("gh_session=; HttpOnly; SameSite=Strict; Max-Age=0; Path=/"),
    );
    resp
}

async fn overview(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _actor = authenticate(&headers, &state)?;
    let now = Utc::now();
    let candidates = state.store.list_candidates(now).await?;
    let top_picks: Vec<_> = candidates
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
    let mut closing_soon: Vec<_> = candidates
        .iter()
        .filter(|r| r.ranking.closing_soon)
        .cloned()
        .collect();
    closing_soon.sort_by_key(|r| r.candidate.deadline);
    let daily: Vec<_> = candidates
        .iter()
        .filter(|r| {
            matches!(
                r.candidate.entry_frequency,
                EntryFrequency::CalendarDay | EntryFrequency::Rolling24h
            )
        })
        .cloned()
        .collect();

    let profile = state.store.public_profile().await?;
    let sources = state.store.sources().await?;
    let metrics = state.store.metrics().await?;
    let health = state.store.health(now).await?;
    let receipts = state.store.receipts().await?;

    Ok(Json(json!({
        "candidates": candidates,
        "top_picks": top_picks,
        "closing_soon": closing_soon,
        "daily": daily,
        "profile": profile,
        "sources": sources,
        "metrics": metrics,
        "health": health,
        "receipts": receipts,
        "policy": "Operator completes every contest submission.",
    })))
}

#[derive(Deserialize)]
struct IntakeRequest {
    url: Option<String>,
    candidate: Option<Candidate>,
    text: Option<String>,
}

async fn intake_candidate(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(payload): Json<IntakeRequest>,
) -> Result<Json<Value>, ApiError> {
    let actor = authenticate(&headers, &state)?;
    if let Some(ref text) = payload.text {
        if text.len() > 250_000 {
            return Err(ApiError::new(
                StatusCode::UNPROCESSABLE_ENTITY,
                "Text exceeds 250,000 characters",
            ));
        }
    }
    let candidate = if let Some(c) = payload.candidate {
        c
    } else if let Some(url) = payload.url {
        if let Some(text) = payload.text {
            extract_candidate(&url, &text).map_err(|e| {
                ApiError::new(StatusCode::UNPROCESSABLE_ENTITY, e.to_string())
            })?
        } else {
            let page = state
                .poller
                .fetcher()
                .fetch_page(&url, None)
                .await
                .map_err(|e| ApiError::new(StatusCode::UNPROCESSABLE_ENTITY, e))?;
            extract_candidate(&page.url, &page.text).map_err(|e| {
                ApiError::new(StatusCode::UNPROCESSABLE_ENTITY, e.to_string())
            })?
        }
    } else {
        return Err(ApiError::new(
            StatusCode::UNPROCESSABLE_ENTITY,
            "Supply a URL or a structured candidate",
        ));
    };

    let record = state.store.ingest(candidate, &actor, Utc::now()).await?;
    Ok(Json(serde_json::to_value(record).unwrap()))
}

async fn candidate_detail(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> Result<Json<Value>, ApiError> {
    let _actor = authenticate(&headers, &state)?;
    let record = state.store.get(&id, Utc::now()).await?;
    let events = state.store.events(Some(&id)).await?;
    let submissions = state.store.submissions(&id).await?;
    let mut val = serde_json::to_value(record).unwrap();
    if let Some(obj) = val.as_object_mut() {
        obj.insert("events".to_string(), serde_json::to_value(events).unwrap());
        obj.insert(
            "submissions".to_string(),
            serde_json::to_value(submissions).unwrap(),
        );
    }
    Ok(Json(val))
}

#[derive(Deserialize)]
struct UpdateCandidateRequest {
    candidate: Value,
    version: u64,
}

async fn update_candidate(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Json(payload): Json<UpdateCandidateRequest>,
) -> Result<Json<Value>, ApiError> {
    let actor = authenticate(&headers, &state)?;
    let now = Utc::now();
    let existing = state.store.get(&id, now).await?;
    let mut merged = serde_json::to_value(&existing.candidate).unwrap();
    if let (Some(base), Some(patch_map)) = (merged.as_object_mut(), payload.candidate.as_object()) {
        for (k, v) in patch_map {
            base.insert(k.clone(), v.clone());
        }
    }
    let updated: Candidate = serde_json::from_value(merged).map_err(|e| {
        ApiError::new(StatusCode::UNPROCESSABLE_ENTITY, format!("Invalid candidate: {e}"))
    })?;
    let record = state
        .store
        .update(&id, updated, payload.version, &actor, now)
        .await?;
    Ok(Json(serde_json::to_value(record).unwrap()))
}

#[derive(Deserialize)]
struct MoveRequest {
    state: LifecycleState,
    version: u64,
    #[serde(default)]
    evidence: String,
    #[serde(default)]
    confirmed: bool,
    #[serde(default)]
    minutes: f64,
}

async fn transition_candidate(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Json(payload): Json<MoveRequest>,
) -> Result<Json<Value>, ApiError> {
    let actor = authenticate(&headers, &state)?;
    if !payload.minutes.is_finite() || payload.minutes < 0.0 || payload.minutes > 1440.0 {
        return Err(ApiError::new(
            StatusCode::UNPROCESSABLE_ENTITY,
            "minutes must be between 0 and 1440",
        ));
    }
    let record = state
        .store
        .transition(
            &id,
            TransitionRequest {
                state: payload.state,
                version: payload.version,
                evidence: payload.evidence,
                confirmed: payload.confirmed,
                actor,
                minutes: payload.minutes,
            },
            Utc::now(),
        )
        .await?;
    Ok(Json(serde_json::to_value(record).unwrap()))
}

#[derive(Deserialize)]
struct VersionRequest {
    version: u64,
}

async fn prepare_candidate(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Json(payload): Json<VersionRequest>,
) -> Result<Json<Value>, ApiError> {
    let actor = authenticate(&headers, &state)?;
    let (record, review) = state
        .store
        .prepare(&id, payload.version, &actor, Utc::now())
        .await?;
    Ok(Json(json!({ "record": record, "review": review })))
}

async fn review_candidate(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> Result<Json<Value>, ApiError> {
    let _actor = authenticate(&headers, &state)?;
    let card = state.store.review(&id, Utc::now()).await?;
    Ok(Json(serde_json::to_value(card).unwrap()))
}

#[derive(Deserialize)]
struct RulesPreviewRequest {
    version: u64,
    url: String,
    text: Option<String>,
    #[serde(default)]
    read_public: bool,
    #[serde(default)]
    listing: bool,
}

async fn rules_preview(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Json(payload): Json<RulesPreviewRequest>,
) -> Result<Json<Value>, ApiError> {
    let _actor = authenticate(&headers, &state)?;
    let record = state.store.get(&id, Utc::now()).await?;
    if record.version != payload.version
        || !matches!(
            record.state,
            LifecycleState::Discovered | LifecycleState::Shortlisted
        )
    {
        return Err(ApiError::new(
            StatusCode::CONFLICT,
            "Reopen a current discovered or shortlisted opportunity before reviewing rules.",
        ));
    }

    let validated_url = validate_fetch_url(&payload.url, state.poller.fetcher().allow_loopback())
        .map_err(|e| ApiError::new(StatusCode::UNPROCESSABLE_ENTITY, e))?;

    let (source_url, raw_text) = if payload.read_public {
        if payload.text.is_some() {
            return Err(ApiError::new(
                StatusCode::UNPROCESSABLE_ENTITY,
                "Choose a public read or pasted text.",
            ));
        }
        let page = state
            .poller
            .fetcher()
            .fetch_page(validated_url.as_str(), Some(validated_url.as_str()))
            .await
            .map_err(|e| ApiError::new(StatusCode::UNPROCESSABLE_ENTITY, e))?;
        if page.text.len() > 250_000 {
            return Err(ApiError::new(
                StatusCode::UNPROCESSABLE_ENTITY,
                "Page is too long. Paste only the official rules.",
            ));
        }
        if payload.listing {
            let found = extract_candidate(&page.url, &page.text).map_err(|e| {
                ApiError::new(StatusCode::UNPROCESSABLE_ENTITY, e.to_string())
            })?;
            return Ok(Json(json!({
                "id": record.id,
                "version": record.version,
                "suggested_rules_url": found.rules_url,
            })));
        }
        (page.url, page.text)
    } else {
        let txt = payload
            .text
            .filter(|t| !t.trim().is_empty())
            .ok_or_else(|| {
                ApiError::new(
                    StatusCode::UNPROCESSABLE_ENTITY,
                    "Paste terms or explicitly request a public read.",
                )
            })?;
        (validated_url.to_string(), txt)
    };

    let found = extract_candidate(&source_url, &raw_text)
        .map_err(|e| ApiError::new(StatusCode::UNPROCESSABLE_ENTITY, e.to_string()))?;
    if found.rules_text.trim().is_empty() {
        return Err(ApiError::new(
            StatusCode::UNPROCESSABLE_ENTITY,
            "No visible rules text. Paste the official terms instead.",
        ));
    }
    let signals = rule_signals(&found.rules_text);
    Ok(Json(json!({
        "id": record.id,
        "version": record.version,
        "changes": found,
        "rule_signals": signals,
    })))
}

async fn get_profile(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _actor = authenticate(&headers, &state)?;
    let profile = state.store.public_profile().await?;
    Ok(Json(serde_json::to_value(profile).unwrap()))
}

#[derive(Deserialize)]
struct ProfileEditRequest {
    profile: Profile,
    version: Option<u64>,
}

async fn save_profile(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(payload): Json<ProfileEditRequest>,
) -> Result<Json<Value>, ApiError> {
    let actor = authenticate(&headers, &state)?;
    let saved = state
        .store
        .save_profile(payload.profile, &actor, payload.version)
        .await?;
    Ok(Json(serde_json::to_value(saved).unwrap()))
}

async fn get_schema(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _actor = authenticate(&headers, &state)?;
    let mut transitions: BTreeMap<&'static str, Vec<&'static str>> = BTreeMap::new();
    transitions.insert("discovered", vec!["expired", "rejected", "shortlisted"]);
    transitions.insert("shortlisted", vec!["expired", "rejected"]);
    transitions.insert(
        "prepared",
        vec!["awaiting-human", "expired", "rejected", "shortlisted"],
    );
    transitions.insert(
        "awaiting-human",
        vec!["expired", "shortlisted", "submitted-unconfirmed"],
    );
    transitions.insert("submitted-unconfirmed", vec!["confirmed", "expired", "won"]);
    transitions.insert("confirmed", vec!["expired", "won"]);
    transitions.insert("won", vec!["claim-pending", "received"]);
    transitions.insert("claim-pending", vec!["received"]);
    transitions.insert("rejected", vec!["discovered"]);
    transitions.insert("expired", vec!["won"]);
    transitions.insert("received", vec![]);

    Ok(Json(json!({
        "transitions": transitions,
        "policy": "Operator completes every contest submission.",
    })))
}

async fn list_sources(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _actor = authenticate(&headers, &state)?;
    let sources = state.store.sources().await?;
    Ok(Json(serde_json::to_value(sources).unwrap()))
}

#[derive(Deserialize)]
struct AddSourceRequest {
    url: String,
    #[serde(default = "default_source_name")]
    name: String,
    #[serde(default)]
    approved: bool,
    #[serde(default)]
    policy_notes: String,
}

fn default_source_name() -> String {
    "Approved feed".to_string()
}

async fn add_source(
    State(state): State<AppState>,
    headers: HeaderMap,
    Json(payload): Json<AddSourceRequest>,
) -> Result<Json<Value>, ApiError> {
    let _actor = authenticate(&headers, &state)?;
    if !payload.approved {
        return Err(ApiError::new(
            StatusCode::CONFLICT,
            "Review the source's access policy and explicitly approve it before adding.",
        ));
    }
    if payload.policy_notes.trim().is_empty() {
        return Err(ApiError::new(
            StatusCode::CONFLICT,
            "Record the terms URL or permission basis for approving this feed.",
        ));
    }
    let validated = validate_fetch_url(&payload.url, state.poller.fetcher().allow_loopback())
        .map_err(|e| ApiError::new(StatusCode::UNPROCESSABLE_ENTITY, e))?;

    let record = SourceRecord {
        id: Uuid::new_v4().to_string(),
        url: validated.to_string(),
        name: payload.name.chars().take(200).collect(),
        approved: true,
        enabled: true,
        policy_notes: payload.policy_notes.chars().take(2000).collect(),
        last_polled: None,
        last_error: None,
        created_at: Utc::now(),
    };
    state.store.add_source(record.clone()).await?;
    Ok(Json(serde_json::to_value(record).unwrap()))
}

#[derive(Deserialize)]
struct SourceEnabledRequest {
    enabled: bool,
}

async fn set_source_enabled(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
    Json(payload): Json<SourceEnabledRequest>,
) -> Result<Json<Value>, ApiError> {
    let actor = authenticate(&headers, &state)?;
    state
        .store
        .set_source_enabled(&id, payload.enabled, &actor)
        .await?;
    Ok(Json(json!({ "ok": true })))
}

async fn poll_source(
    State(state): State<AppState>,
    headers: HeaderMap,
    Path(id): Path<String>,
) -> Result<Json<Value>, ApiError> {
    let _actor = authenticate(&headers, &state)?;
    let result = state
        .poller
        .poll_source_backend(&state.store, &id, Utc::now())
        .await
        .map_err(|e| ApiError::new(StatusCode::UNPROCESSABLE_ENTITY, e))?;
    Ok(Json(result))
}

async fn list_events(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _actor = authenticate(&headers, &state)?;
    let events = state.store.events(None).await?;
    Ok(Json(serde_json::to_value(events).unwrap()))
}

async fn list_receipts(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<Json<Value>, ApiError> {
    let _actor = authenticate(&headers, &state)?;
    let receipts = state.store.receipts().await?;
    Ok(Json(serde_json::to_value(receipts).unwrap()))
}
