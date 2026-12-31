mod open;

use crate::{
    error::{Failure, Result},
    signals::Signal,
};
use crossbeam_channel::{Receiver, Sender};
use rusqlite::{Connection, TransactionBehavior};
use starlink_domain::wire::{MonotonicIds, now};
use std::{
    ops::Deref,
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering},
    },
    thread,
    time::{Duration, Instant},
};
use tokio::sync::{Semaphore, broadcast, oneshot};

const CAPACITY: usize = 256;
const FINALIZERS: usize = 64;
const BUDGET: Duration = Duration::from_secs(30);
const READERS: usize = 3;
type Job = Box<dyn FnOnce(&mut Connection, &mut MonotonicIds) + Send>;

#[derive(Default)]
struct Metrics {
    committed: AtomicU64,
    rolled_back: AtomicU64,
    rejected: AtomicU64,
    cancelled: AtomicU64,
    queue_ns: AtomicU64,
    lock_ns: AtomicU64,
    write_ns: AtomicU64,
    read_ns: AtomicU64,
}

#[derive(Clone)]
pub struct Db {
    readers: Sender<Option<Job>>,
    writer: Sender<Option<Job>>,
    events: broadcast::Sender<Signal>,
    budget: Arc<Semaphore>,
    finalizers: Arc<Semaphore>,
    metrics: Arc<Metrics>,
}

pub struct Store {
    pub db: Db,
    threads: Vec<thread::JoinHandle<()>>,
}

pub struct Write<'a> {
    sql: &'a Connection,
    ids: &'a mut MonotonicIds,
    events: Vec<Signal>,
    pub at: i64,
}
impl Deref for Write<'_> {
    type Target = Connection;
    fn deref(&self) -> &Connection {
        self.sql
    }
}
impl Write<'_> {
    pub fn allocate(&mut self) -> Result<i64> {
        Ok(self.ids.allocate(self.at)?)
    }
    pub fn notify(&mut self, change: Signal) {
        if matches!(change, Signal::Projects | Signal::Directory) {
            if matches!(change, Signal::Projects) {
                self.events.retain(|ev| !matches!(ev, Signal::ChatProject(_)));
            }
            if self
                .events
                .iter()
                .any(|ev| std::mem::discriminant(ev) == std::mem::discriminant(&change))
            {
                return;
            }
        }
        if let Signal::Delivery(chat) = change
            && self
                .events
                .iter()
                .any(|ev| matches!(ev,Signal::Delivery(id) if *id==chat))
        {
            return;
        }
        self.events.push(change);
    }
}

impl Store {
    pub fn open(path: &Path) -> Result<Self> {
        let owner = Arc::new(open::ExclusiveStore::acquire(path)?);
        let (writer, ids) = owner.open()?;
        let (tx, rx) = crossbeam_channel::bounded(CAPACITY + FINALIZERS + 1);
        let (read, r_rx) = crossbeam_channel::bounded(CAPACITY + READERS);
        let mut threads = vec![Self::spawn(writer, rx, owner.clone(), ids, "sqlite-writer")?];
        for _ in 0..READERS {
            threads.push(Self::spawn(
                owner.reader()?,
                r_rx.clone(),
                owner.clone(),
                MonotonicIds::after(0),
                "sqlite-reader",
            )?);
        }
        let db = Db {
            writer: tx,
            readers: read,
            events: broadcast::channel(128).0,
            budget: Arc::new(Semaphore::new(CAPACITY)),
            finalizers: Arc::new(Semaphore::new(FINALIZERS)),
            metrics: Arc::default(),
        };
        Ok(Self { db, threads })
    }
    fn spawn(
        mut conn: Connection,
        queue: Receiver<Option<Job>>,
        lock: Arc<open::ExclusiveStore>,
        mut ids: MonotonicIds,
        label: &str,
    ) -> Result<thread::JoinHandle<()>> {
        Ok(thread::Builder::new().name(label.to_owned()).spawn(move || {
            while let Ok(Some(task)) = queue.recv() {
                // Unwind drops the transaction and response sender. Don't reuse a dirty connection.
                if std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| task(&mut conn, &mut ids)))
                    .is_err()
                {
                    eprintln!("Database request panicked; transaction aborted");
                }
                if !conn.is_autocommit() {
                    eprintln!("Connection did not leave transaction; retiring worker");
                    break;
                }
            }
            drop(conn);
            drop(lock);
        })?)
    }
    // Only called after network, streams and delivery owners have drained.
    pub fn finish(mut self) -> Result<serde_json::Value> {
        self.db.budget.close();
        self.db.finalizers.close();
        for _ in 0..READERS {
            let _ = self.db.readers.send(None);
        }
        let _ = self.db.writer.send(None);
        for thread in self.threads.drain(..) {
            thread
                .join()
                .map_err(|_| Failure::store("Database worker failed."))?;
        }
        let m = &self.db.metrics;
        let load = |n: &AtomicU64| n.load(Ordering::Relaxed);
        Ok(
            serde_json::json!({"committed":load(&m.committed),"rolled_back":load(&m.rolled_back),"rejected":load(&m.rejected),"cancelled":load(&m.cancelled),"queue_ns":load(&m.queue_ns),"lock_ns":load(&m.lock_ns),"read_ns":load(&m.read_ns),"write_ns":load(&m.write_ns)}),
        )
    }
}

