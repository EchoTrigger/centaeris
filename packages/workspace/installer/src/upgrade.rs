//! Validate offline evidence before admitting an existing installation.
use super::*;
use crate::instance::Source;
use std::collections::BTreeMap;

fn variables(env: &str) -> Result<BTreeMap<&str, &str>> {
    let mut fields = BTreeMap::new();
    for line in env.lines().filter(|s| !s.is_empty() && !s.starts_with('#')) {
        let (name, value) = line.split_once('=').ok_or("invalid installation setting")?;
        require(
            !name.is_empty() && fields.insert(name, value).is_none(),
            "duplicate or missing installation setting",
        )?;
    }
    Ok(fields)
}

pub fn installation_id(env: &str) -> Result<&str> {
    let fields = variables(env)?;
    let id = fields
        .get("CENTAERIS_INSTALLATION_ID")
        .copied()
        .filter(|id| id.len() == 64 && id.bytes().all(|b| b.is_ascii_hexdigit()))
        .ok_or("invalid installation identity")?;
    for key in [
        "AGENT_RUN_AUTHORIZATION_SIGNING_KEY",
        "CREDENTIAL_ENCRYPTION_KEY",
        "POSTGRES_PASSWORD",
        "INTERNAL_API_TOKEN",
    ] {
        require(
            fields
                .get(key)
                .is_some_and(|value| !value.trim().is_empty()),
            "missing installation credential",
        )?;
    }
    Ok(id)
}

pub fn validate_source(
    saved: &Value,
    observed: &Value,
    candidate: &Value,
    env: &str,
    started: &str,
) -> Result<bool> {
    let source = &saved["package"];
    require(
        source == observed && saved["env"] == env && installation_id(env)? == started,
        "restore the matching installation, environment and start record",
    )?;
    require(
        source["schema"] == 1 && source["project"] == PROJECT,
        "unsupported installation record",
    )?;
    if source == candidate
        && saved["previous"].as_str().is_some_and(|digest| {
            digest.len() == 64 && digest.bytes().all(|byte| byte.is_ascii_hexdigit())
        })
    {
        return Ok(true);
    }
    require(
        ["daemon", "dataRoot", "project", "schema"]
            .iter()
            .all(|key| source[key] == candidate[key])
            && source["directory"] != candidate["directory"],
        "use a separate release directory on the existing Docker host",
    )?;
    Ok(false)
}

pub fn require_stopped(unit: &str) -> Result<()> {
    let state = variables(unit)?;
    require(
        state.get("ActiveState") == Some(&"inactive")
            && matches!(state.get("UnitFileState"), Some(&"disabled" | &"masked")),
        "stop and disable the legacy supervisor before upgrading",
    )
}

pub fn carry_forward(original: &str, generated: &str, source: Source) -> Result<String> {
    let saved = variables(original)?;
    let next = variables(generated)?;
    let mut output = String::new();
    for (name, value) in next {
        let value = match name {
            "POSTGRES_PASSWORD" | "INTERNAL_API_TOKEN" if source == Source::Legacy => {
                require(
                    saved.get(name) != Some(&value),
                    "expected new execution credentials",
                )?;
                value
            }
            _ => saved
                .get(name)
                .copied()
                .ok_or("incompatible installation configuration")?,
        };
        output.push_str(&format!("{name}={value}\n"));
    }
    require(
        installation_id(original)? == installation_id(&output)?,
        "unexpected installation identifier",
    )?;
    Ok(output)
}

pub fn validate_pending(
    original: &str,
    pending: &str,
    template: &str,
    source: Source,
) -> Result<()> {
    require(
        variables(template)?.keys().eq(variables(pending)?.keys())
            && carry_forward(original, pending, source)? == pending,
        "upgrade configuration mismatch",
    )
}

pub fn check_postgres_version() -> Result<()> {
    compose(&[
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "--entrypoint",
        "sh",
        "postgres",
        "-eu",
        "-c",
        r#"test -s "$PGDATA/PG_VERSION" && test "$(cat "$PGDATA/PG_VERSION")" = "$PG_MAJOR""#,
    ])
    .map_err(|_| "restore the original PostgreSQL data and use the same major version")?;
    Ok(())
}

