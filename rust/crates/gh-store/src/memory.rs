//! Offline in-memory implementation of `Store` with full transactional semantics.

use std::collections::{BTreeMap, BTreeSet, HashMap};

use chrono::{DateTime, Duration, Utc};
use gh_core::{
    assess, dedup_key, is_possible_draw_alias, next_review_at, rank, Candidate, EntryFrequency,
    Profile,
};
use jiff::tz::TimeZone;
use jiff::Timestamp;
use uuid::Uuid;

use crate::error::StoreError;
use crate::traits::{
    CandidateRecord, EventRecord, Heartbeat, LifecycleState, Metrics, PublicProfile, ReviewCard,
    SourceRecord, Store, Submission, SubmissionState, TransitionRequest,
};

const PERMITTED_PREFILL_FIELDS: &[&str] = &[
    "name",
    "first_name",
    "last_name",
    "email",
    "city",
    "state",
    "zip",
    "country",
];

#[derive(Debug, Clone)]
struct CandidateRow {
    id: String,
    dedup_key: String,
    candidate: Candidate,
    state: LifecycleState,
    version: u64,
    prepared_profile_version: Option<u64>,
    created_at: DateTime<Utc>,
    updated_at: DateTime<Utc>,
}

#[derive(Debug, Default)]
pub struct InMemoryStore {
    profile: Profile,
    profile_version: u64,
    candidates: HashMap<String, CandidateRow>,
    dedup_index: HashMap<String, String>,
    submissions: Vec<Submission>,
    events: Vec<EventRecord>,
    sources: HashMap<String, SourceRecord>,
    heartbeat: Option<Heartbeat>,
    next_seq: u64,
}

impl InMemoryStore {
    pub fn new() -> Self {
        Self {
            profile: Profile::default(),
            profile_version: 1,
            candidates: HashMap::new(),
            dedup_index: HashMap::new(),
            submissions: Vec::new(),
            events: Vec::new(),
            sources: HashMap::new(),
            heartbeat: None,
            next_seq: 1,
        }
    }

    fn record_event(
        &mut self,
        candidate_id: Option<&str>,
        kind: &str,
        detail: serde_json::Value,
        actor: &str,
        now: DateTime<Utc>,
    ) {
        let seq = self.next_seq;
        self.next_seq += 1;
        let actor_truncated: String = actor.chars().take(100).collect();
        self.events.push(EventRecord {
            seq,
            candidate_id: candidate_id.map(str::to_string),
            kind: kind.to_string(),
            detail,
            actor: actor_truncated,
            created_at: now,
        });
    }

    fn last_confirmed_submission(&self, cid: &str) -> Option<DateTime<Utc>> {
        self.submissions
            .iter()
            .filter(|s| s.candidate_id == cid && s.state == SubmissionState::Confirmed)
            .map(|s| s.submitted_at.unwrap_or(s.reserved_at))
            .max()
    }

    fn build_record(&self, row: &CandidateRow, now: DateTime<Utc>) -> CandidateRecord {
        let assessment = assess(&row.candidate, &self.profile, now);
        let ranking = rank(
            &row.candidate,
            &self.profile,
            now,
            row.state.as_str(),
            assessment.review_hold.as_deref(),
        );
        let last_sub = if row.state == LifecycleState::Confirmed {
            self.last_confirmed_submission(&row.id)
        } else {
            None
        };
        CandidateRecord {
            id: row.id.clone(),
            state: row.state,
            version: row.version,
            created_at: row.created_at,
            updated_at: row.updated_at,
            candidate: row.candidate.clone(),
            assessment,
            ranking,
            next_review_at: next_review_at(&row.candidate, last_sub),
            profile_version: self.profile_version,
            prepared_profile_version: row.prepared_profile_version,
        }
    }

    fn check_eligible(&self, candidate: &Candidate, now: DateTime<Utc>) -> Result<(), StoreError> {
        let result = assess(candidate, &self.profile, now);
        if result.blocked || result.eligibility != "eligible" {
            let mut items = result.reasons;
            items.extend(result.flags);
            return Err(StoreError::conflict(format!(
                "Review required: {}",
                items.join("; ")
            )));
        }
        Ok(())
    }

