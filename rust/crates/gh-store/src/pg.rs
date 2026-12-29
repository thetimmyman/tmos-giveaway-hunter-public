//! Real `sqlx` PostgreSQL implementation of the TMOS Giveaway Hunter ledger.
//!
//! Uses runtime `sqlx::query` / `sqlx::query_as` (no compile-time DB macros) and
//! matches the exact PostgreSQL schema and transactional invariants of `store.py`.

use std::collections::{BTreeMap, BTreeSet};

use chrono::{DateTime, Duration, Utc};
use gh_core::{
    assess, canonical_url, dedup_key, is_possible_draw_alias, next_review_at, rank, Candidate,
    EntryFrequency, Profile,
};
use jiff::tz::TimeZone;
use jiff::Timestamp;
use sqlx::postgres::PgPoolOptions;
use sqlx::{PgPool, Postgres, Row, Transaction};
use uuid::Uuid;

use crate::error::StoreError;
use crate::fernet::FernetCipher;
use crate::traits::{
    CandidateRecord, EventRecord, HealthStatus, Heartbeat, LifecycleState, Metrics, PublicProfile,
    ReceiptRecord, ReviewCard, SourceRecord, Store, Submission, SubmissionState, TransitionRequest,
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

const MIGRATION_STATEMENTS: &[&str] = &[
    "CREATE TABLE IF NOT EXISTS gh_profile (
        id int PRIMARY KEY CHECK (id=1),
        data jsonb NOT NULL,
        private_fields text NOT NULL,
        version int NOT NULL DEFAULT 1
    )",
    "CREATE TABLE IF NOT EXISTS gh_candidates (
        id text PRIMARY KEY,
        dedup_key text NOT NULL UNIQUE,
        data jsonb NOT NULL,
        state text NOT NULL DEFAULT 'discovered',
        version int NOT NULL DEFAULT 1,
        prepared_profile_version int,
        created_at timestamptz NOT NULL DEFAULT now(),
        updated_at timestamptz NOT NULL DEFAULT now()
    )",
    "CREATE TABLE IF NOT EXISTS gh_events (
        seq bigserial PRIMARY KEY,
        candidate_id text,
        kind text NOT NULL,
        detail jsonb NOT NULL,
        actor text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    )",
    "CREATE TABLE IF NOT EXISTS gh_submissions (
        id text PRIMARY KEY,
        candidate_id text NOT NULL REFERENCES gh_candidates(id),
        state text NOT NULL,
        reserved_at timestamptz NOT NULL DEFAULT now(),
        submitted_at timestamptz,
        confirmed_at timestamptz,
        evidence text NOT NULL DEFAULT '',
        minutes numeric NOT NULL DEFAULT 0
    )",
    "CREATE UNIQUE INDEX IF NOT EXISTS gh_one_pending ON gh_submissions(candidate_id)
        WHERE state IN ('reserved','submitted-unconfirmed')",
    "CREATE TABLE IF NOT EXISTS gh_sources (
        id text PRIMARY KEY,
        url text NOT NULL UNIQUE,
        name text NOT NULL,
        approved boolean NOT NULL DEFAULT false,
        enabled boolean NOT NULL DEFAULT true,
        last_polled timestamptz,
        last_error text,
        created_at timestamptz NOT NULL DEFAULT now()
    )",
    "ALTER TABLE gh_sources ADD COLUMN IF NOT EXISTS policy_notes text NOT NULL DEFAULT ''",
    "CREATE TABLE IF NOT EXISTS gh_receipts (
        id text PRIMARY KEY,
        candidate_id text NOT NULL REFERENCES gh_candidates(id),
        message_id text NOT NULL UNIQUE,
        sender_domain text NOT NULL,
        kind text NOT NULL,
        subject text NOT NULL,
        verified boolean NOT NULL DEFAULT false,
        created_at timestamptz NOT NULL DEFAULT now()
    )",
    "CREATE TABLE IF NOT EXISTS gh_worker (
        id int PRIMARY KEY CHECK(id=1),
        updated_at timestamptz NOT NULL,
        detail jsonb NOT NULL
    )",
    "CREATE TABLE IF NOT EXISTS gh_notifications (
        id int PRIMARY KEY CHECK(id=1),
        last_seq bigint NOT NULL DEFAULT 0,
        last_digest timestamptz
    )",
    "INSERT INTO gh_notifications(id) VALUES(1) ON CONFLICT DO NOTHING",
];

const CANDIDATE_READ_SQL: &str = "
    SELECT c.id, c.dedup_key, c.data, c.state, c.version, c.prepared_profile_version,
           c.created_at, c.updated_at, confirmed.last_submission
    FROM gh_candidates c
    LEFT JOIN (
        SELECT candidate_id, max(coalesce(submitted_at, reserved_at)) AS last_submission
        FROM gh_submissions WHERE state='confirmed' GROUP BY candidate_id
    ) confirmed ON confirmed.candidate_id=c.id AND c.state='confirmed'
";

#[derive(Debug, Clone)]
pub struct NotificationCursor {
    pub last_seq: u64,
    pub last_digest: Option<DateTime<Utc>>,
}

#[derive(Debug, Clone)]
pub struct PgStore {
    pool: PgPool,
    cipher: FernetCipher,
}

impl PgStore {
    pub async fn connect(database_url: &str, profile_key: &str) -> Result<Self, StoreError> {
        let cipher = FernetCipher::from_key(profile_key)?;
        let pool = PgPoolOptions::new()
            .max_connections(10)
            .connect(database_url)
            .await?;
        Ok(Self { pool, cipher })
    }

