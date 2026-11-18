/**
 * Minimal event emitter shared by the flat and spatial views.
 * on(type, listener) returns an unsubscribe function; emit catches listener errors
 * asynchronously so one view cannot interrupt the data pipeline.
 */
export class EventEmitter {
  constructor() {
    this.listeners = new Map();
  }

  on(type, listener) {
    if (!this.listeners.has(type)) this.listeners.set(type, new Set());
    this.listeners.get(type).add(listener);
    return () => this.listeners.get(type)?.delete(listener);
  }

  emit(type, detail) {
    for (const listener of this.listeners.get(type) || []) {
      try {
        listener(detail);
      } catch (error) {
        queueMicrotask(() => { throw error; });
      }
    }
  }
}
