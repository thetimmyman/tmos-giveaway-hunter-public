"""An ordered review queue, independent of entry authorization and probability."""
from datetime import UTC, datetime, timedelta

from giveaway_hunter.models import Candidate, Profile
from giveaway_hunter.ranking import rank
from giveaway_hunter.screening import assess


NOW = datetime(2030, 1, 1, 12, tzinfo=UTC)


def lead(**changes):
    return Candidate(**({"url": "https://example.org/draw", "title": "Winter drawing",
                         "prize_description": "A gaming laptop", "entry_limit": None,
                         "observed_at": NOW} | changes))


def test_sparse_existing_leads_gain_distinct_explained_priorities_without_fact_changes():
    laptop = lead()
    original = laptop.model_dump()
    gift = lead(prize_description="A $200 gift card")
    profile = Profile()
    hardware = rank(laptop, profile, now=NOW)
    card = rank(gift, profile, now=NOW)
    assert hardware["category"] == "computers" and card["category"] == "gift-cards"
    assert 100 >= hardware["score"] > card["score"] > 0
    assert hardware["odds"]["probability"] is hardware["odds"]["expected_value"] is None
    assert "computers" in " ".join(hardware["why"])
    assert laptop.model_dump() == original
    travel = Profile(categories={"computers": 0.1, "gift-cards": 0.9})
    assert rank(gift, travel, now=NOW)["score"] > rank(laptop, travel, now=NOW)["score"]


def test_explicit_deadlines_and_verified_sources_beat_undated_aging_listings():
    def priority(**facts):
        return rank(lead(**facts), Profile(), now=NOW)

    closing = NOW + timedelta(days=7)
    checked = priority(rules_url="https://example.org/rules", rules_text="Example", rules_verified=True,
                       deadline=closing)
    soon = priority(deadline=closing)
    later = priority(deadline=closing + timedelta(seconds=1))
    recent = priority()
    old = priority(observed_at=NOW - timedelta(days=50))
    assert checked["score"] > soon["score"] > later["score"] > recent["score"] > old["score"]
    assert checked["evidence"] == "rules-checked"
    assert soon["evidence"] == "listing"
    assert soon["closing_soon"] and not later["closing_soon"] and not recent["closing_soon"]
    assert not priority(deadline=NOW)["closing_soon"]
    assert priority(rules_verified=True)["evidence"] != "rules-checked"
    assert recent["score"] == priority(msrp=900000)["score"]
    assert recent["score"] == priority(observed_at=NOW + timedelta(days=20))["score"]


def test_repeat_reads_during_the_same_hour_of_age_keep_the_same_rationale_and_points():
    item = lead(useful_value=1500, effort_minutes=3)
    first = rank(item, Profile(), now=NOW)
    assert rank(item, Profile(), now=NOW + timedelta(minutes=50)) == first
    assert rank(item, Profile(), now=NOW + timedelta(days=10))["score"] == round(first["score"] / 2, 2)


def test_review_picks_never_promote_history_boards_or_known_exclusions():
    profile = Profile(negative_keywords=["collectible"])
    for changes in ({"url": "https://www.pinterest.com/pin/123"},
                    {"purchase_required": True}, {"costs": ["processing"]},
                    {"gambling": True}, {"title": "Rare collectible"},
                    {"title": "Enter our Spring 2028 giveaway"}, {"deadline": NOW}):
        result = rank(lead(**changes), profile, now=NOW)
        assert result["score"] == 0 and result["held_reason"]
    for state in ("rejected", "expired", "received", "won", "claim-pending"):
        result = rank(lead(), profile, now=NOW, state=state)
        assert result["score"] == 0 and result["held_reason"]
    assert rank(lead(title="Win a 2028 model car", deadline=NOW + timedelta(days=3)),
                profile, now=NOW)["score"] > 0
    assert rank(lead(), Profile(categories={"computers": 0}), now=NOW)["score"] == 0


def test_winners_archive_and_old_undated_leads_do_not_crowd_out_recent_draws():
    archive = lead(url="https://example.org/sweepstakes/winners?promo=1")
    assert rank(archive, Profile(), now=NOW)["score"] == 0
    current = lead(url="https://example.org/winners-circle-giveaway")
    assert rank(current, Profile(), now=NOW)["score"] > 0
    past = lead(observed_at=NOW - timedelta(days=16))
    recent = lead(prize_description="A gift card", observed_at=NOW - timedelta(days=2))
    assert rank(recent, Profile(), now=NOW)["score"] > rank(past, Profile(), now=NOW)["score"]


def test_incomplete_research_is_reviewable_but_known_exclusions_are_held():
    viewer = Profile(country="US", region="NY", age=20, verified=True)
    pending = assess(lead(), viewer, NOW)
    assert pending["blocked"] and pending["review_hold"] is None
    for facts in ({"countries": ["CA"]}, {"minimum_age": 21}, {"excluded_regions": ["NY"]},
                  {"personal_fields": ["SSN"]}, {"required_actions": ["pay an entry fee"]}):
        decision = assess(lead(**facts), viewer, NOW)
        assert decision["blocked"] and decision["review_hold"]
    assert assess(lead(), Profile(include_unknown_odds=False), NOW)["review_hold"]
