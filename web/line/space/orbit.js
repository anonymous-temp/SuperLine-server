import * as THREE from '../../vendor/three/three.module.min.js';
import { achieved, firstGoalWeek } from './forecast.js';
import { FRONTIER_COLOUR, MovingStars, randomUnit, removeObject, starLayer, stroke, TRIAL_COLOUR } from './graphics.js';

const RADIUS = 26;
const GOAL_ANGLE = Math.PI * 0.77;
const PENDING_ANGLE = -Math.PI * 0.57;
const ARC = Math.PI * 0.45;
const BLUE = '#79cfff';
const GREEN = '#78f1ce';
const AMBER = '#ffc98d';
const PINK = '#f3a3d6';
export const FORK_KEYS = ['current', 'fork0', 'fork1'];
export const STRAND_COLOURS = { current: BLUE, fork0: AMBER, fork1: PINK };
const FORK_SHAPE = { current: [-0.08, 0.64], fork0: [0.08, -0.78], fork1: [0.2, -0.15] };

/** Map an outcome value onto [0, 1] with the display range the disease spec gives (log or linear). */
export function normaliser(meta) {
  const display = meta?.disease?.outcome?.display;
  const clamp = (v) => Math.max(0, Math.min(1, v));
  if (!display) return (value) => (value == null ? null : clamp(value / 8));
  if (display.log) {
    const lo = Math.log(display.lo);
    const hi = Math.log(display.hi);
    return (value) => (value == null ? null : clamp((Math.log(Math.max(value, display.lo)) - lo) / (hi - lo)));
  }
  return (value) => (value == null ? null : clamp((value - display.lo) / (display.hi - display.lo)));
}

const SECTIONS = [
  ['memory', '记忆', '#b9a4ff'], ['doctors', '医生', '#95c3fa'], ['drugs', '药物', '#7fe4dc'],
  ['bookings', '预约', '#ebcda2'], ['peers', '同伴', '#c3d8ff'], ['trials', '临床试验', TRIAL_COLOUR],
];
const MEMORY_CATEGORIES = { about: '关于我', habit: '我的习惯', doing: '我在办的事' };
const TRIAL_FITS = { eligible: '初筛符合', uncertain: '初筛待核对', ineligible: '初筛不符合' };
const TRIAL_RESULTS = { eligible: '匹配符合', uncertain: '匹配待核对', ineligible: '匹配不符合' };

function polar(radius, angle, depth = 0) {
  return [radius * Math.cos(angle), radius * Math.sin(angle), depth];
}

function arc(parent, radius, start, end, colour, alpha, depth = 0) {
  const points = Array.from({ length: 65 }, (_, i) =>
    new THREE.Vector3(...polar(radius, start + (end - start) * i / 64, depth)));
  return stroke(parent, points, colour, alpha);
}

function originPoint(level) {
  if (level == null) return new THREE.Vector3();
  const scaled = level * 8;
  return new THREE.Vector3(0, (scaled - 2) * 0.82, Math.min(4, scaled * 0.65));
}

function pathPoints(path, hit, index, weeks, key, norm, startLevel, kind) {
  const reached = firstGoalWeek(path, hit);
  const angle = achieved(kind, reached) ? GOAL_ANGLE : PENDING_ANGLE;
  const week = reached ?? weeks;
  const location = (Math.max(1, week) - 1) / Math.max(1, weeks - 1);
  const jitter = randomUnit(index + 431) - 0.5;
  const spread = reached === null ? jitter * 0.77 : (location - 0.5) * 0.98 + jitter * 0.11;
  const [offset, turn] = FORK_SHAPE[key] ?? FORK_SHAPE.current;
  const end = angle + spread * ARC + offset;
  const twist = turn + jitter * 1.1;
  const start = originPoint(startLevel);
  const points = [start];
  let last = norm(path[0]) ?? startLevel ?? 0;
  for (let i = 1; i <= weeks; i += 1) {
    last = norm(path[i]) ?? last;
    const fraction = i / weeks;
    const padShift = Math.tanh((last - (startLevel ?? 0)) * 4) * 0.61;
    const bend = Math.sin(fraction * Math.PI);
    const a = end + bend * (padShift + twist);
    const z = (1 - fraction) * start.z + bend * (last * 8 * 0.34 + jitter * 4);
    const point = new THREE.Vector3(...polar(RADIUS * fraction, a, z));
    point.y += (1 - fraction) ** 3 * start.y;
    points.push(point);
  }
  return points;
}

