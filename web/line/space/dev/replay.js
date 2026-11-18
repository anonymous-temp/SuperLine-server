import { launchSource } from '../launch.js';
import { mountSpace } from '../mount.js';
import { waitFor } from '../tour.js';

const { source, params } = launchSource();
const cue = document.querySelector('#cue');
const restart = document.querySelector('#restart');
const name = params.get('script') ?? 'seven-motions';
let controller;
let space;

async function play() {
  controller?.abort();
  space?.dispose();
  controller = new AbortController();
  const { signal } = controller;
  restart.disabled = true;
  if (!['seven-motions', 'guided-tour'].includes(name)) {
    cue.textContent = '找不到该事件脚本。';
    return;
  }
  try {
    const response = await fetch(new URL(`./${name}.json`, import.meta.url), { signal });
    if (!response.ok) throw new Error('Replay asset unavailable');
    const script = await response.json();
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
    space = mountSpace(document.querySelector('#viewport'), replay, { force3d: true });
    const localSpace = space;
    const tourCues = {
      overview: '巡游 · 全景', cluster: '巡游 · 飞入周叔所在星团', orbit: '巡游 · 个人轨道',
      forecast: '巡游 · 推演路径重新展开', memory: '巡游 · 记忆星',
      frontier: '巡游 · 前沿光束', trial: '巡游 · 试验匹配', return: '巡游 · 回到全景',
    };
    localSpace.on('tour', ({ running, stop }) => {
      if (!signal.aborted && running) cue.textContent = tourCues[stop];
    });
    localSpace.on('error', ({ message }) => { if (!signal.aborted) cue.textContent = message; });
    if (!(await localSpace.ready) || signal.aborted) return;
    restart.disabled = false;
    for (const step of script.steps) {
      if (signal.aborted) return;
      cue.textContent = step.caption;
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
      if (step.action === 'patient') await localSpace.flyTo(script.patient);
      if (step.action === 'training') void localSpace.compareTraining();
      if (step.action === 'back' || step.action === 'overview') await localSpace.setMode(step.action);
      if (step.action === 'tour') await localSpace.tour();
      await waitFor(step.hold ?? 1000, signal);
    }
    if (!signal.aborted) cue.textContent = '回放完成';
  } catch (error) {
    if (!signal.aborted) cue.textContent = '回放载入中断，请检查授权后重试。';
  } finally {
    if (!signal.aborted) restart.disabled = false;
  }
}

restart.addEventListener('click', () => void play());
window.addEventListener('pagehide', (event) => {
  if (event.persisted) return;
  controller?.abort();
  space?.dispose();
});
void play();
