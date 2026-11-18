/**
 * Authoritative client state for Line 星图.
 * A snapshot replaces state. A batch is applied once by seq; aggregate counts,
 * current distributions, levels and totals come only from the batch envelope,
 * never from its sampled events. Events update recent history and beacons.
 * Numeric medians are request-time values and therefore remain unchanged until
 * the next snapshot. Numeric mean/sd use n/sum/sumsq when supplied by the API.
 */
import { EventEmitter } from './events.js';

const EMPTY_PORTRAIT = { updatedAt: '', totalPatients: 0, distributions: [], numericStats: [] };
const EMPTY_TOTALS = { patients: 0, doctors: 0, events_today: 0, memory_added_today: 0, memory_forgotten_today: 0 };

function clone(value) {
  return value == null ? value : JSON.parse(JSON.stringify(value));
}

function normaliseLevels(levels) {
  return Array.from({ length: 6 }, (_, index) => Number(levels?.[index] || 0));
}

export class LineStore extends EventEmitter {
  constructor() {
    super();
    this.state = {
      seq: 0,
      simTime: '',
      rate: 1,
      levels: normaliseLevels(),
      totals: { ...EMPTY_TOTALS },
      portrait: clone(EMPTY_PORTRAIT),
      current: {},
      flows: [],
      recentEvents: [],
      beacons: [],
    };
  }

  loadSnapshot(snapshot) {
    this.state = {
      seq: Number(snapshot.seq || 0),
      simTime: snapshot.sim_time || '',
      rate: Number(snapshot.rate || 1),
      levels: normaliseLevels(snapshot.levels),
      totals: { ...EMPTY_TOTALS, ...clone(snapshot.totals || {}) },
      portrait: clone(snapshot.portrait || EMPTY_PORTRAIT),
      current: clone(snapshot.current || {}),
      flows: [],
      recentEvents: clone(snapshot.recent_events || []).slice(0, 100),
      beacons: clone(snapshot.beacons || []),
    };
    this.emit('change', { type: 'snapshot', state: this.state });
  }

  applyBatch(batch) {
    const seq = Number(batch.seq);
    if (!Number.isFinite(seq)) throw new TypeError('Batch seq must be numeric');
    if (seq <= this.state.seq) return false;

    this.applyPortraitCounts(batch.counts || {});
    this.applyCurrent(batch.current || {});
    this.state.seq = seq;
    this.state.simTime = batch.sim_time || this.state.simTime;
    this.state.rate = Number(batch.rate || this.state.rate);
    this.state.levels = normaliseLevels(batch.levels);
    this.state.totals = { ...this.state.totals, ...clone(batch.totals || {}) };
    this.state.flows = clone(batch.flows || []);
    this.applyEvents(batch.events || []);
    this.emit('change', { type: 'batch', batch, state: this.state });
    return true;
  }

  applyPortraitCounts(counts) {
    const portrait = this.state.portrait;
    for (const [point, delta] of Object.entries(counts)) {
      const choice = portrait.distributions.find((field) => field.field === point);
      if (choice) {
        for (const [option, amount] of Object.entries(delta)) {
          let item = choice.items.find((candidate) => candidate.value === option);
          if (!item) {
            item = { value: option, count: 0 };
            choice.items.push(item);
          }
          item.count += Number(amount);
        }
        continue;
      }
      const numeric = portrait.numericStats.find((field) => field.field === point);
      if (!numeric) continue;
      const previousN = Number(numeric.n ?? numeric.fieldCount ?? 0);
      const previousMean = Number(numeric.mean || 0);
      const previousSd = Number(numeric.sd || 0);
      numeric.n = previousN + Number(delta.n || 0);
      numeric.sum = Number(numeric.sum ?? previousMean * previousN) + Number(delta.sum || 0);
      numeric.sumsq = Number(numeric.sumsq ?? previousN * (previousSd ** 2 + previousMean ** 2)) + Number(delta.sumsq || 0);
      if (numeric.n > 0) {
        numeric.mean = numeric.sum / numeric.n;
        const variance = Math.max(0, numeric.sumsq / numeric.n - numeric.mean ** 2);
        numeric.sd = Math.sqrt(variance);
      } else {
        numeric.mean = 0;
        numeric.sd = null;
      }
    }
  }

  applyCurrent(deltas) {
    for (const [point, options] of Object.entries(deltas)) {
      if (!this.state.current[point]) this.state.current[point] = {};
      for (const [option, amount] of Object.entries(options)) {
        const current = this.state.current[point];
        current[option] = Number(current[option] || 0) + Number(amount);
      }
    }
  }

  applyEvents(events) {
    if (!events.length) return;
    const byId = new Map(this.state.recentEvents.map((event) => [event.id, event]));
    for (const event of events) {
      byId.set(event.id, clone(event));
      if (!event.beacon) continue;
      const patient = event.actor?.type === 'patient' ? event.actor.id
        : event.target?.type === 'patient' ? event.target.id : null;
      if (!patient) continue;
      this.state.beacons = this.state.beacons.filter((item) => !(item.patient === patient && item.kind === event.beacon.kind));
      if (event.beacon.on) {
        this.state.beacons.unshift({ patient, kind: event.beacon.kind, since: event.sim_time });
      }
    }
    this.state.recentEvents = [...byId.values()].sort((left, right) => right.id - left.id).slice(0, 100);
    this.state.beacons = this.state.beacons.slice(0, 200);
  }

  levelTotal() {
    return this.state.levels.reduce((sum, value) => sum + value, 0);
  }

  levelPercentages() {
    const total = this.levelTotal();
    return this.state.levels.map((value) => total ? value * 100 / total : 0);
  }
}
