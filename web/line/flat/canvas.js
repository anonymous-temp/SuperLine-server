/**
 * Software-friendly flat star map. Patients and doctors are rasterised once into
 * an offscreen canvas. Only migrated points touch that bitmap later; each frame
 * composites it and draws bounded rings, beams, beacons and selection markers.
 */
const LEVEL_COLOURS = ['#55dfb0', '#7bdff2', '#70a7ff', '#b28dff', '#ff9d83', '#74808e'];
const DOCTOR_COLOURS = ['#6cc9d8', '#72a7bd', '#88b5a6', '#7e9fc7', '#a0a6c8', '#69b5a5', '#8da6b9', '#779aab'];
const EMPTY_INDEX = 0xffffffff;

function hash(value) {
  const result = Math.sin(value * 12.9898) * 43758.5453;
  return result - Math.floor(result);
}

function colourRgb(hex) {
  return [1, 3, 5].map((offset) => Number.parseInt(hex.slice(offset, offset + 2), 16));
}

export class FlatCanvas {
  constructor(options = {}) {
    this.canvas = options.canvas || null;
    this.ctx = this.canvas?.getContext('2d', { alpha: false }) || null;
    this.createCanvas = options.createCanvas !== false;
    this.base = null;
    this.baseCtx = null;
    this.width = 0;
    this.height = 0;
    this.pixelRatio = 1;
    this.maxRings = 600;
    this.maxBeams = 40;
    this.rings = [];
    this.flows = [];
    this.patients = { count: 0 };
    this.doctors = { count: 0 };
    this.layout = { clusters: [], doctor_clusters: [], trial_stars: [], beams: [] };
    this.patientIndex = new Uint32Array(0);
    this.doctorIndex = new Uint32Array(0);
    this.selected = null;
    this.onSelect = options.onSelect || (() => {});
    this.onFrame = options.onFrame || (() => {});
    this.extentX = 1;
    this.extentY = 1;
    this.running = false;
    this.frameHandle = null;
    this.lastFrame = 0;
    this.resizeObserver = null;
    this.clickHandler = (event) => this.handleClick(event);
    if (this.canvas) {
      this.canvas.addEventListener('click', this.clickHandler);
      this.resizeObserver = new ResizeObserver(() => this.resize());
      this.resizeObserver.observe(this.canvas);
      this.resize();
    }
  }

  makeBase() {
    if (!this.createCanvas || !this.canvas) return;
    this.base = this.canvas.ownerDocument.createElement('canvas');
    this.baseCtx = this.base.getContext('2d', { alpha: false });
  }

  resize() {
    if (!this.canvas) return;
    if (!this.base) this.makeBase();
    const bounds = this.canvas.getBoundingClientRect();
    this.pixelRatio = Math.min(globalThis.devicePixelRatio || 1, 1.5);
    this.width = Math.max(1, Math.floor(bounds.width * this.pixelRatio));
    this.height = Math.max(1, Math.floor(bounds.height * this.pixelRatio));
    this.canvas.width = this.width;
    this.canvas.height = this.height;
    this.base.width = this.width;
    this.base.height = this.height;
    this.drawBase();
  }

  setData({ patients, doctors, layout }) {
    this.patients = patients;
    this.doctors = doctors;
    this.layout = layout || this.layout;
    this.patientIndex = this.buildIndex(patients);
    this.doctorIndex = this.buildIndex(doctors);
    const clusters = [...(this.layout.clusters || []), ...(this.layout.doctor_clusters || [])];
    this.extentX = Math.max(1, ...clusters.map((item) => Math.abs(item.centre[0]) + Number(item.radius || 0)));
    this.extentY = Math.max(1, ...clusters.map((item) => Math.abs(item.centre[1]) + Number(item.radius || 0)));
    this.drawBase();
  }

  buildIndex(stars) {
    let maximum = 0;
    for (let index = 0; index < stars.count; index += 1) maximum = Math.max(maximum, stars.ids[index]);
    const lookup = new Uint32Array(maximum + 1);
    lookup.fill(EMPTY_INDEX);
    for (let index = 0; index < stars.count; index += 1) lookup[stars.ids[index]] = index;
    return lookup;
  }

