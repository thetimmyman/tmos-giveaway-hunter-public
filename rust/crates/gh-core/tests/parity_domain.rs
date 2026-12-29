//! Comprehensive unit and parity tests against Python's `test_domain.py`,
//! `test_review_priority.py`, `test_rules_review.py`, and `examples/*.json`.

use std::collections::BTreeMap;
use std::fs;
use std::path::PathBuf;

use chrono::{DateTime, Duration, TimeZone, Utc};
use gh_core::polling::{normalise_error_type, normalise_feed_counts, normalise_search_result};
use gh_core::{
    assess, canonical_url, closing_date, dedup_key, entry_limit, extract_candidate, next_review_at,
    rank, Candidate, EntryFrequency, LimitScope, OddsEvidence, OddsKind, PoolType, Profile,
};

fn now_2030() -> DateTime<Utc> {
    Utc.with_ymd_and_hms(2030, 1, 1, 0, 0, 0).unwrap()
}

fn now_2030_noon() -> DateTime<Utc> {
    Utc.with_ymd_and_hms(2030, 1, 1, 12, 0, 0).unwrap()
}

fn now_2030_17() -> DateTime<Utc> {
    Utc.with_ymd_and_hms(2030, 1, 1, 17, 0, 0).unwrap()
}

fn base_candidate() -> Candidate {
    let mut c = Candidate::new("https://example.com/draw");
    c.title = "Laptop giveaway".to_string();
    c.sponsor = "Example".to_string();
    c.sponsor_domain = "example.com".to_string();
    c.rules_url = Some("https://example.com/rules".to_string());
    c.rules_text = "Synthetic rules for a free laptop drawing.".to_string();
    c.countries = vec!["US".to_string()];
    c.minimum_age = Some(18);
    c.deadline = Some(now_2030() + Duration::days(1));
    c.sponsor_verified = true;
    c.rules_verified = true;
    c.useful_value = Some(400.0);
    c.category = "electronics".to_string();
    c.observed_at = now_2030();
    c.validated().unwrap()
}

fn base_profile() -> Profile {
    let p = Profile {
        country: Some("US".to_string()),
        region: Some("NY".to_string()),
        age: Some(30),
        verified: true,
        ..Profile::default()
    };
    p.validated().unwrap()
}

fn lead() -> Candidate {
    let mut c = Candidate::new("https://example.org/draw");
    c.title = "Winter drawing".to_string();
    c.prize_description = "A gaming laptop".to_string();
    c.entry_limit = None;
    c.observed_at = now_2030_noon();
    c.validated().unwrap()
}

fn repo_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../..")
        .canonicalize()
        .unwrap()
}

#[test]
fn parity_against_example_fixtures_matches_python_exactly() {
    let root = repo_root();
    let c_raw = fs::read_to_string(root.join("examples/candidate.example.json")).unwrap();
    let p_raw = fs::read_to_string(root.join("examples/profile.example.json")).unwrap();

    let candidate: Candidate = serde_json::from_str::<Candidate>(&c_raw)
        .unwrap()
        .validated()
        .unwrap();
    let profile: Profile = serde_json::from_str::<Profile>(&p_raw)
        .unwrap()
        .validated()
        .unwrap();

    assert_eq!(
        canonical_url(&candidate.url).unwrap(),
        "https://example.com/synthetic-laptop-drawing"
    );
    assert_eq!(
        dedup_key(&candidate).unwrap(),
        "e3ba29976e5bb6bcb76de59a092ea69c745dc0367a0601255ef64a3ab0c6cfac"
    );

    let a = assess(&candidate, &profile, now_2030_noon());
    assert_eq!(a.eligibility, "unknown");
    assert!(a.blocked);
    assert_eq!(a.review_hold, None);
    assert_eq!(a.confidence, "low");
    assert_eq!(a.rule_signals.purchase, "no purchase required");
    assert_eq!(a.rule_signals.route, "unknown");
    assert_eq!(
        a.reasons,
        vec![
            "The eligibility profile has not been verified",
            "Your country is unknown",
            "Your age is unknown",
            "Sponsor identity and domain require verification",
            "Official rules require retrieval and verification",
        ]
    );
    assert_eq!(
        a.flags,
        vec![
            "Useful value has not been assessed; MSRP is not useful value",
            "Review requested personal fields: name, email",
            "Prefill is not authorized by the reviewed rules",
            "Odds are unknown",
        ]
    );

    let r = rank(
        &candidate,
        &profile,
        now_2030_noon(),
        "discovered",
        a.review_hold.as_deref(),
    );
    assert_eq!(r.score, 56.25);
    assert_eq!(r.category, "electronics");
    assert_eq!(r.evidence, "rules-linked");
    assert!(!r.closing_soon);
    assert_eq!(r.held_reason, None);
    assert_eq!(r.odds.tier, "unknown");
    assert_eq!(r.odds.probability, None);
    assert_eq!(r.odds.expected_value, None);
    assert_eq!(
        r.why,
        vec![
            "Interest in electronics adds 35.0 of 35 points",
            "Estimated effort of 5 minutes adds 11.2 of 15 points",
            "Rules evidence adds 5 of 10 points. Sponsor verification adds 0 of 5",
            "A future closing time adds 5 points",
            "No personal value recorded. Advertised prices earn no points",
            "Preferred keywords: laptop",
        ]
    );
}

