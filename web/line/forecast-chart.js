/** Progressive weekly forecast with a bounded set of paths and exact server quantiles. */
const FONT = 'system-ui, "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif';
const GROW_MS = 780;
const FADE_MS = 480;
const MAX_PATHS = 72;

export class ForecastChart {
  constructor(canvas, capture) {
    this.capture = capture;
    this.now = capture?.now ?? (() => performance.now());
    this.requestFrame = capture?.requestFrame ?? ((callback) => requestAnimationFrame(callback));
    this.cancelFrame = capture?.cancelFrame ?? ((id) => cancelAnimationFrame(id));
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.paths = [];
    this.totalPaths = 0;
    this.maximum = 4;
    this.hasValues = false;
    this.observer = new ResizeObserver(() => this.resize());
    this.observer.observe(canvas);
    this.resize();
  }

  resize() {
    const bounds = this.canvas.getBoundingClientRect();
    this.ratio = this.capture ? 1 : Math.min(globalThis.devicePixelRatio || 1, 1.5);
    this.canvas.width = Math.max(1, Math.floor(bounds.width * this.ratio));
    this.canvas.height = Math.max(1, Math.floor(bounds.height * this.ratio));
    this.scheduleDraw();
  }

  scheduleDraw() {
    if (!this.ctx || this.frame != null) return;
    this.frame = this.requestFrame((time) => {
      this.frame = null;
      if (this.draw(time)) this.scheduleDraw();
    });
  }

  setMeta(meta) {
    this.meta = meta;
    this.scheduleDraw();
  }

  addPaths(paths, now = this.now()) {
    const sampleSize = this.totalPaths ? Math.min(6, paths.length) : Math.min(40, paths.length);
    this.totalPaths += paths.length;
    for (let i = 0; i < sampleSize; i += 1) {
      const values = paths[Math.floor(i * paths.length / sampleSize)];
      if (!Number.isFinite(values?.[0])) continue;
      this.hasValues = true;
      this.maximum = Math.max(this.maximum, ...values.filter(Number.isFinite));
      this.paths.push({ values, begins: now + i * (sampleSize > 6 ? 12 : 22) });
    }
    if (this.paths.length > MAX_PATHS) this.paths.splice(24, this.paths.length - MAX_PATHS);
    this.scheduleDraw();
  }

  setSummary(summary, now = this.now()) {
    this.quantiles = summary.quantiles;
    this.fadeAt = Math.max(now, ...this.paths.map(({ begins }) => begins + GROW_MS));
    this.maximum = Math.max(this.maximum, ...(this.quantiles?.p90 || []).filter(Number.isFinite));
    this.scheduleDraw();
  }

  draw(time) {
    const { ctx, ratio } = this;
    const { width, height } = this.canvas;
    ctx.clearRect(0, 0, width, height);
    const left = 35 * ratio;
    const right = width - 13 * ratio;
    const top = 22 * ratio;
    const bottom = height - 27 * ratio;
    if (!this.meta) return false;
    const weeks = this.meta.weeks;
    const start = this.meta?.start?.week ?? 0;
    const maximum = this.maximum * 1.08;
    const x = (week) => left + week / weeks * (right - left);
    const y = (value) => bottom - value / maximum * (bottom - top);

    ctx.font = `${10 * ratio}px ${FONT}`;
    ctx.fillStyle = '#9ab2c0';
    ctx.strokeStyle = '#1e3341';
    ctx.lineWidth = ratio * 0.7;
    ctx.textAlign = 'right';
    for (let i = 0; i <= 4; i += 1) {
      const value = maximum * i / 4;
      const py = y(value);
      ctx.beginPath();
      ctx.moveTo(left, py);
      ctx.lineTo(right, py);
      ctx.stroke();
      ctx.fillText(value.toFixed(i ? 1 : 0), left - 5 * ratio, py + 3 * ratio);
    }
    ctx.fillText(`第 ${start + weeks} 周`, right, height - 8 * ratio);
    ctx.textAlign = 'left';
    ctx.fillText(`第 ${start} 周`, left, height - 8 * ratio);
    ctx.fillStyle = '#d8bd7e';
    const { outcome, goal } = this.meta.disease || {};
    const axis = [outcome?.zh, outcome?.unit].filter(Boolean).join(' · ');
    ctx.fillText(axis ? `${axis}（估计）` : '估计值', left, 12 * ratio);

    const fade = this.fadeAt == null ? 0 : Math.max(0, Math.min(1, (time - this.fadeAt) / FADE_MS));
    if (this.hasValues) {
      if (Number.isFinite(goal?.threshold)) this.drawGoal(left, right, y(goal.threshold));
      if (fade > 0) this.drawBand(x, y, start, fade);
      if (fade < 1) this.drawPaths(x, y, time, 1 - fade);
    }
    if (fade === 1) this.paths.length = 0;
    return this.paths.some(({ begins }) => time < begins + GROW_MS)
      || (this.hasValues && this.fadeAt != null && fade < 1);
  }

