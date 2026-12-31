pub mod catalog;
pub mod error;
pub mod wire;
pub use error::{Code, Fault};
pub type Result<T> = std::result::Result<T, Fault>;
pub mod attachments;
pub mod diagnostic;
pub mod environment;
pub mod mentions;
