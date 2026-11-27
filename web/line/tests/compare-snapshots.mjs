// Wire-level assertion driven by TestClient, used against local and mock servers.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { LineStore } from '../data/store.js';
import { overviewValues, personSections, personStatus } from '../panels.js';

function compareSnapshots({ before, batches, after, portrait, card }) {
  const store = new LineStore();
  store.loadSnapshot(before);
  const points = ['point_629', 'point_630', 'point_638', 'point_643', 'point_646', 'point_716'];
  for (const batch of batches) assert.equal(store.applyBatch(batch), true);
  const { state } = store;
  assert.equal(state.seq, after.seq);
  assert.equal(state.rate, after.rate);
  assert.deepEqual(state.counts, portrait.counts);
  assert.deepEqual(state.fieldCounts, portrait.field_counts);
  assert.deepEqual(state.current, portrait.current);
  assert.deepEqual(state.portrait.distributions, portrait.distributions);
  assert.deepEqual(state.levels, Array.from({ length: 6 }, (_, i) => after.levels[i] ?? 0));
  assert.deepEqual(state.totals, after.totals);
  const panel = overviewValues(state);
  for (const [key, value] of Object.entries(after.totals)) assert.equal(panel.totals[key], value);
  assert.equal(panel.totals.portrait_total, portrait.distributions.flatMap((field) => field.items)
    .reduce((total, item) => total + item.count, 0));
  for (let i = 0; i < 6; i += 1) {
    const count = after.levels[i] ?? 0;
    assert.deepEqual(panel.levels[i], { count, percent: count * 100 / after.totals.patients });
  }
  for (const point of points) assert.deepEqual(panel.current[point], portrait.current[point]);
  const status = personStatus(card);
  assert.equal(status.weeks, card.forecast_metrics?.weeks ?? '未记录');
  if (card.forecast_metrics?.outcome != null) {
    assert.equal(status.outcome, [card.forecast_metrics.outcome, card.disease.outcome.unit].join(' '));
  }
  assert.equal(Array.isArray(personSections(card).trials), true);
  console.log('Wire aggregates, panels and person card match server responses');
}

// The Python wire test supplies the snapshots over stdin.
if (!process.env.NODE_TEST_CONTEXT) compareSnapshots(JSON.parse(readFileSync(0, 'utf8')));
