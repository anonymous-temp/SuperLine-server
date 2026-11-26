import assert from 'node:assert/strict';
import test from 'node:test';
import { RING, angularDistance, layoutRing, linkPath, placeLabels, polar, replayClock, ringHit, sparkPath } from '../memory/ring-model.js';
import { asHistory, freshSignals, latestReport, merge, reportGroup, ringFigures, ringLog, ringSpec, without } from '../memory/memory-ring.js';

const NOW = Date.parse('2026-05-10T12:00:00+08:00');
const at = (day) => `2026-05-${String(day).padStart(2, '0')}T09:00:00+08:00`;
const node = (id, group, day, extra = {}) => ({ id, type: 'reference', group, label: id, at: at(day), weight: 0.8, state: 'current', freshness: 0.5, ...extra });
const doc = () => ({
  you: '你', now: at(10), missing: [],
  segments: [{ id: 'about', label: '关于你', code: 'ABOUT', tone: 'about' }, { id: 'labs', label: '化验指标', code: 'LABS', tone: 'fact' },
    { id: 'reports', label: '报告来源', code: 'REPORTS', tone: 'document' }, { id: 'care', label: '医生医院', code: 'CARE', tone: 'entity' }],
  verbs: { created: '记下', recorded: '记入', imported: '读到' },
  nodes: [
    node('mem:1', 'about', 2, { type: 'memory', recalledAt: at(9) }),
    node('fact:1', 'labs', 3), node('fact:2', 'labs', 4), node('fact:0', 'labs', 1, { state: 'replaced' }),
    node('report:a', 'reports', 3, { type: 'document', subtype: 'report', recordedAt: at(5) }),
    node('hospital:h', 'care', 3, { type: 'entity' }),
  ],
  edges: [
    { id: 'e1', from: 'fact:1', to: 'report:a', type: 'rests-on' }, { id: 'e2', from: 'fact:2', to: 'report:a', type: 'rests-on' },
    { id: 'e3', from: 'report:a', to: 'hospital:h', type: 'rests-on' }, { id: 'e4', from: 'fact:2', to: 'fact:0', type: 'replaces' },
  ],
  events: [{ id: 'recorded:fact:1', at: at(10), change: 'recorded', ref: 'fact:1', text: '值' },
    { id: 'recall:1', at: at(9), change: 'unknown', ref: '', text: 'x' }],
});

test('the same document is the same ring, each cell in its segment in the order of its history', () => {
  const spec = ringSpec(doc(), { now: NOW });
  assert.deepEqual(spec.segments.map((segment) => segment.id), ['about', 'labs', 'reports', 'care']);
  const layout = layoutRing(spec);
  assert.deepEqual(layout.segments[1].cells, ['fact:0', 'fact:1', 'fact:2']);
  assert.deepEqual(layoutRing(ringSpec(doc(), { now: NOW })).angles, layout.angles);
  assert.equal(spec.cells.find((cell) => cell.id === 'fact:0').state, 'replaced');
  assert.equal(spec.cells.find((cell) => cell.id === 'mem:1').spark, true);
  assert.equal(spec.links.length, 4);
});

test('links bend inside the ring and sparks fly from the centre to the cell', () => {
  const layout = layoutRing(ringSpec(doc(), { now: NOW }));
  const link = linkPath(layout, 'fact:1', 'report:a');
  assert.ok(link.every(([x, y]) => Math.hypot(x, y) <= RING.cell + 1e-9));
  assert.deepEqual(sparkPath(layout, 'mem:1')[0], [0, 0]);
  assert.equal(linkPath(layout, 'fact:1', 'gone'), null);
  const angle = layout.angles.get('mem:1');
  assert.deepEqual(ringHit(layout, ...polar(angle, 1.05), 0.03), { kind: 'cell', id: 'mem:1' });
  assert.equal(ringHit(layout, 3, 3, 0.03), null);
  assert.ok(angularDistance(0.1, Math.PI * 2 - 0.1) < 0.21);
});

test('labels that would overlap are moved out, shortened or left out', () => {
  const placed = placeLabels(Array.from({ length: 12 }, (_, i) => ({ id: `s${i}`, mid: 0.02 * i, width: 0.5, short: 0.3, height: 0.12 })));
  assert.ok(placed.some((label) => !label.shown));
  assert.equal(placed[0].shown, true);
});

test('the replay clock runs forward from the first moment to now, giving a busy day room', () => {
  const day = 86_400_000;
  const clock = replayClock([0, 0, 100 * day, 101 * day, 101 * day], 102 * day);
  const samples = Array.from({ length: 51 }, (_, i) => clock(i / 50));
  assert.equal(samples[0], 0);
  assert.equal(samples.at(-1), 102 * day);
  assert.ok(samples.every((value, i) => i === 0 || value >= samples[i - 1]));
  // Half the pace is shared by the moments, so the last two days take far more than 2/102 of the replay.
  assert.ok(samples.filter((value) => value >= 100 * day).length > 12);
});

test('a new reading tells which cells are born, what others rest on first, and which were recalled', () => {
  const before = without(doc(), ['fact:1', 'fact:2', 'report:a', 'hospital:h']);
  const next = doc();
  next.nodes[0].recalledAt = at(10);
  const signals = freshSignals(before, next);
  assert.deepEqual(signals.born.slice(0, 2), ['hospital:h', 'report:a']);
  assert.deepEqual(signals.born.slice(2).sort(), ['fact:1', 'fact:2']);
  assert.deepEqual(signals.recalled, ['mem:1']);
  assert.deepEqual(freshSignals(null, next), { born: [], recalled: [] });
});

test('a report arrives with what rests on it; held and added things leave and join the document', () => {
  const full = doc();
  assert.equal(latestReport(full), 'report:a');
  assert.deepEqual(reportGroup(full, 'report:a').sort(), ['fact:1', 'fact:2', 'hospital:h', 'report:a']);
  const held = without(full, ['report:a']);
  assert.equal(held.edges.length, 1);
  const added = merge(held, { nodes: [node('mem:2', 'about', 10)], edges: [{ from: 'mem:2', to: 'mem:1', type: 'replaces' }] });
  assert.ok(added.edges.some((edge) => edge.id === 'replaces:mem:2>mem:1'));
  assert.equal(added.nodes.length, held.nodes.length + 1);
});

test('the log speaks the document verbs and a figure from a silent source is unknown, not zero', () => {
  const full = doc();
  assert.deepEqual(ringLog(full, NOW).map((entry) => [entry.verb, entry.word]), [['记入', '化验指标']]);
  const figures = Object.fromEntries(ringFigures(full, NOW).map((figure) => [figure.label, figure.value]));
  assert.equal(figures['化验指标'], 2);
  assert.equal(figures['记得的事'], 1);
  assert.equal(figures['医院报告'], 1);
  const unread = Object.fromEntries(ringFigures({ ...full, missing: ['memory'] }, NOW).map((figure) => [figure.label, figure.value]));
  assert.equal(unread['记得的事'], null);
  assert.equal(unread['关联'], null);
  assert.equal(unread['化验指标'], 2);
});

test('a replay reads the document as history: each event at the day its cell stands for', () => {
  const history = asHistory(doc());
  assert.deepEqual(history.events.map((event) => [event.ref, event.at]), [['fact:1', at(3)]]);
});
