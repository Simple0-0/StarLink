//! No database or public web router lives here. Each native host or HTTP endpoint
//! consumes a frozen input and returns evidence at the stage where it exists.
mod connected;
mod host;
pub mod http_push;
pub mod interaction;
mod inventory;
pub mod native;
pub mod ports;
mod process;
mod prompt;
mod session;
pub use http_push::HttpPush;
pub use ports::*;
pub use session::{native_drivers, probe};