function startLevel(origin, norm, path) {
  return norm(origin?.value ?? origin?.pads ?? path?.[0]);
}

function bundle(root, stream, key, origin, old = false) {
  const { paths, meta, hits } = stream;
  const { weeks } = meta;
  const norm = normaliser(meta);
  const kind = meta.disease?.goal?.kind ?? 'reach';
  const positions = [];
  const steps = [];
  const offsets = [0];
  const strand = STRAND_COLOURS[key] ?? BLUE;
  const endpoints = [];
  const endIds = [];
  const colours = [];

  paths.forEach((path, index) => {
    if ((path[0] != null || hits?.length) && (!old || index % 44 === 0)) {
      const points = pathPoints(path, hits?.[index], index, weeks, key, norm, startLevel(origin, norm, path), kind);
      const tint = new THREE.Color(old ? '#ccccde' : strand);
      for (let i = 1; i < points.length; i += 1) {
        if (old && i % 2 === 0) continue;
        positions.push(...points[i - 1], ...points[i]);
        steps.push(i, i);
        colours.push(tint.r, tint.g, tint.b, tint.r, tint.g, tint.b);
      }
      endpoints.push(points.at(-1).toArray());
      endIds.push(index);
    }
    offsets.push(positions.length / 3);
  });
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute('position', new THREE.Float32BufferAttribute(positions, 3));
  geometry.setAttribute('color', new THREE.Float32BufferAttribute(colours, 3));
  geometry.setAttribute('week', new THREE.Float32BufferAttribute(steps, 1));
  const material = new THREE.ShaderMaterial({
    vertexColors: true,
    uniforms: { alpha: { value: old ? 0.19 : 0.042 }, visibleWeek: { value: weeks } },
    vertexShader: `
      attribute float week;
      varying float vWeek;
      varying vec3 vColour;
      void main() {
        vWeek = week;
        vColour = color;
        gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.);
      }
    `,
    fragmentShader: `
      uniform float alpha;
      uniform float visibleWeek;
      varying float vWeek;
      varying vec3 vColour;
      void main() {
        if (vWeek > visibleWeek) discard;
        gl_FragColor = vec4(vColour, alpha);
        #include <colorspace_fragment>
      }
    `,
    transparent: true, depthWrite: false, blending: THREE.AdditiveBlending,
  });
  const lines = new THREE.LineSegments(geometry, material);
  root.add(lines);
  return { lines, offsets, endpoints, endIds };
}

function finishBundle(root, stream, key, origin) {
  const { paths, hits, meta } = stream;
  const weeks = meta.weeks;
  const norm = normaliser(meta);
  const kind = meta.disease?.goal?.kind ?? 'reach';
  const median = stream.summary?.quantiles?.p50;
  if (median?.[0] == null && !hits?.length) return;
  const start = startLevel(origin, norm, median);
  for (const won of [true, false]) {
    const members = paths.map((path, index) => [path, index])
      .filter(([path, index]) => achieved(kind, firstGoalWeek(path, hits?.[index])) === won);
    if (!members.length) continue;
    const points = Array.from({ length: weeks + 1 }, () => new THREE.Vector3());
    members.forEach(([path, index]) => {
      const line = pathPoints(path, hits?.[index], index, weeks, key, norm, start, kind);
      points.forEach((p, i) => p.add(line[i]));
    });
    points.forEach((p) => p.multiplyScalar(1 / members.length));
    stroke(root, new THREE.CatmullRomCurve3(points).getPoints(72), STRAND_COLOURS[key] ?? BLUE,
      Math.min(0.72, 0.2 + 0.52 * members.length / paths.length));
  }
}

