"""Opt-in, real-browser qualification of the maintained local CLI helper.

No sponsor, service, default browser profile, or database is contacted. The only
launch adapter supplies an explicitly pinned existing executable, a private
profile, a dead proxy, and routes for fixed synthetic pages. Production URL
validation, open_review(), its scripts, and its headed setting remain intact.
The synthetic CLI API case is not durable Store or Cockpit integration proof.
"""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any
import sys

import httpx
import pytest

from giveaway_hunter import cli, handoff


FORM_URL = "https://example.com/est192-handoff"
SECOND_URL = "https://example.com/est192-replacement"
OTHER_URL = "https://example.org/est192-handoff"
FIELDS = {"name": "Synthetic Person", "email": "synthetic@example.test"}
FORM_BODY = """
<form id="entry">
  <label>Name <input id="name" name="name" autocomplete="name"></label>
  <label>Email <input id="email" type="email" autocomplete="email"></label>
  <label>Account <input id="account" name="account" autocomplete="username"></label>
  <label>Marketing <input id="consent" type="checkbox" name="marketing_consent"></label>
  <button id="submit" type="submit">Submit synthetic entry</button>
</form>
"""


def form_html(challenge=""):
    return (
        """<!doctype html><html><head><meta charset="utf-8">
<link rel="icon" href="data:,"><title>Synthetic handoff qualification</title>
</head><body>"""
        + FORM_BODY
        + challenge
        + """
<script>
window.fixtureEvents = {inputs: [], changes: [], clicks: 0, submits: 0};
document.addEventListener('input', event => window.fixtureEvents.inputs.push(event.target.id));
document.addEventListener('change', event => window.fixtureEvents.changes.push(event.target.id));
document.addEventListener('click', () => window.fixtureEvents.clicks++);
document.addEventListener('submit', event => {
    window.fixtureEvents.submits++;
    event.preventDefault();
});
</script></body></html>"""
    )


class BrowserFixture:
    def __init__(self, profile):
        self.profile = profile
        # Optional browser context from the maintenance-only Playwright extra.
        self.context: Any = None
        self.context_closed = False
        self.launches = 0
        self.allowed = {FORM_URL}
        self.served = []
        self.denied = []
        self.page_errors = []
        self.html = form_html()
        self.before_launch = lambda: None

    @property
    def page(self):
        assert self.context is not None
        assert len(self.context.pages) == 1
        return self.context.pages[0]

    def route(self, route):
        request = route.request
        if (
            request.url in self.allowed
            and request.method == "GET"
            and request.resource_type == "document"
            and request.post_data_buffer is None
            and len(self.served) < 4
        ):
            self.served.append(request.url)
            route.fulfill(status=200, content_type="text/html", body=self.html)
        else:
            self.denied.append(True)
            route.abort("blockedbyclient")

    def snapshot(self):
        assert not self.context_closed
        assert not self.page.is_closed()
        return self.page.evaluate("""() => ({
            name: document.getElementById('name').value,
            email: document.getElementById('email').value,
            account: document.getElementById('account').value,
            consent: document.getElementById('consent').checked,
            challengeValues: [...document.querySelectorAll('#challenge')].map(input => input.value),
            events: structuredClone(window.fixtureEvents)
        })""")

    def assert_manual_session(self, *, filled=False):
        """Called while the helper is waiting for the human's final Enter."""
        snapshot = self.snapshot()
        assert snapshot["name"] == (FIELDS["name"] if filled else "")
        assert snapshot["email"] == (FIELDS["email"] if filled else "")
        assert snapshot["account"] == ""
        assert snapshot["consent"] is False
        assert all(value == "" for value in snapshot["challengeValues"])
        assert snapshot["events"] == {
            "inputs": ["name", "email"] if filled else [],
            "changes": ["name", "email"] if filled else [],
            "clicks": 0,
            "submits": 0,
        }


