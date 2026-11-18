import assert from 'node:assert/strict';
import test from 'node:test';
import { concatenateStars, fetchCluster } from '../data/population.js';
import { STAR_MAGIC } from '../data/binary.js';

function packed(ids) {
  const bytes = new ArrayBuffer(16 + 20 * ids.length);
  const view = new DataView(bytes);
  [STAR_MAGIC, 1, ids.length, 20].forEach((value, index) => view.setUint32(index * 4, value, true));
  ids.forEach((id, index) => {
    view.setUint32(28 + index * 20, id, true);
    view.setUint8(33 + index * 20, 1);
  });
  return bytes;
}

test('cluster loading follows S2 pagination and retains real IDs', async () => {
  const offsets = [];
  const stars = await fetchCluster('level', 2, { fetchFn: async (url) => {
    const offset = new URL(url, 'http://test').searchParams.get('offset');
    offsets.push(offset);
    return offset === '0'
      ? new Response(packed([1, 43]), { headers: { 'X-Next-Offset': '2' } })
      : new Response(packed([45]));
  } });
  assert.deepEqual(offsets, ['0', '2']);
  assert.deepEqual([...stars.ids], [1, 43, 45]);
  assert.equal(stars.idAt(1), 'P000043');
  assert.deepEqual([...concatenateStars([stars, stars]).ids], [1, 43, 45]);
});
