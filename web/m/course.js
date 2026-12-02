import {day, element, getJSON, postJSON, progressDots, retryCard} from "./api.js?v=7";
import {drawRecovery} from "./chart.js?v=7";

const route = document.querySelector("#course-route");
const statusBox = document.querySelector("#course-status");
const missingBox = document.querySelector("#course-missing");
const diseaseBadge = document.querySelector("#course-disease");
const bar = document.querySelector("#snackbar");
const barText = document.querySelector("#snackbar-text");
const BEHIND_OPEN = 4;
let toastTimer;

function node(tag, className, ...children) {
  const created = element(tag, "", className);
  for (const child of children) if (child !== null && child !== undefined && child !== false) created.append(child);
  return created;
}

function toast(message) {
  if (!bar || !barText) return;
  clearTimeout(toastTimer);
  barText.textContent = message;
  bar.hidden = false;
  toastTimer = setTimeout(() => { bar.hidden = true; }, 3000);
}

function link(url, label, className = "") {
  try {
    const parsed = new URL(url, "https://superline.invalid");
    if (!["http:", "https:"].includes(parsed.protocol)) return null;
  } catch {
    return null;
  }
  const anchor = element("a", label, className);
  anchor.href = url;
  if (/^https?:/i.test(url)) {
    anchor.target = "_blank";
    anchor.rel = "noopener noreferrer";
  }
  return anchor;
}

function when(item) {
  return item.date ? `${day(item.date)}${item.time ? ` ${item.time}` : ""}` : "日子还定不了";
}

function dueText(item) {
  if (item.booked) return `已约 ${day(item.booked.date)}${item.booked.time ? ` ${item.booked.time}` : ""}`;
  if (typeof item.days_left !== "number") return "";
  if (item.days_left > 0) return `还有 ${item.days_left} 天`;
  if (item.days_left === 0) return "就是今天";
  return `已过 ${-item.days_left} 天`;
}

function valueText(value, withName = true) {
  const shown = `${value.value}${value.unit ? ` ${value.unit}` : ""}${value.flag ? ` ${value.flag}` : ""}`;
  return withName ? `${value.name} ${shown}` : shown;
}

function list(texts, className = "station-list") {
  const items = node("ul", className);
  for (const text of texts) items.append(element("li", text));
  return items;
}

function rows(entries) {
  const items = node("ul", "station-rows");
  for (const [label, value] of entries) {
    items.append(node("li", "", element("span", label, "label"), element("span", value, "value")));
  }
  return items;
}

function heading(text) {
  return element("h4", text, "station-heading");
}

function sourceFold(source) {
  if (!source || typeof source !== "object") return null;
  const fold = element("details", "", "fold");
  fold.append(element("summary", "依据"));
  if (source.zh) fold.append(element("p", source.zh, "quiet"));
  if (source.text) fold.append(element("p", source.text, "quiet"));
  const original = source.url ? link(source.url, "看原文", "link-action") : null;
  if (original) fold.append(original);
  return fold;
}

async function run(action, button) {
  if (button.disabled) return;
  const label = button.textContent;
  button.disabled = true;
  button.textContent = action.kind === "reminder" ? "正在设…" : "正在发…";
  try {
    const data = await postJSON("/m/api/course-map/act", {action: action.id});
    toast(data.message || "好了");
    button.textContent = action.kind === "reminder" ? "提醒设好了" : "发到对话里了";
    if (action.kind !== "reminder") {
      setTimeout(() => { button.textContent = label; button.disabled = false; }, 3000);
    }
  } catch (failure) {
    button.textContent = label;
    button.disabled = false;
    toast(failure.message || "没办成，再点一次。");
  }
}

function actionButtons(actions = []) {
  if (!actions.length) return null;
  const box = node("div", "card-actions");
  actions.forEach((action, index) => {
    const button = element("button", action.label, index === 0 ? "primary" : "secondary");
    button.type = "button";
    button.addEventListener("click", () => run(action, button));
    box.append(button);
  });
  return box;
}

