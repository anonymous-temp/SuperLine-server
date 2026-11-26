/**
 * The flat readout beside the 3D forecast (§7.3): the chosen outcome's median and P10–P90 band over the
 * weeks drawn so far, the probability of the goal, and how many sample paths have been drawn.
 * All words come from the forecast's disease spec; nothing here knows a disease.
 */
import { headlineText } from './forecast.js';
import { STRAND_COLOURS } from './orbit.js';

const SVG = 'http://www.w3.org/2000/svg';
const W = 380;
const H = 150;
const PAD = { left: 34, right: 10, top: 10, bottom: 20 };

function el(tag, attrs = {}, parent) {
  const node = document.createElementNS(SVG, tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  parent?.append(node);
  return node;
}

function quantile(sorted, q) {
  if (!sorted.length) return null;
  const at = (sorted.length - 1) * q;
  const lo = Math.floor(at);
  const hi = Math.ceil(at);
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (at - lo);
}

/** Bands from the paths received so far, cached per stream version. */
function bands(frame) {
  if (frame.bandsVersion === frame.version && frame.bandsCache) return frame.bandsCache;
  const weeks = frame.meta.weeks;
  const result = { p10: [], p50: [], p90: [] };
  for (let w = 0; w <= weeks; w += 1) {
    const column = [];
    for (const path of frame.paths) if (path[w] != null) column.push(path[w]);
    column.sort((a, b) => a - b);
    result.p10.push(quantile(column, 0.1));
    result.p50.push(quantile(column, 0.5));
    result.p90.push(quantile(column, 0.9));
  }
  frame.bandsCache = result;
  frame.bandsVersion = frame.version;
  return result;
}

export class Readout {
  constructor(host) {
    this.root = document.createElement('div');
    this.root.className = 'line-space-readout';
    this.root.hidden = true;
    this.title = document.createElement('div');
    this.title.className = 'line-space-readout-title';
    this.rows = document.createElement('div');
    this.rows.className = 'line-space-readout-rows';
    this.svg = el('svg', { viewBox: `0 0 ${W} ${H}`, class: 'line-space-readout-chart', role: 'img' });
    this.foot = document.createElement('div');
    this.foot.className = 'line-space-readout-foot';
    this.root.append(this.title, this.svg, this.rows, this.foot);
    host.append(this.root);
    this.key = '';
  }

  clear() {
    this.root.hidden = true;
    this.key = '';
  }

  /** frames: {current, fork0, fork1} from ForecastMotion; labels: {key: words}. */
  update(frames, labels) {
    const keys = Object.keys(frames).filter((key) => key !== 'previous' && frames[key]?.meta);
    if (!keys.length) {
      this.clear();
      return;
    }
    const meta = frames.current?.meta ?? frames[keys[0]].meta;
    const outcome = meta.disease?.outcome;
    const display = outcome?.display ?? { lo: 0, hi: 8, log: false };
    const state = keys.map((key) => {
      const f = frames[key];
      return [key, f.version, f.weeks, f.visible, f.conclusion, Boolean(f.summary)].join(':');
    }).join('|');
    if (state === this.key) return;
    this.key = state;
    this.root.hidden = false;
    const unit = outcome?.unit ? ` · ${outcome.unit}` : '';
    this.title.textContent = `${outcome?.zh ?? '推演'}${unit} · 中位数与 P10–P90 · 估计`;

    const weeks = meta.weeks;
    const ty = display.log ? Math.log : (v) => v;
    const lo = ty(Math.max(display.lo, display.log ? 1e-3 : -Infinity));
    let hi = ty(display.hi);
    for (const key of keys) {
      const top = Math.max(...bands(frames[key]).p90.filter((v) => v != null));
      if (Number.isFinite(top)) hi = Math.max(lo + 1e-6, Math.min(hi, ty(top) + (display.log ? 0.25 : 0.5)));
    }
    const x = (w) => PAD.left + (W - PAD.left - PAD.right) * w / weeks;
    const y = (v) => PAD.top + (H - PAD.top - PAD.bottom) * (1 - (ty(Math.max(v, display.lo || 1e-3)) - lo) / (hi - lo));
    this.svg.replaceChildren();
    el('line', { x1: PAD.left, x2: W - PAD.right, y1: H - PAD.bottom, y2: H - PAD.bottom, class: 'axis' }, this.svg);
    const ticks = display.log ? [1, 5, 20, 100] : [0, 2, 4, 6, 8];
    for (const tick of ticks) {
      if (ty(tick) < lo || ty(tick) > hi) continue;
      el('line', { x1: PAD.left, x2: W - PAD.right, y1: y(tick), y2: y(tick), class: 'grid' }, this.svg);
      el('text', { x: PAD.left - 6, y: y(tick) + 3, class: 'tick', 'text-anchor': 'end' }, this.svg).textContent = String(tick);
    }
    if (outcome?.upper_normal) {
      const at = y(outcome.upper_normal);
      el('line', { x1: PAD.left, x2: W - PAD.right, y1: at, y2: at, class: 'limit' }, this.svg);
    }
    for (const [label, w] of [['0', 0], [`${weeks} 周`, weeks]]) {
      el('text', { x: x(w), y: H - 5, class: 'tick', 'text-anchor': w ? 'end' : 'start' }, this.svg).textContent = label;
    }
    for (const key of keys) {
      const frame = frames[key];
      const band = bands(frame);
      const upto = Math.min(weeks, frame.weeks);
      const colour = STRAND_COLOURS[key];
      const upper = [];
      const lower = [];
      const middle = [];
      for (let w = 0; w <= upto; w += 1) {
        if (band.p90[w] == null) continue;
        upper.push(`${x(w)},${y(band.p90[w])}`);
        lower.unshift(`${x(w)},${y(band.p10[w])}`);
        middle.push(`${x(w)},${y(band.p50[w])}`);
      }
      if (middle.length > 1) {
        el('polygon', { points: [...upper, ...lower].join(' '), fill: colour, 'fill-opacity': 0.14 }, this.svg);
        el('polyline', { points: middle.join(' '), stroke: colour, fill: 'none', 'stroke-width': 1.6 }, this.svg);
      }
    }
    this.rows.replaceChildren();
    for (const key of keys) {
      const frame = frames[key];
      const row = document.createElement('div');
      row.className = 'line-space-readout-row';
      row.style.setProperty('--strand', STRAND_COLOURS[key]);
      const name = document.createElement('span');
      name.textContent = labels[key] ?? '';
      const value = document.createElement('strong');
      value.textContent = frame.summary
        ? headlineText(frame.meta, frame.conclusion) ?? frame.summary.goal.headline?.text ?? '资料不足'
        : '推演中';
      row.append(name, value);
      this.rows.append(row);
    }
    const drawn = keys.reduce((sum, key) => sum + Math.min(frames[key].visible, frames[key].paths.length), 0);
    this.foot.textContent = `已抽样 ${drawn.toLocaleString('en-US')} 条路径 · 占位模型`;
  }
}
