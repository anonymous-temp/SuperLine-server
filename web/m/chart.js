const NS = "http://www.w3.org/2000/svg";
const COLORS = {current: "var(--series-1)", training: "var(--series-2)", history: "var(--ink)"};

function node(tag, attrs = {}, content = null) {
  const item = document.createElementNS(NS, tag);
  for (const [key, value] of Object.entries(attrs)) item.setAttribute(key, String(value));
  if (content !== null) item.textContent = content;
  return item;
}

function clear(svg) {
  svg.replaceChildren();
}

function text(svg, x, y, value, attrs = {}) {
  svg.append(node("text", {x, y, ...attrs}, value));
}

function path(svg, points, color, width = 2, opacity = 1, dash = null) {
  if (!points.length) return;
  const d = points.map((point, index) => `${index ? "L" : "M"}${point[0]},${point[1]}`).join(" ");
  svg.append(node("path", {d, fill: "none", stroke: color, "stroke-width": width, opacity,
    "stroke-linecap": "round", "stroke-linejoin": "round", ...(dash ? {"stroke-dasharray": dash} : {})}));
}

function segments(values, project) {
  const out = [];
  let current = [];
  values.forEach((value, index) => {
    if (typeof value === "number" && Number.isFinite(value)) current.push(project(value, index));
    else if (current.length) {
      out.push(current);
      current = [];
    }
  });
  if (current.length) out.push(current);
  return out;
}

function band(svg, low, high, project, color) {
  if (!Array.isArray(low) || !Array.isArray(high) || low.length !== high.length) return;
  const upper = [];
  const lower = [];
  low.forEach((value, index) => {
    if (typeof value === "number" && typeof high[index] === "number") {
      upper.push(project(high[index], index));
      lower.unshift(project(value, index));
    }
  });
  if (upper.length > 1) {
    svg.append(node("polygon", {points: [...upper, ...lower].map(p => p.join(",")).join(" "), fill: color, opacity: .16}));
  }
}

const HISTORY_DAYS = 31;
const SHOW_WEEKS = 26;
const MIN_AXIS = 4;

function percentile90(forecast) {
  const q = forecast.summary?.quantiles;
  return q ? [...(q.p90 || []), ...(q.p50 || [])].filter(Number.isFinite).slice(0, SHOW_WEEKS + 1) : [];
}

// The y axis follows the history and the p90 of the futures, never the single worst path.
export function axisTop(pastValues, forecasts) {
  const values = [...pastValues];
  for (const forecast of Object.values(forecasts)) values.push(...percentile90(forecast));
  const top = Math.max(0, ...values.filter(Number.isFinite));
  return Math.max(MIN_AXIS, Math.ceil(top * 1.2));
}

export function drawRecovery(svg, history, forecasts) {
  clear(svg);
  const width = 640, height = 330, left = 48, right = 18, top = 18, bottom = 55;
  const past = history.filter(row => typeof row.value === "number" && Number.isFinite(row.value)).slice(-HISTORY_DAYS);
  const hasFuture = Object.values(forecasts).some(f => f.paths.length || f.summary);
  const plotWidth = width - left - right;
  const historyWidth = hasFuture ? plotWidth * 0.4 : plotWidth;
  const todayX = left + historyWidth;
  const xPast = index => left + (past.length > 1 ? index * historyWidth / (past.length - 1) : historyWidth);
  const xFuture = week => todayX + week * (width - right - todayX) / SHOW_WEEKS;
  const maxY = axisTop(past.map(row => row.value), forecasts);
  const y = value => top + (maxY - value) * (height - top - bottom) / maxY;
  const projectFuture = (value, index) => [xFuture(index), y(value)];

  svg.append(node("clipPath", {id: "plot-clip"}));
  svg.querySelector("#plot-clip").append(node("rect", {x: left, y: top, width: plotWidth, height: height - top - bottom}));

  const ticks = new Set([0, 1, maxY, Math.round(maxY / 2)]);
  for (const tick of [...ticks].sort((a, b) => a - b)) {
    svg.append(node("line", {x1: left, y1: y(tick), x2: width - right, y2: y(tick),
      class: "grid", ...(tick === 1 ? {"stroke-dasharray": "6 5"} : {})}));
    text(svg, left - 10, y(tick) + 6, `${tick}片`, {"text-anchor": "end", class: "axis-label"});
  }
  text(svg, left, height - 14, "过去 31 天：每天", {class: "axis-label"});
  if (hasFuture) {
    svg.append(node("line", {x1: todayX, y1: top, x2: todayX, y2: height - bottom, stroke: "var(--ink2)",
      "stroke-width": 2, "stroke-dasharray": "3 4"}));
    text(svg, todayX, height - bottom + 22, "今天", {"text-anchor": "middle", style: "font-weight:700"});
    text(svg, width - right, height - 14, `往后 ${SHOW_WEEKS} 周：每周 · 估计`, {"text-anchor": "end", class: "axis-label"});
  }

  const clipped = node("g", {"clip-path": "url(#plot-clip)"});
  svg.append(clipped);
  for (const [name, forecast] of Object.entries(forecasts)) {
    const q = forecast.summary?.quantiles;
    if (q) band(clipped, q.p10, q.p90, projectFuture, COLORS[name]);
  }
  for (const [name, forecast] of Object.entries(forecasts)) {
    const stride = Math.max(1, Math.ceil(forecast.paths.length / 160));
    forecast.paths.forEach((values, index) => {
      if (index % stride === 0) {
        for (const points of segments(values.slice(0, SHOW_WEEKS + 1), projectFuture)) path(clipped, points, COLORS[name], 1.5, .14);
      }
    });
    const q = forecast.summary?.quantiles;
    if (q) for (const points of segments((q.p50 || []).slice(0, SHOW_WEEKS + 1), projectFuture)) path(clipped, points, COLORS[name], 4, 1);
  }
  if (past.length) {
    const points = past.map((row, index) => [xPast(index), y(row.value)]);
    path(svg, points, COLORS.history, 2.5);
    for (const point of points) svg.append(node("circle", {cx: point[0], cy: point[1], r: 4, fill: COLORS.history}));
  }
  if (!past.length && !hasFuture) text(svg, width / 2, height / 2, "现在没有可画的记录", {"text-anchor": "middle"});
}

export function drawPeers(svg, percentile) {
  clear(svg);
  const left = 34, right = 34, y = 64, width = 600;
  text(svg, left, 26, "用垫更多", {class: "axis-label"});
  text(svg, width - right, 26, "用垫更少", {"text-anchor": "end", class: "axis-label"});
  svg.append(node("line", {x1: left, y1: y, x2: width - right, y2: y, stroke: "var(--ink3)", "stroke-width": 12,
    "stroke-linecap": "round"}));
  for (const value of [0, 50, 100]) {
    const x = left + (width - left - right) * value / 100;
    text(svg, x, 112, `${value}%`, {"text-anchor": "middle", class: "axis-label"});
  }
  if (typeof percentile !== "number" || !Number.isFinite(percentile)) {
    text(svg, width / 2, y + 7, "现在取不到位置", {"text-anchor": "middle", fill: "var(--ink2)"});
    return;
  }
  const bounded = Math.max(0, Math.min(100, percentile));
  const x = left + (width - left - right) * bounded / 100;
  svg.append(node("circle", {cx: x, cy: y, r: 16, fill: "var(--accent)", stroke: "var(--on-accent)", "stroke-width": 4}));
  text(svg, x, y + 7, "我", {"text-anchor": "middle", fill: "var(--on-accent)", style: "font-weight:800"});
}
