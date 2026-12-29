"""Proposed public-boundary regressions; no real Playwright/browser is used.

Run only against a separately reviewed package containing the helper v2 patch.
These tests are source artifacts until Root admits an isolated test execution.
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import sys
from types import ModuleType, SimpleNamespace

import httpx
import pytest

from giveaway_hunter import cli, handoff


URL = "https://example.com/synthetic-environment-draw"
API = "https://giveaway-api.example.test"
TOKEN = "synthetic-consumed-api-token-only"
REVIEW = {"url": URL, "prefill_allowed": False,
          "fields": {"email": "synthetic-private@example.test"}}


def fake_runtime(monkeypatch, *, on_start=lambda: None):
    """Replace the public optional-dependency seam, not helper internals."""
    observed = {"starts": 0, "launches": [], "closed": False}
    handle = SimpleNamespace(evaluate=lambda *_: False, dispose=lambda: None)
    page = SimpleNamespace(goto=lambda *_, **__: None, on=lambda *_: None,
                           evaluate_handle=lambda *_: handle)

    def close():
        observed["closed"] = True

    def launch(profile, **kwargs):
        observed["launches"].append((profile, kwargs))
        return SimpleNamespace(pages=[page], close=close)

    @contextmanager
    def start():
        observed["starts"] += 1
        on_start()
        yield SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))

    package = ModuleType("playwright")
    package.__path__ = []
    api = ModuleType("playwright.sync_api")
    api.sync_playwright = start
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", api)
    return observed


@pytest.mark.parametrize("inherited_tmp", [True, False])
def test_open_review_preserves_desktop_and_tmp_but_excludes_browser_secrets(
        monkeypatch, tmp_path, capsys, inherited_tmp):
    profile = tmp_path / "dedicated-profile"
    temporary = tmp_path / "inherited-temp"
    temporary.mkdir(mode=0o700)
    retained = {"HOME": "/home/example", "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
                "LC_CTYPE": "C.UTF-8", "DISPLAY": ":99", "WAYLAND_DISPLAY": "wayland-synthetic",
                "XDG_RUNTIME_DIR": str(tmp_path / "runtime"),
                "DBUS_SESSION_BUS_ADDRESS": "unix:path=/synthetic/session-bus",
                "XDG_CURRENT_DESKTOP": "synthetic-desktop", "GTK_USE_PORTAL": "1"}
    if inherited_tmp:
        retained["TMPDIR"] = str(temporary)
    else:
        monkeypatch.delenv("TMPDIR", raising=False)
    for key, value in retained.items():
        monkeypatch.setenv(key, value)
    secrets = {"GH_API_TOKEN": TOKEN, "GH_PROFILE_KEY": "synthetic-profile-key-only",
               "UNRELATED_SECRET": "synthetic-unlisted-secret-only"}
    for key, value in secrets.items():
        monkeypatch.setenv(key, value)
    observed = fake_runtime(monkeypatch)
    reservations = []
    handoff.open_review(REVIEW, str(profile),
                        prompt=lambda message: "OPEN" if "Type OPEN" in message else "",
                        reserve=lambda: reservations.append(True))
    assert reservations == [True] and observed["starts"] == 1 and observed["closed"]
    assert len(observed["launches"]) == 1
    actual_profile, kwargs = observed["launches"][0]
    assert actual_profile == str(profile) and kwargs["headless"] is False
    environment = kwargs["env"]
    assert all(environment.get(key) == value for key, value in retained.items())
    assert not any(key.startswith("GH_") for key in environment)
    assert "UNRELATED_SECRET" not in environment
    if not inherited_tmp:
        assert "TMPDIR" not in environment
    assert profile.stat().st_uid == os.getuid()
    assert stat.S_IMODE(profile.stat().st_mode) == 0o700
    assert temporary.is_dir() and list(temporary.iterdir()) == []
    output = capsys.readouterr()
    assert all(value not in output.out + output.err for value in secrets.values())
    assert REVIEW["fields"]["email"] not in output.out + output.err


@pytest.mark.parametrize("invalid", ["loose", "symlink", "foreign-owner-metadata"])
def test_open_review_rejects_unsafe_profile_before_reserve_or_runtime(monkeypatch, tmp_path, invalid):
    profile = tmp_path / "profile"
    target = tmp_path / "prior-profile"
    target.mkdir(mode=0o700)
    if invalid == "symlink":
        profile.symlink_to(target, target_is_directory=True)
    else:
        profile.mkdir(mode=0o700)
        if invalid == "loose":
            profile.chmod(0o755)
    mode_before = profile.lstat().st_mode
    observed = fake_runtime(monkeypatch)
    reservations = []
    real_lstat = Path.lstat

    def foreign_lstat(path, *args, **kwargs):
        actual = real_lstat(path, *args, **kwargs)
        if path == profile:
            values = list(actual)
            values[4] = os.getuid() + 1
            return os.stat_result(values)
        return actual

    with monkeypatch.context() as metadata:
        if invalid == "foreign-owner-metadata":
            metadata.setattr(Path, "lstat", foreign_lstat)
        with pytest.raises(ValueError, match="owned mode0700"):
            handoff.open_review(REVIEW, str(profile), prompt=lambda _: "OPEN",
                                reserve=lambda: reservations.append(True))
    assert reservations == [] and observed["starts"] == 0 and observed["launches"] == []
    assert profile.lstat().st_mode == mode_before
    assert target.is_dir() and list(target.iterdir()) == []
    assert profile.is_symlink() is (invalid == "symlink")


@pytest.mark.parametrize("ending", ["closed", "cancelled", "driver-error"])
def test_cli_scrubs_consumed_environment_but_retains_client_and_restores_finally(
        monkeypatch, tmp_path, capsys, ending):
    profile = tmp_path / "profile"
    record = {"id": "synthetic-draw", "state": "prepared", "version": 7}
    calls, boundary = [], []
    real_client, real_review = httpx.Client, handoff.open_review

    def respond(request):
        assert str(request.url).startswith(API + "/api/v1/")
        assert request.headers["Authorization"] == "Bearer " + TOKEN
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path.endswith("/review"):
            return httpx.Response(200, json=REVIEW)
        if request.method == "GET":
            return httpx.Response(200, json=record)
        assert request.method == "POST" and request.url.path.endswith("/transition")
        assert json.loads(request.content) == {"state": "awaiting-human", "version": 7}
        record.update(state="awaiting-human", version=8)
        return httpx.Response(200, json=record)

    def client(**kwargs):
        return real_client(**kwargs, transport=httpx.MockTransport(respond), trust_env=False)

    def absent():
        assert "GH_API_TOKEN" not in os.environ and "GH_URL" not in os.environ

    def driver_start():
        absent()
        assert record["state"] == "awaiting-human"
        assert calls[-1] == ("POST", "/api/v1/candidates/synthetic-draw/transition")
        if ending == "driver-error":
            raise RuntimeError("synthetic-driver-start-failure")

    def interactive(data, browser_dir, reserve):
        absent()
        boundary.append(True)
        return real_review(data, browser_dir, reserve=reserve, prompt=lambda message:
                           ("CANCEL" if ending == "cancelled" else "OPEN")
                           if "Type OPEN" in message else "")

    observed = fake_runtime(monkeypatch, on_start=driver_start)
    monkeypatch.setattr(cli.httpx, "Client", client)
    monkeypatch.setattr(handoff, "open_review", interactive)
    monkeypatch.setenv("GH_API_TOKEN", TOKEN)
    monkeypatch.setenv("GH_URL", API)
    monkeypatch.setattr(sys, "argv", ["giveaway-hunter", "handoff", record["id"],
                                      "--browser-dir", str(profile)])
    if ending == "driver-error":
        with pytest.raises(RuntimeError, match="synthetic-driver-start-failure"):
            cli.main()
    else:
        cli.main()
    assert boundary == [True] and os.environ["GH_API_TOKEN"] == TOKEN and os.environ["GH_URL"] == API
    assert len(calls) == (2 if ending == "cancelled" else 3)
    if ending == "cancelled":
        assert record["state"] == "prepared" and not profile.exists() and observed["starts"] == 0
    else:
        assert record["state"] == "awaiting-human" and observed["starts"] == 1
        assert observed["closed"] is (ending == "closed")
        with pytest.raises(SystemExit, match="Reconcile"):
            cli.main()
        assert boundary == [True] and observed["starts"] == 1
    output = capsys.readouterr()
    assert TOKEN not in output.out + output.err
    assert REVIEW["fields"]["email"] not in output.out + output.err
