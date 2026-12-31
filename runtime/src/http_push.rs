use crate::ports::*;
use hmac::{Hmac, Mac};
use reqwest::{
    Client,
    header::{CONTENT_TYPE, HeaderMap, HeaderName, HeaderValue},
};
use serde::Deserialize;
use serde_json::json;
use sha2::Sha256;
use starlink_domain::wire::{Kind, canonical};
use std::{collections::HashMap, sync::Arc, time::Duration};

#[derive(Deserialize)]
pub struct Endpoint {
    pub callback_url: String,
    pub signing_secret_ref: Option<String>,
    pub timeout_seconds: u64,
    pub extra_headers: HashMap<String, String>,
}

pub struct HttpPush {
    client: Client,
    secrets: Arc<HashMap<String, String>>,
    capabilities: Capabilities,
}
impl HttpPush {
    pub fn new(secrets: Arc<HashMap<String, String>>) -> Result<Self, reqwest::Error> {
        let client = Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            .build()?;
        Ok(Self {
            client,
            secrets,
            capabilities: Capabilities {
                supports_mid_turn_input: false,
                supports_warm_process: false,
                max_in_flight_inputs: 1,
                supports_concurrent_executors: false,
                supports_model_listing: false,
                supports_managed_execution: false,
                interaction_kinds: Default::default(),
                delivery_guarantee: Guarantee::SessionQueueAccepted,
            },
        })
    }
    async fn submit(
        &self,
        s: Submission<'_>,
        target: Target<'_>,
        events: &dyn DispatchCallbacks,
    ) -> Result<SubmitAck, SubmitError> {
        let Target::Http(endpoint) = target else {
            return Err(DriverFailure::new("driver_config", "HTTP transport required.", false).into());
        };
        if s.input.runtime.is_some() || !(1..=300).contains(&endpoint.timeout_seconds) {
            return Err(DriverFailure::new("driver_config", "Invalid HTTP submission.", false).into());
        }
        let id = &s.input.delivery_id;
        let sid = s.input.subject.internal();
        let body = canonical(&json!({
            "approval_request_id": if let Source::Approval(a)=s.source{Some(a)}else{None},
            "chat_id": s.source.chat().map(|c|Kind::Chat.id(c)),
            "delivery_id": id,
            "delivery_kind": s.source.kind(),
            "delivery_timing": s.timing,
            "envelope": s.envelope,
            "external_session_id": s.external_session_id,
            "input_id": s.input.input_id,
            "protocol_version": "v1",
            "session_id": sid
        }));
        let mut headers = HeaderMap::new();
        headers.insert(CONTENT_TYPE, HeaderValue::from_static("application/json"));
        let timing = if s.timing == Timing::Next { "next" } else { "later" };
        let invalid = || DriverFailure::new("driver_config", "Invalid push header.", false);
        for (key, val) in [
            ("x-multiagent-delivery-id", id.as_str()),
            ("x-multiagent-delivery-kind", s.source.kind()),
            ("x-multiagent-delivery-timing", timing),
            ("x-multiagent-protocol-version", "v1"),
            ("x-multiagent-session-id", sid.as_str()),
        ] {
            headers.insert(key, HeaderValue::from_str(val).map_err(|_| invalid())?);
        }
        for (k, v) in &endpoint.extra_headers {
            headers.insert(
                HeaderName::from_bytes(k.as_bytes()).map_err(|_| invalid())?,
                HeaderValue::from_str(v).map_err(|_| invalid())?,
            );
        }
        if let Some(reference) = &endpoint.signing_secret_ref {
            let secret = self
                .secrets
                .get(reference)
                .filter(|s| !s.is_empty())
                .ok_or_else(|| {
                    DriverFailure::new(
                        "http_push_signing",
                        format!("Missing signing secret for credential_ref '{reference}'."),
                        false,
                    )
                })?;
            let mut mac = Hmac::<Sha256>::new_from_slice(secret.as_bytes()).map_err(|_| invalid())?;
            mac.update(body.as_bytes());
            let signature = format!("{:x}", mac.finalize().into_bytes());
            headers.insert(
                "x-multiagent-signature-sha256",
                HeaderValue::from_str(&signature).map_err(|_| invalid())?,
            );
        }
        let req = self
            .client
            .post(&endpoint.callback_url)
            .headers(headers)
            .body(body)
            .timeout(Duration::from_secs(endpoint.timeout_seconds))
            .build()
            .map_err(|_| DriverFailure::new("driver_config", "Invalid HTTP transport.", false))?;
        // This is the last operation before the first external byte.
        let dispatch_started_at_ms = events
            .before_external_dispatch(s.input)
            .await
            .map_err(SubmitError::Barrier)?;
        let response = self.client.execute(req).await.map_err(|e| {
            DriverFailure::new(
                "http_push",
                if e.is_timeout() {
                    "HTTP push timed out."
                } else {
                    "HTTP push transport failed."
                },
                true,
            )
        })?;
        let status = response.status();
        if !status.is_success() {
            return Err(DriverFailure::new(
                "http_push",
                format!("HTTP push endpoint returned HTTP {}.", status.as_u16()),
                true,
            )
            .into());
        }
        let parsed = response.json::<serde_json::Value>().await.map_err(|_| {
            DriverFailure::new(
                "http_push_ack",
                "HTTP push endpoint returned non-JSON acknowledgement.",
                true,
            )
        })?;
        if parsed["accepted"] != true || parsed["delivery_id"].as_str() != Some(id) {
            return Err(DriverFailure::new(
                "http_push_ack",
                "HTTP push requires accepted=true and matching delivery_id.",
                true,
            )
            .into());
        }
        let returned = parsed["external_session_id"]
            .as_str()
            .map(str::trim)
            .filter(|s| !s.is_empty());
        if let Some(external) = returned {
            events
                .on_session_bound(s.input, external)
                .await
                .map_err(SubmitError::Barrier)?;
            events
                .on_stream_event(s.input, StreamEvent::Bound(external.into()))
                .await
                .map_err(SubmitError::Barrier)?;
        }
        let guarantee = s.source.guarantee(self.capabilities.delivery_guarantee);
        let outcome = Outcome {
            subject: s.input.subject,
            runtime: None,
            settled_input_ids: [s.input.input_id.clone()].into(),
            guarantee,
            external_session_id: returned.or(s.external_session_id).map(str::to_owned),
            ack: json!({ "body": parsed, "http_status": status.as_u16() }),
            error: None,
            fatal_runtime_closed: false,
        };
        Ok(SubmitAck {
            runtime: None,
            accepted_mid_turn: false,
            dispatch_started_at_ms,
            guarantee,
            immediate_outcome: Some(outcome),
        })
    }
}
impl Driver for HttpPush {
    fn kind(&self) -> DriverKind {
        DriverKind::HttpPush
    }
    fn capabilities(&self) -> &Capabilities {
        &self.capabilities
    }
    fn submit_input<'a>(
        &'a self,
        s: Submission<'a>,
        target: Target<'a>,
        events: Arc<dyn DispatchCallbacks>,
    ) -> Call<'a, Result<SubmitAck, SubmitError>> {
        Box::pin(async move { self.submit(s, target, events.as_ref()).await })
    }
}
