//! fnOS Gateway launcher. The Python installer owns configuration and repair;
//! the long-lived process owns signals, child process groups and restart policy.
use std::env;
use std::fs::{self, File};
use std::io;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{ExitCode, Stdio};
use std::time::{Duration, Instant};
use tokio::process::Command;
use tokio::signal::unix::{signal, Signal, SignalKind};
use tokio::time::{sleep, timeout};

struct Shutdown {
    term: Signal,
    interrupt: Signal,
    hup: Signal,
}
impl Shutdown {
    fn new() -> io::Result<Self> {
        Ok(Self {
            term: signal(SignalKind::terminate())?,
            interrupt: signal(SignalKind::interrupt())?,
            hup: signal(SignalKind::hangup())?,
        })
    }
    async fn wait(&mut self) {
        tokio::select! { _ = self.term.recv() => (), _ = self.interrupt.recv() => (), _ = self.hup.recv() => () }
    }

    async fn run(&mut self, cmd: &mut Command, pidfile: Option<&Path>) -> io::Result<Option<i32>> {
        cmd.stdin(Stdio::null()).kill_on_drop(true);
        cmd.as_std_mut().process_group(0);
        let mut child = cmd.spawn()?;
        let pid = child.id().expect("new child") as i32;
        if let Some(path) = pidfile {
            if let Err(e) = fs::write(path, format!("{pid}\n")) {
                eprintln!("gateway PID file: {e}");
            }
        }
        let result = tokio::select! {
            biased;
            _ = self.wait() => {
                // SAFETY: process_group(0) made this child the leader; never signal our own group.
                unsafe { libc::killpg(pid, libc::SIGTERM); }
                let waited = timeout(Duration::from_secs(9), child.wait()).await;
                // A tool in the group may have ignored TERM even if the leader exited.
                unsafe { libc::killpg(pid, libc::SIGKILL); }
                match waited { Ok(status) => status, Err(_) => child.wait().await }.map(|_| None)
            }
            status = child.wait() => {
                if pidfile.is_some() {
                    // The leader can exit while tools still belong to its group.
                    // Updaters in a separate session are outside this group.
                    if unsafe { libc::killpg(pid, libc::SIGTERM) } == 0 {
                        sleep(Duration::from_millis(200)).await;
                        unsafe { libc::killpg(pid, libc::SIGKILL); }
                    }
                }
                status.map(|s| Some(s.code().unwrap_or(1)))
            },
        };
        if let Some(path) = pidfile {
            let _ = fs::remove_file(path);
        }
        result
    }
}

fn update_busy(install: &Path) -> io::Result<bool> {
    for name in [".git/hermes-update.lock", ".hermes-update.lock"] {
        let lock = match File::open(install.join(name)) {
            Ok(file) => file,
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            Err(e) => return Err(e),
        };
        match lock.try_lock() {
            Ok(()) => (),
            Err(fs::TryLockError::WouldBlock) => return Ok(true),
            Err(fs::TryLockError::Error(e)) => return Err(e),
        }
    }
    Ok(false)
}

async fn supervise(app: PathBuf, var: PathBuf) -> io::Result<u8> {
    let mut stop = Shutdown::new()?;
    let install = var.join("hermes-agent");
    let pidfile = var.join("gateway-child.pid");
    let mut delay = 2;
    loop {
        // An updater can still own the checkout after the previous launcher exited.
        // Never bootstrap over a partially swapped environment.
        while update_busy(&install)? {
            tokio::select! {
                _ = stop.wait() => return Ok(0),
                _ = sleep(Duration::from_secs(2)) => (),
            }
        }
        // Reuse the same installer on a damaged venv or pending update. No Python
        // process stays resident, and stale settings never survive a failed sync.
        let mut prepare = Command::new("python3");
        prepare
            .arg(app.join("server/supervisor.py"))
            .arg("--prepare");
        match stop.run(&mut prepare, None).await? {
            None => return Ok(0),
            Some(0) => (),
            Some(rc) => {
                eprintln!("fnOS: prepare failed (exit {rc}), not starting Gateway");
                return Ok(78);
            }
        }
        let started = Instant::now();
        let mut gateway = Command::new("/bin/bash");
        // The generated environment uses shlex.quote, including explicit unsets.
        // Source it in the child only, so restarts don't inherit stale values.
        gateway
            .current_dir(&install)
            .args([
                "-ec",
                r#"source "$1"; exec "$HERMES_BIN" gateway run --replace"#,
                "gateway",
            ])
            .arg(var.join(".gateway-runtime.env"));
        eprintln!("fnOS: starting Gateway (native watchdog)");
        let rc = match stop.run(&mut gateway, Some(&pidfile)).await? {
            None => return Ok(0),
            Some(78) => {
                eprintln!("fnOS: configuration refused (exit 78)");
                return Ok(78);
            }
            Some(rc) => rc,
        };
        if started.elapsed().as_secs() >= 60 {
            delay = 2;
        }
        eprintln!("fnOS: Gateway exited ({rc}), retrying in {delay}s");
        tokio::select! {
            _ = stop.wait() => return Ok(0),
            _ = sleep(Duration::from_secs(delay)) => (),
        }
        delay = (delay * 2).min(60);
    }
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> io::Result<ExitCode> {
    if env::args().nth(1).as_deref() == Some("--check") {
        return Ok(ExitCode::SUCCESS);
    }
    let (Some(app), Some(var)) = (env::var_os("HERMES_APP_DIR"), env::var_os("TRIM_PKGVAR")) else {
        return Err(io::Error::other("missing fnOS runtime paths"));
    };
    supervise(app.into(), var.into()).await.map(ExitCode::from)
}
