"""Exercise the real standalone UI with an isolated native browser and fake API.

Requires the declared optional browser dependency and an existing Chromium; no
runtime is installed by these tests. All network requests are intercepted.
"""
import copy
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


STATIC = Path(__file__).resolve().parents[1] / "src/giveaway_hunter/static"
APP = "http://127.0.0.1:18761"
SPONSOR = "https://example.org/synthetic-entry"
PRIVATE_NAME = "Synthetic private review person"
# The status tests pin the browser clock, locale and time zone so every rendered
# time and age is exact.
NOW = datetime(2026, 11, 19, 14, 38, 10, tzinfo=timezone.utc)
SESSION_ENDED = "Your session ended. Sign in again to continue; unsaved edits on this page were not kept."
HEALTHY = {"database": "ok", "worker": {"updated_at": "2026-11-19T14:37:00Z", "detail": {}}, "worker_healthy": True}


def ago(**delta):
    return (NOW - timedelta(**delta)).isoformat().replace("+00:00", "Z")


def words(text):
    """Collapse the narrow no-break spaces ICU puts before AM/PM."""
    return re.sub(r"\s+", " ", text.replace("\u202f", " ").replace("\u00a0", " ")).strip()


class SyntheticAPI:
    """An external system boundary; no application state or helpers are mocked."""

    def __init__(self):
        self.record = {
            "id": "synthetic-draw", "state": "prepared", "version": 3,
            "profile_version": 2, "prepared_profile_version": 2,
            "created_at": "2026-10-15T12:00:00Z", "updated_at": "2026-10-15T12:00:00Z",
            "candidate": {
                "url": SPONSOR, "title": "Synthetic laptop drawing", "sponsor": "Example Sponsor",
                "sponsor_domain": "example.org", "rules_url": "https://example.org/synthetic-rules",
                "prize_description": "A synthetic laptop", "category": "electronics",
                "useful_value": 400, "currency": "USD", "effort_minutes": 3,
                "deadline": "2030-01-31T23:59:00Z", "entry_limit": 1,
                "entry_frequency": "single", "limit_scope": "person",
            },
            "assessment": {"blocked": False, "eligibility": "eligible", "reasons": [], "flags": []},
            "ranking": {"score": 70, "why": [], "odds": {"tier": "unknown", "probability": None}},
        }
        self.profile = {"country": "US", "region": "NY", "age": 30, "verified": True,
                        "fields": {}, "available_fields": [], "version": 2}
        self.hold_next_overview = False
        self.held_overview = None
        self.hold_overviews = 0
        self.held_overviews = []
        self.hold_next_review = False
        self.held_review = None
        self.review_snapshot = None
        self.total = 1
        self.reservation_response_version = 4
        self.sponsor_navigations = []
        self.unexpected_requests = []
        self.extra_candidates = []
        self.sources = []
        self.receipts = []
        self.health = copy.deepcopy(HEALTHY)
        self.overview_status = None
        self.overview_detail = None
        self.overview_unreachable = False
        self.overview_requests = 0
        self.unauthorized = False
        self.login_rejected = False
        self.session_requests = []
        self.preview_requests = []
        self.fact_edits = []
        self.profile_edits = []
        self.prize_categories = ["travel", "computers", "gift-cards"]

    def overview(self):
        return {"candidates": [copy.deepcopy(self.record)] + copy.deepcopy(self.extra_candidates),
                "profile": self.profile, "sources": copy.deepcopy(self.sources),
                "receipts": copy.deepcopy(self.receipts), "metrics": {"total": self.total},
                "health": copy.deepcopy(self.health)}

    def synthetic_record(self, key, state, title, blocked=False):
        record = copy.deepcopy(self.record)
        record.update(id=key, state=state)
        record["candidate"].update(url=f"https://example.org/{key}", title=title)
        record["assessment"]["blocked"] = blocked
        return record

    def release_overview(self):
        assert self.held_overview is not None
        self.held_overview.fulfill(json=self.overview())
        self.held_overview = None

    def release_review(self):
        assert self.held_review is not None
        self.held_review.fulfill(json=self.review_snapshot)
        self.held_review = None

    def route(self, route):
        request = route.request
        url = request.url
        if self.unauthorized and url.startswith(APP + "/api/v1/"):
            route.fulfill(status=401, json={"detail": "Not authenticated"})
        elif url == APP + "/":
            route.fulfill(content_type="text/html", body=(STATIC / "index.html").read_text())
        elif url in {APP + "/static/app.js", APP + "/static/review.js", APP + "/static/style.css"}:
            name = url.rsplit("/", 1)[1]
            route.fulfill(content_type="text/javascript" if name.endswith(".js") else "text/css",
                          body=(STATIC / name).read_text())
        elif url == APP + "/static/hunters.svg":
            route.fulfill(content_type="image/svg+xml", body=(STATIC / "hunters.svg").read_text())
        elif url == APP + "/session":
            self.session_requests.append(request.method)
            if self.login_rejected and request.method == "POST":
                route.fulfill(status=401, json={"detail": "Invalid access token"})
            else:
                route.fulfill(json={"ok": True})
        elif url == APP + "/api/v1/overview":
            self.overview_requests += 1
            if self.hold_next_overview:
                self.hold_next_overview = False
                self.held_overview = route
            elif self.hold_overviews > 0:
                self.hold_overviews -= 1
                self.held_overviews.append(route)
            elif self.overview_unreachable:
                route.abort("connectionrefused")
            elif self.overview_status:
                body = {"detail": self.overview_detail} if self.overview_detail else {}
                route.fulfill(status=self.overview_status, json=body)
            else:
                route.fulfill(json=self.overview())
        elif url == APP + "/api/v1/schema":
            route.fulfill(json={"prize_categories": self.prize_categories, "transitions": {
                "discovered": ["shortlisted", "rejected"],
                "prepared": ["awaiting-human", "shortlisted"],
                "awaiting-human": ["submitted-unconfirmed", "shortlisted"],
                "submitted-unconfirmed": ["confirmed"],
            }})
        elif url == APP + "/api/v1/candidates/synthetic-draw/rules-preview":
            req = request.post_data_json
            self.preview_requests.append(req)
            preview = {"id": self.record["id"], "version": req["version"]}
            if req.get("listing"):
                preview.update(suggested_rules_url="https://example.org/winter-terms")
            else:
                preview.update(changes={
                    "rules_url": req["url"], "rules_text": req.get("text", "Official rules"),
                    "entry_limit": 1, "entry_frequency": "calendar-day", "entry_timezone": "America/New_York",
                    "limit_scope": "person", "sponsor": "Example Studio", "minimum_age": 21, "countries": ["US"],
                    "sponsor_verified": False, "rules_verified": False, "prefill_allowed": False,
                }, rule_signals={"automation": "prohibited", "marketing": "optional"})
            route.fulfill(json=preview)
        elif url == APP + "/api/v1/profile" and request.method == "PUT":
            self.profile_edits.append(request.post_data_json)
            self.profile.update(request.post_data_json["profile"])
            self.profile["version"] += 1
            route.fulfill(json=self.profile)
        elif url == APP + "/api/v1/candidates/synthetic-draw":
            if request.method == "PATCH":
                self.fact_edits.append(request.post_data_json)
                self.record["candidate"].update(request.post_data_json["candidate"])
                self.record["version"] += 1
            route.fulfill(json=copy.deepcopy(self.record) | {"events": [], "submissions": []})
        elif url == APP + "/api/v1/candidates/synthetic-draw/review":
            review = {"candidate_id": self.record["id"], "candidate_version": self.record["version"],
                      "profile_version": self.record["profile_version"],
                      "fields": {"name": PRIVATE_NAME, "email": "private-synthetic@example.test"}, "warnings": []}
            if self.hold_next_review:
                self.hold_next_review = False
                self.held_review = route
                self.review_snapshot = copy.deepcopy(review)
            else:
                route.fulfill(json=review)
        elif url == APP + "/api/v1/candidates/synthetic-draw/transition":
            assert request.method == "POST"
            assert request.post_data_json == {"version": 3, "state": "awaiting-human",
                                              "confirmed": False, "evidence": ""}
            self.record.update(state="awaiting-human", version=self.reservation_response_version)
            route.fulfill(json=copy.deepcopy(self.record))
        elif url == SPONSOR:
            self.sponsor_navigations.append(url)
            route.fulfill(content_type="text/html", body="<!doctype html><title>Synthetic sponsor</title>")
        else:
            self.unexpected_requests.append(url)
            route.abort("blockedbyclient")


@pytest.fixture
def standalone_browser():
    browser_api = pytest.importorskip("playwright.sync_api", reason="Optional Playwright runtime is unavailable")
    executable = shutil.which("chromium") or shutil.which("chromium-browser")
    if not executable:
        pytest.skip("An existing Chromium executable is required; this test never installs one")
    with browser_api.sync_playwright() as runtime:
        browser = runtime.chromium.launch(
            headless=True, executable_path=executable, proxy={"server": "http://127.0.0.1:9"},
            args=["--disable-background-networking", "--disable-component-update", "--disable-sync",
                  "--no-first-run", "--no-sandbox"],
        )
        context = browser.new_context(service_workers="block", locale="en-US", timezone_id="UTC")
        api = SyntheticAPI()
        context.route("**/*", api.route)
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("dialog", lambda dialog: dialog.accept())
        try:
            yield page, api, browser_api
            assert not errors
            assert not api.unexpected_requests
        finally:
            context.close()
            browser.close()