impl Db {
    pub fn interaction_changed(&self) {
        let _ = self.events.send(Signal::Interaction);
    }
    pub fn subscribe(&self) -> broadcast::Receiver<Signal> {
        self.events.subscribe()
    }
    pub async fn read<T, F>(&self, f: F) -> Result<T>
    where
        T: Send + 'static,
        F: FnOnce(&Connection) -> Result<T> + Send + 'static,
    {
        self.schedule(Access::Read, move |w| f(w.sql)).await
    }
    pub async fn write<T, F>(&self, f: F) -> Result<T>
    where
        T: Send + 'static,
        F: FnOnce(&mut Write<'_>) -> Result<T> + Send + 'static,
    {
        self.schedule(Access::Write, f).await
    }
    // One single-use terminal reservation per admitted stream or dispatch. These
    // jobs share the writer's FIFO, but cannot be rejected by normal load.
    pub fn reserve_finish(&self) -> FinishPermit {
        FinishPermit(self.clone())
    }
    async fn schedule<T, F>(&self, access: Access, f: F) -> Result<T>
    where
        T: Send + 'static,
        F: FnOnce(&mut Write<'_>) -> Result<T> + Send + 'static,
    {
        let start = Instant::now();
        let end = start + BUDGET;
        let m = self.metrics.clone();
        let events = self.events.clone();
        let permit = if matches!(access, Access::Finish) {
            Some(
                tokio::time::timeout(BUDGET, self.finalizers.clone().acquire_owned())
                    .await
                    .map_err(|_| Failure::busy())?
                    .map_err(|_| Failure::closing())?,
            )
        } else {
            Some(self.budget.clone().try_acquire_owned().map_err(|_| {
                m.rejected.fetch_add(1, Ordering::Relaxed);
                if self.budget.is_closed() {
                    Failure::closing()
                } else {
                    Failure::busy()
                }
            })?)
        };
        let (send, receive) = oneshot::channel();
        let writing = !matches!(access, Access::Read);
        let queue = if writing { &self.writer } else { &self.readers };
        let work: Job = Box::new(move |conn, ids| {
            let _admitted = permit;
            let entered = Instant::now();
            m.queue_ns
                .fetch_add(start.elapsed().as_nanos() as u64, Ordering::Relaxed);
            let live = || {
                if send.is_closed() && !matches!(access, Access::Finish) {
                    m.cancelled.fetch_add(1, Ordering::Relaxed);
                    return Err(Failure::closing());
                }
                if Instant::now() >= end {
                    return Err(Failure::busy());
                }
                Ok(())
            };
            let run = || -> Result<T> {
                live()?;
                conn.busy_timeout(end.saturating_duration_since(Instant::now()))?;
                let tx = conn.transaction_with_behavior(if writing {
                    TransactionBehavior::Immediate
                } else {
                    TransactionBehavior::Deferred
                })?;
                let locked = Instant::now();
                m.lock_ns
                    .fetch_add(entered.elapsed().as_nanos() as u64, Ordering::Relaxed);
                live()?;
                let mut context = Write {
                    sql: &tx,
                    ids,
                    events: Vec::new(),
                    at: now(),
                };
                // This is the point of no return. A dropped caller cannot interrupt
                // SQL, the command receipt, or the commit-dependent notifications.
                let result = f(&mut context)?;
                let pending = context.events;
                tx.commit()?;
                let metric = if writing { &m.write_ns } else { &m.read_ns };
                metric.fetch_add(locked.elapsed().as_nanos() as u64, Ordering::Relaxed);
                for event in pending {
                    let _ = events.send(event);
                }
                Ok(result)
            };
            let result = run();
            if result.is_ok() {
                &m.committed
            } else {
                &m.rolled_back
            }
            .fetch_add(1, Ordering::Relaxed);
            let _ = send.send(result);
        });
        queue.try_send(Some(work)).map_err(|_| Failure::closing())?;
        receive
            .await
            .map_err(|_| Failure::store("Database worker unavailable."))?
    }
}
#[derive(Clone, Copy)]
enum Access {
    Read,
    Write,
    Finish,
}
pub struct FinishPermit(Db);
impl FinishPermit {
    pub async fn execute<T, F>(self, f: F) -> Result<T>
    where
        T: Send + 'static,
        F: FnOnce(&mut Write<'_>) -> Result<T> + Send + 'static,
    {
        self.0.schedule(Access::Finish, f).await
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn saturated_admission_preserves_the_terminal_lane() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(&dir.path().join("bounded.db")).unwrap();
        let terminal = store.db.reserve_finish();
        let (owned, entered) = oneshot::channel();
        let (tx, rx) = crossbeam_channel::bounded(1);
        let db = store.db.clone();
        let first = tokio::spawn(async move {
            db.write(move |_| {
                owned.send(()).unwrap();
                rx.recv_timeout(Duration::from_secs(4)).unwrap();
                Ok(())
            })
            .await
        });
        entered.await.unwrap();
        let mut waiting = tokio::task::JoinSet::new();
        for _ in 1..CAPACITY {
            let db = store.db.clone();
            waiting.spawn(async move { db.write(|_| Ok(())).await });
        }
        while store.db.budget.available_permits() != 0 {
            tokio::task::yield_now().await;
        }
        assert_eq!(
            store.db.read(|_| Ok(())).await.unwrap_err().code,
            starlink_domain::Code::RuntimeBusy
        );
        let finishing = tokio::spawn(async move {
            terminal
                .execute(|w| {
                    w.execute(
                        "INSERT INTO blob_cleanup_outbox VALUES(9,'finish','test',0,1,NULL)",
                        [],
                    )?;
                    Ok(())
                })
                .await
        });
        while store.db.finalizers.available_permits() == FINALIZERS {
            tokio::task::yield_now().await;
        }
        tx.send(()).unwrap();
        first.await.unwrap().unwrap();
        while let Some(item) = waiting.join_next().await {
            item.unwrap().unwrap();
        }
        finishing.await.unwrap().unwrap();
        assert_eq!(store.finish().unwrap()["rejected"], 1);
    }
    #[tokio::test]
    async fn lock_wait_cancellation_and_rollback_publish_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("busy.db");
        let store = Store::open(&file).unwrap();
        let db = store.db.clone();
        let mut events = db.subscribe();
        let holder = Connection::open(&file).unwrap();
        holder.execute_batch("BEGIN IMMEDIATE").unwrap();
        let request = tokio::spawn(async move {
            db.write(|w| {
                w.execute(
                    "INSERT INTO blob_cleanup_outbox VALUES(1,'never','test',0,1,NULL)",
                    [],
                )?;
                w.notify(Signal::Directory);
                Ok(())
            })
            .await
        });
        while store.db.metrics.queue_ns.load(Ordering::Relaxed) == 0 {
            tokio::task::yield_now().await;
        }
        request.abort();
        let _ = request.await;
        holder.execute_batch("ROLLBACK").unwrap();
        let failure = store
            .db
            .write::<(), _>(|w| {
                w.execute(
                    "INSERT INTO blob_cleanup_outbox VALUES(2,'rollback','test',0,1,NULL)",
                    [],
                )?;
                w.notify(Signal::Directory);
                Err(Failure::conflict("rollback"))
            })
            .await;
        assert!(failure.is_err());
        let count = store
            .db
            .read(|db| {
                Ok(db.query_row("SELECT count(*) FROM blob_cleanup_outbox", [], |r| {
                    r.get::<_, i64>(0)
                })?)
            })
            .await
            .unwrap();
        assert_eq!(count, 0);
        assert!(matches!(
            events.try_recv(),
            Err(broadcast::error::TryRecvError::Empty)
        ));
        store.finish().unwrap();
    }
    #[test]
    fn compiled_sqlite() {
        let db = Connection::open_in_memory().unwrap();
        let options = db
            .prepare("PRAGMA compile_options")
            .unwrap()
            .query_map([], |r| r.get::<_, String>(0))
            .unwrap()
            .collect::<rusqlite::Result<Vec<_>>>()
            .unwrap();
        println!("SQLite {} {}", rusqlite::version(), options.join(","));
        assert!(rusqlite::version_number() >= 3_051_003);
        assert!(options.iter().any(|k| k == "THREADSAFE=1"));
    }
    #[tokio::test]
    async fn lock_ddl_and_snapshots() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("test.db");
        let store = Store::open(&file).unwrap();
        assert!(Store::open(&dir.path().join("./test.db")).is_err());
        assert!(
            store
                .db
                .read(|db| Ok(db.execute("DELETE FROM command_ledger", [])?))
                .await
                .is_err()
        );
        store.finish().unwrap();
        Store::open(&file).unwrap().finish().unwrap();
        Connection::open(&file)
            .unwrap()
            .execute_batch("DROP TRIGGER remove_deleted_chat_projects")
            .unwrap();
        assert!(Store::open(&file).is_err());
    }
    #[tokio::test]
    async fn cancel_before_and_after_writer_acquisition() {
        let dir = tempfile::tempdir().unwrap();
        let store = Store::open(&dir.path().join("test.db")).unwrap();
        let db = store.db.clone();
        let (owned, entered) = oneshot::channel();
        let mut events = db.subscribe();
        let (hold, release) = crossbeam_channel::bounded(1);
        let first = tokio::spawn(async move {
            db.write(move |w| {
                let _ = owned.send(());
                release.recv().unwrap();
                w.execute(
                    "INSERT INTO blob_cleanup_outbox VALUES (1,'one','test',0,1,NULL)",
                    [],
                )?;
                w.notify(Signal::Lease);
                Ok(())
            })
            .await
        });
        entered.await.unwrap();
        first.abort();
        let db = store.db.clone();
        let next = tokio::spawn(async move {
            db.write(|w| {
                w.execute("DELETE FROM blob_cleanup_outbox", [])?;
                Ok(())
            })
            .await
        });
        tokio::task::yield_now().await;
        next.abort();
        let _ = next.await;
        hold.send(()).unwrap();
        events.recv().await.unwrap();
        assert_eq!(
            store
                .db
                .read(
                    |db| Ok(db.query_row("SELECT count(*) FROM blob_cleanup_outbox", [], |r| r
                        .get::<_, i64>(0))?)
                )
                .await
                .unwrap(),
            1
        );
        let metrics = store.finish().unwrap();
        assert_eq!(metrics["cancelled"], 1);
    }
}

pub mod records;
