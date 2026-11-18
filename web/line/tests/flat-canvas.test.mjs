import assert from 'node:assert/strict';
import test from 'node:test';

import { CaptureClock, exposeCapture } from '../capture.js';
import { makeBenchStars } from '../dev/bench.js';
import { FlatCanvas } from '../flat/canvas.js';

const clusters = Array.from({ length: 6 }, (_, key) => ({
  key, centre: [-60 + key * 24, key % 2 * 20 - 10, 0], radius: 8, label: '档位',
}));

function canvasHarness() {
  const metrics = { blits: 0, uploads: [], curves: [] };
  const context = new Proxy({
    drawImage() { metrics.blits += 1; },
    quadraticCurveTo(...points) { metrics.curves.push(points); },
    putImageData(...args) { metrics.uploads.push(args.length); },
    getImageData(_x, _y, width, height) { return { data: new Uint8ClampedArray(width * height * 4) }; },
  }, {
    get: (target, key) => target[key] ?? (() => {}),
  });
  const element = {
    ownerDocument: { createElement: () => ({ getContext: (_type, attributes) => {
      metrics.baseAttributes = attributes;
      return context;
    } }) },
    getContext: () => context,
    getBoundingClientRect: () => ({ width: 320, height: 180 }),
    addEventListener() {},
    removeEventListener() {},
  };
  globalThis.ResizeObserver = class { observe() {} disconnect() {} };
  return { element, metrics };
}

test('flat canvas uses a readback context and darkens unassessed points without reducing their count', () => {
  const { element, metrics } = canvasHarness();
  const renderer = new FlatCanvas({ canvas: element });
  const patients = makeBenchStars(6, clusters, 'P');
  patients.groups.set([0, 1, 2, 3, 4, 5]);
  renderer.setData({ patients, doctors: makeBenchStars(0, clusters, 'D'), layout: { clusters } });
  assert.equal(metrics.baseAttributes.willReadFrequently, true);
  assert.equal(renderer.patients.count, 6);
  const maximum = (group) => Math.max(...renderer.patientRgb[group]);
  assert.ok(maximum(5) < Math.min(...[0, 1, 2, 3, 4].map(maximum)) / 2);
  renderer.destroy();
});

test('flat selection draws a connection only to the selected trial sample', () => {
  const { element, metrics } = canvasHarness();
  const renderer = new FlatCanvas({ canvas: element });
  const patients = makeBenchStars(2, clusters, 'P');
  renderer.setData({ patients, doctors: makeBenchStars(0, clusters, 'D'), layout: {
    clusters, trial_stars: [{ trial_id: 'SLT-0007', pos: [10, 30, 0] }],
  } });
  renderer.highlightTrial({ trial_id: 'SLT-0007', patients_sample: ['P000002'] });
  renderer.draw();
  assert.equal(metrics.curves.length, 1);
  assert.deepEqual(metrics.curves[0].slice(2), [
    renderer.screenX(patients.positions[3]), renderer.screenY(patients.positions[4]),
  ]);
  renderer.highlightTrial(null);
  renderer.draw();
  assert.equal(metrics.curves.length, 1);
  renderer.destroy();
});

test('flat renderer rasterises 700000 points once and frames only composite bounded effects', () => {
  const { element, metrics } = canvasHarness();
  const renderer = new FlatCanvas({ canvas: element });
  renderer.setData({
    patients: makeBenchStars(400_000, clusters, 'P'), doctors: makeBenchStars(300_000, clusters, 'D'),
    layout: { clusters, doctor_clusters: clusters },
  });
  assert.equal(renderer.patients.count + renderer.doctors.count, 700_000);
  assert.equal(renderer.pixel.filter((value) => value !== -1).length, 700_000);
  assert.equal(renderer.patientIndex[43], 42);
  renderer.setEffects(Array.from({ length: 700 }, (_, index) => ({ index, born: performance.now() })),
    Array.from({ length: 50 }, () => [0, 1, 100]));
  assert.equal(renderer.rings.length, 600);
  assert.equal(renderer.flows.length, 40);
  const uploads = metrics.uploads.length;
  renderer.draw();
  renderer.draw();
  assert.equal(metrics.uploads.length, uploads);
  assert.equal(metrics.blits, 2);
  renderer.destroy();
});

