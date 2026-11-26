/**
 * One patient's memory map as a ring: its spec, its log, the last day's heat and the figures. Plain functions of the
 * server's document (`/m/api/memory-map`), ported from the capsule's `memoryRing.ts`; the words come with the
 * document (segments, verbs).
 *
 * A cell is one thing held about the patient, standing in its category's segment in the order of its history; long
 * when it weighs much, bright when new, grey when replaced. Lines are the stored relations. Nothing moves that
 * does not say one of these.
 */

const LINE_TONE = { replaces: 'line-replaces', 'rests-on': 'line-rests', links: 'line-relates' };
const LINE_STRENGTH = { replaces: 0.85, 'rests-on': 0.55, links: 0.55 };
/** A memory a conversation was handed in the last three days sends sparks of its own. */
const RECENT_RECALL_MS = 3 * 86_400_000;

export const timeOf = (at) => {
  const ms = Date.parse(at ?? '');
  return Number.isFinite(ms) ? ms : null;
};

function lengthOf(node) {
  if (node.state === 'replaced') return 0.15;
  if (node.type === 'cluster' || node.type === 'document') return 0.95;
  return 0.25 + 0.75 * Math.max(0, Math.min(1, node.weight ?? 0.4));
}

export function segmentsOf(doc) {
  const used = new Set(doc.nodes.map((node) => node.group));
  return doc.segments.filter((segment) => used.has(segment.id));
}

export function toneOf(doc, group) {
  return doc.segments.find((segment) => segment.id === group)?.tone ?? 'hub';
}

export function ringSpec(doc, { now }) {
  const segments = segmentsOf(doc);
  const known = new Set(segments.map((segment) => segment.id));
  const cells = doc.nodes.filter((node) => known.has(node.group)).map((node) => {
    const at = timeOf(node.at);
    const recalled = timeOf(node.recalledAt);
    return {
      id: node.id, segment: node.group, order: at ?? 0, at, length: lengthOf(node),
      bright: node.state === 'replaced' ? 0 : Math.max(0, Math.min(1, node.freshness ?? 0.7)),
      tone: toneOf(doc, node.group), state: node.state === 'replaced' ? 'replaced' : node.state === 'check' ? 'check' : 'current',
      spark: recalled !== null && now - recalled >= 0 && now - recalled < RECENT_RECALL_MS,
    };
  });
  const held = new Set(cells.map((cell) => cell.id));
  const links = doc.edges
    .filter((edge) => held.has(edge.from) && held.has(edge.to) && edge.from !== edge.to)
    .map((edge, index) => ({
      id: edge.id ?? `${edge.type}:${edge.from}>${edge.to}#${index}`, from: edge.from, to: edge.to,
      tone: LINE_TONE[edge.type] ?? 'line-relates', strength: LINE_STRENGTH[edge.type] ?? 0.3, flow: true,
    }));
  const count = new Map();
  for (const node of doc.nodes) count.set(node.group, (count.get(node.group) ?? 0) + (node.count ?? 1));
  const particlesPerCell = cells.length > 120 ? 6 : cells.length > 60 ? 10 : 16;
  return {
    segments: segments.map((segment) => ({ id: segment.id, label: segment.label, code: segment.code, tone: segment.tone, count: count.get(segment.id) ?? 0 })),
    cells, links, particlesPerCell, centre: { label: doc.you, tone: 'you' }, live: true,
  };
}

/** The log, newest first: each of the document's events up to `now`, in the document's verbs. */
export function ringLog(doc, now, limit = Infinity) {
  const byId = new Map(doc.nodes.map((node) => [node.id, node]));
  const words = new Map(doc.segments.map((segment) => [segment.id, segment]));
  const out = [];
  for (const event of doc.events) {
    const verb = doc.verbs[event.change];
    const at = timeOf(event.at);
    if (!verb || at === null || at > now) continue;
    const node = byId.get(event.ref);
    const segment = words.get(node?.group ?? event.group);
    out.push({
      key: event.id, at, verb, change: event.change, word: segment?.label ?? '', tone: segment?.tone ?? 'hub',
      text: event.text || node?.label || '', cell: node ? node.id : null,
    });
  }
  return out.sort((a, b) => b.at - a.at || a.key.localeCompare(b.key)).slice(0, limit);
}

/** The last 24 hours by the hour, a row for each segment with anything in them. Oldest hour first. */
export function ringHeat(doc, log, now) {
  const rows = new Map();
  for (const entry of log) {
    const age = now - entry.at;
    if (age < 0 || age >= 24 * 3_600_000 || !entry.word) continue;
    const row = rows.get(entry.word) ?? { word: entry.word, tone: entry.tone, hours: Array.from({ length: 24 }, () => 0) };
    row.hours[23 - Math.floor(age / 3_600_000)] += 1;
    rows.set(entry.word, row);
  }
  const order = doc.segments.map((segment) => segment.label);
  return [...rows.values()].sort((a, b) => order.indexOf(a.word) - order.indexOf(b.word));
}

const SOURCE_FOR = { memory: ['memory'], ledger: ['ledger'], visits: ['bookings'] };

