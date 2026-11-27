/**
 * Authoritative browser state. loadSnapshot replaces the aggregate base;
 * applyBatch merges exactly one consecutive seq. on('change', fn) receives
 * {type, state, batch?}; on('status', fn) receives the SSE connection status.
 * Raw counts and fieldCounts retain S2's exact wire moments and field coverage.
 * Numeric medians are refreshed only by snapshots.
 */
import { EventEmitter } from './events.js';

const EMPTY_TOTALS = { patients: 0, doctors: 0, events_today: 0, memory_added_today: 0, memory_forgotten_today: 0 };

function levelsOf(levels) {
  return Array.from({ length: 6 }, (_, index) => levels?.[index] ?? 0);
}

function addOptions(counts, deltas) {
  for (const [point, delta] of Object.entries(deltas || {})) {
    const values = counts[point] ??= {};
    for (const [option, amount] of Object.entries(delta)) values[option] = (values[option] ?? 0) + amount;
  }
}

export function eventPatient(event) {
  return event.actor?.type === 'patient' ? event.actor.id
    : event.target?.type === 'patient' ? event.target.id : null;
}

function beaconKey({ patient, kind }) {
  return `${patient}:${kind}`;
}

function isNews(event) {
  return event.kind === 'frontier.publish' || event.kind === 'xiaoyin.news_push' || event.kind?.startsWith('trial.');
}

export class LineStore extends EventEmitter {
  constructor() {
    super();
    this.loadSnapshot({});
  }

  loadSnapshot(snapshot) {
    const portrait = structuredClone(snapshot.portrait || { distributions: [], numericStats: [] });
    const counts = structuredClone(snapshot.counts || {});
    const fieldCounts = { ...snapshot.field_counts };
    this.choiceFields = new Map(portrait.distributions.map((field) => [field.field, field]));
    this.numericFields = new Map(portrait.numericStats.map((field) => [field.field, field]));
    this.numericSdFields = new Set(portrait.numericStats.filter((field) => field.sd != null).map((field) => field.field));
    for (const field of portrait.distributions) {
      counts[field.field] ??= Object.fromEntries(field.items.map(({ value, count }) => [value, count]));
      fieldCounts[field.field] ??= field.fieldCount;
    }
    for (const field of portrait.numericStats) {
      if (!counts[field.field] && field.sum != null && field.sumsq != null) {
        counts[field.field] = { n: field.n ?? field.fieldCount, sum: field.sum, sumsq: field.sumsq };
      }
    }
    const day = (snapshot.sim_time || '').slice(0, 10);
    const recentEvents = [...(snapshot.recent_events || [])].sort((a, b) => b.id - a.id).slice(0, 100);
    this.beaconMap = new Map((snapshot.beacons || []).map((item) => [beaconKey(item), item]));
    this.state = {
      tourPatient: snapshot.tour_patient ?? null,
      seq: snapshot.seq ?? 0, simTime: snapshot.sim_time || '', rate: snapshot.rate ?? 1, day,
      levels: levelsOf(snapshot.levels), totals: { ...EMPTY_TOTALS, ...snapshot.totals },
      portrait, counts, fieldCounts, current: structuredClone(snapshot.current || {}), flows: [],
      recentEvents, beacons: [],
      dailyNews: this.state?.day === day ? this.state.dailyNews : [],
    };
    this.updateBeacons();
    this.updateNews(recentEvents);
    this.emit('change', { type: 'snapshot', state: this.state });
  }

  applyBatch(batch) {
    const { seq } = batch;
    const state = this.state;
    if (!Number.isSafeInteger(seq)) throw new TypeError('Batch seq must be an integer');
    if (seq <= state.seq) return false;
    if (seq !== state.seq + 1) throw new RangeError('Batch sequence gap');

    const exactDeltas = Object.fromEntries(Object.entries(batch.counts || {}).filter(([point]) =>
      !this.numericFields.has(point) || state.counts[point]));
    addOptions(state.counts, exactDeltas);
    addOptions(state.current, batch.current);
    for (const [point, amount] of Object.entries(batch.field_counts || {})) {
      state.fieldCounts[point] = (state.fieldCounts[point] ?? 0) + amount;
    }
    for (const point of new Set([...Object.keys(exactDeltas), ...Object.keys(batch.field_counts || {})])) {
      this.updatePortraitField(point);
    }
    state.seq = seq;
    state.simTime = batch.sim_time || state.simTime;
    state.rate = batch.rate ?? state.rate;
    state.levels = levelsOf(batch.levels);
    state.totals = { ...state.totals, ...batch.totals };
    state.flows = batch.flows || [];
    this.applyEvents(batch.events || []);
    this.emit('change', { type: 'batch', batch, state });
    return true;
  }

  updatePortraitField(point) {
    const { counts, fieldCounts } = this.state;
    const choice = this.choiceFields.get(point);
    if (choice) {
      choice.fieldCount = fieldCounts[point];
      choice.items = Object.entries(counts[point]).map(([value, count]) => ({ value, count }));
    }
    const numeric = this.numericFields.get(point);
    if (numeric && counts[point]) {
      const { n, sum, sumsq } = counts[point];
      const variance = n > 1 ? Math.max(0, (sumsq - sum * sum / n) / (n - 1)) : 0;
      const reportSd = this.numericSdFields.has(point) || variance > 0;
      Object.assign(numeric, { n, sum, sumsq, fieldCount: n, mean: n ? sum / n : null,
        sd: n > 1 && reportSd ? Math.sqrt(variance) : null });
    }
  }

  replaceAttention(beacons, expected) {
    if (this.state.beacons !== expected) return;
    this.beaconMap = new Map(beacons.map((item) => [beaconKey(item), item]));
    this.updateBeacons();
    this.emit('change', { type: 'attention', state: this.state });
  }

  updateBeacons() {
    this.state.beacons = [...this.beaconMap.values()].sort((a, b) =>
      b.since.localeCompare(a.since) || b.patient.localeCompare(a.patient) || b.kind.localeCompare(a.kind));
  }

  updateNews(events) {
    const state = this.state;
    const day = state.simTime.slice(0, 10);
    const today = events.filter((event) => isNews(event) && event.sim_time?.slice(0, 10) === day);
    if (day === state.day && !today.length) return;
    const latest = new Map((day === state.day ? state.dailyNews : []).map((event) => [event.id, event]));
    for (const event of today) latest.set(event.id, event);
    state.day = day;
    state.dailyNews = [...latest.values()].sort((a, b) => b.id - a.id);
  }

  applyEvents(events) {
    if (events.length) {
      const byId = new Map(this.state.recentEvents.map((event) => [event.id, event]));
      let changed = false;
      for (const event of events) {
        byId.set(event.id, event);
        if (!event.beacon) continue;
        const patient = eventPatient(event);
        if (!patient) continue;
        const item = { patient, kind: event.beacon.kind, since: event.sim_time };
        const key = beaconKey(item);
        if (event.beacon.on) this.beaconMap.set(key, item);
        else this.beaconMap.delete(key);
        changed = true;
      }
      this.state.recentEvents = [...byId.values()].sort((a, b) => b.id - a.id).slice(0, 100);
      if (changed) this.updateBeacons();
    }
    this.updateNews(events);
  }

  levelTotal() {
    return this.state.levels.reduce((sum, value) => sum + value, 0);
  }

  levelPercentages() {
    const total = this.state.totals.patients || this.levelTotal();
    return this.state.levels.map((value) => total ? value * 100 / total : 0);
  }
}
