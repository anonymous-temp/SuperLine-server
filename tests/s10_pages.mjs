import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import {setImmediate} from "node:timers/promises";
import test from "node:test";

const trials = JSON.parse(await readFile(new URL("./fixtures/s10_trials_v2.json", import.meta.url), "utf8"));

class Element {
  children = [];
  textContent = "";
  attributes = {};
  dataset = {};
  handlers = {};
  hidden = false;
  disabled = false;
  classList = {toggle() {}};

  constructor(tag = "div") { this.tag = tag; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(key, value) { this.attributes[key] = value; }
  addEventListener(event, callback) { this.handlers[event] = callback; }
  get text() { return [this.textContent, ...this.children.map(child => child.text ?? String(child))].join(" "); }
}

function descendants(node, predicate = () => true) {
  return [...node.children.flatMap(child => typeof child === "object" ? [child, ...descendants(child, predicate)] : [])]
    .filter(predicate);
}

function restoreGlobal(t, key, value) {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, key);
  Object.defineProperty(globalThis, key, {value, configurable: true, writable: true});
  t.after(() => {
    if (descriptor) Object.defineProperty(globalThis, key, descriptor);
    else delete globalThis[key];
  });
}

async function loadPage(t, data) {
  const nodes = Object.fromEntries(["#status", "#news", "#trials", "#page-loading", "#feed-content", "#news-section", "#trials-section", "#trial-notice", "#news-notice"].map(id => [id, new Element(id)]));
  restoreGlobal(t, "document", {querySelector: id => nodes[id], createElement: tag => new Element(tag)});
  restoreGlobal(t, "fetch", async url => {
    assert.equal(url, "/m/api/foryou");
    return {ok: true, json: async () => data};
  });
  const module = await import(`../web/m/foryou.js?s10=${Math.random()}`);
  await setImmediate();
  return {nodes, module};
}

test("trial v2 card renders every professional field and all five assessment labels", async t => {
  const {nodes} = await loadPage(t, {trials: [trials[0]], news: []});
  const card = nodes["#trials"].children[0];
  for (const text of [
    "前列腺癌术后尿失禁康复治疗研究", "研究术后尿失禁康复治疗", "可能符合", "招募中", "详细信息（给医生看）",
    "NCT04972669", "clinicaltrials.gov", "Rehabilitation for Urinary Incontinence", "III期",
    "随机", "多中心", "双盲", "康复治疗组", "盆底肌训练联合生物反馈", "常规随访组", "常规随访",
    "治疗后12周24小时垫片试验漏尿量", "ICIQ-SF评分变化", "生活质量评分变化", "120",
    "2026-01-15", "2027-12-31", "2026-11-18", "临江医院", "上海", "协和医院", "北京",
    "王医生", "李研究护士", "021-12345678", "trial@example.org", "入选", "排除", "条件", "依据", "还缺什么",
    "符合", "不符合", "还说不准", "没碰到排除条件", "碰到排除条件", "最近一周垫片记录", "整理给医生",
  ]) assert.ok(card.text.includes(text), `missing trial content: ${text}`);
  assert.equal(descendants(card, node => node.tag === "summary" && node.textContent === "详细信息（给医生看）").length, 1);
  const registryLink = descendants(card, node => node.tag === "a" && node.textContent === "NCT04972669")[0];
  assert.equal(registryLink.href, trials[0].url);
  assert.equal(registryLink.target, "_blank");
});

test("trial v2 card uses the registry missing-value label for absent fields", async t => {
  const {nodes, module} = await loadPage(t, {trials: [trials[1]], news: []});
  const card = nodes["#trials"].children[0];
  assert.ok(descendants(card, node => node.textContent === "登记里没写").length >= 15);
  assert.match(card.text, /不符合/);
  const text = module.trialDoctorText(trials[1]);
  assert.match(text, /英文题目：登记里没写/);
  assert.match(text, /联系方式：登记里没写/);
  assert.match(text, /参加条件逐条看：\n登记里没写/);
});

