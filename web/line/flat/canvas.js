/**
 * Software flat renderer. A linked list of occupants per pixel preserves
 * overlaps when a patient moves. Each migration writes only its old and new
 * pixel. The animation loop composites that bitmap and bounded live effects.
 */
import { eventPatient } from '../data/store.js';
import { isUnassessed, UNASSESSED_LABEL } from '../data/population.js';

export const LEVEL_COLOURS = ['#55dfb0', '#7bdff2', '#70a7ff', '#b28dff', '#ff9d83', '#34383e'];
export const GROUP_COLOURS = ['#55dfb0', '#7bdff2', '#70a7ff', '#b28dff', '#74808e'];
const DOCTOR_COLOURS = ['#6cc9d8', '#72a7bd', '#88b5a6', '#7e9fc7', '#a0a6c8', '#69b5a5', '#8da6b9', '#779aab'];
const FONT = 'system-ui, "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif';
const EMPTY = -1;
const RING_DURATION = 1600;
const FLOW_DURATION = 3000;

function unitHash(number, salt) {
  let x = (number + salt) >>> 0;
  x = Math.imul(x ^ (x >>> 16), 0x7feb352d);
  x = Math.imul(x ^ (x >>> 15), 0x846ca68b);
  return (((x ^ (x >>> 16)) >>> 0) + 0.5) / 2 ** 32;
}

function geometryOf(layout) {
  const clusters = (list) => list?.map(({ key, label, centre, radius }) => [key, label, centre, radius]);
  return JSON.stringify([clusters(layout.clusters), clusters(layout.doctor_clusters),
    layout.frontier_band, layout.trial_stars?.map(({ pos }) => pos)]);
}

function levelSlot(level) {
  return level == null || level < 0 ? 5 : level;
}

export function patientPosition(number, cluster) {
  const distance = Math.sqrt(-2 * Math.log(unitHash(number, 0x123a8f18)));
  const angle = 2 * Math.PI * unitHash(number, 0x2d48977f);
  const x = distance * Math.cos(angle);
  const y = distance * Math.sin(angle);
  const z = Math.sqrt(-2 * Math.log(unitHash(number, 0x19b9649c))) * Math.cos(2 * Math.PI * unitHash(number, 0x440bf2a9));
  const scale = cluster.radius / Math.max(3, Math.hypot(x, y, z));
  return [cluster.centre[0] + x * scale, cluster.centre[1] + y * scale, cluster.centre[2] + z * scale];
}

export class FlatCanvas {
  constructor(options = {}) {
    this.canvas = options.canvas || null;
    this.capture = options.capture;
    this.now = this.capture?.now ?? (() => performance.now());
    this.ctx = this.canvas?.getContext('2d', { alpha: false });
    this.onSelect = options.onSelect || (() => {});
    this.onFrame = options.onFrame || (() => {});
    this.width = 1;
    this.height = 1;
    this.extentX = 1;
    this.extentY = 1;
    this.pixelRatio = 1;
    this.maxRings = 600;
    this.maxBeams = 40;
    this.rings = [];
    this.flows = [];
    this.beacons = [];
    this.levels = [];
    this.patients = { count: 0 };
    this.doctors = { count: 0 };
    this.layout = {};
    this.mode = 'level';
    this.patientIndex = new Int32Array(0);
    this.selected = null;

    if (this.ctx) {
      this.base = this.canvas.ownerDocument.createElement('canvas');
      this.baseCtx = this.base.getContext('2d', { alpha: false, willReadFrequently: true });
      this.clickHandler = (event) => this.handleClick(event);
      this.canvas.addEventListener('click', this.clickHandler);
      this.resizeObserver = new ResizeObserver(() => this.resize());
      this.resizeObserver.observe(this.canvas);
      this.resize();
    }
  }

