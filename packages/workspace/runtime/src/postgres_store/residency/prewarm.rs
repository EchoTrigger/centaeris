//! A standby has its own global and host debit and no tenant. Transfer it in
//! the same durable transaction as the new per-Run reservation.
use super::*;
use crate::docker_engine::prewarm as engine;
use crate::docker_execution_host::prewarm::Template;
use crate::postgres_store::execution_instances::RetainedInstanceRequest;

pub(crate) struct Ticket {
    pub slot: String,
    pub id: String,
}

pub(super) fn charge(
    db: &mut impl GenericClient,
    host: &str,
    global: &mut ResidentResourceUsage,
    local: &mut ResidentResourceUsage,
) -> Result<u64, String> {
    let mut memory = 0;
    for row in db.query("SELECT host_id,memory_bytes,cpu_milli,pids,workspace_bytes FROM runtime.prewarm_slots w WHERE w.execution_id IS NULL",&[]).map_err(|e|e.to_string())?{
        let usage=usage(&row,1)?;
        *global=global.checked_add(usage)?;
        if row.get::<_,String>(0)==host{
            *local=local.checked_add(usage)?;
            memory=usage.memory_bytes;
        }
    }
    Ok(memory)
}

pub(crate) fn yield_idle(tx: &mut postgres::Transaction<'_>, host: &str) -> Result<(), String> {
    if let Some(row)=tx.query_opt("SELECT slot_id::text,container_id FROM runtime.prewarm_slots WHERE host_id=$1 AND execution_id IS NULL AND container_id IS NOT NULL FOR UPDATE",&[&host]).map_err(|e|e.to_string())?{
        engine::discard(&row.get::<_,String>(0),Some(&row.get::<_,String>(1)))?;
        tx.execute("DELETE FROM runtime.prewarm_slots WHERE host_id=$1",&[&host]).map_err(|e|e.to_string())?;
    }
    Ok(())
}

pub(super) fn take(
    tx: &mut postgres::Transaction<'_>,
    r: &RetainedInstanceRequest<'_>,
    template: Option<&str>,
) -> Result<Option<Ticket>, String> {
    let Some(row)=tx.query_opt("SELECT slot_id::text,container_id,template_digest,memory_bytes,cpu_milli,pids,workspace_bytes FROM runtime.prewarm_slots WHERE host_id=$1 AND execution_id IS NULL AND container_id IS NOT NULL FOR UPDATE",&[&r.host_id]).map_err(|e|e.to_string())? else{return Ok(None)};
    let t = Ticket {
        slot: row.get(0),
        id: row.get(1),
    };
    if r.environment_authorization.payload.execution_mode != "perRun"
        || template != Some(row.get::<_, String>(2).as_str())
        || usage(&row, 3)? != r.resources
        || !engine::available(&t.slot, &t.id)?
    {
        engine::discard(&t.slot, Some(&t.id))?;
        tx.execute(
            "DELETE FROM runtime.prewarm_slots WHERE host_id=$1",
            &[&r.host_id],
        )
        .map_err(|e| e.to_string())?;
        return Ok(None);
    }
    tx.execute(
        "UPDATE runtime.prewarm_slots SET execution_id=$2 WHERE host_id=$1",
        &[&r.host_id, &r.execution_id],
    )
    .map_err(|e| e.to_string())?;
    Ok(Some(t))
}

pub(super) fn finish(
    db: &mut impl GenericClient,
    host: &str,
    execution: &str,
) -> Result<(), String> {
    if db
        .execute(
            "DELETE FROM runtime.prewarm_slots WHERE host_id=$1 AND execution_id=$2",
            &[&host, &execution],
        )
        .map_err(|e| e.to_string())?
        != 1
    {
        return Err("prewarm transfer changed".into());
    }
    Ok(())
}

