//! Extract explicitly labelled entry dates and recurring entry windows.
//! Never assign a default closing hour or timezone.

use std::collections::HashSet;
use std::sync::LazyLock;

use chrono::{DateTime, Duration, NaiveDate, Utc};
use jiff::civil::{Date, DateTime as CivilDateTime, Time};
use jiff::tz::TimeZone;
use jiff::Timestamp;
use regex::Regex;

use crate::models::{Candidate, EntryFrequency, LimitScope};

const DATE_PAT: &str = r"(?:\d{4}-\d\d-\d\d|\d{1,2}/\d{1,2}/\d{4}|(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sept?(?:ember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4})";
const CLOCK_PAT: &str = r"\d{1,2}(?::\d\d(?::\d\d)?)?\s*[ap]\.?m\.?\s*(?:[ECMP][SD]?T|(?:Eastern|Central|Mountain|Pacific)\s+(?:(?:Standard|Daylight)\s+)?Time|UTC)\b";

static STAMP_RE: LazyLock<Regex> = LazyLock::new(|| {
    let pat = format!(
        r"(?i)\A(?:(?P<iso>\d{{4}}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d)?(?:Z|[+-]\d\d:\d\d))\b|(?P<clock>{CLOCK_PAT})\s+(?:on\s+)?(?P<date>{DATE_PAT})\b|(?P<day>{DATE_PAT})\b(?:,?\s+(?:at\s+)?(?P<time>{CLOCK_PAT}))?)"
    );
    Regex::new(&pat).expect("valid stamp regex")
});

static END_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\b(?:ends?|deadline|closes?|end\s+date|entries\s+(?:must\s+be\s+)?received\s+by)\s*(?:on\b|at\b|is\b|:)?\s*",
    )
    .expect("valid end regex")
});

static START_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?im)\b(?:(?:sweepstakes|contest|promotion|giveaway|entry\s+period|entries)\s+(?:starts?|begins?|opens?)|start\s+date|^begins?)\s*(?:on\b|at\b|is\b|:)?\s*",
    )
    .expect("valid start regex")
});

static NON_ENTRY_END_PREFIX_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\b(?:sale|offer|sale\s+period|prize\s+claim|claim|redemption|response|notification|postmark|shipping|verification|voting|voting\s+period)\s+$",
    )
    .expect("valid non-entry prefix regex")
});

static CLOCK_SPLIT_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\s*([AP])M\s*").expect("valid clock split regex"));

static LIMIT_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\b(?:one(?:\s*\(1\))?|1)\s+(?:online\s+)?entry\s+per\s+(person|entrant|household)\b([^\n.!?]{0,120})",
    )
    .expect("valid limit regex")
});

static PERIOD_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)\A[,\s]*(?:(?:(?:per|each|every)\s+(?:calendar\s+)?(day|week|24[ -]hours?))|(?:for|during|throughout)\s+the\s+(?:entire\s+)?(?:promotion|sweepstakes|entry)(?:\s+period)?)?(?:\s*\(?((?:[ECMP]T)|(?:Eastern|Central|Mountain|Pacific)\s+Time)\)?)?\s*\z",
    )
    .expect("valid period regex")
});

fn zone_for_initial(initial: char) -> Option<&'static str> {
    match initial.to_ascii_uppercase() {
        'E' => Some("America/New_York"),
        'C' => Some("America/Chicago"),
        'M' => Some("America/Denver"),
        'P' => Some("America/Los_Angeles"),
        _ => None,
    }
}

fn month_number(prefix: &str) -> Option<u32> {
    match prefix.to_ascii_lowercase().as_str() {
        "jan" => Some(1),
        "feb" => Some(2),
        "mar" => Some(3),
        "apr" => Some(4),
        "may" => Some(5),
        "jun" => Some(6),
        "jul" => Some(7),
        "aug" => Some(8),
        "sep" => Some(9),
        "oct" => Some(10),
        "nov" => Some(11),
        "dec" => Some(12),
        _ => None,
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default)]
pub struct EntryDate {
    pub instant: Option<DateTime<Utc>>,
    pub day: Option<NaiveDate>,
}

impl EntryDate {
    pub fn elapsed(&self, now: DateTime<Utc>) -> bool {
        if let Some(instant) = self.instant {
            return instant <= now;
        }
        // Without a clock it's only certainly over once the date has passed even at UTC-12.
        if let Some(day) = self.day {
            return day < (now - Duration::hours(12)).date_naive();
        }
        false
    }
}

