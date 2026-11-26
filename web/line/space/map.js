import * as THREE from '../../vendor/three/three.module.min.js';
import { isUnassessed } from '../data/population.js';
import { patientPosition } from '../flat/canvas.js';
import { patientLabel } from './binary.js';
import { levelTrail } from './motion.js';
import { clusterColour, curveBetween, fade, FRONTIER_COLOUR, DOCTOR_COLOURS, MovingStars,
  randomUnit, removeObject, ribbonLayer, starLayer, stroke, TRIAL_COLOUR } from './graphics.js';

export const levelGroup = (level) => level == null || level === -1 ? 5 : level;

function indexOf(ids, number) {
  let low = 0;
  let high = ids.length;
  while (low < high) {
    const mid = (low + high) >>> 1;
    if (ids[mid] < number) low = mid + 1;
    else high = mid;
  }
  return ids[low] === number ? low : -1;
}

export function groupFor(layout, state) {
  // The server names a person's cluster under every grouping; the rest is a fallback for older cards.
  const known = state.groups?.[layout.mode];
  if (Number.isInteger(known) && layout.clusters[known]) return known;
  const last = layout.clusters.length - 1;
  switch (layout.mode) {
    case 'stage': return ['I', 'II', 'III', 'IV'].indexOf(state.stage) === -1
      ? last : ['I', 'II', 'III', 'IV'].indexOf(state.stage);
    case 'regimen': {
      const group = layout.clusters.find(({ label }) => label === state.regimen);
      return group?.key ?? last;
    }
    case 'since_surgery': {
      const months = state.months_since_surgery;
      return months == null ? last : [3, 6, 12].filter((bound) => months >= bound).length;
    }
    default: return levelGroup(state.level);
  }
}

const centreVector = (cluster) => new THREE.Vector3(...cluster.centre);
const pointAt = (rows, index) => rows.positions.subarray(index * 3, index * 3 + 3);
const UNASSESSED_COLOUR = '#555960';
const mutedStars = { opacity: 0.105, blending: THREE.NormalBlending };

function cloud(parent, rows, cluster, colour, style, unit) {
  const root = new THREE.Group();
  root.position.fromArray(cluster.centre);
  parent.add(root);
  const positions = rows.positions.map((value, index) => value - cluster.centre[index % 3]);
  const points = starLayer(root, positions, rows.ids, colour, style, unit);
  return { root, points, scale: 1, cluster };
}

function frontierGeometry(root, band, tier, unit) {
  const [cx, cy, cz] = band.centre;
  const path = Array.from({ length: 9 }, (_, i) => {
    const t = i / 8;
    return new THREE.Vector3(cx + (2 * t - 1) * band.radius, cy + 8 * Math.sin(t * Math.PI), cz + 10 * (t - 0.5));
  });
  const curve = new THREE.CatmullRomCurve3(path);
  ribbonLayer(root, curve, band.width * 0.6, FRONTIER_COLOUR, 0.28, 72);
  if (tier === 'hardware') ribbonLayer(root, curve, band.width * 1.4, FRONTIER_COLOUR, 0.1, 72);
  const n = tier === 'hardware' ? 740 : 240;
  const positions = new Float32Array(n * 3);
  for (let i = 0; i < n; i += 1) {
    const p = curve.getPoint((i + randomUnit(i + 894)) / n);
    p.y += (randomUnit(i + 139) - randomUnit(i + 418)) * band.width;
    p.z += (randomUnit(i + 451) - 0.5) * band.width;
    p.toArray(positions, i * 3);
  }
  starLayer(root, positions, Array.from({ length: n }, (_, i) => i), FRONTIER_COLOUR, { opacity: 0.45, size: 1.85, maxSize: 3 }, unit);
  return curve;
}