  resize() {
    if (!this.baseCtx) return;
    const { width, height } = this.canvas.getBoundingClientRect();
    if (!width || !height) return;
    this.pixelRatio = this.capture ? 1 : Math.min(globalThis.devicePixelRatio || 1, 1.5);
    const pixelWidth = Math.max(1, Math.floor(width * this.pixelRatio));
    const pixelHeight = Math.max(1, Math.floor(height * this.pixelRatio));
    if (this.bitmap && this.width === pixelWidth && this.height === pixelHeight) return;
    this.width = this.canvas.width = this.base.width = pixelWidth;
    this.height = this.canvas.height = this.base.height = pixelHeight;
    this.drawBase();
  }

  setData({ patients, doctors, layout, mode = 'level' }) {
    this.patients = patients;
    this.doctors = doctors;
    this.layout = layout;
    this.mode = mode;
    let maximum = 0;
    for (const id of patients.ids) maximum = Math.max(maximum, id);
    this.patientIndex = new Int32Array(maximum + 1).fill(EMPTY);
    for (let i = 0; i < patients.count; i += 1) this.patientIndex[patients.ids[i]] = i;
    this.rings = [];
    this.setLayout(layout);
  }

  setLayout(layout) {
    this.layout = layout;
    this.geometry = geometryOf(layout);
    const { frontier_band: band, trial_stars: trials } = layout;
    const clusters = [...(layout.clusters || []), ...(layout.doctor_clusters || [])];
    this.extentX = Math.max(1, ...clusters.map(({ centre, radius }) => Math.abs(centre[0]) + radius),
      ...(trials || []).map(({ pos }) => Math.abs(pos[0])), Math.abs(band?.centre?.[0] ?? 0) + (band?.radius ?? 0));
    this.extentY = Math.max(1, ...clusters.map(({ centre, radius }) => Math.abs(centre[1]) + radius),
      ...(trials || []).map(({ pos }) => Math.abs(pos[1])),
      Math.abs(band?.centre?.[1] ?? 0) + (band?.width ?? 0));
    this.drawBase();
  }

  reconcilePatients(patients, layout) {
    if (!this.head || this.patients.count !== patients.count || geometryOf(layout) !== this.geometry) return false;
    for (const id of patients.ids) {
      if ((this.patientIndex[id] ?? EMPTY) === EMPTY) return false;
    }
    const dirty = new Set();
    for (let i = 0; i < patients.count; i += 1) {
      const index = this.patientIndex[patients.ids[i]];
      const old = index * 3;
      const next = i * 3;
      if (this.patients.groups[index] === patients.groups[i]
        && this.patients.positions[old] === patients.positions[next]
        && this.patients.positions[old + 1] === patients.positions[next + 1]
        && this.patients.positions[old + 2] === patients.positions[next + 2]) continue;
      this.movePatient(index, patients.groups[i], patients.positions.subarray(next, next + 3), dirty);
    }
    this.layout = layout;
    this.uploadPixels(dirty);
    return true;
  }

  screenX(x) { return (0.5 + 0.45 * x / this.extentX) * this.width; }
  screenY(y) { return (0.5 - 0.42 * y / this.extentY) * this.height; }

  pixelAt(positions, index) {
    const x = Math.floor(this.screenX(positions[3 * index]));
    const y = Math.floor(this.screenY(positions[3 * index + 1]));
    return x >= 0 && x < this.width && y >= 0 && y < this.height ? y * this.width + x : EMPTY;
  }

  drawBase() {
    if (!this.baseCtx) return;
    const total = this.patients.count + this.doctors.count;
    this.head = new Int32Array(this.width * this.height).fill(EMPTY);
    this.next = new Int32Array(total);
    this.previous = new Int32Array(total);
    this.pixel = new Int32Array(total);
    this.baseCtx.fillStyle = '#050b14';
    this.baseCtx.fillRect(0, 0, this.width, this.height);
    this.drawStaticGeometry();
    const image = this.baseCtx.getImageData(0, 0, this.width, this.height);
    this.background = image.data.slice();
    this.bitmap = image;
    for (let i = 0; i < this.doctors.count; i += 1) this.insert(this.patients.count + i, this.pixelAt(this.doctors.positions, i));
    for (let i = 0; i < this.patients.count; i += 1) this.insert(i, this.pixelAt(this.patients.positions, i));
    this.palette = this.mode === 'level' ? LEVEL_COLOURS : GROUP_COLOURS;
    this.patientRgb = this.palette.map(toRgb);
    this.doctorRgb = DOCTOR_COLOURS.map(toRgb);
    for (let px = 0; px < this.head.length; px += 1) {
      if (this.head[px] !== EMPTY) this.paintPixel(px);
    }
    this.baseCtx.putImageData(image, 0, 0);
  }

