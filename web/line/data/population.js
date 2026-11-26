/**
 * Population data shared by both views. Flat patients use the paged full-cluster
 * feed; spatial consumers can request representative stars directly.
 */
import { getJson } from './api.js';
import { fetchStars, parseStarBinary } from './binary.js';

export const UNASSESSED_LABEL = '未评估（缺尿控评估）';
export const isUnassessed = (mode, key, layout) => {
  const cluster = layout?.clusters?.[key];
  if (cluster && 'unassessed' in cluster) return Boolean(cluster.unassessed);
  return mode === 'level' && key === 5;
};

export function fetchLayout(mode, options) {
  return getJson(`/api/v1/layout?mode=${encodeURIComponent(mode)}`, options);
}

export function fetchOverview(mode, options) {
  return fetchStars(`/api/v1/stars/overview.bin?mode=${encodeURIComponent(mode)}`, options);
}

export function fetchDoctors(options) {
  return fetchStars('/api/v1/doctors/overview.bin', { ...options, prefix: 'D' });
}

export function concatenateStars(parts) {
  const capacity = parts.reduce((size, part) => size + part.count, 0);
  const positions = new Float32Array(capacity * 3);
  const ids = new Uint32Array(capacity);
  const groups = new Uint8Array(capacity);
  const weights = new Uint8Array(capacity);
  const flags = new Uint16Array(capacity);
  const seen = new Set();
  let count = 0;
  for (const part of parts) {
    for (let i = 0; i < part.count; i += 1) {
      const id = part.ids[i];
      if (seen.has(id)) continue;
      seen.add(id);
      positions[count * 3] = part.positions[i * 3];
      positions[count * 3 + 1] = part.positions[i * 3 + 1];
      positions[count * 3 + 2] = part.positions[i * 3 + 2];
      ids[count] = id;
      groups[count] = part.groups[i];
      weights[count] = part.weights[i];
      flags[count] = part.flags[i];
      count += 1;
    }
  }
  return {
    count, positions: positions.subarray(0, count * 3), ids: ids.subarray(0, count),
    groups: groups.subarray(0, count), weights: weights.subarray(0, count), flags: flags.subarray(0, count),
    idAt(index) { return `P${String(ids[index]).padStart(6, '0')}`; },
  };
}

export async function fetchCluster(mode, group, options = {}) {
  const pages = [];
  let offset = 0;
  while (true) {
    const query = new URLSearchParams({ mode, group, offset });
    const response = await (options.fetchFn || fetch)(`/api/v1/stars/cluster.bin?${query}`, {
      credentials: 'same-origin', cache: 'no-store', signal: options.signal,
    });
    if (!response.ok) throw new Error(`Star request failed: ${response.status}`);
    pages.push(parseStarBinary(await response.arrayBuffer()));
    const next = response.headers.get('X-Next-Offset');
    if (next == null) break;
    const nextOffset = Number(next);
    if (!Number.isSafeInteger(nextOffset) || nextOffset <= offset) throw new Error('Invalid cluster cursor');
    offset = nextOffset;
  }
  return pages.length === 1 ? pages[0] : concatenateStars(pages);
}

export async function fetchFlatPatients(mode, layout, options) {
  const clusters = await Promise.all(layout.clusters.map(({ key }) => fetchCluster(mode, key, options)));
  return concatenateStars(clusters);
}
