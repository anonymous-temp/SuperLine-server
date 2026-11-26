import * as THREE from '../../vendor/three/three.module.min.js';

export const PATIENT_COLOURS = ['#79e6ce', '#bce0a4', '#6dcaf8', '#c2b4ef', '#ebaf88', '#9babc1'];
// Disease grouping: one hue family per disease block, the state ramps from settled to unsettled.
export const DISEASE_PALETTES = [
  ['#79e6ce', '#8fd9b6', '#6dcaf8', '#9fb5f2', '#b9a2ee', '#7d8797'],
  ['#ffd59e', '#f5b07a', '#ff7f7a', '#c98a8a'],
  ['#c6e98a', '#e7d27c', '#f09a83', '#9a8f86'],
];
export function clusterColour(layout, cluster) {
  if (layout.mode !== 'disease') return PATIENT_COLOURS[cluster.colour_index];
  const block = layout.clusters.filter((row) => row.disease === cluster.disease);
  const diseases = [...new Set(layout.clusters.map((row) => row.disease))];
  const palette = DISEASE_PALETTES[diseases.indexOf(cluster.disease) % DISEASE_PALETTES.length];
  if (cluster.unassessed) return palette.at(-1);
  return palette[Math.min(block.indexOf(cluster), palette.length - 2)];
}
export const DOCTOR_COLOURS = ['#638bc7', '#6c9dd5', '#779fcc', '#6280b4',
  '#7495cf', '#698cc6', '#7795bf', '#7086b8'];
export const TRIAL_COLOUR = '#ffe1a0';
export const FRONTIER_COLOUR = '#77d6d8';

const pointVertex = `
  attribute float spark;
  uniform float opacity;
  uniform float unit;
  uniform float size;
  uniform float maxSize;
  uniform float depthFade;
  varying float intensity;

  void main() {
    vec4 eye = modelViewMatrix * vec4(position, 1.0);
    gl_Position = projectionMatrix * eye;
    float eyeDepth = max(1.0, -eye.z);
    float depthScale = 218.0 / eyeDepth;
    float variation = 0.76 + spark * 0.45 + step(0.97, spark) * 0.24;
    gl_PointSize = unit * clamp(size * depthScale * variation, 1.0, maxSize);
    float distanceRatio = eyeDepth / 28.0;
    float fade = mix(1.0, 1.0 / (1.0 + distanceRatio * distanceRatio), depthFade);
    intensity = opacity * fade * (0.28 + spark * 0.61 + step(0.96, spark) * 0.65);
  }
`;

const pointFragment = `
  uniform vec3 tint;
  uniform float feather;
  varying float intensity;

  void main() {
    vec2 p = gl_PointCoord * 2.0 - 1.0;
    float distanceSquared = dot(p, p);
    if (distanceSquared >= 1.0) discard;
    float falloff = 1.0 - distanceSquared;
    gl_FragColor = vec4(tint, min(1.0, pow(falloff, feather) * intensity));
  }
`;

const ribbonVertex = `
  attribute vec2 strip;
  varying vec2 ribbon;

  void main() {
    ribbon = strip;
    gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
  }
`;

const ribbonFragment = `
  varying vec2 ribbon;
  uniform vec3 tint;
  uniform float opacity;

  void main() {
    float crossfade = max(0.0, 1.0 - abs(ribbon.x));
    float ends = smoothstep(0.0, 0.17, ribbon.y) * smoothstep(0.0, 0.17, 1.0 - ribbon.y);
    gl_FragColor = vec4(tint, crossfade * crossfade * ends * opacity);
  }
`;

export function randomUnit(number) {
  const first = Math.imul(number ^ (number >>> 16), 0x7feb352d);
  const second = Math.imul(first ^ (first >>> 15), 0x846ca68b);
  return ((second ^ (second >>> 16)) >>> 0) / 0x100000000;
}

function material(colour, opacity, vertexShader, fragmentShader, uniforms = {}) {
  return new THREE.ShaderMaterial({
    vertexShader,
    fragmentShader,
    uniforms: {
      // The additive canvas is composited over the page in display colour space.
      tint: { value: new THREE.Color(colour).convertLinearToSRGB() },
      opacity: { value: opacity },
      ...uniforms,
    },
    transparent: true,
    blending: THREE.AdditiveBlending,
    depthWrite: false,
    depthTest: false,
    toneMapped: false,
  });
}

