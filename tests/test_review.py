"""Exercise browser handoff's observable boundary without opening a browser."""

import sys
import ssl
import json
import shutil
import subprocess
from contextlib import contextmanager
from types import ModuleType, SimpleNamespace

import pytest
import httpx

from giveaway_hunter import cli, handoff, mailbox
from giveaway_hunter.handoff import open_review
from giveaway_hunter.store import Conflict
from test_store import candidate, prepare


PROFILE_DIR = ""


@pytest.fixture(autouse=True)
def _synthetic_profile_dir(tmp_path, monkeypatch):
    """Each test gets a disposable browser profile path; open_review creates and validates it."""
    monkeypatch.setattr(sys.modules[__name__], "PROFILE_DIR", str(tmp_path / "synthetic-profile"))


# Browser boundary only: execute the real supplied scripts in an isolated JS
# runtime with native-style input setters. No application guards are reimplemented.
_BROWSER_DOM = r"""
const readline = require('node:readline');
const vm = require('node:vm');
const fills = [];
const handles = new Map();
let configuration, context, document, nextHandle = 0;
function matches(input, selector) {
    return selector.split(',').some(part => {
        const match = part.trim().match(/^input\[([^=]+)="([^"]+)"\]$/);
        return match && input.getAttribute(match[1]) === match[2];
    });
}
class Input {
    constructor(owner, name, autocomplete, type = 'text') {
        this.ownerDocument = owner; this.name = name; this.autocomplete = autocomplete;
        this.type = type; this.tagName = 'INPUT'; this.isConnected = true;
        this.disabled = false; this.readOnly = false; this.visible = true;
    }
    get value() { return this.storedValue || ''; }
    set value(value) { this.storedValue = value; fills.push(value); }
    getAttribute(name) { return this[name] || null; }
    matches(selector) { return selector === ':disabled' ? this.disabled : matches(this, selector); }
    getClientRects() { return this.visible ? [{}] : []; }
    dispatchEvent(event) {
        if (event.type === 'input' && configuration.replace_after_first_input && fills.length === 1) {
            // document.open() can preserve Document identity while replacing its
            // root and all input nodes during a synchronous input event handler.
            this.ownerDocument.documentElement.isConnected = false;
            this.ownerDocument.inputs.forEach(input => input.isConnected = false);
            this.ownerDocument.documentElement = {isConnected: true};
            this.ownerDocument.inputs = makeInputs(this.ownerDocument);
        }
        return true;
    }
}
function makeInputs(document) {
    return [new Input(document, 'name', 'name'),
        new Input(document, 'first_name', 'given-name'),
        new Input(document, 'last_name', 'family-name'),
        new Input(document, 'email', 'email', 'email'),
        new Input(document, 'city', 'address-level2'),
        new Input(document, 'state', 'address-level1'),
        new Input(document, 'zip', 'postal-code'),
        new Input(document, 'country', 'country-name')];
}
function navigate(url) {
    if (document) {
        document.documentElement.isConnected = false;
        document.inputs.forEach(input => input.isConnected = false);
    }
    document = {
        documentElement: {isConnected: true},
        querySelectorAll(selector) {
            const inputs = this.inputs.filter(input => matches(input, selector));
            return configuration.challenge && selector.includes('iframe') ? [...inputs, {tagName: 'IFRAME'}] : inputs;
        },
        querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
    };
    document.inputs = makeInputs(document);
    context = vm.createContext({document, location: new URL(url), HTMLInputElement: Input,
        getComputedStyle: input => ({visibility: input.visible ? 'visible' : 'hidden'}),
        Event: class { constructor(type, options) { this.type = type; this.bubbles = options.bubbles; } }});
}
function command(request) {
    if (request.operation === 'init') { configuration = request; navigate(request.url); return true; }
    if (request.operation === 'navigate') { navigate(request.url); return true; }
    if (request.operation === 'capture') {
        const value = vm.runInContext('(' + request.expression + ')', context)(request.arguments);
        const handle = ++nextHandle;
        handles.set(handle, {context, value});
        return handle;
    }
    if (request.operation === 'evaluate') {
        const handle = handles.get(request.handle);
        if (handle.context !== context) throw Error('Synthetic execution context destroyed');
        return vm.runInContext('(' + request.expression + ')', context)(handle.value, request.arguments);
    }
    if (request.operation === 'mutate-email') {
        const input = document.inputs.find(input => input.name === 'email');
        if (request.mutation === 'metadata') Object.assign(input, {type: 'text', name: 'unrelated', autocomplete: 'off'});
        else document.inputs.push(new Input(document, 'email', 'email', 'email'));
        return true;
    }
    if (request.operation === 'locator') {
        const nodes = document.querySelectorAll(request.selector), input = nodes[0];
        if (request.action === 'count') return nodes.length;
        if (request.action === 'visible') return Boolean(input && input.visible);
        if (request.action === 'editable') return Boolean(input && !input.disabled && !input.readOnly);
        if (request.action === 'fill' && nodes.length === 1) {
            input.value = request.value;
            input.dispatchEvent({type: 'input'});
            return true;
        }
    }
    throw Error('Unsupported synthetic browser operation');
}
readline.createInterface({input: process.stdin}).on('line', line => {
    try { process.stdout.write(JSON.stringify({result: command(JSON.parse(line)), fills}) + '\n'); }
    catch (error) { process.stdout.write(JSON.stringify({error: error.message, fills}) + '\n'); }
});
"""


