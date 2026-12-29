//! URL canonicalization, deterministic dedup keys, and draw-alias detection.

use std::collections::BTreeSet;

use sha2::{Digest, Sha256};
use url::Url;

use crate::models::{http_url, python_utc_isoformat, Candidate, ValidationError};

const TRACKING_PARAMS: &[&str] = &["fbclid", "gclid", "mc_cid", "mc_eid"];

/// Remove tracking aliases while retaining parameters that identify a draw.
pub fn canonical_url(raw_url: &str) -> Result<String, ValidationError> {
    http_url(raw_url)?;
    let parsed = Url::parse(raw_url)
        .map_err(|_| ValidationError::msg("An absolute HTTP or HTTPS URL is required"))?;
    let scheme = parsed.scheme().to_lowercase();
    let host_base = parsed.host_str().unwrap_or("").to_lowercase();
    let host = match parsed.port() {
        Some(port) => format!("{host_base}:{port}"),
        None => host_base,
    };
    let path = if parsed.path().is_empty() {
        "/"
    } else {
        parsed.path()
    };

    let mut pairs: Vec<(String, String)> = match parsed.query() {
        Some(q) if !q.is_empty() => form_urlencoded::parse(q.as_bytes())
            .filter_map(|(k, v)| {
                let kl = k.to_lowercase();
                if kl.starts_with("utm_") || TRACKING_PARAMS.contains(&kl.as_str()) {
                    None
                } else {
                    Some((k.into_owned(), v.into_owned()))
                }
            })
            .collect(),
        _ => Vec::new(),
    };
    pairs.sort();

    let query = if pairs.is_empty() {
        String::new()
    } else {
        let mut ser = form_urlencoded::Serializer::new(String::new());
        for (k, v) in &pairs {
            ser.append_pair(k, v);
        }
        format!("?{}", ser.finish())
    };

    Ok(format!("{scheme}://{host}{path}{query}"))
}

/// Compute the SHA-256 deduplication key without merging independent promotions
/// sharing a sponsor's generic rules.
pub fn dedup_key(candidate: &Candidate) -> Result<String, ValidationError> {
    let sponsor_dom = candidate.sponsor_domain.trim().to_lowercase();
    let sponsor_dom = sponsor_dom.strip_prefix("www.").unwrap_or(&sponsor_dom);
    let sponsor = if !sponsor_dom.is_empty() {
        sponsor_dom.to_string()
    } else {
        candidate.sponsor.trim().to_lowercase()
    };

    let rules = match candidate.rules_url.as_deref() {
        Some(r) if !r.is_empty() => canonical_url(r)?,
        _ => String::new(),
    };

    let draw = match candidate.draw_id.as_deref() {
        Some(d) if !d.is_empty() => d.trim().to_string(),
        _ => canonical_url(&candidate.url)?,
    };

    let deadline = candidate
        .deadline
        .map(python_utc_isoformat)
        .unwrap_or_else(|| "unknown-deadline".to_string());

    let raw = [sponsor, rules, draw, deadline].join("\x1f");
    let digest = Sha256::digest(raw.as_bytes());
    Ok(hex::encode(digest))
}

/// Return the canonical reference URLs (listing + rules) for a candidate.
pub fn candidate_references(candidate: &Candidate) -> Result<BTreeSet<String>, ValidationError> {
    let mut refs = BTreeSet::new();
    refs.insert(canonical_url(&candidate.url)?);
    if let Some(ref rules_url) = candidate.rules_url {
        if !rules_url.is_empty() {
            refs.insert(canonical_url(rules_url)?);
        }
    }
    Ok(refs)
}

/// Manual rich records may identify separate official draws under generic rules.
pub fn distinct_verified_draws(candidate: &Candidate, existing: &Candidate) -> bool {
    let both_verified = [candidate, existing].iter().all(|c| {
        c.sponsor_verified
            && c.rules_verified
            && !c.sponsor.trim().is_empty()
            && !c.sponsor_domain.is_empty()
            && c.rules_url.as_deref().is_some_and(|u| !u.is_empty())
            && !c.rules_text.trim().is_empty()
            && c.draw_id.as_deref().is_some_and(|d| !d.trim().is_empty())
    });
    if !both_verified {
        return false;
    }
    if candidate.sponsor_domain != existing.sponsor_domain {
        return false;
    }
    let Ok(c_rules) = canonical_url(candidate.rules_url.as_deref().unwrap_or("")) else {
        return false;
    };
    let Ok(e_rules) = canonical_url(existing.rules_url.as_deref().unwrap_or("")) else {
        return false;
    };
    c_rules == e_rules
        && candidate.draw_id.as_deref().unwrap_or("").trim()
            != existing.draw_id.as_deref().unwrap_or("").trim()
}

/// Check if two candidates may be aliases for the same draw under verified rules.
pub fn is_possible_draw_alias(candidate: &Candidate, existing: &Candidate) -> bool {
    if existing.sponsor_domain.to_lowercase() != candidate.sponsor_domain.to_lowercase() {
        return false;
    }
    let (Some(ref c_rules), Some(ref e_rules)) = (&candidate.rules_url, &existing.rules_url) else {
        return false;
    };
    let (Ok(cr), Ok(er)) = (canonical_url(c_rules), canonical_url(e_rules)) else {
        return false;
    };
    if cr != er {
        return false;
    }
    let c_id = candidate.draw_id.as_deref().filter(|s| !s.is_empty());
    let e_id = existing.draw_id.as_deref().filter(|s| !s.is_empty());
    let same_draw = matches!((c_id, e_id), (Some(a), Some(b)) if a == b);
    let ambiguous = (c_id.is_none() || e_id.is_none()) && candidate.deadline == existing.deadline;
    same_draw || ambiguous
}
