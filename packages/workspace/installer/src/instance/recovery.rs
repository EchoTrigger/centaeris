use super::*;
use serde_json::json;
use std::path::PathBuf;

const BACKUPS: &str = "/var/backups/centaeris";
const TEMP: &str = "upload-temp";

fn text(path: &Path) -> Result<&str> {
    path.to_str()
        .ok_or_else(|| "invalid installation path".into())
}

fn tree_digest(dir: &Path) -> Result<String> {
    require(fs::symlink_metadata(dir)?.is_dir(), "invalid backup tree")?;
    require(
        run(
            "find",
            &[
                text(dir)?,
                "-xdev",
                "-type",
                "b,c,p,s",
                "-printf",
                "x",
                "-quit",
            ],
        )?
        .is_empty(),
        "unsupported special file in stopped volume",
    )?;
    let mut tar = Command::new("/usr/bin/tar")
        .env_clear()
        .args([
            "--numeric-owner",
            "--xattrs",
            "--acls",
            "--sort=name",
            "--format=posix",
            "--pax-option=delete=atime,delete=ctime,exthdr.name=%d/PaxHeaders/%f",
            "--one-file-system",
            "-cf",
            "-",
            ".",
        ])
        .current_dir(dir)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()?;
    let mut digest = Sha256::new();
    let result = io::copy(
        &mut tar.stdout.take().ok_or("missing archive stream")?,
        &mut digest,
    );
    require(tar.wait()?.success(), "cannot read stopped volume")?;
    result?;
    Ok(format!("{:x}", digest.finalize()))
}

fn copy_tree(source: &Path, target: &Path) -> Result<()> {
    require(!target.try_exists()?, "restore staging conflict")?;
    run(
        "cp",
        &[
            "-a",
            "--one-file-system",
            "--reflink=auto",
            "--",
            text(source)?,
            text(target)?,
        ],
    )?;
    Ok(())
}

fn volume_names(volumes: &Value) -> Result<Vec<&'static str>> {
    let volumes = volumes.as_object().ok_or("missing volume fingerprints")?;
    let mut names = DATA_VOLUMES.to_vec();
    names.push(TEMP);
    for retired in ["runtime-data", "agent-memory"] {
        if volumes.contains_key(&format!("{PROJECT}_{retired}")) {
            names.push(retired);
        }
    }
    require(
        volumes.len() == names.len()
            && names
                .iter()
                .all(|name| volumes.contains_key(&format!("{PROJECT}_{name}"))),
        "missing or unexpected installation volume",
    )?;
    Ok(names)
}

fn mount(root: &str, name: &str) -> PathBuf {
    Path::new(root)
        .join("volumes")
        .join(format!("{PROJECT}_{name}"))
        .join("_data")
}

fn stopped(names: &[&str]) -> Result<()> {
    require(
        project_containers()?.is_empty(),
        "take the project down without deleting volumes",
    )?;
    for name in names {
        require(
            docker(&["ps", "-aq", "--filter", &format!("volume={PROJECT}_{name}")])?.is_empty(),
            "another container holds an installation volume",
        )?;
    }
    Ok(())
}

fn read_record(file: &str) -> Result<Value> {
    host::protected(Path::new(file), Some(0o600))?;
    Ok(serde_json::from_slice(&fs::read(file)?)?)
}

fn env(saved: &Value) -> Result<&str> {
    saved["env"]
        .as_str()
        .ok_or_else(|| "missing installation environment".into())
}

fn installed(info: &Value, source: &Path) -> Result<Value> {
    host::protected(Path::new(STATE), Some(0o700))?;
    host::protected(source, Some(0o700))?;
    host::protected(&source.join(".env"), Some(0o600))?;
    host::protected(Path::new(STARTED), Some(0o600))?;
    let saved = read_record(RECORD)?;
    let id = upgrade::installation_id(env(&saved)?)?;
    require(
        Source::identify(&saved)? != Source::Legacy
            && identity(info, source, source_files(&saved)?)? == saved["package"]
            && env(&saved)? == fs::read_to_string(source.join(".env"))?
            && id == fs::read_to_string(STARTED)?,
        "expected the original release, configuration and installation",
    )?;
    local_enabled(&saved)?;
    Ok(saved)
}

