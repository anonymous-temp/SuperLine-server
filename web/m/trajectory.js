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

function renderSummary(name) {
  const forecast = forecasts[name];
  const old = summary.querySelector(`[data-scenario="${name}"]`);
  if (old) old.remove();
  const goal = forecast.summary?.goal;
  if (!goal) return;
  const median = goal.weeks_to_goal?.median;
  const box = element("div", "", "summary-box");
  box.dataset.scenario = name;
  box.append(element("strong", `${forecast.label} · 估计`));
  box.append(element("span", typeof median === "number"
    ? `中位估计约 ${median} 周后，达到“${goal.definition || "每天不超过 1 片垫"}”。`
    : "现在还不能估计达到目标的时间。"));
  summary.append(box);
}

async function loadForecast(name) {
  try {
    await readLines(`/m/api/forecast?scenario=${name}&weeks=16&n=1000`, line => {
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