test("latest platform criteria replace screening rows and determine fit status", async t => {
  const {nodes, module} = await loadPage(t, {trials: [trials[2]], news: []});
  const card = nodes["#trials"].children[0];
  assert.match(card.text, /不符合/);
  assert.match(card.text, /术后时间/);
  assert.match(card.text, /活动性感染.*还说不准.*缺少近期检查.*感染指标/);
  assert.doesNotMatch(card.text, /初筛条件/);
  assert.equal(module.fitLabel({fit_status: "possible", recruiting: "招募中"}), "可能符合");
  assert.equal(module.fitLabel({fit_status: "ineligible"}), "不符合");
  assert.equal(module.fitLabel({fit_status: "unknown"}), "还说不准");
  assert.equal(module.fitLabel({fit_status: "possible", match: {status: "done", label: "还说不准"}}), "还说不准");
});

test("doctor summary contains professional information and every criterion", async t => {
  const {module} = await loadPage(t, {trials: [], news: []});
  const text = module.trialDoctorText(trials[0]);
  for (const expected of [
    "临床试验：前列腺癌术后尿失禁康复治疗研究",
    "登记号：NCT04972669",
    "登记链接：https://clinicaltrials.gov/study/NCT04972669",
    "设计：随机、多中心、双盲",
    "干预与对照：康复治疗组（试验组）：盆底肌训练联合生物反馈；常规随访组（对照组）：常规随访",
    "计划人数：120",
    "中心与城市：临江医院（上海）；协和医院（北京）",
    "1. 入选｜前列腺癌根治术后｜符合｜理由：病历记录已完成根治术｜还缺什么：无",
    "5. 排除｜既往接受同类康复治疗｜碰到排除条件｜理由：既往治疗记录中提到同类治疗｜还缺什么：既往治疗明细",
  ]) assert.ok(text.includes(expected), `missing doctor summary line: ${expected}`);
});

test("doctor action copies the same text and opens system sharing", async t => {
  const copied = [];
  const shared = [];
  restoreGlobal(t, "navigator", {
    clipboard: {writeText: async text => copied.push(text)},
    share: async payload => shared.push(payload),
  });
  const {nodes, module} = await loadPage(t, {trials: [trials[0]], news: []});
  const button = descendants(nodes["#trials"], node => node.tag === "button" && node.textContent === "整理给医生")[0];
  await button.handlers.click();
  assert.deepEqual(copied, [module.trialDoctorText(trials[0])]);
  assert.equal(shared.length, 1);
  assert.equal(shared[0].text, copied[0]);
  assert.match(nodes["#status"].text, /已复制/);
});

test("frontier list renders conclusion, source, date, original link without a pushed badge", async t => {
  const news = [
    {item_id: "fr:1", title: "新进展一", one_line: "一句结论一", source: "期刊甲", date: "2026-11-20", url: "https://example.org/1", pushed: true, also_count: 3},
    {item_id: "fr:2", title: "新进展二", one_line: "一句结论二", source: "期刊乙", date: "2026-11-19", url: "https://example.org/2", pushed: false},
  ];
  const {nodes} = await loadPage(t, {news, trials: []});
  const [first, second] = nodes["#news"].children;
  for (const text of ["新进展一", "一句结论一", "期刊甲", "11 月 20 日", "看原文", "还有 3 篇讲同一件事"]) {
    assert.ok(first.text.includes(text), `missing frontier content: ${text}`);
  }
  assert.doesNotMatch(first.text, /已推送/);
  assert.doesNotMatch(second.text, /已推送|另见/);
  assert.equal(descendants(first, node => node.tag === "a")[0].href, "https://example.org/1");
  assert.doesNotMatch(first.text, /这不是治疗建议/);
});

test("old explanatory copy is absent and each disclaimer appears once", async () => {
  const blacklist = [
    "小茵挑来的新消息和可能适合的研究。有兴趣就看看，不用急着做决定。",
    "内容都有来源；看懂大意就好，不用自己调整治疗。",
    "每条都有出处。这不是治疗建议。不想再看可以点“以后少推这类”。",
    "这里只是初步筛选，最终能否参加由研究医生判断。",
    "周叔，这里看您每天的变化，也看看往后可能怎么走。",
    "每天用了几片垫，点越低越好。后面的两条路都是估计，不是保证。",
    "只作参考。每个人手术情况和恢复速度都不一样。",
    "打针、复诊、抽血和问卷都在这里。",
    "这里是小茵记住的事。您可以看来源、修改，也可以让它忘掉。",
    "忘掉的内容还留在这里，改变主意可以恢复。",
  ];
  for (const name of ["trajectory", "memory", "foryou"]) {
    const html = await readFile(new URL(`../web/m/${name}.html`, import.meta.url), "utf8");
    const js = await readFile(new URL(`../web/m/${name}.js`, import.meta.url), "utf8");
    for (const old of blacklist) {
      assert.equal(html.includes(old), false, `${name}.html retains old copy`);
      assert.equal(js.includes(old), false, `${name}.js retains old copy`);
    }
    assert.ok((html.match(/这不是治疗建议/g) || []).length <= 1);
    assert.ok((html.match(/怎么治听医生的/g) || []).length <= 1);
  }
});