#[test]
fn verified_free_draw_is_eligible_for_preparation() {
    let result = assess(&base_candidate(), &base_profile(), now_2030());
    assert_eq!(result.eligibility, "eligible");
    assert!(!result.blocked);
    assert_eq!(result.confidence, "high");
}

#[test]
fn paid_or_gambling_entry_is_blocked() {
    let mut c1 = base_candidate();
    c1.purchase_required = true;
    assert!(assess(&c1, &base_profile(), now_2030()).blocked);

    let mut c2 = base_candidate();
    c2.gambling = true;
    assert!(assess(&c2, &base_profile(), now_2030()).blocked);

    let mut c3 = base_candidate();
    c3.costs = vec!["shipping charge".to_string()];
    assert!(assess(&c3, &base_profile(), now_2030()).blocked);

    let mut c4 = base_candidate();
    c4.required_actions = vec!["pay an entry fee".to_string()];
    assert!(assess(&c4, &base_profile(), now_2030()).blocked);
}

#[test]
fn missing_country_or_age_facts_are_unknown_not_inferred_eligible() {
    let mut c1 = base_candidate();
    c1.countries.clear();
    let r1 = assess(&c1, &base_profile(), now_2030());
    assert_eq!(r1.eligibility, "unknown");
    assert!(r1.blocked);

    let mut c2 = base_candidate();
    c2.minimum_age = None;
    let r2 = assess(&c2, &base_profile(), now_2030());
    assert_eq!(r2.eligibility, "unknown");
    assert!(r2.blocked);
}

#[test]
fn ineligible_region_and_expired_draw_are_blocked() {
    let mut c1 = base_candidate();
    c1.excluded_regions = vec!["NY".to_string()];
    assert_eq!(
        assess(&c1, &base_profile(), now_2030()).eligibility,
        "ineligible"
    );

    let mut c2 = base_candidate();
    c2.deadline = Some(now_2030());
    assert!(assess(&c2, &base_profile(), now_2030()).blocked);
}

#[test]
fn unverified_or_missing_rules_cannot_be_prepared() {
    let mut c1 = base_candidate();
    c1.rules_verified = false;
    assert!(assess(&c1, &base_profile(), now_2030()).blocked);

    let mut c2 = base_candidate();
    c2.sponsor_verified = false;
    assert!(assess(&c2, &base_profile(), now_2030()).blocked);

    let mut c3 = base_candidate();
    c3.rules_text.clear();
    assert!(assess(&c3, &base_profile(), now_2030()).blocked);

    let mut p = base_profile();
    p.verified = false;
    assert!(assess(&base_candidate(), &p, now_2030()).blocked);
}

