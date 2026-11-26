export const GROW_MS = 1200;
const ROLL_MS = 480;

/** The week a path meets its goal event (server `hits`), or null. Old streams without hits fall back to pads ≤ 1. */
export function firstGoalWeek(path, hit) {
  if (hit !== undefined) return hit;
  if (path[0] == null) return null;
  const first = path.findIndex((pads, week) => week > 0 && pads != null && pads <= 1);
  return first < 0 ? null : first;
}

/** Whether a path ends on the "achieved" arc: a reach goal that was hit, or a keep goal that was never lost. */
export function achieved(goalKind, hit) {
  return goalKind === 'keep' ? hit == null : hit != null;
}

export function headlineText(meta, value) {
  const words = meta?.disease?.goal?.headline;
  if (!words || value == null) return null;
  return words.zh.replace('{value}', String(value)).replace('{weeks}', String(meta.weeks));
}

function headlineValue(summary) {
  const goal = summary?.goal;
  return goal?.headline?.value ?? goal?.weeks_to_goal?.median;
}

export class ForecastMotion {
  streams = new Map();
  previous = null;

  begin(key) {
    const old = this.streams.get(key);
    if (key === 'current' && old?.paths.length) this.previous = old;
    this.streams.set(key, { paths: [], hits: [], base: headlineValue(old?.summary) ?? null, version: 0 });
  }

  push(key, line, now) {
    const stream = this.streams.get(key);
    if (line.type === 'meta') stream.meta = line;
    if (line.type === 'paths') {
      if (!stream.meta || line.from !== stream.paths.length) throw new Error('Unexpected forecast offset');
      stream.started ??= now;
      stream.paths.push(...line.paths);
      if (line.hits) stream.hits.push(...line.hits);
      stream.version += 1;
    }
    if (line.type === 'summary') {
      stream.summary = line;
      stream.summaryAt = now;
    }
    if (line.type === 'end') stream.done = true;
  }

  origin() {
    return this.streams.get('current')?.meta?.start ?? this.previous?.meta?.start ??
      [...this.streams.values()].find((stream) => stream.meta)?.meta?.start;
  }

  meta() {
    return this.streams.get('current')?.meta ?? [...this.streams.values()].find((stream) => stream.meta)?.meta;
  }

  frame(key, now) {
    const stream = this.streams.get(key);
    if (!stream?.meta) return null;
    const progress = stream.started === undefined ? 0 : Math.min(1, Math.max(0, (now - stream.started) / GROW_MS));
    const visible = Math.min(stream.paths.length, Math.floor(40 + Math.max(0, stream.meta.n - 40) * progress));
    const weeks = Math.min(stream.meta.weeks, 1 + Math.floor(stream.meta.weeks * progress));
    const value = headlineValue(stream.summary);
    const rollAt = Math.max(stream.summaryAt ?? Infinity, stream.started + GROW_MS);
    const t = Math.max(0, Math.min(1, (now - rollAt) / ROLL_MS));
    const conclusion = value == null ? value
      : Math.max(0, Math.round((stream.base ?? value) * (1 - t) + value * t));
    return { ...stream, progress, visible, weeks, conclusion,
      active: (stream.paths.length > 0 && progress < 1) || (stream.summary && t < 1) };
  }
}
