use super::*;
use crate::postgres_store::execution_instances::{
    instance_id, InstancePreparationFailure, RetainedInstanceAllocation, RetainedInstanceRequest,
};

fn verify_controller(
    tx: &mut postgres::Transaction<'_>,
    r: &RetainedInstanceRequest<'_>,
) -> Result<(), String> {
    verify_operation(tx, r, None, false)
}

fn verify_operation(
    tx: &mut postgres::Transaction<'_>,
    r: &RetainedInstanceRequest<'_>,
    delegated: Option<&super::super::subagent_persistence::SubagentPersistenceScope>,
    reconnect_children: bool,
) -> Result<(), String> {
    r.environment_authorization.payload.validate()?;
    if r.execution_id.trim().is_empty()
        || r.host_id.trim().is_empty()
        || !r.profile_digest.strip_prefix("sha256:").is_some_and(|h| {
            h.len() == 64
                && h.bytes()
                    .all(|v| v.is_ascii_digit() || (b'a'..=b'f').contains(&v))
        })
    {
        return Err("retained controller identity rejected".into());
    }
    let verified = super::super::controller_authority::verify_operation_authority(
        tx,
        &super::super::controller_authority::ControllerAuthorityRequest {
            environment_authorization: r.environment_authorization,
            signing_key: r.signing_key,
            workspace_id: r.workspace_id,
            lease: r.lease,
            purpose: super::super::controller_authority::ControllerPurpose::Execute,
        },
        delegated,
        reconnect_children,
    )?;
    if verified
        .lease_host_id
        .as_deref()
        .is_some_and(|host| host != r.host_id)
    {
        return Err("retained execution lease host rejected".into());
    }
    if verified.authorization.environment_profile_digest != r.profile_digest
        || verified.authorization.environment_profile.image_digest != r.image_digest
        || crate::resident_capacity::declared_usage(
            verified
                .authorization
                .environment_profile
                .resources
                .sandbox_resources(),
        ) != r.resources
    {
        return Err("retained original grant binding rejected".into());
    }
    Ok(())
}
fn allocation(
    tx: &mut impl GenericClient,
    execution: &str,
) -> Result<RetainedInstanceAllocation, String> {
    let row=tx.query_opt("SELECT execution_id,agent_run_id,instance_id,environment_id,host_id,image_digest,authorization_digest,binding_digest,profile_digest,allocation_owner_json FROM runtime.execution_instances WHERE execution_id=$1 AND allocation_execution_id=execution_id AND allocation_mode='retained'", &[&execution]).map_err(|e|e.to_string())?.ok_or("retained allocation anchor missing")?;
    Ok(RetainedInstanceAllocation {
        allocation_execution_id: row.get(0),
        allocation_agent_run_id: row.get(1),
        allocation_owner: serde_json::from_str(&row.get::<_, String>(9))
            .map_err(|_| "allocation_owner_invalid")?,
        instance_id: row.get(2),
        environment_id: row.get(3),
        host_id: row.get(4),
        image_digest: row.get(5),
        authorization_digest: row.get(6),
        binding_digest: row.get(7),
        profile_digest: row.get(8),
        container_id: None,
        reused: false,
    })
}
fn associate(
    tx: &mut impl GenericClient,
    r: &RetainedInstanceRequest<'_>,
    a: &RetainedInstanceAllocation,
) -> Result<(), String> {
    let b = &r.environment_authorization.payload;
    tx.execute("INSERT INTO runtime.execution_instances(execution_id,instance_id,environment_id,session_id,agent_run_id,host_id,authorization_digest,binding_digest,image_digest,allocation_execution_id,allocation_mode,profile_digest) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'retained',$11) ON CONFLICT(execution_id) DO NOTHING", &[&r.execution_id,&a.instance_id,&b.environment_id,&b.session_id,&b.agent_run_id,&r.host_id,&b.agent_run_authorization_digest,&b.digest()?,&r.image_digest,&a.allocation_execution_id,&r.profile_digest]).map_err(|e|e.to_string())?;
    if tx.query_opt("SELECT 1 FROM runtime.execution_instances WHERE execution_id=$1 AND instance_id=$2 AND agent_run_id=$3 AND authorization_digest=$4 AND allocation_execution_id=$5 AND allocation_mode='retained'", &[&r.execution_id,&a.instance_id,&b.agent_run_id,&b.agent_run_authorization_digest,&a.allocation_execution_id]).map_err(|e|e.to_string())?.is_none() { return Err("retained execution reassignment rejected".into()); }
    Ok(())
}
fn with_retained_operation_on_client<T: Send>(
    client: &mut Client,
    delegated: Option<&super::super::subagent_persistence::SubagentPersistenceScope>,
    r: &RetainedInstanceRequest<'_>,
    expected: Option<&RetainedInstanceAllocation>,
    operation: impl FnOnce(&RetainedInstanceAllocation) -> Result<T, String> + Send,
) -> Result<T, String> {
    let mut tx = client.transaction().map_err(|e| e.to_string())?;
    verify_operation(&mut tx, r, delegated, expected.is_none())?;
    let b = &r.environment_authorization.payload;
    let row = tx.query_opt(
        "SELECT i.allocation_execution_id,s.container_id,s.workspace_id,s.memory_bytes,s.cpu_milli,s.pids,s.workspace_bytes FROM runtime.execution_instances i JOIN runtime.resident_sandboxes s ON s.execution_id=i.allocation_execution_id AND s.instance_id=i.instance_id WHERE i.execution_id=$1 AND i.agent_run_id=$2 AND i.authorization_digest=$3 AND i.environment_id=$4 AND i.host_id=$5 AND i.image_digest=$6 AND i.profile_digest=$7 AND i.allocation_mode='retained' AND s.state='resident' AND s.container_id IS NOT NULL FOR SHARE OF i,s",
        &[&r.execution_id, &b.agent_run_id, &b.agent_run_authorization_digest, &b.environment_id, &r.host_id, &r.image_digest, &r.profile_digest],
    ).map_err(|e| e.to_string())?.ok_or("retained operation association rejected")?;
    if row.get::<_, String>(2) != r.workspace_id || usage(&row, 3)? != r.resources {
        return Err("retained operation resource binding rejected".into());
    }
    let mut actual = allocation(&mut tx, &row.get::<_, String>(0))?;
    actual.container_id = row.get(1);
    // Rechecking a new reservation does not turn it into a reused sandbox.
    // Reconnecting children has no new reservation and always reuses one.
    actual.reused = expected.is_none_or(|reservation| reservation.reused);
    if expected.is_some_and(|expected| {
        actual.allocation_execution_id != expected.allocation_execution_id
            || actual.allocation_agent_run_id != expected.allocation_agent_run_id
            || actual.instance_id != expected.instance_id
            || actual.authorization_digest != expected.authorization_digest
            || actual.binding_digest != expected.binding_digest
            || actual.container_id != expected.container_id
    }) {
        return Err("retained operation incarnation rejected".into());
    }
    // Controller/job and association/resident SHARE locks remain held
    // through the real host operation. No host admission lock is needed.
    let result = operation(&actual)?;
    tx.commit().map_err(|e| e.to_string())?;
    Ok(result)
}

