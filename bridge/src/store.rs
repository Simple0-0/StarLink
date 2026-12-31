//! The v2 binding file is shared with the Python SDK. Never hold the OS lock
//! over the network, never replace an unrelated in-flight or final binding.
use crate::{
    Fault, Res,
    identity::{Config, Enrollment, Identity},
    storage,
};
use base64::{Engine, engine::general_purpose as b64};
use serde_json::{Value, json};
use std::{path::PathBuf, sync::Arc};

pub struct Store {
    lock: PathBuf,
    path: PathBuf,
    header: Value,
}

pub enum Record {
    Pending {
        claim: String,
        request: String,
        bridge: String,
    },
    Saved {
        sid: String,
        secret: String,
    },
    Missing,
}

impl Store {
    pub fn new(c: &Config, enrollment: &Enrollment, key: &str) -> Option<Arc<Self>> {
        if matches!(enrollment.identity, Identity::Ephemeral) {
            return None;
        }
        let mode = enrollment.identity.mode();
        let ns = &enrollment.namespace;
        let id = &enrollment.id;
        let hash = storage::digest(&format!("v2\0{}\0{id}\0{mode}\0{ns}\0{key}", c.base));
        let stem = format!("v2_{mode}_{hash}");
        Some(Arc::new(Self {
            lock: enrollment.state_dir.join(format!("{stem}.lock")),
            path: enrollment.state_dir.join(format!("{stem}.resume.json")),
            header: json!({"version":2,"api_base_url":c.base,"host_namespace":ns,
                "enrollment_id":id,"session_mode":mode,"secret_encoding":storage::ENCODING}),
        }))
    }

    fn read(&self) -> Res<Record> {
        let Some(bytes) = storage::read(&self.path)? else {
            return Ok(Record::Missing);
        };
        let data: Value = serde_json::from_slice(&bytes).map_err(|_| Fault::corrupt())?;
        for (key, expected) in self.header.as_object().expect("binding header") {
            if data[key] != *expected {
                return Err(Fault::corrupt());
            }
        }
        let field = |k: &str| {
            data[k]
                .as_str()
                .map(str::trim)
                .filter(|x| !x.is_empty())
                .ok_or_else(Fault::corrupt)
        };
        let unseal = |k: &str, prefix: &str| -> Res<String> {
            let raw = b64::STANDARD
                .decode(field(k)?)
                .map_err(|_| Fault::corrupt())?;
            let secret = String::from_utf8(storage::protected_bytes(&raw, false)?)
                .map_err(|_| Fault::corrupt())?;
            if !secret.starts_with(prefix) {
                return Err(Fault::corrupt());
            }
            Ok(secret)
        };
        match data["state"].as_str() {
            Some("finalized") => Ok(Record::Saved {
                sid: field("session_id")?.to_owned(),
                secret: unseal("resume_secret_protected", "mar1.")?,
            }),
            Some("pending_enroll") if data["created_at_ms"].is_i64() => Ok(Record::Pending {
                request: field("request_id")?.to_owned(),
                bridge: field("bridge_instance_id")?.to_owned(),
                claim: unseal("enroll_claim_secret_protected", "macl1.")?,
            }),
            _ => Err(Fault::corrupt()),
        }
    }

    fn persist(&self, mut data: Value, name: &str, secret: &str) -> Res<()> {
        data.as_object_mut()
            .expect("binding fields")
            .extend(self.header.as_object().expect("binding header").clone());
        data[name] =
            json!(b64::STANDARD.encode(storage::protected_bytes(secret.as_bytes(), true)?));
        storage::persist(&self.path, &data)
    }

    pub async fn load(self: &Arc<Self>, new: Option<(String, String)>) -> Res<Record> {
        let store = self.clone();
        tokio::task::spawn_blocking(move || {
            let _lock = storage::exclusive(&store.lock)?;
            let record = store.read()?;
            if let (Record::Missing, Some((request, bridge))) = (&record, new) {
                let claim = format!(
                    "macl1.{}",
                    b64::URL_SAFE_NO_PAD.encode(storage::random::<32>()?)
                );
                store.persist(
                    json!({"state":"pending_enroll","request_id":request,
                    "bridge_instance_id":bridge,"created_at_ms":storage::millis()}),
                    "enroll_claim_secret_protected",
                    &claim,
                )?;
                return Ok(Record::Pending {
                    claim,
                    request,
                    bridge,
                });
            }
            Ok(record)
        })
        .await
        .map_err(|_| Fault::corrupt())?
    }

    pub async fn finalize(
        self: &Arc<Self>,
        body: &Value,
        session_id: &str,
        secret: &str,
    ) -> Res<()> {
        let store = self.clone();
        let sid = session_id.to_owned();
        let secret = secret.to_owned();
        let request_id = body["request_id"].clone();
        let instance_id = body["bridge_instance_id"].clone();
        let claim_secret = body["enroll_claim_secret"].clone();
        tokio::task::spawn_blocking(move||{
            let _lock=storage::exclusive(&store.lock)?;
            match store.read()?{
                Record::Pending{request,bridge,claim} if request_id==request && instance_id==bridge && claim_secret==claim =>
                    store.persist(json!({"state":"finalized","session_id":sid,"updated_at_ms":storage::millis()}),
                        "resume_secret_protected",&secret),
                Record::Saved{sid:old,secret:s} if sid==old&&secret==s=>Ok(()),
                _=>Err(Fault::corrupt())
            }
        }).await.map_err(|_|Fault::corrupt())?
    }
}