def pending_refresh_with_own_reserved_detail(page, api, browser_api):
    """Use ordinary UI actions, including the native modal's close boundary."""
    page.goto(APP + "/")
    page.get_by_role("button", name="Review ↗", exact=True).click()
    page.get_by_role("button", name="2. Reserve human handoff", exact=True).click()
    page.locator("#detail-dialog a.external-link").wait_for(state="visible")
    page.locator("#detail-dialog .icon-button").click()
    api.hold_next_overview = True
    page.get_by_role("button", name="↻ Refresh", exact=True).click()
    page.get_by_role("button", name="Review ↗", exact=True).click()
    page.locator("#detail-dialog a.external-link").wait_for(state="visible")
    assert api.held_overview is not None
    assert api.record["version"] == 4
    # A changed metric makes completion of the held refresh observable through
    # the public DOM even when the candidate remains unchanged in the control.
    api.total = 2


def click_available_entry_link(page, browser_api):
    links = page.locator("#detail-dialog a.external-link")
    if not links.count():
        return
    try:
        with page.expect_popup(timeout=700) as popup:
            links.click()
        popup.value.wait_for_load_state("domcontentloaded")
    except browser_api.TimeoutError:
        # A retained anchor may instead prevent its default action after
        # authority is revoked. Either behavior is acceptable to the caller.
        pass


def test_newer_observed_submission_revokes_open_detail_handoff(standalone_browser):
    page, api, browser_api = standalone_browser
    pending_refresh_with_own_reserved_detail(page, api, browser_api)
    api.record.update(state="submitted-unconfirmed", version=5)
    api.release_overview()
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("2")
    browser_api.expect(page.locator("#candidates tbody tr")).to_contain_text("submitted unconfirmed")
    click_available_entry_link(page, browser_api)
    assert api.sponsor_navigations == []


def test_unchanged_observed_reservation_allows_one_explicit_handoff(standalone_browser):
    page, api, browser_api = standalone_browser
    pending_refresh_with_own_reserved_detail(page, api, browser_api)
    api.release_overview()
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("2")
    click_available_entry_link(page, browser_api)
    assert api.sponsor_navigations == [SPONSOR]
    browser_api.expect(page.locator("#detail-dialog a.external-link")).to_have_count(0)


def test_newer_observed_profile_revokes_same_candidate_handoff(standalone_browser):
    page, api, browser_api = standalone_browser
    api.record.update(profile_version=1, prepared_profile_version=1)
    api.profile["version"] = 1
    pending_refresh_with_own_reserved_detail(page, api, browser_api)
    api.record["profile_version"] = 2
    api.profile["version"] = 2
    api.release_overview()
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("2")
    assert api.record["version"] == 4
    assert api.record["prepared_profile_version"] == 1
    click_available_entry_link(page, browser_api)
    assert api.sponsor_navigations == []


def test_later_reservation_response_cannot_authorize_another_devices_handoff(standalone_browser):
    page, api, browser_api = standalone_browser
    # The own3→4 transition commits before Store returns a fresh get. Another
    # device can release5, prepare6 and reserve7 before that response is read.
    api.reservation_response_version = 7
    page.goto(APP + "/")
    page.get_by_role("button", name="Review ↗", exact=True).click()
    page.get_by_role("button", name="2. Reserve human handoff", exact=True).click()
    browser_api.expect(page.locator("#detail-dialog .detail-topline")).to_contain_text("awaiting human")
    assert api.record["version"] == 7
    click_available_entry_link(page, browser_api)
    assert api.sponsor_navigations == []


def test_late_private_review_does_not_render_after_newer_profile_is_observed(standalone_browser):
    page, api, browser_api = standalone_browser
    api.record.update(profile_version=1, prepared_profile_version=1)
    api.profile["version"] = 1
    pending_refresh_with_own_reserved_detail(page, api, browser_api)
    api.hold_next_review = True
    with page.expect_request(APP + "/api/v1/candidates/synthetic-draw/review"):
        page.get_by_role("button", name="Reveal permitted fields", exact=True).click()
    assert api.held_review is not None
    api.record["profile_version"] = 2
    api.profile["version"] = 2
    api.release_overview()
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("2")
    api.release_review()
    page.wait_for_function("document.querySelector('#detail-dialog .private-review, #detail-dialog .dialog-error')")
    assert PRIVATE_NAME not in page.locator("#detail-dialog").inner_text()
    assert "private-synthetic@example.test" not in page.locator("#detail-dialog").inner_text()


def test_prepared_private_review_renders_without_a_handoff_grant(standalone_browser):
    page, api, browser_api = standalone_browser
    page.goto(APP + "/")
    api.hold_next_overview = True
    page.get_by_role("button", name="↻ Refresh", exact=True).click()
    page.get_by_role("button", name="Review ↗", exact=True).click()
    api.hold_next_review = True
    with page.expect_request(APP + "/api/v1/candidates/synthetic-draw/review"):
        page.get_by_role("button", name="Reveal permitted fields", exact=True).click()
    assert api.held_review is not None
    api.total = 2
    api.release_overview()
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("2")
    api.release_review()
    browser_api.expect(page.locator("#detail-dialog .private-review")).to_contain_text(PRIVATE_NAME)
    assert api.record["state"] == "prepared"
    assert api.record["version"] == 3
    assert api.sponsor_navigations == []


def test_refresh_completion_removes_private_fields_after_newer_profile_is_observed(standalone_browser):
    page, api, browser_api = standalone_browser
    api.record.update(profile_version=1, prepared_profile_version=1)
    api.profile["version"] = 1
    pending_refresh_with_own_reserved_detail(page, api, browser_api)
    page.get_by_role("button", name="Reveal permitted fields", exact=True).click()
    browser_api.expect(page.locator("#detail-dialog .private-review")).to_contain_text(PRIVATE_NAME)
    api.record["profile_version"] = 2
    api.profile["version"] = 2
    api.release_overview()
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("2")
    assert PRIVATE_NAME not in page.locator("#detail-dialog").inner_text()
    assert "private-synthetic@example.test" not in page.locator("#detail-dialog").inner_text()


def test_unchanged_refresh_allows_explicit_prepared_private_review_without_handoff_grant(standalone_browser):
    page, api, browser_api = standalone_browser
    page.goto(APP + "/")
    # Hold the Refresh read, not the first load still being served.
    browser_api.expect(page.locator("#workspace")).to_be_visible()
    api.hold_next_overview = True
    page.get_by_role("button", name="↻ Refresh", exact=True).click()
    page.get_by_role("button", name="Review ↗", exact=True).click()
    page.get_by_role("button", name="Reveal permitted fields", exact=True).click()
    browser_api.expect(page.locator("#detail-dialog .private-review")).to_contain_text(PRIVATE_NAME)
    assert api.held_overview is not None
    api.total = 2
    api.release_overview()
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("2")
    browser_api.expect(page.locator("#detail-dialog .private-review")).to_have_count(0)
    page.get_by_role("button", name="Reveal permitted fields", exact=True).click()
    browser_api.expect(page.locator("#detail-dialog .private-review")).to_contain_text(PRIVATE_NAME)
    assert api.record["state"] == "prepared"
    assert api.record["version"] == 3
    assert api.sponsor_navigations == []


# --- Status honesty: what the person can tell about the data and the worker ---------------------

def open_workspace(page, browser_api, *, width=None):
    """Load the app at the pinned time and wait until the workspace is on screen."""
    if width:
        page.set_viewport_size({"width": width, "height": 800})
    page.clock.install(time=NOW)
    page.goto(APP + "/")
    browser_api.expect(page.locator("#workspace")).to_be_visible()


def strip_items(page):
    return page.locator("#status-strip .status-item")


def refresh_clicked(page):
    page.get_by_role("button", name="↻ Refresh", exact=True).click()


def test_topbar_reports_read_time_and_ticks_without_refetching(standalone_browser):
    page, api, browser_api = standalone_browser
    api.hold_next_overview = True
    page.clock.install(time=NOW)
    page.goto(APP + "/")
    browser_api.expect(page.locator("#connection")).to_have_text("Private workspace")
    api.release_overview()
    connection = page.locator("#connection")
    browser_api.expect(connection).to_have_text("Read 2:38 PM · just now")
    # The age is text that ticks; it must never be announced on every tick.
    assert page.evaluate("document.querySelector('#connection').closest('[aria-live],[role=status],[role=alert],[role=log]')") is None
    page.clock.fast_forward("12:00")
    browser_api.expect(connection).to_have_text("Read 2:38 PM · 12 min ago")
    page.clock.fast_forward("03:00:00")
    browser_api.expect(connection).to_have_text("Read 2:38 PM · 3 h ago")
    assert api.overview_requests == 1
    browser_api.expect(page.locator("#status-strip")).to_be_hidden()


