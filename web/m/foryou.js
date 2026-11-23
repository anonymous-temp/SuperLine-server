import {actionSheet, day, element, getJSON, postJSON, retryCard, showStatus} from "./api.js?v=5";

const status = document.querySelector("#status");
const pageLoading = document.querySelector("#page-loading");
const content = document.querySelector("#feed-content");
const sheet = document.querySelector("#news-sheet");
let detail = null;
let loadId = 0;
const MISSING = "登记里没写";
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
  if (criterion.effect === "pass") return inclusion ? "符合" : "没碰到排除条件";
  if (criterion.effect === "blocks") return inclusion ? "不符合" : "碰到排除条件";
  if (criterion.effect === "unknown") return "还说不准";
  const verdict = criterion.verdict;
  if (["met", "satisfied", "符合", "碰到排除条件"].includes(verdict)) return inclusion ? "符合" : "碰到排除条件";
  if (["not_met", "not-satisfied", "不符合", "没碰到排除条件"].includes(verdict)) {
    return inclusion ? "不符合" : "没碰到排除条件";
  }
  return "还说不准";
}

export function fitLabel(item) {
  const matchLabel = !item.match?.historical && (item.match?.status === "done" || !item.match?.status)
    ? item.match?.label : null;
  if (matchLabel === "不符合" || item.fit_status === "ineligible") return "不符合";
  if (!["正在招人", "招募中", "RECRUITING"].includes(item.recruiting)) return "还说不准";
  if (["符合", "可能符合"].includes(matchLabel)) return "可能符合";
  if (matchLabel) return "还说不准";
  if (["possible", "eligible"].includes(item.fit_status)) return "可能符合";
  return "还说不准";
}

function trialTitle(item) {
  return item.title_zh || item.title || item.title_en || item.trial_id || "临床试验";
}

export function newsCard(item) {
  const card = element("article", "", "card news-card");
  const body = element("div", "", "card-body");
  const header = element("div", "", "news-header");
  header.append(element("h3", item.title || "新进展", "clamp-two"));
  if (item.pushed) {
    const menu = element("button", "⋯", "menu-button");
    menu.type = "button";
    menu.setAttribute("aria-label", "这条新进展的选项");
    menu.addEventListener("click", () => {
      const feedback = element("button", item.feedback === "not_this_kind" ? "好，这类以后少给你看" : "这类少给我看", "sheet-action");
      const cancel = element("button", "取消", "sheet-action cancel");
      cancel.addEventListener("click", () => sheet.close());
      feedback.disabled = item.feedback === "not_this_kind";
      feedback.addEventListener("click", async () => {
        feedback.disabled = true;
        try {
          await postJSON("/m/api/foryou/feedback", {item_id: item.item_id});
          item.feedback = "not_this_kind";
          feedback.textContent = "好，这类以后少给你看";
        } catch {
          feedback.disabled = false;
          feedback.textContent = "没设上，再点一次";
        }
      });
      actionSheet(sheet, feedback, cancel);
    });
    header.append(menu);
  }
  body.append(header);
  for (const sentence of item.sentences || [item.one_line]) {
    if (sentence) body.append(element("p", sentence, "one-line"));
  }
  const source = element("p", "", "source news-meta");
  const sourceName = typeof item.source === "object" ? item.source?.name : item.source;
  source.append([sourceName, item.date && day(item.date)].filter(Boolean).join(" · "));
  const original = sourceLink(item.url, "看原文");
  if (original) source.append(original);
  if (item.also_count > 0) source.append(element("span", `还有 ${item.also_count} 篇讲同一件事`));
  body.append(source);
  card.append(body);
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
  details.append(element("h4", "参加条件逐条看", "assessment-title"));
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
  const labels = ["类型", "条件", "结果", "依据", "还缺什么"];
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
    "参加条件逐条看：",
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
  const message = copied && shared ? "已复制，选一下发给谁。"
    : copied ? "已复制，可粘贴给医生。"
      : shared ? "选一下发给谁。" : "没复制成，再点一次。";
  showStatus(status, message, !copied && !shared);
  status.hidden = false;
  button.disabled = false;
}