    fn check_cooldown(
        &self,
        cid: &str,
        candidate: &Candidate,
        now: DateTime<Utc>,
    ) -> Result<(), StoreError> {
        // Cross-record draw alias protection.
        for (other_id, other_row) in &self.candidates {
            if other_id == cid {
                continue;
            }
            let has_active_sub = self.submissions.iter().any(|s| {
                s.candidate_id == *other_id && s.state != SubmissionState::Cancelled
            });
            if !has_active_sub {
                continue;
            }
            if is_possible_draw_alias(candidate, &other_row.candidate) {
                return Err(StoreError::conflict(format!(
                    "Possible duplicate draw already has an entry: use opportunity {} or verify distinct official draw IDs before preparing another.",
                    other_id
                )));
            }
        }

        let last = self
            .submissions
            .iter()
            .filter(|s| s.candidate_id == cid && s.state != SubmissionState::Cancelled)
            .max_by_key(|s| s.reserved_at);
        let Some(last) = last else {
            return Ok(());
        };
        if matches!(
            last.state,
            SubmissionState::Reserved | SubmissionState::SubmittedUnconfirmed
        ) {
            return Err(StoreError::conflict(
                "An entry is pending or ambiguous. Confirm its outcome before any retry.",
            ));
        }

        let stamp = last.submitted_at.unwrap_or(last.reserved_at);
        match candidate.entry_frequency {
            EntryFrequency::Single => {
                Err(StoreError::conflict("Official single-entry limit already reached."))
            }
            EntryFrequency::CalendarDay => {
                let tz_name = candidate.entry_timezone.as_deref().ok_or_else(|| {
                    StoreError::conflict(
                        "Official calendar-day timezone is unknown; re-entry is blocked.",
                    )
                })?;
                let tz = TimeZone::get(tz_name).map_err(|_| {
                    StoreError::conflict(
                        "Official calendar-day timezone is unknown; re-entry is blocked.",
                    )
                })?;
                let stamp_ts =
                    Timestamp::new(stamp.timestamp(), stamp.timestamp_subsec_nanos() as i32)
                        .map_err(|_| StoreError::conflict("Invalid submission timestamp."))?;
                let now_ts = Timestamp::new(now.timestamp(), now.timestamp_subsec_nanos() as i32)
                    .map_err(|_| StoreError::conflict("Invalid current timestamp."))?;
                if stamp_ts.to_zoned(tz.clone()).date() >= now_ts.to_zoned(tz).date() {
                    return Err(StoreError::conflict(
                        "Official calendar-day entry limit has not reset.",
                    ));
                }
                Ok(())
            }
            EntryFrequency::Weekly => {
                let end = stamp + Duration::days(7);
                if now < end {
                    return Err(StoreError::conflict(format!(
                        "Official entry cooldown ends at {}",
                        end.to_rfc3339()
                    )));
                }
                Ok(())
            }
            EntryFrequency::Rolling24h => {
                let end = stamp + Duration::hours(24);
                if now < end {
                    return Err(StoreError::conflict(format!(
                        "Official entry cooldown ends at {}",
                        end.to_rfc3339()
                    )));
                }
                Ok(())
            }
        }
    }
}

impl Store for InMemoryStore {
    fn public_profile(&self) -> Result<PublicProfile, StoreError> {
        let mut redacted = self.profile.clone();
        let available_fields: Vec<String> = redacted.fields.keys().cloned().collect();
        redacted.fields.clear();
        Ok(PublicProfile {
            profile: redacted,
            available_fields,
            version: self.profile_version,
        })
    }

    fn save_profile(
        &mut self,
        mut profile: Profile,
        actor: &str,
        expected_version: Option<u64>,
    ) -> Result<PublicProfile, StoreError> {
        if let Some(v) = expected_version {
            if v != self.profile_version {
                return Err(StoreError::conflict(
                    "Your profile changed on another device. Refresh before saving.",
                ));
            }
        }
        // Preserve existing private fields when empty/omitted; drop empty values.
        let mut merged_fields = self.profile.fields.clone();
        if !profile.fields.is_empty() {
            for (k, v) in profile.fields {
                if v.is_empty() {
                    merged_fields.remove(&k);
                } else {
                    merged_fields.insert(k, v);
                }
            }
        }
        profile.fields = merged_fields;
        let validated = profile.validated()?;
        let available_fields: Vec<String> = validated.fields.keys().cloned().collect();
        self.profile = validated;
        self.profile_version += 1;
        self.record_event(
            None,
            "profile.updated",
            serde_json::json!({ "available_fields": available_fields }),
            actor,
            Utc::now(),
        );
        self.public_profile()
    }

