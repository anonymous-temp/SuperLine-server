import assert from 'node:assert/strict';
import { test } from 'node:test';
import * as THREE from '../../../vendor/three/three.module.min.js';
import { CameraFlight, pickTrial, ScreenPicker } from '../interaction.js';
import { MapScene } from '../map.js';
import { SpaceMotion } from '../motion.js';
import { ForecastMotion } from '../forecast.js';
import { OrbitScene } from '../orbit.js';

const unit = { value: 1 };
const patient = { type: 'patient', id: 'P000043' };

function rows(positions, ids, flags) {
  return { positions: Float32Array.from(positions), ids: Uint32Array.from(ids), flags: Uint16Array.from(flags) };
}

const layout = {
  mode: 'level',
  clusters: Array.from({ length: 6 }, (_, key) => ({
    key, centre: [key * 10, 0, 0], radius: 3, colour_index: key, count: 50,
  })),
  doctor_clusters: [{ key: 0, centre: [0, 15, 0], radius: 3, colour_index: 0 }],
  trial_stars: [{ trial_id: 'SLT-0007', pos: [8, 6, 0] }],
  frontier_band: { centre: [0, -15, 0], radius: 25, width: 3 },
  beams: [{ from: 'D000001', to: 'P000043' }],
};

function cameraAt(distance) {
  const camera = new THREE.PerspectiveCamera(42, 2, 0.5, 300);
  camera.position.z = distance;
  camera.updateMatrixWorld();
  return camera;
}

test('unassessed 3D cloud keeps its points and drops the bright halo', () => {
  const scene = new THREE.Scene();
  const patientRows = layout.clusters.map(({ centre }, key) => rows(centre, [key + 1], [0]));
  const map = new MapScene(scene, layout, patientRows, [rows([], [], [])], 'hardware', unit);
  assert.equal(map.clouds[5].points.object.geometry.attributes.position.count, 1);
  assert.ok(map.clouds[5].points.opacity < map.clouds[0].points.opacity / 3);
  assert.equal(map.clouds[5].points.object.material.blending, THREE.NormalBlending);
  assert.ok(map.clouds[0].halo);
  assert.equal(map.clouds[5].halo, undefined);
  const motion = new SpaceMotion();
  motion.batch({ seq: 2, flows: [[5, 4, 10]] }, 50);
  map.updateFlows(motion, 100);
  assert.equal(map.flowStars.geometry.drawRange.count, 0);
  assert.ok(map.flows.get('5:4').layer.opacity < 0.2);
  map.dispose();
});

test('trial hover resolves only the nearest star and selected trial connects to screened patients', () => {
  const camera = cameraAt(60);
  const stars = [{ trial_id: 'SLT-0007', title: '术后尿控研究', pos: [0, 0, 0] },
    { trial_id: 'SLT-0008', title: '随访研究', pos: [1, 0, 0] }];
  assert.equal(pickTrial(stars, camera, 600, 300, 300, 150)?.title, '术后尿控研究');
  assert.equal(pickTrial(stars, camera, 600, 300, 100, 150), null);
  const patientRows = layout.clusters.map(({ centre }, key) => rows(centre, [43 + key], [0]));
  const map = new MapScene(new THREE.Scene(), layout, patientRows, [rows([], [], [])], 'software', unit);
  map.highlightTrial({ trial_id: 'SLT-0007', patients_sample: ['P000044'] });
  assert.equal(map.trialHighlight.children.length, 2);
  assert.deepEqual([...map.trialHighlight.children[0].geometry.attributes.position.array.slice(-3)], [10, 0, 0]);
  map.highlightTrial(null);
  assert.equal(map.trialHighlight.children.length, 0);
  map.dispose();
});

test('orbit segment details describe historical memory and candidate trials and distinguish outages', () => {
  const orbit = new OrbitScene(new THREE.Scene(), [0, 0, 0], { patient: patient.id }, {
    memory: [{ line_id: 'mem:history', category: 'habit', created_at: '2026-11-18T10:00:00+08:00' }],
    trials: [{ trial_id: 'SLT-0007', label: '术后尿控研究', fit: 'uncertain' }],
  }, unit, 'software');
  const motion = new SpaceMotion();
  orbit.nodes(motion, 100);
  const detail = (label) => orbit.sectionLabels.find((section) => section.label === label).detail;
  assert.deepEqual(detail('记忆'), ['我的习惯 · 2026-11-18']);
  assert.deepEqual(detail('临床试验'), ['术后尿控研究 · 初筛待核对']);
  assert.equal(orbit.nodeStars.length, 2);
  orbit.orbit = { memory: [], trials: [], unavailable_fields: ['memory'] };
  orbit.nodes(motion, 200);
  assert.deepEqual(detail('记忆 · 暂时取不到'), []);
  assert.deepEqual(detail('临床试验'), ['暂无记录']);
  orbit.dispose();
});

