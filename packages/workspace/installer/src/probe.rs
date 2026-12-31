use super::*;

fn space(root: &str) -> Result<()> {
    let value = run("df", &["-B1", "--output=avail", root])?;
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

fn check_boundary(receipt: &str, project: u32, report: &str) -> Result<()> {
    let extra = receipt
        .strip_prefix("verified ")
        .ok_or("missing quota receipt")?
        .parse::<u64>()?;
    // 60 MiB was synced before overflow. Allow at most 1 MiB of XFS metadata.
    require(
        (3 * 1024 * 1024..=4 * 1024 * 1024).contains(&extra),
        "unexpected runsc write boundary",
    )?;
    let id = format!("#{project}");
    let mut rows = report
        .lines()
        .map(str::split_whitespace)
        .filter(|fields| fields.clone().next() == Some(id.as_str()));
    let mut row = rows.next().ok_or("missing XFS project quota")?;
    let used = row.nth(1).ok_or("missing XFS usage")?.parse::<u64>()?;
    require(
        project != 0
            && rows.next().is_none()
            && row.nth(1) == Some("65536")
            && (60 * 1024..=64 * 1024).contains(&used),
        "expected 64 MiB XFS project hard limit and synced probe data",
    )
}

fn check_project(id: &str, root: &str, receipt: &str) -> Result<()> {
    let upper = docker(&["inspect", "--format", "{{.GraphDriver.Data.UpperDir}}", id])?;
    require(
        Path::new(&upper).starts_with(Path::new(root).join("overlay2")),
        "unexpected Docker upper directory",
    )?;
    let stat = run("xfs_io", &["-r", "-c", "stat", &upper])?;
    let project = stat
        .lines()
        .find_map(|line| line.trim().strip_prefix("fsxattr.projid = "))
        .ok_or("missing XFS project ID")?
        .parse::<u32>()?;
    let mount = run("findmnt", &["-nr", "-o", "TARGET", "-T", &upper])?;
    let report = run("xfs_quota", &["-x", "-c", "report -p -b -n", &mount])?;
    check_boundary(receipt, project, &report)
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
test ! -e /run/centaeris-local/worker.sock
grep -Eq '^CapEff:[[:space:]]+0+$' /proc/self/status
grep -q ' /sys/fs/cgroup cgroup2 ro[, ]' /proc/mounts
test ! -w /data/input
test "$(sha256sum /tmp/.centaeris-rootfs | cut -d ' ' -f 1)" = "$2"
grep -q ' /tmp/.centaeris-rootfs [^ ]* ro[, ]' /proc/mounts
printf '%s' "$1" >/data/output/marker
dd if=/dev/zero of=/data/output/data bs=1048576 count=60 conv=fsync status=none
if error=$(LC_ALL=C dd if=/dev/zero of=/data/output/extra bs=1048576 count=10 conv=fsync status=none 2>&1); then exit 1; fi
case "$error" in *"Disk quota exceeded"|*"No space left on device") ;; *) exit 1;; esac
extra=$(stat -c %s /data/output/extra)
# Docker must be able to recreate the merged mount for the archive read.
rm /data/output/extra
printf 'verified %s' "$extra"
"#;
    // Exercise the read-only bind with public bytes and the processor's own output directory.
    let source = std::env::current_dir()?.join("LICENSE");
    host::protected(&source, None)?;
    let digest = hash(fs::read(&source)?);
    let mount = format!(
        "type=bind,src={},dst=/tmp/.centaeris-rootfs,readonly",
        source.display()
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
        &digest,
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
        let receipt = docker(&["start", "-a", &id])?;
        space(root)?;
        check_project(&id, root, &receipt)?;
        docker(&["cp", &format!("{id}:/data/output/marker"), &marker])?;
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quota_requires_matching_project_limit_usage_and_boundary() {
        let receipt = "verified 4128768";
        let report = "#8 8 65536 65536 00\n#9 61452 65536 65536 00 [--------]";
        check_boundary(receipt, 9, report).unwrap();
        for bad in [
            "verified",
            "verified 0",
            "verified 4194305",
            "verified 10485760",
        ] {
            assert!(check_boundary(bad, 9, report).is_err());
        }
        for bad in [
            "#90 61452 65536 65536",
            "#9 61452 65536 0",
            "#9 8 65536 65536",
            "#9 61452 65536 98304",
            "#9 61452 65536 65536\n#9 61452 65536 65536",
        ] {
            assert!(check_boundary(receipt, 9, bad).is_err());
        }
    }
}