pub(super) fn abandon(
    db: &mut Client,
    host: &str,
    execution: &str,
    slot: &str,
) -> Result<(), String> {
    let mut tx = db.transaction().map_err(|e| e.to_string())?;
    super::super::resource_commit::require_durable_resource_commit(&mut tx)?;
    if let Some(row)=tx.query_opt("SELECT container_id FROM runtime.prewarm_slots WHERE host_id=$1 AND execution_id=$2 AND slot_id::text=$3 FOR UPDATE",&[&host,&execution,&slot]).map_err(|e|e.to_string())?{
        let id:String=row.get(0);
        engine::discard_unbound(slot,&id,execution)?;
        // A keeper has a known physical identity even if the rename never
        // succeeded. Preserve it for cleanup after the dispatch boundary.
        tx.execute("UPDATE runtime.resident_sandboxes s SET state='releasing',container_id=$3,updated_at_ms=(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint
            WHERE host_id=$1 AND execution_id=$2 AND state='reserved' AND container_id IS NULL
            AND EXISTS(SELECT FROM runtime.environment_creation_attempts a WHERE a.allocation_execution_id=s.execution_id AND a.instance_id=s.instance_id AND a.state='dispatched')",&[&host,&execution,&id]).map_err(|e|e.to_string())?;
        finish(&mut tx,host,execution)?;
    }
    tx.commit().map_err(|e| e.to_string())
}

impl PostgresRuntimeStore {
    pub(crate) fn reset_standby(&self, host: &str) -> Result<(), String> {
        self.with_client(|db|{
            let lock=wait_for_host_inventory(db,host)?;
            if let Some(row)=lock.0.query_opt("SELECT slot_id::text,container_id,execution_id FROM runtime.prewarm_slots WHERE host_id=$1",&[&host]).map_err(|e|e.to_string())?{
                let slot:String=row.get(0);
                let id:Option<String>=row.get(1);
                if let Some(execution)=row.get::<_,Option<String>>(2){
                    abandon(lock.0,host,&execution,&slot)?;
                }else{
                    engine::discard(&slot,id.as_deref())?;
                    lock.0.execute("DELETE FROM runtime.prewarm_slots WHERE host_id=$1",&[&host]).map_err(|e|e.to_string())?;
                }
            }
            engine::sweep_unclaimed()
        })
    }

    pub(crate) fn refill(&self, t: &Template) -> Result<(), String> {
        let host = t.host.as_str();
        let slot:Option<String>=self.with_client(|db|{
            // A single refiller runs per host. A pending fill here has already
            // returned or lost its acknowledgment. Never adopt it on retry.
            if let Some(row)=db.query_opt("SELECT slot_id::text,container_id,execution_id FROM runtime.prewarm_slots WHERE host_id=$1",&[&host]).map_err(|e|e.to_string())?{
                if row.get::<_,Option<String>>(2).is_some(){return Ok(None)}
                let slot:String=row.get(0);
                let id:Option<String>=row.get(1);
                if let Some(id)=id.as_deref(){
                    if engine::available(&slot,id)? {return Ok(None)}
                }
                let lock=lock_host(db,host)?;
                if lock.0.query_opt("SELECT FROM runtime.prewarm_slots WHERE slot_id::text=$1 AND execution_id IS NULL",&[&slot]).map_err(|e|e.to_string())?.is_some(){
                    engine::discard(&slot,id.as_deref())?;
                    lock.0.execute("DELETE FROM runtime.prewarm_slots WHERE slot_id::text=$1 AND execution_id IS NULL",&[&slot]).map_err(|e|e.to_string())?;
                }
                return Ok(None)
            }
            let lock=lock_host(db,host)?;
            engine::sweep_unclaimed()?;
            let snapshot=ResidentInventorySnapshot::freeze(lock.0,host,None)?;
            let inventory=crate::docker_execution_host::shared_inventory::collect_excluding(host,&snapshot.preparing)?;
            reconcile(lock.0,host,&inventory.sandboxes,&snapshot)?;
            let mut tx=lock.0.transaction().map_err(|e|e.to_string())?;
            super::super::resource_commit::require_durable_resource_commit(&mut tx)?;
            let (global,_,local)=used(&mut tx,host,"")?;
            let r=t.resources;
            if !global.checked_add(r)?.fits(t.limits.global) || !local.checked_add(r)?.fits(t.limits.host){return Ok(None)}
            if let Some(sample)=inventory.shared{
                sample.ensure_fresh(host)?;
                if sample.available_memory_bytes.saturating_sub(sample.memory_headroom_bytes)<r.memory_bytes{return Ok(None)}
            }
            let n=|v:u64|i64::try_from(v).map_err(|e|e.to_string());
            let row=tx.query_opt("INSERT INTO runtime.prewarm_slots(host_id,template_digest,memory_bytes,cpu_milli,pids,workspace_bytes) VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT(host_id) DO NOTHING RETURNING slot_id::text",&[&host,&t.digest,&n(r.memory_bytes)?,&n(r.cpu_milli)?,&n(r.pids)?,&n(r.workspace_bytes)?]).map_err(|e|e.to_string())?;
            tx.commit().map_err(|e|e.to_string())?;
            Ok(row.map(|row|row.get(0)))
        })?;
        let Some(slot) = slot else { return Ok(()) };
        // Never hold the global gate or a database connection over Docker create/start.
        let result = crate::observations::timed("standbyFill", || engine::fill(&slot, &t.body));
        self.with_client(|db|{
            match result {
                Ok(id)=>{
                    if db.execute("UPDATE runtime.prewarm_slots SET container_id=$2 WHERE slot_id=$1::text::uuid AND container_id IS NULL",&[&slot,&id]).map_err(|e|e.to_string())?!=1{
                        engine::discard(&slot,Some(&id))?;
                        return Err("prewarm reservation changed".into())
                    }
                    Ok(())
                }
                Err(e)=>{
                    engine::discard(&slot,None)?;
                    db.execute("DELETE FROM runtime.prewarm_slots WHERE slot_id=$1::text::uuid AND container_id IS NULL",&[&slot]).map_err(|e|e.to_string())?;
                    Err(e)
                }
            }
        })
    }
}
