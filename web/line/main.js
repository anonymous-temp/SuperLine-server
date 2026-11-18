/** Line 星图 view coordinator. The optional V2 mount consumes the same live source. */
import { detectFlatMode, mountSpatialView } from './capability.js';
import { getJson } from './data/api.js';
import { fetchCluster, fetchDoctors, fetchFlatPatients, fetchLayout, fetchOverview } from './data/population.js';
import { streamPredict } from './data/predict.js';
import { LineStore } from './data/store.js';
import { LiveConnection } from './data/stream.js';
import { FlatCanvas } from './flat/canvas.js';
import { Panels } from './panels.js';

const capability = detectFlatMode();
const store = new LineStore();
const pageUrl = new URL(location.href);
const entryToken = pageUrl.searchParams.get('k');
const live = new LiveConnection(store, {
  snapshotUrl: entryToken ? `/api/v1/snapshot?k=${encodeURIComponent(entryToken)}` : '/api/v1/snapshot',
  onAuthenticated() {
    if (!pageUrl.searchParams.has('k')) return;
    pageUrl.searchParams.delete('k');
    history.replaceState(history.state, '', pageUrl);
  },
});

// V2 source: state is the latest LineStore state; on() uses store event envelopes.
// Layout, star, patient and forecast reads use the same-origin operator session.
const source = {
  store,
  get state() { return store.state; },
  on: store.on.bind(store),
  fetchLayout, fetchOverview, fetchCluster, fetchDoctors, streamPredict,
  fetchPatient: (id, options) => getJson(`/api/v1/patients/${encodeURIComponent(id)}`, options),
  fetchOrbit: (id, options) => getJson(`/api/v1/patients/${encodeURIComponent(id)}/orbit`, options),
};

const spaceMount = document.getElementById('space-mount');
const spaceButton = document.getElementById('view-space');
const flatButton = document.getElementById('view-flat');
const tourButton = document.getElementById('tour-button');
const modeBadge = document.getElementById('mode-badge');
const stageStatus = document.getElementById('population-badge');
const flatCanvas = new FlatCanvas({
  canvas: document.getElementById('flat-canvas'),
  onSelect: (id) => selectPatient(id),
});
const number = new Intl.NumberFormat('zh-CN');

let mode = 'level';
let space = null;
let initialized = false;
let switching = false;
let unavailable = capability.flat;
let spacesUnsubscribe;
let tourTimer = null;
let tourIndex = 0;
let toastTimer;
let layoutTimer;
let layoutRequest;
let layoutDirty = false;
let refreshAfter = 0;
let doctors;
let lastDay = '';
let beacons;
let nextAttentionRead = 0;

const panels = new Panels(store, {
  onSelect: selectPatient,
  onGroup: changeGroup,
  onError: showToast,
  fetchPatient: source.fetchPatient,
});

function showToast(message) {
  const toast = document.getElementById('toast');
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 3500);
}

function updateView() {
  flatCanvas.canvas.hidden = Boolean(space);
  spaceMount.hidden = !space;
  spaceButton.disabled = unavailable || switching;
  flatButton.disabled = switching;
  for (const [button, active] of [[spaceButton, Boolean(space)], [flatButton, !space]]) {
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', String(active));
  }
  modeBadge.textContent = space ? '星图模式' : capability.reason === 'software' ? '平面模式 · 软件渲染' : '平面模式';
  if (space) flatCanvas.stop();
  else {
    flatCanvas.resize();
    flatCanvas.start();
  }
  updateStageStatus();
}

function updateStageStatus() {
  const { totals } = store.state;
  if (space) {
    stageStatus.textContent = `患者 ${number.format(totals.patients)} · 医生 ${number.format(totals.doctors)}`;
  } else if (!doctors) {
    stageStatus.textContent = '正在装载人群';
  } else {
    const doctorLabel = doctors.count === totals.doctors ? '医生' : '医生代表点';
    stageStatus.textContent = `患者点 ${number.format(flatCanvas.patients.count)} · ${doctorLabel} ${number.format(doctors.count)}`;
  }
}

function stopTour() {
  clearInterval(tourTimer);
  tourTimer = null;
  tourButton.textContent = '一键巡游';
  tourButton.classList.remove('active');
  tourButton.setAttribute('aria-pressed', 'false');
}

function flatView() {
  stopTour();
  if (typeof spacesUnsubscribe === 'function') spacesUnsubscribe();
  spacesUnsubscribe = null;
  try {
    space?.dispose?.();
  } finally {
    space = null;
    spaceMount.replaceChildren();
    updateView();
    if (initialized) scheduleLayout(0);
  }
}

async function spatialView() {
  if (space || unavailable || switching || !initialized) return;
  switching = true;
  updateView();
  stopTour();
  spaceMount.hidden = false;
  spaceMount.style.visibility = 'hidden';
  space = await mountSpatialView(spaceMount, source, {
    mode,
    onSelect: selectFromSpace,
    onError() { unavailable = true; if (space) flatView(); },
  });
  spaceMount.style.visibility = '';
  switching = false;
  if (!space || unavailable) {
    unavailable = true;
    flatView();
    return;
  }
  spacesUnsubscribe = space.on?.('select', selectFromSpace);
  layoutRequest?.abort();
  clearTimeout(layoutTimer);
  layoutTimer = null;
  updateView();
  if (panels.selected) space.flyTo?.(panels.selected);
}

