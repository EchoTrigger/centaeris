"""Commit one Workspace quota reservation before a provider request and settle it in place."""
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import re

from django.db import DatabaseError, connection, transaction

from .model_usage import ModelAttempt, attempt_fields, receipt_counts, reconcile_receipt
from .models import AgentRun, ModelRunLog
from .resource_commit import require_durable_commit


_WINDOW = Path(__file__).with_name("model_quota_window.sql").read_text(encoding="utf-8")
_LIMITS = Path(__file__).with_name("model_quota_admission.sql").read_text(encoding="utf-8").replace(
    "/* model_quota_window */", _WINDOW,
)

# Check the same actor and model both when choosing the rows to lock and
# after any waits. Changes during the wait can only remove permission.
_ACTOR = """
    FROM public.app_core_agentrun run
    JOIN public.app_core_workspace workspace ON workspace.id = run.workspace_id AND workspace.status = 'active'
    JOIN public.app_core_workspacemembership member
      ON member.id = run.membership_ref AND member.workspace_id = workspace.id AND member.user_id = run.user_id
     AND member.role IN ('owner', 'admin', 'member') AND member.suspended_at IS NULL
     AND (member.revoked_at IS NULL OR run."createdAt" > member.revoked_at)
    JOIN public.auth_user actor ON actor.id = member.user_id AND actor.is_active
    JOIN public.app_core_session session
      ON session.id = run.session_id AND session.workspace_id = workspace.id AND session.owner_id = actor.id
     AND session.purpose = 'interactive' AND session.status = 'active'
     AND session."archivedAt" IS NULL AND session."deletedAt" IS NULL AND session."purgeRequestedAt" IS NULL
    JOIN public.app_core_modelconfig model ON model.id = run."modelConfig_id" AND model.enabled AND model."isCurrent"
    JOIN public.app_core_modelprovider provider
      ON provider.id = model.provider_id AND provider.workspace_id = workspace.id
     AND provider.enabled AND provider."archivedAt" IS NULL
    JOIN public.app_core_providercredential credential ON credential.provider_id = provider.id
    JOIN public.app_core_workspacemodelaccess access
      ON access.workspace_id = workspace.id AND access.family_id = model."familyId"
     AND (access.chat_all_members OR EXISTS (
         SELECT 1 FROM public.app_core_workspacemodelaccess_chat_groups permitted
         JOIN public.app_core_effective_group_membership belonging
           ON belonging.group_id = permitted.workspacegroup_id AND belonging.workspace_id = workspace.id
          AND belonging.membership_id = member.id
          AND (belonging.revoked_at IS NULL OR run."createdAt" > belonging.revoked_at)
         WHERE permitted.workspacemodelaccess_id = access.id
     ))
"""
_CURRENT = """
    WHERE run.id = %(run)s AND workspace.id = %(workspace)s
      AND actor.id = %(user)s AND model.id = %(model)s
      AND run.status IN ('queued', 'running') AND run."preAdmissionCancelledAt" IS NULL
      AND run."transitionReason" <> 'agent_run_cancel_requested'
      AND NOT EXISTS (
          SELECT 1 FROM public.app_core_sessionevent terminal
          WHERE terminal.agent_run_id = run.id AND NOT terminal.session_level
            AND terminal.payload->>'type' IN ('agent_run_completed', 'agent_run_failed', 'agent_run_interrupted')
      )
"""

# Run authority, applicable windows and the insertion share one snapshot after
# all lock waits. An attempt may cross a limit once, but never enter twice.
_ADMIT = f"""
    WITH decision AS MATERIALIZED (
        SELECT quota_time.at, limits.shared_ids, limits.exhausted, limits.incomplete,
               limits.shared_ids <@ %(locked)s::text[] AS covered
        {_ACTOR}
        CROSS JOIN (SELECT statement_timestamp() AS at, false AS expiry) quota_time
        CROSS JOIN LATERAL ({_LIMITS}) limits
        {_CURRENT} AND member.id = %(member)s
    ), reservation AS (
        INSERT INTO public.app_core_modelrunlog
            (id, "workspaceId", "userId", "agentRunId", "modelConfig_id", "admittedAt", "createdAt",
             "requestFingerprint", "estimatedTokens", "sharedQuotaIds", status, error)
        SELECT %(id)s, %(workspace)s, %(user)s, %(run)s, %(model)s, at, at,
               %(fingerprint)s, %(estimate)s, shared_ids, 'pending', ''
        FROM decision WHERE covered AND NOT exhausted AND NOT incomplete
        ON CONFLICT (id) DO NOTHING RETURNING id
    )
    SELECT d.at, d.covered, d.incomplete, d.exhausted, EXISTS (SELECT 1 FROM reservation),
           prior.id, prior."requestFingerprint" = %(fingerprint)s AND prior."agentRunId" = %(run)s
             AND prior."workspaceId" = %(workspace)s AND prior."userId" = %(user)s
             AND prior."modelConfig_id" = %(model)s
    FROM decision d LEFT JOIN public.app_core_modelrunlog prior ON prior.id = %(id)s
"""


