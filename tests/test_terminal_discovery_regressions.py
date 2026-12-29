"""Paired regressions for the shared terminal-discovery classifier.

Every case runs through both public readers (the NVIDIA feed reader and the
search discovery reader) with synthetic metadata, beside a paired control that
must keep the opposite outcome.
"""
from datetime import datetime, timezone
import json
import time

import pytest

from giveaway_hunter import extraction
from giveaway_hunter.extraction import classify_nvidia_entry, terminal_discovery_reason
from giveaway_hunter.ingestion import FeedEntry
from giveaway_hunter.ody_search import QUERY_SET_SHA256, discovery_results

NOW = datetime(2030, 1, 15, tzinfo=timezone.utc)
URL = "https://ody.example/api/search/query"
TITLE = "Enter to win a laptop"
ARTICLE = "https://blogs.nvidia.com/synthetic-draw/"
OPEN = "entry-announcement"


def _source():
    return {"id": "synthetic-source", "url": URL, "approved": True, "enabled": True,
            "kind": "ody-search", "provider": "searxng", "query_set_version": "v1",
            "query_set_sha256": QUERY_SET_SHA256}


def _assert_both_readers(monkeypatch, snippet, expected):
    monkeypatch.setenv("GH_ODY_SEARCH_URL", URL)
    monkeypatch.setenv("GH_ODY_SEARCH_PROVIDER", "searxng")
    monkeypatch.setenv("GH_ODY_SEARCH_TOKEN", "ody_" + "S" * 43)
    feed_reason, search_reason = expected if isinstance(expected, tuple) else (expected, expected)

    feed = classify_nvidia_entry(FeedEntry(ARTICLE, TITLE, snippet), now=NOW)
    assert feed.reason == feed_reason

    def transport(*args, **options):
        row = {"title": TITLE, "url": ARTICLE, "snippet": snippet}
        return 200, {"content-type": "application/json"}, json.dumps(
            {"provider": "searxng", "time": 0, "results": [row]}).encode()

    search = discovery_results(_source(), now=NOW, transport=transport)
    if search_reason == OPEN:
        assert [candidate.url for candidate in search["candidates"]] == [ARTICLE]
    else:
        assert search["candidates"] == []
        assert search["skipped"] == {search_reason: 3}


# 6. Review #6210461269: an elapsed-time phrase with a modified unit or a
#    cardinal word closes; a leading word that only looks temporal ("the",
#    "June", "the first", "3rd") before a place, team, distance or compound
#    adjective keeps the restriction; an age group with an attached qualifier
#    stays eligible after a comma; a department noun ending in -ing is an agent.
REVIEW_FOLLOW_UPS = [
    ("Contest closed to entrants, within 3 business days.", "closed"),
    ("Contest closed to entrants, within fifteen minutes.", "closed"),
    ("Contest closed to entrants, within twenty-four hours.", "closed"),
    ("Contest closed to entrants within forty-eight hours.", "closed"),
    ("Contest closed to entrants, within a few short minutes.", "closed"),
    ("Contest closed to entrants within the next five working days.", "closed"),
    ("Contest closed to entrants, within a couple of days.", "closed"),
    ("Contest closed to entrants, within 24 hours.", "closed"),
    ("Contest closed to entrants within 10 miles of our store.", OPEN),
    ("Contest closed to entrants within the first 10 miles of the route.", OPEN),
    ("Contest closed to entrants, within fifteen miles of the venue.", OPEN),
    ("Contest closed to entrants from the Team Canada roster only.", OPEN),
    ("Contest closed to entrants from June Lake only.", OPEN),
    ("Contest closed to entrants from 3rd-party agencies.", OPEN),
    ("Contest closed to entrants from the first round only.", OPEN),
    ("Contest closed to entrants from June 1.", "closed"),
    ("Contest closed to entrants from Monday at noon.", "closed"),
    ("Contest closed to entrants from the first of March.", "closed"),
    ("Contest closed to entrants from the team, thanks for playing!", "closed"),
    ("Contest closed to entrants from the 3rd.", "closed"),
    ("Contest closed to entrants, under 18 from Canada.", OPEN),
    ("Contest closed to entrants, under 18 who live in Canada.", OPEN),
    ("Contest closed to entrants, under 18-year-olds.", OPEN),
    ("Contest closed to entrants: under 18 from Canada.", OPEN),
    ("Contest closed to entrants, over 50 from Canada were notified.", "closed"),
    ("Contest closed to entrants, over 50 who entered received emails.", "closed"),
    ("Contest closed to entrants, 18-year-olds must claim prizes.", "closed"),
    ("Contest closed to entrants, at least 18 applicants received emails.", "closed"),
    ("Contest closed to entrants: Over 100 excluded due to fraud.", "closed"),
    ("Contest closed to entrants: 500+ excluded as duplicates.", "closed"),
    ("Contest closed to entrants: employees selected by marketing in Canada.", OPEN),
    ("Contest closed to entrants: employees selected by accounting in the U.S.", OPEN),
    ("Contest closed to entrants: applicants submitted by filling out the form.", "closed"),
    ("Contest closed to entrants: applicants submitted by mailing in the form.", "closed"),
    # Adversarial-review controls for the follow-up fixes.
    # A main predicate after an attached age group makes the number a count ...
    ("Contest closed to entrants: over 90 from 12 countries took part!", "closed"),
    ("Contest closed to entrants: over 50 who applied are now under review.", "closed"),
    ("Contest closed to entrants: 18+ who entered must claim by Friday.", "closed"),
    ("Contest closed to entrants: 18+ from Canada can claim prizes.", "closed"),
    ("Contest closed to entrants: over 99 who entered get a coupon.", "closed"),
    ("Contest closed to entrants, over 40 who entered will get a discount code.", "closed"),
    ("Contest closed to entrants, over 50 from Canada joined!", "closed"),
    ("Contest closed to entrants, over 21 who entered are finalists.", "closed"),
    # ... unless it restates the restriction or belongs to the relative clause.
    ("Contest closed to entrants, under 18 from Canada are not eligible.", OPEN),
    ("Contest closed to entrants, under 18 who are residents of Quebec.", OPEN),
    ("Contest closed to entrants, 10-year-olds and under.", OPEN),
    # Elapsed-time spans: ranges, decimals, open "next" spans and other units.
    ("Contest closed to entrants, within the next 3 to 5 days.", "closed"),
    ("Contest closed to entrants, within the next fortnight.", "closed"),
    ("Contest closed to entrants, within the next little while.", "closed"),
    ("Contest closed to entrants within the next 24-48 hours.", "closed"),
    ("Contest closed to entrants, within 1-2 business days.", "closed"),
    ("Contest closed to entrants, within 2–3 business days.", "closed"),
    ("Contest closed to entrants, within two to three days.", "closed"),
    ("Contest closed to entrants, within half an hour.", "closed"),
    ("Contest closed to entrants, within 1.5 hours.", "closed"),
    ("Contest closed to entrants, within 24h.", "closed"),
    ("Contest closed to entrants, within 2 wks.", "closed"),
    ("Contest closed to entrants, within a matter of days.", "closed"),
    ("Contest closed to entrants, within the year.", "closed"),
    # A schedule window or travel time is no elapsed time.
    ("Contest closed to entrants within business hours.", OPEN),
    ("Contest closed to entrants within 30 minutes of our store.", OPEN),
    ("Contest closed to entrants within a day's drive of our store.", OPEN),
    ("Contest closed to entrants within 2.5 miles of the store.", OPEN),
    # Temporal "from" onsets and sign-offs close ...
    ("Contest closed to entrants, from Monday while we review submissions.", "closed"),
    ("Contest closed to entrants, from June first.", "closed"),
    ("Contest closed to entrants, from the first day of March.", "closed"),
    ("Contest closed to entrants, from the 15th-20th.", "closed"),
    ("Contest closed to entrants, from 2026-12-15.", "closed"),
    ("Contest closed to entrants from Friday's deadline.", "closed"),
    ("Contest closed to entrants, from your friends at Acme.", "closed"),
    ("Contest closed to entrants, from the Acme team.", "closed"),
    ("Contest closed to entrants, from Acme with love.", "closed"),
    ("Contest closed to entrants, from mid-December.", "closed"),
    ("Contest closed to entrants, from early next week.", "closed"),
    ("Contest closed to entrants, from the weekend.", "closed"),
    # ... while origins that only start like a date stay eligible.
    ("Contest closed to entrants from 1st-party apps.", OPEN),
    ("Contest closed to entrants from May Valley High.", OPEN),
    ("Contest closed to entrants from March Madness brackets.", OPEN),
    # A gerund before "out" or a determiner is a means even when it names a department.
    ("Contest closed to entrants: applicants submitted by printing out the form.", "closed"),
    ("Contest closed to entrants: applicants submitted by editing their profile.", "closed"),
    ("Contest closed to entrants: applicants contacted by networking on LinkedIn.", "closed"),
    ("Contest closed to entrants: applicants submitted by training a model.", "closed"),
]

# 1. An explicit restriction after a comma restricts eligibility; a separate
#    temporal, notice or attendant clause still closes intake for everyone.
COMMA_RESTRICTIONS = [
    ("Contest closed to entrants, from Canada only.", OPEN),
    ("Contest closed to entrants, within Quebec only.", OPEN),
    ("Contest closed to participants, without parental consent.", OPEN),
    ("Contest closed to entrants, within the U.S. only.", OPEN),
    ("Contest closed to entrants, inside the EU.", OPEN),
    ("Contest closed to entrants, from outside the U.S.", OPEN),
    ("Contest closed to entrants, at least 18 years (proof of age required).", OPEN),
    ("Contest closed to entrants, 18 and over.", OPEN),
    # Unpunctuated equivalents.
    ("Contest closed to entrants from Canada only.", OPEN),
    ("Contest closed to entrants within Quebec only.", OPEN),
    ("Contest closed to participants without parental consent.", OPEN),
    # Existing comma restrictions stay eligible.
    ("Contest closed to entrants, residing in Quebec.", OPEN),
    ("Contest closed to entrants, under 18.", OPEN),
    ("Contest closed to entrants, employed by the sponsor.", OPEN),
    # Separate clauses close, with or without the comma.
    ("Contest closed to entrants, with winners announced tomorrow.", "closed"),
    ("Contest closed to new participants, with winners announced tomorrow.", "closed"),
    ("Contest closed to entrants with winners announced tomorrow.", "closed"),
    ("Contest closed to entrants, from now on.", "closed"),
    ("Contest closed to entrants from now on.", "closed"),
    ("Contest closed to entrants from Monday.", "closed"),
    ("Contest closed to entrants, within 24 hours.", "closed"),
    ("Contest closed to participants, without further notice.", "closed"),
    ("Contest closed to participants without further notice.", "closed"),
    ("Contest closed to entrants, at least 18 applicants received emails.", "closed"),
    ("Contest closed to entrants, 50 winners were notified.", "closed"),
    ("Contest closed to new participants, only winners will be notified.", "closed"),
    # Adversarial-review controls: closure adverbials stay closed ...
    ("Contest closed to participants, without any exceptions.", "closed"),
    ("Contest closed to entrants, without any further entries accepted.", "closed"),
    ("Contest closed to entrants, from midnight tonight.", "closed"),
    ("Contest closed to entrants, from next week.", "closed"),
    ("Contest closed to entrants, from the 15th.", "closed"),
    ("Contest closed to entrants, from 1 December.", "closed"),
    ("Contest closed to entrants, from 12/01.", "closed"),
    ("Contest closed to entrants, from 2025 onward.", "closed"),
    ("Contest closed to entrants, from start to finish.", "closed"),
    ("Contest closed to entrants, from the whole team, thanks for playing!", "closed"),
    ("Contest closed to entrants, within seconds of opening.", "closed"),
    ("Contest closed to entrants, within the first hour.", "closed"),
    ("Contest closed to entrants with immediate effect.", "closed"),
    ("Contest closed to entrants, at least 18 years, winners notified.", "closed"),
    ("Contest closed to entrants, over 500 entries received.", "closed"),
    # ... while distance and attribute restrictions stay eligible.
    ("Contest closed to entrants within 10 miles of our store.", OPEN),
    ("Contest closed to entrants, within 50 miles of the store.", OPEN),
    ("Contest closed to entrants within a 50-mile radius of the venue.", OPEN),
    ("Contest closed to entrants, within two provinces.", OPEN),
    ("Contest closed to entrants, without a US mailing address.", OPEN),
    ("Contest closed to entrants with that surname.", OPEN),
]

# 2. A completed submission update closes; a restrictive passive stays eligible.
STATUS_UPDATES = [
    ("Contest closed to entrants: applicants submitted by filling out the form.", "closed"),
    ("Contest closed to entrants: applicants submitted by clicking the link.", "closed"),
    ("Contest closed to entrants: applicants submitted by way of the form.", "closed"),
    ("Contest closed to entrants submitted by filling out the form.", "closed"),
    ("Contest closed to entrants: applicants selected a winner.", "closed"),
    ("Contest closed to entrants: applicants already contacted.", "closed"),
    ("Contest closed to entrants: employees selected by the sponsor only.", OPEN),
    ("Contest closed to entrants: employees selected by Boeing only.", OPEN),
    ("Contest closed to entrants: residents notified of ineligibility only.", OPEN),
    ("Contest closed to entrants: members chosen as judges.", OPEN),
    # A department noun ending in -ing is an agent, not a means gerund.
    ("Contest closed to entrants: employees selected by marketing.", OPEN),
    ("Contest closed to entrants: employees selected by engineering staff.", OPEN),
]

# 3. A past post-clock year keeps its date before an undelimited continuation.
POST_CLOCK_YEARS = [
    ("Winners announced on December 2 at 10 AM, 2025 and entrants were notified.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025, and entrants were notified.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 but entrants were notified.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025, winners were emailed.", "winner-result"),
    # Future years stay schedules.
    ("Winners announced on December 2 at 10 AM, 2031 and entrants were notified.", OPEN),
    ("Winners announced on December 2 at 10 AM, 2031, live on Twitch.", OPEN),
    ("Winners announced on December 2 at 10 a.m. ET, 2031.", OPEN),
    # Valid counted clauses after a clock still leave the schedule standing.
    ("Winners announced on December 2 at 10 a.m. 50 local residents can still enter.", OPEN),
    ("Winners announced on December 2, 10 a.m. 50 winners announced later.", OPEN),
    ("Winners announced on December 2 at 10 a.m. 24 hours remain.", OPEN),
    # Recorded hardware-tail disposition D: feed open, search winner-result.
    ("Winners announced on December 2 at 10 AM 2080 in our giveaway.", (OPEN, "winner-result")),
    ("Winners announced on December 2 at 10 AM 2080 Founders Edition.", (OPEN, "winner-result")),
    # An unpunctuated past year joined to a new clause is the date's year in both readers.
    ("Winners announced on December 2 at 10 AM 2025 and entrants were notified.", "winner-result"),
    ("Winners announced on March 3 at 2 PM 2026 and the prizes have shipped.", "winner-result"),
    ("Winners announced on December 2 at 10 AM 2031 and entrants will be notified.", OPEN),
    ("Winners announced on December 2 at 10 a.m. 50 and more residents can still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 2080 and 3080 GPUs.", (OPEN, "winner-result")),
    ("Winners announced on December 2 at 10 AM 2080 and RTX cards.", (OPEN, "winner-result")),
    ("Winners announced on December 2 at 10 AM, 2031, RTX 4090 giveaway.", OPEN),
    ("Winners announced on December 2 at 10 AM, 2025, RTX 4090 winners notified.", "winner-result"),
]

# 4. Explicit age bounds restrict; a completed minimum-count update closes.
AGE_AND_COUNT = [
    ("Contest closed to entrants: At least 18 years (proof of age required).", OPEN),
    ("Contest closed to entrants: Under 18 prohibited by law.", OPEN),
    ("Contest closed to entrants: Under 18 prohibited.", OPEN),
    ("Contest closed to entrants: 18+ barred from entry.", OPEN),
    ("Contest closed to entrants: At least 18 years old.", OPEN),
    ("Contest closed to entrants: At least 18.", OPEN),
    ("Contest closed to entrants: 18 yrs or older.", OPEN),
    ("Contest closed to entrants: At least 18 applicants received confirmation emails.", "closed"),
    ("Contest closed to entrants: At least 18 (out of 50) applicants received emails.", "closed"),
    ("Contest closed to entrants: Over 50 excluded entries were removed.", "closed"),
    ("Contest closed to entrants: Over 100 excluded due to fraud.", "closed"),
    ("Contest closed to entrants: Over 1,000 restricted by the spam filter.", "closed"),
    ("Contest closed to entrants: 500+ excluded as duplicates.", "closed"),
    ("Contest closed to entrants: At least 18 years - winners announced Monday.", "closed"),
]

# 5. A completed quote and a verb before an unquoted plural possessive.
QUOTES = [
    ("‘Awards’ are pending — Contest closed to entrants’ immediate family only.", OPEN),
    ("‘Awards’ were pending — Contest closed to entrants’ immediate family only.", OPEN),
    ("'Awards' are pending - Contest closed to entrants' immediate family only.", OPEN),
    ("Awards are pending — Contest closed to entrants’ immediate family only.", OPEN),
    # Paired bare closures.
    ("‘Awards’ are pending — Contest closed to entrants’.", "closed"),
    ("Awards are pending — Contest closed to entrants.", "closed"),
    # Existing quoted-possessive acceptance.
    ("Notice: ‘Rules’ (see below): Contest closed to participants’ immediate family only.", OPEN),
    ("Notice: 'Sponsors' update: Contest closed to new participants' without further notice.", "closed"),
    ("Notice: ‘Contest closed to participants’ relatives’ per official rules.", OPEN),
    ("Update: \"'Contest closed to new participants' without further notice.\"", "closed"),
]


# 7. Review #6210644763: travel time to a named place, a department team and a
#    distance span restrict the group; an approximated or multiply modified
#    elapsed time closes; an age-at-time qualifier or a coordinated relative
#    verb stays eligible; a past main verb after an attached group counts;
#    a department noun is never a submission method.
SECOND_REVIEW_FOLLOW_UPS = [
    # Place and team restrictions, with closing controls.
    ("Contest closed to entrants within fifteen minutes of Boston", OPEN),
    ("Contest closed to entrants, within 30 minutes of Lake Placid.", OPEN),
    ("Contest closed to entrants from the marketing team.", OPEN),
    ("Contest closed to entrants, from the sales team.", OPEN),
    ("Contest closed to entrants within the last 10 miles of the route.", OPEN),
    ("Contest closed to entrants within the next two blocks.", OPEN),
    ("Contest closed to entrants within fifteen minutes of our venue", OPEN),
    ("Contest closed. From the Acme team.", "closed"),
    ("Contest closed to entrants from the Acme team.", "closed"),
    ("Contest closed to entrants from your friends at Acme", "closed"),
    ("Contest closed to entrants within 24 hours of the Draw.", "closed"),
    ("Contest closed to entrants within 48 hours of Monday.", "closed"),
    ("Contest closed to entrants within the last 24 hours.", "closed"),
    # Approximated and multiply modified elapsed time.
    ("Contest closed to entrants, within about 24 hours", "closed"),
    ("Contest closed to entrants, within 3 more business days.", "closed"),
    ("Contest closed to entrants, within 2 additional working days.", "closed"),
    ("Contest closed to entrants, within roughly 5 extra calendar days.", "closed"),
    ("Contest closed to entrants within up to 48 hours.", "closed"),
    ("Contest closed to entrants, within less than a day.", "closed"),
    ("Contest closed to entrants, within the next 3 to 5 days.", "closed"),
    ("Contest closed to entrants, within 3 business days", "closed"),
    ("Contest closed to entrants within about 30 minutes of Boston.", OPEN),
    # Age-at-time qualifiers and coordinated relative clauses.
    ("Contest closed to entrants, under 18 at the time of entry", OPEN),
    ("Contest closed to entrants, under 18 as of January 1, 2030.", OPEN),
    ("Contest closed to entrants, under 18 on the date of entry.", OPEN),
    ("Contest closed to entrants, under 18 who live in Canada or have Canadian citizenship.", OPEN),
    ("Contest closed to entrants, under 18 who hold a valid ID.", OPEN),
    ("Contest closed to entrants: under 18 from restricted jurisdictions", OPEN),
    ("Contest closed to entrants, over 50 at the time of entry were notified.", "closed"),
    # Completed counted updates after an attached group.
    ("Contest closed to entrants: Over 50 from Canada confirmed their entries", "closed"),
    ("Contest closed to entrants: Over 50 who entered reached the finals", "closed"),
    ("Contest closed to entrants: Over 50 from Canada won prizes.", "closed"),
    ("Contest closed to entrants: Over 50 from Canada and the US were notified", "closed"),
    ("Contest closed to entrants: Over 50 from Canada were notified", "closed"),
    ("Contest closed to entrants: under 18 who live in Canada", OPEN),
    ("Contest closed to entrants: under 18 from Canada barred from entry", OPEN),
    # Adversarial review: conditions and passives describe the group, a bare
    # plural object still follows a main verb, and an event is no place.
    ("Contest closed to entrants, under 18 from Quebec unless accompanied by a guardian.", OPEN),
    ("Contest closed to entrants, under 18 from Quebec, as defined by provincial law.", OPEN),
    ("Contest closed to entrants, under 18 who reside in areas affected by the ban.", OPEN),
    ("Contest closed to entrants, under 18 from Canada not accompanied by an adult", OPEN),
    ("Contest closed to entrants, under 18 at the time of entry unless accompanied by a parent.", OPEN),
    ("Contest closed to entrants: Over 50 from Canada collected prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who registered shared prizes.", "closed"),
    ("Contest closed to entrants: Over 50 from Canada as well as the US were notified.", "closed"),
    ("Contest closed to entrants within 24 hours of Posting.", "closed"),
    ("Contest closed to entrants within 24 hours of Christmas", "closed"),
    # A department noun is the passive agent, never a submission method.
    ("Contest closed to entrants: employees selected by marketing this year", OPEN),
    ("Contest closed to entrants: employees selected by marketing through regional offices", OPEN),
    ("Contest closed to entrants: employees selected by marketing in Canada", OPEN),
    ("Contest closed to entrants: employees selected by filling out the form", "closed"),
    ("Contest closed to entrants: employees selected by printing out the form", "closed"),
]

# 8. Third review: travel time to a venue or institution, an ordinal district
#    and a singular distance unit name a place; "a half hour" and a capitalized
#    holiday or shopping event are elapsed time; a "whose" relative clause
#    keeps its own verb; an embedded "while" time clause hides no main verb;
#    a department gerund with an object is a submission method.
THIRD_REVIEW_FOLLOW_UPS = [
    ("Contest closed to entrants within 30 minutes of our university.", OPEN),
    ("Contest closed to entrants within 30 minutes of the hospital.", OPEN),
    ("Contest closed to entrants within 20 minutes of the airport.", OPEN),
    ("Contest closed to entrants within 30 minutes of the store opening.", "closed"),
    ("Contest closed to entrants within 24 hours of the site launch.", "closed"),
    ("Contest closed to entrants from the 5th District only", OPEN),
    ("Contest closed to entrants from the 3rd Ward only.", OPEN),
    ("Contest closed to entrants from the 5th of May", "closed"),
    ("Contest closed to entrants from the 5th.", "closed"),
    ("Contest closed to entrants within the last mile of the route", OPEN),
    ("Contest closed to entrants within the next block.", OPEN),
    ("Contest closed to entrants within the first kilometer of the route", OPEN),
    ("Contest closed to entrants within the last hour.", "closed"),
    ("Contest closed to entrants, within a half hour.", "closed"),
    ("Contest closed to entrants, within half an hour.", "closed"),
    ("Contest closed to entrants, within 24 hours of Cyber Monday.", "closed"),
    ("Contest closed to entrants, within 24 hours of Black Friday.", "closed"),
    ("Contest closed to entrants, within 24 hours of Boxing Day.", "closed"),
    ("Contest closed to entrants, within 24 hours of Prime Day.", "closed"),
    ("Contest closed to entrants, within 24 hours of Memorial Day.", "closed"),
    ("Contest closed to entrants, within 24 hours of Super Bowl Sunday.", "closed"),
    ("Contest closed to entrants, within 24 hours of Valentine's Day.", "closed"),
    ("Contest closed to entrants within 30 minutes of Toronto.", OPEN),
    ("Contest closed to entrants within 30 minutes of Cape Cod.", OPEN),
    ("Contest closed to entrants, under 18 whose parents have not consented.", OPEN),
    ("Contest closed to entrants, under 18 whose legal guardians have not consented.", OPEN),
    ("Contest closed to entrants, under 18 who have not consented.", OPEN),
    ("Contest closed to entrants: Over 50 whose entries were accepted received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 whose parents consented received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who entered while registration was open received "
     "confirmation emails.", "closed"),
    ("Contest closed to entrants: Over 50 who entered received confirmation emails.", "closed"),
    ("Contest closed to entrants, under 18 from Quebec unless accompanied by a guardian.", OPEN),
    ("Contest closed to entrants: under 18 who live in Quebec while attending school.", OPEN),
    ("Contest closed to entrants: under 18 who live in Quebec while their parents are stationed "
     "abroad.", OPEN),
    ("Contest closed to entrants: applicants submitted by shipping their completed forms.", "closed"),
    ("Contest closed to entrants: applicants submitted by purchasing a qualifying product.", "closed"),
    ("Contest closed to entrants: applicants submitted by shipping this form.", "closed"),
    ("Contest closed to entrants: employees selected by sourcing this year.", OPEN),
    ("Contest closed to entrants: employees selected by marketing through regional offices.", OPEN),
    ("Contest closed to entrants: employees selected by marketing this year.", OPEN),
    ("Contest closed to entrants: employees hired by purchasing.", OPEN),
    # Adversarial review of the third-review fixes.
    ("Contest closed to entrants within 24 hours of the site's launch.", "closed"),
    ("Contest closed to entrants within 48 hours of the site relaunch.", "closed"),
    ("Contest closed to entrants within 24 hours of the site going live.", "closed"),
    ("Contest closed to entrants within 2 hours of the center's opening.", "closed"),
    ("Contest closed to entrants within 24 hours of the park's reopening.", "closed"),
    ("Contest closed to entrants within 7 days of the school semester.", "closed"),
    ("Contest closed to entrants within 30 minutes of the school.", OPEN),
    ("Contest closed to entrants within 30 minutes of our facility in Ohio.", OPEN),
    ("Contest closed to entrants within 30 minutes of the downtown core.", OPEN),
    ("Contest closed to entrants: Over 50 whose entries qualify will receive prizes.", "closed"),
    ("Contest closed to entrants: Over 50 whose teams won were notified.", "closed"),
    ("Contest closed to entrants: under 18 from Quebec while their guardian has not yet consented.", OPEN),
    ("Contest closed to entrants: under 18 who live in Quebec while their parents are temporarily "
     "stationed abroad.", OPEN),
    ("Contest closed to entrants: under 18 who live in Quebec while school is officially closed.", OPEN),
    ("Contest closed to entrants: employees selected by recruiting the previous year.", OPEN),
    ("Contest closed to entrants: employees selected by marketing their own teams.", OPEN),
    ("Contest closed to entrants: employees sent by staffing this month.", OPEN),
    ("Contest closed to entrants: applicants submitted by staffing this month.", OPEN),
    ("Contest closed to entrants within 30 minutes of Hollywood Bowl.", OPEN),
    ("Contest closed to entrants, within 24 hours of Super Bowl.", "closed"),
    ("Contest closed to entrants within the next stage of the campaign.", "closed"),
    ("Contest closed to entrants within the last leg of the promotion.", "closed"),
]

# 9. Fourth review: a condition or a coordinated or hyphenated "whose" subject
#    after a comma age group stays eligible; an embedded "while"/"until" clause
#    with a simple-past verb hides no main verb; an ordinal district with a
#    modifier and travel time to a "U.S." border name places, while a
#    part-of-day onset, a holiday with a timezone and a venue's graduation are
#    elapsed time; a contracted verb after a plural apostrophe closes a quote; a
#    bare submitted item is a method while a department gerund is an agent;
#    a past year before "on Twitch and" dates the winner result.
FOURTH_REVIEW_FOLLOW_UPS = [
    ("Contest closed to entrants, under 18 unless accompanied by a parent", OPEN),
    ("Contest closed to entrants, under 18 unless accompanied by a parent.", OPEN),
    ("Contest closed to entrants, under 18 if accompanied by a guardian.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or guardian has not consented.", OPEN),
    ("Contest closed to entrants: under 18 whose parent or guardian has not agreed and formally consented.", OPEN),
    ("Contest closed to entrants, over 50 who entered with friends and family received prizes.", "closed"),
    ("Contest closed to entrants, under 18 whose parents and guardians have not consented.", OPEN),
    ("Contest closed to entrants, under 18 whose step-parents have not consented.", OPEN),
    ("Contest closed to entrants: under 18 whose parent or guardian has not consented.", OPEN),
    ("Contest closed to entrants, under 18 while attending school", OPEN),
    ("Contest closed to entrants, under 18 from Quebec unless accompanied by a guardian", OPEN),
    # Paired controls: a main predicate after the condition or "whose" clause still counts.
    ("Contest closed to entrants: Over 50 whose parent or guardian consented received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 whose step-parents consented received prizes.", "closed"),
    ("Contest closed to entrants, 50 winners were notified.", "closed"),
    ("Contest closed to entrants: Over 50 who entered while registration ran received "
     "confirmation emails", "closed"),
    ("Contest closed to entrants: Over 50 who waited until registration opened received "
     "confirmation emails", "closed"),
    ("Contest closed to entrants: Over 50 who entered while registration opened received prizes.",
     "closed"),
    # Paired controls: without a main verb the embedded clause stays a description.
    ("Contest closed to entrants: under 18 who live in Quebec while registration ran.", OPEN),
    ("Contest closed to entrants: under 18 who live in Quebec until age 19.", OPEN),
    ("Contest closed to entrants: under 18 while in restricted areas.", OPEN),
    ("Contest closed to entrants from the 2nd School District only", OPEN),
    ("Contest closed to entrants from the 5th Congressional District only.", OPEN),
    ("Contest closed to entrants from the 3rd Police Precinct.", OPEN),
    ("Contest closed to entrants within 30 minutes of the U.S. border", OPEN),
    ("Contest closed to entrants within 30 minutes of the US border.", OPEN),
    ("Contest closed to entrants within 30 minutes of the Canadian border.", OPEN),
    ("Contest closed to entrants, from this afternoon", "closed"),
    ("Contest closed to entrants, from this evening.", "closed"),
    ("Contest closed to entrants from tomorrow morning.", "closed"),
    ("Contest closed to entrants, within 24 hours of Cyber Monday EST", "closed"),
    ("Contest closed to entrants, within 24 hours of Black Friday PST.", "closed"),
    ("Contest closed to entrants, within 24 hours of Cyber Monday 2025.", "closed"),
    ("Contest closed to entrants, within 24 hours of the university graduation", "closed"),
    ("Contest closed to entrants within 24 hours of the college commencement.", "closed"),
    ("Contest closed to entrants within 24 hours of the store deadline.", "closed"),
    # Paired controls: an ordinal date, a capitalized place and a bare venue stay as they were.
    ("Contest closed to entrants from the 3rd of the month.", "closed"),
    ("Contest closed to entrants from the 5th.", "closed"),
    ("Contest closed to entrants within 30 minutes of Lake Placid.", OPEN),
    ("Contest closed to entrants within 30 minutes of the university.", OPEN),
    ("'Awards' aren't pending — Contest closed to entrants' immediate family only.", OPEN),
    ("'Awards' isn't pending — Contest closed to entrants' immediate family only.", OPEN),
    ("‘Awards’ weren’t pending — Contest closed to entrants’ immediate family only.", OPEN),
    ("'Awards' haven't been sent — Contest closed to entrants' immediate family only.", OPEN),
    ("'Awards' won't be pending — Contest closed to entrants' immediate family only.", OPEN),
    ("'Awards' can't be claimed — Contest closed to entrants' immediate family only.", OPEN),
    # Paired control: the quote that stays open after a possessed noun still closes the object.
    ("Notice: 'Sponsors' update: Contest closed to entrants' family only.", "closed"),
    ("Contest closed to entrants: applicants submitted by shipping completed forms", "closed"),
    ("Contest closed to entrants: applicants submitted by shipping forms.", "closed"),
    ("Contest closed to entrants: applicants submitted by printing entry forms.", "closed"),
    ("Contest closed to entrants: employees selected by training in Canada.", OPEN),
    ("Contest closed to entrants: employees selected by testing this year.", OPEN),
    ("Contest closed to entrants: employees selected by banking through regional offices.", OPEN),
    # Paired controls: a bare agent noun after "submitted" and a particle after a department.
    ("Contest closed to entrants: applicants submitted by recruiting agencies.", OPEN),
    ("Contest closed to entrants: applicants submitted by marketing staff.", OPEN),
    ("Contest closed to entrants: employees selected by printing out the form", "closed"),
    ("Contest closed to entrants: applicants submitted by training a model.", "closed"),
    ("Winners announced on December 2 at 10 AM, 2025 on Twitch and winners were notified.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2031 on Twitch and winners will be notified.", OPEN),
    # Adversarial review of the fourth-review fixes: a main verb after a
    # leading condition still counts, while a condition with its own clause,
    # participle or adjective stays eligible ...
    ("Contest closed to entrants, Over 50 unless disqualified received prizes.", "closed"),
    ("Contest closed to entrants, Over 50 if eligible have been notified.", "closed"),
    ("Contest closed to entrants: Over 50 while eligible received prizes.", "closed"),
    ("Contest closed to entrants, under 18 while attending school were notified by email.", "closed"),
    ("Contest closed to entrants, under 18 unless their parents consented.", OPEN),
    ("Contest closed to entrants, under 18 unless a parent has consented.", OPEN),
    ("Contest closed to entrants, under 18 while posted abroad.", OPEN),
    ("Contest closed to entrants, under 18 until age 19.", OPEN),
    # ... a copula in an embedded clause keeps its participle ...
    ("Contest closed to entrants: under 18 who live in Quebec while school remained closed.", OPEN),
    ("Contest closed to entrants: under 18 whose parents live in Quebec while school stayed closed.", OPEN),
    ("Contest closed to entrants: under 18 who live in Quebec while their parents remained "
     "stationed abroad.", OPEN),
    # ... an ordinal before a school period, an event or a clause is a date ...
    ("Contest closed to entrants from the 1st school day.", "closed"),
    ("Contest closed to entrants from the 2nd school year.", "closed"),
    ("Contest closed to entrants from the 1st school term.", "closed"),
    ("Contest closed to entrants from the 3rd annual district fair.", "closed"),
    ("Contest closed to entrants from the 15th when school starts.", "closed"),
    # ... a verb-like department before an object is a means ...
    ("Contest closed to entrants: applicants contacted by booking a call.", "closed"),
    ("Contest closed to entrants: applicants selected by testing the beta.", "closed"),
    ("Contest closed to entrants: applicants confirmed by testing their rigs.", "closed"),
    # ... a part-of-day possessive names an event, and a long timezone dates a holiday.
    ("Contest closed to entrants from this morning's workshop.", OPEN),
    ("Contest closed to entrants from last night's watch party.", OPEN),
    ("Contest closed to entrants, within 24 hours of Cyber Monday AEST.", "closed"),
]

# 5. Review #6211761179: coordinated modifiers inside a counted subject keep
#    the count, while a coordinator or "where" opening a new winners clause
#    does not; parental-consent clauses with a modified or coordinated noun, a
#    modal or a contracted auxiliary stay attached to the group; an "until"
#    phrase with a date object or a gerund subject still lets the main verb
#    count; an ordinal district name may carry four modifiers; an event noun
#    after a venue modifier run and a European/Asian timezone still date the
#    closure; "out of <place>" and a time adverbial keep the department agent.
FIFTH_REVIEW_FOLLOW_UPS = [
    ("Winners announced on December 2 at 10 AM 2025 Canadian and American residents can still enter.",
     OPEN),
    ("Winners announced on December 2 at 10 AM 2025 Canadian or American residents can still enter.",
     OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadian and American residents can still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 2025 local Canadian residents can still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM, 2025 on Twitch and winners were notified.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Canadian and winners were notified.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 on Twitch and the winners were notified.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 on Twitch where winners were notified.",
     "winner-result"),
    ("Contest closed to entrants, under 18 whose parent or legal guardian has not consented", OPEN),
    ("Contest closed to entrants, under 18 whose mother or legal guardian has not consented", OPEN),
    ("Contest closed to entrants, under 18 unless a guardian can consent.", OPEN),
    ("Contest closed to entrants, under 18 unless a guardian may consent.", OPEN),
    ("Contest closed to entrants, under 18 whose parents haven't consented", OPEN),
    ("Contest closed to entrants, under 18 whose parents haven\u2019t consented", OPEN),
    ("Contest closed to entrants, under 18 unless a parent or guardian has consented", OPEN),
    ("Contest closed to entrants: Over 50 whose parent or legal guardian consented received prizes.",
     "closed"),
    ("Contest closed to entrants: Over 50 unless a guardian can consent received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 unless a parent or guardian has consented were notified.",
     "closed"),
    ("Contest closed to entrants: Over 50 whose entries qualify will receive prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until voting started received confirmation emails.",
     "closed"),
    ("Contest closed to entrants: Over 50 who waited until Friday received confirmation emails.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until March 3 received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until next week received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 until Friday received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until Friday.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until voting started.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until next week.", OPEN),
    ("Contest closed to entrants from the 11th Regional Public School District only", OPEN),
    ("Contest closed to entrants from the 11th Regional Public School District holiday.", "closed"),
    ("Contest closed to entrants from the 3rd of the month.", "closed"),
    ("Contest closed to entrants, within 24 hours of the university music festival.", "closed"),
    ("Contest closed to entrants, within 24 hours of the campus job fair.", "closed"),
    ("Contest closed to entrants, within 24 hours of the hospital gala.", "closed"),
    ("Contest closed to entrants, within 24 hours of the stadium concert.", "closed"),
    ("Contest closed to entrants, within 24 hours of the university.", OPEN),
    ("Contest closed to entrants, within 30 minutes of the university music building.", OPEN),
    ("Contest closed to entrants, within 30 minutes of the campus dining hall.", OPEN),
    ("Contest closed to entrants within 10 miles of our store this season.", OPEN),
    ("Contest closed to entrants within 10 miles of the stadium in June.", OPEN),
    ("Contest closed to entrants, within 24 hours of Cyber Monday CET", "closed"),
    ("Contest closed to entrants, within 24 hours of Cyber Monday CEST.", "closed"),
    ("Contest closed to entrants, within 24 hours of Cyber Monday JST.", "closed"),
    ("Contest closed to entrants: employees selected by marketing out of Toronto.", OPEN),
    ("Contest closed to entrants: employees selected by training the previous year.", OPEN),
    ("Contest closed to entrants: employees selected by training the next quarter.", OPEN),
    ("Contest closed to entrants: applicants submitted by shipping out completed forms", "closed"),
    ("Contest closed to entrants: applicants submitted by printing out the form.", "closed"),
    ("Contest closed to entrants: applicants selected by training the new hires.", "closed"),
    # Adversarial follow-ups: a future or open "where" clause keeps the count
    # reading; a coordinated subject before a completed verb is a result; an
    # event noun inside a longer place name, an annual ordinal event and a bare
    # relative adjective before an object keep their earlier outcomes.
    ("Winners announced on February 2 at 10 AM 2030 where winners will be notified by email.", OPEN),
    ("Winners announced on December 2 at 10 AM 2025 where entrants can still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 2025 US and Canadian winners were notified.",
     (OPEN, "winner-result")),
    ("Winners announced on December 2 at 10 AM 2025 Twitch and YouTube winners were notified.",
     (OPEN, "winner-result")),
    ("Contest closed to entrants within 2 hours of the downtown concert hall.", OPEN),
    ("Contest closed to entrants within 2 hours of the university conference room.", OPEN),
    ("Contest closed to entrants from the 3rd annual North Shore school district tournament onward.",
     "closed"),
    ("Contest closed to entrants from the 2nd annual Long Beach school district gala.", "closed"),
    ("Contest closed to entrants: applicants submitted by testing the last prototype.", "closed"),
    ("Contest closed to entrants: applicants submitted by testing the current build.", "closed"),
    ("Contest closed to entrants, under 18 unless a parent or legal guardian can consent.", OPEN),
    ("Contest closed to entrants: Over 50 unless a parent or legal guardian can consent were notified.",
     "closed"),
]

# 6. Review #6212030545: coordinated counted nouns may meet an open predicate
#    directly, with or without a comma after the clock time, while a past-year
#    announcement stays a result; a "whose" clause keeps a modifier on either
#    coordinated noun, a negated modal and an adverb inside its verb group;
#    an "until" object may be a definite time noun or a boundary with an "of"
#    object; a venue event may follow a longer modifier run or an ordinal; an
#    ordinal district name may carry hyphenated modifiers; a compound or
#    recurring period keeps the department agent reading.
SIXTH_REVIEW_FOLLOW_UPS = [
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans can still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM, 2025 Canadians and Americans can still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM, 50 Canadians and Americans can still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 2025 Canadians and Americans can still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM, 2025 students or teachers may still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans remain eligible.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans may still be eligible.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 students and teachers will receive prizes.",
     (OPEN, "winner-result")),
    ("Winners announced on December 2, 2025.", "winner-result"),
    ("Winners announced December 2, 2025 at 10 AM.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 and winners can claim prizes.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 on Twitch and winners can claim prizes.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Canadian and winners can claim prizes.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 US and Canadian winners were notified.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM 2080 and 3080 GPUs can be claimed.",
     (OPEN, "winner-result")),
    ("Contest closed to entrants, under 18 whose legal parent or guardian has not consented.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or legal guardian cannot provide consent.", OPEN),
    ("Contest closed to entrants, under 18 whose parents have not yet consented.", OPEN),
    ("Contest closed to entrants, under 18 whose legal parent or legal guardian has not consented.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or legal guardian can't provide consent.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or legal guardian won't consent.", OPEN),
    ("Contest closed to entrants, under 18 whose legal guardian cannot consent.", OPEN),
    ("Contest closed to entrants, under 18 whose legal guardians will not consent.", OPEN),
    ("Contest closed to entrants, under 18 whose parents may not consent.", OPEN),
    ("Contest closed to entrants, under 18 whose parents do not consent.", OPEN),
    ("Contest closed to entrants, under 18 whose parents still have not consented.", OPEN),
    ("Contest closed to entrants, under 18 whose parents never consented.", OPEN),
    ("Contest closed to entrants, under 18 who have not yet registered.", OPEN),
    ("Contest closed to entrants: Over 50 whose legal parent or guardian consented received prizes.",
     "closed"),
    ("Contest closed to entrants: Over 50 whose parents have not yet consented were notified.", "closed"),
    ("Contest closed to entrants: Over 50 whose parent or legal guardian cannot provide consent "
     "were notified.", "closed"),
    ("Contest closed to entrants: Over 50 whose entries qualify will not receive prizes.", "closed"),
    ("Contest closed to entrants: Over 50 whose parents consent and sign received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who have not yet registered were notified.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the end of Friday received confirmation emails.",
     "closed"),
    ("Contest closed to entrants: Over 50 who waited until the deadline received confirmation emails.",
     "closed"),
    ("Contest closed to entrants: Over 50 who waited until the end of the week received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the end of March 3 received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the last minute received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the end of voting received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the deadline passed received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 until the deadline received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the end of Friday.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline passed.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline has passed.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the end of voting.", OPEN),
    ("Contest closed to entrants, under 18 until the end of the school year.", OPEN),
    ("Contest closed to entrants, within 24 hours of the university\u2019s annual student music festival.",
     "closed"),
    ("Contest closed to entrants, within 24 hours of the university's annual student music festival.",
     "closed"),
    ("Contest closed to entrants, within 24 hours of the university\u2019s 10th anniversary.", "closed"),
    ("Contest closed to entrants, within 24 hours of the university 10th anniversary gala.", "closed"),
    ("Contest closed to entrants, within 24 hours of the stadium's 25th annual fireworks.", "closed"),
    ("Contest closed to entrants, within 24 hours of the university\u2019s annual student music building.",
     OPEN),
    ("Contest closed to entrants, within 30 minutes of the city's 2nd campus.", OPEN),
    ("Contest closed to entrants within 10 miles of our store's 2nd location.", OPEN),
    ("Contest closed to entrants from the 11th North-West Regional School District only", OPEN),
    ("Contest closed to entrants from the 11th North-West School District.", OPEN),
    ("Contest closed to entrants from the 4th Bay-Area school district only.", OPEN),
    ("Contest closed to entrants from the 11th North-West Regional School District holiday.", "closed"),
    ("Contest closed to entrants from the 3rd North-West annual district fair.", "closed"),
    ("Contest closed to entrants from the 5th to-be-announced district.", "closed"),
    ("Contest closed to entrants: employees selected by training the next business day.", OPEN),
    ("Contest closed to entrants: employees selected by training the next working day.", OPEN),
    ("Contest closed to entrants: employees selected by training the next calendar day.", OPEN),
    ("Contest closed to entrants: employees selected by training the next fiscal year.", OPEN),
    ("Contest closed to entrants: employees selected by training this business day.", OPEN),
    ("Contest closed to entrants: employees selected by training each year.", OPEN),
    ("Contest closed to entrants: employees selected by training every month.", OPEN),
    ("Contest closed to entrants: employees selected by training every other week.", OPEN),
    ("Contest closed to entrants: employees selected by training all year.", OPEN),
    ("Contest closed to entrants: employees selected by testing the next build.", "closed"),
    ("Contest closed to entrants: employees selected by testing the next business plan.", "closed"),
    ("Contest closed to entrants: employees selected by testing each build.", "closed"),
    ("Contest closed to entrants: employees selected by testing all builds.", "closed"),
    ("Contest closed to entrants: employees selected by testing every business plan.", "closed"),
    ("Contest closed to entrants: applicants submitted by shipping each form.", "closed"),
    ("Contest closed to entrants: employees selected by training the next business day only.", OPEN),
    # Adversarial-review controls: a modifier ending in -s, an affirmative
    # modal after a coordinated phrase, an intransitive time-noun verb, a
    # compound or embedded clause after a time noun, a period that modifies an
    # object, a result noun or adverb conjunct and a hyphenated stop word keep
    # their earlier outcomes.
    ("Contest closed to entrants, under 18 whose physics teacher has not consented.", OPEN),
    ("Contest closed to entrants, under 18 whose sports coach hasn't consented.", OPEN),
    ("Contest closed to entrants, under 18 whose school or sports club has not consented.", OPEN),
    ("Contest closed to entrants: Over 50 whose photo or video qualifies will receive prizes.", "closed"),
    ("Contest closed to entrants: Over 50 whose parent or guardian consents will receive prizes.", "closed"),
    ("Contest closed to entrants: Over 50 whose photo and essay qualify will receive prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the deadline neared.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline got closer.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline drew near.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the minute hand moved.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the day winners were picked.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline were notified.", "closed"),
    ("Contest closed to entrants: employees selected by testing each year's builds.", "closed"),
    ("Contest closed to entrants: employees selected by testing all week\u2019s submissions.", "closed"),
    ("Contest closed to entrants: employees selected by testing every year model.", "closed"),
    ("Contest closed to entrants: employees selected by testing the next fiscal year budget.", "closed"),
    ("Winners announced on December 2 at 10 AM, 2025 Canadian and runners-up can claim prizes.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Canadian and nominees will be notified.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 EST and prizes will ship.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 online and fans can still enter.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 everyone and anyone can still enter.",
     "winner-result"),
    ("Contest closed to entrants from the 2nd mid-year district.", "closed"),
    ("Contest closed to entrants from the 3rd up-and-coming district.", "closed"),
    # Second adversarial pass: a period phrase before a predicate or clause
    # keeps the agent reading while a hyphenated compound object does not;
    # coordinated names before a non-entry predicate stay a past result.
    ("Contest closed to entrants: employees selected by training the previous month are not eligible.",
     OPEN),
    ("Contest closed to entrants: employees selected by training this month cannot enter.", OPEN),
    ("Contest closed to entrants: employees selected by training the next week unless exempt.", OPEN),
    ("Contest closed to entrants: employees selected by training the same day they apply.", OPEN),
    ("Contest closed to entrants: employees selected by training this year starting in March.", OPEN),
    ("Contest closed to entrants: employees selected by testing each year-end build.", "closed"),
    ("Contest closed to entrants: employees selected by training each day-shift crew.", "closed"),
    ("Winners announced on December 2 at 10 AM, 2025 Alice Smith and Bob Jones will receive GPUs.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Mike and Sarah can claim prizes.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Names and photos will be posted.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 terms and conditions still apply.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 shipping and handling will apply.", "winner-result"),
    ("Contest closed to entrants: Over 50 who waited until the deadline and then entered.", OPEN),
]

SEVENTH_REVIEW_FOLLOW_UPS = [
    ("Contest closed to entrants: Over 50 who waited until Friday got confirmation emails.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until Friday reached the finals.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the deadline got confirmation emails.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the deadline reached the finals.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the end of Friday got prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until next week got prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until March 3 won prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the deadline received confirmation emails.",
     "closed"),
    ("Contest closed to entrants: Over 50 who waited until the deadline passed.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline got closer.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline neared.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until Friday.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until Friday passed.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline passed received prizes.", "closed"),
    ("Winners announced on December 2 at 10 AM 50 friends and family can still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM, 2025 friends and family can still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadian and American residents have until midnight to enter.",
     OPEN),
    ("Winners announced on December 2 at 10 AM, 2025 Canadian and American residents have until midnight to enter.",
     OPEN),
    ("Winners announced on December 2 at 10 AM 50 friends and allies can still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans can still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadian residents have until midnight to enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans have until Friday to enter.", OPEN),
    ("Winners announced on December 2, 2025.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Mike and Sarah can claim prizes.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 terms and conditions still apply.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 online and fans can still enter.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 quickly and fans can still enter.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Mike and Sarah have until Friday to claim prizes.",
     "winner-result"),
    ("Contest closed to entrants, under 18 whose parents have not expressly consented.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or legal guardian has not been notified.", OPEN),
    ("Contest closed to entrants, under 18 whose parents have not formally consented.", OPEN),
    ("Contest closed to entrants, under 18 whose parent cannot be reached.", OPEN),
    ("Contest closed to entrants, under 18 whose parents will not be notified.", OPEN),
    ("Contest closed to entrants, under 18 whose parents have not yet been notified.", OPEN),
    ("Contest closed to entrants, under 18 whose parents have not yet consented.", OPEN),
    ("Contest closed to entrants: Over 50 whose entries qualify will receive prizes.", "closed"),
    ("Contest closed to entrants: Over 50 whose parents have not expressly consented were notified.",
     "closed"),
    ("Contest closed to entrants: Over 50 whose parent has not been notified received prizes.", "closed"),
    ("Contest closed to entrants, within 24 hours of Stanford University\u2019s 10th anniversary.", "closed"),
    ("Contest closed to entrants, within 24 hours of Stanford University's annual festival.", "closed"),
    ("Contest closed to entrants, within 24 hours of the university\u2019s 10th anniversary.", "closed"),
    ("Contest closed to entrants, within 24 hours of Stanford University.", OPEN),
    ("Contest closed to entrants, within 30 minutes of Stanford University\u2019s campus.", OPEN),
    ("Contest closed to entrants from the 5th U.S. Congressional District only", OPEN),
    ("Contest closed to entrants from the 5th Congressional District only", OPEN),
    ("Contest closed to entrants from the 2nd St. Louis Ward only", OPEN),
    ("Contest closed to entrants from the 11th North\u2011West Regional School District only", OPEN),
    ("Contest closed to entrants from the 11th North\u2013West Regional School District only", OPEN),
    ("Contest closed to entrants from the 11th North-West Regional School District only", OPEN),
    ("Contest closed to entrants from the 2nd mid-year district.", "closed"),
    ("Contest closed to entrants from the 2nd mid\u2011year district.", "closed"),
    ("Contest closed to entrants from the 3rd.", "closed"),
    ("Contest closed to entrants: employees selected by Training each night.", OPEN),
    ("Contest closed to entrants: employees selected by Training the past two years.", OPEN),
    ("Contest closed to entrants: employees selected by Training every two weeks.", OPEN),
    ("Contest closed to entrants: employees selected by Training every 2 weeks.", OPEN),
    ("Contest closed to entrants: employees selected by Training the last 3 months.", OPEN),
    ("Contest closed to entrants: employees selected by Training each weekend.", OPEN),
    ("Contest closed to entrants: employees selected by Training each evening.", OPEN),
    ("Contest closed to entrants: employees selected by Training the next business day.", OPEN),
    ("Contest closed to entrants: employees selected by testing the next build.", "closed"),
    ("Contest closed to entrants: employees selected by testing each year's builds.", "closed"),
    ("Contest closed to entrants: employees selected by testing each year-end build.", "closed"),
    ("Contest closed to entrants: employees selected by testing the next two builds.", "closed"),
    ("Contest closed to entrants: employees selected by testing every two builds.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until Friday received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until Friday closed their accounts.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the deadline closed.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline expired.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline approached.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline drew to a close.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline had passed.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until Friday had received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the deadline had received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the draw took place.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the draw took place received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the deadline got closer received prizes.",
     "closed"),
    ("Contest closed to entrants: Over 50 who waited until the deadline was extended received prizes.",
     "closed"),
    ("Contest closed to entrants: Over 50 who waited until the deadline was extended.", OPEN),
    ("Contest closed to entrants: Over 50 until Friday got prizes.", "closed"),
    ("Winners announced on December 2 at 10 AM 50 friends and family members can still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 allies and friends can still enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 students and teachers still have until Friday at noon to register.",
     OPEN),
    ("Winners announced on December 2 at 10 AM, 2025 US and Canadian winners were notified.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 terms and conditions have until Friday to apply.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 quietly and fans can still enter.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 everyone and anyone can still enter.", "winner-result"),
    ("Contest closed to entrants, under 18 whose parents have not explicitly consented.", OPEN),
    ("Contest closed to entrants, under 18 whose parents have not officially been notified.", OPEN),
    ("Contest closed to entrants, under 18 whose parent can't be reached.", OPEN),
    ("Contest closed to entrants, under 18 whose parents may not be contacted.", OPEN),
    ("Contest closed to entrants, under 18 whose family has not consented.", OPEN),
    ("Contest closed to entrants, under 18 who have not been verified.", OPEN),
    ("Contest closed to entrants, under 18 who live in Canada or have not expressly consented.", OPEN),
    ("Contest closed to entrants: Over 50 whose parents do not apply received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who have not been notified received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 whose parents properly consented received prizes.", "closed"),
    ("Contest closed to entrants, within 24 hours of Lake Placid Arena\u2019s annual student music festival.",
     "closed"),
    ("Contest closed to entrants, within 24 hours of Lake Placid Arena\u2019s concert hall.", OPEN),
    ("Contest closed to entrants within 30 minutes of Stanford University\u2019s main campus.", OPEN),
    ("Contest closed to entrants, within 24 hours of Cyber Monday.", "closed"),
    ("Contest closed to entrants from the 2nd Mt. Vernon District only", OPEN),
    ("Contest closed to entrants from the 3rd N.Y. Congressional District only", OPEN),
    ("Contest closed to entrants from the 1st D.C. Ward only", OPEN),
    ("Contest closed to entrants from 3rd\u2011party agencies.", OPEN),
    ("Contest closed to entrants from the 3rd North\u2011West annual district fair.", "closed"),
    ("Contest closed to entrants from the 2nd mid\u2013year district.", "closed"),
    ("Contest closed to entrants: employees selected by Training each weekday.", OPEN),
    ("Contest closed to entrants: employees selected by Training the past decade.", OPEN),
    ("Contest closed to entrants: employees selected by Training the last few nights.", OPEN),
    ("Contest closed to entrants: employees selected by Training every 2 weeks only.", OPEN),
    ("Contest closed to entrants: employees selected by testing every two builds only.", "closed"),
    ("Contest closed to entrants: employees selected by testing the past two releases.", "closed"),
    ("Contest closed to entrants: employees selected by testing each night's builds.", "closed"),
    ("Contest closed to entrants: employees selected by testing the next two-year plan.", "closed"),
    ("Contest closed to entrants: employees selected by testing the past two years' builds.", "closed"),
    # Adversarial-review follow-ups: a dash after an ordinal ends the date, an
    # elapse verb after "had"/"did" or "had been" stays with the time noun,
    # a result noun never meets an entry predicate and a long deadline still counts.
    ("Contest closed to entrants from the 3rd\u2014the draw is complete.", "closed"),
    ("Contest closed to entrants from the 3rd\u2014no further entries accepted.", "closed"),
    ("Contest closed to entrants from the 3rd\u2013the 10th.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the deadline had come and gone.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline had gone.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline had been extended.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline did pass.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the draw started.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline began.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the contest kicked off.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline had not yet passed.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline had come and gone received prizes.",
     "closed"),
    ("Contest closed to entrants: Over 50 who waited until Friday had been notified.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until Friday started receiving prizes.", "closed"),
    ("Winners announced on December 2 at 10 AM, 2025 US and Canadian winners have until Friday to register their prizes.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 US and Canadian winners can still claim prizes.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Canadian and American residents have until 11:59 p.m. ET on December 31 to enter.",
     OPEN),
    ("Contest closed to entrants: employees selected by Training the first two weeks.", OPEN),
    ("Contest closed to entrants: employees selected by testing the first build.", "closed"),
    ("Contest closed to entrants: employees selected by Training this past year.", OPEN),
    # Second adversarial pass: an -ly noun ends a coordinated clause, intransitive
    # time-noun verbs stay with the noun, and a place after an event noun stays a place.
    ("Contest closed to entrants: Over 50 who entered with friends and family received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who entered with friends or family were notified.", "closed"),
    ("Contest closed to entrants: Over 50 who live in France or Italy received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who entered daily and weekly received prizes.", "closed"),
    ("Contest closed to entrants, under 18 whose parents have not formally and expressly consented.", OPEN),
    ("Contest closed to entrants: Over 50 whose parents reapply received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until the deadline started approaching.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline began approaching.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline kept approaching.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline started looming.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the draw happened.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the season wrapped up.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until Friday dawned.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline terminated.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline had long passed.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the draw happened received prizes.", "closed"),
    ("Contest closed to entrants: employees selected by Training the last two summers.", OPEN),
    ("Contest closed to entrants, within 24 hours of the university's annual festival in Central Park.",
     "closed"),
    ("Contest closed to entrants, within 24 hours of Stanford University\u2019s annual festival in the main park.",
     "closed"),
    ("Contest closed to entrants within 15 minutes of Lambeau Field's game day parking lot.", OPEN),
    ("Contest closed to entrants within 15 minutes of the stadium's game day parking lot.", OPEN),
    ("Contest closed to entrants: Over 50 who waited until the deadline had all but passed.", OPEN),
    ("Winners announced on December 2 at 10 AM, 2025 family and friends have until the end of the month to join the celebration.",
     "winner-result"),
    # Third adversarial pass: an event or phase noun after an event ("open house",
    # "group stage") stays an event, an -ly adjective is no adverb, a time word may
    # follow a time noun's verb, and an entry verb with a non-contest object is no entry.
    ("Contest closed to entrants within 24 hours of the college's graduation open house.", "closed"),
    ("Contest closed to entrants within 24 hours of the university's game day open house.", "closed"),
    ("Contest closed to entrants within 24 hours of the stadium's playoff group stage.", "closed"),
    ("Contest closed to entrants within 24 hours of the arena's tournament final stage.", "closed"),
    ("Contest closed to entrants within 24 hours of the university's festival main stage set.", "closed"),
    ("Contest closed to entrants: Over 50 who were early received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who are elderly received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who were early were notified.", "closed"),
    ("Contest closed to entrants: Over 50 who were family got prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who entered and are elderly received prizes.", "closed"),
    ("Contest closed to entrants, under 18 who waited until the draw happened yesterday.", OPEN),
    ("Contest closed to entrants, under 18 until the draw occurred last week.", OPEN),
    ("Contest closed to entrants, under 18 unless they waited until the draw occurred today.", OPEN),
    ("Winners announced on December 2 at 10 AM, 2025 friends and family have until Friday to register their prizes.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 friends and family can register their prizes.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Canadian and American residents have until Friday to sign up for the livestream.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Canadian and American residents have until Friday to participate in the awards ceremony.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 friends and family can still enter the giveaway.", OPEN),
    ("Winners announced on December 2 at 10 AM, 2025 friends and family can enter for a chance to win.",
     OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans have until Friday to enter the contest.",
     OPEN),
    # Fourth adversarial pass: ordinary tails after a coordinated subject's entry
    # verb keep it an entry; a prize or livestream registration does not.
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans can still enter to win a laptop.",
     OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans can still register to win.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans can still enter, see rules.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans can still enter for free.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans can still enter on Instagram.",
     OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans can still enter daily.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans can still enter the weekly drawing.",
     OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans can still enter on our website.",
     OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans can still enter for prizes.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans can still qualify for the grand prize.",
     OPEN),
    ("Winners announced on December 2 at 10 AM, 2025 friends and family can still enter to win.", OPEN),
    ("Winners announced on December 2 at 10 AM, 2025 Canadian and American residents have until Friday to register for prize delivery.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Canadian and American residents have until Friday to qualify for prize delivery.",
     "winner-result"),
]

# 13. Review #6212860522: a relative weekday or a named date after "until" is
#     one time object, a counted group may have time, a chance or a dated
#     deadline to enter, pre-verb adverbs and attributive participles stay in an
#     eligibility clause, a proper name with connectors owns its event while a
#     dotted abbreviation is a travel destination, and an ordinal weekday or a
#     relative past time is a schedule.
_UNTIL_LEAD = "Contest closed to entrants: Over 50 who waited until "
_WINNERS_LEAD = "Winners announced on December 2 at 10 AM 50 Canadians and Americans "
_UNDER_LEAD = "Contest closed to entrants, under 18 "
_WITHIN_LEAD = "Contest closed to entrants, within "
_TRAINING_LEAD = "Contest closed to entrants: employees selected by "
EIGHTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: relative weekdays and named dates.
    *[(f"{_UNTIL_LEAD}{when} got confirmation emails.", "closed")
      for when in ("last Friday", "this Friday", "next Friday", "past Friday", "coming Monday",
                   "Friday", "last Christmas")],
    *[(f"{_UNTIL_LEAD}{when} received confirmation emails.", "closed")
      for when in ("Christmas", "Thanksgiving", "New Year's", "New Year\u2019s Day", "New Year's Eve",
                   "Easter", "Halloween", "Memorial Day", "Labor Day", "Independence Day",
                   "Black Friday", "Cyber Monday", "Boxing Day", "Valentine's Day", "midnight", "noon",
                   "closing", "close of business", "COB", "EOD", "Christmas Eve 2030")],
    (f"{_UNTIL_LEAD}last Friday.", OPEN),
    (f"{_UNTIL_LEAD}Christmas.", OPEN),
    (f"{_UNTIL_LEAD}close of business.", OPEN),
    (f"{_UNTIL_LEAD}the deadline passed.", OPEN),
    (f"{_UNTIL_LEAD}the deadline passed received prizes.", "closed"),
    (f"{_UNTIL_LEAD}last Friday passed.", OPEN),
    *[(f"{_UNTIL_LEAD}{clause}.", OPEN)
      for clause in ("Christmas shopping ended", "Christmas shopping season ended", "Halloween parties ended",
                     "Black Friday sales ended", "Thanksgiving dinner was served", "Christmas Eve services ended",
                     "New Year's resolutions failed", "closing ceremonies ended", "Christmas passed",
                     "the last Friday rush ended")],
    (f"{_UNTIL_LEAD}Christmas shopping ended received prizes.", "closed"),
    (f"{_UNTIL_LEAD}Christmas morning received prizes.", "closed"),
    *[(f"{_UNTIL_LEAD}{when} received prizes.", "closed")
      for when in ("midnight ET", "noon EST", "midnight finally", "midnight ET on Friday", "Christmas Day",
                   "midnight Friday")],
    (f"{_UNTIL_LEAD}Friday night got prizes.", "closed"),
    *[(f"{_UNTIL_LEAD}{when} got confirmation emails.", "closed")
      for when in ("the following Friday", "the previous Monday", "the past Friday", "the next Friday",
                   "the following week")],
    # Finding 2: time, chance or a dated deadline to enter.
    *[(f"{_WINNERS_LEAD}{predicate}.", OPEN)
      for predicate in ("still have time to enter", "have time to enter", "have plenty of time to enter",
                        "have a chance to enter", "still have a last chance to enter",
                        "are still able to enter", "are still eligible to enter", "may still enter",
                        "can still participate", "can still join", "are welcome to enter",
                        "have until 2030-12-31 to enter", "have until 12/31/2030 to enter",
                        "have until Dec. 31 to enter", "have until December 31, 2030 to enter",
                        "have until 11:59 PM ET to enter", "have until Friday to enter")],
    ("Winners announced on December 2 at 10 AM, 2025 Canadians and Americans have until 2030-12-31 to enter.",
     OPEN),
    ("Winners announced on December 2 at 10 AM, 2025 Canadians and Americans still have time to enter.", OPEN),
    ("Winners announced on December 2 at 10 AM, 2025 Mike and Sarah can claim prizes.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Mike and Sarah have time to claim prizes.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Mike and Sarah have until 2030-12-31 to claim prizes.",
     "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Mike and Sarah are able to claim prizes.",
     "winner-result"),
    ("Winners announced on December 2, 2025.", "winner-result"),
    # Finding 3: pre-verb adverbs and negated conditions with an object.
    *[(f"{_UNDER_LEAD}{qualifier}.", OPEN)
      for qualifier in ("whose parents have not first explicitly consented",
                        "whose parents have not previously expressly consented",
                        "whose parents have not yet consented", "whose parents have not expressly consented",
                        "whose parents have not first consented", "whose parents have not prior approved",
                        "who have not submitted a signed consent form",
                        "who have not provided parental consent", "who have not obtained permission",
                        "who have not received consent", "who have not completed registration",
                        "who have not completed verification", "who have not signed a waiver",
                        "who have not submitted the signed form",
                        "whose parents have not jointly and expressly consented")],
    (f"{_UNDER_LEAD}whose entries qualify will receive prizes.", "closed"),
    (f"{_UNDER_LEAD}who have not submitted a signed consent form received prizes.", "closed"),
    (f"{_UNDER_LEAD}who first entered received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who entered the contest received prizes.", "closed"),
    # Finding 4: proper names with connectors own their event; dotted places.
    *[(f"{_WITHIN_LEAD}24 hours of {event}.", "closed")
      for event in ("the University of California\u2019s 10th anniversary",
                    "the University of California's annual festival",
                    "the University of California, Los Angeles's 10th anniversary",
                    "the Museum of Modern Art's annual gala",
                    "the Museum of Fine Arts and Science's 50th anniversary",
                    "Stanford University\u2019s 10th anniversary", "Barnes & Noble's anniversary sale",
                    "the Lake Placid Olympic Center Arena's annual festival")],
    *[(f"{_WITHIN_LEAD}30 minutes of {place}.", OPEN)
      for place in ("D.C", "Washington, D.C", "N.Y.C", "L.A", "the U.S", "St. Louis", "Mt. Hood",
                    "the University of California", "the University of California's campus",
                    "the Museum of Modern Art", "Stanford University", "Stanford University\u2019s campus",
                    "the downtown concert hall")],
    *[(f"{_WITHIN_LEAD}24 hours of {event}.", "closed")
      for event in ("the U.S. Open ends", "D.C. Pride ends", "the U.K. Championships end")],
    *[(f"{_WITHIN_LEAD}30 minutes of {place}.", OPEN)
      for place in ("the venue of Toronto's annual festival", "the campus of Stanford's annual gala")],
    (f"{_WITHIN_LEAD}24 hours of Christmas.", "closed"),
    (f"{_WITHIN_LEAD}24 hours of the hall's reopening.", "closed"),
    *[(f"{_WITHIN_LEAD}24 hours of {event}.", "closed")
      for event in ("the U.S. Open", "the U.S. election", "the N.F.L. draft", "the F.A. Cup final", "A.M",
                    "the A.M. broadcast", "R.S.V.P", "the D.J. set", "the Hall of Fame induction",
                    "the gym class", "the gym session")],
    # Finding 5: ordinal weekdays and relative past times.
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("the first Monday in May", "the last Friday of the month", "the 2nd Tuesday of each month",
                   "the third Thursday", "a week ago", "an hour ago", "a few days ago", "3 days ago",
                   "yesterday", "today", "tonight", "last night", "every other week")],
    (f"{_TRAINING_LEAD}testing every other build.", "closed"),
    (f"{_TRAINING_LEAD}testing the next build.", "closed"),
    (f"{_TRAINING_LEAD}testing the first build.", "closed"),
    (f"{_TRAINING_LEAD}testing a week-long build.", "closed"),
    (f"{_TRAINING_LEAD}testing a build.", "closed"),
]

# 14. Review #6213228990: a phase word ("early Friday", "late December") or a
#     modifier run ("the official entry deadline") stays in the "until" time
#     object, a counted span ("24 hours to enter") or a numbered contest ("the
#     2030 giveaway") is an entry predicate, a refusal verb ends a modified
#     possessed subject and an infinitive is never a finite main predicate, a
#     proper name modifies its event without a possessive, and a weekday after
#     a recurring or relative word is a schedule.
NINTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: phase words and modifier runs inside the time object.
    *[(f"{_UNTIL_LEAD}{when} received confirmation emails.", "closed")
      for when in ("early Friday", "late Friday", "late December", "mid-December", "early morning",
                   "late next week", "early Friday morning", "the official entry deadline",
                   "the final submission deadline", "the extended entry cutoff",
                   "the official entry deadline passed")],
    (f"{_UNTIL_LEAD}last Friday got confirmation emails.", "closed"),
    *[(f"{_UNTIL_LEAD}{when}.", OPEN)
      for when in ("early Friday", "late December", "the official entry deadline",
                   "the official entry deadline passed", "the deadline passed", "early morning shoppers left",
                   "the store closed that day", "the minute hand moved")],
    # Finding 2: a counted span and a numbered contest are entry predicates.
    *[(f"{_WINNERS_LEAD}{predicate}.", OPEN)
      for predicate in ("have 24 hours to enter", "have two days left to enter",
                        "can still enter the 2030 giveaway", "have 3 weeks remaining to enter",
                        "still have only a few more days remaining to enter",
                        "have 48 hours to enter the 2030 giveaway", "can enter the 2nd round",
                        "have until 2030-12-31 to enter")],
    (f"{_WINNERS_LEAD}have 24 hours to claim prizes.", (OPEN, "winner-result")),
    (f"{_WINNERS_LEAD}can still register the 2030 GPUs.", (OPEN, "winner-result")),
    (f"{_WINNERS_LEAD}can register for the Friday livestream.", (OPEN, "winner-result")),
    ("Winners announced on December 2 at 10 AM, 2025 Mike and Sarah can claim prizes.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Mike and Sarah have 24 hours to claim prizes.",
     "winner-result"),
    ("Winners announced on December 2, 2025.", "winner-result"),
    # Finding 3: refusal verbs after a modified possessed subject; infinitives.
    *[(f"{_UNDER_LEAD}{qualifier}.", OPEN)
      for qualifier in ("whose legal guardian expressly refused", "whose legal guardian refused",
                        "whose legal guardian declined", "whose legal guardian withheld consent",
                        "whose legal guardian did not consent", "whose legal guardian has not consented",
                        "whose parent or legal guardian refused", "whose legal guardian first expressly refused",
                        "who are required to have parental consent", "who are needed to have parental consent",
                        "who are expected to have parental consent", "who are unable to provide consent",
                        "who are ineligible to be selected", "who are required to have been notified",
                        "who have not submitted a signed consent form")],
    (f"{_UNDER_LEAD}whose entries qualify will receive prizes.", "closed"),
    (f"{_UNDER_LEAD}whose legal guardian expressly refused received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who are required to have parental consent received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who wanted to win received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who moved to Canada were notified.", "closed"),
    # Finding 4: a proper name modifies its event without a possessive.
    *[(f"{_WITHIN_LEAD}24 hours of {event}.", "closed")
      for event in ("Stanford University graduation",
                    "Stanford University spring commencement", "the University of California graduation",
                    "the University of California, Los Angeles commencement ceremony",
                    "Lake Arena annual music festival", "the Rose Bowl game",
                    "the University of California\u2019s 10th anniversary")],
    *[(f"{_WITHIN_LEAD}30 minutes of {place}.", OPEN)
      for place in ("D.C", "Stanford University", "Stanford University\u2019s campus",
                    "Stanford University concert hall", "Stanford University festival grounds",
                    "the University of California", "Portland year-round", "Portland this season",
                    "Austin for the game", "Madison Square Garden", "Breckenridge Summit",
                    "Paris Expo Porte de Versailles", "Rose Parade viewing areas", "Main Street parade routes",
                    "Rose Bowl game parking")],
    # Review #6214228181 superseded this round: a title-cased event after an
    # institution head ("Stanford University Graduation") dates the closure
    # (see TWELFTH_REVIEW_FOLLOW_UPS).
    # Finding 5: weekdays after a recurring or relative word.
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("every Friday", "this Friday", "every other Friday", "next Friday",
                   "the following Friday", "each Monday", "last Friday", "every other week")],
    *[(f"{_TRAINING_LEAD}testing {what}.", "closed")
      for what in ("every other build", "the next build", "every Friday build", "this Friday build")],
]

# 15. Review #6213391357: an approximate or prepositional lead-in ("just
#     before noon", "early on Friday") or a possessive determiner ("our
#     deadline") stays in the "until" time object; a hedged, ranged or
#     uncounted span ("about 24 hours", "two to three days", "time left") is
#     time to enter; a longer modifier run before a refusal verb stays in the
#     possessed subject and adverbs inside an infinitive stay in it; a
#     lowercase session noun ("freshman orientation") is a named event while a
#     definite landmark ("the Eiffel Tower") is a place; and an abbreviated
#     weekday, a weekday with a day part or a month is a schedule.
TENTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: lead-ins and possessive determiners inside the time object.
    *[(f"{_UNTIL_LEAD}{when} received confirmation emails.", "closed")
      for when in ("just before noon", "shortly before midnight", "right before noon", "just after noon",
                   "shortly after midnight", "around Friday", "about noon", "nearly midnight",
                   "almost midnight", "close to midnight", "after Christmas", "our deadline",
                   "their deadline", "your official entry deadline", "its extended entry cutoff",
                   "my deadline", "his deadline", "her deadline", "our deadline passed",
                   "early on Friday", "late in December", "early in the week", "late on Friday night",
                   "early Friday")],
    *[(f"{_UNTIL_LEAD}{when}.", OPEN)
      for when in ("just before noon", "our deadline", "early on Friday", "late in December",
                   "the deadline passed", "our deadline passed", "their parents consented",
                   "just before registration opened", "around the time voting started")],
    # Finding 2: hedged, ranged and uncounted spans are time to enter.
    *[(f"{_WINNERS_LEAD}{predicate}.", OPEN)
      for predicate in ("have about 24 hours to enter", "have two to three days to enter",
                        "have time left to enter", "have 24 hours to enter", "have around 48 hours to enter",
                        "have roughly two days left to enter", "have nearly a week to enter",
                        "have almost 24 hours to enter", "have over 24 hours to enter",
                        "have under 24 hours to enter", "have more than 24 hours to enter",
                        "have less than a day to enter", "have up to 48 hours to enter",
                        "have at least two days to enter", "have only about 24 hours to enter",
                        "have just 24 hours to enter", "have another 24 hours to enter",
                        "have 2-3 days to enter", "have 24 to 48 hours remaining to enter",
                        "have plenty of time left to enter", "have enough time remaining to enter",
                        "have more time to enter", "have some time left to enter",
                        "have little time left to enter")],
    (f"{_WINNERS_LEAD}have about 24 hours to claim prizes.", (OPEN, "winner-result")),
    (f"{_WINNERS_LEAD}have two to three days to claim prizes.", (OPEN, "winner-result")),
    (f"{_WINNERS_LEAD}have time left to claim prizes.", (OPEN, "winner-result")),
    ("Winners announced on December 2 at 10 AM, 2025 Mike and Sarah can claim prizes.", "winner-result"),
    ("Winners announced on December 2 at 10 AM, 2025 Mike and Sarah have about 24 hours to claim prizes.",
     "winner-result"),
    ("Winners announced on December 2, 2025.", "winner-result"),
    # Finding 3: modifier runs before a refusal verb; adverbs inside an infinitive.
    *[(f"{_UNDER_LEAD}{qualifier}.", OPEN)
      for qualifier in ("whose adult legal guardian refused to consent",
                        "whose designated legal parent or guardian refused to consent",
                        "whose adult legal guardian expressly refused",
                        "whose legal guardian expressly refused", "whose parent or adult legal guardian declined",
                        "who are required to have already been notified",
                        "who are required to have not yet been verified", "who are required to be formally approved",
                        "who are required to have been notified", "who are required to have parental consent",
                        "who are expected to be formally and expressly approved")],
    (f"{_UNDER_LEAD}whose entries qualify will receive prizes.", "closed"),
    ("Contest closed to entrants: Over 50 whose adult legal guardian refused received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 whose designated legal parent or guardian refused received prizes.",
     "closed"),
    ("Contest closed to entrants: Over 50 who are required to have already been notified received prizes.",
     "closed"),
    ("Contest closed to entrants: Over 50 who are required to be formally approved received prizes.", "closed"),
    # Finding 4: lowercase session nouns name events; definite landmarks are places.
    *[(f"{_WITHIN_LEAD}24 hours of {event}.", "closed")
      for event in ("Stanford University freshman orientation", "Stanford University orientation",
                    "Stanford University graduation", "Stanford University’s freshman orientation",
                    "Stanford University annual alumni reunion", "Acme spring product release",
                    "Acme annual auction", "Acme Corp holiday sale", "Stanford University keynote",
                    "the University of California fall convocation", "the U.S. Open", "the Super Bowl",
                    "the Grand Final", "the Eiffel Tower light show", "the Hall of Fame induction",
                    "the White House’s annual gala", "the Kennedy Center Honors",
                    "the Museum of Modern Art's annual gala")],
    *[(f"{_WITHIN_LEAD}30 minutes of {place}.", OPEN)
      for place in ("the Eiffel Tower", "the Empire State Building", "the Golden Gate Bridge",
                    "the White House", "the Statue of Liberty", "the Grand Canyon", "the Strip",
                    "the Las Vegas Strip", "the Eiffel Tower in Paris", "Stanford University concert hall",
                    "D.C", "Breckenridge Summit", "Paris Expo", "Main Street drop-off point", "the Main Street parking lot")],
    # Finding 5: abbreviated weekdays, day parts and months are schedules.
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("every Fri", "every Friday afternoon", "this December", "this Monday morning",
                   "every Thurs", "every Tues", "next Jan", "every October", "last May",
                   "this Sat", "every Friday evening", "the following Monday morning", "every Friday")],
    (f"{_TRAINING_LEAD}Training every Fri.", OPEN),
    *[(f"{_TRAINING_LEAD}testing {what}.", "closed")
      for what in ("every Friday build", "the next build", "every December build",
                   "every Friday afternoon build", "this December release", "every Fri. build",
                   "the Fri. build", "every Fri. nightly build", "every Aug. release", "the Jan. build",
                   "every Dec. 1 build", "every Mon.-Fri. build")],
    # Adversarial review: any other word after a landmark name may name an
    # event, and a service-point noun after an event noun keeps the place.
    *[(f"{_WITHIN_LEAD}24 hours of the {event}.", "closed")
      for event in ("Wall Street deadline", "Madison Square Garden draw", "Hall of Fame weekend",
                    "Hall of Fame vote", "Capitol Hill holiday", "Main Street closing", "Central Park marathon",
                    "Rockefeller Center tree lighting", "Times Square countdown", "Navy Pier fireworks",
                    "Lincoln Memorial vigil", "Golden Gate Bridge closure", "Grand Canyon tour",
                    "Wall Street open", "Brooklyn Bridge 5K", "Union Square farmers market")],
    *[(f"{_WITHIN_LEAD}30 minutes of {place}.", OPEN)
      for place in ("Stanford University reception desk", "the Stanford University reception desk",
                    "Acme registration desk", "Acme drop box", "Portland Airport sales counter",
                    "the Eiffel Tower parking lot", "the Eiffel Tower area", "the Eiffel Tower near the river",
                    "the Apple Store sales floor", "Union Station drop point", "the Union Station drop zone",
                    "the Golden Gate Bridge by car", "the Eiffel Tower on foot", "the Eiffel Tower via the metro",
                    "the Space Needle (Seattle)")],
    # A lead-in before a bare count opens a counted clause, not a time.
    *[(f"{_UNTIL_LEAD}{clause}.", OPEN)
      for clause in ("about 100 people had entered", "around 10 friends joined", "nearly 200 entries were in",
                     "after 3 friends entered")],
    *[(f"{_UNTIL_LEAD}{when} received confirmation emails.", "closed")
      for when in ("around 5 pm", "about 10 ET", "just before 11 on Friday", "around 5pm")],
    # A month or weekday abbreviation right after "the" is a name; a closed-class
    # word after an abbreviation period still ends the period phrase.
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("printing the Sun", "hosting the March", "testing the May")],
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("every Fri. at noon", "every Fri. only", "every Fri. in Toronto", "each Fri. before noon",
                   "the next Sun", "the following March")],
]

# 16. Review #6213775290: a colon clock time, a demonstrative determiner or a
#     phase word with "at" stays in the "until" time object; a "between"
#     range, a decimal count or a hedge abbreviation ("approx.") is time to
#     enter and never ends the announced sentence; the auxiliary-led possessed
#     subject shares the three-modifier budget before a consent or refusal
#     verb; a longer modifier run or a time-limit noun follows a named event,
#     while a single-word landmark ("the Louvre") is a travel place; and a
#     generic day noun takes a day part while an ordinal weekday may be
#     abbreviated.
ELEVENTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: clock times, demonstratives and "at" lead-ins.
    *[(f"{_UNTIL_LEAD}{when} received confirmation emails.", "closed")
      for when in ("around 5:30 pm", "about 11:59 pm ET", "around 11:59 pm ET", "just before 5:30", "5:30 pm",
                   "this deadline", "that deadline", "this official entry deadline", "that deadline passed",
                   "late at night", "early at night", "late in the evening", "early in the morning",
                   "around 5 pm", "just before noon")],
    *[(f"{_UNTIL_LEAD}{when}.", OPEN)
      for when in ("around 5:30 pm", "this deadline", "late at night", "late in the evening",
                   "late at night shifts ended", "this minute hand moved", "that day")],
    (f"{_UNTIL_LEAD}about 100 people had entered.", OPEN),
    # Finding 2: "between" ranges, decimal counts and "approx.".
    *[(f"{_WINNERS_LEAD}{predicate}.", OPEN)
      for predicate in ("have between 2 and 3 days to enter", "have between two and three days to enter",
                        "have between 1.5 and 2 hours to enter", "have approx. 24 hours to enter",
                        "have approx 24 hours to enter", "have approximately 24 hours to enter",
                        "have 1.5 hours to enter", "have 2.5 days left to enter",
                        "have about 1.5 days remaining to enter", "have approx. 1.5 hours to enter",
                        "have two to three days to enter")],
    *[(f"{_WINNERS_LEAD}{predicate}.", (OPEN, "winner-result"))
      for predicate in ("have between 2 and 3 days to claim prizes", "have 1.5 hours to claim prizes",
                        "have approx. 24 hours to claim prizes")],
    ("Winners announced on December 2, 2025.", "winner-result"),
    # Finding 3: one modifier budget for direct and auxiliary-led verbs.
    *[(f"{_UNDER_LEAD}{qualifier}.", OPEN)
      for qualifier in ("whose designated legal guardian has refused to consent",
                        "whose adult legal guardian has not consented",
                        "whose adult legal guardian refused to consent",
                        "whose adult legal guardian cannot consent", "whose adult legal guardian will not consent",
                        "whose adult legal guardian can't consent", "whose adult legal guardian did not agree",
                        "whose designated legal parent or guardian has not consented",
                        "whose adult legal guardian has not yet expressly consented",
                        "whose adult legal guardian has withheld consent",
                        "whose adult legal guardian will refuse to consent")],
    *[(f"Contest closed to entrants: Over 50 {qualifier}", "closed")
      for qualifier in ("whose adult legal guardian has not consented received prizes.",
                        "whose designated legal guardian has refused received prizes.",
                        "whose kids attend school have received prizes.",
                        "whose entries qualify will receive prizes.")],
    # Finding 4: longer named-event tails and time-limit nouns; single-word landmarks.
    *[(f"{_WITHIN_LEAD}24 hours of {event}.", "closed")
      for event in ("Stanford University annual new student orientation", "Stanford University application deadline",
                    "Stanford University freshman orientation", "Acme enrollment window",
                    "Acme annual spring open enrollment period",
                    "Stanford University fall graduate student welcome reception",
                    "the Open", "the Finals", "the Draw", "the Contest", "the Giveaway", "the Deadline",
                    "the Oscars", "the Masters", "the Festival", "the Friday", "the Louvre gala",
                    "the Louvre's reopening", "the Kremlin Cup", "the Wall Street deadline",
                    "the Central Park marathon", "the U.S. Open", "the Super Bowl")],
    *[(f"{_WITHIN_LEAD}30 minutes of {place}.", OPEN)
      for place in ("the Louvre", "the Colosseum", "the Parthenon", "the Kremlin", "the Strip", "the Pentagon",
                    "the Acropolis", "the Vatican", "the Alhambra", "the Prado", "the Louvre by car",
                    "the Louvre in Paris", "the Louvre (Paris)", "the Louvre and the Seine",
                    "the Louvre parking lot", "the Eiffel Tower")],
    # Finding 5: day parts after generic day nouns; abbreviated ordinal weekdays.
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("every weekday afternoon", "every weekend morning", "each weekday evening",
                   "the first Fri. of the month", "the first Fri of the month", "the last Mon. of the month",
                   "the 2nd Tues. of each month", "the first Thurs.", "the first Friday of the month",
                   "every Friday afternoon", "every Friday morning", "this Friday evening")],
    *[(f"{_TRAINING_LEAD}testing {what}.", "closed")
      for what in ("every Friday afternoon build", "every weekday afternoon build", "the first Fri. build",
                   "every weekend morning release", "every Friday morning build", "every Friday morning release",
                   "every Friday evening build")],
    # Adversarial review: only listed single-word landmarks are places; a
    # capitalized defined term or event still dates the closure.
    *[(f"{_WITHIN_LEAD}{span} of the {term}.", "closed")
      for span in ("7 days", "2 hours")
      for term in ("Promotion", "Purchase", "Entry", "Inauguration", "Draft", "Prize", "Wedding", "Episode",
                   "Launch")],
    # An affirmative status verb after an auxiliary is the main predicate; a
    # consent verb stretches the subject only under negation, and a refusal
    # verb only before a consent complement.
    *[(f"Contest closed to entrants: Over 50 whose {clause}.", "closed")
      for clause in ("kids attend school were given prizes", "kids attend school have been given prizes",
                     "kids attend school were allowed to claim prizes", "kids attend school have signed releases",
                     "kids attend school have approved the release", "kids attend school have agreed to publicity",
                     "kids attend school have declined prizes", "entries qualify will be granted prizes",
                     "entries qualify will sign releases", "entries qualify must sign releases",
                     "photos went viral were given prizes")],
    *[(f"{_UNDER_LEAD}{qualifier}.", OPEN)
      for qualifier in ("whose adult legal guardian has never signed the consent form",
                        "whose adult legal guardian hasn't consented", "whose adult legal guardian has not given consent",
                        "whose adult legal guardian has formally refused", "whose adult legal guardian has refused")],
    # Unit and hedge abbreviation periods; more range forms.
    *[(f"{_WINNERS_LEAD}{predicate}.", OPEN)
      for predicate in ("have 24 hrs. to enter", "have approx. 24 hrs. to enter", "have ca. 24 hours to enter",
                        "have appr. 24 hours to enter", "have between 1-2 days to enter",
                        "have between 2 & 3 days to enter", "have from 2 to 3 days to enter",
                        "have 30 mins. left to enter")],
    (f"{_WINNERS_LEAD}have 24 hrs. to claim prizes.", (OPEN, "winner-result")),
    ("Winners announced on December 2.2025.", "winner-result"),
    # Second adversarial review: a passive or non-consent negated predicate
    # stays the main predicate; "the Forum" is an event; a physical window is
    # a place unless a scheduling word names the time limit.
    *[(f"Contest closed to entrants: Over 50 whose {clause}.", "closed")
      for clause in ("kids attend school were not given prizes", "kids attend school have not been given prizes",
                     "kids attend school were not allowed to claim prizes", "entries qualify will not be given prizes",
                     "kids attend school did not provide proof", "kids attend school have not signed releases",
                     "kids attend school have refused to claim prizes")],
    (f"{_WITHIN_LEAD}7 days of the Forum in Davos.", "closed"),
    ("Contest closed to entrants within 2 weeks of the Forum.", "closed"),
    (f"{_WITHIN_LEAD}30 minutes of Union Station ticket window.", OPEN),
    ("Contest closed to entrants within 10 minutes of the Apple Store service window.", OPEN),
    (f"{_WITHIN_LEAD}24 hours of Acme registration period.", "closed"),
]

# 17. Review #6214228181: a clock time written in words ("half past five",
#     "5 o'clock") or a named time of day ("midday", "sunset") is the "until"
#     time object; a "between"/"from" range may give each endpoint its own
#     unit, and a unit abbreviation period ("two hrs.", "1 mo.", "18 yrs.,")
#     never ends the sentence before a comma or a lowercase word; a consent
#     object takes up to four modifiers and a present-tense refusal ("refuses
#     to consent") stretches the possessed subject; a title-cased event after
#     an institution head and a hyphenated modifier ("in-person") date the
#     closure, while a multi-word definite landmark ("the London Eye") is a
#     travel place; and an ordinal weekday may take a day part.
TWELFTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: clock times in words and named times of day.
    *[(f"{_UNTIL_LEAD}{when} received confirmation emails.", "closed")
      for when in ("around half past five", "around 5 o'clock", "around midday", "half past 5",
                   "around quarter past six", "around a quarter past six", "a quarter to six",
                   "quarter to six", "ten past five", "twenty to seven", "about twenty-five past 5",
                   "ten minutes past five", "five o'clock", "5 o’clock", "half past five o'clock",
                   "midday", "sunset", "sunrise", "sundown", "nightfall", "daybreak", "around sunset",
                   "around 5:30 pm", "midnight", "noon", "dusk", "dawn")],
    *[(f"{_UNTIL_LEAD}{when}.", OPEN)
      for when in ("around half past five", "around midday", "around 5 o'clock", "quarter to six",
                   "around 50 people had entered", "around ten people had entered", "five people had entered",
                   "half the slots filled", "the quarter ended", "sunset")],
    # Finding 2: per-endpoint range units and abbreviated units with a period.
    *[(f"{_WINNERS_LEAD}{predicate}.", OPEN)
      for predicate in ("have between 45 minutes and 1 hour to enter", "have from 30 minutes to one hour to enter",
                        "have two hrs. to enter", "have between 1 day and 2 days to enter",
                        "have from one hour to two hours to enter", "have between 30 mins. and 1 hr. to enter",
                        "have between 2 and 3 days to enter", "have 2 hr. to enter", "have three mins. to enter",
                        "have 30 min. to enter", "have 2 wks. to enter", "have one wk. to enter",
                        "have 2 mos. to enter", "have 1 mo. to enter", "have 30 secs. to enter",
                        "have 10 sec. left to enter", "have about two hrs. left to enter")],
    *[(f"{_WINNERS_LEAD}{predicate}.", (OPEN, "winner-result"))
      for predicate in ("have between 45 minutes and 1 hour to claim prizes", "have two hrs. to claim prizes",
                        "have from 30 minutes to one hour to claim prizes", "have 1 mo. to claim prizes")],
    # Finding 3: longer consent objects and present-tense refusals.
    *[(f"{_UNDER_LEAD}{qualifier}.", OPEN)
      for qualifier in ("whose adult legal guardian has not given their written parental consent",
                        "whose adult legal guardian has not given prior written parental consent",
                        "whose adult legal guardian has not given signed written parental consent",
                        "whose parent has not given signed written parental consent",
                        "whose adult legal guardian has not provided its express written consent",
                        "whose designated legal guardian refuses to consent",
                        "whose designated legal guardian declines to consent",
                        "whose designated legal guardian withholds consent",
                        "whose designated legal guardian fails to consent",
                        "whose designated legal guardian failed to provide consent",
                        "whose designated legal guardian has failed to consent",
                        "whose designated legal guardian expressly refuses to consent",
                        "whose adult legal guardian has not consented",
                        "whose adult legal guardian cannot provide written parental consent")],
    *[(f"Contest closed to entrants: Over 50 {clause}.", "closed")
      for clause in ("whose kids attend school were given prizes", "whose kids attend school have signed releases",
                     "who entered signed consent forms",
                     "whose designated legal guardian refuses to consent received prizes",
                     "whose legal guardian fails to consent received prizes",
                     "whose adult legal guardian has not given their written parental consent received prizes")],
    # Finding 4: title-cased and hyphenated events after an institution; multi-word landmarks.
    *[(f"{_WITHIN_LEAD}24 hours of {event}.", "closed")
      for event in ("Stanford University New Student Orientation", "Stanford University in-person orientation",
                    "Stanford University Graduation", "Stanford University Spring Commencement",
                    "Stanford University Science Fair", "Lincoln Center Opening Night Gala",
                    "Stanford University first-year orientation", "Stanford University all-star game",
                    "Stanford University annual new student orientation", "Stanford University after-school fair",
                    "the Wall Street deadline", "the Central Park marathon", "the U.S. Open", "the Promotion",
                    "the London Eye fireworks", "the London Eye's reopening")],
    *[(f"Contest closed to entrants within 30 minutes of {place}.", "closed")
      for place in ("the Super Bowl", "the Kremlin Cup", "the Grand Final", "the Final Four", "the Kentucky Derby",
                    "the World Series", "the Boston Marathon", "the Met Gala", "the Black Friday Sale",
                    "the Golden Globes", "the Kennedy Center Honors", "the Stanley Cup Final", "the Main Event",
                    "the Grand Opening", "the Big Reveal", "the New Year", "the Daytona 500")],
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("the London Eye", "the Sydney Opera House", "the Space Needle", "the CN Tower", "the Arch",
                    "the Needle", "the Eye", "the Golden Gate", "the Trevi Fountain", "the Taj Mahal",
                    "the Brandenburg Gate", "the London Eye in London", "the London Eye by car",
                    "the Louvre", "the Eiffel Tower", "Breckenridge Summit", "Paris Expo",
                    "Stanford University", "Stanford University Medical Center", "Stanford University Bookstore")],
    # Finding 5: day parts after ordinal weekdays.
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("the first Friday afternoon of each month", "the first Fri. afternoon of each month",
                   "the first Fri. of the month", "the first Friday afternoon", "the last Monday morning of the month",
                   "the 2nd Tues. evening in March", "the last weekday evening of the month")],
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("Testing the first Friday afternoon build", "Testing the first Fri. afternoon build",
                   "Testing the first Friday afternoon builds of each month", "Testing the first Friday night release")],
    # Finding 6: a unit abbreviation period before a comma or lowercase word.
    *[(f"Contest closed to entrants, {fragment}", "closed")
      for fragment in ("at least 18 yrs., winners notified.", "at least 18 yr., winners notified.",
                       "at least 18 yrs, winners notified.", "at least 18 mos., winners notified.")],
    *[(f"Contest closed to entrants, {fragment}", OPEN)
      for fragment in ("at least 18 yrs.", "At least 18 years (proof of age required).",
                       "at least 18 yrs. Winners notified.")],
    # Adversarial review: a capitalized defined term or schedule word stays an
    # event; "MO" alone is the Missouri code; a count range in words stays a
    # counted clause; a titled event word before another name word is a
    # place modifier; a restriction after the bound's comma keeps it open.
    *[(f"{_WITHIN_LEAD}24 hours of the {term}.", "closed")
      for term in ("Drawing Date", "Promotion End Date", "Sweepstakes End Date", "Random Drawing Date",
                   "Entry Deadline Date", "Kickoff Date", "Start Date", "Contest End", "Claim Period End",
                   "Promotion Start", "Official Start", "Winner Selection", "Winner Notification",
                   "Prize Notification", "Prize Fulfillment", "Nintendo Direct", "Holiday Special",
                   "Easter Egg Hunt", "World Cup Qualifier", "Solar Eclipse", "Winter Solstice")],
    *[(f"Contest closed to entrants{where}", OPEN)
      for where in (" within MO.", " within MO and KS.", ", within MO only.", ", within MO, KS and NE.",
                    " within Mo.", " within 30 minutes of Kennedy Space Center Launch Pad.",
                    " within 30 minutes of Mercy Hospital Gala Ballroom.")],
    (f"{_WINNERS_LEAD}have between 2 mos. and 3 mos. to enter.", OPEN),
    *[(f"{_UNTIL_LEAD}{clause}.", OPEN)
      for clause in ("ten to twelve people had entered", "five to ten winners were drawn",
                     "around ten to twelve people had entered")],
    *[(f"{_UNTIL_LEAD}{clause}.", "closed")
      for clause in ("ten to twelve received prizes", "ten to twelve pm received prizes")],
    *[(f"Contest closed to entrants, {fragment}", OPEN)
      for fragment in ("at least 18 yrs., US residents only.", "at least 18 yrs., residents of Canada only.",
                       "at least 18 yrs., with parental consent.", "at least 18 yrs, US residents only.",
                       "at least 18 years, US residents only.")],
    ("Contest closed to entrants, at least 18 yrs., winners notified only by email.", "closed"),
    # Second adversarial review: after a year unit and a comma the bound
    # holds unless a main predicate follows; a sequence, schedule or release
    # word, an acronym or a Roman numeral keeps a capitalized name an event.
    *[(f"Contest closed to entrants, at least {fragment}", OPEN)
      for fragment in ("21 yrs., void where prohibited.", "18 yrs., US residents.", "18 yrs., legal US residents.",
                       "18 yrs., no purchase necessary.", "18 yrs., ID required.",
                       "18 yrs., parental consent required.", "18 yrs., see official rules.",
                       "18 yrs., one entry per person.")],
    *[(f"Contest closed to entrants, at least {fragment}", "closed")
      for fragment in ("18 years, winners notified by mail only.", "18 years, who entered received prizes.",
                       "18 yrs, who entered received prizes.", "18 years, from 12 countries took part.",
                       "18 years, with prizes awarded.")],
    *[(f"Contest closed to entrants within 30 minutes of {term}.", "closed")
      for term in ("the Super Bowl LX", "the Home Opener", "the Season Opener", "the First Pitch",
                   "the Opening Bell", "the Final Whistle", "the Final Buzzer", "the Second Half", "the Last Call",
                   "the Open Beta", "the Early Access", "the Beta Test", "the Season Reset",
                   "the Server Maintenance", "the Weekly Restock", "the Apple WWDC", "the Royal Wedding",
                   "the Grand National", "the March Madness", "the Blood Moon",
                   "the Gamescom Opening Night Live")],
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("the Hollywood Sign", "the Bay Area", "the Magic Kingdom", "the Jersey Shore",
                    "the Upper East Side")],
]

# 18. Review #6214807195: a performance, sale or spectacle ("the Christmas Tree
#     Lighting", "the Spring Musical", "the VIP Pre-Sale") dates the closure
#     while a plural landmark head with an "of" name ("the Houses of
#     Parliament") is a place; a dotted or spoken clock time ("5:30 p.m.
#     (ET)", "six pm") is the "until" object on the closure path too; a
#     possessive opens a refusal or consent object ("withheld their consent",
#     "given his signed parental consent"); a unit modifier before an
#     abbreviated unit ("24 business hrs.") and an unprefixed mixed-unit range
#     ("45 minutes to one hour") are time to enter; after an age bound a
#     contest subject with a "by" participle ("winners informed by email") or
#     a closure clause ("with immediate effect") closes; and coordinated
#     ordinals and a bare "day" with its period are schedules.
THIRTEENTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: event nouns and hyphenated compounds; "the <PlaceHead>s of <Name>" landmarks.
    *[(f"{_WITHIN_LEAD}30 minutes of the {event}.", "closed")
      for event in ("Christmas Tree Lighting", "Spring Musical", "VIP Pre-Sale", "VIP Presale", "Fan Pre-Sale",
                    "New Student Mixer", "Candlelight Vigil", "Holiday Fireworks", "Opening Night Performance",
                    "Spring Ballet", "Senior Recital", "Film Screening", "Sunday Matinee", "Peace Rally",
                    "Pride March", "New Year Countdown", "Award Ceremony", "Student Showcase", "Passion Play",
                    "Houses of Parliament reopening", "Houses of Parliament's anniversary gala",
                    "Golden Globes", "Super Bowl")],
    *[(f"{_WITHIN_LEAD}30 minutes of {place}.", OPEN)
      for place in ("the Houses of Parliament", "the Cliffs of Moher", "the Halls of Ivy", "the Gardens of Versailles",
                    "the Falls of Clyde", "the Houses of Parliament in London", "the London Eye", "the Louvre",
                    "the Eiffel Tower", "the Twin Towers", "the Sydney Opera House", "the Golden Gate")],
    # Finding 2: dotted clock abbreviations and spoken hours with am/pm.
    *[(f"{_UNTIL_LEAD}{when} received confirmation emails.", "closed")
      for when in ("around 5:30 p.m. (ET)", "around six pm", "around 5:30 pm (ET)", "around ten a.m. ET",
                   "around 5 p.m.,", "around twelve p.m. (ET)", "six pm", "5 p.m. (PT)")],
    *[(f"{_UNTIL_LEAD}{clause}.", OPEN)
      for clause in ("around six", "around six pm", "around six people had entered")],
    ("Contest closed to entrants, under 18 until 5 p.m. Thanks.", OPEN),
    # Finding 3: possessives and modifiers in refusal and consent objects.
    *[(f"{_UNDER_LEAD}whose adult legal guardian {verb}.", OPEN)
      for verb in ("has withheld their consent", "has not given his signed parental consent",
                   "has withheld consent", "has not given their signed parental consent",
                   "has withheld his written consent", "has refused their parental permission",
                   "has not given her signed consent", "has not provided my written approval",
                   "withholds their consent")],
    *[(f"Contest closed to entrants: Over 50 {clause}.", "closed")
      for clause in ("whose kids attend school were given prizes", "whose kids attend school have signed releases",
                     "whose kids attend school have declined prizes",
                     "whose kids attend school were given their prizes", "who entered gave their signed releases")],
    # Finding 4: a modifier before an abbreviated unit; unprefixed mixed-unit ranges.
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("24 business hrs.", "45 minutes to one hour", "24 hrs.", "24 business hours",
                   "between 45 minutes and 1 hour", "24 working hrs.", "two business hrs. left",
                   "30 minutes to 2 hours", "30 mins. - 1 hr.", "one hour or two hours", "1 day to 2 days")],
    *[(f"{_WINNERS_LEAD}have {span} to claim prizes.", (OPEN, "winner-result"))
      for span in ("45 minutes to one hour", "24 business hrs.")],
    *[(f"{_WITHIN_LEAD}{span}.", "closed") for span in ("30 minutes to one hour", "45 minutes to 1 hour")],
    # Finding 5: completed "by" updates and closure clauses after an age bound.
    *[(f"Contest closed to entrants, at least 18 years, {rest}.", "closed")
      for rest in ("winners informed by email", "with immediate effect", "winners notified by email",
                   "effective immediately", "winners contacted by phone", "winners selected by random draw",
                   "results posted by the sponsor", "winners advised by phone")],
    ("Contest closed to entrants, effective immediately.", "closed"),
    *[(f"Contest closed to entrants, at least 18 years, {rest}.", OPEN)
      for rest in ("US residents only", "with parental consent", "employees affected by the ban",
                   "entrants referred by a member", "entrants nominated by a teacher",
                   "entrants represented by an agent", "with entries countersigned by a guardian",
                   "entries countersigned by a guardian")],
    # Adversarial review: only a result subject with a notice participle is
    # a completed "by" update; a venue company stays a place; a plural
    # landmark head counts only as "the <Heads> of <Name>".
    *[(f"Contest closed to entrants{rest}.", OPEN)
      for rest in (", under 18 who submit entries approved by a parent",
                   ": Over 50 who submit entries countersigned by a guardian")],
    *[(f"{_WITHIN_LEAD}30 minutes of the {place}.", OPEN)
      for place in ("Vienna State Opera", "Paris Opera", "Metropolitan Opera", "Bolshoi Ballet",
                    "Moulin Rouge Cabaret", "Caves of Nerja", "Gardens of the Alhambra")],
    *[(f"{_WITHIN_LEAD}30 minutes of the {event}.", "closed")
      for event in ("Spring Opera", "Holiday Ballet", "Student Cabaret", "Long Night of Museums",
                    "Festival of Lakes", "Tour of Castles", "Battle of the Bridges", "Running of the Rapids",
                    "Festival of Temples", "Festival of Springs", "Halls of Fame Induction", "Open Houses",
                    "Haunted Houses", "Houses of Parliament Reopening")],
    *[(f"{_UNDER_LEAD}whose adult legal guardian has not given {whose} consent.", OPEN)
      for whose in ("his or her", "his/her", "his or her signed", "his/her signed")],
    # Second adversarial review: a season-led performance word must end the
    # name; a plural landmark name ending in an edition is an event; a result
    # subject after a clause's own verb is a predicate noun.
    *[(f"{_WITHIN_LEAD}30 minutes of the {place}.", OPEN)
      for place in ("Youth Ballet Academy", "Summer Opera Theatre", "Junior Ballet School", "School Ballet Studio",
                    "Free Cabaret Club")],
    *[(f"{_WITHIN_LEAD}30 minutes of the {event}.", "closed")
      for event in ("Gates of Fire III", "Pillars of Eternity II", "Halls of Valor AMA")],
    *[(f"Contest closed to entrants: Over 50 {clause}.", OPEN)
      for clause in ("who are past winners verified by the sponsor", "who were prize winners determined by lottery")],
    ("Contest closed to entrants, at least 18 years, the winners informed by email.", "closed"),
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("the first and the third Friday of each month", "the first day of each semester")],
    # Finding 6: coordinated ordinals and a bare "day" with its period.
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("the first and third Friday of each month", "the first day of each month",
                   "the first business day of each month", "the 1st and 15th day of each month",
                   "the first, third and fifth Monday of the month", "the last day of the month",
                   "the first working day of each month", "the first and third Friday afternoon of each month",
                   "the second and fourth Fridays")],
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("Testing the first Friday afternoon build", "Testing the first and third Friday builds",
                   "Testing the first day build", "Testing the first day",
                   "Testing the first day of school builds")],
]

# 19. Review #6215150820: the final period of a dotted clock time still ends
#     the sentence before a new capitalized one ("until 5 p.m. Adults can
#     still enter"), and spoken minutes with am/pm are a clock time ("six
#     thirty pm"); every shared event noun ("the Homecoming Dance") dates the
#     closure while a singular place head with an "of" name ("the District of
#     Columbia") is a place; a withholding verb opens a consent object ("has
#     withheld his signed consent"); a range connector and a written count
#     keep an abbreviated unit inside the sentence ("30 mins. - one hour",
#     "30 mins. & 1 hr."); a result subject keeps its determiner, count and
#     adverb ("the five winners", "winners already informed by email"); and a
#     calendar span after an ordinal is a schedule ("the first week of each
#     month", "the first day of the school year").
_EVENT_NOUNS = (
    "Dance", "Prom", "Ball", "Banquet", "Party", "Mixer", "Reunion", "Rally", "Ceremony", "Parade",
    "Festival", "Gala", "Concert", "Show", "Tournament", "Marathon", "Race", "Walk", "Run", "Expo", "Fair",
    "Summit", "Forum", "Conference", "Convention", "Symposium", "Workshop", "Seminar", "Briefing",
    "Orientation", "Graduation", "Commencement", "Induction", "Premiere", "Opening", "Closing", "Finale",
    "Kickoff", "Launch", "Release", "Drop", "Sale", "Auction", "Showcase", "Lighting", "Musical", "Recital",
    "Screening", "Matinee", "Performance", "Vigil", "Fireworks", "Countdown")
_SINGULAR_PLACE_HEADS = (
    "District", "City", "Town", "Village", "County", "Province", "Territory", "Commonwealth",
    "Republic", "Kingdom", "Isle", "Island", "Bay", "Gulf", "Strait", "Cape", "Port", "Bridge", "Tower",
    "Palace", "Castle", "Cathedral", "Basilica", "Temple", "Shrine", "Museum", "Library", "University",
    "College", "School", "Institute", "Hospital", "Center", "Hall", "House", "Arch", "Wall", "Gate", "Square",
    "Park", "Garden")
_SENIOR_LEAD = "Contest closed to entrants, at least 18 years, "
FOURTEENTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: a dotted clock's final period before a new sentence; spoken minutes.
    *[(f"{_UNDER_LEAD}until {when} Adults can still enter.", OPEN)
      for when in ("5 p.m.", "5 a.m.", "10:30 p.m.", "six p.m.", "5 pm.")],
    *[(f"{_UNDER_LEAD}until 5 p.m.{rest}", OPEN)
      for rest in (" Winners were notified.", " ET.", ", thanks.", " tomorrow.")],
    ("Contest closed to entrants until 5 p.m. Adults can still enter.", "closed"),
    ("Contest closed to entrants from the U.S. and Canada.", OPEN),
    *[(f"{_UNTIL_LEAD}around {when} received confirmation emails.", "closed")
      for when in ("six thirty pm", "six-thirty pm", "ten fifteen a.m.", "four forty-five pm",
                   "nine oh five pm", "six pm", "5:30 p.m. (ET)", "eleven fifty-nine p.m.")],
    (f"{_UNTIL_LEAD}ten fifteen p.m. received confirmation emails.", "closed"),
    *[(f"{_UNTIL_LEAD}around {clause}.", OPEN)
      for clause in ("six thirty pm", "six thirty people had entered", "six forty-five pm")],
    # Finding 2: shared event nouns; singular place heads with an "of" name.
    *[(f"{_WITHIN_LEAD}30 minutes of the Spring {event}.", "closed") for event in _EVENT_NOUNS],
    *[(f"{_WITHIN_LEAD}30 minutes of the {event}.", "closed")
      for event in ("Homecoming Dance", "school prom", "Senior Prom", "Awards Banquet", "Hall of Fame Induction",
                    "State of the Union", "Festival of Lights", "Battle of Britain", "District of Columbia Marathon",
                    "Royal Exhibition", "Museum of Modern Art's annual gala")],
    *[(f"{_WITHIN_LEAD}30 minutes of the {head} of Avalon.", OPEN) for head in _SINGULAR_PLACE_HEADS],
    *[(f"{_WITHIN_LEAD}30 minutes of the {head} of Avalon.", "closed")
      for head in ("Festival", "Concert", "Night", "Day", "Week", "Tournament", "Game", "Battle", "Celebration")],
    *[(f"{_WITHIN_LEAD}30 minutes of {place}.", OPEN)
      for place in ("the District of Columbia", "the District of Columbia, Maryland and Virginia",
                    "the University of California, Los Angeles", "the Palace of Westminster", "the Isle of Skye",
                    "the Statue of Liberty", "the Hall of Fame", "the Museum of Modern Art", "the Upper East Side",
                    "the Houses of Parliament", "the London Eye")],
    ("Contest closed to entrants within 30 minutes of the District of Columbia.", OPEN),
    # Finding 3: withholding verbs open a consent object.
    *[(f"{_UNDER_LEAD}whose adult legal guardian {verb}.", OPEN)
      for verb in ("has withheld his signed consent", "has withheld her signed consent",
                   "has withheld their signed consent", "has refused his signed consent",
                   "has declined her signed consent", "has denied his signed consent",
                   "has revoked his signed consent", "lacks his signed consent", "has omitted his signed consent",
                   "withheld his signed consent", "has not given his signed parental consent",
                   "has declined consent")],
    *[(f"Contest closed to entrants: Over 50 {clause}.", "closed")
      for clause in ("whose kids attend school were given prizes", "whose kids attend school have signed releases",
                     "who entered have signed releases", "who entered declined signed prizes")],
    # Finding 4: a range connector and a written count after an abbreviated unit.
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("30 mins. - one hour", "between 30 mins. & 1 hr.", "between 30 mins. and 1 hr.",
                   "30 mins. to one hour", "30 mins. - two hours", "between 30 mins. & one hr.",
                   "30 mins. \u2013 one hour", "30 mins. - an hour", "30 mins. - 1 hour", "24 business hrs.")],
    *[(f"{_WINNERS_LEAD}have {span} to claim prizes.", (OPEN, "winner-result"))
      for span in ("30 mins. - one hour", "between 30 mins. & 1 hr.", "30 mins. - 1 hour", "24 business hrs.")],
    # Finding 5: a result subject with a determiner, count, modifier or adverb.
    *[(f"{_SENIOR_LEAD}{rest}.", "closed")
      for rest in ("winners already informed by email", "the five winners informed by email",
                   "all 10 winners notified by email", "the lucky winners now informed by email",
                   "grand prize winners informed by email", "selected winners informed by email",
                   "winners informed by email", "winners all notified by email",
                   "the 10 winners already contacted by phone", "the selected winners informed by email")],
    *[(f"{_SENIOR_LEAD}{rest}.", OPEN)
      for rest in ("entrants referred by a member", "the five entrants referred by a member",
                   "entrants already referred by a member")],
    ("Contest closed to entrants: Over 50 who are past winners already verified by the sponsor.", OPEN),
    # Finding 6: a calendar span after an ordinal, with its period.
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("the first day of the school year", "the first week of each month",
                   "the second quarter of the fiscal year", "the first day of each semester",
                   "the last week of each month", "the first month of each quarter",
                   "the first day of the fiscal year", "the last day of the pay period",
                   "the first business week of each quarter", "the last week of the billing cycle",
                   "the second quarter of each fiscal year")],
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("Testing the first Friday afternoon build", "Testing the first week build",
                   "Testing the first week of builds", "Testing the second quarter results",
                   "Testing the first month")],
    # Adversarial review: a weekday, month or time zone name after a dotted
    # clock continues the clause; every "State of the ..." is an address; a
    # one-word "of" name is the landmark's own; a singular head may take a
    # plural name; a capitalized event after a place's "of" name dates the
    # closure; a double hyphen or an em dash joins a range too.
    *[(f"{_UNTIL_LEAD}{when} received confirmation emails.", "closed")
      for when in ("5 p.m. Friday", "5 p.m. Eastern", "5 p.m. Pacific Time", "5 p.m. December 3", "5 p.m. Dec. 3",
                   "5:30 p.m. Friday", "six p.m. Friday")],
    *[(f"Contest closed to entrants{rest} were notified.", "closed")
      for rest in (": Over 50 who entered before 10 a.m. Eastern Standard Time",
                   ", under 18 who entered after 9 a.m. Monday")],
    (f"{_UNDER_LEAD}until 5 p.m. Friday.", OPEN),
    *[(f"{_WITHIN_LEAD}30 minutes of the State of {name}.", "closed")
      for name in ("the Nation", "the City", "the State", "the Industry", "the Word", "the Map", "Origin")],
    *[(f"{_WITHIN_LEAD}30 minutes of the {place}.", OPEN)
      for place in ("Strong National Museum of Play", "House of Dance", "State of Texas",
                    "Commonwealth of Massachusetts", "Republic of Cyprus", "County of Los Angeles",
                    "Port of Los Angeles", "Cape of Storms", "Republic of the Philippines", "University of Michigan",
                    "University of Michigan Hospital", "City of New York", "University of Michigan Stadium")],
    *[(f"{_WITHIN_LEAD}30 minutes of the {event}.", "closed")
      for event in ("City of New York Marathon", "University of Michigan Commencement", "Museum of Modern Art Gala",
                    "Museum of Avalon Marathon", "State of Avalon", "State of Unreal", "State of Gaming",
                    "State of Decay", "State of Emergency", "State of Mind")],
    *[(f"{_WITHIN_LEAD}30 minutes of the {place}.", OPEN)
      for place in ("City of Seattle Boat Launch", "City of San Antonio River Walk", "Town of Vail Ski Run",
                    "City of Toronto Four Seasons", "Museum of Video Games",
                    "State of New York", "State of Rhode Island")],
    *[(f"{_UNTIL_LEAD}{when} received confirmation emails.", "closed")
      for when in ("11:59 p.m. New Year's Eve", "5 p.m. Christmas Eve", "5 p.m. Labor Day", "5 p.m. Thanksgiving Day",
                   "5 p.m. Japan Standard Time", "5 p.m. British Summer Time", "5 p.m. U.K. time", "5 p.m. Noon",
                   "5 p.m. Today")],
    *[(f"{_UNDER_LEAD}until 5 p.m. {rest}", OPEN)
      for rest in ("Adults can still enter.", "March entrants can still enter.", "Today is the last day.")],
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("30 mins. -- one hour", "30 mins.\u2014one hour", "30 mins. \u2014 one hour",
                   "30\u201460 minutes", "30--60 minutes", "between 30 mins. -- 1 hr.")],
    ("Contest closed to entrants: Over 50 who waited 30 mins. -- one hour received confirmation emails.", "closed"),
]

# 20. Review #6215504075: a dash before a second clock keeps a dotted clock
#     inside the sentence ("5:30 p.m. - 6:00 p.m. received") and a spoken
#     minute before a dotted meridiem is a clock whose final period still ends
#     the sentence ("six thirty p.m. Adults can still enter"); a capitalized
#     name ending in an edition numeral ("Super Bowl LX") is an event, a
#     definite district or region ("the Bronx") a place, and an abbreviated
#     unit keeps its period before a travel "of" ("30 mins. of our store"); a
#     qualified signed document ("a parental waiver") and a modified consent
#     object ("his prior signed consent") belong to the possessed phrase; a
#     decimal range takes a written endpoint ("1.5 to two hours"); result
#     subjects include recipients, champions and medalists, after "each" or
#     "every" too; and a calendar day or a compound unit ("each pay period")
#     is a schedule.
FIFTEENTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: dotted clock ranges and spoken minutes before a new sentence.
    *[(f"{_UNTIL_LEAD}{span} received confirmation emails.", "closed")
      for span in ("5:30 p.m. - 6:00 p.m.", "5:30 pm - 6:00 pm", "5:30 p.m. \u2013 6:00 p.m.",
                   "5:30 p.m. \u2014 6 p.m.", "5:30 p.m. -- six p.m.", "5:30 p.m. to 6:00 p.m.",
                   "5 p.m.-6 p.m.", "11 a.m. - noon", "six thirty p.m.", "six thirty p.m. Friday")],
    ("Contest closed to entrants: Over 50 who waited from 5 p.m. through 6 p.m. received confirmation emails.",
     "closed"),
    *[(f"{_UNDER_LEAD}until {when} Adults can still enter.", OPEN)
      for when in ("six thirty p.m.", "six thirty a.m.", "four forty-five p.m.", "ten fifteen p.m.",
                   "nine oh five p.m.", "eleven fifty-nine p.m.", "seven twenty p.m.", "5 p.m.", "six p.m.")],
    (f"{_UNDER_LEAD}until 5 p.m. - Adults can still enter.", OPEN),
    (f"{_UNDER_LEAD}until 5:30 p.m. - 6:00 p.m. today.", OPEN),
    # Finding 2: edition numerals, definite districts and regions, dotted units.
    *[(f"{_WITHIN_LEAD}30 minutes of {event}.", "closed")
      for event in ("Super Bowl LX", "WrestleMania XL", "the Super Bowl LX", "Super Bowl LX kickoff",
                    "Super Bowl 2030", "Super Bowl", "Black Friday", "the Bronx Marathon", "the Homecoming Dance")],
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("the Bronx", "the Loop", "the Mission", "the Castro", "the Heights", "the Marina",
                    "the Valley", "the Keys", "the Hamptons", "the Berkshires", "the Catskills", "the Rockies",
                    "the Smokies", "the Everglades", "the Bay", "the Strip", "the Hague", "the Strand",
                    "the Midlands", "the Cotswolds", "the Highlands", "Sunderland", "Superior", "Building C",
                    "the District of Columbia", "our store")],
    (f"{_WITHIN_LEAD}30 minutes of the Bronx.", OPEN),
    *[(f"Contest closed to entrants within {span} {rest}.", OPEN)
      for span, rest in (("30 mins.", "of our store"), ("30 min.", "of our store"), ("2 hrs.", "of our store"),
                         ("1 hr.", "of the venue"), ("30 mins.", "from our store"), ("30 mi.", "of our store"),
                         ("30 km.", "of our store"))],
    *[(f"Contest closed to entrants within 30 mins.{rest}", "closed")
      for rest in (" of the draw.", "", " Of course winners were notified.")],
    # Finding 3: qualified signed documents and modified consent objects.
    *[(f"{_UNDER_LEAD}whose adult legal guardian {clause}.", OPEN)
      for clause in ("has not signed a parental waiver", "has not signed the liability release",
                     "has not signed a permission slip", "has not signed a parental consent form",
                     "has not signed the release form", "has never signed an eligibility waiver",
                     "has not signed their entry agreement", "has withheld his prior signed consent",
                     "has withheld her prior written signed consent", "has withheld his prior written consent",
                     "has withheld his express signed permission", "has not given his prior signed consent",
                     "has withheld his signed consent")],
    (f"{_UNDER_LEAD}whose parent did not sign a parental waiver.", OPEN),
    *[(f"Contest closed to entrants: Over 50 who entered {clause}.", "closed")
      for clause in ("have signed releases", "have not signed releases", "have signed parental waivers",
                     "signed prior consent forms", "declined prior signed prizes")],
    # Finding 4: a decimal range with a written endpoint.
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("1.5 to two hours", "between 1.5 and two hours", "1.5 - two hours", "2.5 to three days",
                   "1.5 or two hours", "1.5 to 2 hours", "between 1.5 and 2 hours", "1.5 hours",
                   "30 mins. - one hour")],
    *[(f"{_WINNERS_LEAD}have {span} to claim prizes.", (OPEN, "winner-result"))
      for span in ("1.5 to two hours", "between 1.5 and two hours", "1.5 to 2 hours")],
    # Finding 5: result subjects and distributive leads after a bound comma.
    *[(f"{_SENIOR_LEAD}{rest}.", "closed")
      for rest in ("prize recipients informed by email", "each winner informed by email",
                   "each recipient informed by email", "every winner notified by email",
                   "the champions informed by email", "all prize recipients informed by email",
                   "awardees informed by email", "both winners informed by email", "honorees informed by email",
                   "selected winners informed by email", "medalists notified by phone",
                   "the victors informed by email", "the five winners informed by email")],
    *[(f"{_SENIOR_LEAD}{rest}.", OPEN)
      for rest in ("entrants referred by a member", "each entrant referred by a member",
                   "recipients referred by a member")],
    # Finding 6: calendar days and compound recurring periods.
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("the first calendar day of each month", "each pay period", "every pay period",
                   "each billing cycle", "each work week", "each fiscal year", "each calendar day",
                   "the first business day of each month", "the last calendar day of the quarter",
                   "the first week of each pay period", "the first day of the school year",
                   "the first week of each month")],
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("Testing the first Friday afternoon build", "Testing each pay period build",
                   "Testing each billing cycle report", "Testing the first calendar day build",
                   "Testing each build")],
    # Adversarial review: an edition numeral is well formed, never a region
    # code, and ends the name; a dash continues a dotted clock only before a
    # second clock time; a decimal may take three fraction digits.
    *[(f"{_WITHIN_LEAD}{span} of {place}.", OPEN)
      for span, place in (("30 minutes", "Springfield IL"), ("2 hours", "Chicago IL"), ("an hour", "Chicago IL"),
                          ("30 minutes", "Peoria IL only"), ("30 minutes", "King Charles III Stadium"),
                          ("30 minutes", "Louis XIV Park"), ("30 minutes", "Henry VIII Park"),
                          ("30 minutes", "Pope John XXIII High School"), ("30 minutes", "St. Thomas VI"),
                          ("30 minutes", "Terminal II"), ("30 minutes", "Building IV"), ("30 minutes", "Lot XI"))],
    (f"{_WITHIN_LEAD}30 minutes of WrestleMania XL, thanks all.", "closed"),
    *[(f"{_UNDER_LEAD}until 6 p.m. {rest}", OPEN)
      for rest in ("- 3 days left for adults to enter!", "\u2014 10 adults can still enter.")],
    *[(f"{_UNTIL_LEAD}5:30 p.m. - {end} received confirmation emails.", "closed")
      for end in ("6:00", "six thirty p.m.", "midnight", "12 noon", "twelve noon")],
    (f"{_WINNERS_LEAD}have 1.125 hours to enter.", OPEN),
]

# 16. Review #6216079877: a dated second clock of a range; a time zone only
#     for a real zone abbreviation; Arabic event editions and possessive
#     abbreviated units; one consent object for refusal and signing; one
#     counted unit list for the calendar reader; a partitive result subject;
#     counted compound periods.
SIXTEENTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: a weekday or date before the second clock of a range, and
    # only a real time-zone abbreviation continues a dotted clock.
    *[(f"{_UNTIL_LEAD}{span} received confirmation emails.", "closed")
      for span in ("Monday 9:00 a.m. - Friday 5:00 p.m.", "9:00 a.m. - Friday 5:00 p.m.",
                   "Monday 9:00 a.m. \u2013 Fri. 5 p.m.", "Monday 9:00 a.m. - Friday, Jan. 3 5:00 p.m.",
                   "9:00 a.m. - Jan 3 5:00 p.m.", "9:00 a.m. - January 3rd at 5 p.m.",
                   "Monday 9:00 am - Friday 5:00 pm", "Monday 9 a.m. - Friday noon", "5 p.m. ET",
                   "5 p.m. EST", "5 p.m. PDT", "5 p.m. GMT", "5 p.m. AEST", "5 p.m. SGT", "5 p.m. HKT",
                   "5 p.m. KST", "5 p.m. NZDT", "Monday 9:00 a.m. - Friday at 5:00 p.m.",
                   "9:00 a.m. - December 3, 2025 5:00 p.m.", "9:00 a.m. - 3 December 5:00 p.m.",
                   "9:00 a.m. - 12/3 5:00 p.m.")],
    *[(f"{_UNDER_LEAD}until 5 p.m. {rest}", OPEN)
      for rest in ("US residents can still enter.", "UK residents can still enter.", "EU residents can still enter.",
                   "NY residents can still enter.", "UT residents can still enter.", "Adults can still enter.",
                   "- Friday adults can still enter.", "- 3 adults can still enter.")],
    # Finding 2: Arabic event editions; numbered places; possessive units.
    *[(f"{_WITHIN_LEAD}30 minutes of {event}.", "closed")
      for event in ("WrestleMania 40", "UFC 300", "E3 2025", "CES 2026", "Comic-Con 2025", "WrestleMania XL",
                    "WrestleMania 40, thanks all")],
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("Terminal 2", "Gate 5", "Pier 39", "Route 66", "Highway 101", "Exit 42", "Platform 9",
                    "Area 51", "District 9", "Ward 4", "Building 3", "Room 101", "Suite 200", "Lot 4",
                    "Springfield IL 62701", "Sunderland", "Wrexham")],
    *[(f"Contest closed to entrants within {span} {rest} of our store.", OPEN)
      for span, rest in (("1 hr.'s", "drive"), ("1 hr.\u2019s", "drive"), ("30 min.'s", "walk"),
                         ("2 hrs.'", "drive"), ("30 mins.'", "walk"), ("1 hr.'s", "trip"),
                         ("1 hr.'s", "commute"), ("1 hr.'s", "flight"), ("30 mi.'s", "distance"),
                         ("1 hour's", "drive"))],
    ("Contest closed to entrants within 30 mins. of our store.", OPEN),
    # Adversarial review: an Arabic edition needs a brand-shaped name; after a
    # plain name the number is a postcode, district, address or numbered place.
    *[(f"{_WITHIN_LEAD}30 minutes of {event}.", "closed")
      for event in ("WrestleMania 41", "TwitchCon 2025", "San Diego Comic-Con 2025")],
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("Sydney 2000", "Vienna 1010", "Brisbane QLD 4000", "Dublin 2", "Hauptstrasse 5",
                    "Regal Cinemas 16", "Gigafactory 1", "Mile Marker 42", "Stage 2")],
    *[(f"Contest closed to entrants within {rest}", "closed")
      for rest in ("1 hr.'s time.", "2 hrs. Our store opens soon.")],
    # Finding 3: refusal and negated signing share one consent object.
    *[(f"{_UNDER_LEAD}whose adult legal guardian {clause}.", OPEN)
      for clause in ("has withheld a parental waiver", "has withheld the liability release",
                     "has withheld their signed parental waiver", "has declined the consent form",
                     "refuses a parental waiver", "has refused a permission slip", "has not signed a parental waiver",
                     "has not returned a parental waiver", "has not completed the consent form")],
    *[(f"Contest closed to entrants: Over 50 who entered {clause}.", "closed")
      for clause in ("have signed releases", "have declined prizes", "have declined waivers",
                     "have not returned prizes", "have returned releases")],
    # Finding 4: abbreviated counted units in the calendar reader.
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("1.5 to two mos.", "1.5 to 2 mos.", "1.5 mos.", "1.5 mo.", "between 1.5 and two mos.",
                   "1.5 - two mos.", "1.5 to two wks.", "1.5 to two hrs.", "1.5 to two mins.", "1.5 to two yrs.",
                   "1.5 to two secs.", "between 2 mos. and 3 mos.", "1.5 to two hours", "1.5 to two mths.",
                   "2 mths.", "2 qtrs.")],
    # Finding 5: a partitive result subject.
    *[(f"{_SENIOR_LEAD}{rest}.", "closed")
      for rest in ("each of the winners informed by email", "all of our winners informed by email",
                   "two of the finalists informed by email", "both of the winners notified by phone",
                   "several of the recipients informed by email", "3 of the winners informed by email",
                   "each of the 10 winners informed by email", "each winner informed by email")],
    *[(f"{_SENIOR_LEAD}{rest}.", OPEN)
      for rest in ("entrants referred by a member", "each of the entrants referred by a member",
                   "most of the entrants referred by a member", "the residents of winners informed by email")],
    # Finding 6: counted compound periods.
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("every two pay periods", "every 2 billing cycles", "every two billing periods",
                   "every 2 payroll cycles", "every two work weeks", "every two business weeks",
                   "every two fiscal years", "every two school years", "every two calendar years",
                   "every two academic years", "every two tax years", "every three business days",
                   "every two working days", "every two work days", "every two calendar days",
                   "every pay period", "every two weeks")],
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("Testing this pay period build", "Testing every two pay period builds", "Testing every two builds")],    # Second adversarial review: a zone ending in "T" continues a clock, a
    # shouted word or state code does not; accented names are places; a Mc
    # surname is no brand; longer partitive leads; more consent verbs.
    *[(f"{_UNTIL_LEAD}5 p.m. {zone} received confirmation emails.", "closed")
      for zone in ("AET", "MYT", "IDT", "NZT", "GST", "IRST", "CLT", "EAT", "SST")],
    *[(f"{_UNDER_LEAD}until 5 p.m. {code} residents can still enter.", OPEN)
      for code in ("VT", "ACT", "NOT", "NYC")],
    *[(f"Contest closed to entrants, within 30 minutes of {place}.", OPEN)
      for place in ("Montr\u00e9al", "Krak\u00f3w", "Malm\u00f6", "Bogot\u00e1", "Kurf\u00fcrstendamm 21",
                    "Z\u00fcrich", "McDonald 5", "MacArthur 5")],
    *[(f"{_SENIOR_LEAD}{rest}.", "closed")
      for rest in ("one of the 3 grand prize winners informed by email",
                   "all of the lucky grand prize winners informed by email")],
    *[(f"{_UNDER_LEAD}whose adult legal guardian {clause}.", OPEN)
      for clause in ("has not sent a parental waiver", "has not filled out the consent form")],
    ("Contest closed to entrants: Over 50 who entered have not sent prizes.", "closed"),
]

# 17. Review #6217125755: an o'clock, midday or abbreviated-date second
#     clock; convention, host-city and acronym event editions and hyphenated
#     street names; one consent noun set for the regex and the predicate scan;
#     a written fraction or fuzzy count endpoint; coordinated and runner-up
#     result subjects; compound periods after relative and demonstrative words.
SEVENTEENTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: an o'clock, noon, midday or midnight second clock, and a
    # day-first date whose month abbreviation keeps its period.
    *[(f"{_UNTIL_LEAD}{span} received confirmation emails.", "closed")
      for span in ("5:00 p.m. - 6 o'clock", "5:00 p.m. - six o'clock", "5 p.m. - 6 o'clock",
                   "5:00 p.m. - 6 o\u2019clock", "5:00 p.m. - 6 oclock", "5:00 p.m. - eleven o'clock",
                   "5:00 p.m. - noon", "5:00 p.m. - midday", "5:00 p.m. - twelve midday", "5:00 p.m. - midnight",
                   "Monday 9:00 a.m. - Friday, 3 Dec. 5:00 p.m.", "Monday 9:00 a.m. - Friday, 3 Sept. 5:00 p.m.",
                   "9:00 a.m. - 3 Jan. 5:00 p.m.", "9:00 a.m. - 3 Sept. 2026 5:00 p.m.",
                   "9:00 a.m. - 3 Feb. at 5:00 p.m.", "9:00 a.m. - 3rd of Nov. 5:00 p.m.",
                   "Monday 9:00 a.m. - Friday, Dec. 3 5:00 p.m.", "6:00 p.m.", "9:00 a.m. - 3 December 5:00 p.m.")],
    *[(f"{_UNDER_LEAD}until {rest}", OPEN)
      for rest in ("5 p.m. - 3 adults can still enter.", "5 p.m. Adults can still enter.")],
    # Finding 2: a convention brand, a host city before an edition, and a
    # hyphenated or prefixed street name with a house number.
    *[(f"{_WITHIN_LEAD}30 minutes of {event}.", "closed")
      for event in ("Comic-Con", "Blizz-Con", "TwitchCon", "San Diego Comic-Con", "Comic-Con, thanks all",
                    "Las Vegas UFC 300", "Las Vegas WrestleMania 40", "New Orleans Super Bowl LX",
                    "Las Vegas CES 2026", "Austin SXSW 2026", "Atlantic City WrestleMania 40",
                    "Kansas City Comic-Con")],
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("Karl-Marx-Strasse 5", "Karl-Marx-Stra\u00dfe 5", "Karl-Marx-Allee 5",
                    "Martin-Luther-King Avenue 5", "Martin-Luther-Strasse 12", "Unter-Den-Linden-Platz 3",
                    "Rue Saint-Denis 5", "Calle Jose-Maria 5", "Hauptstrasse 5", "Comic-Con Street 5",
                    "Comic-Con Museum", "Comic-Fest Street 5", "Brisbane QLD 4000", "Adelaide SA 5000",
                    "Canberra ACT 2600", "Perth WA 6000", "Sydney NSW 2000", "Springfield IL 62701",
                    "Washington DC 20001")],
    # Finding 3: every consent document noun counts in the predicate scan.
    *[(f"{_UNDER_LEAD}whose adult legal guardian {clause}.", OPEN)
      for clause in ("has not provided their prior signed liability release",
                     "has withheld his signed liability release", "has withheld his signed parental waiver",
                     "has withheld his signed consent agreement", "has withheld their signed release form",
                     "has not provided their signed permission form", "has not given her signed permission slip",
                     "has not provided his signed consent agreement")],
    *[(f"Contest closed to entrants: Over 50 who entered {clause}.", "closed")
      for clause in ("have signed releases", "signed consent forms", "have signed agreements")],
    # Finding 4: a written fraction or a fuzzy count as a span or range end.
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("one and a half hours", "two and a half hours", "one and a quarter hours", "a half hour",
                   "half an hour", "a dozen hours", "1.5 to a couple of mos.", "1.5 to a few mos.",
                   "1.5 to several mos.", "1.5 to a few hours", "1.5 - a couple of days",
                   "1.5 to two and a half hours", "between one and a half and two hours", "a couple of hours",
                   "1.5 hours", "1.5 to two mos.")],
    *[(snippet, "winner-result")
      for snippet in ("Winners announced on December 2, 2029 at 10 AM. Prizes must be claimed within one and a "
                      "half hours.",
                      "Winners announced on December 2, 2029. Winners have one and a half hours to claim prizes.")],
    # Finding 5: coordinated result subjects and a hyphenated runner-up.
    *[(f"{_SENIOR_LEAD}{rest}.", "closed")
      for rest in ("winners and finalists informed by email", "winners & finalists informed by email",
                   "each of the runners-up informed by email", "runners-up informed by email",
                   "the runner-up informed by email", "winners and runners-up informed by email",
                   "the winners and the finalists informed by email", "all winners or finalists notified by phone",
                   "the lucky runners-up already informed by email", "each of the winners informed by email")],
    *[(f"{_SENIOR_LEAD}{rest}.", OPEN)
      for rest in ("entrants referred by a member", "entrants and winners informed by email",
                   "winners and entrants referred by a member", "runners referred by a member")],
    # Finding 6: a compound period after a relative or demonstrative word.
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("the next pay period", "this pay period", "next pay period", "the following billing cycle",
                   "the coming pay period", "last billing cycle", "the previous work week", "the pay period",
                   "this fiscal year", "last fiscal year", "each pay period", "every two pay periods")],
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("Testing this pay period build", "Testing the next pay period build",
                   "Testing the next billing cycle build", "Testing this billing cycle feature")],
    # Adversarial review: only a three- to five-letter acronym with a
    # three-digit edition or a year is a brand; a two-letter code, a route or
    # a postcode stays a place. Only the last word of a name marks a street,
    # and a fused German street word is lowercase.
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("Zurich ZH 8001", "Bern BE 3011", "Geneva GE 1201", "Lugano TI 6900", "Vienna AT 1010",
                    "Brussels BE 1000", "Copenhagen DK 1050", "Oslo NO 0150", "Cape Town WC 8001",
                    "Makati NCR 1200", "Berlin SO 36", "Houston FM 1960", "Seattle SR 520", "Austin SH 130",
                    "Brooklyn PS 321", "Atlanta ATL 12", "Houston NASA 12", "Hobart TAS 7000",
                    "Vienna AT 1010 and Graz", "Karl-Marx-Ring 5", "Quai Saint-Bernard 5", "Chemin Saint-Louis 5",
                    "Allee Jean-Paul 5", "Chauss\u00e9e Saint-Pierre 5", "Msida MSD 2080", "Naxxar NXR 2000",
                    "Valletta VLT 2000", "Brooklyn JHS 278", "Queens JHS 189", "Delhi NCR 110",
                    "Los Angeles LAX 2026", "Gatwick LGW 2026", "Toronto CMA 535", "Vancouver CMA 933")],
    *[(f"{_WITHIN_LEAD}30 minutes of {event}.", "closed")
      for event in ("Way-Out-West 2026", "Way-Out-West 2026, thanks all", "Square-Enix 2026", "Drive-In 2026",
                    "Lane-Fest 2026", "St-Patrick 2026", "HotWeg 2026")],
    # A fraction after the unit, hyphenated or numeric, and a "through" range.
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("an hour and a half", "a day and a half", "one-and-a-half hours", "1 1/2 hours",
                   "dozens of hours", "1.5 through a few days", "2 hours and a quarter")],
    *[(f"Contest closed to entrants within {rest} of the venue.", OPEN)
      for rest in ("one and a half miles", "a dozen miles")],
    *[(f"{_WITHIN_LEAD}{span}.", "closed") for span in ("one and a half hours", "an hour and a half")],
]

# 18. Review #6218027158: an approximate or weekday-led second clock and an
#     "as of May 1" age date; plural geographic heads, postcodes after a
#     hyphenated city, single-letter brand editions and "the" before a branded
#     edition; adverbs, document participles and hand-over verbs in a consent
#     object; a mixed-unit span, "quarter hrs." and "thru"; more notice
#     participles, a partitive conjunct and "years old" before a comma; a
#     relative word before a compound period and a compound period "ago".
EIGHTEENTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: an approximate second clock, a weekday abbreviation before a
    # comma and an age date in May.
    *[(f"{_UNTIL_LEAD}{span} received confirmation emails.", "closed")
      for span in ("5:00 p.m. - around 6:00 p.m.", "5:00 p.m. - about 6:00 p.m.", "5:00 p.m. - roughly 6 p.m.",
                   "5:00 p.m. - approx. 6:00 p.m.", "5:00 p.m. - nearly six o'clock", "5:00 p.m. - 6:00 p.m.",
                   "9:00 a.m. - Fri., six o'clock", "9:00 a.m. - Fri., 6:00 p.m.", "9:00 a.m. - Mon., noon",
                   "9:00 a.m. - Fri., Jan. 3 5:00 p.m.")],
    *[(f"Contest closed to entrants, under 18 {when}.", OPEN)
      for when in ("as of May 1, 2030", "as of May 1st", "as of January 1, 2030", "as of May 31, 2030")],
    ("Contest closed to entrants: Over 50 who entered may claim prizes.", "closed"),
    # Finding 2: a plural geographic head and a hyphenated city's postcode
    # are places; a single-letter brand numeral and a definite branded
    # edition are events.
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("the Florida Keys", "the Keys", "the Great Plains", "the Scottish Highlands",
                    "the Jersey Shore", "the Mekong Delta", "the Florida Everglades", "the Australian Outback",
                    "Biel-Bienne 2502", "Saint-Denis 9320", "La Chaux-de-Fonds 2300", "Portland")],
    *[(f"{_WITHIN_LEAD}30 minutes of {event}.", "closed")
      for event in ("WrestleMania X", "WrestleMania V", "WrestleMania XL", "Super Bowl V",
                    "the San Diego TwitchCon", "the TwitchCon", "the Las Vegas UFC 300", "the WrestleMania 40",
                    "Way-Out-West 2026", "the Golden Globes")],
    # Finding 3: an adverb, a document participle and a hand-over verb in the
    # consent object.
    *[(f"{_UNDER_LEAD}whose adult legal guardian {clause}.", OPEN)
      for clause in ("has withheld a duly signed parental waiver", "has not returned his signed parental waiver",
                     "has withheld his signed parental waiver", "has withheld a properly executed parental waiver",
                     "has withheld his duly notarized parental waiver",
                     "has not sent a validly completed consent form",
                     "has not mailed his electronically signed release form",
                     "has not uploaded the digitally signed consent form",
                     "has not filed a legally executed liability waiver",
                     "has not delivered their personally signed permission slip")],
    *[(f"Contest closed to entrants: Over 50 who {clause}.", "closed")
      for clause in ("entered completed forms", "entered signed consent forms", "returned home received prizes")],
    # Finding 4: a mixed-unit span, an abbreviated unit after a written
    # fraction and a "thru" range.
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("one hour and 30 minutes", "one and a quarter hrs.", "1.5 thru a few days",
                   "one and a half hours", "2 hrs. and 15 mins.", "one hour, and 30 minutes",
                   "one day and two hours", "two and a half hrs.", "1.5 thru 2 days", "one and a quarter hours")],
    *[(snippet, "winner-result")
      for snippet in ("Winners announced on December 2, 2029. Winners have one hour and 30 minutes to claim prizes.",
                      "Winners announced on December 2, 2029 at 10 AM. Prizes must be claimed within one hour and "
                      "30 minutes.")],
    (f"{_WITHIN_LEAD}one hour and 30 minutes.", "closed"),
    # Finding 5: more notice participles, a partitive later conjunct and
    # "years old" before the comma.
    *[(f"Contest closed to entrants, at least 18 {bound}, {rest}.", "closed")
      for bound, rest in (("years", "prize winners reached by phone"),
                          ("years", "winners and each of the runners-up informed by email"),
                          ("years old", "winners informed by email"), ("yrs. old", "winners informed by email"),
                          ("years", "winners notified by phone"), ("years", "prize winners alerted by phone"),
                          ("years", "winners DM'd on Twitter"),
                          ("years", "winners and two of the finalists informed by email"),
                          ("years", "winners or all of the runners-up notified by phone"))],
    *[(f"Contest closed to entrants, at least 18 {bound}{rest}.", OPEN)
      for bound, rest in (("years", ", entrants referred by a member"), ("years old", ", residing in Canada"),
                          ("years old", ""), ("years old", ", entrants referred by a member"),
                          ("years", ", entrants reached by phone"),
                          ("years", ", winners and entrants of the region informed by email"))],
    # Finding 6: a relative word after a demonstrative before a compound
    # period, and a compound period "ago".
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("this upcoming pay period", "this coming pay period", "a pay period ago", "this pay period",
                   "the upcoming pay period", "this upcoming billing cycle", "this past pay period",
                   "this coming work week", "a few pay periods ago", "a week ago")],
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("Testing this pay period build", "Testing this upcoming pay period build",
                   "Testing this upcoming build", "Testing this coming release", "Testing a pay period build",
                   "Testing the upcoming build")],
    # Adversarial review: a whole age bound before a comma stays eligibility
    # unless a result subject reports its update; a place noun after a
    # branded edition keeps the place; a Roman numeral before a new sentence
    # ends it; a mixed-unit span without "and"; a "just before" second clock.
    *[(f"Contest closed to entrants{lead} at least 18 {bound}, {rest}.", OPEN)
      for lead, bound, rest in ((",", "years old", "registered with a valid account"),
                                (",", "years old", "followed us on Twitter"), (",", "years old", "teens excluded"),
                                (",", "years old", "raised in Canada"), (",", "years of age", "registered with Steam"),
                                (":", "years old", "registered with Steam"),
                                (",", "years or older", "residing in Canada"))],
    *[(f"Contest closed to entrants, at least 18 {bound}, {rest}.", "closed")
      for bound, rest in (("years or older", "winners informed by email"),
                          ("years of age", "the winners already notified by phone"))],
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("the San Diego TwitchCon venue", "the San Diego TwitchCon location",
                    "the Anaheim VidCon venue")],
    *[(f"{_WITHIN_LEAD}30 minutes of {event}", "closed")
      for event in ("WrestleMania X. Thanks for playing!", "Super Bowl V. Winners notified.")],
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN) for span in ("one hour 30 minutes", "1 hr 30 min")],
    (f"{_UNTIL_LEAD}5:00 p.m. - just before 6:00 p.m. received confirmation emails.", "closed"),
    # Second adversarial review: a dash aside or an event after the place
    # noun keeps the edition; an I, V or X initial inside a name is no edition.
    *[(f"{_WITHIN_LEAD}30 minutes of {event}.", "closed")
      for event in ("WrestleMania 40 - venue staff excluded", "TwitchCon 2026 - parking staff excluded",
                    "TwitchCon 2026 venue opening", "TwitchCon 2026 venue closure")],
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("the Louis V. Gerstner Center", "the Mary I. Jones Library", "the Henry V. Smith Arena",
                    "the Malcolm X. Shabazz Center")],
    # Third adversarial review: a place noun keeps the place only when the
    # phrase ends with it; a capitalized name after the initial keeps it one.
    *[(f"Contest closed to entrants within {rest}.", "closed")
      for rest in ("24 hours of TwitchCon 2026 box office opening", "48 hours of TwitchCon 2026 venue's opening",
                   "24 hours of WrestleMania 40 venue reveal", "24 hours of WrestleMania 40 venue announcements",
                   "2 hours of WrestleMania 40 venue doors opening",
                   "3 days of WrestleMania 40 parking passes going on sale",
                   "30 days of Comic-Con 2026 floor plans being published",
                   "24 hours of Comic-Con 2026 room block release", "10 days of BlizzCon rooms selling out",
                   "1 hour of TwitchCon 2026 booth setup", "30 minutes of WrestleMania 40 stadium tours")],
    *[(f"Contest closed to entrants within {rest}", OPEN)
      for rest in ("30 minutes of the Jean-Paul V. Sartre Hall.", "an hour of Jean-Paul V. Sartre Hall, thanks.",
                   "30 minutes of DeWitt V. Clinton Park.", "30 minutes of the DeAndre V. Jordan Center.",
                   "an hour of the LaToya X. Brown Library.", "30 minutes of the Mary-Kate I. Olsen Theater.",
                   "30 minutes of the Winston-Salem V. A. Medical Center.",
                   "30 minutes of the Rose Bowl V. Smith Pavilion.",
                   "30 minutes of the San Diego TwitchCon venue in California.")],
    *[(f"{_WITHIN_LEAD}30 minutes of {event}", "closed")
      for event in ("Super Bowl X. Winners notified by email.", "WrestleMania V. Winners will be emailed.")],
]

# 19. Review #6219488207: a multi-word hedge or a spoken fraction of an hour
#     before the second clock and "as of May 2030"; coastal and upland
#     geographic heads and a one-letter sentence after a brand edition;
#     phrasal hand-over verbs before a consent object; descriptive, three-part
#     and modified entry spans; a finite passive notification and a bare
#     "18 years old," bound; an ordinal of a skipped or counted recurring
#     period, a qualified unit "ago" and a plural demonstrative period.
NINETEENTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: a hedged or spoken second clock and a month-year age date.
    *[(f"{_UNTIL_LEAD}5:00 p.m. - {second} received confirmation emails.", "closed")
      for second in ("a little after 6:00 p.m.", "a little before 6:00 p.m.", "a bit after 6 p.m.",
                     "a bit before 6:00 p.m.", "right around 6:00 p.m.", "just around 6:00 p.m.",
                     "right before six o'clock", "shortly before 6:00 p.m.", "shortly after 6:00 p.m.",
                     "half past six", "half past 6", "quarter past six", "a quarter to seven",
                     "quarter to seven")],
    *[(f"{_UNDER_LEAD}as of {when}.", OPEN)
      for when in ("May 2030", "May 2029", "January 2030", "December 2030", "May 1, 2030")],
    ("Contest closed to entrants: Over 50 who entered may claim prizes.", "closed"),
    # Finding 2: coastal and upland heads are places; a one-letter sentence
    # starter after a brand edition ends the sentence.
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("the Outer Banks", "the Norfolk Broads", "the Yorkshire Dales", "the Great Sand Dunes",
                    "the Bonneville Salt Flats", "the Florida Keys", "the Louis V. Gerstner Center",
                    "the Winston-Salem V. A. Medical Center")],
    *[(f"{_WITHIN_LEAD}30 minutes of {event}", "closed")
      for event in ("WrestleMania X. A reminder follows.", "WrestleMania X. I hope you enjoyed it.",
                    "Super Bowl V. I'm thrilled.", "WrestleMania X. A winner was picked.", "WrestleMania X.")],
    ("Contest closed to entrants within 30 minutes of the Outer Banks Marathon.", "closed"),
    # Finding 3: a phrasal hand-over verb before a consent object.
    *[(f"{_UNDER_LEAD}whose adult legal guardian has not {clause}.", OPEN)
      for clause in ("filled out the duly signed parental waiver", "filled in the duly signed parental waiver",
                     "turned in the duly signed parental waiver", "handed in the duly signed parental waiver",
                     "sent in his signed consent form", "mailed in the signed parental waiver",
                     "dropped off the signed parental waiver", "put in the signed parental waiver",
                     "signed off on the signed parental waiver", "returned the duly signed parental waiver")],
    *[(f"Contest closed to entrants: Over 50 who {clause} received prizes.", "closed")
      for clause in ("filled out signed consent forms", "handed in signed consent forms")],
    # Finding 4: a descriptive count, a three-part span and a modified unit.
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("a matter of hours", "a couple of hours", "a handful of days",
                   "one day, two hours and 30 minutes", "1 day, 2 hours and 30 minutes",
                   "one hour and 30 extra minutes", "one hour and 30 more minutes",
                   "two days and 3 additional hours", "one and a quarter hrs.")],
    *[(snippet, "winner-result")
      for snippet in ("Winners announced on December 2, 2029. Winners have a matter of hours to claim prizes.",
                      "Winners announced on December 2, 2029. Winners have one day, two hours and 30 minutes "
                      "to claim prizes.")],
    *[(f"{_WITHIN_LEAD}{span}.", "closed") for span in ("one day, two hours and 30 minutes", "a matter of hours")],
    # Finding 5: a finite passive auxiliary before the notice participle and
    # an age bound with no "at least" before the comma.
    *[(f"Contest closed to entrants, {bound}, {rest}.", "closed")
      for bound, rest in (("at least 18 years old", "the winners were reached by phone"),
                          ("at least 18 years old", "the winners was reached by phone"),
                          ("at least 18 years old", "the winners have been reached by phone"),
                          ("at least 18 years old", "winners have already been notified by phone"),
                          ("at least 18 years old", "the winners are informed by email"),
                          ("at least 18 years old", "winners reached by phone"),
                          ("18 years old", "winners informed by email"),
                          ("18 yrs. old", "winners informed by email"), ("18 yrs old", "winners informed by email"),
                          ("18 years of age", "winners informed by email"),
                          ("18 years or older", "winners informed by email"),
                          ("18+ years old", "winners informed by email"), ("18+", "winners informed by email"),
                          ("18 years old", "the winners were reached by phone"))],
    *[(f"Contest closed to entrants, {bound}{rest}.", OPEN)
      for bound, rest in (("18 years old", ", registered with Steam"),
                          ("18 years old", ", entrants referred by a member"),
                          ("18 yrs. old", ", residing in Canada"), ("18 years old", ", residing in Canada"),
                          ("18 years old", ", winners from Canada only"), ("18 years old", ""),
                          ("at least 18 years old", ", entrants were referred by a member"),
                          ("at least 18 years old", ", registered with Steam"))],
    # Finding 6: an ordinal of a skipped or counted period, a qualified unit
    # "ago" and a plural demonstrative before a counted or plural period.
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("the first day of every other month", "the first day of every two months",
                   "the 1st day of every 3 weeks", "a business day ago", "a working day ago",
                   "a calendar day ago", "a business week ago", "a work week ago",
                   "these upcoming two pay periods", "these coming pay periods", "these upcoming 2 weeks",
                   "these two pay periods", "those past few weeks", "every other month", "a pay period ago")],
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("Testing this pay period build", "Testing these upcoming builds",
                   "Testing these upcoming two builds", "Testing a business plan",
                   "Testing the first build of every other month", "Testing these upcoming pay period builds")],
    # Adversarial review: a hyphenated "half-past" (but never "half of N"),
    # plural lakes, "back"/"over" particles, an ordinal recurring period, an
    # "or older" bound before a result clause, and four-unit or "plus" spans.
    (f"{_UNTIL_LEAD}5:00 p.m. - half-past six received confirmation emails.", "closed"),
    (f"{_UNTIL_LEAD}5 p.m. - half of 6 groups received confirmation emails.", OPEN),
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("the Great Lakes", "the Finger Lakes")],
    *[(f"{_UNDER_LEAD}whose adult legal guardian has not {clause}.", OPEN)
      for clause in ("sent back the duly signed parental waiver", "handed over the signed parental waiver",
                     "brought in the signed parental waiver", "given back the signed parental waiver")],
    ("Contest closed to entrants: Over 50 who sent back signed consent forms received prizes.", "closed"),
    *[(f"{_TRAINING_LEAD}Training the first day of every {span}.", OPEN) for span in ("second month", "third week")],
    (f"{_TRAINING_LEAD}Testing the first build of every second month.", "closed"),
    *[(f"Contest closed to entrants, {bound}, winners informed by email.", "closed")
      for bound in ("18 and older", "18 or older", "18 years and older")],
    *[(f"Contest closed to entrants, {bound}.", OPEN)
      for bound in ("18 and older, residing in Canada", "18 or older, registered with Steam")],
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("1 day, 2 hours, 30 minutes and 10 seconds", "one hour plus 30 minutes")],
    # Second adversarial review: a connector before a regional head makes an
    # event title, never a place.
    *[(f"{_WITHIN_LEAD}30 minutes of the {event}.", "closed")
      for event in ("Festival of the Lakes", "Festival of Lakes", "Tour of the Lakes", "Festival of the Dales",
                    "Duel in the Dunes", "Battle of the Banks", "Rumble in the Marsh", "Showdown at the Flats",
                    "Regatta on the Broads", "Run for the Downs", "Battle of the Beaches", "Clash at the Keys",
                    "Rumble on the Plains", "Tour of the Highlands")],
]

# 20. Review #6220435482: stacked hedges before the second clock and "as of
#     May of 2030"; island, mountain-range and archipelago plurals and an
#     article before an initialism after a brand edition; coordinated document
#     participles and an infinitive failure or refusal before a consent
#     object; an inverted unit-first span ("an hour or two"); progressive and
#     future passive notifications; "all <relative> <period>" and "every
#     <ordinal> <weekday>" schedules.
TWENTIETH_REVIEW_FOLLOW_UPS = [
    # Finding 1: stacked hedges and "May of <year>".
    *[(f"{_UNTIL_LEAD}5:00 p.m. - {second} received confirmation emails.", "closed")
      for second in ("just a little after 6:00 p.m.", "just a little before 6:00 p.m.",
                     "right a bit before 6:00 p.m.", "only a little after 6:00 p.m.",
                     "about a little after 6 p.m.", "around a little before 6:00 p.m.",
                     "just a bit after six o'clock", "shortly after 6:00 p.m.", "slightly a bit after 6 p.m.")],
    *[(f"{_UNDER_LEAD}as of {when}.", OPEN)
      for when in ("May of 2030", "May of 2029", "May 2030", "May 1, 2030")],
    ("Contest closed to entrants: Over 50 who entered may of course claim prizes.", "closed"),
    # Finding 2: island, mountain-range and archipelago plurals; an article
    # before an initialism after a brand edition.
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("the Isles of Scilly", "the Canadian Rockies", "the Swiss Alps", "the Andes",
                    "the Outer Hebrides", "the Bahamas", "the Azores", "the Canaries", "the Balkans",
                    "the Scottish Highlands", "the Strait of Gibraltar", "the Straits of Mackinac",
                    "the Caves of Nerja", "the Outer Banks", "the Louis V. Gerstner Center",
                    "the Pacific Northwest Cascades", "the Great Smokies")],
    *[(f"{_WITHIN_LEAD}30 minutes of {event}", "closed")
      for event in ("Super Bowl X. An NFL fan won.", "Super Bowl X. The NFL thanked fans.",
                    "WrestleMania X. A WWE fan won.", "WrestleMania X. A reminder follows.")],
    *[(f"{_WITHIN_LEAD}30 minutes of the {event}.", "closed")
      for event in ("Festival of the Rockies", "Battle of the Alps", "Tour of the Isles", "Rumble in the Rockies")],
    # Finding 3: coordinated document participles and an infinitive failure
    # or refusal before a consent object.
    *[(f"{_UNDER_LEAD}whose adult legal guardian has {clause}.", OPEN)
      for clause in ("not filled out the completed and signed parental consent form",
                     "not returned the signed and dated parental waiver",
                     "not submitted the signed and notarized parental consent form",
                     "not provided his filled out and signed parental waiver",
                     "failed to fill out the duly signed parental waiver",
                     "failed to fill in the parental consent form", "failed to return the signed parental waiver",
                     "failed to sign the parental consent form", "failed to submit the signed parental waiver",
                     "refused to sign the parental consent form", "declined to provide his consent",
                     "neglected to return the signed parental waiver",
                     "omitted to send in the signed parental waiver",
                     "not filled out the duly signed parental waiver")],
    *[(f"Contest closed to entrants: Over 50 who {clause} received prizes.", "closed")
      for clause in ("returned completed and signed consent forms", "failed to sign the parental waiver")],
    # Finding 4: an inverted unit-first span.
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("an hour or two", "a day or two", "a week or two", "a minute or two", "a month or two",
                   "an hour or more", "a day or so", "one hour or two", "a matter of hours")],
    ("Winners announced on December 2, 2029. Winners have an hour or two to claim prizes.", "winner-result"),
    ("Winners announced on December 2, 2029. Winners have a matter of hours to claim prizes.", "winner-result"),
    # Finding 5: progressive and future passive notifications.
    *[(f"Contest closed to entrants, at least 18 years old, {rest}.", "closed")
      for rest in ("winners are being notified", "winners were being notified", "the winner is being contacted",
                   "winners will be reached by phone", "winners shall be notified by email",
                   "winners are going to be contacted", "winners have yet to be notified",
                   "winners may be contacted by email", "winners should be notified soon",
                   "winners will soon be reached by phone", "the winners were reached by phone")],
    *[(f"Contest closed to entrants, {bound}{rest}.", OPEN)
      for bound, rest in (("18 years old", ", registered with Steam"),
                          ("at least 18 years old", ", being residents of Canada"),
                          ("at least 18 years old", ", will be eligible"))],
    # Finding 6: "all <relative> <period>" and "every <ordinal> <weekday>".
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("all last week", "all this week", "all next month", "all past year", "all that week",
                   "all this past week", "every first Monday", "every second Friday", "every third Tuesday",
                   "every last Friday", "each first Monday", "every 1st Monday", "every first day",
                   "every last pay period", "every other month", "the first day of every other month")],
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("Testing this pay period build", "Testing every first build", "Testing all new builds",
                   "Testing all last week builds", "Testing every first Monday build", "Testing all the builds")],
    # Adversarial review: a modal passive before a noun or adjective states a
    # rule; "a little bit", "May of this year", an adverb inside the
    # infinitive and an initialism opening the sentence without an article.
    *[(f"Contest closed to entrants, at least 18 years old, {rest}.", OPEN)
      for rest in ("winners must be verified residents of Canada", "winners must be confirmed eligible",
                   "winners must be residents of Canada", "winners must be registered Steam users",
                   "winners should be verified members", "winners must be verified as Canadian residents",
                   "winners must be confirmed as legal residents", "winners must be verified by government ID",
                   "winners must be verified through Steam", "winners must be confirmed in writing",
                   "winners must be verified and over 21", "winners can be verified at any time",
                   "winners must be selected from legal residents of Canada", "winners may be disqualified",
                   "winners will be verified by government ID", "winners must be notified by email")],
    *[(f"Contest closed to entrants, at least 18 years old, {rest}.", "closed")
      for rest in ("winners will be notified", "winners will be informed", "winners may be contacted by email",
                   "winners will be notified, good luck", "winners will be notified Friday",
                   "winners might be contacted soon")],
    (f"{_UNTIL_LEAD}5:00 p.m. - a little bit after 6:00 p.m. received confirmation emails.", "closed"),
    *[(f"{_UNDER_LEAD}as of May of {year}.", OPEN)
      for year in ("this year", "next year", "last year", "the following year")],
    *[(f"{_UNDER_LEAD}whose adult legal guardian has failed to {clause}.", OPEN)
      for clause in ("properly sign the parental consent form", "properly fill out the parental consent form",
                     "promptly return the signed parental waiver")],
    *[(f"{_WITHIN_LEAD}30 minutes of {event}", "closed")
      for event in ("Super Bowl X. NFL fans cheered.", "Super Bowl X. The U.S. crowd cheered.")],
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("the Winston-Salem V. A. Medical Center", "the Louis V. The ABC Hall")],
]

# 21. Review #6221741751: the stacked-hedge lead-in before a standalone
#     "until" clock and a day-first "15 May"; definite country names, a unit
#     "or two" travel radius and a dotted initialism after a brand edition; an
#     adverb inside a coordinated consent modifier and a short "-ly" adverb in
#     the infinitive; "another hour" and hyphenated "a half-hour" entry
#     windows; hyphenated "e-mailed" and future-perfect notifications; "all of
#     last week" and coordinated ordinal schedules.
TWENTY_FIRST_REVIEW_FOLLOW_UPS = [
    # Finding 1: stacked hedges before a standalone "until" clock; day-first dates.
    *[(f"{_UNTIL_LEAD}{when} received confirmation emails.", "closed")
      for when in ("just a little after 6:00 p.m.", "just after 6:00 p.m.", "right a bit before 6:00 p.m.",
                   "only a little after 6 p.m.", "a little bit after 6:00 p.m.", "just a bit after six o'clock",
                   "about a little after 6 p.m.")],
    *[(f"{_UNDER_LEAD}as of {when}.", OPEN)
      for when in ("15 May", "15th May", "the 15th of May", "1 May 2030", "May of 2030", "May 15",
                   "31 May", "May 2030")],
    ("Contest closed to entrants: Over 50 who entered may of course claim prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who entered 15 times may claim prizes.", "closed"),
    # Finding 2: definite country names; "an hour or two of"; a dotted
    # initialism opening the sentence after a brand edition.
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("the United States", "the United States of America", "the United Arab Emirates",
                    "the Netherlands", "the Philippines", "the Czech Republic", "the Dominican Republic",
                    "the Marshall Islands", "the Solomon Islands", "the Cayman Islands", "the Virgin Islands",
                    "the Canary Islands", "the Falkland Islands", "the Faroe Islands", "the United Kingdom")],
    *[(f"Contest closed to entrants within {span} of our store.", OPEN)
      for span in ("an hour or two", "a minute or two", "a mile or two", "a block or two",
                   "one to two hours", "30 minutes")],
    *[(f"{_WITHIN_LEAD}30 minutes of {event}", "closed")
      for event in ("Super Bowl X. U.S. fans won.", "Super Bowl X. U.K. fans won.",
                    "Super Bowl X. E.U. fans won.", "Super Bowl X. N.Y. fans won.",
                    "WrestleMania X. U.S. fans won.", "Super Bowl X. An NFL fan won.")],
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("the Louis V. Gerstner Center", "the Winston-Salem V. A. Medical Center")],
    # Finding 3: an adverb inside a coordinated consent modifier; a short
    # "-ly" adverb in the infinitive.
    *[(f"{_UNDER_LEAD}whose adult legal guardian has {clause}.", OPEN)
      for clause in ("not filled out the completed and duly signed parental consent form",
                     "not filled out the completed and properly signed parental consent form",
                     "not returned the signed and validly dated parental waiver",
                     "not filled out the completed and signed parental consent form",
                     "failed to duly sign the parental consent form",
                     "failed to duly fill out the parental consent form",
                     "failed to properly sign the parental consent form")],
    # Finding 4: "another <unit>" and hyphenated fractional units.
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("another hour", "another day", "another week", "a half-hour", "a quarter-hour",
                   "half-hour", "a half-day", "half-day", "an hour or two", "another 2 hours")],
    *[(f"Winners announced on December 2, 2029. Winners have {span} to claim prizes.", "winner-result")
      for span in ("another hour", "a half-hour", "an hour or two")],
    # Finding 5: hyphenated contact participles and future-perfect passives.
    *[(f"Contest closed to entrants, at least 18 years old, {rest}.", "closed")
      for rest in ("winners were e-mailed", "winners were emailed", "the winner was e-mailed",
                   "winners will have been informed by email", "winners shall have been notified",
                   "winners may have been contacted", "winners should have been notified by now",
                   "winners are being notified", "winners will be reached by phone")],
    *[(f"Contest closed to entrants, at least 18 years old, {rest}.", OPEN)
      for rest in ("winners must be verified by government ID", "winners must have been verified by ID",
                   "winners will have been verified by government ID")],
    # Finding 6: "all of <relative> <period>" and coordinated ordinals.
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("all of last week", "all of this week", "all of next month", "all of this past week",
                   "all last week", "every first and third Monday", "every second and fourth Friday",
                   "each first and last Monday", "every 1st and 3rd Monday", "every first Monday",
                   "every first and third day", "every first and third pay period")],
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("Testing every first Monday build", "Testing all of last week builds",
                   "Testing every first and third Monday build", "Testing all of the builds")],
    # Adversarial review: a lowercase modal after an ordinal day; an inverted
    # span before a capitalized place; "duly" after a finite auxiliary;
    # "another" or "an extra" before a hyphenated fraction; "all of the past".
    *[(f"Contest closed to entrants: Over 50 who {clause} claim prizes.", "closed")
      for clause in ("entered by the 15th may", "entered before the 2nd may", "signed up after the 20th may",
                     "entered since the 3rd may now", "entered on 15 may")],
    ("CONTEST CLOSED TO ENTRANTS: OVER 50 WHO WERE AMONG THE 15 MAY CLAIM PRIZES.", "closed"),
    *[(f"Contest closed to entrants within {span} {place}.", OPEN)
      for span in ("an hour or two of", "a minute or two from")
      for place in ("the United States", "the Netherlands", "Toronto")],
    ("Contest closed to entrants within an hour or two of the Super Bowl.", "closed"),
    *[(f"{_UNDER_LEAD}whose adult legal guardian {clause} the parental consent form.", OPEN)
      for clause in ("has not duly signed", "did not duly sign", "has duly refused to sign")],
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("another half-hour", "an extra half-hour", "an additional quarter-hour")],
    (f"{_TRAINING_LEAD}Training all of the past week.", OPEN),
]

# 22. Review #6223631813: a measured offset before a clock ("a few minutes
#     before 6:00 p.m.") and a month phase before "May" ("as of late May");
#     a fractional travel radius, undotted definite country codes and a known
#     event edition before a capitalized sentence ("Super Bowl X. New York
#     fans won"); coordinated hand-over verbs and a split consent infinitive;
#     compound-duration and hedged "another" entry windows; manner adverbs and
#     hyphenated "DM-ed" contact participles; "all week long" and partitive
#     "each of the past two weeks" schedules.
TWENTY_SECOND_REVIEW_FOLLOW_UPS = [
    # Finding 1: a measured offset before a clock; a month phase before "May".
    *[(f"{_UNTIL_LEAD}{when} 6:00 p.m. received confirmation emails.", "closed")
      for when in ("a few minutes before", "several minutes before", "5 minutes before", "10 minutes before",
                   "half an hour before", "an hour before", "a few hours before", "two minutes before",
                   "a couple of minutes before", "fifteen minutes before", "forty five minutes before",
                   "forty-five minutes before", "5 minutes after", "just a few minutes before",
                   "a quarter of an hour before", "just a little after")],
    (f"{_UNTIL_LEAD}a few minutes before the draw received confirmation emails.", "closed"),
    *[(f"{_UNDER_LEAD}as of {when}.", OPEN)
      for when in ("late May", "early May", "mid May", "mid-May", "early-May", "the end of May", "end of May",
                   "the middle of May", "the start of May", "the beginning of May", "15 May", "May of 2030")],
    *[(f"Contest closed to entrants: Over 50 who {clause} claim prizes.", "closed")
      for clause in ("entered by the 15th may", "entered late may", "entered by late may")],
    ("CONTEST CLOSED TO ENTRANTS: OVER 50 WHO ENTERED LATE MAY CLAIM PRIZES.", "closed"),
    # Finding 2: fractional travel radii, undotted country codes, and a known
    # event edition before a capitalized sentence.
    *[(f"Contest closed to entrants within {span} of our store.", OPEN)
      for span in ("an hour and a half", "an hour and a quarter", "one and a half hours", "half an hour",
                   "a half-hour", "a half hour", "two and a half hours", "an hour or two")],
    *[(f"Contest closed to entrants within {span} of {place}.", OPEN)
      for span in ("30 minutes", "an hour and a half")
      for place in ("the US", "the USA", "the UK", "the EU", "the UAE", "the United States", "the U.S.")],
    *[(f"Contest closed to entrants within 30 minutes of {event}.", "closed")
      for event in ("the US Open", "the UK election", "the EU Summit", "the Super Bowl")],
    *[(f"Contest closed to entrants within {span}.", "closed")
      for span in ("an hour and a half", "half an hour", "an hour and a half of the deadline",
                   "an hour and a half of entry", "an hour and a half of the Super Bowl")],
    *[(f"{_WITHIN_LEAD}30 minutes of {event}", "closed")
      for event in ("Super Bowl X. New York fans won.", "WrestleMania X. New York fans won.",
                    "Super Bowl X. Las Vegas hosted.", "Super Bowl X. Fans won.", "Super Bowl X. U.S. fans won.",
                    "TwitchCon X. New York fans won.")],
    *[(f"Contest closed to entrants within 30 minutes of {place}.", OPEN)
      for place in ("the Louis V. Gerstner Center", "the DeWitt V. Clinton Park", "the Jean-Paul V. Sartre Hall")],
    # Finding 3: coordinated hand-over verbs; a manner adverb splitting the
    # consent infinitive.
    *[(f"{_UNDER_LEAD}whose adult legal guardian has {clause}.", OPEN)
      for clause in ("not signed and returned the parental consent form",
                     "not completed and signed the parental consent form",
                     "not filled out and returned the parental consent form",
                     "not signed and submitted the parental consent form",
                     "not completed and submitted the parental consent form",
                     "not signed and duly returned the parental consent form",
                     "failed to sign and return the parental consent form",
                     "failed to duly consent", "failed to consent", "refused to properly approve",
                     "declined to duly authorize", "failed to duly consent to entry",
                     "not filled out the completed and duly signed parental consent form")],
    (f"{_UNDER_LEAD}who have not signed and returned the parental consent form.", OPEN),
    (f"{_UNDER_LEAD}whose parent has signed and returned the parental consent form received prizes.", "closed"),
    # Finding 4: compound-duration windows and hedged "another".
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("another 30-minute window", "a 24-hour window", "a 2-day period", "one 30-minute window",
                   "an extra 30-minute window", "another 30 minute window", "a 30-minute chance",
                   "a 48-hour opportunity", "only another 30-minute window", "only another hour",
                   "just another hour", "about another hour", "roughly another hour", "just one more hour",
                   "another hour")],
    *[(f"Winners announced on December 2, 2029. Winners have {span} to claim prizes.", "winner-result")
      for span in ("another 30-minute window", "a 24-hour window", "only another hour", "another hour")],
    # Finding 5: manner adverbs before a contact participle; "DM-ed"/"PM-ed".
    *[(f"Contest closed to entrants, at least 18 years old, {rest}.", "closed")
      for rest in ("selected winners were duly e-mailed", "winners were DM-ed", "winners were dm-ed",
                   "winners were PM-ed", "winners were pm-ed", "winners were PM'd", "winners were DM'd",
                   "winners were e-mailed", "winners have been promptly notified",
                   "winners were personally e-mailed", "winners have been duly DM-ed",
                   "winners were quickly DM-ed")],
    *[(f"Contest closed to entrants, at least 18 years old, {rest}.", OPEN)
      for rest in ("winners must be verified by government ID", "winners must be duly verified by government ID",
                   "winners will be duly verified by government ID", "winners must be duly e-mailed")],
    # Finding 6: "all <span> long" and partitive relative spans.
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("all week long", "all day long", "all month long", "all year long", "all summer long",
                   "all season long", "all year long in Canada", "each of the past two weeks",
                   "every one of the past two weeks", "each of the last 3 weeks", "each of the next two months",
                   "every one of the last two weekends", "each of the past two pay periods",
                   "each of the past few weeks", "all of last week", "every first Monday")],
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("Testing every first Monday build", "Testing all week long builds",
                   "Testing each of the past two weeks builds", "Testing each of the builds",
                   "Testing each of the past two builds")],
    # Adversarial review: close variants of each finding.
    *[(f"{_UNTIL_LEAD}{when} 6:00 p.m. received confirmation emails.", "closed")
      for when in ("an hour and a half before", "two and a half hours before", "a minute or two before",
                   "an hour or so before", "minutes before", "moments before", "a few moments before")],
    (f"{_UNTIL_LEAD}ten minutes past five received confirmation emails.", "closed"),
    *[(f"Contest closed to entrants: Over 50 who entered {when} claim prizes.", "closed")
      for when in ("in late May", "at late May", "toward the end of May", "around late May", "during late May")],
    *[(f"Contest closed to entrants within {span} of our store.", OPEN)
      for span in ("an hour and a half's drive", "an hour and a half drive")],
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("a 1-year window", "an hour-long window", "a 24-hour entry window", "a short 30-minute window",
                   "a brief 30-minute window", "a 2-weeks window", "a 7 days window")],
    *[(f"Winners announced on December 2, 2029. Winners have {span} to claim prizes.", "winner-result")
      for span in ("a 1-year window", "an hour-long window")],
    *[(f"{_UNDER_LEAD}whose adult legal guardian has {clause} the parental consent form.", OPEN)
      for clause in ("not read and signed", "not printed and signed", "failed to print and sign")],
    (f"{_UNDER_LEAD}whose parent has read and signed the parental consent form received prizes.", "closed"),
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("each of the past two Fridays", "every single one of the past two weeks", "each and every week",
                   "all the week long", "all year round", "each of those two weeks")],
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("Testing each and every build", "Testing all year round builds", "Testing each of those two builds",
                   "Testing each of the past two Fridays builds")],
]

# 23. Review #6224842290: a present claim predicate after a month-phase date
#     ("who entered in late May claim prizes"); "at" before an approximate
#     clock lead; a mixed-unit travel radius; a phrasal document participle and
#     an ampersand in consent coordination; a hedge before a hyphenated
#     fraction window; an indefinite article before a singular result noun; an
#     inverted count before "ago" and a hyphenated "all year-round".
_CLAIM_LEAD = "Contest closed to entrants: Over 50 who entered "
TWENTY_THIRD_REVIEW_FOLLOW_UPS = [
    # Finding 1: finite present claim and receipt predicates after a date.
    *[(f"{_CLAIM_LEAD}{when} {predicate}.", "closed")
      for when in ("in late May", "at late May", "toward the end of May", "around late May", "during late May",
                   "in early May", "by mid-May", "on 15 May", "on May 3", "in late April", "last week", "early")
      for predicate in ("claim prizes", "claim their prizes today", "receive prizes", "win prizes",
                        "collect their prizes", "receive the grand prizes", "received prizes")],
    (f"{_CLAIM_LEAD}claim prizes.", "closed"),
    *[(f"Contest closed to entrants: under 18 {rest}.", OPEN)
      for rest in ("as of late May", "as of May 1", "as of the end of May", "who claim prizes",
                   "who want to claim prizes", "who entered to win prizes", "who enter and win prizes",
                   "whose parents claim prizes on their behalf", "who entered in late May to claim prizes",
                   # A coordinated or still-pending relative verb is no main predicate.
                   "who entered and never win prizes", "who entered before but never claim their prizes",
                   "who entered last year but rarely win prizes", "who have entered but seldom win prizes",
                   "who registered but never collect their prizes", "who signed up and always win prizes",
                   "who entered before and typically win prizes", "who in past years claim prizes")],
    # Finding 2: "at" before an approximate or bare clock lead.
    *[(f"{_UNTIL_LEAD}{when} 6:00 p.m. received confirmation emails.", "closed")
      for when in ("at approximately", "at around", "at about", "at roughly", "at nearly", "at almost",
                   "at approx.", "approx.", "at just after", "at", "a few minutes before", "approximately")],
    (f"{_UNTIL_LEAD}at 6pm received confirmation emails.", "closed"),
    (f"{_UNTIL_LEAD}at noon received confirmation emails.", "closed"),
    *[(f"{_UNTIL_LEAD}{when} 6:00 p.m.", OPEN) for when in ("at approximately", "at around", "at")],
    # Finding 3: mixed-unit travel radius.
    *[(f"Contest closed to entrants within {span} {relation} our store.", OPEN)
      for span in ("one hour and 30 minutes", "1 hour and 30 minutes", "2 hours and 15 minutes", "1 hr 30 min",
                   "1 hr. 30 min.", "2 hours & 15 minutes", "1 hour, 30 minutes", "an hour and a half",
                   "an hour or two")
      for relation in ("of", "from")],
    *[(f"Contest closed to entrants within {span}'s drive of our store.", OPEN)
      for span in ("one hour and 30 minutes", "1 hr 30 min")],
    *[(f"Contest closed to entrants within {span}.", "closed")
      for span in ("one hour and 30 minutes", "1 hr 30 min", "2 hours and 15 minutes")],
    # Finding 4: phrasal document participles and "&" coordination.
    *[(f"{_UNDER_LEAD}whose adult legal guardian has {clause}.", OPEN)
      for clause in ("not provided the duly filled out and signed parental waiver",
                     "not provided the duly filled in and signed parental waiver",
                     "not provided the properly filled out parental waiver",
                     "not provided the duly signed off and dated parental waiver",
                     "not provided the signed and duly filled out parental waiver",
                     "not signed & returned the parental consent form",
                     "not signed and returned the parental consent form",
                     "not filled out & returned the parental consent form",
                     "not provided the signed & dated parental waiver",
                     "not provided the duly filled out & signed parental waiver")],
    (f"{_UNDER_LEAD}whose parent has signed & returned the parental consent form received prizes.", "closed"),
    (f"{_UNDER_LEAD}who filled out forms received prizes.", "closed"),
    # Finding 5: a hedge before a hyphenated fraction window.
    *[(f"{_WINNERS_LEAD}have {span} to enter.", OPEN)
      for span in ("about a half-hour", "around a half-hour", "roughly a quarter-hour", "approx. a half-hour",
                   "nearly a half-hour", "almost a half-hour", "only a half-hour", "just a quarter-hour",
                   "only another half-hour", "about another half-hour", "a half-hour", "another half-hour",
                   "barely a half-hour", "merely a quarter-hour",
                   "another 30-minute window")],
    *[(f"Winners announced on December 2, 2029. Winners have {span} to claim prizes.", "winner-result")
      for span in ("about a half-hour", "only a half-hour", "another 30-minute window")],
    # Finding 6: an indefinite article before a singular result noun.
    *[(f"Contest closed to entrants, at least 18 years old, {rest}.", "closed")
      for rest in ("a winner was notified", "a finalist was notified", "an awardee was notified",
                   "a runner-up was notified", "a recipient was e-mailed", "a lucky winner was notified",
                   "a grand prize winner has been contacted", "an honoree was informed by email",
                   "a single winner was notified", "selected winners were duly e-mailed")],
    *[(f"Contest closed to entrants, at least 18 years old, {rest}.", OPEN)
      for rest in ("winners must be verified by government ID", "a winner must be verified by government ID",
                   "a winner must be duly e-mailed")],
    # Finding 7: an inverted count before "ago" and a hyphenated "all year-round".
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("a week or two ago", "a month or so ago", "an hour or two ago", "one week or two ago",
                   "a day or three ago", "a week ago", "all year-round", "all year round", "all week long",
                   "all week-long", "all the year-round")],
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("Testing all year-round builds", "Testing all year round builds", "Testing a week or two builds",
                   "Testing a build or two")],
]

# 24. Review #6227008311: a prize object beyond "prizes" and an age-at-time
#     qualifier before a claim predicate; a hyphenated fraction offset and a
#     disjunctive preposition before a clock; a fraction compound and a
#     mixed-unit range in a travel radius; a phrasal hand-over verb after a
#     manner adverb and an ampersand between possessed nouns; a "quarter"
#     fraction window; a "get" passive; a pre-unit range before "ago"; a
#     present passive before a schedule.
_RESULT_LEAD = "Contest closed to entrants, at least 18 years old, "
TWENTY_FOURTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: prize objects and a finite predicate after "as of <date>".
    *[(f"{_CLAIM_LEAD}in late May {verb} {thing}.", "closed")
      for verb in ("receive", "claim", "collect")
      for thing in ("a voucher", "vouchers", "gift cards", "a gift card", "coupons", "their codes", "a key",
                    "Steam keys", "store credit", "credits", "rewards", "a bundle", "merch", "merchandise",
                    "swag", "items", "tickets", "a pass", "passes", "GPUs", "a console", "PCs",
                    "confirmation emails", "confirmations", "an email")],
    *[(f"Contest closed to entrants: Over 50 {when} {predicate}.", "closed")
      for when in ("as of late May", "as of May 1", "as of the end of May", "at the time of entry")
      for predicate in ("receive prizes", "claim their vouchers", "received prizes")],
    (f"{_CLAIM_LEAD}in late May receive prizes.", "closed"),
    *[(f"Contest closed to entrants: under 18 {rest}.", OPEN)
      for rest in ("as of late May", "as of May 1", "who entered and never win prizes",
                   "who entered and never receive vouchers", "who in past years claim vouchers",
                   "who want to claim gift cards", "who entered to win a console")],
    # Finding 2: a hyphenated fraction offset and a disjunctive clock lead.
    *[(f"{_UNTIL_LEAD}{when} 6:00 p.m. received confirmation emails.", "closed")
      for when in ("a half-hour before", "a quarter-hour before", "half-hour before", "quarter-hour after",
                   "a half hour before", "about a half-hour before", "at or around", "at or about",
                   "at or before", "at or after", "at or near", "at or just before", "a few minutes before")],
    *[(f"{_UNTIL_LEAD}{when} May 3 received confirmation emails.", "closed")
      for when in ("on or before", "on or after", "on or about")],
    *[(f"{_UNTIL_LEAD}{when} 6:00 p.m.", OPEN) for when in ("a half-hour before", "at or around")],
    # Finding 3: a fraction compound and a mixed-unit range in a travel radius.
    *[(f"Contest closed to entrants within {span} {relation} our store.", OPEN)
      for span in ("a quarter-hour", "a half-hour", "quarter-hour", "a quarter hour", "30 minutes to one hour",
                   "30 minutes to 1 hour", "45 mins - 1 hr", "one hour and 30 minutes", "30 minutes or one hour",
                   "one hour or 90 minutes", "30 minutes up to one hour")
      for relation in ("of", "from")],
    *[(f"Contest closed to entrants within {span}.", "closed")
      for span in ("a quarter-hour", "30 minutes to one hour", "a half-hour", "30 minutes or one hour",
                   "2 days hours")],
    # Finding 4: a phrasal hand-over verb after a manner adverb; "&" between
    # possessed nouns.
    *[(f"{_UNDER_LEAD}whose {who} has not {verbs} the parental consent form.", OPEN)
      for who in ("adult legal guardian", "parent & legal guardian", "parent & guardian", "parent and legal guardian",
                  "parent&guardian")
      for verbs in ("signed and duly filled out", "signed and duly filled in", "signed and duly turned in",
                    "signed & returned", "signed")],
    (f"{_UNDER_LEAD}whose parent & legal guardian signed the form received prizes.", "closed"),
    (f"{_UNDER_LEAD}who signed and duly filled out forms received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 from Canada and family filled out surveys.", "closed"),
    # Finding 5: a "quarter" fraction before a window noun.
    *[(f"{_WINNERS_LEAD}have {span} {noun} to enter.", OPEN)
      for span in ("a quarter-hour", "a half-hour", "another quarter-hour", "another half-hour",
                   "only a quarter-hour", "a three-quarter-hour")
      for noun in ("window", "period", "chance", "opportunity")],
    (f"{_WINNERS_LEAD}have about a half-hour to enter.", OPEN),
    *[(f"Winners announced on December 2, 2029. Winners have {span} to claim prizes.", "winner-result")
      for span in ("a quarter-hour window", "another half-hour period")],
    # Finding 6: a "get" passive before a notification participle.
    *[(f"{_RESULT_LEAD}{rest}.", "closed")
      for rest in ("a winner got notified by email", "winners got notified", "a winner has gotten notified",
                   "winners have already gotten notified", "winners had gotten notified",
                   "winners are getting notified", "winners will get notified by email", "a winner was notified",
                   "winners are being notified", "the winners are informed by email",
                   "the winner has got notified by email", "winners have now got notified")],
    (f"{_RESULT_LEAD}winners get verified by ID.", OPEN),
    # Finding 7: a pre-unit range before "ago".
    *[(f"{_TRAINING_LEAD}Training {when}.", OPEN)
      for when in ("one or two weeks ago", "two or three days ago", "1 or 2 pay periods ago",
                   "one or 2 pay periods ago", "a week or two ago", "one to two weeks ago", "one or ten weeks ago")],
    *[(f"{_TRAINING_LEAD}{what}.", "closed")
      for what in ("Training one or two builds", "Testing one or two builds", "Training one to two builds")],
    # Finding 8: a present passive before a schedule is a drawing to come.
    *[(f"Contest closed to entrants: At least 18 years old, {rest}.", OPEN)
      for rest in ("a winner is selected from eligible entries next week", "winners are drawn weekly",
                   "a winner is chosen at the end of each month", "winners are announced after the deadline",
                   "a winner is picked tomorrow", "a winner is selected on Friday",
                   "winners are selected from all eligible entries", "a winner gets notified next week",
                   "winners are notified within 3 days")],
    *[(f"Contest closed to entrants: At least 18 years, {rest}.", OPEN)
      for rest in ("a winner is selected next week", "winners are notified within the next week",
                   "a winner is chosen once the contest ends", "a winner is chosen when entries close")],
    # The schedule must stand in the participle's own clause, after a result
    # subject; a counted group's own present passive stays its predicate.
    *[(f"Contest closed to entrants: At least 18 years old, winners are {rest}.", "closed")
      for rest in ("notified, more details later", "notified, thanks once again", "notified, see you next week",
                   "selected from within our community", "notified via email within the community",
                   "notified and prizes ship next week", "notified and the next giveaway opens tomorrow",
                   "notified (next giveaway opens tomorrow)", "notified - stay tuned for the next round",
                   "notified \u2013 next week we start again", "notified so come back tomorrow",
                   "notified then prizes ship tomorrow", "notified thanks everyone see you next week",
                   "notified on December 2, 2029", "announced at the end of this post",
                   "drawn after the deadline passed", "announced in our weekly newsletter",
                   "notified via the daily email", "selected after the giveaway was over",
                   "drawn after the deadline had passed", "notified while the next round opens tomorrow",
                   "announced here with the next round on Friday", "now notified for the next round",
                   "notified after the draw yesterday", "notified from eligible entries drawn last week")],
    *[(f"Contest closed to entrants: At least 18 years old, winners are {rest}.", "closed")
      for rest in ("announced after the draw that took place on Monday", "announced after the drawing that was held Monday",
                   "notified after the contest that ended Friday", "contacted after the giveaway which ended on Friday",
                   "posted from the drawing held on Friday")],
    *[(f"Contest closed to entrants: {lead}, winners are {rest}.", "closed")
      for lead in ("At least 18 years old", "Over 50 unless disqualified")
      for rest in ("notified after the deadline, which passed on Friday",
                   "notified after the draw, which took place yesterday", "notified after the deadline already passed",
                   "notified after the contest finally closed", "notified after the contest that just ended",
                   "notified after the draw that we held on Friday", "notified after the drawing on Friday was completed",
                   "notified after the draw on Monday took place", "notified after the draw on Friday, which already happened",
                   "notified after the draw, held yesterday", "notified after the draw (held yesterday)",
                   "notified after the deadline - which passed Friday", "notified after the deadline (which passed Friday)",
                   "selected from eligible entries and were notified by email", "notified after the draw this past Friday",
                   "notified after the draw, which is complete", "notified after the giveaway that is now over",
                   "notified after the draw (now complete)", "notified after the deadline, which is now past",
                   "notified after the contest wound down", "notified after the giveaway shut down",
                   "now notified after the deadline")],
    *[(f"Contest closed to entrants: Over 50 unless disqualified, winners are notified{tail}.", "closed")
      for tail in (", next round opens Friday", " (next round opens Friday)", " - next round opens Friday")],
    *[(f"Contest closed to entrants: At least 18 years old, winners are {rest}.", OPEN)
      for rest in ("drawn after the deadline, as stated in the rules", "notified when the giveaway ends; winners have 7 days",
                   "drawn once the giveaway ends, details listed below", "notified after the deadline on January 20",
                   "notified after the giveaway ends in February", "notified after the deadline (11:59 p.m. ET)",
                   "notified after the deadline - good luck!", "notified on Friday",
                   "notified after the deadline (no purchase required)", "notified after the deadline - void where prohibited",
                   "notified after the deadline, based on the official rules", "notified on Friday, selected at random",
                   "drawn weekly over the next month", "drawn on Friday and have 48 hours to respond",
                   "drawn next week and have 48 hours to respond")],
    *[(f"Contest closed to entrants: At least 18 years old, winners are drawn {when}.", OPEN)
      for when in ("weekly", "weekly from eligible entries", "daily at noon", "weekly from entries received by Friday",
                   "every Friday from registered users", "on Friday from completed entries",
                   "monthly from tickets sold that month")],
    *[(f"Contest closed to entrants: At least 18 years old, {rest}.", OPEN)
      for rest in ("winners are selected next week from verified entries",
                   "a winner is selected from verified entries next week",
                   "a winner is selected next week from entries submitted before the deadline",
                   "winners are notified within 3 days after the draw has taken place")],
    *[(f"Contest closed to entrants: At least 18 years old, a winner is {rest}.", OPEN)
      for rest in ("selected and notified next week", "chosen once the contest ends", "chosen after the deadline")],
    *[(f"Contest closed to entrants: Over 50 {rest}.", "closed")
      for rest in ("who entered are notified weekly", "who entered are selected next week",
                   "from Canada are selected from eligible entries", "who entered are notified, prizes ship tomorrow")],
    *[(f"Contest closed to entrants: At least 18 years old, {rest}.", "closed")
      for rest in ("a winner was selected last week", "winners were drawn from eligible entries",
                   "a winner was notified", "winners are being notified", "winners have been selected")],
    ("Contest closed to entrants: Over 50 who entered were selected last week.", "closed"),
]

TWENTY_FIFTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: a clock colon is part of the time, and a separate clause before
    # a colon still ends intake; a genuine restriction before or after a colon stays open.
    ("Contest closed to entrants from 5:30 pm.", "closed"),
    ("Contest closed to entrants from 5 pm.", "closed"),
    ("Contest closed to entrants from now on: thanks for playing!", "closed"),
    ("Contest closed to entrants, effective immediately: winners will be notified.", "closed"),
    ("Contest closed to entrants at 11:59 p.m. ET on March 3", "closed"),
    ("Contest closed to entrants until 5:30 p.m. ET. Winners notified.", "closed"),
    ("Contest closed to entrants from Canada: residents only.", OPEN),
    ("Contest closed to entrants: residents of Quebec.", OPEN),
    ("Contest closed to entrants from 10:00 to 11:00 residents only.", OPEN),
    # Finding 2: a possessive time phrase names where the group comes from,
    # unless it owns the deadline.
    ("Contest closed to participants from last year's giveaway.", OPEN),
    ("Contest closed to entrants from last week's livestream.", OPEN),
    ("Contest closed to entrants from yesterday's stream.", OPEN),
    ("Contest closed to entrants from today's stream.", OPEN),
    ("Contest closed to entrants from last Friday's deadline.", "closed"),
    ("Contest closed to entrants from yesterday's deadline.", "closed"),
    ("Contest closed to entrants from last week on.", "closed"),
    ("Contest closed to entrants from yesterday.", "closed"),
    # Finding 3: an uppercase "YRS." age bound and a quoted object followed by a
    # non-head word ("' per") keep their readings.
    ("Contest closed to entrants, 18 YRS. OR OLDER.", OPEN),
    ("Contest closed to entrants, 18 yrs. or older.", OPEN),
    ("'Contest closed to entrants ' per the rules'.", "closed"),
]

TWENTY_SIXTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: a time lead before a colon defers to the text after it; a
    # restriction there keeps the giveaway open, a separate clause closes it.
    ("Contest closed to new entrants from tomorrow: residents of Quebec and Puerto Rico", OPEN),
    ("Contest closed to participants from today: employees of Acme", OPEN),
    ("Contest closed to entrants from today: ages 13-17.", OPEN),
    ("Contest closed to entrants from today: 18+ only.", OPEN),
    ("Contest closed to participants from 5:30 pm: Quebec residents", OPEN),
    ("Contest closed to participants from midnight: employees and their families", OPEN),
    ("Contest closed to entrants from today: those under 18", OPEN),
    ("Contest closed to entrants: those under 18", OPEN),
    ("Contest closed to entrants: anyone living outside the US.", OPEN),
    ("Contest closed to entrants from here on: thanks!", "closed"),
    ("Contest closed to entrants from today: winners will be notified by email.", "closed"),
    ("Contest closed to entrants from midnight: we're done!", "closed"),
    ("Contest closed to entrants: those who entered have been notified.", "closed"),
    # Finding 2: modifiers may sit between the possessive and the deadline it
    # owns, but a conjunction or article ends the possessive phrase.
    ("Contest closed to entrants from tomorrow's 5pm cutoff.", "closed"),
    ("Contest closed to entrants from today's official deadline.", "closed"),
    ("Contest closed to entrants from tomorrow's 11:59 p.m. ET deadline.", "closed"),
    ("Contest closed to entrants from this morning's deadline.", "closed"),
    ("Contest closed to entrants from last year's big giveaway event.", OPEN),
    ("Contest closed to entrants from yesterday's stream and the end of the show.", OPEN),
    # Finding 3: a part-of-day possessive and a hyphenated year compound.
    ("Contest closed to entrants from this morning's stream.", OPEN),
    ("Contest closed to entrants from 2023-era promotions.", OPEN),
    ("Contest closed to entrants from 2024-style giveaways.", OPEN),
]

TWENTY_SEVENTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: "those <descriptor>" after a colon restricts the group unless
    # it is the subject of its own finite clause; a relative clause still describes it.
    ("Giveaway closed to participants: those in the draw have been notified.", "closed"),
    ("Contest closed to entrants: those over 18 have been contacted.", "closed"),
    ("Contest closed to entrants: those from Canada were all notified already.", "closed"),
    ("Contest closed to entrants: those in attendance were great, thanks!", "closed"),
    ("Contest closed to entrants: those under 18 who have entered before.", OPEN),
    *[(f"Contest closed to entrants: those {rest}.", OPEN)
      for rest in ("over 65", "aged 13-17", "younger than 18", "older than 65", "living abroad",
                   "residing in Quebec", "based in Quebec", "located in Quebec", "from Quebec",
                   "in Quebec", "outside the US")],
    # Finding 2: a conjunction, article, preposition or copula ends the
    # possessive phrase; a hyphen continues a compound; "cut off" is a deadline.
    ("Contest closed to participants from last year's contest until end of March.", OPEN),
    ("Giveaway closed to participants from last year's giveaway until year end.", OPEN),
    ("Contest closed to entrants from last week's stream through end of day.", OPEN),
    ("Giveaway closed to entrants from last year's annual end-of-year giveaway.", OPEN),
    ("Giveaway closed to entrants from last month's close-out event.", OPEN),
    ("Contest closed to entrants from last year's giveaway and its closing ceremony.", OPEN),
    ("Contest closed to entrants from last year's giveaway or its closing party.", OPEN),
    ("Contest closed to entrants from last year's season of closing sales.", OPEN),
    ("Contest closed to entrants from last year's draw at its closing ceremony.", OPEN),
    ("Contest closed to entrants from last year's giveaway to its end.", OPEN),
    ("Contest closed to entrants from last year's big annual summer giveaway closing party.", OPEN),
    ("Contest closed to entrants from yesterday\u2019s stream.", OPEN),
    *[(f"Contest closed to entrants from tomorrow's {noun}.", "closed")
      for noun in ("cut off", "cut-off", "close", "closing", "official close")],
    ("Contest closed to entrants from Friday's end.", "closed"),
    ("Contest closed to entrants from tomorrow's end of day.", "closed"),
    # Only a two-digit minute after a colon is a clock time.
    ("Contest closed to entrants in phase 2:1 entry per person.", OPEN),
]

TWENTY_EIGHTH_REVIEW_FOLLOW_UPS = [
    # Finding 1: "where"/"when" opens a relative clause and a comma or
    # semicolon ends the group description, so a predicate past them does not
    # make "those <descriptor>" a clause subject.
    *[(f"Giveaway closed to participants: those {rest}.", OPEN)
      for rest in ("in states where it is prohibited by law", "in jurisdictions where such contests are prohibited",
                   "living where sweepstakes are void", "residing where this promotion is restricted",
                   "under 18 when the draw is held", "in Quebec, since provincial law can restrict contests",
                   "in Quebec; local rules may apply")],
    # Finding 2: a plain past-tense status verb makes "those <descriptor>" a clause subject.
    *[(f"Giveaway closed to participants: those {rest}.", "closed")
      for rest in ("in the draw received their prize codes", "in the draw got an email",
                   "over 18 got contacted", "in the draw were notified, thanks")],
    # Finding 3: a deadline noun that modifies an event or sale names where the
    # group comes from; a deadline noun that ends the phrase still owns it.
    *[(f"Giveaway closed to entrants from {rest}.", OPEN)
      for rest in ("last year's closing night draw", "last year's end of summer giveaway",
                   "last year's year end giveaway", "last year's closing ceremony",
                   "last year's holiday closing sale", "yesterday's closing stream",
                   "last year's closing night")],
    *[(f"Giveaway closed to entrants from {rest}.", "closed")
      for rest in ("tomorrow's closing date", "tomorrow's end of day", "today's close of business",
                   "tomorrow's deadline at noon", "Friday's 5pm cutoff")],
    # Re-review: a subordinate clause or a contact clause ("countries we have
    # excluded") also ends the group description.
    *[(f"Giveaway closed to participants: those {rest}.", OPEN)
      for rest in ("in Quebec because local law does not allow it", "under 18 unless a parent has consented",
                   "in Quebec until the rules are updated", "in Quebec if they are under 18",
                   "in countries we have excluded", "outside the regions we can ship to",
                   "in areas we don't ship to")],
    ("Giveaway closed to participants: those in the draw as of today have been notified.", "closed"),
    # Re-review: "of the <event>" after a deadline noun is still the owned
    # deadline, and a hyphenated modifier may sit before the deadline noun.
    *[(f"Giveaway closed to entrants from {rest}.", "closed")
      for rest in ("tomorrow's close of the giveaway", "tomorrow's end of the contest", "tonight's close of the draw",
                   "tomorrow's closing of the giveaway", "tomorrow's end-of-day deadline",
                   "tomorrow's end\u2011of\u2011day cutoff", "tomorrow's close-of-business deadline")],
    ("Giveaway closed to entrants from last year's end-of-year giveaway party.", OPEN),
    # Re-review: a parenthesis, a spaced dash or an "as" reason clause also
    # ends the group description; "as of" does not.
    *[(f"Contest closed to entrants: those {rest}.", OPEN)
      for rest in ("in Quebec (provincial law does not allow it)", "in Quebec (sweepstakes are void there)",
                   "under 18 (parental consent cannot be accepted)",
                   "in Quebec - local rules do not permit sweepstakes",
                   "in Quebec \u2014 local rules do not permit sweepstakes",
                   "in Quebec as provincial law does not allow it",
                   "living outside the US or Canada as shipping is limited")],
    ("Contest closed to entrants: those in the draw as of Monday were notified.", "closed"),
]

@pytest.mark.parametrize("snippet,expected",
                         COMMA_RESTRICTIONS + STATUS_UPDATES + POST_CLOCK_YEARS + AGE_AND_COUNT + QUOTES
                         + REVIEW_FOLLOW_UPS + SECOND_REVIEW_FOLLOW_UPS + THIRD_REVIEW_FOLLOW_UPS
                         + FOURTH_REVIEW_FOLLOW_UPS + FIFTH_REVIEW_FOLLOW_UPS
                         + SIXTH_REVIEW_FOLLOW_UPS + SEVENTH_REVIEW_FOLLOW_UPS
                         + EIGHTH_REVIEW_FOLLOW_UPS + NINTH_REVIEW_FOLLOW_UPS + TENTH_REVIEW_FOLLOW_UPS
                         + ELEVENTH_REVIEW_FOLLOW_UPS + TWELFTH_REVIEW_FOLLOW_UPS
                         + THIRTEENTH_REVIEW_FOLLOW_UPS + FOURTEENTH_REVIEW_FOLLOW_UPS
                         + FIFTEENTH_REVIEW_FOLLOW_UPS + SIXTEENTH_REVIEW_FOLLOW_UPS
                         + SEVENTEENTH_REVIEW_FOLLOW_UPS + EIGHTEENTH_REVIEW_FOLLOW_UPS
                         + NINETEENTH_REVIEW_FOLLOW_UPS + TWENTIETH_REVIEW_FOLLOW_UPS
                         + TWENTY_FIRST_REVIEW_FOLLOW_UPS + TWENTY_SECOND_REVIEW_FOLLOW_UPS
                         + TWENTY_THIRD_REVIEW_FOLLOW_UPS + TWENTY_FOURTH_REVIEW_FOLLOW_UPS
                         + TWENTY_FIFTH_REVIEW_FOLLOW_UPS + TWENTY_SIXTH_REVIEW_FOLLOW_UPS
                         + TWENTY_SEVENTH_REVIEW_FOLLOW_UPS + TWENTY_EIGHTH_REVIEW_FOLLOW_UPS)
def test_both_public_readers_keep_restrictions_open_and_completed_states_terminal(monkeypatch, snippet, expected):
    _assert_both_readers(monkeypatch, snippet, expected)

TWENTY_NINTH_REVIEW_FOLLOW_UPS = [
    # 1. A completed update after a colon still closes.
    ("Contest closed to entrants: those from Canada who entered were notified by email.", "closed"),
    ("Contest closed to entrants: those from Canada have been notified.", "closed"),
    ("Contest closed to entrants: those in Quebec who entered received prizes.", "closed"),
    ("Contest closed to entrants: those from Canada that entered got an email.", "closed"),
    ("Contest closed to entrants: those under 18 who have entered.", OPEN),
    ("Contest closed to entrants: those from Canada who live abroad cannot enter.", OPEN),
    ("Contest closed to entrants: those under 18 who are residents of Quebec.", OPEN),
    ("Contest closed to entrants: those outside the US who entered before Friday.", OPEN),
    ("Contest closed to entrants: those in the draw who entered have been notified.", "closed"),
    ("Contest closed to entrants: those from Canada who entered in May receive a laptop.", "closed"),
    ("Contest closed to entrants: those in Quebec who entered in May were notified.", "closed"),
    # Review: an open or obligating predicate after the relative clause
    # restates who may enter.
    *[(f"Contest closed to entrants: those {rest}.", OPEN)
      for rest in ("under 18 whose parent or guardian has consented may enter",
                   "from Canada who registered are eligible to win", "from Canada who entered are eligible",
                   "in Quebec who signed up will be entered in the draw",
                   "under 18 who entered must provide parental consent",
                   "under 18 who registered need a guardian's signature",
                   "living in Canada who signed up are welcome to enter",
                   "from Canada who entered may enter again next month")],
    *[(f"Contest closed to entrants: those {rest}.", OPEN)
      for rest in ("from Canada who entered and registered may enter",
                   "from Canada who signed up and confirmed can still enter")],
    # ... but an open predicate after the completed update does not.
    *[(f"Contest closed to entrants: those {rest}.", "closed")
      for rest in ("from Canada who entered were notified by email and will receive a laptop",
                   "from Canada who entered have been contacted and must reply within 48 hours",
                   "from Canada who entered and registered were notified",
                   "from Canada who entered in May receive $250")],
    # 2. An effective date before a restricted group keeps the restriction.
    ("Contest closed to entrants from today: those without parental consent.", OPEN),
    ("Contest closed to entrants from today: Canada residents only.", OPEN),
    ("Contest closed to entrants: those without parental consent.", OPEN),
    ("Contest closed to entrants from today: those within 10 miles of our store.", OPEN),
    ("Contest closed to entrants: those not residing in Canada.", OPEN),
    ("Contest closed to entrants: those lacking parental consent.", OPEN),
    ("Contest closed to entrants: those inside the EU.", OPEN),
    # Review: a negated description naming the draw's outcome is a
    # consolation line after the draw.
    *[(f"Contest closed to entrants: those {rest}.", "closed")
      for rest in ("without a prize, thanks for playing", "not in the winners list, thank you",
                   "not among the winners", "not winning, better luck next time")],
    # Review: so is one naming entry or progress status, which turns newcomers away ...
    *[(f"Contest closed to entrants: those {rest}.", "closed")
      for rest in ("not already registered", "not yet registered", "not registered before the deadline",
                   "not entered by the closing date", "not shortlisted", "not on the shortlist",
                   "not qualified for the finals", "without an existing entry", "without a registration",
                   "lacking a prior registration", "not already registered, thanks to everyone who entered!")],
    # ... while a consent or age qualifier stays a restriction.
    *[(f"Contest closed to entrants: those {rest}.", OPEN)
      for rest in ("not yet 18", "without prior parental consent", "without previously signed consent",
                   "not living in the US")],
    ("Contest closed to entrants from today: those without consent were notified.", "closed"),
    ("Contest closed to entrants from now on: thanks!", "closed"),
    # 3. A prior event's possessive names where the group comes from.
    ("Contest closed to entrants from Friday's livestream.", OPEN),
    ("Contest closed to entrants from last Friday's livestream.", OPEN),
    ("Contest closed to entrants from Friday's deadline.", "closed"),
    ("Contest closed to entrants from Friday's 5pm cutoff.", "closed"),
    ("Contest closed to entrants from Monday's closing ceremony.", OPEN),
    ("Contest closed to entrants from June's giveaway.", OPEN),
    # Review: an onset after the possessed event still dates the closure.
    *[(f"Contest closed to entrants from Friday's livestream {rest}.", "closed")
      for rest in ("until further notice", "onwards", "onward", "forward", "on", "through Sunday",
                   "at 8pm onwards")],
    ("Contest closed to entrants from Friday's livestream on Twitch.", OPEN),
    ("Contest closed to entrants from Friday's livestream at our store.", OPEN),
    # 4. Prize distribution to past entrants does not reopen a completed draw.
    ("Contest closed to entrants: Over 50 who entered in late May receive a laptop.", "closed"),
    ("Contest closed to entrants: Over 50 who entered in late May receive a voucher.", "closed"),
    # Every prize object either reader admits closes the same way.
    *[(f"Contest closed to entrants: Over 50 who entered in late May receive {prize}.", "closed")
      for prize in ("a GPU", "a graphics card", "a computer", "a gaming PC", "a monitor", "a keyboard",
                    "headphones", "earbuds", "a tablet", "a phone", "a camera", "a console", "a GeForce RTX 4090",
                    "an RTX 5090", "a GTX 1080", "a Founders Edition card", "a DGX Spark", "a Jetson kit",
                    "a workstation", "a desktop", "a notebook", "cash", "a gift card", "a bicycle", "a bike",
                    "a car", "a trip", "a vacation", "a television", "a TV", "a game key", "a prize",
                    "$500", "a $100 gift card", "a $1,000 prize", "$500 cash")],
    # ... while a restriction or a bare group description stays eligible.
    ("Contest closed to entrants: Over 50 who entered in late May.", OPEN),
    # 5. A future winner selection leaves the restricted draw open.
    ("Contest closed to entrants: At least 18 years old, a winner is selected from valid entries this Friday.", OPEN),
    ("Contest closed to entrants: At least 18 years old, a winner is selected from valid entries next week.", OPEN),
    ("Contest closed to entrants: At least 18 years old, a winner was notified this week.", "closed"),
    ("Contest closed to entrants: At least 18 years old, a winner is selected this coming weekend.", OPEN),
    ("Contest closed to entrants: At least 18 years old, a winner was selected this Friday.", "closed"),
    ("Contest closed to entrants: At least 18 years old, a winner is selected this past Friday.", "closed"),
    # 6. A fractional travel radius is a distance, not an elapsed time.
    ("Contest closed to entrants within a quarter of an hour of our store.", OPEN),
    ("Contest closed to entrants within a quarter-hour of our store.", OPEN),
    ("Contest closed to entrants within a quarter-hour of registration.", "closed"),
    ("Contest closed to entrants within three quarters of an hour of our store.", OPEN),
    ("Contest closed to entrants within a quarter of an hour of registration.", "closed"),
    ("Contest closed to entrants, within a quarter of an hour.", "closed"),
    # 7. Coordinated consent verbs keep the age restriction.
    ("Contest closed to entrants, under 18 whose parent or guardian has not agreed or formally consented.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or guardian has not consented.", OPEN),
    ("Contest closed to entrants: under 18 whose parent or guardian has not agreed and formally consented.", OPEN),
    ("Contest closed to entrants, over 50 who entered with friends and family received prizes.", "closed"),
    # 9. A fractional schedule after a department agent keeps the restriction.
    ("Contest closed to entrants: employees selected by Training an hour and a half ago.", OPEN),
    ("Contest closed to entrants: applicants submitted by filling out the form.", "closed"),
    ("Contest closed to entrants: employees selected by Training a day and a quarter ago.", OPEN),
    ("Contest closed to entrants: applicants submitted by training a model.", "closed"),
    # 10. A clock range does not hide the final status predicate.
    ("Contest closed to entrants: Over 50 who waited until between 5:30 and 6:00 p.m. received confirmation emails.",
     "closed"),
    ("Contest closed to entrants: Over 50 who waited until 6:00 p.m. received confirmation emails.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until half an hour past 6 p.m. received confirmation emails.",
     "closed"),
    ("Contest closed to entrants: Over 50 who waited until between five and six p.m. received confirmation emails.",
     "closed"),
    ("Contest closed to entrants: Over 50 who waited until between noon and 1 p.m. received prizes.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until between 10 and 20 people had entered.", OPEN),
    *[(f"Contest closed to entrants: Over 50 who waited until between {span} received prizes.", "closed")
      for span in ("5pm and 6pm", "17:30 and 18:00", "noon and midnight", "5:30 p.m. and 6:00 p.m.")],
    ("Contest closed to entrants: Over 50 who waited until between 5:30 and 6:00 p.m.", OPEN),
    # 11. Coordinated adverbs do not hide a completed notification.
    ("Contest closed to entrants, at least 18 years old, winners were duly and promptly notified.", "closed"),
    ("Contest closed to entrants, at least 18 years old, winners were duly notified.", "closed"),
    ("Contest closed to entrants: winners were duly and promptly notified.", "closed"),
    ("Contest closed to entrants: Over 50 who entered were duly and promptly notified.", "closed"),
]

# 8. An explicit entry window lists in both readers.
ENTRY_WINDOWS = [
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans have a 24-48 hour window to enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans have a quarter hour to enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans have a 1.5-hour window to enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans have a 24-hour window to enter.", OPEN),
    ("Winners announced on December 2 at 10 AM 50 Canadians and Americans have a half hour to enter.", OPEN),
    # A model number after the clock still hides the schedule from search.
    ("Winners announced on December 2 at 10 AM 4090 GPUs.", ("entry-announcement", "winner-result")),
]

@pytest.mark.parametrize("snippet,expected", TWENTY_NINTH_REVIEW_FOLLOW_UPS + ENTRY_WINDOWS)
def test_tmos_603_admission_regressions_in_both_readers(monkeypatch, snippet, expected):
    _assert_both_readers(monkeypatch, snippet, expected)

def test_event_grammar_nouns_are_never_landmark_names():
    """Every event noun of the venue and named-event grammars is an occasion
    in the landmark exclusion, so the lists cannot drift apart."""
    import re
    occasion = re.compile(rf"(?i:{extraction._OCCASION_HEAD})")
    grammar = [re.compile(rf"(?i:{pattern})") for pattern in (
        extraction._VENUE_EVENT_WORD, extraction._NAMED_EVENT_WORD, extraction._EVENT_NOUN)]
    vocabulary = {noun.lower() for noun in _EVENT_NOUNS} | {
        "fest", "fundraiser", "competition", "exhibition", "carnival", "meetup", "hackathon", "playoff",
        "championship", "convocation", "anniversary", "homecoming", "reopening", "symposium", "game",
        "match", "celebration", "registration", "check-in", "keynote", "webinar", "kick-off", "reception",
        "deadline", "cutoff", "cut-off", "relaunch", "closure", "event", "visit", "tour", "update", "redesign",
        "announcement", "maintenance", "outage", "draw", "drawing", "raffle", "semester", "term", "year",
        "season"}
    for noun in sorted(vocabulary):
        assert occasion.fullmatch(noun), noun
    for noun in sorted(vocabulary):
        if any(pattern.fullmatch(noun) for pattern in grammar):
            assert occasion.fullmatch(noun), noun



@pytest.mark.parametrize("fragment,expected", [
    ("At least 18 years (proof of age required)", True),
    ("At least 18 yrs, winners notified", False),
    ("At least 18 yrs., winners notified", False),
    ("at least 18 yr., winners notified", False),
    ("At least 18 yrs.", True),
    ("At least 18 yrs., US residents only", True),
    ("At least 18 years, with parental consent", True),
    ("At least 18 yrs., void where prohibited", True),
    ("At least 18 years, who entered received prizes", False),
    ("At least 18 only", True),
    ("at most 65 years", True),
    ("Under 18 prohibited by law", True),
    ("18+ excluded", True),
    ("Under 18 residents only", True),
    ("At least 18 applicants received confirmation emails", False),
    ("At least 18 (out of 50) applicants received emails", False),
    ("Over 50 excluded entries were removed", False),
    ("Under 18 applicants were notified", False),
    ("50 winners were notified", False),
    ("residing in Quebec", None),
    ("under 18 from Canada", True),
    ("under 18 who live in Canada", True),
    ("under 18-year-olds", True),
    ("over 50 from Canada were notified", False),
    ("Over 50 from Canada confirmed their entries", False),
    ("Over 50 who entered reached the finals", False),
    ("under 18 who live in Canada or have Canadian citizenship", True),
    ("under 18 at the time of entry", True),
    ("under 18 unless accompanied by a parent", True),
    ("under 18 whose parent or guardian has not consented", True),
    ("under 18 whose step-parents have not consented", True),
    ("Over 50 whose parent or guardian consented received prizes", False),
    ("Over 50 who entered while registration ran received confirmation emails", False),
    ("Over 50 who waited until registration opened received confirmation emails", False),
    ("18-year-olds must claim prizes", False),
    ("under 18 whose parents have not first explicitly consented", True),
    ("under 18 who have not submitted a signed consent form", True),
    ("under 18 who have not signed a waiver", True),
    ("Over 50 who have not submitted a signed consent form received prizes", False),
    ("under 18 whose legal guardian expressly refused", True),
    ("under 18 whose legal guardian declined", True),
    ("Over 50 whose legal guardian expressly refused received prizes", False),
    ("under 18 who are required to have parental consent", True),
    ("under 18 who are eligible to be selected", True),
    ("Over 50 who are required to have parental consent received prizes", False),
])
def test_counted_fragment_separates_age_bounds_from_counted_updates(fragment, expected):
    assert extraction._counted_fragment_is_eligibility(fragment) is expected


@pytest.mark.parametrize("predicate,finite", [
    (" submitted by filling out the form", True),
    (" submitted by clicking the link", True),
    (" submitted by means of the portal", True),
    (" selected by marketing", False),
    (" selected by the sponsor only", False),
    (" selected by Boeing only", False),
    (" notified of ineligibility only", False),
    (" chosen as judges", False),
    (" selected a winner", True),
    (" selected by marketing in Canada", False),
    (" selected by engineering in the U.S.", False),
    (" submitted by mailing in the form", True),
    (" submitted by shipping their completed forms", True),
    (" submitted by purchasing a qualifying product", True),
    (" submitted by shipping this form", True),
    (" selected by sourcing this year", False),
    (" selected by purchasing this year", False),
    (" selected by marketing through regional offices", False),
    (" selected by marketing their own teams", False),
    (" submitted by staffing this month", False),
    (" submitted by shipping completed forms", True),
    (" submitted by recruiting agencies", False),
    (" selected by training in Canada", False),
    (" selected by printing out the form", True),
    (" selected by Training every Friday", False),
    (" selected by Training this Friday", False),
    (" selected by Training the following Friday", False),
    (" selected by testing every Friday build", True),
    (" selected by testing every other build", True),
    (" selected by Training every Fri.", False),
    (" selected by Training every Fri", False),
    (" selected by Training every Thurs.", False),
    (" selected by Training every Friday afternoon", False),
    (" selected by Training this Monday morning", False),
    (" selected by Training this December", False),
    (" selected by Training next Jan.", False),
    (" selected by Training every October", False),
    (" selected by Training last May", False),
    (" selected by testing every Fri. build", True),
    (" selected by testing every Friday afternoon build", True),
    (" selected by testing every December build", True),
    (" selected by testing this may", True),
    (" selected by testing every sat", True),
    (" selected by Training every weekday afternoon", False),
    (" selected by Training every weekend morning", False),
    (" selected by Training the first Fri. of the month", False),
    (" selected by Training the 2nd Tues. of each month", False),
    (" selected by Training every Friday morning", False),
    (" selected by testing every weekday afternoon build", True),
    (" selected by testing every Friday morning build", True),
    (" selected by testing the first Fri. build", True),
])
def test_status_participle_needs_an_agent_not_a_means_gerund(predicate, finite):
    assert extraction._group_has_finite_predicate(predicate) is finite


@pytest.mark.parametrize("lead,unclosed", [
    ("‘Awards’ are pending — ", False),
    ("'Awards' were pending - ", False),
    ("‘Winners’ names — ", True),
    ("Notice: 'Sponsors' update: ", True),
    ("Notice: ‘", True),
    ("'Awards' aren't pending — ", False),
    ("‘Awards’ won’t be pending — ", False),
    ("'Awards' isn't pending - ", False),
])
def test_a_verb_after_a_plural_apostrophe_closes_the_quote(lead, unclosed):
    assert extraction._has_unclosed_single_quote(lead) is unclosed


@pytest.mark.parametrize("remainder,separate", [
    (" 2025 and entrants were notified", False),
    (" 2025 but winners were emailed", False),
    (" 50 local residents can still enter", True),
    (" 2025 entrants were notified", True),
    (" 24 hours remain", True),
    (" 2 entries per person", True),
    (" 4090 GPUs", False),
    (" 50 and more residents can still enter", True),
    (" 2025 on Twitch and winners were notified", False),
    (" 50 local residents can still enter", True),
])
def test_a_conjunction_after_a_post_clock_number_is_no_counted_clause(remainder, separate):
    clock = extraction._CLOCK_TIME_TAIL.match(" at 10 AM")
    assert extraction._numeric_tail_is_separate(remainder, clock) is separate


# Each pattern is timed in the call mode the classifier uses: anchored
# ``match`` for the leading-whitespace patterns, ``search`` for the closing-quote scan.
@pytest.mark.parametrize("pattern,mode,prefix,unit,suffix", [
    ("_SEPARATE_CLAUSE_LEAD", "match", "without ", "further ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within ", "the ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "", " ", "from x"),
    ("_COMMA_ELIGIBILITY_FRAGMENT", "match", "", " ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within twenty", "-", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within the next 3", " ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from the team", " ", "x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", "", " ", "from x"),
    ("_COUNTED_STATUS", "search", "", "wer ", "x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by marketing", " ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within ", "1-", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from ", "a", " with x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from mid", "-", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the ", "a", ""),
    ("_AGE_ATTACHED_QUALIFIER", "match", " who", " are", "1"),
    ("_RESTRICTIVE_PREDICATE", "search", "", "are ", "x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by ", "a", "in!"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by ", "ing", "!"),
    ("_COUNTED_CLAUSE_TAIL", "match", "2025 ", "and ", "x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "2025 ", "abc ", "x"),
    ("_COUNTED_FRAGMENT", "match", "at least 18", " years", "x"),
    ("_COUNTED_FRAGMENT", "match", "", " ", "at least x"),
    ("_BOUND_TAIL", "match", " years", " ", "x"),
    ("_BOUND_TAIL", "match", "", " ", "years x"),
    ("_PREDICATIVE_RESTRICTION", "match", "prohibited", " ", "x"),
    ("_PREDICATIVE_RESTRICTION", "match", "", " ", "prohibited x"),
    ("_POST_YEAR_CLAUSE", "match", "", " ", "and x"),
    ("_POST_YEAR_CLAUSE", "match", " and", " ", "x"),
    ("_CLOSE_SINGLE_QUOTE", "search", "s\u2019", " ", "x"),
    ("_CLOSE_SINGLE_QUOTE", "search", "", "ab\u2019 ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within about ", "more ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within the last 10", " ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of ", "Ab", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from the ", "marketing", " team"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " at the", " ", "x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose", " parents", "1"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of ", "Ab ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the ", "store ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the site", " ", "x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose", " legal", " have"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from the 5th", " ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within the last", " ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within ", "a half ", "x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by shipping", " ", "x"),
    ("_SUBMISSION_MEANS", "match", "by shipping", " ", "x"),
    ("_SUBMISSION_MEANS", "match", "by shipping ", "completed ", "x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose", " parent or", " x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose step", "-a", " have"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from the 2nd", " School", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the ", "U.", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of Cyber Monday", " EST", "x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "2025 on ", "and ", "x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by testing", " ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from the 3rd annual", " district", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from this morning", "'s", "x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "2025 a ", "and ", "x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "2025 ", "where ", "winners"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a or", " b", " has"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a", " can", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of the university", " music", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from the 11th", " regional", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of Cyber Monday", " CEST", "x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by marketing out", " of", "x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a ", "b ", "x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and ", "b ", "x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b or", " c", " x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose legal", "-a", " cannot"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a", " yet", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of the university's", " 10th", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from the 11th", " north-west", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from the 11th north", "-west", "x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training every", " other", "x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training the next business", " ", "x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training each year", " ", "x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and ", "bly ", "x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b or", " c d", " cannot"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from the 2nd a", "-b", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from the 5th", " u.s.", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from the 5th", " a.", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "from the 11th north", "\u2011west", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of Stanford", " University", "\u2019s x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of Stanford University\u2019s", " annual", " x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have until", " x", " y"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and ", "family ", "x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a has not", " xly", ""),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a has not", " been", ""),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training every two", " ", "x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training the past", " two", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of the university's festival", " a", " lot"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have until", " x,", " y"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a has not", " xly and yly", ""),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of the university's festival", " a-b", " lot"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b can enter", " ", "x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have until x to enter for", " a", " x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b can register the", " x", " y"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b can enter for prize", " x", " y"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of the university", " of A", "\u2019s x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of the university", ", A", "\u2019s x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of the university of", " A &", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of A", " of the B", "\u2019s x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of D", ".C", " x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have until", " 2030-12-31", " y"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have until", " 12/31/2030", " y"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have", " still", " x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have plenty of", " time", " x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b are still", " able", " x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a has not", " first", ""),
    ("_AGE_ATTACHED_QUALIFIER", "match", " who have not", " first xly", " y"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training the first monday of", " the", "x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training the first", " monday", "x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training a", " few", " x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training a few", " days", " x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training every", " friday", " x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training this friday", " ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of Stanford", " University", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of Stanford University", " spring", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of the University", " of A", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of A", " graduation", " hall"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose legal guardian", " expressly", " x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose legal guardian", " first", " refused"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b or", " c", " refused"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have 24", " more", " x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b can enter the", " 2030", " x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have", " 24 hours", " x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have", " about", " 24 hours x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have", " two to", " three days x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have plenty of time", " left", " x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b c", " d", " refused"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b or", " c d", " refused"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose designated", " legal", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the", " Eiffel", " Tower x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the Eiffel Tower", " of A", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the Tower of", " A and", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the A", " Tower", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of Stanford University", " freshman", " x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training every Fri", ".", " x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training every Friday", " afternoon", " x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training this", " December", " x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training the", " Sun.", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the A Tower", " by", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of Stanford University", " annual", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of A", " b", " deadline x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the", " Louvre", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the ", "Acropolis", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the ", "s", "x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b c", " has", " x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b c has", " not", " x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b c d", " has not", " consented"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have between", " 2 and", " x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have", " 1.5", " hours x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training every weekday", " afternoon", " x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training the first", " Fri.", " x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training every", " morning", " x"),
    ("_INLINE_PERIOD", "findall", "", "1.5 approx. ", "x"),
    ("_INLINE_PERIOD", "findall", "", "1 hrs. a ", "x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b c has", " not not", " x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b c", " has", " refused x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have from", " 2 to", " x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have between", " 45 minutes and", " x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have between 45", " minutes", " x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have from", " 30 mins. to", " x"),
    ("_INLINE_PERIOD", "findall", "", "two hrs. a ", "x"),
    ("_INLINE_PERIOD", "findall", "", "18 yrs., ", "x"),
    ("_INLINE_PERIOD", "findall", "", "twenty ", "x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b c", " refuses", " x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b c has not given", " their", " consent"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b c has not given", " written", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the", " London", " Eye x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the", " A", "s"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of Stanford University", " New", " Orientation x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of Stanford University", " in-person", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 24 hours of A", " University", " Graduation x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training the first Friday", " afternoon", " x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training the first Fri.", " afternoon", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the", " A", " Date x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the", " A", " LX x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the", " Pre-", "Sale x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the A", "-B", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the Houses of", " A", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the", " Spring", " Opera x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within", " 45 minutes to", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 45", " minutes", " to one x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have", " 45 minutes to", " x"),
    ("_COUNTED_CLAUSE_TAIL", "match", "50 a and b have 24", " business", " hrs. x"),
    ("_INLINE_PERIOD", "findall", "", "24 business hrs. a ", "x"),
    ("_INLINE_PERIOD", "findall", "", "30 mins. - 1 ", "x"),
    ("_CLOCK_ABBREV_PERIOD", "findall", "", "six p.m. ", "x"),
    ("_CLOSURE_CLOCK_PERIOD", "findall", "", "5 p.m. (ET) ", "x"),
    ("_CLOSURE_CLOCK_PERIOD", "findall", "", "ten p.m", "x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b c has withheld", " their", " x"),
    ("_AGE_ATTACHED_QUALIFIER", "match", " whose a b c", " withholds their", " x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training the first", " and third", " Friday x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training the first", ", third", " day x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training the first week of the", " school", " x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training the first", " week", " of each month x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the District of", " Ab", " x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the District of A", ", B", " Dance x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the Hall of", " Ab", " Induction x"),
    ("_INLINE_PERIOD", "findall", "", "30 mins. - one ", "x"),
    ("_INLINE_PERIOD", "findall", "", "30 mins. & ", "x"),
    ("_SINGLE_LETTER_PERIOD", "findall", "", "5 p\x00m. A ", "x"),
    ("_CLOSURE_CLOCK_PERIOD", "findall", "", "5 p.m. Friday ", "x"),
    ("_CLOSURE_CLOCK_PERIOD", "findall", "", "5 p.m. Ab Cd ", "x"),
    ("_CLOSURE_CLOCK_PERIOD", "findall", "5 p.m.", " Ab", " Day x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the University of", " Ab", " Gala x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of the State of", " Abs", " x"),
    ("_INLINE_PERIOD", "findall", "", "30 mins. -- ", "x"),
    ("_CLOSURE_CLOCK_PERIOD", "findall", "", "5 p.m. - 6 ", "x"),
    ("_CLOSURE_CLOCK_PERIOD", "findall", "", "six thirty p.m. -- ", "x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 minutes of", " Ab", " LX x"),
    ("_SEPARATE_CLAUSE_LEAD", "match", "within 30 mins.", " of", " x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training each pay", " period", " x"),
    ("_PARTICIPLE_COMPLEMENT", "match", "by training the first calendar", " day", " of x"),
])
def test_touched_patterns_stay_linear_on_adversarial_input(pattern, mode, prefix, unit, suffix):
    call = getattr(getattr(extraction, pattern), mode)

    def elapsed(repeat):
        text = prefix + unit * repeat + suffix
        start = time.perf_counter()
        call(text)
        return time.perf_counter() - start

    elapsed(1000)  # warm up
    small, large = elapsed(20_000), elapsed(160_000)
    # Linear: 8x input stays well under quadratic growth (64x) with generous noise room.
    assert large < max(small * 32, 0.05)


@pytest.mark.parametrize("snippet", [
    "‘Awards’ are " * 3000 + "— Contest closed to entrants’ family only.",
    "Contest closed to entrants, from " + "a " * 8000,
    "Winners announced on December 2 at 10 AM, 2025 " + "and " * 4000,
    "Contest closed to entrants: applicants submitted by " + "a" * 15000 + "ing",
    "Contest closed to entrants: employees selected by Training the first" + " " * 15000 + "x",
    "Contest closed to entrants, under 18 whose guardian has withheld" + " their" * 2500 + " x",
    "Contest closed to entrants, within 30 minutes of the Houses of" + " Ab" * 5000 + " x",
    "Contest closed to entrants: Over 50 who waited until around six" + " p.m" * 3000 + " x",
    "Winners announced on December 2 at 10 AM 50 Canadians and Americans have 24" + " business" * 1500,
    "Contest closed to entrants: Over 50 who waited until around six" + " thirty" * 3000 + " pm x",
    "Contest closed to entrants, within 30 minutes of the District of" + " Ab" * 5000 + " x",
    "Contest closed to entrants, at least 18 years, the" + " five" * 3000 + " winners informed by email.",
    "Contest closed to entrants, at least 18 years, winners" + " already" * 3000 + " informed by email.",
    "Contest closed to entrants, under 18 whose guardian has withheld" + " his" * 2500 + " signed consent.",
    "Winners announced on December 2 at 10 AM 50 Canadians and Americans have 30" + " mins. -" * 1500,
    "Contest closed to entrants: employees selected by Training the first week of the" + " school" * 2500,
    "Contest closed to entrants: Over 50 who waited until 5:30" + " p.m. -" * 2000 + " x",
    "Contest closed to entrants, under 18 until six" + " thirty" * 3000 + " p.m. Adults x",
    "Contest closed to entrants, within 30 minutes of" + " Super" * 3000 + " LX.",
    "Contest closed to entrants, under 18 whose guardian has withheld his" + " prior" * 2500 + " signed consent.",
    "Contest closed to entrants, under 18 whose guardian has not signed a" + " parental" * 2000 + " waiver.",
    "Winners announced on December 2 at 10 AM 50 Canadians and Americans have 1.5" + " to two" * 2000 + " hours",
    "Contest closed to entrants, at least 18 years, each" + " every" * 3000 + " winner informed by email.",
    "Contest closed to entrants: employees selected by Training each" + " pay" * 3000 + " period.",
])
def test_classifier_stays_fast_on_long_synthetic_metadata(snippet):
    start = time.perf_counter()
    for source in ("feed", "search"):
        terminal_discovery_reason(TITLE, snippet[:16000], now=NOW, source=source)
    assert time.perf_counter() - start < 0.5


@pytest.mark.parametrize("remainder,origin,predicate", [
    (" Canada confirmed their entries", True, True),
    (" reached the finals", False, True),
    (" Canada and the US were notified", True, True),
    (" in Canada or have Canadian citizenship", False, False),
    (" restricted jurisdictions", True, False),
    (" Canada barred from entry", True, False),
    (" the listed countries", True, False),
    (" a valid ID", False, False),
    (" Quebec unless accompanied by a guardian", True, False),
    (" countries sanctioned by the US", True, False),
    (" Canada collected prizes", True, True),
    (" while registration was open received confirmation emails", False, True),
    (" while registration was open", False, False),
    (" in Quebec while attending school", False, False),
    (" in Quebec while their parents are stationed abroad", False, False),
    (" in Quebec while their parents work abroad", False, False),
    (" Quebec while their guardian has not yet consented", True, False),
    (" while school is officially closed", False, False),
    (" while registration ran received confirmation emails", False, True),
    (" until voting started received confirmation emails", False, True),
    (" until voting started", False, False),
    (" until Friday received confirmation emails", False, True),
    (" until Friday", False, False),
    (" until next week received prizes", False, True),
    (" until registration opened received confirmation emails", False, True),
    (" until registration opened", False, False),
    (" while attending school", False, False),
    (" unless accompanied by a parent", False, False),
    (" while in restricted areas", False, False),
    (" until the end of Friday received confirmation emails", False, True),
    (" until the end of Friday", False, False),
    (" until the deadline received confirmation emails", False, True),
    (" until the deadline", False, False),
    (" until the deadline passed", False, False),
    (" until the deadline has passed received prizes", False, True),
    (" until the end of the week received prizes", False, True),
    (" until the end of voting", False, False),
    (" until the last minute received prizes", False, True),
    (" until the contest opened received prizes", False, True),
    (" until the contest opened", False, False),
    (" until the deadline neared", False, False),
    (" until the deadline got closer", False, False),
    (" until the minute hand moved", False, False),
    (" until the deadline were notified", False, True),
    (" until Friday got confirmation emails", False, True),
    (" until Friday reached the finals", False, True),
    (" until the deadline got confirmation emails", False, True),
    (" until Friday closed their accounts", False, True),
    (" until Friday had received prizes", False, True),
    (" until the deadline had passed", False, False),
    (" until the deadline drew to a close", False, False),
    (" until the draw took place", False, False),
    (" until the deadline expired", False, False),
    (" until the deadline was extended", False, False),
    (" until Friday passed", False, False),
    (" in Canada or have not expressly consented", False, False),
    (" until last Friday got confirmation emails", False, True),
    (" until this Friday got confirmation emails", False, True),
    (" until Christmas received confirmation emails", False, True),
    (" until New Year's Eve received confirmation emails", False, True),
    (" until close of business received prizes", False, True),
    (" until COB received prizes", False, True),
    (" until last Friday", False, False),
    (" until Christmas", False, False),
    (" until close of business", False, False),
    (" until last Friday passed", False, False),
    (" a signed consent form", False, False),
    (" a signed consent form received prizes", False, True),
    (" in Canada or have not first explicitly consented", False, False),
    (" in Canada or have not first explicitly consented received prizes", False, True),
    (" until early Friday received confirmation emails", False, True),
    (" until late December received confirmation emails", False, True),
    (" until early morning received confirmation emails", False, True),
    (" until early Friday", False, False),
    (" until early morning shoppers left", False, False),
    (" until the official entry deadline received confirmation emails", False, True),
    (" until the final submission deadline received confirmation emails", False, True),
    (" until the extended entry cutoff received confirmation emails", False, True),
    (" until the official entry deadline", False, False),
    (" until the official entry deadline passed", False, False),
    (" until the store closed that day", False, False),
    (" to have parental consent", False, False),
    (" to first have parental consent", False, False),
    (" to be selected", False, False),
    (" to have been notified", False, False),
    (" to have parental consent received prizes", False, True),
    (" to win received prizes", False, True),
    (" until around six thirty pm received confirmation emails", False, True),
    (" until around four forty-five pm received confirmation emails", False, True),
    (" until around six thirty pm", False, False),
    (" until around six thirty people had entered", False, False),
    (" winners already informed by email", False, True),
    (" the five winners informed by email", False, True),
    (" entrants already referred by a member", False, False),
])
def test_attached_group_main_predicate_ignores_descriptions(remainder, origin, predicate):
    assert extraction._attached_group_has_main_predicate(remainder, origin) is predicate


def test_attached_group_predicate_scan_stays_linear():
    def elapsed(repeat):
        text = " Canada or have " * repeat + "x"
        start = time.perf_counter()
        extraction._attached_group_has_main_predicate(text, True)
        return time.perf_counter() - start

    elapsed(1000)
    small, large = elapsed(10_000), elapsed(80_000)
    assert large < max(small * 32, 0.05)


@pytest.mark.parametrize("remainder,predicate", [
    (" unless accompanied by a parent", False),
    (" unless disqualified received prizes", True),
    (" if eligible have been notified", True),
    (" while attending school", False),
    (" while attending school were notified", True),
    (" unless their parents consented", False),
    (" while in restricted areas", False),
    (" until age 19", False),
    (" unless a guardian can consent", False),
    (" unless a guardian can consent received prizes", True),
    (" unless a parent or guardian has consented", False),
    (" unless a parent or guardian has consented were notified", True),
    (" until Friday received prizes", True),
])
def test_a_leading_condition_hides_no_main_predicate(remainder, predicate):
    assert extraction._condition_has_main_predicate(remainder) is predicate


@pytest.mark.parametrize("unit", [" unless x has consented", " while attending x"])
def test_leading_condition_scan_stays_linear(unit):
    def elapsed(repeat):
        text = unit * repeat + " y"
        start = time.perf_counter()
        extraction._condition_has_main_predicate(text)
        return time.perf_counter() - start

    elapsed(1000)
    small, large = elapsed(10_000), elapsed(80_000)
    assert large < max(small * 32, 0.05)


@pytest.mark.parametrize("unit", [" until the end of", " until the end of the end of x", " until the x",
                                  " until the deadline x", " until friday got", " until the deadline had",
                                  " until the deadline drew to a", " until x passed the",
                                  " until the draw happened", " until x started approaching",
                                  " until last friday got", " until close of business", " until last last",
                                  " until new year's", " until coming christmas eve 2030", " a signed",
                                  " or have not first", " or have not first xly", " until christmas x",
                                  " until the following friday x", " until christmas morning night",
                                  " until early", " until early friday x", " until late early morning",
                                  " until the official entry", " until the a b c deadline x",
                                  " to have", " to not first be", " to have been x",
                                  " until just before", " until just before noon x", " until our",
                                  " until our official entry", " until early on", " until early on friday x",
                                  " until around around", " to have already", " to be formally and",
                                  " to have not yet been x", " until about 100 x",
                                  " until around 5:30", " until around 5:30 x", " until late at",
                                  " until late at night x", " until this", " until this deadline x",
                                  " until around six thirty", " until six forty five a", " winners already",
                                  " the five winners", " already informed", " his signed"])
def test_until_time_object_scan_stays_linear(unit):
    def elapsed(repeat):
        text = unit * repeat + " y"
        start = time.perf_counter()
        extraction._attached_group_has_main_predicate(text, False)
        return time.perf_counter() - start

    elapsed(1000)
    small, large = elapsed(10_000), elapsed(80_000)
    assert large < max(small * 32, 0.05)


@pytest.mark.parametrize("unit", [" while x was open", " until x opened", " while x ran",
                                  " until voting started", " until friday", " until a or b has x",
                                  " until x can y"])
def test_embedded_while_clause_scan_stays_linear(unit):
    def elapsed(repeat):
        text = unit * repeat + " y"
        start = time.perf_counter()
        extraction._attached_group_has_main_predicate(text, False)
        return time.perf_counter() - start

    elapsed(1000)
    small, large = elapsed(10_000), elapsed(80_000)
    assert large < max(small * 32, 0.05)


@pytest.mark.parametrize("sentence,cut", [
    (" on December 2 at 10 AM 50 Canadians and Americans have 1.5 hours to enter. Next",
     " on December 2 at 10 AM 50 Canadians and Americans have 1.5 hours to enter"),
    (" on December 2 at 10 AM 50 Canadians and Americans have approx. 24 hours to enter. Next",
     " on December 2 at 10 AM 50 Canadians and Americans have approx. 24 hours to enter"),
    (" on December 2. 5 more", " on December 2"),
    (" on December 2 approx. Next", " on December 2 approx"),
    (" have 24 hrs. to enter. Next", " have 24 hrs. to enter"),
    (" have ca. 24 hours. Next", " have ca. 24 hours"),
    (" on December 2 at 10 hrs. Next", " on December 2 at 10 hrs"),
])

def test_announced_sentence_keeps_decimal_and_hedge_periods(sentence, cut):
    assert extraction._first_sentence(sentence) == cut


@pytest.mark.parametrize("text,scheduled", [
    ("december 2.2025", False),
    ("december 2 2025", False),
    ("december 2", True),
    ("december 2 at 10 am have 1.5 to two hours to enter", True),
    ("december 2 at 10 am have between 1.5 and two hours to enter", True),
    ("december 2.2025 and two days later", False),
    ("december 2.2025 and 2 days", False),
    ("december 2 have 1.125 hours to enter", True),
])
def test_calendar_reader_keeps_only_a_decimal_count_point(text, scheduled):
    assert extraction._calendar_verdict(text, NOW.date(), True) is scheduled


@pytest.mark.parametrize("text,words", [
    ("until around 5:30 pm received", ["until", "around", "5:30", "pm", "received"]),
    ("until 11:59 pm ET", ["until", "11:59", "pm", "ET"]),
    ("about 100 people", ["about", "100", "people"]),
])
def test_attached_words_keep_a_colon_clock_time_whole(text, words):
    assert extraction._ATTACHED_WORD.findall(text) == words


def _scales_linearly(run, unit):
    def elapsed(repeat):
        text = unit * repeat + " y"
        start = time.perf_counter()
        run(text)
        return time.perf_counter() - start

    elapsed(1000)
    small, large = elapsed(10_000), elapsed(80_000)
    assert large < max(small * 32, 0.05)


@pytest.mark.parametrize("unit", [" 9 a.m. - Friday", " 9 a.m. - Fri., Jan. 3", " 9 a.m. - Jan 3 at",
                                  " 9 a.m. US", " 5 p.m. -", " 9 a.m. - Friday, "])
def test_dated_clock_range_mask_stays_linear(unit):
    _scales_linearly(extraction._CLOSURE_CLOCK_PERIOD.findall, unit)


@pytest.mark.parametrize("unit", [" 1 hr.'s", " 1 hr.' ", " 2 hrs.'s drive", " 30 min.\u2019"])
def test_possessive_unit_mask_stays_linear(unit):
    _scales_linearly(extraction._mask_inline_periods, unit)


@pytest.mark.parametrize("unit", [" minutes of WrestleMania", " minutes of Terminal 2", " of Comic-Con 2025",
                                  " 30 minutes of Gate", " minutes of A B C D 40"])
def test_travel_edition_number_scan_stays_linear(unit):
    import re
    elapsed_time = re.compile(extraction._ELAPSED_TIME, re.I)
    _scales_linearly(elapsed_time.findall, unit)


@pytest.mark.parametrize("unit", [" every two pay", " every two pay periods", " 2 billing", " each 3 work"])
def test_counted_compound_period_scan_stays_linear(unit):
    import re
    recurring = re.compile(extraction._RECURRING_PERIOD, re.I)
    _scales_linearly(recurring.findall, unit)


@pytest.mark.parametrize("unit", [" each of the", " has withheld a parental", " has not signed the"])
def test_consent_and_partitive_scans_stay_linear(unit):
    def run(text):
        extraction._attached_group_has_main_predicate(text, False)
    _scales_linearly(run, unit)


@pytest.mark.parametrize("text,scheduled", [
    ("december 2 have 1.5 to two mos. to enter", True),
    ("december 2 have between 2 mos. and 3 mos. to enter", True),
    ("december 2 have 1.5 hrs. to enter", True),
    ("december 2.2025", False),
    ("december 2.2025 and 2 mos.", False),
])
def test_calendar_reader_shares_the_counted_unit_list(text, scheduled):
    assert extraction._calendar_verdict(text, NOW.date(), True) is scheduled


def test_decimal_span_and_counted_entry_share_one_unit_list():
    assert extraction._COUNTED_TIME_UNIT in extraction._DECIMAL_SPAN_TAIL


def test_refusal_and_signing_share_one_consent_object():
    assert extraction._CONSENT_OBJECT in extraction._CONSENT_COMPLEMENT
    assert extraction._CONSENT_OBJECT in extraction._CONSENT_FORM


def test_counted_and_bare_recurring_periods_share_one_compound_list():
    assert extraction._COMPOUND_PERIOD in extraction._COUNTED_PERIOD
    assert extraction._COMPOUND_PERIOD in extraction._RECURRING_PERIOD


@pytest.mark.parametrize("unit", [" 5 p.m. - 6 o'", " 9 a.m. - Fri., 3 Dec.", " 9 a.m. - 3 Dec. at",
                                  " 5 p.m. - twelve mid"])
def test_oclock_and_day_first_clock_range_stays_linear(unit):
    _scales_linearly(extraction._CLOSURE_CLOCK_PERIOD.findall, unit)


@pytest.mark.parametrize("unit", [" minutes of Las Vegas UFC", " minutes of Comic-Con Street", " of Karl-Marx-Strasse",
                                  " minutes of Atlantic City Comic", " of Rue Saint-Denis 5", " Karl-Marx-Strasse",
                                  " minutes of A-B-C-D-E-F"])
def test_branded_edition_and_street_scan_stays_linear(unit):
    import re
    elapsed_time = re.compile(extraction._ELAPSED_TIME, re.I)
    _scales_linearly(elapsed_time.findall, unit)


@pytest.mark.parametrize("unit", [" one and a", " 1.5 to a couple of", " two and a half", " a dozen"])
def test_written_fraction_count_scan_stays_linear(unit):
    import re
    count_range = re.compile(extraction._TIME_COUNT_RANGE, re.I)
    _scales_linearly(count_range.findall, unit)
    _scales_linearly(lambda text: extraction._calendar_verdict("december 2" + text, NOW.date(), True), unit)


@pytest.mark.parametrize("unit", [" the next pay", " this pay period", " the following billing", " last work"])
def test_relative_compound_period_scan_stays_linear(unit):
    import re
    schedule = re.compile(extraction._SCHEDULE_PHRASE, re.I)
    _scales_linearly(schedule.findall, unit)


@pytest.mark.parametrize("unit", [" winners and", " runners up", " has withheld his signed liability"])
def test_coordinated_subject_and_consent_scan_stays_linear(unit):
    def run(text):
        extraction._attached_group_has_main_predicate(text, False)
    _scales_linearly(run, unit)


@pytest.mark.parametrize("text,scheduled", [
    ("december 2 have one and a half hours to enter", True),
    ("december 2 have 1.5 to a couple of mos. to enter", True),
    ("december 2 have 1.5 to two and a half hours to enter", True),
    ("december 2.2025", False),
])
def test_calendar_reader_keeps_written_fraction_and_fuzzy_endpoints(text, scheduled):
    assert extraction._calendar_verdict(text, NOW.date(), True) is scheduled


def test_consent_regex_and_predicate_scan_share_one_noun_set():
    """Every noun the predicate scan accepts is a consent object to the regex
    (a document behind its qualifier), so the two cannot drift apart."""
    import re
    nouns = extraction._CONSENT_HEAD_NOUNS + extraction._CONSENT_DOCUMENT_NOUNS
    assert extraction._CONSENT_NOUN == {form for noun in nouns for form in (noun, noun + "s")}
    for noun in extraction._CONSENT_HEAD_NOUNS:
        assert re.fullmatch(extraction._CONSENT_OBJECT, f"his signed {noun}", re.I), noun
    for noun in extraction._CONSENT_DOCUMENT_NOUNS:
        for form in (noun, noun + "s"):
            assert re.fullmatch(extraction._CONSENT_OBJECT, f"his signed liability {form}", re.I), form
    for required in ("release", "agreement", "form", "slip", "document", "waiver", "authorization",
                     "approval", "permission"):
        assert required in extraction._CONSENT_NOUN


def test_every_schedule_branch_shares_one_compound_period_list():
    """Bare recurring, counted, relative and demonstrative branches all read
    the same compound period list."""
    assert extraction._COMPOUND_PERIOD in extraction._PERIOD_UNIT
    assert extraction._COMPOUND_PERIOD in extraction._PERIOD_UNIT_AFTER_THE
    assert extraction._COMPOUND_PERIOD in extraction._COUNTED_PERIOD
    assert extraction._PERIOD_UNIT in extraction._RECURRING_PERIOD
    assert extraction._PERIOD_UNIT in extraction._SCHEDULE_PHRASE
    assert extraction._PERIOD_UNIT in extraction._SCHEDULE_WORD


def test_decimal_span_and_counted_entry_share_one_count():
    assert extraction._TIME_COUNT in extraction._DECIMAL_SPAN_TAIL
    assert extraction._TIME_COUNT in extraction._TIME_COUNT_RANGE


@pytest.mark.parametrize("unit", [" 5 p.m. - around", " 9 a.m. - Fri., six o'", " 5 p.m. - approx.",
                                  " 9 a.m. - Fri.,"])
def test_approximate_and_weekday_second_clock_stays_linear(unit):
    _scales_linearly(extraction._CLOSURE_CLOCK_PERIOD.findall, unit)
    _scales_linearly(lambda text: extraction._ABBREV_PERIOD.sub("", text), unit)


@pytest.mark.parametrize("unit", [" minutes of the San Diego", " minutes of WrestleMania", " of the Florida",
                                  " minutes of Biel-Bienne 2502", " of the Great Plains Keys"])
def test_geographic_head_and_brand_numeral_scan_stays_linear(unit):
    import re
    elapsed_time = re.compile(extraction._ELAPSED_TIME, re.I)
    _scales_linearly(elapsed_time.findall, unit)


@pytest.mark.parametrize("unit", [" has withheld a duly", " properly executed", " not returned his signed",
                                  " each of the", " winners and each of", " as of may"])
def test_consent_adverb_and_partitive_scan_stays_linear(unit):
    def run(text):
        extraction._attached_group_has_main_predicate(text, False)
        extraction._attached_group_has_main_predicate(text, False, "withheld")
    _scales_linearly(run, unit)


@pytest.mark.parametrize("unit", [" one hour and", " 2 hrs. &", " one and a quarter", " 1.5 thru"])
def test_mixed_unit_span_scan_stays_linear(unit):
    import re
    predicate = re.compile(extraction._COUNTED_ENTRY_PREDICATE, re.I)
    _scales_linearly(predicate.findall, unit)
    _scales_linearly(lambda text: extraction._calendar_verdict("december 2" + text, NOW.date(), True), unit)


@pytest.mark.parametrize("unit", [" this upcoming pay", " a pay period", " this coming"])
def test_relative_compound_period_word_scan_stays_linear(unit):
    import re
    schedule = re.compile(extraction._SCHEDULE_WORD, re.I)
    _scales_linearly(schedule.findall, unit)


@pytest.mark.parametrize("text,scheduled", [
    ("december 2 have one hour and 30 minutes to enter", True),
    ("december 2 have one and a quarter hrs. to enter", True),
    ("december 2 have 1.5 thru a few days to enter", True),
])
def test_calendar_reader_keeps_mixed_unit_and_thru_spans(text, scheduled):
    assert extraction._calendar_verdict(text, NOW.date(), True) is scheduled


def test_consent_regex_and_scan_share_participles_and_handover_verbs():
    """The consent-object regex and the attached-group scan read one list of
    document participles and one list of hand-over verbs."""
    import re
    for participle in extraction._CONSENT_DOCUMENT_PARTICIPLES:
        assert participle in extraction._CONSENT_OBJECT_PARTICIPLE
        assert participle in extraction._CONSENT_OBJECT_ADJECTIVE
        assert re.fullmatch(extraction._CONSENT_OBJECT, f"a duly {participle} parental waiver", re.I), participle
    for verb in extraction._CONSENT_HANDOVER_VERBS:
        assert verb in extraction._CONSENT_TRANSFER_VERB
        assert re.fullmatch(extraction._CONSENT_FORM + r".*", f"{verb} his signed parental waiver", re.I), verb


@pytest.mark.parametrize("unit", [" WrestleMania X", " Super Bowl V. ", " Way-Out-West I.", " Louis V. G"])
def test_edition_letter_period_mask_stays_linear(unit):
    _scales_linearly(lambda text: extraction._EDITION_LETTER_PERIOD.sub("", text), unit)


def test_relative_past_reads_the_compound_period_list():
    assert extraction._COMPOUND_PERIOD in extraction._RELATIVE_PAST


@pytest.mark.parametrize("unit", [" 5 p.m. - a little after", " 5 p.m. - half past", " 5 p.m. - a quarter to",
                                  " 5 p.m. - right around"])
def test_hedged_and_spoken_second_clock_stays_linear(unit):
    _scales_linearly(extraction._CLOSURE_CLOCK_PERIOD.findall, unit)


@pytest.mark.parametrize("unit", [" WrestleMania X. A", " Super Bowl V. I", " of the Outer Banks",
                                  " the Great Sand", " Festival of the"])
def test_edition_sentence_letter_and_geographic_head_stay_linear(unit):
    import re
    _scales_linearly(lambda text: extraction._EDITION_LETTER_PERIOD.sub("", text), unit)
    _scales_linearly(re.compile(extraction._ELAPSED_TIME, re.I).findall, unit)


@pytest.mark.parametrize("unit", [" has not filled out the duly", " signed off on", " turned in his signed",
                                  " the winners were", " have already been", " as of may 2030"])
def test_phrasal_consent_and_passive_notice_scan_stays_linear(unit):
    import re
    consent = re.compile(extraction._CONSENT_FORM, re.I)
    _scales_linearly(consent.findall, unit)

    def run(text):
        extraction._attached_group_has_main_predicate(text, False)
        extraction._attached_group_has_main_predicate(text, False, "filled")
        extraction._opens_with_result_update(text)
    _scales_linearly(run, unit)


@pytest.mark.parametrize("unit", [" a matter of", " one day, two hours and", " 30 extra", " one hour and 30 more",
                                  " handful of"])
def test_descriptive_and_compound_span_scan_stays_linear(unit):
    import re
    predicate = re.compile(extraction._COUNTED_ENTRY_PREDICATE, re.I)
    _scales_linearly(predicate.findall, unit)
    _scales_linearly(lambda text: extraction._calendar_verdict("december 2" + text, NOW.date(), True), unit)


@pytest.mark.parametrize("unit", [" these upcoming two", " the first day of every other", " a business day",
                                  " of every 3"])
def test_plural_and_recurring_period_scan_stays_linear(unit):
    import re
    _scales_linearly(re.compile(extraction._SCHEDULE_WORD, re.I).findall, unit)
    _scales_linearly(re.compile(extraction._ORDINAL_WEEKDAY, re.I).findall, unit)
    _scales_linearly(re.compile(extraction._RELATIVE_PAST, re.I).findall, unit)


@pytest.mark.parametrize("text", [
    "december 2 have a matter of hours to enter",
    "december 2 have one day, two hours and 30 minutes to enter",
    "december 2 have one hour and 30 extra minutes to enter",
])
def test_calendar_reader_keeps_descriptive_and_compound_spans(text):
    assert extraction._calendar_verdict(text, NOW.date(), True) is True


def test_consent_regex_and_scan_share_phrasal_handovers():
    """The consent regex and the backward attached-group scan read one list
    of phrasal hand-over verbs, so a particle never hides the verb."""
    import re
    for verbs, particles in extraction._CONSENT_PHRASAL_HANDOVERS:
        for verb in verbs:
            for particle in particles:
                phrase = f"{verb} {particle}"
                assert re.fullmatch(extraction._CONSENT_FORM + r".*", f"{phrase} the duly signed parental waiver",
                                    re.I), phrase
                words = [*phrase.split(), "the", "duly", "signed", "parental", "waiver"]
                assert extraction._consent_object_transfer(words, len(words) - 3, ""), phrase
                assert tuple(phrase.split()) in extraction._CONSENT_PHRASAL_WORDS


@pytest.mark.parametrize("unit", [" 5 p.m. - just a little after", " 5 p.m. - right a bit before",
                                  " 5 p.m. - only a", " 5 p.m. - about a little"])
def test_stacked_hedge_second_clock_stays_linear(unit):
    _scales_linearly(extraction._CLOSURE_CLOCK_PERIOD.findall, unit)


@pytest.mark.parametrize("unit", [" Super Bowl X. An", " WrestleMania X. The NFL", " of the Isles of",
                                  " the Canadian", " Festival of the Rockies"])
def test_edition_article_and_range_head_stay_linear(unit):
    import re
    _scales_linearly(lambda text: extraction._EDITION_LETTER_PERIOD.sub("", text), unit)
    _scales_linearly(re.compile(extraction._ELAPSED_TIME, re.I).findall, unit)


@pytest.mark.parametrize("unit", [" completed and signed", " has failed to fill out the", " signed and",
                                  " winners are being", " will be", " are going to be", " have yet to be",
                                  " may of 2030"])
def test_coordinated_consent_and_future_notice_scan_stays_linear(unit):
    import re
    consent = re.compile(extraction._CONSENT_FORM, re.I)
    _scales_linearly(consent.findall, unit)
    refusal = re.compile(extraction._REFUSAL_FORM, re.I)
    _scales_linearly(refusal.findall, unit)

    def run(text):
        extraction._attached_group_has_main_predicate(text, False)
        extraction._attached_group_has_main_predicate(text, False, "filled")
        extraction._opens_with_result_update(text)
    _scales_linearly(run, unit)


@pytest.mark.parametrize("unit", [" an hour or", " a day or so", " an hour or two hours or"])
def test_inverted_unit_first_span_scan_stays_linear(unit):
    import re
    predicate = re.compile(extraction._COUNTED_ENTRY_PREDICATE, re.I)
    _scales_linearly(predicate.findall, unit)
    _scales_linearly(lambda text: extraction._calendar_verdict("december 2" + text, NOW.date(), True), unit)


@pytest.mark.parametrize("unit", [" all last", " all this past", " every first", " each last Friday"])
def test_relative_and_ordinal_recurring_period_scan_stays_linear(unit):
    import re
    _scales_linearly(re.compile(extraction._RECURRING_PERIOD, re.I).findall, unit)


@pytest.mark.parametrize("text", [
    "december 2 have an hour or two to enter",
    "december 2 have a day or so to enter",
    "december 2 have a week or more to enter",
])
def test_calendar_reader_keeps_inverted_unit_first_spans(text):
    assert extraction._calendar_verdict(text, NOW.date(), True) is True


@pytest.mark.parametrize("phrase", [
    "filled out the completed and signed parental consent form",
    "returned the signed and dated parental waiver",
    "provided his filled out and signed parental waiver",
    "fill out the duly signed parental waiver",
])
def test_consent_regex_and_scan_share_coordinated_participles(phrase):
    """The consent regex reads a coordinated participle pair as one modifier,
    and the backward attached-group scan skips the same pair, so both readers
    see the hand-over verb before every participle of the object."""
    import re
    assert re.fullmatch(extraction._CONSENT_FORM + r".*", phrase, re.I), phrase
    words = phrase.split()
    participles = [index for index, word in enumerate(words) if word in extraction._CONSENT_DOCUMENT_PARTICIPLES]
    assert participles
    for index in participles:
        assert extraction._consent_object_transfer(words, index, ""), (phrase, words[index])
        assert extraction._consent_object_noun_follows(words, index), (phrase, words[index])


def test_consent_infinitive_handovers_are_listed_handover_verbs():
    """Every base verb read after a failure or refusal ("failed to sign") is
    also a hand-over verb of the negated consent rule."""
    assert set(extraction._CONSENT_HANDOVER_BASES) <= set(extraction._CONSENT_HANDOVER_VERBS)


@pytest.mark.parametrize("phrase,expected", [
    ("winners are being notified", True),
    ("winners will be reached", True),
    ("winners are going to be contacted", True),
    ("winners have yet to be notified", True),
    ("winners have already been notified", True),
    ("winners will soon be reached by phone", True),
    ("winners may be contacted", True),
    ("winners must be notified", False),
    ("winners will be verified", False),
    ("winners may be disqualified", False),
    ("winners to be notified", False),
    ("registered being notified", False),
])
def test_result_subject_reads_progressive_and_future_passives(phrase, expected):
    """The participle is the last listed notice or status word; a future
    passive reports an update only with a contact participle."""
    words = phrase.split()
    index = max(i for i, word in enumerate(words)
                if word in extraction._NOTICE_PARTICIPLE or word in extraction._STATUS_PARTICIPLE)
    assert extraction._opens_with_result_subject(words, index) is expected


@pytest.mark.parametrize("words,expected", [
    ("just a little after", 4), ("right a bit before", 4), ("a little bit after", 4), ("only after", 2),
    ("about a tad past", 4), ("a little", 0), ("just", 0), ("after", 0),
])
def test_clock_hedge_scan_matches_the_range_hedge_pattern(words, expected):
    """The standalone "until" scan and the second clock of a range read one
    hedge grammar from the same lists."""
    import re
    tokens = words.split()
    assert extraction._clock_hedge_end(tokens, 0) == expected
    pattern = re.compile(extraction._CLOCK_HEDGE, re.I)
    if expected:
        assert pattern.fullmatch(" ".join(tokens[:expected])), words


@pytest.mark.parametrize("words,before,expected", [
    ("15 may", "of", True), ("as of 15th may", "", True), ("the 15th of may", "", True),
    ("by 31 may", "", True), ("turned 15 may", "", False), ("up to 15 may", "", False),
    ("a maximum of 15 may", "", False), ("15 may", "from", False), ("15 may", "entered", False),
    ("among the 15 may", "", False), ("on the 15th may", "", True),
])
def test_day_first_may_needs_a_date_lead(words, before, expected):
    tokens = words.split()
    assert extraction._may_opens_a_date(tokens, len(tokens) - 1, before, True) is expected
    # Only a capitalized "May" takes the day-first reading.
    assert extraction._may_opens_a_date(tokens, len(tokens) - 1, before, False) is False


@pytest.mark.parametrize("phrase,expected", [
    ("winners will have been informed", True), ("winners may have been contacted", True),
    ("winners were e mailed", True), ("winners were direct messaged", True),
    ("winners will have been verified", False), ("winners must have been notified", False),
])
def test_result_subject_reads_future_perfect_and_hyphenated_contact(phrase, expected):
    words = phrase.split()
    assert extraction._opens_with_result_subject(words, len(words) - 1) is expected


@pytest.mark.parametrize("phrase", [
    "filled out the completed and duly signed parental consent form",
    "returned the signed and validly dated parental waiver",
])
def test_consent_regex_and_scan_share_adverb_coordinated_participles(phrase):
    import re
    assert re.fullmatch(extraction._CONSENT_FORM + r".*", phrase, re.I), phrase
    words = phrase.split()
    participles = [index for index, word in enumerate(words) if word in extraction._CONSENT_DOCUMENT_PARTICIPLES]
    for index in participles:
        assert extraction._consent_object_transfer(words, index, ""), (phrase, words[index])
        assert extraction._consent_object_noun_follows(words, index), (phrase, words[index])


def test_short_ly_adverbs_are_manner_adverbs():
    for word in extraction._SHORT_LY_ADVERBS:
        assert extraction._MANNER_ADVERB_WORD.fullmatch(word)
        assert extraction._is_infinitive_adverb(word)
    for word in ("only", "july", "ugly", "holy", "family", "apply"):
        assert not extraction._MANNER_ADVERB_WORD.fullmatch(word), word


def test_hyphenated_contact_participles_are_contact_participles():
    assert extraction._HYPHENATED_CONTACT_PARTICIPLE <= extraction._RESULT_CONTACT_PARTICIPLE


@pytest.mark.parametrize("text", [
    "december 2 have another hour to enter",
    "december 2 have a half-hour to enter",
    "december 2 have half-day to enter",
])
def test_calendar_reader_keeps_another_and_hyphenated_spans(text):
    assert extraction._calendar_verdict(text, NOW.date(), True) is True


@pytest.mark.parametrize("unit", [" 6 p.m. - just a little", " until just a little", " a little bit"])
def test_shared_clock_hedge_stays_linear(unit):
    _scales_linearly(extraction._CLOSURE_CLOCK_PERIOD.findall, unit)
    _scales_linearly(lambda text: extraction._attached_group_has_main_predicate(text, False), unit)


@pytest.mark.parametrize("unit", [" the United", " an hour or", " Super Bowl X. U.S.", " of the Cayman"])
def test_definite_country_and_inverted_travel_span_stay_linear(unit):
    import re
    _scales_linearly(lambda text: extraction._EDITION_LETTER_PERIOD.sub("", text), unit)
    _scales_linearly(re.compile(extraction._ELAPSED_TIME, re.I).findall, unit)


@pytest.mark.parametrize("unit", [" completed and duly", " to duly", " as of 15", " the 15th of",
                                  " will have been", " e-mailed"])
def test_adverb_consent_day_first_and_future_perfect_scan_stays_linear(unit):
    import re
    _scales_linearly(re.compile(extraction._CONSENT_FORM, re.I).findall, unit)
    _scales_linearly(re.compile(extraction._REFUSAL_FORM, re.I).findall, unit)

    def run(text):
        extraction._attached_group_has_main_predicate(text, False, "of")
        extraction._opens_with_result_update(text)
    _scales_linearly(run, unit)


@pytest.mark.parametrize("unit", [" another", " a half-", " another few", " have another hour or"])
def test_another_and_hyphenated_span_scan_stays_linear(unit):
    import re
    _scales_linearly(re.compile(extraction._COUNTED_ENTRY_PREDICATE, re.I).findall, unit)
    _scales_linearly(lambda text: extraction._calendar_verdict("december 2" + text, NOW.date(), True), unit)


@pytest.mark.parametrize("unit", [" all of", " all of last", " every first and", " each 1st, 2nd and 3rd"])
def test_all_of_and_listed_ordinal_period_scan_stays_linear(unit):
    import re
    _scales_linearly(re.compile(extraction._RECURRING_PERIOD, re.I).findall, unit)


@pytest.mark.parametrize("words,expected", [
    ("a few minutes before", 4), ("several minutes before", 3), ("half an hour after", 4),
    ("forty five mins past", 4), ("10 minutes before", 3), ("just a few minutes before", 5),
    ("a quarter of an hour before", 6), ("a few people", 0), ("10 people", 0), ("minutes before", 2),
    ("an hour and a half before", 6), ("two and a half hours before", 6), ("a minute or two before", 5),
    ("moments after", 2), ("people before", 0),
])
def test_clock_offset_scan_matches_the_range_hedge_pattern(words, expected):
    """The standalone "until" scan and the range regex read one measured
    offset grammar from the same lists."""
    import re
    tokens = words.split()
    assert extraction._clock_hedge_end(tokens, 0) == expected
    pattern = re.compile(extraction._CLOCK_HEDGE, re.I)
    if expected:
        assert pattern.fullmatch(" ".join(tokens[:expected])), words
    else:
        assert not pattern.fullmatch(words), words


@pytest.mark.parametrize("words,before,expected", [
    ("late may", "of", True), ("as of late may", "", True), ("by mid may", "", True),
    ("in early may", "", True), ("as of the end of may", "", True), ("the end of may", "of", True),
    ("entered late may", "", False), ("late may", "entered", False), ("the end of may", "entered", False),
])
def test_month_phase_may_needs_a_date_lead(words, before, expected):
    tokens = words.split()
    assert extraction._may_opens_a_date(tokens, len(tokens) - 1, before, True) is expected
    assert extraction._may_opens_a_date(tokens, len(tokens) - 1, before, False) is False


@pytest.mark.parametrize("text,expected", [
    ("Super Bowl X. New York fans won.", "Super Bowl X! New York fans won."),
    ("WrestleMania X. Las Vegas hosted.", "WrestleMania X! Las Vegas hosted."),
    ("the Louis V. Gerstner Center", "the Louis V. Gerstner Center"),
    ("the DeWitt V. Clinton Park", "the DeWitt V. Clinton Park"),
])
def test_known_event_edition_ends_the_sentence(text, expected):
    assert extraction._EDITION_LETTER_PERIOD.sub(lambda match: match[1] + "!", text) == expected


@pytest.mark.parametrize("phrase,expected", [
    ("winners were duly e mailed", True), ("winners were dm-ed", True), ("winners were pm-ed", True),
    ("winners have been promptly notified", True), ("winners must be duly notified", False),
])
def test_result_subject_reads_manner_adverbs_and_hyphenated_messages(phrase, expected):
    words = phrase.split()
    assert extraction._opens_with_result_subject(words, len(words) - 1) is expected


def test_hyphenated_message_participles_stay_one_word():
    assert extraction._ATTACHED_WORD.findall("winners were DM-ed and PM-ed") == [
        "winners", "were", "DM-ed", "and", "PM-ed"]
    assert extraction._MESSAGE_PARTICIPLE <= extraction._NOTICE_PARTICIPLE
    assert extraction._MESSAGE_PARTICIPLE <= extraction._RESULT_CONTACT_PARTICIPLE


@pytest.mark.parametrize("text", [
    "december 2 have another 30-minute window to enter",
    "december 2 have a 24-hour window to enter",
    "december 2 have only another hour to enter",
])
def test_calendar_reader_keeps_compound_and_hedged_windows(text):
    assert extraction._calendar_verdict(text, NOW.date(), True) is True


@pytest.mark.parametrize("unit", [" a few minutes", " until a couple of", " forty five", " late of",
                                  " as of the end of"])
def test_clock_offset_and_month_phase_stay_linear(unit):
    _scales_linearly(extraction._CLOSURE_CLOCK_PERIOD.findall, unit)
    _scales_linearly(lambda text: extraction._attached_group_has_main_predicate(text, False), unit)


@pytest.mark.parametrize("unit", [" an hour and a half", " of the US", " Super Bowl X. New", " and a half of"])
def test_fractional_radius_and_event_edition_stay_linear(unit):
    import re
    _scales_linearly(lambda text: extraction._EDITION_LETTER_PERIOD.sub("", text), unit)
    _scales_linearly(re.compile(extraction._ELAPSED_TIME, re.I).findall, unit)


@pytest.mark.parametrize("unit", [" signed and", " signed and returned", " to duly", " and duly signed and"])
def test_coordinated_handover_stays_linear(unit):
    import re
    _scales_linearly(re.compile(extraction._CONSENT_FORM, re.I).findall, unit)
    _scales_linearly(re.compile(extraction._REFUSAL_FORM, re.I).findall, unit)


@pytest.mark.parametrize("unit", [" another 30-minute", " a 24-hour", " only another", " all week",
                                  " each of the past two", " every one of the last"])
def test_entry_window_and_schedule_stay_linear(unit):
    import re
    _scales_linearly(re.compile(extraction._COUNTED_ENTRY_PREDICATE, re.I).findall, unit)
    _scales_linearly(extraction._PARTICIPLE_COMPLEMENT.match, unit)
    _scales_linearly(lambda text: extraction._attached_group_has_main_predicate(text, False), unit)


@pytest.mark.parametrize("unit", [" in late May claim", " who entered claim their", " until at approximately",
                                  " until at at", " at around at", " one hour and 30 minutes", " 1 hr 30",
                                  " the duly filled out and", " signed & returned &", " filled out filled",
                                  " a week or two", " all year-round", " about a half-", " a winner was",
                                  " an awardee an"])
def test_twenty_third_review_scans_stay_linear(unit):
    import re
    _scales_linearly(lambda text: extraction._attached_group_has_main_predicate(text, False, "entered"), unit)
    _scales_linearly(lambda text: extraction._until_object_end(text.split(), 0), unit)
    _scales_linearly(re.compile(extraction._ELAPSED_TIME, re.I).findall, unit)
    _scales_linearly(re.compile(extraction._COUNTED_ENTRY_PREDICATE, re.I).findall, unit)
    _scales_linearly(extraction._PARTICIPLE_COMPLEMENT.match, unit)
    _scales_linearly(lambda text: extraction._calendar_verdict("december 2" + text, NOW.date(), True), unit)


def test_travel_radius_and_relative_past_share_the_span_tails():
    """The travel-radius guard reads one span tail (fraction, inverted count,
    second unit) and the relative past reads the same inverted count."""
    assert extraction._COUNT_UNIT_COMPOUND in extraction._TRAVEL_SPAN_TAIL
    assert extraction._TRAVEL_SPAN_TAIL in extraction._TRAVEL_TIME
    assert extraction._COUNT_UNIT_ALTERNATIVE in extraction._RELATIVE_PAST
    assert {"a", "an"} <= extraction._RESULT_SUBJECT_LEAD


@pytest.mark.parametrize("text", [
    "december 2 have about a half-hour to enter",
    "december 2 have only a quarter-hour to enter",
    "december 2 have approx. another half-hour to enter",
])
def test_calendar_reader_keeps_hedged_fraction_windows(text):
    assert extraction._calendar_verdict(text, NOW.date(), True) is True


@pytest.mark.parametrize("unit", [" as of late May receive", " a half-hour before", " at or around at or",
                                  " a quarter-hour", " 30 minutes to one", " signed and duly filled out and",
                                  " parent & legal", " a winner got", " is selected next", " one or two weeks",
                                  " another quarter-hour window"])
def test_twenty_fourth_review_scans_stay_linear(unit):
    import re
    _scales_linearly(lambda text: extraction._attached_group_has_main_predicate(text, False, "entered"), unit)
    _scales_linearly(lambda text: extraction._attached_group_has_main_predicate(text, False, "of", dated=True), unit)
    _scales_linearly(lambda text: extraction._until_object_end(text.split(), 0), unit)
    _scales_linearly(re.compile(extraction._ELAPSED_TIME, re.I).findall, unit)
    _scales_linearly(re.compile(extraction._COUNTED_ENTRY_PREDICATE, re.I).findall, unit)
    _scales_linearly(extraction._PARTICIPLE_COMPLEMENT.match, unit)
    _scales_linearly(extraction._opens_with_result_update, unit)
    _scales_linearly(extraction._schedule_follows, unit)


@pytest.mark.parametrize("text", [
    "december 2 have a quarter-hour window to enter",
    "december 2 have another quarter-hour period to enter",
    "december 2 have only a quarter-hour chance to enter",
])
def test_calendar_reader_keeps_quarter_fraction_windows(text):
    assert extraction._calendar_verdict(text, NOW.date(), True) is True


# Review #6278235146: a past verb inside an embedded adverbial clause of the
# pronoun group ("while registration was open", "because registration was
# open", "before entries closed") is never the completed main predicate; the
# predicate after it decides.
_EMBEDDED_CLAUSES = ("while registration was open", "until registration closed", "because registration was open",
                     "since registration opened", "when registration was open", "after registration opened",
                     "before registration closed", "once registration opened", "after the draw was held",
                     "although registration was closed", "though entries were capped", "when they were 17",
                     "because of the ad", "before Friday", "after the deadline passed", "since last week")
EMBEDDED_CLAUSE_FOLLOW_UPS = [
    ("Contest closed to entrants: those from Canada who entered while registration was open"
     " may enter again next month.", OPEN),
    *[(f"Contest closed to entrants: those from Canada who entered {clause} {rest}.", OPEN)
      for clause in _EMBEDDED_CLAUSES
      for rest in ("may enter again", "are eligible to win", "must provide parental consent")],
    ("Contest closed to entrants: those from Canada who entered a draw that was held last year may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered while registration was open"
     " were notified by email.", "closed"),
    ("Contest closed to entrants: those from Canada who entered were notified by email.", "closed"),
    *[(f"Contest closed to entrants: those from Canada who entered {clause} {rest}.", "closed")
      for clause in _EMBEDDED_CLAUSES
      for rest in ("were notified", "received prizes", "have been contacted", "were notified and may enter again")],
    # A bare adverb ("before", "once") opens no clause, a clause that would
    # swallow the only predicate ("the 2nd may claim") is read as before, and
    # an open word inside a skipped clause ("when they were eligible") vetoes
    # nothing.
    *[(f"Contest closed to entrants: {rest}.", "closed")
      for rest in ("Over 50 who entered after the first may claim prizes",
                   "those from Canada who have won before were notified by email",
                   "those from Canada who entered once were notified by email",
                   "those from Canada who entered twice before were disqualified",
                   "those from Canada who entered once already received prizes",
                   "over 50 who have won before were notified",
                   "over 50 who have entered before received prizes",
                   "those from Canada who have won before were notified and may enter again",
                   "those from Canada who entered when they were eligible were notified by email",
                   "those from Canada who entered while they were eligible received prizes",
                   "those from Canada who entered after they were invited received prizes",
                   "those from Canada who entered when registration was required have been contacted")],
    # A skip that takes the real predicate ("once again were notified",
    # "while possible were notified") leaves only a later clause's open
    # predicate, so the whole text is read.
    *[(f"Contest closed to entrants: those from Canada who {rest}.", "closed")
      for rest in ("entered once again were notified, and anyone who registered late may enter again",
                   "entered once again received prizes, and those who registered late may enter again",
                   "entered before launch have been contacted; those who registered late may enter again",
                   "entered since launch were notified by email and registered players may enter again",
                   "entered since launch were notified; those who registered late may enter again",
                   "entered whenever possible were notified, and those who registered late may enter again",
                   "entered before the launch party were notified, and those who registered late may enter again",
                   "entered after the launch event were notified, and those who registered late may enter again",
                   "have lived there since childhood were notified, and those who entered later may enter again",
                   "entered while possible were notified, and those who registered late may enter again",
                   "entered until launch were notified, and those who registered late may enter again",
                   "entered while abroad were notified, and those who registered late may enter again",
                   "entered while registration was open were notified, and those who registered late may enter")],
    *[(f"Contest closed to entrants: those from Canada who {rest}.", "closed")
      for rest in ("entered since launch were notified; registered players may enter again",
                   "entered since launch were notified - registered players may enter again")],
    # An open word in the relative clause itself, outside any skipped
    # clause, still keeps the restriction.
    *[(f"Contest closed to entrants: those from Canada who {rest}.", OPEN)
      for rest in ("live there and are eligible to receive shipped prizes may enter again",
                   "live there and are permitted to receive shipped prizes may enter",
                   "live there and are able to show signed consent may enter again",
                   "reside there and are allowed to claim reserved prizes must register by Friday")],
    # An open word only inside the relative clause before a completed main
    # predicate describes the group the update names.
    ("Contest closed to entrants: those from Canada who live there and are eligible because they were invited"
     " received prizes.", "closed"),
    # A verb coordinated into the relative clause is read as before; only an
    # embedded clause, adverbial or nested relative, is skipped.
    *[(f"Contest closed to entrants: those from Canada who {rest}.", "closed")
      for rest in ("entered and were eligible were notified by email", "entered and were eligible received prizes",
                   "signed up and were eligible have been contacted by email",
                   "registered and were able to attend received prizes",
                   "entered and were permitted to play were notified", "live there and were eligible received prizes",
                   "entered, and were eligible, were notified by email",
                   "entered a draw that was held last year were notified",
                   "entered a draw which closed early received prizes")],
    # A verbless clause head ("while eligible") leaves the open predicate its
    # own, even before a participle that only modifies its object.
    *[(f"Contest closed to entrants: those {rest}.", OPEN)
      for rest in ("from Canada who entered while eligible may enter the draw scheduled for May",
                   "from Canada who entered while eligible can enter the draw scheduled for May",
                   "from Canada who entered when eligible will receive prizes awarded by the judges",
                   "from Canada who entered when eligible must claim prizes awarded in the draw",
                   "from Canada who entered once eligible may join the raffle hosted next month",
                   "from Canada who entered while still eligible may enter the giveaway planned for June",
                   "from Canada who entered while abroad may enter the draw scheduled for May",
                   "over 18 who entered while eligible may enter the draw scheduled for May")],
    # The scan reads the same normalized text as the main-predicate scan.
    *[(f"Contest closed to entrants: those from Canada who entered {rest}.", OPEN)
      for rest in ("as well as registered while registration was open may enter again",
                   "& registered while registration was open may enter again",
                   "while they were eligible may enter again")],
]


@pytest.mark.parametrize(("snippet", "expected"), EMBEDDED_CLAUSE_FOLLOW_UPS)
def test_both_public_readers_skip_embedded_clause_verbs(monkeypatch, snippet, expected):
    _assert_both_readers(monkeypatch, snippet, expected)


@pytest.mark.parametrize("unit", [" because registration was", " before Friday", " because of", " after the deadline"])
def test_embedded_clause_scans_stay_linear(unit):
    _scales_linearly(lambda text: extraction._attached_group_has_main_predicate(text, False, "entered"), unit)
    _scales_linearly(lambda text: extraction._relative_group_reports_update(text, "entered"), unit)


# Review #6278778195: each finding with its named controls and boundary variants.
REVIEW_6278778195 = [
    # 1. A consent or age restriction that mentions entry in a trailing
    #    modifier stays eligible; a negated entry status itself still closes.
    *[(f"Contest closed to entrants{lead}: those {rest}.", OPEN)
      for lead in (" from today", "")
      for rest in ("without parental consent for entry", "not 18 at the time of entry", "without parental consent",
                   "not of age at registration", "lacking guardian approval for registration",
                   "without a valid ID at entry", "not residing in Canada at the time of entry")],
    *[(f"Contest closed to entrants{lead}: those {rest}.", "closed")
      for lead in (" from today", "")
      for rest in ("without an existing entry", "not registered before the deadline", "not on the shortlist",
                   "not in the winners list, thank you", "without an entry for the draw",
                   "not qualified for the finals", "not one of the winners", "not on the list of winners",
                   "not in the pool of finalists", "not part of the winners group", "not in the running for prizes",
                   "not in contention for prizes", "not in the pool of entries")],
    *[(f"Contest closed to entrants: those {rest}.", OPEN)
      for rest in ("without guardian approval prior to registration", "not 18 as of the date of entry")],
    # 2. A past verb of the relative clause, embedded or coordinated, is never
    #    the update; the update is the main predicate or follows it.
    ("Contest closed to entrants: those from Canada who entered while registration was open may enter again.", OPEN),
    ("Contest closed to entrants: those under 18 whose parent or guardian has not agreed or formally consented "
     "cannot enter.", OPEN),
    ("Contest closed to entrants: those under 18 whose parent or guardian has not agreed in writing or formally "
     "consented cannot enter.", OPEN),
    ("Contest closed to entrants: those from Canada who entered were notified by email.", "closed"),
    ("Contest closed to entrants: those from Canada who entered and were eligible were notified by email.", "closed"),
    # 3. An attributive open adjective in the relative clause does not veto
    #    the update, and a coordinated list of places is one description.
    *[(f"Contest closed to entrants: those from Canada who submitted {rest}.", "closed")
      for rest in ("the required forms were notified by email", "required forms were notified by email",
                   "the forms and had been invited received prizes",
                   "their eligible receipts received prizes",
                   "the required forms were notified and may enter again")],
    *[(f"Contest closed to entrants: those from Canada who {rest}.", OPEN)
      for rest in ("registered are eligible to win", "submitted the required forms are eligible to win",
                   "submitted the required forms may enter again")],
    *[(f"Contest closed to entrants: those {rest}.", "closed")
      for rest in ("from Canada who live there and have been invited received prizes",
                   "from Canada, the US, and the UK have been notified",
                   "from Canada, the US and the UK have been notified",
                   "from Canada, Mexico or the US were notified by email",
                   "living in Canada, the US, and the UK received prizes",
                   "in Canada, the US and New Zealand were contacted",
                   "from Canada, the US, and the UK who entered were notified by email")],
    *[(f"Contest closed to entrants: those {rest}.", OPEN)
      for rest in ("from Canada, the US, and the UK", "from Canada, the US, and the UK only",
                   "from Ontario, Canada must have parental consent", "from Toronto, Ontario who entered may enter again",
                   "from Canada, the US, and the UK who registered may enter again",
                   "under 18, Parents and Guardians must consent")],
    # 4. "Through" and "at" after a possessed event date the closure only
    #    before a time; a channel or an address names where the event ran.
    *[(f"Contest closed to entrants from Friday's {rest}.", OPEN)
      for rest in ("giveaway through Discord", "event at 100 Main St", "event at 10 Main St",
                   "event at 100 Main Street", "giveaway on Twitch", "livestream through YouTube",
                   "livestream through our partners", "livestream at 1 Infinite Loop",
                   "event at Madison Square Garden", "livestream through the app", "livestream through email",
                   "livestream through the draw entry page", "livestream through 3 partner channels",
                   "livestream at 3 locations", "livestream through our website",
                   "giveaway through the Discord server", "giveaway through Twitch drops",
                   "giveaway through our partner app", "livestream through the app", "livestream at 9 Main St",
                   "livestream at 9 Mayfair Lane")],
    *[(f"Contest closed to entrants from Friday's {rest}.", "closed")
      for rest in ("giveaway through Sunday", "livestream through the weekend",
                   "livestream through the end of March", "livestream through next week",
                   "livestream through May 3", "livestream through the 15th", "livestream thru Monday",
                   "livestream at 8 p.m", "livestream at noon", "livestream at 8", "livestream at 8 onwards",
                   "livestream at 9:30", "livestream at 9 ET", "livestream through Christmas",
                   "livestream through Christmas Eve", "livestream through New Year's Day",
                   "livestream through Labor Day", "livestream through the summer", "livestream through the new year",
                   "livestream through the deadline", "livestream through the draw", "livestream through launch",
                   "livestream through the following week", "livestream through 31 December",
                   "livestream through mid-January", "livestream through early March", "livestream at 8 tonight",
                   "livestream at 1 on", "livestream through the official entry deadline",
                   "livestream through the holidays", "livestream at midnight", "giveaway through Sun",
                   "giveaway through Tues", "giveaway through Sat. 3/15", "giveaway through Wed 3/15",
                   "giveaway through Sun, Dec. 14", "giveaway through year-end", "giveaway through month-end",
                   "giveaway through EOY", "giveaway through midweek", "giveaway through Q4 2026",
                   "giveaway through spring break", "giveaway through the playoffs", "giveaway through launch day",
                   "event at 12 noon", "event at 12 midnight", "giveaway through 3/15", "giveaway through 12/31/2026",
                   "giveaway through 2027", "giveaway through 2026-12-31", "giveaway through 5pm ET",
                   "giveaway through 9 PM", "giveaway through 11:59 p.m", "giveaway through 11:59",
                   "giveaway through 6 tonight", "livestream through the promotional period",
                   "livestream through the giveaway window", "livestream through the campaign",
                   "livestream through the next two weeks", "livestream through the next 48 hours",
                   "livestream through the rest of March", "livestream through all of March",
                   "livestream through the semifinals", "livestream through the final round",
                   "livestream through next Friday", "livestream through the following Monday",
                   "livestream at 7 on Saturday", "livestream at 7 Saturday", "livestream at 8 on March 3",
                   "livestream at 9 Friday night", "livestream at 9 Eastern", "livestream at 9 local time")],
    # 5. A bare second hour after an explicit first clock abbreviates it.
    *[(f"Contest closed to entrants: Over 50 who waited until between {span} {rest}.", "closed")
      for span, rest in (("5:30 and 6", "received confirmation emails"), ("5:30 and 6", "were notified"),
                         ("5:30 and 6:00 p.m.", "received confirmation emails"),
                         ("5 p.m. and 6", "received prizes"), ("5pm and 6", "received prizes"),
                         ("noon and 1", "received prizes"), ("17:30 and 18", "received prizes"),
                         ("5:30 and six", "received prizes"))],
    *[(f"Contest closed to entrants: Over 50 who waited until between {rest}.", OPEN)
      for rest in ("10 and 20 people had entered", "5:30 and 6 people had entered", "5:30 and 6",
                   "10 and 20 received prizes",
                   "5:30 and 6 may enter again")],
    # 6. A complement inside coordinated consent verbs keeps the restriction.
    *[(f"Contest closed to entrants{mark} under 18 whose parent or guardian has not agreed {rest}.", OPEN)
      for mark in (",", ":")
      for rest in ("in writing or formally consented", "or formally consented", "to the terms or formally consented",
                   "by email and formally consented", "online or formally consented",
                   "verbally today or formally consented",
                   "in writing at the store on Main Street or formally consented",
                   "to terms approved by us or formally consented", "to the terms and conditions or formally consented",
                   "with the terms or formally consented", "with us online or formally consented",
                   "to the terms that were posted or formally consented",
                   "in writing and duly signed or formally consented")],
    *[(f"Contest closed to entrants, over 50 {rest}.", "closed")
      for rest in ("who entered with friends and family received prizes",
                   "who entered in May and duly registered received prizes",
                   "who entered in France or Italy were notified",
                   "whose parents agreed in writing and formally consented received prizes",
                   "who entered online and duly registered received prizes",
                   "who entered twice and formally registered were notified",
                   "who entered with friends and duly registered received prizes")],
    # 7. A fraction before the unit dates a department-selected group too.
    *[(f"Contest closed to entrants: employees selected by Training {span} ago.", OPEN)
      for span in ("one and a half hours", "a half-hour", "a half hour", "one-and-a-half hours",
                   "a quarter of an hour", "one and three quarters days", "an hour and a half",
                   "a day and a quarter", "a week")],
    *[(f"Contest closed to entrants: applicants submitted by {rest}.", "closed")
      for rest in ("training a model", "training a half-trained model", "training one and a half models",
                   "filling out the form")],
    # 8. A fraction of a linear distance is a radius, never elapsed time.
    *[(f"Contest closed to entrants within {span}.", OPEN)
      for span in ("a quarter of a mile of our store", "a quarter-mile of our store",
                   "three quarters of a kilometre of the venue", "a quarter mile", "a half-mile of our store",
                   "a quarter of an hour of our store")],
    *[(f"Contest closed to entrants{mark} within {span}.", "closed")
      for mark, span in ((",", "a quarter of an hour"), ("", "a quarter"), ("", "a quarter-hour of registration"))],
]


@pytest.mark.parametrize(("snippet", "expected"), REVIEW_6278778195)
def test_review_6278778195_regressions_in_both_readers(monkeypatch, snippet, expected):
    _assert_both_readers(monkeypatch, snippet, expected)


@pytest.mark.parametrize("unit", [" through", " at 1", " Friday's livestream through the", " at 12:"])
def test_possessed_onset_stays_linear(unit):
    _scales_linearly(extraction._SEPARATE_CLAUSE_LEAD.match, " from Friday's" + unit)
    _scales_linearly(lambda text: extraction._SEPARATE_CLAUSE_LEAD.match(" from Friday's livestream" + text), unit)


@pytest.mark.parametrize("unit", [", the US", ", New York City Area", " and the UK,", ", the"])
def test_place_list_and_negated_head_stay_linear(unit):
    _scales_linearly(lambda text: extraction._place_list_end(text, 0), unit)
    _scales_linearly(lambda text: extraction._colon_after_closes(" those from Canada" + text), unit)
    _scales_linearly(extraction._negated_head, " in of" + unit)


@pytest.mark.parametrize("unit", [" a quarter of a", " quarter-", " one and a half", " half of an"])
def test_fraction_heads_stay_linear(unit):
    import re
    elapsed_time = re.compile(extraction._ELAPSED_TIME, re.I)
    _scales_linearly(elapsed_time.findall, unit)
    _scales_linearly(extraction._PARTICIPLE_COMPLEMENT.match, " by training one" + unit)


@pytest.mark.parametrize("unit", [" in writing or formally", " to the terms and", " with us online or", " in x and duly"])
def test_coordinated_complement_scan_stays_linear(unit):
    _scales_linearly(lambda text: extraction._attached_group_has_main_predicate(text, False, "agreed"), unit)
    _scales_linearly(lambda text: extraction._relative_group_reports_update(text, "agreed"), unit)


# Review 12:29Z on e367837e: an embedded clause set off by a comma or with its
# own complement, a verbless clause head and a completed update after an
# open word of the relative clause, each through both readers.
REVIEW_1229Z = [
    # 1. The embedded clause keeps its comma or complement; the main
    #    predicate after it decides.
    *[(f"Contest closed to entrants: those from Canada who entered {clause} {rest}.", OPEN)
      for clause in ("before registration closed on Friday", "while registration was open,",
                     "after registration opened on Monday", "before registration closed at noon",
                     "because registration was open,", "when registration was open,",
                     "when they could register online", "after registration opened today",
                     "after the draw was held last year", "when they turned 18", "once registration opened this morning")
      for rest in ("may enter again", "are eligible to win", "must provide parental consent")],
    *[(f"Contest closed to entrants: those from Canada who entered {clause} {rest}.", "closed")
      for clause in ("before registration closed on Friday", "while registration was open,",
                     "when they could register online", "when they could register here",
                     "when they could sign up online", "because they could register online",
                     "when they were eligible", "while registration was open",
                     "after the draw was held last year", "when they turned 18")
      for rest in ("received prizes", "were notified by email", "have been contacted")],
    # A semicolon or a dash still ends the clause, and a participle after the
    # complement modifies its noun.
    *[(f"Contest closed to entrants: those from Canada who entered {rest}.", "closed")
      for rest in ("while registration was open; those who registered late may enter again",
                   "while registration was open - registered players may enter again")],
    # 2. A verbless clause head ("while still eligible") ends before the
    #    main predicate.
    *[(f"Contest closed to entrants: those from Canada who entered {head} {rest}.", "closed")
      for head in ("while still eligible", "when still eligible", "while eligible", "once no longer underage")
      for rest in ("were notified by email", "received prizes", "have been contacted")],
    *[(f"Contest closed to entrants: those from Canada who entered {head} {rest}.", OPEN)
      for head in ("while still eligible", "when still eligible", "while eligible", "while abroad")
      for rest in ("may enter again", "are eligible to win")],
    ("Contest closed to entrants: those from Canada who entered when eligible players registered may enter again.",
     OPEN),
    # 3. An open word only inside the relative clause before a completed
    #    update names the group; an open predicate after the update or in
    #    place of it still restricts.
    *[(f"Contest closed to entrants: those from Canada who {rest}.", "closed")
      for rest in ("live there and are eligible because they were invited received prizes",
                   "live there and are permitted because they were invited were notified by email",
                   "submitted the required forms were notified by email",
                   "submitted required forms received prizes")],
    *[(f"Contest closed to entrants: those from Canada who {rest}.", OPEN)
      for rest in ("registered are eligible to win", "entered while still eligible may enter again",
                   "live there and are eligible because they were invited may enter again",
                   "live there and are eligible to receive shipped prizes may enter again")],
    # A comma after the clause's complement sets it off too.
    *[(f"Contest closed to entrants: those from Canada who entered {clause}, {rest}.", OPEN)
      for clause in ("before registration closed on Friday", "while registration was open on Friday",
                     "while registration was open online", "before registration closed at noon",
                     "while registration was open")
      for rest in ("may enter again", "are eligible to win", "still may enter again")],
    *[(f"Contest closed to entrants: those from Canada who entered {clause}, {rest}.", "closed")
      for clause in ("before registration closed on Friday", "while registration was open on Friday")
      for rest in ("were notified by email", "received prizes")],
    # Before a noun the head is attributive, and a past condition or an
    # attributive adjective of the relative clause vetoes no update.
    *[(f"Contest closed to entrants: those from Canada who {rest}.", "closed")
      for rest in ("entered when eligible players registered received prizes",
                   "entered and were eligible were notified and may enter again",
                   "entered and had been invited were notified and may enter again",
                   "submitted required forms were notified and may enter again")],
    # An entry word before a noun is an entry status ("the entry list").
    *[(f"Contest closed to entrants{lead}: those {rest}.", "closed")
      for lead in (" from today", "")
      for rest in ("not on the entry list", "not on the registration list", "not on the entry roster",
                   "not on the sign-up list", "not on the entries list", "not at the registration stage")],
    ("Contest closed to entrants: those not 18 at the time of entry and their guests.", OPEN),
    # Any clock form still dates the possessed event; a place does not.
    *[(f"Contest closed to entrants from Friday's livestream {rest}.", "closed")
      for rest in ("at 8 BST", "at 8 CET", "at 8 AEST", "at 9 JST", "at 8 (ET)", "at 8 that evening",
                   "at 8 at night", "at 8 and later", "at 20h", "through ten p.m", "through ten o'clock",
                   "at eight")],
    *[(f"Contest closed to entrants from Friday's event {rest}.", OPEN)
      for rest in ("at 9 St. James Place", "at one location", "at ten stores", "at 100 Main St")],
    # A season with its year, a numbered stage, a dated noun, a counted span,
    # a 24-hour clock and a hedged hour are times too.
    *[(f"Contest closed to entrants from Friday's livestream {rest}.", "closed")
      for rest in ("through spring 2027", "through summer 2027", "through fall 2026", "through Spring Break 2027",
                   "through Day 3", "through Day 3 of the tournament", "through Week 3", "through Round 2",
                   "through game 7", "through the end date", "through the launch date", "through the release date",
                   "through the due date", "through the draw date", "through two weeks from now",
                   "through 7 days later", "through the duration of the event", "at 20h00", "at 20h30", "at 0800",
                   "at 1800 hours", "at 1600 GMT", "at 2000 UTC", "at 9 or later", "at 9 or so", "at 9 or 10",
                   "at 8 and 9 p.m. ET", "at 9 on the dot", "at 9 (UTC)", "at 9 UTC")],
    *[(f"Contest closed to entrants from Friday's {rest}.", OPEN)
      for rest in ("event at one or two locations", "event at 1600 Pennsylvania Avenue", "event at 10 Downing Street",
                   "livestream through YouTube", "livestream through 3 partner channels")],
    # A list or pool noun before the entry reference keeps the entry status.
    *[(f"Contest closed to entrants{lead}: those {rest}.", "closed")
      for lead in (" from today", "")
      for rest in ("not on the list for entry", "not on the roster for entry", "not on the guest list for entry",
                   "not on the list at registration", "not in the pool for entry",
                   "not in the queue at the time of entry")],
    ("Contest closed to entrants: those from Canada who entered while registration was open, need to re-enter.",
     OPEN),
    # "At" before a numeral and any "through" date the onset unless an
    # address, a count of places, a channel noun or a name that is no date
    # follows; an hour in words needs a time word after it.
    ('Contest closed to entrants: those not on the entry list.', "closed"),
    ('Contest closed to entrants: those not at the registration stage.', "closed"),
    ("Contest closed to entrants from Friday's livestream through Weds.", "closed"),
    ("Contest closed to entrants from Friday's livestream through the end of the stream.", "closed"),
    ("Contest closed to entrants from Friday's livestream through 72 hours after the stream.", "closed"),
    ("Contest closed to entrants from Friday's livestream through Episode 12.", "closed"),
    ("Contest closed to entrants from Friday's livestream at half past eight.", "closed"),
    ("Contest closed to entrants from Friday's livestream at quarter to nine.", "closed"),
    ("Contest closed to entrants from Friday's livestream at 8 server time.", "closed"),
    ("Contest closed to entrants from Friday's livestream at 9 UK time.", "closed"),
    ("Contest closed to entrants from Friday's livestream at 8 on the 5th.", "closed"),
    ("Contest closed to entrants from Friday's livestream at 8 next Monday.", "closed"),
    ("Contest closed to entrants from Friday's livestream at 8ish.", "closed"),
    ("Contest closed to entrants from Friday's livestream at 1800h.", "closed"),
    ("Contest closed to entrants from Friday's livestream at 8 before the draw.", "closed"),
    ("Contest closed to entrants from Friday's livestream at nine sharp.", "closed"),
    ("Contest closed to entrants from Friday's livestream at eight tonight.", "closed"),
    ("Contest closed to entrants from Friday's livestream at ten p.m.", "closed"),
    ("Contest closed to entrants from Friday's livestream at eight ET.", "closed"),
    ("Contest closed to entrants from Friday's livestream at noon.", "closed"),
    ("Contest closed to entrants from Friday's livestream through last Friday.", "closed"),
    ("Contest closed to entrants from Friday's livestream through later tonight.", "closed"),
    ("Contest closed to entrants from Friday's livestream through a week from today.", "closed"),
    ("Contest closed to entrants from Friday's livestream through the remainder of 2026.", "closed"),
    ("Contest closed to entrants from Friday's livestream through the 2026-27 season.", "closed"),
    ("Contest closed to entrants from Friday's livestream through FY2026.", "closed"),
    ("Contest closed to entrants from Friday's livestream through St. Patrick's Day.", "closed"),
    ("Contest closed to entrants from Friday's livestream through kickoff.", "closed"),
    ("Contest closed to entrants from Friday's livestream through half past five.", "closed"),
    ("Contest closed to entrants from Friday's livestream through Juneteenth.", "closed"),
    ("Contest closed to entrants from Friday's livestream through Super Bowl Sunday.", "closed"),
    ("Contest closed to entrants from Friday's livestream through.", "closed"),
    ('Contest closed to entrants from today: those not 18 as of the entry date.', OPEN),
    ('Contest closed to entrants: those not 18 at the registration deadline.', OPEN),
    ("Contest closed to entrants from Friday's event at 350 5th Ave.", OPEN),
    ("Contest closed to entrants from Friday's event at 20 W 34th St.", OPEN),
    ("Contest closed to entrants from Friday's event at 2 and 4 Main St.", OPEN),
    ("Contest closed to entrants from Friday's event at 3 participating stores.", OPEN),
    ("Contest closed to entrants from Friday's event at 4 Central Ave.", OPEN),
    ("Contest closed to entrants from Friday's event at 12 May Street.", OPEN),
    ("Contest closed to entrants from Friday's event at 1600 Pacific Coast Highway.", OPEN),
    ("Contest closed to entrants from Friday's giveaway through the 3rd party site.", OPEN),
    ("Contest closed to entrants from Friday's livestream through the YouTube channel.", OPEN),
    ("Contest closed to entrants from Friday's giveaway through Steam.", OPEN),
    ("Contest closed to entrants from Friday's giveaway through text message.", OPEN),
    ("Contest closed to entrants from Friday's giveaway through Instagram.", OPEN),
    ("Contest closed to entrants from Friday's livestream through Election Day.", "closed"),
    ("Contest closed to entrants from Friday's livestream through the Super Bowl weekend.", "closed"),
    ("Contest closed to entrants from Friday's livestream through the World Cup final.", "closed"),
    ("Contest closed to entrants from Friday's livestream through tonight's stream.", "closed"),
    ("Contest closed to entrants from Friday's livestream through Sunday's stream.", "closed"),
    ("Contest closed to entrants from Friday's giveaway through Twitch drops.", OPEN),
    ("Contest closed to entrants from Friday's giveaway through the Discord server.", OPEN),
    ("Contest closed to entrants from Friday's giveaway through Discord Nitro.", OPEN),
    ("Contest closed to entrants: those not in the running at the time of entry.", "closed"),
    # The named controls of the other findings.
    ("Contest closed to entrants from today: those without parental consent for entry.", OPEN),
    ("Contest closed to entrants from today: those not 18 at the time of entry.", OPEN),
    ("Contest closed to entrants from today: those without an existing entry.", "closed"),
    ("Contest closed to entrants: those from Canada who entered when they were eligible were notified by email.",
     "closed"),
    ("Contest closed to entrants from Friday's giveaway through Discord.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Main St.", OPEN),
    ("Contest closed to entrants from Friday's livestream on Twitch.", OPEN),
    ("Contest closed to entrants from Friday's livestream through Sunday.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until between 5:30 and 6 received confirmation emails.",
     "closed"),
    ("Contest closed to entrants: Over 50 who waited until between 10 and 20 people had entered.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or guardian has not agreed in writing or formally consented.",
     OPEN),
    ("Contest closed to entrants: over 50 who entered with friends and family received prizes.", "closed"),
    ("Contest closed to entrants: employees selected by Training one and a half hours ago.", OPEN),
    ("Contest closed to entrants: employees selected by Training a half-hour ago.", OPEN),
    ("Contest closed to entrants: applicants submitted by training a model.", "closed"),
    ("Contest closed to entrants within a quarter of a mile of our store.", OPEN),
    ("Contest closed to entrants within a half-mile of our store.", OPEN),
    # Only a channel noun or a named platform is a channel: a stream, a game
    # period, a sale or any other name dates the onset, and so does a
    # 24-hour clock before a place's time or a zone.
    *[(f"Contest closed to entrants from Friday's livestream {rest}.", "closed")
      for rest in ("through the next stream", "through our next stream", "through the final stream",
                   "through the last stream", "through the following stream", "through the next 3 streams",
                   "through next week's stream", "through the Twitch stream", "through Season 4",
                   "through Chapter 5", "through Act II", "through Patch 2.0", "through the Steam Summer Sale",
                   "through the Holiday Sale", "through Steam Next Fest", "through The International",
                   "through Worlds", "through BlizzCon", "at 1700 London time", "at 1800 Berlin time",
                   "at 1900 Sydney time", "at 1800 Greenwich Mean Time", "at 1800 Atlantic", "at 1800 Hawaii time",
                   "at 1200 Noon")],
    *[(f"Contest closed to entrants from Friday's giveaway through {rest}.", OPEN)
      for rest in ("Telegram", "our Discord server", "Patreon", "our newsletter", "the YouTube channel",
                   "Discord and Twitch", "the app, thanks", "Discord only", "Discord to enter",
                   "the Steam launch page")],
    # A platform's own event, an order word, a time possessive and a
    # possessive channel date the onset; so does a 24-hour clock before a zone.
    *[(f"Contest closed to entrants from Friday's giveaway {rest}.", "closed")
      for rest in ("through the YouTube premiere", "through the app launch", "through the Steam launch",
                   "through the Steam release", "through the Discord giveaway", "through the Instagram contest",
                   "through the Discord AMA", "through the Twitch charity marathon",
                   "through the Twitch Drops campaign", "through the website relaunch", "through the next newsletter",
                   "through the final newsletter", "through the last post", "through the upcoming newsletter",
                   "through the first newsletter of March", "through the previous newsletter",
                   "through tonight's newsletter", "through Monday's newsletter", "through December's newsletter",
                   "through next week's newsletter", "through the app's launch", "at 1700 Eastern",
                   "at 1700 Pacific", "at 1800 Central")],
]


@pytest.mark.parametrize(("snippet", "expected"), REVIEW_1229Z)
def test_review_1229z_regressions_in_both_readers(monkeypatch, snippet, expected):
    _assert_both_readers(monkeypatch, snippet, expected)


@pytest.mark.parametrize("unit", [" while registration was open,", " before registration closed on", " still",
                                  " when they could register online"])
def test_clause_tail_scans_stay_linear(unit):
    _scales_linearly(lambda text: extraction._attached_group_has_main_predicate(text, False, "entered"), unit)
    _scales_linearly(lambda text: extraction._relative_group_reports_update(text, "entered"), unit)


@pytest.mark.parametrize("unit", [" 8", " (", " eight that", " at 8 at", " 9 or", " 0800", " 20h", " 1 A", " the x y"])
def test_onset_clock_and_entry_reference_stay_linear(unit):
    _scales_linearly(lambda text: extraction._SEPARATE_CLAUSE_LEAD.match(" from Friday's livestream at" + text), unit)
    _scales_linearly(extraction._negated_head, " on the entry" + unit)
    _scales_linearly(extraction._negated_head, " list for entry" + unit)
    _scales_linearly(lambda text: extraction._SEPARATE_CLAUSE_LEAD.match(" from Friday's livestream through" + text),
                     " Day 3" + unit)


# Follow-ups of the same findings: a bare date before a channel, a clock word
# before a place count, a restriction after a place list, dotted or "&" place
# lists, coordinated or determined entry references and an address without a
# street word, each through both readers.
FINDING_FOLLOW_UPS = [
    # A completed prize before a reply request is still a result; an
    # attributive participle inside a subordinate subject is not.
    *[(f"Contest closed to entrants: those from Canada who entered {rest}.", OPEN)
      for rest in ("online and successfully registered and agreed to the rules may enter again",
                   "online and successfully registered and applied for prizes may enter again",
                   "while eligible registered users were waiting may enter again",
                   "while eligible registered users waited may enter again",
                   "while eligible verified members were waiting may enter again")],
    *[(f"Contest closed to entrants: those from Canada who entered {rest}.", "closed")
      for rest in ("online and successfully registered and won prizes must reply",
                   "online and successfully registered and then won prizes must reply",
                   "online and successfully registered and later won prizes must reply",
                   "online and successfully registered and subsequently received rewards must reply",
                   "while eligible registered users waited were notified",
                   "online and successfully registered and received a prize must reply",
                   "online and successfully registered and claimed rewards must reply",
                   "while eligible registered users were waiting received prizes",
                   "while still eligible were notified by email",
                   "while eligible received prizes",
                   "while eligible won prizes must reply",
                   "while eligible registered users were waiting were notified")],
    *[(f"Contest closed to entrants from Friday's livestream through {rest}.", "closed")
      for rest in ("Sunday via Discord", "Sunday via our app", "March 3 via email", "5pm ET via Discord",
                   "noon via Twitch", "Sunday with Discord", "Sunday so join Discord")],
    *[(f"Contest closed to entrants from Friday's event at {rest}.", "closed")
      for rest in ("9 in stores", "8 pm in stores", "8 at participating stores", "9 on our site",
                   "9 across all stores", "10 for all events", "9 AM Main Street")],
    *[(f"Contest closed to entrants from Friday's event at {rest}.", OPEN)
      for rest in ("3 of our stores", "3 participating stores", "100 Main St")],
    # A number before a bare name stays a clock, as it was before.
    *[(f"Contest closed to entrants from Friday's event at {rest}.", "closed")
      for rest in ("1250 Broadway", "1700 Friday", "2359 Sunday", "0900 Monday", "1200 Dec. 3", "1700 Sat",
                   "1700 London")],
    *[(f"Contest closed to entrants: those {rest}.", OPEN)
      for rest in ("from Canada, the US, and the UK must be 18", "from Canada, the US, and the UK need parental consent",
                   "from Canada, the US, and the UK cannot enter", "from Canada, the US, and the UK are not eligible",
                   "living in Canada, the US, or the UK are excluded", "from Canada, the U.S., and the U.K.",
                   "from Canada, the U.S., and the U.K. must be 18")],
    *[(f"Contest closed to entrants: those {rest}.", "closed")
      for rest in ("from Canada, the US, and the UK received prizes",
                   "from Canada, the U.S., and the U.K. have been notified",
                   "from Canada, the US, & the UK have been notified")],
    *[(f"Contest closed to entrants{lead}: those {rest}.", OPEN)
      for lead in (" from today", "")
      for rest in ("not 18 at the time of entry or registration", "not 18 at entry or registration",
                   "without parental consent for entry or registration",
                   "without parental consent for registration and entry", "without parental consent for their entry",
                   "without parental consent for this entry", "without parental consent for the purposes of entry")],
    *[(f"Contest closed to entrants{lead}: those {rest}.", "closed")
      for lead in (" from today", "")
      for rest in ("without an existing entry", "not on the list for entry or registration")],
    *[(f"Contest closed to entrants: those {rest}.", OPEN)
      for rest in ("not 18 at the time of their entry", "not 18 at the time of your entry")],
    # An open adjective of the relative clause before a completed update
    # names the group even when an obligation follows the update; one taking
    # an infinitive still restricts.
    *[(f"Contest closed to entrants: those from Canada who {rest}.", "closed")
      for rest in ("live there and are eligible have been notified and must reply within 48 hours",
                   "live there and are eligible received prizes and may enter again",
                   "are eligible were notified by email and must claim prizes by Friday")],
    *[(f"Contest closed to entrants: those from Canada who {rest}.", OPEN)
      for rest in ("live there and are eligible to receive shipped prizes may enter again",
                   "live there and are eligible may enter")],
    # A city and its region are one place; any other capitalized word after
    # the comma is not.
    *[(f"Contest closed to entrants: those from {rest}.", "closed")
      for rest in ("Toronto, Ontario who entered received prizes", "Toronto, Ontario were notified",
                   "Vancouver, BC received prizes", "Austin, Texas have been notified by email",
                   "Albany, New York received prizes")],
    *[(f"Contest closed to entrants: those from {rest}.", OPEN)
      for rest in ("Toronto, Ontario", "Austin, Texas must be 18", "Canada, Winners were notified",
                   "Toronto, Ontario who entered may enter again")],
    # A hyphenated modifier is one word; a bare date or a time possessive
    # before the channel dates the onset.
    *[(f"Contest closed to entrants from Friday's {rest}.", OPEN)
      for rest in ("giveaway through the in-app store", "event at 3 in-store locations",
                   "giveaway through in-app messages", "giveaway through our in-game store",
                   "giveaway through the on-site kiosk", "giveaway through our first-party app",
                   "event at 3 on-site booths")],
    *[(f"Contest closed to entrants from Friday's giveaway through {rest}.", "closed")
      for rest in ("the December newsletter", "the Monday newsletter", "Sunday Discord", "this week's newsletter",
                   "midweek's newsletter", "Sunday-evening Discord", "the Tuesday-night Discord",
                   "the Monday-morning newsletter", "the Monday-morning email", "the March-April newsletter",
                   "the mid-December newsletter", "the late-December newsletter", "the year-end newsletter",
                   "the end-of-month newsletter", "the Christmas newsletter", "the holiday newsletter",
                   "the spring newsletter", "the 2027 newsletter", "the Q1 newsletter")],
    *[(f"Contest closed to entrants from Friday's giveaway through {rest}.", OPEN)
      for rest in ("our friends app", "the 3rd party site", "our partner app")],
    # Only a bare open adjective describes the group; one with a complement,
    # or the main predicate itself, still restricts.
    *[(f"Contest closed to entrants: those from Canada who {rest}.", OPEN)
      for rest in ("live there and are eligible for prizes awarded by the sponsor may enter again",
                   "live there and are eligible for prizes shipped last week may enter again",
                   "live there and are eligible for prizes offered here may enter",
                   "live there and are eligible under the rules published last year may enter again",
                   "live there and are permitted under the rules posted online may enter again",
                   "live there and are able, having registered, may enter again",
                   "entered are eligible and were notified")],
    # A list after a city and its region, and a region code before a name.
    ("Contest closed to entrants: those from Toronto, Ontario, and Vancouver were notified.", "closed"),
    ("Contest closed to entrants: those from Canada, IN Winners were notified.", OPEN),
    # A clause opener after a bare adjective needs its own subject; before a
    # participle it states the adjective's condition.
    *[(f"Contest closed to entrants: those under 18 who live here and {rest} may enter.", OPEN)
      for rest in ("are eligible once approved", "are eligible once registered", "are eligible when registered",
                   "are eligible before registered", "are eligible so registered", "are allowed once registered",
                   "are welcome once registered")],
    *[(f"Contest closed to entrants: those from Canada who live there and {rest}.", "closed")
      for rest in ("are eligible and were invited received prizes", "are eligible and have registered were notified")],
    # A capitalized word after a dotted list opens a new sentence.
    *[(f"Contest closed to entrants: those {rest}.", OPEN)
      for rest in ("from Canada, Mexico, and the U.S. Winners were notified",
                   "from Canada, the U.S., and the U.K. Winners were notified",
                   "from Canada, the U.S., and the U.K. We notified the winners",
                   "living in Canada, Mexico, or the U.S. Winners have been notified")],
    *[(f"Contest closed to entrants: those from Canada, {rest}.", "closed")
      for rest in ("the US & the UK have been notified", "Mexico & the US received prizes")],
    # A capitalized modifier other than a platform, or a date word in any
    # part of one, names a dated issue.
    *[(f"Contest closed to entrants from Friday's livestream through the {rest}.", "closed")
      for rest in ("Thanksgiving newsletter", "Halloween newsletter", "Easter email", "back-to-school newsletter",
                   "midweek newsletter", "end-of-stream post", "end-of-giveaway email", "Season 4 newsletter",
                   "season finale post", "EOY newsletter", "EOM email", "Christmas-themed newsletter",
                   "holiday-themed email")],
    ("Contest closed to entrants from Friday's giveaway through the Steam launch page.", OPEN),
    # Lowercase clock, holiday, stage and result words date the issue too.
    *[(f"Contest closed to entrants from Friday's livestream through the {rest}.", "closed")
      for rest in ("5 pm post", "8pm stream post", "xmas newsletter", "deadline email", "closing post",
                   "last-chance email", "bfcm email", "winners post", "results email", "fall newsletter",
                   "christmas newsletter", "thanksgiving email", "kickoff email", "finale post", "premiere post",
                   "q1 newsletter", "eoy email")],
    # Only a known channel modifier makes the phrase a channel; any other
    # word may name a dated issue, as every "through" phrase did before.
    *[(f"Contest closed to entrants from Friday's livestream through the {rest}.", "closed")
      for rest in ("fallback email", "endorsed partner app", "december newsletter", "march newsletter",
                   "dec newsletter", "5 o'clock post", "weekend newsletter", "second newsletter", "2nd email",
                   "3rd newsletter", "last-minute email", "second-chance email")],
    *[(f"Contest closed to entrants from Friday's giveaway through {rest}.", OPEN)
      for rest in ("the draw entry page", "3 partner channels", "the 3rd party site", "our friends app",
                   "our in-game store", "the official app", "our mobile app")],
    # A bare "-ed" form after "to <claim verb>" is the update unless a finite
    # predicate follows; "each" is no determiner.
    *[(f"Contest closed to entrants: those {rest}.", "closed")
      for rest in ("under 18 who entered to win received prizes", "from Canada who entered to win received a code by email",
                   "from Canada who registered to win received a confirmation email",
                   "from Canada who signed up to win received confirmation emails",
                   "from Canada who entered to win claimed their prizes",
                   "from Canada who entered to win collected their prizes",
                   "from Canada who are eligible to win received prizes", "from Canada who were able to win received prizes",
                   "from Canada who entered to win won prizes", "from Canada who entered to win found prizes",
                   "from Canada who entered each received a code", "from Canada who signed up each received a code",
                   "from Canada who entered each qualified for a prize",
                   "not verified for entry", "not yet verified at registration", "not validated at registration",
                   "not processed for entry")],
    # A clause after a clock is no place count, and a zone is a clock word.
    *[(f"Contest closed to entrants from Friday's {rest}.", "closed")
      for rest in ("livestream at 6 when the event closes", "giveaway at 10 when stores open",
                   "livestream at 6 once the event ends", "livestream at 6 while the event is live",
                   "livestream at 6 if the event sells out", "livestream at 6 the event closes",
                   "livestream at 6 so the event can close", "livestream at 6 when the venue closes",
                   "event at 9 ET Main Street", "event at 9 EST Main Street", "event at 7 PT Market Square")],
    # Only a consent, age or residence restriction is dated by the entry.
    *[(f"Contest closed to entrants: those {rest}.", "closed")
      for rest in ("not approved by the sponsor for entry", "not accepted by the sponsor for entry",
                   "not authorized for entry", "not listed for entry", "not on the whitelist for entry",
                   "not in the raffle for entry", "not preapproved for entry")],
    # An age tail with its unit, and several degree words before a verbless
    # head.
    *[(f"Contest closed to entrants: those from Canada who entered {rest} may enter.", OPEN)
      for rest in ("when they turned 18 years old", "when they turned 18 again")],
    *[(f"Contest closed to entrants: those from Canada who entered while {rest} eligible were notified.", "closed")
      for rest in ("no longer", "not yet", "still not")],
    # An auxiliary after a coordinator is no main predicate for an attributive
    # past form; an age is a number in an age position, never a rank.
    *[(f"Contest closed to entrants: those {rest}.", "closed")
      for rest in ("from Canada who entered to win received prizes and may enter again",
                   "from Canada who entered to win received a code and must reply within 48 hours",
                   "from Canada who are eligible to win received prizes and must reply",
                   "from Canada who entered to win received prizes, and may enter again",
                   "not in the top 10 at the time of entry", "not among the first 100 at registration",
                   "not in the first 500 for entry", "not ranked in the top 50 for entry", "not in Round 2 for entry",
                   "not in Season 3 at registration",
                   "from Canada, the United Kingdom, and New Zealand were notified",
                   "from Canada, Mexico, and the Cayman Islands received prizes",
                   "from Canada, South Africa, and Puerto Rico were notified",
                   "from Canada who entered before registration closed Friday received prizes")],
    # Only a known place name runs on past its first word; a bare weekday,
    # date or "ago" phrase is a clause verb's own time; presence restricts.
    *[(f"Contest closed to entrants: those {rest}.", OPEN)
      for rest in ("from Canada, Mexico, and the US Winners were notified",
                   "from Canada, Mexico and the US Winners were notified",
                   "from Canada, Mexico, and the UK Winners have been notified",
                   "from Canada, Mexico, and Brazil Winners were notified",
                   "from Canada who entered before registration closed Friday may enter again",
                   "from Canada who entered before registration closed Friday, may enter again",
                   "from Canada who entered after registration opened Monday may enter again",
                   "from Canada who entered before registration closed March 3 may enter again",
                   "from Canada who entered after the draw was held a year ago may enter again",
                   "not physically present in Canada at the time of entry",
                   "not present in the US at the time of entry", "not under 18 without parental consent for entry")],
    # Only a draw outcome coordinated into the relative clause is the update.
    *[(f"Contest closed to entrants: those from Canada who entered and {rest} may enter again.", OPEN)
      for rest in ("were invited", "were eligible", "were approved", "were verified", "were registered",
                   "have registered")],
    # A negated admission status before an entry reference is the status.
    *[(f"Contest closed to entrants: those {rest}.", "closed")
      for rest in ("not approved for entry", "not accepted for entry", "not cleared for entry",
                   "not admitted for entry", "not yet approved for entry", "not accepted at registration")],
    # A draw outcome coordinated into the relative clause is the update; a
    # bare adjective before "but", a clause opener with its own subject, or a
    # participle modifying a noun after an infinitive.
    *[(f"Contest closed to entrants: those from Canada who {rest}.", "closed")
      for rest in ("entered and were selected must reply within 48 hours",
                   "entered and have been notified must reply within 48 hours",
                   "are eligible and were selected must reply within 48 hours",
                   "entered and were picked will receive prizes by mail",
                   "entered and were notified may claim their prize",
                   "live there and are eligible but did not win received a code",
                   "live there and are eligible because their parents consented received prizes",
                   "live there and are eligible since they registered received prizes",
                   "are eligible to receive prizes were notified")],
    *[(f"Contest closed to entrants: those from Canada who {rest}.", OPEN)
      for rest in ("are eligible to receive shipped prizes may enter again",
                   "are eligible to receive the signed prizes may enter again")],
    # A clause or punctuation between "to <claim verb>" and a later aux ends
    # the attributive reading, so the relative still reports a past outcome.
    *[(f"Contest closed to entrants: those from Canada who entered to win {rest}.", "closed")
      for rest in ("received prizes that will ship soon",
                   "received prizes; winners must reply within 48 hours",
                   "received prizes (shipping will take 2 weeks)",
                   "received prizes - shipping can take 2 weeks",
                   "received an email that must be answered within 48 hours",
                   "won prizes that will ship soon",
                   "received prizes")],
    ("Contest closed to entrants: those from Canada who are eligible to receive shipped gift cards must register.",
     OPEN),
    # An onset with a later limit ("until", "onwards") is a dated closure.
    *[(f"Contest closed to entrants from Friday's {rest}.", "closed")
      for rest in ("event at 3 of our stores until further notice",
                   "event at 100 Main St onwards",
                   "event at 100 Main St until Sunday",
                   "event at 100 Main St. until Sunday",
                   "event at 100 Main St. onwards",
                   "event at 100 Main Ave. through Sunday",
                   "event at 3 locations until Sunday",
                   "giveaway through Discord and Twitch until Sunday",
                   "giveaway through the app until Sunday",
                   "livestream until further notice")],
    *[(f"Contest closed to entrants from Friday's {rest}.", OPEN)
      for rest in ("event at 3 of our stores", "event at 100 Main St",
                   "event at 100 Main St. Doors open until Sunday",
                   "event at 100 Main Ave. Our hours run through Sunday",
                   "giveaway through Discord and Twitch", "giveaway through Discord")],
    # A place list ends at a known multiword name, not at the next capital.
    *[(f"Contest closed to entrants: those from Canada, {rest}.", OPEN)
      for rest in ("the US, and New York Winners were notified",
                   "Mexico, and El Salvador Winners were notified")],
    *[(f"Contest closed to entrants: those from Canada, {rest}.", "closed")
      for rest in ("the US, and New York were notified",
                   "the US, and New York City were notified",
                   "Mexico, and El Salvador were notified",
                   "the United Kingdom, and New Zealand were notified")],
    # Entry-collection negations stay reasons; age forms stay restrictions.
    *[(f"Contest closed to entrants from today: those {rest}.", "closed")
      for rest in ("not 18 or not accepted for entry",
                   "without parental consent or not approved for entry")],
    *[(f"Contest closed to entrants from today: those {rest}.", OPEN)
      for rest in ("not yet 18 at the time of entry",
                   "not at least 18 at the time of entry",
                   "not over 18 at entry",
                   "not older than 18 at the time of entry",
                   "not under 18 at registration")],
]


@pytest.mark.parametrize(("snippet", "expected"), FINDING_FOLLOW_UPS)
def test_finding_follow_ups_in_both_readers(monkeypatch, snippet, expected):
    _assert_both_readers(monkeypatch, snippet, expected)


TMOS_607_REVIEW_REGRESSIONS = [
    # P1-1: Coordinated manner/channel adverbs must not swallow the completed main predicate.
    ("Contest closed to entrants, over 50 who entered in person or remotely received prizes.", "closed"),
    ("Contest closed to entrants, over 50 who entered by mail or electronically received confirmation emails.", "closed"),
    ("Contest closed to entrants: those from Canada who entered online or locally received prizes.", "closed"),
    # P1-2: Negated outcomes, previous-winner restrictions, and confirmation-email/code entry receipts stay open.
    ("Contest closed to entrants: those from Canada who entered last month and won a prize are not eligible.", OPEN),
    ("Contest closed to entrants: those from Canada who entered previously and won a prize cannot enter.", OPEN),
    ("Contest closed to entrants: those from Canada who entered and received a confirmation email may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered and received a code may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered and were not selected may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered and were never notified may enter again.", OPEN),
    # P1-3: Attributive -ed participles before general/modified nouns inside verbless clauses stay embedded.
    ("Contest closed to entrants: those from Canada who entered while eligible registered residents were waiting may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered while eligible registered Canadian users were waiting may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered when invited verified guests were arriving may enter again.", OPEN),
    # P1-4: Dated/clock closures after addresses close; separate sentences & multi-channel/locative draws stay open.
    ("Contest closed to entrants from Friday's event at 100 Main St., until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St at 8 pm.", "closed"),
    ("Contest closed to entrants from Friday's event at 3 locations at 8 pm.", "closed"),
    ("Contest closed to entrants: those from CT. Through our site all other residents may enter.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Main St. Through our app you can still enter!", OPEN),
    ("Contest closed to entrants from Friday's giveaway through Discord or through Twitch.", OPEN),
    ("Contest closed to entrants from Friday's event at 3 of our stores through our partner app.", OPEN),
    ("Contest closed to entrants from Friday's giveaway through Discord in Canada.", OPEN),
    # P2-1: Coordinated negated admission statuses stay closed; age/consent entry references stay open.
    ("Contest closed to entrants from today: those without parental consent or not approved by the sponsor for entry.", "closed"),
    ("Contest closed to entrants: those not 18 or not authorized for entry.", "closed"),
    ("Contest closed to entrants: those not 18 or not on the whitelist for entry.", "closed"),
    ("Contest closed to entrants: those not 18 by the date of entry.", OPEN),
    ("Contest closed to entrants: those not 18 at the start of the entry period.", OPEN),
    ("Contest closed to entrants: those without parental consent for entry only.", OPEN),
    # P2-2: City-state closing commas, multi-pair lists, non-past place-list updates, verbless complements, bare eligible.
    ("Contest closed to entrants: those from Toronto, Ontario, were notified.", "closed"),
    ("Contest closed to entrants: those from Toronto, Ontario, who entered received prizes.", "closed"),
    ("Contest closed to entrants: those from Austin, Texas, and Vancouver, BC were notified.", "closed"),
    ("Contest closed to entrants: those from Canada, the US, and the UK are winners.", "closed"),
    ("Contest closed to entrants: those from Canada, the US, and the UK must claim prizes by Friday.", "closed"),
    ("Contest closed to entrants: those from Canada who entered while still eligible for the draw were notified.", "closed"),
    ("Contest closed to entrants: those from Canada who entered while still eligible, received prizes.", "closed"),
    ("Contest closed to entrants: those from Canada who are eligible for prizes shipped last week may enter again.", OPEN),
    # P2-3: Irregular participle 'given' and 3-word direct object 'the consent form' in coordinated consent clauses.
    ("Contest closed to entrants, under 18 whose parent or guardian has not given consent or formally consented.", OPEN),
    ("Contest closed to entrants: those under 18 whose parent or guardian has not given consent or formally consented cannot enter.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or guardian has not signed the consent form or formally consented.", OPEN),
    # P2-4: Comma before simple-past main verb and combined clause-tail complements (adverb+PP, comma date, age+PP).
    ("Contest closed to entrants: those from Canada who entered when they could register online, received prizes.", "closed"),
    ("Contest closed to entrants: those from Canada who entered before registration closed early on Friday may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered before registration closed on March 3, 2030 may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered when they turned 18 in Canada may enter again.", OPEN),
    # P3-1: Spoken first clocks and 'sharp' in abbreviated clock ranges.
    ("Contest closed to entrants: Over 50 who waited until between half past five and six received confirmation emails.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until between five o'clock and 6 received confirmation emails.", "closed"),
    ("Contest closed to entrants: Over 50 who waited until between 5:30 and 6 sharp received confirmation emails.", "closed"),
    # P3-2: Spelled hours before spelled zones and all-caps directional words in street names.
    ("Contest closed to entrants from Friday's livestream at eight Eastern.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 WEST Main St.", OPEN),
    # P3-3: Unicode non-breaking hyphen and fractional ranges before time units.
    ("Contest closed to entrants: employees selected by Training a half\u2011hour ago.", OPEN),
    ("Contest closed to entrants: employees selected by Training one and a half to two hours ago.", OPEN),
]


@pytest.mark.parametrize(("snippet", "expected"), TMOS_607_REVIEW_REGRESSIONS)
def test_tmos_607_review_regressions_in_both_readers(monkeypatch, snippet, expected):
    _assert_both_readers(monkeypatch, snippet, expected)


TMOS_607_PR29_REVIEW_REGRESSIONS = [
    # P1-1: Regular past main verbs with -ed object modifiers must not be swallowed by _adjective_clause_end.
    ("Contest closed to entrants: those from Canada who entered while still eligible received their shipped prizes.", "closed"),
    ("Contest closed to entrants: those from Canada who entered while still eligible received a signed jersey.", "closed"),
    ("Contest closed to entrants: those from Canada who entered while online received a signed jersey.", "closed"),
    ("Contest closed to entrants: those from Canada who entered while still eligible claimed their earned rewards.", "closed"),
    ("Contest closed to entrants: those from Canada who entered while eligible registered residents could wait may enter again.", OPEN),
    # P1-2: PP complements in verbless clauses must not stop at attributive/post-nominal -ed modifiers.
    ("Contest closed to entrants: those from Canada who entered while still eligible for prizes shipped last week may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered while still eligible for weekly featured prizes may enter again.", OPEN),
    # P1-3: Post-update claim modals after completed predicates keep eligible-opened relative groups closed.
    ("Contest closed to entrants: those from Canada who are eligible for the draw were notified and must reply by Friday.", "closed"),
    ("Contest closed to entrants: those from Canada who are eligible for the draw have been contacted and will receive a laptop.", "closed"),
    ("Contest closed to entrants: those from Canada who are eligible for the draw received prizes and must confirm their address.", "closed"),
    ("Contest closed to entrants: those from Canada who were eligible for the draw were notified and must reply by Friday.", "closed"),
    # P1-4: Place-list entry rules and prior-winner exclusions stay open; real winner/claim updates close.
    ("Contest closed to entrants: those from Canada, the US, and the UK must confirm eligibility before entering.", OPEN),
    ("Contest closed to entrants: those from Canada, the US, and the UK must confirm their age.", OPEN),
    ("Contest closed to entrants: those from Canada, the US, and the UK must reply to this post to enter.", OPEN),
    ("Contest closed to entrants: those from Toronto, Ontario, must confirm eligibility.", OPEN),
    ("Contest closed to entrants: those from Canada, the US, and the UK are winners of previous giveaways.", OPEN),
    ("Contest closed to entrants: those from Canada, the US, and the UK are recipients of company grants.", OPEN),
    # P1-5: Geographic adjectives before venue/place nouns are not timezones.
    ("Contest closed to entrants from Friday's event at three Pacific stores.", OPEN),
    ("Contest closed to entrants from Friday's event at two Eastern locations.", OPEN),
    ("Contest closed to entrants from Friday's event at four Central venues.", OPEN),
    ("Contest closed to entrants from Friday's event at one Mountain View store.", OPEN),
    ("Contest closed to entrants from Friday's event at two Central Park locations.", OPEN),
    # P1-6: Adverb-modified coordinated claim verbs (ever/once/first/never/previously) must not bypass outcome_status.
    ("Contest closed to entrants: those from Canada who entered and ever won a prize are not eligible.", OPEN),
    ("Contest closed to entrants: those from Canada who entered and once won a prize are not eligible.", OPEN),
    ("Contest closed to entrants: those from Canada who entered and first received a confirmation email may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered and never won a prize may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered and previously won a prize are not eligible.", OPEN),
    # P2-1: 'from now on'/'from today' onset limits, period after St. before 'at <clock>', and channel before venue.
    ("Contest closed to entrants from Friday's giveaway through Discord from now on.", "closed"),
    ("Contest closed to entrants from Friday's giveaway through Discord from today.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St. at 8 pm.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St., at 8 pm.", "closed"),
    ("Contest closed to entrants from Friday's giveaway through our app at 3 of our stores.", OPEN),
    # P2-2: Post-nominal participles after 'eligible to/for' or 'invited to' do not close giveaways.
    ("Contest closed to entrants: those from Canada who are eligible to win prizes shipped last week may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who are invited to the event held last week may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who are eligible for prizes shipped last week.", OPEN),
    # P2-3: Parental/guardian approval stays open; clause-0 and unrepeated-'not' admission clauses close.
    ("Contest closed to entrants: those without parental consent and not approved by a parent for entry.", OPEN),
    ("Contest closed to entrants: those not 18 and not approved by a guardian for entry.", OPEN),
    ("Contest closed to entrants from today: those not verified as Canadian residents for entry.", "closed"),
    ("Contest closed to entrants from today: those not 18 or on the whitelist for entry.", "closed"),
    ("Contest closed to entrants from today: those not 18 or verified by our team for entry.", "closed"),
    # P2-4: Non-consent objects/adverbs must not swallow 'reached'; 4-word consent objects stay open.
    ("Contest closed to entrants: those from Canada who entered the holiday giveaway and promptly reached the finals.", "closed"),
    ("Contest closed to entrants, over 50 who entered online or manually reached the finals.", "closed"),
    ("Contest closed to entrants, under 18 whose parent or guardian has not signed the parental consent form or formally consented.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or guardian has not given prior written consent or formally consented.", OPEN),
    # P3-1: All-caps street names (FIRST/SAINT/MOUNT) are not timezones.
    ("Contest closed to entrants from Friday's event at 100 FIRST Ave.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 SAINT Paul St.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 MOUNT Vernon Rd.", OPEN),
    # P3-2: 3-part geographic hierarchies, modified winner nouns, and can/may claim modals.
    ("Contest closed to entrants: those from Toronto, Ontario, Canada were notified.", "closed"),
    ("Contest closed to entrants: those from Canada, the US, and the UK are our grand prize winners.", "closed"),
    ("Contest closed to entrants: those from Canada, the US, and the UK can claim prizes by Friday.", "closed"),
    # P3-3: Ordinal day comma dates, time+PP and age+time clause-tail complements.
    ("Contest closed to entrants: those from Canada who entered before registration closed on March 3rd, 2030 may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered before registration closed last week in Canada may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered when they turned 18 last year may enter again.", OPEN),
]


@pytest.mark.parametrize(("snippet", "expected"), TMOS_607_PR29_REVIEW_REGRESSIONS)
def test_tmos_607_pr29_review_regressions_in_both_readers(monkeypatch, snippet, expected):
    _assert_both_readers(monkeypatch, snippet, expected)


TMOS_607_PR29_ROUND2_REGRESSIONS = [
    # P1-1: Predicative 'as' skipping must only run on negated admission clauses and never close restrictive predicates.
    ("Contest closed to entrants: those under 18 recognized as minors cannot enter.", OPEN),
    ("Contest closed to entrants: those from Quebec listed as ineligible cannot enter.", OPEN),
    ("Contest closed to entrants: those from Quebec identified as non-residents are not eligible.", OPEN),
    ("Contest closed to entrants: those from Quebec designated as excluded may not enter.", OPEN),
    ("Contest closed to entrants: those under 18 verified as underage cannot participate.", OPEN),
    ("Contest closed to entrants: those not residing in Canada identified as non-residents cannot enter.", OPEN),
    # P1-2: Consent channel adverbs and consent-document participles stay inside the relative clause.
    ("Contest closed to entrants, under 18 whose parent or guardian has not agreed in writing or verbally consented.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or guardian has not signed or electronically consented.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or guardian has not agreed or orally consented.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or guardian has not consented or personally approved.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or guardian has not signed and duly notarized the consent form.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or guardian has not signed and duly witnessed the release.", OPEN),
    ("Contest closed to entrants, under 18 whose parent or guardian has not signed and formally countersigned the consent form.", OPEN),
    # P1-3: 'already' + past claim verb still closes completed winner updates.
    ("Contest closed to entrants: those from Canada who entered and already received prizes must confirm their address.", "closed"),
    ("Contest closed to entrants: those from Canada who entered and already won a prize must reply by Friday.", "closed"),
    ("Contest closed to entrants: those from Canada who entered and already claimed prizes must reply by Friday.", "closed"),
    # P1-4: 'got notified/selected', 'reached/qualified for the finals', and 'who were eligible' close completed updates.
    ("Contest closed to entrants: those from Canada who are eligible for the draw got notified.", "closed"),
    ("Contest closed to entrants: those from Canada who are eligible to win got selected.", "closed"),
    ("Contest closed to entrants: those from Canada who are eligible for the draw reached the finals.", "closed"),
    ("Contest closed to entrants: those from Canada who are eligible for the draw qualified for the finals.", "closed"),
    ("Contest closed to entrants: those from Canada who were eligible for the draw got notified.", "closed"),
    ("Contest closed to entrants: those from Canada who were eligible for the draw reached the finals.", "closed"),
    # P1-5: Place-list entry instructions ('to enter') and prior-winner 'from' exclusions stay open.
    ("Contest closed to entrants: those from Canada, the US, and the UK must confirm their email address to enter.", OPEN),
    ("Contest closed to entrants: those from Canada, the US, and the UK must confirm their address to enter.", OPEN),
    ("Contest closed to entrants: those from Canada, the US, and the UK can redeem codes to enter.", OPEN),
    ("Contest closed to entrants: those from Canada, the US, and the UK are winners from previous giveaways.", OPEN),
    ("Contest closed to entrants: those from Canada, the US, and the UK are winners from last year.", OPEN),
    # P1-6: Post-nominal past claim participles in verbless PP complements stay open.
    ("Contest closed to entrants: those from Canada who entered while still eligible for prizes won last week may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered while still eligible for prizes claimed last week may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered while still eligible for entries accepted before Friday may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered while still eligible for items received last week may enter again.", OPEN),
    # P2-1: 'from <place/possessive event>' stays open; dotted 'a.m.'/'p.m.' after 'St.' closes.
    ("Contest closed to entrants from Friday's event at 100 Main St from June Lake.", OPEN),
    ("Contest closed to entrants from Friday's event at 3 of our stores from Monday's event.", OPEN),
    ("Contest closed to entrants from Friday's event at 3 of our stores from December's livestream.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Main St. at eight p.m.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St. from 9 a.m.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St. from 9:30 a.m.", "closed"),
    # P2-2: Coordinated regional venues and hyphenated 'in-store'/'on-site' stay open.
    ("Contest closed to entrants from Friday's event at three Pacific and two Atlantic stores.", OPEN),
    ("Contest closed to entrants from Friday's event at two Eastern or Western locations.", OPEN),
    ("Contest closed to entrants from Friday's event at two Pacific in-store locations.", OPEN),
    ("Contest closed to entrants from Friday's event at two Eastern on-site venues.", OPEN),
    # P2-3: 'his or her parent' parental approval stays open.
    ("Contest closed to entrants: those not 18 and not approved by his or her parent for entry.", OPEN),
    # Round-3 P2 cleanups: channel adverbs before coordinated entry verbs and possessive 'today's'/'this week's'/'next week's'.
    ("Contest closed to entrants: those from Canada who entered in person or electronically registered may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered by mail or electronically applied may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered online or locally participated may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered individually or jointly participated may enter again.", OPEN),
    ("Contest closed to entrants: those from Canada who entered online or remotely registered may enter again.", OPEN),
    ("Contest closed to entrants from Friday's event at 3 of our stores from this week's livestream.", OPEN),
    ("Contest closed to entrants from Friday's event at 3 of our stores from today's livestream.", OPEN),
    ("Contest closed to entrants from Friday's event at 3 of our stores from next week's event.", OPEN),
]


@pytest.mark.parametrize(("snippet", "expected"), TMOS_607_PR29_ROUND2_REGRESSIONS)
def test_tmos_607_pr29_round2_regressions_in_both_readers(monkeypatch, snippet, expected):
    _assert_both_readers(monkeypatch, snippet, expected)


TMOS_620_CT_AND_STREET_LIMIT_REGRESSIONS = [
    # Blocking 1: Central Time (CT) clock onsets and zero-street-word phrases must close, not parse as street addresses.
    ("Contest closed to entrants from Friday's livestream at 9 CT.", "closed"),
    ("Contest closed to entrants from Friday's livestream at 1800 CT.", "closed"),
    ("Contest closed to entrants from Friday's livestream at 8 to 10 CT.", "closed"),
    ("Contest closed to entrants from Friday's livestream at 8 Friday CT.", "closed"),
    ("Contest closed to entrants from Friday's livestream at 8 Sunday CT.", "closed"),
    ("Contest closed to entrants from Friday's giveaway through Discord at 9 CT.", "closed"),
    ("Contest closed to entrants from Friday's livestream at 9 way before midnight.", "closed"),
    # Positive controls: real Court street addresses without a later closure limit remain open.
    ("Contest closed to entrants from Friday's event at 100 Oak Ct.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Oak Court.", OPEN),
    ("Contest closed to entrants from Friday's event at 20 W 34th St.", OPEN),
    ("Contest closed to entrants from Friday's event at 350 5th Ave.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Oak Ct. until Sunday.", "closed"),
    # Blocking 2: Abbreviated street addresses followed by city/state/suite/parenthetical/preposition + closure limit must close.
    ("Contest closed to entrants from Friday's event at 100 Main St., Toronto, until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St., Boston, MA 02101 until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 350 5th Ave., Suite 200, until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 350 5th Ave. Suite 200 until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 350 5th Ave., Ste. 200, until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 350 5th Ave., Bldg. B, until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 350 5th Ave. #200 until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 500 Congress Blvd. in Austin at 8 pm.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main Ave. (downtown) through Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St. and 200 Oak Ave. until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St. at 9 CT.", "closed"),
    # Round 1 review fixes (P2-1 ordinal floors & unit letters + location, P2-2 dotted city/country, P3-1 unspaced em-dash).
    ("Contest closed to entrants from Friday's event at 100 Main St., 2nd Fl. until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St., Fl. 2 until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St., 2nd Fl., until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St., 2nd Fl., Toronto, until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St. 2nd Fl. until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St., Ste. A in Austin until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St., Bldg. B in Austin until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St., St. Louis, until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main Street, St. Louis, until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St., Ft. Worth, until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St., Washington, D.C., until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main Street, Washington, D.C., until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St., U.S., until Sunday.", "closed"),
    ("Contest closed to entrants from Friday's event at 100 Main St.\u2014until Sunday.", "closed"),
    # Negative controls: separate capitalized sentence after street address, state code FL., or address-only continuation stays open.
    ("Contest closed to entrants from Friday's event at 100 Main Ave. Doors open until Sunday.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Main Ave. Through our app, enter now.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Main Ave., through Discord.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Main Blvd. in Austin at 200 Oak Ave.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Main Ave., 2nd Fl. A winner enters until Sunday.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Main St., 2nd Fl. 100 prizes remain until Sunday.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Main Ave., in the bldg. A winner enters until Sunday.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Main St., Miami, FL. 100 prizes remain until Sunday.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Main St., Miami, FL. 3 days left until Sunday.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Main St., Miami, FL. 2026 rules apply until Sunday.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Main St., Miami, FL. A, B, and C open until Sunday.", OPEN),
    ("Contest closed to entrants from Friday's event at 100 Main Ave., U.S. Doors open until Sunday.", OPEN),
]


@pytest.mark.parametrize(("snippet", "expected"), TMOS_620_CT_AND_STREET_LIMIT_REGRESSIONS)
def test_tmos_620_ct_and_street_limit_regressions_in_both_readers(monkeypatch, snippet, expected):
    _assert_both_readers(monkeypatch, snippet, expected)


@pytest.mark.parametrize("unit", [" 9 AM", " 8 pm in", " Main", " 3 of", " CT", ", Toronto", " Suite 200", " Ste. 200", " (downtown)", ", St. Louis", ", D.C."])
def test_onset_address_stays_linear(unit):
    _scales_linearly(lambda text: extraction._place_list_end(text, 0), ", Texas")
    _scales_linearly(lambda text: extraction._ADDRESS_UNIT_PERIOD.sub(extraction._strip_address_unit_period, text), " 350 5th Ave., Ste. 200" + unit)
    _scales_linearly(lambda text: extraction._replace_address_mid_periods(text, ""), " 100 Main St., St. Louis, D.C." + unit)
    _scales_linearly(lambda text: extraction._STREET_LIMIT_PERIOD.sub(r"\1", text), " 100 Main St." + unit)
    _scales_linearly(extraction._negated_head, " or not verified for entry")
    _scales_linearly(lambda text: extraction._colon_after_closes(" those not " + text + "residents"), "verified as ")
    _scales_linearly(lambda text: extraction._SEPARATE_CLAUSE_LEAD.match(" from Friday's event at" + text), unit)
    _scales_linearly(lambda text: extraction._SEPARATE_CLAUSE_LEAD.match(" from Friday's event through" + text),
                     " Sunday" + unit)
