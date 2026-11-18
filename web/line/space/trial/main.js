import * as THREE from 'three';
import { OrbitControls } from '/static/vendor/three/OrbitControls.js';
import { loadMap, loadCluster, patientLabel } from './data.js';
import { CameraFlight, ClickGesture, FrameRate, ScreenPicker } from './interaction.js';
import { createMap, DOCTOR_COLOURS, FRONTIER_COLOUR, PATIENT_COLOURS, TRIAL_COLOUR } from './scene.js';

const sceneHost = document.querySelector('#star-map');
const canvas = document.querySelector('#viewport');
const labelHost = document.querySelector('#map-labels');
const caption = document.querySelector('#view-caption');
const status = document.querySelector('#status');
const guide = document.querySelector('#guide');
const back = document.querySelector('#back');
const patientId = document.querySelector('#patient-id');
const fpsOutput = document.querySelector('#fps');
const countOutput = document.querySelector('#point-count');
const number = new Intl.NumberFormat('zh-CN');

function setStatus(message) {
  status.textContent = message;
  status.hidden = !message;
}

function addLabel(name, colour, position, group) {
  const element = document.createElement(group ? 'button' : 'span');
  element.className = 'map-label';
  element.style.setProperty('--tone', colour);
  element.textContent = name;
  if (group) {
    element.type = 'button';
    element.setAttribute('aria-label', `${name}，${number.format(group.count)} 位患者`);
    const count = document.createElement('small');
    count.textContent = number.format(group.count);
    element.append(count);
  }
  labelHost.append(element);
  return { element, anchor: new THREE.Vector3(...position) };
}