#[test]
fn restricted_region_with_unknown_profile_region_is_unknown() {
    let mut c = base_candidate();
    c.regions = vec!["NY".to_string()];
    let mut p = base_profile();
    p.region = None;
    let r = assess(&c, &p, now_2030());
    assert_eq!(r.eligibility, "unknown");
    assert!(r.blocked);
}

#[test]
fn http_urls_and_no_credentials_required() {
    let mut c1 = base_candidate();
    c1.url = "javascript:alert(1)".to_string();
    assert!(c1.validated().is_err());

    let mut c2 = base_candidate();
    c2.url = "https://user:password@example.com/draw".to_string();
    assert!(c2.validated().is_err());

    let mut c3 = base_candidate();
    c3.entry_timezone = Some("Not/A_Real_Zone".to_string());
    assert!(c3.validated().is_err());
}

#[test]
fn odds_calculations_match_python_exact_and_guards() {
    // Unknown odds
    let r = rank(&base_candidate(), &base_profile(), now_2030(), "discovered", None);
    assert_eq!(r.odds.tier, "unknown");
    assert_eq!(r.odds.probability, None);
    assert_eq!(r.odds.expected_value, None);

    // Exact ticket final pool
    let mut c = base_candidate();
    c.odds = Some(OddsEvidence {
        kind: OddsKind::Exact,
        pool_type: Some(PoolType::Tickets),
        pool_size: Some(100),
        our_entries: 2,
        prizes: Some(1),
        observed_at: Some(now_2030()),
        source_url: Some("https://example.com/results".to_string()),
        final_pool: true,
        ..OddsEvidence::default()
    });
    let odds = rank(&c, &base_profile(), now_2030(), "discovered", None).odds;
    assert_eq!(odds.tier, "exact");
    assert!((odds.probability.unwrap() - 0.02).abs() < 1e-12);
    assert!((odds.expected_value.unwrap() - 8.0).abs() < 1e-12);

    // Entrant count not treated as ticket count
    let mut c_ent = base_candidate();
    c_ent.odds = Some(OddsEvidence {
        kind: OddsKind::Estimate,
        pool_type: Some(PoolType::Entrants),
        pool_size: Some(100),
        our_entries: 2,
        prizes: Some(1),
        observed_at: Some(now_2030()),
        source_url: Some("https://example.com/count".to_string()),
        ..OddsEvidence::default()
    });
    assert_eq!(
        rank(&c_ent, &base_profile(), now_2030(), "discovered", None)
            .odds
            .probability,
        None
    );

    // Non-final snapshot is estimated
    let mut c_nf = base_candidate();
    c_nf.odds = Some(OddsEvidence {
        kind: OddsKind::Exact,
        pool_type: Some(PoolType::Tickets),
        pool_size: Some(100),
        prizes: Some(1),
        observed_at: Some(now_2030()),
        source_url: Some("https://example.com/count".to_string()),
        final_pool: false,
        ..OddsEvidence::default()
    });
    let nf_odds = rank(&c_nf, &base_profile(), now_2030(), "discovered", None).odds;
    assert_eq!(nf_odds.tier, "estimated");
    assert!(nf_odds.caveats.join(" ").to_lowercase().contains("final"));

    // Multiple tickets & multiple prizes without replacement
    let mut c_multi = base_candidate();
    c_multi.odds = Some(OddsEvidence {
        kind: OddsKind::Exact,
        pool_type: Some(PoolType::Tickets),
        pool_size: Some(10),
        our_entries: 2,
        prizes: Some(2),
        final_pool: true,
        observed_at: Some(now_2030()),
        source_url: Some("https://example.com/results".to_string()),
        ..OddsEvidence::default()
    });
    let multi = rank(&c_multi, &base_profile(), now_2030(), "discovered", None).odds;
    let expected_p = 1.0 - 28.0 / 45.0;
    assert!((multi.probability.unwrap() - expected_p).abs() < 1e-12);
    assert!((multi.expected_value.unwrap() - expected_p * 400.0).abs() < 1e-12);

    // Extreme counts bounded at 10,000
    let mut c_big = base_candidate();
    c_big.odds = Some(OddsEvidence {
        kind: OddsKind::Exact,
        pool_type: Some(PoolType::Tickets),
        pool_size: Some(1_000_000_000_000),
        our_entries: 1_000_000,
        prizes: Some(1_000_000),
        final_pool: true,
        observed_at: Some(now_2030()),
        source_url: Some("https://example.com/results".to_string()),
        ..OddsEvidence::default()
    });
    let big = rank(&c_big, &base_profile(), now_2030(), "discovered", None).odds;
    assert_eq!(big.probability, None);
    assert_eq!(big.tier, "unknown");

    // Published official odds
    let mut c_pub = base_candidate();
    c_pub.odds = Some(OddsEvidence {
        kind: OddsKind::Exact,
        published_probability: Some(0.001),
        observed_at: Some(now_2030()),
        source_url: Some("https://example.com/rules".to_string()),
        ..OddsEvidence::default()
    });
    let pub_odds = rank(&c_pub, &base_profile(), now_2030(), "discovered", None).odds;
    assert_eq!(pub_odds.tier, "exact");
    assert_eq!(pub_odds.probability, Some(0.001));
    assert!((pub_odds.expected_value.unwrap() - 0.4).abs() < 1e-12);

    c_pub.rules_verified = false;
    assert_eq!(
        rank(&c_pub, &base_profile(), now_2030(), "discovered", None)
            .odds
            .tier,
        "estimated"
    );

    // Weak indicator
    let mut c_weak = base_candidate();
    c_weak.odds = Some(OddsEvidence {
        kind: OddsKind::WeakIndicator,
        indicators: vec!["100 likes on a social post".to_string()],
        observed_at: Some(now_2030()),
        source_url: Some("https://example.com/post".to_string()),
        ..OddsEvidence::default()
    });
    let weak = rank(&c_weak, &base_profile(), now_2030(), "discovered", None).odds;
    assert_eq!(weak.tier, "weak-indicator");
    assert_eq!(weak.probability, None);
    let mut p_no_unk = base_profile();
    p_no_unk.include_unknown_odds = false;
    assert!(assess(&c_weak, &p_no_unk, now_2030()).blocked);
}

