import * as THREE from 'three';
import { PATIENT_COLOURS, DOCTOR_COLOURS, TRIAL_COLOUR, FRONTIER_COLOUR,
  randomUnit, starLayer, ribbonLayer, fade as show } from '../graphics.js';

export { PATIENT_COLOURS, DOCTOR_COLOURS, TRIAL_COLOUR, FRONTIER_COLOUR } from '../graphics.js';

function glow(root, centre, colour, radius, unit) {
  return starLayer(root, new Float32Array(centre), [7], colour, {
    opacity: 0.12, size: radius * 8.6, maxSize: 195, feather: 3.4,
  }, unit);
}

function createFlows(root, groups, beams, unit) {
  const maximum = Math.max(...beams.map((beam) => beam.flow));
  const tracks = [];
  const layers = beams.map((beam) => {
    const from = new THREE.Vector3(...groups[beam.from].centre);
    const to = new THREE.Vector3(...groups[beam.to].centre);
    const middle = from.clone().lerp(to, 0.5);
    middle.y += beam.from % 2 === 0 ? 4 : -4;
    middle.z += 5;
    const curve = new THREE.QuadraticBezierCurve3(from, middle, to);
    const proportion = beam.flow / maximum;
    const count = Math.round(5 + 10 * proportion);
    for (let index = 0; index < count; index += 1) {
      tracks.push({
        curve,
        phase: (index + randomUnit(tracks.length + 19) * 0.66) / count,
        speed: 0.075 + proportion * 0.037,
      });
    }
    return ribbonLayer(root, curve, 0.38 + proportion * 1.55, '#88c2ca', 0.16 + proportion * 0.13);
  });

  const positions = new Float32Array(tracks.length * 3);
  const dots = starLayer(root, positions, tracks.keys(), '#b8eee7', {
    opacity: 0.68, size: 2.65, maxSize: 4.0,
  }, unit);
  const attribute = dots.object.geometry.getAttribute('position');
  attribute.setUsage(THREE.DynamicDrawUsage);
  dots.object.frustumCulled = false;
  layers.push(dots);

  const point = new THREE.Vector3();
  function move(time) {
    tracks.forEach(({ curve, phase, speed }, index) => {
      curve.getPoint((phase + time * speed) % 1, point).toArray(positions, index * 3);
    });
    attribute.needsUpdate = true;
  }

  return { layers, move };
}

function createFrontier(root, { path, width }, unit) {
  const curve = new THREE.CatmullRomCurve3(path.map((position) => new THREE.Vector3(...position)));
  const count = 880;
  const positions = new Float32Array(count * 3);
  const point = new THREE.Vector3();
  for (let index = 0; index < count; index += 1) {
    curve.getPoint((index + randomUnit(index + 911)) / count, point);
    const spread = Math.sin(Math.PI * index / count);
    point.y += spread * width * (randomUnit(index + 311) - randomUnit(index + 621));
    point.z += (randomUnit(index + 788) - 0.5) * width * 3.2;
    point.toArray(positions, index * 3);
  }
  return [
    ribbonLayer(root, curve, width * 2.7, FRONTIER_COLOUR, 0.09, 96),
    ribbonLayer(root, curve, width * 0.79, FRONTIER_COLOUR, 0.23, 96),
    starLayer(root, positions, Uint32Array.from({ length: count }, (_, index) => index), FRONTIER_COLOUR, {
      opacity: 0.45, size: 1.88, maxSize: 3,
    }, unit),
  ];
}

export function createMap({ layout, patients, doctors }) {
  const scene = new THREE.Scene();
  const root = new THREE.Group();
  scene.add(root);
  const unit = { value: 1 };
  const stars = layout.clusters.map((group) => {
    const colour = PATIENT_COLOURS[group.colour_index];
    const { positions, ids } = patients[group.key];
    return [
      glow(root, group.centre, colour, group.radius, unit),
      starLayer(root, positions, ids, colour, { opacity: 0.31, size: 2.05, maxSize: 3.9 }, unit),
    ];
  });
  const doctorStars = layout.doctor_clusters.map((group) => {
    const { positions, ids } = doctors[group.key];
    return starLayer(root, positions, ids, DOCTOR_COLOURS[group.colour_index], {
      opacity: 0.27, size: 1.94, maxSize: 3.4,
    }, unit);
  });
  const doctorGlow = starLayer(root, new Float32Array(layout.doctor_clusters.flatMap(
    (group) => group.centre
  )), layout.doctor_clusters.keys(), '#6e9ddd', {
    opacity: 0.1, size: 67, maxSize: 110, feather: 3.4,
  }, unit);
  const trials = starLayer(root, new Float32Array(layout.trial_stars.flatMap((trial) => trial.pos)),
    layout.trial_stars.keys(), TRIAL_COLOUR, { opacity: 1.55, size: 10.5, maxSize: 14, feather: 2.65 }, unit);
  const flows = createFlows(root, layout.clusters, layout.beams, unit);
  const frontier = createFrontier(root, layout.frontier_band, unit);
  const background = [...doctorStars, doctorGlow, trials, ...flows.layers, ...frontier];

  const highlight = starLayer(root, new Float32Array(3), [12], '#f5faff', {
    opacity: 1.55, size: 3, maxSize: 9,
  }, unit);
  highlight.object.frustumCulled = false;
  highlight.object.visible = false;

  function detail(group, data) {
    const entry = starLayer(root, data.positions, data.ids, PATIENT_COLOURS[group.colour_index], {
      opacity: 0.58, size: 0.38, maxSize: 5.1, depthFade: 0.72,
    }, unit);
    show(entry, 0);
    return entry;
  }

  function focus(key, amount, entry) {
    const reveal = THREE.MathUtils.smoothstep(amount, 0.56, 0.94);
    for (const [index, [halo, representatives]] of stars.entries()) {
      show(representatives, index === key ? 1 - reveal : 1 - 0.9 * amount);
      show(halo, 1 - 0.85 * amount);
    }
    for (const distant of background) show(distant, 1 - 0.92 * amount);
    show(entry, reveal);
  }

  function mark(positions, index) {
    highlight.object.visible = index >= 0;
    if (index < 0) return;
    const attribute = highlight.object.geometry.getAttribute('position');
    attribute.setXYZ(0, positions[index * 3], positions[index * 3 + 1], positions[index * 3 + 2]);
    attribute.needsUpdate = true;
  }

  return { scene, root, unit, moveFlows: flows.move, detail, focus, mark };
}
