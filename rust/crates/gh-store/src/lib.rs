//! Storage traits, offline in-memory ledger, and real `sqlx` PostgreSQL store
//! for TMOS Giveaway Hunter.

pub mod backend;
pub mod error;
pub mod fernet;
pub mod memory;
pub mod pg;
pub mod traits;

pub use backend::StoreBackend;
pub use error::StoreError;
pub use fernet::FernetCipher;
pub use memory::InMemoryStore;
pub use pg::{NotificationCursor, PgStore};
pub use traits::{
    CandidateRecord, EventRecord, HealthStatus, Heartbeat, LifecycleState, MailPoller, Metrics,
    Notifier, PublicProfile, ReceiptRecord, ReviewCard, SourcePoller, SourceRecord, Store,
    Submission, SubmissionState, TransitionRequest,
};
