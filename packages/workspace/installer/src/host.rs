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

fn runtime_path(info: &Value) -> Result<&str> {
    let runtime = &info["Runtimes"]["runsc"];
    docker_storage::require_workspace_backing("runsc", runtime)?;
    let args = runtime["runtimeArgs"]
        .as_array()
        .or_else(|| runtime["Args"].as_array())
        .ok_or("missing runtimeArgs")?;
    let flags: Vec<_> = args
        .iter()
        .filter_map(Value::as_str)
        .filter(|s| s.trim_start_matches('-').starts_with("in-sandbox-cgroup"))
        .collect();
    require(
        flags == ["--in-sandbox-cgroup=v2"],
        "register exactly one --in-sandbox-cgroup=v2",
    )?;
    let path = runtime["path"]
        .as_str()
        .or_else(|| runtime["Path"].as_str())
        .ok_or("missing runsc path")?;
    require(path.starts_with('/'), "register absolute runsc path")?;
    Ok(path)
}

fn quota_active(state: &str) -> bool {
    let mut lines = state
        .lines()
        .skip_while(|s| !s.trim_start().starts_with("Project quota state"))
        .skip(1)
        .map(str::split_whitespace);
    lines
        .next()
        .is_some_and(|mut l| l.by_ref().eq(["Accounting:", "ON"]))
        && lines
            .next()
            .is_some_and(|mut l| l.by_ref().eq(["Enforcement:", "ON"]))
}

fn xfs_features(info: &str) -> Result<()> {
    for key in ["ftype", "reflink"] {
        let mut values = info
            .split(|c: char| c.is_ascii_whitespace() || c == ',')
            .filter_map(|field| field.split_once('='))
            .filter_map(|(name, value)| (name == key).then_some(value));
        require(
            values.next() == Some("1") && values.next().is_none(),
            &format!("XFS requires {key}=1"),
        )?;
    }
    Ok(())
}

fn storage(root: &str) -> Result<()> {
    let opts = run("findmnt", &["-n", "-o", "OPTIONS", "-T", root])?;
    require(
        opts.split(',').any(|s| matches!(s, "pquota" | "prjquota")),
        "XFS pquota required",
    )?;
    let mount = run("findmnt", &["-nr", "-o", "TARGET", "-T", root])?;
    let info = run("xfs_info", &[&mount])?;
    xfs_features(&info)?;
    let state = run("xfs_quota", &["-x", "-c", "state -p", &mount])?;
    require(
        quota_active(&state),
        "enable XFS project accounting and enforcement",
    )?;
    println!(
        "PASS Docker {root}: classic overlay2, XFS ftype=1, reflink=1, enforced project quota"
    );
    Ok(())
}

fn daemon(root: &str) -> Result<()> {
    let pid = run(
        "systemctl",
        &["show", "docker.service", "--property=MainPID", "--value"],
    )?
    .parse::<u32>()?;
    let raw = fs::read_to_string(format!("/proc/{pid}/cmdline"))?;
    let mut args = raw.split('\0');
    require(
        args.next().is_some_and(|s| s.ends_with("/dockerd")),
        "expected systemd dockerd",
    )?;
    let mut flags = std::collections::HashMap::new();
    while let Some(arg) = args.next() {
        let (key, value) = arg
            .split_once('=')
            .map_or((arg, None), |(k, v)| (k, Some(v)));
        if matches!(
            key,
            "--exec-root" | "--config-file" | "--containerd-namespace" | "--data-root"
        ) {
            let value = value
                .or_else(|| args.next())
                .ok_or("missing dockerd option value")?;
            require(flags.insert(key, value).is_none(), "duplicate dockerd flag")?;
        }
    }
    let path = flags
        .get("--config-file")
        .copied()
        .unwrap_or("/etc/docker/daemon.json");
    let config: Value = if Path::new(path).try_exists()? {
        serde_json::from_slice(&fs::read(path)?)?
    } else {
        Value::Null
    };
    for (key, default, want) in [
        ("exec-root", "/var/run/docker", "/run/docker"),
        ("containerd-namespace", "moby", "moby"),
        ("data-root", "/var/lib/docker", root),
    ] {
        let actual = flags
            .get(format!("--{key}").as_str())
            .copied()
            .or_else(|| config[key].as_str())
            .unwrap_or(default);
        require(
            actual == want,
            &format!("require dockerd {key}={want}, observed {actual}"),
        )?;
    }
    protected(Path::new("/run/docker"), None)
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
    require(
        info["CgroupVersion"] == "2" && info["ID"].as_str().is_some_and(|s| !s.is_empty()),
        "require cgroup v2 and local Docker daemon ID",
    )?;
    require(
        info["ServerVersion"]
            .as_str()
            .and_then(|s| s.split('.').next()?.parse::<u32>().ok())
            .is_some_and(|major| major >= 28),
        "Docker Engine 28 or newer required for loopback port isolation",
    )?;
    for kind in ["cpu", "memory"] {
        let pressure = fs::read_to_string(format!("/proc/pressure/{kind}"))
            .map_err(|_| format!("enable {kind} PSI"))?;
        require(pressure.starts_with("some avg10="), "invalid PSI readings")?;
    }
    println!(
        "PASS CPU/memory PSI, cgroup v2, Docker {}, Compose {}",
        info["ServerVersion"],
        docker(&["compose", "version", "--short"])?
    );
    docker_storage::require_quota_backing(&info)?;
    let root = info["DockerRootDir"]
        .as_str()
        .ok_or("missing Docker data root")?;
    daemon(root)?;
    storage(root)?;
    let leftovers = docker(&["ps", "-aq", "--filter", "name=^/centaeris-quota-"])?;
    require(
        leftovers.is_empty(),
        &format!("unresolved quota probe containers: {leftovers}, inspect before retrying"),
    )?;
    let runtime = runtime_path(&info)?;
    for file in runtime_files(Path::new(runtime))? {
        protected(&file, None)?;
        require(file.is_file(), "expected a regular gVisor executable")?;
        run("test", &["-x", file.to_str().ok_or("invalid runsc path")?])?;
        println!(
            "PASS {} sha256 {}",
            file.display(),
            hash(fs::read(file.as_path())?)
        );
    }
    println!(
        "PASS runsc --overlay2=none --in-sandbox-cgroup=v2: {}",
        run(runtime, &["--version"])?
    );
    println!("PENDING active storage and runsc probes require authorized init");
    Ok(info)
}