fn parse_day(text: &str) -> Option<NaiveDate> {
    if text.contains('-') {
        return NaiveDate::parse_from_str(text, "%Y-%m-%d").ok();
    }
    if text.contains('/') {
        let mut parts = text.split('/');
        let month: u32 = parts.next()?.parse().ok()?;
        let day: u32 = parts.next()?.parse().ok()?;
        let year: i32 = parts.next()?.parse().ok()?;
        if parts.next().is_some() {
            return None;
        }
        return NaiveDate::from_ymd_opt(year, month, day);
    }
    let parts: Vec<&str> = text.split_whitespace().collect();
    if parts.len() != 3 {
        return None;
    }
    let month_prefix = parts[0].get(..3)?;
    let month = month_number(month_prefix)?;
    let day_str = parts[1].trim_end_matches(|c: char| {
        matches!(c, ',' | 's' | 't' | 'n' | 'd' | 'r' | 'h' | 'S' | 'T' | 'N' | 'D' | 'R' | 'H')
    });
    let day: u32 = day_str.parse().ok()?;
    let year: i32 = parts[2].parse().ok()?;
    NaiveDate::from_ymd_opt(year, month, day)
}

fn parse_local_clock(day: NaiveDate, clock: &str) -> Option<DateTime<Utc>> {
    let normalized = clock.to_uppercase().replace('.', "");
    let m = CLOCK_SPLIT_RE.captures(&normalized)?;
    let full = m.get(0)?;
    let digits = &normalized[..full.start()];
    let half = m.get(1)?.as_str();
    let mut label = normalized[full.end()..].trim().to_string();

    let mut nums = digits.split(':');
    let hour: u32 = nums.next()?.parse().ok()?;
    let minute: u32 = match nums.next() {
        Some(s) => s.parse().ok()?,
        None => 0,
    };
    let second: u32 = match nums.next() {
        Some(s) => s.parse().ok()?,
        None => 0,
    };
    if nums.next().is_some() || !(1..=12).contains(&hour) || minute >= 60 || second >= 60 {
        return None;
    }
    let hour24 = (hour % 12) + if half == "P" { 12 } else { 0 };

    let tz = if label == "UTC" {
        TimeZone::UTC
    } else {
        let initial = label.chars().next()?;
        let tz_name = zone_for_initial(initial)?;
        TimeZone::get(tz_name).ok()?
    };

    let civil = CivilDateTime::new(
        day.year() as i16,
        day.month() as i8,
        day.day() as i8,
        hour24 as i8,
        minute as i8,
        second as i8,
        0,
    )
    .ok()?;
    // Reject nonexistent (spring-forward gap) or repeated (fall-back fold) wall times.
    let zoned = tz.to_ambiguous_zoned(civil).unambiguous().ok()?;

    if label.contains(' ') {
        label = label
            .split_whitespace()
            .filter_map(|w| w.chars().next())
            .collect();
    }
    if label.len() == 3 {
        let info = tz.to_offset_info(zoned.timestamp());
        if info.abbreviation() != label {
            return None;
        }
    }
    let ts = zoned.timestamp();
    DateTime::from_timestamp(ts.as_second(), ts.subsec_nanosecond() as u32)
}

use chrono::Datelike;

fn slice_before_chars(text: &str, byte_end: usize, max_chars: usize) -> &str {
    let prefix = &text[..byte_end];
    let start = prefix
        .char_indices()
        .rev()
        .nth(max_chars.saturating_sub(1))
        .map(|(idx, _)| idx)
        .unwrap_or(0);
    &prefix[start..]
}

fn entry_date(text: &str, is_end: bool) -> EntryDate {
    let label = if is_end { &*END_RE } else { &*START_RE };
    let mut found = HashSet::new();

    for marker in label.find_iter(text) {
        if is_end {
            let before = slice_before_chars(text, marker.start(), 40);
            if NON_ENTRY_END_PREFIX_RE.is_match(before) {
                continue;
            }
        }
        let rest = &text[marker.end()..];
        let Some(caps) = STAMP_RE.captures(rest) else {
            continue;
        };
        if let Some(iso_m) = caps.name("iso") {
            let iso_str = iso_m.as_str().to_uppercase().replace(' ', "T");
            match DateTime::parse_from_rfc3339(&iso_str) {
                Ok(parsed) => {
                    found.insert(EntryDate {
                        instant: Some(parsed.with_timezone(&Utc)),
                        day: Some(parsed.date_naive()),
                    });
                }
                Err(_) => return EntryDate::default(),
            }
        } else {
            let day_str = caps
                .name("date")
                .or_else(|| caps.name("day"))
                .map(|m| m.as_str());
            let Some(day_str) = day_str else {
                return EntryDate::default();
            };
            let Some(day) = parse_day(day_str) else {
                return EntryDate::default();
            };
            let clock = caps
                .name("clock")
                .or_else(|| caps.name("time"))
                .map(|m| m.as_str());
            let instant = clock.and_then(|c| parse_local_clock(day, c));
            found.insert(EntryDate {
                instant,
                day: Some(day),
            });
        }
    }

    if found.len() == 1 {
        found.into_iter().next().unwrap_or_default()
    } else {
        EntryDate::default()
    }
}

