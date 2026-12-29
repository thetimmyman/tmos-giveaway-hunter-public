//! Live `reqwest` (rustls) HTTP feed poller and ntfy notification adapters.
//!
//! Designed for read-only, bounded retrieval with strict origin checks, no redirects,
//! no environment proxy inheritance, and offline testability against local mock servers.

use std::collections::BTreeSet;
use std::net::IpAddr;
use std::time::Duration as StdDuration;

use chrono::{DateTime, Duration, Utc};
use gh_core::{extract_candidate, Candidate};
use gh_store::{Notifier, SourcePoller, Store, StoreBackend};
use quick_xml::events::Event as XmlEvent;
use quick_xml::Reader;
use reqwest::redirect::Policy;
use url::Url;

pub const USER_AGENT: &str = "TMOSGiveawayHunter/1.0";
pub const DEFAULT_MAX_BYTES: usize = 2_000_000;
const LOCAL_SUFFIXES: &[&str] = &[
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".home",
    ".onion",
    ".invalid",
    ".test",
];
const ALLOWED_CONTENT_TYPES: &[&str] = &[
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "application/xml",
    "text/xml",
    "application/rss+xml",
    "application/atom+xml",
    "application/rdf+xml",
];

#[derive(Debug, Clone)]
pub struct FetchedPage {
    pub url: String,
    pub text: String,
    pub content_type: String,
}

fn is_public_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => {
            !v4.is_private()
                && !v4.is_loopback()
                && !v4.is_link_local()
                && !v4.is_broadcast()
                && !v4.is_documentation()
                && !v4.is_unspecified()
                && !v4.is_multicast()
                && v4.octets() != [168, 63, 129, 16]
        }
        IpAddr::V6(v6) => {
            !v6.is_loopback()
                && !v6.is_unspecified()
                && !v6.is_multicast()
                && (v6.segments()[0] & 0xfe00) != 0xfc00
                && (v6.segments()[0] & 0xffc0) != 0xfe80
        }
    }
}

/// Validate an HTTP(S) URL. In production (`allow_loopback = false`), rejects
/// non-public hosts, non-standard ports, and credentials.
pub fn validate_fetch_url(raw: &str, allow_loopback: bool) -> Result<Url, String> {
    if raw.len() > 4096
        || raw
            .chars()
            .any(|c| c.is_control() || c.is_whitespace() || c == '\\')
    {
        return Err("URL contains invalid characters or is too long".to_string());
    }
    let parsed = Url::parse(raw).map_err(|_| "URL is malformed".to_string())?;
    if !matches!(parsed.scheme(), "http" | "https") {
        return Err("Only public HTTP(S) URLs are supported".to_string());
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err("Credential-bearing URLs are not supported".to_string());
    }
    let host = parsed
        .host_str()
        .ok_or_else(|| "URL is missing a hostname".to_string())?
        .trim_end_matches('.')
        .to_lowercase();

    if !allow_loopback {
        if let Some(port) = parsed.port() {
            if port != 80 && port != 443 {
                return Err("Only standard HTTP(S) ports are supported".to_string());
            }
        }
        if host == "localhost" || LOCAL_SUFFIXES.iter().any(|s| host.ends_with(s)) {
            return Err("Local and internal hostnames are not supported".to_string());
        }
        if let Ok(ip) = host.trim_matches(|c| c == '[' || c == ']').parse::<IpAddr>() {
            if !is_public_ip(ip) {
                return Err("Non-public network addresses are not supported".to_string());
            }
        } else if !host.contains('.') {
            return Err("A public fully qualified hostname is required".to_string());
        }
    }
    Ok(parsed)
}

fn same_origin(a: &Url, b: &Url) -> bool {
    a.scheme() == b.scheme()
        && a.host_str().map(str::to_lowercase) == b.host_str().map(str::to_lowercase)
        && a.port_or_known_default() == b.port_or_known_default()
}

/// Bounded read-only HTTP fetcher using `reqwest` with `rustls`.
#[derive(Debug, Clone)]
pub struct HttpFetcher {
    client: reqwest::Client,
    max_bytes: usize,
    allow_loopback: bool,
}