    fn get(&self, id: &str, now: DateTime<Utc>) -> Result<CandidateRecord, StoreError> {
        let row = self
            .candidates
            .get(id)
            .ok_or_else(|| StoreError::missing(id))?;
        Ok(self.build_record(row, now))
    }

    fn list_candidates(&self, now: DateTime<Utc>) -> Result<Vec<CandidateRecord>, StoreError> {
        let mut rows: Vec<&CandidateRow> = self.candidates.values().collect();
        rows.sort_by(|a, b| b.updated_at.cmp(&a.updated_at).then_with(|| a.id.cmp(&b.id)));
        rows.truncate(1000);
        let mut records: Vec<CandidateRecord> =
            rows.into_iter().map(|r| self.build_record(r, now)).collect();
        records.sort_by(|a, b| {
            b.ranking
                .score
                .partial_cmp(&a.ranking.score)
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        Ok(records)
    }

    fn ingest(
        &mut self,
        candidate: Candidate,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError> {
        let c = candidate.validated()?;
        let key = dedup_key(&c)?;
        if let Some(existing_id) = self.dedup_index.get(&key).cloned() {
            let merged_sources = {
                let row = self
                    .candidates
                    .get_mut(&existing_id)
                    .ok_or_else(|| StoreError::missing(&existing_id))?;
                let mut set: BTreeSet<String> =
                    row.candidate.source_urls.iter().cloned().collect();
                for s in &c.source_urls {
                    set.insert(s.clone());
                }
                row.candidate.source_urls = set.into_iter().collect();
                row.candidate.source_urls.clone()
            };
            self.record_event(
                Some(&existing_id),
                "candidate.source-seen",
                serde_json::json!({ "sources": merged_sources }),
                actor,
                now,
            );
            return self.get(&existing_id, now);
        }

        let id = Uuid::new_v4().to_string();
        let url = c.url.clone();
        let row = CandidateRow {
            id: id.clone(),
            dedup_key: key.clone(),
            candidate: c,
            state: LifecycleState::Discovered,
            version: 1,
            prepared_profile_version: None,
            created_at: now,
            updated_at: now,
        };
        self.dedup_index.insert(key, id.clone());
        self.candidates.insert(id.clone(), row);
        self.record_event(
            Some(&id),
            "candidate.discovered",
            serde_json::json!({ "url": url }),
            actor,
            now,
        );
        self.get(&id, now)
    }

    fn update(
        &mut self,
        id: &str,
        updated: Candidate,
        expected_version: u64,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError> {
        let existing = self
            .candidates
            .get(id)
            .ok_or_else(|| StoreError::missing(id))?;
        if existing.version != expected_version {
            return Err(StoreError::conflict(
                "This opportunity changed on another device. Refresh before continuing.",
            ));
        }
        if !matches!(
            existing.state,
            LifecycleState::Discovered
                | LifecycleState::Shortlisted
                | LifecycleState::Prepared
                | LifecycleState::Rejected
        ) {
            return Err(StoreError::conflict(
                "Rules cannot change during a reserved or submitted entry.",
            ));
        }

        let validated = updated.validated()?;
        let new_key = dedup_key(&validated)?;
        if let Some(other_id) = self.dedup_index.get(&new_key) {
            if other_id != id {
                return Err(StoreError::conflict(
                    "Those rules identify an existing opportunity; use its record.",
                ));
            }
        }

        let old_key = existing.dedup_key.clone();
        if old_key != new_key {
            self.dedup_index.remove(&old_key);
            self.dedup_index.insert(new_key.clone(), id.to_string());
        }
        let row = self.candidates.get_mut(id).unwrap();
        row.candidate = validated;
        row.dedup_key = new_key;
        row.state = LifecycleState::Discovered;
        row.version += 1;
        row.prepared_profile_version = None;
        row.updated_at = now;

        self.record_event(
            Some(id),
            "candidate.updated",
            serde_json::json!({}),
            actor,
            now,
        );
        self.get(id, now)
    }

    fn prepare(
        &mut self,
        id: &str,
        expected_version: u64,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<(CandidateRecord, ReviewCard), StoreError> {
        let row = self
            .candidates
            .get(id)
            .ok_or_else(|| StoreError::missing(id))?;
        if row.version != expected_version {
            return Err(StoreError::conflict(
                "This opportunity changed on another device. Refresh before continuing.",
            ));
        }
        if !matches!(
            row.state,
            LifecycleState::Shortlisted | LifecycleState::Confirmed
        ) {
            return Err(StoreError::conflict(
                "Shortlist this opportunity before preparing an entry.",
            ));
        }
        let candidate = row.candidate.clone();
        self.check_eligible(&candidate, now)?;
        self.check_cooldown(id, &candidate, now)?;

        let pv = self.profile_version;
        let fields = candidate.personal_fields.clone();
        let row_mut = self.candidates.get_mut(id).unwrap();
        row_mut.state = LifecycleState::Prepared;
        row_mut.version += 1;
        row_mut.prepared_profile_version = Some(pv);
        row_mut.updated_at = now;

        self.record_event(
            Some(id),
            "entry.prepared",
            serde_json::json!({ "fields": fields, "profile_version": pv }),
            actor,
            now,
        );
        let record = self.get(id, now)?;
        let card = self.review(id, now)?;
        Ok((record, card))
    }

    fn review(&self, id: &str, now: DateTime<Utc>) -> Result<ReviewCard, StoreError> {
        let row = self
            .candidates
            .get(id)
            .ok_or_else(|| StoreError::missing(id))?;
        if !matches!(
            row.state,
            LifecycleState::Prepared | LifecycleState::AwaitingHuman
        ) || row.prepared_profile_version != Some(self.profile_version)
        {
            return Err(StoreError::conflict(
                "Prepare a fresh review after checking the rules and profile.",
            ));
        }
        self.check_eligible(&row.candidate, now)?;

        let mut fields = BTreeMap::new();
        for key in &row.candidate.personal_fields {
            if PERMITTED_PREFILL_FIELDS.contains(&key.as_str()) {
                if let Some(val) = self.profile.fields.get(key) {
                    fields.insert(key.clone(), val.clone());
                }
            }
        }
        let mut warnings = vec![
            "You complete all challenges, consents and the final submission.".to_string(),
        ];
        if !row.candidate.prefill_allowed {
            warnings.push("Rules do not permit prefill: enter fields manually.".to_string());
        }
        Ok(ReviewCard {
            candidate_id: id.to_string(),
            candidate_version: row.version,
            profile_version: self.profile_version,
            url: row.candidate.url.clone(),
            title: row.candidate.title.clone(),
            sponsor: row.candidate.sponsor.clone(),
            deadline: row.candidate.deadline,
            useful_value: row.candidate.useful_value,
            fields,
            required_actions: row.candidate.required_actions.clone(),
            consents: row.candidate.consents.clone(),
            personal_fields: row.candidate.personal_fields.clone(),
            prefill_allowed: row.candidate.prefill_allowed,
            warnings,
        })
    }

    fn transition(
        &mut self,
        id: &str,
        req: TransitionRequest,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError> {
        let row = self
            .candidates
            .get(id)
            .ok_or_else(|| StoreError::missing(id))?;
        if row.version != req.version {
            return Err(StoreError::conflict(
                "This opportunity changed on another device. Refresh before continuing.",
            ));
        }
        if !row.state.can_transition_to(req.state) {
            return Err(StoreError::conflict(format!(
                "Cannot move {} to {}.",
                row.state.as_str(),
                req.state.as_str()
            )));
        }
        let from_state = row.state;
        let prepared_pv = row.prepared_profile_version;
        let candidate = row.candidate.clone();

        if matches!(
            req.state,
            LifecycleState::Shortlisted | LifecycleState::AwaitingHuman
        ) {
            self.check_eligible(&candidate, now)?;
        }
        if req.state == LifecycleState::AwaitingHuman {
            if prepared_pv != Some(self.profile_version) {
                return Err(StoreError::conflict(
                    "Profile changed. Prepare a fresh review before handoff.",
                ));
            }
            self.check_cooldown(id, &candidate, now)?;
        }
        if matches!(
            req.state,
            LifecycleState::SubmittedUnconfirmed
                | LifecycleState::Confirmed
                | LifecycleState::Won
                | LifecycleState::ClaimPending
                | LifecycleState::Received
        ) && (!req.confirmed || req.evidence.trim().is_empty())
        {
            return Err(StoreError::conflict(
                "Explicit operator confirmation and evidence are required.",
            ));
        }
        if from_state == LifecycleState::AwaitingHuman
            && req.state == LifecycleState::Shortlisted
            && (!req.confirmed || req.evidence.trim().is_empty())
        {
            return Err(StoreError::conflict(
                "Confirm no submission occurred before releasing this reservation.",
            ));
        }

        let evidence_truncated: String = req.evidence.chars().take(2000).collect();

        if req.state == LifecycleState::AwaitingHuman {
            self.submissions.push(Submission {
                id: Uuid::new_v4().to_string(),
                candidate_id: id.to_string(),
                state: SubmissionState::Reserved,
                reserved_at: now,
                submitted_at: None,
                confirmed_at: None,
                evidence: String::new(),
                minutes: 0.0,
            });
        }
        if from_state == LifecycleState::AwaitingHuman && req.state == LifecycleState::Shortlisted {
            if let Some(sub) = self
                .submissions
                .iter_mut()
                .find(|s| s.candidate_id == id && s.state == SubmissionState::Reserved)
            {
                sub.state = SubmissionState::Cancelled;
                sub.evidence = evidence_truncated.clone();
            }
        }
        if req.state == LifecycleState::SubmittedUnconfirmed {
            let sub = self
                .submissions
                .iter_mut()
                .find(|s| s.candidate_id == id && s.state == SubmissionState::Reserved)
                .ok_or_else(|| {
                    StoreError::conflict(
                        "No pending reservation matches this observed submission.",
                    )
                })?;
            sub.state = SubmissionState::SubmittedUnconfirmed;
            sub.submitted_at = Some(now);
            sub.evidence = evidence_truncated.clone();
            sub.minutes = req.minutes.clamp(0.0, 1440.0);
        }
        if matches!(req.state, LifecycleState::Confirmed | LifecycleState::Won) {
            if let Some(sub) = self.submissions.iter_mut().find(|s| {
                s.candidate_id == id && s.state == SubmissionState::SubmittedUnconfirmed
            }) {
                sub.state = SubmissionState::Confirmed;
                sub.confirmed_at = Some(now);
            }
        }

        let row_mut = self.candidates.get_mut(id).unwrap();
        row_mut.state = req.state;
        row_mut.version += 1;
        row_mut.updated_at = now;

        self.record_event(
            Some(id),
            "state.changed",
            serde_json::json!({
                "from": from_state.as_str(),
                "to": req.state.as_str(),
                "evidence": evidence_truncated,
                "operator_confirmed": req.confirmed,
            }),
            &req.actor,
            now,
        );
        self.get(id, now)
    }

    fn submissions(&self, candidate_id: &str) -> Result<Vec<Submission>, StoreError> {
        let mut out: Vec<Submission> = self
            .submissions
            .iter()
            .filter(|s| s.candidate_id == candidate_id)
            .cloned()
            .collect();
        out.sort_by_key(|s| s.reserved_at);
        Ok(out)
    }

    fn events(&self, candidate_id: Option<&str>) -> Result<Vec<EventRecord>, StoreError> {
        let mut out: Vec<EventRecord> = self
            .events
            .iter()
            .filter(|e| candidate_id.is_none() || e.candidate_id.as_deref() == candidate_id)
            .cloned()
            .collect();
        out.sort_by_key(|a| std::cmp::Reverse(a.seq));
        out.truncate(500);
        Ok(out)
    }

    fn metrics(&self) -> Result<Metrics, StoreError> {
        let mut states: BTreeMap<String, usize> = BTreeMap::new();
        let mut useful_value_received = 0.0;
        for row in self.candidates.values() {
            *states.entry(row.state.as_str().to_string()).or_insert(0) += 1;
            if row.state == LifecycleState::Received {
                useful_value_received += row.candidate.useful_value.unwrap_or(0.0);
            }
        }
        let total = self.candidates.len();
        let confirmed_entries = self
            .submissions
            .iter()
            .filter(|s| s.state == SubmissionState::Confirmed)
            .count();
        let minutes: f64 = self.submissions.iter().map(|s| s.minutes).sum();
        let wins = states.get("won").copied().unwrap_or(0)
            + states.get("claim-pending").copied().unwrap_or(0)
            + states.get("received").copied().unwrap_or(0);
        Ok(Metrics {
            states,
            total,
            confirmed_entries,
            minutes,
            wins,
            useful_value_received,
            note: "Recorded outcomes only; no success probability inferred from this sample."
                .to_string(),
        })
    }

    fn sources(&self) -> Result<Vec<SourceRecord>, StoreError> {
        let mut list: Vec<SourceRecord> = self.sources.values().cloned().collect();
        list.sort_by(|a, b| a.name.cmp(&b.name));
        Ok(list)
    }

    fn add_source(&mut self, source: SourceRecord) -> Result<(), StoreError> {
        self.sources.insert(source.id.clone(), source);
        Ok(())
    }

    fn set_source_enabled(
        &mut self,
        source_id: &str,
        enabled: bool,
        actor: &str,
    ) -> Result<(), StoreError> {
        let src = self
            .sources
            .get_mut(source_id)
            .ok_or_else(|| StoreError::missing(source_id))?;
        if enabled && !src.approved {
            return Err(StoreError::conflict(
                "Reapprove the source's current configuration before enabling it.",
            ));
        }
        src.enabled = enabled;
        self.record_event(
            None,
            "source.enabled",
            serde_json::json!({ "id": source_id, "enabled": enabled }),
            actor,
            Utc::now(),
        );
        Ok(())
    }

    fn mark_source_polled(
        &mut self,
        source_id: &str,
        now: DateTime<Utc>,
    ) -> Result<(), StoreError> {
        let src = self
            .sources
            .get_mut(source_id)
            .ok_or_else(|| StoreError::missing(source_id))?;
        src.last_polled = Some(now);
        Ok(())
    }

    fn expire(&mut self, now: DateTime<Utc>) -> Result<usize, StoreError> {
        let expired_ids: Vec<String> = self
            .candidates
            .values()
            .filter(|r| {
                matches!(
                    r.state,
                    LifecycleState::Discovered
                        | LifecycleState::Shortlisted
                        | LifecycleState::Prepared
                        | LifecycleState::AwaitingHuman
                        | LifecycleState::SubmittedUnconfirmed
                        | LifecycleState::Confirmed
                ) && r.candidate.deadline.is_some_and(|dl| dl <= now)
            })
            .map(|r| r.id.clone())
            .collect();

        let count = expired_ids.len();
        for id in expired_ids {
            if let Some(row) = self.candidates.get_mut(&id) {
                let from = row.state;
                row.state = LifecycleState::Expired;
                row.version += 1;
                row.updated_at = now;
                self.record_event(
                    Some(&id),
                    "state.changed",
                    serde_json::json!({
                        "from": from.as_str(),
                        "to": "expired",
                        "evidence": "deadline elapsed",
                        "operator_confirmed": false,
                    }),
                    "worker",
                    now,
                );
            }
        }
        Ok(count)
    }

    fn heartbeat(
        &mut self,
        detail: serde_json::Value,
        now: DateTime<Utc>,
    ) -> Result<(), StoreError> {
        self.heartbeat = Some(Heartbeat {
            updated_at: now,
            detail,
        });
        Ok(())
    }

    fn latest_heartbeat(&self) -> Option<Heartbeat> {
        self.heartbeat.clone()
    }
}
