import assert from 'node:assert/strict';
import test from 'node:test';
import { ForecastChart } from '../forecast-chart.js';

test('forecast grows partial weekly paths and settles into the streamed quantile band', () => {
  const strokes = [];
  const labels = [];
  let segment = [];
  const context = new Proxy({
    beginPath() { segment = []; },
    lineTo(x, y) { segment.push([x, y]); },
    stroke() { strokes.push({ colour: this.strokeStyle, segment }); },
    fillText(text) { labels.push(text); },
  }, { get: (target, key) => target[key] ?? (() => {}) });
  globalThis.ResizeObserver = class { observe() {} disconnect() {} };
  globalThis.requestAnimationFrame = () => 1;
  globalThis.cancelAnimationFrame = () => {};
  const chart = new ForecastChart({ getContext: () => context, getBoundingClientRect: () => ({ width: 300, height: 220 }) });
  chart.setMeta({ weeks: 4, start: { week: 12, value: 2 }, disease: { outcome: { zh: 'CEA', unit: 'ng/mL' }, goal: { kind: 'keep' } } });
  chart.addPaths([[2, 1.4, 1.2, null, null]], 100);
  assert.equal(chart.draw(500), true);
  assert.equal(chart.totalPaths, 1);
  assert.equal(strokes.some(({ colour }) => colour === '#4f998c'), false);
  assert.equal(chart.hasValues, true);
  assert.equal(labels.includes('CEA · ng/mL（估计）'), true);
  assert.equal(strokes.find(({ colour }) => colour === '#76b8ff').segment.length, 2);
  chart.addPaths([[2, 1.2, 0.9, 0.8, 0.6]], 500);
  chart.setSummary({ quantiles: {
    weeks: [12, 13, 14, 15, 16],
    p10: [2, 1.1, 0.8, 0.7, 0.5], p25: [2, 1.2, 0.9, 0.7, 0.5],
    p50: [2, 1.3, 1, 0.8, 0.6],
    p75: [2, 1.4, 1.1, 0.9, 0.7], p90: [2, 1.5, 1.2, 1, 0.8],
  } }, 500);
  assert.equal(chart.draw(2000), false);
  assert.equal(strokes.find(({ colour }) => colour === '#91e0ed').segment.length, 4);
  assert.equal(chart.paths.length, 0);
  chart.destroy();
});
