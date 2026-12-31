use rusqlite::ErrorCode;
use starlink_domain::{Code, Fault};
use std::{fmt, ops::Deref};

pub type Result<T> = std::result::Result<T, Failure>;
#[derive(Debug, Clone)]
pub struct Failure(pub Fault);

impl Failure {
    pub fn new(code: Code, message: impl Into<String>) -> Self {
        Self(Fault::new(code, message))
    }
    pub fn invalid(message: impl Into<String>) -> Self {
        Self(Fault::invalid(message))
    }
    pub fn conflict(message: impl Into<String>) -> Self {
        Self::new(Code::Conflict, message)
    }
    pub fn denied(message: impl Into<String>) -> Self {
        Self::new(Code::PermissionDenied, message)
    }
    pub fn missing(message: impl Into<String>) -> Self {
        Self::new(Code::NotFound, message)
    }
    pub fn store(message: impl Into<String>) -> Self {
        Self::new(Code::PersistenceError, message)
    }
    pub fn busy() -> Self {
        Self::new(Code::RuntimeBusy, "Database is busy. Retry the request.")
    }
    pub fn closing() -> Self {
        Self::new(Code::ServiceShuttingDown, "Service is shutting down.")
    }
    pub fn details(self, v: serde_json::Value) -> Self {
        Self(self.0.with_details(v))
    }
}
impl Deref for Failure {
    type Target = Fault;
    fn deref(&self) -> &Fault {
        &self.0
    }
}
impl From<Fault> for Failure {
    fn from(e: Fault) -> Self {
        Self(e)
    }
}
impl From<rusqlite::Error> for Failure {
    fn from(e: rusqlite::Error) -> Self {
        match e.sqlite_error_code() {
            Some(ErrorCode::DatabaseBusy | ErrorCode::DatabaseLocked) => Self::busy(),
            Some(ErrorCode::ConstraintViolation) => Self::conflict("Change violates a database constraint."),
            _ => {
                // A SQL exception may include application values. Never echo it to a peer.
                eprintln!(
                    "SQLite operation failed ({:?}, {:?})",
                    e.sqlite_error_code(),
                    std::mem::discriminant(&e)
                );
                Self::store("Database operation failed.")
            }
        }
    }
}
impl From<std::io::Error> for Failure {
    fn from(e: std::io::Error) -> Self {
        Self::store(format!("Storage I/O error: {:?}", e.kind()))
    }
}
impl From<serde_json::Error> for Failure {
    fn from(_: serde_json::Error) -> Self {
        Self::store("Malformed stored JSON.")
    }
}
impl fmt::Display for Failure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.0.fmt(f)
    }
}
impl std::error::Error for Failure {}