/** The figures under the ring; null (drawn "—", never 0) when a source it is counted from did not answer. */
export function ringFigures(doc, now) {
  const missing = new Set(doc.missing ?? []);
  const read = (...sources) => !sources.some((source) => SOURCE_FOR[source].some((name) => missing.has(name)));
  const count = (list) => list.reduce((sum, node) => sum + (node.count ?? 1), 0);
  const current = doc.nodes.filter((node) => node.state !== 'replaced');
  const inGroup = (...groups) => current.filter((node) => groups.includes(node.group));
  const arrived = doc.events.filter((event) => {
    const at = timeOf(event.at);
    return event.change !== 'recalled' && at !== null && at <= now && now - at < 86_400_000;
  });
  return [
    { label: '记得的事', code: 'REMEMBERED', value: read('memory') ? count(inGroup('about', 'habit', 'doing')) : null, unit: '条', note: '你说过的话' },
    { label: '化验指标', code: 'LAB VALUES', value: read('ledger') ? count(inGroup('labs')) : null, unit: '项', note: '每次结果都留着' },
    { label: '医院报告', code: 'REPORTS', value: read('ledger') ? count(inGroup('reports')) : null, unit: '份', note: '数值从哪来' },
    { label: '就诊预约', code: 'VISITS', value: read('visits') ? count(inGroup('visits')) : null, unit: '次', note: '约过的和待确认的' },
    { label: '近 24 小时', code: 'LAST 24H', value: missing.size ? null : arrived.length, unit: '件', note: '新记下的' },
    {
      label: '关联', code: 'LINKS',
      value: missing.size ? null : doc.edges.length, unit: '条', note: '每一格从哪来、连着谁',
    },
  ];
}

/**
 * What happened between two readings: cells that are new (born), and cells recalled since (a spark each). Nothing on
 * the first reading, which is the page opening and not something happening.
 */
export function freshSignals(previous, next) {
  if (!previous) return { born: [], recalled: [] };
  const before = new Map(previous.nodes.map((node) => [node.id, node]));
  const born = [];
  const recalled = [];
  for (const node of next.nodes) {
    const old = before.get(node.id);
    if (!old) born.push(node.id);
    else if (node.recalledAt && node.recalledAt !== (old.recalledAt ?? null)) recalled.push(node.id);
  }
  return { born: birthOrder(next, born), recalled };
}

/** The order a batch of new cells is born in: what others rest on first (a report before its values). */
export function birthOrder(doc, ids) {
  const wanted = new Set(ids);
  const restedOn = new Map();
  for (const edge of doc.edges) {
    if (edge.type === 'rests-on' && wanted.has(edge.to)) restedOn.set(edge.to, (restedOn.get(edge.to) ?? 0) + 1);
  }
  const nodes = new Map(doc.nodes.map((node) => [node.id, node]));
  const rank = (id) => (nodes.get(id)?.type === 'entity' ? 0 : restedOn.has(id) ? 1 : 2);
  return [...wanted].sort((a, b) => rank(a) - rank(b) || (timeOf(nodes.get(a)?.at) ?? 0) - (timeOf(nodes.get(b)?.at) ?? 0) || a.localeCompare(b));
}

/** A document without some nodes, their edges and their events: what the ring held before they arrived. */
export function without(doc, ids) {
  const gone = new Set(ids);
  return {
    ...doc,
    nodes: doc.nodes.filter((node) => !gone.has(node.id)),
    edges: doc.edges.filter((edge) => !gone.has(edge.from) && !gone.has(edge.to)),
    events: doc.events.filter((event) => !gone.has(event.ref)),
  };
}

/** A document with more nodes, edges and events (replacing same ids). */
export function merge(doc, add) {
  const upsert = (list, more) => {
    const byId = new Map(list.map((item) => [item.id, item]));
    for (const item of more ?? []) byId.set(item.id, item);
    return [...byId.values()];
  };
  return {
    ...doc,
    nodes: upsert(doc.nodes, add.nodes),
    edges: upsert(doc.edges, (add.edges ?? []).map((edge) => ({ id: `${edge.type}:${edge.from}>${edge.to}`, ...edge }))),
    events: upsert(doc.events, add.events),
  };
}

/** The document as history: each event at the moment its cell stands for, for a replay. */
export function asHistory(doc) {
  const nodes = new Map(doc.nodes.map((node) => [node.id, node]));
  return {
    ...doc,
    events: doc.events.flatMap((event) => {
      const at = nodes.get(event.ref)?.at;
      return at && event.change !== 'recalled' ? [{ ...event, at }] : [];
    }),
  };
}

/** The ids a report brought: the report cell, what rests on it, and the place it came from if only it names it. */
export function reportGroup(doc, reportId) {
  const group = new Set([reportId]);
  for (const edge of doc.edges) if (edge.type === 'rests-on' && edge.to === reportId) group.add(edge.from);
  for (const edge of doc.edges) {
    if (edge.type !== 'rests-on' || edge.from !== reportId) continue;
    const others = doc.edges.some((other) => other.to === edge.to && other.from !== reportId);
    if (!others) group.add(edge.to);
  }
  return [...group];
}

/** The newest report in the document, by when it was read. */
export function latestReport(doc) {
  return doc.nodes.filter((node) => node.subtype === 'report')
    .sort((a, b) => (timeOf(b.recordedAt) ?? 0) - (timeOf(a.recordedAt) ?? 0) || a.id.localeCompare(b.id))[0]?.id ?? null;
}