impl HttpFetcher {
    pub fn new(allow_loopback: bool) -> Result<Self, String> {
        let client = reqwest::Client::builder()
            .use_rustls_tls()
            .no_proxy()
            .redirect(Policy::none())
            .timeout(StdDuration::from_secs(10))
            .connect_timeout(StdDuration::from_secs(5))
            .user_agent(USER_AGENT)
            .build()
            .map_err(|e| format!("Build reqwest client: {e}"))?;
        Ok(Self {
            client,
            max_bytes: DEFAULT_MAX_BYTES,
            allow_loopback,
        })
    }

    pub fn production() -> Result<Self, String> {
        Self::new(false)
    }

    pub fn for_testing() -> Result<Self, String> {
        Self::new(true)
    }

    pub fn allow_loopback(&self) -> bool {
        self.allow_loopback
    }

    pub async fn fetch_page(
        &self,
        url: &str,
        allowed_origin: Option<&str>,
    ) -> Result<FetchedPage, String> {
        let parsed = validate_fetch_url(url, self.allow_loopback)?;
        if let Some(origin_raw) = allowed_origin {
            let origin = validate_fetch_url(origin_raw, self.allow_loopback)?;
            if !same_origin(&parsed, &origin) {
                return Err(
                    "URL leaves approved source origin; review destination manually".to_string(),
                );
            }
        }

        let resp = self
            .client
            .get(parsed.clone())
            .header("Accept-Encoding", "identity")
            .header(
                "Accept",
                "text/html, application/rss+xml, application/atom+xml, application/xml, text/plain;q=0.5",
            )
            .send()
            .await
            .map_err(|e| format!("Public fetch failed ({e})"))?;

        let status = resp.status();
        if !status.is_success() {
            return Err(format!("Public resource returned HTTP {}", status.as_u16()));
        }

        let content_type = resp
            .headers()
            .get(reqwest::header::CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .split(';')
            .next()
            .unwrap_or("")
            .trim()
            .to_lowercase();
        if !ALLOWED_CONTENT_TYPES.contains(&content_type.as_str()) {
            return Err("Unsupported response content type".to_string());
        }

        if let Some(len) = resp.content_length() {
            if len as usize > self.max_bytes {
                return Err("Response exceeds size limit".to_string());
            }
        }

        let bytes = resp
            .bytes()
            .await
            .map_err(|e| format!("Read response body failed ({e})"))?;
        if bytes.len() > self.max_bytes {
            return Err("Response exceeds size limit".to_string());
        }
        let text = String::from_utf8_lossy(&bytes).into_owned();
        Ok(FetchedPage {
            url: parsed.to_string(),
            text,
            content_type,
        })
    }
}

/// Safely extract up to 50 item/entry links from an RSS/RDF/Atom XML feed.
/// Uses `quick-xml` without DTD or external entity expansion.
pub fn parse_feed_links(
    xml: &str,
    base_url: &str,
    allow_loopback: bool,
) -> Result<Vec<String>, String> {
    if xml.len() > DEFAULT_MAX_BYTES {
        return Err("Feed exceeds size limit".to_string());
    }
    let base = validate_fetch_url(base_url, allow_loopback)?;
    let mut reader = Reader::from_str(xml);
    reader.config_mut().trim_text(true);

    let mut root_seen = false;
    let mut is_atom = false;
    let mut in_item = false;
    let mut in_rss_link = false;
    let mut seen = BTreeSet::new();
    let mut links = Vec::new();
    let mut buf = Vec::new();

    loop {
        match reader.read_event_into(&mut buf) {
            Ok(XmlEvent::Start(ref e)) => {
                let name = String::from_utf8_lossy(e.local_name().as_ref()).into_owned();
                if !root_seen {
                    root_seen = true;
                    match name.as_str() {
                        "feed" => is_atom = true,
                        "rss" | "RDF" => is_atom = false,
                        _ => return Err("Document is not an RSS or Atom feed".to_string()),
                    }
                } else if (is_atom && name == "entry") || (!is_atom && name == "item") {
                    in_item = true;
                } else if in_item && name == "link" {
                    if is_atom {
                        extract_atom_link(e, &base, allow_loopback, &mut seen, &mut links);
                    } else {
                        in_rss_link = true;
                    }
                }
            }
            Ok(XmlEvent::Empty(ref e)) => {
                let name = String::from_utf8_lossy(e.local_name().as_ref()).into_owned();
                if in_item && is_atom && name == "link" {
                    extract_atom_link(e, &base, allow_loopback, &mut seen, &mut links);
                }
            }
            Ok(XmlEvent::Text(ref e)) if in_rss_link => {
                let raw = e
                    .unescape()
                    .map(|s| s.trim().to_string())
                    .unwrap_or_default();
                if let Some(resolved) = resolve_feed_link(&base, &raw, allow_loopback) {
                    if seen.insert(resolved.clone()) {
                        links.push(resolved);
                    }
                }
            }
            Ok(XmlEvent::End(ref e)) => {
                let name = String::from_utf8_lossy(e.local_name().as_ref()).into_owned();
                if name == "link" {
                    in_rss_link = false;
                }
                if (is_atom && name == "entry") || (!is_atom && name == "item") {
                    in_item = false;
                    in_rss_link = false;
                }
            }
            Ok(XmlEvent::DocType(_)) => {
                return Err("Feed DTD declarations are forbidden".to_string());
            }
            Ok(XmlEvent::Eof) => break,
            Err(e) => return Err(format!("Feed is not safe, well-formed XML: {e}")),
            _ => {}
        }
        buf.clear();
        if links.len() >= 50 {
            break;
        }
    }
    if !root_seen {
        return Err("Document is not an RSS or Atom feed".to_string());
    }
    Ok(links)
}

fn extract_atom_link(
    e: &quick_xml::events::BytesStart<'_>,
    base: &Url,
    allow_loopback: bool,
    seen: &mut BTreeSet<String>,
    links: &mut Vec<String>,
) {
    let mut rel = "alternate".to_string();
    let mut href = None;
    for attr in e.attributes().flatten() {
        let key = String::from_utf8_lossy(attr.key.local_name().as_ref()).into_owned();
        let val = attr
            .unescape_value()
            .map(|v| v.into_owned())
            .unwrap_or_default();
        if key == "rel" {
            rel = val;
        } else if key == "href" {
            href = Some(val);
        }
    }
    if rel == "alternate" {
        if let Some(raw) = href {
            if let Some(resolved) = resolve_feed_link(base, raw.trim(), allow_loopback) {
                if seen.insert(resolved.clone()) {
                    links.push(resolved);
                }
            }
        }
    }
}

fn resolve_feed_link(base: &Url, raw: &str, allow_loopback: bool) -> Option<String> {
    if raw.is_empty() {
        return None;
    }
    let joined = base.join(raw).ok()?;
    validate_fetch_url(joined.as_str(), allow_loopback)
        .ok()
        .map(|u| u.to_string())
}

/// Live RSS/Atom source poller backed by `HttpFetcher`.
#[derive(Debug, Clone)]
pub struct HttpFeedPoller {
    fetcher: HttpFetcher,
}

impl HttpFeedPoller {
    pub fn new(fetcher: HttpFetcher) -> Self {
        Self { fetcher }
    }

