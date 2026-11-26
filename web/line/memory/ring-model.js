/**
 * What a ring picture draws, decided before WebGL is asked: the segments round the ring, the cell each thing gets
 * in its segment, the curves between things and what a pointer is on. Plain functions of the spec.
 *
 * Ported from the EviMed memory capsule's ring engine (`charts/ring/ringModel.ts`), without clusters of working
 * members, which a memory ring has none of.
 *
 * Geometry is in units of the ring: cells stand on the circle of radius 1 and reach outwards; each segment's cloud
 * is inside it; arcs, labels and ticks are outside. Angles are clockwise from the top.
 *
 * A cell stands where it stands because of its segment and its order of arrival in it, and nothing else: no force
 * layout, no randomness. A new cell takes the end of its segment and the segment's cells close up.
 */

export const RING = {
  cell: 1,
  cellShort: 0.05,
  cellLong: 0.2,
  foot: 0.97,
  guide: 0.9,
  arc: 1.3,
  label: 1.42,
  ticks: 1.52,
  anchor: 0.52,
  core: 0.12,
  reach: 1.6,
};

export const TAU = Math.PI * 2;
export const SEGMENT_GAP = 0.045;

/** A stable number in [0, 1) from a string: the same picture every time. */
export function unitHash(text, salt = 0) {
  let hash = 2166136261 ^ salt;
  for (let index = 0; index < text.length; index += 1) {
    hash ^= text.charCodeAt(index);
    hash = Math.imul(hash, 16777619);
  }
  hash ^= hash >>> 15;
  hash = Math.imul(hash, 2246822507);
  hash ^= hash >>> 13;
  return (hash >>> 0) / 4294967296;
}

export function polar(angle, radius) {
  return [Math.sin(angle) * radius, Math.cos(angle) * radius];
}

export function angleOf(x, y) {
  const angle = Math.atan2(x, y);
  return angle < 0 ? angle + TAU : angle;
}

export function angularDistance(left, right) {
  const d = Math.abs(left - right) % TAU;
  return d > Math.PI ? TAU - d : d;
}

/**
 * Where everything stands. A segment is as wide as its share of the cells, and counts as at least a third of the
 * average segment's cells, so a kind with one memory still has an arc and a label.
 */
export function layoutRing(spec) {
  const bySegment = new Map(spec.segments.map((segment) => [segment.id, []]));
  for (const cell of spec.cells) bySegment.get(cell.segment)?.push(cell);
  for (const list of bySegment.values()) list.sort((a, b) => a.order - b.order || a.id.localeCompare(b.id));
  const total = [...bySegment.values()].reduce((sum, list) => sum + list.length, 0);
  const floor = Math.max(1, total / Math.max(1, spec.segments.length) / 3);
  const units = spec.segments.map((segment) => Math.max(bySegment.get(segment.id).length, floor));
  const unitSum = units.reduce((sum, value) => sum + value, 0) || 1;
  const gap = spec.segments.length > 1 ? SEGMENT_GAP : 0;
  const room = TAU - gap * spec.segments.length;

  const angles = new Map();
  const segmentOf = new Map();
  const segments = [];
  let spacing = Infinity;
  let at = gap / 2;
  spec.segments.forEach((segment, index) => {
    const width = (room * units[index]) / unitSum;
    const cells = bySegment.get(segment.id);
    cells.forEach((cell, k) => {
      angles.set(cell.id, at + ((k + 0.5) * width) / cells.length);
      segmentOf.set(cell.id, segment.id);
    });
    if (cells.length) spacing = Math.min(spacing, width / cells.length);
    const mid = at + width / 2;
    segments.push({
      id: segment.id, a0: at, a1: at + width, mid, cells: cells.map((cell) => cell.id),
      anchor: spec.segments.length > 1 ? polar(mid, RING.anchor) : [0, 0],
    });
    at += width + gap;
  });
  return { segments, angles, segmentOf, spacing: Number.isFinite(spacing) ? spacing : TAU };
}

