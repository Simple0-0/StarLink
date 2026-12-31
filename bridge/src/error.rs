use serde_json::Value;
pub struct Fault {
    pub code: String,
    pub message: String,
    pub status: u16,
    pub profile_error: bool,
    pub details: Option<Box<Value>>,
}
pub type Res<T> = Result<T, Fault>;
impl Fault {
    pub fn new(code: &str, message: impl Into<String>) -> Self {
        Self {
            code: code.to_owned(),
            message: message.into(),
            status: 0,
            profile_error: false,
            details: None,
        }
    }
    pub fn host(message: impl Into<String>) -> Self {
        Self::new("host_identity_unavailable", message)
    }
    pub fn invalid_key() -> Self {
        Self::new("invalid_key", "Invalid identity.")
    }
    pub fn profile(message: impl Into<String>) -> Self {
        Self {
            profile_error: true,
            ..Self::new("invalid_argument", message)
        }
    }
    pub fn corrupt() -> Self {
        Self::new(
            "resume_state_corrupted",
            "Unreadable local protected state. Restore the binding instead of recreating the Agent.",
        )
    }
}