def test_failed_refresh_says_data_is_stale_and_retry_recovers(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    page.clock.fast_forward("41:00")
    api.overview_status = 500
    refresh_clicked(page)
    strip = page.locator("#status-strip")
    browser_api.expect(strip).to_be_visible()
    assert strip.get_attribute("role") == "status"
    browser_api.expect(page.locator("#connection")).to_have_text("Refresh failed · showing data read 2:38 PM")
    browser_api.expect(strip_items(page)).to_have_count(1)
    item = strip_items(page).first
    browser_api.expect(item.locator("strong")).to_have_text("Refresh failed at 3:19 PM")
    browser_api.expect(item.locator(".badge.warning")).to_have_text("Stale data")
    browser_api.expect(item.locator("p")).to_have_text(
        "Request failed (500). The workspace below shows data read at 2:38 PM and may be out of date.")
    # The previous rows stay on screen, and the failure is not also shouted in the notice.
    browser_api.expect(page.locator("#candidates tbody tr")).to_contain_text("Synthetic laptop drawing")
    browser_api.expect(page.locator("#notice")).to_be_hidden()
    retry = page.get_by_role("button", name="Retry refresh", exact=True)
    assert retry.bounding_box()["height"] >= 44
    # A retry that fails again keeps keyboard focus on the retry control.
    api.overview_detail = "Database is unavailable."
    retry.focus()
    page.keyboard.press("Enter")
    browser_api.expect(item.locator("p")).to_have_text(
        "Database is unavailable. The workspace below shows data read at 2:38 PM and may be out of date.")
    browser_api.expect(page.get_by_role("button", name="Retry refresh", exact=True)).to_be_focused()
    browser_api.expect(page.locator("#notice")).to_be_hidden()
    # A successful read removes the warning and the topbar reports the new read time.
    api.overview_status = None
    page.keyboard.press("Enter")
    browser_api.expect(strip).to_be_hidden()
    browser_api.expect(page.locator("#connection")).to_have_text("Read 3:19 PM · just now")
    browser_api.expect(page.get_by_role("button", name="↻ Refresh", exact=True)).to_be_focused()


def test_saved_notice_does_not_claim_the_workspace_is_current(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    page.get_by_role("button", name="Review ↗", exact=True).click()
    page.get_by_role("button", name="2. Reserve human handoff", exact=True).click()
    browser_api.expect(page.locator("#detail-dialog .detail-topline")).to_contain_text("awaiting human")
    notice = page.locator("#notice")
    browser_api.expect(notice).to_have_text("Saved.")
    browser_api.expect(notice).not_to_have_class(re.compile(r"\berror\b"))
    browser_api.expect(page.locator("#status-strip")).to_be_hidden()


def test_refresh_failure_after_a_save_is_reported_by_the_strip_not_the_notice(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    page.get_by_role("button", name="Review ↗", exact=True).click()
    api.overview_status = 500
    page.get_by_role("button", name="2. Reserve human handoff", exact=True).click()
    browser_api.expect(page.locator("#status-strip .status-item strong")).to_have_text("Refresh failed at 2:38 PM")
    browser_api.expect(page.locator("#notice")).to_have_text("Saved.")
    browser_api.expect(page.locator("#notice")).not_to_have_class(re.compile(r"\berror\b"))
    # Inside an open dialog the existing dialog error box still carries the message.
    browser_api.expect(page.locator("#detail-dialog .dialog-error")).to_have_text("Request failed (500)")
    browser_api.expect(page.locator("#connection")).to_have_text("Refresh failed · showing data read 2:38 PM")


# Overlapping reads can settle in any order (two quick Refresh presses, or a save's
# refresh while another is running). The newest read to settle decides what is shown.

def settled(page):
    """Wait for one more full request round trip, so an earlier released response is processed."""
    page.evaluate("() => fetch('/static/hunters.svg', {cache: 'no-store'}).then((response) => response.text())")


def test_older_read_finishing_late_cannot_clear_a_newer_failure(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    page.clock.fast_forward("41:00")
    api.hold_next_overview = True
    refresh_clicked(page)
    api.overview_status = 500
    refresh_clicked(page)
    connection = page.locator("#connection")
    browser_api.expect(connection).to_have_text("Refresh failed · showing data read 2:38 PM")
    api.overview_status = None
    api.total = 2
    api.release_overview()
    settled(page)
    # The latest attempt failed, so the warning stays and the older read's rows are not shown as fresh.
    browser_api.expect(connection).to_have_text("Refresh failed · showing data read 2:38 PM")
    browser_api.expect(page.locator("#status-strip .status-item strong")).to_have_text("Refresh failed at 3:19 PM")
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("1")
    # A new read still recovers.
    refresh_clicked(page)
    browser_api.expect(page.locator("#status-strip")).to_be_hidden()
    browser_api.expect(connection).to_have_text("Read 3:19 PM · just now")
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("2")


def test_older_read_finishing_late_cannot_replace_newer_rows(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    api.hold_next_overview = True
    refresh_clicked(page)
    page.clock.fast_forward("05:00")
    api.total = 3
    refresh_clicked(page)
    metric = page.locator("#metrics .metric-value").first
    browser_api.expect(metric).to_have_text("3")
    browser_api.expect(page.locator("#connection")).to_have_text("Read 2:43 PM · just now")
    api.total = 2
    api.release_overview()
    settled(page)
    browser_api.expect(metric).to_have_text("3")
    browser_api.expect(page.locator("#connection")).to_have_text("Read 2:43 PM · just now")


def test_superseded_read_still_revokes_a_handoff_it_saw_change(standalone_browser):
    page, api, browser_api = standalone_browser
    page.goto(APP + "/")
    page.get_by_role("button", name="Review ↗", exact=True).click()
    page.get_by_role("button", name="2. Reserve human handoff", exact=True).click()
    page.locator("#detail-dialog a.external-link").wait_for(state="visible")
    page.locator("#detail-dialog .icon-button").click()
    api.hold_next_overview = True
    refresh_clicked(page)
    api.total = 2
    refresh_clicked(page)
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("2")
    page.get_by_role("button", name="Review ↗", exact=True).click()
    page.locator("#detail-dialog a.external-link").wait_for(state="visible")
    # The older read saw the entry submitted elsewhere. Its rows are stale, but versions only move
    # forward, so what it saw still withdraws the open handoff.
    api.record.update(state="submitted-unconfirmed", version=5)
    api.release_overview()
    browser_api.expect(page.locator("#detail-dialog a.external-link")).to_have_count(0)
    browser_api.expect(page.get_by_role("button", name="Review changed · reopen details", exact=True)).to_be_disabled()
    assert api.sponsor_navigations == []


def test_read_in_flight_at_sign_out_cannot_reopen_the_workspace(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    api.hold_next_overview = True
    refresh_clicked(page)
    page.locator("#logout").click()
    browser_api.expect(page.locator("#login")).to_be_visible()
    api.release_overview()
    settled(page)
    browser_api.expect(page.locator("#login")).to_be_visible()
    browser_api.expect(page.locator("#workspace")).to_be_hidden()
    browser_api.expect(page.locator("#connection")).to_have_text("Private workspace")


def test_read_failing_after_sign_out_reports_nothing_in_the_next_session(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    api.hold_next_overview = True
    refresh_clicked(page)
    page.locator("#logout").click()
    browser_api.expect(page.locator("#login")).to_be_visible()
    api.held_overview.fulfill(status=500, json={})
    api.held_overview = None
    settled(page)
    browser_api.expect(page.locator("#login-error")).to_have_text("")
    page.locator("#access-token").fill("synthetic-token")
    page.get_by_role("button", name="Open workspace").click()
    browser_api.expect(page.locator("#workspace")).to_be_visible()
    browser_api.expect(page.locator("#notice")).to_be_hidden()
    browser_api.expect(page.locator("#status-strip")).to_be_hidden()
    browser_api.expect(page.locator("#connection")).to_have_text("Read 2:38 PM · just now")


WORKER_CASES = {
    "running": (
        HEALTHY, "Worker running", None),
    "running-with-errors": (
        HEALTHY | {"worker": {"updated_at": "2026-11-19T14:37:00Z", "detail": {"errors": ["a", "b"]}}},
        "Worker running · last cycle reported 2 errors", None),
    "running-with-one-error": (
        HEALTHY | {"worker": {"updated_at": "2026-11-19T14:37:00Z", "detail": {"errors": ["a"]}}},
        "Worker running · last cycle reported 1 error", None),
    "running-with-no-errors": (
        HEALTHY | {"worker": {"updated_at": "2026-11-19T14:37:00Z", "detail": {"errors": []}}},
        "Worker running", None),
    "not-reporting": (
        {"database": "ok", "worker": {"updated_at": "2026-11-19T07:38:10Z", "detail": {}}, "worker_healthy": False},
        "Worker not reporting",
        ("Background worker not reporting", "Worker not reporting",
         "No heartbeat since Nov 19, 2026, 7:38 AM (7 h ago). Discovery polling and automatic expiry may be paused "
         "until it reports again. Recorded entries are unchanged.")),
    "never-reported": (
        {"database": "ok", "worker": None, "worker_healthy": False},
        "Worker never reported",
        ("Background worker has never reported", "Worker stopped",
         "No heartbeat is recorded. Discovery polling and automatic expiry do not run until it reports. "
         "Recorded entries are unchanged.")),
    "health-empty": (
        {}, "Worker status unknown",
        ("Worker status unknown", "Unknown", "The workspace did not report the background worker's health.")),
    "health-missing": (
        None, "Worker status unknown",
        ("Worker status unknown", "Unknown", "The workspace did not report the background worker's health.")),
    "health-not-an-object": (
        "ok", "Worker status unknown",
        ("Worker status unknown", "Unknown", "The workspace did not report the background worker's health.")),
    "health-flag-not-boolean": (
        {"database": "ok", "worker": {"updated_at": "2026-11-19T14:37:00Z", "detail": {}}, "worker_healthy": "yes"},
        "Worker status unknown",
        ("Worker status unknown", "Unknown", "The workspace did not report the background worker's health.")),
}


@pytest.mark.parametrize("name", list(WORKER_CASES))
def test_worker_health_is_worded_in_the_topbar_and_the_strip(standalone_browser, name):
    health, topbar, strip_item = WORKER_CASES[name]
    page, api, browser_api = standalone_browser
    api.health = health
    open_workspace(page, browser_api)
    browser_api.expect(page.locator("#worker-status")).to_have_text(topbar)
    strip = page.locator("#status-strip")
    if strip_item is None:
        browser_api.expect(strip).to_be_hidden()
        return
    title, state, text = strip_item
    browser_api.expect(strip).to_be_visible()
    browser_api.expect(strip_items(page)).to_have_count(1)
    browser_api.expect(strip_items(page).locator("strong")).to_have_text(title)
    browser_api.expect(strip_items(page).locator(".badge.warning")).to_have_text(state)
    assert words(strip_items(page).locator("p").inner_text()) == text
    # The warning is on every view, not only the opportunities list.
    page.get_by_role("button", name="Discovery sources").click()
    browser_api.expect(strip).to_be_visible()


def test_stale_data_and_a_stopped_worker_are_listed_together_and_age_in_place(standalone_browser):
    page, api, browser_api = standalone_browser
    api.health = {"database": "ok", "worker": {"updated_at": ago(minutes=61), "detail": {}}, "worker_healthy": False}
    open_workspace(page, browser_api)
    api.overview_status = 500
    refresh_clicked(page)
    browser_api.expect(strip_items(page)).to_have_count(2)
    browser_api.expect(strip_items(page).nth(0).locator("strong")).to_have_text("Refresh failed at 2:38 PM")
    worker = strip_items(page).nth(1)
    browser_api.expect(worker.locator("strong")).to_have_text("Background worker not reporting")
    browser_api.expect(worker.locator("p")).to_contain_text("No heartbeat since Nov 19, 2026, 1:37 PM (1 h ago).")
    page.clock.fast_forward("02:00:00")
    browser_api.expect(worker.locator("p")).to_contain_text("(3 h ago)")


def test_session_end_explains_itself_and_clears_private_state(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    page.get_by_role("button", name="Your preferences").click()
    assert page.locator("#profile-json").input_value() != ""
    page.get_by_role("button", name="Opportunities").click()
    page.get_by_role("button", name="Review ↗", exact=True).click()
    browser_api.expect(page.locator("#detail-dialog")).to_be_visible()
    api.unauthorized = True
    page.get_by_role("button", name="Reveal permitted fields", exact=True).click()
    browser_api.expect(page.locator("#login")).to_be_visible()
    browser_api.expect(page.locator("#workspace")).to_be_hidden()
    browser_api.expect(page.locator("#login-error")).to_have_text(SESSION_ENDED)
    assert page.evaluate("document.querySelector('#detail-dialog').open") is False
    assert page.locator("#profile-json").input_value() == ""
    # Signing in again starts clean: no stale error or warning from the ended session.
    api.unauthorized = False
    page.locator("#access-token").fill("synthetic-token")
    page.get_by_role("button", name="Open workspace").click()
    browser_api.expect(page.locator("#workspace")).to_be_visible()
    browser_api.expect(page.locator("#login-error")).to_have_text("")
    browser_api.expect(page.locator("#notice")).to_be_hidden()
    browser_api.expect(page.locator("#status-strip")).to_be_hidden()


def test_deliberate_sign_out_and_first_visit_show_no_session_error(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    page.locator("#logout").click()
    browser_api.expect(page.locator("#login")).to_be_visible()
    browser_api.expect(page.locator("#login-error")).to_have_text("")
    assert api.session_requests == ["DELETE"]
    # A first visit without a session simply shows the sign-in form.
    api.unauthorized = True
    page.reload()
    browser_api.expect(page.locator("#login")).to_be_visible()
    browser_api.expect(page.locator("#login-error")).to_have_text("")
    # A rejected token shows only its own message.
    api.login_rejected = True
    page.locator("#access-token").fill("wrong")
    page.get_by_role("button", name="Open workspace").click()
    browser_api.expect(page.locator("#login-error")).to_have_text("Invalid access token")


def test_first_load_failure_is_explained_on_the_sign_in_screen(standalone_browser):
    page, api, browser_api = standalone_browser
    api.overview_status = 500
    page.goto(APP + "/")
    browser_api.expect(page.locator("#login-error")).to_have_text(
        "The workspace could not be loaded: Request failed (500). Sign in again to retry.")
    browser_api.expect(page.locator("#workspace")).to_be_hidden()
    api.overview_status = None
    page.locator("#access-token").fill("synthetic-token")
    page.get_by_role("button", name="Open workspace").click()
    browser_api.expect(page.locator("#workspace")).to_be_visible()
    browser_api.expect(page.locator("#login-error")).to_have_text("")
    browser_api.expect(page.locator("#status-strip")).to_be_hidden()


@pytest.mark.parametrize("width", [320, 390, 700])
def test_status_stays_visible_on_phone_widths_without_overflow(standalone_browser, width):
    page, api, browser_api = standalone_browser
    api.health = {"database": "ok", "worker": {"updated_at": ago(hours=7), "detail": {}}, "worker_healthy": False}
    open_workspace(page, browser_api, width=width)
    browser_api.expect(page.locator("#connection")).to_be_visible()
    browser_api.expect(page.locator("#connection")).to_have_text("Read 2:38 PM · just now")
    api.overview_status = 500
    refresh_clicked(page)
    browser_api.expect(page.locator("#connection")).to_have_text("Refresh failed · showing data read 2:38 PM")
    for selector in ("#connection", "#worker-status", "#status-strip", "#refresh"):
        browser_api.expect(page.locator(selector)).to_be_visible()
        box = page.locator(selector).bounding_box()
        assert box["x"] >= 0 and box["x"] + box["width"] <= width, selector
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")
    retry = page.get_by_role("button", name="Retry refresh", exact=True)
    assert retry.bounding_box()["height"] >= 44


def test_healthy_worker_word_may_yield_to_the_read_status_on_a_phone(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api, width=320)
    browser_api.expect(page.locator("#connection")).to_be_visible()
    browser_api.expect(page.locator("#connection")).to_have_text("Read 2:38 PM · just now")
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")


def source_row(page, name):
    return page.locator("#sources tbody tr").filter(has_text=name)


def test_discovery_shows_new_leads_and_repeats_only_for_validated_polls(standalone_browser):
    page, api, browser_api = standalone_browser
    base = {"enabled": True, "approved": True, "url": "https://example.org/feed",
            "last_result": {"created": 99}, "policy_notes": "Example policy"}
    success = {"status": "succeeded", "completed_at": ago(minutes=8)}
    search = {"kind": "ody-search", "examined": 30, "created": 0, "duplicate_held": 2,
              "skipped": {"uncertain": 3, "not-entry-announcement": 25}, "ambiguous": 0, "skipped_cap": 0}
    api.sources = [
        base | {"id": "search", "name": "Shop draws", "poll": success | {"result": search}},
        base | {"id": "feed", "name": "Example feed", "poll": success | {
            "result": {"admitted": 2, "examined": 4, "skipped": {"closed": 2}}}},
        base | {"id": "missing", "name": "No counts", "poll": {"status": "unknown"}},
    ]
    open_workspace(page, browser_api)
    browser_api.expect(page.locator("#metrics")).to_contain_text("Last search · 0 new from 30")
    page.get_by_role("button", name="Discovery sources").click()
    browser_api.expect(source_row(page, "Shop draws")).to_contain_text(
        "30 examined · 0 new · 2 already tracked · 28 filtered")
    browser_api.expect(source_row(page, "Example feed")).to_contain_text("4 examined · 2 admitted")
    assert "99" not in source_row(page, "No counts").inner_text()


def test_source_poll_outcomes_are_worded_with_age_and_overdue(standalone_browser):
    page, api, browser_api = standalone_browser
    base = {"url": "https://example.org/feed", "policy_notes": "Synthetic policy note", "enabled": True,
            "approved": True}
    api.sources = [
        base | {"id": "s-failed", "name": "Feed failed", "poll": {
            "status": "failed", "started_at": ago(hours=7, minutes=1), "completed_at": ago(hours=7),
            "error_type": "timeout"}},
        base | {"id": "s-failed-bare", "name": "Feed failed bare", "poll": {
            "status": "failed", "started_at": None, "completed_at": ago(minutes=5)}},
        base | {"id": "s-started", "name": "Feed started", "poll": {
            "status": "started", "started_at": ago(days=4), "completed_at": None}},
        base | {"id": "s-ok", "name": "Feed succeeded", "poll": {
            "status": "succeeded", "started_at": ago(minutes=39), "completed_at": ago(minutes=38)}},
        base | {"id": "s-never", "name": "Feed never", "enabled": False, "poll": {"status": "never-polled"}},
        base | {"id": "s-unknown", "name": "Feed unknown", "poll": {"status": "unknown"}},
        base | {"id": "s-missing", "name": "Feed missing", "poll": None},
        base | {"id": "s-odd", "name": "Feed odd", "poll": {"status": "mystery"}},
        base | {"id": "s-paused", "name": "Feed paused", "enabled": False, "poll": {
            "status": "succeeded", "started_at": ago(hours=5), "completed_at": ago(hours=5)}},
        base | {"id": "s-unapproved", "name": "Feed unapproved", "approved": False, "poll": {
            "status": "succeeded", "started_at": ago(hours=5), "completed_at": ago(hours=5)}},
        base | {"id": "s-recent", "name": "Feed recent", "poll": {
            "status": "succeeded", "started_at": ago(hours=1, minutes=59), "completed_at": ago(hours=1, minutes=58)}},
    ]
    open_workspace(page, browser_api)
    page.get_by_role("button", name="Discovery sources").click()

    def last_poll(name):
        cell = source_row(page, name).locator("td").nth(2)
        browser_api.expect(cell).to_be_visible()
        return cell, words(cell.inner_text())

    cell, text = last_poll("Feed failed")
    assert text == "Failed · Nov 19, 2026, 7:38 AM (7 h ago) · timeout Overdue"
    assert cell.locator(".badge.warning").first.inner_text() == "Failed"
    assert cell.locator(".badge.warning").nth(1).inner_text() == "Overdue"
    assert last_poll("Feed failed bare")[1] == "Failed · Nov 19, 2026, 2:33 PM (5 min ago)"
    cell, text = last_poll("Feed started")
    assert text == "No result · started Nov 15, 2026, 2:38 PM (4 d ago) Overdue"
    assert cell.locator(".badge.warning").first.inner_text() == "No result"
    cell, text = last_poll("Feed succeeded")
    assert text == "Succeeded · Nov 19, 2026, 2:00 PM (38 min ago)"
    assert cell.locator(".badge").first.get_attribute("class").split() == ["badge"]
    cell, text = last_poll("Feed never")
    assert text == "Never polled"
    assert cell.locator(".badge.neutral").inner_text() == "Never polled"
    for name in ("Feed unknown", "Feed missing", "Feed odd"):
        cell, text = last_poll(name)
        assert text == "Unknown · no validated poll outcome is recorded", name
        assert cell.locator(".badge.neutral").inner_text() == "Unknown"
    # Overdue needs an enabled, approved source whose latest poll is over two hours old.
    assert last_poll("Feed paused")[1] == "Succeeded · Nov 19, 2026, 9:38 AM (5 h ago)"
    assert last_poll("Feed unapproved")[1] == "Succeeded · Nov 19, 2026, 9:38 AM (5 h ago)"
    assert "Overdue" not in last_poll("Feed recent")[1]
    assert "Never" not in source_row(page, "Feed missing").inner_text()
    # Passing the two-hour mark without a refresh makes the source overdue.
    page.clock.fast_forward("01:00")
    browser_api.expect(source_row(page, "Feed recent").locator("td").nth(2)).to_contain_text("Overdue")


# --- Decision panel: every row is reachable -------------------------------------------------

def decision_fixture(api, *, awaiting=1, prepared=4, blocked=4, receipts=2, linked_receipts=1):
    """Compose the panel's rows in its fixed order: reconcile, reserve, blocked, receipts."""
    api.extra_candidates = (
        [api.synthetic_record(f"await-{n}", "awaiting-human", f"Awaiting {n}") for n in range(awaiting)]
        + [api.synthetic_record(f"prep-{n}", "prepared", f"Prepared {n}") for n in range(prepared - 1)]
        + [api.synthetic_record(f"block-{n}", "discovered", f"Blocked {n}", blocked=True) for n in range(blocked)]
    )
    api.receipts = [
        {"id": f"r-{n}", "kind": "confirmation", "subject": f"Receipt {n}", "sender_domain": "example.org",
         "created_at": ago(hours=n + 1), "candidate_id": "synthetic-draw" if n < linked_receipts else None}
        for n in range(receipts)
    ]


def decision_rows(page):
    return page.locator("#decision-list > li")


def test_profile_shortcut_never_assumes_eligibility_and_saves_only_reviewed_fields(standalone_browser):
    page, api, browser_api = standalone_browser
    api.profile.update(verified=False, age=None, country=None, region=None, fields={})
    page.goto(APP + "/")
    browser_api.expect(page.get_by_role("button", name="Review profile ↗")).to_be_visible(timeout=1200)
    page.get_by_role("button", name="Review profile ↗").click()
    form = page.locator("#eligibility-form")
    expect = browser_api.expect
    expect(form.get_by_label("Age in years")).to_have_value("")
    expect(form.get_by_label("Country code")).to_have_value("")
    form.get_by_label("Country code").fill("us")
    form.get_by_label("State or region").fill("PA")
    form.get_by_label("Age in years").fill("32")
    confirm = form.get_by_role("checkbox")
    expect(confirm).not_to_be_checked()
    confirm.check()
    form.get_by_label("Age in years").fill("31")
    expect(confirm).not_to_be_checked()
    confirm.check()
    form.get_by_role("button", name="Save eligibility").click()
    expect(page.locator("#notice")).to_contain_text("Saved")
    assert api.profile_edits == [{"version": 2, "profile": {"country": "US", "region": "PA", "age": 31, "verified": True}}]
    page.locator("#logout").click()
    expect(form.get_by_label("Age in years")).to_have_value("")
    assert not api.sponsor_navigations


def test_interests_use_local_priority_only_and_keep_unedited_custom_weights(standalone_browser):
    page, api, browser_api = standalone_browser
    api.profile.update(categories={"computers": 1, "custom": 0.1666}, keywords=["ultrawide"])
    open_workspace(page, browser_api, width=390)
    page.get_by_role("button", name="Your preferences").click()
    form = page.locator("#interests-form")
    browser_api.expect(form).to_be_visible(timeout=1200)
    browser_api.expect(form.get_by_label("Computers", exact=True)).to_have_value("100")
    travel = form.get_by_label("Travel", exact=True)
    browser_api.expect(travel).to_have_value("25")
    travel.fill("80")
    form.get_by_label("Preferred keywords").fill("ski pass\ncruise\n")
    form.get_by_label("Excluded keywords").fill("console")
    form.get_by_role("button", name="Save interests").click()
    browser_api.expect(page.locator("#notice")).to_contain_text("Saved")
    assert api.profile_edits == [{"version": 2, "profile": {
        "categories": {"computers": 1, "custom": 0.1666, "travel": 0.8},
        "keywords": ["ski pass", "cruise"], "negative_keywords": ["console"]}}]
    page.locator("#logout").click()
    browser_api.expect(form.get_by_label("Preferred keywords")).to_have_value("")
    assert not api.sponsor_navigations


def test_check_rules_requires_explicit_reads_and_a_separate_save(standalone_browser):
    page, api, browser_api = standalone_browser
    api.record.update(state="discovered")
    api.record["candidate"].update(entry_limit=None, rules_url=None)
    page.goto(APP + "/")
    page.get_by_role("button", name="Review ↗", exact=True).click()
    browser_api.expect(page.get_by_text("Compare official rules", exact=True)).to_be_visible()
    page.get_by_text("Compare official rules", exact=True).click()
    assert not api.preview_requests
    page.get_by_role("button", name="Find rules link").click()
    url = page.get_by_label("Official rules URL")
    browser_api.expect(url).to_have_value("https://example.org/winter-terms")
    assert api.preview_requests == [{"url": SPONSOR, "listing": True, "read_public": True, "version": 3}]
    page.get_by_label("Copied rules text").fill("Limit one entry per person per day (ET).")
    page.get_by_role("button", name="Preview pasted rules").click()
    browser_api.expect(page.locator(".rules-preview")).to_contain_text("prohibited")
    assert not api.fact_edits and not api.preview_requests[-1].get("read_public")
    url.fill("https://example.org/other")
    browser_api.expect(page.get_by_role("button", name="Save unverified facts")).to_have_count(0)
    page.get_by_role("button", name="Preview pasted rules").click()
    page.get_by_role("button", name="Save unverified facts").click()
    browser_api.expect(page.locator("#detail")).to_contain_text("Example Studio")
    [saved] = api.fact_edits
    assert saved["version"] == 3 and saved["candidate"]["rules_url"] == "https://example.org/other"
    assert not saved["candidate"]["rules_verified"] and not saved["candidate"]["prefill_allowed"]
    assert api.sponsor_navigations == []


def test_manual_rules_check_uses_named_fields_and_never_enables_prefill(standalone_browser):
    page, api, browser_api = standalone_browser
    api.record.update(state="discovered")
    api.record["candidate"].update(entry_limit=None, rules_text="Example rules. One entry per person.",
                                   minimum_age=21, countries=["US"], sponsor_verified=False,
                                   rules_verified=False, prefill_allowed=False)
    page.goto(APP + "/")
    page.get_by_role("button", name="Review ↗", exact=True).click()
    editor = page.locator(".fact-check")
    browser_api.expect(editor).to_be_visible(timeout=1500)
    editor.locator("summary").first.click()
    form = editor.locator("form")
    browser_api.expect(form.get_by_role("checkbox").first).not_to_be_checked()
    form.get_by_label("Entry limit", exact=True).fill("1")
    form.get_by_role("combobox", name="Entry period", exact=True).select_option("single")
    form.get_by_label("Personal value", exact=True).fill("300")
    form.get_by_role("checkbox").first.check()
    form.get_by_role("checkbox").last.check()
    form.get_by_role("button", name="Save checked facts").click()
    browser_api.expect(page.locator("#notice")).to_contain_text("Saved")
    [request] = api.fact_edits
    assert request["version"] == 3
    facts = request["candidate"]
    assert facts["rules_verified"] and facts["sponsor_verified"]
    assert facts["entry_limit"] == 1 and facts["useful_value"] == 300
    assert "prefill_allowed" not in facts and "url" not in facts and "rules_text" not in facts
    assert not api.sponsor_navigations


def test_large_research_backlog_keeps_the_queue_visible_and_blockers_reachable(standalone_browser):
    page, api, browser_api = standalone_browser
    api.record.update(state="discovered")
    api.record["assessment"]["blocked"] = True
    api.record["ranking"]["evidence"] = "listing"
    api.extra_candidates = [api.synthetic_record(str(n), "discovered", f"Unreviewed draw {n}", True)
                            for n in range(58)]
    api.total = 59
    page.set_viewport_size({"width": 960, "height": 620})
    page.goto(APP + "/")
    browser_api.expect(page.locator("#decision-count")).to_have_text("59")
    toggle = page.locator("#decision-more")
    assert "59" in toggle.inner_text()
    assert page.locator("#candidates tbody tr").first.bounding_box()["y"] < 575
    toggle.press("Enter")
    browser_api.expect(decision_rows(page).first.locator("button")).to_be_focused()
    browser_api.expect(decision_rows(page).last).to_be_visible()
    toggle.click()
    browser_api.expect(decision_rows(page).first).to_be_hidden()


def test_review_filters_separate_checked_rules_from_leads_and_keep_history(standalone_browser):
    page, api, browser_api = standalone_browser
    api.record["state"] = "discovered"
    api.record["candidate"].update(entry_limit=None, rules_url=None)
    api.record["ranking"].update(evidence="listing", category="computers")
    for index in range(7):
        r = api.synthetic_record(str(index), "discovered", f"Contest {index}")
        r["candidate"].update(deadline=ago(days=-(index + 1)), entry_frequency="calendar-day",
                              entry_limit=1, entry_timezone="America/New_York")
        if index == 2:
            r["ranking"].update(evidence="rules-checked")
        if index == 3:
            r["ranking"].update(held_reason="Your region is excluded", score=0)
        if index == 4:
            r["state"] = "expired"
        api.extra_candidates.append(r)
    page.clock.set_fixed_time(NOW)
    page.goto(APP + "/")
    rows = page.locator("#candidates tbody tr")
    expect = browser_api.expect
    expect(rows).to_have_count(8)
    expect(rows.first).to_contain_text("Limit unknown")
    expect(rows.first).to_contain_text("Listing only")
    page.get_by_role("button", name=re.compile("^Top 5")).press("Enter")
    expect(rows).to_have_count(5)
    expect(page.locator("#candidates")).not_to_contain_text("Contest 3")
    expect(page.locator("#candidates")).not_to_contain_text("Contest 4")
    page.get_by_role("button", name=re.compile("^Daily")).click()
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("Contest 2")
    page.get_by_role("button", name=re.compile("^Closing")).click()
    expect(rows).to_have_count(5)
    expect(rows.last).to_contain_text("Contest 6")
    page.locator("#search").fill("does not exist")
    expect(page.locator("#empty")).to_be_visible()
    page.locator("#filter-reset").click()
    expect(rows).to_have_count(8)
    assert api.sponsor_navigations == []


def test_daily_draws_show_the_next_review_without_authorizing_another_entry(standalone_browser):
    page, api, browser_api = standalone_browser
    api.record.update(state="confirmed", next_review_at=ago(hours=-6))
    api.record["candidate"].update(entry_frequency="rolling-24h", deadline=ago(days=-1))
    api.record["ranking"].update(evidence="rules-checked")
    open_workspace(page, browser_api)
    page.get_by_role("button", name=re.compile("^Daily")).click()
    browser_api.expect(page.locator("#candidates")).to_contain_text("Check again", timeout=1300)
    page.get_by_role("button", name="Review ↗", exact=True).click()
    browser_api.expect(page.locator("#detail")).to_contain_text("Check again")
    browser_api.expect(page.get_by_role("button", name="1. Prepare entry review")).to_be_disabled()
    assert not api.sponsor_navigations


def test_mail_reference_uses_only_selected_checked_source_and_never_profile_fields(standalone_browser):
    page, api, browser_api = standalone_browser
    instructions = ("Mail-in entry: Handwrite the draw name on a 3 × 5 card.\n"
                    "Send in a #10 envelope to Example Studio, PO Box 1, Example, NY 00000.\n"
                    "Postmark by November 25. Receive by December 2.")
    api.record["candidate"].update(rules_text=instructions + "\nUnrelated exclusions.", rules_verified=True)
    api.record["ranking"].update(evidence="rules-checked")
    api.record["assessment"].update(rule_signals={"route": "mail mentioned"})
    open_workspace(page, browser_api)
    page.get_by_role("button", name=re.compile("^Mail mentioned")).click()
    page.get_by_role("button", name="Review ↗", exact=True).click()
    box = page.locator(".mail-reference")
    browser_api.expect(box).to_be_visible(timeout=1200)
    box.locator("summary").click()
    source = box.get_by_label("Saved rules")
    assert not source.is_editable()
    source.evaluate("(el, n) => el.setSelectionRange(0, n)", len(instructions))
    with page.expect_download(timeout=2500) as artifact:
        box.get_by_role("button", name="Download selected instructions").click()
    content = artifact.value.path().read_text()
    assert instructions in content and "Unrelated exclusions" not in content
    assert api.record["candidate"]["rules_url"] in content and PRIVATE_NAME not in content
    assert not api.fact_edits and not api.sponsor_navigations and not api.preview_requests
    page.keyboard.press("Escape")
    api.record["ranking"].update(evidence="rules-linked")
    api.record["candidate"].update(rules_verified=False)
    page.get_by_role("button", name="Review ↗", exact=True).click()
    browser_api.expect(page.locator("#detail-dialog[open]")).to_be_visible()
    browser_api.expect(page.locator(".mail-reference")).to_have_count(0)


def test_decision_panel_numbers_every_row_and_collapses_overflow(standalone_browser):
    page, api, browser_api = standalone_browser
    decision_fixture(api)
    open_workspace(page, browser_api)
    rows, toggle = decision_rows(page), page.locator("#decision-more")
    browser_api.expect(rows).to_have_count(11)
    browser_api.expect(rows.locator(".n")).to_have_text([str(n) for n in range(1, 12)])
    for index in range(6):
        browser_api.expect(rows.nth(index)).to_be_visible()
    for index in range(6, 11):
        browser_api.expect(rows.nth(index)).to_be_hidden()
        assert rows.nth(index).get_attribute("hidden") is not None
    browser_api.expect(page.locator("#decision-count")).to_have_text("11")
    heading = page.locator("#decisions .panel-heading")
    assert words(heading.inner_text()).startswith(
        "Needs your decision 1 to reconcile · 4 to reserve · 4 blocked · 2 receipts to verify "
        "Only items where your action unblocks the loop. Derived from recorded state, never inferred.")
    browser_api.expect(toggle).to_have_text("Show 5 more: 3 blocked, 2 receipts to verify")
    assert toggle.get_attribute("type") == "button"
    assert toggle.get_attribute("aria-controls") == "decision-list"
    assert toggle.get_attribute("aria-expanded") == "false"
    assert toggle.bounding_box()["height"] >= 44
    # The toggle sits below the list.
    assert toggle.bounding_box()["y"] > rows.nth(5).bounding_box()["y"]

    toggle.click()
    browser_api.expect(toggle).to_have_text("Show fewer")
    assert toggle.get_attribute("aria-expanded") == "true"
    for index in range(11):
        browser_api.expect(rows.nth(index)).to_be_visible()
    # Focus lands on the first newly revealed row's action.
    browser_api.expect(rows.nth(6).get_by_role("button", name="Review blockers ↗")).to_be_focused()
    browser_api.expect(page.locator("#decision-count")).to_have_text("11")

    toggle.click()
    browser_api.expect(toggle).to_have_text("Show 5 more: 3 blocked, 2 receipts to verify")
    assert toggle.get_attribute("aria-expanded") == "false"
    browser_api.expect(toggle).to_be_focused()
    for index in range(6, 11):
        browser_api.expect(rows.nth(index)).to_be_hidden()


def test_decision_receipts_are_reachable_after_expanding(standalone_browser):
    page, api, browser_api = standalone_browser
    decision_fixture(api)
    open_workspace(page, browser_api)
    page.locator("#decision-more").click()
    rows = decision_rows(page)
    browser_api.expect(rows.nth(9)).to_contain_text("Receipt 0")
    browser_api.expect(rows.nth(9).get_by_role("button", name="Verify independently ↗")).to_be_visible()
    browser_api.expect(rows.nth(10)).to_contain_text("Receipt 1")
    browser_api.expect(rows.nth(10)).to_contain_text("No linked entry")


def test_decision_expansion_survives_a_refresh(standalone_browser):
    page, api, browser_api = standalone_browser
    decision_fixture(api)
    open_workspace(page, browser_api)
    toggle = page.locator("#decision-more")
    toggle.click()
    browser_api.expect(toggle).to_have_text("Show fewer")
    api.total = 2
    refresh_clicked(page)
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("2")
    browser_api.expect(toggle).to_have_text("Show fewer")
    assert toggle.get_attribute("aria-expanded") == "true"
    browser_api.expect(decision_rows(page).nth(10)).to_be_visible()


def test_decision_toggle_names_one_hidden_receipt_and_focuses_an_unlinked_row(standalone_browser):
    page, api, browser_api = standalone_browser
    decision_fixture(api, awaiting=0, prepared=6, blocked=0, receipts=1, linked_receipts=0)
    open_workspace(page, browser_api)
    toggle, rows = page.locator("#decision-more"), decision_rows(page)
    browser_api.expect(rows).to_have_count(7)
    browser_api.expect(toggle).to_have_text("Show 1 more: 1 receipt to verify")
    assert words(page.locator("#decisions .panel-heading").inner_text()).startswith(
        "Needs your decision 6 to reserve · 1 receipt to verify ")
    toggle.click()
    seventh = rows.nth(6)
    browser_api.expect(seventh).to_be_visible()
    browser_api.expect(seventh).to_be_focused()
    assert seventh.get_attribute("tabindex") == "-1"


def test_decision_toggle_groups_follow_the_panel_order(standalone_browser):
    page, api, browser_api = standalone_browser
    decision_fixture(api, awaiting=3, prepared=5, blocked=0, receipts=0)
    open_workspace(page, browser_api)
    browser_api.expect(page.locator("#decision-more")).to_have_text("Show 2 more: 2 to reserve")
    assert words(page.locator("#decisions .panel-heading").inner_text()).startswith(
        "Needs your decision 3 to reconcile · 5 to reserve ")


def test_decision_panel_has_no_toggle_at_six_rows_or_fewer(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    browser_api.expect(decision_rows(page)).to_have_count(1)
    browser_api.expect(page.locator("#decision-more")).to_be_hidden()
    browser_api.expect(page.locator("#decision-count")).to_have_text("1")
    assert words(page.locator("#decisions .panel-heading").inner_text()).startswith(
        "Needs your decision 1 to reserve Only items")
    decision_fixture(api, awaiting=0, prepared=6, blocked=0, receipts=0)
    refresh_clicked(page)
    browser_api.expect(decision_rows(page)).to_have_count(6)
    browser_api.expect(page.locator("#decision-more")).to_be_hidden()
    for index in range(6):
        browser_api.expect(decision_rows(page).nth(index)).to_be_visible()


def test_unreachable_server_is_worded_for_people_not_as_a_browser_error(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    api.overview_unreachable = True
    refresh_clicked(page)
    item = strip_items(page).first
    browser_api.expect(item.locator("p")).to_have_text(
        "The workspace server could not be reached. The workspace below shows data read at 2:38 PM and may be out of date.")
    browser_api.expect(page.locator("#notice")).to_be_hidden()
    # The first load says the same thing on the sign-in screen.
    page.reload()
    browser_api.expect(page.locator("#login-error")).to_have_text(
        "The workspace could not be loaded: The workspace server could not be reached. Sign in again to retry.")


def test_sign_in_screen_takes_focus_when_a_session_ends_or_is_closed(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    api.unauthorized = True
    refresh_clicked(page)
    browser_api.expect(page.locator("#login-error")).to_have_text(SESSION_ENDED)
    browser_api.expect(page.locator("#access-token")).to_be_focused()
    api.unauthorized = False
    page.locator("#access-token").fill("synthetic-token")
    page.get_by_role("button", name="Open workspace").click()
    browser_api.expect(page.locator("#workspace")).to_be_visible()
    page.locator("#logout").click()
    browser_api.expect(page.locator("#login")).to_be_visible()
    browser_api.expect(page.locator("#access-token")).to_be_focused()


@pytest.mark.parametrize("width", [320, 390])
def test_revealed_decision_rows_stay_readable_on_a_phone(standalone_browser, width):
    page, api, browser_api = standalone_browser
    decision_fixture(api)
    open_workspace(page, browser_api, width=width)
    page.locator("#decision-more").click()
    rows = decision_rows(page)
    browser_api.expect(rows.nth(10)).to_be_visible()
    panel = page.locator("#decisions").bounding_box()
    for index in range(11):
        body = rows.nth(index).locator(".body").bounding_box()
        # The action moves below the text instead of squeezing the title into a narrow column.
        assert body["width"] >= panel["width"] - 90, (index, body["width"], panel["width"])
        action = rows.nth(index).locator(".row-action")
        box = action.bounding_box()
        assert box["x"] + box["width"] <= panel["x"] + panel["width"], index
    for index in range(10):
        assert rows.nth(index).locator("button.row-action").bounding_box()["height"] >= 44, index
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")


# --- regressions: sign-in race, worker expiry, retry feedback, decision focus ------

def wait_for_condition(page, predicate, *, timeout_ms=5000):
    deadline = timeout_ms
    step = 25
    elapsed = 0
    while not predicate():
        if elapsed >= deadline:
            raise AssertionError("Condition did not become true before timeout")
        page.wait_for_timeout(step)
        elapsed += step


def test_slow_initial_401_does_not_invalidate_a_valid_sign_in(standalone_browser):
    page, api, browser_api = standalone_browser
    # Hold both the unauthenticated initial overview and the post-login overview so
    # we can force the older 401 to settle first, then release the valid 200.
    api.hold_overviews = 2
    page.clock.install(time=NOW)
    page.goto(APP + "/")
    wait_for_condition(page, lambda: len(api.held_overviews) == 1)
    page.locator("#access-token").fill("synthetic-token")
    page.get_by_role("button", name="Open workspace").click()
    wait_for_condition(page, lambda: len(api.held_overviews) == 2)
    initial_overview, login_overview = api.held_overviews
    api.held_overviews = []
    # Older unauthenticated initial read settles FIRST with 401.
    initial_overview.fulfill(status=401, json={"detail": "Not authenticated"})
    settled(page)
    # Valid login overview then settles with 200 and must open the workspace cleanly.
    login_overview.fulfill(json=api.overview())
    browser_api.expect(page.locator("#workspace")).to_be_visible()
    browser_api.expect(page.locator("#login")).to_be_hidden()
    browser_api.expect(page.locator("#login-error")).to_have_text("")
    browser_api.expect(page.locator("#candidates tbody tr")).to_contain_text("Synthetic laptop drawing")
    browser_api.expect(page.locator("#connection")).to_have_text("Read 2:38 PM · just now")


def test_slow_initial_401_settling_after_login_opens_cannot_sign_out_workspace(standalone_browser):
    page, api, browser_api = standalone_browser
    api.hold_overviews = 1
    page.clock.install(time=NOW)
    page.goto(APP + "/")
    wait_for_condition(page, lambda: len(api.held_overviews) == 1)
    initial_overview = api.held_overviews.pop(0)
    page.locator("#access-token").fill("synthetic-token")
    page.get_by_role("button", name="Open workspace").click()
    browser_api.expect(page.locator("#workspace")).to_be_visible()
    # Late 401 from the pre-login initial read must not kick out the active session.
    initial_overview.fulfill(status=401, json={"detail": "Not authenticated"})
    settled(page)
    browser_api.expect(page.locator("#workspace")).to_be_visible()
    browser_api.expect(page.locator("#login")).to_be_hidden()
    browser_api.expect(page.locator("#login-error")).to_have_text("")


def test_old_session_401_after_relogin_does_not_sign_out_new_session(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    api.hold_overviews = 1
    refresh_clicked(page)
    wait_for_condition(page, lambda: len(api.held_overviews) == 1)
    old_session_overview = api.held_overviews.pop(0)
    page.locator("#logout").click()
    browser_api.expect(page.locator("#login")).to_be_visible()
    page.locator("#access-token").fill("synthetic-token")
    page.get_by_role("button", name="Open workspace").click()
    browser_api.expect(page.locator("#workspace")).to_be_visible()
    old_session_overview.fulfill(status=401, json={"detail": "Not authenticated"})
    settled(page)
    browser_api.expect(page.locator("#workspace")).to_be_visible()
    browser_api.expect(page.locator("#login")).to_be_hidden()
    browser_api.expect(page.locator("#login-error")).to_have_text("")


def test_superseded_refresh_500_does_not_inject_error_into_unrelated_open_dialog(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    api.hold_overviews = 1
    refresh_clicked(page)
    wait_for_condition(page, lambda: len(api.held_overviews) == 1)
    superseded_overview = api.held_overviews.pop(0)
    api.total = 2
    refresh_clicked(page)
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("2")
    page.locator("#intake-open").click()
    browser_api.expect(page.locator("#intake-dialog")).to_be_visible()
    superseded_overview.fulfill(status=500, json={"detail": "Stale server error"})
    settled(page)
    browser_api.expect(page.locator("#intake-dialog .dialog-error")).to_have_count(0)
    browser_api.expect(page.locator("#status-strip")).to_be_hidden()
    browser_api.expect(page.locator("#notice")).to_be_hidden()


def test_worker_health_expires_after_five_minute_window_and_recovers_on_refresh(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    worker = page.locator("#worker-status")
    browser_api.expect(worker).to_have_text("Worker running")
    browser_api.expect(worker).to_have_class(re.compile(r"\bworker-ok\b"))
    # At +3 min (heartbeat 14:37:00Z is 4m10s old, < 5 min window), still fresh.
    page.clock.fast_forward("03:00")
    browser_api.expect(worker).to_have_text("Worker running")
    # At +10 min total (heartbeat 11m10s old, > 5 min window), no longer claims "Worker running".
    page.clock.fast_forward("07:00")
    browser_api.expect(worker).to_have_text("Worker status unverified · last checked 2:38 PM")
    browser_api.expect(worker).not_to_contain_text("Worker running")
    browser_api.expect(worker).not_to_have_class(re.compile(r"\bworker-ok\b"))
    browser_api.expect(worker.locator(".warning-text")).to_be_visible()
    browser_api.expect(page.locator("#status-strip")).to_be_hidden()
    assert api.overview_requests == 1
    # A fresh read with a current heartbeat restores live running status.
    api.health = {
        "database": "ok",
        "worker": {"updated_at": (NOW + timedelta(minutes=9, seconds=30)).isoformat().replace("+00:00", "Z"), "detail": {}},
        "worker_healthy": True,
    }
    refresh_clicked(page)
    browser_api.expect(worker).to_have_text("Worker running")
    browser_api.expect(worker).to_have_class(re.compile(r"\bworker-ok\b"))


@pytest.mark.parametrize("width", [320, 390])
@pytest.mark.parametrize("scheme", ["dark", "light"])
def test_expired_worker_status_stays_visible_without_overflow_across_themes_and_phone_widths(
    standalone_browser, width, scheme
):
    page, api, browser_api = standalone_browser
    page.emulate_media(color_scheme=scheme)
    open_workspace(page, browser_api, width=width)
    page.clock.fast_forward("10:00")
    worker = page.locator("#worker-status")
    browser_api.expect(worker).to_be_visible()
    browser_api.expect(worker).to_have_text("Worker status unverified · last checked 2:38 PM")
    box = worker.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= width
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth")


def test_identical_same_minute_retry_failure_mutates_status_region_and_keeps_focus(standalone_browser):
    page, api, browser_api = standalone_browser
    open_workspace(page, browser_api)
    page.clock.fast_forward("41:00")
    api.overview_status = 500
    refresh_clicked(page)
    strip = page.locator("#status-strip")
    item = strip_items(page).first
    browser_api.expect(item.locator("strong")).to_have_text("Refresh failed at 3:19 PM")
    browser_api.expect(page.locator("#notice")).to_be_hidden()

    page.evaluate(
        """() => {
            window.__stripMutations = 0;
            const target = document.querySelector('#status-strip');
            window.__stripObserver = new MutationObserver((records) => {
                window.__stripMutations += records.length;
            });
            window.__stripObserver.observe(target, { childList: true, subtree: true, characterData: true });
        }"""
    )

    retry = page.get_by_role("button", name="Retry refresh", exact=True)
    retry.focus()
    # Second identical HTTP 500 within the same minute.
    page.keyboard.press("Enter")
    browser_api.expect(item.locator("strong")).to_have_text("Refresh failed at 3:19 PM (attempt 2)")
    browser_api.expect(page.get_by_role("button", name="Retry refresh", exact=True)).to_be_focused()
    browser_api.expect(page.locator("#notice")).to_be_hidden()
    first_retry_mutations = page.evaluate("window.__stripMutations")
    assert first_retry_mutations > 0

    # Third identical HTTP 500 within the same minute also produces a new status mutation.
    page.keyboard.press("Enter")
    browser_api.expect(item.locator("strong")).to_have_text("Refresh failed at 3:19 PM (attempt 3)")
    browser_api.expect(page.get_by_role("button", name="Retry refresh", exact=True)).to_be_focused()
    assert page.evaluate("window.__stripMutations") > first_retry_mutations

    # Recovery clears attempt count; a subsequent fresh failure starts cleanly without "(attempt ...)".
    api.overview_status = None
    page.keyboard.press("Enter")
    browser_api.expect(strip).to_be_hidden()
    browser_api.expect(page.get_by_role("button", name="↻ Refresh", exact=True)).to_be_focused()
    api.overview_status = 500
    refresh_clicked(page)
    browser_api.expect(strip_items(page).first.locator("strong")).to_have_text("Refresh failed at 3:19 PM")


def test_held_refresh_preserves_focus_on_matching_revealed_decision_and_follows_reorder(standalone_browser):
    page, api, browser_api = standalone_browser
    decision_fixture(api)
    open_workspace(page, browser_api)
    # Start a refresh and hold it, then expand decisions so focus lands on the 7th decision (Blocked 1).
    api.hold_overviews = 1
    refresh_clicked(page)
    wait_for_condition(page, lambda: len(api.held_overviews) == 1)
    held = api.held_overviews.pop(0)
    page.locator("#decision-more").click()
    rows = decision_rows(page)
    browser_api.expect(rows.nth(6)).to_contain_text("Blocked 1")
    browser_api.expect(rows.nth(6).get_by_role("button", name="Review blockers ↗")).to_be_focused()

    # Held refresh settles with decision #7 still present; focus must remain on Blocked 1's action.
    api.total = 2
    held.fulfill(json=api.overview())
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("2")
    assert page.evaluate("document.activeElement !== document.body")
    browser_api.expect(rows.nth(6)).to_contain_text("Blocked 1")
    browser_api.expect(rows.nth(6).get_by_role("button", name="Review blockers ↗")).to_be_focused()

    # If an earlier decision is removed so Blocked 1 shifts to index 5, focus follows Blocked 1.
    api.hold_overviews = 1
    refresh_clicked(page)
    wait_for_condition(page, lambda: len(api.held_overviews) == 1)
    held2 = api.held_overviews.pop(0)
    rows.nth(6).get_by_role("button", name="Review blockers ↗").focus()
    api.extra_candidates = [c for c in api.extra_candidates if c["id"] != "await-0"]
    api.total = 3
    held2.fulfill(json=api.overview())
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("3")
    browser_api.expect(rows.nth(5)).to_contain_text("Blocked 1")
    browser_api.expect(rows.nth(5).get_by_role("button", name="Review blockers ↗")).to_be_focused()


def test_refresh_falls_back_to_nearby_decision_or_control_when_focused_decision_disappears(standalone_browser):
    page, api, browser_api = standalone_browser
    decision_fixture(api)
    open_workspace(page, browser_api)
    page.locator("#decision-more").click()
    rows = decision_rows(page)

    # Case 1: Focused 7th decision (Blocked 1) disappears; focus moves to nearby Blocked 2 (now index 6).
    api.hold_overviews = 1
    refresh_clicked(page)
    wait_for_condition(page, lambda: len(api.held_overviews) == 1)
    held1 = api.held_overviews.pop(0)
    rows.nth(6).get_by_role("button", name="Review blockers ↗").focus()
    api.extra_candidates = [c for c in api.extra_candidates if c["id"] != "block-1"]
    api.total = 2
    held1.fulfill(json=api.overview())
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("2")
    assert page.evaluate("document.activeElement !== document.body")
    browser_api.expect(rows.nth(6)).to_contain_text("Blocked 2")
    browser_api.expect(rows.nth(6).get_by_role("button", name="Review blockers ↗")).to_be_focused()

    # Case 2: Focused LAST decision (unlinked Receipt 1) disappears; focus moves to preceding Receipt 0.
    api.hold_overviews = 1
    refresh_clicked(page)
    wait_for_condition(page, lambda: len(api.held_overviews) == 1)
    held2 = api.held_overviews.pop(0)
    last_row = rows.nth(9)
    browser_api.expect(last_row).to_contain_text("Receipt 1")
    last_row.evaluate("el => { el.tabIndex = -1; el.focus(); }")
    api.receipts = [r for r in api.receipts if r["id"] != "r-1"]
    api.total = 3
    held2.fulfill(json=api.overview())
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("3")
    assert page.evaluate("document.activeElement !== document.body")
    browser_api.expect(rows.nth(8)).to_contain_text("Receipt 0")
    browser_api.expect(rows.nth(8).get_by_role("button", name="Verify independently ↗")).to_be_focused()

    # Case 3: ALL decisions disappear; panel hides and focus lands on #intake-open, not document.body.
    api.hold_overviews = 1
    refresh_clicked(page)
    wait_for_condition(page, lambda: len(api.held_overviews) == 1)
    held3 = api.held_overviews.pop(0)
    rows.nth(8).get_by_role("button", name="Verify independently ↗").focus()
    api.record["state"] = "confirmed"
    api.extra_candidates = []
    api.receipts = []
    api.total = 4
    held3.fulfill(json=api.overview())
    browser_api.expect(page.locator("#metrics .metric-value").first).to_have_text("4")
    browser_api.expect(page.locator("#decisions")).to_be_hidden()
    assert page.evaluate("document.activeElement !== document.body")
    browser_api.expect(page.locator("#intake-open")).to_be_focused()
