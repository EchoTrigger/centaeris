import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { toolSchemas } from '../dist/protocol.js';

test('built-in tool arguments match the dispatch contract', () => {
  const schemas = toolSchemas({ tools: true, workspaceTools: [] });
  const cases = JSON.parse(readFileSync(new URL('./tool-contracts.json', import.meta.url), 'utf8'));
  cases.push(['search_materials', { query: '文'.repeat(683) }, false]);
  assert.deepEqual(new Set(cases.map(([name]) => name)), new Set(schemas.keys()));
  for (const [name, args, accepted] of cases) {
    assert.equal(schemas.get(name).safeParse(args).success, accepted, name);
  }
});
