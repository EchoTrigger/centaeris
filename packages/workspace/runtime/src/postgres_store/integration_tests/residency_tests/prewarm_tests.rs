use super::*;
use crate::postgres_store::residency::{insert, used};
use centaeris_core::execution::admit_resident_resources;

#[test]
#[ignore = "requires owned disposable PostgreSQL"]
fn postgres_prewarm_migration_preserves_v29_resident_and_history() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let (url, store) = setup();
    let run = sandbox(&store, &url, "prewarm-history", "existing-tenant");
    seed_historical_resident(&url, &run, &Arc::new(Mutex::new(Vec::new())));
    drop(store);

    let mut db = Client::connect(&url, NoTls).unwrap();
    super::super::require_owned_migration_fixture(&mut db);
    db.batch_execute(
        "DROP TABLE runtime.prewarm_slots;
         DELETE FROM runtime.schema_migrations WHERE version=30;",
    )
    .unwrap();
    let history = |db: &mut Client| {
        db.query(
            "SELECT version,applied_at_ms FROM runtime.schema_migrations ORDER BY version",
            &[],
        )
        .unwrap()
        .iter()
        .map(|r| (r.get::<_, i64>(0), r.get::<_, i64>(1)))
        .collect::<Vec<_>>()
    };
    let resident = |db: &mut Client| {
        db.query_one(
            "SELECT row_to_json(r)::text FROM runtime.resident_sandboxes r",
            &[],
        )
        .unwrap()
        .get::<_, String>(0)
    };
    let before = history(&mut db);
    assert_eq!(
        before.iter().map(|r| r.0).collect::<Vec<_>>(),
        (1..=29).collect::<Vec<_>>()
    );
    let declaration = resident(&mut db);
    drop(PostgresRuntimeStore::new(&url).unwrap());
    let after = history(&mut db);
    assert_eq!(&after[..29], before.as_slice());
    assert_eq!(after[29].0, 30);
    assert_eq!(resident(&mut db), declaration);
    assert_eq!(
        db.query_one("SELECT count(*) FROM runtime.prewarm_slots", &[])
            .unwrap()
            .get::<_, i64>(0),
        0
    );
    drop(PostgresRuntimeStore::new(&url).unwrap());
    assert_eq!(history(&mut db), after);
}

#[test]
#[ignore = "requires owned disposable PostgreSQL"]
fn postgres_prewarm_single_slot_transfers_once_and_rollback_restores_idle_debit() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let (url, _store) = setup();
    let mut db = Client::connect(&url, NoTls).unwrap();
    let mut observer = Client::connect(&url, NoTls).unwrap();
    for client in [&mut db, &mut observer] {
        super::super::owned_database::require_owned_database(client);
        client
            .batch_execute("SET search_path TO runtime, public")
            .unwrap();
    }
    let one = resources();
    let zero = ResidentResourceUsage::default();
    let cap = limits(1, 1);
    db.execute(
        "INSERT INTO runtime.prewarm_slots(host_id,template_digest,memory_bytes,cpu_milli,pids,workspace_bytes)
         VALUES ('host','template',1024,1000,16,512)", &[],
    ).unwrap();
    assert_eq!(used(&mut db, "host", "tenant").unwrap(), (one, zero, one));
    assert_eq!(used(&mut db, "other", "tenant").unwrap(), (one, zero, zero));
    db.execute(
        "UPDATE runtime.prewarm_slots SET container_id=repeat('a',64) WHERE host_id='host'",
        &[],
    )
    .unwrap();
    let (global, tenant, _) = used(&mut db, "host", "tenant").unwrap();
    assert!(!admit_resident_resources(global, tenant, one, cap.global, cap.tenant).unwrap());

    for commit in [false, true] {
        let mut tx = db.transaction().unwrap();
        assert_eq!(
            tx.execute(
                "UPDATE runtime.prewarm_slots SET execution_id='execution'
             WHERE host_id='host' AND execution_id IS NULL AND container_id IS NOT NULL",
                &[],
            )
            .unwrap(),
            1
        );
        let (global, tenant, host) = used(&mut tx, "host", "tenant").unwrap();
        assert!(admit_resident_resources(global, tenant, one, cap.global, cap.tenant).unwrap());
        assert!(host.checked_add(one).unwrap().fits(cap.host));
        insert(
            &mut tx,
            "host",
            "execution",
            Some("run"),
            "tenant",
            None,
            "reserved",
            one,
        )
        .unwrap();
        assert_eq!(used(&mut tx, "host", "tenant").unwrap(), (one, one, one));
        // A concurrent allocator must still see the old debit until commit.
        assert_eq!(
            used(&mut observer, "host", "tenant").unwrap(),
            (one, zero, one)
        );
        if commit {
            tx.commit().unwrap();
        } else {
            tx.rollback().unwrap();
            assert_eq!(used(&mut db, "host", "tenant").unwrap(), (one, zero, one));
        }
    }
    assert_eq!(
        used(&mut observer, "host", "tenant").unwrap(),
        (one, one, one)
    );
    assert_eq!(
        used(&mut observer, "host", "other").unwrap(),
        (one, zero, one)
    );
    assert_eq!(
        db.execute(
            "DELETE FROM runtime.prewarm_slots WHERE execution_id='execution'",
            &[]
        )
        .unwrap(),
        1
    );
    assert_eq!(
        used(&mut observer, "host", "tenant").unwrap(),
        (one, one, one)
    );
}
