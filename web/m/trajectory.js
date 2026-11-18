import {day, element, getJSON, readLines, showStatus} from "./api.js";
import {drawPeers, drawRecovery} from "./chart.js";

const status = document.querySelector("#status");
const forecastStatus = document.querySelector("#forecast-status");
const chart = document.querySelector("#recovery-chart");
const summary = document.querySelector("#forecast-summary");
const forecasts = {
  current: {paths: [], summary: null, label: "照现在这样"},
  training: {paths: [], summary: null, label: "每天练满三组"},
};
let history = [];
const HORIZON_WEEKS = 40;
const ended = new Set();

function redraw() {
  drawRecovery(chart, history, forecasts);
}

function renderTasks(tasks) {
  const list = document.querySelector("#tasks");
  list.replaceChildren();
  if (!tasks.length) {
    list.append(element("li", "现在没有读到要办或已办好的事项。", "empty"));
    return;
  }
  for (const task of tasks) {
    const item = element("li", "", `task-item${task.done ? " done" : ""}`);
    item.append(element("span", task.done ? "✓" : "", "task-check"));
    const body = element("div");
    body.append(element("p", `${task.label}${task.done ? " · 已办好" : " · 要办"}`, "task-name"));
    const when = `${day(task.date)}${task.time ? ` ${task.time}` : ""}`;
    body.append(element("p", `${when} · ${task.detail || "临江医院"}`, "quiet"));
    item.append(body);
    list.append(item);
  }
}

function renderPeers(peers) {
  const text = document.querySelector("#peers-text");
  text.textContent = peers?.text || "现在取不到同伴比较。";
  drawPeers(document.querySelector("#peers-chart"), peers?.position?.percentile);
}

export function goalSentence(goal, horizon) {
  const w = goal?.weeks_to_goal || {};
  const target = `“${goal?.definition || "每天不超过 1 片垫"}”`;
  if (typeof w.median === "number") {
    const range = typeof w.p25 === "number" && typeof w.p75 === "number"
      ? `一半的可能在 ${w.p25}–${w.p75} 周之间`
      : typeof w.p25 === "number" ? `约四分之一的可能在 ${w.p25} 周内，也可能更久` : "也可能更久";
    return `估计约 ${w.median} 周后能做到${target}（${range}）。`;
  }
  if (typeof w.p25 === "number") return `估计约四分之一的可能在 ${w.p25} 周内做到${target}，但一半的可能要超过 ${horizon} 周。`;
  return `按这条路，${horizon} 周内多半还做不到${target}，只是估计，会随你的记录更新。`;
}

function renderSummary(name) {
  const forecast = forecasts[name];
  const old = summary.querySelector(`[data-scenario="${name}"]`);
  if (old) old.remove();
  const goal = forecast.summary?.goal;
  if (!goal) return;
  const box = element("div", "", "summary-box");
  box.dataset.scenario = name;
  box.append(element("strong", `${forecast.label} · 估计`));
  box.append(element("span", goalSentence(goal, HORIZON_WEEKS)));
  summary.append(box);
}

async function loadForecast(name) {
  try {
    await readLines(`/m/api/forecast?scenario=${name}&weeks=${HORIZON_WEEKS}&n=1000`, line => {
      if (line.error) throw new Error(line.error?.message || "现在取不到恢复推演。");
      if (line.type === "paths") {
        forecasts[name].paths.push(...line.paths);
        redraw();
        const received = Object.values(forecasts).reduce((total, item) => total + item.paths.length, 0);
        showStatus(forecastStatus, `正在一圈圈画出恢复路径：已收到 ${received} 条（估计）…`);
      } else if (line.type === "summary") {
        forecasts[name].summary = line;
        redraw();
        renderSummary(name);
      } else if (line.type === "end") {
        ended.add(name);
        if (ended.size === 2) showStatus(forecastStatus, "两条估计路径已收拢成范围。范围越宽，表示越不确定。");
      }
    });
  } catch (error) {
    showStatus(forecastStatus, error.message || "现在取不到恢复推演。", true);
  }
}

async function load() {
  try {
    const data = await getJSON("/m/api/trajectory");
    history = data.history || [];
    redraw();
    renderPeers(data.peers);
    renderTasks(data.tasks || []);
    const problems = Object.values(data.errors || {}).map(item => item.message);
    showStatus(status, problems.length ? problems.join(" ") : "历史记录来自你的账本。推演数字都是估计。", problems.length > 0);
  } catch (error) {
    showStatus(status, error.message || "现在取不到你的记录。", true);
    redraw();
    renderPeers(null);
    renderTasks([]);
  }
  loadForecast("current");
  loadForecast("training");
}

load();
