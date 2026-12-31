import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';
import { capacity } from './capacity.mjs';

const [setup, ...rows] = readFileSync(process.argv[2] ?? 0, 'utf8').trim().split(/\r?\n/).map(line => JSON.parse(line));
assert.deepEqual(setup.names, ['runsc', 'srt']);
assert.equal(setup.count, 30);
assert.equal(setup.capacityPairs, 30);
assert.deepEqual(setup.capacity, capacity);
assert.ok(rows.every(row => !row.error));
assert.equal(rows.length, 4 * setup.count + 2 * setup.capacityPairs);

function distribution(samples) {
  const values = [...samples].sort((a, b) => a - b);
  const percentile = p => values[Math.ceil(p * values.length) - 1];
  return { min: values[0], p50: percentile(0.5), p95: percentile(0.95), max: values.at(-1) };
}

const failures = [];
function summarize(samples, count, fields, temperature) {
  for (const field of fields) {
    const values = {};
    for (const name of setup.names) {
      const arm = samples.filter(row => row.name === name);
      assert.deepEqual(arm.map(row => row.pair), Array.from({ length: count }, (_, i) => i));
      values[name] = arm.map(row => row.timings?.[field] ?? row[field]);
      assert.ok(values[name].every(Number.isFinite), field);
      if (temperature) assert.ok(values[name].every(value => value > 0), field);
    }
    const runsc = distribution(values.runsc);
    const srt = distribution(values.srt);
    const pairedDelta = distribution(values.srt.map((value, index) => value - values.runsc[index]));
    if (temperature) {
      // The guest cgroups cover different helpers. Warm readings also include the cold peak.
      const ratio = field === 'cgroupPeakBytes' ? undefined : srt.p95 / runsc.p95;
      if (['firstCommand', 'firstDownload', 'release'].includes(field) && ratio > 1.10) failures.push({ temperature, field });
      console.log(JSON.stringify({ temperature, field, runsc, srt, ratio, pairedDelta }));
    } else {
      console.log(JSON.stringify({ kind: 'capacity', field, runsc, srt, pairedDelta }));
    }
  }
}

for (const temperature of ['cold', 'warm']) {
  const fields = ['firstByte', 'command', 'delivery', 'firstCommand', 'firstDownload', 'cgroupPeakBytes', 'endToEnd',
    ...temperature === 'cold' ? ['session', 'allocation', 'inputs'] : ['release']];
  summarize(rows.filter(row => row.kind === 'latency' && row.temperature === temperature), setup.count, fields, temperature);
}

const batches = rows.filter(row => row.kind === 'capacity');
assert.ok(batches.every(row => row.baseline > 0 && row.sampleCount > 2 && row.deliveredMs > 0));
summarize(batches, setup.capacityPairs,
  ['deliveredMs', 'peakDeltaBytes', 'heldBytes', 'postDeltaBytes', 'idleRangeBytes', 'sampleCount', 'maxGapMs']);
console.log(JSON.stringify({ failures }));
if (failures.length) process.exitCode = 1;
