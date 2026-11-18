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

export async function runTour(visit, wait = waitFor, signal) {
  for (const [stop, hold] of TOUR_STOPS) {
    if (signal?.aborted) return;
    await visit(stop);
    if (signal?.aborted) return;
    await wait(hold, signal);
  }
}
