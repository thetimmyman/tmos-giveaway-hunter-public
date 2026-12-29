//! Deterministic intake helpers. Extracted text is evidence to review, not trust.

use std::collections::HashSet;
use std::sync::LazyLock;

use regex::Regex;
use url::Url;

use crate::models::{http_url, Candidate, ValidationError};
use crate::prizes::prize_category;
use crate::rules::{affirmative_re, required_purchase, sensitive_requests, state_lists};
use crate::timing::{closing_date, entry_limit};

static WS_RE: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"\s+").expect("valid ws regex"));
static SPONSOR_LINE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?im)^\s*(?:sponsor|sponsored by)\s*:\s*([^\n]{1,250})")
        .expect("valid sponsor regex")
});
static PRIZE_LINE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?im)^\s*(?:(?:grand\s+)?prize(?:\s+description)?)\s*:\s*([^\n]{1,1000})")
        .expect("valid prize line regex")
});
static RULES_LINK_LABEL_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:official\s+rules|sweepstakes\s+rules|giveaway\s+rules|terms\s+(?:and|&)\s+conditions)\b")
        .expect("valid rules link label regex")
});
static SPONSOR_LINK_LABEL_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^\s*(?:sponsor(?:\s+website)?|sponsored by\s+.+)\s*$")
        .expect("valid sponsor link label regex")
});
static OFFICIAL_RULES_HEADING_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?im)^\s*official rules\s*$").expect("valid official rules heading regex")
});
static COUNTRY_PATTERNS: LazyLock<Vec<(Regex, &'static str)>> = LazyLock::new(|| {
    [
        (r"United States(?: of America)?|U\.?S\.?A?\.?", "US"),
        (r"Canada", "CA"),
        (r"United Kingdom|UK", "GB"),
        (r"Australia", "AU"),
        (r"New Zealand", "NZ"),
    ]
    .into_iter()
    .map(|(name, code)| {
        let pat = format!(
            r"(?i)\b(?:open\s+(?:only\s+)?to|(?:legal\s+)?residents\s+of)\s+(?:(?:legal\s+)?residents\s+of\s+)?(?:the\s+)?(?:(?:fifty\s+\(50\)|50)\s+)?(?:{name})\b"
        );
        (Regex::new(&pat).expect("valid country regex"), code)
    })
    .collect()
});
static WORLDWIDE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:open worldwide|worldwide eligibility)\b").expect("valid worldwide regex")
});
static EXCEPT_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:except|excluding|excluded)\b").expect("valid except regex")
});
static AGE_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\b(?:(?:age[ds]?\s+|at least\s+|must be\s+)(\d{1,2})\s*(?:years(?:\s+of\s+age)?\s*)?(?:or older|and older|\+|years of age)|(\d{1,2})\s+years\s+of\s+age\s+(?:or|and)\s+older\b)",
    )
    .expect("valid age regex")
});
static ARV_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:MSRP|ARV|approximate retail value)\s*(?:of|:|is)?\s*(?:US\s*)?\$\s*([\d,]+(?:\.\d{1,2})?)")
        .expect("valid arv regex")
});
static QUANTITY_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(\d{1,4})\s+(?:identical\s+)?(?:prizes|winners)\b")
        .expect("valid quantity regex")
});
static ACTION_PATTERNS: LazyLock<Vec<(Regex, &'static str)>> = LazyLock::new(|| {
    [
        (
            r"(?i)\b(?:must|required to)\s+(?:subscribe|sign up).{0,50}newsletter",
            "newsletter subscription",
        ),
        (r"(?i)\b(?:must|required to)\s+follow\b", "social follow"),
        (
            r"(?i)\b(?:must|required to)\s+(?:download|install).{0,30}app\b",
            "app installation",
        ),
        (
            r"(?i)\b(?:must|required to)\s+(?:tag|refer).{0,30}friend",
            "refer or tag friends",
        ),
    ]
    .into_iter()
    .map(|(pat, label)| (Regex::new(pat).expect("valid action regex"), label))
    .collect()
});
static COST_PATTERNS: LazyLock<Vec<(Regex, &'static str)>> = LazyLock::new(|| {
    [
        (
            r"(?i)\b(?:entry|processing)\s+fee\s*(?:of|:|is)?\s*\$",
            "entry or processing fee",
        ),
        (
            r"(?i)\b(?:winner|entrant|you)\s+(?:must|will)\s+pay\s+(?:for\s+)?shipping\b",
            "shipping charge",
        ),
    ]
    .into_iter()
    .map(|(pat, label)| (Regex::new(pat).expect("valid cost regex"), label))
    .collect()
});
static GAMBLING_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:paid raffle|sports betting|casino wagering)\b")
        .expect("valid gambling regex")
});