#[test]
fn dedup_key_and_canonical_url_parity() {
    let first = base_candidate();
    let mut tracked = base_candidate();
    tracked.url = "https://example.com/draw?utm_source=feed&fbclid=abc".to_string();
    let mut later = base_candidate();
    later.deadline = Some(now_2030() + Duration::days(2));
    let mut second_draw = base_candidate();
    second_draw.draw_id = Some("second-draw".to_string());
    let mut other_page = base_candidate();
    other_page.url = "https://example.com/different-promotion".to_string();

    assert_eq!(dedup_key(&first).unwrap(), dedup_key(&tracked).unwrap());
    assert_ne!(dedup_key(&first).unwrap(), dedup_key(&later).unwrap());
    assert_ne!(dedup_key(&first).unwrap(), dedup_key(&second_draw).unwrap());
    assert_ne!(dedup_key(&first).unwrap(), dedup_key(&other_page).unwrap());

    // Query parameter sorting & stripping
    assert_eq!(
        canonical_url("https://Example.COM:443/draw?b=2&utm_campaign=x&a=1#frag").unwrap(),
        "https://example.com/draw?a=1&b=2"
    );
}

#[test]
fn sensitive_personal_fields_block_preparation() {
    for field in [
        "ssn",
        "passport_number",
        "bank-account",
        "credit_card",
        "date_of_birth",
        "password",
    ] {
        let mut c = base_candidate();
        c.personal_fields = vec!["name".to_string(), "email".to_string(), field.to_string()];
        let result = assess(&c, &base_profile(), now_2030());
        assert!(result.blocked);
        assert!(result.reasons.iter().any(|r| r.contains("personal data")));
    }
}

