import assert from 'node:assert/strict';
import { registerHooks } from 'node:module';
import { test } from 'node:test';

const threeURL = new URL('../web/vendor/three/three.module.min.js', import.meta.url).href;
registerHooks({
  resolve(specifier, context, nextResolve) {
    return nextResolve(specifier === 'three' ? threeURL : specifier, context);
  },
});

const THREE = await import('three');
const { decodeStars, patientLabel } = await import('../web/line/space/trial/data.js');
const { CameraFlight, ScreenPicker, FrameRate, ClickGesture } = await import(
  '../web/line/space/trial/interaction.js'
);

test('decodes little-endian star attributes and rejects invalid records', () => {
  const buffer = new ArrayBuffer(56);
  const view = new DataView(buffer);
  [0x534c5354, 1, 2, 20].forEach((value, index) => view.setUint32(index * 4, value, true));
  function write(offset, x, id, group) {
    view.setFloat32(offset, x, true);
    view.setFloat32(offset + 4, 2.5, true);
    view.setFloat32(offset + 8, -8.25, true);
    view.setUint32(offset + 12, id, true);
    view.setUint8(offset + 16, group);
    view.setUint8(offset + 17, 5);
    view.setUint16(offset + 18, 1, true);
  }
  write(16, 3, 43, 1);
  write(36, -7, 400000, 0);
  const groups = decodeStars(buffer, 2);
  assert.deepEqual([...groups[0].positions], [-7, 2.5, -8.25]);
  assert.deepEqual([...groups[1].ids], [43]);
  assert.equal(patientLabel(groups[1].ids[0]), 'P000043');
  assert.equal(patientLabel(groups[0].ids[0]), 'P400000');
  assert.throws(() => decodeStars(buffer.slice(0, -1), 2), /size/i);
  view.setUint8(16 + 16, 2);
  assert.throws(() => decodeStars(buffer, 2), /group/i);
  view.setUint32(4, 2, true);
  assert.throws(() => decodeStars(buffer, 2), /header/i);
});

test('camera eases to detail and can reverse smoothly during entry', () => {
  const position = new THREE.Vector3(0, 0, 260);
  const target = new THREE.Vector3(0, 0, 0);
  const overview = { position: position.clone(), target: target.clone() };
  const detail = {
    position: new THREE.Vector3(-36, 12, 20),
    target: new THREE.Vector3(-38, 10, 0),
  };
  const flight = new CameraFlight(position, target);
  flight.start(detail, 100);
  assert.equal(flight.update(250), 0.1);
  assert.ok(position.distanceTo(overview.position) < overview.position.distanceTo(detail.position) * 0.1);
  const reversingPosition = position.clone();
  flight.start(overview, 250);
  assert.equal(flight.update(250), 0);
  assert.ok(position.equals(reversingPosition));
  assert.equal(flight.update(1750), 1);
  assert.ok(position.equals(overview.position));
  assert.ok(target.equals(overview.target));
  flight.start(detail, 1800);
  assert.equal(flight.update(3300), 1);
  assert.ok(position.equals(detail.position));
  assert.ok(target.equals(detail.target));
  const opposite = { position: target.clone().multiplyScalar(2).sub(position), target: target.clone() };
  const radius = position.distanceTo(target);
  flight.start(opposite, 3500);
  assert.equal(flight.update(4250), 0.5);
  assert.ok(Math.abs(position.distanceTo(target) - radius) < 1e-9);
});

test('hover picks the projected patient core and ignores points behind the camera', () => {
  const camera = new THREE.PerspectiveCamera(40, 2, 1, 100);
  camera.position.z = 20;
  camera.updateMatrixWorld();
  const group = new THREE.Group();
  group.position.x = 1.5;
  group.updateMatrixWorld();
  const positions = new Float32Array([0, 0, -2, 0, 0, 1, 1, 0, 2, -1.5, 0, 25]);
  const picker = new ScreenPicker(positions);
  const width = 400;
  const height = 200;
  picker.rebuild(camera, group.matrixWorld, width, height);
  const project = (x, z) => {
    const ndc = new THREE.Vector3(x + 1.5, 0, z).project(camera);
    return width * (ndc.x + 1) / 2;
  };
  assert.equal(picker.pick(project(0, 1), 100), 1);
  assert.equal(picker.pick(project(1, 2), 100), 2);
  assert.equal(picker.pick(200, 100), -1);
  assert.equal(picker.pick(-1, 100), -1);
});

test('click selection rejects drags and the frame rate uses elapsed time', () => {
  const gesture = new ClickGesture();
  gesture.start(1, 10, 10);
  gesture.move(1, 30, 10);
  assert.equal(gesture.end(1, 10, 10), false);
  gesture.start(1, 10, 10);
  assert.equal(gesture.end(1, 22, 10), false);
  gesture.start(2, 10, 10);
  assert.equal(gesture.end(1, 10, 10), false);
  assert.equal(gesture.end(2, 11, 11), true);

  const rate = new FrameRate(0);
  for (let frame = 1; frame <= 29; frame += 1) {
    assert.equal(rate.tick(frame * 34), null);
  }
  assert.equal(rate.tick(1020), 29);
  assert.equal(rate.tick(1030), null);
});

test('the map draws additive star batches, moves flows, and swaps only the selected batch', async () => {
  const { createMap } = await import('../web/line/space/trial/scene.js');
  const layout = {
    clusters: [
      { key: 0, centre: [-8, 0, 0], radius: 3, colour_index: 0 },
      { key: 1, centre: [8, 0, 0], radius: 4, colour_index: 1 },
    ],
    doctor_clusters: [{ key: 0, centre: [20, 3, 0], radius: 3, colour_index: 0 }],
    trial_stars: [{ pos: [0, 9, 2] }],
    beams: [{ from: 1, to: 0, flow: 8 }],
    frontier_band: { path: [[-8, -8, 0], [0, -9, 0], [8, -7, 0]], width: 2 },
  };
  const group = (positions, ids) => ({
    positions: new Float32Array(positions), ids: new Uint32Array(ids),
  });
  const patients = [group([-8, 0, 0], [43]), group([8, 0, 0], [51])];
  const map = createMap({ layout, patients, doctors: [group([20, 3, 0], [1])] });
  const representative = map.root.children.find(
    (object) => object.geometry.getAttribute('position').array === patients[0].positions
  );
  const other = map.root.children.find(
    (object) => object.geometry.getAttribute('position').array === patients[1].positions
  );
  assert.ok(representative.isPoints);
  assert.equal(representative.material.blending, THREE.AdditiveBlending);
  assert.match(representative.material.vertexShader, /gl_PointSize/);
  assert.match(representative.material.fragmentShader, /gl_PointCoord/);

  const flow = map.root.children.find((object) => object.isPoints &&
    object.geometry.getAttribute('position').usage === THREE.DynamicDrawUsage);
  map.moveFlows(3);
  const initial = flow.geometry.getAttribute('position').array.slice();
  map.moveFlows(4);
  assert.notDeepEqual(flow.geometry.getAttribute('position').array, initial);

  const detail = map.detail(layout.clusters[0], group([-8, 0, 0, -7, 1, 1], [43, 44]));
  assert.equal(detail.object.visible, false);
  map.focus(0, 1, detail);
  assert.equal(representative.visible, false);
  assert.equal(other.visible, true);
  assert.equal(detail.object.visible, true);
  assert.equal(detail.object.geometry.getAttribute('position').count, 2);
  map.focus(0, 0, detail);
  assert.equal(representative.visible, true);
  assert.equal(detail.object.visible, false);
});
