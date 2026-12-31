//! File primitives shared by the v2 resume store and Claude's one-shot records.
//! All potentially blocking file operations run outside the async dispatcher.
use crate::{Fault, Res};
use sha2::{Digest, Sha256};
#[cfg(unix)]
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::{
    env,
    fs::{self, File, OpenOptions},
    io::{ErrorKind, Read, Write},
    path::{Path, PathBuf},
    time::{SystemTime, UNIX_EPOCH},
};

pub fn directory(explicit: Option<PathBuf>, leaf: &str) -> Result<PathBuf, &'static str> {
    if let Some(p) = explicit {
        return Ok(p);
    }
    let var = |name: &str| {
        env::var_os(name)
            .filter(|v| !v.is_empty())
            .map(PathBuf::from)
    };
    #[cfg(windows)]
    let base = var("LOCALAPPDATA")
        .or_else(|| env::home_dir().map(|p| p.join("AppData/Local")))
        .map(|p| p.join("MultiAgentMCP"));
    #[cfg(unix)]
    let base = var("XDG_STATE_HOME")
        .or_else(|| env::home_dir().map(|p| p.join(".local/state")))
        .map(|p| p.join("multi-agent-mcp"));
    base.map(|p| p.join(leaf))
        .ok_or("Cannot locate the current user's state directory")
}

pub fn millis() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as i64
}

pub fn digest(text: &str) -> String {
    format!("{:x}", Sha256::digest(text.as_bytes()))[..32].to_owned()
}

pub fn random<const N: usize>() -> Res<[u8; N]> {
    let mut bytes = [0; N];
    getrandom::fill(&mut bytes).map_err(|_| Fault::corrupt())?;
    Ok(bytes)
}
pub fn nonce() -> Res<String> {
    let mut bytes = random::<10>()?;
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    Ok(bytes.iter().map(|x| format!("{x:02x}")).collect())
}

fn private_file() -> OpenOptions {
    #[cfg(windows)]
    let opts = OpenOptions::new();
    #[cfg(unix)]
    let mut opts = OpenOptions::new();
    #[cfg(unix)]
    opts.mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    opts
}

/// Locks the same file as the Python SDK. Whole-file exclusive locks conflict
/// with the SDK's byte zero on Windows and use flock on Linux. No sentinel writes.
pub fn exclusive(path: &Path) -> Res<File> {
    let mut dir = fs::DirBuilder::new();
    dir.recursive(true);
    #[cfg(unix)]
    dir.mode(0o700);
    dir.create(path.parent().ok_or_else(Fault::corrupt)?)
        .map_err(|_| Fault::corrupt())?;
    let file = private_file()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(path)
        .map_err(|_| Fault::corrupt())?;
    file.lock().map_err(|_| Fault::corrupt())?;
    Ok(file)
}

fn validate_private(file: &File) -> std::io::Result<()> {
    let meta = file.metadata()?;
    if !meta.is_file() {
        return Err(ErrorKind::InvalidData.into());
    }
    #[cfg(unix)]
    // SAFETY: geteuid has no arguments and never modifies memory.
    if meta.uid() != unsafe { libc::geteuid() } || meta.mode() & 0o077 != 0 {
        return Err(ErrorKind::PermissionDenied.into());
    }
    Ok(())
}

pub fn read(path: &Path) -> Res<Option<Vec<u8>>> {
    let mut file = match private_file().read(true).open(path) {
        Ok(f) => f,
        Err(e) if e.kind() == ErrorKind::NotFound => return Ok(None),
        Err(_) => return Err(Fault::corrupt()),
    };
    validate_private(&file).map_err(|_| Fault::corrupt())?;
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes).map_err(|_| Fault::corrupt())?;
    Ok(Some(bytes))
}

pub fn persist(path: &Path, value: &serde_json::Value) -> Res<()> {
    let dir = path.parent().ok_or_else(Fault::corrupt)?;
    let temp = dir.join(format!(".{}.tmp", nonce()?));
    let mut file = private_file()
        .write(true)
        .create_new(true)
        .open(&temp)
        .map_err(|_| Fault::corrupt())?;
    let result = (|| -> std::io::Result<()> {
        // On a mount without POSIX permissions, fail before writing the first secret.
        validate_private(&file)?;
        file.write_all(&serde_json::to_vec_pretty(value)?)?;
        file.sync_all()?;
        drop(file);
        fs::rename(&temp, path)?;
        #[cfg(unix)]
        File::open(dir)?.sync_all()?;
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(temp);
        return Err(Fault::corrupt());
    }
    Ok(())
}

#[cfg(windows)]
pub const ENCODING: &str = "dpapi_b64";
#[cfg(unix)]
pub const ENCODING: &str = "posix_0600_b64";

#[cfg(unix)]
pub fn protected_bytes(data: &[u8], _protect: bool) -> Res<Vec<u8>> {
    Ok(data.to_vec())
}

#[cfg(windows)]
pub fn protected_bytes(data: &[u8], protect: bool) -> Res<Vec<u8>> {
    use std::ptr::{null, null_mut};
    use windows_sys::Win32::{
        Foundation::LocalFree,
        Security::Cryptography::{
            CRYPT_INTEGER_BLOB, CRYPTPROTECT_UI_FORBIDDEN, CryptProtectData, CryptUnprotectData,
        },
    };
    let input = CRYPT_INTEGER_BLOB {
        cbData: data.len().try_into().map_err(|_| Fault::corrupt())?,
        pbData: data.as_ptr().cast_mut(),
    };
    let mut output = CRYPT_INTEGER_BLOB::default();
    let label = "MultiAgentMCP Client Protected Secret\0"
        .encode_utf16()
        .collect::<Vec<_>>();
    // SAFETY: both buffers remain live during synchronous DPAPI calls. Copy
    // Windows-owned output before freeing it exactly once with LocalFree.
    unsafe {
        let ok = if protect {
            CryptProtectData(
                &input,
                label.as_ptr(),
                null(),
                null(),
                null(),
                CRYPTPROTECT_UI_FORBIDDEN,
                &mut output,
            )
        } else {
            CryptUnprotectData(
                &input,
                null_mut(),
                null(),
                null(),
                null(),
                CRYPTPROTECT_UI_FORBIDDEN,
                &mut output,
            )
        };
        if ok == 0 || output.pbData.is_null() {
            return Err(Fault::corrupt());
        }
        let bytes = std::slice::from_raw_parts(output.pbData, output.cbData as usize).to_vec();
        LocalFree(output.pbData.cast());
        Ok(bytes)
    }
}
