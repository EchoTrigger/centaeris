"""Run focused Runtime PostgreSQL regressions in a fresh disposable database."""
import os
import argparse
import sys
import json
from pathlib import Path
import subprocess
import uuid
from urllib.parse import quote


def database_settings():
    return {key: os.environ.get('TEST_POSTGRES_' + env_key, default)
            for key, env_key, default in (
                ('host', 'HOST', 'localhost'), ('port', 'PORT', '55432'),
                ('dbname', 'DB', 'centaeris'), ('user', 'USER', 'centaeris'),
                ('password', 'PASSWORD', 'centaeris'))}


def build_test_executable(root, env):
    result = subprocess.run(
        ['cargo', 'test', '--locked', '-p', 'runtime_server', '--bin', 'runtime_server',
         '--no-run', '--message-format=json-render-diagnostics'], cwd=root, env=env,
        stdout=subprocess.PIPE, text=True,
    )
    executables = []
    for line in result.stdout.splitlines():
        message = json.loads(line)
        if (message['reason'] == 'compiler-artifact'
                and message['target']['name'] == 'runtime_server'
                and message['target']['kind'] == ['bin']
                and message['profile']['test'] and message['executable'] is not None):
            executables.append(message['executable'])
    result.check_returncode()
    if len(executables) != 1:
        raise RuntimeError(f'Runtime test build produced {len(executables)} test executables')
    return executables[0]


def discovered_tests(output):
    names = [line.removesuffix(': test') for line in output.splitlines() if line.endswith(': test')]
    if not names or len(names) != len(set(names)):
        raise RuntimeError('outbox test discovery is empty or contains duplicates')
    return names


def required_tests():
    names = json.loads(Path(__file__).with_name('runtime_outbox_required_tests.json').read_text())
    if not names or len(names) != len(set(names)):
        raise RuntimeError('Runtime PostgreSQL required manifest is empty or contains duplicates')
    return names


def validate_required_tests(names, test_filter=None):
    expected = [name for name in required_tests() if test_filter is None or test_filter in name]
    missing = set(expected) - set(names)
    if missing:
        raise RuntimeError('Runtime PostgreSQL required tests missing: ' + ', '.join(sorted(missing)))


def drop_owned_database(admin, database, ownership_token, sql):
    row = admin.execute(
        "SELECT shobj_description(oid,'pg_database') FROM pg_database WHERE datname=%s",
        (database,),
    ).fetchone()
    if row != ('centaeris-test-owner:' + ownership_token,):
        raise RuntimeError('test database ownership changed; refusing cleanup')
    admin.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(database)))