impl PostgresRuntimeStore {
    /// Rebind a replacement controller to the same live allocation. No create,
    /// restore, command dispatch or parent turn is admitted on this path.
    pub(crate) fn reconnect_child_allocation(
        &self,
        r: &RetainedInstanceRequest<'_>,
        install_fence: impl FnOnce(&RetainedInstanceAllocation) -> Result<(), String> + Send,
    ) -> Result<RetainedInstanceAllocation, String> {
        self.with_client(|client| {
            with_retained_operation_on_client(client, None, r, None, |allocation| {
                install_fence(allocation)?;
                Ok(allocation.clone())
            })
        })
    }

    pub(crate) fn child_execution_id(&self, run: &str, digest: &str) -> Result<String, String> {
        self.with_client(|client| {
            client
                .query_one(
                    "SELECT i.execution_id FROM runtime.execution_instances i
             JOIN runtime.resident_sandboxes s ON s.execution_id=i.allocation_execution_id
                  AND s.instance_id=i.instance_id
             WHERE i.agent_run_id=$1 AND i.authorization_digest=$2 AND s.state='resident'
               AND i.allocation_mode='retained' AND s.container_id IS NOT NULL",
                    &[&run, &digest],
                )
                .map(|row| row.get(0))
                .map_err(|_| "child recovery requires the original resident execution".to_string())
        })
    }

