//! Durable, human-reviewed requests. These have no dependency on prompt
//! interpretation or a live driver approval.
mod creation;
pub(crate) mod decisions;
mod projection;
mod submit;
use crate::{
    App,
    auth::Actor,
    chat::text,
    error::{Failure, Result},
    store::records::Approval,
};
pub use decisions::{control_decision, reject_environment, sweep};
pub use projection::{detail, list};
use serde_json::{Value, json};
use starlink_domain::wire::{now, token};
pub use submit::{add_agent, environment_request, submit_http};

pub async fn mine(app: &App, actor: &Actor, v: &Value) -> Result<Value> {
    match text(v, "action")? {
        "list" => list(&app.db, actor, v).await,
        "get" => {
            let id = token(text(v, "request_id")?, "request_id", 64)?.to_owned();
            let actor = actor.clone();
            app.db
                .read(move |db| {
                    actor.recheck(db, now())?;
                    let session = actor.session()?.0;
                    let request = Approval::find(db, &id)?
                        .filter(|r| r.requester_session_id == session)
                        .ok_or_else(|| Failure::missing("Approval request not found."))?;
                    Ok(json!({ "request": request.requester()? }))
                })
                .await
        }
        "cancel" => decisions::cancel(app, actor, v).await,
        _ => Err(Failure::invalid("Unknown approval query.")),
    }
}
pub fn driver_missing(e: &crate::store::records::Environment) -> Failure {
    Failure::missing(format!(
        "No driver registered for driver_kind='{}'.",
        e.driver_kind
    ))
}
