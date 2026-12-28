//! One delivery updates its original reservation. A replay cannot create
//! another row, revise reported counts or restore erased diagnostics.
use super::{
    admission::RECEIPT_CONFLICT, log_token_count, receipt_write_error, AttemptOutcome,
    AttemptStatus, Authority, Dispatch, LOG_REJECTED,
};
use sha2::{Digest, Sha256};

impl Authority {
    pub(super) fn settle(
        &self,
        dispatch: &Dispatch,
        log: &AttemptOutcome,
    ) -> Result<(), &'static str> {
        if log.error.contains('\0') {
            return Err(LOG_REJECTED);
        }
        let usage = &log.usage;
        let counts = [
            log_token_count(usage.input_tokens)?,
            log_token_count(usage.output_tokens)?,
            log_token_count(usage.total_tokens)?,
            log_token_count(usage.prompt_cache_hit_tokens)?,
            log_token_count(usage.prompt_cache_miss_tokens)?,
            log_token_count(usage.cache_creation_input_tokens)?,
            log_token_count(usage.reasoning_tokens)?,
        ];
        let status = log.status.label();
        // Only confirmed non-sends and unmetered rejections can release a
        // reservation without a reported token total.
        let release = matches!(
            log.status,
            AttemptStatus::NotSent | AttemptStatus::UnmeteredRejection
        );
        if release && usage.has_values() {
            return Err(LOG_REJECTED);
        }
        // The seven counters remain available after a content purge. Compare
        // them directly and keep a digest only for the erasable diagnostics.
        let digest = format!(
            "{:x}",
            Sha256::digest(format!("{status}\0{release}\0{}", log.error))
        );
        let owner = &dispatch.owner;
        self.store
            .with_client(|client| {
                let mut tx = client.transaction().map_err(receipt_write_error)?;
                let previous = tx
                    .query_opt(
                        r#"SELECT r.status, r."receiptDigest",
                          r."promptTokens",r."completionTokens",r."totalTokens",
                          r."promptCacheHitTokens",r."promptCacheMissTokens",
                          r."cacheCreationInputTokens",r."reasoningTokens"
                   FROM public.app_core_modelrunlog r
                   WHERE r.id=$1 AND r."agentRunId"=$2 AND r."modelConfig_id"=$3
                     AND r."workspaceId"=$4 AND r."userId"::text=$5
                   FOR UPDATE OF r"#,
                        &[
                            &dispatch.id,
                            &owner.agent_run_id,
                            &owner.model_config_ref,
                            &owner.workspace_id,
                            &owner.user_id,
                        ],
                    )
                    .map_err(receipt_write_error)?
                    .ok_or(RECEIPT_CONFLICT)?;
                let pending = previous.get::<_, &str>(0) == "pending";
                if !pending {
                    let old: [Option<i64>; 7] = std::array::from_fn(|i| previous.get(i + 2));
                    if previous.get::<_, Option<&str>>(1) != Some(digest.as_str()) {
                        return Err(RECEIPT_CONFLICT.into());
                    }
                    if old == counts {
                        return Ok(());
                    }
                    // A late total may replace the estimate only if all previously
                    // reported fields remain present and unchanged.
                    if old[2].is_some()
                        || counts[2].is_none()
                        || old
                            .iter()
                            .zip(&counts)
                            .any(|(old, new)| old.is_some() && old != new)
                    {
                        return Err(RECEIPT_CONFLICT.into());
                    }
                }
                let updated = tx
                    .execute(
                        r#"UPDATE public.app_core_modelrunlog r SET status=$2,
                       "promptTokens"=$3, "completionTokens"=$4, "totalTokens"=$5,
                       "promptCacheHitTokens"=$6, "promptCacheMissTokens"=$7,
                       "cacheCreationInputTokens"=$8, "reasoningTokens"=$9,
                       "receiptDigest"=$10,
                       "estimatedTokens"=CASE WHEN $12 THEN 0 ELSE r."estimatedTokens" END,
                       error=CASE WHEN r.status='pending' AND EXISTS (
                           SELECT 1 FROM public.app_core_agentrun a
                           JOIN public.app_core_session s ON s.id=a.session_id
                           WHERE a.id=r."agentRunId" AND s."deletedAt" IS NULL
                       ) THEN $11 ELSE r.error END
                   WHERE r.id=$1"#,
                        &[
                            &dispatch.id,
                            &status,
                            &counts[0],
                            &counts[1],
                            &counts[2],
                            &counts[3],
                            &counts[4],
                            &counts[5],
                            &counts[6],
                            &digest,
                            &log.error,
                            &release,
                        ],
                    )
                    .map_err(receipt_write_error)?;
                if updated != 1 {
                    return Err(RECEIPT_CONFLICT.into());
                }
                tx.commit().map_err(receipt_write_error)
            })
            .map_err(|reason| match reason.as_str() {
                LOG_REJECTED => LOG_REJECTED,
                RECEIPT_CONFLICT => RECEIPT_CONFLICT,
                _ => "native_model_log_unavailable",
            })
    }
}
