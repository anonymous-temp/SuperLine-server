const LIMIT = 1800;
const FLOW_MS = 3000;
const TIMES = {
  flash: 780, 'memory:add': 2800, 'memory:forget': 1700, frontier: 3300,
  'trial:scan': 3900, 'trial:result': 4800, forecast: 1500, visit: 2200,
};

export function levelTrail(history = [], live = []) {
  const result = [];
  for (const change of [...history, ...live]) {
    for (const level of [change.from, change.to]) {
      if (level !== undefined && (!result.length || result.at(-1) !== level)) result.push(level);
    }
  }
  return result;
}

export class SpaceMotion {
  seq = -1;
  levels = [];
  groups = [];
  groupFlows = new Map();
  beacons = new Map();
  flows = new Map();
  effects = [];
  history = new Map();
  memberships = new Map();
  memories = new Map();
  trials = new Map();
  scenarios = new Map();
  recent = new Map();
  trialStars = new Set();
  frontierItems = [];
  seen = new Set();

  reset(snapshot) {
    this.seq = snapshot.seq;
    this.levels = snapshot.levels ?? [];
    this.groups = snapshot.groups ?? [];
    this.flows.clear();
    this.groupFlows.clear();
    this.effects = [];
    this.beacons.clear();
    this.memberships.clear();
    this.history.clear();
    for (const { patient, kind } of snapshot.beacons ?? []) this.setBeacon(patient, kind, true);
    // Snapshot events hydrate state without replaying flashes or firing forecasts.
    for (const event of snapshot.recent_events ?? []) {
      if (this.seen.has(event.id)) continue;
      const patient = this.patient(event);
      const type = this.record(event, patient, null);
      if (type) this.remember({ type, event, patient, at: 0 });
      this.seen.add(event.id);
    }
  }

  patient(event) {
    return [event.actor, event.target].find((entity) => entity?.type === 'patient')?.id;
  }

  setBeacon(patient, kind, on) {
    if (!this.beacons.has(patient)) this.beacons.set(patient, new Map());
    this.beacons.get(patient).set(kind, on);
  }

  seedBeacons(patient, beacons, baseline = false) {
    const prior = this.beacons.get(patient);
    const kinds = new Map(baseline ? [['baseline', true]] : []);
    for (const { kind } of beacons) kinds.set(kind, true);
    for (const [kind, on] of prior ?? []) kinds.set(kind, on);
    this.beacons.set(patient, kinds);
  }

  beacon(patient, flagged = false) {
    const kinds = this.beacons.get(patient);
    if (!kinds) return flagged;
    return [...kinds.values()].includes(true);
  }

  memory(patient, baseline) {
    const rows = new Map(baseline.map((row) => [row.line_id ?? row.id, row]));
    for (const [id, { row }] of this.memories.get(patient) ?? []) {
      if (row) rows.set(id, { ...rows.get(id), ...row });
      else rows.delete(id);
    }
    return [...rows.values()];
  }

  add(type, event, patient, now) {
    const effect = { type, event, patient, at: now, until: now + TIMES[type] };
    this.effects.push(effect);
    if (type !== 'flash') this.remember(effect);
  }

  remember(effect) {
    const { type, patient } = effect;
    this.recent.set(type, effect);
    if (patient) this.recent.set(`${type}:${patient}`, effect);
    while (this.recent.size > 100) this.recent.delete(this.recent.keys().next().value);
  }

