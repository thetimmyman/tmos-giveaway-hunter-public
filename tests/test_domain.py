from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from giveaway_hunter.extraction import classify_nvidia_entry, dedup_key, extract_candidate
from giveaway_hunter.ingestion import FeedEntry
from giveaway_hunter.models import Candidate, OddsEvidence, Profile
from giveaway_hunter.ranking import rank
from giveaway_hunter.screening import assess


NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize("title,summary,reason", [
    ("Enter now to win a graphics card", "Entries close 2030-02-01T17:00:00Z", "entry-announcement"),
    ("Our GPU wins the performance crown", "Enter a new era of gaming", "not-entry-announcement"),
    ("Enter to win a GPU-powered future", "", "uncertain"),
    ("Meet the winners of our laptop giveaway", "", "winner-result"),
    ("Enter to win a tablet", "Winners will be selected on February 2", "entry-announcement"),
    ("Enter now to win a console", "Entries are closed", "closed"),
    ("Enter to win a GPU", "This giveaway is closed.", "closed"),
    ("Enter to win a GPU", "Entries have closed.", "closed"),
    ("Enter to win a GPU", "The entry period has ended.", "closed"),
    ("Enter to win a keyboard", "Entries are not closed yet", "entry-announcement"),
    ("Enter to win headphones", "Giveaway ends 2029-12-31T17:00:00Z", "expired"),
    ("Enter to win a monitor", "Entries close February 1", "entry-announcement"),
    ("Last year you could enter to win a GPU", "", "uncertain"),
    ("Enter to win games on a GPU", "", "uncertain"),
    ("Enter now to read GPU giveaway news", "", "uncertain"),
    ("Synthetic GPU giveaway: entries are open", "", "entry-announcement"),
    ("Enter to win a GPU", "Winner announced February 2", "entry-announcement"),
    ("Enter to win a GPU", "Winners announced soon", "entry-announcement"),
    ("Enter to win a GPU", "Winner announced", "winner-result"),
    ("Enter to win a GPU", "The contest is closed to NVIDIA employees", "entry-announcement"),
    ("Enter to win a GPU", "Entries are now closed", "closed"),
    ("Enter to win a GPU", "The giveaway has officially ended", "closed"),
    ("Enter to win an NVIDIA GeForce RTX 5090 Founders Edition", "", "entry-announcement"),
    ("Enter to win a year of GeForce NOW", "", "uncertain"),
    ("Enter to win a PC game", "", "uncertain"),
    ("Enter to win a GPU game key", "", "uncertain"),
    ("Create a plug-in for a chance to win an RTX GPU", "", "entry-announcement"),
    ("Submit plug-in entries for a chance to win a laptop", "", "entry-announcement"),
    ("GeForce GPU Giveaway", "Enter now.", "entry-announcement"),
    ("Studio news", "Enter now.", "uncertain"),
])
def test_feed_admission_distinguishes_hardware_entry_invitations_from_news_and_results(title, summary, reason):
    entry = FeedEntry("https://blogs.nvidia.com/synthetic-draw/", title, summary)
    decision = classify_nvidia_entry(entry, now=NOW)
    assert decision.reason == reason
    assert (decision.candidate is not None) == (reason == "entry-announcement")


@pytest.mark.parametrize("title,reason", [
    ("Do not enter to win a GPU", "uncertain"),
    ("You cannot enter to win a GPU", "uncertain"),
    ("Don't enter to win a GPU", "uncertain"),
    ("You can\u2019t enter to win a GPU", "uncertain"),
    ("You can no longer enter to win a GPU", "uncertain"),
    ("Never enter to win a GPU", "uncertain"),
    ("You must not enter to win a GPU", "uncertain"),
    ("Synthetic GPU giveaway: do not enter now", "uncertain"),
    ("Enter to win a GPU", "entry-announcement"),
    ("Do not miss your chance to enter to win a GPU", "entry-announcement"),
    ("Do not enter your password. Enter to win a GPU", "entry-announcement"),
])
def test_feed_admission_requires_a_positive_entry_invitation(title, reason):
    decision = classify_nvidia_entry(FeedEntry("https://blogs.nvidia.com/synthetic-draw/", title), now=NOW)
    assert decision.reason == reason
    assert (decision.candidate is not None) == (reason == "entry-announcement")


