/**
 * A ring picture's painting, and nothing about what it means: `ring-model.js` decides where, `memory-ring.js`
 * decides what, this draws. Ported from the EviMed memory capsule's `charts/ring/ringScene.ts`.
 *
 * - An orthographic camera in CSS pixels, the ring's group scaled to its radius: a pointer's place is the ring's
 *   place with no ray, and a frame of panels round the ring only moves its centre.
 * - One bloom, and brightness is the signal: cells, sparks and flowing light are additive.
 * - One clock, `#time`. Live, it follows animation frames; for a recording (`manual`) it moves only by `step(dt)`,
 *   so every frame is a plain function of the frames before it.
 * - A new cell is born: a spark flies to its place, the cell grows out of the ring with a ripple, and light runs
 *   along its links to what it rests on.
 */
import * as THREE from 'three';
import { EffectComposer } from 'three/addons/postprocessing/EffectComposer.js';
import { OutputPass } from 'three/addons/postprocessing/OutputPass.js';
import { RenderPass } from 'three/addons/postprocessing/RenderPass.js';
import { UnrealBloomPass } from 'three/addons/postprocessing/UnrealBloomPass.js';
import { CSS2DObject, CSS2DRenderer } from 'three/addons/renderers/CSS2DRenderer.js';
import {
  RING, TAU, along, cellReach, layoutRing, linkPath, neighbourhood, placeLabels, polar, replayClock, replayStart,
  ringHit, sparkPath, unitHash,
} from './ring-model.js';

const SPARK_S = 1.4;
const GROW_S = 0.9;
const RIPPLE_S = 1.6;
const TWEEN_S = 1.1;
const GLOW_S = 5;
const MAX_SPARKS = 96;
const MAX_RIPPLES = 24;
const LINK_STEPS = 28;
const PICK_PX = 14;
const SLOW_FRAME_MS = 34;

function tokenColour(name) {
  const value = getComputedStyle(document.documentElement).getPropertyValue(`--star-${name}`).trim();
  const colour = new THREE.Color();
  try { colour.setStyle(value || 'white'); } catch { colour.set('white'); }
  return colour;
}

const HALO_VERTEX = `attribute float size; attribute float alpha; attribute vec3 tint; varying float vAlpha; varying vec3 vTint; uniform float ratio;
  void main(){ vAlpha = alpha; vTint = tint; gl_PointSize = size * ratio; gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0); }`;
const HALO_FRAGMENT = `varying float vAlpha; varying vec3 vTint;
  void main(){ float d = length(gl_PointCoord - 0.5) * 2.0; float a = (exp(-d * d * 9.0) + exp(-d * d * 2.2) * 0.45) * vAlpha * (1.0 - smoothstep(0.7, 1.0, d)); if (a < 0.003) discard; gl_FragColor = vec4(vTint * a, a); }`;
const LINK_VERTEX = `attribute vec3 tint; attribute float along; attribute float seed; attribute float lit; attribute float flow; uniform float time;
  varying vec3 vTint; varying float vAlpha;
  void main(){ float band = flow > 0.5 ? pow(max(0.0, sin(6.2831853 * (along * 1.2 - time * 0.32 + seed))), 14.0) : 0.0;
    vAlpha = lit * (0.32 + 1.9 * band); vTint = tint; gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0); }`;
const LINK_FRAGMENT = `varying vec3 vTint; varying float vAlpha; void main(){ gl_FragColor = vec4(vTint * vAlpha, vAlpha); }`;
const THREAD_VERTEX = `attribute vec3 tint; attribute float alpha; varying vec3 vTint; varying float vAlpha;
  void main(){ vTint = tint; vAlpha = alpha; gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0); }`;
const THREAD_FRAGMENT = `varying vec3 vTint; varying float vAlpha; void main(){ gl_FragColor = vec4(vTint * vAlpha, vAlpha); }`;

const easeOutBack = (k) => 1 + 2.2 * (k - 1) ** 3 + 1.2 * (k - 1) ** 2;
const easeInOut = (k) => (k < 0.5 ? 4 * k * k * k : 1 - (-2 * k + 2) ** 3 / 2);
const clamp01 = (k) => Math.max(0, Math.min(1, k));
const turnTo = (from, to) => { let d = (to - from) % TAU; if (d > Math.PI) d -= TAU; if (d < -Math.PI) d += TAU; return d; };

const EMPTY = { segments: [], cells: [], links: [], particlesPerCell: 0, centre: { label: '', tone: 'you' } };

export class RingScene {
  #host;
  #on;
  #manual;
  #renderer;
  #labels = new CSS2DRenderer();
  #scene = new THREE.Scene();
  #camera = new THREE.OrthographicCamera(-1, 1, 1, -1, -4000, 4000);
  #composer;
  #bloom;
  #output = new OutputPass();
  #ring = new THREE.Group();
  #content = new THREE.Group();
  #dial = new THREE.Group();
  #outer = new THREE.Group();
  #halo;
  #linkMaterial;
  #threadMaterial;
  #resize;
  #measure = document.createElement('canvas').getContext('2d');
  #tones = new Map();
  #spec = EMPTY;
  #layout = layoutRing(EMPTY);
  #cells = [];
  #byId = new Map();
  #particles = [];
  #core = [];
  #links = [];
  #sparks = [];
  #ripples = [];
  #births = new Map();
  #glow = new Map();
  #tween = null;
  #cellMesh = null;
  #tips = null;
  #cloud = null;
  #threads = null;
  #threadPairs = [];
  #linkGeometry = null;
  #flows = null;
  #sparkCloud = null;
  #coreHalo = null;
  #rippleLines = [];
  #arcs = [];
  #centreLabel = null;
  #sweep = null;
  #hover = null;
  #hidden = new Set();
  #moving = true;
  #frame = { left: 0, right: 0, top: 0, bottom: 0 };
  #radius = 100;
  #time = 0;
  #spin = 0;
  #turned = 0;
  #lastSparkCheck = 0;
  #replay = null;
  #cutoff = null;
  #raf = 0;
  #last = 0;
  #bloomOn = true;
  #sampled = 0;
  #speedKnown = false;
  #sampleStart = 0;
  #labelFont = '';

