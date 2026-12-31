use crate::{
    App,
    auth::Enrollment,
    error::{Failure, Result},
    lease::{self, Proof, Renew},
};
use axum::{
    body::Body,
    http::header,
    response::{IntoResponse, Response},
};
use serde_json::{Value, json};
use starlink_domain::{
    catalog::CATALOG,
    wire::{Kind, now},
};
use std::convert::Infallible;
pub async fn route(app: &App, action: &str, token: &str, body: Value) -> Result<Response> {
    if app.stop.is_cancelled() {
        return Err(Failure::closing());
    }
    let enr = Enrollment::authenticate(&app.db, token).await?;
    let payload = match action {
        "tools" => {
            let (id, ver) = app
                .db
                .read(move |db| Ok((enr.id.clone(), enr.check(db, now())?.version)))
                .await?;
            json!({
                "ok": true,
                "catalog_version": CATALOG.version,
                "enrollment_id": id,
                "enrollment_version": ver,
                "tools": CATALOG.tools
            })
        }
        "lease-stream" => {
            let req = serde_json::from_value(body)
                .map_err(|_| Failure::invalid("Invalid lease-stream request."))?;
            let mut input = app.leases.open(enr, req).await?;
            let stream = async_stream::stream! {
                while let Some(line) = input.recv().await {
                    yield Ok::<_, Infallible>(line);
                }
            };
            return Ok((
                [
                    (header::CONTENT_TYPE, "application/x-ndjson"),
                    (header::CACHE_CONTROL, "no-store"),
                ],
                Body::from_stream(stream),
            )
                .into_response());
        }
        "release" | "ack-enroll" => {
            let req: Proof =
                serde_json::from_value(body).map_err(|_| Failure::invalid("Invalid lease credentials."))?;
            let release = action == "release";
            app.db
                .write(move |w| {
                    if release {
                        let s = req.subject(w, &enr, w.at)?;
                        lease::release(w, s.session_id, &req.lease_id, true)
                    } else {
                        lease::acknowledge(w, &enr, req)
                    }
                })
                .await?
        }
        "renew" => {
            let request: Renew =
                serde_json::from_value(body).map_err(|_| Failure::invalid("Invalid renewal request."))?;
            app.leases.renew(enr, request).await?
        }
        "verify-resume" => {
            let sid = Kind::Session.parse(body["session_id"].as_str().unwrap_or_default())?;
            app.db
                .read(move |db| lease::verify(db, Some(&enr), sid, &body))
                .await?
        }
        _ => return Err(Failure::missing("Unknown agent authentication endpoint.")),
    };
    Ok(axum::Json(payload).into_response())
}