pub fn closing_date(text: &str) -> EntryDate {
    entry_date(text, true)
}

pub fn opening_date(text: &str) -> EntryDate {
    entry_date(text, false)
}

/// Display the ledger's conservative one-attempt window, never an entry grant.
pub fn next_review_at(
    candidate: &Candidate,
    submitted: Option<DateTime<Utc>>,
) -> Option<DateTime<Utc>> {
    let submitted = submitted?;
    candidate.entry_limit?;
    match candidate.entry_frequency {
        EntryFrequency::Single => None,
        EntryFrequency::CalendarDay => {
            let tz_name = candidate.entry_timezone.as_deref()?;
            let tz = TimeZone::get(tz_name).ok()?;
            let ts = Timestamp::new(submitted.timestamp(), submitted.timestamp_subsec_nanos() as i32)
                .ok()?;
            let local_date = ts.to_zoned(tz.clone()).date();
            let tomorrow: Date = local_date.tomorrow().ok()?;
            let midnight = tomorrow.to_datetime(Time::MIN);
            let next_zoned = midnight.to_zoned(tz).ok()?;
            let next_ts = next_zoned.timestamp();
            DateTime::from_timestamp(next_ts.as_second(), next_ts.subsec_nanosecond() as u32)
        }
        EntryFrequency::Weekly => Some(submitted + Duration::days(7)),
        EntryFrequency::Rolling24h => Some(submitted + Duration::days(1)),
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProposedEntryLimit {
    pub entry_limit: Option<u32>,
    pub entry_frequency: EntryFrequency,
    pub limit_scope: LimitScope,
    pub entry_timezone: Option<String>,
}

impl Default for ProposedEntryLimit {
    fn default() -> Self {
        Self {
            entry_limit: None,
            entry_frequency: EntryFrequency::Single,
            limit_scope: LimitScope::Person,
            entry_timezone: None,
        }
    }
}

/// Propose only unambiguous one-entry rules with an explicit scope.
pub fn entry_limit(text: &str) -> ProposedEntryLimit {
    let mut limits: HashSet<(EntryFrequency, LimitScope, Option<String>)> = HashSet::new();
    for caps in LIMIT_RE.captures_iter(text) {
        let scope_raw = caps.get(1).map(|m| m.as_str()).unwrap_or("");
        let tail = caps.get(2).map(|m| m.as_str()).unwrap_or("");
        if tail.chars().count() == 120 {
            return ProposedEntryLimit::default();
        }
        let Some(period) = PERIOD_RE.captures(tail) else {
            return ProposedEntryLimit::default();
        };
        let interval = period
            .get(1)
            .map(|m| m.as_str().to_lowercase())
            .unwrap_or_default();
        let frequency = if interval == "day" {
            EntryFrequency::CalendarDay
        } else if interval == "week" {
            EntryFrequency::Weekly
        } else if !interval.is_empty() {
            EntryFrequency::Rolling24h
        } else {
            EntryFrequency::Single
        };
        let zone = if interval == "day" {
            period
                .get(2)
                .and_then(|m| m.as_str().chars().next())
                .and_then(zone_for_initial)
                .map(str::to_string)
        } else {
            None
        };
        let scope = if scope_raw.eq_ignore_ascii_case("household") {
            LimitScope::Household
        } else {
            LimitScope::Person
        };
        limits.insert((frequency, scope, zone));
    }

    if limits.len() != 1 {
        return ProposedEntryLimit::default();
    }
    let (entry_frequency, limit_scope, entry_timezone) = limits.into_iter().next().unwrap();
    ProposedEntryLimit {
        entry_limit: Some(1),
        entry_frequency,
        limit_scope,
        entry_timezone,
    }
}