fn check_uploads(dir: &Path) -> Result<()> {
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        require(
            entry.file_name() == ".centaeris-upload-temp.v1" && entry.file_type()?.is_file(),
            "drain temporary uploads before backup",
        )?;
    }
    Ok(())
}

pub fn snapshot(info: &Value, source: &Path) -> Result<PathBuf> {
    require(
        !Path::new(PENDING).try_exists()?,
        "resume the pending upgrade first",
    )?;
    let root = info["DockerRootDir"]
        .as_str()
        .ok_or("missing Docker root")?;
    let saved = installed(info, source)?;
    let id = upgrade::installation_id(env(&saved)?)?;
    let volumes = read_record(VOLUMES)?;
    let names = volume_names(&volumes)?;
    let check_volumes = || -> Result<()> {
        stopped(&names)?;
        require(
            volume_snapshot(id, root, true)? == fs::read(VOLUMES)?,
            "volume identity changed",
        )
    };
    check_volumes()?;
    crate::offline::check(source)?;
    check_volumes()?;
    check_uploads(&mount(root, TEMP))?;

    let base = Path::new(BACKUPS);
    let pending = base.join(format!(".partial-{}", hash(random()?)));
    host::mkdir(base, 0o700)?;
    host::mkdir(&pending, 0o700)?;
    let release = pending.join("release");
    host::mkdir(&release, 0o700)?;
    host::mkdir(&release.join("host"), 0o755)?;
    for file in source_files(&saved)? {
        fs::copy(source.join(file), release.join(file))?;
    }
    host::publish(&release.join(".env"), env(&saved)?.as_bytes(), 0o600)?;
    let mut digests = BTreeMap::new();
    for &name in names.iter().filter(|&&name| name != TEMP) {
        let src = mount(root, name);
        let digest = tree_digest(&src)?;
        copy_tree(&src, &pending.join(name))?;
        digests.insert(name, digest);
    }
    check_volumes()?;
    let manifest = serde_json::to_vec(&json!({
        "schema":1, "installation":saved, "started":id, "volumes":volumes,
        "digests":digests, "snapshot":hash(random()?)
    }))?;
    host::publish(&pending.join("manifest.json"), &manifest, 0o600)?;
    run("sync", &["-f", text(&pending)?])?;
    let path = base.join(hash(&manifest));
    require(!path.try_exists()?, "existing recovery point")?;
    fs::rename(&pending, &path)?;
    fs::File::open(base)?.sync_all()?;
    verify(info, &path, &fs::read(RECORD)?)?;
    if source != std::env::current_dir()? {
        println!("PASS recovery point {}", path.display());
    }
    Ok(path)
}

fn is_digest(value: &Value) -> bool {
    value
        .as_str()
        .is_some_and(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit()))
}

fn validate_manifest(bytes: &[u8], digest: &str) -> Result<Value> {
    require(hash(bytes) == digest, "invalid recovery point digest")?;
    let data: Value = serde_json::from_slice(bytes)?;
    let saved = &data["installation"];
    let names = volume_names(&data["volumes"])?;
    require(
        data.as_object().is_some_and(|m| m.len() == 6)
            && data["schema"] == 1
            && is_digest(&data["snapshot"])
            && data["started"] == upgrade::installation_id(env(saved)?)?
            && saved["package"]["schema"] == 1
            && saved["package"]["project"] == PROJECT
            && Source::identify(saved)? != Source::Legacy
            && data["digests"]
                .as_object()
                .is_some_and(|m| m.len() == names.len() - 1)
            && names
                .iter()
                .filter(|&&n| n != TEMP)
                .all(|&n| is_digest(&data["digests"][n])),
        "invalid recovery point contents",
    )?;
    local_enabled(saved)?;
    Ok(data)
}

