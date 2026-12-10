import assert from "node:assert/strict";

export function validateCachePrefixMeasurement(cachePrefix) {
  assert.deepEqual(Object.keys(cachePrefix).sort(), ["legacy80Cap", "measurementKind", "messageCountBoundaries", "providerCacheHitRateMeasured", "tokenBudgetOnly"]);
  assert.equal(cachePrefix.measurementKind, "syntheticPreparedPromptPrefixes");
  assert.equal(cachePrefix.providerCacheHitRateMeasured, false);
  assert.deepEqual(cachePrefix.legacy80Cap, {
    commonPrefixMessages: 0, commonPrefixBytes: 0, commonPrefixTokens: 0,
    retainedMessagesAt80: 80, retainedMessagesAt81: 80, compactionCount: 0,
  });
  assert(Array.isArray(cachePrefix.messageCountBoundaries), "current Core cache gate must emit boundary measurements");
  assert.deepEqual(cachePrefix.messageCountBoundaries.map((point) => point.messageCountBefore), [80, 4096, 10000]);
  for (const point of cachePrefix.messageCountBoundaries) {
    assert.deepEqual(Object.keys(point).sort(), ["commonPrefixBytes", "commonPrefixMessages", "commonPrefixTokens", "compactionCount", "messageCountAfter", "messageCountBefore", "requestBuildElapsedMs", "retainedMessagesAfter", "retainedMessagesBefore"]);
    assert.equal(point.messageCountAfter, point.messageCountBefore + 1);
    assert.equal(point.retainedMessagesBefore, point.messageCountBefore);
    assert.equal(point.retainedMessagesAfter, point.messageCountAfter);
    assert.equal(point.commonPrefixMessages, point.messageCountBefore);
    assert.equal(point.compactionCount, 0);
    for (const name of ["commonPrefixBytes", "commonPrefixTokens"]) {
      assert(Number.isSafeInteger(point[name]) && point[name] > 0, `${name} must be a positive safe integer`);
    }
    assert(Number.isFinite(point.requestBuildElapsedMs) && point.requestBuildElapsedMs >= 0,
      "request-build timing must be finite and nonnegative; it is diagnostic, not a latency SLO");
  }
  const firstBoundary = cachePrefix.messageCountBoundaries[0];
  assert.deepEqual(cachePrefix.tokenBudgetOnly, {
    commonPrefixMessages: firstBoundary.commonPrefixMessages,
    commonPrefixBytes: firstBoundary.commonPrefixBytes,
    commonPrefixTokens: firstBoundary.commonPrefixTokens,
    retainedMessagesAt80: firstBoundary.retainedMessagesBefore,
    retainedMessagesAt81: firstBoundary.retainedMessagesAfter,
    compactionCount: firstBoundary.compactionCount,
  });
  return cachePrefix;
}

export const postgresSources = [
  "Cargo.lock",
  "Cargo.toml",
  "packages/core/Cargo.toml",
  "packages/core/src/extension/composition.rs",
  "packages/core/src/runtime/canonical_json.rs",
  "packages/core/src/runtime/driver.rs",
  "packages/core/src/session.rs",
  "packages/core/src/session/model_observation_history.rs",
  "packages/core/src/session/wire.rs",
  "packages/session-persistence/Cargo.toml",
  "packages/session-persistence/src/lib.rs",
  "packages/session-persistence/src/observation_log.rs",
  "packages/workspace/runtime/Cargo.toml",
  "packages/workspace/runtime/src/main.rs",
  "packages/workspace/runtime/src/postgres_store.rs",
  "packages/workspace/runtime/src/postgres_store/external_context.rs",
  "packages/workspace/runtime/src/postgres_store/integration_tests.rs",
  "packages/workspace/runtime/src/postgres_store/reliability.rs",
  "packages/workspace/runtime/src/postgres_store/runtime.rs",
  "packages/workspace/runtime/src/postgres_store/runtime/model_observation_upgrade.rs",
  "packages/workspace/runtime/src/postgres_store/runtime/observation_records.rs",
  "packages/workspace/runtime/src/postgres_store/runtime/session_source.rs",
  "packages/workspace/runtime/src/postgres_store/schema.rs",
  "packages/workspace/runtime/src/postgres_store/transactions.rs",
  "packages/workspace/runtime/src/postgres_store/turn_supplement.rs",
  "packages/workspace/runtime/src/recovery_read.rs",
];

