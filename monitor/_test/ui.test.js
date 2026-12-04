// node _test/ui.test.js : pure logic of site/app.js
const assert = require('assert');
const a = require('../site/app.js');
const now = Date.parse('2026-12-04T20:00:00Z');
const ago = (s) => new Date(now - s * 1000).toISOString();

assert.equal(a.classify(null, now).label, 'no heartbeat yet');
assert.equal(a.classify({ at: ago(30) }, now).status, 'beating');
assert.equal(a.classify({ at: ago(700) }, now).status, 'asleep');
assert.equal(a.classify({ at: ago(22000) }, now).status, 'down');
assert.equal(a.classify({ at: ago(5), error: 'boom' }, now).status, 'down');
assert.equal(a.classify({ at: ago(5), ended: ago(1) }, now).status, 'ended');
assert.equal(a.classify({ at: 'garbage' }, now).status, 'none');
for (const s of ['beating', 'asleep', 'down', 'none', 'ended']) for (const w of ['GREEN', 'LIVE']) assert.ok(!new RegExp('\\b' + w + '\\b').test(a.classify({ at: ago(1) }, now).label.toUpperCase()));

assert.deepEqual(a.parseSubSlug('gbotr1--mini--3'), { agent: 'gbotr1', host: 'mini', n: 3 });
assert.equal(a.parseSubSlug('gbotr1'), null);

const beats = a.indexBeats({ beats: [
  { slug: 'gbotr1--mini--1', kind: 'subagent', at: ago(10), task: 'one' },
  { slug: 'gbotr1--mini--5', kind: 'subagent', at: ago(10), task: 'five', overLimit: true },
  { slug: 'gbotr1', kind: 'agent', at: ago(10) },
  { slug: 'gbotr1--mini--1', kind: 'subagent', at: ago(2), task: 'newer' }] });
assert.equal(beats['gbotr1--mini--1'].task, 'newer');
assert.ok(beats['agent:gbotr1']);
const cells = a.slotCells('gbotr1', 'mini', beats, [], 4, 4);
assert.equal(cells.length, 5);               // 4 planned + the over-limit 5th
assert.equal(cells[4].over, true);
assert.equal(cells[0].beat.task, 'newer');
assert.equal(cells[1].beat, null);           // empty slot: no beat is never invented
assert.equal(a.slotCells('gbotr1', 'air', beats, [], 0, 4).length, 0);

const g = a.computeGates([{ id: 'A' }, { id: 'B', depends_on: ['A'] }, { id: 'C', depends_on: ['B', 'A'] }, { id: 'X', depends_on: ['Y'] }, { id: 'Y', depends_on: ['X'] }, { id: 'Z', depends_on: ['nope'] }]);
assert.deepEqual([g.A, g.B, g.C, g.X, g.Z], [0, 1, 2, null, null]);
console.log('ui logic tests passed');
