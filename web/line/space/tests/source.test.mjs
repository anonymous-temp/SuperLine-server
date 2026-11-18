import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createSpaceSource, decodeStars, readNdjson } from '../source.js';
import { detectRenderTier } from '../tier.js';

function binary(rows) {
  const view = new DataView(new ArrayBuffer(16 + rows.length * 20));
  [0x534c5354, 1, rows.length, 20].forEach((value, index) => view.setUint32(index * 4, value, true));
  rows.forEach(([x, y, z, id, group, weight, flags], index) => {
    const at = 16 + index * 20;
    [x, y, z].forEach((value, axis) => view.setFloat32(at + axis * 4, value, true));
    view.setUint32(at + 12, id, true);
    view.setUint8(at + 16, group);
    view.setUint8(at + 17, weight);
    view.setUint16(at + 18, flags, true);
  });
  return view.buffer;
}

test('SLST retains coordinates, identity, weight and beacon flags and rejects invalid records', () => {
  const data = binary([[1, -2, 3, 43, 1, 5, 1], [4, 5, 6, 121, 0, 6, 0]]);
  const [first, second] = decodeStars(data, 2);
  assert.deepEqual([...first.ids], [121]);
  assert.deepEqual([...second.positions], [1, -2, 3]);
  assert.deepEqual([...second.ids], [43]);
  assert.deepEqual([...second.weights], [5]);
  assert.deepEqual([...second.flags], [1]);
  assert.throws(() => decodeStars(data.slice(0, -1), 2), /size/);
  assert.throws(() => decodeStars(data, 1), /group/);
  new DataView(data).setUint32(4, 2, true);
  assert.throws(() => decodeStars(data, 2), /header/);
});

test('cluster follows server offsets and preserves every page', async () => {
  const calls = [];
  const source = createSpaceSource({ fetch: async (url, init) => {
    calls.push([url, init.credentials]);
    const row = [1, 2, 3, calls.length, 2, 1, 0];
    const headers = calls.length === 1 ? { 'X-Next-Offset': '150000' } : {};
    return new Response(binary([row]), { headers });
  } });
  const pages = [];
  for await (const page of source.cluster('level', 2, 6)) pages.push([...page.ids]);
  assert.deepEqual(pages, [[1], [2]]);
  assert.deepEqual(calls, [
    ['/api/v1/stars/cluster.bin?mode=level&group=2&offset=0', 'same-origin'],
    ['/api/v1/stars/cluster.bin?mode=level&group=2&offset=150000', 'same-origin'],
  ]);
});

test('cookie bootstrap uses one request and SSE uses an explicit resume cursor', async () => {
  const urls = [];
  const batches = [];
  let active;
  let resets = 0;
  const source = createSpaceSource({ operatorKey: 'a+b', fetch: async (url) => {
    urls.push(url);
    return Response.json({ seq: 17 });
  }, EventSource: class {
    constructor(url) { urls.push(url); active = this; }
    addEventListener(type, fn) { this[type] = fn; }
    close() { urls.push('closed'); }
  } });
  await source.snapshot();
  const [snapshot, layout] = await Promise.all([source.snapshot(), source.layout('level')]);
  assert.equal(layout.seq, 17);
  const close = source.subscribe({
    after: snapshot.seq, batch: (data) => batches.push(data.seq), reset() { resets += 1; },
  });
  active.batch({ data: '{"seq":18}' });
  active.reset();
  close();
  assert.deepEqual(batches, [18]);
  assert.equal(resets, 1);
  assert.deepEqual(urls, ['/api/v1/snapshot?k=a%2Bb', '/api/v1/snapshot',
    '/api/v1/layout?mode=level', '/api/v1/stream?after=17', 'closed', 'closed']);
});

test('NDJSON publishes split UTF-8 records before the stream ends', async () => {
  const encoder = new TextEncoder();
  let writer;
  const response = new Response(new ReadableStream({ start(controller) { writer = controller; } }));
  const records = readNdjson(response);
  const bytes = encoder.encode('{"type":"meta","text":"估计"}\r\n{"type":"end"}');
  writer.enqueue(bytes.slice(0, 24));
  writer.enqueue(bytes.slice(24));
  assert.deepEqual((await records.next()).value, { type: 'meta', text: '估计' });
  writer.close();
  assert.deepEqual((await records.next()).value, { type: 'end' });
  assert.equal((await records.next()).done, true);
});

test('renderer tier handles absent WebGL and software driver names', () => {
  const canvas = (renderer) => ({ getContext: () => ({
    RENDERER: 1, getParameter: () => renderer, getExtension: () => null,
  }) });
  assert.equal(detectRenderTier(() => ({ getContext: () => null })), 'software');
  for (const renderer of ['ANGLE (SwiftShader)', 'llvmpipe', 'Software Rasterizer']) {
    assert.equal(detectRenderTier(() => canvas(renderer)), 'software');
  }
  assert.equal(detectRenderTier(() => canvas('Integrated GPU')), 'hardware');
});