def browser_fixture(
    monkeypatch, *, final_url="https://example.com/draw", challenge=False, navigation_error=False,
    navigation_checkpoint=None, navigation_target="https://other.example.test/replaced",
    replace_during_fill_prompt=False, fill_consent="FILL",
    replace_after_first_input=False,
    mutate_email_during_fill_prompt=None,
):
    fills = []
    prompts = []
    reservations = []

    class Page:
        url = final_url
        document = object()
        main_frame = object()

        def __init__(self):
            self.navigation_listeners = []
            self.process = None

        def command(self, operation):
            if self.process is None:
                runtime = shutil.which("node")
                if not runtime:
                    pytest.skip("An existing Node runtime is required for the isolated browser stand-in")
                self.process = subprocess.Popen(
                    [runtime, "-e", _BROWSER_DOM], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, bufsize=1,
                )
                self.command({"operation": "init", "url": self.url, "challenge": challenge,
                              "replace_after_first_input": replace_after_first_input})
            self.process.stdin.write(json.dumps(operation) + "\n")
            self.process.stdin.flush()
            response = json.loads(self.process.stdout.readline())
            fills[:] = response["fills"]
            if "error" in response:
                raise RuntimeError("Synthetic browser execution failed")
            return response["result"]

        def close(self):
            if self.process is not None:
                self.process.stdin.close()
                self.process.wait(timeout=5)
                self.process.stdout.close()
                self.process.stderr.close()
                self.process = None

        def replace_document(self):
            self.url = navigation_target
            self.document = object()
            if self.process is not None:
                self.command({"operation": "navigate", "url": self.url})
            for callback in self.navigation_listeners:
                callback(self.main_frame)

        def on(self, event, callback):
            assert event == "framenavigated"
            self.navigation_listeners.append(callback)

        def field_check(self, selector, checkpoint):
            if "iframe" not in selector and navigation_checkpoint == checkpoint:
                self.replace_document()
            return self.command({"operation": "locator", "action": checkpoint, "selector": selector})

        def goto(self, url, **kwargs):
            if navigation_error:
                raise TimeoutError("Synthetic navigation timeout")

        def locator(self, selector):
            return SimpleNamespace(
                count=lambda: self.field_check(selector, "count"),
                is_visible=lambda: self.field_check(selector, "visible"),
                is_editable=lambda: self.field_check(selector, "editable"),
                fill=lambda value: self.command({"operation": "locator", "action": "fill",
                                                "selector": selector, "value": value}),
            )

        def evaluate_handle(self, expression, arguments):
            # The browser stand-in retains a document identity, rather than a
            # selector that silently resolves again after navigation.
            return Snapshot(self, expression, arguments)

    class Snapshot:
        def __init__(self, page, expression, arguments):
            self.page = page
            self.handle = page.command({"operation": "capture", "expression": expression,
                                        "arguments": arguments})

        def evaluate(self, expression, arguments):
            if "fields" in arguments and navigation_checkpoint:
                # A navigation pending on an asynchronous browser round trip
                # runs before the atomic mutation task, not between its checks.
                self.page.replace_document()
            return self.page.command({"operation": "evaluate", "handle": self.handle,
                                      "expression": expression, "arguments": arguments})

        def dispose(self):
            pass

    page = Page()
    browser = SimpleNamespace(pages=[page], close=page.close)

    @contextmanager
    def runtime():
        try:
            yield SimpleNamespace(
                chromium=SimpleNamespace(launch_persistent_context=lambda *args, **kwargs: browser)
            )
        finally:
            page.close()

    module = ModuleType("playwright.sync_api")
    module.sync_playwright = runtime
    monkeypatch.setitem(sys.modules, "playwright.sync_api", module)

    def prompt(message):
        prompts.append(message)
        if "Type OPEN" in message:
            return "OPEN"
        if "Type FILL" in message:
            if replace_during_fill_prompt:
                browser.pages[0].replace_document()
            if mutate_email_during_fill_prompt:
                page.command({"operation": "mutate-email", "mutation": mutate_email_during_fill_prompt})
            return fill_consent
        return ""

    review = {
        "url": "https://example.com/draw",
        "prefill_allowed": True,
        "fields": {"email": "synthetic@example.test"},
    }
    return review, fills, prompts, reservations, prompt


