//! Local single-host installation. Only the verified, root-owned release is executable input.
#[path = "../../runtime/src/docker_storage.rs"]
mod docker_storage;
mod host;
mod instance;
mod probe;

use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    error::Error,
    fs,
    io::{self, IsTerminal, Write},
    path::Path,
    process::{Command, Stdio},
};

type Result<T> = std::result::Result<T, Box<dyn Error>>;
const PROJECT: &str = "centaeris-workspace";
const STATE: &str = "/etc/centaeris";
const SERVICE: &str = "environment-host-supervisor.service";
const HELPER: &str = "/opt/centaeris/host/execution_agent";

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
fn run(program: &str, args: &[&str], input: Option<&str>) -> Result<String> {
    let stage = if program == "docker"
        && args.starts_with(&["compose", "--file", "compose.yaml", "--env-file", ".env"])
    {
        args.get(5)
    } else {
        args.first()
    };
    let context = format!("{program} {} failed", stage.unwrap_or(&""));
    let mut child = Command::new(program)
        .env_clear()
        .env("PATH", "/usr/sbin:/usr/bin:/sbin:/bin:/usr/local/bin")
        .env("HOME", "/root")
        .env("LC_ALL", "C")
        .env("DOCKER_HOST", "unix:///run/docker.sock")
        .args(args)
        .stdin(if input.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("{context}: {e}"))?;
    if let Some(data) = input {
        if let Err(error) = child
            .stdin
            .take()
            .ok_or("stdin unavailable")?
            .write_all(data.as_bytes())
        {
            let _ = child.wait_with_output();
            return Err(error.into());
        }
    }
    let result = child.wait_with_output()?;
    require(result.status.success(), &context)?;
    Ok(String::from_utf8(result.stdout)?.trim().to_owned())
}
fn docker(args: &[&str]) -> Result<String> {
    run("docker", args, None)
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

fn confirm(plan: &str) -> Result<fs::File> {
    println!("{plan}\nUse only a private, unrecorded terminal. Type yes to authorize changes and receive a one-time token.");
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
    Ok(tty)
}

fn issue(mut tty: fs::File, rotate: bool) -> Result<()> {
    let token = hash(random()?);
    let mut args = vec![
        "compose",
        "--file",
        "compose.yaml",
        "--env-file",
        ".env",
        "run",
        "--rm",
        "-T",
        "--no-deps",
        "--entrypoint",
        "python",
        "api-init",
        "manage.py",
        "installation_token",
    ];
    if rotate {
        args.push("--rotate")
    }
    let receipt=run("docker",&args,Some(&format!("{}\n",hash(&token))))
        .map_err(|_|"token registration failed or rotation refused. Confirm the database is available and the instance is pending")?;
    deliver(&mut tty, &token, &receipt, rotate)
}

fn deliver(tty: &mut impl Write, token: &str, receipt: &str, rotate: bool) -> Result<()> {
    match receipt {
        "issued" => writeln!(tty, "Installation token (shown once): {token}")?,
        "pending" if !rotate => {
            println!("Already pending. Use init --rotate only if a replacement is needed.")
        }
        "complete" if !rotate => println!("Installation already complete."),
        "complete" => return Err("installation complete, rotation refused".into()),
        _ => return Err("unexpected token receipt, check installation status".into()),
    }
    Ok(())
}

fn install() -> Result<()> {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let command = args.join(" ");
    require(
        matches!(command.as_str(), "doctor" | "init" | "init --rotate"),
        "usage: centaeris doctor | init [--rotate]",
    )?;
    let info = host::doctor(command == "init")?;
    if command == "doctor" {
        return Ok(());
    }
    let rotate = command == "init --rotate";
    let tty = confirm(if rotate {
        "Invalidate the pending installation token and issue a replacement."
    } else {
        "Write .env and /etc/centaeris, install /usr/local/libexec/centaeris/environment_host_supervisor and /opt/centaeris/host/execution_agent, write /etc/tmpfiles.d/centaeris-host.conf for the private /run/centaeris-host boot directory, enable /etc/systemd/system/environment-host-supervisor.service (creates missing /run/docker/runtime-runc/moby), pull images, run temporary quota and reflink probes, create volumes, start dependencies, initialize storage and migrate the database."
    })?;
    let lock = fs::File::open("/etc")?;
    lock.try_lock()
        .map_err(|_| "another installation in progress")?;
    instance::prepare(&info, rotate)?;
    issue(tty, rotate)?;
    println!("Run docker compose up -d from this directory as root with a clean environment. After startup open http://localhost:6767/install (remote: ssh -L 6767:127.0.0.1:6767 user@host).");
    Ok(())
}
fn main() {
    if let Err(e) = install() {
        eprintln!("FAIL: {e}. See Workspace deployment instructions. Preserve existing state before retrying.");
        std::process::exit(1);
    }
}
#[cfg(test)]
mod docker_engine {
    pub fn info() -> super::Result<super::Value> {
        Ok(serde_json::from_str(&super::docker(&[
            "info",
            "--format",
            "{{json .}}",
        ])?)?)
    }
}

#[test]
fn only_confirmed_issuance_reveals_the_token() {
    let mut out = Vec::new();
    for response in ["complete", "pending"] {
        deliver(&mut out, "private", response, false).unwrap();
        assert!(deliver(&mut out, "private", response, true).is_err());
    }
    let error = deliver(&mut out, "private", "untrusted private response", false).unwrap_err();
    assert!(!error.to_string().contains("private"));
    assert!(out.is_empty());
    deliver(&mut out, "private", "issued", true).unwrap();
    assert_eq!(
        String::from_utf8(out).unwrap().matches("private").count(),
        1
    );
}
