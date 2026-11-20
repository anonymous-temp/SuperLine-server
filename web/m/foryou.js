import {day, element, getJSON, postJSON, showStatus} from "./api.js?v=4&r=10";

const status = document.querySelector("#status");
const MISSING = "登记信息未提供";
const ROLE_LABELS = {experimental: "试验组", control: "对照组"};

function present(value) {
  if (value === null || value === undefined) return false;
  if (typeof value === "string") return value.trim().length > 0;
  if (Array.isArray(value)) return value.length > 0;
  return true;
}

function display(value) {
  return present(value) ? String(value) : MISSING;
}

export function sourceLink(url, label) {
  try {
    const parsed = new URL(url);
    if (!["http:", "https:"].includes(parsed.protocol)) return null;
  } catch {
    return null;
  }
  const link = element("a", label);
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

function list(parent, items) {
  const listNode = element("ul");
  for (const item of items) listNode.append(element("li", item));
  parent.append(listNode);
}

function joined(items, formatter) {
  return present(items) ? items.map(formatter).join("；") : MISSING;
}

function designText(design) {
  if (!present(design)) return MISSING;
  const randomized = typeof design.randomized === "boolean" ? (design.randomized ? "随机" : "非随机") : MISSING;
  const multicenter = typeof design.multicenter === "boolean" ? (design.multicenter ? "多中心" : "单中心") : MISSING;
  return [randomized, multicenter, display(design.masking)].join("、");
}

function armText(arm) {
  const role = ROLE_LABELS[arm.role] || display(arm.role);
  return `${display(arm.name)}（${role}）：${display(arm.intervention)}`;
}

function siteText(site) {
  return `${display(site.name)}（${display(site.city)}）`;
}

function contactText(contact) {
  return [contact.name, contact.phone, contact.email].filter(present).join(" · ") || MISSING;
}

export function criteriaFor(item) {
  if (!item.match?.historical && present(item.match?.criteria)) return item.match.criteria;
  return Array.isArray(item.assessment) ? item.assessment : [];
}

function criterionKind(criterion) {
  return ["inclusion", "入选"].includes(criterion.kind) ? "入选" : "排除";
}

export function criterionLabel(criterion) {
  const inclusion = criterionKind(criterion) === "入选";
  if (criterion.effect === "pass") return inclusion ? "符合" : "未发现排除情况";
  if (criterion.effect === "blocks") return inclusion ? "不符合" : "有排除情况";
  if (criterion.effect === "unknown") return "待确认";
  const verdict = criterion.verdict;
  if (["met", "satisfied", "符合", "有排除情况"].includes(verdict)) return inclusion ? "符合" : "有排除情况";
  if (["not_met", "not-satisfied", "不符合", "未发现排除情况"].includes(verdict)) {
    return inclusion ? "不符合" : "未发现排除情况";
  }
  return "待确认";
}

export function fitLabel(item) {
  const matchLabel = !item.match?.historical && (item.match?.status === "done" || !item.match?.status)
    ? item.match?.label : null;
  if (["符合", "可能符合"].includes(matchLabel)) return "可能符合";
  if (matchLabel === "不符合") return "不符合";
  if (matchLabel) return "待确认";
  if (["possible", "eligible"].includes(item.fit_status)) return "可能符合";
  if (item.fit_status === "ineligible") return "不符合";
  return "待确认";
}

function trialTitle(item) {
  return item.title_zh || item.title || item.title_en || item.trial_id || "临床试验";
}

export function newsCard(item) {
  const card = element("article", "", "card news-card");
  const title = element("h3", "", "news-title");
  const link = sourceLink(item.url, item.title || "新进展");
  if (link) title.append(link);
  else title.textContent = item.title || "新进展";
  card.append(title);
  if (item.pushed) card.append(element("span", "已推送", "tag"));
  card.append(element("p", display(item.one_line), "one-line"));
  const source = element("p", "", "source news-meta");
  const sourceName = typeof item.source === "object" ? item.source?.name : item.source;
  source.append(`${display(sourceName)}${item.date ? ` · ${day(item.date)}` : ""}`);
  const original = sourceLink(item.url, "查看原文");
  if (original) source.append(original);
  if (item.also_count > 0) source.append(element("span", `另见 ${item.also_count} 条`));
  card.append(source);
  if (!item.pushed) return card;
  const actions = element("div", "", "card-actions");
  const feedback = element("button", item.feedback === "not_this_kind" ? "已记下：以后少推这类" : "以后少推这类", "secondary");
  feedback.type = "button";
  feedback.disabled = item.feedback === "not_this_kind";
  feedback.addEventListener("click", async () => {
    feedback.disabled = true;
    try {
      await postJSON("/m/api/foryou/feedback", {item_id: item.item_id});
      feedback.textContent = "已记下：以后少推这类";
      showStatus(status, "已记下：以后少推这类。");
      status.hidden = false;
    } catch (error) {
      feedback.disabled = false;
      showStatus(status, error.message || "现在取不到推送设置。", true);
      status.hidden = false;
    }
  });
  actions.append(feedback);
  card.append(actions);
  return card;
}

function detailRow(label, value) {
  const row = element("div", "", "detail-row");
  row.append(element("dt", label));
  const content = element("dd", value);
  if (value === MISSING) content.className = "missing";
  row.append(content);
  return row;
}

function translatedRow(label, zh, original, format) {
  const localized = present(zh);
  const row = detailRow(label, "");
  const content = row.children[1];
  content.textContent = joined(localized ? zh : original, format);
  if (content.textContent === MISSING) content.className = "missing";
  if (localized && present(original)) {
    const disclosure = element("details", "", "original-field");
    disclosure.append(element("summary", "查看原文"), element("p", joined(original, format)));
    content.append(disclosure);
  }
  return row;
}

function appendDetails(details, item) {
  const fields = element("dl", "", "detail-list");
  const idRow = detailRow("登记号", "");
  const idValue = idRow.children[1];
  const registryLink = sourceLink(item.url, display(item.trial_id));
  if (registryLink) idValue.append(registryLink);
  else {
    idValue.textContent = display(item.trial_id);
    if (!present(item.trial_id)) idValue.className = "missing";
  }
  fields.append(idRow);
  fields.append(detailRow("登记来源", display(item.registry)));
  fields.append(detailRow("中文题目", display(item.title_zh || item.title)));
  fields.append(detailRow("英文题目", display(item.title_en)));
  fields.append(detailRow("分期", display(item.phase)));
  fields.append(detailRow("设计", designText(item.design)));
  fields.append(translatedRow("干预与对照", item.arms_zh, item.arms, armText));
  fields.append(translatedRow("主要终点", item.primary_endpoints_zh, item.primary_endpoints, String));
  fields.append(detailRow("次要终点", joined(item.secondary_endpoints, String)));
  fields.append(detailRow("计划人数", display(item.enrollment)));
  fields.append(detailRow("开始日期", display(item.start_date)));
  fields.append(detailRow("预计完成", display(item.completion_date)));
  fields.append(detailRow("最近更新", display(item.last_update)));
  fields.append(detailRow("中心与城市", joined(item.sites, siteText)));
  fields.append(detailRow("申办方", display(item.sponsor)));
  fields.append(detailRow("主要研究者", display(item.pi)));
  fields.append(detailRow("联系方式", joined(item.contacts, contactText)));
  details.append(fields);
  details.append(element("h4", "入排逐条判定", "assessment-title"));
  appendCriteria(details, criteriaFor(item));
}

function appendCriteria(details, criteria) {
  if (!criteria.length) {
    details.append(element("p", MISSING, "missing"));
    return;
  }
  const wrap = element("div", "", "assessment-wrap");
  const table = element("table", "", "assessment-table");
  table.setAttribute("role", "table");
  const labels = ["类型", "原文", "判定", "理由", "还缺什么"];
  const head = element("thead");
  head.setAttribute("role", "rowgroup");
  const header = element("tr");
  header.setAttribute("role", "row");
  for (const label of labels) {
    const heading = element("th", label);
    heading.setAttribute("scope", "col");
    heading.setAttribute("role", "columnheader");
    header.append(heading);
  }
  head.append(header);
  table.append(head);
  const body = element("tbody");
  body.setAttribute("role", "rowgroup");
  for (const criterion of criteria) {
    const row = element("tr");
    row.setAttribute("role", "row");
    const cells = [criterionKind(criterion), display(criterion.text), criterionLabel(criterion),
      display(criterion.reason), present(criterion.needs) ? criterion.needs : "无"];
    cells.forEach((text, index) => {
      const cell = element("td");
      cell.setAttribute("role", "cell");
      const label = element("span", labels[index], "assessment-cell-label");
      label.setAttribute("aria-hidden", "true");
      cell.append(label, element("span", text));
      row.append(cell);
    });
    body.append(row);
  }
  table.append(body);
  wrap.append(table);
  details.append(wrap);
}

export function trialDoctorText(item) {
  const lines = [
    `临床试验：${trialTitle(item)}`,
    `白话结论：${display(item.plain)}`,
    `状态：${fitLabel(item)}`,
    `招募状态：${display(item.recruiting)}`,
    `登记号：${display(item.trial_id)}`,
    `登记来源：${display(item.registry)}`,
    `登记链接：${display(item.url)}`,
    `中文题目：${display(item.title_zh || item.title)}`,
    `英文题目：${display(item.title_en)}`,
    `分期：${display(item.phase)}`,
    `设计：${designText(item.design)}`,
    `干预与对照：${joined(item.arms, armText)}`,
    `主要终点：${joined(item.primary_endpoints, String)}`,
    `次要终点：${joined(item.secondary_endpoints, String)}`,
    `计划人数：${display(item.enrollment)}`,
    `开始日期：${display(item.start_date)}`,
    `预计完成：${display(item.completion_date)}`,
    `最近更新：${display(item.last_update)}`,
    `中心与城市：${joined(item.sites, siteText)}`,
    `申办方：${display(item.sponsor)}`,
    `主要研究者：${display(item.pi)}`,
    `联系方式：${joined(item.contacts, contactText)}`,
    "入排逐条判定：",
  ];
  const criteria = criteriaFor(item);
  if (!criteria.length) lines.push(MISSING);
  criteria.forEach((criterion, index) => {
    lines.push(`${index + 1}. ${criterionKind(criterion)}｜${display(criterion.text)}｜${criterionLabel(criterion)}｜理由：${display(criterion.reason)}｜还缺什么：${present(criterion.needs) ? criterion.needs : "无"}`);
  });
  return lines.join("\n");
}

function fallbackCopy(text) {
  if (!document.body || typeof document.execCommand !== "function") return false;
  const textarea = element("textarea");
  textarea.value = text;
  document.body.append(textarea);
  textarea.select?.();
  const copied = document.execCommand("copy") === true;
  textarea.remove?.();
  return copied;
}

async function shareWithDoctor(item, button) {
  button.disabled = true;
  const text = trialDoctorText(item);
  let copied = false;
  let shared = false;
  try {
    if (globalThis.navigator?.clipboard?.writeText) {
      await globalThis.navigator.clipboard.writeText(text);
      copied = true;
    } else {
      copied = fallbackCopy(text);
    }
  } catch {}
  if (typeof globalThis.navigator?.share === "function") {
    try {
      await globalThis.navigator.share({title: trialTitle(item), text});
      shared = true;
    } catch (error) {
      if (error?.name === "AbortError") shared = true;
    }
  }
  const message = copied && shared ? "已复制，系统分享已打开。"
    : copied ? "已复制，可粘贴给医生。"
      : shared ? "系统分享已打开。" : "复制和分享都没有完成，请稍后再试。";
  showStatus(status, message, !copied && !shared);
  status.hidden = false;
  button.disabled = false;
}

export function trialCard(item) {
  const card = element("article", "", "card trial-card");
  card.append(element("h3", trialTitle(item)));
  const top = element("div", "", "trial-topline");
  top.append(element("p", display(item.plain), "trial-plain"));
  const fit = fitLabel(item);
  const fitClass = fit === "可能符合" ? "possible" : fit === "不符合" ? "ineligible" : "unknown";
  top.append(element("span", fit, `fit-badge ${fitClass}`));
  card.append(top);
  if (present(item.recruiting)) card.append(element("p", item.recruiting, "trial-recruiting quiet"));
  if (item.match && item.match.status !== "done") {
    card.append(element("p", item.match.label || "正在逐条核对", "trial-progress quiet"));
  }
  if (present(item.match?.count_text)) card.append(element("p", item.match.count_text, "trial-progress quiet"));
  if (present(item.match?.error?.message)) card.append(element("p", item.match.error.message, "trial-progress error"));
  const details = element("details", "", "professional");
  details.append(element("summary", "专业信息"));
  appendDetails(details, item);
  if (present(item.match?.open_questions)) {
    details.append(element("p", `还缺什么：${item.match.open_questions.join("；")}`, "quiet"));
  }
  card.append(details);
  for (const review of item.match_history || []) {
    const history = element("details", "", "professional");
    const date = review.finished_at ? day(review.finished_at) : "日期待核对";
    history.append(element("summary", `${date} 历史核对 · ${display(review.label)}`));
    if (present(review.count_text)) history.append(element("p", review.count_text, "quiet"));
    appendCriteria(history, review.criteria || []);
    card.append(history);
  }
  const actions = element("div", "", "card-actions doctor-action");
  const doctor = element("button", "整理给医生", "secondary");
  doctor.type = "button";
  doctor.addEventListener("click", () => shareWithDoctor(item, doctor));
  actions.append(doctor);
  card.append(actions);
  return card;
}

export function render(data) {
  const news = document.querySelector("#news");
  news.replaceChildren();
  if (!data.news?.length) news.append(element("p", data.errors?.news?.message || "近 30 天暂无相关进展。", "empty"));
  for (const item of data.news || []) news.append(newsCard(item));
  const trials = document.querySelector("#trials");
  trials.replaceChildren();
  if (!data.trials?.length) trials.append(element("p", data.errors?.trials?.message || "现在没有可列出的临床试验。", "empty"));
  for (const item of data.trials || []) trials.append(trialCard(item));
}

export async function load() {
  try {
    const data = await getJSON("/m/api/foryou");
    render(data);
    const errors = Object.values(data.errors || {}).map(item => item.message);
    showStatus(status, errors.join(" "), errors.length > 0);
    status.hidden = errors.length === 0;
  } catch (error) {
    render({news: [], trials: []});
    showStatus(status, error.message || "现在取不到这些内容。", true);
    status.hidden = false;
  }
}

load();
