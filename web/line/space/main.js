import { captureClock, exposeCapture } from '../capture.js';
import { mountSpace, detectRenderTier } from './mount.js';
import { launchSource } from './launch.js';

const { source, params } = launchSource();
const capture = captureClock(params);
const tier = capture ? 'hardware' : detectRenderTier();
const force3d = params.get('force3d') === '1';
const space = mountSpace(document.querySelector('#viewport'), source, { tier, force3d, capture });
const back = document.querySelector('#back');
const training = document.querySelector('#training');
const tour = document.querySelector('#tour');
const patient = document.querySelector('#patient');
const force = document.querySelector('#force');
const cue = document.querySelector('#cue');
const captions = {
  overview: '全景', cluster: '飞进周叔所在星团', orbit: '周叔的个人轨道', forecast: '推演路径重新展开',
  memory: '记忆轨道', frontier: '前沿推送', trial: '试验匹配', return: '回到全景',
};

space.on('view', ({ view }) => {
  back.hidden = view === 'overview';
  training.hidden = view !== 'orbit';
  if (view !== 'orbit') training.setAttribute('aria-pressed', 'false');
});
space.on('tour', ({ stop, running }) => {
  cue.hidden = !running;
  cue.textContent = captions[stop] ?? '';
  tour.disabled = running;
});
space.on('comparison', ({ scenario }) => {
  training.setAttribute('aria-pressed', String(scenario?.pfmt_sets_per_day === 3));
});
back.addEventListener('click', () => void space.setMode('back'));
patient.addEventListener('click', () => void space.flyTo('P000043'));
tour.addEventListener('click', () => void space.tour());
training.addEventListener('click', () => {
  const enabled = training.getAttribute('aria-pressed') !== 'true';
  training.setAttribute('aria-pressed', String(enabled));
  void space.compareTraining(enabled);
});

if (tier === 'software' && !force3d) {
  const setForceLink = () => {
    const url = new URL(location.href);
    url.searchParams.set('force3d', '1');
    force.href = url.href;
  };
  setForceLink();
  force.hidden = false;
  if (params.has('k')) void source.snapshot().then(setForceLink).catch(() => {});
}
if (capture) exposeCapture(capture, async () => {
  if (!(await space.ready)) throw new Error('Unable to load the spatial view');
}, {
  advance: space.advanceFrame,
  render: space.renderFrame,
  state: space.captureState ?? (() => ({ mode: '3d' })),
  flyTo: space.flyTo,
  tour: space.tour,
});
if (await space.ready) tour.disabled = patient.disabled = false;
window.addEventListener('pagehide', (event) => { if (!event.persisted) space.dispose(); });