    pub fn from_pool(pool: PgPool, profile_key: &str) -> Result<Self, StoreError> {
        let cipher = FernetCipher::from_key(profile_key)?;
        Ok(Self { pool, cipher })
    }

    pub fn pool(&self) -> &PgPool {
        &self.pool
    }

    /// Apply idempotent schema migrations matching `src/giveaway_hunter/store.py::Store.migrate`.
    pub async fn migrate(&self) -> Result<(), StoreError> {
        let mut tx = self.pool.begin().await?;
        sqlx::query("SELECT pg_advisory_xact_lock(749106401)")
            .execute(&mut *tx)
            .await?;
        for stmt in MIGRATION_STATEMENTS {
            sqlx::query(stmt).execute(&mut *tx).await?;
        }

        let default_profile = Profile::default();
        let mut public_json = serde_json::to_value(&default_profile)
            .map_err(|e| StoreError::database(e.to_string()))?;
        if let Some(obj) = public_json.as_object_mut() {
            obj.remove("fields");
        }
        let encrypted_empty = self.cipher.encrypt(b"{}")?;
        sqlx::query(
            "INSERT INTO gh_profile (id, data, private_fields) VALUES (1, $1, $2) ON CONFLICT DO NOTHING",
        )
        .bind(sqlx::types::Json(public_json))
        .bind(encrypted_empty)
        .execute(&mut *tx)
        .await?;

        tx.commit().await?;
        Ok(())
    }

