//! Transport-owned resources. Launch commands, shell quotation and SSH
//! configuration never enter the collaboration or interaction state machine.
use crate::{
    native::Check,
    process::{IO_TIMEOUT, Process, command, driver},
};
use serde_json::Value;
use starlink_domain::{Fault, Result, environment::Definition};
use std::{collections::HashMap, path::Path, time::Duration};
use tokio::{io::AsyncWriteExt, process::Command};

pub type Secrets = HashMap<String, String>;

fn quote(x: &str) -> String {
    format!("'{}'", x.replace('\'', "'\\''"))
}
fn extract(v: &Value) -> Vec<String> {
    v.as_array()
        .into_iter()
        .flatten()
        .filter_map(Value::as_str)
        .map(str::to_string)
        .collect()
}
pub fn check(step: &str, ok: bool, detail: impl Into<String>) -> Check {
    Check {
        step: step.into(),
        ok,
        detail: detail.into(),
        role: None,
        path: None,
    }
}

#[derive(Clone)]
struct Remote {
    target: String,
    flags: Vec<String>,
}
impl Remote {
    fn new(spec: &Value, secrets: &Secrets) -> Result<Self> {
        let host = spec["host"].as_str().unwrap_or_default();
        let user = spec["username"].as_str().unwrap_or_default();
        if [host, user]
            .iter()
            .any(|x| x.is_empty() || x.starts_with('-') || x.contains(['@', '\r', '\n', '\0', ' ']))
        {
            return Err(Fault::invalid("Invalid SSH destination."));
        }
        let mut flags = vec![
            "-T".into(),
            "-oBatchMode=yes".into(),
            format!("-oConnectTimeout={}", spec["connect_timeout_seconds"]),
            format!("-oServerAliveInterval={}", spec["server_alive_interval_seconds"]),
            "-oServerAliveCountMax=3".into(),
            format!(
                "-oStrictHostKeyChecking={}",
                if spec["host_key_policy"] == "accept_new" {
                    "accept-new"
                } else {
                    "yes"
                }
            ),
            "-p".into(),
            spec["port"].to_string(),
        ];
        if let Some(path) = spec["known_hosts_path"].as_str() {
            if path.contains(['\r', '\n', '"']) {
                return Err(Fault::invalid("Invalid SSH known hosts path."));
            }
            flags.push(format!("-oUserKnownHostsFile=\"{}\"", path.replace('\\', "/")));
        }
        if let Some(key) = spec["credential_ref"].as_str() {
            let path = secrets
                .get(key)
                .filter(|v| !v.is_empty())
                .ok_or_else(|| driver("Missing required SSH identity reference."))?;
            flags.extend(["-oIdentitiesOnly=yes".into(), "-i".into(), path.clone()]);
        }
        Ok(Self {
            target: format!("{user}@{host}"),
            flags,
        })
    }
    fn command(&self, script: &str) -> Command {
        let mut c = command("ssh");
        c.args(&self.flags).arg(&self.target).arg(script);
        c
    }
    async fn run(&self, script: &str, input: &[u8], limit: u64) -> Result<Vec<u8>> {
        Process::capture(self.command(script), input, limit, IO_TIMEOUT).await
    }
    async fn text(&self, script: &str) -> Result<String> {
        String::from_utf8(self.run(script, b"", 65536).await?)
            .map_err(|_| driver("Remote host returned invalid UTF-8."))
    }
}

#[derive(Clone)]
pub struct Host {
    remote: Option<Remote>,
    argv: Vec<String>,
    pub extra: Vec<String>,
    environment: Secrets,
    callback: Value,
}

