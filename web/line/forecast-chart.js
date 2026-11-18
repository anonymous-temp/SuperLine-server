/** Progressive weekly forecast chart with growing paths and quantile bands. */
export class ForecastChart {
  constructor(canvas) {
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.meta = null;
    this.paths = [];
    this.totalPaths = 0;
    this.quantiles = null;
    this.goal = null;
    this.running = true;
    this.resizeObserver = new ResizeObserver(() => this.resize());
    this.resizeObserver.observe(canvas);
    this.resize();
    const frame = () => {
      if (!this.running) return;
      this.draw();
      this.handle = requestAnimationFrame(frame);
    };
    this.handle = requestAnimationFrame(frame);
  }

  resize() {
    const bounds = this.canvas.getBoundingClientRect();
    const ratio = Math.min(devicePixelRatio || 1, 2);
    this.canvas.width = Math.max(1, Math.floor(bounds.width * ratio));
    this.canvas.height = Math.max(1, Math.floor(bounds.height * ratio));
    this.ratio = ratio;
  }

  setMeta(meta) {
    this.meta = meta;
    this.paths = [];
    this.totalPaths = 0;
    this.quantiles = null;
  }

  addPaths(paths) {
    this.totalPaths += paths.length;
    for (const values of paths.slice(0, Math.max(0, 60 - this.paths.length))) {
      this.paths.push({ values, reveal: 1 });
    }
  }

  setSummary(summary) {
    this.quantiles = summary.quantiles;
    this.goal = summary.goal;
  }

  draw() {
    const context = this.ctx;
    const width = this.canvas.width;
    const height = this.canvas.height;
    const ratio = this.ratio;
    context.clearRect(0, 0, width, height);
    const pad = { left: 35 * ratio, right: 12 * ratio, top: 20 * ratio, bottom: 28 * ratio };
    const plotWidth = width - pad.left - pad.right;
    const plotHeight = height - pad.top - pad.bottom;
    const weeks = this.meta?.weeks || 16;
    const startWeek = this.meta?.start?.week || 0;
    const maximum = Math.max(4, ...this.paths.flatMap((path) => path.values.filter((value) => value != null)), ...(this.quantiles?.p90 || [0])) * 1.08;
    const x = (weekIndex) => pad.left + weekIndex / Math.max(1, weeks) * plotWidth;
    const y = (value) => pad.top + (1 - value / maximum) * plotHeight;
    context.font = `${9 * ratio}px system-ui, sans-serif`;
    context.textAlign = 'right';
    context.fillStyle = '#526f82';
    context.strokeStyle = 'rgba(101, 139, 160, 0.12)';
    context.lineWidth = ratio * 0.6;
    for (let tick = 0; tick <= 4; tick += 1) {
      const value = maximum * tick / 4;
      context.beginPath();
      context.moveTo(pad.left, y(value));
      context.lineTo(width - pad.right, y(value));
      context.stroke();
      context.fillText(value.toFixed(tick === 0 ? 0 : 1), pad.left - 5 * ratio, y(value) + 3 * ratio);
    }
    context.textAlign = 'left';
    context.fillStyle = '#d0b674';
    context.fillText('每天垫数（估计）', pad.left, 11 * ratio);
    context.textAlign = 'right';
    context.fillStyle = '#526f82';
    context.fillText(`第 ${startWeek + weeks} 周`, width - pad.right, height - 8 * ratio);
    context.textAlign = 'left';
    context.fillText(`第 ${startWeek} 周`, pad.left, height - 8 * ratio);

    if (this.quantiles?.weeks?.length) this.drawBand(x, y, startWeek, ratio);
    context.strokeStyle = 'rgba(85, 223, 176, 0.4)';
    context.setLineDash([4 * ratio, 4 * ratio]);
    context.beginPath();
    context.moveTo(pad.left, y(1));
    context.lineTo(width - pad.right, y(1));
    context.stroke();
    context.setLineDash([]);

    for (const path of this.paths) {
      path.reveal = Math.min(path.values.length, path.reveal + 0.12);
      context.strokeStyle = 'rgba(112, 167, 255, 0.16)';
      context.lineWidth = ratio * 0.65;
      context.beginPath();
      let started = false;
      const visible = Math.floor(path.reveal);
      for (let index = 0; index < visible; index += 1) {
        const value = path.values[index];
        if (value == null) break;
        if (!started) { context.moveTo(x(index), y(value)); started = true; }
        else context.lineTo(x(index), y(value));
      }
      if (started) context.stroke();
    }
    if (!this.paths.length) {
      context.textAlign = 'center';
      context.fillStyle = '#5b788b';
      context.fillText('正在接收推演路径', pad.left + plotWidth / 2, pad.top + plotHeight / 2);
    }
  }

  drawBand(x, y, startWeek, ratio) {
    const quantiles = this.quantiles;
    const context = this.ctx;
    const paint = (low, high, colour) => {
      context.fillStyle = colour;
      context.beginPath();
      quantiles.weeks.forEach((week, index) => {
        const px = x(week - startWeek);
        const py = y(high[index]);
        if (index === 0) context.moveTo(px, py); else context.lineTo(px, py);
      });
      for (let index = quantiles.weeks.length - 1; index >= 0; index -= 1) {
        context.lineTo(x(quantiles.weeks[index] - startWeek), y(low[index]));
      }
      context.closePath();
      context.fill();
    };
    paint(quantiles.p10, quantiles.p90, 'rgba(85, 178, 205, 0.08)');
    paint(quantiles.p25, quantiles.p75, 'rgba(85, 178, 205, 0.15)');
    context.strokeStyle = '#80d3e6';
    context.lineWidth = ratio * 1.4;
    context.beginPath();
    quantiles.weeks.forEach((week, index) => {
      if (index === 0) context.moveTo(x(week - startWeek), y(quantiles.p50[index]));
      else context.lineTo(x(week - startWeek), y(quantiles.p50[index]));
    });
    context.stroke();
  }

  destroy() {
    this.running = false;
    cancelAnimationFrame(this.handle);
    this.resizeObserver.disconnect();
  }
}