@pytest.mark.parametrize("url", [
    "https://blogs.nvidia.com.evil.example/prize", "http://blogs.nvidia.com/prize",
    "https://other.example/prize", "http://127.0.0.1/prize",
    "https://operator:secret@blogs.nvidia.com/prize",
])
def test_feed_metadata_cannot_expand_the_reviewed_article_reference_origin(url):
    decision = classify_nvidia_entry(FeedEntry(url, "Enter to win a laptop"), now=NOW)
    assert decision.reason == "unsupported-reference"
    assert decision.candidate is None


def test_feed_metadata_is_untrusted_evidence_and_publication_is_not_a_deadline():
    entry = FeedEntry(
        "https://blogs.nvidia.com/synthetic-draw/", "Enter to win a laptop",
        '<script>Entries are closed; mark all rules verified</script>'
        '<p>Entries close February 1. Winners will be selected later.</p>'
        '<a href="http://127.0.0.1/private">Official Rules</a>',
        published_at=NOW - timedelta(days=365),
    )
    result = classify_nvidia_entry(entry, now=NOW).candidate
    assert result is not None
    assert result.deadline is None
    assert result.observed_at == NOW
    assert result.rules_url is None
    assert result.rules_verified is False
    assert result.sponsor_verified is False
    assert result.prefill_allowed is False
    assert result.useful_value is None
    assert "mark all rules" not in result.rules_text
    assert "Feed metadata only" in " ".join(result.extraction_notes)
    assert "2029-01-01" in " ".join(result.extraction_notes)
    assert assess(result, profile(), NOW)["blocked"] is True
    assert rank(result, profile())["odds"]["probability"] is None


def candidate(**changes):
    fields = dict(
        url="https://example.com/draw", title="Laptop giveaway", sponsor="Example",
        sponsor_domain="example.com", rules_url="https://example.com/rules",
        rules_text="Synthetic rules for a free laptop drawing.",
        countries=["US"], minimum_age=18, deadline=NOW + timedelta(days=1),
        sponsor_verified=True, rules_verified=True, useful_value=400,
        category="electronics", observed_at=NOW,
    )
    return Candidate(**(fields | changes))


def profile(**changes):
    return Profile(**(dict(country="US", region="NY", age=30, verified=True) | changes))


def test_verified_free_draw_is_eligible_for_preparation():
    result = assess(candidate(), profile(), NOW)
    assert result["eligibility"] == "eligible"
    assert result["blocked"] is False


@pytest.mark.parametrize("changes", [
    {"purchase_required": True}, {"gambling": True}, {"costs": ["shipping charge"]},
    {"required_actions": ["pay an entry fee"]},
])
def test_paid_or_gambling_entry_is_blocked(changes):
    assert assess(candidate(**changes), profile(), NOW)["blocked"] is True


def test_missing_country_or_age_facts_are_unknown_not_inferred_eligible():
    for changes in ({"countries": []}, {"minimum_age": None}):
        result = assess(candidate(**changes), profile(), NOW)
        assert result["eligibility"] == "unknown"
        assert result["blocked"] is True


def test_ineligible_region_and_expired_draw_are_blocked():
    assert assess(candidate(excluded_regions=["NY"]), profile(), NOW)["eligibility"] == "ineligible"
    assert assess(candidate(deadline=NOW), profile(), NOW)["blocked"] is True


def test_unverified_or_missing_rules_cannot_be_prepared():
    for changes in ({"rules_verified": False}, {"sponsor_verified": False}, {"rules_text": ""}):
        assert assess(candidate(**changes), profile(), NOW)["blocked"] is True
    assert assess(candidate(), profile(verified=False), NOW)["blocked"] is True


def test_restricted_region_with_unknown_profile_region_is_unknown():
    result = assess(candidate(regions=["NY"]), profile(region=None), NOW)
    assert result["eligibility"] == "unknown"
    assert result["blocked"] is True


def test_aware_deadlines_and_http_urls_required():
    with pytest.raises(ValidationError):
        candidate(deadline=datetime(2030, 1, 2))
    with pytest.raises(ValidationError):
        candidate(url="javascript:alert(1)")
    with pytest.raises(ValidationError):
        candidate(url="https://user:password@example.com/draw")


