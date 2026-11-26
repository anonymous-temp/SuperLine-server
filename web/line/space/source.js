/**
 * Replace with a V1 adapter implementing the same contract:
 * snapshot(signal), layout(mode, signal), patient(id, signal), orbit(id, signal) -> JSON.
 * overview(mode, groupCount, signal), doctors(groupCount, signal) -> decoded SLST groups.
 * cluster(mode, group, groupCount, signal) -> async iterable of decoded SLST pages.
 * predict(id, scenario, signal, {assume, weeks}) -> async iterable of S3 NDJSON records.
 * tour(id, signal) -> the patient's seven-motion script, built by the server from his disease spec.
 * subscribe({after, batch, reset, status}) -> unsubscribe. Replay batches newer than
 * snapshot.seq, then deliver live batches. Call reset on an expired cursor.
 * Each decoded group has positions (Float32 xyz), ids (Uint32), weights (Uint8), flags (Uint16).
 */
import { decodeStars } from './binary.js';

export { decodeStars } from './binary.js';

export async function* readNdjson(response) {
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let pending = '';
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      pending += value;
      let boundary;
      while ((boundary = pending.indexOf('\n')) !== -1) {
        const line = pending.slice(0, boundary).trim();
        pending = pending.slice(boundary + 1);
        if (line) yield JSON.parse(line);
      }
    }
    if (pending.trim()) yield JSON.parse(pending);
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export function createSpaceSource({
  operatorKey, fetch: fetchImpl = (...args) => fetch(...args), EventSource: EventStream = globalThis.EventSource,
} = {}) {
  let key = operatorKey;
  async function request(path, init) {
    const response = await fetchImpl(path, { credentials: 'same-origin', cache: 'no-store', ...init });
    if (!response.ok) throw Object.assign(new Error(`HTTP ${response.status}`), { status: response.status });
    return response;
  }
  const json = async (path, signal) => (await request(path, { signal })).json();
  const binary = async (path, count, signal) => decodeStars(
    await (await request(path, { signal })).arrayBuffer(), count,
  );

  return {
    async snapshot(signal) {
      const snapshot = await json(key ? `/api/v1/snapshot?k=${encodeURIComponent(key)}` : '/api/v1/snapshot', signal);
      key = null;
      return snapshot;
    },
    layout: (mode, signal) => json(`/api/v1/layout?mode=${mode}`, signal),
    overview: (mode, count, signal) => binary(`/api/v1/stars/overview.bin?mode=${mode}`, count, signal),
    doctors: (count, signal) => binary('/api/v1/doctors/overview.bin', count, signal),
    patient: (id, signal) => json(`/api/v1/patients/${encodeURIComponent(id)}`, signal),
    orbit: (id, signal) => json(`/api/v1/patients/${encodeURIComponent(id)}/orbit`, signal),
    tour: (id, signal) => json(`/api/v1/tour?patient=${encodeURIComponent(id)}`, signal),
    async *cluster(mode, group, count, signal) {
      let offset = 0;
      while (true) {
        const path = `/api/v1/stars/cluster.bin?mode=${mode}&group=${group}&offset=${offset}`;
        const response = await request(path, { signal });
        const groups = decodeStars(await response.arrayBuffer(), count);
        if (groups.some((rows, index) => index !== group && rows.ids.length)) {
          throw new Error('Unexpected cluster group');
        }
        yield groups[group];
        const next = response.headers.get('X-Next-Offset');
        if (next === null) break;
        const cursor = Number(next);
        if (!Number.isSafeInteger(cursor) || cursor <= offset) throw new Error('Invalid cluster cursor');
        offset = cursor;
      }
    },
    async *predict(patient, scenario, signal, { assume, weeks } = {}) {
      // The horizon defaults to the patient's disease spec; `assume` adds facts that are not stored.
      const body = { patient, n: 1000, scenario, stream: true };
      if (weeks) body.weeks = weeks;
      if (assume?.length) body.assume = assume;
      const response = await request('/wm/v1/predict', {
        method: 'POST', signal, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      });
      yield* readNdjson(response);
    },
    subscribe({ after, batch, reset, status }) {
      const stream = new EventStream(`/api/v1/stream?after=${after}`);
      stream.addEventListener('batch', (event) => batch(JSON.parse(event.data)));
      stream.addEventListener('reset', () => {
        stream.close();
        reset();
      });
      stream.addEventListener('open', () => status?.(true));
      stream.addEventListener('error', () => status?.(false));
      return () => stream.close();
    },
  };
}