test('map scene swaps the representative cluster for true rows and animates capped flow geometry', () => {
  const scene = new THREE.Scene();
  const patientRows = layout.clusters.map(({ centre }, group) =>
    rows(centre, [group === 0 ? 43 : 50 + group], [group === 0 ? 1 : 0]));
  const map = new MapScene(scene, layout, patientRows, [rows([0, 15, 0], [1], [0])], 'software', unit);
  const state = new SpaceMotion();
  state.reset({ seq: 1, levels: [50, 50, 50, 50, 50, 50], beacons: [] });
  state.batch({ seq: 2, levels: [65, 35, 50, 50, 50, 50], flows: [[1, 0, 2000]],
    events: [{ id: 1, kind: 'patient.level', actor: patient, level: { from: 1, to: 0 } }] }, 50);
  const camera = cameraAt(60);
  assert.equal(map.update(state, 60, 16, { camera }), true);
  assert.ok(map.clouds[0].root.scale.x > 1);
  assert.ok(map.flowStars.geometry.drawRange.count <= 5);
  assert.equal(map.beacons.geometry.drawRange.count, 1);
  const points = [...map.flowStars.positions];
  map.update(state, 340, 80, { camera });
  assert.notDeepEqual([...map.flowStars.positions], points);
  map.addPage(0, rows([0, 0, 0, 1, 1, 1], [43, 44], [1, 0]));
  map.addPage(0, rows([-1, 0, 0], [45], [0]));
  map.show('cluster', 0, 1);
  assert.equal(map.overview.visible, false);
  assert.equal(map.detail.visible, true);
  assert.equal(map.detail.children.reduce((sum, point) => sum + point.geometry.attributes.position.count, 0), 3);
  assert.deepEqual([...map.locate('P000045')], [-1, 0, 0]);
  map.detailBudget = 2;
  map.updateDetail(camera);
  const visible = map.visibleRows();
  assert.ok(visible.ids.length <= 2);
  assert.equal(visible.positions.length, visible.ids.length * 3);
  map.dispose();
  assert.equal(scene.children.length, 0);
});

test('orbit geometry shares the start point, draws the previous paths dashed and dims the same memory star', () => {
  const scene = new THREE.Scene();
  const orbit = new OrbitScene(scene, [1, 2, 3], { patient: 'P000043' }, { memory: [] }, unit, 'hardware');
  const forecast = new ForecastMotion();
  for (const [key, pads] of [['current', 3], ['training', 2]]) {
    forecast.begin(key);
    forecast.push(key, { type: 'meta', n: 2, weeks: 4, start: { pads } }, 100);
    forecast.push(key, { type: 'paths', from: 0, paths: [[pads, 2, 0.8, null, null], [pads, 2, 2, 2, 2]] }, 110);
    forecast.push(key, { type: 'summary', quantiles: { p50: [pads, 2, 1.4, 1.4, 1.4] },
      goal: { weeks_to_goal: { median: 2 } } }, 120);
  }
  orbit.forecast(forecast, 1350);
  const first = orbit.views.get('current');
  const second = orbit.views.get('training');
  assert.deepEqual([...first.lines.geometry.attributes.position.array.slice(0, 3)],
    [...second.lines.geometry.attributes.position.array.slice(0, 3)]);
  assert.equal(first.dots.geometry.drawRange.count, 2);
  assert.notDeepEqual(first.endpoints[0], first.endpoints[1]);
  forecast.begin('current');
  orbit.forecast(forecast, 1400);
  assert.ok(orbit.views.get('previous').lines.geometry.attributes.position.count < first.offsets.at(-1));

  const motion = new SpaceMotion();
  const event = { id: 1, kind: 'xiaoyin.memory_add', target: patient, data: { line_id: 'mem:1', text_preview: '周四' } };
  motion.batch({ seq: 1, events: [event] }, 1500);
  orbit.nodes(motion, 1501);
  const starPosition = [...orbit.nodeStars[0].star.object.geometry.attributes.position.array];
  motion.batch({ seq: 2, events: [{ ...event, id: 2, kind: 'xiaoyin.memory_forget' }] }, 1900);
  orbit.nodes(motion, 2450);
  assert.deepEqual([...orbit.nodeStars[0].star.object.geometry.attributes.position.array], starPosition);
  assert.ok(orbit.nodeStars[0].star.object.material.uniforms.opacity.value < 0.9);
  motion.expire(3750);
  orbit.nodes(motion, 3750);
  assert.equal(orbit.nodeStars.length, 0);
  orbit.dispose();
});

test('production camera flight arrives at the target and screen picker ignores invisible rows', () => {
  const camera = cameraAt(40);
  const target = new THREE.Vector3();
  const flight = new CameraFlight(camera.position, target);
  const destination = { target: new THREE.Vector3(4, 1, 0), position: new THREE.Vector3(4, 1, 20) };
  flight.start(destination, 0);
  assert.equal(flight.update(750), 0.5);
  assert.equal(flight.update(1500), 1);
  assert.ok(camera.position.equals(destination.position));
  camera.lookAt(target);
  camera.updateMatrixWorld();
  const picker = new ScreenPicker(new Float32Array([4, 1, 0, 4, 1, 30]));
  picker.rebuild(camera, new THREE.Matrix4(), 600, 300);
  assert.equal(picker.pick(300, 150), 0);
});


test('orbit animates memory events stamped at capture time zero without replaying snapshot additions', () => {
  const orbit = new OrbitScene(new THREE.Scene(), [0, 0, 0], { patient: patient.id }, { memory: [] }, unit, 'hardware');
  const motion = new SpaceMotion();
  const event = (id, kind, key) => ({ id, kind, target: patient, data: { line_id: key } });
  motion.reset({ seq: 1, recent_events: [event(1, 'xiaoyin.memory_add', 'mem:old')] });
  assert.equal(orbit.nodes(motion, 0), false);
  motion.batch({ seq: 2, events: [event(2, 'xiaoyin.memory_forget', 'mem:old'),
    event(3, 'xiaoyin.memory_add', 'mem:new')] }, 0);
  assert.equal(orbit.nodes(motion, 500), true);
  const opacity = (key) => orbit.nodeStars.find(({ row }) => row.line_id === key).star.object.material.uniforms.opacity.value;
  assert.ok(opacity('mem:old') < 0.96);
  assert.ok(opacity('mem:new') > 0.96);
  orbit.dispose();
});
