"""Conservative review gates; eligibility never implies permission to submit."""

import re
from datetime import datetime, timezone

from .models import Candidate, Profile
from .ranking import assess_odds
from .rules import region_key, rule_signals


def assess(candidate: Candidate, profile: Profile, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must include a timezone")
    reasons: list[str] = []
    flags: list[str] = []
    unknown: list[str] = []
    failures: list[str] = []
    policy: list[str] = []
    review: list[str] = []
    signals = rule_signals(candidate.rules_text)
    if signals["start"] and now < datetime.fromisoformat(signals["start"]):
        failures.append("The recorded entry period has not started")

    action_text = " ".join(candidate.required_actions).casefold()
    if candidate.purchase_required or signals["purchase"] == "required" or re.search(
            r"\b(?:purchase|payment)\s+required\b|\bpay\b.{0,30}\b(?:fee|charge)\b", action_text):
        policy.append("Purchase or payment is required")
    if candidate.costs:
        policy.append("Entry or prize costs are disclosed: " + "; ".join(candidate.costs))
    if candidate.gambling:
        policy.append("Gambling is excluded by policy")

    if not candidate.sponsor.strip() or not candidate.sponsor_domain.strip() or not candidate.sponsor_verified:
        review.append("Sponsor identity and domain require verification")
    if not candidate.rules_url or not candidate.rules_text.strip() or not candidate.rules_verified:
        review.append("Official rules require retrieval and verification")
    if not profile.verified:
        unknown.append("The eligibility profile has not been verified")
    if candidate.deadline is None:
        unknown.append("The entry deadline and timezone are unknown")
    elif candidate.deadline <= now:
        failures.append("The entry deadline has passed")

    if not candidate.countries:
        unknown.append("Eligible countries are unknown")
    elif not profile.country:
        unknown.append("Your country is unknown")
    elif "*" not in candidate.countries and profile.country not in candidate.countries:
        failures.append("Your country is not eligible")

    if candidate.minimum_age is None:
        unknown.append("The minimum age is unknown")
    elif profile.age is None:
        unknown.append("Your age is unknown")
    elif profile.age < candidate.minimum_age:
        failures.append("You do not meet the minimum age")

    if candidate.regions or candidate.excluded_regions:
        if not profile.region:
            unknown.append("Your region is needed to check regional restrictions")
        else:
            region = region_key(profile.region, profile.country)
            if region in {region_key(r, profile.country) for r in candidate.excluded_regions}:
                failures.append("Your region is excluded")
            elif candidate.regions and region not in {region_key(r, profile.country) for r in candidate.regions}:
                failures.append("Your region is not eligible")

    text = " ".join([candidate.title, candidate.prize_description, candidate.category]).casefold()
    excluded = [word for word in profile.negative_keywords if word.strip() and word.casefold() in text]
    if excluded:
        policy.append("Excluded preference matches: " + ", ".join(excluded))
    if candidate.useful_value is None:
        flags.append("Useful value has not been assessed; MSRP is not useful value")
        if profile.min_useful_value > 0:
            review.append("Assess useful value before applying the minimum value preference")
    elif candidate.useful_value < profile.min_useful_value:
        policy.append("Useful value is below your minimum")

    sensitive = re.compile(r"\b(?:ssn|social security|passport|card|credit|debit|bank|routing|account number|tax id|national id|government id|driver.?s? licen[cs]e|password|birth ?date|date of birth|dob|medical|income|precise location|geolocation|contacts|maiden name)\b", re.I)
    sensitive_fields = [field for field in candidate.personal_fields if sensitive.search(re.sub(r"[_-]+", " ", field))]
    if sensitive_fields:
        policy.append("Sensitive or excessive personal data is requested: " + ", ".join(sensitive_fields))
    if len(candidate.personal_fields) > 8:
        policy.append("Excessive personal data is requested; limit collection before preparing an entry")
    if candidate.personal_fields:
        flags.append("Review requested personal fields: " + ", ".join(candidate.personal_fields))
    if candidate.consents:
        flags.append("Review consent requirements: " + ", ".join(candidate.consents))
    if candidate.required_actions:
        flags.append("Review required actions: " + ", ".join(candidate.required_actions))
    if not candidate.prefill_allowed:
        flags.append("Prefill is not authorized by the reviewed rules")
    elif "prohibited" in (signals["automation"], signals["third_party"]):
        review.append("The source restricts automated or third-party entries. Disable prefill and review manually")
    if candidate.entry_limit is None:
        review.append("Confirm the entry limit in the official rules")
    if candidate.entry_frequency == "calendar-day" and not candidate.entry_timezone:
        flags.append("Recurring entry timezone must be confirmed")
        review.append("Recurring entry timing requires a verified timezone")
    if candidate.extraction_notes:
        flags.append("Extracted facts require comparison with the official rules")
    if candidate.odds and candidate.odds.kind == "weak-indicator":
        flags.append("Weak popularity signals do not establish entry totals or winning odds")
    if assess_odds(candidate)["tier"] in {"unknown", "weak-indicator"}:
        flags.append("Odds are unknown")
        if not profile.include_unknown_odds:
            policy.append("Unknown odds are excluded by your preferences")

    eligibility = "ineligible" if failures else "unknown" if unknown else "eligible"
    holds = failures + policy
    reasons.extend(failures + unknown + policy + review)
    if not reasons:
        reasons.append("Verified rules and profile meet the recorded free-entry eligibility requirements")
    return {
        "eligibility": eligibility,
        "blocked": bool(failures or unknown or policy or review),
        "review_hold": holds[0] if holds else None,
        "rule_signals": signals,
        "reasons": reasons,
        "flags": flags,
        "confidence": "high" if candidate.rules_verified and candidate.sponsor_verified and profile.verified and not unknown else "low",
    }
