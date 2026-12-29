"""Explainable utility ranking and evidence-qualified odds calculations."""

from datetime import UTC, datetime, timedelta
import math
import re
from urllib.parse import urlsplit

from .models import Candidate, Profile
from .prizes import listing_only, prize_category


def assess_odds(candidate: Candidate) -> dict:
    evidence = candidate.odds
    result = {"tier": "unknown", "probability": None, "expected_value": None,
              "inputs": evidence.model_dump(mode="json") if evidence else {}, "caveats": []}
    caveats = result["caveats"]
    if not evidence or evidence.kind == "unknown":
        caveats.append("No sourced entry pool is available; no numeric odds or expected value are inferred")
        return result
    if evidence.kind == "weak-indicator":
        result["tier"] = "weak-indicator"
        caveats.append("Popularity signals are weak indicators, not ticket counts; no probability or expected value is inferred")
        return result
    if evidence.published_probability is not None:
        if not evidence.source_url or not evidence.observed_at:
            caveats.append("Published odds require a source URL and observation time")
            return result
        source_host = (urlsplit(evidence.source_url).hostname or "").lower().removeprefix("www.")
        official_hosts = {candidate.sponsor_domain.lower().removeprefix("www.")}
        if candidate.rules_url:
            official_hosts.add((urlsplit(candidate.rules_url).hostname or "").lower().removeprefix("www."))
        exact = (evidence.kind == "exact" and candidate.sponsor_verified and candidate.rules_verified
                 and source_host in official_hosts)
        result["tier"] = "exact" if exact else "estimated"
        result["probability"] = evidence.published_probability
        caveats.append("Uses the recorded published probability; confirm it applies to the modeled prize and entry method")
        if not exact:
            caveats.append("The published probability has not been verified against an official sponsor or rules source")
        if candidate.useful_value is not None:
            result["expected_value"] = evidence.published_probability * candidate.useful_value
            caveats.append("Expected value uses personal utility of at least one prize; extra wins have no assigned utility")
        caveats.extend(evidence.assumptions)
        return result
    if not evidence.pool_size or not evidence.pool_type or not evidence.source_url or not evidence.observed_at:
        caveats.append("Numeric odds require a pool type, positive count, source URL, and observation time")
        return result
    if evidence.pool_type == "entrants" and (not evidence.equal_chance or evidence.our_entries != 1):
        caveats.append("Entrant counts cannot stand in for tickets unless every entrant has an equal chance and one own entry is modeled")
        return result
    pool, ours = evidence.pool_size, evidence.our_entries
    prizes = evidence.prizes if evidence.prizes is not None else candidate.quantity
    if ours > pool or prizes > pool:
        caveats.append("Pool evidence is inconsistent with the entry or prize count")
        return result
    # Probability of at least one prize in a fair draw without replacement.
    # The equivalent product chooses the shorter side to avoid huge binomials.
    if pool - ours < prizes:
        probability = 1.0
    else:
        count, other = min(ours, prizes), max(ours, prizes)
        if count > 10000:
            caveats.append("The modeled combination exceeds the bounded exact calculation; numeric odds require separate review")
            return result
        log_miss = sum(math.log1p(-other / (pool - index)) for index in range(count))
        probability = -math.expm1(log_miss)
    result["tier"] = "exact" if evidence.kind == "exact" and evidence.final_pool else "estimated"
    result["probability"] = probability
    if candidate.useful_value is not None:
        result["expected_value"] = probability * candidate.useful_value
        caveats.append("Expected value uses personal utility of at least one prize; extra wins have no assigned utility, before time or tax costs")
    else:
        caveats.append("Expected value is unavailable until useful value is assessed")
    caveats.append("Assumes a fair draw without replacement and identical modeled prizes")
    if not evidence.final_pool:
        caveats.append("Observed pool is a snapshot, not a final entry count; later entries can reduce the chance")
    if evidence.assumptions:
        caveats.extend(evidence.assumptions)
    return result


