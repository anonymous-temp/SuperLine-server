import assert from 'node:assert/strict';
import test from 'node:test';

import { FlatCanvas } from '../flat/canvas.js';

test('flat canvas bounds dynamic effects and supports full point buffers without drawing each point per frame', () => {
  const canvas = new FlatCanvas({ createCanvas: false });
  assert.equal(canvas.maxRings, 600);
  assert.equal(canvas.maxBeams, 40);
  const patients = {
    count: 400000,
    positions: new Float32Array(1200000),
    ids: new Uint32Array(400000),
    groups: new Uint8Array(400000),
    weights: new Uint8Array(400000),
    flags: new Uint16Array(400000),
  };
  for (let index = 0; index < patients.count; index += 1) patients.ids[index] = index + 1;
  const doctors = {
    count: 300000,
    positions: new Float32Array(900000),
    ids: new Uint32Array(300000),
    groups: new Uint8Array(300000),
    weights: new Uint8Array(300000),
    flags: new Uint16Array(300000),
  };
  canvas.setData({ patients, doctors, layout: { clusters: [], doctor_clusters: [], beams: [] } });
  assert.equal(canvas.patients.count + canvas.doctors.count, 700000);
  assert.equal(canvas.patientIndex[42], 42);
  canvas.setEffects(Array.from({ length: 700 }, (_, id) => ({ id })), Array.from({ length: 50 }, () => [0, 1, 100]));
  assert.equal(canvas.rings.length, 600);
  assert.equal(canvas.flows.length, 40);
});
