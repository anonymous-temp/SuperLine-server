import assert from 'node:assert/strict';
import test from 'node:test';

import { makeBenchStars } from '../dev/bench.js';
import { FlatCanvas } from '../flat/canvas.js';

const clusters = Array.from({ length: 6 }, (_, key) => ({
  key, centre: [-60 + key * 24, key % 2 * 20 - 10, 0], radius: 8, label: '档位',
}));

function canvasHarness() {
  const metrics = { blits: 0, uploads: [] };
  const context = new Proxy({
    drawImage() { metrics.blits += 1; },
    putImageData(...args) { metrics.uploads.push(args.length); },
    getImageData(_x, _y, width, height) { return { data: new Uint8ClampedArray(width * height * 4) }; },
  }, {
    get: (target, key) => target[key] ?? (() => {}),
  });
  const element = {
    ownerDocument: { createElement: () => ({ getContext: () => context }) },
    getContext: () => context,
    getBoundingClientRect: () => ({ width: 320, height: 180 }),
    addEventListener() {},
    removeEventListener() {},
  };
  globalThis.ResizeObserver = class { observe() {} disconnect() {} };
  return { element, metrics };
}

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
