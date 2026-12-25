use super::*;
use base64::{
    engine::general_purpose::{URL_SAFE, URL_SAFE_NO_PAD},
    Engine,
};
use std::collections::{BTreeMap, BTreeSet};

const RECORD: &str = "/etc/centaeris/installation.json";
const VOLUMES: &str = "/etc/centaeris/volumes.json";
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

fn identity(info: &Value, dir: &Path) -> Result<Value> {
    let mut files = BTreeMap::new();
    for file in [
        "compose.yaml",
        ".env.example",
        "host/environment_host_supervisor",
        "host/execution_agent",
        "host/rc",
        "host/host-supervisor.example.json",
        "host/environment-host-supervisor.service",
        "centaeris",
    ] {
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

fn configuration(info: &Value) -> Result<String> {
    let dir = std::env::current_dir()?;
    host::protected(&dir, Some(0o700))?;
    let env = dir.join(".env");
    let package = identity(info, &dir)?;
    for name in [
        "compose.override.yaml",
        "compose.override.yml",
        "docker-compose.override.yaml",
        "docker-compose.override.yml",
    ] {
        require(!dir.join(name).try_exists()?, "unexpected Compose override")?;
    }
    let record = Path::new(RECORD);
    if !record.try_exists()? {
        fresh(&env)?;
        host::mkdir(Path::new(STATE), 0o700)?;
        let secrets = generate(&fs::read_to_string(".env.example")?)?;
        let data = serde_json::json!({"package":package,"env":secrets});
        host::publish(record, &serde_json::to_vec(&data)?, 0o600)?;
    }
    host::protected(Path::new(STATE), Some(0o700))?;
    host::protected(record, Some(0o600))?;
    let saved: Value = serde_json::from_slice(&fs::read(record)?)?;
    require(
        saved["package"] == package,
        "daemon, directory or package mismatch",
    )?;
    let contents = saved["env"]
        .as_str()
        .ok_or("missing original configuration")?;
    if !env.try_exists()? {
        fresh(&env)?;
    }
    host::publish(&env, contents.as_bytes(), 0o600)?;
    Ok(contents
        .lines()
        .find_map(|s| s.strip_prefix("CENTAERIS_INSTALLATION_ID="))
        .filter(|v| v.len() == 64)
        .ok_or("missing instance identifier")?
        .to_owned())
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

fn volume_snapshot(id: &str, root: &str, probe: bool) -> Result<Vec<u8>> {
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
        if probe && name.ends_with("_workspace-directory") {
            probe::reflink(mount)?
        }
        volumes.insert(name, serde_json::json!([mount, inode, v["CreatedAt"]]));
    }
    if probe || Path::new(VOLUMES).try_exists()? {
        for name in [
            "postgres-data",
            "artifact-data",
            "storage-data",
            "material-broker-data",
            "workspace-directory",
        ] {
            require(
                volumes.contains_key(&format!("{PROJECT}_{name}")),
                "missing persistent volume",
            )?;
        }
    }
    Ok(serde_json::to_vec(&volumes)?)
}

fn pinned(image: &str) -> bool {
    image.split_once("@sha256:").is_some_and(|(repo, d)| {
        !repo.is_empty() && d.len() == 64 && d.bytes().all(|b| b.is_ascii_hexdigit())
    })
}

fn pull() -> Result<String> {
    let config: Value =
        serde_json::from_str(&compose(&["--profile", "*", "config", "--format", "json"])?)?;
    require(config["name"] == PROJECT, "unexpected Compose project")?;
    let services = config["services"].as_object().ok_or("missing services")?;
    let mut images = BTreeSet::new();
    for service in services.values() {
        let image = service["image"].as_str().ok_or("missing image")?;
        require(
            pinned(image) && service.get("build").is_none(),
            "require pinned prebuilt images",
        )?;
        images.insert(image);
    }
    for image in images {
        docker(&["pull", image]).map_err(|_| format!("cannot pull {image}"))?;
        let digests: Vec<String> = serde_json::from_str(&docker(&[
            "image",
            "inspect",
            "--format",
            "{{json .RepoDigests}}",
            image,
        ])?)?;
        let digest = image.split_once('@').ok_or("invalid digest")?.1;
        require(
            digests
                .iter()
                .any(|d| d.split_once('@').is_some_and(|(_, v)| v == digest)),
            "local Docker image digest mismatch",
        )?;
    }
    Ok(config["services"]["workspace-general"]["image"]
        .as_str()
        .ok_or("missing sandbox image")?
        .to_owned())
}

pub fn prepare(info: &Value) -> Result<()> {
    let id = configuration(info)?;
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
    }
    require(
        !Path::new("/etc/centaeris/started").try_exists()? || record.try_exists()?,
        "missing volume identity, restore the matching state",
    )?;
    println!("Pulling pinned images");
    let sandbox = pull()?;
    probe::quota(&sandbox, root)?;
    host::install(info)?;
    if !record.try_exists()? {
        compose(&[
            "create",
            "--no-recreate",
            "postgres",
            "redis",
            "material-broker",
            "rustfs",
            "api-init",
            "runtime",
        ])?;
    }
    let snapshot = volume_snapshot(&id, root, true)?;
    host::publish(record, &snapshot, 0o600)?;
    host::publish(Path::new("/etc/centaeris/started"), id.as_bytes(), 0o600)?;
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
        .map_err(|_| "document processor initialization failed; check the document image, runsc and database, then retry init in this directory")?;
    require(
        digest
            .strip_prefix("sha256:")
            .is_some_and(|value| value.len() == 64 && value.bytes().all(|b| b.is_ascii_hexdigit())),
        "invalid document processor registration receipt",
    )?;
    println!("PASS document processor specification {digest}");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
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
    fn foreign_volumes_block_resume() {
        let v = serde_json::json!({"Driver":"local","Labels":{"centaeris.installation":"own","com.docker.compose.project":PROJECT}});
        assert!(validate_owner(&v, "own").is_ok());
        assert!(validate_owner(&v, "other").is_err());
        assert!(validate_owner(&Value::Null, "own").is_err());
    }
    #[test]
    fn floating_image_is_rejected() {
        assert!(pinned(&format!("repo@sha256:{}", "a".repeat(64))));
        assert!(!pinned("repo:latest"));
        assert!(!pinned("repo@sha256:1234"));
    }
}
