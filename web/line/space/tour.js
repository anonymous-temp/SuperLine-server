export const TOUR_STOPS = Object.freeze([
  ['overview', 1500],
  ['cluster', 1700],
  ['orbit', 1600],
  ['forecast', 2400],
  ['memory', 2700],
  ['frontier', 3000],
  ['trial', 3000],
  ['return', 0],
]);

const FLAT_STOPS = [
  ['patient', 1300], ['card', 2200], ['forecast', 3200], ['frontier', 2800], ['trial', 3000],
];

export function waitFor(ms, signal) {
  if (!ms || signal?.aborted) return Promise.resolve();
  return new Promise((resolve) => {
    function finish() {
      clearTimeout(timer);
      signal?.removeEventListener('abort', finish);
      resolve();
    }
    const timer = setTimeout(finish, ms);
    signal?.addEventListener('abort', finish, { once: true });
  });
}

async function runStops(stops, visit, wait, signal) {
  for (const [stop, hold] of stops) {
    if (signal?.aborted) return;
    await visit(stop);
    if (signal?.aborted) return;
    await wait(hold, signal);
  }
}

export const runTour = (visit, wait = waitFor, signal) => runStops(TOUR_STOPS, visit, wait, signal);
export const runFlatTour = (visit, wait = waitFor, signal) => runStops(FLAT_STOPS, visit, wait, signal);