export class MapScene {
  constructor(scene, layout, patients, doctors, tier, unit) {
    Object.assign(this, { layout, patients, doctors, tier, unit });
    this.root = new THREE.Group();
    this.overview = new THREE.Group();
    this.detail = new THREE.Group();
    this.paths = new THREE.Group();
    this.fx = new THREE.Group();
    this.root.add(this.overview, this.detail, this.paths, this.fx);
    scene.add(this.root);
    this.clouds = layout.clusters.map((cluster) => {
      const muted = isUnassessed(layout.mode, cluster.key, layout);
      const colour = muted ? UNASSESSED_COLOUR : clusterColour(layout, cluster);
      const style = { opacity: 0.36, size: 2.2, maxSize: tier === 'hardware' ? 3.9 : 2.6 };
      if (muted) Object.assign(style, mutedStars);
      const result = cloud(this.overview, patients[cluster.key], cluster, colour, style, unit);
      if (tier === 'hardware' && !muted) result.halo = starLayer(result.root, new Float32Array(3), [77], colour, {
        opacity: 0.12, size: cluster.radius * 8.6, maxSize: 155, feather: 3.4,
      }, unit);
      return result;
    });
    this.doctorRoot = new THREE.Group();
    this.overview.add(this.doctorRoot);
    for (const group of layout.doctor_clusters) {
      cloud(this.doctorRoot, doctors[group.key], group, DOCTOR_COLOURS[group.colour_index],
        { opacity: 0.28, size: 1.94, maxSize: tier === 'hardware' ? 3.4 : 2.4 }, unit);
    }
    if (layout.mode === 'level') {
      for (const [i, from] of layout.clusters.slice(0, 4).entries()) {
        const to = layout.clusters[i + 1];
        stroke(this.overview, curveBetween(from.centre, to.centre, 8).getPoints(28), '#8baebf', 0.19);
      }
    }
    if (layout.mode === 'disease') {
      // Adjacent states of one disease are joined: the paths people can move along.
      layout.clusters.forEach((from, i) => {
        const to = layout.clusters[i + 1];
        if (!to || to.disease !== from.disease || to.unassessed || from.unassessed) return;
        stroke(this.overview, curveBetween(from.centre, to.centre, 8).getPoints(28), '#8baebf', 0.16);
      });
    }
    this.liveStars = new Map((layout.live_stars ?? []).map((row) => [row.patient, row]));
    if (this.liveStars.size) {
      const positions = new Float32Array([...this.liveStars.values()].flatMap((row) => row.pos));
      starLayer(this.overview, positions, [...this.liveStars.keys()].map((id) => Number(id.slice(1))), '#f4fbff',
        { opacity: 1.1, size: 3.4, maxSize: 7, feather: 2.6 }, unit);
    }
    this.peerRoot = new THREE.Group();
    this.root.add(this.peerRoot);
    this.frontier = frontierGeometry(this.overview, layout.frontier_band, tier, unit);
    this.pages = [];
    this.detailBatches = [];
    this.detailBudget = tier === 'hardware' ? 60000 : 26000;
    this.detailFrustum = new THREE.Frustum();
    this.detailProjection = new THREE.Matrix4();
    this.trialPositions = new Map();
    for (const trial of layout.trial_stars) this.addTrial(trial.trial_id, trial.pos);
    this.trialHighlight = new THREE.Group();
    this.overview.add(this.trialHighlight);
    for (const beam of layout.beams) {
      const a = this.locate(beam.from);
      const b = this.locate(beam.to);
      if (a && b) stroke(this.overview, curveBetween(a, b, 6).getPoints(20), '#688ac2', 0.12);
    }
    this.flowRoot = new THREE.Group();
    this.overview.add(this.flowRoot);
    this.flows = new Map();
    this.flowStars = new MovingStars(this.flowRoot, tier === 'hardware' ? 260 : 75, '#b8eee7',
      { opacity: 0.8, size: 2.4, maxSize: 4 }, unit);
    this.flash = new MovingStars(this.fx, tier === 'hardware' ? 200 : 70, '#f4faff',
      { opacity: 0.85, size: 5.4, maxSize: 9 }, unit);
    this.beacons = new MovingStars(this.fx, tier === 'hardware' ? 140 : 60, '#ff936b',
      { opacity: 1, size: 6, maxSize: 13 }, unit);
    this.frontierItems = new MovingStars(this.overview, 12, FRONTIER_COLOUR, {
      opacity: 1.4, size: 4.4, maxSize: 8,
    }, unit);
    this.overviewBeaconIds = new Set();
    for (const rows of patients) this.seedFlags(rows, this.overviewBeaconIds);
    this.detailBeaconIds = new Set();
    this.links = new Map();
  }

  seedFlags(rows, ids) {
    for (let i = 0; i < rows.ids.length; i += 1) {
      if (rows.flags[i] & 1) ids.add(patientLabel(rows.ids[i]));
    }
  }