fn load(info: &Value, path: &Path) -> Result<Value> {
    require(
        fs::canonicalize(path)? == path,
        "use the absolute backup path",
    )?;
    host::protected(path, Some(0o700))?;
    let manifest = path.join("manifest.json");
    host::protected(&manifest, Some(0o600))?;
    let digest = path
        .file_name()
        .and_then(|s| s.to_str())
        .ok_or("invalid backup path")?;
    let data = validate_manifest(&fs::read(manifest)?, digest)?;
    let saved = &data["installation"];
    let release = path.join("release");
    host::protected(&release, Some(0o700))?;
    host::protected(&release.join(".env"), Some(0o600))?;
    require(
        identity(info, &release, source_files(saved)?)?["files"] == saved["package"]["files"]
            && fs::read_to_string(release.join(".env"))? == env(saved)?,
        "mismatched recovery release or configuration",
    )?;
    for &name in volume_names(&data["volumes"])?
        .iter()
        .filter(|&&n| n != TEMP)
    {
        require(
            tree_digest(&path.join(name))? == data["digests"][name],
            "damaged recovery volume",
        )?;
    }
    Ok(data)
}

pub fn verify(info: &Value, backup: &Path, expected_record: &[u8]) -> Result<()> {
    let data = load(info, backup)?;
    require(
        data["installation"] == serde_json::from_slice::<Value>(expected_record)?
            && data["volumes"] == read_record(VOLUMES)?,
        "wrong upgrade recovery point",
    )
}

fn prepare_target(info: &Value, data: &Value, path: &Path, stage: &Path) -> Result<()> {
    let root = text(stage.parent().ok_or("missing Docker root")?)?;
    let id = data["started"].as_str().ok_or("missing installation id")?;
    let names = volume_names(&data["volumes"])?;
    let active = Path::new(RECORD).try_exists()?;
    if active {
        let record = read_record(RECORD)?;
        let source = record["package"]["directory"]
            .as_str()
            .ok_or("missing current release")?;
        let current = installed(info, Path::new(source))?;
        require(
            upgrade::installation_id(env(&current)?)? == id
                && volume_names(&read_record(VOLUMES)?)? == names
                && volume_snapshot(id, root, true)? == fs::read(VOLUMES)?,
            "refusing to replace another installation or mismatched volumes",
        )?;
        if Path::new(PENDING).try_exists()? {
            let pending = read_record(PENDING)?;
            require(
                pending["previous"] == hash(fs::read(RECORD)?) && pending["backup"] == text(path)?,
                "another upgrade is pending",
            )?;
        }
    } else {
        require(
            !Path::new(STATE).try_exists()?,
            "incomplete installation state",
        )?;
        fresh_host()?;
    }
    host::mkdir(stage, 0o700)?;
    if active {
        host::publish(&stage.join("installation.json"), &fs::read(RECORD)?, 0o600)?;
    }
    for &name in &names {
        let target = stage.join(name);
        if name == TEMP {
            host::mkdir(&target, 0o755)?;
        } else {
            if !target.try_exists()? {
                let partial = stage.join(hash(random()?));
                copy_tree(&path.join(name), &partial)?;
                fs::rename(partial, &target)?;
            }
        }
    }
    run("sync", &["-f", text(stage)?])?;
    Ok(())
}

fn exchange(stage: &Path, live: &Path) -> Result<()> {
    run(
        "mv",
        &[
            "--exchange",
            "--no-copy",
            "-T",
            "--",
            text(stage)?,
            text(live)?,
        ],
    )?;
    Ok(())
}

pub(super) fn write_record(path: &str, contents: &[u8]) -> Result<()> {
    let temp = Path::new(STATE).join(format!(".restore-{}", hash(contents)));
    host::publish(&temp, contents, 0o600)?;
    fs::rename(temp, path)?;
    fs::File::open(STATE)?.sync_all()?;
    Ok(())
}