def main(argv=()):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--test-filter', help='Run matching tests in an owned disposable database')
    parser.add_argument('--test-executable', help='Use an already-built Rust test executable')
    args = parser.parse_args(argv)
    if args.test_filter is not None and not args.test_filter.strip():
        parser.error('--test-filter must not be empty')
    import psycopg
    from psycopg import sql

    root = Path(__file__).resolve().parents[2]
    settings = database_settings()
    database = 'test_outbox_' + uuid.uuid4().hex
    ownership_token = uuid.uuid4().hex
    host = settings['host']
    if ':' in host and not host.startswith('['):
        host = '[' + host + ']'
    url = f"postgresql://{quote(settings['user'], safe='')}:{quote(settings['password'], safe='')}@{host}:{settings['port']}/{database}"
    env = {**os.environ, 'CENTAERIS_ALLOW_POSTGRES_TEST_RESET': '1',
           'CENTAERIS_TEST_POSTGRES_DATABASE': database,
           'CENTAERIS_TEST_POSTGRES_OWNERSHIP_TOKEN': ownership_token,
           'CENTAERIS_TEST_POSTGRES_URL': url, 'INTERNAL_API_TOKEN': uuid.uuid4().hex,
           'CARGO_BUILD_JOBS': '1',
           'NO_PROXY': '127.0.0.1,localhost,' + os.environ.get('NO_PROXY', ''),
           'CENTAERIS_CAPTURE_BOUNDARY_DATABASE': url,
           'CENTAERIS_PROJECTION_BOUNDARY_DATABASE': url}
    executable = args.test_executable or build_test_executable(root, env)
    commands = [[executable,
                 'transcript_capture::tests::transcript_capture_second_run_requires_committed_session_sequence',
                 '--exact'],
                [executable,
                 'postgres_store::transcript::tests::postgres_transcript_head_recovery_read_interleaves_with_next_commit',
                 '--exact'],
                [executable, 'postgres_outbox'],
                [executable, 'postgres_wait_handoff'],
                [executable, 'postgres_current_schema'],
                [executable, 'postgres_completion_delivery_upgrade'],
                [executable, 'docker_execution_host::workspace_resolution::tests::postgres_workspace_baseline_observes_revocation_after_row_lock', '--exact'],
                [executable,
                 'postgres_store::resource_commit::tests::critical_resource_transaction_overrides_asynchronous_session_without_changing_default',
                 '--exact'],
                [executable, 'postgres_store::integration_tests::residency_tests'],
                [executable, 'postgres_store::integration_tests::execution_capacity_tests'],
                [executable, 'hosted_subagent_dispatch::tests::postgres_admission_prioritizes_new_sessions_and_preserves_child_resource_order', '--exact'],
                [executable, 'postgres_store::integration_tests::execution_instance_tests'],
                [executable, 'postgres_store::integration_tests::retained_instance_tests'],
                [executable, 'postgres_store::integration_tests::host_retirement_tests'],
                [executable, 'postgres_store::session_subagents::tests'],
                [executable, 'postgres_store::integration_tests::cleanup_migration_tests'],
                [executable, 'postgres_store::integration_tests::maintenance_completion_schema_tests'],
                [executable, 'postgres_store::integration_tests::maintenance_authority_tests'],
                [executable, 'postgres_store::integration_tests::environment_owner_schema_tests'],
                [executable, 'postgres_store::integration_tests::provision_authority_tests']]
    exact_tests = [
        'wait_handoff_tests::postgres_input_usage_anchor_upgrade_preserves_sealed_receipts_and_all_snapshot_carriers',
        'wait_handoff_tests::postgres_input_usage_anchor_upgrade_rolls_back_on_damaged_anchor_or_receipt',
        'model_input_image_tests::postgres_image_history_upgrades_preserves_sessions_and_is_immutable_and_purgeable',
        'question_response_tests::postgres_question_response_receipt_replays_after_consumption_and_preserves_yield_wake',
        'question_wait_notifications::postgres_question_wait_presentation_changes_are_atomic_and_idempotent',
        'wait_handoff_tests::postgres_question_wait_handoff_preserves_bound_snapshot_and_rejects_schema_relabeling',
        'checkpoint_requests::postgres_direct_store_validates_checkpoint_requests_before_transactions',
        'snapshot_cas_tests::postgres_snapshot_cas_rejects_stale_writers_and_preserves_concurrent_results',
        'snapshot_cas_tests::postgres_hosted_persistence_fences_late_execution_and_deleted_session_projection',
        'session_deletion_tests::postgres_session_purge_erases_descendants_atomically_and_preserves_receipts',
        'postgres_transcript_purge_rejects_projection_from_previously_read_content',
        'postgres_transcript_concurrent_duplicate_commit_is_idempotent',
        'postgres_transcript_producer_serves_versioned_page_patch_and_deletes_derived_state',
        'postgres_runtime_store_persists_core_state_and_claims_jobs_once',
        'postgres_expired_lease_budget_persists_backoff_fencing_and_isolation',
        'postgres_lease_budget_forward_migration_preserves_published_job_facts',
        'postgres_same_worker_reclaim_fences_old_writes_and_result_transaction',
        'postgres_worker_cancel_checks_claim_but_user_cancel_targets_job',
        'postgres_subagent_cancellation_obeys_authoritative_completion_order',
        'hosted_dispatch_tests::postgres_subagent_ready_selection_applies_authority_and_due_before_limit',
        'postgres_hosted_worker_reclaim_changes_claim_identity',
        'postgres_runtime_job_yield_requeues_same_job_without_queued_outbox_and_fences_old_owner',
        'postgres_subagent_projection_uses_core_durable_job_binding',
        'postgres_runtime_store_validates_waiter_owner_index_on_reopen',
        'postgres_runtime_store_clones_reuse_one_short_lived_connection',
        'postgres_runtime_store_pool_can_drop_inside_tokio_runtime',
        'postgres_runtime_store_pool_checkout_is_bounded',
        'postgres_runtime_store_recovery_pages_preserve_bytes_and_fixed_watermark',
        'postgres_model_request_cold_recovery_preserves_snapshot',
        'cold_append_tests::postgres_cold_append_bounds_overlapping_model_observations',
        'cold_append_lease_tests::postgres_cold_append_history_barrier_does_not_block_lease_renewal',
        'cold_append_fence_tests::postgres_cold_append_rechecks_owner_and_expiry_after_history_before_commit',
        'cold_append_fence_tests::postgres_append_waiting_for_job_lock_rechecks_database_time_after_lock',
        'lease_renewal_tests::postgres_worker_renewal_cannot_revive_expired_lease_with_old_client_clock',
        'lease_renewal_tests::postgres_worker_renewal_uses_database_time_despite_future_client_clock',
        'lease_renewal_tests::postgres_worker_renewal_rechecks_expiry_after_waiting_for_job_lock',
        'lease_renewal_tests::postgres_worker_renewal_lock_timeout_is_unavailable_without_altering_authority',
        'cold_append_fault_tests::postgres_fresh_logger_failure_and_cancel_handlers_rebuild_bounded_history',
        'cold_append_fault_tests::postgres_cold_append_rejects_corrupt_middle_observation_and_retries_without_partial_cache',
        'cold_append_fault_tests::postgres_cold_append_transaction_failure_discards_rebuilt_cache_before_retry',
        'cold_append_fault_tests::postgres_cold_append_validates_middle_page_ownership_sequences_and_observation_binding',
        'cold_append_fault_tests::postgres_subagent_replays_completed_parent_only_for_pending_children',
        'postgres_runtime_store_discards_failed_and_panicked_leases_without_replay',
        'postgres_runtime_store_replaces_closed_idle_connection_before_operation',
        'postgres_control_and_listener_connections_do_not_consume_the_ordinary_pool',
        'postgres_runtime_job_wait_is_notified_and_closes_lost_wakeups',
        'postgres_session_terminal_append_fences_reclaimed_lease_owner',
        'postgres_peer_observation_reuses_one_observer_and_detects_live_clients',
        'postgres_fenced_rewrite_tombstones_completed_tool_request',
        'postgres_pre_admission_cancellation_is_durable_fenced_and_history_free',
        'recovery_orchestration_releases_capacity_before_followup_store_work',
        'postgres_new_user_turn_after_unpaired_tool_call_fails_admission',
        'postgres_new_user_turn_admission_commits_closure_and_run_atomically',
        'postgres_transcript_generation_rotation_switches_pointer_without_deleting_old_rows',
        'postgres_transcript_old_block_encoding_generation_is_invalidated_and_reinitialized',
    ]
    exact_tests.extend(
        name.removeprefix('postgres_store::integration_tests::')
        for name in required_tests()
        if name.startswith('postgres_store::integration_tests::resource_lifecycle_tests::')
    )
    commands.extend([
        [executable, f'postgres_store::integration_tests::{name}', '--exact']
        for name in exact_tests
    ])
    commands.append([executable, 'postgres_store::integration_tests::environment_observation_tests'])
    commands.extend([
        [executable, 'postgres_store::integration_tests::' + group]
        for group in ('runsc_rotation_tests', 'shared_admission_tests')
    ])
    if args.test_filter is not None:
        commands = [[executable, args.test_filter]]
    names = []
    for command in commands:
        discovered = subprocess.run([*command, '--ignored', '--list'], cwd=root,
                                    env=env,
                                    capture_output=True, text=True, check=True)
        try:
            names.extend(discovered_tests(discovered.stdout))
        except RuntimeError as error:
            raise RuntimeError(f'Runtime PostgreSQL discovery failed for {command!r}: {error}') from error
    if len(names) != len(set(names)):
        raise RuntimeError('Runtime PostgreSQL test discovery contains duplicates')
    validate_required_tests(names, args.test_filter)
    with psycopg.connect(**settings, autocommit=True) as admin:
        admin.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(database)))
        try:
            admin.execute(sql.SQL('COMMENT ON DATABASE {} IS {}').format(
                sql.Identifier(database), sql.Literal('centaeris-test-owner:' + ownership_token)))
            for name in names:
                print('Runtime PostgreSQL selected: ' + name, flush=True)
            for command in commands:
                subprocess.run([*command, '--ignored', '--test-threads=1'], cwd=root,
                               env=env, check=True)
            print(f'Runtime PostgreSQL gate: {len(names)} discovered tests passed')
        finally:
            drop_owned_database(admin, database, ownership_token, sql)


if __name__ == '__main__':
    main(sys.argv[1:])