function station(kind, {when: whenText, title, sub, chip}, parts) {
  const item = node("li", `station ${kind}`);
  const dot = element("span", "", "station-dot");
  dot.setAttribute("aria-hidden", "true");
  const text = node("span", "station-text",
    whenText ? element("span", whenText, "station-when") : null,
    element("span", title, "station-title"),
    sub ? element("span", sub, "station-sub") : null);
  const body = node("div", "station-body", ...parts.filter(Boolean));
  if (!body.children.length) {
    item.append(node("div", "station-head", dot, text, chip || null));
    return item;
  }
  const fold = element("details", "", "station-fold");
  fold.append(node("summary", "station-head", dot, text, chip || null), body);
  item.append(fold);
  item.fold = fold;
  return item;
}

function behindStation(item) {
  const values = item.values || [];
  const numbers = values.filter(value => typeof value.value === "number");
  const notes = values.filter(value => typeof value.value !== "number");
  const sub = numbers.slice(0, 2).map(value => valueText(value)).join(" · ") || notes[0]?.value || item.detail || "";
  return station("past", {when: day(item.date), title: item.title, sub}, [
    numbers.length ? rows(numbers.map(value => [value.name, valueText(value, false)])) : null,
    ...notes.map(value => element("p", `${value.name}：${value.value}`, "station-note")),
    item.detail ? element("p", item.detail, "quiet") : null,
    actionButtons(item.actions),
  ]);
}

function nowStation(now, disease) {
  const marker = now.marker || {};
  const latest = marker.latest;
  const weeks = typeof now.weeks_on === "number" ? `${now.time_on_zh} ${Math.round(now.weeks_on)}` : null;
  const reading = latest ? `${marker.name} ${latest.value} ${marker.unit}（${day(latest.date)}）` : null;
  const markerRows = [
    latest && [`最近一次 ${marker.label}`, `${latest.value} ${marker.unit} · ${day(latest.date)}`],
    marker.nadir && ["最低", `${marker.nadir.value} ${marker.unit} · ${day(marker.nadir.date)}`],
    marker.first && marker.first !== latest && ["第一次", `${marker.first.value} ${marker.unit} · ${day(marker.first.date)}`],
  ].filter(Boolean);
  let chart = null;
  if ((marker.history || []).length || marker.curve) {
    chart = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    chart.setAttribute("class", "chart");
    chart.setAttribute("role", "img");
    chart.setAttribute("aria-label", `${marker.name} 记录与往后`);
  }
  const legend = chart ? node("div", "legend",
    node("span", "", element("i", "", "line history"), "已经记录"),
    marker.curve ? node("span", "", element("i", "", "line current"), "照现在这样") : null) : null;
  const share = now.state_share && disease?.states
    ? `估计现在：${disease.states.map(state => `${state.zh} ${Math.round(100 * (now.state_share[state.id] || 0))}%`).join("、")}`
    : null;
  const item = station("now", {when: "今天", title: "现在", sub: [weeks, reading].filter(Boolean).join(" · ")}, [
    markerRows.length ? rows(markerRows) : null,
    chart, legend,
    (now.goal || []).length ? heading(now.goal_definition) : null,
    (now.goal || []).length ? list(now.goal.map(goal => goal.text)) : null,
    share ? element("p", share, "station-note") : null,
    !share && now.state ? element("p", `现在：${now.state.zh}`, "station-note") : null,
    (now.goal || []).length || share ? element("p", `${now.conditional_on} · ${now.label}`, "quiet") : null,
    actionButtons(now.actions),
  ]);
  if (chart) {
    const draw = () => drawRecovery(chart, marker.history || [], marker.curve ? {current: {summary: {quantiles: marker.curve}}} : {},
      marker.unit || "");
    draw();
    item.fold?.addEventListener("toggle", () => { if (item.fold.open) draw(); });
  }
  return item;
}

function nextStation(item, first) {
  const sub = [dueText(item), item.detail].filter(Boolean).join(" · ");
  return station(first ? "next first" : "next", {when: when(item), title: item.title, sub}, [
    item.basis?.text ? element("p", item.basis.text, "station-note") : null,
    item.booked?.label ? element("p", `已约 ${when(item.booked)} · ${item.booked.label}`, "station-note") : null,
    sourceFold(item.source),
    actionButtons(item.actions),
  ]);
}