    /// Pin current execute authority and the existing physical incarnation for
    /// one bounded task operation. This cannot allocate or restore a sandbox.
    pub(crate) fn with_retained_instance_operation<T: Send>(
        &self,
        r: &RetainedInstanceRequest<'_>,
        expected: &RetainedInstanceAllocation,
        operation: impl FnOnce(&RetainedInstanceAllocation) -> Result<T, String> + Send,
    ) -> Result<T, String> {
        self.with_client(|client| {
            with_retained_operation_on_client(
                client,
                self.subagent_persistence_scope.as_ref(),
                r,
                Some(expected),
                operation,
            )
        })
    }
    #[cfg(test)]
    pub(crate) fn prepare_retained_instance(
        &self,
        r: &RetainedInstanceRequest<'_>,
        limits: ResidentCapacity,
        inventory: impl FnOnce() -> Result<Vec<ObservedResidentSandbox>, String> + Send,
        before_create: impl FnOnce(&mut Client, &RetainedInstanceAllocation) -> Result<(), String>
            + Send,
        prepare: impl FnOnce(&RetainedInstanceAllocation) -> Result<String, String> + Send,
    ) -> Result<RetainedInstanceAllocation, String> {
        self.prepare_retained_instance_with_inventory(
            r,
            limits,
            || inventory().map(crate::resident_capacity::ResidentInventory::declarations),
            before_create,
            prepare,
        )
    }
    #[cfg(test)]
    pub(crate) fn prepare_retained_instance_with_inventory(
        &self,
        r: &RetainedInstanceRequest<'_>,
        limits: ResidentCapacity,
        inventory: impl ResidentInventorySource<crate::resident_capacity::ResidentInventory>,
        before_create: impl FnOnce(&mut Client, &RetainedInstanceAllocation) -> Result<(), String>
            + Send,
        prepare: impl FnOnce(&RetainedInstanceAllocation) -> Result<String, String> + Send,
    ) -> Result<RetainedInstanceAllocation, String> {
        self.prepare_retained_instance_then_initialize(
            r,
            limits,
            inventory,
            before_create,
            |allocation| prepare(allocation).map_err(InstancePreparationFailure::from),
            |_| Ok(()),
        )
    }
    #[cfg(test)]
    pub(crate) fn prepare_retained_instance_then_initialize(
        &self,
        r: &RetainedInstanceRequest<'_>,
        limits: ResidentCapacity,
        inventory: impl ResidentInventorySource<crate::resident_capacity::ResidentInventory>,
        before_create: impl FnOnce(&mut Client, &RetainedInstanceAllocation) -> Result<(), String>
            + Send,
        prepare: impl FnOnce(&RetainedInstanceAllocation) -> Result<String, InstancePreparationFailure>
            + Send,
        initialize: impl FnOnce(&RetainedInstanceAllocation) -> Result<(), String> + Send,
    ) -> Result<RetainedInstanceAllocation, String> {
        self.prepare_with_standby(
            r,
            limits,
            inventory,
            None,
            before_create,
            |a, _| prepare(a),
            initialize,
        )
    }

