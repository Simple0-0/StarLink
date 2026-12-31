//! HTTP publication is not an acknowledgement. This is a private receipt of the
//! write-ahead barrier, stored only until the input is settled. Message bodies,
//! attachment bytes and private introductions never enter this receipt.
use crate::{
    error::{Failure, Result},
    store::records::Dispatch,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use starlink_domain::{Code, wire::fingerprint};

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Presentation {
    title: Option<String>,
    invitation_description: Option<String>,
    unreadable_replies: Vec<String>,
    envelope_sha256: String,
}
impl Dispatch {
    pub fn public_ack(&self) -> Option<&Value> {
        self.ack.as_ref().filter(|v| v.get("http_submission").is_none())
    }
    pub(super) fn publication(&self) -> Option<&Value> {
        self.ack.as_ref()?.get("http_submission")
    }
}

pub fn save(envelope: &Value) -> Value {
    let title = envelope["chat"]["name"].as_str().map(str::to_owned);
    let invitation_description = envelope["chat"]["description"].as_str().map(str::to_owned);
    let unreadable_replies = envelope["messages"]
        .as_array()
        .into_iter()
        .flatten()
        .filter(|m| m["reply_to"]["readable"] == false)
        .filter_map(|m| m["message_id"].as_str().map(str::to_owned))
        .collect();
    json!({
        "http_submission": Presentation{title,invitation_description,unreadable_replies,envelope_sha256:fingerprint(envelope)}
    })
}
pub fn project(task: &Dispatch, envelope: &mut Value) -> Result<()> {
    let Some(snapshot) = task.publication() else {
        return Ok(());
    };
    let prior: Presentation = serde_json::from_value(snapshot.clone())?;
    if let Some(title) = prior.title {
        envelope["chat"]["name"] = title.into();
    }
    if task.delivery_kind == "group_invitation" {
        let header = envelope["chat"]
            .as_object_mut()
            .ok_or_else(super::queue::invalid)?;
        if let Some(description) = prior.invitation_description {
            header.insert("description".into(), description.into());
        } else {
            header.remove("description");
        }
    }
    for m in envelope
        .get_mut("messages")
        .and_then(Value::as_array_mut)
        .into_iter()
        .flatten()
    {
        if prior.unreadable_replies.iter().any(|id| m["message_id"] == *id) {
            let reply = m["reply_to"].as_object_mut().ok_or_else(super::queue::invalid)?;
            reply.remove("sender");
            reply.insert("readable".into(), false.into());
        }
    }
    if fingerprint(envelope) != prior.envelope_sha256 {
        return Err(Failure::new(
            Code::DeliveryOutcomeUnknown,
            "Frozen delivery cannot be reproduced with the current authorized view.",
        ));
    }
    Ok(())
}
