import { captureClock, exposeCapture } from '../../capture.js';
import { launchSource } from '../launch.js';
import { mountSpace } from '../mount.js';
import { waitFor } from '../tour.js';

const { source, params } = launchSource();
const capture = captureClock(params);
const hold = capture?.wait ?? waitFor;
const cue = document.querySelector('#cue');
const restart = document.querySelector('#restart');
const name = params.get('script') ?? 'seven-motions';
const patient = params.get('patient');
if (params.get('capture') === '1' || params.get('film') === '1') document.body.classList.add('film');
let controller;
let space;
let replayStatus = 'idle';
let replayStep = null;

async function play() {
  controller?.abort();
  space?.dispose();
  controller = new AbortController();
  const { signal } = controller;
  restart.disabled = true;
  replayStatus = 'loading';
  replayStep = null;
  if (!['seven-motions', 'guided-tour', 'world'].includes(name) || (name === 'world' && !/^P\d{6}$/.test(patient ?? ''))) {
    cue.textContent = '找不到该事件脚本。';
    replayStatus = 'failed';
    return false;
  }
  function fail() {
    if (signal.aborted) return;
    replayStatus = 'failed';
    cue.textContent = '回放载入中断，请检查授权后重试。';
  }
  try {
    let script;
    if (name === 'world') {
      // Built by the server for this patient from his disease spec, his ledger and the population.
      await source.snapshot(signal);
      script = await source.tour(patient, signal);
    } else {
      const response = await fetch(new URL(`./${name}.json`, import.meta.url), { signal });
      if (!response.ok) throw new Error('Replay asset unavailable');
      script = await response.json();
    }
    let baseline;
    let batch;
    let seq;
    let id = 1;
    const replay = {
      ...source,
      async snapshot(snapshotSignal) {
        baseline = await source.snapshot(snapshotSignal);
        seq = baseline.seq;
        return { ...baseline, recent_events: [] };
      },
      subscribe(handlers) {
        batch = handlers.batch;
        return () => { batch = null; };
      },
    };
    space = mountSpace(document.querySelector('#viewport'), replay, {
      force3d: true, capture, tourPatient: script.patient, mode: script.grouping,
    });
    const localSpace = space;
    const tourCues = {
      overview: '巡游 · 全景', cluster: '巡游 · 飞入所在星团', orbit: '巡游 · 个人轨道',
      forecast: '巡游 · 推演路径重新展开', memory: '巡游 · 记忆星',
      frontier: '巡游 · 前沿光束', trial: '巡游 · 试验匹配', return: '巡游 · 回到全景',
    };
    localSpace.on('tour', ({ running, stop }) => {
      if (!signal.aborted && running) cue.textContent = tourCues[stop];
    });
    localSpace.on('error', ({ message }) => { if (!signal.aborted) cue.textContent = message; });
    if (!(await localSpace.ready) || signal.aborted) {
      fail();
      return false;
    }
    replayStatus = 'running';
    void runScript().catch(fail);
    return true;

    async function runScript() {
      for (const [index, step] of script.steps.entries()) {
        if (signal.aborted) return;
        replayStep = index;
        cue.textContent = step.caption;
        for (const frame of step.frames ?? []) {
          if (signal.aborted) return;
          batch({ seq: ++seq, levels: baseline.levels, groups: frame.groups, group_flows: frame.group_flows, events: [] });
          await hold(step.frame_ms ?? 400, signal);
        }
        if (step.flows || step.events) {
          const levels = [...baseline.levels];
          const flows = [];
          for (const [from, to, fraction] of step.flows ?? []) {
            const count = Math.floor(levels[from] * fraction);
            flows.push([from, to, count]);
            levels[from] -= count;
            levels[to] += count;
          }
          const events = (step.events ?? []).map((event) => ({
            id: id++, sim_time: baseline.sim_time, source: 'replay', ...event,
          }));
          batch({ seq: ++seq, levels, flows, events });
          baseline = { ...baseline, levels };
        }
        let completed;
        if (step.action === 'patient') completed = await localSpace.flyTo(script.patient);
        if (step.action === 'training') void localSpace.compareTraining();
        if (step.action === 'forecast') void localSpace.regrow();
        if (step.action === 'fork') void localSpace.compareFork(step.fork ?? 0);
        if (step.action === 'fact') void localSpace.assumeFact(step.fact);
        if (step.action === 'peers') completed = await localSpace.lightPeers();
        if (step.action === 'orbit') {
          completed = await localSpace.returnToOrbit();
          if (completed) completed = await localSpace.showOrbitSections();
        }
        if (step.action === 'back' || step.action === 'overview') completed = await localSpace.setMode(step.action);
        if (step.action === 'tour') completed = await localSpace.tour();
        if (capture && completed === false) throw new Error('Replay action interrupted');
        const framesTime = (step.frames?.length ?? 0) * (step.frame_ms ?? 400);
        await hold(Math.max(0, (step.hold ?? 1000) - framesTime), signal);
      }
      if (!signal.aborted) {
        replayStatus = 'complete';
        if (!document.body.classList.contains('film')) cue.textContent = '回放完成';
      }
    }
  } catch {
    fail();
    return false;
  } finally {
    if (!signal.aborted) restart.disabled = false;
  }
}

restart.addEventListener('click', () => {
  const starting = play();
  capture?.track(starting);
});
window.addEventListener('pagehide', (event) => {
  if (event.persisted) return;
  controller?.abort();
  space?.dispose();
});
const starting = play();
if (capture) exposeCapture(capture, async () => {
  if (!(await starting)) throw new Error('Unable to load replay');
}, {
  advance: (time) => space?.advanceFrame?.(time),
  render: (time, delta) => space?.renderFrame?.(time, delta),
  state: () => ({ ...space?.captureState?.(), replay: replayStatus, replayStep }),
  flyTo: (id) => space?.flyTo(id),
  tour: () => space?.tour(),
});