pub struct PrivateDirectory {
    local: Option<tempfile::TempDir>,
    remote: Option<Remote>,
    pub path: String,
}
impl PrivateDirectory {
    pub fn file(&self, name: &str) -> String {
        if self.remote.is_some() {
            format!("{}/{name}", self.path)
        } else {
            Path::new(&self.path).join(name).to_string_lossy().into_owned()
        }
    }
    pub async fn put(&self, name: &str, bytes: &[u8]) -> Result<String> {
        if name.is_empty()
            || name.starts_with('.')
            || !name
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c))
        {
            return Err(driver("Invalid temporary file name."));
        }
        let path = self.file(name);
        if let Some(ssh) = &self.remote {
            ssh.run(&format!("set -Ce; umask 077; cat > {}", quote(&path)), bytes, 128)
                .await?;
        } else {
            let mut options = tokio::fs::OpenOptions::new();
            options.create_new(true).write(true);
            #[cfg(unix)]
            options.mode(0o600);
            let mut f = options
                .open(&path)
                .await
                .map_err(|_| driver("Unable to create private configuration."))?;
            f.write_all(bytes)
                .await
                .map_err(|_| driver("Unable to write private configuration."))?;
            f.flush()
                .await
                .map_err(|_| driver("Private configuration was not flushed."))?;
        }
        Ok(path)
    }
    pub async fn close(mut self) -> Result<()> {
        if let Some(ssh) = self.remote.take() {
            ssh.run(&cleanup_script(&self.path), b"", 128).await?;
        }
        if let Some(dir) = self.local.take()
            && let Err(e) = tokio::task::spawn_blocking(move || dir.close())
                .await
                .map_err(|_| driver("Local cleanup cancelled."))?
            && e.kind() != std::io::ErrorKind::NotFound
        {
            return Err(driver("Unable to remove private directory."));
        }
        Ok(())
    }
}
fn cleanup_script(path: &str) -> String {
    format!("test ! -d {0}/owned && rm -rf -- {0}", quote(path))
}
impl Drop for PrivateDirectory {
    fn drop(&mut self) {
        if let Some(remote) = self.remote.take()
            && let Ok(handle) = tokio::runtime::Handle::try_current()
        {
            let script = cleanup_script(&self.path);
            handle.spawn(async move {
                if remote.run(&script, b"", 128).await.is_err() {
                    eprintln!("Remote temporary directory cleanup unconfirmed.")
                }
            });
        }
    }
}
pub struct Callback {
    pub url: String,
    tunnel: Option<Process>,
}
impl Callback {
    pub async fn lost(&self) {
        match &self.tunnel {
            Some(p) => p.stopped().await,
            None => std::future::pending().await,
        }
    }
    pub async fn close(&self) {
        if let Some(t) = &self.tunnel {
            t.poison();
            let _ = t.close().await;
        }
    }
    pub fn alive(&self) -> bool {
        self.tunnel.as_ref().is_none_or(Process::alive)
    }
}

