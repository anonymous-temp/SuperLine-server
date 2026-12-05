import {actionSheet, day, element, getJSON, postJSON, retryCard, showStatus} from "./api.js?v=7";

const status = document.querySelector("#status");
const pageLoading = document.querySelector("#page-loading");
const content = document.querySelector("#feed-content");
const sheet = document.querySelector("#news-sheet");
// Other pages link here with ?section=trials or ?trial=<registry id> (the course map's trial options).
const params = new URLSearchParams(globalThis.location?.search || "");
let section = ["news", "trials"].includes(params.get("section")) ? params.get("section") : null;  // full list of one kind
let openTrial = params.get("trial");    // trial id whose detail is open
let latest = null;
let loadId = 0;
const MISSING = "登记里没写";
const ROLE_LABELS = {experimental: "试验组", control: "对照组", active_comparator: "对照组", placebo_comparator: "安慰剂组"};
const MARKS = {pass: ["✓", "ok"], blocks: ["✗", "bad"], unknown: ["?", "warn"], none: ["?", "mute"]};

function present(value) {
  if (value === null || value === undefined) return false;
  if (typeof value === "string") return value.trim().length > 0;
  if (Array.isArray(value)) return value.length > 0;
  return true;
}

function display(value) {
  return present(value) ? String(value) : MISSING;
}

function node(tag, className, ...children) {
  const created = element(tag, "", className);
  for (const child of children) if (child !== null && child !== undefined && child !== false) created.append(child);
  return created;
}

function text(tag, value, className = "") {
  return element(tag, value, className);
}

export function sourceLink(url, label, className = "") {
  try {
    const parsed = new URL(url);
    if (!["http:", "https:"].includes(parsed.protocol)) return null;
  } catch {
    return null;
  }
  const link = element("a", label, className);
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

function joined(items, formatter) {
  return present(items) ? items.map(formatter).join("；") : MISSING;
}

function trialTitle(item) {
  return item.title_zh || item.title || item.title_en || item.trial_id || "临床试验";
}

/* ---------- news ---------- */

function figureBars(figure) {
  const values = figure.values || [];
  const percent = figure.unit === "%";
  const top = percent ? 100 : Math.max(...values.map(entry => entry.value), 1);
  const box = node("div", "figure");
  box.append(text("div", figure.label, "figure-label"));
  values.forEach((entry, index) => {
    const bar = node("div", "bar-line");
    const fill = node("i", `bar-fill s${index + 1}`);
    fill.setAttribute("style", `width:${Math.max(2, Math.min(100, (entry.value / top) * 100))}%`);
    const track = node("div", "bar-track", fill);
    bar.append(text("span", entry.name || "", "bar-name"), track, text("span", `${entry.text}${figure.unit || ""}`, "bar-value"));
    box.append(bar);
  });
  return box;
}

export function newsCard(item) {
  const card = element("article", "", "card news-card");
  const body = element("div", "", "card-body");
  const meta = node("div", "news-top");
  if (item.kind) meta.append(text("span", item.kind, "chip kind"));
  const sourceName = typeof item.source === "object" ? item.source?.name : item.source;
  meta.append(text("span", [item.date && day(item.date), sourceName].filter(Boolean).join(" · "), "news-meta"));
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
    meta.append(menu);
  }
  body.append(meta, text("h3", item.title || "新进展", "clamp-two news-title"));
  const stats = node("div", "stat-row");
  if (item.n) stats.append(node("div", "stat", text("b", String(item.n)), text("span", "人")));
  if (item.design) stats.append(text("span", item.design, "chip"));
  for (const figure of item.figures || []) body.append(figureBars(figure));
  if (stats.children.length) body.append(stats);
  if (item.why) body.append(node("p", "relation", text("span", "和你的关系", "relation-label"), text("span", item.why)));
  const sentences = (item.sentences || [item.one_line]).filter(Boolean);
  const actions = node("div", "news-actions");
  if (sentences.length) {
    const more = element("details", "", "fold");
    more.append(text("summary", "看摘要"));
    for (const sentence of sentences) more.append(text("p", sentence, "one-line"));
    body.append(more);
  }
  const original = sourceLink(item.url, "看原文", "link-action");
  if (original) actions.append(original);
  if (item.also_count > 0) actions.append(text("span", `还有 ${item.also_count} 篇讲同一件事`, "news-meta"));
  if (actions.children.length) body.append(actions);
  card.append(body);
  return card;
}