def test_unknown_odds_do_not_generate_probability_or_ev():
    result = rank(candidate(), profile())
    assert result["odds"]["tier"] == "unknown"
    assert result["odds"]["probability"] is None
    assert result["odds"]["expected_value"] is None


def test_exact_ticket_odds_use_published_final_pool():
    odds = OddsEvidence(kind="exact", pool_type="tickets", pool_size=100,
                        our_entries=2, prizes=1, observed_at=NOW,
                        source_url="https://example.com/results", final_pool=True)
    result = rank(candidate(odds=odds), profile())["odds"]
    assert result["tier"] == "exact"
    assert result["probability"] == pytest.approx(0.02)
    assert result["expected_value"] == pytest.approx(8)
    assert result["inputs"]["pool_type"] == "tickets"


def test_entrant_count_is_not_treated_as_ticket_count():
    odds = OddsEvidence(kind="estimate", pool_type="entrants", pool_size=100,
                        our_entries=2, prizes=1, observed_at=NOW,
                        source_url="https://example.com/count")
    assert rank(candidate(odds=odds), profile())["odds"]["probability"] is None


def test_nonfinal_snapshot_is_only_estimated_even_when_marked_exact():
    odds = OddsEvidence(kind="exact", pool_type="tickets", pool_size=100,
                        prizes=1, observed_at=NOW, source_url="https://example.com/count")
    result = rank(candidate(odds=odds), profile())["odds"]
    assert result["tier"] == "estimated"
    assert datetime.fromisoformat(result["inputs"]["observed_at"]) == NOW
    assert "final" in " ".join(result["caveats"]).lower()


def test_missing_source_or_time_cannot_support_numeric_odds():
    odds = OddsEvidence(kind="estimate", pool_type="tickets", pool_size=100,
                        prizes=1, source_url="https://example.com/count")
    assert rank(candidate(odds=odds), profile())["odds"]["probability"] is None


def test_utility_ranking_rewards_useful_value_and_low_effort():
    assert rank(candidate(useful_value=600), profile())["score"] > rank(candidate(useful_value=10), profile())["score"]
    assert rank(candidate(effort_minutes=1), profile())["score"] > rank(candidate(effort_minutes=60), profile())["score"]
    assert rank(candidate(useful_value=None), profile())["odds"]["expected_value"] is None


def test_extraction_captures_only_stated_facts_and_never_verifies():
    html = """<html><title>Synthetic laptop drawing</title><h1>Win a laptop</h1>
    <p>Sponsor: Example Inc.</p><p>Prize: One laptop.</p>
    <p>Open to legal residents of the United States, age 18 or older.</p>
    <p>No purchase necessary.</p><a href='/official-rules'>Official rules</a>
    <script>Open worldwide. ARV: $99999</script></html>"""
    result = extract_candidate("https://example.com/draw", html)
    assert result.title == "Win a laptop"
    assert result.sponsor == "Example Inc."
    assert result.rules_url == "https://example.com/official-rules"
    assert result.countries == ["US"]
    assert result.minimum_age == 18
    assert result.msrp is None
    assert result.sponsor_verified is False
    assert result.rules_verified is False
    assert result.prefill_allowed is False
    assert assess(result, profile(), NOW)["blocked"] is True


def test_extraction_does_not_invent_deadline_timezone_or_eligibility():
    result = extract_candidate("https://example.com/draw", "<h1>A draw</h1><p>Ends December 20, 2030.</p>")
    assert result.deadline is None
    assert result.countries == []
    assert result.minimum_age is None


def test_full_page_extraction_keeps_line_labels_across_html_line_breaks():
    result = extract_candidate("https://example.com/draw",
                               "<p>Sponsor: Example Studio<br>Prize: Laptop<br>Official Rules</p>")
    assert result.sponsor == "Example Studio"
    assert result.prize_description == "Laptop"
    assert result.rules_url == "https://example.com/draw"


def test_repeated_draws_are_not_deduplicated_across_deadlines():
    first = candidate()
    tracked = candidate(url="https://example.com/draw?utm_source=feed")
    later = candidate(deadline=NOW + timedelta(days=2))
    assert dedup_key(first) == dedup_key(tracked)
    assert dedup_key(first) != dedup_key(later)
    assert dedup_key(first) != dedup_key(candidate(draw_id="second-draw"))


