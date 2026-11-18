export const GROW_MS = 1200;
const ROLL_MS = 480;

export function firstGoalWeek(path) {
  if (path[0] == null) return null;
  const first = path.findIndex((pads, week) => week > 0 && pads != null && pads <= 1);
  return first < 0 ? null : first;
}

export class ForecastMotion {
  streams = new Map();
  previous = null;

  begin(key) {
    const old = this.streams.get(key);
    if (key === 'current' && old?.paths.length) this.previous = old;
    this.streams.set(key, { paths: [], base: old?.summary?.goal.weeks_to_goal.median ?? null, version: 0 });
  }

  push(key, line, now) {
    const stream = this.streams.get(key);
    if (line.type === 'meta') stream.meta = line;
    if (line.type === 'paths') {
      if (!stream.meta || line.from !== stream.paths.length) throw new Error('Unexpected forecast offset');
      stream.started ??= now;
      stream.paths.push(...line.paths);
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
      this.streams.get('training')?.meta?.start;
  }

  frame(key, now) {
    const stream = this.streams.get(key);
    if (!stream?.meta) return null;
    const progress = stream.started === undefined ? 0 : Math.min(1, Math.max(0, (now - stream.started) / GROW_MS));
    const visible = Math.min(stream.paths.length, Math.floor(40 + Math.max(0, stream.meta.n - 40) * progress));
    const weeks = Math.min(stream.meta.weeks, 1 + Math.floor(stream.meta.weeks * progress));
    const value = stream.summary?.goal.weeks_to_goal.median;
    const rollAt = Math.max(stream.summaryAt ?? Infinity, stream.started + GROW_MS);
    const t = Math.max(0, Math.min(1, (now - rollAt) / ROLL_MS));
    const conclusion = value == null ? value
      : Math.max(1, Math.round((stream.base ?? value) * (1 - t) + value * t));
    return { ...stream, progress, visible, weeks, conclusion,
      active: (stream.paths.length > 0 && progress < 1) || (stream.summary && t < 1) };
  }
}
