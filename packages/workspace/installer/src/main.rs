//! Local single-host installation. Only the verified, root-owned release is executable input.
mod host;
mod instance;
mod local;
mod offline;
mod upgrade;

use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    error::Error,
    fs,
    io::{self, IsTerminal},
    path::Path,
    process::{Command, Stdio},
};

type Result<T> = std::result::Result<T, Box<dyn Error>>;
const PROJECT: &str = "centaeris-workspace";
const STATE: &str = "/etc/centaeris";
fn require(ok: bool, message: &str) -> Result<()> {
    if !ok {
        return Err(message.to_owned().into());
    }
    Ok(())
}

fn hash(data: impl AsRef<[u8]>) -> String {
    format!("{:x}", Sha256::digest(data))
}
fn random() -> Result<[u8; 32]> {
    let mut bytes = [0; 32];
    getrandom::fill(&mut bytes).map_err(|_| "system randomness unavailable")?;
    Ok(bytes)
}

// Keep Compose interpolation independent of the invoking shell. Never forward
// child output to the console, including validation errors containing secrets.
fn run(program: &str, args: &[&str]) -> Result<String> {
    let stage = if program == "docker"
        && args.starts_with(&["compose", "--file", "compose.yaml", "--env-file", ".env"])
    {
        args.get(5)
    } else {
        args.first()
    };
    let context = format!("{program} {} failed", stage.unwrap_or(&""));
    let result = Command::new(program)
        .env_clear()
        .env("PATH", "/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin")
        .env("HOME", "/root")
        .env("LC_ALL", "C")
        .env("DOCKER_HOST", "unix:///run/docker.sock")
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .output()
        .map_err(|e| format!("{context}: {e}"))?;
    require(result.status.success(), &context)?;
    Ok(String::from_utf8(result.stdout)?.trim().to_owned())
}
fn docker(args: &[&str]) -> Result<String> {
    run("docker", args)
}
fn compose(args: &[&str]) -> Result<String> {
    docker(
        &[
            &["compose", "--file", "compose.yaml", "--env-file", ".env"][..],
            args,
        ]
        .concat(),
    )
}

fn confirm(plan: &str) -> Result<()> {
    println!("{plan}\nUse only a private, unrecorded terminal. Type yes to authorize changes.");
    require(
        io::stdin().is_terminal() && io::stdout().is_terminal(),
        "interactive terminal required",
    )?;
    let tty = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .open("/dev/tty")?;
    let mut answer = String::new();
    io::BufRead::read_line(&mut io::BufReader::new(&tty), &mut answer)?;
    require(answer.trim() == "yes", "cancelled")?;
    Ok(())
}

enum Action<'a> {
    Doctor { local: bool },
    Init { local: bool },
    Upgrade,
    Backup,
    Restore(&'a Path),
}

fn parse<'a>(args: &[&'a str]) -> Result<Action<'a>> {
    match args {
        ["doctor"] | ["doctor", "--local"] => Ok(Action::Doctor { local: args.len() == 2 }),
        ["init"] | ["init", "--local"] => Ok(Action::Init { local: args.len() == 2 }),
        ["upgrade"] => Ok(Action::Upgrade),
        ["backup"] => Ok(Action::Backup),
        ["restore", path] if Path::new(*path).is_absolute() => Ok(Action::Restore(Path::new(*path))),
        _ => Err("usage: centaeris doctor [--local] | init [--local] | upgrade | backup | restore /absolute/backup/path".into()),
    }
}

fn install() -> Result<()> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let action = parse(&args.iter().map(String::as_str).collect::<Vec<_>>())?;
    let info = host::doctor()?;
    if let Action::Doctor { local } = action {
        if local {
            local::doctor()?;
        }
        return Ok(());
    }
    let lock = fs::File::open("/etc")?;
    lock.try_lock()
        .map_err(|_| "another installation in progress")?;
    let local = match action {
        Action::Backup => {
            confirm("Back up the stopped installation, secrets and offline volumes. Keep the resulting directory private.")?;
            let path = instance::recovery::snapshot(&info, &std::env::current_dir()?)?;
            println!("PASS backup {}", path.display());
            return Ok(());
        }
        Action::Restore(path) => {
            confirm("Restore this recovery point on an empty host or roll the stopped instance back. Later changes will no longer be active. Verify the backup digest and release first.")?;
            let Some(local) = instance::recovery::restore(&info, path)? else {
                println!("Restored the earlier release. Run its ./centaeris init in this directory before startup.");
                return Ok(());
            };
            instance::prepare(&info, false, local)?
        }
        Action::Init { local } => {
            if local {
                println!("Install local tools, a dedicated Linux account and a systemd socket on this host.");
            }
            confirm("Initialize this release, pull its pinned images and prepare persistent storage and the database.")?;
            instance::prepare(&info, false, local)?
        }
        Action::Upgrade => {
            confirm("Upgrade the stopped instance in place. The installer backs up the current release and migrates its data. For a legacy supervisor, first disable it and verify your own complete backup. Legacy upgrades rotate service credentials.")?;
            instance::prepare(&info, true, false)?
        }
        Action::Doctor { .. } => unreachable!(),
    };
    let files = if local {
        "-f compose.yaml -f docker-compose.local.yml "
    } else {
        ""
    };
    println!(
        "Run docker compose {files}up -d from this directory as root with a clean environment."
    );
    if local {
        println!("After startup, run ./centaeris doctor --local to test the chat worker.");
    }
    println!("Open http://localhost:6767/install for first setup (remote: ssh -L 6767:127.0.0.1:6767 user@host).");
    Ok(())
}

fn main() {
    if let Err(e) = install() {
        eprintln!("FAIL: {e}. See Workspace deployment instructions. Preserve existing state before retrying.");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_explicit_initialization_can_request_local_tools() {
        assert!(matches!(
            parse(&["init"]),
            Ok(Action::Init { local: false })
        ));
        assert!(matches!(
            parse(&["init", "--local"]),
            Ok(Action::Init { local: true })
        ));
        assert!(matches!(
            parse(&["doctor", "--local"]),
            Ok(Action::Doctor { local: true })
        ));
        for args in [
            &["upgrade", "--local"],
            &["backup", "--local"],
            &["restore", "../archive"],
        ] {
            assert!(parse(args).is_err());
        }
        assert!(parse(&["init --local"]).is_err());
        assert!(parse(&["restore"]).is_err());
        assert!(parse(&["backup"]).is_ok());
        let path = std::env::current_dir().unwrap();
        assert!(
            matches!(parse(&["restore", path.to_str().unwrap()]), Ok(Action::Restore(p)) if p == path)
        );
    }
}
