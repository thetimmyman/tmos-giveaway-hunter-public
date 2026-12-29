"""Local interactive browser handoff: approved field fill, no final submission."""
import json
import os
from pathlib import Path
import stat
from urllib.parse import urlsplit


# Browser children need the desktop session, not the CLI's API credentials.
_BROWSER_ENVIRONMENT_KEYS = {
    "HOME", "USER", "LOGNAME", "PATH", "LANG", "LANGUAGE", "TZ", "TMPDIR",
    "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
    "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CONFIG_DIRS", "XDG_DATA_DIRS",
    "XDG_SESSION_TYPE", "XDG_SESSION_DESKTOP", "XDG_CURRENT_DESKTOP",
    "GTK_USE_PORTAL", "GDK_BACKEND",
}


_CHALLENGE = ('iframe[src*="captcha"], iframe[src*="challenge"], [class*="captcha"], '
              'input[type="password"], input[autocomplete="one-time-code"]')
_SELECTORS = {
    "name": 'input[autocomplete="name"], input[name="name"]',
    "first_name": 'input[autocomplete="given-name"], input[name="first_name"]',
    "last_name": 'input[autocomplete="family-name"], input[name="last_name"]',
    "email": 'input[type="email"], input[autocomplete="email"]',
    "city": 'input[autocomplete="address-level2"]',
    "state": 'input[autocomplete="address-level1"]',
    "zip": 'input[autocomplete="postal-code"], input[name="zip"]',
    "country": 'input[autocomplete="country-name"]',
}

# These handles retain the original Document and input nodes. No locator may
# resolve again after the operator reviews them: locators follow navigation.
_CAPTURE = """({origin, challenge, selectors}) => {
    if (location.origin !== origin || document.querySelector(challenge)) return null;
    const controls = {};
    for (const [key, selector] of Object.entries(selectors)) {
        const matches = document.querySelectorAll(selector);
        if (matches.length === 1) controls[key] = matches[0];
    }
    return {document, root: document.documentElement, href: location.href, controls, selectors};
}"""
_READY = """(reviewed, {origin, challenge}) => Boolean(reviewed &&
    reviewed.document === document && reviewed.root === document.documentElement &&
    reviewed.href === location.href && location.origin === origin &&
    !document.querySelector(challenge))"""
_FILL = """(reviewed, {origin, challenge, fields}) => {
    const unchanged = () => reviewed && reviewed.document === document &&
        reviewed.root === document.documentElement && reviewed.root.isConnected &&
        reviewed.href === location.href && location.origin === origin &&
        !document.querySelector(challenge);
    const editable = input => input && input.ownerDocument === reviewed.document &&
        input.isConnected && input.tagName === 'INPUT' &&
        ['text', 'email', 'tel', 'search'].includes(input.type) &&
        !input.disabled && !input.readOnly && !input.matches(':disabled') &&
        input.getAttribute('aria-disabled') !== 'true' && input.getClientRects().length > 0 &&
        getComputedStyle(input).visibility === 'visible';
    const stillSelected = (key, input) => {
        const matches = document.querySelectorAll(reviewed.selectors[key]);
        return matches.length === 1 && matches[0] === input;
    };
    if (!unchanged()) return {status: 'changed', filled: 0};
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    let filled = 0;
    for (const [key, value] of Object.entries(fields)) {
        if (!unchanged()) return {status: 'changed', filled};
        const input = reviewed.controls[key];
        if (typeof value !== 'string' || !input) continue;
        // A retained node may have been repurposed or become ambiguous while
        // the operator reviewed it. Never write into it or select a replacement.
        if (!stillSelected(key, input)) return {status: 'changed', filled};
        if (!editable(input)) continue;
        // A single synchronous task checks identity and mutates the retained
        // node. Navigation cannot retarget this write into a new document.
        if (!unchanged() || !editable(input) || !stillSelected(key, input)) return {status: 'changed', filled};
        setter.call(input, value);
        filled += 1;
        input.dispatchEvent(new Event('input', {bubbles: true}));
        if (!unchanged() || !editable(input) || !stillSelected(key, input)) return {status: 'changed', filled};
        input.dispatchEvent(new Event('change', {bubbles: true}));
    }
    return {status: unchanged() ? 'filled' : 'changed', filled};
}"""


def _origin(url):
    parsed = urlsplit(url)
    hostname = parsed.hostname or ""
    host = f"[{hostname}]" if ":" in hostname else hostname.encode("idna").decode()
    default_port = 443 if parsed.scheme == "https" else 80
    port = f":{parsed.port}" if parsed.port and parsed.port != default_port else ""
    return f"{parsed.scheme}://{host}{port}"


def open_review(review, browser_dir, prompt=input, reserve=None):
    from playwright.sync_api import sync_playwright
    from .ingestion import public_url
    public_url(review["url"])
    print(json.dumps(review | {"fields": list(review["fields"])}, indent=2, default=str))
    if prompt("Review the fields above. Type OPEN to open the sponsor page: ") != "OPEN":
        return
    profile = Path(browser_dir).expanduser()
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = profile.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("Browser profile must be an owned mode0700 directory.")
    browser_environment = {key: value for key, value in os.environ.items()
                           if key in _BROWSER_ENVIRONMENT_KEYS or key.startswith("LC_")}
    if reserve:
        reserve()
    with sync_playwright() as runtime:
        browser = runtime.chromium.launch_persistent_context(
            str(profile), headless=False, env=browser_environment)
        page = browser.pages[0] if browser.pages else browser.new_page()
        navigation_ok = False
        try:
            page.goto(review["url"], wait_until="domcontentloaded", timeout=30000)
            navigation_ok = True
        except Exception:
            print("Page navigation needs your attention. The browser is preserved for manual review.")
        expected = _origin(review["url"])
        navigated = False

        def changed(frame):
            nonlocal navigated
            if frame == page.main_frame:
                navigated = True

        page.on("framenavigated", changed)
        reviewed = None
        ready = False
        fields = {key: value for key, value in review["fields"].items()
                  if key in _SELECTORS and isinstance(value, str)}
        checks = {"origin": expected, "challenge": _CHALLENGE}
        if navigation_ok:
            try:
                reviewed = page.evaluate_handle(_CAPTURE, checks | {
                    "selectors": {key: _SELECTORS[key] for key in fields}})
                ready = reviewed.evaluate(_READY, checks) and not navigated
            except Exception:
                # Never print evaluation exceptions: they can contain field values.
                ready = False
        if not ready:
            print("Challenge, sign-in, or redirect detected. Continue manually; no fields have been filled.")
        elif review["prefill_allowed"] and prompt("Type FILL to fill only these permitted fields: ") == "FILL":
            result = {"status": "changed"}
            if not navigated:
                try:
                    result = reviewed.evaluate(_FILL, checks | {"fields": fields})
                except Exception:
                    pass
            if result.get("status") == "filled":
                print("Fields prepared. Review the page, handle any challenge or consent, and submit yourself.")
            else:
                print("The page changed. Field preparation is paused; continue manually without retrying.")
        if reviewed is not None:
            try:
                reviewed.dispose()
            except Exception:
                pass
        prompt("Press Enter when finished to close this browser. Record the outcome in Giveaway Hunter. ")
        browser.close()
