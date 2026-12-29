from datetime import UTC, datetime

import pytest

from giveaway_hunter.extraction import extract_candidate
from giveaway_hunter.models import Profile
from giveaway_hunter.screening import assess


URL = "https://example.org/winter"
NOW = datetime(2030, 1, 1, 17, tzinfo=UTC)


def test_explicit_daily_terms_and_closing_clock_do_not_verify_a_draw():
    lead = extract_candidate(URL, """
        <h1>Example winter drawing</h1><p>Official Rules</p>
        <p>Prize: A winter cruise for two. ARV: $4,000.</p>
        <p>Ends January 15, 2030 at 11:59 PM Eastern Time.</p>
        <p>Limit one (1) entry per person per calendar day (ET).</p>
    """)
    assert lead.entry_limit == 1 and lead.entry_frequency == "calendar-day"
    assert lead.entry_timezone == "America/New_York" and lead.limit_scope == "person"
    assert lead.deadline == datetime(2030, 1, 16, 4, 59, tzinfo=UTC)
    assert lead.category == "travel" and lead.msrp == 4000 and lead.useful_value is None
    assert not lead.rules_verified and not lead.sponsor_verified and not lead.prefill_allowed
    assert assess(lead, Profile(), NOW)["blocked"]


def test_calendar_reset_tracks_wall_midnight_across_dst_and_rolling_limits_use_elapsed_time():
    from giveaway_hunter.timing import next_review_at
    # The New York day of March 10, 2030 is 23 hours long.
    stamp = datetime(2030, 3, 10, 5, tzinfo=UTC)
    c = extract_candidate(URL, "Limit one entry per household per day (ET).")
    assert next_review_at(c, stamp) == datetime(2030, 3, 11, 4, tzinfo=UTC)
    assert next_review_at(c, None) is None
    c.entry_timezone = None
    assert next_review_at(c, stamp) is None
    c.entry_frequency = "rolling-24h"
    assert next_review_at(c, stamp) == datetime(2030, 3, 11, 5, tzinfo=UTC)
    c.entry_frequency = "weekly"
    assert next_review_at(c, stamp) == datetime(2030, 3, 17, 5, tzinfo=UTC)
    c.entry_frequency = "single"
    assert next_review_at(c, stamp) is None


@pytest.mark.parametrize("text,frequency,limit,scope", [
    ("Enter daily for great prizes.", "single", None, "person"),
    ("Read the rules for more information.", "single", None, "person"),
    ("One entry per household per week.", "weekly", 1, "household"),
    ("Limit: 1 entry per entrant every 24 hours.", "rolling-24h", 1, "person"),
    ("Limit one entry per person per day.", "calendar-day", 1, "person"),
    ("Limit one entry per household for the entire promotion.", "single", 1, "household"),
    ("Limit one entry per person per day. One entry per person per week.", "single", None, "person"),
    ("Limit one entry per person per month.", "single", None, "person"),
    ("One entry per person per calendar week.", "weekly", 1, "person"),
    ("Bonus entries available for purchases.", "single", None, "person"),
])
def test_only_stated_supported_limits_are_proposed(text, frequency, limit, scope):
    lead = extract_candidate(URL, text)
    assert (lead.entry_frequency, lead.entry_limit, lead.limit_scope) == (frequency, limit, scope)
    assert lead.entry_timezone is None


def test_review_highlights_stated_conditions_and_keeps_ambiguous_ones_unknown():
    rules = """
    Sweepstakes begins January 2, 2030 at 12:00 am ET and ends January 31, 2030 at 8:00 pm ET.
    No purchase is necessary. To enter online, visit the sponsor's website.
    Signing up for the newsletter is optional. Automated entries are prohibited.
    Entries submitted by third parties will be disqualified.
    """
    lead = extract_candidate(URL, rules)
    result = assess(lead, Profile(), NOW)
    hints = result["rule_signals"]
    assert hints["start"] == "2030-01-02T05:00:00+00:00"
    assert hints["purchase"] == "no purchase required"
    assert hints["route"] == "online mentioned"
    assert hints["marketing"] == "optional"
    assert hints["automation"] == hints["third_party"] == "prohibited"
    assert result["eligibility"] == "ineligible" and result["review_hold"]
    assert not lead.prefill_allowed and not lead.rules_verified
    blank = assess(extract_candidate(URL, "Enter today!"), Profile(), NOW)["rule_signals"]
    assert blank["start"] is None
    assert all(blank[key] == "unknown" for key in ("purchase", "marketing", "automation", "third_party", "route"))


def test_restricted_prefill_and_missing_limits_cannot_be_overridden_by_verified_flags():
    c = extract_candidate(URL, """<h1>Studio Prize Drawing</h1>
        <p>Official Rules</p><p>Sponsor: Studio</p>
        <p>Open to US residents aged 21 or older.</p>
        <p>Closes January 12, 2030 at 10 am ET.</p>
        <p>No automated entries. You must opt in to receive marketing emails.</p>""")
    c.sponsor_domain = "example.org"
    c.sponsor_verified = c.rules_verified = c.prefill_allowed = True
    profile = Profile(country="US", region="CA", age=25, verified=True)
    decision = assess(c, profile, NOW)
    assert decision["blocked"] and decision["rule_signals"]["marketing"] == "required"
    assert any("prefill" in message.lower() for message in decision["reasons"])
    assert any("entry limit" in message.lower() for message in decision["reasons"])
    c.entry_limit = 1
    c.prefill_allowed = False
    assert not assess(c, profile, NOW)["blocked"]


