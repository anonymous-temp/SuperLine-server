const HEADER_BYTES = 16;
const STAR_BYTES = 20;
const MAGIC = 0x534c5354;

export function decodeStars(buffer, groupCount) {
  if (buffer.byteLength < HEADER_BYTES) throw new Error('Truncated star header');
  const view = new DataView(buffer);
  const count = view.getUint32(8, true);
  if (view.getUint32(0, true) !== MAGIC || view.getUint32(4, true) !== 1 ||
      view.getUint32(12, true) !== STAR_BYTES) {
    throw new Error('Invalid star header');
  }
  if (buffer.byteLength !== HEADER_BYTES + count * STAR_BYTES) {
    throw new Error('Invalid star file size');
  }

  const counts = new Uint32Array(groupCount);
  for (let offset = HEADER_BYTES; offset < buffer.byteLength; offset += STAR_BYTES) {
    const group = view.getUint8(offset + 16);
    if (group >= groupCount) throw new Error('Invalid star group');
    counts[group] += 1;
  }
  const groups = Array.from(counts, (size) => ({
    positions: new Float32Array(size * 3),
    ids: new Uint32Array(size),
  }));
  counts.fill(0);
  for (let offset = HEADER_BYTES; offset < buffer.byteLength; offset += STAR_BYTES) {
    const group = view.getUint8(offset + 16);
    const index = counts[group]++;
    const { positions, ids } = groups[group];
    positions[index * 3] = view.getFloat32(offset, true);
    positions[index * 3 + 1] = view.getFloat32(offset + 4, true);
    positions[index * 3 + 2] = view.getFloat32(offset + 8, true);
    ids[index] = view.getUint32(offset + 12, true);
  }
  return groups;
}

export function patientLabel(number) {
  return `P${String(number).padStart(6, '0')}`;
}

async function requestAsset(filename, signal) {
  const response = await fetch(new URL(`./data/${filename}`, import.meta.url), { signal });
  if (!response.ok) throw new Error(`HTTP ${response.status} for ${filename}`);
  return response;
}

export async function loadMap() {
  const [layout, patients, doctors] = await Promise.all([
    requestAsset('layout.json').then((response) => response.json()),
    requestAsset('overview.bin').then((response) => response.arrayBuffer()),
    requestAsset('doctors.bin').then((response) => response.arrayBuffer()),
  ]);
  return {
    layout,
    patients: decodeStars(patients, layout.clusters.length),
    doctors: decodeStars(doctors, layout.doctor_clusters.length),
  };
}

export async function loadCluster(group, groupCount, signal) {
  const response = await requestAsset(`cluster-${group.key}.bin`, signal);
  const groups = decodeStars(await response.arrayBuffer(), groupCount);
  const selected = groups[group.key];
  if (selected.ids.length !== group.count || groups.some(
    (other, index) => index !== group.key && other.ids.length !== 0
  )) {
    throw new Error('Unexpected cluster contents');
  }
  return selected;
}
