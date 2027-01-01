use super::*;
use base64::{
    engine::general_purpose::{URL_SAFE, URL_SAFE_NO_PAD},
    Engine,
};
use std::collections::{BTreeMap, BTreeSet};

pub mod recovery;

const RECORD: &str = "/etc/centaeris/installation.json";
const VOLUMES: &str = "/etc/centaeris/volumes.json";
const STARTED: &str = "/etc/centaeris/started";
const PENDING: &str = "/etc/centaeris/upgrade.json";
const DATA_VOLUMES: &[&str] = &[
    "postgres-data",
    "artifact-data",
    "storage-data",
    "material-broker-data",
    "workspace-directory",
    "plugin-data",
];
const RELEASE_FILES: &[&str] = &[
    "compose.yaml",
    "docker-compose.local.yml",
    ".env.example",
    "host/rc",
    "host/centaeris-local.socket",
    "host/centaeris-local@.service",
    "LICENSE",
    "centaeris",
];
const ORIGINAL_FILES: &[&str] = &[
    "compose.yaml",
    "docker-compose.local.yml",
    ".env.example",
    "host/rc",
    "LICENSE",
    "centaeris",
];
const PREVIOUS_FILES: &[&str] = &[
    "compose.yaml",
    ".env.example",
    "host/environment_host_supervisor",
    "host/execution_agent",
    "host/rc",
    "host/host-supervisor.example.json",
    "host/environment-host-supervisor.service",
    "centaeris",
];
const REQUIRED: [&str; 10] = [
    "DJANGO_SECRET_KEY",
    "INTERNAL_API_TOKEN",
    "AGENT_RUN_AUTHORIZATION_SIGNING_KEY",
    "CREDENTIAL_ENCRYPTION_KEY",
    "POSTGRES_PASSWORD",
    "ARTIFACT_S3_ACCESS_KEY_ID",
    "ARTIFACT_S3_SECRET_ACCESS_KEY",
    "RUSTFS_ROOT_ACCESS_KEY",
    "RUSTFS_ROOT_SECRET_KEY",
    "CENTAERIS_INSTALLATION_ID",
];

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum Source {
    Legacy,
    Original,
    Current,
}

impl Source {
    fn files(self) -> &'static [&'static str] {
        match self {
            Self::Legacy => PREVIOUS_FILES,
            Self::Original => ORIGINAL_FILES,
            Self::Current => RELEASE_FILES,
        }
    }

    fn identify(saved: &Value) -> Result<Self> {
        let files = saved["package"]["files"]
            .as_object()
            .ok_or("missing installation file manifest")?;
        [Self::Legacy, Self::Original, Self::Current]
            .into_iter()
            .find(|kind| {
                let expected = kind.files();
                expected.len() == files.len() && expected.iter().all(|key| files.contains_key(*key))
            })
            .ok_or_else(|| "unknown or mixed installation file manifest".into())
    }
}

fn source_files(saved: &Value) -> Result<&'static [&'static str]> {
    Ok(Source::identify(saved)?.files())
}

fn local_enabled(saved: &Value) -> Result<bool> {
    match (Source::identify(saved)?, saved.get("local")) {
        (Source::Current, Some(Value::Bool(enabled))) => Ok(*enabled),
        (Source::Original | Source::Legacy, None) => Ok(false),
        _ => Err("invalid local tools setting".into()),
    }
}

struct Configuration {
    id: String,
    transition: Transition,
    local: bool,
}

enum Transition {
    Initialize,
    EnableLocal,
    Upgrade(Source),
    AlreadyUpgraded,
}