  constructor(host, callbacks = {}, { manual = false } = {}) {
    this.#host = host;
    this.#on = callbacks;
    this.#manual = manual;
    this.#renderer = new THREE.WebGLRenderer({ antialias: true, powerPreference: 'high-performance', preserveDrawingBuffer: manual });
    this.#renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    this.#renderer.toneMapping = THREE.NoToneMapping;
    host.appendChild(this.#renderer.domElement);
    Object.assign(this.#labels.domElement.style, { position: 'absolute', inset: '0', pointerEvents: 'none' });
    host.appendChild(this.#labels.domElement);

    this.#scene.background = this.#tone('ground');
    this.#camera.position.set(0, 0, 1000);
    this.#scene.add(this.#ring);
    this.#ring.add(this.#dial, this.#outer, this.#content);
    this.#addSky();

    const additive = { transparent: true, depthWrite: false, depthTest: false, blending: THREE.AdditiveBlending };
    this.#halo = new THREE.ShaderMaterial({ ...additive, uniforms: { ratio: { value: this.#renderer.getPixelRatio() } }, vertexShader: HALO_VERTEX, fragmentShader: HALO_FRAGMENT });
    this.#linkMaterial = new THREE.ShaderMaterial({ ...additive, uniforms: { time: { value: 0 } }, vertexShader: LINK_VERTEX, fragmentShader: LINK_FRAGMENT });
    this.#threadMaterial = new THREE.ShaderMaterial({ ...additive, vertexShader: THREAD_VERTEX, fragmentShader: THREAD_FRAGMENT });
    this.#addInstrument();

    this.#composer = new EffectComposer(this.#renderer);
    this.#composer.addPass(new RenderPass(this.#scene, this.#camera));
    this.#bloom = new UnrealBloomPass(new THREE.Vector2(1, 1), 0.95, 0.62, 0.16);
    this.#composer.addPass(this.#bloom);
    this.#composer.addPass(this.#output);

    const canvas = this.#renderer.domElement;
    canvas.addEventListener('pointermove', this.#onPointerMove);
    canvas.addEventListener('pointerleave', this.#onPointerLeave);
    document.addEventListener('visibilitychange', this.#onVisibility);
    this.#resize = new ResizeObserver(() => { this.#fit(); if (this.#manual) this.#draw(); });
    this.#resize.observe(host);
    this.#fit();
    this.#schedule();
  }

  /** The scene's own seconds. */
  get time() { return this.#time; }

  get replaying() { return this.#replay !== null; }

  /** Whether a birth, spark or layout change is still under way. */
  get busy() { return this.#births.size > 0 || this.#sparks.length > 0 || this.#tween !== null; }

  #tone(name) {
    let colour = this.#tones.get(name);
    if (!colour) { colour = tokenColour(name); this.#tones.set(name, colour); }
    return colour;
  }

  #addSky() {
    const count = 1600;
    const positions = new Float32Array(count * 3);
    const tints = new Float32Array(count * 3);
    const sizes = new Float32Array(count);
    const alphas = new Float32Array(count);
    const colour = new THREE.Color();
    for (let i = 0; i < count; i += 1) {
      positions.set([(unitHash(`sky${i}`, 1) - 0.5) * 4000, (unitHash(`sky${i}`, 2) - 0.5) * 2400, -500], i * 3);
      colour.setHSL(0.58 + unitHash(`sky${i}`, 4) * 0.1, 0.5, 0.6);
      tints.set([colour.r, colour.g, colour.b], i * 3);
      sizes[i] = 1.2 + unitHash(`sky${i}`, 5) * 1.6;
      alphas[i] = 0.1 + unitHash(`sky${i}`, 6) * 0.28;
    }
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.BufferAttribute(positions, 3));
    geometry.setAttribute('tint', new THREE.BufferAttribute(tints, 3));
    geometry.setAttribute('size', new THREE.BufferAttribute(sizes, 1));
    geometry.setAttribute('alpha', new THREE.BufferAttribute(alphas, 1));
    const sky = new THREE.Points(geometry, new THREE.ShaderMaterial({
      transparent: true, depthWrite: false, blending: THREE.AdditiveBlending, uniforms: { ratio: { value: this.#renderer.getPixelRatio() } },
      vertexShader: HALO_VERTEX, fragmentShader: HALO_FRAGMENT,
    }));
    sky.frustumCulled = false;
    this.#scene.add(sky);
  }

  /** The instrument round the ring: guide circles, the tick ring, a dashed outer circle and the sweep. */
  #addInstrument() {
    const dim = this.#tone('hub').clone().multiplyScalar(0.22);
    const circle = (radius, opacity, group, dashed = false) => {
      const points = Array.from({ length: 241 }, (_, i) => new THREE.Vector3(...polar((i / 240) * TAU, radius), 0));
      const geometry = new THREE.BufferGeometry().setFromPoints(points);
      const material = dashed
        ? new THREE.LineDashedMaterial({ color: dim, transparent: true, opacity, dashSize: 0.012, gapSize: 0.024 })
        : new THREE.LineBasicMaterial({ color: dim, transparent: true, opacity });
      const line = new THREE.Line(geometry, material);
      if (dashed) line.computeLineDistances();
      group.add(line);
    };
    circle(RING.guide, 0.9, this.#ring);
    circle(RING.cell - 0.012, 0.7, this.#ring);
    circle(RING.ticks, 0.9, this.#ring);
    circle(RING.ticks + 0.06, 0.8, this.#outer, true);
    const ticks = [];
    for (let degree = 0; degree < 360; degree += 2) {
      const angle = (degree / 360) * TAU;
      const reach = degree % 30 === 0 ? 0.045 : 0.018;
      ticks.push(new THREE.Vector3(...polar(angle, RING.ticks), 0), new THREE.Vector3(...polar(angle, RING.ticks + reach), 0));
    }
    this.#dial.add(new THREE.LineSegments(new THREE.BufferGeometry().setFromPoints(ticks), new THREE.LineBasicMaterial({ color: dim, transparent: true, opacity: 0.9 })));
    const wedge = new THREE.CircleGeometry(RING.cell - 0.02, 48, Math.PI / 2 - 0.55, 0.55);
    this.#sweep = new THREE.Mesh(wedge, new THREE.MeshBasicMaterial({ color: this.#tone('hub'), transparent: true, opacity: 0.028, depthWrite: false, blending: THREE.AdditiveBlending }));
    this.#ring.add(this.#sweep);
    const loop = Array.from({ length: 48 }, (_, i) => new THREE.Vector3(Math.cos((i / 48) * TAU), Math.sin((i / 48) * TAU), 0));
    for (let i = 0; i < MAX_RIPPLES; i += 1) {
      const line = new THREE.LineLoop(new THREE.BufferGeometry().setFromPoints(loop), new THREE.LineBasicMaterial({ color: 0xffffff, transparent: true, opacity: 0, depthWrite: false, depthTest: false, blending: THREE.AdditiveBlending }));
      line.visible = false;
      this.#rippleLines.push(line);
      this.#ring.add(line);
    }
  }

  #points(count) {
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.BufferAttribute(new Float32Array(Math.max(1, count) * 3), 3));
    geometry.setAttribute('tint', new THREE.BufferAttribute(new Float32Array(Math.max(1, count) * 3), 3));
    geometry.setAttribute('size', new THREE.BufferAttribute(new Float32Array(Math.max(1, count)), 1));
    geometry.setAttribute('alpha', new THREE.BufferAttribute(new Float32Array(Math.max(1, count)), 1));
    geometry.setDrawRange(0, count);
    const points = new THREE.Points(geometry, this.#halo);
    points.frustumCulled = false;
    this.#content.add(points);
    return geometry;
  }

  /**
   * Everything the spec says, drawn anew. `born` names cells that arrive now: each waits `index * gap` seconds,
   * takes a spark from the centre and grows into its place; the cells already there glide to their new places.
   */
  setData(spec, { born = [], gap = 0.32 } = {}) {
    const before = new Map(this.#cells.map((cell) => [cell.spec.id, cell.angle]));
    const beforeMid = new Map(this.#layout.segments.map((segment) => [segment.id, segment.mid]));
    const flying = this.#sparks.map((spark) => ({ id: spark.target, start: spark.start, path: spark.link ? spark : null }));
    this.#clear();
    this.#spec = spec;
    const layout = layoutRing(spec);
    this.#layout = layout;
    this.#tween = before.size ? { start: this.#time, from: before, mid: beforeMid } : null;

    this.#cells = spec.cells.filter((cell) => layout.angles.has(cell.id)).map((cell, index) => ({
      spec: cell, index, angle: layout.angles.get(cell.id), reach: cellReach(cell.length), colour: this.#tone(cell.tone),
      lit: 1, flash: 0, visible: true, grow: 1, period: 3.6 + unitHash(cell.id, 21) * 3.2, phase: unitHash(cell.id, 22),
    }));
    this.#byId = new Map(this.#cells.map((cell) => [cell.spec.id, cell]));
    const bar = new THREE.PlaneGeometry(1, 1);
    bar.translate(0, 0.5, 0);
    const mesh = new THREE.InstancedMesh(bar, new THREE.MeshBasicMaterial({ color: 0xffffff, transparent: true, depthWrite: false, depthTest: false, blending: THREE.AdditiveBlending, toneMapped: false }), Math.max(1, this.#cells.length));
    mesh.count = this.#cells.length;
    mesh.frustumCulled = false;
    this.#cellMesh = mesh;
    this.#content.add(mesh);
    this.#tips = this.#points(this.#cells.length);

    this.#arcs = layout.segments.map((placed) => {
      const segment = spec.segments.find((item) => item.id === placed.id);
      const steps = Math.max(2, Math.ceil((placed.a1 - placed.a0) / 0.02));
      const points = Array.from({ length: steps + 1 }, (_, i) => new THREE.Vector3(...polar(placed.a0 + ((placed.a1 - placed.a0) * i) / steps, RING.arc), 0));
      const line = new THREE.Line(new THREE.BufferGeometry().setFromPoints(points), new THREE.LineBasicMaterial({ color: this.#tone(segment?.tone ?? 'hub'), transparent: true, opacity: 0.6 }));
      this.#content.add(line);
      const element = document.createElement('div');
      element.className = 'ring-label';
      const word = document.createElement('span');
      word.className = 'ring-label-word';
      word.textContent = segment.label;
      const count = document.createElement('span');
      count.className = 'ring-label-count';
      const code = document.createElement('span');
      code.className = 'ring-label-code';
      code.textContent = segment.code ?? '';
      code.style.color = `var(--star-${segment.tone})`;
      element.append(word, count, code);
      const label = new CSS2DObject(element);
      this.#content.add(label);
      return { id: placed.id, mid: placed.mid, line, label, element, count, code, segment, shownCount: -1 };
    });
    this.#fit();

    this.#particles = [];
    const perCell = Math.max(0, Math.floor(spec.particlesPerCell));
    for (const cell of this.#cells) {
      const placed = layout.segments.find((segment) => segment.id === cell.spec.segment);
      if (!placed) continue;
      const spread = 0.06 + 0.11 * Math.sqrt(Math.min(1, (placed.a1 - placed.a0) / Math.PI));
      // A segment with few cells keeps a cloud one can still see.
      const light = Math.max(perCell, Math.min(60, Math.ceil(90 / Math.max(1, placed.cells.length))));
      for (let k = 0; k < light; k += 1) {
        const salt = `${cell.spec.id}#${k}`;
        const radius = spread * Math.sqrt(-2 * Math.log(Math.max(1e-6, unitHash(salt, 1)))) * 0.5;
        const theta = unitHash(salt, 2) * TAU;
        this.#particles.push({
          cell: cell.index, segment: placed.id,
          base: new THREE.Vector3(placed.anchor[0] + Math.cos(theta) * radius, placed.anchor[1] + Math.sin(theta) * radius, (unitHash(salt, 3) - 0.5) * 0.2),
          swirl: unitHash(salt, 4) * TAU, speed: (unitHash(salt, 5) - 0.5) * 0.5, wobble: 0.004 + unitHash(salt, 6) * 0.012,
          size: 3 + unitHash(salt, 7) * 5.5, colour: cell.colour,
        });
      }
    }
    this.#cloud = this.#points(this.#particles.length);
    this.#threadPairs = [];
    const groups = new Map();
    this.#particles.forEach((particle, index) => {
      groups.set(particle.segment, [...(groups.get(particle.segment) ?? []), index]);
    });
    for (const members of groups.values()) {
      members.forEach((index, position) => {
        let best = -1;
        let bestDistance = Infinity;
        for (let step = 1; step <= 10 && position + step < members.length; step += 1) {
          const other = members[position + step];
          const d = this.#particles[index].base.distanceTo(this.#particles[other].base);
          if (d < bestDistance) { best = other; bestDistance = d; }
        }
        if (best >= 0 && bestDistance < 0.13) this.#threadPairs.push([index, best]);
      });
    }
    const threads = new THREE.BufferGeometry();
    threads.setAttribute('position', new THREE.BufferAttribute(new Float32Array(Math.max(1, this.#threadPairs.length) * 6), 3));
    threads.setAttribute('tint', new THREE.BufferAttribute(new Float32Array(Math.max(1, this.#threadPairs.length) * 6), 3));
    threads.setAttribute('alpha', new THREE.BufferAttribute(new Float32Array(Math.max(1, this.#threadPairs.length) * 2), 1));
    threads.setDrawRange(0, this.#threadPairs.length * 2);
    const threadLines = new THREE.LineSegments(threads, this.#threadMaterial);
    threadLines.frustumCulled = false;
    this.#content.add(threadLines);
    this.#threads = threads;

    this.#core = Array.from({ length: 280 }, (_, k) => {
      const salt = `core#${k}`;
      const radius = RING.core * Math.sqrt(-2 * Math.log(Math.max(1e-6, unitHash(salt, 1)))) * 0.5;
      const theta = unitHash(salt, 2) * TAU;
      return {
        base: new THREE.Vector3(Math.cos(theta) * radius, Math.sin(theta) * radius, (unitHash(salt, 3) - 0.5) * RING.core * 1.6),
        size: 2 + unitHash(salt, 7) * 3.5, colour: this.#tone(spec.centre.tone).clone().lerp(new THREE.Color(1, 1, 1), 0.5),
      };
    });
    this.#coreHalo = this.#points(this.#core.length + 1);
    if (spec.centre.label) {
      const element = document.createElement('div');
      element.className = 'ring-centre';
      element.textContent = spec.centre.label;
      this.#centreLabel = new CSS2DObject(element);
      this.#centreLabel.position.set(0, -RING.core - 0.075, 0);
      this.#content.add(this.#centreLabel);
    }

    this.#links = spec.links.flatMap((link) => {
      const points = linkPath(layout, link.from, link.to, LINK_STEPS);
      return points ? [{ from: link.from, to: link.to, points, colour: this.#tone(link.tone), strength: link.strength, flow: link.flow, seed: unitHash(link.id, 31) }] : [];
    });
    const geometry = new THREE.BufferGeometry();
    const size = Math.max(1, this.#links.length * LINK_STEPS * 2);
    geometry.setAttribute('position', new THREE.BufferAttribute(new Float32Array(size * 3), 3));
    geometry.setAttribute('tint', new THREE.BufferAttribute(new Float32Array(size * 3), 3));
    geometry.setAttribute('along', new THREE.BufferAttribute(new Float32Array(size), 1));
    geometry.setAttribute('seed', new THREE.BufferAttribute(new Float32Array(size), 1));
    geometry.setAttribute('flow', new THREE.BufferAttribute(new Float32Array(size), 1));
    geometry.setAttribute('lit', new THREE.BufferAttribute(new Float32Array(size), 1));
    this.#links.forEach((link, l) => {
      for (let s = 0; s < link.points.length - 1; s += 1) {
        for (let end = 0; end < 2; end += 1) {
          const v = (l * LINK_STEPS + s) * 2 + end;
          const [x, y] = link.points[s + end];
          geometry.attributes.position.setXYZ(v, x, y, 0);
          geometry.attributes.tint.setXYZ(v, link.colour.r, link.colour.g, link.colour.b);
          geometry.attributes.along.setX(v, (s + end) / (link.points.length - 1));
          geometry.attributes.seed.setX(v, link.seed);
          geometry.attributes.flow.setX(v, link.flow ? 1 : 0);
        }
      }
    });
    geometry.setDrawRange(0, this.#links.length * LINK_STEPS * 2);
    const lines = new THREE.LineSegments(geometry, this.#linkMaterial);
    lines.frustumCulled = false;
    this.#content.add(lines);
    this.#linkGeometry = geometry;
    this.#flows = this.#points(this.#links.length * 3);
    this.#sparkCloud = this.#points(MAX_SPARKS * 6);

    for (const spark of flying) {
      const cell = this.#byId.get(spark.id);
      if (cell && !spark.path) this.#launch(cell, spark.start);
    }
    // Births already waiting keep their times; new ones are staggered after them.
    for (const id of this.#births.keys()) if (!this.#byId.has(id)) this.#births.delete(id);
    born.filter((id) => this.#byId.has(id)).forEach((id, index) => {
      this.#births.set(id, { start: this.#time + 0.15 + index * gap, sparked: false, landed: null });
      this.#byId.get(id).grow = 0;
    });
    this.#applyBirths();
    this.#paint();
  }

  /** A slow turn of the whole ring, in radians a second (labels stay upright); 0 holds it still. */
  setSpin(speed) { this.#spin = Number.isFinite(speed) ? speed : 0; }

  /** Segments the reader turned off. */
  setHidden(hidden) {
    this.#hidden = new Set(hidden);
    this.#paint();
  }

  setMoving(moving) {
    this.#moving = moving;
    this.#sampled = 0;
    if (!moving) {
      this.#sparks = [];
      for (const cell of this.#cells) cell.flash = 0;
      this.#paintSparks();
    }
    this.#paint();
    this.#schedule();
  }

  setFrame(frame) {
    this.#frame = frame;
    this.#fit();
    if (this.#manual) this.#draw();
  }

  /** A spark for something that just happened to a cell: a memory recalled. */
  pulse(cellId) {
    const cell = this.#byId.get(cellId);
    if (cell && cell.visible && this.#moving) this.#launch(cell);
  }

  /** From the first cell to now, in `seconds`. False when no cell says when it began. */
  replay({ to, seconds = 12, onDate = () => {}, onEnd = () => {} } = {}) {
    const from = replayStart(this.#cells.map((cell) => cell.spec));
    if (from === null) return false;
    const times = this.#cells.map((cell) => cell.spec.at).filter((at) => at !== null);
    const clock = replayClock(times, to ?? Math.max(...times));
    this.#births.clear();
    this.#replay = { clock, start: this.#time, seconds, onDate, onEnd };
    this.#cutoff = from - 1;
    for (const cell of this.#cells) cell.grow = 0;
    this.#moving = true;
    this.#paint();
    this.#schedule();
    return true;
  }

  stopReplay() {
    if (!this.#replay) return;
    const { onEnd } = this.#replay;
    this.#replay = null;
    this.#cutoff = null;
    for (const cell of this.#cells) cell.grow = 1;
    this.#births.clear();
    this.#paint();
    onEnd();
  }

  /** One frame of a recording: `dt` seconds of the scene's clock, then drawn. */
  step(dt) {
    this.#advance(dt);
    this.#draw();
  }

  dispose() {
    cancelAnimationFrame(this.#raf);
    this.#resize.disconnect();
    document.removeEventListener('visibilitychange', this.#onVisibility);
    this.#clear();
    this.#bloom.dispose();
    this.#composer.dispose();
    this.#renderer.dispose();
    this.#renderer.domElement.remove();
    this.#labels.domElement.remove();
  }

  // ------------------------------------------------------------------------------------------------- painting

  #angleNow(cell) {
    if (!this.#tween) return cell.angle;
    const from = this.#tween.from.get(cell.spec.id);
    if (from === undefined) return cell.angle;
    const k = easeInOut(clamp01((this.#time - this.#tween.start) / TWEEN_S));
    return cell.angle - turnTo(from, cell.angle) * (1 - k);
  }

  #segmentShift(id) {
    if (!this.#tween) return 0;
    const from = this.#tween.mid.get(id);
    const placed = this.#layout.segments.find((segment) => segment.id === id);
    if (from === undefined || !placed) return 0;
    return turnTo(from, placed.mid) * (1 - easeInOut(clamp01((this.#time - this.#tween.start) / TWEEN_S)));
  }

  #focus() {
    return this.#hover ? neighbourhood(this.#spec, this.#layout, this.#hover) : null;
  }

  #paint() {
    const mesh = this.#cellMesh;
    const tips = this.#tips;
    if (!mesh || !tips) return;
    const focus = this.#focus();
    const held = this.#hover?.kind === 'cell' ? this.#hover.id : null;
    const segmentFocus = this.#hover?.kind === 'segment' ? this.#hover.id : null;
    const matrix = new THREE.Matrix4();
    const rotation = new THREE.Quaternion();
    const scale = new THREE.Vector3();
    const position = new THREE.Vector3();
    const colour = new THREE.Color();
    const axis = new THREE.Vector3(0, 0, 1);
    const width = Math.max(0.0035, Math.min(0.026, this.#layout.spacing * 0.56));
    const replaced = this.#tone('replaced');
    const counts = new Map();
    for (const cell of this.#cells) {
      const born = this.#cutoff === null || cell.spec.at === null || cell.spec.at <= this.#cutoff;
      cell.visible = !this.#hidden.has(cell.spec.segment) && born && cell.grow > 0;
      if (cell.visible) counts.set(cell.spec.segment, (counts.get(cell.spec.segment) ?? 0) + 1);
      cell.lit = cell.spec.id === held ? 2.4 : !focus ? 1 : focus.has(cell.spec.id) ? 1.7 : 0.16;
      const old = cell.spec.state === 'replaced';
      const check = cell.spec.state === 'check' ? 0.65 + 0.35 * Math.sin(this.#time * 3) : 1;
      const bright = (old ? 0.28 : 0.3 + 0.7 * cell.spec.bright) * check;
      const base = old ? replaced : cell.colour;
      colour.copy(base).multiplyScalar(cell.visible ? bright * cell.lit * (1 + cell.flash * 1.8) : 0);
      const angle = this.#angleNow(cell);
      const [x, y] = polar(angle, RING.cell);
      position.set(x, y, 0);
      rotation.setFromAxisAngle(axis, -angle);
      const grow = cell.visible ? cell.grow : 0;
      const reach = cell.reach * grow * (1 + cell.flash * 0.35);
      scale.set(width * (cell.lit > 1.5 || cell.flash > 0.3 ? 1.6 : 1) * (cell.visible ? 1 : 0), Math.max(0, reach), 1);
      matrix.compose(position, rotation, scale);
      mesh.setMatrixAt(cell.index, matrix);
      mesh.setColorAt(cell.index, colour);
      const [tx, ty] = polar(angle, RING.cell + reach + 0.012);
      tips.attributes.position.setXYZ(cell.index, tx, ty, 0);
      tips.attributes.tint.setXYZ(cell.index, base.r, base.g, base.b);
      tips.attributes.size.setX(cell.index, (6 + 6 * cell.spec.bright) * (cell.lit > 1.5 ? 1.5 : 1) * (1 + cell.flash * 1.5));
      tips.attributes.alpha.setX(cell.index, cell.visible ? Math.min(1.6, (old ? 0.12 : 0.15 + 0.6 * cell.spec.bright) * check * cell.lit * (1 + cell.flash * 2)) * grow : 0);
    }
    mesh.instanceMatrix.needsUpdate = true;
    if (mesh.instanceColor) mesh.instanceColor.needsUpdate = true;
    for (const name of ['position', 'tint', 'size', 'alpha']) tips.attributes[name].needsUpdate = true;

    if (this.#linkGeometry) {
      const lit = this.#linkGeometry.attributes.lit;
      this.#links.forEach((link, l) => {
        const ends = [this.#byId.get(link.from), this.#byId.get(link.to)];
        const gone = ends.some((cell) => !cell || !cell.visible);
        const touched = focus ? focus.has(link.from) && focus.has(link.to) && (link.from === held || link.to === held || !held) : false;
        const segmentTouched = segmentFocus ? ends.some((cell) => cell?.spec.segment === segmentFocus) : false;
        const glow = Math.max(this.#glow.get(link.from) ?? 0, this.#glow.get(link.to) ?? 0);
        const grow = Math.min(ends[0]?.grow ?? 0, ends[1]?.grow ?? 0);
        let value = gone ? 0 : (touched || segmentTouched) ? Math.min(1.4, link.strength * 2.2 + 0.3) : (focus || segmentFocus) ? link.strength * 0.15 : link.strength;
        if (!gone && glow > 0) value = Math.min(1.5, value + glow * 0.9);
        if (this.#tween) value *= clamp01((this.#time - this.#tween.start) / TWEEN_S);
        value *= clamp01(grow);
        for (let v = 0; v < LINK_STEPS * 2; v += 1) lit.setX(l * LINK_STEPS * 2 + v, value);
      });
      lit.needsUpdate = true;
    }
    for (const arc of this.#arcs) {
      const material = arc.line.material;
      const on = segmentFocus === arc.id;
      const count = counts.get(arc.id) ?? 0;
      const quiet = this.#hidden.has(arc.id) || count === 0;
      material.opacity = on ? 1 : quiet || focus || segmentFocus ? 0.2 : 0.62;
      arc.element.style.opacity = quiet ? '0.28' : on || (!focus && !segmentFocus) ? '1' : '0.45';
      // The count beside the word is what stands in the ring now: during a birth or a replay it counts up.
      const all = arc.segment.count ?? count;
      const cellsOf = this.#layout.segments.find((segment) => segment.id === arc.id)?.cells.length ?? 0;
      const shown = Math.max(0, all - (cellsOf - count));
      if (arc.shownCount !== shown) { arc.count.textContent = shown > 0 ? String(shown) : '—'; arc.shownCount = shown; }
    }
  }

  #clear() {
    this.#content.traverse((object) => {
      if (object.isInstancedMesh) object.dispose();
      object.geometry?.dispose();
      const material = object.material;
      if (material && material !== this.#halo && material !== this.#linkMaterial && material !== this.#threadMaterial) material.dispose();
      if (object.isCSS2DObject) object.element.remove();
    });
    this.#content.clear();
    this.#cells = [];
    this.#byId = new Map();
    this.#particles = [];
    this.#core = [];
    this.#links = [];
    this.#sparks = [];
    this.#arcs = [];
    this.#threadPairs = [];
    this.#centreLabel = null;
    this.#cellMesh = null;
    this.#tips = this.#cloud = this.#threads = this.#linkGeometry = this.#flows = this.#sparkCloud = this.#coreHalo = null;
  }

  // ------------------------------------------------------------------------------------------------- the frame

  #textWidth(text, size) {
    if (!this.#measure) return text.length * size;
    this.#measure.font = `${size}px ${this.#labelFont}`;
    return this.#measure.measureText(text).width;
  }

  #labelMetrics() {
    const style = getComputedStyle(this.#host);
    this.#labelFont = style.fontFamily;
    const size = Number.parseFloat(style.getPropertyValue('--ring-label-size')) || 15;
    return { size, widths: this.#arcs.map((arc) => {
      const word = this.#textWidth(arc.segment.label, size) + 8 + this.#textWidth(String(arc.segment.count ?? 0), size);
      const code = this.#textWidth(arc.segment.code ?? '', size * 0.68) * 1.25;
      return { short: word + 4, width: Math.max(word, code) + 4 };
    }) };
  }

  #fit() {
    const { clientWidth: width, clientHeight: height } = this.#host;
    if (!width || !height) return;
    this.#camera.left = -width / 2;
    this.#camera.right = width / 2;
    this.#camera.top = height / 2;
    this.#camera.bottom = -height / 2;
    this.#camera.updateProjectionMatrix();
    this.#renderer.setSize(width, height);
    this.#composer.setPixelRatio(this.#renderer.getPixelRatio());
    this.#composer.setSize(width, height);
    this.#labels.setSize(width, height);
    this.#halo.uniforms.ratio.value = this.#renderer.getPixelRatio();
    const { left, right, top, bottom } = this.#frame;
    const across = Math.max(80, width - left - right);
    const down = Math.max(80, height - top - bottom);
    const metrics = this.#labelMetrics();
    const widest = Math.max(0, ...metrics.widths.map((w) => w.width));
    const byWidth = (across / 2 - widest * 0.9 - 8) / (RING.label + 0.1);
    const byHeight = down / 2 / RING.reach;
    this.#radius = Math.max(40, Math.min(byWidth, byHeight));
    this.#ring.position.set((left - right) / 2, (bottom - top) / 2, 0);
    this.#ring.scale.setScalar(this.#radius);
    const unit = 1 / Math.max(1, this.#radius);
    const placed = placeLabels(this.#arcs.map((arc, i) => ({
      id: arc.id, mid: arc.mid, width: metrics.widths[i].width * unit, short: metrics.widths[i].short * unit, height: metrics.size * 2.4 * unit,
    })));
    for (const place of placed) {
      const arc = this.#arcs.find((item) => item.id === place.id);
      if (!arc) continue;
      arc.label.visible = place.shown;
      arc.code.style.display = place.full ? '' : 'none';
      arc.label.position.set(place.x, place.y, 0);
    }
  }

  // ------------------------------------------------------------------------------------------------- the pointer

  #toRing(px, py) {
    const { clientWidth: width, clientHeight: height } = this.#host;
    const x = (px - width / 2 - this.#ring.position.x) / this.#radius;
    const y = (height / 2 - py - this.#ring.position.y) / this.#radius;
    const cos = Math.cos(-this.#turned), sin = Math.sin(-this.#turned);
    return [x * cos - y * sin, x * sin + y * cos];
  }

  #onPointerMove = (event) => {
    const box = this.#renderer.domElement.getBoundingClientRect();
    const px = event.clientX - box.left;
    const py = event.clientY - box.top;
    const [x, y] = this.#toRing(px, py);
    const shown = new Set(this.#cells.filter((cell) => cell.visible).map((cell) => cell.spec.id));
    const hit = ringHit(this.#layout, x, y, PICK_PX / this.#radius, shown);
    if (JSON.stringify(hit) !== JSON.stringify(this.#hover)) { this.#hover = hit; this.#paint(); }
    this.#on.onHover?.(hit, px, py);
  };

  #onPointerLeave = () => {
    if (this.#hover === null) return;
    this.#hover = null;
    this.#paint();
    this.#on.onHover?.(null, 0, 0);
  };

  #onVisibility = () => this.#schedule();

  // ------------------------------------------------------------------------------------------------- the clock

  #schedule() {
    if (this.#manual) return;
    if (document.visibilityState === 'hidden') { cancelAnimationFrame(this.#raf); this.#raf = 0; return; }
    if (!this.#raf) { this.#last = performance.now(); this.#raf = requestAnimationFrame(this.#tick); }
  }

  #tick = () => {
    this.#raf = 0;
    const now = performance.now();
    const delta = Math.min(0.1, Math.max(0, (now - this.#last) / 1000));
    this.#last = now;
    this.#advance(delta);
    this.#draw();
    this.#watchSpeed();
    if (this.#moving) { this.#raf = requestAnimationFrame(this.#tick); }
  };

  #advance(delta) {
    if (!this.#moving) return;
    this.#time += delta;
    this.#turned -= this.#spin * delta;
    this.#advanceReplay();
    this.#applyBirths();
    for (const cell of this.#cells) if (cell.flash > 0) cell.flash = Math.max(0, cell.flash - delta * 0.9);
    for (const [id, value] of this.#glow) {
      const next = value - delta / GLOW_S;
      if (next <= 0) this.#glow.delete(id); else this.#glow.set(id, next);
    }
    if (this.#tween && this.#time - this.#tween.start >= TWEEN_S) this.#tween = null;
    this.#scheduleSparks(this.#time);
  }

  #draw() {
    const t = this.#time;
    this.#paint();
    this.#paintCloud(t);
    this.#paintFlows(t);
    this.#paintSparks();
    this.#paintRipples();
    this.#linkMaterial.uniforms.time.value = t;
    this.#sweep.rotation.z = -t * 0.7;
    this.#sweep.visible = Boolean(this.#spec.live);
    this.#ring.rotation.z = this.#turned;
    this.#dial.rotation.z = -t * 0.025;
    this.#outer.rotation.z = t * 0.04;
    if (this.#bloomOn) this.#composer.render();
    else this.#renderer.render(this.#scene, this.#camera);
    this.#labels.render(this.#scene, this.#camera);
  }

  #applyBirths() {
    for (const [id, birth] of this.#births) {
      const cell = this.#byId.get(id);
      if (!cell) continue;
      if (this.#time < birth.start) { cell.grow = 0; continue; }
      if (!birth.sparked) { birth.sparked = true; cell.grow = 0; this.#launch(cell, birth.start); }
      const landed = birth.start + SPARK_S * 0.8;
      if (this.#time < landed) { cell.grow = 0; continue; }
      if (birth.landed === null) {
        birth.landed = landed;
        cell.flash = 1;
        this.#glow.set(id, 1);
        this.#ripple(cell, landed);
        this.#sparkLinks(id, landed + 0.25);
        this.#on.onBorn?.(id);
      }
      const k = clamp01((this.#time - birth.landed) / GROW_S);
      cell.grow = Math.max(0.001, easeOutBack(k));
      if (k >= 1) { cell.grow = 1; this.#births.delete(id); }
    }
  }

  /** Light runs along the new cell's links, from it to what it is tied to. */
  #sparkLinks(id, start) {
    for (const link of this.#links) {
      if (link.from !== id && link.to !== id) continue;
      const other = this.#byId.get(link.from === id ? link.to : link.from);
      if (!other || other.grow <= 0 || this.#sparks.length >= MAX_SPARKS) continue;
      const points = link.from === id ? link.points : [...link.points].reverse();
      this.#sparks.push({ points, start, colour: this.#tone('spark').clone().lerp(link.colour, 0.5), target: other.spec.id, link: true });
    }
  }

  #ripple(cell, start) {
    if (this.#ripples.length >= MAX_RIPPLES) this.#ripples.shift();
    this.#ripples.push({ id: cell.spec.id, start, colour: cell.colour });
  }

  #paintRipples() {
    this.#ripples = this.#ripples.filter((ripple) => this.#time - ripple.start < RIPPLE_S && this.#byId.has(ripple.id));
    this.#rippleLines.forEach((line, index) => {
      const ripple = this.#ripples[index];
      if (!ripple || this.#time < ripple.start) { line.visible = false; return; }
      const cell = this.#byId.get(ripple.id);
      const k = (this.#time - ripple.start) / RIPPLE_S;
      const [x, y] = polar(this.#angleNow(cell), RING.cell + cell.reach * 0.6);
      line.visible = true;
      line.position.set(x, y, 0.1);
      line.scale.setScalar(0.015 + 0.14 * (1 - (1 - k) ** 3));
      line.material.color.copy(ripple.colour).lerp(new THREE.Color(1, 1, 1), 0.4);
      line.material.opacity = 0.9 * (1 - k) ** 2;
    });
  }

  #paintCloud(t) {
    const cloud = this.#cloud;
    const threads = this.#threads;
    if (!cloud || !threads) return;
    const places = cloud.attributes.position;
    const shifts = new Map(this.#layout.segments.map((segment) => [segment.id, this.#segmentShift(segment.id)]));
    this.#particles.forEach((particle, index) => {
      const cell = this.#cells[particle.cell];
      const swirl = particle.swirl + t * particle.speed;
      let x = particle.base.x + Math.cos(swirl) * particle.wobble * 2;
      let y = particle.base.y + Math.sin(swirl * 1.3) * particle.wobble * 2;
      const shift = shifts.get(particle.segment);
      if (shift) {
        const cos = Math.cos(shift), sin = Math.sin(shift);
        [x, y] = [x * cos - y * sin, x * sin + y * cos];
      }
      places.setXYZ(index, x, y, particle.base.z);
      cloud.attributes.tint.setXYZ(index, particle.colour.r, particle.colour.g, particle.colour.b);
      cloud.attributes.size.setX(index, particle.size * (1 + cell.flash));
      const seen = cell.visible ? Math.min(1, cell.grow) : 0;
      cloud.attributes.alpha.setX(index, seen * Math.min(1, (0.22 + 0.52 * cell.spec.bright + cell.flash * 0.5) * Math.min(cell.lit, 1.6) * (cell.spec.state === 'replaced' ? 0.3 : 1)));
    });
    for (const name of ['position', 'tint', 'size', 'alpha']) cloud.attributes[name].needsUpdate = true;
    this.#threadPairs.forEach(([a, b], i) => {
      const particle = this.#particles[a];
      threads.attributes.position.setXYZ(i * 2, places.getX(a), places.getY(a), places.getZ(a));
      threads.attributes.position.setXYZ(i * 2 + 1, places.getX(b), places.getY(b), places.getZ(b));
      for (let end = 0; end < 2; end += 1) threads.attributes.tint.setXYZ(i * 2 + end, particle.colour.r, particle.colour.g, particle.colour.b);
      const alpha = Math.min(cloud.attributes.alpha.getX(a), cloud.attributes.alpha.getX(b)) * 0.36;
      threads.attributes.alpha.setX(i * 2, alpha);
      threads.attributes.alpha.setX(i * 2 + 1, alpha);
    });
    for (const name of ['position', 'tint', 'alpha']) threads.attributes[name].needsUpdate = true;

    const halo = this.#coreHalo;
    if (!halo) return;
    const turn = t * 0.25;
    const cos = Math.cos(turn), sin = Math.sin(turn);
    const tone = this.#tone(this.#spec.centre.tone);
    this.#core.forEach((particle, index) => {
      const x = particle.base.x * cos - particle.base.z * sin;
      const z = particle.base.x * sin + particle.base.z * cos;
      halo.attributes.position.setXYZ(index, x, particle.base.y, z);
      halo.attributes.tint.setXYZ(index, particle.colour.r, particle.colour.g, particle.colour.b);
      halo.attributes.size.setX(index, particle.size);
      halo.attributes.alpha.setX(index, 0.3 + 0.2 * Math.sin(t * 1.7 + index));
    });
    const last = this.#core.length;
    halo.attributes.position.setXYZ(last, 0, 0, 0);
    halo.attributes.tint.setXYZ(last, tone.r, tone.g, tone.b);
    halo.attributes.size.setX(last, Math.max(36, this.#radius * 0.32));
    halo.attributes.alpha.setX(last, 0.55 + 0.12 * Math.sin(t * 1.3));
    for (const name of ['position', 'tint', 'size', 'alpha']) halo.attributes[name].needsUpdate = true;
  }

  #paintFlows(t) {
    const flows = this.#flows;
    if (!flows || !this.#linkGeometry) return;
    const lit = this.#linkGeometry.attributes.lit;
    let index = 0;
    this.#links.forEach((link, l) => {
      const strength = link.flow ? lit.getX(l * LINK_STEPS * 2) : 0;
      const k = (t * 0.12 + link.seed) % 1;
      for (let tail = 0; tail < 3; tail += 1) {
        const [x, y] = along(link.points, Math.max(0, k - tail * 0.025));
        flows.attributes.position.setXYZ(index, x, y, 0);
        flows.attributes.tint.setXYZ(index, link.colour.r, link.colour.g, link.colour.b);
        flows.attributes.size.setX(index, tail ? 4.5 - tail : 7);
        flows.attributes.alpha.setX(index, strength * (tail ? 0.45 / tail : 1) * Math.sin(Math.PI * k));
        index += 1;
      }
    });
    for (const name of ['position', 'tint', 'size', 'alpha']) flows.attributes[name].needsUpdate = true;
  }

  /** Cells recalled lately send a spark each period; and now and then any cell, so a quiet ring still breathes. */
  #scheduleSparks(t) {
    const before = this.#lastSparkCheck;
    this.#lastSparkCheck = t;
    if (this.#replay) return;
    for (const cell of this.#cells) {
      if (!cell.spec.spark || !cell.visible) continue;
      const beats = Math.floor((t + cell.phase * cell.period) / cell.period) - Math.floor((before + cell.phase * cell.period) / cell.period);
      if (beats > 0 && t > 0.5) this.#launch(cell);
    }
  }

  #launch(cell, start = this.#time) {
    const points = sparkPath(this.#layout, cell.spec.id);
    if (!points || this.#sparks.length >= MAX_SPARKS) return;
    this.#sparks.push({ points, start, colour: this.#tone('spark').clone().lerp(cell.colour, 0.35), target: cell.spec.id, link: false });
  }

  #paintSparks() {
    const cloud = this.#sparkCloud;
    if (!cloud) return;
    let index = 0;
    this.#sparks = this.#sparks.filter((spark) => {
      const cell = this.#byId.get(spark.target);
      if (!cell || this.#hidden.has(cell.spec.segment)) return false;
      const k = (this.#time - spark.start) / (spark.link ? SPARK_S * 1.1 : SPARK_S);
      if (k < 0) return true;
      if (k >= 1) {
        if (cell.visible) cell.flash = Math.max(cell.flash, spark.link ? 0.6 : 1);
        return false;
      }
      const eased = k < 0.5 ? 2 * k * k : 1 - (-2 * k + 2) ** 2 / 2;
      if (index + 6 > MAX_SPARKS * 6) return true;
      for (let tail = 0; tail < 6; tail += 1) {
        const [x, y] = along(spark.points, Math.max(0, eased - tail * 0.03));
        cloud.attributes.position.setXYZ(index, x, y, 0.05);
        cloud.attributes.tint.setXYZ(index, spark.colour.r, spark.colour.g, spark.colour.b);
        cloud.attributes.size.setX(index, tail ? 11 - tail : 20);
        cloud.attributes.alpha.setX(index, (tail ? 0.7 / tail : 1.4) * Math.min(1, k * 6));
        index += 1;
      }
      return true;
    });
    for (let rest = index; rest < MAX_SPARKS * 6; rest += 1) cloud.attributes.alpha.setX(rest, 0);
    for (const name of ['position', 'tint', 'size', 'alpha']) cloud.attributes[name].needsUpdate = true;
  }

  #advanceReplay() {
    if (!this.#replay) return;
    const { clock, start, seconds, onDate } = this.#replay;
    // The last tenth holds the finished ring.
    const k = clamp01((this.#time - start - 0.4) / (seconds * 0.88));
    const before = this.#cutoff;
    const cutoff = clock(k);
    this.#cutoff = Math.max(before, cutoff);
    let order = 0;
    for (const cell of this.#cells) {
      const at = cell.spec.at;
      const arrives = at === null ? before < clock(0) : at > before && at <= this.#cutoff;
      if (arrives && !this.#births.has(cell.spec.id) && cell.grow <= 0) {
        this.#births.set(cell.spec.id, { start: this.#time + (order % 24) * 0.045, sparked: false, landed: null });
        order += 1;
      }
    }
    onDate(this.#cutoff);
    if (this.#time - start >= seconds) this.stopReplay();
  }

  /** The first sixty frames say whether this machine holds the picture; if not it gives up the bloom, once. */
  #watchSpeed() {
    if (!this.#bloomOn || this.#speedKnown) return;
    if (this.#sampled === 0) this.#sampleStart = performance.now();
    this.#sampled += 1;
    if (this.#sampled < 60) return;
    this.#speedKnown = true;
    if ((performance.now() - this.#sampleStart) / this.#sampled <= SLOW_FRAME_MS) return;
    this.#bloomOn = false;
    this.#renderer.setPixelRatio(1);
    this.#fit();
  }
}
