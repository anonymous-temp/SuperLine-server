/**
 * 记忆星环: one patient's memory, live.
 *
 * Live: the page reads `/m/api/memory-map`, listens to `/m/api/memory-map/stream` (this patient's events from the
 * server's bus) and reads again; what is new is born on the ring, what was just recalled gets a spark.
 *
 * `?capture=1` stops the real clock. A recording drives `window.__ring`:
 *   ready()            the first document is drawn
 *   step(ms)           that many milliseconds of the scene's clock, one frame
 *   replay({seconds})  growth over the patient's history
 *   event(e)           one thing happening:
 *                        {type:'hold'|'arrive', ids?:[], report?:'latest'|id, memory?:'latest'|id}
 *                        {type:'add', nodes:[], edges:[], events:[]}
 *                        {type:'recall', id}
 *                        {type:'spin', degPerSecond}
 */
import { asHistory, birthOrder, freshSignals, latestReport, merge, reportGroup, ringSpec, timeOf, without } from './memory-ring.js';
import { Panels, parts } from './panels.js';
import { RingScene } from './ring-scene.js';

const pageUrl = new URL(location.href);
const capture = pageUrl.searchParams.get('capture') === '1';
const patient = pageUrl.searchParams.get('patient');
const REFRESH_MS = 20_000;
const SYNC_TRIES = 8;

// The page response set the credential's cookie; keep tokens out of the address bar.
if (pageUrl.searchParams.has('k') || pageUrl.searchParams.has('t')) {
  pageUrl.searchParams.delete('k');
  pageUrl.searchParams.delete('t');
  history.replaceState(history.state, '', pageUrl);
}
if (capture) document.documentElement.classList.add('capture');

const byId = (id) => document.getElementById(id);
const app = byId('app');
const host = byId('ring');
const dateBox = byId('replay-date');
const tip = byId('tip');
const status = byId('status');

let served = null;
let injected = { nodes: [], edges: [], events: [] };
const held = new Set();
const pending = new Set();
let readAt = 0;
let scene = null;

const panels = new Panels(
  { who: byId('who'), legend: byId('legend'), heat: byId('heat'), log: byId('log'), figures: byId('figures') },
  { onToggle: (hidden) => scene.setHidden(hidden) },
);

/** The document as it stands: what was read, what a recording added, without what it holds back. */
function view() {
  return without(merge(served, injected), held);
}

function now() {
  const elapsed = capture ? (scene?.time ?? 0) * 1000 : performance.now() - readAt;
  return (timeOf(served?.now) ?? Date.now()) + elapsed;
}

/** The ring takes every cell; the panels take a new cell when its spark has landed. */
function draw({ born = [], gap } = {}) {
  const doc = view();
  for (const id of born) pending.add(id);
  scene.setData(ringSpec(doc, { now: now() }), { born, gap });
  scene.setHidden(panels.hidden);
  panels.render(without(doc, pending), now());
  describeTitle(doc);
}

let landedQueued = false;
function onBorn(id) {
  if (!pending.delete(id) || landedQueued) return;
  landedQueued = true;
  queueMicrotask(() => {
    landedQueued = false;
    if (!scene.replaying) panels.render(without(view(), pending), now());
  });
}

function describeTitle(doc) {
  host.setAttribute('aria-label', `记忆星环：SuperLine 记得的 ${doc.you}，共 ${doc.nodes.length} 项。同样的内容在旁边的列表里。`);
}

/** The ring is centred in the room the panels leave. */
function fitFrame() {
  const box = app.getBoundingClientRect();
  const rect = (id) => {
    const node = byId(id);
    return node && getComputedStyle(node).display !== 'none' ? node.getBoundingClientRect() : null;
  };
  const layout = getComputedStyle(app).getPropertyValue('--layout').trim();
  const head = rect('head');
  const figures = rect('figures');
  const legend = rect('legend');
  const side = rect('side');
  let frame = { left: 0, right: 0, top: 0, bottom: 0 };
  if (layout === 'wide') {
    frame = {
      left: legend ? legend.right - box.left : 0, right: side ? box.right - side.left : 0,
      top: 28, bottom: figures ? box.bottom - figures.top : 0,
    };
  } else if (layout === 'square') {
    const above = Math.max(head?.bottom ?? 0, legend?.bottom ?? 0) - box.top;
    const below = box.bottom - Math.min(side?.top ?? box.bottom, figures?.top ?? box.bottom);
    frame = { left: 12, right: 12, top: above, bottom: below };
  }
  scene.setFrame(frame);
}

