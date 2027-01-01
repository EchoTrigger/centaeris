use super::*;

const CHECK: &str = r#"
test -s "$PGDATA/PG_VERSION" && test "$(cat "$PGDATA/PG_VERSION")" = "$PG_MAJOR" || exit 1
test ! -e "$PGDATA/postmaster.pid"
pg_ctl -D "$PGDATA" -l /tmp/postgres.log -o "-c listen_addresses='' -c unix_socket_directories=/tmp -c default_transaction_read_only=on" -w start >/dev/null
trap 'pg_ctl -D "$PGDATA" -m fast -w stop >/dev/null' EXIT
psql -X -qAt -v ON_ERROR_STOP=1 -h /tmp -U "$POSTGRES_USER" -d "$POSTGRES_DB" <<'SQL'
SELECT EXISTS(SELECT FROM app_core_agentrun WHERE status NOT IN ('completed', 'failed', 'cancelled'))
    OR EXISTS(SELECT FROM app_core_materialprocessingtask WHERE status IN ('pending', 'running'))
    OR EXISTS(SELECT FROM app_core_uploadlease);
SQL
"#;

pub fn check(source: &Path) -> Result<()> {
    let config: Value = serde_json::from_slice(&fs::read(source.join("compose.yaml"))?)?;
    let image = config["services"]["postgres"]["image"]
        .as_str()
        .ok_or("missing source PostgreSQL image")?;
    require(
        instance::pinned(image),
        "expected pinned source PostgreSQL image",
    )?;
    let settings = fs::read_to_string(source.join(".env"))?;
    let db = |name: &str| -> Result<&str> {
        settings
            .lines()
            .find(|line| {
                line.split_once('=')
                    .is_some_and(|(key, value)| key == name && !value.is_empty())
            })
            .ok_or_else(|| "missing PostgreSQL connection setting".into())
    };
    let state = docker(&[
        "run", "--rm", "--pull=never", "--network", "none", "--user", "postgres",
        "--mount", &format!("type=volume,src={PROJECT}_postgres-data,dst=/var/lib/postgresql"),
        "--env", db("POSTGRES_USER")?, "--env", db("POSTGRES_DB")?,
        "--entrypoint", "sh", image, "-eu", "-c", CHECK,
    ]).map_err(|_| "could not verify the offline PostgreSQL cluster; check its source image, data and clean shutdown")?;
    require(
        state == "f",
        "finish active runs, document processing and uploads before backup",
    )
}