test("shared page styles use Mika sizing and light and dark neutral palettes", async () => {
  const css = await readFile(new URL("../web/m/pages.css", import.meta.url), "utf8");
  for (const token of ["--t-body: 15.5px", "--t-title: 17px", "--t-caption: 13px", "--radius-card: 16px", "#f7f7f8", "#0a7cff", "#0e0e10", "#3d97ff"]) {
    assert.ok(css.includes(token), `missing Mika token: ${token}`);
  }
});

test("dated review history stays out of the doctor summary and current screening", async t => {
  const trial = {
    ...trials[0], match: null, fit_status: "possible",
    match_history: [{historical: true, status: "done", label: "不符合", finished_at: "2026-11-17T10:00:00+08:00",
      criteria: [{kind: "入选", text: "旧入选条件", verdict: "不符合", reason: "旧记录"}]}],
  };
  const {nodes, module} = await loadPage(t, {trials: [trial], news: []});
  assert.match(nodes["#trials"].text, /11 月 17 日 以前核对过.*旧入选条件/);
  assert.equal(module.fitLabel(trial), "可能符合");
  const text = module.trialDoctorText(trial);
  assert.match(text, /状态：可能符合/);
  assert.doesNotMatch(text, /旧入选条件|旧记录|历史核对/);
});

test("trial details prioritize Chinese, disclose original data and keep complete criterion reasons", async t => {
  const raw = trials[0];
  const reason = "这段依据完整显示。".repeat(24);
  const item = {...raw, arms: [{name: "Exercise", role: "control", intervention: "Standard training"}],
    arms_zh: [{name: "训练组", role: "control", intervention: "常规训练"}],
    primary_endpoints: ["Pad use"], primary_endpoints_zh: ["垫片使用量"],
    match: {status: "done", criteria: [{kind: "inclusion", text: "Prior surgery", effect: "blocks", reason}]}};
  const {nodes} = await loadPage(t, {trials: [item], news: []});
  const card = nodes["#trials"].children[0];
  for (const [original, zh] of [["Standard training", "常规训练"], ["Pad use", "垫片使用量"]]) {
    const disclosure = descendants(card, node => node.tag === "details" && node.children[0]?.text === "查看原文")
      .find(node => node.text.includes(original));
    assert.ok(disclosure && !disclosure.open);
    assert.ok(descendants(card, node => node.tag === "dd").some(node => node.textContent.includes(zh) && node.children[0] === disclosure));
  }
  const cell = descendants(card, node => node.tag === "td" && node.children[1]?.textContent === reason)[0];
  assert.equal(cell?.children[0].textContent, "依据");
});

test("all three patient pages share a fixed bottom bar and the assessment has a narrow layout", async () => {
  for (const name of ["memory", "trajectory", "foryou"]) {
    const markup = await readFile(new URL(`../web/m/${name}.html`, import.meta.url), "utf8");
    assert.match(markup, /class="bottom-nav"/);
    assert.match(markup, /\/static\/m\/pages\.css/);
  }
  const css = await readFile(new URL("../web/m/pages.css", import.meta.url), "utf8");
  assert.match(css, /body\s*\{[^}]*min-height:\s*100dvh/s);
  assert.match(css, /\.bottom-nav\s*\{[^}]*position:\s*fixed[^}]*bottom:\s*0/s);
  assert.match(css, /\.assessment-table td \{[^}]*overflow-wrap:\s*anywhere/s);
  assert.doesNotMatch(css, /\.assessment-table\s*\{[^}]*min-width/s);
});