  resetBeaconFlags() {
    this.overviewBeaconIds.clear();
    this.detailBeaconIds.clear();
    this.beaconsAt = undefined;
  }

  addTrial(id, pos) {
    if (this.trialPositions.has(id)) return this.trialPositions.get(id);
    if (!pos) {
      const seed = [...id].reduce((n, char) => Math.imul(n, 31) + char.charCodeAt(0), 0);
      const phase = randomUnit(seed) * Math.PI * 2;
      pos = [89 * Math.cos(phase), 41, 51 * Math.sin(phase)];
    }
    this.trialPositions.set(id, pos);
    starLayer(this.overview, new Float32Array(pos), [77], TRIAL_COLOUR, {
      opacity: 1.6, size: 10.5, maxSize: 14, feather: 2.65,
    }, this.unit);
    return pos;
  }

  highlightTrial(trial) {
    for (const node of [...this.trialHighlight.children]) removeObject(node);
    if (!trial) return;
    const from = this.addTrial(trial.trial_id);
    const groups = trial.sample_groups?.[this.layout.mode];
    trial.patients_sample.forEach((id, i) => {
      const cluster = this.layout.clusters[groups?.[i]];
      const to = this.locate(id) ?? (cluster && patientPosition(Number(id.slice(1)), cluster));
      if (to) stroke(this.trialHighlight, curveBetween(from, to, 9).getPoints(24), TRIAL_COLOUR, 0.56);
    });
    starLayer(this.trialHighlight, new Float32Array(from), [77], TRIAL_COLOUR, {
      opacity: 1.35, size: 20, maxSize: 24, feather: 2.65,
    }, this.unit);
  }

  locate(id, motion, level) {
    if (!id) return null;
    const number = Number(id.slice(1));
    if (id[0] === 'D') {
      for (const rows of this.doctors) {
        const index = indexOf(rows.ids, number);
        if (index !== -1) return pointAt(rows, index);
      }
      return null;
    }
    if (id[0] !== 'P') return null;
    const live = this.liveStars?.get(id);
    if (live) return live.pos;
    const knownLevel = motion?.memberships.has(id) ? motion.memberships.get(id) : level;
    const targetGroup = this.layout.mode === 'level' && knownLevel !== undefined ? levelGroup(knownLevel) : undefined;
    for (const { rows, group } of this.pages) {
      const index = indexOf(rows.ids, number);
      if (index !== -1 && (targetGroup === undefined || targetGroup === group)) return pointAt(rows, index);
    }
    for (const [group, rows] of this.patients.entries()) {
      const index = indexOf(rows.ids, number);
      if (index === -1) continue;
      const from = this.layout.clusters[group];
      const to = this.layout.clusters[targetGroup ?? group] ?? from;
      const offsetScale = this.clouds[to.key].scale * to.radius / from.radius;
      return Array.from(pointAt(rows, index), (coord, axis) =>
        to.centre[axis] + (coord - from.centre[axis]) * offsetScale);
    }
    return this.layout.clusters[targetGroup]?.centre ?? null;
  }

  clearDetail() {
    for (const node of [...this.detail.children, ...this.paths.children]) removeObject(node);
    this.pages = [];
    this.detailBatches = [];
    this.detailBeaconIds.clear();
    this.beaconsAt = undefined;
    this.pathKey = null;
  }

  addPage(group, rows) {
    const cluster = this.layout.clusters[group];
    this.pages.push({ rows, group });
    this.seedFlags(rows, this.detailBeaconIds);
    this.beaconsAt = undefined;
    // Stable spatial batches keep whole off-screen blocks out of the draw and pick lists.
    const cells = Array.from({ length: 64 }, () => ({ positions: [], ids: [] }));
    const cellAxis = (value, axis) =>
      Math.max(0, Math.min(3, Math.floor(2 + 2 * (value - cluster.centre[axis]) / cluster.radius)));
    for (let i = 0; i < rows.ids.length; i += 1) {
      const pos = pointAt(rows, i);
      const cell = cellAxis(pos[0], 0) + 4 * cellAxis(pos[1], 1) + 16 * cellAxis(pos[2], 2);
      cells[cell].positions.push(...pos);
      cells[cell].ids.push(rows.ids[i]);
    }
    for (const { positions, ids } of cells) {
      if (!ids.length) continue;
      const coordinates = new Float32Array(positions);
      const muted = isUnassessed(this.layout.mode, group, this.layout);
      const style = {
        opacity: 0.58, size: 0.43, maxSize: this.tier === 'hardware' ? 5 : 3, depthFade: 0.7,
      };
      if (muted) Object.assign(style, mutedStars);
      const { object, opacity } = starLayer(this.detail, coordinates, ids,
        muted ? UNASSESSED_COLOUR : clusterColour(this.layout, cluster), style, this.unit);
      object.geometry.computeBoundingSphere();
      this.detailBatches.push({ object, opacity, coordinates, ids: Uint32Array.from(ids) });
    }
  }