  record(event, patient, now) {
    const { data = {}, kind } = event;
    if (event.actor?.type === 'trial') this.trialStars.add(data.trial_id ?? event.actor.id);
    if (kind === 'frontier.publish' || kind === 'xiaoyin.news_push') {
      const id = data.item_id ?? event.actor?.id;
      if (id && !this.frontierItems.includes(id)) this.frontierItems = [id, ...this.frontierItems].slice(0, 12);
    }
    if (patient && event.level) {
      const history = this.history.get(patient) ?? [];
      history.push({ ...event.level, sim_time: event.sim_time });
      this.history.delete(patient);
      this.history.set(patient, history.slice(-20));
      this.memberships.set(patient, event.level.to);
      if (this.history.size > LIMIT) this.history.delete(this.history.keys().next().value);
      if (this.memberships.size > LIMIT * 4) this.memberships.delete(this.memberships.keys().next().value);
    }
    if (patient && kind.startsWith('xiaoyin.memory_') && data.line_id) {
      if (!this.memories.has(patient)) this.memories.set(patient, new Map());
      const lines = this.memories.get(patient);
      if ((lines.get(data.line_id)?.eventId ?? -Infinity) >= event.id) return null;
      const added = kind === 'xiaoyin.memory_add';
      lines.set(data.line_id, { eventId: event.id, row: added ? { ...data, addedAt: now } : null });
      return added ? 'memory:add' : 'memory:forget';
    }
    if (patient && kind === 'trial.match_result' && event.actor?.id) {
      if (!this.trials.has(patient)) this.trials.set(patient, new Map());
      this.trials.get(patient).set(data.trial_id ?? event.actor.id, data);
      return 'trial:result';
    }
    if (kind === 'trial.prescreen' && data.eligible > 0) return 'trial:scan';
    if ((kind === 'frontier.publish' && (data.relevant || data.pushed)) || kind === 'xiaoyin.news_push') return 'frontier';
    if (kind === 'system.forecast') {
      const scenario = data.scenario;
      if (patient && scenario && typeof scenario === 'object' && !Array.isArray(scenario)
          && (this.scenarios.get(patient)?.id ?? -Infinity) < event.id) {
        this.scenarios.delete(patient);
        this.scenarios.set(patient, { id: event.id, scenario: { ...scenario } });
        if (this.scenarios.size > LIMIT) this.scenarios.delete(this.scenarios.keys().next().value);
      }
      return 'forecast';
    }
    if (kind.startsWith('doctor.') || (kind === 'patient.visit' && event.target?.type === 'doctor')) return 'visit';
    return null;
  }

  batch(batch, now) {
    if (batch.seq <= this.seq) return [];
    this.seq = batch.seq;
    if (batch.levels?.length) this.levels = batch.levels;
    if (batch.groups?.length) this.groups = batch.groups;
    for (const [from, to, count] of batch.group_flows ?? []) {
      if (from === to || count <= 0) continue;
      const key = `${from}:${to}`;
      const old = this.groupFlows.get(key);
      this.groupFlows.set(key, { from, to, count: (old?.until > now ? old.count : 0) + count,
        at: old?.until > now ? old.at : now, until: now + FLOW_MS });
    }
    for (const [rawFrom, rawTo, count] of batch.flows ?? []) {
      const from = rawFrom === null || rawFrom === -1 ? 5 : rawFrom;
      const to = rawTo === null || rawTo === -1 ? 5 : rawTo;
      if (from === to || count <= 0) continue;
      const key = `${from}:${to}`;
      const old = this.flows.get(key);
      this.flows.set(key, { from, to, count: (old?.until > now ? old.count : 0) + count,
        at: old?.until > now ? old.at : now, until: now + FLOW_MS });
    }
    const added = [];
    for (const event of batch.events ?? []) {
      if (this.seen.has(event.id)) continue;
      this.seen.add(event.id);
      if (this.seen.size > LIMIT * 3) this.seen.delete(this.seen.values().next().value);
      const patient = this.patient(event);
      if (patient && event.beacon?.kind) this.setBeacon(patient, event.beacon.kind, event.beacon.on);
      const type = this.record(event, patient, now);
      this.add('flash', event, patient, now);
      if (type) {
        if (type === 'trial:result') {
          for (const effect of this.effects) {
            if (effect.type === 'trial:scan' && effect.event.actor?.id === event.actor?.id) {
              effect.until = Math.min(effect.until, now + 450);
            }
          }
        }
        this.add(type, event, patient, now);
        added.push(this.effects.at(-1));
      }
    }
    this.effects = this.effects.slice(-LIMIT);
    return added;
  }

  expire(now) {
    this.effects = this.effects.filter((effect) => effect.until > now);
    for (const [key, flow] of this.flows) if (flow.until <= now) this.flows.delete(key);
    for (const [key, flow] of this.groupFlows) if (flow.until <= now) this.groupFlows.delete(key);
  }

  spotlight(type, now, patient) {
    const effect = this.recent.get(patient ? `${type}:${patient}` : type);
    if (effect) this.add(type, effect.event, effect.patient, now);
    return Boolean(effect);
  }
}