    pub fn production() -> Result<Self, String> {
        Ok(Self::new(HttpFetcher::production()?))
    }

    pub fn for_testing() -> Result<Self, String> {
        Ok(Self::new(HttpFetcher::for_testing()?))
    }

    pub fn fetcher(&self) -> &HttpFetcher {
        &self.fetcher
    }

    /// Poll a configured source asynchronously and ingest discovered candidates into `store`.
    pub async fn poll_source_backend(
        &self,
        store: &StoreBackend,
        source_id: &str,
        now: DateTime<Utc>,
    ) -> Result<serde_json::Value, String> {
        let sources = store.sources().await.map_err(|e| e.to_string())?;
        let source = sources
            .into_iter()
            .find(|s| s.id == source_id)
            .ok_or_else(|| format!("Source not found: {source_id}"))?;
        if !source.approved || !source.enabled {
            return Err("This source is disabled or unapproved.".to_string());
        }

        let feed_page = self
            .fetcher
            .fetch_page(&source.url, Some(&source.url))
            .await?;
        let links = parse_feed_links(
            &feed_page.text,
            &feed_page.url,
            self.fetcher.allow_loopback(),
        )?;
        let source_origin = validate_fetch_url(&source.url, self.fetcher.allow_loopback())?;

        let mut discovered = 0usize;
        for link in links.into_iter().take(20) {
            let link_url = validate_fetch_url(&link, self.fetcher.allow_loopback())?;
            let candidate = if same_origin(&link_url, &source_origin) {
                let landing = self.fetcher.fetch_page(&link, Some(&source.url)).await?;
                let mut c = extract_candidate(&landing.url, &landing.text)
                    .map_err(|e| e.to_string())?;
                let mut set: BTreeSet<String> = c.source_urls.into_iter().collect();
                set.insert(source.url.clone());
                c.source_urls = set.into_iter().collect();
                c
            } else {
                let mut c = Candidate::new(&link);
                c.title = "Linked giveaway — review source manually".to_string();
                c.source_urls = vec![source.url.clone()];
                c.observed_at = now;
                c
            };
            store
                .ingest(candidate, "approved-feed", now)
                .await
                .map_err(|e| e.to_string())?;
            discovered += 1;
        }
        store
            .mark_source_polled(source_id, now)
            .await
            .map_err(|e| e.to_string())?;

        Ok(serde_json::json!({
            "discovered": discovered,
            "source_id": source_id,
        }))
    }
}

impl SourcePoller for HttpFeedPoller {
    fn poll_source(
        &mut self,
        store: &mut dyn Store,
        source_id: &str,
        _trigger: &str,
        now: DateTime<Utc>,
    ) -> Result<serde_json::Value, String> {
        let sources = store.sources().map_err(|e| e.to_string())?;
        let source = sources
            .into_iter()
            .find(|s| s.id == source_id)
            .ok_or_else(|| format!("Source not found: {source_id}"))?;
        if !source.approved || !source.enabled {
            return Err("This source is disabled or unapproved.".to_string());
        }

        let (links, source_origin) = tokio::task::block_in_place(|| {
            tokio::runtime::Handle::current().block_on(async {
                let feed_page = self
                    .fetcher
                    .fetch_page(&source.url, Some(&source.url))
                    .await?;
                let links = parse_feed_links(
                    &feed_page.text,
                    &feed_page.url,
                    self.fetcher.allow_loopback(),
                )?;
                let origin = validate_fetch_url(&source.url, self.fetcher.allow_loopback())?;
                Ok::<_, String>((links, origin))
            })
        })?;

        let mut discovered = 0usize;
        for link in links.into_iter().take(20) {
            let link_url = validate_fetch_url(&link, self.fetcher.allow_loopback())?;
            let candidate = if same_origin(&link_url, &source_origin) {
                let landing = tokio::task::block_in_place(|| {
                    tokio::runtime::Handle::current()
                        .block_on(self.fetcher.fetch_page(&link, Some(&source.url)))
                })?;
                let mut c = extract_candidate(&landing.url, &landing.text)
                    .map_err(|e| e.to_string())?;
                let mut set: BTreeSet<String> = c.source_urls.into_iter().collect();
                set.insert(source.url.clone());
                c.source_urls = set.into_iter().collect();
                c
            } else {
                let mut c = Candidate::new(&link);
                c.title = "Linked giveaway — review source manually".to_string();
                c.source_urls = vec![source.url.clone()];
                c.observed_at = now;
                c
            };
            store
                .ingest(candidate, "approved-feed", now)
                .map_err(|e| e.to_string())?;
            discovered += 1;
        }

        Ok(serde_json::json!({
            "discovered": discovered,
            "source_id": source_id,
        }))
    }
}

/// Optional low-noise ntfy notification adapter matching `notifications.py`.
/// Incoming-message links never enter alerts.
#[derive(Debug, Clone)]
pub struct NtfyNotifier {
    target_url: String,
    public_url: Option<String>,
    client: reqwest::Client,
    last_seq: u64,
    last_digest: Option<DateTime<Utc>>,
}

impl NtfyNotifier {
    pub fn new(target_url: impl Into<String>, public_url: Option<String>) -> Result<Self, String> {
        let target_url = target_url.into();
        let parsed = Url::parse(&target_url)
            .map_err(|_| "GH_NTFY_URL must name the configured ntfy topic".to_string())?;
        if !matches!(parsed.scheme(), "http" | "https")
            || parsed.host_str().is_none()
            || parsed.path().trim_matches('/').is_empty()
        {
            return Err("GH_NTFY_URL must name the configured ntfy topic".to_string());
        }
        let client = reqwest::Client::builder()
            .use_rustls_tls()
            .no_proxy()
            .redirect(Policy::none())
            .timeout(StdDuration::from_secs(10))
            .user_agent(USER_AGENT)
            .build()
            .map_err(|e| format!("Build reqwest client: {e}"))?;
        Ok(Self {
            target_url,
            public_url,
            client,
            last_seq: 0,
            last_digest: None,
        })
    }