  insert(index, px) {
    this.pixel[index] = px;
    this.previous[index] = EMPTY;
    if (px === EMPTY) return;
    const oldHead = this.head[px];
    this.next[index] = oldHead;
    if (oldHead !== EMPTY) this.previous[oldHead] = index;
    this.head[px] = index;
  }

  remove(index, px) {
    if (px === EMPTY) return;
    const previous = this.previous[index];
    const next = this.next[index];
    if (previous === EMPTY) this.head[px] = next;
    else this.next[previous] = next;
    if (next !== EMPTY) this.previous[next] = previous;
  }

  paintPixel(px) {
    const offset = px * 4;
    const index = this.head[px];
    const output = this.bitmap.data;
    const patient = index < this.patients.count;
    const group = patient ? this.patients.groups[index] : this.doctors.groups[index - this.patients.count];
    const palette = patient ? this.patientRgb : this.doctorRgb;
    const rgb = index === EMPTY ? null : palette[group % palette.length];
    for (let channel = 0; channel < 3; channel += 1) {
      output[offset + channel] = rgb?.[channel] ?? this.background[offset + channel];
    }
  }

  drawFrontierBand(context, opacity) {
    const band = this.layout.frontier_band;
    if (band) {
      const [cx, cy] = band.centre || [0, -45];
      const x1 = this.screenX(band.from?.[0] ?? cx - (band.radius ?? 80));
      const x2 = this.screenX(band.to?.[0] ?? cx + (band.radius ?? 80));
      const y1 = this.screenY(band.from?.[1] ?? cy);
      const y2 = this.screenY(band.to?.[1] ?? cy);
      const gradient = context.createLinearGradient(x1, y1, x2, y2);
      gradient.addColorStop(0, 'rgba(90, 155, 202, 0)');
      gradient.addColorStop(0.5, `rgba(119, 206, 232, ${opacity})`);
      gradient.addColorStop(1, 'rgba(90, 155, 202, 0)');
      context.strokeStyle = gradient;
      context.lineWidth = Math.max(2, this.height * 0.009);
      context.beginPath();
      context.moveTo(x1, y1);
      context.quadraticCurveTo((x1 + x2) / 2, (y1 + y2) / 2 + this.height * 0.06, x2, y2);
      context.stroke();
    }
  }

  drawStaticGeometry() {
    const context = this.baseCtx;
    this.drawFrontierBand(context, 0.35);
    context.fillStyle = '#f5e7a8';
    context.shadowColor = '#f5e7a8';
    context.shadowBlur = 8 * this.pixelRatio;
    for (const { pos } of this.layout.trial_stars || []) {
      context.beginPath();
      context.arc(this.screenX(pos[0]), this.screenY(pos[1]), 2.5 * this.pixelRatio, 0, Math.PI * 2);
      context.fill();
    }
    context.shadowBlur = 0;
    context.font = `${11 * this.pixelRatio}px ${FONT}`;
    context.textAlign = 'center';
    context.fillStyle = '#a9bdca';
    for (const { centre, label, radius, key } of this.layout.clusters || []) {
      const muted = isUnassessed(this.mode, key);
      const x = this.screenX(centre[0]);
      context.fillText(muted ? UNASSESSED_LABEL : label,
        muted ? Math.min(x, this.width - 68 * this.pixelRatio) : x,
        this.screenY(centre[1] - radius) + 13 * this.pixelRatio);
    }
    for (const { centre, label, radius } of this.layout.doctor_clusters || []) {
      context.fillText(label, this.screenX(centre[0]), this.screenY(centre[1] - radius) + 13 * this.pixelRatio);
    }
  }