function itemLabel(category, row) {
  switch (category) {
    case 'memory': return [MEMORY_CATEGORIES[row.category] || '记忆', row.created_at?.slice(0, 10),
      row.created_at ? null : row.text_preview].filter(Boolean).join(' · ');
    case 'doctors': return [row.dept, row.name || row.id].filter(Boolean).join(' · ');
    case 'drugs': return row.name;
    case 'bookings': return [row.date, row.time, row.dept].filter(Boolean).join(' ');
    case 'peers': return row.patient;
    case 'trials': {
      const verdict = row.verdict ?? (row.status?.startsWith('match_') ? row.status.slice(6) : null);
      return [row.title ?? row.label ?? row.trial_id, TRIAL_RESULTS[verdict] ?? TRIAL_FITS[row.fit]]
        .filter(Boolean).join(' · ');
    }
    default: return '';
  }
}

export class OrbitScene {
  constructor(scene, anchor, person, orbit, unit, tier) {
    this.root = new THREE.Group();
    this.root.position.fromArray(anchor);
    scene.add(this.root);
    this.root.visible = false;
    this.details = new THREE.Group();
    this.effects = new THREE.Group();
    this.branches = new THREE.Group();
    this.root.add(this.details, this.effects, this.branches);
    this.person = person;
    this.orbit = orbit;
    this.unit = unit;
    this.tier = tier;
    this.views = new Map();
    this.center = starLayer(this.root, new Float32Array(3), [77], '#f7fffc',
      { opacity: 1.6, size: 2.7, maxSize: 15, feather: 2.6 }, unit);
    this.pulse = starLayer(this.root, new Float32Array(3), [85], '#fe9f7a',
      { opacity: 0.7, size: 4.8, maxSize: 23, feather: 2.6 }, unit);
    this.spark = new MovingStars(this.effects, 20, '#fff8eb', { opacity: 1.4, size: 3, maxSize: 12 }, unit);
    this.ideal = {
      achieved: polar(RADIUS * 1.08, GOAL_ANGLE),
      pending: polar(RADIUS * 1.08, PENDING_ANGLE),
    };
    this.rings = new THREE.Group();
    this.root.add(this.rings);
    this.setRings(16, 1);
    arc(this.root, RADIUS, GOAL_ANGLE - ARC * 0.49, GOAL_ANGLE + ARC * 0.49, GREEN, 0.86);
    arc(this.root, RADIUS, PENDING_ANGLE - ARC * 0.49, PENDING_ANGLE + ARC * 0.49, '#d5a6f8', 0.76);
    this.links = new Map();
  }

  setRings(weeks, step = 1) {
    if (this.weeks === weeks && this.ringStep === step) return;
    this.weeks = weeks;
    this.ringStep = step;
    for (const old of [...this.rings.children]) removeObject(old);
    for (let week = step; week <= weeks; week += step) {
      arc(this.rings, RADIUS * week / weeks, 0, 2 * Math.PI, '#84a3cf',
        week % (step * 4) === 0 ? 0.35 : 0.13, -0.3);
    }
  }

  sectionAnchor(category) {
    const index = SECTIONS.findIndex(([key]) => key === category);
    return polar(RADIUS * 1.27, 0.89 - index * Math.PI / 3, 0.2);
  }

