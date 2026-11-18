/**
 * SSE lifecycle: snapshot first, then batches. Any disconnect closes the old
 * source, refetches a snapshot and opens a fresh stream. A reset or seq gap uses
 * the same recovery path, so no aggregate delta is applied to the wrong base.
 */
export class LiveConnection {
  constructor(store, options = {}) {
    this.store = store;
    this.url = options.url || '/api/v1/stream';
    this.snapshotUrl = options.snapshotUrl || '/api/v1/snapshot';
    this.fetchFn = options.fetchFn || fetch;
    this.EventSourceImpl = options.EventSourceImpl || globalThis.EventSource;
    this.retryDelay = options.retryDelay ?? 1500;
    this.setTimeoutFn = options.setTimeoutFn || setTimeout;
    this.clearTimeoutFn = options.clearTimeoutFn || clearTimeout;
    this.active = false;
    this.generation = 0;
    this.source = null;
    this.timer = null;
    this.recovering = null;
  }

  async start() {
    if (this.active) return this.recovering;
    this.active = true;
    await this.recover();
  }

  async refresh() {
    if (!this.active) return;
    await this.recover();
  }

  recover() {
    if (this.recovering) return this.recovering;
    const generation = ++this.generation;
    this.clearTimer();
    this.closeSource();
    this.store.emit('status', { connected: false, message: '正在同步' });
    this.recovering = (async () => {
      try {
        const response = await this.fetchFn(this.snapshotUrl, { credentials: 'same-origin', cache: 'no-store' });
        if (!response.ok) throw new Error(`Snapshot request failed: ${response.status}`);
        const snapshot = await response.json();
        if (!this.active || generation !== this.generation) return;
        this.store.loadSnapshot(snapshot);
        this.connect(generation);
      } catch (error) {
        if (this.active && generation === this.generation) this.scheduleRetry();
      } finally {
        this.recovering = null;
      }
    })();
    return this.recovering;
  }

  connect(generation) {
    if (!this.EventSourceImpl) {
      this.scheduleRetry();
      return;
    }
    const source = new this.EventSourceImpl(this.url, { withCredentials: true });
    this.source = source;
    source.onopen = () => {
      if (generation === this.generation) this.store.emit('status', { connected: true, message: '' });
    };
    source.onmessage = (message) => {
      if (generation === this.generation) this.acceptBatch(message.data, generation);
    };
    const onBatch = (message) => {
      if (generation === this.generation) this.acceptBatch(message.data, generation);
    };
    if (source.addEventListener) source.addEventListener('batch', onBatch);
    else source.onbatch = onBatch;
    const onReset = (event) => {
      event?.preventDefault?.();
      if (generation === this.generation) this.recover();
    };
    if (source.addEventListener) source.addEventListener('reset', onReset);
    else source.onreset = onReset;
    source.onerror = () => {
      if (generation !== this.generation || !this.active) return;
      this.store.emit('status', { connected: false, message: '连接中断，正在重连' });
      this.scheduleRetry();
    };
  }

  acceptBatch(data, generation) {
    try {
      const batch = JSON.parse(data);
      if (batch.seq > this.store.state.seq + 1) {
        this.recover();
        return;
      }
      this.store.applyBatch(batch);
    } catch (error) {
      if (generation === this.generation) this.recover();
    }
  }

  scheduleRetry() {
    if (!this.active || this.timer != null) return;
    this.closeSource();
    this.store.emit('status', { connected: false, message: '连接中断，正在重连' });
    this.timer = this.setTimeoutFn(() => {
      this.timer = null;
      this.recover();
    }, this.retryDelay);
  }

  clearTimer() {
    if (this.timer != null) this.clearTimeoutFn(this.timer);
    this.timer = null;
  }

  closeSource() {
    this.source?.close();
    this.source = null;
  }

  stop() {
    this.active = false;
    this.generation += 1;
    this.clearTimer();
    this.closeSource();
  }
}
