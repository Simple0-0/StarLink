//! Each owned process has one writer and one bounded reader. No ownership
//! primitive from this module is constructed for an already running endpoint.
use process_wrap::tokio::*;
use starlink_domain::{Code, Fault, Result};
use std::{
    process::{ExitStatus, Stdio},
    sync::{Arc, Mutex as SyncMutex},
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWrite, AsyncWriteExt, BufReader},
    process::{ChildStdin, ChildStdout, Command},
    sync::{Mutex, MutexGuard, watch},
    time::timeout,
};
use tokio_util::sync::CancellationToken;

pub const FRAME_LIMIT: u64 = 8 * 1024 * 1024;
pub const IO_TIMEOUT: Duration = Duration::from_secs(30);

pub fn driver(msg: impl Into<String>) -> Fault {
    Fault::new(Code::DriverError, msg)
}

pub fn command(program: &str) -> Command {
    let mut c = Command::new(program);
    for (k, _) in std::env::vars_os() {
        if k.to_string_lossy().to_ascii_uppercase().starts_with("MAM_") {
            c.env_remove(k);
        }
    }
    c
}
fn spawn(mut cmd: Command) -> Result<Box<dyn ChildWrapper>> {
    cmd.stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut spec = CommandWrap::from(cmd);
    spec.wrap(KillOnDrop);
    #[cfg(windows)]
    spec.wrap(CreationFlags(
        windows::Win32::System::Threading::CREATE_NO_WINDOW.0,
    ))
    .wrap(JobObject);
    #[cfg(unix)]
    spec.wrap(ProcessGroup::leader());
    spec.spawn()
        .map_err(|err| driver(format!("Native process could not be started ({:?}).", err.kind())))
}

// Dropping a write future (including task cancellation) after poll is not
// evidence that zero bytes reached the peer. Poison before releasing the slot.
struct PartialWrite<'a>(Option<&'a CancellationToken>);
impl Drop for PartialWrite<'_> {
    fn drop(&mut self) {
        if let Some(broken) = self.0 {
            broken.cancel()
        }
    }
}
async fn frame<W: AsyncWrite + Unpin>(
    writer: &mut W,
    data: &[u8],
    broken: &CancellationToken,
    period: Duration,
) -> Result<()> {
    if broken.is_cancelled() {
        return Err(driver("Native input pipe is closed."));
    }
    let mut guard = PartialWrite(Some(broken));
    timeout(period, async {
        writer.write_all(data).await?;
        writer.flush().await
    })
    .await
    .map_err(|_| driver("Native input exceeded the frame deadline."))?
    .map_err(|_| driver("Native input write interrupted."))?;
    guard.0 = None;
    Ok(())
}
pub struct Slot<'a> {
    pipe: MutexGuard<'a, Option<ChildStdin>>,
    broken: &'a CancellationToken,
}
impl Slot<'_> {
    pub async fn send(&mut self, data: &[u8]) -> Result<()> {
        let pipe = self
            .pipe
            .as_mut()
            .ok_or_else(|| driver("No writable native input."))?;
        frame(pipe, data, self.broken, Duration::from_secs(15)).await
    }
}

