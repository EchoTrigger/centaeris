use super::*;

const USER: &str = "centaeris-local";
const SOCKET: &str = "centaeris-local.socket";
const SERVICE: &str = "centaeris-local@.service";
const ROOT: &str = "/opt/centaeris-local";
const EXPORT: &str = include_str!("../../../../scripts/workspace/local-compute/export-tools.sh");
const PROBE: &str = include_str!("../../../../scripts/workspace/local-compute/check-worker.mjs");

fn worker_image(config: &Value) -> Result<&str> {
    let worker = &config["services"]["chat-worker"];
    let image = worker["image"]
        .as_str()
        .ok_or("missing chat worker image")?;
    require(
        instance::pinned(image) && config["services"]["api"]["image"] == image,
        "local tools require the pinned chat worker and API image",
    )?;
    Ok(image)
}

pub fn check_manual_installation() -> Result<()> {
    for unit in [SOCKET, SERVICE] {
        let path = Path::new("/etc/systemd/system").join(unit);
        require(
            !path.try_exists()? && !path.is_symlink(),
            "manual local tools detected; preserve the old setup and retire its units before upgrading",
        )?;
    }
    Ok(())
}

fn account() -> Result<String> {
    if run("id", &["-u", USER]).is_err() {
        run(
            "useradd",
            &[
                "--system",
                "--user-group",
                "--no-create-home",
                "--home-dir",
                "/nonexistent",
                "--shell",
                "/usr/sbin/nologin",
                USER,
            ],
        )?;
    }
    let uid = run("id", &["-u", USER])?;
    require(
        uid.parse::<u32>()? > 0
            && run("id", &["-Gn", USER])? == USER
            && run("getent", &["passwd", USER])?.ends_with(":/nonexistent:/usr/sbin/nologin"),
        "expected a dedicated unprivileged centaeris-local account",
    )?;
    Ok(uid)
}

fn stage(image: &str, root: &Path) -> Result<String> {
    let name = hash(image);
    let target = root.join(&name);
    let scratch = root.join(format!(".install-{}", hash(random()?)));
    host::mkdir(&scratch, 0o755)?;
    let result = (|| -> Result<()> {
        docker(&[
            "run",
            "--pull=never",
            "--rm",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--mount",
            &format!("type=bind,source={},target=/out", scratch.display()),
            "--entrypoint",
            "/bin/sh",
            image,
            "-c",
            EXPORT,
        ])
        .map_err(|_| "cannot extract local tools from the chat worker image")?;
        let bridge = scratch.join("tools/deps/usr");
        let output = Command::new(bridge.join("bin/socat"))
            .env_clear()
            .env("LD_LIBRARY_PATH", bridge.join("lib/x86_64-linux-gnu"))
            .arg("-V")
            .output()?;
        require(
            output.status.success(),
            "local socket bridge dependencies are missing",
        )?;
        let environment = format!("WORKSPACE_LOCAL_ROOT={}/tools\n", target.display());
        host::publish(&scratch.join("runtime.env"), environment.as_bytes(), 0o644)?;
        if target.try_exists()? {
            host::protected(&target, Some(0o755))?;
            run(
                "diff",
                &[
                    "--recursive",
                    "--brief",
                    "--no-dereference",
                    scratch.to_str().unwrap(),
                    target.to_str().unwrap(),
                ],
            )
            .map_err(|_| "installed local tools differ from the release")?;
        } else {
            fs::rename(&scratch, &target)?;
        }
        Ok(())
    })();
    if scratch.try_exists()? {
        fs::remove_dir_all(scratch)?;
    }
    result?;
    Ok(name)
}

fn require_idle() -> Result<()> {
    require(
        run(
            "systemctl",
            &[
                "list-units",
                "--no-legend",
                "--plain",
                "--state=active,activating,deactivating",
                "centaeris-local@*.service",
            ],
        )?
        .is_empty(),
        "finish local tasks before switching the toolchain",
    )
}

fn owned_unit(files: &Value, unit: &str, bytes: &[u8]) -> Result<()> {
    require(
        files[format!("host/{unit}")] == hash(bytes),
        "local service configuration changed; preserve it before rollback",
    )
}

pub fn deactivate(files: &Value) -> Result<()> {
    let dir = Path::new("/etc/systemd/system");
    let mut units = Vec::new();
    for name in [SOCKET, SERVICE] {
        let path = dir.join(name);
        if path.try_exists()? || path.is_symlink() {
            host::protected(&path, Some(0o644))?;
            owned_unit(files, name, &fs::read(&path)?)?;
            units.push(path);
        }
    }
    require_idle()?;
    if units.contains(&dir.join(SOCKET)) {
        run("systemctl", &["disable", "--now", SOCKET])?;
    }
    require_idle()?;
    for unit in units {
        let retained = Path::new(STATE).join(format!(
            ".retired-{}-{}",
            hash(random()?),
            unit.file_name().unwrap().to_string_lossy()
        ));
        fs::rename(unit, retained)?;
    }
    run("systemctl", &["daemon-reload"])?;
    fs::File::open(dir)?.sync_all()?;
    fs::File::open(STATE)?.sync_all()?;
    Ok(())
}