fn generate(template: &str) -> Result<String> {
    let mut keys = BTreeSet::new();
    let mut env = String::new();
    for line in template.lines() {
        env.push_str(line);
        if let Some((key, value)) = line.split_once('=') {
            if REQUIRED.contains(&key) {
                require(
                    value.is_empty() && keys.insert(key),
                    "secret slots must be empty and unique",
                )?;
                let bytes = random()?;
                let secret = match key {
                    "CREDENTIAL_ENCRYPTION_KEY" => URL_SAFE.encode(bytes),
                    "ARTIFACT_S3_ACCESS_KEY_ID" | "RUSTFS_ROOT_ACCESS_KEY" => {
                        hash(bytes)[..20].to_owned()
                    }
                    "ARTIFACT_S3_SECRET_ACCESS_KEY" | "RUSTFS_ROOT_SECRET_KEY" => {
                        URL_SAFE_NO_PAD.encode(&bytes[..30])
                    }
                    _ => hash(bytes),
                };
                env.push_str(&secret);
            }
        }
        env.push('\n');
    }
    require(
        keys.len() == REQUIRED.len(),
        "missing installation secret slots",
    )?;
    Ok(env)
}

fn identity(info: &Value, dir: &Path, components: &[&str]) -> Result<Value> {
    for name in [
        "compose.override.yaml",
        "compose.override.yml",
        "docker-compose.override.yaml",
        "docker-compose.override.yml",
    ] {
        require(!dir.join(name).try_exists()?, "unexpected Compose override")?;
    }
    let mut files = BTreeMap::new();
    for file in components {
        let path = dir.join(file);
        host::protected(&path, None)?;
        files.insert(file, hash(fs::read(path)?));
    }
    Ok(
        serde_json::json!({"schema":1,"daemon":info["ID"],"dataRoot":info["DockerRootDir"],"project":PROJECT,"directory":dir,"files":files}),
    )
}

fn project_containers() -> Result<String> {
    docker(&[
        "ps",
        "-aq",
        "--filter",
        &format!("label=com.docker.compose.project={PROJECT}"),
    ])
}

fn existing_volumes() -> Result<Vec<String>> {
    let names = docker(&["volume", "ls", "-q"])?;
    Ok(names
        .lines()
        .filter(|n| n.starts_with("centaeris-workspace_"))
        .map(str::to_owned)
        .collect())
}

fn fresh(env: &Path) -> Result<()> {
    require(
        !env.try_exists()? && !Path::new(VOLUMES).try_exists()?,
        "existing configuration without matching state",
    )?;
    fresh_host()
}

fn fresh_host() -> Result<()> {
    host::fresh()?;
    require(
        existing_volumes()?.is_empty()
            && project_containers()?.is_empty()
            && docker(&[
                "network",
                "ls",
                "-q",
                "--filter",
                &format!("label=com.docker.compose.project={PROJECT}"),
            ])?
            .is_empty(),
        "foreign project resources: use a fresh host or restore matching state",
    )
}