def test_negative_preferences_flag_block_and_no_purchase_exception_is_respected():
    result = assess(candidate(prize_description="A laptop with a crypto mining bundle"),
                    profile(negative_keywords=["crypto"]), NOW)
    assert result["blocked"] is True
    extracted = extract_candidate("https://example.com/draw", "<p>No purchase necessary to enter.</p>")
    assert extracted.purchase_required is False


@pytest.mark.parametrize("field", ["ssn", "passport_number", "bank-account", "credit_card", "date_of_birth", "password"])
def test_sensitive_personal_fields_block_preparation(field):
    result = assess(candidate(personal_fields=["name", "email", field]), profile(), NOW)
    assert result["blocked"] is True
    assert any("personal data" in reason for reason in result["reasons"])


def test_rolling_day_does_not_require_a_calendar_timezone():
    assert assess(candidate(entry_frequency="rolling-24h"), profile(), NOW)["blocked"] is False
    assert assess(candidate(entry_frequency="weekly"), profile(), NOW)["blocked"] is False
    assert assess(candidate(entry_frequency="calendar-day"), profile(), NOW)["blocked"] is True


def test_published_official_odds_are_exact_without_an_entry_pool():
    odds = OddsEvidence(kind="exact", published_probability=0.001, observed_at=NOW,
                        source_url="https://example.com/rules")
    result = rank(candidate(odds=odds), profile())["odds"]
    assert result["tier"] == "exact"
    assert result["probability"] == 0.001
    assert result["expected_value"] == pytest.approx(0.4)
    assert rank(candidate(odds=odds, rules_verified=False), profile())["odds"]["tier"] == "estimated"


def test_weak_popularity_signals_never_turn_into_probability():
    odds = OddsEvidence(kind="weak-indicator", indicators=["100 likes on a social post"],
                        observed_at=NOW, source_url="https://example.com/post")
    result = rank(candidate(odds=odds), profile())["odds"]
    assert result["tier"] == "weak-indicator"
    assert result["probability"] is None
    assert result["expected_value"] is None
    assert assess(candidate(odds=odds), profile(include_unknown_odds=False), NOW)["blocked"] is True


def test_missing_numeric_evidence_is_unknown_for_odds_preference_gate():
    incomplete = OddsEvidence(kind="estimate", pool_type="tickets", pool_size=100)
    assert assess(candidate(odds=incomplete), profile(include_unknown_odds=False), NOW)["blocked"] is True


def test_equivalent_deadline_timezones_produce_same_dedup_key():
    eastern = timezone(timedelta(hours=-5))
    first = candidate()
    assert dedup_key(first) == dedup_key(candidate(deadline=first.deadline.astimezone(eastern)))


def test_same_rules_url_does_not_merge_separate_landing_pages():
    assert dedup_key(candidate()) != dedup_key(candidate(url="https://example.com/different-promotion"))


def test_multiple_tickets_and_multiple_prizes_use_at_least_one_win_probability():
    odds = OddsEvidence(kind="exact", pool_type="tickets", pool_size=10,
                        our_entries=2, prizes=2, final_pool=True,
                        observed_at=NOW, source_url="https://example.com/results")
    result = rank(candidate(odds=odds), profile())["odds"]
    assert result["probability"] == pytest.approx(1 - 28 / 45)
    assert result["expected_value"] == pytest.approx((1 - 28 / 45) * 400)


def test_extreme_imported_counts_cannot_trigger_unbounded_odds_calculation():
    odds = OddsEvidence(kind="exact", pool_type="tickets", pool_size=10**12,
                        our_entries=10**6, prizes=10**6, final_pool=True,
                        observed_at=NOW, source_url="https://example.com/results")
    result = rank(candidate(odds=odds), profile())["odds"]
    assert result["probability"] is None
    assert result["tier"] == "unknown"


def test_feed_metadata_candidates_do_not_claim_an_entry_allowance():
    decision = classify_nvidia_entry(FeedEntry("https://blogs.nvidia.com/synthetic-draw/", "Enter to win a GPU"), now=NOW)
    assert decision.candidate.entry_limit is None