async function read({ sync = false } = {}) {
  const query = new URLSearchParams();
  if (patient) query.set('patient', patient);
  if (sync) query.set('sync', '1');
  const response = await fetch(`/m/api/memory-map?${query}`, { credentials: 'same-origin', cache: 'no-store' });
  if (!response.ok) throw Object.assign(new Error('read failed'), { status: response.status });
  return response.json();
}

/** The first document: while the memory platform is still being read, wait a little for it. */
async function first() {
  let doc = await read({ sync: true });
  for (let tries = 0; doc.syncing && tries < SYNC_TRIES; tries += 1) {
    await new Promise((resolve) => setTimeout(resolve, 1500));
    doc = await read();
  }
  return doc;
}

let reading = null;
let again = false;
async function refresh(options) {
  if (reading) { again = true; return reading; }
  reading = (async () => {
    try {
      const next = await read(options);
      // A pull that has not finished may hold fewer lines than the one before it: keep what is drawn until it has.
      if (next.syncing && served && next.nodes.length < served.nodes.length) return;
      const signals = freshSignals(served, next);
      const changed = JSON.stringify([served.nodes, served.edges, served.events]) !== JSON.stringify([next.nodes, next.edges, next.events]);
      served = next;
      readAt = performance.now();
      if (changed) draw({ born: signals.born });
      for (const id of signals.recalled) scene.pulse(id);
      status.hidden = true;
    } catch (error) {
      status.textContent = error.status === 401 ? '页面过期了，回 SuperLine 再点开。' : '连接中断，正在重连';
      status.hidden = false;
    }
  })();
  await reading;
  reading = null;
  if (again) { again = false; await refresh(); }
}

function listen() {
  let timer = null;
  const soon = () => {
    clearTimeout(timer);
    timer = setTimeout(() => refresh(), 600);
  };
  const query = new URLSearchParams();
  if (patient) query.set('patient', patient);
  const source = new EventSource(`/m/api/memory-map/stream?${query}`, { withCredentials: true });
  let opened = false;
  source.addEventListener('change', soon);
  source.onopen = () => {
    // After a reconnect, read what was missed.
    if (opened) soon();
    opened = true;
    status.hidden = true;
  };
  source.onerror = () => { status.textContent = '连接中断，正在重连'; status.hidden = false; };
  let polls = 0;
  setInterval(() => {
    if (document.hidden) return;
    polls += 1;
    // Every third read also asks the memory platform, for what was written elsewhere.
    refresh({ sync: polls % 3 === 0 });
  }, REFRESH_MS);
}

function showDate(at) {
  if (at === null) { dateBox.hidden = true; return; }
  const { year, month, day } = parts(at);
  dateBox.textContent = `${year}.${month}.${day}`;
  dateBox.hidden = false;
}

function replay({ seconds = 12 } = {}) {
  let shownCount = -1;
  panels.settle();
  const full = view();
  const started = scene.replay({
    to: now(), seconds,
    onDate: (cutoff) => {
      showDate(cutoff);
      const later = full.nodes.filter((node) => (timeOf(node.at) ?? 0) > cutoff).map((node) => node.id);
      if (full.nodes.length - later.length !== shownCount) {
        shownCount = full.nodes.length - later.length;
        panels.render(asHistory(without(full, later)), cutoff, { history: true });
      }
    },
    onEnd: () => {
      app.classList.remove('replaying');
      showDate(null);
      byId('replay').textContent = '回放成长';
      panels.settle();
      panels.render(view(), now());
    },
  });
  if (started) {
    app.classList.add('replaying');
    byId('replay').textContent = '停止回放';
  }
  return started;
}

/** The ids a hold or an arrival names. */
function named(event) {
  const doc = merge(served, injected);
  const ids = [...(event.ids ?? [])];
  if (event.report) {
    const report = event.report === 'latest' ? latestReport(doc) : event.report;
    if (report) ids.push(...reportGroup(doc, report));
  }
  if (event.memory) {
    const memory = event.memory === 'latest'
      ? doc.nodes.filter((node) => node.type === 'memory' && node.state !== 'replaced')
        .sort((a, b) => (timeOf(b.at) ?? 0) - (timeOf(a.at) ?? 0))[0]?.id
      : event.memory;
    if (memory) ids.push(memory);
  }
  return ids;
}