export function placeOf(layout, id) {
  if (id === 'centre') return [0, 0];
  const angle = layout.angles.get(id);
  return angle !== undefined ? polar(angle, RING.foot) : null;
}

function segmentAnchor(layout, id) {
  const segment = layout.segmentOf.get(id);
  return layout.segments.find((placed) => placed.id === segment)?.anchor ?? null;
}

function cubic(p0, p1, p2, p3, samples) {
  const out = [];
  for (let i = 0; i <= samples; i += 1) {
    const t = i / samples;
    const u = 1 - t;
    const a = u * u * u, b = 3 * u * u * t, c = 3 * u * t * t, d = t * t * t;
    out.push([a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]]);
  }
  return out;
}

const scale = (point, k) => [point[0] * k, point[1] * k];

/**
 * A link's curve. Between two segments it bends through both clouds and past the centre, so lines between two kinds
 * run together (Holten's bundling, by shared control points); inside one segment it loops gently inwards.
 */
export function linkPath(layout, from, to, samples = 28) {
  const start = placeOf(layout, from);
  const end = placeOf(layout, to);
  if (!start || !end) return null;
  const a = from === 'centre' ? null : segmentAnchor(layout, from);
  const b = to === 'centre' ? null : segmentAnchor(layout, to);
  if (a && b && a === b) return cubic(start, scale(a, 1.12), scale(b, 1.12), end, samples);
  const c1 = a ? scale(a, 0.55) : scale(end, 0.35);
  const c2 = b ? scale(b, 0.55) : scale(start, 0.35);
  return cubic(start, c1, c2, end, samples);
}

/** The flight of a spark from the centre through the cell's cloud to its foot. */
export function sparkPath(layout, cell, samples = 24) {
  const end = placeOf(layout, cell);
  const angle = layout.angles.get(cell);
  if (!end || angle === undefined) return null;
  const segment = layout.segments.find((placed) => placed.id === layout.segmentOf.get(cell));
  const through = segment ? segment.anchor : polar(angle, RING.anchor);
  return cubic([0, 0], scale(through, 0.8), polar(angle, 0.78), end, samples);
}

export function along(points, t) {
  if (points.length === 0) return [0, 0];
  if (points.length === 1) return points[0];
  const at = Math.max(0, Math.min(1, t)) * (points.length - 1);
  const index = Math.min(points.length - 2, Math.floor(at));
  const k = at - index;
  const [x0, y0] = points[index];
  const [x1, y1] = points[index + 1];
  return [x0 + (x1 - x0) * k, y0 + (y1 - y0) * k];
}

export function cellReach(length) {
  return RING.cellShort + (RING.cellLong - RING.cellShort) * Math.max(0, Math.min(1, length));
}

/** What a place is on, in units of the ring; `slop` is how much a pointer may miss by. */
export function ringHit(layout, x, y, slop, shown = null) {
  const r = Math.hypot(x, y);
  const angle = angleOf(x, y);
  if (r >= RING.cell - slop && r <= RING.cell + RING.cellLong + slop) {
    let best = null;
    let bestDistance = Infinity;
    for (const [id, cellAngle] of layout.angles) {
      if (shown && !shown.has(id)) continue;
      const d = angularDistance(angle, cellAngle);
      if (d < bestDistance) { best = id; bestDistance = d; }
    }
    if (best && bestDistance * Math.max(r, 0.5) <= slop) return { kind: 'cell', id: best };
  }
  const segmentAt = () => layout.segments.find((segment) => {
    const from = segment.a0 - SEGMENT_GAP / 2;
    const span = segment.a1 - segment.a0 + SEGMENT_GAP;
    return (((angle - from) % TAU) + TAU) % TAU <= span;
  }) ?? null;
  if (r >= RING.arc - 0.08 && r <= RING.label + 0.2) {
    const segment = segmentAt();
    if (segment) return { kind: 'segment', id: segment.id };
  }
  if (r < RING.cell - slop) {
    if (r <= RING.core * 1.3) return { kind: 'centre' };
    let segment = null;
    let segmentDistance = Infinity;
    for (const placed of layout.segments) {
      const d = Math.hypot(placed.anchor[0] - x, placed.anchor[1] - y);
      if (d < segmentDistance) { segment = placed.id; segmentDistance = d; }
    }
    if (segment && segmentDistance <= 0.24) return { kind: 'segment', id: segment };
  }
  return null;
}

