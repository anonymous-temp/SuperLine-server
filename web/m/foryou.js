import {day, element, getJSON, postJSON, showStatus} from "./api.js?v=4";

const status = document.querySelector("#status");

function sourceLink(url, label) {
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
  const listNode = element("ul", "", "sentences");
  for (const item of items) listNode.append(element("li", item));
  parent.append(listNode);
}

function newsCard(item) {
  const card = element("article", "", "card news-card");
  card.append(element("h3", item.title || "一条前沿进展"));
  card.append(element("p", `小茵推来 · ${day(item.pushed_at || item.source?.date)}`, "quiet"));
  list(card, Array.isArray(item.sentences) ? item.sentences : []);
  const source = element("p", "", "source");
  source.append(`出处：${item.source?.name || "来源名称现在取不到"}${item.source?.date ? ` · ${day(item.source.date)}` : ""} `);
  const link = sourceLink(item.source?.url, "打开原文");
  if (link) source.append(link);
  card.append(source);
  card.append(element("p", "这不是治疗建议", "disclaimer"));
  const actions = element("div", "", "card-actions");
  const feedback = element("button", item.feedback === "not_this_kind" ? "已记下：以后少推这类" : "以后少推这类", "secondary");
  feedback.type = "button";
  feedback.disabled = item.feedback === "not_this_kind";
  feedback.addEventListener("click", async () => {
    feedback.disabled = true;
    try {
      await postJSON("/m/api/foryou/feedback", {item_id: item.item_id});
      feedback.textContent = "已记下：以后少推这类";
      showStatus(status, "记下了，以后少推这类。其他内容不受影响。");
    } catch (error) {
      feedback.disabled = false;
      showStatus(status, error.message || "现在取不到推送设置。", true);
    }
  });
  actions.append(feedback);
  card.append(actions);
  return card;
}

function trialCard(item, notice) {
  const card = element("article", "", "card trial-card");
  card.append(element("h3", item.title || item.trial_id || "一项临床试验"));
  if (item.match) {
    const match = item.match;
    card.append(element("p", match.label, "fit-line"));
    if (match.count_text) card.append(element("p", match.count_text));
    if (match.error?.message) card.append(element("p", match.error.message));
    if (match.blocks?.length) list(card, match.blocks.map(block => `${block.label}：${block.reason}`));
    if (match.open_questions?.length) {
      card.append(element("h4", "还需要补的资料"));
      list(card, match.open_questions);
    }
    if (match.criteria?.length) {
      const details = element("details");
      details.append(element("summary", "查看逐条核对结果"));
      list(details, match.criteria.map(criterion => [
        `${criterion.kind} · ${criterion.text} · ${criterion.verdict}`,
        criterion.reason,
        criterion.needs,
      ].filter(Boolean).join("。")));
      card.append(details);
    }
  } else {
    const fit = item.fit_status === "eligible" ? "可能适合" : "可能适合，还需要确认";
    card.append(element("p", `${fit}${item.recruiting ? ` · ${item.recruiting}` : ""}`, "fit-line"));
    card.append(element("h4", "为什么可能适合"));
    list(card, Array.isArray(item.why) && item.why.length ? item.why : ["现有资料还不足以说明原因。"]);
    card.append(element("h4", "还不知道什么，查清哪一项就能判断"));
    list(card, Array.isArray(item.unknown) && item.unknown.length ? item.unknown : ["还要由研究医生按入选标准逐项核对。"]);
    card.append(element("h4", "下一步"));
    card.append(element("p", item.next_step || "想进一步了解，可以在 Super-Line 里让小茵说明核对流程。"));
  }
  const link = sourceLink(item.url, "查看试验登记信息");
  if (link) {
    const paragraph = element("p", "", "source");
    paragraph.append(link);
    card.append(paragraph);
  }
  card.append(element("p", "最终能否参加由研究医生判断", "notice"));
  if (notice && !notice.includes("最终能否参加由研究医生判断")) card.append(element("p", notice, "quiet"));
  return card;
}

function render(data) {
  const news = document.querySelector("#news");
  news.replaceChildren();
  if (!data.news?.length) news.append(element("p", data.errors?.news?.message || "现在没有小茵推来的新进展。", "empty"));
  for (const item of data.news || []) news.append(newsCard(item));
  const trials = document.querySelector("#trials");
  trials.replaceChildren();
  if (!data.trials?.length) trials.append(element("p", data.errors?.trials?.message || "按现有资料，现在没有可列出的试验。", "empty"));
  for (const item of data.trials || []) trials.append(trialCard(item, data.notice));
}

async function load() {
  try {
    const data = await getJSON("/m/api/foryou");
    render(data);
    const errors = Object.values(data.errors || {}).map(item => item.message);
    showStatus(status, errors.length ? errors.join(" ") : "内容都有来源；看懂大意就好，不用自己调整治疗。", errors.length > 0);
  } catch (error) {
    render({news: [], trials: []});
    showStatus(status, error.message || "现在取不到这些内容。", true);
  }
}

load();