  worldToScreen(x, y) {
    return [
      (0.5 + 0.46 * x / this.extentX) * this.width,
      (0.5 - 0.44 * y / this.extentY) * this.height,
    ];
  }

  drawBase() {
    if (!this.baseCtx || !this.width || !this.patients.positions) return;
    const image = this.baseCtx.createImageData(this.width, this.height);
    const pixels = image.data;
    for (let offset = 0; offset < pixels.length; offset += 4) {
      pixels[offset] = 5;
      pixels[offset + 1] = 11;
      pixels[offset + 2] = 20;
      pixels[offset + 3] = 255;
    }
    this.rasterise(pixels, this.patients, LEVEL_COLOURS, 205);
    this.rasterise(pixels, this.doctors, DOCTOR_COLOURS, 155);
    this.baseCtx.putImageData(image, 0, 0);
    this.drawStaticGeometry();
  }

  rasterise(pixels, stars, palette, alpha) {
    if (!stars.count) return;
    for (let index = 0; index < stars.count; index += 1) {
      const [x, y] = this.worldToScreen(stars.positions[index * 3], stars.positions[index * 3 + 1]);
      const colour = colourRgb(palette[stars.groups[index] % palette.length]);
      const size = stars.weights[index] > 4 ? 2 : 1;
      for (let dx = 0; dx < size; dx += 1) {
        for (let dy = 0; dy < size; dy += 1) {
          const px = Math.floor(x) + dx;
          const py = Math.floor(y) + dy;
          if (px < 0 || py < 0 || px >= this.width || py >= this.height) continue;
          const offset = (py * this.width + px) * 4;
          pixels[offset] = colour[0];
          pixels[offset + 1] = colour[1];
          pixels[offset + 2] = colour[2];
          pixels[offset + 3] = alpha;
        }
      }
    }
  }

  drawStaticGeometry() {
    const context = this.baseCtx;
    const band = this.layout.frontier_band;
    if (band) {
      const start = this.worldToScreen(band.from?.[0] ?? -0.9, band.from?.[1] ?? 0.82);
      const end = this.worldToScreen(band.to?.[0] ?? 0.9, band.to?.[1] ?? 0.82);
      const gradient = context.createLinearGradient(start[0], start[1], end[0], end[1]);
      gradient.addColorStop(0, 'rgba(74, 120, 164, 0.03)');
      gradient.addColorStop(0.5, 'rgba(119, 206, 232, 0.28)');
      gradient.addColorStop(1, 'rgba(74, 120, 164, 0.03)');
      context.strokeStyle = gradient;
      context.lineWidth = Math.max(2, this.height * 0.012);
      context.beginPath();
      context.moveTo(...start);
      context.lineTo(...end);
      context.stroke();
    }
    for (const trial of this.layout.trial_stars || []) {
      const [x, y] = this.worldToScreen(trial.pos[0], trial.pos[1]);
      context.fillStyle = '#f5e7a8';
      context.shadowColor = '#f5e7a8';
      context.shadowBlur = 9 * this.pixelRatio;
      context.beginPath();
      context.arc(x, y, 2.2 * this.pixelRatio, 0, Math.PI * 2);
      context.fill();
    }
    context.shadowBlur = 0;
  }

  addEvents(events) {
    const now = performance.now();
    for (const event of events) {
      const id = event.actor?.type === 'patient' ? event.actor.id
        : event.target?.type === 'patient' ? event.target.id : null;
      if (!id) continue;
      const number = Number(id.slice(1));
      const index = this.patientIndex[number];
      if (index == null || index === EMPTY_INDEX) continue;
      this.rings.push({ index, born: now, kind: event.kind });
      if (event.level) this.migrate(index, number, event.level.to);
    }
    if (this.rings.length > this.maxRings) this.rings.splice(0, this.rings.length - this.maxRings);
  }

