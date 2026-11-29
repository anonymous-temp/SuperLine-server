import {day, element, getJSON, progressDots, readLines, retryCard} from "./api.js?v=6";
import {drawPeers, drawRecovery} from "./chart.js?v=6";

const status = document.querySelector("#status");
const pageLoading = document.querySelector("#page-loading");
const content = document.querySelector("#trajectory-content");
const forecastStatus = document.querySelector("#forecast-status");
const peersStatus = document.querySelector("#peers-status");
const chart = document.querySelector("#recovery-chart");
const peerChart = document.querySelector("#peers-chart");
const summary = document.querySelector("#forecast-summary");
let disease;
let scenarios = {};
let selectedTrend;
const trendSelect = document.querySelector("#trend-select");
let history = [];
let forecasts = {};
let percentile;

function redraw() {
  drawRecovery(chart, selectedTrend ? selectedTrend.history : history,
    selectedTrend ? {} : forecasts, selectedTrend?.unit || disease?.outcome.unit || "");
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
    const note = item.status === "pending_confirmation" ? " · 打了没？跟 SuperLine 说一声" : "";
    if (!isLab) row.append(calendarIcon());
    body.append(element("div", isLab ? `${item.detail}（${date}）` : item.label + note, "row-title"));
    const sub = isLab ? item.reference : [when, item.detail].filter(Boolean).join(" · ");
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
  for (const name of Object.keys(scenarios)) {
    const headline = forecasts[name]?.summary?.goal?.headline?.text;
    if (!headline) continue;
    const details = element("div", "", "row");
    details.append(element("span", scenarios[name], "row-title"), element("span", headline, "row-sub"));
    summary.append(details);
  }
}

async function loadForecasts() {
  forecasts = {};
  forecastStatus.replaceChildren(element("p", "正在算…", "quiet"));
  const results = await Promise.allSettled(Object.keys(scenarios).map(async name => {
    const forecast = {};
    const weeks = disease.horizon.default;
    await readLines(`/m/api/forecast?scenario=${name}&weeks=${weeks}&n=1000`, line => {
      if (line.error) throw new Error(line.error.message);
      if (line.type === "meta") forecast.message = line.message;
      if (line.type === "summary") forecast.summary = line;
    });
    if (!forecast.summary) throw new Error();
    forecasts[name] = forecast;
  }));
  redraw();
  renderSummaries();
  const message = forecasts.current?.message;
  forecastStatus.replaceChildren(...(message ? [element("p", message, "quiet")] : []));
  if (results.some(result => result.status === "rejected")) {
    retryCard(forecastStatus, loadForecasts, "往后会怎样，暂时算不出来。");
  }
}

function chooseTrend(trends, forecast) {
  const showForecast = Boolean(disease) && forecast;
  selectedTrend = showForecast ? null : trends.find(trend => trend.point === trendSelect.value) || trends[0];
  const metric = showForecast ? [disease.outcome.zh, disease.outcome.unit] : [selectedTrend?.label, selectedTrend?.unit];
  const label = metric.filter(Boolean).join(" · ");
  document.querySelector("#recovery-title").textContent = label;
  chart.setAttribute("aria-label", label);
  forecastStatus.hidden = summary.hidden = !showForecast;
  document.querySelector(".legend .current").parentElement.hidden = !showForecast;
  document.querySelector(".legend .training").parentElement.hidden = !showForecast || !disease.forks?.[0];
  redraw();
}

async function load() {
  pageLoading.hidden = false;
  status.replaceChildren();
  try {
    const data = await getJSON("/m/api/trajectory?include_peers=0");
    if (data.errors?.history || data.errors?.tasks) throw new Error();
    history = data.history || [];
    disease = data.disease;
    const trends = data.lab_trends || [];
    chart.closest("section").hidden = !disease && !trends.length;
    peerChart.closest("section").hidden = !disease;
    scenarios = {current: "当前情景"};
    const fork = disease?.forks?.[0];
    if (fork) scenarios["fork-0"] = fork.zh;
    renderRows("#tasks", (data.tasks || []).filter(item =>
      ["lab", "clinic", "inject"].includes(item.kind) && !item.done &&
      !["cancelled", "no_show"].includes(item.status) && !item.id.startsWith("lab:")));
    renderRows("#labs", data.labs || [], true);
    content.hidden = false;
    if (fork) document.querySelector(".legend .training").parentElement.lastChild.textContent = fork.zh;
    if (disease || trends.length) {
      const options = trends.map(trend => ({label: trend.label, value: trend.point}));
      if (disease) options.unshift({label: "病程推演", value: ""});
      const choices = options.map(({label, value}) => {
        const option = element("option", label);
        option.value = value;
        return option;
      });
      trendSelect.replaceChildren(...choices);
      document.querySelector("#trend-choice").hidden = choices.length < 2;
      trendSelect.onchange = () => chooseTrend(trends, trendSelect.value === "");
      chooseTrend(trends, Boolean(disease));
    }
    if (disease) { void loadPeers(); void loadForecasts(); }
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