function layer(root, object, opacity) {
  root.add(object);
  return { object, opacity };
}

export function starLayer(root, positions, ids, colour, style, unit) {
  const spark = Float32Array.from(ids, randomUnit);
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute('position', new THREE.BufferAttribute(positions, 3));
  geometry.setAttribute('spark', new THREE.BufferAttribute(spark, 1));
  const shader = material(colour, style.opacity, pointVertex, pointFragment, {
    unit,
    size: { value: style.size },
    maxSize: { value: style.maxSize },
    feather: { value: style.feather ?? 1.85 },
    depthFade: { value: style.depthFade ?? 0 },
  });
  if (style.blending !== undefined) shader.blending = style.blending;
  return layer(root, new THREE.Points(geometry, shader), style.opacity);
}

export function ribbonLayer(root, curve, width, colour, opacity, segments = 48) {
  const positions = new Float32Array((segments + 1) * 6);
  const strip = new Float32Array((segments + 1) * 4);
  const indices = [];
  const direction = new THREE.Vector3();
  for (let segment = 0; segment <= segments; segment += 1) {
    const progress = segment / segments;
    const point = curve.getPoint(progress);
    const before = curve.getPoint(Math.max(0, progress - 0.002));
    const after = curve.getPoint(Math.min(1, progress + 0.002));
    direction.set(before.y - after.y, after.x - before.x, 0).normalize();
    direction.multiplyScalar(width * (0.62 + 0.38 * Math.sin(Math.PI * progress)) / 2);
    positions.set([point.x - direction.x, point.y - direction.y, point.z,
      point.x + direction.x, point.y + direction.y, point.z], segment * 6);
    strip.set([-1, progress, 1, progress], segment * 4);
    const vertex = segment * 2;
    if (segment < segments) indices.push(vertex, vertex + 1, vertex + 2, vertex + 1, vertex + 3, vertex + 2);
  }

  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute('position', new THREE.BufferAttribute(positions, 3));
  geometry.setAttribute('strip', new THREE.BufferAttribute(strip, 2));
  geometry.setIndex(indices);
  const shader = material(colour, opacity, ribbonVertex, ribbonFragment);
  shader.side = THREE.DoubleSide;
  shader.forceSinglePass = true;
  return layer(root, new THREE.Mesh(geometry, shader), opacity);
}

export function removeObject(object) {
  object.removeFromParent();
  object.traverse((node) => {
    node.geometry?.dispose();
    node.material?.dispose();
  });
}

export function curveBetween(from, to, lift = 8) {
  const start = new THREE.Vector3(...from);
  const end = new THREE.Vector3(...to);
  const middle = start.clone().lerp(end, 0.5);
  middle.y += lift;
  middle.z += lift * 0.4;
  return new THREE.QuadraticBezierCurve3(start, middle, end);
}

export function stroke(parent, points, colour, opacity, dashed = false) {
  const Style = dashed ? THREE.LineDashedMaterial : THREE.LineBasicMaterial;
  const material = new Style({
    color: colour, transparent: true, opacity, depthWrite: false,
    blending: THREE.AdditiveBlending, ...(dashed ? { dashSize: 0.8, gapSize: 0.8 } : {}),
  });
  const geometry = new THREE.BufferGeometry().setFromPoints(points);
  const line = new THREE.Line(geometry, material);
  if (dashed) line.computeLineDistances();
  parent.add(line);
  return line;
}

export function fade(entry, fraction) {
  entry.object.material.uniforms.opacity.value = entry.opacity * fraction;
  entry.object.visible = fraction > 0;
}

export class MovingStars {
  constructor(root, capacity, colour, style, unit) {
    this.positions = new Float32Array(capacity * 3);
    this.entry = starLayer(root, this.positions, Array.from({ length: capacity }, (_, i) => i), colour, style, unit);
    this.geometry = this.entry.object.geometry;
    this.attribute = this.geometry.getAttribute('position').setUsage(THREE.DynamicDrawUsage);
    this.entry.object.frustumCulled = false;
    this.geometry.setDrawRange(0, 0);
    this.capacity = capacity;
  }

  update(points) {
    const count = Math.min(points.length, this.capacity);
    for (let index = 0; index < count; index += 1) this.positions.set(points[index], index * 3);
    this.attribute.needsUpdate = count > 0;
    this.geometry.setDrawRange(0, count);
    this.entry.object.visible = count > 0;
  }
}