    pub fn last_seq(&self) -> u64 {
        self.last_seq
    }

    async fn post_ntfy(&self, title: &str, priority: &str, body: &str) -> Result<(), String> {
        let mut req = self
            .client
            .post(&self.target_url)
            .header("Title", title)
            .header("Priority", priority)
            .body(body.to_string());
        // Only configured https:// application links; never links from an email.
        if let Some(ref public) = self.public_url {
            if public.starts_with("https://") {
                req = req.header("Click", public.as_str());
            }
        }
        let resp = req
            .send()
            .await
            .map_err(|e| format!("ntfy delivery failed: {e}"))?;
        if !resp.status().is_success() {
            return Err("ntfy did not accept notification".to_string());
        }
        Ok(())
    }

    pub async fn deliver_backend(
        &mut self,
        store: &StoreBackend,
        now: DateTime<Utc>,
    ) -> Result<serde_json::Value, String> {
        if let StoreBackend::Postgres(pg) = store {
            if let Ok(cursor) = pg.notification_cursor_async().await {
                if cursor.last_seq > self.last_seq {
                    self.last_seq = cursor.last_seq;
                }
                if cursor.last_digest.is_some() {
                    self.last_digest = cursor.last_digest;
                }
            }
        }

        let mut events = store.events(None).await.map_err(|e| e.to_string())?;
        events.sort_by_key(|e| e.seq);

        let mut delivered = 0usize;
        let min_seq = self.last_seq;
        for event in events.into_iter().filter(|e| e.seq > min_seq) {
            let urgent = event.kind == "state.changed"
                && matches!(
                    event.detail.get("to").and_then(|v| v.as_str()),
                    Some("won" | "claim-pending")
                );
            let possible = event.kind == "receipt.needs-review"
                && event.detail.get("kind").and_then(|v| v.as_str()) == Some("possible-win");

            if urgent || possible {
                if let Some(ref cid) = event.candidate_id {
                    let record = store.get(cid, now).await.map_err(|e| e.to_string())?;
                    let c = &record.candidate;
                    let sponsor = if c.sponsor.is_empty() {
                        "Sponsor not recorded"
                    } else {
                        c.sponsor.as_str()
                    };
                    let domain = if c.sponsor_domain.is_empty() {
                        "domain not recorded"
                    } else {
                        c.sponsor_domain.as_str()
                    };
                    let verification = if c.sponsor_verified {
                        "operator-verified domain"
                    } else {
                        "domain needs verification"
                    };
                    let prefix = if urgent {
                        "Operator-verified giveaway outcome needs attention."
                    } else {
                        "Possible win message matched a submitted giveaway. Sender is unverified; check the original sponsor before opening links or sharing information."
                    };
                    let sponsor_trunc: String = sponsor.chars().take(100).collect();
                    let domain_trunc: String = domain.chars().take(200).collect();
                    let body = format!(
                        "{prefix} Sponsor: {sponsor_trunc} — {domain_trunc} ({verification})."
                    );
                    let title = if urgent {
                        "Giveaway Hunter: claim review"
                    } else {
                        "Giveaway Hunter: unverified possible win"
                    };
                    let priority = if urgent { "high" } else { "default" };
                    self.post_ntfy(title, priority, &body).await?;
                    delivered += 1;
                }
            }
            self.last_seq = event.seq;
        }

        let mut digest_updated = None;
        let digest_due = self
            .last_digest
            .is_none_or(|last| now - last >= Duration::days(1));
        if digest_due {
            let metrics = store.metrics().await.map_err(|e| e.to_string())?;
            let count = metrics.states.get("shortlisted").copied().unwrap_or(0);
            if count > 0 {
                let body = format!("{count} shortlisted opportunities are ready for review.");
                self.post_ntfy("Giveaway Hunter daily digest", "low", &body)
                    .await?;
                delivered += 1;
            }
            self.last_digest = Some(now);
            digest_updated = Some(now);
        }

        if let StoreBackend::Postgres(pg) = store {
            let _ = pg
                .update_notification_cursor_async(self.last_seq, digest_updated)
                .await;
        }

        Ok(serde_json::json!({
            "enabled": true,
            "delivered": delivered,
        }))
    }
}

impl Notifier for NtfyNotifier {
    fn deliver(
        &mut self,
        store: &mut dyn Store,
        now: DateTime<Utc>,
    ) -> Result<serde_json::Value, String> {
        let mut events = store.events(None).map_err(|e| e.to_string())?;
        events.sort_by_key(|e| e.seq);

        let mut delivered = 0usize;
        let min_seq = self.last_seq;
        for event in events.into_iter().filter(|e| e.seq > min_seq) {
            let urgent = event.kind == "state.changed"
                && matches!(
                    event.detail.get("to").and_then(|v| v.as_str()),
                    Some("won" | "claim-pending")
                );
            let possible = event.kind == "receipt.needs-review"
                && event.detail.get("kind").and_then(|v| v.as_str()) == Some("possible-win");

            if urgent || possible {
                if let Some(ref cid) = event.candidate_id {
                    let record = store.get(cid, now).map_err(|e| e.to_string())?;
                    let c = &record.candidate;
                    let sponsor = if c.sponsor.is_empty() {
                        "Sponsor not recorded"
                    } else {
                        c.sponsor.as_str()
                    };
                    let domain = if c.sponsor_domain.is_empty() {
                        "domain not recorded"
                    } else {
                        c.sponsor_domain.as_str()
                    };
                    let verification = if c.sponsor_verified {
                        "operator-verified domain"
                    } else {
                        "domain needs verification"
                    };
                    let prefix = if urgent {
                        "Operator-verified giveaway outcome needs attention."
                    } else {
                        "Possible win message matched a submitted giveaway. Sender is unverified; check the original sponsor before opening links or sharing information."
                    };
                    let sponsor_trunc: String = sponsor.chars().take(100).collect();
                    let domain_trunc: String = domain.chars().take(200).collect();
                    let body = format!(
                        "{prefix} Sponsor: {sponsor_trunc} — {domain_trunc} ({verification})."
                    );
                    let title = if urgent {
                        "Giveaway Hunter: claim review"
                    } else {
                        "Giveaway Hunter: unverified possible win"
                    };
                    let priority = if urgent { "high" } else { "default" };
                    tokio::task::block_in_place(|| {
                        tokio::runtime::Handle::current()
                            .block_on(self.post_ntfy(title, priority, &body))
                    })?;
                    delivered += 1;
                }
            }
            self.last_seq = event.seq;
        }

        let digest_due = self
            .last_digest
            .is_none_or(|last| now - last >= Duration::days(1));
        if digest_due {
            let metrics = store.metrics().map_err(|e| e.to_string())?;
            let count = metrics.states.get("shortlisted").copied().unwrap_or(0);
            if count > 0 {
                let body = format!("{count} shortlisted opportunities are ready for review.");
                tokio::task::block_in_place(|| {
                    tokio::runtime::Handle::current().block_on(self.post_ntfy(
                        "Giveaway Hunter daily digest",
                        "low",
                        &body,
                    ))
                })?;
                delivered += 1;
            }
            self.last_digest = Some(now);
        }

        Ok(serde_json::json!({
            "enabled": true,
            "delivered": delivered,
        }))
    }
}
