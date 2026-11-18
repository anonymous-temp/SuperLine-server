/**
 * SSE lifecycle. Each connection takes a fresh snapshot and explicitly resumes
 * at its seq via S2's after parameter. A stale cursor or batch gap repeats both.
 */
export class LiveConnection {
  constructor(store, options = {}) {
    this.store = store;
    this.url = options.url || '/api/v1/stream';
    this.snapshotUrl = options.snapshotUrl || '/api/v1/snapshot';
    this.fetchFn = options.fetchFn || ((...args) => fetch(...args));
    this.EventSourceImpl = options.EventSourceImpl || globalThis.EventSource;
    this.retryDelay = options.retryDelay ?? 1500;
    this.setTimeoutFn = options.setTimeoutFn || setTimeout;
    this.clearTimeoutFn = options.clearTimeoutFn || clearTimeout;
    this.onAuthenticated = options.onAuthenticated;
    this.active = false;
    this.source = null;
    this.request = null;
    this.timer = null;
  }

  start() {
    if (this.active) return;
    this.active = true;
    return this.refresh();
  }

  async refresh() {
    if (!this.active) return;
    this.clearTimer();
    this.closeSource();
    this.request?.abort();
    const request = new AbortController();
    this.request = request;
    this.status(false, '正在同步实时数据');
    try {
      const response = await this.fetchFn(this.snapshotUrl, {
        credentials: 'same-origin', cache: 'no-store', signal: request.signal,
      });
      if (!response.ok) throw new Error(`Snapshot request failed: ${response.status}`);
      const snapshot = await response.json();
      if (request.signal.aborted) return;
      if (!Number.isSafeInteger(snapshot.seq)) throw new TypeError('Snapshot seq must be an integer');
      this.snapshotUrl = this.snapshotUrl.split('?')[0];
      this.onAuthenticated?.();
      this.store.loadSnapshot(snapshot);
      this.connect(snapshot.seq);
    } catch {
      if (!request.signal.aborted) this.scheduleRetry();
    } finally {
      if (this.request === request) this.request = null;
    }
  }

  connect(seq) {
    const separator = this.url.includes('?') ? '&' : '?';
    const source = new this.EventSourceImpl(`${this.url}${separator}after=${seq}`, { withCredentials: true });
    this.source = source;
    const accept = ({ data }) => {
      if (this.source !== source) return;
      try {
        this.store.applyBatch(JSON.parse(data));
      } catch {
        this.refresh();
      }
    };
    source.onopen = () => {
      if (this.source === source) this.status(true, '');
    };
    source.onmessage = accept;
    source.addEventListener('batch', accept);
    source.addEventListener('reset', () => {
      if (this.source === source) this.refresh();
    });
    source.onerror = () => {
      if (this.source === source) this.scheduleRetry();
    };
  }

  status(connected, message) {
    this.store.emit('status', { connected, message });
  }

  scheduleRetry() {
    if (!this.active || this.timer != null) return;
    this.closeSource();
    this.status(false, '连接中断，正在重连');
    this.timer = this.setTimeoutFn(() => {
      this.timer = null;
      this.refresh();
    }, this.retryDelay);
  }

  clearTimer() {
    if (this.timer != null) this.clearTimeoutFn(this.timer);
    this.timer = null;
  }

  closeSource() {
    const source = this.source;
    this.source = null;
    source?.close();
  }

  stop() {
    this.active = false;
    this.request?.abort();
    this.clearTimer();
    this.closeSource();
  }
}