fn upgrade_configuration(info: &Value, package: &Value, env: &Path) -> Result<Configuration> {
    host::protected(Path::new(STATE), Some(0o700))?;
    for file in [RECORD, VOLUMES, STARTED] {
        host::protected(Path::new(file), Some(0o600))?;
    }
    let bytes = fs::read(RECORD)?;
    let saved: Value = serde_json::from_slice(&bytes)?;
    let kind = Source::identify(&saved)?;
    let local = local_enabled(&saved)?;
    if kind == Source::Legacy {
        host::legacy_stopped()?;
    } else if kind == Source::Original {
        crate::local::check_manual_installation()?;
    }
    let source = Path::new(
        saved["package"]["directory"]
            .as_str()
            .ok_or("missing original release directory")?,
    );
    host::protected(source, Some(0o700))?;
    let previous = identity(info, source, kind.files())?;
    let original = source.join(".env");
    host::protected(&original, Some(0o600))?;
    let contents = fs::read_to_string(original)?;
    let id = fs::read_to_string(STARTED)?;
    let completed = upgrade::validate_source(&saved, &previous, package, &contents, &id)?;

    let root = info["DockerRootDir"].as_str().ok_or("missing data root")?;
    require(
        fs::read(VOLUMES)? == volume_snapshot(&id, root, false)?,
        "restore matching volumes before upgrading",
    )?;
    let pending = Path::new(PENDING);
    let resume = pending.try_exists()?;
    if completed {
        require(!resume, "another upgrade is pending")?;
        return Ok(Configuration {
            id,
            transition: Transition::AlreadyUpgraded,
            local,
        });
    }
    let template = fs::read_to_string(".env.example")?;
    if !resume {
        require(
            project_containers()?.is_empty() && !env.try_exists()?,
            "take the old project down without deleting volumes and use a clean release directory",
        )?;
        let generated = generate(&template)?;
        let next = upgrade::carry_forward(&contents, &generated, kind)?;
        let mut plan = serde_json::json!({
            "package":package, "env":next, "previous":hash(&bytes), "local": local
        });
        if kind != Source::Legacy {
            plan["backup"] = serde_json::to_value(recovery::snapshot(info, source)?)?;
        }
        host::publish(pending, &serde_json::to_vec(&plan)?, 0o600)?;
    }
    host::protected(pending, Some(0o600))?;
    let plan: Value = serde_json::from_slice(&fs::read(pending)?)?;
    require(
        plan["package"] == *package && plan["previous"] == hash(&bytes) && plan["local"] == local,
        "another upgrade is pending",
    )?;
    if resume && kind != Source::Legacy {
        let backup = plan["backup"].as_str().ok_or("missing upgrade backup")?;
        recovery::verify(info, Path::new(backup), &bytes)?;
    }
    let next = plan["env"]
        .as_str()
        .ok_or("missing upgrade configuration")?;
    upgrade::validate_pending(&contents, next, &template, kind)?;
    host::publish(env, next.as_bytes(), 0o600)?;
    Ok(Configuration {
        id,
        transition: Transition::Upgrade(kind),
        local,
    })
}

fn configuration(info: &Value, upgrade: bool, local: bool) -> Result<Configuration> {
    let dir = std::env::current_dir()?;
    host::protected(&dir, Some(0o700))?;
    let env = dir.join(".env");
    let package = identity(info, &dir, RELEASE_FILES)?;
    if upgrade {
        return upgrade_configuration(info, &package, &env);
    }
    require(
        !Path::new(PENDING).try_exists()?,
        "resume the pending upgrade first",
    )?;
    let record = Path::new(RECORD);
    if !record.try_exists()? {
        fresh(&env)?;
        if local {
            crate::local::check_manual_installation()?;
        }
        host::mkdir(Path::new(STATE), 0o700)?;
        let secrets = generate(&fs::read_to_string(".env.example")?)?;
        let data = serde_json::json!({"package":package,"env":secrets, "local":local});
        host::publish(record, &serde_json::to_vec(&data)?, 0o600)?;
    }
    host::protected(Path::new(STATE), Some(0o700))?;
    host::protected(record, Some(0o600))?;
    let saved: Value = serde_json::from_slice(&fs::read(record)?)?;
    require(
        saved["package"] == package,
        "daemon, directory or package mismatch",
    )?;
    let transition = match (local_enabled(&saved)?, local) {
        (true, false) => return Err("repeat init with --local for this installation".into()),
        (false, true) => {
            require(
                Path::new(STARTED).try_exists()? && project_containers()?.is_empty(),
                "finish initialization and take the project down before enabling local tools",
            )?;
            Transition::EnableLocal
        }
        _ => Transition::Initialize,
    };
    let contents = saved["env"]
        .as_str()
        .ok_or("missing original configuration")?;
    let id = upgrade::installation_id(contents)?;
    if !env.try_exists()? {
        fresh(&env)?;
    }
    host::publish(&env, contents.as_bytes(), 0o600)?;
    Ok(Configuration {
        id: id.to_owned(),
        transition,
        local,
    })
}

fn validate_owner(volume: &Value, id: &str) -> Result<()> {
    require(
        volume["Driver"] == "local"
            && volume["Labels"]["centaeris.installation"] == id
            && volume["Labels"]["com.docker.compose.project"] == PROJECT
            && (volume["Options"].is_null()
                || volume["Options"]
                    .as_object()
                    .is_some_and(serde_json::Map::is_empty)),
        "foreign or non-local project volume",
    )
}

