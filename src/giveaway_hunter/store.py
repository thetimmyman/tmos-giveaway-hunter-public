"""Transactional authority for opportunities, review reservations and receipts.

All devices use one database. Optimistic versions and row locks make the entry
reservation durable; a browser timeout cannot release it or trigger a retry.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
from cryptography.fernet import Fernet
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .extraction import canonical_url, dedup_key
from .models import Candidate, Profile
from .polling import normalise_error_type, normalise_result, poll_summary
from .ranking import rank
from .screening import assess
from .timing import next_review_at


class Conflict(ValueError):
    pass


class Missing(KeyError):
    pass


# The overview needs one timestamp, never submission evidence or a query per row.
_CANDIDATE_READ = """
    SELECT c.*, confirmed.last_submission FROM gh_candidates c
    LEFT JOIN (
        SELECT candidate_id, max(coalesce(submitted_at, reserved_at)) AS last_submission
        FROM gh_submissions WHERE state='confirmed' GROUP BY candidate_id
    ) confirmed ON confirmed.candidate_id=c.id AND c.state='confirmed'
"""

TRANSITIONS = {
    "discovered": {"shortlisted", "rejected", "expired"},
    "shortlisted": {"rejected", "expired"},
    "prepared": {"awaiting-human", "shortlisted", "rejected", "expired"},
    "awaiting-human": {"submitted-unconfirmed", "shortlisted", "expired"},
    "submitted-unconfirmed": {"confirmed", "won", "expired"},
    "confirmed": {"won", "expired"},
    "won": {"claim-pending", "received"},
    "claim-pending": {"received"},
    "rejected": {"discovered"},
    "expired": {"won"},
    "received": set(),
}


def utcnow():
    return datetime.now(timezone.utc)


# The two-int advisory namespace is separate from the existing hashed draw/dedup locks.
_IDENTITY_LOCK = (749106402, 1)
_SOURCE_ID = re.compile(r"[A-Za-z0-9_-]{1,100}\Z")


class Store:
    def __init__(self, url, profile_key):
        self.url = url
        self.profile_key = profile_key
        self.cipher = Fernet(profile_key.encode())

    @contextmanager
    def connect(self):
        with psycopg.connect(self.url, row_factory=dict_row) as db:
            yield db

    def migrate(self):
        with self.connect() as db:
            db.execute("SELECT pg_advisory_xact_lock(749106401)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS gh_profile (
                    id int PRIMARY KEY CHECK (id=1), data jsonb NOT NULL,
                    private_fields text NOT NULL, version int NOT NULL DEFAULT 1);
                CREATE TABLE IF NOT EXISTS gh_candidates (
                    id text PRIMARY KEY, dedup_key text NOT NULL UNIQUE,
                    data jsonb NOT NULL, state text NOT NULL DEFAULT 'discovered',
                    version int NOT NULL DEFAULT 1, prepared_profile_version int,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    updated_at timestamptz NOT NULL DEFAULT now());
                CREATE TABLE IF NOT EXISTS gh_events (
                    seq bigserial PRIMARY KEY, candidate_id text,
                    kind text NOT NULL, detail jsonb NOT NULL,
                    actor text NOT NULL, created_at timestamptz NOT NULL DEFAULT now());
                CREATE TABLE IF NOT EXISTS gh_submissions (
                    id text PRIMARY KEY, candidate_id text NOT NULL REFERENCES gh_candidates(id),
                    state text NOT NULL, reserved_at timestamptz NOT NULL DEFAULT now(),
                    submitted_at timestamptz, confirmed_at timestamptz,
                    evidence text NOT NULL DEFAULT '', minutes numeric NOT NULL DEFAULT 0);
                CREATE UNIQUE INDEX IF NOT EXISTS gh_one_pending ON gh_submissions(candidate_id)
                    WHERE state IN ('reserved','submitted-unconfirmed');
                CREATE TABLE IF NOT EXISTS gh_sources (
                    id text PRIMARY KEY, url text NOT NULL UNIQUE, name text NOT NULL,
                    approved boolean NOT NULL DEFAULT false, enabled boolean NOT NULL DEFAULT true,
                    last_polled timestamptz, last_error text,
                    created_at timestamptz NOT NULL DEFAULT now());
                ALTER TABLE gh_sources ADD COLUMN IF NOT EXISTS policy_notes text NOT NULL DEFAULT '';
                CREATE TABLE IF NOT EXISTS gh_receipts (
                    id text PRIMARY KEY, candidate_id text NOT NULL REFERENCES gh_candidates(id),
                    message_id text NOT NULL UNIQUE, sender_domain text NOT NULL,
                    kind text NOT NULL, subject text NOT NULL, verified boolean NOT NULL DEFAULT false,
                    created_at timestamptz NOT NULL DEFAULT now());
                CREATE TABLE IF NOT EXISTS gh_worker (
                    id int PRIMARY KEY CHECK(id=1), updated_at timestamptz NOT NULL, detail jsonb NOT NULL);
                CREATE TABLE IF NOT EXISTS gh_notifications (
                    id int PRIMARY KEY CHECK(id=1), last_seq bigint NOT NULL DEFAULT 0,
                    last_digest timestamptz);
                INSERT INTO gh_notifications(id) VALUES(1) ON CONFLICT DO NOTHING;
            """)
            db.execute("INSERT INTO gh_profile (id,data,private_fields) VALUES (1,%s,%s) ON CONFLICT DO NOTHING",
                       (Jsonb(Profile().model_dump(mode="json", exclude={"fields"})),
                        self.cipher.encrypt(b"{}").decode()))

    def _event(self, db, cid, kind, detail, actor):
        db.execute("INSERT INTO gh_events(candidate_id,kind,detail,actor) VALUES(%s,%s,%s,%s)",
                   (cid, kind, Jsonb(detail), str(actor)[:100]))

    def _profile(self, db):
        import json
        # Shared lock serializes prepare/submit with edits to profile verification.
        r = db.execute("SELECT * FROM gh_profile WHERE id=1 FOR SHARE").fetchone()
        fields = json.loads(self.cipher.decrypt(r["private_fields"].encode()))
        return Profile.model_validate(r["data"] | {"fields": fields}), r["version"]

    def public_profile(self):
        with self.connect() as db:
            p, version = self._profile(db)
            return p.model_dump(mode="json", exclude={"fields"}) | {
                "fields": {}, "available_fields": sorted(p.fields), "version": version}

    def save_profile(self, data, actor="operator", *, version=None):
        import json
        with self.connect() as db:
            r = db.execute("SELECT * FROM gh_profile WHERE id=1 FOR UPDATE").fetchone()
            if version is not None and version != r["version"]:
                raise Conflict("Your profile changed on another device. Refresh before saving.")
            old_fields = json.loads(self.cipher.decrypt(r["private_fields"].encode()))
            supplied_fields = data.get("fields")
            fields = old_fields if not supplied_fields else {**old_fields, **supplied_fields}
            fields = {k: v for k, v in fields.items() if v}
            clean = {k: v for k, v in data.items() if k in Profile.model_fields and k != "fields"}
            p = Profile.model_validate(r["data"] | clean | {"fields": fields})
            db.execute("UPDATE gh_profile SET data=%s,private_fields=%s,version=version+1 WHERE id=1",
                       (Jsonb(p.model_dump(mode="json", exclude={"fields"})),
                        self.cipher.encrypt(json.dumps(p.fields).encode()).decode()))
            self._event(db, None, "profile.updated", {"changed": sorted(clean),
                        "available_fields": sorted(fields)}, actor)
        return self.public_profile()

    def _row(self, db, cid, version=None):
        r = db.execute("SELECT * FROM gh_candidates WHERE id=%s FOR UPDATE", (cid,)).fetchone()
        if not r:
            raise Missing(cid)
        if version is not None and r["version"] != version:
            raise Conflict("This opportunity changed on another device. Refresh before continuing.")
        return r

    def _record(self, row, profile, profile_version, now=None):
        c = Candidate.model_validate(row["data"])
        now = now or utcnow()
        assessment = assess(c, profile, now)
        priority = rank(c, profile, now=now, state=row["state"], review_hold=assessment["review_hold"])
        return {k: row[k] for k in ("id", "state", "version", "created_at", "updated_at")} | {
            "candidate": c.model_dump(mode="json"), "assessment": assessment, "ranking": priority,
            "next_review_at": next_review_at(c, row.get("last_submission")),
            "profile_version": profile_version, "prepared_profile_version": row["prepared_profile_version"]}

    def get(self, cid):
        with self.connect() as db:
            p, pv = self._profile(db)
            r = db.execute(_CANDIDATE_READ + " WHERE c.id=%s", (cid,)).fetchone()
            if not r:
                raise Missing(cid)
            return self._record(r, p, pv)

    def list_candidates(self):
        with self.connect() as db:
            p, pv = self._profile(db)
            rows = db.execute(_CANDIDATE_READ + " ORDER BY c.updated_at DESC, c.id LIMIT 1000").fetchall()
            now = utcnow()
            records = [self._record(r, p, pv, now) for r in rows]
        return sorted(records, key=lambda r: r["ranking"]["score"], reverse=True)

    def submitted_mail_targets(self, sender_domain):
        """Match submitted history independently of the bounded discovery dashboard."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT c.id,c.state,c.data FROM gh_candidates c WHERE c.state IN "
                "('submitted-unconfirmed','confirmed','won','claim-pending','expired') "
                "AND c.data->'sponsor_verified'='true'::jsonb "
                "AND lower(c.data->>'sponsor_domain')=%s "
                "AND EXISTS(SELECT 1 FROM gh_submissions s WHERE s.candidate_id=c.id "
                "AND s.submitted_at IS NOT NULL) ORDER BY c.id",
                (sender_domain.lower(),)).fetchall()
        # Mail matching needs public giveaway facts, never decrypted profile fields.
        return [{"id": row["id"], "state": row["state"], "candidate": row["data"]} for row in rows]

    def _require_current_poll(self, db, sid, poll_id):
        """Refuse writes from an attempt that was superseded, completed, disabled or reapproved."""
        source = self._source_row(db, sid)
        if not source["approved"] or not source["enabled"]:
            raise Conflict("This source is disabled or unapproved.")
        started = self._latest_poll(db, sid)
        if not started or started["detail"].get("poll_id") != poll_id:
            raise Conflict("Source poll attempt is no longer current.")
        if source["_approval_seq"] is None or started["seq"] <= source["_approval_seq"]:
            raise Conflict("Source poll attempt predates its current approval.")
        if self._poll_completed(db, sid, poll_id, started["seq"]):
            raise Conflict("Source poll attempt is already completed.")

    def source_poll_current(self, sid, poll_id):
        """Raise Conflict unless this poll attempt still holds the source's current approval."""
        with self.connect() as db:
            self._require_current_poll(db, sid, poll_id)

    def ingest(self, candidate, actor="operator", *, poll=None):
        c = Candidate.model_validate(candidate)
        key = dedup_key(c)
        with self.connect() as db:
            if poll is not None:
                # The source row lock serializes this write with reapproval and disabling.
                self._require_current_poll(db, *poll)
            self._identity_lock(db)
            # A transaction advisory lock also covers two simultaneous first insertions.
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))
            old = db.execute("SELECT * FROM gh_candidates WHERE dedup_key=%s FOR UPDATE", (key,)).fetchone()
            self._hold_search_collision(db, c)
            if old:
                merged = Candidate.model_validate(old["data"])
                merged.source_urls = sorted(set(merged.source_urls + c.source_urls))
                db.execute("UPDATE gh_candidates SET data=%s WHERE id=%s",
                           (Jsonb(merged.model_dump(mode="json")), old["id"]))
                cid = old["id"]
                self._event(db, cid, "candidate.source-seen", {"sources": merged.source_urls}, actor)
            else:
                cid = str(uuid4())
                db.execute("INSERT INTO gh_candidates(id,dedup_key,data) VALUES(%s,%s,%s)",
                           (cid, key, Jsonb(c.model_dump(mode="json"))))
                self._event(db, cid, "candidate.discovered", {"url": c.url}, actor)
        return self.get(cid)

    def update(self, cid, data, version, actor="operator"):
        with self.connect() as db:
            self._identity_lock(db)
            r = self._row(db, cid, version)
            if r["state"] not in {"discovered", "shortlisted", "prepared", "rejected"}:
                raise Conflict("Rules cannot change during a reserved or submitted entry.")
            c = Candidate.model_validate(r["data"] | data)
            self._hold_search_collision(db, c, exclude_id=cid)
            try:
                db.execute("UPDATE gh_candidates SET data=%s,dedup_key=%s,state='discovered',"
                           "version=version+1,prepared_profile_version=NULL,updated_at=now() WHERE id=%s",
                           (Jsonb(c.model_dump(mode="json")), dedup_key(c), cid))
            except psycopg.errors.UniqueViolation as e:
                raise Conflict("Those rules identify an existing opportunity; use its record.") from e
            self._event(db, cid, "candidate.updated", {"changed": sorted(data)}, actor)
        return self.get(cid)

    @staticmethod
    def _identity_lock(db):
        db.execute("SELECT pg_advisory_xact_lock(%s,%s)", _IDENTITY_LOCK)

    @staticmethod
    def _references(candidate):
        return {canonical_url(value) for value in (candidate.url, candidate.rules_url) if value}

    def _reference_matches(self, db, candidate, *, search_only=False, exclude_id=None):
        """Bound a conservative SQL superset, then compare exact canonical references."""
        from urllib.parse import urlsplit

        refs = self._references(candidate)
        terms, params = [], []
        for ref in sorted(refs):
            target = urlsplit(ref)
            for column in ("url", "rules_url"):
                terms.append(f"(strpos(lower(COALESCE(c.data->>'{column}','')), %s)>0 "
                             f"AND strpos(COALESCE(c.data->>'{column}',''), %s)>0)")
                params.extend((target.hostname.lower(), target.path or "/"))
        metadata = """EXISTS(SELECT 1 FROM gh_events e WHERE e.candidate_id=c.id
                      AND e.kind='candidate.discovered' AND e.detail->>'source_kind'='ody-search')"""
        where = "(" + " OR ".join(terms) + ")"
        if search_only:
            where += " AND " + metadata
        if exclude_id is not None:
            where += " AND c.id!=%s"
            params.append(exclude_id)
        rows = db.execute("SELECT c.id,c.data->>'url' AS url,c.data->>'rules_url' AS rules_url "
                          "FROM gh_candidates c WHERE " + where + " ORDER BY c.id LIMIT 1001", params).fetchall()
        if len(rows) > 1000:
            return None
        matches = []
        for row in rows:
            try:
                aliases = {canonical_url(row[key]) for key in ("url", "rules_url") if row[key]}
            except (ValueError, TypeError):
                # A malformed possible match cannot establish a unique reference.
                return None
            if refs & aliases:
                matches.append(row["id"])
        return matches

    def _hold_search_collision(self, db, candidate, exclude_id=None):
        matches = self._reference_matches(db, candidate, search_only=True, exclude_id=exclude_id)
        if matches is not None:
            if not matches:
                return
            # The common identity lock already protects this pairwise identity read.
            rows = db.execute("SELECT data,version FROM gh_candidates WHERE id=ANY(%s)", (matches,)).fetchall()
            try:
                if len(rows) == len(matches) and all(row["version"] > 1 and self._distinct_verified_draws(
                        candidate, Candidate.model_validate(row["data"])) for row in rows):
                    return
            except (ValueError, TypeError):
                pass
        raise Conflict("A search metadata reference needs explicit versioned review before another intake.")

    @staticmethod
    def _distinct_verified_draws(candidate, existing):
        """Manual rich records may identify separate official draws under generic rules."""
        pair = (candidate, existing)
        return (all(c.sponsor_verified and c.rules_verified and c.sponsor.strip() and c.sponsor_domain
                    and c.rules_url and c.rules_text.strip() and c.draw_id and c.draw_id.strip() for c in pair)
                and candidate.sponsor_domain == existing.sponsor_domain
                and canonical_url(candidate.rules_url) == canonical_url(existing.rules_url)
                and candidate.draw_id.strip() != existing.draw_id.strip())

    def ingest_search_metadata(self, candidates, sourceid, pollid):
        """Admit one bounded atomic metadata batch; holds never modify an existing record."""
        if type(candidates) is not list or len(candidates) > 30:
            raise ValueError("Search metadata batch must contain at most30 candidates")
        if not all(isinstance(value, str) and _SOURCE_ID.fullmatch(value) for value in (sourceid, pollid)):
            raise ValueError("Invalid search source or poll identity")
        clean = [Candidate.model_validate(candidate) for candidate in candidates]
        for candidate in clean:
            if (candidate.rules_verified or candidate.sponsor_verified or candidate.prefill_allowed
                    or candidate.rules_url is not None or candidate.rules_text):
                raise Conflict("Search metadata cannot verify or supply fetched official rules.")
        outcomes, created = [], 0
        with self.connect() as db:
            self._identity_lock(db)
            source = self._source_row(db, sourceid)
            if not source["approved"] or not source["enabled"] or source["kind"] != "ody-search":
                raise Conflict("Search source is disabled, unapproved or has invalid configuration.")
            started = self._latest_poll(db, sourceid)
            if not started or started["detail"].get("poll_id") != pollid:
                raise Conflict("Source poll attempt is no longer current.")
            if source["_approval_seq"] is None or started["seq"] <= source["_approval_seq"]:
                raise Conflict("Source poll attempt predates its current approval.")
            if self._poll_completed(db, sourceid, pollid, started["seq"]):
                raise Conflict("Source poll attempt is already completed.")
            if db.execute("SELECT seq FROM gh_events WHERE candidate_id IS NULL "
                          "AND kind='source.search.batch' AND detail->>'id'=%s "
                          "AND detail->>'poll_id'=%s LIMIT 1", (sourceid, pollid)).fetchone():
                raise Conflict("Search metadata batch is already committed for this attempt.")
            for candidate in clean:
                result = {"created": 0, "duplicate_held": 0, "ambiguous": 0, "skipped_cap": 0,
                          "id": None, "reason": ""}
                matches = self._reference_matches(db, candidate)
                if matches is None or len(matches) > 1:
                    result.update(ambiguous=1, reason="reference-scan-cap" if matches is None else "multiple-references")
                elif matches:
                    result.update(duplicate_held=1, id=matches[0], reason="reference-exists")
                elif created >= 10:
                    result.update(skipped_cap=1, reason="new-row-cap")
                else:
                    cid = str(uuid4())
                    db.execute("INSERT INTO gh_candidates(id,dedup_key,data) VALUES(%s,%s,%s)",
                               (cid, dedup_key(candidate), Jsonb(candidate.model_dump(mode="json"))))
                    self._event(db, cid, "candidate.discovered", {
                        "url": candidate.url, "source_kind": "ody-search", "source_id": sourceid,
                        "poll_id": pollid,
                    }, "approved-search")
                    created += 1
                    result.update(created=1, id=cid, reason="created")
                outcomes.append(result)
            self._event(db, None, "source.search.batch", {
                "id": sourceid, "poll_id": pollid,
                **{key: sum(outcome[key] for outcome in outcomes)
                   for key in ("created", "duplicate_held", "ambiguous", "skipped_cap")},
            }, "approved-search")
        return outcomes

    def _eligible(self, candidate, profile):
        result = assess(candidate, profile)
        if result["blocked"] or result["eligibility"] != "eligible":
            raise Conflict("Review required: " + "; ".join(result["reasons"] + result["flags"]))

    def _cooldown(self, db, cid, c):
        # Two directory URLs can describe one draw. Serialize the entire verified
        # sponsor/rules identity, then refuse unresolved aliases across records.
        from .extraction import canonical_url
        group = c.sponsor_domain.casefold() + "|" + canonical_url(c.rules_url)
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,1))", (group,))
        others = db.execute("SELECT c.id,c.data FROM gh_candidates c WHERE c.id!=%s "
                            "AND EXISTS(SELECT 1 FROM gh_submissions s WHERE s.candidate_id=c.id "
                            "AND s.state!='cancelled')", (cid,)).fetchall()
        for other in others:
            oc = Candidate.model_validate(other["data"])
            if oc.sponsor_domain.casefold() != c.sponsor_domain.casefold() or not oc.rules_url:
                continue
            if canonical_url(oc.rules_url) != canonical_url(c.rules_url):
                continue
            same_draw = c.draw_id and oc.draw_id and c.draw_id == oc.draw_id
            ambiguous = (not c.draw_id or not oc.draw_id) and c.deadline == oc.deadline
            if same_draw or ambiguous:
                raise Conflict("Possible duplicate draw already has an entry: use opportunity " + other["id"] +
                               " or verify distinct official draw IDs before preparing another.")
        last = db.execute("SELECT * FROM gh_submissions WHERE candidate_id=%s AND state!='cancelled' "
                          "ORDER BY reserved_at DESC LIMIT 1", (cid,)).fetchone()
        if not last:
            return
        if last["state"] in {"reserved", "submitted-unconfirmed"}:
            raise Conflict("An entry is pending or ambiguous. Confirm its outcome before any retry.")
        stamp = last["submitted_at"] or last["reserved_at"]
        now = utcnow()
        if c.entry_frequency == "single":
            raise Conflict("Official single-entry limit already reached.")
        if c.entry_frequency == "calendar-day":
            if not c.entry_timezone:
                raise Conflict("Official calendar-day timezone is unknown; re-entry is blocked.")
            tz = ZoneInfo(c.entry_timezone)
            if stamp.astimezone(tz).date() >= now.astimezone(tz).date():
                raise Conflict("Official calendar-day entry limit has not reset.")
        else:
            delay = timedelta(days=7) if c.entry_frequency == "weekly" else timedelta(hours=24)
            if now < stamp + delay:
                raise Conflict("Official entry cooldown ends at " + (stamp + delay).isoformat())

    def prepare(self, cid, version, actor="operator"):
        with self.connect() as db:
            p, pv = self._profile(db)
            r = self._row(db, cid, version)
            if r["state"] not in {"shortlisted", "confirmed"}:
                raise Conflict("Shortlist this opportunity before preparing an entry.")
            c = Candidate.model_validate(r["data"])
            self._eligible(c, p)
            self._cooldown(db, cid, c)
            db.execute("UPDATE gh_candidates SET state='prepared',version=version+1,"
                       "prepared_profile_version=%s,updated_at=now() WHERE id=%s", (pv, cid))
            self._event(db, cid, "entry.prepared", {"fields": c.personal_fields,
                        "profile_version": pv}, actor)
        return {"record": self.get(cid), "review": self.review(cid)}

    def review(self, cid):
        with self.connect() as db:
            p, pv = self._profile(db)
            r = db.execute("SELECT * FROM gh_candidates WHERE id=%s", (cid,)).fetchone()
            if not r:
                raise Missing(cid)
            if r["state"] not in {"prepared", "awaiting-human"} or r["prepared_profile_version"] != pv:
                raise Conflict("Prepare a fresh review after checking the rules and profile.")
            c = Candidate.model_validate(r["data"])
            self._eligible(c, p)
            permitted = {"name", "first_name", "last_name", "email", "city", "state", "zip", "country"}
            return {"candidate_id": cid, "candidate_version": r["version"], "profile_version": pv,
                    "url": c.url, "title": c.title, "sponsor": c.sponsor,
                    "deadline": c.deadline, "useful_value": c.useful_value,
                    "fields": {k: p.fields[k] for k in c.personal_fields if k in permitted and k in p.fields},
                    "required_actions": c.required_actions, "consents": c.consents,
                    "personal_fields": c.personal_fields, "prefill_allowed": c.prefill_allowed,
                    "warnings": ["You complete all challenges, consents and the final submission."] +
                                ([] if c.prefill_allowed else ["Rules do not permit prefill: enter fields manually."])}

    def transition(self, cid, state, version, evidence="", confirmed=False, actor="operator", minutes=0):
        if state not in TRANSITIONS:
            raise Conflict("Unknown lifecycle state.")
        with self.connect() as db:
            p, pv = self._profile(db)
            r = self._row(db, cid, version)
            if state not in TRANSITIONS[r["state"]]:
                raise Conflict(f"Cannot move {r['state']} to {state}.")
            c = Candidate.model_validate(r["data"])
            if state in {"shortlisted", "awaiting-human"}:
                self._eligible(c, p)
            if state == "awaiting-human":
                if r["prepared_profile_version"] != pv:
                    raise Conflict("Profile changed. Prepare a fresh review before handoff.")
                self._cooldown(db, cid, c)
                db.execute("INSERT INTO gh_submissions(id,candidate_id,state) VALUES(%s,%s,'reserved')",
                           (str(uuid4()), cid))
            if state in {"submitted-unconfirmed", "confirmed", "won", "claim-pending", "received"}:
                if not confirmed or not evidence.strip():
                    raise Conflict("Explicit operator confirmation and evidence are required.")
            if r["state"] == "awaiting-human" and state == "shortlisted":
                if not confirmed or not evidence.strip():
                    raise Conflict("Confirm no submission occurred before releasing this reservation.")
                db.execute("UPDATE gh_submissions SET state='cancelled',evidence=%s "
                           "WHERE candidate_id=%s AND state='reserved'", (evidence[:2000], cid))
            if state == "submitted-unconfirmed":
                # This records an observation, not permission for a new attempt.
                # A deadline/profile change after handoff must not hide an entry
                # the operator actually submitted.
                updated = db.execute("UPDATE gh_submissions SET state=%s,submitted_at=now(),evidence=%s,minutes=%s "
                           "WHERE candidate_id=%s AND state='reserved'",
                           (state, evidence[:2000], max(0, min(float(minutes), 1440)), cid))
                if updated.rowcount != 1:
                    raise Conflict("No pending reservation matches this observed submission.")
            if state in {"confirmed", "won"}:
                db.execute("UPDATE gh_submissions SET state='confirmed',confirmed_at=now() "
                           "WHERE candidate_id=%s AND state='submitted-unconfirmed'", (cid,))
            db.execute("UPDATE gh_candidates SET state=%s,version=version+1,updated_at=now() WHERE id=%s",
                       (state, cid))
            self._event(db, cid, "state.changed", {"from": r["state"], "to": state,
                        "evidence": evidence[:2000], "operator_confirmed": confirmed}, actor)
        return self.get(cid)

    def submissions(self, cid):
        with self.connect() as db:
            return db.execute("SELECT * FROM gh_submissions WHERE candidate_id=%s ORDER BY reserved_at", (cid,)).fetchall()

    def events(self, cid=None):
        with self.connect() as db:
            return db.execute("SELECT * FROM gh_events WHERE (%s::text IS NULL OR candidate_id=%s) "
                              "ORDER BY seq DESC LIMIT 500", (cid, cid)).fetchall()

    def metrics(self):
        with self.connect() as db:
            states = {r["state"]: r["n"] for r in db.execute(
                "SELECT state,count(*) n FROM gh_candidates GROUP BY state").fetchall()}
            sub = db.execute("SELECT count(*) FILTER (WHERE state='confirmed') confirmed_entries,"
                             "coalesce(sum(minutes),0) minutes FROM gh_submissions").fetchone()
            value = db.execute("SELECT coalesce(sum((data->>'useful_value')::numeric),0) value "
                               "FROM gh_candidates WHERE state='received'").fetchone()["value"]
            source_ledger = db.execute("SELECT unnest(ARRAY(SELECT jsonb_array_elements_text(data->'source_urls'))) source,"
                                      "count(*) opportunities,count(*) FILTER(WHERE state IN "
                                      "('won','claim-pending','received')) recorded_wins "
                                      "FROM gh_candidates GROUP BY source ORDER BY opportunities DESC").fetchall()
            return {"states": states, "total": sum(states.values()), **sub, "source_ledger": source_ledger,
                    "wins": sum(states.get(s, 0) for s in ("won", "claim-pending", "received")),
                    "useful_value_received": value,
                    "note": "Recorded outcomes only; no success probability inferred from this sample."}

    def sources(self):
        with self.connect() as db:
            rows = db.execute("""
                SELECT source.*, approval.detail AS approval_detail, approval.seq AS approval_seq,
                       started.seq AS poll_start_seq,
                       started.created_at AS poll_started_at, started.detail AS poll_started_detail,
                       completed.seq AS poll_end_seq,
                       completed.created_at AS poll_completed_at, completed.detail AS poll_completed_detail
                FROM gh_sources AS source
                LEFT JOIN LATERAL (
                    SELECT seq,detail FROM gh_events WHERE candidate_id IS NULL
                      AND kind='source.approved' AND detail->>'id'=source.id
                    ORDER BY seq DESC LIMIT 1
                ) AS approval ON true
                LEFT JOIN LATERAL (
                    SELECT seq,created_at,detail FROM gh_events
                    WHERE candidate_id IS NULL AND kind='source.poll.started' AND detail->>'id'=source.id
                    ORDER BY seq DESC LIMIT 1
                ) AS started ON true
                LEFT JOIN LATERAL (
                    SELECT seq,created_at,detail FROM gh_events
                    WHERE candidate_id IS NULL AND kind='source.poll.completed' AND detail->>'id'=source.id
                      AND detail->>'poll_id'=started.detail->>'poll_id' AND seq>started.seq
                    ORDER BY seq DESC LIMIT 1
                ) AS completed ON true
                ORDER BY source.name
            """).fetchall()
        for row in rows:
            row.update(self._source_descriptor(row, row.pop("approval_detail")))
            approval_seq = row.pop("approval_seq")
            start_seq = row.pop("poll_start_seq")
            end_seq = row.pop("poll_end_seq")
            started = {"created_at": row.pop("poll_started_at"), "detail": row.pop("poll_started_detail")}
            completed = {"created_at": row.pop("poll_completed_at"), "detail": row.pop("poll_completed_detail")}
            if approval_seq is None or (start_seq is not None and start_seq <= approval_seq):
                started = completed = None
            row["poll"] = poll_summary(row["last_polled"], started if start_seq is not None else None,
                                       completed if end_seq is not None else None)
        return rows

    @staticmethod
    def _source_descriptor(row, detail):
        """Approval evidence, never URL guessing, selects the polling adapter."""
        invalid = {"kind": "unknown", "configuration_error": "invalid-source-approval"}
        if (type(detail) is not dict or detail.get("id") != row["id"]
                or detail.get("url") != row["url"] or detail.get("policy_notes") != row["policy_notes"]):
            return invalid
        if detail.get("kind", "rss") == "rss":
            if not set(detail) <= {"id", "url", "policy_notes", "kind"}:
                return invalid
            # A stripped search descriptor must not become a legacy RSS approval.
            if Store._is_search_endpoint(row["url"]):
                return invalid
            return {"kind": "rss"}
        if detail.get("kind") != "ody-search":
            return invalid
        try:
            from .ody_search import approval_descriptor
            descriptor = approval_descriptor(row["url"], detail.get("provider"))
            expected = {"id": row["id"], "url": row["url"], "policy_notes": row["policy_notes"], **descriptor}
            if detail != expected:
                return invalid
        except Exception:
            return invalid
        return descriptor

    def _source_row(self, db, sid):
        row = db.execute("SELECT * FROM gh_sources WHERE id=%s FOR UPDATE", (sid,)).fetchone()
        if not row:
            raise Missing(sid)
        approval = db.execute("SELECT seq,detail FROM gh_events WHERE candidate_id IS NULL "
                              "AND kind='source.approved' AND detail->>'id'=%s ORDER BY seq DESC LIMIT 1",
                              (sid,)).fetchone()
        row.update(self._source_descriptor(row, approval["detail"] if approval else None))
        row["_approval_seq"] = approval["seq"] if approval else None
        return row

    @staticmethod
    def _latest_poll(db, sid):
        return db.execute("""
            SELECT seq,detail FROM gh_events
            WHERE candidate_id IS NULL AND kind='source.poll.started' AND detail->>'id'=%s
            ORDER BY seq DESC LIMIT 1
        """, (sid,)).fetchone()

    @staticmethod
    def _poll_completed(db, sid, poll_id, start_seq):
        return db.execute("""
            SELECT seq FROM gh_events
            WHERE candidate_id IS NULL AND kind='source.poll.completed' AND detail->>'id'=%s
              AND detail->>'poll_id'=%s AND seq>%s LIMIT 1
        """, (sid, poll_id, start_seq)).fetchone()

    @staticmethod
    def _is_search_endpoint(url):
        """RSS aliases cannot bypass exact typed search approval."""
        import os
        from urllib.parse import urlsplit

        def identity(value):
            try:
                parts = urlsplit(value)
                scheme = parts.scheme.lower()
                if scheme not in {"http", "https"} or not parts.hostname:
                    return None
                host = parts.hostname.rstrip(".").encode("idna").decode("ascii").lower()
                return scheme, host, parts.port or (443 if scheme == "https" else 80), parts.path or "/"
            except (TypeError, ValueError, UnicodeError):
                return None

        configured = identity(os.getenv("GH_ODY_SEARCH_URL"))
        return configured is not None and identity(url) == configured

    @staticmethod
    def _source_approval(url, approved, policy_notes, kind, provider, query_set_sha256):
        if approved is not True:
            raise Conflict("Review the source's access policy and explicitly approve it before adding.")
        if not policy_notes.strip():
            raise Conflict("Record the terms URL or permission basis for approving this feed.")
        if kind == "ody-search":
            try:
                from .ody_search import approval_descriptor
                descriptor = approval_descriptor(url, provider)
            except Exception:
                raise Conflict("Invalid metadata-search source configuration.") from None
            if query_set_sha256 != descriptor["query_set_sha256"]:
                raise Conflict("Explicit search query-set approval hash is required.")
        elif kind == "rss" and provider is None and query_set_sha256 is None:
            from .ingestion import public_url
            url = public_url(url)
            descriptor = {"kind": "rss"}
            if Store._is_search_endpoint(url):
                raise Conflict("The search endpoint requires explicit search-source approval.")
        else:
            raise Conflict("Unsupported source kind or configuration.")
        return url, descriptor

    def add_source(self, url, name, approved, actor="operator", policy_notes="", *,
                   kind="rss", provider=None, query_set_sha256=None):
        url, descriptor = self._source_approval(url, approved, policy_notes, kind, provider, query_set_sha256)
        with self.connect() as db:
            sid = str(uuid4())
            try:
                db.execute("INSERT INTO gh_sources(id,url,name,approved,enabled,policy_notes) "
                           "VALUES(%s,%s,%s,true,%s,%s)",
                           (sid, url, name[:200], kind == "rss", policy_notes[:2000]))
            except psycopg.errors.UniqueViolation as e:
                raise Conflict("This source is already configured.") from e
            self._event(db, None, "source.approved", {
                "id": sid, "url": url, "policy_notes": policy_notes[:2000], **descriptor,
            }, actor)
        return next(s for s in self.sources() if s["id"] == sid)

    def reapprove_source(self, sid, url, name, approved, actor="operator", policy_notes="", *,
                         kind="rss", provider=None, query_set_sha256=None):
        url, descriptor = self._source_approval(url, approved, policy_notes, kind, provider, query_set_sha256)
        with self.connect() as db:
            source = self._source_row(db, sid)
            if url != source["url"]:
                raise Conflict("A changed endpoint requires a new source; disable the previous source.")
            db.execute("UPDATE gh_sources SET name=%s,approved=true,enabled=false,policy_notes=%s WHERE id=%s",
                       (name[:200], policy_notes[:2000], sid))
            self._event(db, None, "source.approved", {
                "id": sid, "url": url, "policy_notes": policy_notes[:2000], **descriptor,
            }, actor)
        return next(source for source in self.sources() if source["id"] == sid)

    def set_source_enabled(self, sid, enabled, actor="operator"):
        if type(enabled) is not bool:
            raise ValueError("enabled must be true or false")
        with self.connect() as db:
            source = self._source_row(db, sid)
            if enabled and (not source["approved"] or source["kind"] not in {"rss", "ody-search"}):
                raise Conflict("Reapprove the source's current configuration before enabling it.")
            db.execute("UPDATE gh_sources SET enabled=%s WHERE id=%s", (enabled, sid))
            self._event(db, None, "source.enabled", {"id": sid, "enabled": enabled}, actor)
        return {"ok": True}

    def source_poll_start(self, sid, trigger="manual"):
        if not isinstance(trigger, str) or trigger not in {"manual", "worker"}:
            raise ValueError("Invalid source poll trigger")
        with self.connect() as db:
            r = self._source_row(db, sid)
            if not r["approved"] or not r["enabled"] or r["kind"] not in {"rss", "ody-search"}:
                raise Conflict("This source is disabled or unapproved.")
            if r["last_polled"] and utcnow() - r["last_polled"] < timedelta(minutes=15):
                raise Conflict("Source poll cooldown: wait at least 15 minutes between requests.")
            poll_id = str(uuid4())
            db.execute("UPDATE gh_sources SET last_polled=now(),last_error=NULL WHERE id=%s", (sid,))
            self._event(db, None, "source.poll.started", {"id": sid, "poll_id": poll_id, "trigger": trigger},
                        "worker" if trigger == "worker" else "operator")
            return r | {"_poll_id": poll_id}

    def source_poll_end(self, sid, poll_id, *, result=None, error_type=None):
        if (result is None) == (error_type is None):
            raise ValueError("Supply a poll result or an error type")
        clean = normalise_result(result) if result is not None else None
        if result is not None and result.get("source_id", sid) != sid:
            raise ValueError("Poll result does not match its source")
        error_type = normalise_error_type(error_type) if error_type is not None else None
        with self.connect() as db:
            source = self._source_row(db, sid)
            if clean is not None:
                if source["kind"] == "ody-search":
                    if (clean.get("kind") != "ody-search" or any(clean.get(key) != source.get(key)
                            for key in ("provider", "query_set_version", "query_set_sha256"))):
                        raise ValueError("Poll result does not match its approved search configuration")
                elif source["kind"] != "rss" or clean.get("kind") == "ody-search":
                    raise ValueError("Poll result does not match its source kind")
            started = self._latest_poll(db, sid)
            if not started or started["detail"].get("poll_id") != poll_id:
                raise Conflict("Source poll attempt is no longer current.")
            if clean is not None and (source["_approval_seq"] is None or started["seq"] <= source["_approval_seq"]):
                raise Conflict("Source poll attempt predates its current approval.")
            completed = self._poll_completed(db, sid, poll_id, started["seq"])
            if completed:
                raise Conflict("Source poll attempt is already completed.")
            if clean is not None and clean.get("kind") == "ody-search":
                batches = db.execute("SELECT detail FROM gh_events WHERE candidate_id IS NULL "
                                     "AND kind='source.search.batch' AND detail->>'id'=%s "
                                     "AND detail->>'poll_id'=%s AND seq>%s LIMIT 2",
                                     (sid, poll_id, started["seq"])).fetchall()
                counts = ("created", "duplicate_held", "ambiguous", "skipped_cap")
                if len(batches) != 1 or any(type(batches[0]["detail"].get(key)) is not int
                        or batches[0]["detail"][key] != clean[key] for key in counts):
                    raise ValueError("Search completion counts lack matching committed batch evidence")
            db.execute("UPDATE gh_sources SET last_error=%s WHERE id=%s", (error_type, sid))
            self._event(db, None, "source.poll.completed", {
                "id": sid, "poll_id": poll_id, "status": "succeeded" if clean is not None else "failed",
                "result": clean, "error_type": error_type,
            }, "worker" if started["detail"].get("trigger") == "worker" else "operator")

    def receipt(self, cid, message_id, sender_domain, kind, subject, actor="mailbox"):
        # Incoming mail is only a review signal. It cannot transition, authenticate
        # a sponsor, or cause any link/document/account interaction.
        with self.connect() as db:
            r = self._row(db, cid)
            c = Candidate.model_validate(r["data"])
            if sender_domain.lower() != c.sponsor_domain.lower() or not c.sponsor_verified:
                raise Conflict("Sender does not match the manually verified sponsor domain.")
            if r["state"] not in {"submitted-unconfirmed", "confirmed", "won", "claim-pending", "expired"}:
                raise Conflict("Receipt has no matching submitted entry.")
            submitted = db.execute("SELECT 1 FROM gh_submissions WHERE candidate_id=%s "
                                   "AND submitted_at IS NOT NULL LIMIT 1", (cid,)).fetchone()
            if not submitted:
                raise Conflict("Receipt has no matching submitted entry.")
            rid = str(uuid4())
            result = db.execute("INSERT INTO gh_receipts(id,candidate_id,message_id,sender_domain,kind,subject) "
                                "VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(message_id) DO NOTHING RETURNING id",
                                (rid, cid, message_id[:300], sender_domain, kind, subject[:300])).fetchone()
            if result:
                self._event(db, cid, "receipt.needs-review", {"receipt_id": rid, "kind": kind,
                            "sender_domain": sender_domain, "verified": False}, actor)
            return {"matched": True, "new": bool(result), "needs_human_review": True}

    def receipts(self):
        with self.connect() as db:
            return db.execute("SELECT * FROM gh_receipts ORDER BY created_at DESC LIMIT 200").fetchall()

    def expire(self):
        with self.connect() as db:
            # Ambiguous entries retain the reservation. Expiry is never a retry.
            rows = db.execute("SELECT * FROM gh_candidates WHERE state IN ('discovered','shortlisted',"
                              "'prepared','confirmed') FOR UPDATE").fetchall()
            for r in rows:
                c = Candidate.model_validate(r["data"])
                if c.deadline and c.deadline <= utcnow():
                    db.execute("UPDATE gh_candidates SET state='expired',version=version+1,updated_at=now() WHERE id=%s",
                               (r["id"],))
                    self._event(db, r["id"], "state.changed", {"from": r["state"], "to": "expired",
                                "evidence": "Official recorded deadline passed"}, "worker")

    def heartbeat(self, detail):
        with self.connect() as db:
            db.execute("INSERT INTO gh_worker VALUES(1,now(),%s) ON CONFLICT(id) DO UPDATE SET "
                       "updated_at=now(),detail=excluded.detail", (Jsonb(detail),))

    def health(self):
        with self.connect() as db:
            db.execute("SELECT 1")
            worker = db.execute("SELECT updated_at,detail FROM gh_worker WHERE id=1").fetchone()
            return {"database": "ok", "worker": worker,
                    "worker_healthy": bool(worker and utcnow() - worker["updated_at"] < timedelta(minutes=5))}