test('level migration restores an overlapping point, writes only dirty pixels and preserves picking', () => {
  const { element, metrics } = canvasHarness();
  const renderer = new FlatCanvas({ canvas: element });
  const patients = makeBenchStars(2, clusters, 'P');
  patients.positions.set(patients.positions.slice(0, 3), 3);
  patients.groups.set([0, 1]);
  renderer.setData({ patients, doctors: makeBenchStars(0, clusters, 'D'), layout: { clusters } });
  const old = renderer.pixel[1];
  assert.equal(renderer.head[old], 1);
  const event = { actor: { type: 'patient', id: 'P000002' }, level: { from: 1, to: 2 } };
  renderer.addEvents([event]);
  assert.equal(renderer.head[old], 0);
  assert.equal(patients.groups[1], 2);
  assert.deepEqual(metrics.uploads.slice(-2), [7, 7]);
  const point = (index) => renderer.pickPatient(renderer.screenX(patients.positions[3 * index]),
    renderer.screenY(patients.positions[3 * index + 1]));
  assert.equal(point(0), 'P000001');
  assert.equal(point(1), 'P000002');
  renderer.setData({ patients, doctors: makeBenchStars(0, clusters, 'D'), layout: { clusters }, mode: 'stage' });
  renderer.addEvents([{ ...event, level: { from: 2, to: 5 } }]);
  assert.equal(patients.groups[1], 2);
  renderer.destroy();
});

test('authoritative refresh reconciles unsampled migrants without rebuilding the bitmap', () => {
  const { element, metrics } = canvasHarness();
  const renderer = new FlatCanvas({ canvas: element });
  const patients = makeBenchStars(2, clusters, 'P');
  const layout = { clusters };
  renderer.setData({ patients, doctors: makeBenchStars(0, clusters, 'D'), layout });
  const bitmap = renderer.bitmap;
  const refresh = makeBenchStars(2, clusters, 'P');
  refresh.groups[1] = 0;
  refresh.positions.set(refresh.positions.slice(0, 3), 3);
  assert.equal(renderer.reconcilePatients(refresh, { clusters: clusters.map((cluster) => ({ ...cluster, count: 12 })) }), true);
  assert.equal(patients.groups[1], 0);
  assert.equal(renderer.bitmap, bitmap);
  assert.deepEqual(metrics.uploads.slice(-2), [7, 7]);
  renderer.destroy();
});


test('capture flat canvas renders at CSS size and only ages live effects on steps', async (t) => {
  const { element, metrics } = canvasHarness();
  globalThis.devicePixelRatio = 2;
  t.after(() => { delete globalThis.devicePixelRatio; });
  const clock = new CaptureClock();
  const renderer = new FlatCanvas({ canvas: element, capture: clock });
  renderer.start();
  assert.equal(metrics.blits, 0);
  assert.equal(element.width, 320);
  assert.equal(element.height, 180);
  const patients = makeBenchStars(2, clusters, 'P');
  patients.groups.set([0, 1]);
  renderer.setData({ patients, doctors: makeBenchStars(0, clusters, 'D'), layout: { clusters } });
  const target = {};
  exposeCapture(clock, async () => {}, {
    render: (now) => renderer.draw(now),
    state: () => ({ rings: renderer.rings.length, flows: renderer.flows.length }),
  }, target);
  const api = target.__lineCapture;
  await api.ready();
  await api.step(100);
  renderer.addEvents([{ actor: { type: 'patient', id: 'P000002' }, level: { from: 1, to: 2 } }]);
  renderer.setFlows([[1, 2, 1]]);
  assert.equal(metrics.blits, 2);
  assert.equal(renderer.rings[0].born, 100);
  assert.equal(renderer.flows[0].born, 100);
  assert.equal(patients.groups[1], 2);
  await api.step(1600);
  assert.deepEqual(api.state(), { rings: 0, flows: 1, ready: true, timeMs: 1700 });
  await api.step(1400);
  assert.deepEqual(api.state(), { rings: 0, flows: 0, ready: true, timeMs: 3100 });
  assert.equal(metrics.blits, 4);
  renderer.destroy();
});