@pytest.mark.parametrize(
    "options",
    [{"navigation_error": True}, {"final_url": "http://example.com/draw"}, {"challenge": True}],
    ids=["navigation-timeout", "https-downgrade", "challenge"],
)
def test_uncertain_navigation_never_fills_fields(monkeypatch, options):
    review, fills, prompts, reservations, prompt = browser_fixture(monkeypatch, **options)
    open_review(review, PROFILE_DIR, prompt=prompt, reserve=lambda: reservations.append(True))
    assert reservations == [True]
    assert not fills
    assert not any("Type FILL" in text for text in prompts)


def test_permitted_fill_requires_operator_open_and_fill(monkeypatch):
    review, fills, _, reservations, prompt = browser_fixture(monkeypatch)
    open_review(review, PROFILE_DIR, prompt=prompt, reserve=lambda: reservations.append(True))
    assert fills == ["synthetic@example.test"]
    assert reservations == [True]


@pytest.mark.parametrize("checkpoint", ["count", "visible", "editable"])
@pytest.mark.parametrize("target", [
    "https://other.example.test/replaced",
    "https://example.com/draw",
], ids=["cross-origin-navigation", "same-origin-document-replacement"])
def test_pending_navigation_during_field_resolution_never_receives_review_fields(monkeypatch, checkpoint, target):
    review, fills, _, _, prompt = browser_fixture(
        monkeypatch, navigation_checkpoint=checkpoint, navigation_target=target,
    )
    open_review(review, PROFILE_DIR, prompt=prompt)
    assert not fills


def test_replacing_same_origin_document_while_operator_reviews_never_fills(monkeypatch):
    review, fills, _, _, prompt = browser_fixture(
        monkeypatch, replace_during_fill_prompt=True, navigation_target="https://example.com/draw",
    )
    open_review(review, PROFILE_DIR, prompt=prompt)
    assert not fills


def test_operator_can_decline_field_fill_after_opening_page(monkeypatch):
    review, fills, _, reservations, prompt = browser_fixture(monkeypatch, fill_consent="CANCEL")
    open_review(review, PROFILE_DIR, prompt=prompt, reserve=lambda: reservations.append(True))
    assert not fills
    assert reservations == [True]


def test_input_handler_replacing_document_stops_before_the_next_field(monkeypatch):
    review, fills, _, _, prompt = browser_fixture(
        monkeypatch, replace_after_first_input=True, navigation_target="https://example.com/draw",
    )
    review["fields"] = {"name": "Synthetic Person", "email": "synthetic@example.test"}
    open_review(review, PROFILE_DIR, prompt=prompt)
    assert fills == ["Synthetic Person"]


