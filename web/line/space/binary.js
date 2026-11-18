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
    weights: new Uint8Array(size),
    flags: new Uint16Array(size),
  }));
  counts.fill(0);
  for (let offset = HEADER_BYTES; offset < buffer.byteLength; offset += STAR_BYTES) {
    const group = view.getUint8(offset + 16);
    const index = counts[group]++;
    const { positions, ids, weights, flags } = groups[group];
    positions[index * 3] = view.getFloat32(offset, true);
    positions[index * 3 + 1] = view.getFloat32(offset + 4, true);
    positions[index * 3 + 2] = view.getFloat32(offset + 8, true);
    ids[index] = view.getUint32(offset + 12, true);
    weights[index] = view.getUint8(offset + 17);
    flags[index] = view.getUint16(offset + 18, true);
  }
  return groups;
}

export function patientLabel(number) {
  return `P${String(number).padStart(6, '0')}`;
}