@pytest.fixture
def browser_fixture(monkeypatch, tmp_path):
    if os.getenv("GH_HANDOFF_BROWSER_QUALIFICATION") != "1":
        pytest.skip("Explicit real-browser qualification admission is required")
    # Once explicitly admitted, an absent dependency must fail qualification.
    from playwright import sync_api as browser_api

    executable = Path(os.environ["GH_HANDOFF_TEST_BROWSER"])
    expected = os.environ["GH_HANDOFF_TEST_BROWSER_SHA256"]
    assert executable.is_absolute() and executable.is_file()
    assert re.fullmatch(r"[0-9a-f]{64}", expected)
    digest = sha256()
    with executable.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    assert digest.hexdigest() == expected
    profile = tmp_path / "owned-browser-profile"
    profile.mkdir(mode=0o700)
    assert profile.stat().st_mode & 0o777 == 0o700
    child_environment = {
        key: os.environ[key]
        for key in (
            "HOME",
            "USER",
            "LOGNAME",
            "PATH",
            "LANG",
            "DISPLAY",
            "WAYLAND_DISPLAY",
            "XDG_RUNTIME_DIR",
            "DBUS_SESSION_BUS_ADDRESS",
        )
        if key in os.environ
    }
    for key, name in {
        "XDG_CONFIG_HOME": "config",
        "XDG_CACHE_HOME": "cache",
        "XDG_DATA_HOME": "data",
        "XDG_STATE_HOME": "state",
    }.items():
        directory = tmp_path / name
        directory.mkdir(mode=0o700)
        child_environment[key] = str(directory)
    # Chromium's singleton socket lives under TMPDIR. Keep only that root short;
    # the profile and XDG stores remain independently private pytest directories.
    short_tmp = TemporaryDirectory(prefix="gh-handoff-", dir="/tmp")
    short_tmp_path = Path(short_tmp.name)
    assert short_tmp_path.stat().st_uid == os.getuid()
    assert short_tmp_path.stat().st_mode & 0o777 == 0o700
    child_environment["TMPDIR"] = str(short_tmp_path)
    fixture = BrowserFixture(profile)
    real_playwright = browser_api.sync_playwright

    @contextmanager
    def routed_playwright():
        with real_playwright() as runtime:

            def launch(user_data_dir, **kwargs):
                assert user_data_dir == str(profile)
                # The maintained contract launches headed with a scrubbed desktop
                # environment: no CLI API credential or service secret may reach
                # the browser child.
                assert set(kwargs) == {"headless", "env"}
                assert kwargs["headless"] is False
                inherited = kwargs["env"]
                assert all(
                    key in handoff._BROWSER_ENVIRONMENT_KEYS or key.startswith("LC_") for key in inherited
                )
                assert not {
                    "GH_API_TOKEN",
                    "GH_URL",
                    "GH_DB_PASSWORD",
                    "GH_PROFILE_KEY",
                    "GH_IMAP_PASSWORD",
                    "GH_HANDOFF_TEST_BROWSER",
                } & set(inherited)
                assert fixture.launches == 0
                fixture.before_launch()
                context = runtime.chromium.launch_persistent_context(
                    user_data_dir,
                    headless=False,
                    executable_path=str(executable),
                    proxy={"server": "http://127.0.0.1:9"},
                    service_workers="block",
                    timeout=15000,
                    env=inherited | child_environment,
                    args=[
                        "--disable-background-networking",
                        "--disable-component-update",
                        "--disable-sync",
                        "--no-first-run",
                        "--disable-extensions",
                        "--proxy-bypass-list=<-loopback>",
                        "--host-resolver-rules=MAP * ~NOTFOUND",
                    ],
                )
                fixture.context = context
                fixture.launches += 1
                context.set_default_timeout(3000)
                context.set_default_navigation_timeout(5000)
                context.on("close", lambda *_: setattr(fixture, "context_closed", True))
                context.on(
                    "page", lambda page: page.on("pageerror", lambda _: fixture.page_errors.append(True))
                )
                for page in context.pages:
                    page.on("pageerror", lambda _: fixture.page_errors.append(True))
                context.route("**/*", fixture.route)
                return context

            try:
                yield SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))
            finally:
                if fixture.context is not None and not fixture.context_closed:
                    fixture.context.close()

    monkeypatch.setattr(browser_api, "sync_playwright", routed_playwright)
    try:
        yield fixture
    finally:
        if fixture.context is not None and not fixture.context_closed:
            fixture.context.close()
        # The routed Playwright scope and any context have closed before this
        # directory is removed. Root's outer unit independently bounds children.
        try:
            assert fixture.context is None or fixture.context_closed
            assert not fixture.denied
            assert not fixture.page_errors
        finally:
            short_tmp.cleanup()


def review():
    return {
        "url": FORM_URL,
        "prefill_allowed": True,
        "fields": FIELDS
        | {
            "marketing_consent": "yes",
            "password": "synthetic-unsupported-value",
            "submit": "yes",
        },
    }


def run_review(
    fixture, *, on_fill=None, filled=False, fill_answer="FILL", allow_fill=True, prefill_allowed=True
):
    prompts, reservations, completions = [], [], []

    def prompt(message):
        prompts.append(message)
        if "Type OPEN" in message:
            return "OPEN"
        if "Type FILL" in message:
            assert allow_fill
            if on_fill:
                on_fill()
            return fill_answer
        assert message.startswith("Press Enter when finished")
        fixture.assert_manual_session(filled=filled)
        completions.append(True)
        return ""

    def reserved_before_launch():
        assert reservations == [True]

    fixture.before_launch = reserved_before_launch
    handoff.open_review(
        review() | {"prefill_allowed": prefill_allowed},
        str(fixture.profile),
        prompt=prompt,
        reserve=lambda: reservations.append(True),
    )
    assert reservations == [True]
    assert completions == [True]
    assert fixture.context_closed
    assert any("Type FILL" in message for message in prompts) is allow_fill