#[derive(Default)]
struct ParsedPage {
    text: Vec<String>,
    title: Vec<String>,
    headings: Vec<String>,
    links: Vec<(String, String)>,
}

fn decode_entities(input: &str) -> String {
    if !input.contains('&') {
        return input.to_string();
    }
    let mut out = String::with_capacity(input.len());
    let bytes = input.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'&' {
            if let Some(rel_end) = input[i + 1..].find(';') {
                if rel_end <= 12 {
                    let entity = &input[i + 1..i + 1 + rel_end];
                    let decoded = match entity {
                        "amp" => Some("&".to_string()),
                        "lt" => Some("<".to_string()),
                        "gt" => Some(">".to_string()),
                        "quot" => Some("\"".to_string()),
                        "apos" | "#39" => Some("'".to_string()),
                        "nbsp" => Some("\u{00A0}".to_string()),
                        "mdash" => Some("\u{2014}".to_string()),
                        "ndash" => Some("\u{2013}".to_string()),
                        "rsquo" => Some("\u{2019}".to_string()),
                        "lsquo" => Some("\u{2018}".to_string()),
                        "rdquo" => Some("\u{201D}".to_string()),
                        "ldquo" => Some("\u{201C}".to_string()),
                        s if s.starts_with("#x") || s.starts_with("#X") => {
                            u32::from_str_radix(&s[2..], 16)
                                .ok()
                                .and_then(char::from_u32)
                                .map(|c| c.to_string())
                        }
                        s if s.starts_with('#') => s[1..]
                            .parse::<u32>()
                            .ok()
                            .and_then(char::from_u32)
                            .map(|c| c.to_string()),
                        _ => None,
                    };
                    if let Some(rep) = decoded {
                        out.push_str(&rep);
                        i += rel_end + 2;
                        continue;
                    }
                }
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn extract_href(attrs_str: &str) -> Option<String> {
    let lower = attrs_str.to_lowercase();
    let idx = lower.find("href")?;
    let rest = attrs_str[idx + 4..].trim_start();
    let rest = rest.strip_prefix('=')?.trim_start();
    if let Some(stripped) = rest.strip_prefix('"') {
        let end = stripped.find('"')?;
        Some(decode_entities(&stripped[..end]))
    } else if let Some(stripped) = rest.strip_prefix('\'') {
        let end = stripped.find('\'')?;
        Some(decode_entities(&stripped[..end]))
    } else {
        let end = rest
            .find(|c: char| c.is_whitespace() || c == '>' || c == '/')
            .unwrap_or(rest.len());
        if end == 0 {
            None
        } else {
            Some(decode_entities(&rest[..end]))
        }
    }
}

fn parse_html(html: &str) -> ParsedPage {
    let mut page = ParsedPage::default();
    let mut skip: usize = 0;
    let mut in_title = false;
    let mut in_heading = false;
    let mut anchor_href: Option<String> = None;
    let mut anchor_text: Vec<String> = Vec::new();

    let mut pos = 0;
    let bytes = html.as_bytes();
    while pos < bytes.len() {
        if bytes[pos] == b'<' {
            // HTML comment
            if html[pos..].starts_with("<!--") {
                if let Some(end) = html[pos + 4..].find("-->") {
                    pos = pos + 4 + end + 3;
                    continue;
                } else {
                    break;
                }
            }
            if let Some(rel_gt) = html[pos + 1..].find('>') {
                let raw_tag = html[pos + 1..pos + 1 + rel_gt].trim();
                pos = pos + 1 + rel_gt + 1;
                if raw_tag.is_empty() || raw_tag.starts_with('!') || raw_tag.starts_with('?') {
                    continue;
                }
                let is_end = raw_tag.starts_with('/');
                let body = if is_end {
                    raw_tag[1..].trim()
                } else {
                    raw_tag.trim_end_matches('/').trim()
                };
                let (name_raw, attrs_raw) = match body.find(|c: char| c.is_whitespace()) {
                    Some(idx) => (&body[..idx], &body[idx..]),
                    None => (body, ""),
                };
                let tag = name_raw.to_ascii_lowercase();
                let is_skip_tag = matches!(
                    tag.as_str(),
                    "script" | "style" | "noscript" | "template"
                );
                let is_block_tag = matches!(
                    tag.as_str(),
                    "p" | "div" | "li" | "h1" | "h2" | "h3" | "section" | "article" | "tr"
                );

                if is_end {
                    if is_skip_tag {
                        skip = skip.saturating_sub(1);
                        continue;
                    }
                    if skip > 0 {
                        continue;
                    }
                    if tag == "title" {
                        in_title = false;
                    }
                    if tag == "h1" {
                        in_heading = false;
                    }
                    if tag == "a" {
                        if let Some(href) = anchor_href.take() {
                            page.links.push((href, anchor_text.join(" ")));
                            anchor_text.clear();
                        }
                    }
                    if is_block_tag {
                        page.text.push("\x02".to_string());
                    }
                } else {
                    if is_skip_tag {
                        skip += 1;
                    }
                    if skip > 0 {
                        continue;
                    }
                    if tag == "br" {
                        page.text.push("\x01".to_string());
                    } else if is_block_tag {
                        page.text.push("\x02".to_string());
                    }
                    if tag == "title" {
                        in_title = true;
                    }
                    if tag == "h1" {
                        in_heading = true;
                    }
                    if tag == "a" {
                        if let Some(href) = extract_href(attrs_raw) {
                            if !href.is_empty() {
                                anchor_href = Some(href);
                                anchor_text.clear();
                            }
                        }
                    }
                }
                continue;
            }
        }

        let next_lt = html[pos..]
            .find('<')
            .map(|rel| pos + rel)
            .unwrap_or(bytes.len());
        let data = if next_lt == pos {
            pos += 1;
            "<".to_string()
        } else {
            let chunk = &html[pos..next_lt];
            pos = next_lt;
            decode_entities(chunk)
        };
        if skip == 0 {
            page.text.push(data.clone());
            if in_title {
                page.title.push(data.clone());
            }
            if in_heading {
                page.headings.push(data.clone());
            }
            if anchor_href.is_some() {
                anchor_text.push(data);
            }
        }
    }
    page
}

fn line_match(re: &Regex, text: &str) -> String {
    re.captures(text)
        .and_then(|c| c.get(1))
        .map(|m| WS_RE.replace_all(m.as_str(), " ").trim().to_string())
        .unwrap_or_default()
}

fn safe_link(base: &str, relative: &str) -> Option<String> {
    let base_url = Url::parse(base).ok()?;
    let joined = base_url.join(relative).ok()?;
    http_url(joined.as_str()).ok()
}

/// Extract explicit, narrow facts without networking or interpreting page commands.
pub fn extract_candidate(url: &str, html: &str) -> Result<Candidate, ValidationError> {
    http_url(url)?;
    let page = parse_html(html);
    let joined = page.text.concat().replace(['\x01', '\x02'], "\n");
    let text = joined
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .collect::<Vec<_>>()
        .join("\n");

    let heading_or_title = if !page.headings.is_empty() {
        page.headings.join(" ")
    } else {
        page.title.join(" ")
    };
    let title_trimmed = heading_or_title.trim();
    let title = if title_trimmed.is_empty() {
        "Untitled giveaway".to_string()
    } else {
        title_trimmed.to_string()
    };

    let sponsor = line_match(&SPONSOR_LINE_RE, &text);
    let mut rules_url: Option<String> = None;
    let mut sponsor_domain = String::new();
    for (href, label) in &page.links {
        let Some(link) = safe_link(url, href) else {
            continue;
        };
        if rules_url.is_none() && RULES_LINK_LABEL_RE.is_match(label) {
            rules_url = Some(link.clone());
        }
        if SPONSOR_LINK_LABEL_RE.is_match(label) {
            if let Ok(parsed) = Url::parse(&link) {
                if let Some(host) = parsed.host_str() {
                    sponsor_domain = host.strip_prefix("www.").unwrap_or(host).to_string();
                }
            }
        }
    }
    if rules_url.is_none() && OFFICIAL_RULES_HEADING_RE.is_match(&text) {
        rules_url = Some(url.to_string());
    }

    let prize = line_match(&PRIZE_LINE_RE, &text);
    let mut countries: Vec<String> = Vec::new();
    for (re, code) in COUNTRY_PATTERNS.iter() {
        if affirmative_re(&text, re) {
            countries.push((*code).to_string());
        }
    }
    let (regions, excluded_regions) = state_lists(&text);
    if !regions.is_empty() && countries.is_empty() {
        countries.push("US".to_string());
    }
    if WORLDWIDE_RE.is_match(&text) && !EXCEPT_RE.is_match(&text) {
        countries = vec!["*".to_string()];
    }

    let ages: HashSet<u8> = AGE_RE
        .captures_iter(&text)
        .filter_map(|c| c.get(1).or_else(|| c.get(2))?.as_str().parse::<u8>().ok())
        .collect();
    let minimum_age = if ages.len() == 1 {
        ages.into_iter().next()
    } else {
        None
    };

    let msrp = ARV_RE
        .captures(&text)
        .and_then(|c| c.get(1))
        .and_then(|m| m.as_str().replace(',', "").parse::<f64>().ok());
    let quantity = QUANTITY_RE
        .captures(&text)
        .and_then(|c| c.get(1))
        .and_then(|m| m.as_str().parse::<u32>().ok())
        .unwrap_or(1);

    let end = closing_date(&text);
    let limit = entry_limit(&text);

    let mut actions = Vec::new();
    for (re, label) in ACTION_PATTERNS.iter() {
        if affirmative_re(&text, re) {
            actions.push((*label).to_string());
        }
    }
    let purchase_required = required_purchase(&text);
    let mut costs = Vec::new();
    for (re, label) in COST_PATTERNS.iter() {
        if re.is_match(&text) {
            costs.push((*label).to_string());
        }
    }
    let category = prize_category(&prize, &title);
    let mut notes = vec![
        "Unverified visible page text; verify the sponsor, official rules, eligibility, and requested actions before preparation"
            .to_string(),
    ];
    if end.instant.is_none() {
        notes.push("No unambiguous closing time and timezone were found".to_string());
    }
    if limit.entry_limit.is_none() {
        notes.push("Check the entry limit and reset period in the official rules".to_string());
    }

    let mut candidate = Candidate::new(url);
    candidate.title = title;
    candidate.sponsor = sponsor;
    candidate.sponsor_domain = sponsor_domain;
    candidate.rules_url = rules_url;
    candidate.rules_text = text.clone();
    candidate.category = category;
    candidate.prize_description = prize;
    candidate.quantity = quantity;
    candidate.msrp = msrp;
    candidate.countries = countries;
    candidate.minimum_age = minimum_age;
    candidate.deadline = end.instant;
    candidate.entry_limit = limit.entry_limit;
    candidate.entry_frequency = limit.entry_frequency;
    candidate.limit_scope = limit.limit_scope;
    candidate.entry_timezone = limit.entry_timezone;
    candidate.regions = regions;
    candidate.excluded_regions = excluded_regions;
    candidate.required_actions = actions;
    candidate.purchase_required = purchase_required;
    candidate.personal_fields = sensitive_requests(&text);
    candidate.gambling = GAMBLING_RE.is_match(&text);
    candidate.costs = costs;
    candidate.source_urls = vec![url.to_string()];
    candidate.extraction_notes = notes;
    candidate.validated()
}