def test_stable_consent_fills_only_permitted_standard_fields(monkeypatch):
    review, fills, _, _, prompt = browser_fixture(monkeypatch)
    review["fields"] = {
        "name": "Synthetic Person", "email": "synthetic@example.test",
        "marketing_consent": "yes", "password": "synthetic-not-a-password",
        "submit": "yes",
    }
    open_review(review, PROFILE_DIR, prompt=prompt)
    assert fills == ["Synthetic Person", "synthetic@example.test"]


@pytest.mark.parametrize("mutation", ["metadata", "duplicate"], ids=["field-purpose-changed", "field-became-ambiguous"])
def test_changed_field_selection_during_operator_review_never_receives_private_value(monkeypatch, mutation):
    review, fills, _, _, prompt = browser_fixture(monkeypatch, mutate_email_during_fill_prompt=mutation)
    open_review(review, PROFILE_DIR, prompt=prompt)
    assert not fills


def test_cancel_before_open_does_not_reserve_or_fill(monkeypatch):
    review, fills, _, reservations, _ = browser_fixture(monkeypatch)
    open_review(
        review,
        PROFILE_DIR,
        prompt=lambda _: "CANCEL",
        reserve=lambda: reservations.append(True),
    )
    assert not fills
    assert not reservations


def test_ambiguous_reservation_cannot_open_a_second_browser(monkeypatch):
    opened = []

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, path):
            return httpx.Response(
                200,
                json={"state": "awaiting-human", "version": 3},
                request=httpx.Request("GET", "https://app.example.com" + path),
            )

    monkeypatch.setenv("GH_API_TOKEN", "synthetic-private-api-token")
    monkeypatch.setattr(cli.httpx, "Client", Client)
    monkeypatch.setattr(handoff, "open_review", lambda *args, **kwargs: opened.append(True))
    monkeypatch.setattr(sys, "argv", ["giveaway-hunter", "handoff", "synthetic-candidate"])
    with pytest.raises(SystemExit, match="Reconcile"):
        cli.main()
    assert not opened


def test_mailbox_validates_tls_before_sending_credentials(monkeypatch):
    contexts = []

    class IMAP:
        def __init__(self, *args, **kwargs):
            contexts.append(kwargs.get("ssl_context"))

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def login(self, *args):
            pass

        def select(self, *args, **kwargs):
            assert kwargs["readonly"] is True
            return "OK", []

        def response(self, *args):
            return "UIDVALIDITY", [b"123"]

        def uid(self, command, *args):
            assert command == "search"
            return "OK", [b""]

    monkeypatch.setenv("GH_IMAP_HOST", "imap.example.test")
    monkeypatch.setenv("GH_IMAP_FOLDER", "Giveaways")
    monkeypatch.setenv("GH_IMAP_USER", "synthetic-user")
    monkeypatch.setenv("GH_IMAP_PASSWORD", "synthetic-not-a-secret")
    monkeypatch.setattr(mailbox.imaplib, "IMAP4_SSL", IMAP)
    assert mailbox.poll_mailbox(SimpleNamespace()) == {"enabled": True, "new_receipts": 0}
    assert len(contexts) == 1
    assert contexts[0] is not None
    assert contexts[0].check_hostname is True
    assert contexts[0].verify_mode == ssl.CERT_REQUIRED


def test_sponsor_www_alias_cannot_create_a_second_draw_reservation(store):
    original = candidate(url="https://sponsor.example.test/first")
    first = prepare(store, original)
    store.transition(first["id"], "awaiting-human", first["version"])
    duplicate = original.model_copy(
        update={
            "url": "https://sponsor.example.test/second",
            "sponsor_domain": "www.sponsor.example.test",
        }
    )
    second = store.ingest(duplicate)
    second = store.transition(second["id"], "shortlisted", second["version"])
    with pytest.raises(Conflict, match="duplicate"):
        store.prepare(second["id"], second["version"])