export function trialCard(item) {
  const card = element("article", "", "card trial-card");
  const body = element("div", "", "card-body");
  body.append(element("h3", trialTitle(item), "clamp-two"));
  const fit = fitLabel(item);
  const fitClass = fit === "可能符合" ? "possible" : fit === "不符合" ? "ineligible" : "unknown";
  body.append(element("span", fit, `fit-badge ${fitClass}`));
  const blocks = criteriaFor(item).filter(entry => entry.effect === "blocks");
  for (const entry of blocks.slice(0, 2)) {
    if (entry.reason) body.append(element("p", entry.reason.length > 40 ? entry.reason.slice(0, 39) + "…" : entry.reason, "quiet"));
  }
  const missing = item.open_questions?.[0] || item.unknown?.[0];
  if (missing) body.append(element("p", `还缺：${missing.replace(/^(?:还缺|还要|需补充)[：: ]*/, "")}`, "quiet"));
  if (item.match && item.match.status !== "done") {
    body.append(element("p", item.match.error?.message || item.match.label || "正在一条条核对", "trial-progress quiet"));
  }
  const details = element("details", "", "professional");
  details.append(element("summary", "详细信息（给医生看）"));
  if (item.plain) details.append(element("p", item.plain));
  if (item.recruiting) details.append(element("p", item.recruiting, "quiet"));
  if (item.match?.count_text) details.append(element("p", item.match.count_text, "quiet"));
  appendDetails(details, item);
  if (present(item.match?.open_questions)) {
    details.append(element("p", `还缺什么：${item.match.open_questions.join("；")}`, "quiet"));
  }
  body.append(details);
  for (const review of item.match_history || []) {
    const history = element("details", "", "professional");
    const date = review.finished_at ? day(review.finished_at) : "日期不详";
    history.append(element("summary", `${date} 以前核对过（旧资料）· ${display(review.label)}`));
    if (present(review.count_text)) history.append(element("p", review.count_text, "quiet"));
    appendCriteria(history, review.criteria || []);
    body.append(history);
  }
  const actions = element("div", "", "card-actions doctor-action");
  const doctor = element("button", "整理给医生", "secondary");
  doctor.type = "button";
  doctor.addEventListener("click", () => shareWithDoctor(item, doctor));
  actions.append(doctor);
  body.append(actions);
  card.append(body);
  return card;
}

function goTo(section) {
  detail = section;
  void load();
  globalThis.scrollTo?.(0, 0);
}

function renderSection(key, items, makeCard, empty, more, errors) {
  const target = document.querySelector(`#${key}`);
  target.replaceChildren();
  if (detail) {
    const back = element("button", "返回给你看看", "secondary");
    back.addEventListener("click", () => goTo(null));
    target.append(back);
  }
  if (errors?.[key]) {
    const problem = element("div");
    retryCard(problem, load);
    target.append(problem);
    return;
  }
  if (!items.length) target.append(element("p", empty, "empty"));
  for (const item of items) target.append(makeCard(item));
  if (!detail && more > 0) {
    const card = element("div", "", "card feed-more");
    const button = element("button", "", "row row-button");
    button.append(element("span", `还有 ${more} 条`, "row-text row-title"), element("i", "", "chevron"));
    button.addEventListener("click", () => goTo(key));
    card.append(button);
    target.append(card);
  }
}

export function render(data) {
  const newsSection = document.querySelector("#news-section");
  const trialsSection = document.querySelector("#trials-section");
  newsSection.hidden = detail === "trials";
  trialsSection.hidden = detail === "news";
  renderSection("news", data.news || [], newsCard, "最近一个月没有跟你相关的新进展。", data.news_more, data.errors);
  renderSection("trials", data.trials || [], trialCard, "现在没有合适的试验可看。", data.trials_more, data.errors);
  const notice = document.querySelector("#trial-notice");
  notice.textContent = data.notice || "";
  notice.hidden = trialsSection.hidden || !data.trials?.length || !data.notice;
  document.querySelector("#news-notice").hidden = newsSection.hidden || !data.news?.length;
}

export async function load() {
  const current = ++loadId;
  pageLoading.hidden = false;
  content.hidden = true;
  status.replaceChildren();
  try {
    const data = await getJSON(`/m/api/foryou${detail ? `?all=${detail}` : ""}`);
    if (current !== loadId) return;
    render(data);
    content.hidden = false;
  } catch {
    if (current === loadId) retryCard(status, load);
  } finally {
    if (current === loadId) pageLoading.hidden = true;
  }
}

load();
