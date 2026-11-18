import * as THREE from '../../vendor/three/three.module.min.js';
import { OrbitControls } from '/static/vendor/three/OrbitControls.js';
import { isUnassessed, UNASSESSED_LABEL } from '../data/population.js';
import { patientLabel } from './binary.js';
import { ForecastMotion } from './forecast.js';
import { DOCTOR_COLOURS, FRONTIER_COLOUR, PATIENT_COLOURS, TRIAL_COLOUR } from './graphics.js';
import { CameraFlight, ClickGesture, pickTrial, ScreenPicker } from './interaction.js';
import { groupFor, MapScene } from './map.js';
import { SpaceMotion } from './motion.js';
import { OrbitScene } from './orbit.js';
import { detectRenderTier } from './tier.js';
import { runTour } from './tour.js';

export { detectRenderTier } from './tier.js';

const MODES = ['level', 'stage', 'since_surgery', 'regimen'];
const ZHOU = 'P000043';

function node(tag, name, text) {
  const element = document.createElement(tag);
  if (name) element.className = name;
  if (text) element.textContent = text;
  return element;
}

function styleSheet() {
  const href = new URL('./space.css', import.meta.url).href;
  if ([...document.querySelectorAll('link[rel="stylesheet"]')].some((link) => link.href === href)) return;
  const link = node('link');
  link.rel = 'stylesheet';
  link.href = href;
  document.head.append(link);
}

/**
 * setMode accepts level/stage/since_surgery/regimen, "overview" or "back",
 * and "2d"/"3d" to suspend/resume. flyTo selects the anonymous ID.
 * on(type, listener) returns an unsubscribe. Events pass a payload:
 * view {view,group,patient}, patient {patient,card,orbit}, forecast {patient,scenario,line},
 * batch (wire batch), status {connected}, error {error,message}, tour {stop,running}.
 * ready resolves to whether a 3D scene started. Pass {force3d, tier, mode, tourPatient, capture}.
 */
