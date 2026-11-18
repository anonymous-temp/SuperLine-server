/** The recording clock is driven only by explicit frames. */
export class CaptureClock {
  #time = 0;
  #rounding = 0;
  #timers = new Set();
  #frames = new Map();
  #nextFrame = 0;
  #pending = new Set();

  now = () => this.#time;

  after(delay, callback) {
    const timer = { at: this.#time + delay, callback };
    this.#timers.add(timer);
    return () => this.#timers.delete(timer);
  }

  wait = (ms, signal) => {
    if (!ms || signal?.aborted) return Promise.resolve();
    return new Promise((resolve) => {
      const finish = () => {
        cancel();
        signal?.removeEventListener('abort', finish);
        resolve();
      };
      const cancel = this.after(ms, finish);
      signal?.addEventListener('abort', finish, { once: true });
    });
  };

  requestFrame = (callback) => {
    const id = ++this.#nextFrame;
    this.#frames.set(id, callback);
    return id;
  };

  cancelFrame = (id) => { this.#frames.delete(id); };

  track(promise) {
    // Track finite data reads. Operations that wait for a flight or hold are driven by step().
    const settled = promise.then(() => {}, () => {}).finally(() => this.#pending.delete(settled));
    this.#pending.add(settled);
    return promise;
  }

  async settle() {
    // Drain promise continuations from actions, timers and reads without advancing visual time.
    for (;;) {
      await new Promise((resolve) => setTimeout(resolve, 0));
      if (!this.#pending.size) return;
      await Promise.all(this.#pending);
    }
  }

  advance(dt) {
    // Compensate for accumulating non-integer frame durations over long recordings.
    const corrected = dt - this.#rounding;
    const next = this.#time + corrected;
    this.#rounding = (next - this.#time) - corrected;
    this.#time = next;
    const due = [...this.#timers].filter(({ at }) => at <= this.#time + 1e-7).sort((a, b) => a.at - b.at);
    for (const timer of due) if (this.#timers.delete(timer)) timer.callback();
  }

  draw() {
    for (const id of [...this.#frames.keys()]) {
      const callback = this.#frames.get(id);
      this.#frames.delete(id);
      callback?.(this.#time);
    }
  }
}

export function captureClock(params) {
  return params.get('capture') === '1' ? new CaptureClock() : null;
}

export function exposeCapture(clock, load, { advance, render, state, ...actions }, target = window) {
  let loaded = false;
  let startup;
  let queue = Promise.resolve();
  const renderFrame = (dt) => {
    clock.draw();
    render(clock.now(), dt);
  };
  function ready() {
    startup ??= (async () => {
      await load();
      await clock.settle();
      renderFrame(0);
      loaded = true;
    })();
    return startup;
  }
  target.__lineCapture = {
    ...actions,
    ready,
    step(dt) {
      if (!Number.isFinite(dt) || dt < 0) return Promise.reject(new RangeError('Invalid frame duration'));
      const frame = queue.then(async () => {
        await ready();
        await clock.settle();
        clock.advance(dt);
        advance?.(clock.now());
        await clock.settle();
        renderFrame(dt);
      });
      queue = frame.catch(() => {});
      return frame;
    },
    state: () => ({ ...state(), ready: loaded, timeMs: clock.now() }),
  };
}