pub fn restore(info: &Value, backup: &Path) -> Result<Option<bool>> {
    let data = load(info, backup)?;
    let root = info["DockerRootDir"]
        .as_str()
        .ok_or("missing Docker root")?;
    let saved = &data["installation"];
    let id = upgrade::installation_id(env(saved)?)?;
    let names = volume_names(&data["volumes"])?;
    let dir = std::env::current_dir()?;
    host::protected(&dir, Some(0o700))?;
    let package = identity(info, &dir, source_files(saved)?)?;
    require(
        !dir.starts_with(backup) && package["files"] == saved["package"]["files"],
        "restore from a separate, verified copy of the matching release",
    )?;
    let config = dir.join(".env");
    if config.try_exists()? {
        host::protected(&config, Some(0o600))?;
        require(
            fs::read_to_string(&config)? == env(saved)?,
            "conflicting release environment",
        )?;
    }
    let local = local_enabled(saved)?;
    let original = Source::identify(saved)? == Source::Original;
    let mut next = json!({"package":package, "env":saved["env"]});
    if !original {
        next["local"] = local.into();
    }
    let key = backup
        .file_name()
        .and_then(|s| s.to_str())
        .ok_or("missing recovery point")?;
    let stage = Path::new(root).join(format!("centaeris-restore-{key}"));
    let prepared = stage.join("target.json");
    stopped(&names)?;
    if !prepared.try_exists()? {
        prepare_target(info, &data, backup, &stage)?;
    }
    host::protected(&stage, Some(0o700))?;
    host::publish(&prepared, &serde_json::to_vec(&next)?, 0o600)?;
    let installed_before = stage.join("installation.json");
    if Path::new(RECORD).try_exists()? {
        let recorded = read_record(RECORD)?;
        require(
            recorded == next || recorded == read_record(text(&installed_before)?)?,
            "installation changed during restore",
        )?;
    } else {
        require(
            !installed_before.try_exists()?,
            "missing original installation",
        )?;
    }
    if Path::new(PENDING).try_exists()? {
        let plan = read_record(PENDING)?;
        require(
            plan["previous"] == hash(fs::read(&installed_before)?)
                && plan["backup"] == text(backup)?,
            "another upgrade is pending",
        )?;
    }
    let before = stage.join("volumes.json");
    if !before.try_exists()? {
        if !installed_before.try_exists()? {
            for &name in &names {
                docker(&[
                    "volume",
                    "create",
                    "--label",
                    &format!("centaeris.installation={id}"),
                    "--label",
                    &format!("com.docker.compose.project={PROJECT}"),
                    "--label",
                    &format!("com.docker.compose.volume={name}"),
                    &format!("{PROJECT}_{name}"),
                ])?;
            }
        }
        let bytes = volume_snapshot(id, root, true)?;
        if installed_before.try_exists()? {
            require(
                bytes == fs::read(VOLUMES)?,
                "stopped volumes changed during restore",
            )?;
        }
        host::publish(&before, &bytes, 0o600)?;
    }
    let previous = read_record(text(&before)?)?;
    let current: Value = serde_json::from_slice(&volume_snapshot(id, root, true)?)?;
    require(
        volume_names(&current)? == names && volume_names(&previous)? == names,
        "unexpected restore volumes",
    )?;
    stopped(&names)?;
    // An exchange keeps the prior inode in staging. On retry only switch volumes
    // whose live inode still matches the preflight record.
    let mut pending = Vec::new();
    for &name in &names {
        let key = format!("{PROJECT}_{name}");
        let staged = stage.join(name);
        let live = mount(root, name);
        let incoming = if previous[key.as_str()] == current[key.as_str()] {
            pending.push((staged.clone(), live.clone()));
            &staged
        } else {
            require(
                previous[key.as_str()][1] == run("stat", &["-c", "%d:%i", text(&staged)?])?
                    && previous[key.as_str()][2] == current[key.as_str()][2],
                "restore volume identity changed",
            )?;
            &live
        };
        if name == TEMP {
            require(
                fs::symlink_metadata(incoming)?.is_dir()
                    && fs::read_dir(incoming)?.next().is_none(),
                "expected empty temporary storage",
            )?;
        } else {
            require(
                tree_digest(incoming)? == data["digests"][name],
                "restore volume changed",
            )?;
        }
    }
    stopped(&names)?;
    if !local && installed_before.try_exists()? {
        let previous_installation = read_record(text(&installed_before)?)?;
        if local_enabled(&previous_installation)? {
            crate::local::deactivate(&previous_installation["package"]["files"])?;
        }
    }
    for (staged, live) in pending {
        exchange(&staged, &live)?;
    }
    run("sync", &["-f", text(&stage)?])?;
    host::mkdir(Path::new(STATE), 0o700)?;
    host::publish(&config, env(saved)?.as_bytes(), 0o600)?;
    host::publish(Path::new(STARTED), id.as_bytes(), 0o600)?;
    write_record(VOLUMES, &volume_snapshot(id, root, true)?)?;
    write_record(RECORD, &serde_json::to_vec(&next)?)?;
    if Path::new(PENDING).try_exists()? {
        fs::rename(
            PENDING,
            Path::new(STATE).join(format!(".rolled-back-{}", hash(random()?))),
        )?;
        fs::File::open(STATE)?.sync_all()?;
    }
    let retained = Path::new(root).join(format!("centaeris-before-{}", hash(random()?)));
    fs::rename(stage, &retained)?;
    fs::File::open(root)?.sync_all()?;
    println!(
        "PASS recovery point restored. Displaced volumes retained at {}",
        retained.display()
    );
    Ok((!original).then_some(local))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn point() -> Value {
        let template = REQUIRED
            .iter()
            .map(|key| format!("{key}=\n"))
            .collect::<String>();
        let env = generate(&template).unwrap();
        let id = upgrade::installation_id(&env).unwrap();
        let files = RELEASE_FILES
            .iter()
            .map(|&name| (name, hash(name)))
            .collect::<BTreeMap<_, _>>();
        let mut data = json!({
            "schema":1, "started":id, "snapshot":hash("snapshot"),
            "installation":{"env":env,"local":true,"package":{"schema":1, "project":PROJECT, "files":files}},
            "volumes":{}, "digests":{}
        });
        for name in DATA_VOLUMES.iter().copied().chain([TEMP]) {
            data["volumes"][format!("{PROJECT}_{name}")] = json!([name, "1:2", "time"]);
            if name != TEMP {
                data["digests"][name] = json!(hash(name));
            }
        }
        data
    }

    #[test]
    fn binds_cold_data_configuration_and_installation_as_one_recovery_point() {
        let original = point();
        let bytes = serde_json::to_vec(&original).unwrap();
        let digest = hash(&bytes);
        let valid = validate_manifest(&bytes, &digest).unwrap();
        assert_eq!(valid["installation"]["local"], true);
        let mut mixed = original.clone();
        mixed["digests"]["artifact-data"] = json!(hash("wrong versions"));
        assert!(validate_manifest(&serde_json::to_vec(&mixed).unwrap(), &digest).is_err());
        for field in ["started", "schema", "digests", "volumes", "installation"] {
            let mut incomplete = original.clone();
            incomplete[field] = Value::Null;
            let bytes = serde_json::to_vec(&incomplete).unwrap();
            assert!(validate_manifest(&bytes, &hash(&bytes)).is_err(), "{field}");
        }
    }

    #[test]
    fn accounts_for_every_volume_without_restoring_temporary_uploads() {
        let mut data = point();
        let valid = |value: &Value| {
            let bytes = serde_json::to_vec(value).unwrap();
            validate_manifest(&bytes, &hash(&bytes)).is_ok()
        };
        for name in ["runtime-data", "agent-memory"] {
            data["volumes"][format!("{PROJECT}_{name}")] = json!([name, "1:3", "time"]);
            assert!(!valid(&data));
            data["digests"][name] = json!(hash(name));
            assert!(valid(&data));
        }
        data["digests"][TEMP] = json!(hash(TEMP));
        assert!(!valid(&data));
        let mut damaged = point();
        damaged["digests"]["plugin-data"] = Value::Null;
        assert!(!valid(&damaged));
        damaged = point();
        damaged["volumes"][format!("{PROJECT}_foreign")] = json!(true);
        assert!(!valid(&damaged));
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn cold_copy_preserves_old_versions_and_detects_modified_file_bytes() {
        let dir = std::env::temp_dir().join(format!("recovery-{}", hash(random().unwrap())));
        let source = dir.join("source");
        let copy = dir.join("copy");
        fs::create_dir(&dir).unwrap();
        fs::create_dir(&source).unwrap();
        fs::write(source.join("v1"), b"one").unwrap();
        fs::write(source.join("v2"), b"two").unwrap();
        let digest = tree_digest(&source).unwrap();
        copy_tree(&source, &copy).unwrap();
        assert_eq!(tree_digest(&copy).unwrap(), digest);
        assert_eq!(fs::read(copy.join("v1")).unwrap(), b"one");
        fs::write(copy.join("v2"), b"bad").unwrap();
        assert_ne!(tree_digest(&copy).unwrap(), digest);
        fs::remove_dir_all(dir).unwrap();
    }
}
