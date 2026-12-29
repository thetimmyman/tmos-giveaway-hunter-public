"""Untrusted public search results, through the approved discovery interface."""
import json
from datetime import datetime, timezone

import pytest

from giveaway_hunter.ody_search import approval_descriptor, discovery_results


NOW = datetime(2030, 1, 1, 17, tzinfo=timezone.utc)


@pytest.fixture
def search(monkeypatch):
    url = "https://search.example/api/search/query"
    monkeypatch.setenv("GH_ODY_SEARCH_URL", url)
    monkeypatch.setenv("GH_ODY_SEARCH_PROVIDER", "searxng")
    monkeypatch.setenv("GH_ODY_SEARCH_TOKEN", "ody_synthetic-example")
    source = {"url": url, "approved": True, **approval_descriptor(url, "searxng")}

    def batch(title, snippet, link="https://issuer.example/promotion"):
        def transport(*args, **kwargs):
            row = {"title": title, "snippet": snippet, "url": link}
            body = {"results": [row], "provider": "searxng", "time": 0.1}
            return 200, {"content-type": "application/json"}, json.dumps(body).encode()

        return discovery_results(source, now=NOW, transport=transport)

    return batch


def test_named_draw_invitation_surfaces_the_prize_as_a_lead(search):
    result = search("Example Summit Sweepstakes",
                    "Enter the Example Summit Sweepstakes for a chance to win a gaming laptop! Hosted here.")
    [lead] = result["candidates"]
    assert lead.prize_description == "a gaming laptop"
    assert lead.category == "computers"
    assert lead.entry_limit is None and not lead.rules_verified
    assert not lead.sponsor_verified and not lead.prefill_allowed and not lead.rules_text
    assert result["skipped"] == {"duplicate-reference": 2}


def test_no_payment_disclaimer_keeps_a_real_invitation_but_not_paid_draws(search):
    assert search("Laptop giveaway", "Enter to win a laptop! No payment or purchase required.")["candidates"]
    assert not search("Laptop giveaway", "Enter to win a laptop. Payment is necessary.")["candidates"]
    assert not search("Laptop giveaway", "Enter to win a laptop. Pay $5 to enter.")["candidates"]


@pytest.mark.parametrize("prize,category", [
    ("two ski passes to five resorts", "travel"),
    ("a Greek Isles cruise", "travel"),
    ("a weekend getaway for two", "travel"),
    ("a pair of concert tickets", "events"),
    ("a new hybrid pickup truck", "vehicles"),
    ("an electric SUV", "vehicles"),
    ("a year of dog food", "pets"),
    ("a new home", "home"),
    ("a PlayStation 5", "gaming"),
    ("an RTX 5090", "gpus"),
    ("a Wi-Fi 7 router", "networking"),
    ("a 4 TB SSD", "storage"),
    ("a pair of gaming headsets", "audio"),
    ("a wireless gaming mouse", "peripherals"),
    ("a $1,500 gift card", "gift-cards"),
])
def test_entry_language_across_prize_categories(search, prize, category):
    result = search("Winter giveaway", f"Enter for your chance to win {prize}.")
    [lead] = result["candidates"]
    assert lead.category == category and lead.prize_description == prize
    assert lead.useful_value is None and lead.msrp is None and lead.odds is None


@pytest.mark.parametrize("title,snippet,host", [
    ("900+ Giveaways to Enter ideas", "Enter to win a ski trip!", "www.pinterest.com"),
    ("Enter to win a $500 gift card", "", "ru.pinterest.com"),
    ("100+ Food Deals Near Me", "Enter to win a $25 gift card", "directory.example"),
    ("Free sweepstakes & instant win games – updated daily", "Enter to win cash!", "directory.example"),
    ("How to run a giveaway", "Enter to win a laptop! Try this template.", "platform.example"),
    ("Never enter to win a cruise", "", "issuer.example"),
    ("You can no longer enter to win a trip", "", "issuer.example"),
    ("You may not enter the Spring Sweepstakes for a chance to win a laptop", "", "issuer.example"),
    ("Enter to win a PC game key", "", "issuer.example"),
    ("Enter to win a new car", "Pay an entry fee to participate.", "issuer.example"),
    ("Enter to win a truck", "A purchase is necessary to enter.", "issuer.example"),
    ("Giveaway", "Enter to win a prize on your computer", "issuer.example"),
    ("Holiday Giveaway official rules", "No purchase necessary to enter or win. "
     "Sponsor's computer is the official timekeeper.", "issuer.example"),
])
def test_skips_non_draws_and_blocked_invitations(search, title, snippet, host):
    assert search(title, snippet, f"https://{host}/draw")["candidates"] == []


@pytest.mark.parametrize("wording", [
    "This contest ends on December 31, 2029.",
    "Entries close 2029-12-31.",
    "Entry deadline: 12/31/2029.",
    "Ends at 11:59 p.m. ET on December 31, 2029.",
    "Entries must be received by Jan 1, 2030 at 11:59 am EST.",
])
def test_missed_deadlines_do_not_become_fresh_leads(search, wording):
    result = search("Enter to win a cruise", wording)
    assert result["candidates"] == [] and result["skipped"] == {"expired": 3}


@pytest.mark.parametrize("wording", [
    "Closes on January 2, 2030 at 11:59 p.m. Eastern Time.",
    "Entries close at 11:59 PM ET on Jan. 2, 2030.",
    "Entry deadline: 01/02/2030 11:59 PM ET.",
])
def test_named_zone_is_converted_to_an_instant(search, wording):
    [lead] = search("Enter to win a cruise", wording)["candidates"]
    assert lead.deadline == datetime(2030, 1, 3, 4, 59, tzinfo=timezone.utc)
    assert not lead.rules_verified


@pytest.mark.parametrize("wording", [
    "Posted January 1, 2025. Closes January 4.",
    "Contest closes on January 3, 2030.", "Drawing on July 1, 2020.",
    "Entry deadline is January 3, 2030 at 11:59 pm.",
    "Ends January 3, 2030 at 11:59 pm EDT.",  # standard time in January
    "Offer ends February 30, 2029.",
    "Entries close March 10, 2030 at 2:30 am ET.",  # nonexistent local hour
    "Entries close November 3, 2030 at 1:30 am ET.",  # repeated local hour
    "Entry deadline: January 5, 2030 at 5 pm ET. Ends January 7, 2030 at 7 pm ET.",
])
def test_missing_ambiguous_or_conflicting_clocks_remain_unknown(search, wording):
    [lead] = search("Enter to win a cruise", wording)["candidates"]
    assert lead.deadline is None


def test_distinct_title_echoed_as_a_call_to_enter_with_no_draw_noun(search):
    [lead] = search("Win a Console and more!",
                    "Jan 1 · Enter the 🎁 Win a Console🎁 and more! for a chance to win a console.")["candidates"]
    assert lead.category == "gaming"
    assert not search("Win a Console and more!",
                      "Enter the office for a chance to win a medal.")["candidates"]
    assert not search("Win a Console and more!",
                      "Do not enter the Win a Console and more! for a chance to win a console.")["candidates"]
