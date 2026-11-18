import { test } from 'node:test';
import assert from 'node:assert/strict';
import { SpaceMotion, levelTrail } from '../motion.js';
import { TOUR_STOPS, runTour } from '../tour.js';
import { firstGoalWeek, ForecastMotion } from '../forecast.js';

const zhou = { type: 'patient', id: 'P000043' };
const trial = { type: 'trial', id: 'SLT-0007' };
const frontier = { type: 'frontier', id: 'fr:1' };
const memory = { line_id: 'mem:1', text_preview: '周四上午' };

test('population motion applies absolute levels, accumulates bursts and deduplicates flashes', () => {
  const state = new SpaceMotion();
  state.reset({ seq: 3, levels: [100, 20], beacons: [] });
  const event = { id: 10, kind: 'patient.checkin', actor: zhou,
    level: { from: 1, to: 0 }, beacon: { kind: 'overdue_visit', on: true } };
  state.batch({ seq: 4, levels: [103, 17], flows: [[1, 0, 3]], events: [event] }, 20);
  state.batch({ seq: 5, levels: [105, 15], flows: [[1, 0, 2]], events: [event] }, 40);
  assert.equal(state.effects.filter((item) => item.type === 'flash').length, 1);
  assert.deepEqual(state.levels, [105, 15]);
  assert.equal(state.flows.get('1:0').count, 5);
  assert.equal(state.beacon(zhou.id), true);
  assert.deepEqual(levelTrail([], state.history.get(zhou.id)), [1, 0]);
  state.batch({ seq: 6, events: [{ ...event, id: 11, level: undefined,
    beacon: { kind: 'overdue_visit', on: false } }] }, 100);
  assert.equal(state.beacon(zhou.id), false);
  state.expire(4000);
  assert.equal(state.flows.size, 0);
  assert.equal(state.effects.length, 0);
});

test('memory, targeted news, prescreen and result reach the renderer as distinct transitions', () => {
  const state = new SpaceMotion();
  state.batch({ seq: 1, events: [
    { id: 1, kind: 'xiaoyin.memory_add', target: zhou, data: memory },
    { id: 2, kind: 'xiaoyin.news_push', actor: frontier, target: zhou },
    { id: 3, kind: 'trial.prescreen', actor: trial, data: { eligible: 4 } },
    { id: 4, kind: 'trial.match_result', actor: trial, target: zhou, data: { verdict: 'eligible' } },
  ] }, 100);
  assert.deepEqual(state.memory(zhou.id, []).map((item) => item.text_preview), ['周四上午']);
  assert.deepEqual(state.effects.filter(({ type }) => type !== 'flash').map(({ type }) => type),
    ['memory:add', 'frontier', 'trial:scan', 'trial:result']);
  assert.equal(state.trials.get(zhou.id).get(trial.id).verdict, 'eligible');
  state.batch({ seq: 2, events: [
    { id: 5, kind: 'xiaoyin.memory_forget', target: zhou, data: memory },
    { id: 6, kind: 'system.forecast', target: zhou },
  ] }, 600);
  assert.deepEqual(state.memory(zhou.id, [{ id: 'mem:1' }]), []);
  assert.equal(state.effects.at(-1).type, 'forecast');
});

test('reset hydrates a snapshot without replaying flashes or resurrecting forgotten memory', () => {
  const state = new SpaceMotion();
  state.batch({ seq: 1, events: [
    { id: 5, kind: 'xiaoyin.memory_forget', target: zhou, data: memory },
  ] }, 20);
  state.reset({ seq: 12, levels: [100], recent_events: [
    { id: 4, kind: 'xiaoyin.memory_add', target: zhou, data: memory },
    { id: 5, kind: 'xiaoyin.memory_forget', target: zhou, data: memory },
    { id: 6, kind: 'xiaoyin.news_push', target: zhou, actor: frontier },
  ] });
  assert.deepEqual(state.memory(zhou.id, [{ line_id: 'mem:1' }]), []);
  assert.equal(state.effects.length, 0);
  assert.equal(state.spotlight('frontier', 100, zhou.id), true);
});

test('phone scenario survives an ordinary forecast update and a stream reset', () => {
  const state = new SpaceMotion();
  const phone = { id: 10, kind: 'system.forecast', source: 'app', target: zhou,
    data: { reason: 'what_if', scenario: { pfmt_sets_per_day: 3 } } };
  const ledger = { id: 11, kind: 'system.forecast', source: 'system', target: zhou, data: { reason: 'ledger' } };
  assert.equal(state.batch({ seq: 1, events: [phone, ledger] }, 100).length, 2);
  assert.deepEqual(state.scenarios.get(zhou.id)?.scenario, { pfmt_sets_per_day: 3 });
  state.reset({ seq: 2, recent_events: [phone, ledger] });
  assert.deepEqual(state.scenarios.get(zhou.id)?.scenario, { pfmt_sets_per_day: 3 });
  assert.equal(state.effects.length, 0);
});

test('forecast batches grow over 1.2 seconds, retain the previous bundle and share a comparison origin', () => {
  const forecast = new ForecastMotion();
  const meta = { type: 'meta', n: 1000, weeks: 4, start: { pads: 3, level: 3 } };
  const paths = Array.from({ length: 1000 }, () => [3, 2, 0.9, null, null]);
  forecast.begin('current');
  forecast.push('current', meta, 0);
  forecast.push('current', { type: 'paths', from: 0, paths }, 10);
  assert.equal(forecast.frame('current', 10).visible, 40);
  const mid = forecast.frame('current', 610).visible;
  assert.ok(mid > 40 && mid < 1000);
  assert.equal(forecast.frame('current', 1210).visible, 1000);
  forecast.push('current', { type: 'summary', goal: { weeks_to_goal: { median: 2 } } }, 1200);
  assert.equal(forecast.frame('current', 1700).conclusion, 2);
  forecast.begin('current');
  assert.equal(forecast.previous.paths.length, 1000);
  forecast.push('current', { ...meta, start: { pads: 2, level: 2 } }, 1800);
  forecast.begin('training');
  forecast.push('training', meta, 1800);
  assert.deepEqual(forecast.origin(), { pads: 2, level: 2 });
  assert.equal(firstGoalWeek(paths[0]), 2);
  assert.equal(firstGoalWeek([0.5, 2, 1.1]), null);
  assert.equal(firstGoalWeek([null, null]), null);
});

test('tour visits the agreed camera stops and stops between cues when superseded', async () => {
  const visited = [];
  await runTour(async (stop) => visited.push(stop), async () => {});
  assert.deepEqual(visited, ['overview', 'cluster', 'orbit', 'forecast', 'memory', 'frontier', 'trial', 'return']);
  assert.equal(TOUR_STOPS.length, visited.length);
  const aborted = new AbortController();
  await runTour(async (stop) => {
    if (stop === 'cluster') aborted.abort();
  }, async () => {}, aborted.signal);
  assert.equal(aborted.signal.aborted, true);
});
