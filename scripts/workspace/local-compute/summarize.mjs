import { readFileSync } from 'node:fs';
import assert from 'node:assert/strict';

const [setup, ...rows] = readFileSync(process.argv[2], 'utf8').trim().split(/\r?\n/).map(line => JSON.parse(line));
assert.deepEqual(setup.names, ['runsc', 'srt']);
assert.equal(setup.count, 30);
assert.equal(rows.length, 4 * setup.count);
const quantile = (values, p) => values.sort((a, b) => a - b)[Math.ceil(p * values.length) - 1];
const gates = ['firstCommand', 'firstDownload', 'peakBytes', 'release'];
const failures = [];
for (const temperature of ['cold', 'warm']) {
  const fields = ['firstByte', 'command', 'delivery', 'firstCommand', 'firstDownload', 'peakBytes', 'endToEnd',
    ...temperature === 'cold' ? ['session', 'allocation', 'inputs'] : ['release']];
  for (const field of fields) {
    const data = {};
    for (const name of setup.names) {
      const samples = rows.filter(r => r.name === name && r.temperature === temperature);
      assert.deepEqual(samples.map(row => row.pair), Array.from({ length: setup.count }, (_, i) => i));
      const values = samples.map(row => row.timings[field] ?? row[field]);
      assert.ok(values.every(x => Number.isFinite(x) && x > 0));
      data[name] = { p50: quantile(values, 0.5), p95: quantile(values, 0.95) };
    }
    const ratio = data.srt.p95 / data.runsc.p95;
    if (gates.includes(field) && ratio > 1.10) failures.push({ temperature, field });
    console.log(JSON.stringify({ temperature, field, ...data, ratio }));
  }
}
console.log(JSON.stringify({ failures }));
