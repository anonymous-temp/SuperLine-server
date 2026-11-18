/** View coordinator and public mount surface for the spatial work package. */
import { detectFlatMode } from './capability.js';
import { getJson, postJson } from './data/api.js';
import { fetchStars } from './data/binary.js';
import { LineStore } from './data/store.js';
import { LiveConnection } from './data/stream.js';
import { FlatCanvas } from './flat/canvas.js';
import { Panels } from './panels.js';

const capability = detectFlatMode();
const store = new LineStore();
const flatCanvas = new FlatCanvas({ canvas: document.getElementById('flat-canvas'), onSelect: selectPatient });
const live = new LiveConnection(store);
let mode = 'level';
let flat = capability.flat;
let toastTimer;
let tourTimer = null;
let tourIndex = 0;
let loadingLayout = false;

const panels = new Panels(store, {
  onSelect: selectPatient,
  onClock: () => live.refresh(),
  onGroup: changeGroup,
  onError: showToast,
});

function showToast(message) {
  const toast = document.getElementById('toast');
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 2800);
}

function updateView() {
  document.getElementById('flat-canvas').hidden = !flat;
  document.getElementById('space-mount').hidden = flat;
  document.getElementById('view-flat').classList.toggle('active', flat);
  document.getElementById('view-space').classList.toggle('active', !flat);
  document.getElementById('mode-badge').textContent = flat
    ? (capability.reason === 'software' ? '平面模式 · 软件渲染' : '平面模式') : '星图模式';
  if (flat) {
    flatCanvas.start();
    requestAnimationFrame(() => flatCanvas.resize());
  }
}

function setFlat(value) {
  if (!value && (capability.flat || !globalThis.LineSpace?.mount)) {
    showToast(capability.flat ? '当前设备未检测到可用的显卡加速，已使用平面模式' : '三维视图尚未接入');
    return;
  }
  flat = value;
  updateView();
}

async function loadLayout(nextMode = mode) {
  if (loadingLayout) return;
  loadingLayout = true;
  document.querySelectorAll('[data-mode]').forEach((button) => { button.disabled = true; });
  try {
    const query = encodeURIComponent(nextMode);
    const [layout, patients, doctors] = await Promise.all([
      getJson(`/api/v1/layout?mode=${query}`),
      fetchStars(`/api/v1/stars/overview.bin?mode=${query}`),
      fetchStars('/api/v1/doctors/overview.bin', { prefix: 'D' }),
    ]);
    mode = nextMode;
    flatCanvas.setData({ patients, doctors, layout });
    document.getElementById('population-badge').textContent = `患者 ${new Intl.NumberFormat('zh-CN').format(store.state.totals.patients)} · 医生 ${new Intl.NumberFormat('zh-CN').format(store.state.totals.doctors)}`;
    document.querySelectorAll('[data-mode]').forEach((button) => button.classList.toggle('active', button.dataset.mode === mode));
    globalThis.dispatchEvent(new CustomEvent('line:layout', { detail: { layout, patients, doctors, mode } }));
  } catch {
    showToast('人群布局暂时不可用，正在等待重试');
  } finally {
    loadingLayout = false;
    document.querySelectorAll('[data-mode]').forEach((button) => { button.disabled = false; });
  }
}

function changeGroup(nextMode, button) {
  if (nextMode === mode || loadingLayout) return;
  button.disabled = true;
  loadLayout(nextMode);
}

function selectPatient(patient) {
  flatCanvas.select(patient);
  if (patient && panels.selected !== patient) panels.showPerson(patient);
  globalThis.dispatchEvent(new CustomEvent('line:select', { detail: { patient } }));
}

store.on('change', ({ type, batch }) => {
  if (type === 'batch') {
    flatCanvas.addEvents(batch.events);
    flatCanvas.setFlows(batch.flows);
  } else {
    flatCanvas.rings = [];
    flatCanvas.setFlows([]);
  }
  document.getElementById('population-badge').textContent = `患者 ${new Intl.NumberFormat('zh-CN').format(store.state.totals.patients)} · 医生 ${new Intl.NumberFormat('zh-CN').format(store.state.totals.doctors)}`;
});

document.getElementById('view-flat').addEventListener('click', () => setFlat(true));
document.getElementById('view-space').addEventListener('click', () => setFlat(false));
document.getElementById('tour-button').addEventListener('click', () => {
  const button = document.getElementById('tour-button');
  if (tourTimer) {
    clearInterval(tourTimer);
    tourTimer = null;
    button.classList.remove('active');
    button.textContent = '一键巡游';
    return;
  }
  button.classList.add('active');
  button.textContent = '停止巡游';
  const visit = () => {
    const beacons = store.state.beacons;
    const patient = beacons.length ? beacons[tourIndex % beacons.length].patient : 'P000043';
    tourIndex += 1;
    selectPatient(patient);
  };
  visit();
  tourTimer = setInterval(visit, 4500);
});

globalThis.Line = { store, flatCanvas, live, capability, selectPatient, loadLayout };
globalThis.dispatchEvent(new CustomEvent('line:ready', { detail: { store, mount: document.getElementById('space-mount') } }));
if (globalThis.LineSpace?.mount && !capability.flat) {
  globalThis.LineSpace.mount(document.getElementById('space-mount'), { store });
} else {
  flat = true;
}

updateView();
await live.start();
await loadLayout();
