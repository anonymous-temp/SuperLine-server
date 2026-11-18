import assert from 'node:assert/strict';
import test from 'node:test';

import { parseStarBinary } from '../data/binary.js';
import { readNdjson, streamPredict } from '../data/predict.js';
import { LiveConnection } from '../data/stream.js';
import { LineStore } from '../data/store.js';
import { isSoftwareRenderer } from '../capability.js';

test('binary parser reads packed little-endian stars without per-star objects', () => {
  const buffer = new ArrayBuffer(36);
  const view = new DataView(buffer);
  view.setUint32(0, 0x534c5354, true);
  view.setUint32(4, 1, true);
  view.setUint32(8, 1, true);
  view.setUint32(12, 20, true);
  view.setFloat32(16, 1.5, true);
  view.setFloat32(20, -2, true);
  view.setFloat32(24, 3, true);
  view.setUint32(28, 43, true);
  view.setUint8(32, 2);
  view.setUint8(33, 9);
  view.setUint16(34, 1, true);
  const stars = parseStarBinary(buffer);
  assert.equal(stars.count, 1);
  assert.deepEqual([...stars.positions], [1.5, -2, 3]);
  assert.equal(stars.idAt(0), 'P000043');
  assert.equal(stars.groups[0], 2);
  assert.equal(stars.weights[0], 9);
  assert.equal(stars.flags[0], 1);
  assert.throws(() => parseStarBinary(buffer.slice(0, 20)), /truncated/);
});

test('NDJSON reader emits each batch across arbitrary chunk boundaries', async () => {
  const bytes = new TextEncoder();
  const chunks = ['{"type":"meta","patient":"P000043"}\n{"type":"paths",', '"from":0,"paths":[[2,1]]}\r\n{"type":"end"}\n'];
  const response = new Response(new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(bytes.encode(chunk));
      controller.close();
    },
  }));
  const lines = [];
  await readNdjson(response, (line) => lines.push(line));
  assert.deepEqual(lines.map((line) => line.type), ['meta', 'paths', 'end']);
});

test('predict reader posts stream flag and forwards parsed lines', async () => {
  const lines = [];
  let request;
  const fetchFn = async (url, options) => {
    request = { url, options };
    return new Response('{"type":"end"}\n', { headers: { 'content-type': 'application/x-ndjson' } });
  };
  await streamPredict({ patient: 'P000043', weeks: 16, n: 40 }, (line) => lines.push(line), { fetchFn });
  assert.equal(request.url, '/wm/v1/predict');
  assert.equal(JSON.parse(request.options.body).stream, true);
  assert.equal(lines[0].type, 'end');
});

function batch(seq) {
  return { seq, sim_time: '2026-11-20T09:14:06+08:00', rate: 1, events: [], dropped: 0, counts: {}, current: {}, levels: [1, 0, 0, 0, 0, 0], flows: [], totals: { patients: 1, doctors: 1 } };
}

function snapshot(seq) {
  return { ...batch(seq), portrait: { distributions: [], numericStats: [] }, beacons: [], recent_events: [] };
}

test('reconnect refetches snapshot first and reset forces another snapshot', async () => {
  const sources = [];
  class FakeEventSource {
    constructor(url) { this.url = url; sources.push(this); }
    addEventListener(name, handler) { this[name] = handler; }
    close() { this.closed = true; }
  }
  let seq = 0;
  let snapshots = 0;
  const store = new LineStore();
  const live = new LiveConnection(store, {
    EventSourceImpl: FakeEventSource,
    fetchFn: async () => { snapshots += 1; return new Response(JSON.stringify(snapshot(seq)), { headers: { 'content-type': 'application/json' } }); },
    retryDelay: 0,
    setTimeoutFn: (fn) => { fn(); return 1; },
    clearTimeoutFn: () => {},
  });
  await live.start();
  assert.equal(snapshots, 1);
  assert.equal(sources.length, 1);
  assert.match(sources[0].url, /[?&]after=0$/);
  seq = 1;
  sources[0].onerror();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(snapshots, 2);
  assert.equal(store.state.seq, 1);
  assert.equal(sources.length, 2);
  assert.match(sources[1].url, /[?&]after=1$/);
  seq = 2;
  sources[1].batch({ data: JSON.stringify(batch(2)) });
  assert.equal(store.state.seq, 2);
  seq = 3;
  sources[1].reset();
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(snapshots, 3);
  assert.equal(store.state.seq, 3);
  live.stop();
});

test('software renderer names force flat mode', () => {
  assert.equal(isSoftwareRenderer('Google SwiftShader'), true);
  assert.equal(isSoftwareRenderer('Mesa llvmpipe'), true);
  assert.equal(isSoftwareRenderer('Software Rasterizer'), true);
  assert.equal(isSoftwareRenderer('NVIDIA GeForce RTX'), false);
});

test('a missing batch refetches the aggregate base before it can change panel totals', async () => {
  const sources = [];
  class Source {
    constructor(url) { this.url = url; sources.push(this); }
    addEventListener(name, callback) { this[name] = callback; }
    close() {}
  }
  let serverSeq = 4;
  const store = new LineStore();
  const live = new LiveConnection(store, {
    EventSourceImpl: Source,
    fetchFn: async () => Response.json(snapshot(serverSeq)),
  });
  await live.start();
  serverSeq = 6;
  sources[0].batch({ data: JSON.stringify({ ...batch(6), totals: { patients: 999 } }) });
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(store.state.seq, 6);
  assert.equal(store.state.totals.patients, 1);
  assert.match(sources[1].url, /after=6$/);
  live.stop();
});

test('NDJSON yields an available batch before the response finishes', async () => {
  const encoder = new TextEncoder();
  let producer;
  let received;
  const first = new Promise((resolve) => { received = resolve; });
  const body = new ReadableStream({ start(controller) { producer = controller; } });
  const lines = [];
  const reading = readNdjson(new Response(body), (line) => {
    lines.push(line.type);
    if (line.type === 'paths') received();
  });
  producer.enqueue(encoder.encode('{"type":"meta"}\n{"type":"paths","paths":[[2,1]]}\n'));
  await first;
  assert.deepEqual(lines, ['meta', 'paths']);
  producer.enqueue(encoder.encode('{"type":"end"}'));
  producer.close();
  await reading;
  assert.deepEqual(lines, ['meta', 'paths', 'end']);
});
