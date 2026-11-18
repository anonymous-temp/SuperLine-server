import { decodeStars } from '../binary.js';

export { decodeStars, patientLabel } from '../binary.js';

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