  nodes(motion, now) {
    const patient = this.person.patient;
    const trials = new Map((this.orbit.trials ?? []).map((row) => [row.trial_id, row]));
    for (const [id, result] of motion.trials.get(patient) ?? []) {
      trials.set(id, { ...trials.get(id), ...result, trial_id: id });
    }
    const rows = { ...this.orbit, memory: motion.memory(patient, this.orbit.memory ?? []), trials: [...trials.values()] };
    const pulses = new Map(motion.effects.filter((effect) => effect.patient === patient && effect.type === 'memory:add')
      .map(({ event, at }) => [event.data.line_id, at]));
    if (this.memoryFocus) pulses.set(this.memoryFocus.id, this.memoryFocus.at);
    const forgotten = motion.effects.filter((e) => e.patient === patient && e.type === 'memory:forget');
    const key = JSON.stringify([rows, forgotten.map(({ event }) => event.id)]);
    if (key !== this.nodesKey) {
      this.nodesKey = key;
      for (const old of [...this.details.children]) removeObject(old);
      this.sectionLabels = [];
      this.nodeStars = [];
      SECTIONS.forEach(([category, label, colour], index) => {
        const angle = 0.89 - index * Math.PI / 3;
        const unavailable = this.orbit.unavailable_fields?.includes(category) || !Array.isArray(this.orbit[category]);
        const list = unavailable ? [] : rows[category];
        const ghosts = category === 'memory' ? forgotten.map(({ event, at, until }) => ({
          ...event.data, forgottenAt: at, until,
        })) : [];
        arc(this.details, RADIUS * 1.13, angle - 0.37, angle + 0.37, colour, list.length ? 0.47 : 0.17, 0.2);
        const anchor = this.sectionAnchor(category);
        const detail = list.map((row) => itemLabel(category, row)).filter(Boolean);
        this.sectionLabels.push({
          label: unavailable ? `${label} · 暂时取不到` : label,
          pos: anchor,
          detail: unavailable || detail.length ? detail : ['暂无记录'],
        });
        let entries = [...list, ...ghosts];
        if (category === 'memory') {
          const featured = entries.filter((row) => row.forgottenAt != null || row.addedAt != null);
          entries = [...entries.filter((row) => !featured.includes(row)), ...featured];
        }
        entries.slice(-9).forEach((row, i, visible) => {
          const memoryId = row.line_id ?? row.id;
          const seed = category === 'memory' && memoryId
            ? [...memoryId].reduce((n, char) => Math.imul(n, 31) + char.charCodeAt(0), 0) : null;
          const phase = angle + (seed == null ? (i - (visible.length - 1) / 2) * 0.075
            : (randomUnit(seed) - 0.5) * 0.62);
          const pos = polar(RADIUS * (1.12 + (seed == null ? i % 2 : randomUnit(seed + 11)) * 0.028), phase, 0.45);
          const star = starLayer(this.details, new Float32Array(pos), [77 + i], colour,
            { opacity: 0.94, size: 1.8, maxSize: 10, feather: 2.6 }, this.unit);
          this.nodeStars.push({ row, star });
        });
      });
    }
    let active = false;
    for (const { row, star } of this.nodeStars) {
      let opacity = 0.96;
      if (row.forgottenAt != null) {
        opacity *= Math.max(0, (row.until - now) / (row.until - row.forgottenAt));
        active = true;
      } else {
        const addedAt = pulses.get(row.line_id ?? row.id) ?? row.addedAt;
        if (addedAt != null && now - addedAt < 2050) {
          opacity += 1.1 * Math.exp(-(now - addedAt) / 550);
          active = true;
        }
      }
      star.object.material.uniforms.opacity.value = opacity;
    }
    return active;
  }