    #[allow(clippy::too_many_arguments)]
    pub(crate) fn prepare_with_standby(
        &self,
        r: &RetainedInstanceRequest<'_>,
        limits: ResidentCapacity,
        inventory: impl ResidentInventorySource<crate::resident_capacity::ResidentInventory>,
        template: Option<&str>,
        before_create: impl FnOnce(&mut Client, &RetainedInstanceAllocation) -> Result<(), String>
            + Send,
        prepare: impl FnOnce(
                &RetainedInstanceAllocation,
                Option<&prewarm::Ticket>,
            ) -> Result<String, InstancePreparationFailure>
            + Send,
        initialize: impl FnOnce(&RetainedInstanceAllocation) -> Result<(), String> + Send,
    ) -> Result<RetainedInstanceAllocation, String> {
        crate::observations::timed("preparationAttempt", || {
            let rotation = crate::runsc_rotation::Config::from_env()?;
            self.with_client(|client| {
                let mut tx = client.transaction().map_err(|e| e.to_string())?;
                super::super::resource_commit::require_durable_resource_commit(&mut tx)?;
                verify_controller(&mut tx, r)?;
                super::super::capacity_wait::register(&mut tx, r.lease)?;
                tx.commit().map_err(|e| e.to_string())
            })?;
            let mut transferred = None;
            let result = self.with_client(|client| {
            let mut environment = crate::observations::timed("environmentAcquire", || lock_environment_for_run(client, r.host_id, &r.environment_authorization.payload.environment_id, r.lease))?;
            let mut ticket=None;
            let mut a = {
            let lock = crate::observations::timed("globalAcquire", || lock_host_for_run(environment.client, r.host_id, r.lease, &mut environment.acquired_global))?;
            let snapshot = ResidentInventorySnapshot::freeze(lock.0, r.host_id, Some(&r.environment_authorization.payload.environment_id))?;
            let inventory = crate::observations::timed("preparationInventory", || inventory.collect(&snapshot.preparing))?;
            let physical=inventory.sandboxes; let shared=inventory.shared;
            let mut reservation = crate::observations::Span::new("preparationReconcileReserve");
            reconcile(lock.0,r.host_id,&physical,&snapshot)?;
            let mut tx=lock.0.transaction().map_err(|e|e.to_string())?;
            super::super::resource_commit::require_durable_resource_commit(&mut tx)?; verify_controller(&mut tx,r)?;
            let b=&r.environment_authorization.payload;
            // An orphan has no provable environment; retain its debit and block.
            let blocked=tx.query_one("SELECT EXISTS(SELECT 1 FROM runtime.resident_sandboxes s LEFT JOIN runtime.execution_instances i ON i.execution_id=s.execution_id WHERE (s.allocation_mode='unbound' AND i.execution_id IS NULL) OR (i.environment_id=$1 AND i.allocation_mode='perRun'))", &[&b.environment_id]).map_err(|e|e.to_string())?.get::<_,bool>(0);
            if blocked { return Err("retained allocation blocked by unresolved reservation".into()); }
            let holding=tx.query_opt("SELECT execution_id,host_id,workspace_id,container_id,state,memory_bytes,cpu_milli,pids,workspace_bytes FROM runtime.resident_sandboxes WHERE environment_id=$1 AND allocation_mode='retained' FOR UPDATE", &[&b.environment_id]).map_err(|e|e.to_string())?;
            let a=if let Some(row)=holding {
                let origin:String=row.get(0); let mut a=allocation(&mut tx,&origin)?;
                if row.get::<_,String>(1)!=r.host_id || row.get::<_,String>(2)!=r.workspace_id || usage(&row,5)?!=r.resources || a.image_digest!=r.image_digest || a.profile_digest!=r.profile_digest { return Err("retained allocation configuration mismatch".into()); }
                if let Some(sample) = shared.as_ref() {
                    sample.ensure_fresh(r.host_id)?;
                    // Reuse allocates no new environment and reserves no predicted growth.
                    // Existing tasks remain supervised while new Run demand waits.
                    if sample.available_memory_bytes < sample.memory_headroom_bytes {
                        return Err(RESIDENT_CAPACITY_WAIT.into());
                    }
                }
                a.container_id=row.get(3); a.reused=true;
                if row.get::<_,String>(4)!="resident" || a.container_id.is_none() || !physical.iter().any(|s|s.execution_id==origin && s.allocation_owner==a.allocation_owner && Some(&s.container_id)==a.container_id.as_ref()) { return Err("retained allocation outcome uncertain; creation blocked".into()); } a
            } else {
                // Losing the resident does not erase its allocation history.
                // Cold recovery requires a separately authorized restore path;
                // a new Run/execution cannot impersonate same-instance continuity.
                if tx.query_opt("SELECT 1 FROM runtime.execution_instances i WHERE execution_id=$1 OR (environment_id=$2 AND allocation_mode='retained' AND NOT EXISTS(SELECT 1 FROM runtime.environment_creation_attempts a WHERE a.allocation_execution_id=i.allocation_execution_id AND a.state='notDispatched') AND NOT($3 AND EXISTS(SELECT 1 FROM runtime.agent_run_cleanup_receipts c WHERE c.instance_id=i.instance_id AND c.environment_id=i.environment_id AND c.cleanup_complete AND c.physical_removed)))", &[&r.execution_id,&b.environment_id,&(b.execution_mode=="perRun")]).map_err(|e|e.to_string())?.is_some() { return Err("execution_environment_lost:retained_allocation_missing".into()); }
                ticket=prewarm::take(&mut tx,r,template)?;
                let admitted = if let Some(sample) = shared.as_ref() {
                    let (global_used, tenant_used, host_used, pending_memory) = used_shared(&mut tx, r.host_id, r.workspace_id, sample, &snapshot)?;
                    crate::shared_resident_admission::admits(&crate::shared_resident_admission::Admission {
                        global_used, tenant_used, host_used, requested: r.resources, limits,
                        host_available_bytes: sample.available_memory_bytes,
                        host_headroom_bytes: sample.memory_headroom_bytes,
                        startup_memory_bytes: crate::shared_resident_admission::startup_memory_bytes()?,
                        unobserved_host_memory_bytes: pending_memory,
                    })?
                } else {
                    let (global, tenant, host) = used(&mut tx, r.host_id, r.workspace_id)?;
                    admit_resident_resources(global, tenant, r.resources, limits.global, limits.tenant)? && host.checked_add(r.resources)?.fits(limits.host)
                };
                if !admitted {
                    // Even a matching keeper must yield under host pressure.
                    // Roll back the proposed transfer before returning its debit.
                    tx.rollback().map_err(|e|e.to_string())?;
                    let mut shed=lock.0.transaction().map_err(|e|e.to_string())?;
                    prewarm::yield_idle(&mut shed,r.host_id)?;
                    shed.commit().map_err(|e|e.to_string())?;
                    return Err(RESIDENT_CAPACITY_WAIT.into());
                }
                let a=RetainedInstanceAllocation{allocation_execution_id:r.execution_id.into(),allocation_agent_run_id:Some(b.agent_run_id.clone()),allocation_owner:centaeris_core::execution::EnvironmentTaskOwner::AgentRun{run_id:b.agent_run_id.clone()},instance_id:instance_id(r.execution_id),environment_id:b.environment_id.clone(),host_id:r.host_id.into(),image_digest:r.image_digest.into(),authorization_digest:b.agent_run_authorization_digest.clone(),binding_digest:b.digest()?,profile_digest:r.profile_digest.into(),container_id:None,reused:false};
                if let Some(config) = rotation { super::super::runsc_rotation::reserve_running(&mut tx, &super::super::runsc_rotation::RunscBinding::from(&a), config.max_running)?; } associate(&mut tx,r,&a)?; insert(&mut tx,r.host_id,r.execution_id,Some(&b.agent_run_id),r.workspace_id,None,"reserved",r.resources)?; super::super::creation_attempts::reserve(&mut tx,&a)?; a
            };
            if a.reused {
                if let Some(config) = rotation {
                    super::super::runsc_rotation::reserve_running(&mut tx, &super::super::runsc_rotation::RunscBinding::from(&a), config.max_running)?;
                }
            }
            // Controller or running-slot row waits must not extend the sample's lease.
            if let Some(sample) = shared.as_ref() { sample.ensure_fresh(r.host_id)?; }
            associate(&mut tx,r,&a)?;
            // Commit allocation + reservation before Docker. Errors and lost
            // physical acknowledgements leave the durable holding intact.
            tx.commit().map_err(|e|e.to_string())?;
            transferred=ticket.as_ref().map(|t|t.slot.clone());
            reservation.finished(true);
            drop(reservation);
            // The durable declaration covers the whole physical attempt while
            // this Environment's gate continues to reject duplicate creators.
            a
            };
            // Core persists its execution fact using this same Client, outside
            // our transaction. It must finish before authority is pinned again.
            if let Err(error)=before_create(environment.client,&a) {
                if !a.reused {
                    let mut tx=environment.client.transaction().map_err(|e|e.to_string())?;
                    super::super::resource_commit::require_durable_resource_commit(&mut tx)?;
                    verify_controller(&mut tx,r)?;
                    super::super::creation_attempts::close_before_dispatch(&mut tx,&a)?;
                    tx.commit().map_err(|e|e.to_string())?;
                }
                return Err(error);
            }
            let mut tx=environment.client.transaction().map_err(|e|e.to_string())?;
            super::super::resource_commit::require_durable_resource_commit(&mut tx)?; verify_controller(&mut tx,r)?;
            let current=tx.query_opt("SELECT container_id,state FROM runtime.resident_sandboxes WHERE host_id=$1 AND execution_id=$2 FOR UPDATE", &[&r.host_id,&a.allocation_execution_id]).map_err(|e|e.to_string())?.ok_or("retained reservation missing")?;
            if current.get::<_,String>(1)=="releasing" || current.get::<_,Option<String>>(0)!=a.container_id { return Err("retained reservation changed".into()); }
            if !a.reused {
                // Persist the conservative dispatch boundary before the host call.
                // A crash before the actual send is Unknown, never refund evidence.
                super::super::creation_attempts::dispatch(&mut tx,&a)?;
                tx.commit().map_err(|e|e.to_string())?;
                tx=environment.client.transaction().map_err(|e|e.to_string())?;
                super::super::resource_commit::require_durable_resource_commit(&mut tx)?;
                verify_controller(&mut tx,r)?;
            }
            let mut confirmation = crate::observations::Span::new("physicalConfirm");
            let prepared = prepare(&a,ticket.as_ref());
            confirmation.finished(prepared.is_ok());
            drop(confirmation);
            let container = match prepared {
                Ok(container) => container,
                Err(InstancePreparationFailure::Created {container_id, error})
                    if !a.reused && r.environment_authorization.payload.execution_mode == "perRun" => {
                    if container_id.len() != 64 || !container_id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
                        return Err("failed preparation container identity rejected".into());
                    }
                    // Creation was dispatched and returned this exact ID. Keep
                    // its debit while normal cleanup independently resolves
                    // physical presence, file protection and Host retirement.
                    let changed=tx.execute("UPDATE runtime.resident_sandboxes SET container_id=$3,state='releasing',updated_at_ms=(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint WHERE host_id=$1 AND execution_id=$2 AND state='reserved' AND container_id IS NULL", &[&r.host_id,&a.allocation_execution_id,&container_id]).map_err(|e|e.to_string())?;
                    if changed != 1 {return Err("failed preparation reservation changed".into());}
                    tx.commit().map_err(|e|e.to_string())?;
                    return Err(error);
                }
                Err(error) => return Err(error.into_error()),
            };
            if container.trim().is_empty() || a.container_id.as_ref().is_some_and(|id|id!=&container) { return Err("retained physical instance reassignment rejected".into()); }
            if let Some(t)=ticket.as_ref(){
                if container!=t.id {return Err("prewarm incarnation changed".into())}
                prewarm::finish(&mut tx,r.host_id,r.execution_id)?;
            }
            let newly_confirmed=confirm_reserved_resident(&mut tx,r.host_id,&a.allocation_execution_id,&container)?;
            if !newly_confirmed {
                let unchanged=tx.execute("UPDATE runtime.resident_sandboxes SET updated_at_ms=(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint WHERE host_id=$1 AND execution_id=$2 AND state='resident' AND container_id=$3", &[&r.host_id,&a.allocation_execution_id,&container]).map_err(|e|e.to_string())?;
                if unchanged!=1 { return Err("retained reservation confirmation rejected".into()); }
            }
            if rotation.is_some() {
                super::super::runsc_rotation::observe_running(&mut tx, &super::super::runsc_rotation::RunscBinding::from(&a), &container)?;
            }
            if newly_confirmed { super::super::capacity_wait::resident_confirmed(&mut tx,r.host_id)?; }
            tx.commit().map_err(|e|e.to_string())?; a.container_id=Some(container);
            #[cfg(test)]
            super::after_resident_preparation_commit_hook();
            // Physical existence and its resource charge are durable. Re-pin
            // current authority and the exact association for initialization.
            with_retained_operation_on_client(environment.client, None, r, Some(&a), initialize)?;
            Ok(a)
        });
            if let (Err(_), Some(slot)) = (&result, transferred) {
                self.with_client(|client| {
                    prewarm::abandon(client, r.host_id, r.execution_id, &slot)
                })?;
            }
            if !matches!(&result,Err(error) if error==RESIDENT_CAPACITY_WAIT || error==crate::resident_capacity::HOST_PREPARATION_WAIT || error==super::super::runsc_rotation::RUNSC_CAPACITY_WAIT)
            {
                self.with_client(|client| super::super::capacity_wait::clear(client, r.lease))?;
            }
            result
        })
    }
}
