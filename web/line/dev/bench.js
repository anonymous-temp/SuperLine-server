/** Local 2D benchmark. Uses the production renderer and does not call any API. */
import { FlatCanvas, patientPosition } from '../flat/canvas.js';

const paletteLabels = ['干爽', '基本干爽', '轻度漏尿', '中度漏尿', '重度漏尿', '未评估'];
const departments = ['泌尿外科', '肿瘤内科', '放疗科', '内分泌科', '全科', '康复科', '检验科', '影像科'];
const layout = {
  clusters: paletteLabels.map((label, key) => ({
    key, label, centre: [-80 + key * 32, key % 2 ? 22 : -14, 0], radius: 12,
  })),
  doctor_clusters: departments.map((label, key) => ({
    key, label, centre: [-84 + key * 24, 57 + key % 2 * 14, 0], radius: 8,
  })),
  trial_stars: [{ pos: [-41, 37, 0] }, { pos: [56, 40, 0] }],
  frontier_band: { centre: [0, -48, 0], radius: 85, width: 8 },
};

export function makeBenchStars(count, clusters, prefix) {
  const positions = new Float32Array(count * 3);
  const ids = new Uint32Array(count);
  const groups = new Uint8Array(count);
  for (let index = 0; index < count; index += 1) {
    const number = index + 1;
    const group = index % clusters.length;
    positions.set(patientPosition(number, clusters[group]), index * 3);
    groups[index] = group;
    ids[index] = number;
  }
  return {
    count, positions, ids, groups,
    weights: new Uint8Array(count).fill(1), flags: new Uint16Array(count),
    idAt(index) { return `${prefix}${String(ids[index]).padStart(6, '0')}`; },
  };
}

function run() {
  const fps = document.getElementById('fps');
  const element = document.getElementById('bench-canvas');
  let first = 0;
  let frames = 0;
  const renderer = new FlatCanvas({
    canvas: element,
    onFrame(time) {
      if (!first) first = time;
      frames += 1;
      const elapsed = time - first;
      if (elapsed >= 1000) {
        fps.textContent = `${((frames - 1) * 1000 / elapsed).toFixed(1)} 帧/秒`;
        frames = 1;
        first = time;
      }
      // Keep every slot active and distribute the ring ages across their lifespan.
      for (const ring of renderer.rings) if (time - ring.born > 1500) ring.born = time;
      for (const beam of renderer.flows) if (time - beam.born > 2300) beam.born = time;
    },
  });
  if (!renderer.ctx) {
    fps.textContent = '当前设备无法显示画布';
    return;
  }
  renderer.setData({
    patients: makeBenchStars(400_000, layout.clusters, 'P'),
    doctors: makeBenchStars(300_000, layout.doctor_clusters, 'D'), layout,
  });
  const now = performance.now();
  renderer.levels = Array(6).fill(400_000 / 6);
  renderer.setEffects(
    Array.from({ length: 600 }, (_, i) => ({ index: i * 659 % 400_000, born: now - i * 2.2 })),
    Array.from({ length: 40 }, (_, i) => [i % 6, (i + 1 + Math.floor(i / 6) % 5) % 6, 80 + i * 41]),
  );
  renderer.setBeacons(Array.from({ length: 200 }, (_, i) => ({ patient: renderer.patients.idAt(i * 131) })));
  fps.textContent = '正在测量帧率';
  renderer.start();
}

if (typeof document !== 'undefined') requestAnimationFrame(() => requestAnimationFrame(run));
