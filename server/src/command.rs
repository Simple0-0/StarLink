use crate::{
    auth::Actor,
    error::{Failure, Result},
    store::{Db, Write},
};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};
use starlink_domain::{
    Code,
    wire::{canonical, fingerprint, now, token},
};
use std::sync::Arc;

pub struct Command {
    actor: Actor,
    key: String,
    operation: String,
    name: &'static str,
    id: String,
    digest: String,
}

// 'public' is the only payload written into the ledger. A generated bearer or
// resume secret can be returned only by the transaction that committed it.
pub struct Receipt {
    pub public: Value,
    pub secret: Option<String>,
    pub replayed: bool,
}
impl Receipt {
    pub fn public(public: Value) -> Self {
        Self {
            public,
            secret: None,
            replayed: false,
        }
    }
    pub fn once(public: Value, secret: String) -> Self {
        Self {
            public,
            secret: Some(secret),
            replayed: false,
        }
    }
}

impl Command {
    pub fn new(actor: &Actor, name: &'static str, op: &str, material: &Value) -> Result<Self> {
        token(op, "operation_id", 255)?;
        let key = actor.key();
        let id =
            fingerprint(&json!({ "actor_principal_key": key, "command_name": name, "operation_id": op }));
        Ok(Self {
            actor: actor.clone(),
            key,
            operation: op.into(),
            name,
            id,
            digest: fingerprint(material),
        })
    }
    pub fn lookup(&self, db: &Connection, at: i64) -> Result<Option<Receipt>> {
        self.actor.recheck(db, at)?;
        let entry = db
            .prepare_cached(
                "SELECT request_fingerprint,receipt_json FROM command_ledger
                WHERE command_identity_sha256=?",
            )?
            .query_row([&self.id], |r| {
                Ok((r.get::<_, String>(0)?, r.get::<_, Value>(1)?))
            })
            .optional()?;
        if let Some((fp, receipt)) = entry {
            if fp != self.digest {
                return Err(Failure::new(
                    Code::CommandConflict,
                    format!(
                        "operation_id '{}' was already used for '{}' with different parameters.",
                        self.operation, self.name
                    ),
                ));
            }
            return Ok(Some(Receipt {
                public: receipt,
                secret: None,
                replayed: true,
            }));
        }
        Ok(None)
    }
    pub fn commit(
        self: &Arc<Self>,
        w: &mut Write<'_>,
        action: impl FnOnce(&mut Write<'_>) -> Result<Receipt>,
    ) -> Result<Receipt> {
        if let Some(previous) = self.lookup(w, w.at)? {
            return Ok(previous);
        }
        let result = action(w)?;
        w.execute(
            "INSERT INTO
                command_ledger(command_identity_sha256,actor_principal_key,command_name,operation_id,request_fingerprint,status,receipt_json,created_at_ms)
                VALUES (?,?,?,?,?,'committed',?,?)",
            params![
                self.id,
                self.key,
                self.name,
                self.operation,
                self.digest,
                canonical(&result.public),
                w.at
            ],
        )?;
        Ok(result)
    }
    pub async fn probe(self: &Arc<Self>, db: &Db) -> Result<Option<Receipt>> {
        let cmd = self.clone();
        db.read(move |sql| cmd.lookup(sql, now())).await
    }
    pub async fn issue(
        self,
        db: &Db,
        action: impl FnOnce(&mut Write<'_>) -> Result<Receipt> + Send + 'static,
    ) -> Result<Receipt> {
        let cmd = Arc::new(self);
        if let Some(previous) = cmd.probe(db).await? {
            return Ok(previous);
        }
        db.write(move |w| cmd.commit(w, action)).await
    }
    pub async fn run(
        self,
        db: &Db,
        action: impl FnOnce(&mut Write<'_>) -> Result<Value> + Send + 'static,
    ) -> Result<Value> {
        Ok(self
            .issue(db, move |w| Ok(Receipt::public(action(w)?)))
            .await?
            .public)
    }
}