impl Host {
    pub fn new(def: &Definition, secrets: &Secrets) -> Result<Self> {
        let launch = def
            .launch
            .as_ref()
            .ok_or_else(|| driver("Missing command definition."))?;
        let remote = (def.transport["kind"] == "ssh_process")
            .then(|| Remote::new(&def.transport, secrets))
            .transpose()?;
        let argv = extract(&launch["command"]);
        if argv.is_empty() {
            return Err(driver("Empty launch command."));
        }
        let mut environment: Secrets = serde_json::from_value(launch["env"].clone())
            .map_err(|_| driver("Invalid runtime environment."))?;
        for (key, reference) in launch["env_secret_refs"].as_object().into_iter().flatten() {
            let value = reference
                .as_str()
                .and_then(|r| secrets.get(r))
                .ok_or_else(|| driver(format!("Missing secret reference for {key}.")))?;
            environment.insert(key.clone(), value.clone());
        }
        Ok(Self {
            remote,
            argv,
            extra: extract(&launch["extra_args"]),
            environment,
            callback: def.callback.clone().unwrap_or_default(),
        })
    }
    pub fn plain_claude(&self) -> bool {
        self.argv.len() == 1
            && matches!(
                self.argv[0]
                    .rsplit(['/', '\\'])
                    .next()
                    .unwrap_or_default()
                    .to_ascii_lowercase()
                    .as_str(),
                "claude" | "claude.exe"
            )
    }
    pub fn carries(&self, word: &str) -> bool {
        self.argv.iter().any(|x| x == word)
    }
    pub fn ends_in(&self, word: &str) -> bool {
        self.argv.last().is_some_and(|x| x == word)
    }
    pub async fn optional_text(&self, path: &str) -> Result<Option<String>> {
        let exists = if let Some(r) = &self.remote {
            r.text(&format!(
                "if test -f {};then echo found;else echo absent;fi",
                quote(path)
            ))
            .await?
            .trim()
                == "found"
        } else {
            tokio::fs::try_exists(path)
                .await
                .map_err(|_| driver("Could not verify configuration file."))?
        };
        if !exists {
            return Ok(None);
        }
        let data = self.read(path, 8 * 1024 * 1024).await?;
        Ok(Some(
            String::from_utf8(data).map_err(|_| driver("Native configuration is not UTF-8."))?,
        ))
    }
    pub fn ssh(&self) -> bool {
        self.remote.is_some()
    }
    pub fn variable(&self, name: &str) -> Option<String> {
        self.environment.get(name).cloned().or_else(|| {
            if self.ssh() {
                None
            } else {
                std::env::var(name).ok()
            }
        })
    }
    pub fn join(&self, dir: &str, path: &str) -> String {
        if self.ssh() {
            format!("{}/{}", dir.trim_end_matches('/'), path)
        } else {
            Path::new(dir).join(path).to_string_lossy().into_owned()
        }
    }
    pub async fn home(&self) -> Result<String> {
        let home_key = if !self.ssh() && cfg!(windows) {
            "USERPROFILE"
        } else {
            "HOME"
        };
        let home = if let Some(root) = self.environment.get(home_key) {
            root.clone()
        } else if let Some(r) = &self.remote {
            r.text("printf '%s' \"$HOME\"").await?
        } else {
            std::env::home_dir()
                .ok_or_else(|| driver("User home directory unavailable."))?
                .to_string_lossy()
                .into_owned()
        };
        if home.is_empty() || home.contains(['\n', '\r']) || self.ssh() && !home.starts_with('/') {
            return Err(driver("Invalid native home directory."));
        }
        Ok(home)
    }
    pub async fn private_dir(&self) -> Result<PrivateDirectory> {
        if let Some(remote) = &self.remote {
            let path = remote
                .text("umask 077; mktemp -d /tmp/starlink.XXXXXXXXXXXX")
                .await?
                .trim()
                .to_owned();
            if !path
                .strip_prefix("/tmp/starlink.")
                .is_some_and(|suffix| suffix.len() == 12 && suffix.bytes().all(|x| x.is_ascii_alphanumeric()))
            {
                return Err(driver("Invalid private directory returned by SSH."));
            }
            return Ok(PrivateDirectory {
                local: None,
                remote: Some(remote.clone()),
                path,
            });
        }
        let dir = tokio::task::spawn_blocking(|| {
            let mut builder = tempfile::Builder::new();
            builder.prefix("starlink.").rand_bytes(12);
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                builder.permissions(std::fs::Permissions::from_mode(0o700));
            }
            builder.tempdir()
        })
        .await
        .map_err(|_| driver("Temporary directory task failed."))?
        .map_err(|_| driver("Unable to create private directory."))?;
        let path = dir
            .path()
            .to_str()
            .ok_or_else(|| driver("Unsupported temporary directory encoding."))?
            .to_owned();
        Ok(PrivateDirectory {
            local: Some(dir),
            remote: None,
            path,
        })
    }
    pub async fn read(&self, path: &str, limit: u64) -> Result<Vec<u8>> {
        if let Some(ssh) = &self.remote {
            return ssh.run(&format!("cat -- {}", quote(path)), b"", limit).await;
        }
        use tokio::io::AsyncReadExt;
        let file = tokio::fs::File::open(path)
            .await
            .map_err(|_| driver("Native file unavailable."))?;
        let mut bytes = Vec::new();
        file.take(limit + 1)
            .read_to_end(&mut bytes)
            .await
            .map_err(|_| driver("Native file read failed."))?;
        if bytes.len() as u64 > limit {
            return Err(driver("Native file too large."));
        }
        Ok(bytes)
    }
    pub async fn collect(&self, script: &'static str, query: &Value) -> Result<Value> {
        let remote = self
            .remote
            .as_ref()
            .ok_or_else(|| driver("Remote collector requires SSH."))?;
        let body = serde_json::to_vec(query).map_err(|_| driver("Malformed native evidence request."))?;
        let bytes = remote
            .run(
                &format!("python3 -I -c {}", quote(script)),
                &body,
                64 * 1024 * 1024,
            )
            .await?;
        serde_json::from_slice(&bytes).map_err(|_| driver("Invalid remote evidence."))
    }
    async fn launch(
        &self,
        cwd: &str,
        args: &[String],
        vars: &Secrets,
        work: Option<&PrivateDirectory>,
        stdio: bool,
    ) -> Result<Command> {
        let mut env = self.environment.clone();
        env.extend(vars.clone());
        let argv = self.argv.iter().chain(args);
        if let Some(remote) = &self.remote {
            let mut script = String::from("set -e; umask 077; ");
            if let Some(folder) = work {
                let cleanup = quote(&cleanup_script(&folder.path));
                script.push_str(&format!("trap {cleanup} EXIT; trap 'exit 143' HUP INT TERM; "));
                if !env.is_empty() {
                    let mut contents = String::new();
                    for (k, v) in env {
                        if !k.bytes().all(|x| x.is_ascii_alphanumeric() || x == b'_') || v.contains('\0') {
                            return Err(driver("Invalid environment."));
                        }
                        contents.push_str(&format!("export {k}={}\n", quote(&v)));
                    }
                    let file = quote(&folder.put("env.sh", contents.as_bytes()).await?);
                    script.push_str(&format!(". {file}; rm -f -- {file}; "));
                }
            } else if !env.is_empty() {
                return Err(driver(
                    "SSH requires a private directory for environment delivery.",
                ));
            }
            let argv = argv.map(|v| quote(v)).collect::<Vec<_>>().join(" ");
            script.push_str(&format!("cd {}; ", quote(cwd)));
            if stdio {
                let folder = work.ok_or_else(|| driver("SSH session is missing its private directory."))?;
                script.push_str(&format!(
                    "exec sh -c {} starlink-stdio {} ",
                    quote(include_str!("collect/owned-stdio.sh")),
                    quote(&folder.path)
                ));
            }
            script.push_str(&argv);
            Ok(remote.command(&script))
        } else {
            // The local lifetime pipe is the same one used in an SSH exec.
            // The script is constant. Program and arguments remain separate
            // positional parameters; no user value is parsed as shell code.
            #[cfg(unix)]
            if stdio {
                let dir = work.ok_or_else(|| driver("Missing POSIX execution directory."))?;
                let mut cmd = command("/bin/sh");
                cmd.args([
                    "-c",
                    include_str!("collect/owned-stdio.sh"),
                    "starlink-stdio",
                    &dir.path,
                ])
                .args(argv)
                .envs(env)
                .current_dir(cwd);
                return Ok(cmd);
            }
            let mut cmd = command(&self.argv[0]);
            cmd.current_dir(cwd).args(argv.skip(1)).envs(env);
            Ok(cmd)
        }
    }
    pub async fn start(
        &self,
        cwd: &str,
        args: &[String],
        vars: &Secrets,
        work: &PrivateDirectory,
    ) -> Result<Process> {
        Process::start(self.launch(cwd, args, vars, Some(work), true).await?)
    }
    pub async fn output(&self, cwd: &str, args: &[String], vars: &Secrets, limit: u64) -> Result<Vec<u8>> {
        let folder = if self.ssh() {
            Some(self.private_dir().await?)
        } else {
            None
        };
        let cmd = self.launch(cwd, args, vars, folder.as_ref(), false).await?;
        let result = Process::capture(cmd, b"", limit, IO_TIMEOUT).await;
        if let Some(dir) = folder {
            dir.close().await?
        }
        result
    }
    pub async fn callback(&self, default: &str, port: Option<u16>) -> Result<Callback> {
        if self.callback["mode"] == "direct_url" {
            return Ok(Callback {
                url: self.callback["direct_url"]
                    .as_str()
                    .ok_or_else(|| driver("Missing callback URL."))?
                    .to_owned(),
                tunnel: None,
            });
        }
        if self.callback["mode"] == "service_default" && !self.ssh() {
            return Ok(Callback {
                url: default.into(),
                tunnel: None,
            });
        }
        let ssh = self
            .remote
            .as_ref()
            .ok_or_else(|| driver("Missing tunnel transport."))?;
        let local = port.ok_or_else(|| driver("MCP-only port is disabled."))?;
        let requested = self.callback["tunnel_remote_port"].as_u64().unwrap_or_default() as u16;
        let bind = if self.callback["tunnel_remote_bind_host"] == "::1" {
            "[::1]"
        } else {
            "127.0.0.1"
        };
        let mut cmd = command("ssh");
        cmd.args(&ssh.flags).args([
            "-N",
            "-o",
            "ExitOnForwardFailure=yes",
            "-R",
            &format!("{bind}:{requested}:127.0.0.1:{local}"),
            &ssh.target,
        ]);
        let tunnel = Process::start(cmd)?;
        let rt = tokio::time::timeout(Duration::from_secs(25), async {
            let start = std::time::Instant::now();
            loop {
                if !tunnel.alive() {
                    return Err(driver("Remote tunnel closed during startup."));
                }
                if requested == 0 {
                    if let Some(port) = tunnel.allocated_port() {
                        return Ok(port);
                    }
                } else if start.elapsed() > Duration::from_millis(400) {
                    return Ok(requested);
                }
                tokio::time::sleep(Duration::from_millis(40)).await;
            }
        })
        .await
        .map_err(|_| driver("Timed out opening SSH reverse tunnel."))??;
        let url = format!("http://{bind}:{rt}/mcp/");
        let cb = Callback {
            url,
            tunnel: Some(tunnel),
        };
        let evidence = self
            .collect(
                include_str!("collect/tunnel.py"),
                &serde_json::json!([bind.trim_matches(['[', ']']), rt]),
            )
            .await?;
        if !cb.alive() || evidence != serde_json::json!([true, true, true]) {
            return Err(driver(
                "SSH tunnel failed loopback, MCP or control-plane isolation check.",
            ));
        }
        Ok(cb)
    }
    pub async fn directories(&self, dirs: &[String]) -> Result<Vec<Check>> {
        let mut result = vec![];
        for (i, path) in dirs.iter().enumerate() {
            let ok = if let Some(remote) = &self.remote {
                remote
                    .text(&format!(
                        "if test -d {};then echo yes;else echo no;fi",
                        quote(path)
                    ))
                    .await?
                    .trim()
                    == "yes"
            } else {
                tokio::fs::metadata(path).await.is_ok_and(|m| m.is_dir())
            };
            let role = if i == 0 { "primary" } else { "additional" };
            let mut c = check(
                &format!("workspace_dir_{i}"),
                ok,
                format!(
                    "{} {role} workspace {}: {path}",
                    if self.ssh() { "Remote" } else { "Local" },
                    if ok { "exists" } else { "not found" }
                ),
            );
            c.path = Some(path.clone());
            c.role = Some(role);
            result.push(c);
        }
        Ok(result)
    }
    pub async fn probe(&self, port: Option<u16>) -> Result<Vec<Check>> {
        let mut checks = vec![];
        let exe = &self.argv[0];
        let exists = if let Some(remote) = &self.remote {
            let home = self.home().await?;
            checks.push(check("ssh_connected", true, "SSH connected."));
            checks.push(check("remote_home_resolved", true, home));
            remote
                .text(&format!(
                    "if command -v {} >/dev/null;then echo yes;else echo no;fi",
                    quote(exe)
                ))
                .await?
                .trim()
                == "yes"
        } else {
            let name = exe.clone();
            tokio::task::spawn_blocking(move || {
                Path::new(&name).is_file()
                    || std::env::split_paths(&std::env::var_os("PATH").unwrap_or_default()).any(|d| {
                        d.join(&name).is_file()
                            || cfg!(windows) && d.join(&name).with_extension("exe").is_file()
                    })
            })
            .await
            .unwrap_or(false)
        };
        checks.push(check(
            "executable_exists",
            exists,
            format!("Launch command: {exe}"),
        ));
        let dir = self.private_dir().await?;
        let f = dir.put("probe.txt", b"ok").await?;
        checks.push(check(
            "ephemeral_dir_roundtrip",
            self.read(&f, 4).await? == b"ok",
            "Private directory write/read.",
        ));
        dir.close().await?;
        checks.push(check("ephemeral_cleaned", true, "Private directory removed."));
        if self.callback["mode"] == "ssh_reverse_tunnel" {
            match self.callback("", port).await {
                Ok(callback) => {
                    for step in [
                        "tunnel_allocated",
                        "tunnel_loopback_check",
                        "tunnel_mcp_reachable",
                        "tunnel_control_plane_isolated",
                    ] {
                        checks.push(check(step, true, "SSH callback validated."))
                    }
                    callback.close().await;
                }
                Err(e) => checks.push(check("tunnel_allocated", false, e.message)),
            }
        }
        Ok(checks)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn posix_opaque_argument() {
        assert_eq!(quote("abc' xyz"), "'abc'\\'' xyz'")
    }
}