  addEvents(events, migrate = true) {
    const now = this.now();
    const dirty = new Set();
    for (const event of events) {
      const id = eventPatient(event);
      if (!id) continue;
      const number = Number(id.slice(1));
      const index = this.patientIndex[number] ?? EMPTY;
      if (index === EMPTY) continue;
      const ring = { index, born: now };
      if (migrate && this.mode === 'level' && event.level) {
        const group = levelSlot(event.level.to);
        const cluster = this.layout.clusters?.[group];
        if (cluster && this.patients.groups[index] === levelSlot(event.level.from) && this.patients.groups[index] !== group) {
          ring.from = this.patients.positions.slice(index * 3, index * 3 + 2);
          this.movePatient(index, group, patientPosition(number, cluster), dirty);
        }
      }
      this.rings.push(ring);
    }
    this.rings = this.rings.slice(-this.maxRings);
    this.uploadPixels(dirty);
  }

  movePatient(index, group, position, dirty) {
    this.patients.positions.set(position, 3 * index);
    this.patients.groups[index] = group;
    if (!this.head) return;
    const oldPixel = this.pixel[index];
    const newPixel = this.pixelAt(this.patients.positions, index);
    this.remove(index, oldPixel);
    this.insert(index, newPixel);
    if (oldPixel !== EMPTY) dirty.add(oldPixel);
    if (newPixel !== EMPTY) dirty.add(newPixel);
  }

  uploadPixels(dirty) {
    if (!dirty.size) return;
    if (dirty.size <= 600) {
      for (const px of dirty) {
        this.paintPixel(px);
        this.baseCtx.putImageData(this.bitmap, 0, 0, px % this.width, Math.floor(px / this.width), 1, 1);
      }
      return;
    }
    let left = this.width;
    let top = this.height;
    let right = 0;
    let bottom = 0;
    for (const px of dirty) {
      this.paintPixel(px);
      const x = px % this.width;
      const y = Math.floor(px / this.width);
      left = Math.min(left, x);
      top = Math.min(top, y);
      right = Math.max(right, x);
      bottom = Math.max(bottom, y);
    }
    this.baseCtx.putImageData(this.bitmap, 0, 0, left, top, right - left + 1, bottom - top + 1);
  }

  setEffects(rings, flows) {
    this.rings = rings.slice(-this.maxRings);
    const now = this.now();
    this.flows = flows.slice(0, this.maxBeams).map(([from, to, amount]) => ({ from, to, amount, born: now }));
  }

  setFlows(flows, levels = this.levels, now = this.now()) {
    this.levels = levels;
    const active = new Map(this.flows.filter((item) => now - item.born < FLOW_DURATION)
      .map((item) => [`${item.from}:${item.to}`, item]));
    for (const [old, next, amount] of flows) {
      const from = levelSlot(old);
      const to = levelSlot(next);
      const key = `${from}:${to}`;
      active.delete(key);
      active.set(key, { from, to, amount, born: now });
    }
    this.flows = [...active.values()].slice(-this.maxBeams);
  }

  setBeacons(beacons) {
    this.beacons = [...new Set(beacons.slice(0, 200).map(({ patient }) => Number(patient.slice(1))))];
  }

  select(patient) {
    this.selected = patient;
  }

  highlightTrial(trial) {
    this.selectedTrial = trial;
  }

  drawTrial() {
    const star = this.layout.trial_stars?.find(({ trial_id }) => trial_id === this.selectedTrial?.trial_id);
    if (!star) return;
    const context = this.ctx;
    const x = this.screenX(star.pos[0]);
    const y = this.screenY(star.pos[1]);
    context.strokeStyle = '#ffe1a0';
    context.lineWidth = this.pixelRatio;
    context.globalAlpha = 0.58;
    context.beginPath();
    for (const id of this.selectedTrial.patients_sample) {
      const index = this.patientIndex[Number(id.slice(1))] ?? EMPTY;
      if (index === EMPTY) continue;
      const tx = this.screenX(this.patients.positions[index * 3]);
      const ty = this.screenY(this.patients.positions[index * 3 + 1]);
      context.moveTo(x, y);
      context.quadraticCurveTo((x + tx) / 2, (y + ty) / 2 - 20 * this.pixelRatio, tx, ty);
    }
    context.stroke();
    context.globalAlpha = 1;
    context.beginPath();
    context.arc(x, y, 7 * this.pixelRatio, 0, Math.PI * 2);
    context.stroke();
  }

