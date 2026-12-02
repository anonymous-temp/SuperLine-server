import {day, element, getJSON, progressDots, retryCard} from "./api.js?v=7";
import {drawPeers, drawRecovery} from "./chart.js?v=7";

const status = document.querySelector("#status");
const pageLoading = document.querySelector("#page-loading");
const content = document.querySelector("#trajectory-content");
const peersStatus = document.querySelector("#peers-status");
const chart = document.querySelector("#recovery-chart");
const peerChart = document.querySelector("#peers-chart");
const trendSelect = document.querySelector("#trend-select");
let selectedTrend;
let percentile;

// The forecast curve lives in the course map's "now" station; this chart shows recorded series only.
function redraw() {
  drawRecovery(chart, selectedTrend ? selectedTrend.history : [], {}, selectedTrend?.unit || "");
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

function chooseTrend(trends) {
  selectedTrend = trends.find(trend => trend.point === trendSelect.value) || trends[0];
  const label = [selectedTrend?.label, selectedTrend?.unit].filter(Boolean).join(" · ");
  document.querySelector("#recovery-title").textContent = label;
  chart.setAttribute("aria-label", label);
  redraw();
}

async function load() {
  pageLoading.hidden = false;
  status.replaceChildren();
  try {
    const data = await getJSON("/m/api/trajectory?include_peers=0");
    if (data.errors?.history || data.errors?.tasks) throw new Error();
    const disease = data.disease;
    const trends = data.lab_trends || [];
    chart.closest("section").hidden = !trends.length;
    peerChart.closest("section").hidden = !disease;
    renderRows("#tasks", (data.tasks || []).filter(item =>
      ["lab", "clinic", "inject"].includes(item.kind) && !item.done &&
      !["cancelled", "no_show"].includes(item.status) && !item.id.startsWith("lab:")));
    renderRows("#labs", data.labs || [], true);
    content.hidden = false;
    if (trends.length) {
      const choices = trends.map(({label, point}) => {
        const option = element("option", label);
        option.value = point;
        return option;
      });
      trendSelect.replaceChildren(...choices);
      document.querySelector("#trend-choice").hidden = choices.length < 2;
      trendSelect.onchange = () => chooseTrend(trends);
      chooseTrend(trends);
    }
    if (disease) void loadPeers();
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
