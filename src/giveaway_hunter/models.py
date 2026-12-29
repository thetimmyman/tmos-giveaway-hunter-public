"""Validated, serializable records shared by discovery, review, and the ledger."""

from datetime import datetime, timezone
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator


def http_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("An absolute HTTP or HTTPS URL is required")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs must not contain credentials")
    if any(char.isspace() for char in value):
        raise ValueError("URLs must not contain whitespace")
    return value


def aware(value: datetime | None) -> datetime | None:
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        raise ValueError("A timestamp must include its timezone")
    return value


class OddsEvidence(BaseModel):
    """A sourced pool observation, never a guessed universal entry count.

    A count of entrants cannot substitute for tickets in a multi-entry draw.
    ``final_pool`` means the published count covers all accepted entries.
    """

    model_config = ConfigDict(extra="forbid")
    kind: Literal["exact", "estimate", "weak-indicator", "unknown"] = "unknown"
    published_probability: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    pool_type: Literal["tickets", "entrants"] | None = None
    pool_size: int | None = Field(default=None, gt=0, le=1_000_000_000_000)
    our_entries: int = Field(default=1, gt=0, le=1_000_000_000_000)
    prizes: int | None = Field(default=None, gt=0, le=1_000_000_000_000)
    observed_at: datetime | None = None
    source_url: str | None = None
    final_pool: bool = False
    equal_chance: bool = False
    assumptions: list[str] = Field(default_factory=list)
    indicators: list[str] = Field(default_factory=list)

    _source_url = field_validator("source_url")(lambda v: http_url(v) if v else v)
    _observed_at = field_validator("observed_at")(aware)


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = None
    url: str
    title: str = "Untitled giveaway"
    sponsor: str = ""
    sponsor_domain: str = ""
    rules_url: str | None = None
    rules_text: str = ""
    category: str = "unknown"
    prize_description: str = ""
    quantity: int = Field(default=1, ge=1)
    msrp: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    useful_value: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    currency: str | None = None
    deadline: datetime | None = None
    countries: list[str] = Field(default_factory=list)
    regions: list[str] = Field(default_factory=list)
    excluded_regions: list[str] = Field(default_factory=list)
    minimum_age: int | None = Field(default=None, ge=0, le=120)
    entry_frequency: Literal["single", "rolling-24h", "calendar-day", "weekly"] = "single"
    entry_timezone: str | None = None
    limit_scope: Literal["person", "household"] = "person"
    entry_limit: int | None = Field(default=1, ge=1)
    required_actions: list[str] = Field(default_factory=list)
    personal_fields: list[str] = Field(default_factory=list)
    consents: list[str] = Field(default_factory=list)
    costs: list[str] = Field(default_factory=list)
    purchase_required: bool = False
    gambling: bool = False
    sponsor_verified: bool = False
    rules_verified: bool = False
    prefill_allowed: bool = False
    effort_minutes: float = Field(default=5, ge=0, allow_inf_nan=False)
    odds: OddsEvidence | None = None
    source_urls: list[str] = Field(default_factory=list)
    observed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    draw_id: str | None = None
    extraction_notes: list[str] = Field(default_factory=list)

    _url = field_validator("url")(http_url)
    _rules_url = field_validator("rules_url")(lambda v: http_url(v) if v else v)
    _dates = field_validator("deadline", "observed_at")(aware)

    @field_validator("sponsor_domain")
    @classmethod
    def normalize_sponsor_domain(cls, value: str) -> str:
        import re
        domain = value.strip().rstrip(".").encode("idna").decode("ascii").casefold().removeprefix("www.")
        if domain and ("." not in domain or not re.fullmatch(r"[a-z0-9.-]+", domain)):
            raise ValueError("Sponsor domain must be a hostname, without a URL path or email address")
        return domain

    @field_validator("entry_timezone")
    @classmethod
    def valid_timezone(cls, value: str | None) -> str | None:
        if value is not None:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError("Use a recognized IANA entry timezone") from exc
        return value

    @field_validator("source_urls")
    @classmethod
    def valid_sources(cls, values: list[str]) -> list[str]:
        return [http_url(value) for value in values]

    @field_validator("countries")
    @classmethod
    def normalize_countries(cls, values: list[str]) -> list[str]:
        aliases = {"USA": "US", "UNITED STATES": "US", "UNITED STATES OF AMERICA": "US",
                   "CANADA": "CA", "UNITED KINGDOM": "GB", "UK": "GB"}
        return list(dict.fromkeys(aliases.get(v.strip().upper(), v.strip().upper()) for v in values if v.strip()))


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    country: str | None = None
    region: str | None = None
    age: int | None = Field(default=None, ge=0, le=120)
    verified: bool = False
    fields: dict[str, str] = Field(default_factory=dict)
    categories: dict[str, float] = Field(default_factory=lambda: {
        "electronics": 1.0, "computers": 1.0, "gpus": 1.0, "monitors": 1.0,
        "peripherals": 0.9, "storage": 0.9, "networking": 0.8, "audio": 0.8,
        "gaming": 0.8, "home": 0.5,
    })
    keywords: list[str] = Field(default_factory=list)
    negative_keywords: list[str] = Field(default_factory=list)
    min_useful_value: float = Field(default=0, ge=0, allow_inf_nan=False)
    include_unknown_odds: bool = True

    @field_validator("country")
    @classmethod
    def normalize_country(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return Candidate.normalize_countries([value])[0] if value.strip() else None

    @field_validator("categories")
    @classmethod
    def valid_weights(cls, value: dict[str, float]) -> dict[str, float]:
        import math
        if any(not math.isfinite(weight) or not 0 <= weight <= 1 for weight in value.values()):
            raise ValueError("Category preferences must be finite weights between zero and one")
        return {key.casefold(): weight for key, weight in value.items()}