fn activate(root: &Path, name: &str) -> Result<()> {
    let current = root.join("current");
    if current.is_symlink() {
        let old = fs::read_link(&current)?;
        if old == Path::new(name) {
            return Ok(());
        }
    } else {
        require(
            !current.try_exists()?,
            "unexpected local toolchain directory",
        )?;
    }
    require_idle()?;
    let next = root.join(format!(".current-{}", hash(random()?)));
    run("ln", &["-s", name, next.to_str().unwrap()])?;
    fs::rename(next, current)?;
    fs::File::open(root)?.sync_all()?;
    Ok(())
}

pub fn install() -> Result<()> {
    let config: Value = serde_json::from_str(&compose(&["config", "--format", "json"])?)?;
    let image = worker_image(&config)?;
    let root = Path::new(ROOT);
    host::mkdir(root, 0o755)?;
    let name = stage(image, root)?;
    let uid = account()?;
    let user_manager = format!("user@{uid}.service");
    let delegate = Path::new("/etc/systemd/system").join(format!("{user_manager}.d"));
    host::mkdir(&delegate, 0o755)?;
    host::publish(
        &delegate.join("centaeris-local.conf"),
        b"[Service]\nDelegate=cpu memory pids\n",
        0o644,
    )?;
    for unit in [SERVICE, SOCKET] {
        let path = Path::new("/etc/systemd/system").join(unit);
        host::publish(&path, &fs::read(Path::new("host").join(unit))?, 0o644)?;
    }
    run("systemctl", &["daemon-reload"])?;
    run("loginctl", &["enable-linger", USER])?;
    run("systemctl", &["start", &user_manager])?;
    activate(root, &name)?;
    run("systemctl", &["enable", "--now", SOCKET])?;
    let output = docker(&[
        "run",
        "--pull=never",
        "--rm",
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--mount",
        "type=bind,source=/run/centaeris-local,target=/run/centaeris-local,readonly",
        "--env",
        "WORKSPACE_LOCAL_SOCKET=/run/centaeris-local/worker.sock",
        "--entrypoint",
        "node",
        image,
        "--input-type=module",
        "-e",
        PROBE,
    ])
    .map_err(|_| "local tool probe failed, check the socket and delegated user cgroup")?;
    require(output == "verified", "unexpected local tool probe result")?;
    println!("PASS local worker image, systemd socket, resource limits and workbook");
    Ok(())
}

fn check_mounts(mounts: &[Value]) -> Result<()> {
    let mut binds = mounts.iter().filter(|mount| mount["Type"] == "bind");
    const DIR: &str = "/run/centaeris-local";
    require(
        binds.next().is_some_and(|mount| {
            mount["Source"] == DIR && mount["Destination"] == DIR && mount["RW"] == false
        }) && binds.next().is_none(),
        "chat worker requires only the read-only local socket directory",
    )
}

pub fn doctor() -> Result<()> {
    let config: Value = serde_json::from_str(&compose(&["config", "--format", "json"])?)?;
    let image = worker_image(&config)?;
    let cid = compose(&["ps", "-q", "chat-worker"])?;
    require(
        !cid.is_empty()
            && docker(&["inspect", "--format", "{{.Config.Image}}", &cid])? == image
            && fs::read_link(Path::new(ROOT).join("current"))? == Path::new(&hash(image))
            && run("systemctl", &["is-active", SOCKET])? == "active"
            && run("systemctl", &["is-enabled", SOCKET])? == "enabled",
        "expected a running chat worker with matching local tools",
    )?;
    let mounts: Vec<Value> =
        serde_json::from_str(&docker(&["inspect", "--format", "{{json .Mounts}}", &cid])?)?;
    check_mounts(&mounts)?;
    let output =
        docker(&["exec", &cid, "node", "--input-type=module", "-e", PROBE]).map_err(|_| {
            "chat worker probe failed, check the local Compose overlay and systemd socket"
        })?;
    require(output == "verified", "unexpected chat worker probe result")?;
    println!("PASS installed chat worker and isolated workbook execution");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rollback_leaves_modified_or_unmanaged_units_alone() {
        let files = serde_json::json!({"host/centaeris-local.socket":hash(b"managed")});
        assert!(owned_unit(&files, SOCKET, b"managed").is_ok());
        assert!(owned_unit(&files, SOCKET, b"custom").is_err());
        assert!(owned_unit(&files, SERVICE, b"managed").is_err());
    }

    #[test]
    fn actual_worker_mount_must_be_read_only_and_exclusive() {
        let mut socket = serde_json::json!({
            "Type":"bind", "Source":"/run/centaeris-local",
            "Destination":"/run/centaeris-local", "RW":false
        });
        assert!(check_mounts(&[socket.clone(), serde_json::json!({"Type":"volume"})]).is_ok());
        assert!(check_mounts(&[]).is_err());
        let extra = serde_json::json!({"Type":"bind", "Source":"/var/run/docker.sock"});
        assert!(check_mounts(&[socket.clone(), extra]).is_err());
        socket["RW"] = true.into();
        assert!(check_mounts(&[socket]).is_err());
    }

    #[test]
    fn host_and_worker_use_the_same_pinned_api_image() {
        let api = format!("api@sha256:{}", "a".repeat(64));
        let other = format!("api@sha256:{}", "b".repeat(64));
        for (host, worker, valid) in [
            (api.as_str(), api.as_str(), true),
            (api.as_str(), other.as_str(), false),
            ("api:latest", "api:latest", false),
        ] {
            let config = serde_json::json!({"services":{
                "api":{"image":host}, "chat-worker":{"image":worker},
            }});
            assert_eq!(worker_image(&config).is_ok(), valid);
        }
    }
}
