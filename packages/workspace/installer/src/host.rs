use super::*;
use std::io::Write;

const SUPERVISOR: &str = "/usr/local/libexec/centaeris/environment_host_supervisor";
const UNIT: &str = "/etc/systemd/system/environment-host-supervisor.service";
const CONFIG: &str = "/etc/centaeris/host-supervisor.json";
const TMPFILES: &str = "/etc/tmpfiles.d/centaeris-host.conf";
pub fn protected(path: &Path, mode: Option<u32>) -> Result<()> {
    for parent in path.ancestors() {
        let meta =
            fs::symlink_metadata(parent).map_err(|e| format!("{}: {e}", parent.display()))?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            require(
                meta.uid() == 0
                    && meta.mode() & 0o022 == 0
                    && !meta.is_symlink()
                    && (parent != path || mode.is_none_or(|m| meta.mode() & 0o7777 == m)),
                &format!(
                    "require root-owned protected path without symlinks: {}",
                    parent.display()
                ),
            )?;
        }
        #[cfg(not(unix))]
        let _ = (&meta, mode);
    }
    Ok(())
}

pub fn mkdir(path: &Path, mode: u32) -> Result<()> {
    if !path.try_exists()? {
        let parent = path.parent().ok_or("invalid directory")?;
        if !parent.try_exists()? {
            mkdir(parent, 0o755)?
        }
        protected(parent, None)?;
        #[cfg_attr(not(unix), allow(unused_mut))]
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(mode);
        }
        builder.create(path)?;
        #[cfg(unix)]
        {
            // A private umask may have masked required execute bits. Only set
            // permissions on the directory just created under a protected parent.
            use std::os::unix::fs::PermissionsExt;
            let dir = fs::File::open(path)?;
            dir.set_permissions(fs::Permissions::from_mode(mode))?;
            dir.sync_all()?;
        }
    }
    protected(path, Some(mode))
}

// Atomic create without replacement. A concurrent change or a partial old file
// requires operator recovery, even when the installation was interrupted.
pub fn publish(path: &Path, data: &[u8], mode: u32) -> Result<()> {
    let parent = path.parent().ok_or("missing parent")?;
    protected(parent, None)?;
    if !path.try_exists()? {
        let temporary = parent.join(format!(".install-{}", hash(random()?)));
        let mut options = fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let mut file = options.open(&temporary)?;
        let result = (|| -> Result<()> {
            file.write_all(data)?;
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                file.set_permissions(fs::Permissions::from_mode(mode))?;
            }
            file.sync_all()?;
            fs::hard_link(&temporary, path)?;
            Ok(())
        })();
        fs::remove_file(&temporary)?;
        result?;
        fs::File::open(parent)?.sync_all()?;
    }
    protected(path, Some(mode))?;
    require(
        path.is_file() && fs::read(path)? == data,
        &format!("conflicting file {}", path.display()),
    )
}

fn require_engine(info: &Value) -> Result<()> {
    require(
        info["ID"].as_str().is_some_and(|id| !id.is_empty())
            && info["DockerRootDir"]
                .as_str()
                .is_some_and(|root| Path::new(root).is_absolute()),
        "require local Docker daemon ID and absolute data root",
    )?;
    require(
        info["CgroupVersion"] == "2" && info["Runtimes"]["runc"].is_object(),
        "document processing requires cgroup v2 and Docker runc",
    )?;
    require(
        info["ServerVersion"]
            .as_str()
            .and_then(|s| s.split('.').next()?.parse::<u32>().ok())
            .is_some_and(|major| major >= 28),
        "Docker Engine 28 or newer required for loopback port isolation",
    )
}

pub fn doctor() -> Result<Value> {
    require(
        cfg!(all(target_os = "linux", target_arch = "x86_64")),
        "requires Linux amd64",
    )?;
    require(run("id", &["-u"])? == "0", "run as root")?;
    let os = fs::read_to_string("/etc/os-release")?;
    for (key, val) in [("ID=", "debian"), ("VERSION_ID=", "13")] {
        require(
            os.lines().any(|s| {
                s.strip_prefix(key)
                    .is_some_and(|v| v.trim_matches('"') == val)
            }),
            "requires Debian 13",
        )?;
    }
    println!("PASS Debian 13 amd64, kernel {}", run("uname", &["-r"])?);
    let info: Value = serde_json::from_str(&docker(&["info", "--format", "{{json .}}"])?)?;
    require_engine(&info)?;
    let leftovers = docker(&["ps", "-aq", "--filter", "name=^/centaeris-document-probe-"])?;
    require(
        leftovers.is_empty(),
        &format!("unresolved document probe containers: {leftovers}, inspect before retrying"),
    )?;
    println!(
        "PASS cgroup v2, runc, Docker {}, Compose {}",
        info["ServerVersion"],
        docker(&["compose", "version", "--short"])?
    );
    Ok(info)
}

pub fn legacy_stopped() -> Result<()> {
    upgrade::require_stopped(&run(
        "systemctl",
        &[
            "show",
            "environment-host-supervisor.service",
            "--property=ActiveState,UnitFileState",
        ],
    )?)
}

pub fn fresh() -> Result<()> {
    for path in [
        SUPERVISOR,
        "/opt/centaeris/host/execution_agent",
        CONFIG,
        UNIT,
        TMPFILES,
        "/run/centaeris-host",
        "/var/lib/centaeris-host",
        "/usr/lib/systemd/system/environment-host-supervisor.service",
        "/run/systemd/system/environment-host-supervisor.service",
    ] {
        require(
            !Path::new(path).try_exists()?,
            &format!("existing host installation: {path}"),
        )?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn docker_identity_and_document_runtime_are_independent_of_the_image_store() {
        let root = std::env::temp_dir();
        let mut info = serde_json::json!({
            "ID": "daemon", "DockerRootDir": root, "ServerVersion": "28.0.0",
            "CgroupVersion": "2", "Runtimes": {"runc": {}}
        });
        for driver in ["overlayfs", "overlay2"] {
            info["Driver"] = driver.into();
            require_engine(&info).unwrap();
        }
        for (key, invalid) in [
            ("ID", ""),
            ("DockerRootDir", "relative"),
            ("ServerVersion", "27.5.0"),
            ("CgroupVersion", "1"),
            ("Runtimes", ""),
        ] {
            let mut bad = info.clone();
            bad[key] = invalid.into();
            assert!(require_engine(&bad).is_err(), "accepted {key}={invalid}");
        }
    }

    #[test]
    #[cfg(target_os = "linux")]
    #[ignore = "requires a disposable root-owned directory under /run"]
    fn restrictive_umask_preserves_requested_directory_modes() {
        let root = Path::new("/run").join(format!("centaeris-mkdir-{}", hash(random().unwrap())));
        let private = root.join("config");
        mkdir(&private, 0o700).unwrap();
        protected(&root, Some(0o755)).unwrap();
        protected(&private, Some(0o700)).unwrap();
        assert!(mkdir(&private, 0o755).is_err());
        protected(&private, Some(0o700)).unwrap();
        fs::remove_dir(private).unwrap();
        fs::remove_dir(root).unwrap();
    }
}