  migrate(index, number, group) {
    const targetGroup = group == null ? 5 : group;
    const cluster = this.layout.clusters?.[targetGroup];
    if (!cluster) return;
    const angle = hash(number) * Math.PI * 2;
    const radius = Math.sqrt(hash(number + 7919)) * Number(cluster.radius || 0.1);
    const x = cluster.centre[0] + Math.cos(angle) * radius;
    const y = cluster.centre[1] + Math.sin(angle) * radius;
    const old = this.worldToScreen(this.patients.positions[index * 3], this.patients.positions[index * 3 + 1]);
    this.patients.positions[index * 3] = x;
    this.patients.positions[index * 3 + 1] = y;
    this.patients.groups[index] = targetGroup;
    if (!this.baseCtx) return;
    this.baseCtx.fillStyle = '#050b14';
    this.baseCtx.fillRect(old[0] - 1, old[1] - 1, 4, 4);
    const next = this.worldToScreen(x, y);
    this.baseCtx.fillStyle = LEVEL_COLOURS[targetGroup];
    this.baseCtx.fillRect(next[0], next[1], this.patients.weights[index] > 4 ? 2 : 1, this.patients.weights[index] > 4 ? 2 : 1);
  }

  setEffects(rings, flows) {
    this.rings = rings.slice(-this.maxRings);
    this.flows = flows.slice(0, this.maxBeams);
  }

  setFlows(flows) {
    this.flows = (flows || []).slice(0, this.maxBeams);
  }

  select(patient) {
    this.selected = patient;
  }

  start() {
    if (this.running || !this.ctx) return;
    this.running = true;
    const frame = (time) => {
      if (!this.running) return;
      this.draw(time);
      this.frameHandle = requestAnimationFrame(frame);
    };
    this.frameHandle = requestAnimationFrame(frame);
  }

  draw(time = performance.now()) {
    if (!this.ctx || !this.base) return;
    this.ctx.drawImage(this.base, 0, 0);
    this.drawBeams(time);
    this.drawRings(time);
    this.drawBeacons(time);
    this.drawLabels();
    this.drawSelection(time);
    this.onFrame(time);
  }

  drawBeams(time) {
    const context = this.ctx;
    context.lineCap = 'round';
    for (const [from, to, amount] of this.flows) {
      const source = this.layout.clusters?.[from];
      const target = this.layout.clusters?.[to];
      if (!source || !target) continue;
      const start = this.worldToScreen(source.centre[0], source.centre[1]);
      const end = this.worldToScreen(target.centre[0], target.centre[1]);
      const width = (0.6 + Math.min(7, Math.log2(amount + 1) * 0.7)) * this.pixelRatio;
      context.strokeStyle = `rgba(106, 190, 222, ${Math.min(0.55, 0.12 + amount / 1000)})`;
      context.lineWidth = width;
      context.beginPath();
      context.moveTo(...start);
      context.lineTo(...end);
      context.stroke();
      const particles = 1 + Math.min(5, Math.floor(Math.log2(amount + 1)));
      context.fillStyle = '#b4f0ff';
      for (let index = 0; index < particles; index += 1) {
        const progress = (time / 2400 + index / particles + hash(from * 11 + to)) % 1;
        context.beginPath();
        context.arc(start[0] + (end[0] - start[0]) * progress, start[1] + (end[1] - start[1]) * progress, width * 0.65 + 0.7, 0, Math.PI * 2);
        context.fill();
      }
    }
  }

  drawRings(time) {
    const context = this.ctx;
    this.rings = this.rings.filter((ring) => time - (ring.born ?? time) < 1600);
    for (const ring of this.rings) {
      if (ring.index == null || !this.patients.positions) continue;
      const age = Math.max(0, (time - ring.born) / 1600);
      const x = this.patients.positions[ring.index * 3];
      const y = this.patients.positions[ring.index * 3 + 1];
      const point = this.worldToScreen(x, y);
      context.strokeStyle = `rgba(138, 224, 244, ${0.7 * (1 - age)})`;
      context.lineWidth = this.pixelRatio;
      context.beginPath();
      context.arc(point[0], point[1], (3 + age * 20) * this.pixelRatio, 0, Math.PI * 2);
      context.stroke();
    }
  }

