//! Standard streams belong to one reader and one writer. The dispatcher owns
//! admission, typed request IDs and cancellation until the actual flush.
use crate::{
    identity::Identity,
    lease::Pool,
    rpc::{Bridge, error, is_wait},
};
use futures_util::stream::{FuturesUnordered, StreamExt};
use serde_json::Value;
use std::{
    collections::HashMap,
    io::{self, BufRead, Write},
    time::Duration,
};
use tokio::{
    sync::{mpsc, oneshot},
    time::{Instant, sleep},
};

const MAX_WAITS: usize = 64;
const MAX_ORDINARY_AND_WAITING: usize = 96;
const MAX_CALLS: usize = 100;

type Input = io::Result<Vec<u8>>;
struct Reply {
    body: Value,
    receipt: Option<oneshot::Sender<()>>,
}
type Output = mpsc::Sender<Reply>;

fn read_stdin(input: mpsc::Sender<Input>) {
    // A blocking read must not prevent shutdown if the host closes stdout first.
    for line in io::stdin().lock().split(b'\n') {
        let failed = line.is_err();
        if input.blocking_send(line).is_err() || failed {
            break;
        }
    }
}

fn write_stdout(mut output: mpsc::Receiver<Reply>) -> io::Result<()> {
    let mut sink = io::stdout().lock();
    while let Some(frame) = output.blocking_recv() {
        if frame.receipt.as_ref().is_some_and(|r| r.is_closed()) {
            continue;
        }
        let mut bytes = serde_json::to_vec(&frame.body)?;
        bytes.push(b'\n');
        sink.write_all(&bytes)?;
        sink.flush()?;
        if let Some(r) = frame.receipt {
            let _ = r.send(());
        }
    }
    Ok(())
}

async fn reject(out: &Output, id: &Value, code: i32, why: &str) -> io::Result<()> {
    out.send(Reply {
        body: error(id, code, why),
        receipt: None,
    })
    .await
    .map_err(|_| io::ErrorKind::BrokenPipe.into())
}
async fn answer(bridge: &Bridge, msg: Value, wait: bool, out: &Output) {
    for body in bridge.forward(&msg, wait).await {
        let (tx, rx) = oneshot::channel();
        if out
            .send(Reply {
                body,
                receipt: Some(tx),
            })
            .await
            .is_err()
            || rx.await.is_err()
        {
            break;
        }
    }
}

struct Active {
    cancel: Option<oneshot::Sender<()>>,
    waiting: bool,
}
impl Active {
    fn cancel(&mut self) {
        if let Some(tx) = self.cancel.take() {
            let _ = tx.send(());
        }
    }
}

// JSON encoding preserves the distinction between integer 7 and string "7".
fn request_key(id: &Value) -> Option<String> {
    match id {
        Value::String(_) => Some(id.to_string()),
        Value::Number(n) if !n.to_string().contains(['.', 'e', 'E']) => Some(n.to_string()),
        _ => None,
    }
}
struct Request {
    body: Value,
    id: Option<String>,
    wait: bool,
    cancel: Option<oneshot::Receiver<()>>,
}
impl Request {
    async fn execute(self, bridge: &Bridge, out: &Output) -> (Option<String>, bool) {
        let action = answer(bridge, self.body, self.wait, out);
        if let Some(cancel) = self.cancel {
            tokio::select! {biased;_ = cancel=>{}, _ = action=>{}}
        } else {
            action.await
        }
        (self.id, self.wait)
    }
}

