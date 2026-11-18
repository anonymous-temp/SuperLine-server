import assert from 'node:assert/strict';
import test from 'node:test';
import { frontierItem, trialItem } from '../panels.js';
import { runFlatTour } from '../space/tour.js';

test('left panel presents stored frontier counts and exposes each trial as a toggle', () => {
  const frontier = frontierItem({ title: '尿控研究', source: '临江 & 研究', relevant: 1234, pushed: 2 });
  assert.match(frontier, /尿控研究/);
  assert.match(frontier, /临江 &amp; 研究 · 相关 1,234 位 · 已推送 2 位/);
  const trial = trialItem({ trial_id: 'SLT-0007', title: '术后训练', eligible: 8, uncertain: 12 }, 'SLT-0007');
  assert.match(trial, /type="button" data-trial="SLT-0007" aria-pressed="true"/);
  assert.match(trial, /初筛符合 8 位 · 待核对 12 位/);
});

test('flat tour holds each view and visits Zhou, his card, the restarted forecast, frontier and trials in order', async () => {
  const visited = [];
  await runFlatTour((stop) => visited.push(stop), (delay) => assert.ok(delay > 0));
  assert.deepEqual(visited, ['patient', 'card', 'forecast', 'frontier', 'trial']);
});

test('stopping the flat tour prevents the remaining panels from being opened', async () => {
  const controller = new AbortController();
  const visited = [];
  await runFlatTour((stop) => {
    visited.push(stop);
    if (stop === 'card') controller.abort();
  }, () => {}, controller.signal);
  assert.deepEqual(visited, ['patient', 'card']);
});