fn volume_snapshot(id: &str, root: &str, require_all: bool) -> Result<Vec<u8>> {
    let mut volumes = BTreeMap::new();
    for name in existing_volumes()? {
        let v: Value = serde_json::from_str(&docker(&[
            "volume",
            "inspect",
            "--format",
            "{{json .}}",
            &name,
        ])?)?;
        validate_owner(&v, id)?;
        let mount = v["Mountpoint"].as_str().ok_or("missing mountpoint")?;
        let expected = Path::new(root).join("volumes").join(&name).join("_data");
        require(
            expected == Path::new(mount) && fs::canonicalize(mount)? == expected,
            "unexpected Docker volume path",
        )?;
        let inode = run("stat", &["-c", "%d:%i", mount])?;
        require(
            inode.split(':').next() == Some(run("stat", &["-c", "%d", root])?.as_str()),
            "volume on another device",
        )?;
        volumes.insert(name, serde_json::json!([mount, inode, v["CreatedAt"]]));
    }
    if require_all || Path::new(VOLUMES).try_exists()? {
        for name in DATA_VOLUMES.iter().copied().chain(["upload-temp"]) {
            require(
                volumes.contains_key(&format!("{PROJECT}_{name}")),
                "missing persistent volume",
            )?;
        }
    }
    Ok(serde_json::to_vec(&volumes)?)
}

pub(super) fn pinned(image: &str) -> bool {
    image.split_once("@sha256:").is_some_and(|(repo, d)| {
        !repo.is_empty() && d.len() == 64 && d.bytes().all(|b| b.is_ascii_hexdigit())
    })
}

fn release_images(config: &Value) -> Result<BTreeSet<&str>> {
    require(config["name"] == PROJECT, "unexpected Compose project")?;
    let services = config["services"].as_object().ok_or("missing services")?;
    let processor = &config["services"]["document-processor"];
    require(
        processor["runtime"] == "runc"
            && processor["image"].is_string()
            && ["material-init", "material-worker"].iter().all(|name| {
                config["services"][*name]["environment"]["MATERIAL_PROCESSOR_IMAGE"]
                    == processor["image"]
            }),
        "require the same runc document image for installation and processing",
    )?;
    let mut images = BTreeSet::new();
    for service in services.values() {
        let image = service["image"].as_str().ok_or("missing image")?;
        require(
            pinned(image) && service.get("build").is_none(),
            "require pinned prebuilt images",
        )?;
        images.insert(image);
    }
    Ok(images)
}

fn pull() -> Result<()> {
    let config: Value =
        serde_json::from_str(&compose(&["--profile", "*", "config", "--format", "json"])?)?;
    for image in release_images(&config)? {
        let inspect = || {
            docker(&[
                "image",
                "inspect",
                "--format",
                "{{json .RepoDigests}}",
                image,
            ])
        };
        let installed = match inspect() {
            Ok(result) => result,
            Err(_) => {
                docker(&["pull", image]).map_err(|_| format!("cannot pull {image}"))?;
                inspect()?
            }
        };
        let digests: Vec<String> = serde_json::from_str(&installed)?;
        let digest = image.split_once('@').ok_or("invalid digest")?.1;
        require(
            digests
                .iter()
                .any(|d| d.split_once('@').is_some_and(|(_, v)| v == digest)),
            "local Docker image digest mismatch",
        )?;
    }
    Ok(())
}