#[derive(Default)]
struct Dispatcher {
    pending: HashMap<String, Active>,
    waits: usize,
}
impl Dispatcher {
    async fn admit(
        &mut self,
        raw: Vec<u8>,
        calls: usize,
        out: &Output,
    ) -> io::Result<Option<Request>> {
        if raw.iter().all(u8::is_ascii_whitespace) {
            return Ok(None);
        }
        let Ok(msg) = serde_json::from_slice::<Value>(&raw) else {
            reject(out, &Value::Null, -32700, "Parse error: invalid JSON").await?;
            return Ok(None);
        };
        if !msg.is_object() {
            reject(out, &Value::Null, -32600, "Expected a JSON-RPC object.").await?;
            return Ok(None);
        }
        if msg["method"] == "notifications/cancelled" {
            if let Some(id) = request_key(&msg["params"]["requestId"])
                && let Some(active) = self.pending.get_mut(&id)
            {
                active.cancel()
            }
            return Ok(None);
        }
        let id = request_key(&msg["id"]);
        let invalid = if msg["id"].is_null() && msg["method"] == "tools/call" {
            Some("Tool requests require a request ID.")
        } else if !msg["id"].is_null() && id.is_none() {
            Some("Invalid request ID.")
        } else if id.as_ref().is_some_and(|id| self.pending.contains_key(id)) {
            Some("Duplicate in-flight request ID.")
        } else {
            None
        };
        if let Some(reason) = invalid {
            reject(out, &Value::Null, -32600, reason).await?;
            return Ok(None);
        }
        let wait = is_wait(&msg);
        if wait && self.waits >= MAX_WAITS
            || calls >= MAX_ORDINARY_AND_WAITING && msg["method"] != "ping"
            || calls >= MAX_CALLS
        {
            if id.is_some() {
                reject(
                    out,
                    &msg["id"],
                    -32000,
                    "Bridge busy. Retry the same operation.",
                )
                .await?;
            }
            return Ok(None);
        }
        let cancel = id.as_ref().map(|key| {
            let (tx, rx) = oneshot::channel();
            self.pending.insert(
                key.clone(),
                Active {
                    cancel: Some(tx),
                    waiting: wait,
                },
            );
            rx
        });
        if wait {
            self.waits += 1;
        }
        Ok(Some(Request {
            body: msg,
            id,
            wait,
            cancel,
        }))
    }

    async fn dispatch(
        &mut self,
        bridge: &Bridge,
        mut input: mpsc::Receiver<Input>,
        out: &Output,
    ) -> io::Result<()> {
        let mut calls = FuturesUnordered::new();
        let mut eof = false;
        let cfg = &bridge.auth.cfg;
        let idle = cfg.idle;
        let sweep = !idle.is_zero()
            && cfg
                .enrollment
                .as_ref()
                .is_some_and(|e| !matches!(e.identity, Identity::Ephemeral));
        let interval = (idle / 2).clamp(Duration::from_millis(30), Duration::from_secs(5));
        let clock = sleep(interval);
        tokio::pin!(clock);
        let mut releases = tokio::task::JoinSet::new();
        while !eof || !calls.is_empty() {
            // Poll admitted calls before reading a subsequent frame: this establishes
            // the per-identity FIFO position even when stdin already has a full batch.
            tokio::select! {
                biased;
                _ = out.closed() => return Err(io::ErrorKind::BrokenPipe.into()),
                Some((id, wait)) = calls.next(), if !calls.is_empty() => {
                    if let Some(id) = id {
                        self.pending.remove(&id);
                    }
                    if wait {
                        self.waits -= 1;
                    }
                }
                _ = releases.join_next(), if !releases.is_empty() => {}
                _ = &mut clock, if sweep => {
                    let batch = bridge.pool.expired(Some(idle));
                    if !batch.is_empty() {
                        releases.spawn(Pool::release(batch));
                    }
                    clock.as_mut().reset(Instant::now() + interval);
                }
                frame = input.recv(), if !eof => {
                    if let Some(raw) = frame {
                        if let Some(request) = self.admit(raw?, calls.len(), out).await? {
                            calls.push(request.execute(bridge, out));
                        }
                    } else {
                        eof = true;
                        for active in self.pending.values_mut().filter(|r| r.waiting) {
                            active.cancel();
                        }
                    }
                }
            }
        }
        while releases.join_next().await.is_some() {}
        Ok(())
    }
}

pub async fn serve(bridge: &Bridge) -> io::Result<()> {
    let (input_tx, input) = mpsc::channel(MAX_CALLS);
    let (out, replies) = mpsc::channel(128);
    std::thread::Builder::new()
        .name("stdin".into())
        .spawn(move || read_stdin(input_tx))?;
    let writing = std::thread::Builder::new()
        .name("stdout".into())
        .spawn(move || write_stdout(replies))?;
    let result = Dispatcher::default().dispatch(bridge, input, &out).await;
    drop(out);
    Pool::release(bridge.pool.expired(None)).await;
    writing
        .join()
        .map_err(|_| io::Error::other("writer failed"))??;
    result
}