async function start() {
  const data = await loadMap();
  const { layout } = data;
  const map = createMap(data);
  const renderer = new THREE.WebGLRenderer({ canvas, alpha: true, antialias: false });
  renderer.setClearColor(0x000000, 0);

  const camera = new THREE.PerspectiveCamera(42, 1, 0.5, 700);
  camera.position.set(0, 0, 248);
  const controls = new OrbitControls(camera, canvas);
  controls.enablePan = false;
  controls.rotateSpeed = 0.48;
  controls.zoomSpeed = 0.65;
  const flight = new CameraFlight(camera.position, controls.target);
  const gesture = new ClickGesture();

  let phase = 'overview';
  let selected = null;
  let selectionRequest = null;
  let detail = null;
  let overviewPose = null;
  let amount = 0;
  let returnStart = 0;
  let width = 1;
  let height = 1;
  let overviewDistance = 248;
  let pointer = null;
  let pressed = false;
  let marked = -1;
  let hovered = -1;
  let rotationTime = 0;
  let previousTime = performance.now();
  let frameRate = new FrameRate(previousTime);
  let previousCount = -1;

  const raycaster = new THREE.Raycaster();
  const sphere = new THREE.Sphere();
  const intersection = new THREE.Vector3();
  const ndc = new THREE.Vector2();
  const projection = new THREE.Vector3();

  const labels = layout.clusters.map((group) => {
    const [x, y, z] = group.centre;
    const label = addLabel(group.label, PATIENT_COLOURS[group.colour_index],
      [x, y - group.radius * 0.96, z], group);
    label.element.addEventListener('click', () => openCluster(group));
    return label;
  });
  labels.push(
    addLabel('医生 · 8 个科室', DOCTOR_COLOURS[1], [99, 59, -15]),
    addLabel('临床试验', TRIAL_COLOUR, [19, 63, -9]),
    addLabel('前沿进展', FRONTIER_COLOUR, [5, -71, 1]),
  );

  function setControls(mode) {
    const overview = mode === 'overview';
    const inspecting = mode === 'detail';
    controls.enabled = overview || inspecting;
    controls.enableZoom = inspecting;
    controls.minAzimuthAngle = overview ? -0.36 : -Infinity;
    controls.maxAzimuthAngle = overview ? 0.36 : Infinity;
    controls.minPolarAngle = overview ? 1.33 : 0;
    controls.maxPolarAngle = overview ? 1.81 : Math.PI;
    controls.minDistance = inspecting ? selected.radius * 0.53 : 0;
    controls.maxDistance = inspecting ? selected.radius * 2.65 : Infinity;
    controls.update();
  }

  function resize() {
    width = Math.max(1, sceneHost.clientWidth);
    height = Math.max(1, sceneHost.clientHeight);
    camera.aspect = width / height;
    const virtualWidth = 269;
    const distance = Math.max(248, virtualWidth / (2 * Math.tan(THREE.MathUtils.degToRad(camera.fov / 2)) * camera.aspect));
    if (phase === 'overview' || phase === 'loading') {
      camera.position.sub(controls.target).multiplyScalar(distance / overviewDistance).add(controls.target);
    }
    if (overviewPose) {
      overviewPose.position.sub(overviewPose.target).multiplyScalar(distance / overviewDistance).add(overviewPose.target);
    }
    overviewDistance = distance;
    camera.updateProjectionMatrix();
    controls.update();

    const pixelRatio = Math.min(window.devicePixelRatio || 1, 1.5);
    renderer.setPixelRatio(pixelRatio);
    renderer.setSize(width, height, false);
    map.unit.value = pixelRatio * THREE.MathUtils.clamp(height / 850, 0.72, 1.18);
    detail?.picker.invalidate();
  }

  function updateLabels() {
    const narrow = width < 680;
    for (const [index, { anchor, element }] of labels.entries()) {
      projection.copy(anchor).applyMatrix4(map.root.matrixWorld).project(camera);
      const x = (projection.x + 1) * width / 2;
      let y = (1 - projection.y) * height / 2;
      // Keep the two upper labels legible when the footprint narrows.
      if (narrow && index === layout.clusters.length + 1) y -= 13;
      const visible = projection.z < 1 && x >= 0 && x <= width && y >= 0 && y <= height;
      element.hidden = !visible;
      if (visible) {
        element.style.left = `${Math.round(x)}px`;
        element.style.top = `${Math.round(y)}px`;
      }
    }
  }

  function groupAt(x, y) {
    ndc.set(2 * x / width - 1, 1 - 2 * y / height);
    raycaster.setFromCamera(ndc, camera);
    let bestGroup = -1;
    let nearest = Infinity;
    for (const group of layout.clusters) {
      sphere.center.fromArray(group.centre).applyMatrix4(map.root.matrixWorld);
      sphere.radius = group.radius;
      if (!raycaster.ray.intersectSphere(sphere, intersection)) continue;
      const depth = camera.position.distanceToSquared(intersection);
      if (depth < nearest) {
        bestGroup = group.key;
        nearest = depth;
      }
    }
    return bestGroup;
  }

  function setHovered(group) {
    if (hovered === group) return;
    if (hovered >= 0) labels[hovered].element.removeAttribute('data-hover');
    hovered = group;
    if (hovered >= 0) labels[hovered].element.setAttribute('data-hover', '');
  }

  function clearPatient() {
    if (marked >= 0) map.mark(null, -1);
    marked = -1;
    patientId.hidden = true;
  }

  function updatePointer() {
    if (!pointer || pressed) return;
    const { x, y } = pointer;
    if (phase === 'overview') {
      setHovered(groupAt(x, y));
      canvas.style.cursor = hovered >= 0 ? 'pointer' : '';
    }
    if (phase !== 'detail') return;

    const { picker, entry, stars } = detail;
    if (!picker.valid) picker.rebuild(camera, entry.object.matrixWorld, width, height);
    const index = picker.pick(x, y);
    if (index === -1) {
      clearPatient();
      canvas.style.cursor = '';
      return;
    }
    if (index !== marked) {
      marked = index;
      map.mark(stars.positions, index);
      patientId.textContent = patientLabel(stars.ids[index]);
      patientId.hidden = false;
    }
    canvas.style.cursor = 'crosshair';
    patientId.style.left = `${Math.max(0, Math.min(width - 74, x + 14))}px`;
    patientId.style.top = `${Math.max(0, Math.min(height - 32, y + 15))}px`;
  }

  async function openCluster(group) {
    if (phase !== 'overview') return;
    phase = 'loading';
    selected = group;
    overviewPose = { position: camera.position.clone(), target: controls.target.clone() };
    const request = new AbortController();
    selectionRequest = request;
    back.hidden = false;
    setHovered(-1);
    setControls('flight');
    for (const { element } of labels.slice(0, layout.clusters.length)) element.disabled = true;
    setStatus(`正在载入${group.label}星团…`);
    let stars;
    try {
      stars = await loadCluster(group, layout.clusters.length, request.signal);
    } catch (error) {
      if (selectionRequest !== request) return;
      console.error(error);
      resetOverview('星团载入失败，请再次点击。');
      return;
    }
    if (selectionRequest !== request) return;
    selectionRequest = null;
    detail = { stars, entry: map.detail(group, stars), picker: new ScreenPicker(stars.positions) };
    const target = map.root.localToWorld(new THREE.Vector3(...group.centre));
    const position = camera.position.clone().sub(controls.target).normalize()
      .multiplyScalar(group.radius * 1.25).add(target);
    labelHost.hidden = true;
    guide.textContent = '悬停查看编号 · 滚动缩放 · Esc 返回全景';
    caption.textContent = `${group.label} · ${number.format(group.count)} 位患者`;
    phase = 'entering';
    flight.start({ position, target }, performance.now());
    setStatus('');
  }

  function resetOverview(message = '') {
    if (detail) {
      map.focus(selected.key, 0, detail.entry);
      detail.entry.object.removeFromParent();
      detail.entry.object.geometry.dispose();
      detail.entry.object.material.dispose();
    }
    detail = null;
    selected = null;
    selectionRequest = null;
    overviewPose = null;
    amount = 0;
    phase = 'overview';
    labelHost.hidden = false;
    back.hidden = true;
    guide.textContent = '点击患者星团查看匿名编号 · 拖动旋转';
    caption.textContent = '前列腺癌术后 · 模拟人群';
    for (const { element } of labels.slice(0, layout.clusters.length)) {
      element.disabled = false;
    }
    setControls('overview');
    setStatus(message);
  }

  function returnToOverview() {
    if (phase === 'loading') {
      selectionRequest.abort();
      resetOverview();
    } else if (phase === 'entering' || phase === 'detail') {
      clearPatient();
      canvas.style.cursor = '';
      returnStart = amount;
      phase = 'returning';
      setControls('flight');
      flight.start(overviewPose, performance.now());
    }
  }

  function updateView(time, dt) {
    if (phase === 'overview') {
      rotationTime += dt;
      map.root.rotation.set(0.044 * Math.sin(rotationTime * 0.124),
        0.19 * Math.sin(rotationTime * 0.133), 0);
    } else if (phase === 'entering' || phase === 'returning') {
      const progress = flight.update(time);
      const entering = phase === 'entering';
      amount = entering ? progress : returnStart * (1 - progress);
      map.focus(selected.key, amount, detail.entry);
      controls.update();
      if (progress === 1) {
        if (entering) {
          phase = 'detail';
          setControls('detail');
        } else {
          resetOverview();
        }
      }
    }
    camera.updateMatrixWorld();
    map.root.updateMatrixWorld();
  }

  function clearPointer() {
    pointer = null;
    setHovered(-1);
    clearPatient();
    canvas.style.cursor = '';
  }

  canvas.addEventListener('pointermove', (event) => {
    pointer = { x: event.clientX, y: event.clientY };
    gesture.move(event.pointerId, pointer.x, pointer.y);
  });
  canvas.addEventListener('pointerdown', (event) => {
    if (event.button !== 0 || !controls.enabled) return;
    pressed = true;
    gesture.start(event.pointerId, event.clientX, event.clientY);
    canvas.style.cursor = 'grabbing';
    clearPatient();
  });
  canvas.addEventListener('pointerup', (event) => {
    pressed = false;
    canvas.style.cursor = '';
    const isClick = gesture.end(event.pointerId, event.clientX, event.clientY);
    if (phase !== 'overview' || !isClick) return;
    const group = groupAt(event.clientX, event.clientY);
    if (group >= 0) openCluster(layout.clusters[group]);
  });
  canvas.addEventListener('pointerleave', clearPointer);
  canvas.addEventListener('pointercancel', () => {
    pressed = false;
    gesture.cancel();
    clearPointer();
  });
  controls.addEventListener('change', () => detail?.picker.invalidate());
  window.addEventListener('resize', resize);
  window.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') returnToOverview();
  });
  back.addEventListener('click', returnToOverview);
  document.addEventListener('visibilitychange', () => {
    frameRate = new FrameRate(performance.now());
  });
  canvas.addEventListener('webglcontextlost', () => setStatus('星图画面已中断，请刷新页面。'));

  function draw(time) {
    const dt = THREE.MathUtils.clamp((time - previousTime) / 1000, 0, 0.1);
    previousTime = time;
    updateView(time, dt);
    if (!labelHost.hidden) updateLabels();
    updatePointer();
    map.moveFlows(time / 1000);
    renderer.render(map.scene, camera);

    const count = renderer.info.render.points;
    if (count !== previousCount) {
      countOutput.textContent = number.format(count);
      previousCount = count;
    }
    const fps = frameRate.tick(time);
    if (fps !== null) fpsOutput.textContent = String(fps);
    requestAnimationFrame(draw);
  }

  setControls('overview');
  resize();
  guide.hidden = false;
  setStatus('');
  requestAnimationFrame(draw);
}

start().catch((error) => {
  console.error(error);
  setStatus('星图载入失败，请刷新页面重试。');
});
