const NS = "http://www.w3.org/2000/svg";
const COLORS = {current: "#16765a", training: "#b05b18", history: "#263b31"};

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

export function drawRecovery(svg, history, forecasts) {
  clear(svg);
  const width = 640, height = 330, left = 48, right = 18, top = 18, bottom = 55;
  const past = history.filter(row => typeof row.value === "number" && Number.isFinite(row.value)).slice(-30);
  const lengths = Object.values(forecasts).flatMap(f => [f.paths.map(p => p.length), f.summary?.quantiles?.weeks?.length || 0]).flat();
  const futureLength = Math.max(0, ...lengths);
  const futureOffset = Math.max(0, past.length - 1);
  const count = Math.max(2, past.length + Math.max(0, futureLength - 1));
  const x = index => left + index * (width - left - right) / (count - 1);
  const values = past.map(row => row.value);
  for (const forecast of Object.values(forecasts)) {
    values.push(...forecast.paths.flat().filter(value => typeof value === "number"));
    const q = forecast.summary?.quantiles;
    if (q) values.push(...(q.p10 || []), ...(q.p90 || []), ...(q.p50 || []));
  }
  const maxY = Math.max(3, Math.ceil(Math.max(0, ...values.filter(Number.isFinite))));
  const y = value => top + (maxY - value) * (height - top - bottom) / maxY;
  const projectFuture = (value, index) => [x(futureOffset + index), y(value)];

  for (const tick of [...new Set([0, 1, maxY])]) {
    svg.append(node("line", {x1: left, y1: y(tick), x2: width - right, y2: y(tick),
      class: "grid", ...(tick === 1 ? {"stroke-dasharray": "6 5"} : {})}));
    text(svg, left - 10, y(tick) + 6, `${tick}片`, {"text-anchor": "end", class: "axis-label"});
  }
  text(svg, left, height - 14, "历史：每天", {class: "axis-label"});
  text(svg, width - right, height - 14, "往后：每周 · 估计", {"text-anchor": "end", class: "axis-label"});

  for (const [name, forecast] of Object.entries(forecasts)) {
    const q = forecast.summary?.quantiles;
    if (q) band(svg, q.p10, q.p90, projectFuture, COLORS[name]);
  }
  for (const [name, forecast] of Object.entries(forecasts)) {
    const stride = Math.max(1, Math.ceil(forecast.paths.length / 160));
    forecast.paths.forEach((values, index) => {
      if (index % stride === 0) for (const points of segments(values, projectFuture)) path(svg, points, COLORS[name], 1.5, .16);
    });
    const q = forecast.summary?.quantiles;
    if (q) for (const points of segments(q.p50 || [], projectFuture)) path(svg, points, COLORS[name], 4, 1);
  }
  if (past.length) {
    const points = past.map((row, index) => [x(index), y(row.value)]);
    path(svg, points, COLORS.history, 4);
    for (const point of points) svg.append(node("circle", {cx: point[0], cy: point[1], r: 4, fill: COLORS.history}));
  }
  if (!past.length && !values.length) text(svg, width / 2, height / 2, "现在没有可画的记录", {"text-anchor": "middle"});
}

export function drawPeers(svg, percentile) {
  clear(svg);
  const left = 34, right = 34, y = 64, width = 600;
  text(svg, left, 26, "用垫更多", {class: "axis-label"});
  text(svg, width - right, 26, "用垫更少", {"text-anchor": "end", class: "axis-label"});
  svg.append(node("line", {x1: left, y1: y, x2: width - right, y2: y, stroke: "#8aa397", "stroke-width": 12,
    "stroke-linecap": "round"}));
  for (const value of [0, 50, 100]) {
    const x = left + (width - left - right) * value / 100;
    text(svg, x, 112, `${value}%`, {"text-anchor": "middle", class: "axis-label"});
  }
  if (typeof percentile !== "number" || !Number.isFinite(percentile)) {
    text(svg, width / 2, y + 7, "现在取不到位置", {"text-anchor": "middle", fill: "#263b31"});
    return;
  }
  const bounded = Math.max(0, Math.min(100, percentile));
  const x = left + (width - left - right) * bounded / 100;
  svg.append(node("circle", {cx: x, cy: y, r: 16, fill: "#096b4b", stroke: "#ffffff", "stroke-width": 4}));
  text(svg, x, y + 7, "我", {"text-anchor": "middle", fill: "#ffffff", style: "font-weight:800"});
}