fn runtime_files(runtime: &Path) -> Result<Vec<std::path::PathBuf>> {
    let parent = runtime.parent().ok_or("invalid runsc path")?;
    let mut files = vec![runtime.to_owned(), parent.join("containerd-shim-runsc-v1")];
    let sidecars = parent.join("gvisor-bin");
    for entry in fs::read_dir(&sidecars)? {
        files.push(entry?.path());
    }
    require(
        files.contains(&sidecars.join("gvisor_sentry")),
        "missing gvisor-bin/gvisor_sentry in the gVisor release",
    )?;
    Ok(files)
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
    fn xfs_info_accepts_delimiters_but_requires_unambiguous_features() {
        for info in [
            "reflink=1 bigtime=1\nnaming =version 2 ascii-ci=0, ftype=1, parent=0",
            "reflink=1,ftype=1",
        ] {
            xfs_features(info).unwrap();
        }
        for info in [
            "ftype=1",
            "ftype=0, reflink=1",
            "ftype=1, reflink=0",
            "ftype=10 reflink=1",
            "noftype=1 reflink=1",
            "ftype=0 ftype=1 reflink=1",
        ] {
            assert!(xfs_features(info).is_err());
        }
    }
    #[test]
    fn require_packaged_sentry_and_include_all_companions() {
        let root = std::env::temp_dir().join(hash(random().unwrap()));
        let sidecars = root.join("gvisor-bin");
        fs::create_dir(&root).unwrap();
        fs::create_dir(&sidecars).unwrap();
        let runtime = root.join("runsc");
        let helper = sidecars.join("checkpointgofer");
        fs::write(&helper, []).unwrap();
        assert!(runtime_files(&runtime).is_err());
        let sentry = sidecars.join("gvisor_sentry");
        fs::write(&sentry, []).unwrap();
        let files = runtime_files(&runtime).unwrap();
        for file in [
            runtime,
            root.join("containerd-shim-runsc-v1"),
            sentry,
            helper,
        ] {
            assert!(files.contains(&file));
        }
        fs::remove_dir_all(root).unwrap();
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
    #[test]
    fn quota_must_be_enforced_for_projects() {
        assert!(quota_active(
            "Project quota state on /dev/x\n Accounting: ON\n Enforcement: ON"
        ));
        assert!(!quota_active("User quota state on /dev/x\n Accounting: ON\n Enforcement: ON\nProject quota state on /dev/x\n Accounting: ON\n Enforcement: OFF"));
    }
    #[test]
    fn reject_conflicting_cgroup_modes() {
        let mut info = serde_json::json!({"Runtimes":{"runsc":{"path":"/usr/bin/runsc","runtimeArgs":["--overlay2=none","--in-sandbox-cgroup=v2"]}}});
        assert!(runtime_path(&info).is_ok());
        info["Runtimes"]["runsc"]["runtimeArgs"]
            .as_array_mut()
            .unwrap()
            .push("--in-sandbox-cgroup=v1".into());
        assert!(runtime_path(&info).is_err());
    }
}