def test_cli_reserves_before_real_prefill_and_closing_does_not_claim_submission(
    browser_fixture, monkeypatch, capsys
):
    fixture = browser_fixture
    record = {"id": "synthetic-handoff", "state": "prepared", "version": 7}
    calls, completed = [], []
    real_client, real_review = httpx.Client, handoff.open_review

    def respond(request):
        calls.append((request.method, request.url.path))
        assert request.headers["X-Actor"] == "giveaway-hunter-cli"
        assert request.headers["Authorization"] == "Bearer synthetic-test-only"
        if request.method == "GET" and request.url.path == "/api/v1/candidates/synthetic-handoff":
            return httpx.Response(200, json=record)
        if request.method == "GET" and request.url.path == "/api/v1/candidates/synthetic-handoff/review":
            return httpx.Response(200, json=review())
        assert request.method == "POST"
        assert request.url.path == "/api/v1/candidates/synthetic-handoff/transition"
        assert json.loads(request.content) == {"state": "awaiting-human", "version": 7}
        assert record["state"] == "prepared"
        record.update(state="awaiting-human", version=8)
        return httpx.Response(200, json=record)

    def client(**kwargs):
        return real_client(**kwargs, transport=httpx.MockTransport(respond), trust_env=False)

    def prompt(message):
        if "Type OPEN" in message:
            return "OPEN"
        if "Type FILL" in message:
            return "FILL"
        assert message.startswith("Press Enter when finished")
        fixture.assert_manual_session(filled=True)
        assert record["state"] == "awaiting-human"
        completed.append(True)
        return ""

    def interactive_review(data, browser_dir, reserve):
        return real_review(data, browser_dir, prompt=prompt, reserve=reserve)

    def reserved_before_launch():
        assert record["state"] == "awaiting-human"

    fixture.before_launch = reserved_before_launch
    monkeypatch.setattr(cli.httpx, "Client", client)
    monkeypatch.setattr(handoff, "open_review", interactive_review)
    monkeypatch.setenv("GH_URL", "https://api.example.com")
    monkeypatch.setenv("GH_API_TOKEN", "synthetic-test-only")
    monkeypatch.setattr(
        sys,
        "argv",
        ["giveaway-hunter", "handoff", "synthetic-handoff", "--browser-dir", str(fixture.profile)],
    )
    cli.main()
    assert completed == [True]
    assert record == {"id": "synthetic-handoff", "state": "awaiting-human", "version": 8}
    assert calls == [
        ("GET", "/api/v1/candidates/synthetic-handoff"),
        ("GET", "/api/v1/candidates/synthetic-handoff/review"),
        ("POST", "/api/v1/candidates/synthetic-handoff/transition"),
    ]
    assert fixture.context_closed and fixture.launches == 1
    with pytest.raises(SystemExit, match="Reconcile"):
        cli.main()
    assert fixture.launches == 1
    assert calls[-1] == ("GET", "/api/v1/candidates/synthetic-handoff")
    output = capsys.readouterr().out
    assert all(value not in output for value in FIELDS.values())
    assert "synthetic-unsupported-value" not in output


@pytest.mark.parametrize(
    "challenge",
    [
        '<div class="captcha">Synthetic CAPTCHA: complete manually</div>',
        '<input id="challenge" type="password" aria-label="Synthetic password challenge">',
        '<input id="challenge" autocomplete="one-time-code" aria-label="Synthetic OTP challenge">',
    ],
    ids=["captcha", "password", "otp"],
)
def test_challenge_pauses_without_fill_and_preserves_session_until_human_closes(browser_fixture, challenge):
    browser_fixture.html = form_html(challenge)
    run_review(browser_fixture, allow_fill=False)


@pytest.mark.parametrize("mutation", ["same-document-root", "same-origin-document", "cross-origin"])
def test_authority_change_during_fill_consent_never_retargets_fields(browser_fixture, mutation, capsys):
    fixture = browser_fixture

    def change_authority():
        fixture.assert_manual_session()
        if mutation == "same-document-root":
            fixture.page.evaluate(
                """markup => {
                const replacement = new DOMParser().parseFromString(markup, 'text/html').documentElement;
                document.documentElement.replaceWith(document.importNode(replacement, true));
            }""",
                form_html(),
            )
            assert fixture.page.url == FORM_URL
        else:
            target = SECOND_URL if mutation == "same-origin-document" else OTHER_URL
            fixture.allowed.add(target)
            fixture.page.goto(target, wait_until="domcontentloaded", timeout=5000)

    run_review(fixture, on_fill=change_authority)
    assert "Field preparation is paused" in capsys.readouterr().out


def test_operator_can_decline_fill_without_closing_manual_session_early(browser_fixture):
    run_review(browser_fixture, fill_answer="CANCEL")


def test_missing_prefill_permission_leaves_every_field_for_the_human(browser_fixture):
    run_review(browser_fixture, allow_fill=False, prefill_allowed=False)


def test_cancel_before_open_never_reserves_or_launches_browser(browser_fixture):
    fixture = browser_fixture
    reservations = []
    handoff.open_review(
        review(), str(fixture.profile), prompt=lambda _: "CANCEL", reserve=lambda: reservations.append(True)
    )
    assert not reservations
    assert fixture.launches == 0
    assert not fixture.served