/* ---------- trials: criteria and the card ---------- */

export function criteriaFor(item) {
  if (present(item.visual?.criteria)) return item.visual.criteria;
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

function clip(value, size) {
  const raw = String(value || "").trim();
  return raw.length > size ? `${raw.slice(0, size - 1)}…` : raw;
}

function matchBar(counts, checked) {
  const total = counts.pass + counts.unknown + counts.blocks || 1;
  const wrap = node("div", "match");
  const bar = node("div", "match-bar");
  bar.setAttribute("role", "img");
  bar.setAttribute("aria-label", `符合 ${counts.pass}，待确认 ${counts.unknown}，不符合 ${counts.blocks}`);
  for (const [key, cls] of [["pass", "seg ok"], ["unknown", "seg warn"], ["blocks", "seg bad"]]) {
    if (!counts[key]) continue;
    const seg = node("i", cls);
    seg.setAttribute("style", `flex:${counts[key] / total}`);
    bar.append(seg);
  }
  const legend = node("div", "match-legend");
  if (checked || counts.pass) legend.append(text("span", `符合 ${counts.pass}`, "ok"));
  legend.append(text("span", `待确认 ${counts.unknown}`, "warn"));
  if (checked || counts.blocks) legend.append(text("span", `不符合 ${counts.blocks}`, "bad"));
  wrap.append(bar, legend);
  if (!checked) wrap.append(text("p", "还没逐条核对，先按登记的条件数了数。", "quiet"));
  return wrap;
}

export function trialCard(item) {
  const card = element("article", "", "card trial-card");
  const body = element("div", "", "card-body");
  const visual = item.visual || {};
  body.append(text("h3", trialTitle(item), "clamp-two"));
  const chips = node("div", "chips");
  const recruiting = item.recruiting;
  for (const value of [item.phase && item.phase !== "不适用" ? item.phase : null]) if (value) chips.append(text("span", value, "chip"));
  if (recruiting) chips.append(text("span", recruiting, `chip ${recruiting === "正在招人" ? "ok" : "mute"}`));
  if (visual.lead_city) {
    chips.append(text("span", visual.site_count > 1 ? `${visual.lead_city}等 ${visual.site_count} 个中心` : `${visual.lead_city}`, "chip"));
  }
  for (const value of (visual.chips || []).slice(0, 2)) chips.append(text("span", value, "chip"));
  body.append(chips);
  if (visual.counts) body.append(matchBar(visual.counts, visual.checked));
  if (item.match && item.match.status !== "done") {
    body.append(text("p", item.match.error?.message || item.match.label || "正在一条条核对", "trial-progress quiet"));
  }
  if (present(visual.missing)) {
    const missing = node("div", "missing-row", text("span", "还缺", "relation-label"));
    for (const entry of visual.missing.slice(0, 3)) missing.append(text("span", clip(entry, 16), "chip warn"));
    body.append(missing);
  }
  const actions = node("div", "card-actions");
  const detail = element("button", "详情", "primary");
  detail.type = "button";
  detail.addEventListener("click", () => openDetail(item.trial_id));
  const doctor = element("button", "整理给医生", "secondary");
  doctor.type = "button";
  doctor.addEventListener("click", () => shareWithDoctor(item, doctor));
  actions.append(detail, doctor);
  body.append(actions);
  card.append(body);
  return card;
}

/* ---------- trial detail ---------- */

function row(label, value) {
  const wrap = node("div", "detail-row");
  wrap.append(text("dt", label));
  const cell = element("dd");
  if (value !== null && typeof value === "object") cell.append(value);
  else {
    cell.textContent = display(value);
    if (!present(value)) cell.className = "missing";
  }
  wrap.append(cell);
  return wrap;
}

function designText(item) {
  const design = item.design;
  if (!present(design)) return MISSING;
  const randomized = typeof design.randomized === "boolean" ? (design.randomized ? "随机" : "非随机") : MISSING;
  const multicenter = typeof design.multicenter === "boolean" ? (design.multicenter ? "多中心" : "单中心") : MISSING;
  return [randomized, multicenter, display(design.masking)].join("、");
}

function siteRows(item) {
  return item.visual?.sites ?? (item.sites || []).map(site => ({name: site.name, city: site.city, status: null}));
}

function original(content, summary = "查看原文") {
  const fold = element("details", "", "fold original-field");
  fold.append(text("summary", summary), text("p", content, "quiet"));
  return fold;
}

function armsBlock(item) {
  const arms = present(item.arms_zh) ? item.arms_zh : item.arms;
  if (!present(arms)) return MISSING;
  const list = node("div", "arm-list");
  for (const arm of arms) {
    const line = node("div", "arm");
    line.append(text("span", ROLE_LABELS[arm.role] || "组", "chip"), text("b", display(arm.name)));
    if (present(arm.intervention)) line.append(text("p", arm.intervention, "quiet"));
    list.append(line);
  }
  if (present(item.arms_zh) && present(item.arms)) {
    list.append(original(joined(item.arms, arm => `${display(arm.name)}：${display(arm.intervention)}`)));
  }
  return list;
}

function plainList(items, zh) {
  const shown = present(zh) ? zh : items;
  if (!present(shown)) return MISSING;
  const list = element("ul", "", "plain-list");
  for (const entry of shown) list.append(text("li", entry));
  if (present(zh) && present(items)) {
    const wrap = node("div", "");
    wrap.append(list, original(items.join("；")));
    return wrap;
  }
  return list;
}

function criterionRow(criterion) {
  const [mark, tone] = MARKS[criterion.effect] || MARKS.unknown;
  const line = node("li", "criterion");
  line.append(text("span", mark, `mark ${tone}`));
  const body = node("div", "criterion-body");
  body.append(text("p", `${criterionKind(criterion)}：${display(criterion.text)}`, "criterion-text"));
  if (present(criterion.reason)) body.append(text("p", `依据：${criterion.reason}`, "quiet"));
  else if (criterion.effect === "none") body.append(text("p", "还没核对", "quiet"));
  if (present(criterion.needs)) body.append(text("p", `还缺：${criterion.needs}`, "quiet warn-text"));
  line.append(body);
  return line;
}

function sitesBlock(item) {
  const sites = siteRows(item);
  if (!sites.length) return MISSING;
  const list = element("ul", "", "plain-list site-list");
  sites.forEach((site, index) => {
    const li = text("li", `${[site.city, site.name].filter(Boolean).join(" · ")}${site.status ? `（${site.status}）` : ""}`);
    if (index >= 6) li.hidden = true;
    list.append(li);
  });
  if (sites.length <= 6) return list;
  const wrap = node("div", "");
  const toggle = element("button", `展开全部 ${sites.length} 个`, "link-button");
  toggle.type = "button";
  toggle.addEventListener("click", () => {
    for (const li of list.children) li.hidden = false;
    toggle.remove();
  });
  wrap.append(list, toggle);
  return wrap;
}

function contactsBlock(item) {
  if (!present(item.contacts)) return MISSING;
  const list = element("ul", "", "plain-list");
  for (const contact of item.contacts) {
    list.append(text("li", [contact.name, contact.site, contact.phone, contact.email].filter(present).join(" · ")));
  }
  return list;
}

function section_(title, ...children) {
  const card = node("section", "card detail-card");
  const body = node("div", "card-body");
  body.append(text("h3", title, "detail-heading"));
  for (const child of children) body.append(child);
  card.append(body);
  return card;
}

export function trialDetail(item) {
  const wrap = node("div", "trial-detail");
  const visual = item.visual || {};
  const head = node("div", "card detail-head");
  const headBody = node("div", "card-body");
  headBody.append(text("h3", trialTitle(item)));
  const chips = node("div", "chips");
  for (const value of [item.phase && item.phase !== "不适用" ? item.phase : null, item.recruiting, ...(visual.chips || [])]) {
    if (value) chips.append(text("span", value, "chip"));
  }
  headBody.append(chips);
  if (visual.counts) headBody.append(matchBar(visual.counts, visual.checked));
  head.append(headBody);
  wrap.append(head);

  const idValue = sourceLink(item.url, display(item.trial_id)) || display(item.trial_id);
  const info = element("dl", "", "detail-list");
  info.append(row("登记号", idValue), row("登记库", item.registry));
  if (present(item.title_zh) && present(item.title_en)) info.append(row("英文题目", item.title_en));
  else if (!present(item.title_zh)) info.append(row("题目", item.title_en || item.title));
  info.append(row("分期", item.phase), row("设计", designText(item)), row("申办方", item.sponsor),
    row("研究者", item.pi), row("计划人数", item.enrollment), row("状态", item.recruiting),
    row("开始", item.start_date), row("预计完成", item.completion_date), row("最近更新", item.last_update));
  wrap.append(section_("基本信息", info));

  const arms = element("dl", "", "detail-list");
  arms.append(row("干预与对照", armsBlock(item)));
  wrap.append(section_("治疗和对照", arms));

  const endpoints = element("dl", "", "detail-list");
  endpoints.append(row("主要终点", plainList(item.primary_endpoints, item.primary_endpoints_zh)),
    row("次要终点", plainList(item.secondary_endpoints)));
  wrap.append(section_("终点", endpoints));

  const criteria = criteriaFor(item);
  const list = element("ul", "", "criteria");
  for (const criterion of criteria) list.append(criterionRow(criterion));
  wrap.append(section_("参加条件，一条条看", present(criteria) ? list : text("p", MISSING, "missing")));
  if (present(visual.missing)) wrap.append(section_("还缺什么", plainList(visual.missing)));

  for (const review of item.match_history || []) {
    const fold = element("details", "", "fold");
    const date = review.finished_at ? day(review.finished_at) : "日期不详";
    fold.append(text("summary", `${date} 以前核对过（旧资料）· ${display(review.label)}`));
    const old = element("ul", "", "criteria");
    for (const criterion of review.criteria || []) {
      old.append(criterionRow({...criterion, effect: criterion.effect || (criterion.verdict === "不符合" ? "blocks" : "unknown")}));
    }
    fold.append(old);
    wrap.append(section_("以前的核对", fold));
  }
  const where = element("dl", "", "detail-list");
  where.append(row(`研究中心${siteRows(item).length ? `（${siteRows(item).length} 个）` : ""}`, sitesBlock(item)), row("联系方式", contactsBlock(item)));
  wrap.append(section_("在哪里、找谁", where));
  wrap.append(text("p", "能不能参加，由研究医生决定。", "page-footnote"));
  const actions = node("div", "card-actions doctor-action");
  const doctor = element("button", "整理给医生", "primary");
  doctor.type = "button";
  doctor.addEventListener("click", () => shareWithDoctor(item, doctor));
  actions.append(doctor);
  wrap.append(actions);
  return wrap;
}

export function trialDoctorText(item) {
  const lines = [
    `临床试验：${trialTitle(item)}`,
    `状态：${fitLabel(item)}`,
    `招募状态：${display(item.recruiting)}`,
    `登记号：${display(item.trial_id)}`,
    `登记链接：${display(item.url)}`,
    `英文题目：${display(item.title_en)}`,
    `分期：${display(item.phase)}`,
    `设计：${designText(item)}`,
    `干预与对照：${joined(item.arms, arm => `${display(arm.name)}（${ROLE_LABELS[arm.role] || "组"}）：${display(arm.intervention)}`)}`,
    `主要终点：${joined(item.primary_endpoints, String)}`,
    `次要终点：${joined(item.secondary_endpoints, String)}`,
    `计划人数：${display(item.enrollment)}`,
    `开始日期：${display(item.start_date)}`,
    `预计完成：${display(item.completion_date)}`,
    `最近更新：${display(item.last_update)}`,
    `研究中心：${joined(siteRows(item), site => `${display(site.name)}（${display(site.city)}）`)}`,
    `申办方：${display(item.sponsor)}`,
    `主要研究者：${display(item.pi)}`,
    `联系方式：${joined(item.contacts, c => [c.name, c.phone, c.email].filter(present).join(" · ") || MISSING)}`,
    "参加条件逐条看：",
  ];
  const criteria = criteriaFor(item);
  if (!criteria.length) lines.push(MISSING);
  criteria.forEach((criterion, index) => {
    lines.push(`${index + 1}. ${criterionKind(criterion)}｜${display(criterion.text)}｜${criterionLabel(criterion)}｜依据：${display(criterion.reason)}｜还缺：${present(criterion.needs) ? criterion.needs : "无"}`);
  });
  return lines.join("\n");
}

function fallbackCopy(value) {
  if (!document.body || typeof document.execCommand !== "function") return false;
  const textarea = element("textarea");
  textarea.value = value;
  document.body.append(textarea);
  textarea.select?.();
  const copied = document.execCommand("copy") === true;
  textarea.remove?.();
  return copied;
}

async function shareWithDoctor(item, button) {
  button.disabled = true;
  const body = trialDoctorText(item);
  let copied = false;
  let shared = false;
  try {
    if (globalThis.navigator?.clipboard?.writeText) {
      await globalThis.navigator.clipboard.writeText(body);
      copied = true;
    } else {
      copied = fallbackCopy(body);
    }
  } catch {}
  if (typeof globalThis.navigator?.share === "function") {
    try {
      await globalThis.navigator.share({title: trialTitle(item), text: body});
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

/* ---------- page ---------- */

function openDetail(id) {
  openTrial = id;
  void load();
  globalThis.scrollTo?.(0, 0);
}

function goTo(next) {
  section = next;
  openTrial = null;
  void load();
  globalThis.scrollTo?.(0, 0);
}

function backButton(label) {
  const back = element("button", label, "secondary back");
  back.type = "button";
  back.addEventListener("click", () => goTo(openTrial ? "trials" : null));
  return back;
}

function renderSection(key, items, makeCard, empty, more, errors, note) {
  const target = document.querySelector(`#${key}`);
  target.replaceChildren();
  if (section) target.append(backButton("返回"));
  if (errors?.[key]) {
    const problem = element("div");
    retryCard(problem, load);
    target.append(problem);
    return;
  }
  if (!items.length) target.append(text("p", empty, "empty"));
  for (const item of items) target.append(makeCard(item));
  if (items.length && note) target.append(text("p", note, "empty"));
  if (!section && more > 0) {
    const card = element("div", "", "card feed-more");
    const button = element("button", "", "row row-button");
    button.append(text("span", `还有 ${more} 条`, "row-text row-title"), element("i", "", "chevron"));
    button.addEventListener("click", () => goTo(key));
    card.append(button);
    target.append(card);
  }
}

export function render(data) {
  latest = data;
  const newsSection = document.querySelector("#news-section");
  const trialsSection = document.querySelector("#trials-section");
  const detailSection = document.querySelector("#detail-section");
  const trial = openTrial ? (data.trials || []).find(item => item.trial_id === openTrial) : null;
  detailSection.hidden = !trial;
  newsSection.hidden = Boolean(trial) || section === "trials";
  trialsSection.hidden = Boolean(trial) || section === "news";
  detailSection.replaceChildren();
  if (trial) detailSection.append(backButton("返回"), trialDetail(trial));
  // superline: Distinguish a search timeout from a completed search with no results.
  const newsEmpty = data.news_timed_out ? "这次没查完，过一会儿再来看看。" : data.news_empty || "最近一个月没有跟你相关的新进展。";
  const newsNote = data.news_timed_out ? "还没查完，过一会儿会多一些。" : null;
  renderSection("news", data.news || [], newsCard, newsEmpty, data.news_more, data.errors, newsNote);
  renderSection("trials", data.trials || [], trialCard, "现在没有合适的试验可看。", data.trials_more, data.errors);
}

export async function load() {
  const current = ++loadId;
  pageLoading.hidden = false;
  content.hidden = true;
  status.replaceChildren();
  try {
    const all = openTrial ? "trials" : section;
    const data = await getJSON(`/m/api/foryou${all ? `?all=${all}` : ""}`);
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
