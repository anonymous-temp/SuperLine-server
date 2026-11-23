import {day, element, getJSON, progressDots, readLines, retryCard} from "./api.js?v=5";
import {drawPeers, drawRecovery} from "./chart.js?v=5";

const status = document.querySelector("#status");
const pageLoading = document.querySelector("#page-loading");
const content = document.querySelector("#trajectory-content");
const forecastStatus = document.querySelector("#forecast-status");
const peersStatus = document.querySelector("#peers-status");
const chart = document.querySelector("#recovery-chart");
const peerChart = document.querySelector("#peers-chart");
const summary = document.querySelector("#forecast-summary");
const scenarios = {current: "照现在这样", training: "每天练满三组"};
const HORIZON_WEEKS = 40;
let history = [];
let forecasts = {};
let percentile;

function redraw() {
  drawRecovery(chart, history, forecasts);
  drawPeers(peerChart, percentile);
}

function calendarIcon() {
  const ns = "http://www.w3.org/2000/svg";
  const tile = element("span", "", "tile");
  tile.setAttribute("aria-hidden", "true");
  const svg = document.createElementNS(ns, "svg");
  const path = document.createElementNS(ns, "path");
  svg.setAttribute("viewBox", "0 0 24 24");
  path.setAttribute("d", "M5 5h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2Zm3-2v4m8-4v4M3 10h18");
  path.setAttribute("fill", "none");
  path.setAttribute("stroke", "currentColor");
  path.setAttribute("stroke-width", "1.7");
  path.setAttribute("stroke-linecap", "round");
  svg.append(path);
  tile.append(svg);
  return tile;
}

function renderRows(selector, records, isLab = false) {
  const list = document.querySelector(selector);
  list.replaceChildren();
  if (!records.length) {
    list.append(element("li", isLab ? "还没有最近的化验。" : "现在没有要办的事。", "empty"));
    return;
  }
  for (const item of records) {
    const row = element("li", "", "row");
    const body = element("div", "", "row-text");
    const date = day(item.date);
    const when = `${date}${item.time ? ` ${item.time}` : ""}`;
    const note = item.status === "pending_confirmation" ? " · 打了没？跟小茵说一声" : "";
    if (!isLab) row.append(calendarIcon());
    body.append(element("div", isLab ? `${item.detail}（${date}）` : item.label + note, "row-title"));
    const sub = isLab ? item.reference : `${when} · ${item.detail || "临江医院"}`;
    if (sub) body.append(element("div", sub, "row-sub"));
    row.append(body);
    list.append(row);
  }
}

async function loadPeers() {
  const text = document.querySelector("#peers-text");
  peersStatus.replaceChildren(progressDots());
  try {
    const data = await getJSON("/m/api/trajectory/peers");
    if (!data.ok) throw new Error();
    percentile = data.peers?.position?.percentile;
    text.textContent = data.peers?.text || "暂时比不了。";
    drawPeers(peerChart, percentile);
    peersStatus.replaceChildren();
  } catch {
    retryCard(peersStatus, loadPeers, "暂时比不了。");
  }
}

function renderSummaries() {
  summary.replaceChildren();
  for (const name of ["training", "current"]) {
    const weeks = forecasts[name]?.summary?.goal?.weeks_to_goal;
    if (!weeks) continue;
    const details = element("details", "", "row-detail");
    const header = element("summary", "", "row");
    const text = element("span", "", "row-text");
    const target = "每天不超过 1 片垫";
    const median = weeks.median;
    const primary = median == null ? `照这样，${HORIZON_WEEKS} 周内多半还做不到${target}`
      : `大约 ${median} 周能做到${target}`;
    text.append(element("span", scenarios[name], "row-title"), element("span", primary, "row-sub"));
    header.append(text);
    details.append(header);
    const range = weeks.p25 != null && weeks.p75 != null
      ? `一般在 ${weeks.p25} 到 ${weeks.p75} 周之间。`
      : weeks.p25 != null ? `快的话 ${weeks.p25} 周，也可能更久。` : "多记几次，曲线会跟着变。";
    const lab = forecasts[name].labInput;
    details.append(element("p", range, "quiet forecast-detail"));
    if (lab?.observed_at) details.append(element("p", `漏尿量用的是 ${day(lab.observed_at)} 的数${lab.source_label ? `（${lab.source_label}）` : ""}。`, "quiet forecast-detail"));
    summary.append(details);
  }
}

async function loadForecasts() {
  forecasts = {};
  forecastStatus.replaceChildren(element("p", "正在算…", "quiet"));
  const results = await Promise.allSettled(Object.keys(scenarios).map(async name => {
    const forecast = {};
    await readLines(`/m/api/forecast?scenario=${name}&weeks=${HORIZON_WEEKS}&n=1000`, line => {
      if (line.error) throw new Error(line.error.message);
      if (line.type === "meta") forecast.labInput = line.start?.lab_input;
      if (line.type === "summary") forecast.summary = line;
    });
    if (!forecast.summary) throw new Error();
    forecasts[name] = forecast;
  }));
  redraw();
  renderSummaries();
  forecastStatus.replaceChildren();
  if (results.some(result => result.status === "rejected")) {
    retryCard(forecastStatus, loadForecasts, "往后会怎样，暂时算不出来。");
  }
}

async function load() {
  pageLoading.hidden = false;
  status.replaceChildren();
  try {
    const data = await getJSON("/m/api/trajectory?include_peers=0");
    if (data.errors?.history || data.errors?.tasks) throw new Error();
    history = data.history || [];
    renderRows("#tasks", (data.tasks || []).filter(item =>
      ["lab", "clinic", "inject"].includes(item.kind) && !item.done &&
      !["cancelled", "no_show"].includes(item.status) && !item.id.startsWith("lab:")));
    renderRows("#labs", data.labs || [], true);
    content.hidden = false;
    redraw();
    void loadPeers();
    void loadForecasts();
  } catch {
    retryCard(status, load);
  } finally {
    pageLoading.hidden = true;
  }
}

if (typeof ResizeObserver !== "undefined") {
  new ResizeObserver(redraw).observe(content);
}
load();