def _hold(candidate, profile, category, now, state):
    if state in {"expired", "rejected", "won", "claim-pending", "received"}:
        return "This draw is in the history of completed or dismissed opportunities"
    if candidate.deadline and candidate.deadline <= now:
        return "The recorded deadline has passed"
    if candidate.purchase_required or candidate.costs or candidate.gambling:
        return "A purchase, cost or gambling restriction is recorded"
    text = f"{candidate.title} {candidate.prize_description} {category}".casefold()
    if profile.categories.get(category) == 0 or any(
            word.strip() and word.casefold() in text for word in profile.negative_keywords):
        return "Excluded by your preferences"
    if not candidate.rules_verified and listing_only(candidate.url, candidate.title):
        return "Looks like a collection or example rather than a single drawing"
    if not candidate.deadline and not candidate.rules_verified:
        years = re.findall(r"\b(?:for|winter|spring|summer|fall|autumn|holiday)\s+(20\d\d)\b",
                           candidate.title, re.I)
        if years and max(map(int, years)) < now.year:
            return "Title refers to a previous year and no closing time is known"
    return None


def rank(candidate: Candidate, profile: Profile, *, now: datetime | None = None, state="discovered",
         review_hold: str | None = None) -> dict:
    """Compute review priority without rewriting a listing or inferring odds."""
    now = now or datetime.now(UTC)
    category = candidate.category.strip().casefold()
    inferred = category in {"", "unknown"}
    if inferred:
        category = prize_category(candidate.prize_description, candidate.title)
    preference = profile.categories.get(category, 0.25)
    haystack = (candidate.title + " " + candidate.prize_description).casefold()
    matches = [word for word in profile.keywords if word.strip() and word.casefold() in haystack]
    preference = min(1.0, preference + min(len(matches), 3) * 0.1)
    # A $500 personally assessed prize receives half of the value component.
    value_factor = 0 if candidate.useful_value is None else candidate.useful_value / (candidate.useful_value + 500)
    effort_factor = 1 / (1 + candidate.effort_minutes / 15)
    checked = bool(candidate.rules_url and candidate.rules_text.strip() and candidate.rules_verified)
    evidence = ("rules-checked" if checked else "rules-linked" if candidate.rules_url
                else "text-only" if candidate.rules_text.strip() else "listing")
    sponsor = bool(candidate.sponsor_verified and candidate.sponsor.strip() and candidate.sponsor_domain)
    dated = candidate.deadline is not None and candidate.deadline > now
    soon = dated and candidate.deadline <= now + timedelta(days=7)
    # A refresh seconds after a poll should not shuffle ties from that poll.
    age_days = max(0, (now - candidate.observed_at).total_seconds() // 3600) / 24
    freshness = 1 if dated else 2 ** (-age_days / 10)
    evidence_points = {"rules-checked": 10, "rules-linked": 5, "text-only": 3, "listing": 0}[evidence]
    score = round(freshness * (35 * preference + 25 * value_factor + 15 * effort_factor
                               + evidence_points + 5 * (sponsor + dated + soon)), 2)
    why = [f"Interest in {category}{' (suggested category)' if inferred else ''} adds {35 * preference:.1f} of 35 points",
           f"Estimated effort of {candidate.effort_minutes:g} minutes adds {15 * effort_factor:.1f} of 15 points",
           f"Rules evidence adds {evidence_points} of 10 points. Sponsor verification adds {5 * sponsor} of 5"]
    if soon:
        why.append("A recorded deadline within seven days adds 10 points")
    elif dated:
        why.append("A future closing time adds 5 points")
    elif candidate.deadline is None:
        why.append(f"No closing time. This lead keeps {freshness:.0%} of its points after {int(age_days)} days")
    if candidate.useful_value is None:
        why.append("No personal value recorded. Advertised prices earn no points")
    else:
        why.append(f"Your personal value of {candidate.useful_value:g} adds {25 * value_factor:.1f} of 25 points")
    if matches:
        why.append("Preferred keywords: " + ", ".join(matches))
    held = review_hold or _hold(candidate, profile, category, now, state)
    if held:
        score = 0.0
        why.insert(0, held)
    odds = assess_odds(candidate)
    return {"score": score, "category": category, "evidence": evidence, "closing_soon": soon, "held_reason": held,
            "odds": odds, "why": why,
            "useful_value_per_minute": candidate.useful_value / max(1, candidate.effort_minutes) if candidate.useful_value is not None else None,
            "expected_value_per_minute": odds["expected_value"] / max(1, candidate.effort_minutes) if odds["expected_value"] is not None else None}