/// Use only the installation's local database socket. The new secret stays in the
/// container environment and psql reads it twice from stdin, never from argv.
pub fn rotate_database_password() -> Result<()> {
    compose(&["up", "-d", "--wait", "postgres"])?;
    compose(&[
        "exec",
        "-T",
        "postgres",
        "sh",
        "-eu",
        "-c",
        r#"
set -- -Xw -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1
test "$(psql "$@" -Atc 'SELECT 1 FROM django_migrations LIMIT 1')" = 1
printf '%s\n%s\n' "$POSTGRES_PASSWORD" "$POSTGRES_PASSWORD" | psql "$@" -c '\password'
PGPASSWORD="$POSTGRES_PASSWORD" psql "$@" -h postgres -c 'SELECT 1'
"#,
    ])
    .map_err(|_| "unable to rotate and verify the installation database password")?;
    // Invalidate sessions opened before the credential change before any migration runs.
    compose(&["restart", "--no-deps", "postgres"])?;
    compose(&["up", "-d", "--wait", "postgres"])?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn upgrade_requires_the_exact_stopped_source_and_original_host() {
        let old = json!({
            "schema": 1, "daemon":"host", "dataRoot":"/data", "directory":"/old",
            "project":PROJECT, "files":{"host/execution_agent":"a", "host/environment_host_supervisor":"b"}
        });
        let mut next = old.clone();
        next["directory"] = "/new".into();
        let id = "a".repeat(64);
        let env = format!(
            "CENTAERIS_INSTALLATION_ID={id}\nPOSTGRES_PASSWORD=db\nINTERNAL_API_TOKEN=token\n\
             AGENT_RUN_AUTHORIZATION_SIGNING_KEY=signing\nCREDENTIAL_ENCRYPTION_KEY=padded=\n"
        );
        let saved = json!({"package":old,"env":env});
        let check = |source: &Value, candidate: &Value, contents: &str, started: &str| {
            validate_source(&saved, source, candidate, contents, started)
        };
        assert!(!check(&old, &next, &env, &id).unwrap());
        assert!(check(&old, &next, &env, "wrong instance").is_err());
        assert!(check(&old, &next, &format!("{env}EDITED=1\n"), &id).is_err());
        assert!(check(&old, &old, &env, &id).is_err());
        for key in ["schema", "project", "daemon", "dataRoot"] {
            let mut foreign = next.clone();
            foreign[key] = "unknown".into();
            assert!(check(&old, &foreign, &env, &id).is_err());
        }
        let mut changed = old.clone();
        changed["files"]["host/execution_agent"] = "changed".into();
        assert!(check(&changed, &next, &env, &id).is_err());
        let completed = json!({"package": next, "env": env, "previous": hash("old")});
        assert!(validate_source(&completed, &next, &next, &env, &id).unwrap());
        assert!(validate_source(&completed, &changed, &next, &env, &id).is_err());
        assert!(validate_source(&completed, &next, &next, &env, "wrong instance").is_err());
    }

    #[test]
    fn upgrade_preserves_signature_and_encryption_keys_and_drops_retired_settings() {
        let original = format!(
            "CENTAERIS_INSTALLATION_ID={}\nRUNTIME_PORT=9000\nPOSTGRES_PASSWORD=old\nINTERNAL_API_TOKEN=old\nAGENT_RUN_AUTHORIZATION_SIGNING_KEY=old\nCREDENTIAL_ENCRYPTION_KEY=padded=\nARTIFACT_S3_SECRET_ACCESS_KEY=durable\nCENTAERIS_WORKSPACE_DIRECTORY_POOL=original-pool\n",
            "a".repeat(64)
        );
        let template = original
            .replace("=old", "=fresh")
            .replace("RUNTIME_PORT=9000\n", "")
            .replace("=original-pool", "=")
            .replace("=durable", "=new")
            .replace("=padded=", "=other=")
            .replace(&"a".repeat(64), &"b".repeat(64));
        let merged = carry_forward(&original, &template, Source::Legacy).unwrap();
        let fields = variables(&merged).unwrap();
        assert_eq!(fields["CREDENTIAL_ENCRYPTION_KEY"], "padded=");
        assert_eq!(fields["ARTIFACT_S3_SECRET_ACCESS_KEY"], "durable");
        assert_eq!(fields["AGENT_RUN_AUTHORIZATION_SIGNING_KEY"], "old");
        assert_eq!(
            fields["CENTAERIS_WORKSPACE_DIRECTORY_POOL"],
            "original-pool"
        );
        for key in ["POSTGRES_PASSWORD", "INTERNAL_API_TOKEN"] {
            assert_eq!(fields[key], "fresh");
            for invalid in ["old", "", " "] {
                let stale = template.replace(&format!("{key}=fresh"), &format!("{key}={invalid}"));
                assert!(carry_forward(&original, &stale, Source::Legacy).is_err());
            }
            assert!(carry_forward(
                &original,
                &template.replace(&format!("{key}=fresh\n"), ""),
                Source::Legacy
            )
            .is_err());
        }
        assert!(!fields.contains_key("RUNTIME_PORT"));
        assert_eq!(fields["CENTAERIS_INSTALLATION_ID"], "a".repeat(64));
        assert!(carry_forward(&original, &original, Source::Legacy).is_err());
        assert!(
            carry_forward(&original, &format!("{template}UNKNOWN=1\n"), Source::Legacy).is_err()
        );
    }

    #[test]
    fn ambiguous_or_missing_state_is_not_stopped() {
        require_stopped("ActiveState=inactive\nUnitFileState=disabled").unwrap();
        require_stopped("UnitFileState=masked\nActiveState=inactive").unwrap();
        for state in [
            "",
            "ActiveState=inactive",
            "UnitFileState=disabled",
            "ActiveState=inactive\nUnitFileState=enabled",
            "ActiveState=active\nUnitFileState=disabled",
            "ActiveState=active\nActiveState=inactive\nUnitFileState=disabled",
        ] {
            assert!(require_stopped(state).is_err());
        }
        assert!(installation_id("CENTAERIS_INSTALLATION_ID=short").is_err());
        assert!(installation_id(&format!("CENTAERIS_INSTALLATION_ID={}", "z".repeat(64))).is_err());
    }
}