pub struct Process {
    input: Mutex<Option<ChildStdin>>,
    output: Mutex<BufReader<ChildStdout>>,
    stop: CancellationToken,
    exit: watch::Receiver<Option<ExitStatus>>,
    tail: Arc<SyncMutex<Vec<u8>>>,
}
impl Drop for Process {
    fn drop(&mut self) {
        self.stop.cancel()
    }
}
impl Process {
    pub fn start(cmd: Command) -> Result<Self> {
        let mut child = spawn(cmd)?;
        let input = child
            .stdin()
            .take()
            .ok_or_else(|| driver("No native input pipe."))?;
        let output = child
            .stdout()
            .take()
            .ok_or_else(|| driver("No native output pipe."))?;
        let mut errors = child
            .stderr()
            .take()
            .ok_or_else(|| driver("No native diagnostic pipe."))?;
        let stop = CancellationToken::new();
        let killer = stop.clone();
        let (finish, exit) = watch::channel(None);
        let tail = Arc::new(SyncMutex::new(Vec::new()));
        let stderr = tail.clone();
        tokio::spawn(async move {
            let mut buf = [0; 4096];
            while let Ok(n) = errors.read(&mut buf).await {
                if n == 0 {
                    break;
                }
                let mut t = stderr.lock().unwrap_or_else(|e| e.into_inner());
                t.extend_from_slice(&buf[..n]);
                let drain = t.len().saturating_sub(16384);
                t.drain(..drain);
            }
        });
        tokio::spawn(async move {
            let result = tokio::select! {
                status=child.wait()=>status,
                _=killer.cancelled()=>{let _=child.start_kill();child.wait().await}
            };
            if let Ok(status) = result {
                finish.send_replace(Some(status));
            }
            killer.cancel();
        });
        Ok(Self {
            input: Mutex::new(Some(input)),
            output: Mutex::new(BufReader::new(output)),
            stop,
            exit,
            tail,
        })
    }
    pub fn alive(&self) -> bool {
        !self.stop.is_cancelled() && self.exit.borrow().is_none()
    }
    pub async fn stopped(&self) {
        self.stop.cancelled().await
    }
    pub fn poison(&self) {
        self.stop.cancel()
    }
    pub async fn slot(&self) -> Result<Slot<'_>> {
        let pipe = self.input.lock().await;
        if !self.alive() || pipe.is_none() {
            return Err(driver("Native pipe is unavailable."));
        }
        Ok(Slot {
            pipe,
            broken: &self.stop,
        })
    }
    pub async fn next(&self) -> Result<Option<Vec<u8>>> {
        let mut reader = self.output.lock().await;
        let mut data = Vec::with_capacity(1024);
        let n = (&mut *reader)
            .take(FRAME_LIMIT + 1)
            .read_until(b'\n', &mut data)
            .await
            .map_err(|_| driver("Native output read failed."))?;
        if n == 0 {
            return Ok(None);
        }
        if n as u64 > FRAME_LIMIT || !data.ends_with(b"\n") {
            self.poison();
            return Err(driver("Native frame is too large or truncated."));
        }
        Ok(Some(data))
    }
    pub fn allocated_port(&self) -> Option<u16> {
        let bytes = self.tail.lock().unwrap_or_else(|e| e.into_inner());
        let text = String::from_utf8_lossy(&bytes);
        text.lines()
            .find_map(|line| {
                line.trim()
                    .strip_prefix("Allocated port ")?
                    .split_once(" for remote forward")?
                    .0
                    .parse::<u16>()
                    .ok()
            })
            .filter(|p| *p > 0)
    }
    async fn status(&self) -> Result<ExitStatus> {
        let mut exit = self.exit.clone();
        let status = *exit
            .wait_for(|v| v.is_some())
            .await
            .map_err(|_| driver("Runtime lost its child status."))?;
        status.ok_or_else(|| driver("Native process did not exit cleanly."))
    }
    pub async fn close(&self) -> Result<()> {
        match timeout(Duration::from_secs(4), async {
            self.input.lock().await.take();
            self.status().await
        })
        .await
        {
            Ok(status) => {
                status?;
            }
            Err(_) => {
                self.poison();
                timeout(Duration::from_secs(4), self.status())
                    .await
                    .map_err(|_| driver("Timed out reaping owned runtime."))??;
            }
        }
        Ok(())
    }
    pub async fn capture(cmd: Command, stdin: &[u8], bound: u64, period: Duration) -> Result<Vec<u8>> {
        let child = Self::start(cmd)?;
        timeout(period, async {
            let feed = async {
                let mut input = child
                    .input
                    .lock()
                    .await
                    .take()
                    .ok_or_else(|| driver("No input pipe."))?;
                if !stdin.is_empty() {
                    frame(&mut input, stdin, &child.stop, period).await?
                }
                Ok::<_, Fault>(())
            };
            let collect = async {
                let mut bytes = Vec::new();
                (&mut *child.output.lock().await)
                    .take(bound + 1)
                    .read_to_end(&mut bytes)
                    .await
                    .map_err(|_| driver("Native command read failed."))?;
                if bytes.len() as u64 > bound {
                    return Err(driver("Native command exceeded its output limit."));
                }
                Ok(bytes)
            };
            let (_, bytes) = tokio::try_join!(feed, collect)?;
            let status = child.status().await?;
            if !status.success() {
                return Err(driver(format!("Native command exited with {status}.")));
            }
            Ok(bytes)
        })
        .await
        .map_err(|_| driver("Native control operation timed out."))?
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn incomplete_frame_closes_slot_even_when_cancelled() {
        let (mut tx, mut rx) = tokio::io::duplex(3);
        let poison = CancellationToken::new();
        assert!(
            timeout(
                Duration::from_millis(20),
                frame(&mut tx, b"unconfirmed", &poison, IO_TIMEOUT)
            )
            .await
            .is_err()
        );
        assert!(poison.is_cancelled());
        let mut got = [0; 3];
        rx.read_exact(&mut got).await.unwrap();
        assert_eq!(&got, b"unc");
        assert!(frame(&mut tx, b"wrong", &poison, IO_TIMEOUT).await.is_err());
    }
}