function selectFromSpace(event) {
  const id = typeof event === 'string' ? event : event?.patientId ?? event?.patient ?? event?.id;
  if (/^P\d{6}$/.test(id)) selectPatient(id, false);
}

function selectPatient(id, fly = true) {
  flatCanvas.select(id);
  if (id && panels.selected !== id) panels.showPerson(id);
  if (id && fly) space?.flyTo?.(id);
}

function scheduleLayout(delay) {
  layoutDirty = true;
  if (!initialized || space || layoutRequest || layoutTimer != null) return;
  layoutTimer = setTimeout(() => {
    layoutTimer = null;
    loadFlatLayout(mode);
  }, delay);
}

async function loadFlatLayout(nextMode) {
  const request = new AbortController();
  layoutRequest?.abort();
  layoutRequest = request;
  layoutDirty = false;
  const options = { signal: request.signal };
  const previousMode = flatCanvas.mode;
  try {
    const [layout, doctorStars] = await Promise.all([fetchLayout(nextMode, options), doctors || fetchDoctors(options)]);
    const patients = await fetchFlatPatients(nextMode, layout, options);
    if (request.signal.aborted) return;
    if (patients.count !== store.state.totals.patients) throw new Error('Incomplete patient layout');
    doctors = doctorStars;
    if (flatCanvas.mode !== nextMode || !flatCanvas.reconcilePatients(patients, layout)) {
      flatCanvas.setData({ patients, doctors, layout, mode: nextMode });
    }
    flatCanvas.setBeacons(store.state.beacons);
    updateStageStatus();
  } catch {
    if (request.signal.aborted) return;
    if (flatCanvas.patients.count && mode === nextMode && nextMode !== previousMode) {
      mode = previousMode;
      markGroup();
    }
    layoutDirty = true;
    stageStatus.textContent = '人群布局同步中，正在重试';
  } finally {
    if (layoutRequest === request) {
      layoutRequest = null;
      refreshAfter = performance.now() + 6000;
      if (layoutDirty) scheduleLayout(6000);
    }
  }
}

function markGroup() {
  document.querySelectorAll('[data-mode]').forEach((button) => {
    const active = button.dataset.mode === mode;
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', String(active));
  });
  panels.buildLegend(mode);
}

async function changeGroup(nextMode) {
  if (nextMode === mode || switching) return;
  mode = nextMode;
  markGroup();
  if (space) {
    try {
      await space.setMode(mode);
    } catch {
      flatView();
    }
  } else if (initialized) {
    clearTimeout(layoutTimer);
    layoutTimer = null;
    loadFlatLayout(mode);
  }
}

async function refreshAttention() {
  if (performance.now() < nextAttentionRead) return;
  nextAttentionRead = performance.now() + 12_000;
  const expected = store.state.beacons;
  try {
    const result = await getJson('/api/v1/attention');
    store.replaceAttention(result.beacons, expected);
  } catch {
    // Keep the last known attention list; the next stream update can retry.
  }
}

store.on('change', ({ type, batch, state }) => {
  const fresh = !initialized;
  initialized = true;
  if (type === 'snapshot') {
    flatCanvas.rings = [];
    flatCanvas.flows = [];
    if (fresh && !unavailable) spatialView();
    scheduleLayout(switching ? 350 : 0);
  } else if (type === 'batch' && !space) {
    const events = batch.events || [];
    const flows = batch.flows || [];
    flatCanvas.addEvents(events, !layoutRequest && flatCanvas.mode === mode);
    flatCanvas.setFlows(flows, state.levels);
    const migrations = flows.reduce((total, [, , count]) => total + count, 0);
    const sampled = events.filter(({ level }) => level).length;
    const layoutChanged = (mode === 'since_surgery' && lastDay !== state.day)
      || (mode === 'regimen' && (batch.dropped || events.some(({ kind }) => kind === 'patient.medication')))
      || (mode === 'stage' && (batch.dropped || Object.hasOwn(batch.counts || {}, 'point_147')))
      || events.some(({ kind }) => kind === 'trial.prescreen');
    if (layoutChanged || (mode === 'level' && (migrations > sampled || (layoutRequest && migrations)))) {
      scheduleLayout(Math.max(2000, refreshAfter - performance.now()));
    }
  }
  if (type === 'batch' && batch.dropped) refreshAttention();
  if (beacons !== state.beacons) {
    beacons = state.beacons;
    flatCanvas.setBeacons(beacons);
  }
  lastDay = state.day;
});

flatButton.addEventListener('click', () => { if (space) flatView(); });
spaceButton.addEventListener('click', spatialView);
tourButton.addEventListener('click', () => {
  if (space) {
    space.tour();
    return;
  }
  if (tourTimer != null) {
    stopTour();
    return;
  }
  const visit = () => {
    const patients = [...new Set(store.state.beacons.slice(0, 200).map(({ patient }) => patient))];
    selectPatient(patients.length ? patients[tourIndex++ % patients.length] : 'P000043');
  };
  visit();
  tourTimer = setInterval(visit, 4500);
  tourButton.textContent = '停止巡游';
  tourButton.classList.add('active');
  tourButton.setAttribute('aria-pressed', 'true');
});

window.addEventListener('pagehide', ({ persisted }) => {
  if (persisted) return;
  clearTimeout(layoutTimer);
  layoutRequest?.abort();
  stopTour();
  live.stop();
  panels.destroy();
  flatCanvas.destroy();
  space?.dispose?.();
});

markGroup();
updateView();
live.start();