  drawBeacons(time) {
    const context = this.ctx;
    const pulse = 0.35 + 0.35 * Math.sin(time / 350);
    let drawn = 0;
    for (let index = 0; index < this.patients.count && drawn < 200; index += 1) {
      if (!(this.patients.flags[index] & 1)) continue;
      const point = this.worldToScreen(this.patients.positions[index * 3], this.patients.positions[index * 3 + 1]);
      context.strokeStyle = `rgba(255, 163, 117, ${pulse})`;
      context.lineWidth = 1.2 * this.pixelRatio;
      context.beginPath();
      context.arc(point[0], point[1], (4 + pulse * 4) * this.pixelRatio, 0, Math.PI * 2);
      context.stroke();
      drawn += 1;
    }
  }

  drawLabels() {
    const context = this.ctx;
    context.font = `${11 * this.pixelRatio}px system-ui, sans-serif`;
    context.textAlign = 'center';
    for (const cluster of this.layout.clusters || []) {
      const point = this.worldToScreen(cluster.centre[0], cluster.centre[1] + Number(cluster.radius || 0) * 0.75);
      context.fillStyle = 'rgba(180, 204, 218, 0.64)';
      context.fillText(cluster.label, point[0], point[1]);
    }
  }

  drawSelection(time) {
    const zhouIndex = this.patientIndex[43];
    if (zhouIndex != null && zhouIndex !== EMPTY_INDEX) this.drawMarker(zhouIndex, '#ffd78a', time, false);
    if (!this.selected) return;
    const number = Number(this.selected.slice(1));
    const index = this.patientIndex[number];
    if (index == null || index === EMPTY_INDEX) return;
    this.drawMarker(index, '#f4f9ff', time, true);
  }

  drawMarker(index, colour, time, label) {
    const point = this.worldToScreen(this.patients.positions[index * 3], this.patients.positions[index * 3 + 1]);
    const radius = (6 + Math.sin(time / 250) * 1.5) * this.pixelRatio;
    this.ctx.strokeStyle = colour;
    this.ctx.lineWidth = 1.5 * this.pixelRatio;
    this.ctx.beginPath();
    this.ctx.arc(point[0], point[1], radius, 0, Math.PI * 2);
    this.ctx.stroke();
    if (label) {
      const id = this.patients.idAt(index);
      this.ctx.font = `${12 * this.pixelRatio}px system-ui, sans-serif`;
      this.ctx.textAlign = 'left';
      this.ctx.fillStyle = colour;
      this.ctx.fillText(id === 'P000043' ? '周叔 P000043' : id, point[0] + 10 * this.pixelRatio, point[1] - 8 * this.pixelRatio);
    }
  }

  handleClick(event) {
    if (!this.patients.count) return;
    const bounds = this.canvas.getBoundingClientRect();
    const x = (event.clientX - bounds.left) * this.width / bounds.width;
    const y = (event.clientY - bounds.top) * this.height / bounds.height;
    let nearest = EMPTY_INDEX;
    let distance = 12 * this.pixelRatio;
    for (let index = 0; index < this.patients.count; index += 1) {
      const point = this.worldToScreen(this.patients.positions[index * 3], this.patients.positions[index * 3 + 1]);
      const current = Math.hypot(point[0] - x, point[1] - y);
      if (current < distance) {
        distance = current;
        nearest = index;
      }
    }
    if (nearest !== EMPTY_INDEX) {
      const patient = this.patients.idAt(nearest);
      this.select(patient);
      this.onSelect(patient);
    }
  }

  destroy() {
    this.running = false;
    if (this.frameHandle != null) cancelAnimationFrame(this.frameHandle);
    this.resizeObserver?.disconnect();
    this.canvas?.removeEventListener('click', this.clickHandler);
  }
}