@contextmanager
def _quota_transaction():
    # An outer transaction could still roll back after the caller sends the request.
    if not connection.get_autocommit():
        raise RuntimeError("model_quota_requires_own_transaction")
    try:
        with transaction.atomic(durable=True), connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            cursor.execute("SET LOCAL lock_timeout = '3s'")
            require_durable_commit(connection, ValueError("model_quota_unavailable"))
            yield cursor
    except DatabaseError as exc:
        raise ValueError("model_quota_unavailable") from exc


def _lock_scopes(cursor, params):
    # Workspace SHARE pins configuration edits while unrelated members run concurrently.
    cursor.execute("SET LOCAL join_collapse_limit = 1")
    cursor.execute("""
        SELECT id FROM public.app_core_workspace WHERE id = %(workspace)s AND status = 'active' FOR SHARE
    """, params)
    if not cursor.fetchone():
        raise ValueError("model_authority_denied")
    # PostgreSQL can plan the whole membership and pool selection before it
    # queues on either row. The correlated subquery locks pools only after the
    # member row has been locked. Recheck IAM and limits separately.
    cursor.execute(f"""
        WITH initiator AS MATERIALIZED (
            SELECT member.id, model."familyId"
            {_ACTOR}
            {_CURRENT}
            FOR NO KEY UPDATE OF member
        )
        SELECT initiator.id, ARRAY(
            SELECT q.id FROM public.app_core_modelquota q
            JOIN public.app_core_workspacegroup team ON team.id = q.group_id AND team.workspace_id = q.workspace_id
            WHERE q.workspace_id = %(workspace)s AND q.scope = 'shared' AND q.enabled
              AND (q."familyId" IS NULL OR q."familyId" = initiator."familyId")
              AND (team.kind = 'all_members' OR EXISTS (
                  SELECT 1 FROM public.app_core_effective_group_membership e
                  WHERE e.workspace_id = %(workspace)s AND e.membership_id = initiator.id AND e.group_id = team.id
              ))
            ORDER BY q.id FOR NO KEY UPDATE OF q
        )
        FROM initiator
    """, params)
    result = cursor.fetchone()
    if not result:
        raise ValueError("model_authority_denied")
    params["member"], params["locked"] = result


def reserve_model_attempt(
    attempt: ModelAttempt, *, request_fingerprint: str, estimated_tokens: int,
) -> ModelAttempt:
    """Return the committed identity, including the database admission time."""
    with model_reservation(
        attempt, request_fingerprint=request_fingerprint, estimated_tokens=estimated_tokens,
    ) as admitted:
        return admitted


