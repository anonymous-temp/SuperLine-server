/**
 * Parser for the SLST version-1 star buffer (06-population.md).
 * Typed arrays retain the packed data without allocating an object per star.
 */
export const STAR_MAGIC = 0x534c5354;
export const STAR_STRIDE = 20;

export function parseStarBinary(input, prefix = 'P') {
  const buffer = input instanceof ArrayBuffer ? input
    : input.buffer.slice(input.byteOffset, input.byteOffset + input.byteLength);
  if (buffer.byteLength < 16) throw new RangeError('Star header is truncated');
  const view = new DataView(buffer);
  const magic = view.getUint32(0, true);
  const version = view.getUint32(4, true);
  const count = view.getUint32(8, true);
  const stride = view.getUint32(12, true);
  if (magic !== STAR_MAGIC) throw new RangeError('Invalid star magic');
  if (version !== 1) throw new RangeError(`Unsupported star version ${version}`);
  if (stride !== STAR_STRIDE) throw new RangeError(`Unsupported star stride ${stride}`);
  if (buffer.byteLength !== 16 + count * stride) throw new RangeError('Star payload is truncated');

  const positions = new Float32Array(count * 3);
  const ids = new Uint32Array(count);
  const groups = new Uint8Array(count);
  const weights = new Uint8Array(count);
  const flags = new Uint16Array(count);
  for (let index = 0, offset = 16; index < count; index += 1, offset += stride) {
    positions[index * 3] = view.getFloat32(offset, true);
    positions[index * 3 + 1] = view.getFloat32(offset + 4, true);
    positions[index * 3 + 2] = view.getFloat32(offset + 8, true);
    ids[index] = view.getUint32(offset + 12, true);
    groups[index] = view.getUint8(offset + 16);
    weights[index] = view.getUint8(offset + 17);
    flags[index] = view.getUint16(offset + 18, true);
  }
  return {
    count, positions, ids, groups, weights, flags,
    idAt(index, kind = prefix) { return `${kind}${String(ids[index]).padStart(6, '0')}`; },
  };
}

export async function fetchStars(url, options = {}) {
  const response = await (options.fetchFn || fetch)(url, { credentials: 'same-origin', signal: options.signal });
  if (!response.ok) throw new Error(`Star request failed: ${response.status}`);
  return parseStarBinary(await response.arrayBuffer(), options.prefix || 'P');
}