  drawGoal(left, right, y) {
    const { ctx, ratio } = this;
    ctx.strokeStyle = '#4f998c';
    ctx.setLineDash([4 * ratio, 4 * ratio]);
    ctx.beginPath();
    ctx.moveTo(left, y);
    ctx.lineTo(right, y);
    ctx.stroke();
    ctx.setLineDash([]);
  }

  drawPaths(x, y, time, opacity) {
    const { ctx, ratio } = this;
    ctx.strokeStyle = '#76b8ff';
    ctx.lineWidth = 0.7 * ratio;
    ctx.globalAlpha = 0.23 * opacity;
    for (const { values, begins } of this.paths) {
      if (time < begins) continue;
      const reveal = Math.min(1, (time - begins) / GROW_MS) * (values.length - 1);
      ctx.beginPath();
      ctx.moveTo(x(0), y(values[0]));
      for (let i = 1; i <= Math.ceil(reveal); i += 1) {
        if (!Number.isFinite(values[i])) break;
        const fraction = Math.min(1, reveal - i + 1);
        ctx.lineTo(x(i - 1 + fraction), y(values[i - 1] + fraction * (values[i] - values[i - 1])));
      }
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
  }

  drawBand(x, y, start, fade) {
    const { ctx, quantiles } = this;
    if (!quantiles?.weeks?.length) return;
    const indexes = quantiles.weeks.map((week, index) => ({ week: week - start, index }))
      .filter(({ index }) => Number.isFinite(quantiles.p50[index]));
    if (!indexes.length) return;
    const paint = (low, high, opacity) => {
      ctx.fillStyle = '#68bfd4';
      ctx.globalAlpha = opacity * fade;
      ctx.beginPath();
      indexes.forEach(({ week, index }, i) => {
        if (i) ctx.lineTo(x(week), y(high[index]));
        else ctx.moveTo(x(week), y(high[index]));
      });
      for (let i = indexes.length - 1; i >= 0; i -= 1) {
        const { week, index } = indexes[i];
        ctx.lineTo(x(week), y(low[index]));
      }
      ctx.closePath();
      ctx.fill();
    };
    paint(quantiles.p10, quantiles.p90, 0.15);
    paint(quantiles.p25, quantiles.p75, 0.25);
    ctx.globalAlpha = fade;
    ctx.strokeStyle = '#91e0ed';
    ctx.lineWidth = 1.5 * this.ratio;
    ctx.beginPath();
    indexes.forEach(({ week, index }, i) => {
      if (i) ctx.lineTo(x(week), y(quantiles.p50[index]));
      else ctx.moveTo(x(week), y(quantiles.p50[index]));
    });
    ctx.stroke();
    ctx.globalAlpha = 1;
  }

  destroy() {
    this.cancelFrame(this.frame);
    this.observer.disconnect();
  }
}