  updateDetail(camera) {
    if (!this.detail.visible) return;
    const matrix = this.detailProjection.multiplyMatrices(camera.projectionMatrix, camera.matrixWorldInverse);
    this.detailFrustum.setFromProjectionMatrix(matrix);
    let total = 0;
    const visible = this.detailBatches.filter(({ object, ids }) => {
      const intersects = this.detailFrustum.intersectsSphere(object.geometry.boundingSphere);
      object.visible = intersects;
      if (intersects) total += ids.length;
      return intersects;
    });
    const scale = Math.min(1, this.detailBudget / Math.max(1, total));
    for (const { object, ids } of visible) object.geometry.setDrawRange(0, Math.floor(ids.length * scale));
  }

  visibleRows() {
    const batches = this.detailBatches.filter(({ object }) => object.visible);
    const total = batches.reduce((count, { object }) => count + object.geometry.drawRange.count, 0);
    const positions = new Float32Array(total * 3);
    const ids = new Uint32Array(total);
    let offset = 0;
    for (const { object, coordinates, ids: numbers } of batches) {
      const count = object.geometry.drawRange.count;
      positions.set(coordinates.subarray(0, count * 3), offset * 3);
      ids.set(numbers.subarray(0, count), offset);
      offset += count;
    }
    return { positions, ids };
  }

  show(level, group, progress = 1) {
    this.root.visible = level !== 'orbit';
    const reveal = level === 'cluster' ? THREE.MathUtils.smoothstep(progress, 0.42, 0.95) : 0;
    this.overview.visible = reveal < 1;
    this.detail.visible = reveal > 0;
    for (const batch of this.detailBatches) fade(batch, reveal);
    for (const [id, { points, halo }] of this.clouds.entries()) {
      fade(points, 1 - (id === group ? reveal : reveal * 0.9));
      if (halo) fade(halo, 1 - reveal);
    }
  }

  trace(person, peers, motion) {
    if (!person || this.layout.mode !== 'level') return;
    const series = [person, ...peers].map((row) => ({
      row, trail: levelTrail(row.level_history, (motion.history.get(row.patient) ?? [])
        .filter((change) => !row.level_history?.length || change.sim_time > row.level_history.at(-1).sim_time)),
    }));
    const key = series.map(({ row, trail }) => `${row.patient}:${trail.join(',')}`).join('|');
    if (key === this.pathKey) return;
    this.pathKey = key;
    for (const node of [...this.paths.children]) removeObject(node);
    for (const [index, { row, trail }] of series.entries()) {
      if (trail.length < 2) continue;
      const points = trail.map((level) => centreVector(this.layout.clusters[levelGroup(level)]));
      const endpoint = this.locate(row.patient, motion, row.state.level);
      if (endpoint) points.push(new THREE.Vector3(...endpoint));
      const curve = new THREE.CatmullRomCurve3(points);
      stroke(this.paths, curve.getPoints(trail.length * 12), index ? '#89b4f0' : '#d3fef4', index ? 0.16 : 0.87);
    }
  }