@pytest.mark.parametrize("text", [
    "Online entry is available. You must pay an entry fee of $5.",
    "To enter, a purchase is necessary.",
    "You must provide your Social Security number to enter.",
    "Credit card number required to enter.",
])
def test_stated_entry_costs_or_sensitive_requests_hold_a_lead(text):
    c = extract_candidate(URL, text)
    assert assess(c, Profile(), NOW)["review_hold"]


def test_mail_alternative_does_not_prove_free_online_access():
    terms = "No purchase necessary. Mail-in entry: Send a postcard to the sponsor. Must be postmarked by June 1."
    decision = assess(extract_candidate(URL, terms), Profile(), NOW)
    assert decision["rule_signals"]["route"] == "mail mentioned"
    assert decision["rule_signals"]["automation"] == "unknown"


@pytest.mark.parametrize("wording", [
    "NO PURCHASE OR PAYMENT NECESSARY.", "No payment or purchase is required.",
    "A purchase is not necessary.", "No purchase is required to enter or win.",
])
def test_no_payment_clauses_are_scoped_and_can_be_contradicted(wording):
    result = assess(extract_candidate(URL, wording), Profile(), NOW)
    assert result["review_hold"] is None
    assert result["rule_signals"]["purchase"] == "no purchase required"
    paid = assess(extract_candidate(URL, wording + " Payment is required for entry."), Profile(), NOW)
    assert paid["rule_signals"]["purchase"] == "required" and paid["review_hold"]


@pytest.mark.parametrize("wording", [
    "You must pay an entry fee.", "An entry fee is required.", "Pay $10 to enter.",
    "Entrants must pay a processing fee to participate.",
])
def test_paid_entry_language_holds_a_draw_without_an_explicit_amount(wording):
    result = assess(extract_candidate(URL, wording), Profile(), NOW)
    assert result["review_hold"] and result["blocked"]


def test_indirect_negations_are_not_positive_bans_or_action_requirements():
    text = ("Automated entries are not prohibited. No entry fee is required. "
            "Entrants are not required to sign up for the newsletter.")
    lead = extract_candidate(URL, text)
    assessment = assess(lead, Profile(), NOW)
    assert not assessment["review_hold"] and not lead.required_actions
    assert assessment["rule_signals"]["automation"] == "unknown"
    assert assessment["rule_signals"]["marketing"] != "required"


def test_only_entry_dates_and_unambiguous_eligible_countries_are_proposed():
    text = ("Open to residents of the United States. Excluding residents of Canada. "
            "Prize claim deadline: January 11, 2030 at 4 pm ET. "
            "Sale ends January 12, 2030 at 6 pm ET.")
    lead = extract_candidate(URL, text)
    assert lead.countries == ["US"] and lead.deadline is None
    assert extract_candidate(URL, "Excluding residents of New York and New Jersey.").excluded_regions == ["NY", "NJ"]
    assert extract_candidate(URL, "Open to legal residents of the US, 18 years of age or older.").minimum_age == 18
    assert extract_candidate(URL, "Entrants must be 21+. Winners must be 25 years of age.").minimum_age is None


def test_visible_us_exclusions_match_profile_codes_and_full_names():
    lead = extract_candidate(URL, "Open only to legal residents of the 50 United States and DC, "
                             "who are at least 21 years of age. Void in New York, Florida and RI.")
    assert lead.countries == ["US"] and lead.minimum_age == 21
    assert lead.excluded_regions == ["NY", "FL", "RI"]
    for region in ("NY", "new york", "Florida", "RI"):
        profile = Profile(country="US", region=region, age=24, verified=True)
        assert assess(lead, profile, NOW)["eligibility"] == "ineligible"
    assert assess(lead, Profile(country="US", age=24, verified=True), NOW)["eligibility"] == "unknown"
    assert extract_candidate(URL, "Void where prohibited.").excluded_regions == []
    assert extract_candidate(URL, "Void in Puerto Rico and where prohibited.").excluded_regions == []


def test_explicit_residency_list_is_a_restriction_and_does_not_infer_profile():
    lead = extract_candidate(URL, "Open only to legal residents of Pennsylvania and New Jersey. "
                             "You must be 18 years of age or older.")
    assert lead.countries == ["US"] and lead.regions == ["PA", "NJ"]
    assert lead.minimum_age == 18
    assert assess(lead, Profile(country="US", region="NY", age=28, verified=True), NOW)["review_hold"]
    assert assess(lead, Profile(country="US", region="New Jersey", age=28, verified=True), NOW)["review_hold"] is None
    assert extract_candidate(URL, "Open to residents of Canada.").regions == []


@pytest.mark.parametrize("text,excluded", [
    ("Not open to residents of New York and Florida.", ["NY", "FL"]),
    ("Open to US residents. Void in GA.", ["GA"]),
    ("Void in NY, FL, and RI and where prohibited.", ["NY", "FL", "RI"]),
    ("Open to the United States, except residents of New Jersey.", ["NJ"]),
])
def test_negated_residency_never_becomes_an_inclusion(text, excluded):
    lead = extract_candidate(URL, text)
    assert not lead.regions and lead.excluded_regions == excluded
    profile = Profile(age=30, country="US", region=excluded[0], verified=True)
    assert assess(lead, profile, NOW)["eligibility"] == "ineligible"


def test_multiple_official_dates_do_not_create_a_combined_open_period():
    c = extract_candidate(URL, "Ends January 12, 2030 at 5 pm ET. Ends January 18, 2030 at 7 pm ET.")
    assert c.deadline is None
    c = extract_candidate(URL, "Official Rules\nLimit one entry per person per calendar day (Eastern Time).")
    assert c.entry_timezone == "America/New_York"