export function mountSpace(container, source, options = {}) {
  styleSheet();
  const events = new EventTarget();
  const emit = (type, detail) => events.dispatchEvent(new CustomEvent(type, { detail }));
  function on(type, listener) {
    const receive = (event) => listener(event.detail);
    events.addEventListener(type, receive);
    return () => events.removeEventListener(type, receive);
  }
  const lifetime = new AbortController();
  const { signal } = lifetime;
  const capture = options.capture;
  const tier = capture ? 'hardware' : options.tier ?? detectRenderTier();
  const now = capture?.now ?? (() => performance.now());
  const track = (promise) => capture?.track(promise) ?? promise;
  const stats = { fps: 0, points: 0, mode: 'overview' };
  window.__lineStats = stats;
  const host = node('div', 'line-space');
  const canvas = node('canvas', 'line-space-canvas');
  canvas.setAttribute('aria-label', 'Line 星图三维视口');
  const labelHost = node('div', 'line-space-labels');
  const trialLabel = node('span', 'line-space-label line-space-trial-label');
  trialLabel.hidden = true;
  const info = node('div', 'line-space-info');
  const summary = node('div', 'line-space-summary');
  const selection = node('div', 'line-space-selection');
  info.append(selection, summary);
  const notice = node('div', 'line-space-notice');
  notice.setAttribute('role', 'status');
  host.append(canvas, labelHost, trialLabel, info, notice);
  container.append(host);

  function setNotice(message) {
    notice.textContent = message;
    notice.hidden = !message;
  }

  function report(error, message) {
    if (error?.name === 'AbortError' || signal.aborted) return;
    const visible = error?.status === 401 ? '需要操作员授权，请从授权链接打开。' : message;
    setNotice(visible);
    emit('error', { error, message: visible });
  }

  function unavailable(message, error) {
    stats.mode = '2d';
    canvas.hidden = true;
    info.hidden = true;
    setNotice(message);
    const noop = async () => false;
    return {
      on, setMode: noop, flyTo: noop, tour: noop, compareTraining: noop, dispose: () => host.remove(),
      ready: Promise.resolve().then(() => {
        emit('error', { error, message });
        return false;
      }),
    };
  }

  if (tier === 'software' && !options.force3d) {
    return unavailable('当前设备启用平面模式。可在独立页选择强制开启 3D。');
  }

  let renderer;
  try {
    renderer = new THREE.WebGLRenderer({
      canvas, alpha: true, antialias: false, powerPreference: 'high-performance', preserveDrawingBuffer: Boolean(capture),
    });
  } catch (error) {
    return unavailable('当前浏览器无法开启 3D，请使用平面模式。', error);
  }
  renderer.setClearColor(0, 0);
  setNotice('正在载入星图…');

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(42, 1, 0.5, 1800);
  const controls = new OrbitControls(camera, canvas);
  controls.enablePan = false;
  controls.enableZoom = false;
  controls.rotateSpeed = 0.48;
  controls.zoomSpeed = 0.65;
  const flight = new CameraFlight(camera.position, controls.target);
  const gesture = new ClickGesture();
  const motion = new SpaceMotion();
  const unit = { value: 1 };
  const projection = new THREE.Vector3();
  const mapPoint = new THREE.Vector3();
  const raycaster = new THREE.Raycaster();
  const pointerNdc = new THREE.Vector2();
  const sphere = new THREE.Sphere();
  let map;
  let orbit;
  let forecast;
  let currentGroup;
  let person;
  let peers = [];
  let orbitRefresh;
  let activeView = 'overview';
  let grouping = MODES.includes(options.mode) ? options.mode : 'level';
  let currentAction;
  let roaming;
  let tourStatus = 'idle';
  let tourStop = null;
  let connection;
  let resetRetry;
  let paused = false;
  let contextLost = false;
  let width = 1;
  let height = 1;
  let animation;
  let frameId;
  let frameTimer;
  let lastFrame;
  let sampleAt;
  let frames = 0;
  let cancelForecastRefresh;
  let training = null;
  let scenarioId;
  const activeForecasts = new Map();
  let labels = [];
  let detailLabelsDirty = true;
  let pickRows;
  let picker;
  let orbitLabelSource;
  let hoverId;
  let trialPointer;
  let selectedTrial;
  let streamGeneration = 0;

  const overviewPose = () => ({
    target: new THREE.Vector3(0, 9, 0),
    position: new THREE.Vector3(0, 13, Math.max(252, 315 / Math.max(0.2, camera.aspect))),
  });

  function resize() {
    width = Math.max(1, host.clientWidth);
    height = Math.max(1, host.clientHeight);
    camera.aspect = width / height;
    const dpr = capture ? 1 : Math.min(window.devicePixelRatio || 1, tier === 'software' ? 0.76 : 1.5);
    renderer.setPixelRatio(dpr);
    renderer.setSize(width, height, false);
    unit.value = dpr * THREE.MathUtils.clamp(height / 820, 0.74, 1.16);
    camera.updateProjectionMatrix();
    if (activeView === 'overview' && !animation) {
      const pose = overviewPose();
      camera.position.copy(pose.position);
      controls.target.copy(pose.target);
      controls.update();
    }
    picker = null;
    paint();
  }

  function clearLabels() {
    labelHost.replaceChildren();
    labels = [];
  }

  function label(text, position, colour, { action, detail } = {}) {
    const element = node(action || detail?.length ? 'button' : 'span', 'line-space-label', text);
    if (element.tagName === 'BUTTON') {
      element.type = 'button';
      if (action) element.addEventListener('click', action);
      if (detail?.length) {
        const contents = node('span', 'line-space-popover');
        for (const item of detail) contents.append(node('span', '', item));
        const toggle = () => {
          contents.hidden = !contents.hidden;
          element.setAttribute('aria-expanded', String(!contents.hidden));
        };
        contents.hidden = true;
        element.setAttribute('aria-expanded', 'false');
        element.append(contents);
        element.addEventListener('click', toggle);
        element.addEventListener('keydown', (event) => {
          if (event.key === 'Escape' && !contents.hidden) toggle();
        });
      }
    }
    element.style.setProperty('--space-tone', colour);
    labelHost.append(element);
    labels.push({ element, anchor: new THREE.Vector3(...position) });
  }

  function updateLabels() {
    for (const { element, anchor } of labels) {
      projection.copy(anchor).project(camera);
      const x = (projection.x + 1) * width / 2;
      const y = (1 - projection.y) * height / 2;
      const visible = Math.abs(projection.z) < 1 && x >= 0 && x <= width && y >= 0 && y <= height && !animation;
      element.hidden = !visible;
      if (visible) {
        element.style.left = `${Math.round(x)}px`;
        element.style.top = `${Math.round(y)}px`;
      }
    }
  }

  function updateTrialLabel() {
    const trial = trialPointer && activeView === 'overview' && !animation
      ? pickTrial(map.layout.trial_stars, camera, width, height, ...trialPointer) : null;
    trialLabel.hidden = !trial?.title;
    if (trialLabel.hidden) return;
    const characters = Array.from(trial.title);
    trialLabel.textContent = characters.length > 26 ? `${characters.slice(0, 26).join('')}…` : trial.title;
    projection.fromArray(trial.pos).project(camera);
    const inset = Math.min(width / 2, 140);
    trialLabel.style.left = `${THREE.MathUtils.clamp((projection.x + 1) * width / 2, inset, width - inset)}px`;
    trialLabel.style.top = `${Math.max(14, (1 - projection.y) * height / 2 - 17)}px`;
  }

  function clusterName(group) {
    return isUnassessed(grouping, group.key) ? UNASSESSED_LABEL : group.label;
  }

  function overviewLabels() {
    clearLabels();
    for (const group of map.layout.clusters) {
      const [x, y, z] = group.centre;
      label(clusterName(group), [x, y - group.radius * 0.93, z], PATIENT_COLOURS[group.colour_index],
        { action: () => void navigateCluster(group.key) });
    }
    for (const dept of map.layout.doctor_clusters) {
      const [x, y, z] = dept.centre;
      label(dept.label, [x, y + 8, z], DOCTOR_COLOURS[dept.colour_index]);
    }
    const [x, y, z] = map.layout.frontier_band.centre;
    label('前沿进展', [x, y - 8, z], FRONTIER_COLOUR);
  }

  function clusterLabels() {
    clearLabels();
    if (!map.detail.visible) return;
    const rows = map.visibleRows();
    if (!rows.ids.length) {
      label(clusterName(map.layout.clusters[currentGroup]), map.layout.clusters[currentGroup].centre,
        PATIENT_COLOURS[currentGroup]);
      return;
    }
    const candidates = new Set();
    const stride = Math.max(1, Math.floor(rows.ids.length / 8));
    for (let i = Math.floor(stride / 2); i < rows.ids.length && candidates.size < 8; i += stride) candidates.add(i);
    const preferred = person?.patient ?? ZHOU;
    const preferredIndex = rows.ids.indexOf(Number(preferred.slice(1)));
    if (preferredIndex !== -1) {
      candidates.delete(preferredIndex);
      label(preferred, rows.positions.subarray(preferredIndex * 3, preferredIndex * 3 + 3), '#e5f3ff',
        { action: () => void flyTo(preferred) });
    }
    for (const i of candidates) {
      const id = patientLabel(rows.ids[i]);
      label(id, rows.positions.subarray(i * 3, i * 3 + 3), PATIENT_COLOURS[currentGroup],
        { action: () => void flyTo(id) });
    }
  }

  function orbitLabels() {
    clearLabels();
    const absolute = (pos) => Array.from(pos, (value, axis) => value + orbit.root.position.getComponent(axis));
    for (const { label: name, pos, detail } of orbit.sectionLabels) label(name, absolute(pos), '#abcaed', { detail });
    label('做到了', absolute(orbit.ideal.achieved), '#78f1ce');
    label('还没做到', absolute(orbit.ideal.pending), '#d5a6f8');
    label('每圈一周', absolute([22, 19, 0]), '#9bb4d1');
  }

  function caption() {
    let text = '';
    if (activeView === 'cluster') text = [clusterName(map.layout.clusters[currentGroup]), hoverId].filter(Boolean).join(' · ');
    if (activeView === 'orbit') text = [person.alias, person.patient, '个人轨道'].filter(Boolean).join(' · ');
    if (selection.textContent !== text) selection.textContent = text;
  }

  function setSummary(frames) {
    const rows = [];
    const sets = training?.pfmt_sets_per_day;
    const trainingTitle = sets === 3 ? '每天练满三组' : `每天练 ${sets} 组`;
    for (const [key, title] of [['current', '按当前情况'], ['training', trainingTitle]]) {
      const frame = frames[key];
      if (!frame) continue;
      let text = '路径生成中';
      if (frame.summary) {
        text = frame.meta.start.pads == null ? '资料不足'
          : frame.conclusion == null ? `${frame.meta.weeks} 周内未达中位目标`
            : `约第 ${frame.conclusion} 周做到`;
      }
      rows.push(`${title} · 估计 · ${text}`);
    }
    if (summary.textContent !== rows.join('\n')) summary.textContent = rows.join('\n');
  }

  function paint() {
    if (capture || paused || contextLost || signal.aborted || frameId !== undefined) return;
    clearTimeout(frameTimer);
    frameId = requestAnimationFrame(draw);
  }

  function advanceFrame(time) {
    if (paused || contextLost || signal.aborted || !animation) return;
    const progress = flight.update(time);
    camera.lookAt(controls.target);
    if (activeView === 'cluster') map.show('cluster', currentGroup, map.pages.length ? progress : 0);
    if (progress === 1) {
      const completed = animation;
      animation = null;
      controls.enabled = !roaming;
      controls.update();
      completed(true);
    }
  }

  function draw(time) {
    frameId = undefined;
    const delta = Math.min(160, time - (lastFrame ?? time - 16));
    lastFrame = time;
    const flying = Boolean(animation);
    advanceFrame(time);
    renderFrame(time, delta, flying);
  }

  function renderFrame(now, delta, fast = Boolean(animation)) {
    if (capture && contextLost) throw new Error('Capture WebGL context lost');
    if (paused || contextLost || signal.aborted) return;
    let active = false;
    camera.updateMatrixWorld();
    motion.expire(now);
    if (orbit?.root.visible) {
      const frames = orbit.forecast(forecast, now);
      const live = orbit.live(motion, now);
      active = orbit.nodes(motion, now) || live;
      if (orbit.nodesKey !== orbitLabelSource) {
        orbitLabelSource = orbit.nodesKey;
        orbitLabels();
      }
      fast ||= Boolean(frames.current?.active || frames.training?.active || orbit.links.size);
      setSummary(frames);
    } else if (map) {
      active = map.update(motion, now, delta, { person, peers, group: currentGroup, camera });
      fast ||= (map.overview.visible && motion.flows.size > 0) || map.links.size > 0 || map.flash.entry.object.visible;
      if (detailLabelsDirty && activeView === 'cluster') {
        detailLabelsDirty = false;
        clusterLabels();
      }
    }
    caption();
    updateLabels();
    updateTrialLabel();
    renderer.render(scene, camera);
    stats.points = renderer.info.render.points;
    if (capture) return;
    frames += 1;
    sampleAt ??= now;
    const elapsed = now - sampleAt;
    if (elapsed >= 1000) {
      stats.fps = Math.round(frames * 1000 / elapsed);
      frames = 0;
      sampleAt = now;
    }
    const delay = fast ? (tier === 'software' ? 22 : 0) : active ? 75 : 500;
    if (delay) frameTimer = setTimeout(paint, delay);
    else paint();
  }

  function travel(pose) {
    animation?.(false);
    if (!capture && window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      camera.position.copy(pose.position);
      controls.target.copy(pose.target);
      controls.update();
      paint();
      return Promise.resolve(true);
    }
    controls.enabled = false;
    flight.start(pose, now());
    paint();
    return new Promise((resolve) => { animation = resolve; });
  }

  function updateView() {
    stats.mode = paused ? '2d' : activeView;
    emit('view', { view: activeView, group: currentGroup, patient: orbit?.person.patient, mode: grouping });
  }

  function clearOrbit() {
    cancelForecastRefresh?.();
    for (const controller of activeForecasts.values()) controller.abort();
    activeForecasts.clear();
    orbitRefresh?.abort();
    orbit?.dispose();
    orbit = undefined;
    forecast = undefined;
    training = null;
    scenarioId = undefined;
    orbitLabelSource = undefined;
    summary.textContent = '';
  }

  function action(inTour) {
    if (!inTour) roaming?.abort();
    currentAction?.abort();
    if (animation) {
      animation(false);
      animation = null;
      controls.enabled = !roaming;
    }
    currentAction = new AbortController();
    return currentAction.signal;
  }

  async function loadMap(mode, requestSignal) {
    const layout = await source.layout(mode, requestSignal);
    const [patients, doctors] = await Promise.all([
      source.overview(mode, layout.clusters.length, requestSignal),
      source.doctors(layout.doctor_clusters.length, requestSignal),
    ]);
    if (requestSignal.aborted || signal.aborted) return false;
    const next = new MapScene(scene, layout, patients, doctors, tier, unit);
    map?.dispose();
    map = next;
    map.highlightTrial(selectedTrial);
    picker = pickRows = null;
    grouping = mode;
    return true;
  }

  function subscribe(after) {
    connection?.();
    const generation = ++streamGeneration;
    connection = source.subscribe({
      after,
      batch: (batch) => {
        if (generation !== streamGeneration || signal.aborted || batch.seq <= motion.seq) return;
        const effects = motion.batch(batch, now());
        if (orbit) {
          const update = effects.findLast(({ type, patient }) => type === 'forecast' && patient === person.patient);
          if (update) {
            syncScenario();
            cancelForecastRefresh?.();
            const refresh = () => void refreshForecast();
            if (capture) cancelForecastRefresh = capture.after(100, refresh);
            else {
              const timer = setTimeout(refresh, 100);
              cancelForecastRefresh = () => clearTimeout(timer);
            }
          }
          if (batch.events?.some((event) => motion.patient(event) === person.patient &&
              ['patient.visit', 'patient.medication', 'doctor.adjust', 'xiaoyin.task_done',
                'xiaoyin.memory_add', 'xiaoyin.memory_forget', 'trial.match_result'].includes(event.kind))) {
            void track(refreshOrbit());
          }
        }
        emit('batch', batch);
        paint();
      },
      reset: () => { if (generation === streamGeneration) void track(recoverStream()); },
      status: (connected) => { if (generation === streamGeneration) emit('status', { connected }); },
    });
  }

  async function recoverStream() {
    connection?.();
    streamGeneration += 1;
    try {
      const snapshot = await source.snapshot(signal);
      if (signal.aborted) return;
      motion.reset(snapshot);
      map.resetBeaconFlags();
      subscribe(snapshot.seq);
      if (orbit) {
        syncScenario();
        void track(refreshOrbit());
        void refreshForecast();
      }
      paint();
    } catch (error) {
      report(error, '实时连接中断，正在重新同步。');
      if (!signal.aborted) resetRetry = setTimeout(() => void recoverStream(), 2500);
    }
  }

  const ready = (async () => {
    try {
      const snapshot = await source.snapshot(signal);
      if (signal.aborted) return false;
      motion.reset(snapshot);
      if (!(await loadMap(grouping, signal))) return false;
      subscribe(snapshot.seq);
      overviewLabels();
      updateView();
      setNotice(tier === 'software' ? '软件渲染 · 已降低分辨率' : '');
      paint();
      return true;
    } catch (error) {
      report(error, '无法载入星图。');
      return false;
    }
  })();

  async function showOverview(requestSignal) {
    if (requestSignal.aborted) return false;
    clearOrbit();
    currentGroup = undefined;
    hoverId = undefined;
    trialPointer = undefined;
    activeView = 'overview';
    map.clearDetail();
    picker = pickRows = null;
    map.show('overview');
    overviewLabels();
    controls.minDistance = 0;
    controls.maxDistance = Infinity;
    controls.enableZoom = false;
    updateView();
    return travel(overviewPose());
  }

  async function showCluster(group, requestSignal) {
    const cluster = map.layout.clusters[group];
    if (!cluster || requestSignal.aborted) return false;
    clearOrbit();
    map.clearDetail();
    picker = null;
    clearLabels();
    hoverId = '';
    currentGroup = group;
    activeView = 'cluster';
    detailLabelsDirty = true;
    map.show('cluster', group, 0);
    updateView();
    const localMap = map;
    let first;
    const firstPage = new Promise((resolve) => { first = resolve; });
    const loading = track((async () => {
      try {
        for await (const page of source.cluster(grouping, group, localMap.layout.clusters.length, requestSignal)) {
          if (requestSignal.aborted || map !== localMap) break;
          localMap.addPage(group, page);
          picker = null;
          if (!animation && activeView === 'cluster' && currentGroup === group) localMap.show('cluster', group, 1);
          detailLabelsDirty = true;
          paint();
          first(true);
        }
        first(false);
      } catch (error) {
        first(false);
        if (!requestSignal.aborted) report(error, '患者星点载入中断。');
      }
    })());
    const target = new THREE.Vector3(...cluster.centre);
    const offset = Math.max(cluster.radius * 1.54, 9) * Math.max(1, 0.67 / camera.aspect);
    controls.minDistance = 0;
    controls.maxDistance = Infinity;
    controls.enableZoom = true;
    const [flew, loaded] = await Promise.all([travel({
      target,
      position: target.clone().add(new THREE.Vector3(0.08 * offset, 0.04 * offset, offset)),
    }), firstPage]);
    if (flew && loaded && !requestSignal.aborted) {
      controls.minDistance = cluster.radius * 0.54;
      controls.maxDistance = Math.max(cluster.radius * 3.4, offset);
      map.show('cluster', group, 1);
      detailLabelsDirty = true;
      paint();
      return { loading };
    }
    return false;
  }

  async function navigateCluster(group) {
    const requestSignal = action(false);
    if (!(await ready) || requestSignal.aborted || paused) return false;
    return Boolean(await showCluster(group, requestSignal));
  }

  async function readForecast(key, scenario) {
    if (!orbit) return false;
    const localForecast = forecast;
    const patient = person.patient;
    activeForecasts.get(key)?.abort();
    const controller = new AbortController();
    activeForecasts.set(key, controller);
    localForecast.begin(key);
    paint();
    try {
      for await (const line of source.predict(patient, scenario, controller.signal)) {
        if (controller.signal.aborted || localForecast !== forecast) return false;
        localForecast.push(key, line, now());
        emit('forecast', { patient, scenario, line });
        paint();
      }
      if (!localForecast.streams.get(key)?.done) throw new Error('Incomplete forecast');
      return true;
    } catch (error) {
      if (!controller.signal.aborted) report(error, '推演暂时无法载入。');
      return false;
    } finally {
      if (activeForecasts.get(key) === controller) activeForecasts.delete(key);
    }
  }

  async function refreshForecast() {
    if (!orbit) return false;
    const pending = [track(readForecast('current', null))];
    if (training) pending.push(track(readForecast('training', training)));
    return (await Promise.all(pending)).every(Boolean);
  }

  function syncScenario() {
    const latest = motion.scenarios.get(person.patient);
    if (!latest || latest.id === scenarioId) return;
    scenarioId = latest.id;
    training = latest.scenario;
    emit('comparison', { scenario: training });
  }

  async function readOrbit(patient, requestSignal) {
    try {
      return await source.orbit(patient, requestSignal);
    } catch (error) {
      if (requestSignal.aborted) throw error;
      return { unavailable: true };
    }
  }

  async function refreshOrbit() {
    if (!orbit) return;
    const localOrbit = orbit;
    orbitRefresh?.abort();
    orbitRefresh = new AbortController();
    const requestSignal = orbitRefresh.signal;
    try {
      const [card, rows] = await Promise.all([
        source.patient(person.patient, requestSignal), readOrbit(person.patient, requestSignal),
      ]);
      if (orbit !== localOrbit || requestSignal.aborted) return;
      person = card;
      orbit.person = card;
      orbit.orbit = rows;
      emit('patient', { patient: card.patient, card, orbit: rows });
      paint();
    } catch (error) {
      if (!requestSignal.aborted) report(error, '个人轨道更新中断。');
    }
  }

  async function findPerson(id, requestSignal) {
    try {
      return await track(source.patient(id, requestSignal));
    } catch (error) {
      if (!requestSignal.aborted) report(error, '无法读取该患者。');
      return null;
    }
  }

  async function showOrbit(card, carried, requestSignal) {
    if (requestSignal.aborted) return false;
    const id = card.patient;
    try {
      const rows = await track(readOrbit(id, requestSignal));
      if (requestSignal.aborted) return false;
      const group = map.layout.clusters[currentGroup];
      let anchor = map.locate(id);
      if (!anchor && carried) {
        await carried.loading;
        if (requestSignal.aborted) return false;
        anchor = map.locate(id);
      }
      const position = anchor ?? group.centre;
      const target = new THREE.Vector3(...position);
      clearOrbit();
      clearLabels();
      orbit = new OrbitScene(scene, position, card, rows, unit, tier);
      person = card;
      peers = [];
      forecast = new ForecastMotion();
      motion.seedBeacons(id, card.beacons ?? []);
      controls.enableZoom = false;
      controls.minDistance = 0;
      controls.maxDistance = Infinity;
      map.trace(person, peers, motion);
      const pose = orbitPose(target);
      orbit.root.visible = true;
      map.show('orbit', currentGroup);
      activeView = 'orbit';
      updateView();
      syncScenario();
      emit('patient', { patient: id, card, orbit: rows });
      void refreshForecast();
      void track(Promise.allSettled((rows.peers ?? []).slice(0, 12)
        .map((peer) => source.patient(peer.patient, requestSignal))).then((results) => {
        if (!requestSignal.aborted && person?.patient === id) {
          peers = results.filter((result) => result.status === 'fulfilled').map((result) => result.value);
        }
      }));
      const ok = await travel(pose);
      if (ok && !requestSignal.aborted) paint();
      return ok && !requestSignal.aborted;
    } catch (error) {
      if (!requestSignal.aborted) report(error, '无法载入个人轨道。');
      return false;
    }
  }

  async function flyTo(id) {
    if (!/^P\d{6}$/.test(id)) return false;
    const requestSignal = action(false);
    if (!(await ready) || requestSignal.aborted || paused) return false;
    const card = await findPerson(id, requestSignal);
    if (!card || requestSignal.aborted) return false;
    const group = groupFor(map.layout, card.state);
    const alreadyInside = activeView === 'cluster' && currentGroup === group;
    const carried = alreadyInside ? null : await showCluster(group, requestSignal);
    if (!alreadyInside && !carried) return false;
    return showOrbit(card, carried, requestSignal);
  }

  async function setMode(mode) {
    if (mode === '2d' || mode === '3d') {
      if (mode === '3d' && contextLost) return false;
      paused = mode === '2d';
      host.hidden = paused;
      updateView();
      if (paused) {
        roaming?.abort();
        currentAction?.abort();
        animation?.(false);
        animation = null;
        controls.enabled = true;
        clearTimeout(frameTimer);
        if (frameId !== undefined) cancelAnimationFrame(frameId);
        frameId = undefined;
        stats.fps = stats.points = 0;
      } else {
        resize();
        if (activeView === 'cluster' && currentAction?.signal.aborted) return navigateCluster(currentGroup);
      }
      return true;
    }
    if (mode !== 'overview' && mode !== 'back' && !MODES.includes(mode)) return false;
    const requestSignal = action(false);
    if (!(await ready) || requestSignal.aborted || paused) return false;
    if (mode === 'back' && activeView === 'orbit') return Boolean(await showCluster(currentGroup, requestSignal));
    if (MODES.includes(mode) && mode !== grouping) {
      try {
        if (!(await track(loadMap(mode, requestSignal)))) return false;
      } catch (error) {
        if (!requestSignal.aborted) report(error, '无法切换分组。');
        return false;
      }
    }
    return showOverview(requestSignal);
  }

  async function compareTraining(enabled = true) {
    if (!orbit) return false;
    training = enabled ? { pfmt_sets_per_day: 3 } : null;
    emit('comparison', { scenario: training });
    if (enabled) return track(readForecast('training', training));
    activeForecasts.get('training')?.abort();
    forecast.streams.delete('training');
    paint();
    return true;
  }

  function highlightTrial(trial) {
    selectedTrial = trial;
    map?.highlightTrial(trial);
    if (trial && activeView !== 'overview') return setMode('overview');
    paint();
  }

  function orbitPose(target = orbit.root.position.clone(), side = 0) {
    const distance = Math.max(114, 108 / Math.max(0.16, camera.aspect));
    return { target, position: target.clone().add(new THREE.Vector3(side, -5, distance)) };
  }

  async function tour() {
    roaming?.abort();
    const controller = new AbortController();
    const requestSignal = action(true);
    roaming = controller;
    tourStatus = 'running';
    tourStop = null;
    controller.signal.addEventListener('abort', () => {
      if (roaming === controller) currentAction?.abort();
    }, { once: true });
    let card;
    let carried;
    let completed = true;
    try {
      if (!(await ready) || paused || requestSignal.aborted) return false;
      controls.enabled = false;
      await runTour(async (stop) => {
        if (requestSignal.aborted) return;
        tourStop = stop;
        emit('tour', { stop, running: true });
        if (stop === 'overview' || stop === 'return') completed = await showOverview(requestSignal);
        if (stop === 'cluster') {
          card = await findPerson(options.tourPatient ?? ZHOU, requestSignal);
          carried = card && await showCluster(groupFor(map.layout, card.state), requestSignal);
          completed = Boolean(carried);
        }
        if (stop === 'orbit') completed = await showOrbit(card, carried, requestSignal);
        if (stop === 'forecast') void refreshForecast();
        if (stop === 'memory' || stop === 'frontier' || stop === 'trial') {
          const section = stop === 'memory' ? orbit.sectionAnchor('memory')
            : stop === 'trial' ? orbit.sectionAnchor('trials') : [-28, -15, 0];
          const target = new THREE.Vector3(...section).multiplyScalar(0.19).add(orbit.root.position);
          completed = await travel(orbitPose(target, section[0] * 0.22));
          if (!completed || requestSignal.aborted) return;
          const time = now();
          if (stop === 'memory') {
            const last = motion.memory(person.patient, orbit.orbit.memory ?? []).at(-1);
            if (last) orbit.memoryFocus = { id: last.line_id ?? last.id, at: time };
          }
          if (stop === 'frontier' && !motion.spotlight('frontier', time, person.patient)) {
            const effect = motion.recent.get('frontier');
            if (!effect?.patient) motion.spotlight('frontier', time);
          }
          if (stop === 'trial' && !motion.spotlight('trial:result', time, person.patient)) {
            motion.spotlight('trial:scan', time);
          }
        }
        if (!completed) controller.abort();
        paint();
      }, capture?.wait, requestSignal);
      const success = completed && !requestSignal.aborted;
      if (roaming === controller && success) tourStatus = 'complete';
      return success;
    } finally {
      if (roaming === controller) {
        roaming = null;
        if (tourStatus === 'running') tourStatus = 'failed';
        tourStop = null;
        controls.enabled = !animation;
        emit('tour', { stop: null, running: false });
      }
    }
  }

  function screenPoint(event) {
    const bounds = canvas.getBoundingClientRect();
    return [event.clientX - bounds.left, event.clientY - bounds.top];
  }

  function pickPatient(x, y) {
    if (!map.detail.visible) return '';
    if (!picker) {
      map.updateDetail(camera);
      pickRows = map.visibleRows();
      picker = new ScreenPicker(pickRows.positions);
      picker.rebuild(camera, scene.matrixWorld, width, height);
    }
    const index = picker.pick(x, y);
    return index < 0 ? '' : patientLabel(pickRows.ids[index]);
  }

  canvas.addEventListener('pointerdown', (event) => {
    trialPointer = undefined;
    gesture.start(event.pointerId, ...screenPoint(event));
    paint();
  }, { signal });
  canvas.addEventListener('pointermove', (event) => {
    const [x, y] = screenPoint(event);
    gesture.move(event.pointerId, x, y);
    if (!map || animation || event.buttons || roaming) return;
    if (activeView === 'overview') {
      trialPointer = [x, y];
      paint();
      return;
    }
    if (activeView !== 'cluster') return;
    hoverId = pickPatient(x, y);
    canvas.style.cursor = hoverId ? 'pointer' : '';
    paint();
  }, { signal });
  canvas.addEventListener('pointerleave', () => {
    hoverId = '';
    trialPointer = undefined;
    canvas.style.cursor = '';
    paint();
  }, { signal });
  canvas.addEventListener('pointercancel', () => gesture.cancel(), { signal });
  canvas.addEventListener('pointerup', (event) => {
    const [x, y] = screenPoint(event);
    if (!gesture.end(event.pointerId, x, y) || animation || roaming || !map) return;
    if (activeView === 'cluster') {
      const id = pickPatient(x, y);
      if (id) void flyTo(id);
    } else if (activeView === 'overview') {
      pointerNdc.set(2 * x / width - 1, 1 - 2 * y / height);
      raycaster.setFromCamera(pointerNdc, camera);
      let best = null;
      let closest = Infinity;
      for (const group of map.layout.clusters) {
        sphere.center.fromArray(group.centre);
        sphere.radius = group.radius;
        const point = raycaster.ray.intersectSphere(sphere, mapPoint);
        if (!point) continue;
        const distance = camera.position.distanceToSquared(point);
        if (distance < closest) {
          closest = distance;
          best = group.key;
        }
      }
      if (best !== null) void navigateCluster(best);
    }
  }, { signal });
  controls.addEventListener('change', () => {
    picker = null;
    paint();
  });
  canvas.addEventListener('webglcontextlost', (event) => {
    event.preventDefault();
    contextLost = true;
    currentAction?.abort();
    roaming?.abort();
    animation?.(false);
    animation = null;
    stats.mode = '2d';
    stats.fps = stats.points = 0;
    report(new Error('WebGL context lost'), '3D 连接中断，请使用平面模式或刷新。');
    emit('contextlost');
  }, { signal });
  const observer = new ResizeObserver(resize);
  observer.observe(host);
  resize();

  function dispose() {
    if (signal.aborted) return;
    lifetime.abort();
    currentAction?.abort();
    roaming?.abort();
    animation?.(false);
    clearTimeout(frameTimer);
    clearTimeout(resetRetry);
    if (frameId !== undefined) cancelAnimationFrame(frameId);
    connection?.();
    observer.disconnect();
    controls.dispose();
    clearOrbit();
    map?.dispose();
    renderer.dispose();
    renderer.forceContextLoss();
    host.remove();
    if (window.__lineStats === stats) window.__lineStats = { fps: 0, points: 0, mode: '2d' };
  }

  const captureState = () => ({
    mode: '3d', view: activeView, grouping, group: currentGroup ?? null,
    patient: person?.patient ?? null, tour: tourStatus, tourStop,
    camera: camera.position.toArray(), target: controls.target.toArray(),
    flying: Boolean(animation), seq: motion.seq, points: stats.points,
    flows: motion.flows.size, effects: motion.effects.length,
  });
  return { ready, on, setMode, flyTo, tour, compareTraining, highlightTrial, dispose,
    advanceFrame, renderFrame, captureState };
}