export function validateOrderedObservationGrowth(curve) {
  assert(Array.isArray(curve), "ordered observation growth must be an array");
  assert.deepEqual(curve.map((point) => point.rounds), [20, 81, 512, 2046]);
  for (const point of curve) {
    assert.deepEqual(Object.keys(point).sort(), ["commitPayloadBytes", "commitRows", "eventPayloadBytes", "eventRows", "observationChanges", "observationCount", "physicalPayloadBytes", "physicalRows", "rounds"]);
    for (const [name, value] of Object.entries(point)) {
      assert(Number.isSafeInteger(value) && value > 0, `ordered observation ${name} must be a positive safe integer`);
    }
    assert.equal(point.observationCount, point.rounds * 2 + 3);
    assert.equal(point.observationChanges, point.rounds * 3 + 2);
    assert.equal(point.eventRows, point.rounds);
    assert.equal(point.commitRows, point.rounds);
    assert.equal(point.physicalRows, point.eventRows + point.commitRows);
    assert.equal(point.physicalPayloadBytes, point.eventPayloadBytes + point.commitPayloadBytes);
  }
  const small = curve[1];
  const large = curve.at(-1);
  assert(large.physicalPayloadBytes / large.rounds < small.physicalPayloadBytes / small.rounds * 1.15,
    "ordered observation payload bytes per round must remain within the 15% growth gate");
}

export function validatePostgresMeasurement(measurement) {
  assert.deepEqual(Object.keys(measurement).sort(), ["curve", "gate", "measurement", "workload"]);
  assert.equal(measurement.gate, "postgres_ordered_observation_database_growth");
  assert.equal(measurement.measurement, "actual_postgres_rows_and_payload_bytes_excludes_indexes_mvcc_relation_overhead");
  assert.equal(measurement.workload, "early_runtime_context_replaced_and_two_tail_observations_appended_per_round");
  validateOrderedObservationGrowth(measurement.curve);
  return measurement;
}

export function validateCapturedPostgres(captured, currentHashes) {
  assert.deepEqual(Object.keys(captured).sort(), ["completedAt", "exitCode", "failedTests", "measurement", "passedTests", "schema", "sourceHashes", "status", "suite"]);
  assert.equal(captured.schema, "centaeris.performance_repair_pg_gate.v2");
  assert.equal(captured.status, "passed");
  assert.equal(captured.suite, "postgres_store::integration_tests");
  assert.equal(captured.exitCode, 0);
  assert.equal(captured.failedTests, 0);
  assert.equal(captured.passedTests, 7, "captured PostgreSQL suite must have passed all integration gates");
  assert.equal(typeof captured.completedAt, "string", "captured PostgreSQL completion time must be an ISO string");
  assert(Number.isFinite(Date.parse(captured.completedAt)), "captured PostgreSQL completion time is required");
  assert.equal(new Date(captured.completedAt).toISOString(), captured.completedAt, "completion time must use canonical UTC ISO format");
  assert.deepEqual(Object.keys(captured.sourceHashes).sort(), postgresSources);
  assert.deepEqual(Object.keys(currentHashes).sort(), postgresSources);
  for (const source of postgresSources) {
    assert.match(captured.sourceHashes[source], /^[0-9a-f]{64}$/);
    assert.equal(captured.sourceHashes[source], currentHashes[source], `captured PostgreSQL artifact does not match current source: ${source}`);
  }
  validatePostgresMeasurement(captured.measurement);
  return captured;
}