  forecast(model, now) {
    const origin = model.origin();
    const meta = model.meta();
    this.meta = meta ?? this.meta;
    const weeks = meta?.weeks ?? this.weeks;
    this.setRings(weeks, meta?.disease?.horizon?.ring_weeks ?? 1);
    const norm = normaliser(meta);
    const originValue = origin?.value ?? origin?.pads;
    this.center.object.position.copy(originPoint(norm(originValue)));
    this.pulse.object.position.copy(this.center.object.position);
    const frames = {};
    for (const key of [...FORK_KEYS, 'previous']) {
      const old = key === 'previous';
      const frame = old ? model.previous : model.frame(key, now);
      const view = this.views.get(key);
      if (!frame?.meta || !frame.version) {
        if (view) {
          removeObject(view.root);
          this.views.delete(key);
        }
        if (frame) frames[key] = frame;
        continue;
      }
      let next = view;
      if (!view || frame.paths !== view.paths || frame.version !== view.version || originValue !== view.origin) {
        if (view) removeObject(view.root);
        const root = new THREE.Group();
        this.branches.add(root);
        const layers = bundle(root, frame, old ? 'current' : key, old ? frame.meta.start : origin, old);
        const dots = old ? null : new MovingStars(root, frame.meta.n, key === 'current' ? GREEN : STRAND_COLOURS[key],
          { opacity: 0.45, size: 0.57, maxSize: 3 }, this.unit);
        next = { ...layers, root, version: frame.version, paths: frame.paths, origin: originValue, dots };
        this.views.set(key, next);
      }
      if (old) {
        const growth = frames.current?.progress ?? 0;
        next.lines.material.uniforms.alpha.value = 0.22 * (1 - growth * 0.52);
        continue;
      }
      frames[key] = frame;
      next.lines.geometry.setDrawRange(0, next.offsets[frame.visible]);
      next.lines.material.uniforms.visibleWeek.value = frame.weeks;
      next.lines.material.uniforms.alpha.value = 0.055 - 0.027 * frame.progress;
      if (frame.weeks === frame.meta.weeks && next.pointCount !== frame.visible) {
        next.dots.update(next.endpoints.filter((_, index) => next.endIds[index] < frame.visible));
        next.pointCount = frame.visible;
      }
      if (!next.finished && frame.progress === 1 && frame.summary) {
        next.finished = true;
        finishBundle(next.root, frame, key, origin);
      }
    }
    return frames;
  }

  live(motion, now) {
    const patient = this.person.patient;
    this.pulse.object.visible = motion.beacon(patient, this.person.beacons?.length > 0);
    this.pulse.object.material.uniforms.opacity.value = 0.62 + 0.46 * Math.sin(now / 225);
    const flashes = [];
    const active = new Set();
    for (const effect of motion.effects) {
      if (effect.patient && effect.patient !== patient) continue;
      if (effect.type === 'flash' && effect.patient === patient && now - effect.at < 480) {
        flashes.push(this.center.object.position.toArray());
      }
      if (!['frontier', 'trial:scan', 'trial:result', 'visit'].includes(effect.type)) continue;
      if (active.size === 14) break;
      active.add(effect);
      let line = this.links.get(effect);
      if (!line) {
        const frontier = effect.type === 'frontier';
        const visit = effect.type === 'visit';
        const scan = effect.type === 'trial:scan';
        const from = frontier ? polar(RADIUS * 1.52, -2.66) : this.sectionAnchor(visit ? 'doctors' : 'trials');
        const end = effect.patient ? this.center.object.position.clone() : new THREE.Vector3(...polar(RADIUS * 0.88, -2.4));
        const curve = new THREE.QuadraticBezierCurve3(new THREE.Vector3(...from),
          new THREE.Vector3(from[0] * 0.7 + 3, from[1] * 0.66 - 4, 7), end);
        const dash = scan || (effect.type === 'trial:result' && effect.event.data?.verdict !== 'eligible');
        line = stroke(this.effects, curve.getPoints(42), frontier ? FRONTIER_COLOUR : visit ? BLUE : TRIAL_COLOUR,
          scan ? 0.25 : 0.89, dash);
        this.links.set(effect, line);
      }
      line.geometry.setDrawRange(0, Math.min(43, 2 + Math.floor((now - effect.at) / 15)));
      line.material.opacity = (effect.type === 'trial:scan' ? 0.3 : 0.89) * Math.min(1, (effect.until - now) / 720);
    }
    for (const [effect, line] of this.links) if (!active.has(effect)) {
      removeObject(line);
      this.links.delete(effect);
    }
    this.spark.update(flashes);
    return this.pulse.object.visible || flashes.length || active.size;
  }

  dispose() {
    removeObject(this.root);
  }
}
