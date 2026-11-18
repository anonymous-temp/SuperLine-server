import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';

import { LineStore } from '../data/store.js';

const batch = JSON.parse(await readFile(new URL('../../../contracts/fixtures/batch.json', import.meta.url), 'utf8'))[0];

function snapshot() {
  return {
    seq: batch.seq - 1,
    sim_time: '2026-11-20T09:14:05+08:00',
    rate: 1,
    levels: [41210, 88231, 120004, 90019, 40544, 20000],
    totals: { patients: 400000, doctors: 300000, events_today: 18000, memory_added_today: 2, memory_forgotten_today: 0 },
    portrait: {
      updatedAt: '2026-11-20 09:14:05', totalPatients: 400000,
      distributions: [{ field: 'point_629', name: '漏尿频率', fieldCount: 200000, multiple: false, items: [
        { value: '每天数次（4分）', count: 92000 }, { value: '约每天一次（3分）', count: 12000 },
      ] }],
      numericStats: [{ field: 'point_639', name: '尿垫数量', fieldCount: 100, unit: '', mean: 4, sd: 2, median: 4, sum: 400, sumsq: 2000, n: 100 }],
    },
    current: { point_629: { '每天数次（4分）': 50000, '约每天一次（3分）': 10000 } },
    beacons: [], recent_events: [],
  };
}

test('snapshot plus batch equals the next snapshot and duplicates are ignored', () => {
  const store = new LineStore();
  store.loadSnapshot(snapshot());
  assert.equal(store.applyBatch(batch), true);
  assert.equal(store.applyBatch(batch), false);
  assert.equal(store.state.seq, batch.seq);
  assert.deepEqual(store.state.levels, batch.levels);
  assert.deepEqual(store.state.totals, { ...snapshot().totals, ...batch.totals });
  assert.deepEqual(store.state.current.point_629, { '每天数次（4分）': 49999, '约每天一次（3分）': 10001 });
  const options = store.state.portrait.distributions[0].items;
  assert.deepEqual(options, [{ value: '每天数次（4分）', count: 92000 }, { value: '约每天一次（3分）', count: 12001 }]);
  const numeric = store.state.portrait.numericStats[0];
  assert.equal(numeric.sum, 396);
  assert.equal(numeric.sumsq, 1980);
  assert.equal(numeric.n, 100);
  assert.ok(Math.abs(numeric.mean - 3.96) < 1e-12);
  assert.equal(store.state.recentEvents.length, 2);
  assert.equal(store.state.recentEvents[0].id, batch.events[1].id);
});

test('panel totals, level percentages, current bars, and beacons stay exact', () => {
  const store = new LineStore();
  store.loadSnapshot(snapshot());
  store.applyBatch(batch);
  assert.equal(store.levelTotal(), batch.levels.reduce((sum, value) => sum + value, 0));
  assert.deepEqual(store.levelPercentages().map((value) => Number(value.toFixed(2))), [10.3, 22.06, 30, 22.5, 10.14, 5]);
  const beaconEvent = { id: 999999, kind: 'patient.lab', sim_time: batch.sim_time, text: '血糖升高', actor: { type: 'patient', id: 'P000043' }, data: {}, beacon: { kind: 'glucose_high', on: true } };
  store.applyBatch({ ...batch, seq: batch.seq + 1, events: [beaconEvent], counts: {}, current: {}, flows: [] });
  assert.deepEqual(store.state.beacons, [{ patient: 'P000043', kind: 'glucose_high', since: batch.sim_time }]);
  store.applyBatch({ ...batch, seq: batch.seq + 2, events: [{ ...beaconEvent, id: 1000000, beacon: { kind: 'glucose_high', on: false } }], counts: {}, current: {}, flows: [] });
  assert.deepEqual(store.state.beacons, []);
});

test('S2 wire counters and field coverage survive a batch without reading sampled events', () => {
  const initial = snapshot();
  initial.counts = { point_639: { n: 2, sum: 4, sumsq: 10 }, point_629: { 示例值: 2 } };
  initial.field_counts = { point_629: 2 };
  const store = new LineStore();
  store.loadSnapshot(initial);
  store.applyBatch({ ...batch, events: [], counts: { point_639: { n: 1, sum: 5, sumsq: 25 }, point_629: { 示例值: 1 } },
    field_counts: { point_629: 1 } });
  assert.deepEqual(store.state.counts, { point_639: { n: 3, sum: 9, sumsq: 35 }, point_629: { 示例值: 3 } });
  assert.deepEqual(store.state.fieldCounts, { point_629: 3 });
  assert.equal(store.state.portrait.distributions[0].fieldCount, 3);
  assert.equal(store.state.portrait.numericStats[0].fieldCount, 3);
  assert.equal(store.state.portrait.numericStats[0].sd, 2);
});

test('daily frontier and trials survive the sampled recent history rolling over', () => {
  const store = new LineStore();
  store.loadSnapshot(snapshot());
  const [frontier, trial] = ['frontier.publish', 'trial.prescreen'].map((kind, i) =>
    ({ id: i + 1, kind, sim_time: batch.sim_time, data: {}, text: '项目进展' }));
  const other = Array.from({ length: 200 }, (_, i) => ({ id: i + 3, kind: 'patient.checkin' }));
  store.applyBatch({ ...batch, events: [frontier, trial, ...other] });
  assert.deepEqual(store.state.dailyNews, [trial, frontier]);
  assert.equal(store.state.recentEvents.length, 100);
  store.applyBatch({ ...batch, seq: batch.seq + 1, sim_time: '2026-11-21T00:00:00+08:00', events: [] });
  assert.deepEqual(store.state.dailyNews, []);
});