/** The cells a thing is tied to, itself included. */
export function neighbourhood(spec, layout, hit) {
  if (!hit || hit.kind === 'centre') return null;
  if (hit.kind === 'segment') return new Set(layout.segments.find((segment) => segment.id === hit.id)?.cells ?? []);
  const near = new Set([hit.id]);
  for (const link of spec.links) {
    if (link.from === hit.id) near.add(link.to);
    if (link.to === hit.id) near.add(link.from);
  }
  return near;
}

/**
 * Where each segment's label stands so no two overlap: at its segment's middle, a little further out at the sides;
 * one that would overlap steps outwards twice, then drops its Latin code, and one with no room is not drawn.
 */
export function placeLabels(labels) {
  const placed = [];
  const overlaps = (box) => placed.some((o) => box.x0 < o.x1 && box.x1 > o.x0 && box.y0 < o.y1 && box.y1 > o.y0);
  const out = [];
  for (const label of [...labels].sort((a, b) => a.mid - b.mid)) {
    let done = null;
    for (const full of [true, false]) {
      const width = full ? label.width : label.short;
      for (let step = 0; step < 3 && !done; step += 1) {
        const radius = RING.label + 0.1 * Math.abs(Math.sin(label.mid)) + step * 0.09;
        const [x, y] = polar(label.mid, radius);
        const side = Math.sin(label.mid);
        const x0 = side > 0.3 ? x - width * 0.15 : side < -0.3 ? x - width * 0.85 : x - width / 2;
        const box = { x0, x1: x0 + width, y0: y - label.height / 2, y1: y + label.height / 2 };
        if (!overlaps(box)) { placed.push(box); done = { id: label.id, x: x0 + width / 2, y, full, shown: true }; }
      }
      if (done) break;
    }
    out.push(done ?? { id: label.id, x: 0, y: 0, full: false, shown: false });
  }
  return out;
}

/** The earliest moment a cell says it began, or null. */
export function replayStart(cells) {
  const times = cells.map((cell) => cell.at).filter((at) => typeof at === 'number' && Number.isFinite(at));
  return times.length ? Math.min(...times) : null;
}

/**
 * The replay's time warp: `k` in [0, 1] to a moment. Half of the pace is the calendar and half gives every distinct
 * moment the history holds an equal share, so a year with one busy day still reads as growth rather than one burst.
 */
export function replayClock(times, to) {
  const marks = [...new Set(times.filter(Number.isFinite))].sort((a, b) => a - b);
  if (!marks.length) return () => to;
  const from = marks[0];
  const end = Math.max(to, marks.at(-1));
  const stops = marks.at(-1) < end ? [...marks, end] : marks;
  const span = end - from || 1;
  const share = (index) => (stops.length > 1
    ? 0.5 * ((stops[index] - from) / span) + 0.5 * (index / (stops.length - 1)) : index);
  return (k) => {
    if (k >= 1 || stops.length === 1) return end;
    if (k <= 0) return from;
    let index = 0;
    while (index < stops.length - 2 && share(index + 1) <= k) index += 1;
    const a = share(index), b = share(index + 1);
    return stops[index] + (stops[index + 1] - stops[index]) * Math.max(0, Math.min(1, (k - a) / (b - a || 1)));
  };
}
