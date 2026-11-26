const NS = "http://www.w3.org/2000/svg";
const COLORS = {current: "var(--series-1)", training: "var(--series-2)", "fork-0": "var(--series-2)", history: "var(--ink)"};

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

export function drawRecovery(svg, history, forecasts, unit = "") {
  clear(svg);
  const width = Math.max(220, Math.round(svg.clientWidth || 320));
  const height = 230, left = 32, right = 8, top = 12, bottom = 48;
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  const past = history.filter(row => typeof row.value === "number" && Number.isFinite(row.value)).slice(-HISTORY_DAYS);
  const hasFuture = Object.values(forecasts).some(f => f.summary?.quantiles?.p50?.some(Number.isFinite));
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
      class: tick === 1 && unit === "片" ? "target-line" : "grid", ...(tick === 1 && unit === "片" ? {"stroke": "var(--ink3)", "stroke-dasharray": "2 4"} : {})}));
    text(svg, left - 6, y(tick) + 4, String(tick), {"text-anchor": "end", class: "axis-label"});
  }
  text(svg, left, height - 14, "最近记录（按次）", {class: "axis-label"});
  if (hasFuture) {
    svg.append(node("line", {x1: todayX, y1: top, x2: todayX, y2: height - bottom, stroke: "var(--hair)",
      "stroke-width": 1}));
    text(svg, todayX, height - bottom + 22, "今天", {"text-anchor": "middle", style: "font-weight:700"});
    text(svg, width - right, height - 14, `往后 ${SHOW_WEEKS} 周（按周）`, {"text-anchor": "end", class: "axis-label"});
  }

  const clipped = node("g", {"clip-path": "url(#plot-clip)"});
  svg.append(clipped);
  for (const [name, forecast] of Object.entries(forecasts)) {
    const q = forecast.summary?.quantiles;
    if (q) band(clipped, q.p25?.slice(0, SHOW_WEEKS + 1), q.p75?.slice(0, SHOW_WEEKS + 1), projectFuture, COLORS[name]);
  }
  for (const [name, forecast] of Object.entries(forecasts)) {
    const q = forecast.summary?.quantiles;
    if (q) {
      const dash = name === "training" ? "6 3" : null;
      for (const points of segments((q.p50 || []).slice(0, SHOW_WEEKS + 1), projectFuture)) {
        path(clipped, points, COLORS[name], 2, 1, dash);
      }
    }
  }
  if (past.length) {
    const points = past.map((row, index) => [xPast(index), y(row.value)]);
    path(svg, points, COLORS.history, 2);
    for (const point of points) svg.append(node("circle", {cx: point[0], cy: point[1], r: 2.5, fill: COLORS.history}));
  }
  if (!past.length && !hasFuture) text(svg, width / 2, height / 2, "还没有记录", {"text-anchor": "middle"});
}

export function drawPeers(svg, percentile) {
  clear(svg);
  const width = Math.max(220, Math.round(svg.clientWidth || 320));
  const left = 11, right = width - 11, y = 36;
  svg.setAttribute("viewBox", `0 0 ${width} 51`);
  if (typeof percentile !== "number" || !Number.isFinite(percentile)) {
    svg.hidden = true;
    return;
  }
  svg.hidden = false;
  text(svg, left, 15, "指标较高");
  text(svg, right, 15, "指标较低", {"text-anchor": "end"});
  svg.append(node("line", {x1: left, y1: y, x2: right, y2: y, stroke: "var(--fill)", "stroke-width": 6,
    "stroke-linecap": "round"}));
  const bounded = Math.max(0, Math.min(100, percentile));
  const x = left + (right - left) * bounded / 100;
  svg.append(node("circle", {cx: x, cy: y, r: 8, fill: "var(--accent)"}));
  text(svg, x, y + 3.5, "我", {"text-anchor": "middle", class: "peer-marker"});
}