function signalStation(item) {
  const chip = element("span", item.above ? "已超过" : "还没到", `chip ${item.above ? "warn" : "ok"}`);
  return station("signal", {when: "提醒线", title: item.text, sub: item.latest?.text, chip}, [
    element("p", item.basis_text, "station-note"),
    sourceFold(item.source),
    actionButtons(item.actions),
  ]);
}

function citation(entry) {
  const box = node("div", "citation");
  const title = (entry.url && link(entry.url, entry.title || "指南")) || element("span", entry.title || "指南");
  box.append(node("p", "citation-title", title));
  const meta = [entry.publisher, entry.date].filter(Boolean).join(" · ");
  if (meta) box.append(element("p", meta, "quiet"));
  if (entry.excerpt) box.append(element("p", entry.excerpt, "citation-excerpt"));
  return box;
}

function trialsBlock(trials) {
  if (!trials) return null;
  const box = node("div", "trial-options");
  box.append(heading("临床试验"));
  box.append(element("p", trials.recruiting
    ? `${trials.recruiting} 个正在招人的试验可能合适或还说不准` : "现在没有合适又在招人的试验", "station-note"));
  for (const trial of trials.top || []) {
    const anchor = link(trial.href, trial.title, "trial-link");
    if (anchor) box.append(node("p", "clamp-two", anchor, element("span", ` · ${trial.fit}`, "quiet")));
  }
  const all = trials.recruiting ? link(trials.href, "看全部试验", "link-action") : null;
  if (all) box.append(all);
  return box;
}

function branchStation(item) {
  const last = (item.chances || []).at(-1);
  return station("branch", {title: item.title, sub: last?.text}, [
    (item.chances || []).length ? list(item.chances.map(chance => chance.text)) : null,
    item.with_fork?.goal?.length ? heading(item.with_fork.zh) : null,
    item.with_fork?.goal?.length ? list(item.with_fork.goal.map(goal => goal.text)) : null,
    (item.checks || []).length ? heading("要做的检查") : null,
    (item.checks || []).length ? list(item.checks.map(check => check.zh)) : null,
    (item.guidelines || []).length ? heading("指南里的做法") : null,
    ...(item.guidelines || []).map(citation),
    trialsBlock(item.trials),
    (item.ask_doctor || []).length ? heading("可以问医生") : null,
    (item.ask_doctor || []).length ? list(item.ask_doctor.map(question => question.zh)) : null,
    ...(item.missing || []).map(line => element("p", line, "quiet missing-line")),
    sourceFold(item.source),
    actionButtons(item.actions),
  ]);
}

function behindStations(items) {
  const built = items.map(behindStation);
  const hidden = built.slice(0, Math.max(0, built.length - BEHIND_OPEN));
  if (!hidden.length) return built;
  for (const item of hidden) item.hidden = true;
  const toggle = element("button", `更早的 ${hidden.length} 站`, "link-button");
  toggle.type = "button";
  toggle.addEventListener("click", () => {
    for (const item of hidden) item.hidden = false;
    toggleRow.remove();
  });
  const toggleRow = node("li", "station more", toggle);
  return [toggleRow, ...hidden, ...built.slice(hidden.length)];
}

export function render(data) {
  route.replaceChildren();
  missingBox.replaceChildren(...(data.missing || []).map(line => element("p", line, "quiet")));
  const start = actionButtons(data.start || []);
  if (start) missingBox.append(start);
  if (diseaseBadge) {
    diseaseBadge.textContent = data.disease?.short || "";
    diseaseBadge.hidden = !data.disease;
  }
  const items = [...behindStations(data.behind || [])];
  if (data.now) items.push(nowStation(data.now, data.disease));
  const next = data.next || [];
  if (next.length) items.push(nextStation(next[0], true));
  for (const signal of data.early_signals || []) items.push(signalStation(signal));
  for (const item of next.slice(1)) items.push(nextStation(item, false));
  for (const branch of data.branches || []) items.push(branchStation(branch));
  if (!items.length) items.push(element("li", "还没有记录。", "empty"));
  route.append(...items);
}

export async function load() {
  statusBox.replaceChildren(progressDots());
  try {
    const data = await getJSON("/m/api/course-map");
    if (!data.ok) throw new Error();
    render(data);
    statusBox.replaceChildren();
  } catch {
    route.replaceChildren();
    retryCard(statusBox, load, "路线图没打开");
  }
}

load();