@contextmanager
def model_reservation(attempt: ModelAttempt, *, request_fingerprint: str, estimated_tokens: int):
    """Perform final local checks after quota locks. Only send once the context exits."""
    if (not isinstance(request_fingerprint, str) or not re.fullmatch(r"[0-9a-f]{64}", request_fingerprint)
            or type(estimated_tokens) is not int or not 0 < estimated_tokens < 2**63
            or type(attempt.user_id) is not int or not 0 < attempt.user_id < 2**63
            or any(not isinstance(value, str) or not value.strip() or len(value) > 64 or "\0" in value
                   for value in (attempt.id, attempt.agent_run_id, attempt.workspace_id, attempt.model_config_id))):
        raise ValueError("model_dispatch_invalid")
    params = {
        "id": attempt.id, "run": attempt.agent_run_id, "workspace": attempt.workspace_id,
        "user": attempt.user_id, "model": attempt.model_config_id,
        "fingerprint": request_fingerprint, "estimate": estimated_tokens,
    }
    for _ in range(2):
        with _quota_transaction() as cursor:
            _lock_scopes(cursor, params)
            cursor.execute(_ADMIT, params)
            decision = cursor.fetchone()
            if decision is None:
                raise ValueError("model_authority_denied")
            at, covered, incomplete, exhausted, inserted, prior, duplicate = decision
            if prior is not None:
                raise ValueError("model_dispatch_duplicate" if duplicate else "model_dispatch_conflict")
            if not covered:
                # A group became effective during a wait. Never acquire a new lock out of order.
                continue
            if incomplete:
                raise ValueError("model_quota_unavailable")
            if exhausted:
                raise ValueError("model_quota_exhausted")
            if not inserted:
                raise ValueError("model_dispatch_conflict")
            yield replace(attempt, admitted_at=at)
            return
    raise ValueError("model_quota_unavailable")


def settle_model_attempt(
    attempt: ModelAttempt, *, status: str, usage: dict | None = None, error: str = "", api: str | None = None,
) -> ModelRunLog:
    """Settle an admitted request even if its initiator has since lost access."""
    with model_settlement(attempt, status=status, usage=usage, error=error, api=api) as receipt:
        return receipt


def _receipt_digest(status, release, error):
    return sha256(f"{status}\0{str(release).lower()}\0{error}".encode()).hexdigest()


def attempt_status(receipt):
    # A zero balance can also be a metered success. Only a committed release
    # can serve as evidence that an attempt was not sent or not charged.
    if receipt.status in ("not_sent", "error") and receipt.receiptDigest == _receipt_digest(
        receipt.status, True, receipt.error,
    ):
        return "not_sent" if receipt.status == "not_sent" else "unmetered_rejection"
    return receipt.status if receipt.status in ("pending", "success", "cancelled") else "error"


def _messages_tokens(counts):
    # The Messages adapter includes both cache reads and writes in promptTokens.
    # Reasoning is part of output. Neither breakdown adds another charge.
    prompt, output = counts["promptTokens"], counts["completionTokens"]
    hit, miss = counts["promptCacheHitTokens"], counts["promptCacheMissTokens"]
    written = counts["cacheCreationInputTokens"] or 0
    if (prompt is None or output is None or prompt + output >= 2**63
            or (hit or 0) + written > prompt or (counts["reasoningTokens"] or 0) > output
            or (miss is not None and (miss < written or miss + (hit or 0) != prompt))):
        return None
    return prompt + output


@contextmanager
def model_settlement(
    attempt: ModelAttempt, *, status: str, usage: dict | None = None, error: str = "", api: str | None = None,
):
    """A worker can commit Session delivery and the provider receipt in one transaction."""
    release = status in ("not_sent", "unmetered_rejection")
    counts = receipt_counts("error" if release else status, usage, error)
    if release and any(value is not None for value in counts.values()):
        raise ValueError("model_receipt_invalid")
    if status == "unmetered_rejection":
        status = "error"
    digest = _receipt_digest(status, release, error)
    with _quota_transaction():
        receipt = ModelRunLog.objects.select_for_update().filter(
            pk=attempt.id, **attempt_fields(attempt), estimatedTokens__isnull=False,
        ).first()
        if receipt is None:
            raise ValueError("model_receipt_conflict")
        outcome = {"status": status, "receiptDigest": digest}
        if receipt.status != "pending":
            yield reconcile_receipt(receipt, outcome, counts)
            return

        # After a purge only the counters and digest may be completed.
        if error and receipt.requestFingerprint and AgentRun.objects.filter(
            pk=attempt.agent_run_id, session__deletedAt__isnull=True, session__purgeRequestedAt__isnull=True,
        ).exists():
            outcome["error"] = error
        if release:
            outcome["estimatedTokens"] = 0
        elif status == "success" and api == "anthropic-messages" and counts["totalTokens"] is None:
            # SQL always prefers a reported total, including a late total of zero.
            tokens = _messages_tokens(counts)
            if tokens is not None:
                outcome["estimatedTokens"] = tokens
        fields = outcome | counts
        for key, value in fields.items():
            setattr(receipt, key, value)
        receipt.save(update_fields=fields)
        yield receipt