  start() {
    if (this.capture || this.running || !this.ctx) return;
    this.running = true;
    const frame = (time) => {
      this.draw(time);
      if (this.running) this.frameHandle = requestAnimationFrame(frame);
    };
    this.frameHandle = requestAnimationFrame(frame);
  }

  stop() {
    this.running = false;
    if (this.frameHandle != null) cancelAnimationFrame(this.frameHandle);
  }

  draw(time = this.now()) {
    if (!this.ctx || !this.base) return;
    this.onFrame(time);
    this.ctx.drawImage(this.base, 0, 0);
    if (this.capture) this.flows = this.flows.filter(({ born }) => time - born < FLOW_DURATION);
    if (this.mode === 'level') this.drawBeams(time);
    if (this.frontierHighlighted) this.drawFrontierBand(this.ctx, 0.8);
    if (this.selectedTrial) this.drawTrial();
    this.drawRings(time);
    this.drawBeacons(time);
    const zhouIndex = this.patientIndex[43] ?? EMPTY;
    const selectedIndex = this.patientIndex[Number(this.selected?.slice(1))] ?? EMPTY;
    if (zhouIndex !== EMPTY) this.drawMarker(zhouIndex, '#ffd78a', time, selectedIndex === zhouIndex);
    if (selectedIndex !== EMPTY && selectedIndex !== zhouIndex) this.drawMarker(selectedIndex, '#f4f9ff', time, true);
  }

  drawBeams(time) {
    const context = this.ctx;
    for (const { from, to, amount, born } of this.flows) {
      const source = this.layout.clusters[from];
      const target = this.layout.clusters[to];
      const age = Math.max(0, (time - born) / FLOW_DURATION);
      if (!source || !target || age >= 1 || !amount) continue;
      const x = this.screenX(source.centre[0]);
      const y = this.screenY(source.centre[1]);
      const dx = this.screenX(target.centre[0]) - x;
      const dy = this.screenY(target.centre[1]) - y;
      const activity = amount / Math.max(1, this.levels[from] ?? amount);
      const strength = Math.min(1, Math.log2(amount + 1) / 12 + Math.sqrt(activity));
      const muted = isUnassessed(this.mode, from) || isUnassessed(this.mode, to);
      context.lineCap = 'round';
      context.lineWidth = (0.75 + 5 * strength) * this.pixelRatio;
      context.strokeStyle = muted ? '#85919c' : '#71b8db';
      context.globalAlpha = (0.16 + strength * 0.38) * (1 - age) * (muted ? 0.35 : 1);
      context.beginPath();
      context.moveTo(x, y);
      context.lineTo(x + dx, y + dy);
      context.stroke();
      if (muted) continue;
      const particles = 1 + Math.round(strength * 5);
      context.fillStyle = '#b4f0ff';
      context.beginPath();
      for (let index = 0; index < particles; index += 1) {
        const progress = (time / 1800 + index / particles) % 1;
        const px = x + dx * progress;
        const py = y + dy * progress;
        const radius = (1 + strength) * this.pixelRatio;
        context.moveTo(px + radius, py);
        context.arc(px, py, radius, 0, Math.PI * 2);
      }
      context.fill();
    }
    context.globalAlpha = 1;
  }

  drawRings(time) {
    this.rings = this.rings.filter(({ born }) => time - born < RING_DURATION);
    const context = this.ctx;
    context.strokeStyle = '#8ae0f4';
    context.lineWidth = this.pixelRatio;
    const bins = Array.from({ length: 6 }, () => []);
    for (const ring of this.rings) {
      const age = Math.max(0, (time - ring.born) / RING_DURATION);
      bins[Math.floor(age * bins.length)].push(ring);
    }
    bins.forEach((rings, phase) => {
      if (!rings.length) return;
      const radius = (3 + phase * 3.4) * this.pixelRatio;
      context.globalAlpha = 0.66 * (1 - phase / bins.length);
      context.beginPath();
      for (const { index, born, from } of rings) {
        const progress = Math.min(1, Math.max(0, (time - born) / 700));
        this.pointArc(index, radius, from, progress);
      }
      context.stroke();
    });
    context.globalAlpha = 1;
  }