#[test]
fn rolling_day_does_not_require_calendar_timezone() {
    let mut c1 = base_candidate();
    c1.entry_frequency = EntryFrequency::Rolling24h;
    assert!(!assess(&c1, &base_profile(), now_2030()).blocked);

    let mut c2 = base_candidate();
    c2.entry_frequency = EntryFrequency::Weekly;
    assert!(!assess(&c2, &base_profile(), now_2030()).blocked);

    let mut c3 = base_candidate();
    c3.entry_frequency = EntryFrequency::CalendarDay;
    assert!(assess(&c3, &base_profile(), now_2030()).blocked);
}

#[test]
fn extraction_captures_only_stated_facts_and_never_verifies() {
    let html = r#"<html><title>Synthetic laptop drawing</title><h1>Win a laptop</h1>
    <p>Sponsor: Example Inc.</p><p>Prize: One laptop.</p>
    <p>Open to legal residents of the United States, age 18 or older.</p>
    <p>No purchase necessary.</p><a href='/official-rules'>Official rules</a>
    <script>Open worldwide. ARV: $99999</script></html>"#;
    let result = extract_candidate("https://example.com/draw", html).unwrap();
    assert_eq!(result.title, "Win a laptop");
    assert_eq!(result.sponsor, "Example Inc.");
    assert_eq!(
        result.rules_url.as_deref(),
        Some("https://example.com/official-rules")
    );
    assert_eq!(result.countries, vec!["US"]);
    assert_eq!(result.minimum_age, Some(18));
    assert_eq!(result.msrp, None);
    assert!(!result.sponsor_verified);
    assert!(!result.rules_verified);
    assert!(!result.prefill_allowed);
    assert!(assess(&result, &base_profile(), now_2030()).blocked);

    // Bare date does not invent deadline timezone
    let bare = extract_candidate(
        "https://example.com/draw",
        "<h1>A draw</h1><p>Ends December 20, 2030.</p>",
    )
    .unwrap();
    assert_eq!(bare.deadline, None);
    assert!(bare.countries.is_empty());
    assert_eq!(bare.minimum_age, None);

    // Line breaks preserve labels
    let br = extract_candidate(
        "https://example.com/draw",
        "<p>Sponsor: Example Studio<br>Prize: Laptop<br>Official Rules</p>",
    )
    .unwrap();
    assert_eq!(br.sponsor, "Example Studio");
    assert_eq!(br.prize_description, "Laptop");
    assert_eq!(br.rules_url.as_deref(), Some("https://example.com/draw"));
}

#[test]
fn review_priority_ranking_freshness_and_holds() {
    let laptop = lead();
    let mut gift = lead();
    gift.prize_description = "A $200 gift card".to_string();
    let profile = Profile::default();

    let hw = rank(&laptop, &profile, now_2030_noon(), "discovered", None);
    let card = rank(&gift, &profile, now_2030_noon(), "discovered", None);
    assert_eq!(hw.category, "computers");
    assert_eq!(card.category, "gift-cards");
    assert!(hw.score <= 100.0 && hw.score > card.score && card.score > 0.0);

    // Same-hour stability and 10-day half-life
    let mut item = lead();
    item.useful_value = Some(1500.0);
    item.effort_minutes = 3.0;
    let first = rank(&item, &profile, now_2030_noon(), "discovered", None);
    assert_eq!(
        rank(
            &item,
            &profile,
            now_2030_noon() + Duration::minutes(50),
            "discovered",
            None
        ),
        first
    );
    let ten_days = rank(
        &item,
        &profile,
        now_2030_noon() + Duration::days(10),
        "discovered",
        None,
    );
    assert_eq!(
        ten_days.score,
        ((first.score / 2.0) * 100.0).round_ties_even() / 100.0
    );

    // Holds for Pinterest, winners archive, stale seasonal title, history states, zero-weight category
    let mut pin = lead();
    pin.url = "https://www.pinterest.com/pin/123".to_string();
    assert_eq!(
        rank(&pin, &profile, now_2030_noon(), "discovered", None).score,
        0.0
    );

    let mut archive = lead();
    archive.url = "https://example.org/sweepstakes/winners?promo=1".to_string();
    assert_eq!(
        rank(&archive, &profile, now_2030_noon(), "discovered", None).score,
        0.0
    );

    let mut current = lead();
    current.url = "https://example.org/winners-circle-giveaway".to_string();
    assert!(rank(&current, &profile, now_2030_noon(), "discovered", None).score > 0.0);

    let mut stale = lead();
    stale.title = "Enter our Spring 2028 giveaway".to_string();
    assert_eq!(
        rank(&stale, &profile, now_2030_noon(), "discovered", None).score,
        0.0
    );

    for state in ["rejected", "expired", "received", "won", "claim-pending"] {
        let r = rank(&lead(), &profile, now_2030_noon(), state, None);
        assert_eq!(r.score, 0.0);
        assert!(r.held_reason.is_some());
    }

    let mut zero_cat = Profile::default();
    zero_cat.categories.insert("computers".to_string(), 0.0);
    assert_eq!(
        rank(&lead(), &zero_cat, now_2030_noon(), "discovered", None).score,
        0.0
    );
}

