import { strict as assert } from 'node:assert';
import { readFileSync } from 'node:fs';
import { setTimeout as delay } from 'node:timers/promises';

export const capacity = { jobs: 4, intervalMs: 10, holdMs: 500, idleMs: 250 };

// Use the same guest Linux host for both arms. Do not sum differently scoped cgroups.
function available() {
  const match = /^MemAvailable:\s+(\d+) kB$/m.exec(readFileSync('/proc/meminfo', 'utf8'));
  assert.ok(match, 'Missing MemAvailable');
  return Number(match[1]) * 1024;
}

const median = values => values.sort((a, b) => a - b)[Math.floor(values.length / 2)];
async function idle() {
  const values = [];
  do {
    values.push(available());
    await delay(capacity.intervalMs);
  } while (values.length * capacity.intervalMs < capacity.idleMs);
  return values;
}

export async function measureCapacity(run, close) {
  const before = await idle();
  const baseline = median(before);
  const samples = [];
  let previous = performance.now();
  let maxGapMs = 0;
  function sample() {
    const now = performance.now();
    maxGapMs = Math.max(maxGapMs, now - previous);
    previous = now;
    samples.push(baseline - available());
  }
  const start = performance.now();
  const timer = setInterval(sample, capacity.intervalMs);
  let deliveredMs, heldBytes;
  try {
    try {
      await run();
      deliveredMs = performance.now() - start;
      const held = samples.length;
      sample();
      await delay(capacity.holdMs);
      sample();
      heldBytes = median(samples.slice(held));
    } finally {
      await close();
    }
    sample();
  } finally {
    clearInterval(timer);
  }
  return {
    deliveredMs, baseline, idleRangeBytes: Math.max(...before) - Math.min(...before),
    sampleCount: samples.length, maxGapMs, peakDeltaBytes: Math.max(...samples),
    heldBytes, postDeltaBytes: baseline - median(await idle()),
  };
}