  pointArc(index, radius, origin, progress = 1) {
    const px = this.patients.positions[index * 3];
    const py = this.patients.positions[index * 3 + 1];
    const x = this.screenX(origin ? origin[0] + (px - origin[0]) * progress : px);
    const y = this.screenY(origin ? origin[1] + (py - origin[1]) * progress : py);
    this.ctx.moveTo(x + radius, y);
    this.ctx.arc(x, y, radius, 0, Math.PI * 2);
  }

  drawBeacons(time) {
    const context = this.ctx;
    const pulse = 0.38 + 0.28 * Math.sin(time / 350);
    context.strokeStyle = '#ffa375';
    context.lineWidth = 1.2 * this.pixelRatio;
    context.globalAlpha = pulse;
    context.beginPath();
    for (const number of this.beacons) {
      const index = this.patientIndex[number] ?? EMPTY;
      if (index !== EMPTY) this.pointArc(index, (4 + pulse * 4) * this.pixelRatio);
    }
    context.stroke();
    context.globalAlpha = 1;
  }

  drawMarker(index, colour, time, label) {
    const context = this.ctx;
    const radius = (6 + Math.sin(time / 250) * 1.5) * this.pixelRatio;
    context.strokeStyle = colour;
    context.lineWidth = 1.5 * this.pixelRatio;
    context.beginPath();
    this.pointArc(index, radius);
    context.stroke();
    if (label) {
      const id = this.patients.idAt(index);
      const x = this.screenX(this.patients.positions[3 * index]);
      const y = this.screenY(this.patients.positions[3 * index + 1]);
      context.font = `${12 * this.pixelRatio}px ${FONT}`;
      const alignRight = x > this.width * 0.75;
      context.textAlign = alignRight ? 'right' : 'left';
      context.fillStyle = colour;
      context.fillText(id === 'P000043' ? '周叔 P000043' : id, x + (alignRight ? -10 : 10) * this.pixelRatio, y - 8 * this.pixelRatio);
    }
  }

  pickPatient(x, y) {
    if (!this.head || !this.patients.count) return null;
    const zhou = this.patientIndex[43] ?? EMPTY;
    if (zhou !== EMPTY && Math.hypot(x - this.screenX(this.patients.positions[zhou * 3]),
      y - this.screenY(this.patients.positions[zhou * 3 + 1])) <= 8 * this.pixelRatio) return 'P000043';
    const radius = Math.ceil(8 * this.pixelRatio);
    let best = radius ** 2;
    let chosen = EMPTY;
    for (let py = Math.max(0, Math.floor(y) - radius); py <= Math.min(this.height - 1, Math.ceil(y) + radius); py += 1) {
      for (let px = Math.max(0, Math.floor(x) - radius); px <= Math.min(this.width - 1, Math.ceil(x) + radius); px += 1) {
        const index = this.head[py * this.width + px];
        const distance = (px + 0.5 - x) ** 2 + (py + 0.5 - y) ** 2;
        if (index !== EMPTY && index < this.patients.count && distance < best) {
          best = distance;
          chosen = index;
        }
      }
    }
    return chosen === EMPTY ? null : this.patients.idAt(chosen);
  }

  handleClick(event) {
    const rect = this.canvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const patient = this.pickPatient((event.clientX - rect.left) * this.width / rect.width,
      (event.clientY - rect.top) * this.height / rect.height);
    if (patient) this.onSelect(patient);
  }

  destroy() {
    this.stop();
    this.resizeObserver?.disconnect();
    this.canvas?.removeEventListener('click', this.clickHandler);
  }
}

function toRgb(hex) {
  const rgb = Number.parseInt(hex.slice(1), 16);
  return [rgb >>> 16, (rgb >>> 8) & 255, rgb & 255];
}