pub fn prepare(info: &Value, upgrade: bool, local: bool) -> Result<bool> {
    let Configuration {
        id,
        transition,
        local,
    } = configuration(info, upgrade, local)?;
    if matches!(transition, Transition::AlreadyUpgraded) {
        println!("PASS this release is already installed");
        return Ok(local);
    }
    let root = info["DockerRootDir"].as_str().ok_or("missing data root")?;
    let record = Path::new(VOLUMES);
    let before = volume_snapshot(&id, root, false)?;
    if record.try_exists()? {
        host::protected(record, Some(0o600))?;
        require(
            fs::read(record)? == before,
            "volume identity changed, restore the matching instance",
        )?;
    }
    for cid in project_containers()?.lines() {
        let path = docker(&[
            "inspect",
            "--format",
            r#"{{index .Config.Labels "com.docker.compose.project.working_dir"}}"#,
            cid,
        ])?;
        require(
            Path::new(&path) == std::env::current_dir()?,
            "container belongs to another deployment",
        )?;
        if upgrade {
            let name = docker(&[
                "inspect",
                "--format",
                r#"{{index .Config.Labels "com.docker.compose.service"}}"#,
                cid,
            ])?;
            require(
                matches!(
                    name.as_str(),
                    "postgres" | "redis" | "material-broker" | "rustfs" | "api-init"
                ),
                "stop all consumers before resuming the upgrade",
            )?;
        }
    }
    require(
        !Path::new(STARTED).try_exists()? || record.try_exists()?,
        "missing volume identity, restore the matching state",
    )?;
    println!("Checking pinned images and pulling missing digests");
    pull()?;
    if upgrade {
        upgrade::check_postgres_version()?;
    }
    if matches!(transition, Transition::EnableLocal) {
        crate::local::check_manual_installation()?;
        let mut saved: Value = serde_json::from_slice(&fs::read(RECORD)?)?;
        saved["local"] = true.into();
        recovery::write_record(RECORD, &serde_json::to_vec(&saved)?)?;
    }
    if local {
        crate::local::install()?;
    }
    println!("Checking isolated document conversion");
    let receipt = compose(&[
        "run",
        "--rm",
        "-T",
        "--no-deps",
        "material-init",
        "--check-isolation",
    ])
    .map_err(|_| {
        "document conversion failed, check the document image and Docker resource limits"
    })?;
    require(receipt == "verified", "invalid document conversion receipt")?;
    if !record.try_exists()? {
        compose(&[
            "create",
            "--no-recreate",
            "postgres",
            "redis",
            "material-broker",
            "rustfs",
            "api-init",
            "api",
        ])?;
    }
    let snapshot = volume_snapshot(&id, root, true)?;
    host::publish(record, &snapshot, 0o600)?;
    host::publish(Path::new(STARTED), id.as_bytes(), 0o600)?;
    if matches!(transition, Transition::Upgrade(Source::Legacy)) {
        host::legacy_stopped()?;
        upgrade::rotate_database_password()?;
    }
    println!("Starting PostgreSQL, Redis, broker and RustFS");
    compose(&["up", "-d", "postgres", "redis", "material-broker", "rustfs"])?;
    println!("Initializing versioned artifact storage");
    compose(&["run", "--rm", "-T", "--no-deps", "artifact-init"])?;
    println!("Migrating database and initializing indexes");
    compose(&["up", "-d", "api-init"])?;
    let cid = compose(&["ps", "-aq", "api-init"])?;
    require(
        !cid.is_empty() && docker(&["wait", &cid])? == "0",
        "api-init did not complete successfully",
    )?;
    println!("Probing and registering the document processor");
    let digest = compose(&["run", "--rm", "-T", "--no-deps", "material-init"])
        .map_err(|_| "document processor initialization failed; check the document image, Docker and database, then retry init in this directory")?;
    require(
        digest
            .strip_prefix("sha256:")
            .is_some_and(|value| value.len() == 64 && value.bytes().all(|b| b.is_ascii_hexdigit())),
        "invalid document processor registration receipt",
    )?;
    println!("PASS document processor specification {digest}");
    if upgrade {
        // Keep the old installation record authoritative until all probes succeed.
        fs::rename(PENDING, RECORD)?;
        fs::File::open(STATE)?.sync_all()?;
    }
    Ok(local)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_known_release_manifests_and_local_modes_are_accepted() {
        let mut saved = serde_json::json!({"package": {"files": {}}});
        for kind in [Source::Legacy, Source::Original, Source::Current] {
            let files: BTreeMap<_, _> = kind
                .files()
                .iter()
                .map(|name| (*name, hash(name)))
                .collect();
            saved["package"]["files"] = serde_json::to_value(files).unwrap();
            assert_eq!(Source::identify(&saved).unwrap(), kind);
            if kind == Source::Current {
                assert!(local_enabled(&saved).is_err());
                saved["local"] = "false".into();
                assert!(local_enabled(&saved).is_err());
                for enabled in [true, false] {
                    saved["local"] = enabled.into();
                    assert_eq!(local_enabled(&saved).unwrap(), enabled);
                }
            } else {
                assert!(!local_enabled(&saved).unwrap());
            }
        }
        saved["package"]["files"]["host/execution_agent"] = hash("unexpected").into();
        assert!(source_files(&saved).is_err());
        saved["package"]["files"]
            .as_object_mut()
            .unwrap()
            .remove("docker-compose.local.yml");
        assert!(source_files(&saved).is_err());
        saved["package"]["files"]
            .as_object_mut()
            .unwrap()
            .remove("host/execution_agent");
        assert!(source_files(&saved).is_err());
    }

    #[test]
    fn consecutive_upgrades_preserve_all_credentials_and_reject_changed_pending_settings() {
        let template = REQUIRED
            .iter()
            .map(|name| format!("{name}=\n"))
            .collect::<String>();
        let template = format!("{template}WEB_ORIGIN=http://localhost:6767\n");
        let mut previous = generate(&template).unwrap();
        let settings = |env: &str| env.lines().map(str::to_owned).collect::<BTreeSet<_>>();
        let original = settings(&previous);
        for kind in [Source::Original, Source::Current] {
            let generated = generate(&template).unwrap();
            let next = upgrade::carry_forward(&previous, &generated, kind).unwrap();
            assert_eq!(settings(&next), original);
            upgrade::validate_pending(&previous, &next, &template, kind).unwrap();
            for key in [
                "POSTGRES_PASSWORD",
                "INTERNAL_API_TOKEN",
                "ARTIFACT_S3_SECRET_ACCESS_KEY",
                "WEB_ORIGIN",
            ] {
                let line = next
                    .lines()
                    .find(|line| line.starts_with(&format!("{key}=")))
                    .unwrap();
                for invalid in [
                    next.replace(line, &format!("{key}=changed")),
                    next.replace(&format!("{line}\n"), ""),
                ] {
                    assert!(
                        upgrade::validate_pending(&previous, &invalid, &template, kind).is_err()
                    );
                }
            }
            previous = next;
        }
    }

    #[test]
    fn secrets_are_unique_and_fernet_is_padded() {
        let template = REQUIRED
            .iter()
            .map(|k| format!("{k}=\n"))
            .collect::<String>();
        let first = generate(&template).unwrap();
        let next = generate(&template).unwrap();
        let mut values = BTreeSet::new();
        for line in first.lines().chain(next.lines()) {
            let (k, v) = line.split_once('=').unwrap();
            assert!(values.insert(v));
            match k {
                "CREDENTIAL_ENCRYPTION_KEY" => assert_eq!(URL_SAFE.decode(v).unwrap().len(), 32),
                "ARTIFACT_S3_ACCESS_KEY_ID" | "RUSTFS_ROOT_ACCESS_KEY" => assert_eq!(v.len(), 20),
                _ => assert!(v.len() >= 40),
            }
        }
        assert!(generate(&format!("{template}POSTGRES_PASSWORD=\n")).is_err());
        assert!(
            generate(&template.replace("POSTGRES_PASSWORD=", "POSTGRES_PASSWORD=fixture")).is_err()
        );
        assert!(generate("").is_err());
    }
    #[test]
    fn upgrade_rotates_only_transient_credentials_from_the_installation_template() {
        let template = REQUIRED
            .iter()
            .map(|name| format!("{name}=\n"))
            .collect::<String>();
        let source = generate(&format!(
            "{template}RUNTIME_PORT=9000\nMATERIAL_PROCESSOR_RUNTIME=retired\n"
        ))
        .unwrap();
        let candidate = generate(&template).unwrap();
        let upgraded = upgrade::carry_forward(&source, &candidate, Source::Legacy).unwrap();
        let settings = |value: &str| {
            value
                .lines()
                .map(|line| {
                    let (k, v) = line.split_once('=').unwrap();
                    (k.to_owned(), v.to_owned())
                })
                .collect::<BTreeMap<_, _>>()
        };
        let old = settings(&source);
        let fresh = settings(&candidate);
        let next = settings(&upgraded);
        assert_eq!(next.len(), REQUIRED.len());
        for key in REQUIRED {
            if matches!(key, "POSTGRES_PASSWORD" | "INTERNAL_API_TOKEN") {
                assert_eq!(next[key], fresh[key]);
                assert_ne!(next[key], old[key]);
            } else {
                assert_eq!(next[key], old[key]);
            }
        }
        assert_eq!(
            upgrade::carry_forward(&source, &upgraded, Source::Legacy).unwrap(),
            upgraded
        );
    }

    #[test]
    fn restored_and_pending_installations_require_the_original_data_keys() {
        let template = REQUIRED
            .iter()
            .map(|name| format!("{name}=\n"))
            .collect::<String>();
        let source = generate(&template).unwrap();
        let pending =
            upgrade::carry_forward(&source, &generate(&template).unwrap(), Source::Legacy).unwrap();
        for key in [
            "AGENT_RUN_AUTHORIZATION_SIGNING_KEY",
            "CREDENTIAL_ENCRYPTION_KEY",
        ] {
            let line = source
                .lines()
                .find(|line| line.starts_with(&format!("{key}=")))
                .unwrap();
            for invalid in [String::new(), format!("{key}="), format!("{key}=   ")] {
                let damaged = source.replace(line, &invalid);
                assert!(upgrade::installation_id(&damaged).is_err());
                assert!(upgrade::carry_forward(&damaged, &pending, Source::Legacy).is_err());
            }
            assert!(
                upgrade::carry_forward(&source, &pending.replace(line, ""), Source::Legacy)
                    .is_err()
            );
            let changed = pending.replace(line, &format!("{key}=changed"));
            assert_ne!(
                upgrade::carry_forward(&source, &changed, Source::Legacy).unwrap(),
                changed
            );
        }
    }

    #[test]
    fn foreign_volumes_block_resume() {
        let v = serde_json::json!({"Driver":"local","Labels":{"centaeris.installation":"own","com.docker.compose.project":PROJECT}});
        assert!(validate_owner(&v, "own").is_ok());
        assert!(validate_owner(&v, "other").is_err());
        assert!(validate_owner(&Value::Null, "own").is_err());
    }
    #[test]
    fn installation_and_document_tasks_use_the_same_pinned_image() {
        let document = format!("processor@sha256:{}", "a".repeat(64));
        let api = format!("api@sha256:{}", "b".repeat(64));
        let worker = serde_json::json!({
            "image":api, "environment":{"MATERIAL_PROCESSOR_IMAGE":document}
        });
        let config = serde_json::json!({"name":PROJECT, "services":{
            "document-processor":{"image":document,"runtime":"runc"},
            "material-init":worker, "material-worker":worker
        }});
        assert_eq!(
            release_images(&config).unwrap(),
            BTreeSet::from([api.as_str(), document.as_str()])
        );
        for name in ["material-init", "material-worker"] {
            let mut mismatched = config.clone();
            mismatched["services"][name]["environment"]["MATERIAL_PROCESSOR_IMAGE"] =
                api.as_str().into();
            assert!(release_images(&mismatched).is_err());
        }
    }
    #[test]
    fn floating_image_is_rejected() {
        assert!(pinned(&format!("repo@sha256:{}", "a".repeat(64))));
        assert!(!pinned("repo:latest"));
        assert!(!pinned("repo@sha256:1234"));
    }
}