    async fn record_event(
        tx: &mut Transaction<'_, Postgres>,
        candidate_id: Option<&str>,
        kind: &str,
        detail: serde_json::Value,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<(), StoreError> {
        let actor_truncated: String = actor.chars().take(100).collect();
        sqlx::query(
            "INSERT INTO gh_events (candidate_id, kind, detail, actor, created_at) VALUES ($1, $2, $3, $4, $5)",
        )
        .bind(candidate_id)
        .bind(kind)
        .bind(sqlx::types::Json(detail))
        .bind(actor_truncated)
        .bind(now)
        .execute(&mut **tx)
        .await?;
        Ok(())
    }

    async fn load_profile_tx(
        &self,
        tx: &mut Transaction<'_, Postgres>,
        for_update: bool,
    ) -> Result<(Profile, u64), StoreError> {
        let sql = if for_update {
            "SELECT data, private_fields, version FROM gh_profile WHERE id=1 FOR UPDATE"
        } else {
            "SELECT data, private_fields, version FROM gh_profile WHERE id=1 FOR SHARE"
        };
        let row = sqlx::query(sql).fetch_one(&mut **tx).await?;
        let data: sqlx::types::Json<serde_json::Value> = row.try_get("data")?;
        let private_fields: String = row.try_get("private_fields")?;
        let version: i32 = row.try_get("version")?;

        let decrypted = self.cipher.decrypt(&private_fields)?;
        let fields: BTreeMap<String, String> = serde_json::from_slice(&decrypted)
            .map_err(|e| StoreError::database(format!("Decode private_fields: {e}")))?;

        let mut merged = data.0;
        if let Some(obj) = merged.as_object_mut() {
            obj.insert(
                "fields".to_string(),
                serde_json::to_value(fields)
                    .map_err(|e| StoreError::database(e.to_string()))?,
            );
        }
        let profile: Profile = serde_json::from_value(merged)
            .map_err(|e| StoreError::database(format!("Decode profile: {e}")))?;
        Ok((profile, version.max(1) as u64))
    }

    fn build_record(
        row: &sqlx::postgres::PgRow,
        profile: &Profile,
        profile_version: u64,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError> {
        let id: String = row.try_get("id")?;
        let state_str: String = row.try_get("state")?;
        let state = LifecycleState::from_str_opt(&state_str)
            .ok_or_else(|| StoreError::database(format!("Unknown state: {state_str}")))?;
        let version: i32 = row.try_get("version")?;
        let prepared_pv: Option<i32> = row.try_get("prepared_profile_version")?;
        let created_at: DateTime<Utc> = row.try_get("created_at")?;
        let updated_at: DateTime<Utc> = row.try_get("updated_at")?;
        let data: sqlx::types::Json<Candidate> = row.try_get("data")?;
        let last_submission: Option<DateTime<Utc>> = row.try_get("last_submission")?;

        let candidate = data.0;
        let assessment = assess(&candidate, profile, now);
        let ranking = rank(
            &candidate,
            profile,
            now,
            state.as_str(),
            assessment.review_hold.as_deref(),
        );
        Ok(CandidateRecord {
            id,
            state,
            version: version.max(1) as u64,
            created_at,
            updated_at,
            next_review_at: next_review_at(&candidate, last_submission),
            candidate,
            assessment,
            ranking,
            profile_version,
            prepared_profile_version: prepared_pv.map(|v| v.max(1) as u64),
        })
    }

    fn check_eligible(
        profile: &Profile,
        candidate: &Candidate,
        now: DateTime<Utc>,
    ) -> Result<(), StoreError> {
        let result = assess(candidate, profile, now);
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

    async fn check_cooldown_tx(
        tx: &mut Transaction<'_, Postgres>,
        cid: &str,
        candidate: &Candidate,
        now: DateTime<Utc>,
    ) -> Result<(), StoreError> {
        if let Some(rules_url) = candidate.rules_url.as_deref() {
            if let Ok(canon) = canonical_url(rules_url) {
                let group = format!("{}|{}", candidate.sponsor_domain.to_lowercase(), canon);
                sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended($1, 1))")
                    .bind(group)
                    .execute(&mut **tx)
                    .await?;
            }
        }

        let others = sqlx::query(
            "SELECT c.id, c.data FROM gh_candidates c WHERE c.id != $1
             AND EXISTS(SELECT 1 FROM gh_submissions s WHERE s.candidate_id = c.id AND s.state != 'cancelled')",
        )
        .bind(cid)
        .fetch_all(&mut **tx)
        .await?;

        for other in others {
            let other_id: String = other.try_get("id")?;
            let other_data: sqlx::types::Json<Candidate> = other.try_get("data")?;
            if is_possible_draw_alias(candidate, &other_data.0) {
                return Err(StoreError::conflict(format!(
                    "Possible duplicate draw already has an entry: use opportunity {} or verify distinct official draw IDs before preparing another.",
                    other_id
                )));
            }
        }

        let last = sqlx::query(
            "SELECT state, reserved_at, submitted_at FROM gh_submissions
             WHERE candidate_id = $1 AND state != 'cancelled'
             ORDER BY reserved_at DESC LIMIT 1",
        )
        .bind(cid)
        .fetch_optional(&mut **tx)
        .await?;

        let Some(last) = last else {
            return Ok(());
        };
        let state_str: String = last.try_get("state")?;
        if matches!(state_str.as_str(), "reserved" | "submitted-unconfirmed") {
            return Err(StoreError::conflict(
                "An entry is pending or ambiguous. Confirm its outcome before any retry.",
            ));
        }

        let reserved_at: DateTime<Utc> = last.try_get("reserved_at")?;
        let submitted_at: Option<DateTime<Utc>> = last.try_get("submitted_at")?;
        let stamp = submitted_at.unwrap_or(reserved_at);

        match candidate.entry_frequency {
            EntryFrequency::Single => Err(StoreError::conflict(
                "Official single-entry limit already reached.",
            )),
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

    pub async fn public_profile_async(&self) -> Result<PublicProfile, StoreError> {
        let mut tx = self.pool.begin().await?;
        let (mut profile, version) = self.load_profile_tx(&mut tx, false).await?;
        tx.commit().await?;
        let available_fields: Vec<String> = profile.fields.keys().cloned().collect();
        profile.fields.clear();
        Ok(PublicProfile {
            profile,
            available_fields,
            version,
        })
    }

    pub async fn save_profile_async(
        &self,
        mut profile: Profile,
        actor: &str,
        expected_version: Option<u64>,
    ) -> Result<PublicProfile, StoreError> {
        let mut tx = self.pool.begin().await?;
        let (existing, current_version) = self.load_profile_tx(&mut tx, true).await?;
        if let Some(v) = expected_version {
            if v != current_version {
                return Err(StoreError::conflict(
                    "Your profile changed on another device. Refresh before saving.",
                ));
            }
        }

        let mut merged_fields = existing.fields;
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

        let fields_bytes = serde_json::to_vec(&validated.fields)
            .map_err(|e| StoreError::database(e.to_string()))?;
        let encrypted_fields = self.cipher.encrypt(&fields_bytes)?;

        let mut public_json = serde_json::to_value(&validated)
            .map_err(|e| StoreError::database(e.to_string()))?;
        if let Some(obj) = public_json.as_object_mut() {
            obj.remove("fields");
        }

        sqlx::query(
            "UPDATE gh_profile SET data = $1, private_fields = $2, version = version + 1 WHERE id = 1",
        )
        .bind(sqlx::types::Json(public_json))
        .bind(encrypted_fields)
        .execute(&mut *tx)
        .await?;

        Self::record_event(
            &mut tx,
            None,
            "profile.updated",
            serde_json::json!({ "available_fields": available_fields }),
            actor,
            Utc::now(),
        )
        .await?;

        tx.commit().await?;
        self.public_profile_async().await
    }

    pub async fn get_async(
        &self,
        id: &str,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError> {
        let mut tx = self.pool.begin().await?;
        let (profile, pv) = self.load_profile_tx(&mut tx, false).await?;
        let sql = format!("{CANDIDATE_READ_SQL} WHERE c.id = $1");
        let row = sqlx::query(&sql)
            .bind(id)
            .fetch_optional(&mut *tx)
            .await?
            .ok_or_else(|| StoreError::missing(id))?;
        tx.commit().await?;
        Self::build_record(&row, &profile, pv, now)
    }

    pub async fn list_candidates_async(
        &self,
        now: DateTime<Utc>,
    ) -> Result<Vec<CandidateRecord>, StoreError> {
        let mut tx = self.pool.begin().await?;
        let (profile, pv) = self.load_profile_tx(&mut tx, false).await?;
        let sql = format!("{CANDIDATE_READ_SQL} ORDER BY c.updated_at DESC, c.id LIMIT 1000");
        let rows = sqlx::query(&sql).fetch_all(&mut *tx).await?;
        tx.commit().await?;

        let mut records = Vec::with_capacity(rows.len());
        for row in &rows {
            records.push(Self::build_record(row, &profile, pv, now)?);
        }
        records.sort_by(|a, b| {
            b.ranking
                .score
                .partial_cmp(&a.ranking.score)
                .unwrap_or(std::cmp::Ordering::Equal)
        });
        Ok(records)
    }

    pub async fn ingest_async(
        &self,
        candidate: Candidate,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError> {
        let c = candidate.validated()?;
        let key = dedup_key(&c)?;
        let mut tx = self.pool.begin().await?;
        sqlx::query("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))")
            .bind(&key)
            .execute(&mut *tx)
            .await?;

        let existing =
            sqlx::query("SELECT id, data FROM gh_candidates WHERE dedup_key = $1 FOR UPDATE")
                .bind(&key)
                .fetch_optional(&mut *tx)
                .await?;

        let cid = if let Some(row) = existing {
            let existing_id: String = row.try_get("id")?;
            let mut merged: Candidate = row.try_get::<sqlx::types::Json<Candidate>, _>("data")?.0;
            let mut set: BTreeSet<String> = merged.source_urls.into_iter().collect();
            for s in &c.source_urls {
                set.insert(s.clone());
            }
            merged.source_urls = set.into_iter().collect();
            let merged_sources = merged.source_urls.clone();

            sqlx::query("UPDATE gh_candidates SET data = $1 WHERE id = $2")
                .bind(sqlx::types::Json(&merged))
                .bind(&existing_id)
                .execute(&mut *tx)
                .await?;

            Self::record_event(
                &mut tx,
                Some(&existing_id),
                "candidate.source-seen",
                serde_json::json!({ "sources": merged_sources }),
                actor,
                now,
            )
            .await?;
            existing_id
        } else {
            let new_id = Uuid::new_v4().to_string();
            let url = c.url.clone();
            sqlx::query(
                "INSERT INTO gh_candidates (id, dedup_key, data, state, version, created_at, updated_at)
                 VALUES ($1, $2, $3, 'discovered', 1, $4, $4)",
            )
            .bind(&new_id)
            .bind(&key)
            .bind(sqlx::types::Json(&c))
            .bind(now)
            .execute(&mut *tx)
            .await?;

            Self::record_event(
                &mut tx,
                Some(&new_id),
                "candidate.discovered",
                serde_json::json!({ "url": url }),
                actor,
                now,
            )
            .await?;
            new_id
        };

        tx.commit().await?;
        self.get_async(&cid, now).await
    }

    pub async fn update_async(
        &self,
        id: &str,
        updated: Candidate,
        expected_version: u64,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError> {
        let validated = updated.validated()?;
        let new_key = dedup_key(&validated)?;

        let mut tx = self.pool.begin().await?;
        let row = sqlx::query("SELECT state, version FROM gh_candidates WHERE id = $1 FOR UPDATE")
            .bind(id)
            .fetch_optional(&mut *tx)
            .await?
            .ok_or_else(|| StoreError::missing(id))?;

        let version: i32 = row.try_get("version")?;
        if version as u64 != expected_version {
            return Err(StoreError::conflict(
                "This opportunity changed on another device. Refresh before continuing.",
            ));
        }
        let state_str: String = row.try_get("state")?;
        if !matches!(
            state_str.as_str(),
            "discovered" | "shortlisted" | "prepared" | "rejected"
        ) {
            return Err(StoreError::conflict(
                "Rules cannot change during a reserved or submitted entry.",
            ));
        }

        let res = sqlx::query(
            "UPDATE gh_candidates
             SET data = $1, dedup_key = $2, state = 'discovered', version = version + 1,
                 prepared_profile_version = NULL, updated_at = $3
             WHERE id = $4",
        )
        .bind(sqlx::types::Json(&validated))
        .bind(&new_key)
        .bind(now)
        .bind(id)
        .execute(&mut *tx)
        .await;

        if let Err(err) = res {
            if let sqlx::Error::Database(ref db_err) = err {
                if db_err.code().as_deref() == Some("23505") {
                    return Err(StoreError::conflict(
                        "Those rules identify an existing opportunity; use its record.",
                    ));
                }
            }
            return Err(err.into());
        }

        Self::record_event(
            &mut tx,
            Some(id),
            "candidate.updated",
            serde_json::json!({}),
            actor,
            now,
        )
        .await?;
        tx.commit().await?;
        self.get_async(id, now).await
    }

    pub async fn prepare_async(
        &self,
        id: &str,
        expected_version: u64,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<(CandidateRecord, ReviewCard), StoreError> {
        let mut tx = self.pool.begin().await?;
        let (profile, pv) = self.load_profile_tx(&mut tx, false).await?;
        let row =
            sqlx::query("SELECT state, version, data FROM gh_candidates WHERE id = $1 FOR UPDATE")
                .bind(id)
                .fetch_optional(&mut *tx)
                .await?
                .ok_or_else(|| StoreError::missing(id))?;

        let version: i32 = row.try_get("version")?;
        if version as u64 != expected_version {
            return Err(StoreError::conflict(
                "This opportunity changed on another device. Refresh before continuing.",
            ));
        }
        let state_str: String = row.try_get("state")?;
        if !matches!(state_str.as_str(), "shortlisted" | "confirmed") {
            return Err(StoreError::conflict(
                "Shortlist this opportunity before preparing an entry.",
            ));
        }
        let candidate: Candidate = row.try_get::<sqlx::types::Json<Candidate>, _>("data")?.0;
        Self::check_eligible(&profile, &candidate, now)?;
        Self::check_cooldown_tx(&mut tx, id, &candidate, now).await?;

        sqlx::query(
            "UPDATE gh_candidates
             SET state = 'prepared', version = version + 1, prepared_profile_version = $1, updated_at = $2
             WHERE id = $3",
        )
        .bind(pv as i32)
        .bind(now)
        .bind(id)
        .execute(&mut *tx)
        .await?;

        Self::record_event(
            &mut tx,
            Some(id),
            "entry.prepared",
            serde_json::json!({ "fields": candidate.personal_fields, "profile_version": pv }),
            actor,
            now,
        )
        .await?;

        tx.commit().await?;
        let record = self.get_async(id, now).await?;
        let card = self.review_async(id, now).await?;
        Ok((record, card))
    }

    pub async fn review_async(
        &self,
        id: &str,
        now: DateTime<Utc>,
    ) -> Result<ReviewCard, StoreError> {
        let mut tx = self.pool.begin().await?;
        let (profile, pv) = self.load_profile_tx(&mut tx, false).await?;
        let row = sqlx::query(
            "SELECT state, version, prepared_profile_version, data FROM gh_candidates WHERE id = $1",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or_else(|| StoreError::missing(id))?;
        tx.commit().await?;

        let state_str: String = row.try_get("state")?;
        let prepared_pv: Option<i32> = row.try_get("prepared_profile_version")?;
        let version: i32 = row.try_get("version")?;
        if !matches!(state_str.as_str(), "prepared" | "awaiting-human")
            || prepared_pv.map(|v| v as u64) != Some(pv)
        {
            return Err(StoreError::conflict(
                "Prepare a fresh review after checking the rules and profile.",
            ));
        }
        let candidate: Candidate = row.try_get::<sqlx::types::Json<Candidate>, _>("data")?.0;
        Self::check_eligible(&profile, &candidate, now)?;

        let mut fields = BTreeMap::new();
        for key in &candidate.personal_fields {
            if PERMITTED_PREFILL_FIELDS.contains(&key.as_str()) {
                if let Some(val) = profile.fields.get(key) {
                    fields.insert(key.clone(), val.clone());
                }
            }
        }
        let mut warnings = vec![
            "You complete all challenges, consents and the final submission.".to_string(),
        ];
        if !candidate.prefill_allowed {
            warnings.push("Rules do not permit prefill: enter fields manually.".to_string());
        }
        Ok(ReviewCard {
            candidate_id: id.to_string(),
            candidate_version: version.max(1) as u64,
            profile_version: pv,
            url: candidate.url,
            title: candidate.title,
            sponsor: candidate.sponsor,
            deadline: candidate.deadline,
            useful_value: candidate.useful_value,
            fields,
            required_actions: candidate.required_actions,
            consents: candidate.consents,
            personal_fields: candidate.personal_fields,
            prefill_allowed: candidate.prefill_allowed,
            warnings,
        })
    }

    pub async fn transition_async(
        &self,
        id: &str,
        req: TransitionRequest,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError> {
        let mut tx = self.pool.begin().await?;
        let (profile, pv) = self.load_profile_tx(&mut tx, false).await?;
        let row = sqlx::query(
            "SELECT state, version, prepared_profile_version, data FROM gh_candidates WHERE id = $1 FOR UPDATE",
        )
        .bind(id)
        .fetch_optional(&mut *tx)
        .await?
        .ok_or_else(|| StoreError::missing(id))?;

        let version: i32 = row.try_get("version")?;
        if version as u64 != req.version {
            return Err(StoreError::conflict(
                "This opportunity changed on another device. Refresh before continuing.",
            ));
        }
        let from_str: String = row.try_get("state")?;
        let from_state = LifecycleState::from_str_opt(&from_str)
            .ok_or_else(|| StoreError::database(format!("Unknown state: {from_str}")))?;
        if !from_state.can_transition_to(req.state) {
            return Err(StoreError::conflict(format!(
                "Cannot move {} to {}.",
                from_state.as_str(),
                req.state.as_str()
            )));
        }

        let prepared_pv: Option<i32> = row.try_get("prepared_profile_version")?;
        let candidate: Candidate = row.try_get::<sqlx::types::Json<Candidate>, _>("data")?.0;

        if matches!(
            req.state,
            LifecycleState::Shortlisted | LifecycleState::AwaitingHuman
        ) {
            Self::check_eligible(&profile, &candidate, now)?;
        }
        if req.state == LifecycleState::AwaitingHuman {
            if prepared_pv.map(|v| v as u64) != Some(pv) {
                return Err(StoreError::conflict(
                    "Profile changed. Prepare a fresh review before handoff.",
                ));
            }
            Self::check_cooldown_tx(&mut tx, id, &candidate, now).await?;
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
            sqlx::query(
                "INSERT INTO gh_submissions (id, candidate_id, state, reserved_at)
                 VALUES ($1, $2, 'reserved', $3)",
            )
            .bind(Uuid::new_v4().to_string())
            .bind(id)
            .bind(now)
            .execute(&mut *tx)
            .await?;
        }
        if from_state == LifecycleState::AwaitingHuman && req.state == LifecycleState::Shortlisted {
            sqlx::query(
                "UPDATE gh_submissions SET state = 'cancelled', evidence = $1
                 WHERE candidate_id = $2 AND state = 'reserved'",
            )
            .bind(&evidence_truncated)
            .bind(id)
            .execute(&mut *tx)
            .await?;
        }
        if req.state == LifecycleState::SubmittedUnconfirmed {
            let minutes = req.minutes.clamp(0.0, 1440.0);
            let res = sqlx::query(
                "UPDATE gh_submissions
                 SET state = 'submitted-unconfirmed', submitted_at = $1, evidence = $2, minutes = $3::float8::numeric
                 WHERE candidate_id = $4 AND state = 'reserved'",
            )
            .bind(now)
            .bind(&evidence_truncated)
            .bind(minutes)
            .bind(id)
            .execute(&mut *tx)
            .await?;
            if res.rows_affected() != 1 {
                return Err(StoreError::conflict(
                    "No pending reservation matches this observed submission.",
                ));
            }
        }
        if matches!(req.state, LifecycleState::Confirmed | LifecycleState::Won) {
            sqlx::query(
                "UPDATE gh_submissions SET state = 'confirmed', confirmed_at = $1
                 WHERE candidate_id = $2 AND state = 'submitted-unconfirmed'",
            )
            .bind(now)
            .bind(id)
            .execute(&mut *tx)
            .await?;
        }

        sqlx::query(
            "UPDATE gh_candidates SET state = $1, version = version + 1, updated_at = $2 WHERE id = $3",
        )
        .bind(req.state.as_str())
        .bind(now)
        .bind(id)
        .execute(&mut *tx)
        .await?;

        Self::record_event(
            &mut tx,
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
        )
        .await?;

        tx.commit().await?;
        self.get_async(id, now).await
    }

    pub async fn submissions_async(&self, candidate_id: &str) -> Result<Vec<Submission>, StoreError> {
        let rows = sqlx::query(
            "SELECT id, candidate_id, state, reserved_at, submitted_at, confirmed_at, evidence,
                    minutes::float8 AS minutes
             FROM gh_submissions WHERE candidate_id = $1 ORDER BY reserved_at",
        )
        .bind(candidate_id)
        .fetch_all(&self.pool)
        .await?;

        let mut out = Vec::with_capacity(rows.len());
        for r in rows {
            let state_str: String = r.try_get("state")?;
            let state = SubmissionState::from_str_opt(&state_str)
                .ok_or_else(|| StoreError::database(format!("Unknown submission state: {state_str}")))?;
            out.push(Submission {
                id: r.try_get("id")?,
                candidate_id: r.try_get("candidate_id")?,
                state,
                reserved_at: r.try_get("reserved_at")?,
                submitted_at: r.try_get("submitted_at")?,
                confirmed_at: r.try_get("confirmed_at")?,
                evidence: r.try_get("evidence")?,
                minutes: r.try_get("minutes")?,
            });
        }
        Ok(out)
    }

    pub async fn events_async(
        &self,
        candidate_id: Option<&str>,
    ) -> Result<Vec<EventRecord>, StoreError> {
        let rows = sqlx::query(
            "SELECT seq, candidate_id, kind, detail, actor, created_at
             FROM gh_events
             WHERE ($1::text IS NULL OR candidate_id = $1)
             ORDER BY seq DESC LIMIT 500",
        )
        .bind(candidate_id)
        .fetch_all(&self.pool)
        .await?;

        let mut out = Vec::with_capacity(rows.len());
        for r in rows {
            let seq: i64 = r.try_get("seq")?;
            let detail: sqlx::types::Json<serde_json::Value> = r.try_get("detail")?;
            out.push(EventRecord {
                seq: seq.max(0) as u64,
                candidate_id: r.try_get("candidate_id")?,
                kind: r.try_get("kind")?,
                detail: detail.0,
                actor: r.try_get("actor")?,
                created_at: r.try_get("created_at")?,
            });
        }
        Ok(out)
    }

    pub async fn metrics_async(&self) -> Result<Metrics, StoreError> {
        let state_rows =
            sqlx::query("SELECT state, count(*)::bigint AS n FROM gh_candidates GROUP BY state")
                .fetch_all(&self.pool)
                .await?;
        let mut states = BTreeMap::new();
        let mut total = 0usize;
        for r in state_rows {
            let state: String = r.try_get("state")?;
            let n: i64 = r.try_get("n")?;
            let n_usize = n.max(0) as usize;
            total += n_usize;
            states.insert(state, n_usize);
        }

        let sub_row = sqlx::query(
            "SELECT count(*) FILTER (WHERE state='confirmed')::bigint AS confirmed_entries,
                    coalesce(sum(minutes), 0)::float8 AS minutes
             FROM gh_submissions",
        )
        .fetch_one(&self.pool)
        .await?;
        let confirmed_entries: i64 = sub_row.try_get("confirmed_entries")?;
        let minutes: f64 = sub_row.try_get("minutes")?;

        let value_row = sqlx::query(
            "SELECT coalesce(sum((data->>'useful_value')::numeric), 0)::float8 AS value
             FROM gh_candidates WHERE state = 'received'",
        )
        .fetch_one(&self.pool)
        .await?;
        let useful_value_received: f64 = value_row.try_get("value")?;

        let wins = states.get("won").copied().unwrap_or(0)
            + states.get("claim-pending").copied().unwrap_or(0)
            + states.get("received").copied().unwrap_or(0);

        Ok(Metrics {
            states,
            total,
            confirmed_entries: confirmed_entries.max(0) as usize,
            minutes,
            wins,
            useful_value_received,
            note: "Recorded outcomes only; no success probability inferred from this sample."
                .to_string(),
        })
    }

    pub async fn sources_async(&self) -> Result<Vec<SourceRecord>, StoreError> {
        let rows = sqlx::query(
            "SELECT id, url, name, approved, enabled, policy_notes, last_polled, last_error, created_at
             FROM gh_sources ORDER BY name",
        )
        .fetch_all(&self.pool)
        .await?;
        let mut out = Vec::with_capacity(rows.len());
        for r in rows {
            out.push(SourceRecord {
                id: r.try_get("id")?,
                url: r.try_get("url")?,
                name: r.try_get("name")?,
                approved: r.try_get("approved")?,
                enabled: r.try_get("enabled")?,
                policy_notes: r.try_get("policy_notes")?,
                last_polled: r.try_get("last_polled")?,
                last_error: r.try_get("last_error")?,
                created_at: r.try_get("created_at")?,
            });
        }
        Ok(out)
    }

    pub async fn add_source_async(&self, source: SourceRecord) -> Result<(), StoreError> {
        let res = sqlx::query(
            "INSERT INTO gh_sources (id, url, name, approved, enabled, policy_notes, last_polled, last_error, created_at)
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
        )
        .bind(&source.id)
        .bind(&source.url)
        .bind(source.name.chars().take(200).collect::<String>())
        .bind(source.approved)
        .bind(source.enabled)
        .bind(source.policy_notes.chars().take(2000).collect::<String>())
        .bind(source.last_polled)
        .bind(&source.last_error)
        .bind(source.created_at)
        .execute(&self.pool)
        .await;
        if let Err(err) = res {
            if let sqlx::Error::Database(ref db_err) = err {
                if db_err.code().as_deref() == Some("23505") {
                    return Err(StoreError::conflict("This source is already configured."));
                }
            }
            return Err(err.into());
        }
        Ok(())
    }

    pub async fn set_source_enabled_async(
        &self,
        source_id: &str,
        enabled: bool,
        actor: &str,
    ) -> Result<(), StoreError> {
        let mut tx = self.pool.begin().await?;
        let row = sqlx::query("SELECT approved FROM gh_sources WHERE id = $1 FOR UPDATE")
            .bind(source_id)
            .fetch_optional(&mut *tx)
            .await?
            .ok_or_else(|| StoreError::missing(source_id))?;
        let approved: bool = row.try_get("approved")?;
        if enabled && !approved {
            return Err(StoreError::conflict(
                "Reapprove the source's current configuration before enabling it.",
            ));
        }
        sqlx::query("UPDATE gh_sources SET enabled = $1 WHERE id = $2")
            .bind(enabled)
            .bind(source_id)
            .execute(&mut *tx)
            .await?;
        Self::record_event(
            &mut tx,
            None,
            "source.enabled",
            serde_json::json!({ "id": source_id, "enabled": enabled }),
            actor,
            Utc::now(),
        )
        .await?;
        tx.commit().await?;
        Ok(())
    }

    pub async fn mark_source_polled_async(
        &self,
        source_id: &str,
        now: DateTime<Utc>,
    ) -> Result<(), StoreError> {
        let res = sqlx::query("UPDATE gh_sources SET last_polled = $1, last_error = NULL WHERE id = $2")
            .bind(now)
            .bind(source_id)
            .execute(&self.pool)
            .await?;
        if res.rows_affected() == 0 {
            return Err(StoreError::missing(source_id));
        }
        Ok(())
    }

    pub async fn receipts_async(&self) -> Result<Vec<ReceiptRecord>, StoreError> {
        let rows = sqlx::query(
            "SELECT id, candidate_id, message_id, sender_domain, kind, subject, verified, created_at
             FROM gh_receipts ORDER BY created_at DESC LIMIT 200",
        )
        .fetch_all(&self.pool)
        .await?;
        let mut out = Vec::with_capacity(rows.len());
        for r in rows {
            out.push(ReceiptRecord {
                id: r.try_get("id")?,
                candidate_id: r.try_get("candidate_id")?,
                message_id: r.try_get("message_id")?,
                sender_domain: r.try_get("sender_domain")?,
                kind: r.try_get("kind")?,
                subject: r.try_get("subject")?,
                verified: r.try_get("verified")?,
                created_at: r.try_get("created_at")?,
            });
        }
        Ok(out)
    }

    pub async fn expire_async(&self, now: DateTime<Utc>) -> Result<usize, StoreError> {
        let mut tx = self.pool.begin().await?;
        let rows = sqlx::query(
            "SELECT id, state, data FROM gh_candidates
             WHERE state IN ('discovered','shortlisted','prepared','confirmed') FOR UPDATE",
        )
        .fetch_all(&mut *tx)
        .await?;

        let mut count = 0usize;
        for row in rows {
            let id: String = row.try_get("id")?;
            let state: String = row.try_get("state")?;
            let candidate: Candidate = row.try_get::<sqlx::types::Json<Candidate>, _>("data")?.0;
            if candidate.deadline.is_some_and(|dl| dl <= now) {
                sqlx::query(
                    "UPDATE gh_candidates SET state = 'expired', version = version + 1, updated_at = $1 WHERE id = $2",
                )
                .bind(now)
                .bind(&id)
                .execute(&mut *tx)
                .await?;
                Self::record_event(
                    &mut tx,
                    Some(&id),
                    "state.changed",
                    serde_json::json!({
                        "from": state,
                        "to": "expired",
                        "evidence": "Official recorded deadline passed",
                        "operator_confirmed": false,
                    }),
                    "worker",
                    now,
                )
                .await?;
                count += 1;
            }
        }
        tx.commit().await?;
        Ok(count)
    }

    pub async fn heartbeat_async(
        &self,
        detail: serde_json::Value,
        now: DateTime<Utc>,
    ) -> Result<(), StoreError> {
        sqlx::query(
            "INSERT INTO gh_worker (id, updated_at, detail) VALUES (1, $1, $2)
             ON CONFLICT (id) DO UPDATE SET updated_at = excluded.updated_at, detail = excluded.detail",
        )
        .bind(now)
        .bind(sqlx::types::Json(detail))
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    pub async fn latest_heartbeat_async(&self) -> Result<Option<Heartbeat>, StoreError> {
        let row = sqlx::query("SELECT updated_at, detail FROM gh_worker WHERE id = 1")
            .fetch_optional(&self.pool)
            .await?;
        match row {
            Some(r) => {
                let updated_at: DateTime<Utc> = r.try_get("updated_at")?;
                let detail: sqlx::types::Json<serde_json::Value> = r.try_get("detail")?;
                Ok(Some(Heartbeat {
                    updated_at,
                    detail: detail.0,
                }))
            }
            None => Ok(None),
        }
    }

    pub async fn health_async(&self, now: DateTime<Utc>) -> Result<HealthStatus, StoreError> {
        sqlx::query("SELECT 1").execute(&self.pool).await?;
        let worker = self.latest_heartbeat_async().await?;
        let worker_healthy = worker
            .as_ref()
            .is_some_and(|w| now - w.updated_at < Duration::minutes(5));
        Ok(HealthStatus {
            database: "ok".to_string(),
            worker,
            worker_healthy,
        })
    }

    pub async fn notification_cursor_async(&self) -> Result<NotificationCursor, StoreError> {
        let row = sqlx::query("SELECT last_seq, last_digest FROM gh_notifications WHERE id = 1")
            .fetch_one(&self.pool)
            .await?;
        let last_seq: i64 = row.try_get("last_seq")?;
        let last_digest: Option<DateTime<Utc>> = row.try_get("last_digest")?;
        Ok(NotificationCursor {
            last_seq: last_seq.max(0) as u64,
            last_digest,
        })
    }

    pub async fn update_notification_cursor_async(
        &self,
        last_seq: u64,
        last_digest: Option<DateTime<Utc>>,
    ) -> Result<(), StoreError> {
        sqlx::query(
            "UPDATE gh_notifications SET last_seq = $1, last_digest = COALESCE($2, last_digest) WHERE id = 1",
        )
        .bind(last_seq as i64)
        .bind(last_digest)
        .execute(&self.pool)
        .await?;
        Ok(())
    }

    fn block_on<F: std::future::Future>(&self, fut: F) -> F::Output {
        tokio::task::block_in_place(|| tokio::runtime::Handle::current().block_on(fut))
    }
}

impl Store for PgStore {
    fn public_profile(&self) -> Result<PublicProfile, StoreError> {
        self.block_on(self.public_profile_async())
    }

    fn save_profile(
        &mut self,
        profile: Profile,
        actor: &str,
        expected_version: Option<u64>,
    ) -> Result<PublicProfile, StoreError> {
        self.block_on(self.save_profile_async(profile, actor, expected_version))
    }

    fn get(&self, id: &str, now: DateTime<Utc>) -> Result<CandidateRecord, StoreError> {
        self.block_on(self.get_async(id, now))
    }

    fn list_candidates(&self, now: DateTime<Utc>) -> Result<Vec<CandidateRecord>, StoreError> {
        self.block_on(self.list_candidates_async(now))
    }

    fn ingest(
        &mut self,
        candidate: Candidate,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError> {
        self.block_on(self.ingest_async(candidate, actor, now))
    }

    fn update(
        &mut self,
        id: &str,
        updated: Candidate,
        expected_version: u64,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError> {
        self.block_on(self.update_async(id, updated, expected_version, actor, now))
    }

    fn prepare(
        &mut self,
        id: &str,
        expected_version: u64,
        actor: &str,
        now: DateTime<Utc>,
    ) -> Result<(CandidateRecord, ReviewCard), StoreError> {
        self.block_on(self.prepare_async(id, expected_version, actor, now))
    }

    fn review(&self, id: &str, now: DateTime<Utc>) -> Result<ReviewCard, StoreError> {
        self.block_on(self.review_async(id, now))
    }

    fn transition(
        &mut self,
        id: &str,
        req: TransitionRequest,
        now: DateTime<Utc>,
    ) -> Result<CandidateRecord, StoreError> {
        self.block_on(self.transition_async(id, req, now))
    }

    fn submissions(&self, candidate_id: &str) -> Result<Vec<Submission>, StoreError> {
        self.block_on(self.submissions_async(candidate_id))
    }

    fn events(&self, candidate_id: Option<&str>) -> Result<Vec<EventRecord>, StoreError> {
        self.block_on(self.events_async(candidate_id))
    }

    fn metrics(&self) -> Result<Metrics, StoreError> {
        self.block_on(self.metrics_async())
    }

    fn sources(&self) -> Result<Vec<SourceRecord>, StoreError> {
        self.block_on(self.sources_async())
    }

    fn add_source(&mut self, source: SourceRecord) -> Result<(), StoreError> {
        self.block_on(self.add_source_async(source))
    }

    fn set_source_enabled(
        &mut self,
        source_id: &str,
        enabled: bool,
        actor: &str,
    ) -> Result<(), StoreError> {
        self.block_on(self.set_source_enabled_async(source_id, enabled, actor))
    }

    fn mark_source_polled(
        &mut self,
        source_id: &str,
        now: DateTime<Utc>,
    ) -> Result<(), StoreError> {
        self.block_on(self.mark_source_polled_async(source_id, now))
    }

    fn receipts(&self) -> Result<Vec<ReceiptRecord>, StoreError> {
        self.block_on(self.receipts_async())
    }

    fn health(&self, now: DateTime<Utc>) -> Result<HealthStatus, StoreError> {
        self.block_on(self.health_async(now))
    }

    fn expire(&mut self, now: DateTime<Utc>) -> Result<usize, StoreError> {
        self.block_on(self.expire_async(now))
    }

    fn heartbeat(
        &mut self,
        detail: serde_json::Value,
        now: DateTime<Utc>,
    ) -> Result<(), StoreError> {
        self.block_on(self.heartbeat_async(detail, now))
    }

    fn latest_heartbeat(&self) -> Option<Heartbeat> {
        self.block_on(self.latest_heartbeat_async()).ok().flatten()
    }
}