function inject(event) {
  if (event.type === 'hold') {
    for (const id of named(event)) held.add(id);
    panels.settle();
    draw();
  } else if (event.type === 'arrive') {
    const ids = named(event).filter((id) => held.delete(id));
    draw({ born: birthOrder(merge(served, injected), ids), gap: event.gap });
    return ids;
  } else if (event.type === 'add') {
    const at = new Date(now()).toISOString();
    const known = new Set(merge(served, injected).nodes.map((node) => node.id));
    const add = {
      nodes: (event.nodes ?? []).map((node) => ({ at, recordedAt: at, state: 'current', weight: 0.8, freshness: 1, type: 'memory', ...node })),
      edges: event.edges ?? [],
      events: event.events ?? (event.nodes ?? []).map((node) => ({ id: `injected:${node.id}`, at, change: 'created', ref: node.id, text: node.label, group: node.group })),
    };
    injected = merge(injected, add);
    const born = add.nodes.map((node) => node.id).filter((id) => !known.has(id));
    draw({ born: birthOrder(merge(served, injected), born), gap: event.gap });
    return born;
  } else if (event.type === 'recall') {
    scene.pulse(event.id);
  } else if (event.type === 'spin') {
    scene.setSpin((Number(event.degPerSecond) || 0) * (Math.PI / 180));
  }
  return [];
}

function hover(hit, x, y) {
  let title = '';
  let facts = '';
  if (hit?.kind === 'cell') {
    const node = view().nodes.find((item) => item.id === hit.id);
    if (node) {
      title = node.label;
      const segment = served.segments.find((item) => item.id === node.group);
      const observed = node.at?.slice(0, node.observedPrecision === 'month' ? 7 : 10);
      facts = [segment?.label, observed, node.state === 'replaced' ? '已改写' : node.state === 'check' ? '待确认' : '', node.description].filter(Boolean).join(' · ');
    }
  } else if (hit?.kind === 'segment') {
    title = served.segments.find((item) => item.id === hit.id)?.label ?? '';
  }
  tip.hidden = !title;
  if (!title) return;
  tip.replaceChildren(Object.assign(document.createElement('div'), { textContent: title }), Object.assign(document.createElement('small'), { textContent: facts }));
  tip.style.transform = `translate(${Math.round(Math.min(x + 14, innerWidth - 320))}px, ${Math.round(y + 14)}px)`;
}

/**
 * A phone whose WebGL is a software rasteriser (an emulator's SwiftShader, Mesa llvmpipe) can crash inside the
 * shader compiler, and Android's WebView takes the whole app down with it. Asking for a context compiles nothing,
 * so the renderer name is read first and the ring is not drawn there. Capture runs in headless Chromium and skips this.
 */
export function softwareRenderer(canvas = document.createElement('canvas')) {
  const gl = canvas.getContext('webgl2') || canvas.getContext('webgl');
  if (!gl) return true;
  const info = gl.getExtension('WEBGL_debug_renderer_info');
  const renderer = String(info ? gl.getParameter(info.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER));
  gl.getExtension('WEBGL_lose_context')?.loseContext();
  return /swiftshader|llvmpipe|softpipe|software rasterizer/i.test(renderer);
}

async function start() {
  if (!capture && softwareRenderer()) throw Object.assign(new Error('software WebGL'), { status: 'gl' });
  served = await first();
  readAt = performance.now();
  scene = new RingScene(host, { onHover: hover, onBorn }, { manual: capture });
  draw();
  await document.fonts?.ready;
  fitFrame();
  new ResizeObserver(() => fitFrame()).observe(app);

  let moving = true;
  byId('replay').addEventListener('click', () => {
    if (scene.replaying) scene.stopReplay();
    else { moving = true; byId('pause').textContent = '暂停'; scene.setMoving(true); replay(); }
  });
  byId('pause').addEventListener('click', () => {
    moving = !moving;
    byId('pause').textContent = moving ? '暂停' : '继续';
    scene.setMoving(moving);
  });
  byId('full').addEventListener('click', () => {
    if (document.fullscreenElement) void document.exitFullscreen();
    else void app.requestFullscreen?.();
  });
  if (!capture) listen();
}

const ready = start().catch((error) => {
  status.textContent = error.status === 401 ? '页面过期了，回 SuperLine 再点开。'
    : error.status === 'gl' ? '这台手机的图形能力画不了记忆星环，记忆清单在「我的记忆」里。' : '记忆星环这会儿打不开。';
  status.hidden = false;
  throw error;
});

if (capture) {
  const step = async (ms) => {
    if (!Number.isFinite(ms) || ms < 0) throw new RangeError('Invalid frame duration');
    await ready;
    scene.step(ms / 1000);
    panels.tick(now());
  };
  const state = () => ({ ready: Boolean(scene), timeMs: (scene?.time ?? 0) * 1000, replaying: Boolean(scene?.replaying), busy: Boolean(scene?.busy), nodes: served ? view().nodes.length : 0 });
  window.__ring = {
    ready: async () => { await ready; await step(0); },
    step,
    replay: (options) => replay(options),
    event: (event) => inject(event),
    state,
    document: () => (served ? view() : null),
  };
  // The same shape `scripts/capture_line.py` drives.
  window.__lineCapture = { ready: window.__ring.ready, step, state };
}
