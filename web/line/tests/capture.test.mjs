import assert from 'node:assert/strict';
import test from 'node:test';
import { CaptureClock, exposeCapture } from '../capture.js';
import { Vector3 } from '../../vendor/three/three.module.min.js';
import { CameraFlight } from '../space/interaction.js';
import { SpaceMotion } from '../space/motion.js';
import { ForecastMotion } from '../space/forecast.js';
import { runFlatTour } from '../space/tour.js';

async function timeline() {
  const clock = new CaptureClock();
  const motion = new SpaceMotion();
  motion.reset({ seq: 0, levels: [100, 100, 100, 100, 100] });
  const forecast = new ForecastMotion();
  const visits = [];
  const frames = [];
  const target = {};
  exposeCapture(clock, async () => {}, {
    render(now, delta) {
      motion.expire(now);
      const forecastFrame = forecast.frame('current', now);
      frames.push({ now, delta, visits: [...visits], effects: motion.effects.map(({ type, at }) => [type, at]),
        flows: motion.flows.size, forecast: forecastFrame?.progress });
    },
    state: () => ({ seq: motion.seq }),
  }, target);
  await target.__lineCapture.ready();
  const tour = runFlatTour((stop) => visits.push([stop, clock.now()]), clock.wait);
  await target.__lineCapture.step(500);
  const patient = { type: 'patient', id: 'P000043' };
  motion.batch({ seq: 1, flows: [[3, 2, 20]], events: [
    { id: 1, kind: 'xiaoyin.memory_add', target: patient, data: { line_id: 'mem:one' } },
    { id: 2, kind: 'xiaoyin.news_push', target: patient, data: { item_id: 'fr:one' } },
    { id: 3, kind: 'trial.match_result', actor: { type: 'trial', id: 'SLT-0007' },
      target: patient, data: { trial_id: 'SLT-0007', verdict: 'eligible' } },
  ] }, clock.now());
  forecast.begin('current');
  forecast.push('current', { type: 'meta', start: { week: 12, pads: 2 }, weeks: 4, n: 1 }, clock.now());
  forecast.push('current', { type: 'paths', from: 0, paths: [[2, 1, 1, 1, 1]] }, clock.now());
  for (const delta of [500, 300, 1000, 1500, 3500, 2800, 3000]) await target.__lineCapture.step(delta);
  await tour;
  return { frames, state: target.__lineCapture.state() };
}

test('identical capture steps produce identical live effects, forecasts and tour stops', async () => {
  const first = await timeline();
  assert.deepEqual(first, await timeline());
  const { frames, state } = first;
  assert.deepEqual(frames.map(({ now }) => now), [0, 500, 1000, 1300, 2300, 3800, 7300, 10100, 13100]);
  assert.equal(state.timeMs, 13100);
  assert.equal(state.seq, 1);
  assert.equal(frames[2].flows, 1);
  assert.equal(frames[2].forecast, 500 / 1200);
  assert.equal(frames[4].forecast, 1);
  assert.ok(frames[2].effects.some(([type, at]) => type === 'memory:add' && at === 500));
  assert.ok(frames[2].effects.some(([type]) => type === 'frontier'));
  assert.ok(frames[2].effects.some(([type]) => type === 'trial:result'));
  assert.equal(frames[5].flows, 0);
  assert.deepEqual(frames.at(-1).effects, []);
  assert.deepEqual(frames.at(-1).visits, [
    ['patient', 0], ['card', 1300], ['forecast', 3800], ['frontier', 7300], ['trial', 10100],
  ]);
});

test('capture waits for initial data and frame work, renders once per step and serializes callers', async () => {
  const clock = new CaptureClock();
  const target = {};
  const frames = [];
  const controller = new AbortController();
  const canceled = clock.wait(10, controller.signal);
  controller.abort();
  await canceled;
  let loaded = false;
  exposeCapture(clock, async () => { loaded = true; }, {
    advance(time) {
      clock.track(new Promise((resolve) => setTimeout(() => resolve(frames.push(`data:${time}`)), 2)));
    },
    render(time, delta) {
      assert.equal(loaded, true);
      frames.push([time, delta]);
    },
    state: () => ({ loaded }),
  }, target);
  const api = target.__lineCapture;
  await assert.rejects(api.step(-1), /duration/i);
  await assert.rejects(api.step(Infinity), /duration/i);
  await Promise.all([api.ready(), api.step(10), api.step(20)]);
  assert.deepEqual(frames, [[0, 0], 'data:10', [10, 10], 'data:30', [30, 20]]);
  assert.deepEqual(api.state(), { loaded: true, ready: true, timeMs: 30 });
});


test('a 30 fps capture advances a real camera flight to its destination on frame 45', async () => {
  const clock = new CaptureClock();
  const position = new Vector3(0, 12, 300);
  const target = new Vector3(0, 9, 0);
  const destination = { position: new Vector3(15, 20, 80), target: new Vector3(5, 12, 0) };
  const flight = new CameraFlight(position, target);
  flight.start(destination, clock.now());
  for (let frame = 1; frame <= 45; frame += 1) {
    clock.advance(1000 / 30);
    const progress = flight.update(clock.now());
    if (frame < 45) assert.ok(progress < 1);
    else assert.equal(progress, 1);
  }
  assert.deepEqual(position.toArray(), destination.position.toArray());
  assert.deepEqual(target.toArray(), destination.target.toArray());
});