#[test]
fn explicit_daily_terms_dst_midnight_and_entry_limits() {
    let url = "https://example.org/winter";
    let extracted = extract_candidate(
        url,
        r#"
        <h1>Example winter drawing</h1><p>Official Rules</p>
        <p>Prize: A winter cruise for two. ARV: $4,000.</p>
        <p>Ends January 15, 2030 at 11:59 PM Eastern Time.</p>
        <p>Limit one (1) entry per person per calendar day (ET).</p>
    "#,
    )
    .unwrap();
    assert_eq!(extracted.entry_limit, Some(1));
    assert_eq!(extracted.entry_frequency, EntryFrequency::CalendarDay);
    assert_eq!(
        extracted.entry_timezone.as_deref(),
        Some("America/New_York")
    );
    assert_eq!(extracted.limit_scope, LimitScope::Person);
    assert_eq!(
        extracted.deadline,
        Some(Utc.with_ymd_and_hms(2030, 1, 16, 4, 59, 0).unwrap())
    );
    assert_eq!(extracted.category, "travel");
    assert_eq!(extracted.msrp, Some(4000.0));
    assert_eq!(extracted.useful_value, None);

    // DST 23-hour day in America/New_York: March 10, 2030
    let stamp = Utc.with_ymd_and_hms(2030, 3, 10, 5, 0, 0).unwrap();
    let mut c =
        extract_candidate(url, "Limit one entry per household per day (ET).").unwrap();
    assert_eq!(
        next_review_at(&c, Some(stamp)),
        Some(Utc.with_ymd_and_hms(2030, 3, 11, 4, 0, 0).unwrap())
    );
    assert_eq!(next_review_at(&c, None), None);
    c.entry_timezone = None;
    assert_eq!(next_review_at(&c, Some(stamp)), None);
    c.entry_frequency = EntryFrequency::Rolling24h;
    assert_eq!(
        next_review_at(&c, Some(stamp)),
        Some(Utc.with_ymd_and_hms(2030, 3, 11, 5, 0, 0).unwrap())
    );
    c.entry_frequency = EntryFrequency::Weekly;
    assert_eq!(
        next_review_at(&c, Some(stamp)),
        Some(Utc.with_ymd_and_hms(2030, 3, 17, 5, 0, 0).unwrap())
    );
    c.entry_frequency = EntryFrequency::Single;
    assert_eq!(next_review_at(&c, Some(stamp)), None);

    // Entry limit table
    let cases = [
        ("Enter daily for great prizes.", EntryFrequency::Single, None, LimitScope::Person),
        ("One entry per household per week.", EntryFrequency::Weekly, Some(1), LimitScope::Household),
        ("Limit: 1 entry per entrant every 24 hours.", EntryFrequency::Rolling24h, Some(1), LimitScope::Person),
        ("Limit one entry per person per day.", EntryFrequency::CalendarDay, Some(1), LimitScope::Person),
        ("Limit one entry per household for the entire promotion.", EntryFrequency::Single, Some(1), LimitScope::Household),
        ("Limit one entry per person per day. One entry per person per week.", EntryFrequency::Single, None, LimitScope::Person),
        ("Limit one entry per person per month.", EntryFrequency::Single, None, LimitScope::Person),
        ("One entry per person per calendar week.", EntryFrequency::Weekly, Some(1), LimitScope::Person),
    ];
    for (text, freq, lim, scope) in cases {
        let got = entry_limit(text);
        assert_eq!((got.entry_frequency, got.entry_limit, got.limit_scope), (freq, lim, scope), "text: {text}");
        assert_eq!(got.entry_timezone, None);
    }
}