  updateFlows(motion, now) {
    const points = [];
    const vector = new THREE.Vector3();
    const active = this.layout.mode === 'disease' ? motion.groupFlows : motion.flows;
    for (const [key, item] of this.flows) {
      if (!active.has(key)) {
        removeObject(item.layer.object);
        this.flows.delete(key);
      }
    }
    const flows = this.layout.mode === 'disease' ? motion.groupFlows : this.layout.mode === 'level' ? motion.flows : null;
    if (!flows || !this.overview.visible) return;
    for (const [key, flow] of flows) {
      const from = this.layout.clusters[flow.from];
      const to = this.layout.clusters[flow.to];
      if (!from || !to) continue;
      const muted = isUnassessed(this.layout.mode, flow.from, this.layout)
        || isUnassessed(this.layout.mode, flow.to, this.layout);
      let item = this.flows.get(key);
      const size = Math.min(7, Math.floor(Math.log2(flow.count)) + 1);
      if (item?.size !== size) {
        if (item) removeObject(item.layer.object);
        const curve = curveBetween(from.centre, to.centre, flow.from < flow.to ? 8 : -8);
        const layer = ribbonLayer(this.flowRoot, curve, 0.27 * size,
          muted ? '#85919c' : '#89d6d2', muted ? 0.16 : 0.52, 28);
        item = { curve, layer, size };
        this.flows.set(key, item);
      }
      fade(item.layer, Math.min(1, (flow.until - now) / 800));
      if (muted) continue;
      const n = Math.min(this.tier === 'hardware' ? 18 : 5, size * 3);
      for (let i = 0; i < n && points.length < this.flowStars.capacity; i += 1) {
        const progress = (i / n + (now - flow.at) / (3650 - size * 205)) % 1;
        points.push(item.curve.getPoint(progress, vector).toArray());
      }
    }
    this.flowStars.update(points);
  }

  effectTargets(effect, motion) {
    const { event, patient, type } = effect;
    const destination = this.locate(patient, motion, event.level?.to);
    if (type === 'visit') {
      const doctor = [event.actor, event.target].find((entity) => entity?.type === 'doctor')?.id;
      const start = this.locate(doctor) ?? this.layout.doctor_clusters.find(({ label }) => label === event.data?.dept)?.centre;
      return start && destination ? [[start, destination]] : [];
    }
    const item = motion.frontierItems.indexOf(event.data?.item_id ?? event.actor.id);
    const from = type === 'frontier' ? this.frontier.getPoint(0.97 - Math.max(0, item) * 0.073).toArray()
      : this.addTrial(event.data?.trial_id ?? event.actor.id);
    if (destination) return [[from, destination]];
    if (type === 'trial:result') return [];
    // Aggregate events have no cohort IDs. Use the aggregate anchor instead of implying a match.
    const [x, y, z] = this.layout.frontier_band.centre;
    const centres = type === 'trial:scan'
      ? [[x - 32, y + 42, z], [x, y + 35, z], [x + 32, y + 42, z]]
      : [[x, y + 30, z]];
    return centres.map((centre) => [from, centre]);
  }

