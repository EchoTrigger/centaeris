use super::*;

fn space(root: &str) -> Result<()> {
    let value = run("df", &["-B1", "--output=avail", root], None)?;
    let free = value
        .lines()
        .last()
        .ok_or("unknown free space")?
        .trim()
        .parse::<u64>()?;
    require(
        free > 1024 * 1024 * 1024,
        "require >1 GiB free on Docker backing disk for quota probe",
    )
}

pub fn quota(image: &str, root: &str) -> Result<()> {
    space(root)?;
    let nonce = hash(random()?);
    let name = format!("centaeris-quota-{nonce}");
    println!("Checking Docker writable layer using disposable container {name}");
    let code = r#"
set -eu
test ! -e /var/run/docker.sock
test ! -e /run/centaeris-host/control.sock
grep -Eq '^CapEff:[[:space:]]+0+$' /proc/self/status
grep -q ' /sys/fs/cgroup cgroup2 ro[, ]' /proc/mounts
test -x /opt/centaeris/bin/execution_agent
cmp /tmp/.centaeris-rootfs /opt/centaeris/bin/execution_agent
grep -q ' /tmp/.centaeris-rootfs [^ ]* ro[, ]' /proc/mounts
printf '%s' "$1" >/home/agent/marker
dd if=/dev/zero of=/home/agent/data bs=1048576 count=60 conv=fsync status=none
if error=$(LC_ALL=C dd if=/dev/zero of=/home/agent/extra bs=1048576 count=10 conv=fsync status=none 2>&1); then exit 1; fi
case "$error" in *"Disk quota exceeded"*) ;; *) exit 1;; esac
printf verified
"#;
    let mount = format!(
        "type=bind,src={},dst=/tmp/.centaeris-rootfs,readonly",
        fs::canonicalize("host/execution_agent")?.display()
    );
    let id = docker(&[
        "create",
        "--name",
        &name,
        "--runtime=runsc",
        "--network=none",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--pids-limit=64",
        "--memory=512m",
        "--cpus=1",
        "--storage-opt",
        "size=67108864",
        "--mount",
        &mount,
        "--user",
        "10001:10001",
        "--entrypoint",
        "/bin/sh",
        image,
        "-c",
        code,
        "probe",
        &nonce,
    ])?;
    require(
        id.len() == 64 && id.bytes().all(|b| b.is_ascii_hexdigit()),
        "invalid probe container ID, inspect reported name",
    )?;
    let marker = format!("{STATE}/{name}");
    let test = (|| -> Result<()> {
        require(
            docker(&[
                "inspect",
                "--format",
                "{{.HostConfig.Runtime}} {{.HostConfig.StorageOpt.size}}",
                &id,
            ])? == "runsc 67108864",
            "StorageOpt.size readback mismatch",
        )?;
        require(
            docker(&["start", "-a", &id])? == "verified",
            "runsc quota not enforced or guest isolation check failed",
        )?;
        space(root)?;
        docker(&["cp", &format!("{id}:/home/agent/marker"), &marker])?;
        require(
            fs::read_to_string(&marker)? == nonce,
            "runsc guest write not visible through Docker archive",
        )
    })();
    let cleaned = docker(&["rm", "-f", &id]);
    if Path::new(&marker).try_exists()? {
        fs::remove_file(&marker)?
    }
    cleaned.map_err(|_| format!("cleanup failed for {id}"))?;
    test?;
    println!("PASS runsc 64 MiB quota, archive visibility and probe cleanup");
    Ok(())
}

pub fn reflink(mount: &str) -> Result<()> {
    let dir = Path::new(mount).join(format!(".centaeris-probe-{}", hash(random()?)));
    fs::create_dir(&dir)?;
    let source = dir.join("source");
    let target = dir.join("copy");
    let result = (|| -> Result<()> {
        fs::write(&source, random()?)?;
        run(
            "cp",
            &[
                "--reflink=always",
                source.to_str().ok_or("bad volume path")?,
                target.to_str().ok_or("bad volume path")?,
            ],
            None,
        )?;
        require(
            fs::read(&target)? == fs::read(&source)?,
            "workspace reflink mismatch",
        )
    })();
    for path in [&source, &target] {
        if path.try_exists()? {
            fs::remove_file(path)?
        }
    }
    fs::remove_dir(&dir).map_err(|_| format!("probe cleanup failed: {}", dir.display()))?;
    result
}