#[test]
fn rule_signals_state_lists_and_negations() {
    let url = "https://example.org/winter";
    let rules = r#"
    Sweepstakes begins January 2, 2030 at 12:00 am ET and ends January 31, 2030 at 8:00 pm ET.
    No purchase is necessary. To enter online, visit the sponsor's website.
    Signing up for the newsletter is optional. Automated entries are prohibited.
    Entries submitted by third parties will be disqualified.
    "#;
    let c = extract_candidate(url, rules).unwrap();
    let res = assess(&c, &Profile::default(), now_2030_17());
    assert_eq!(
        res.rule_signals.start.as_deref(),
        Some("2030-01-02T05:00:00+00:00")
    );
    assert_eq!(res.rule_signals.purchase, "no purchase required");
    assert_eq!(res.rule_signals.route, "online mentioned");
    assert_eq!(res.rule_signals.marketing, "optional");
    assert_eq!(res.rule_signals.automation, "prohibited");
    assert_eq!(res.rule_signals.third_party, "prohibited");
    assert_eq!(res.eligibility, "ineligible");
    assert!(res.review_hold.is_some());

    // Indirect negations
    let neg = extract_candidate(
        url,
        "Automated entries are not prohibited. No entry fee is required. Entrants are not required to sign up for the newsletter.",
    )
    .unwrap();
    let neg_res = assess(&neg, &Profile::default(), now_2030_17());
    assert_eq!(neg_res.review_hold, None);
    assert!(neg.required_actions.is_empty());
    assert_eq!(neg_res.rule_signals.automation, "unknown");
    assert_ne!(neg_res.rule_signals.marketing, "required");

    // US state lists & exclusions
    let us_ex = extract_candidate(
        url,
        "Open only to legal residents of the 50 United States and DC, who are at least 21 years of age. Void in New York, Florida and RI.",
    )
    .unwrap();
    assert_eq!(us_ex.countries, vec!["US"]);
    assert_eq!(us_ex.minimum_age, Some(21));
    assert_eq!(us_ex.excluded_regions, vec!["NY", "FL", "RI"]);
    for region in ["NY", "new york", "Florida", "RI"] {
        let p = Profile {
            country: Some("US".to_string()),
            region: Some(region.to_string()),
            age: Some(24),
            verified: true,
            ..Profile::default()
        }
        .validated()
        .unwrap();
        assert_eq!(assess(&us_ex, &p, now_2030_17()).eligibility, "ineligible");
    }

    // Multiple closing dates -> None
    assert_eq!(
        closing_date("Ends January 12, 2030 at 5 pm ET. Ends January 18, 2030 at 7 pm ET.").instant,
        None
    );
}

#[test]
fn polling_normalisation_bounds_and_provenance() {
    let mut skipped = BTreeMap::new();
    skipped.insert("closed".to_string(), 3);
    assert!(normalise_feed_counts(2, Some(5), &skipped).is_ok());
    assert!(normalise_feed_counts(2, Some(6), &skipped).is_err());
    assert!(normalise_error_type("TimeoutError").is_ok());
    assert!(normalise_error_type("bad error!").is_err());

    let digest = "a".repeat(64);
    assert!(normalise_search_result(5, 2, 0, 0, 0, &skipped, "searxng", "v1", &digest).is_ok());
    assert!(normalise_search_result(5, 2, 0, 0, 0, &skipped, "unknown", "v1", &digest).is_err());
}