  update(motion, now, delta, { person, peers, group, camera }) {
    if (!this.root.visible) return false;
    this.updateDetail(camera);
    let changing = false;
    for (const id of motion.trialStars) this.addTrial(id);
    if (this.frontierKey !== motion.frontierItems) {
      this.frontierKey = motion.frontierItems;
      this.frontierItems.update(motion.frontierItems.map((_, i) => this.frontier.getPoint(0.97 - 0.073 * i).toArray()));
    }
    for (const cloud of this.clouds) {
      const counts = this.layout.mode === 'disease' ? motion.groups : this.layout.mode === 'level' ? motion.levels : [];
      const count = counts.length >= this.layout.clusters.length - 1 ? (counts[cloud.cluster.key] ?? 0) : undefined;
      const goal = count === undefined ? 1
        : THREE.MathUtils.clamp(Math.cbrt(count / Math.max(1, cloud.cluster.count)), 0.35, 1.9);
      const change = goal - cloud.scale;
      if (Math.abs(change) > 0.002) {
        cloud.scale += change * Math.min(1, delta / 680);
        cloud.root.scale.setScalar(cloud.scale);
        changing = true;
      }
    }
    this.updateFlows(motion, now);
    this.trace(person, peers, motion);
    const flashes = [];
    const activeLinks = new Set();
    const effects = motion.effects;
    for (let i = effects.length - 1; i >= 0; i -= 1) {
      const effect = effects[i];
      const { event, type, patient, at, until } = effect;
      if (type === 'flash' && flashes.length < this.flash.capacity && now - at < 520) {
        let pos = this.locate(patient, motion, event.level?.to) ?? this.locate(event.actor?.id);
        if (!pos && event.actor?.type === 'frontier') pos = this.frontier.getPoint(0.98).toArray();
        if (!pos && event.actor?.type === 'trial') pos = this.addTrial(event.actor.id);
        if (!pos && group === undefined) {
          // Unrepresented events flash in the aggregate lane, outside the patient clouds.
          pos = [-82 + 164 * randomUnit(event.id), -39 + 5 * randomUnit(event.id + 41), -9];
        }
        if (pos) flashes.push(pos);
      }
      if (!['frontier', 'trial:scan', 'trial:result', 'visit'].includes(type) || activeLinks.size >= 18) continue;
      const key = effect;
      activeLinks.add(key);
      let layers = this.links.get(key);
      if (!layers) {
        const colour = type === 'frontier' ? FRONTIER_COLOUR : type === 'visit' ? '#829bff' : TRIAL_COLOUR;
        layers = this.effectTargets(effect, motion).map(([a, b]) => {
          const curve = curveBetween(a, b, type === 'trial:scan' ? 16 : 10);
          const line = stroke(this.fx, curve.getPoints(30), colour, 0.55, type === 'trial:scan' ||
            (type === 'trial:result' && event.data?.verdict !== 'eligible'));
          return line;
        });
        this.links.set(key, layers);
      }
      const age = Math.min(1, (now - at) / 620);
      for (const line of layers) {
        line.geometry.setDrawRange(0, Math.max(2, Math.floor(31 * age)));
        line.material.opacity = (type === 'trial:scan' ? 0.24 : 0.84) * Math.min(1, (until - now) / 750);
      }
    }
    for (const [key, lines] of this.links) if (!activeLinks.has(key)) {
      for (const line of lines) removeObject(line);
      this.links.delete(key);
    }
    this.flash.update(flashes);
    this.flash.entry.object.material.uniforms.opacity.value = 0.84;
    if (this.beaconsAt === undefined || now - this.beaconsAt >= 165) {
      this.beaconsAt = now;
      const points = [];
      const visited = new Set();
      const candidates = [person?.patient ? [person.patient] : [], this.detailBeaconIds,
        this.overviewBeaconIds, motion.beacons.keys()];
      const projected = new THREE.Vector3();
      outer: for (const ids of candidates) {
        for (const id of ids) {
          if (points.length >= this.beacons.capacity || visited.size >= 1800) break outer;
          if (visited.has(id)) continue;
          visited.add(id);
          if (!motion.beacon(id, this.overviewBeaconIds.has(id) || this.detailBeaconIds.has(id))) continue;
          const pos = this.locate(id, motion);
          if (!pos) continue;
          if (group !== undefined) {
            projected.fromArray(pos).project(camera);
            if (Math.abs(projected.x) > 1 || Math.abs(projected.y) > 1 || Math.abs(projected.z) > 1) continue;
          }
          points.push(pos);
        }
      }
      this.beacons.update(points);
    }
    this.beacons.entry.object.material.uniforms.opacity.value = 0.58 + 0.49 * Math.sin(now / 225);
    return changing || this.flows.size > 0 || flashes.length > 0 || this.beacons.entry.object.visible || this.links.size > 0;
  }

  /** Light a patient's peers where they sit in the population, joined to him by faint lines. */
  lightPeers(centre, peers, colour = '#e9f4ff') {
    for (const node of [...this.peerRoot.children]) removeObject(node);
    const found = peers.map((id) => this.locate(id)).filter(Boolean);
    if (!found.length) return 0;
    starLayer(this.peerRoot, new Float32Array(found.flat()), found.map((_, i) => 900 + i), colour,
      { opacity: 1.5, size: 3.1, maxSize: 9, feather: 2.6 }, this.unit);
    if (centre) {
      for (const pos of found) stroke(this.peerRoot, curveBetween(centre, pos, 3).getPoints(18), colour, 0.22);
      starLayer(this.peerRoot, new Float32Array(centre), [77], '#ffffff',
        { opacity: 1.8, size: 5.5, maxSize: 14, feather: 2.6 }, this.unit);
    }
    this.peerRoot.visible = true;
    return found.length;
  }

  clearPeers() {
    for (const node of [...this.peerRoot.children]) removeObject(node);
  }

  dispose() {
    removeObject(this.root);
  }
}
