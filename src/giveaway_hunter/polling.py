"""Bounded evidence for one correlated source-poll attempt."""

import re
from datetime import datetime


_ID = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")
_REASON = re.compile(r"[a-z0-9][a-z0-9_/-]{0,63}\Z")
_ERROR_TYPE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,99}\Z")
_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
_PROVIDERS = frozenset(("searxng", "brave", "duckduckgo", "google_pse", "tavily", "serper"))
_SEARCH_SKIP_REASONS = frozenset(("unsupported-reference", "closed", "winner-result", "sale-or-paid",
                                  "expired", "uncertain", "not-entry-announcement", "duplicate-reference"))


def _count(value, maximum):
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("Poll counts must be bounded integers")
    return value


def _counts(admitted, examined, skipped):
    admitted = _count(admitted, 20)
    if examined is not None:
        examined = _count(examined, 50)
    if not isinstance(skipped, dict) or len(skipped) > 50:
        raise ValueError("Invalid poll skip counts")
    clean = {}
    for reason, count in skipped.items():
        if not isinstance(reason, str) or not _REASON.fullmatch(reason):
            raise ValueError("Invalid poll skip reason")
        clean[reason] = _count(count, 50)
    if examined is None:
        if clean:
            raise ValueError("Skip counts require an examined count")
    elif admitted + sum(clean.values()) != examined:
        raise ValueError("Poll counts do not account for examined entries")
    return {"admitted": admitted, "examined": examined, "skipped": clean}


def normalise_result(result):
    """Retain only bounded counts from the poll API response, never raw evidence."""
    if isinstance(result, dict) and result.get("kind") == "ody-search":
        keys = {"kind", "source_id", "examined", "created", "duplicate_held", "ambiguous",
                "skipped_cap", "skipped", "provider", "query_set_version", "query_set_sha256"}
        if not set(result) <= keys or ("source_id" in result and not _valid_id(result["source_id"])):
            raise ValueError("Invalid search poll fields")
        provider, digest = result.get("provider"), result.get("query_set_sha256")
        if (not isinstance(provider, str) or provider not in _PROVIDERS
                or result.get("query_set_version") != "v1"
                or not isinstance(digest, str) or not _SHA256.fullmatch(digest)):
            raise ValueError("Invalid search poll provenance")
        clean = {key: _count(result.get(key), 10 if key == "created" else 30)
                 for key in ("examined", "created", "duplicate_held", "ambiguous", "skipped_cap")}
        skipped = result.get("skipped")
        if not isinstance(skipped, dict) or len(skipped) > 30:
            raise ValueError("Invalid search skip counts")
        clean["skipped"] = {}
        for reason, count in skipped.items():
            if not isinstance(reason, str) or reason not in _SEARCH_SKIP_REASONS:
                raise ValueError("Invalid search skip reason")
            clean["skipped"][reason] = _count(count, 30)
        total = sum(clean[key] for key in ("created", "duplicate_held", "ambiguous", "skipped_cap"))
        if total + sum(clean["skipped"].values()) != clean["examined"]:
            raise ValueError("Search counts do not account for examined entries")
        return {"kind": "ody-search", **clean, "provider": provider,
                "query_set_version": "v1", "query_set_sha256": digest}
    if not isinstance(result, dict) or not set(result) <= {"source_id", "discovered", "examined", "skipped"}:
        raise ValueError("Invalid poll result fields")
    if "source_id" in result and not _valid_id(result["source_id"]):
        raise ValueError("Invalid poll source identity")
    return _counts(result.get("discovered"), result.get("examined"), result.get("skipped", {}))


def normalise_error_type(error_type):
    if not isinstance(error_type, str) or not _ERROR_TYPE.fullmatch(error_type):
        raise ValueError("Invalid poll error type")
    return error_type


def _valid_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _instant(value):
    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None


def poll_summary(last_polled, started, completed):
    """Project validated ledger evidence; a timestamp alone proves no outcome."""
    summary = {"status": "unknown", "started_at": None, "completed_at": None,
               "trigger": None, "result": None, "error_type": None}
    if started is None:
        if last_polled is None and completed is None:
            summary["status"] = "never-polled"
        return summary
    if not isinstance(started, dict) or not isinstance(started.get("detail"), dict):
        return summary
    detail = started["detail"]
    started_at = started.get("created_at")
    if (not set(detail) <= {"id", "poll_id", "trigger"}
            or not _valid_id(detail.get("poll_id"))
            or ("id" in detail and not _valid_id(detail["id"]))
            or not isinstance(detail.get("trigger"), str)
            or detail["trigger"] not in {"manual", "worker"}
            or not _instant(started_at) or not _instant(last_polled)
            or started_at != last_polled):
        return summary
    summary.update(started_at=started_at, trigger=detail["trigger"])
    if completed is None:
        summary["status"] = "started"
        return summary
    if not isinstance(completed, dict) or not isinstance(completed.get("detail"), dict):
        return summary
    outcome = completed["detail"]
    if not _valid_id(outcome.get("poll_id")):
        return summary
    if outcome["poll_id"] != detail["poll_id"]:
        summary["status"] = "started"
        return summary
    completed_at = completed.get("created_at")
    if (not set(outcome) <= {"id", "poll_id", "status", "result", "error_type"}
            or ("id" in outcome and not _valid_id(outcome["id"]))
            or ("id" in outcome and "id" in detail and outcome["id"] != detail["id"])
            or not _instant(completed_at) or completed_at < started_at):
        return summary
    try:
        if outcome.get("status") == "succeeded" and outcome.get("error_type") is None:
            result = outcome.get("result")
            if isinstance(result, dict) and result.get("kind") == "ody-search":
                clean = normalise_result(result)
            elif isinstance(result, dict) and set(result) == {"admitted", "examined", "skipped"}:
                clean = _counts(result["admitted"], result["examined"], result["skipped"])
            else:
                return summary
            summary.update(status="succeeded", completed_at=completed_at, result=clean)
        elif outcome.get("status") == "failed" and outcome.get("result") is None:
            error_type = normalise_error_type(outcome.get("error_type"))
            summary.update(status="failed", completed_at=completed_at, error_type=error_type)
    except (TypeError, ValueError):
        pass
    return summary
