import assert from "node:assert/strict";
import {setImmediate} from "node:timers/promises";
import test from "node:test";

class Element {
  children = [];
  textContent = "";
  attributes = {};
  handlers = {};
  hidden = false;
  disabled = false;

  constructor(tag) { this.tag = tag; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(key, value) { this.attributes[key] = value; }
  addEventListener(event, callback) { this.handlers[event] = callback; }
  remove() { this.removed = true; }
  querySelector(selector) { return this.children.find(node => node.attributes?.id === selector.slice(1)); }

  get text() {
    return [this.textContent, ...this.children.map(child => child.text ?? String(child))].join(" ");
  }
}

const IDS = ["#course-route", "#course-status", "#course-missing", "#course-disease", "#snackbar", "#snackbar-text"];

function mockPage(t, respond) {
  const nodes = Object.fromEntries(IDS.map(id => [id, new Element(id)]));
  const requests = [];
  const original = {document: globalThis.document, fetch: globalThis.fetch};
  globalThis.document = {
    querySelector: id => nodes[id], createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag),
  };
  globalThis.fetch = async (url, options = {}) => {
    requests.push({url, body: options.body ? JSON.parse(options.body) : null});
    const data = respond(url, options);
    return {ok: data.ok !== false, json: async () => data};
  };
  t.after(() => Object.assign(globalThis, original));
  return {nodes, requests};
}

function walk(node, found = []) {
  if (node && typeof node === "object") {
    found.push(node);
    for (const child of node.children || []) walk(child, found);
  }
  return found;
}

const source = {id: "cea_rise", text: "BMC Cancer 2017;17:484.", url: "https://pmc.ncbi.nlm.nih.gov/articles/PMC5512835/"};
const chat = (id, label) => ({id, kind: "chat", label});

const FULL = {
  ok: true,
  disease: {id: "d1", zh: "病种甲", short: "甲", states: [{id: "response", zh: "缓解"}, {id: "stable", zh: "稳定"}, {id: "progression", zh: "进展"}]},
  as_of: "2026-11-18",
  behind: [1, 2, 3, 4, 5].map(n => ({
    id: `behind:2026-0${n}-01:panel`, date: `2026-0${n}-01`, kind: "panel", title: "化验", detail: "既往检验",
    values: [{point: "p1", name: "指标甲", value: 40 / n, unit: "ng/mL"}], source: "ledger", actions: [chat(`chat:behind:${n}`, "问问这一站")],
  })).concat([{id: "behind:2026-06-01:event", date: "2026-06-01", kind: "event", title: "备注", detail: null,
    values: [{point: "x_note", name: "备注", value: "一段较长的记录文字"}], source: "ledger", actions: []}]),
  behind_more: 0,
  now: {
    weeks_on: 34.1, time_on_zh: "用药周数", state: {id: "response", zh: "缓解"},
    state_share: {response: 0.55, stable: 0.45, progression: 0},
    marker: {point: "p1", name: "指标甲", label: "指标甲全名", unit: "ng/mL", latest: {date: "2026-11-02", value: 4.6},
      first: {date: "2026-01-01", value: 40}, nadir: {date: "2026-09-18", value: 3.1},
      history: [{date: "2026-09-18", value: 3.1}, {date: "2026-11-02", value: 4.6}],
      curve: {weeks: [34, 35, 36], p10: [4, 4, 4], p25: [4.4, 4.5, 4.6], p50: [4.6, 4.7, 4.8], p75: [4.8, 5, 5.2], p90: [5, 5.4, 5.8]}},
    goal: [{weeks: 12, p: 0.84, percent: 84, text: "12 周仍无进展的可能 84%"}, {weeks: 52, p: 0.4, percent: 40, text: "52 周仍无进展的可能 40%"}],
    goal_definition: "保持无进展", conditional_on: "按你现在的情况和记录，从今天算起", label: "参考模型的估计",
    actions: [chat("chat:now", "讲给我听")],
  },
  next: [
    {id: "follow_up", kind: "follow_up", title: "复查 · 肿瘤标志物", date: "2026-11-30", days_left: 12,
      basis: {last: "2026-11-02", weeks: 4, text: "上次 11 月 2 日 + 4 周"}, booked: null,
      source: {id: "direction", text: "Placeholder value", zh: "模型按预期方向设定的参数"},
      actions: [{id: "remind:follow_up", kind: "reminder", label: "到时提醒我"}, chat("chat:book:follow_up", "约复查")]},
    {id: "appointment:3", kind: "booked", title: "复诊", date: "2026-12-04", time: "09:30", detail: "内科", source: "appointment",
      actions: [chat("chat:appointment:3", "要准备什么")]},
    {id: "reminder:9", kind: "reminder", title: "空腹抽血", date: "2026-12-05", time: "08:00", detail: null, source: "reminder", actions: []},
  ],
  early_signals: [{id: "marker_rise", text: "指标甲升到 5.0 ng/mL 以上，就提前去复查", above: false,
    basis_text: "最低点 3.1 ng/mL（9 月 18 日）高 30% 还不到正常上限 5 ng/mL，按正常上限算",
    latest: {text: "最近一次 4.6 ng/mL（11 月 2 日）"}, source, actions: [chat("chat:signal:marker_rise", "问问 SuperLine")]}],
  branches: [{
    id: "progression", title: "如果出现进展",
    chances: [{weeks: 12, percent: 16, text: "12 周内出现进展的可能 16%"}, {weeks: 52, percent: 60, text: "52 周内出现进展的可能 60%"}],
    checks: [], with_fork: null,
    guidelines: [{title: "指南甲", publisher: "学会乙", date: "2025", url: "https://guide.test/7", excerpt: "第一段内容。"}],
    trials: {recruiting: 2, top: [{trial_id: "NCT1", title: "试验一", fit: "可能符合", href: "/m/foryou?trial=NCT1"}],
      href: "/m/foryou?section=trials"},
    ask_doctor: [{zh: "要不要提前做检查？", source}], missing: [], source,
    actions: [chat("chat:branch:progression", "整理问医生的问题"), chat("chat:trials:progression", "帮我看看试验")],
  }],
  missing: [],
};

test("the full map is one route from the record to the branches, each station opening in place", async t => {
  const {nodes, requests} = mockPage(t, () => FULL);
  await import("../web/m/course.js?full");
  await setImmediate();
  assert.equal(requests[0].url, "/m/api/course-map");
  const route = nodes["#course-route"];
  const stations = route.children;
  const kinds = stations.map(node => node.className);
  assert.deepEqual(kinds, ["station more", "station past", "station past", "station past", "station past", "station past",
    "station past", "station now", "station next first", "station signal", "station next", "station next", "station branch"]);
  assert.equal(stations.filter(node => node.hidden).length, 2);
  assert.match(stations[0].text, /更早的 2 站/);
  stations[0].children[0].handlers.click();
  assert.equal(stations.filter(node => node.hidden).length, 0);
  assert.equal(nodes["#course-disease"].textContent, "甲");
  assert.equal(nodes["#course-missing"].children.length, 0);

  const now = stations[7];
  assert.match(now.text, /现在[\s\S]*用药周数 34[\s\S]*指标甲 4.6 ng\/mL/);
  assert.match(now.text, /最低[\s\S]*3.1 ng\/mL[\s\S]*保持无进展[\s\S]*12 周仍无进展的可能 84%[\s\S]*52 周仍无进展的可能 40%/);
  assert.match(now.text, /估计现在：缓解 55%、稳定 45%、进展 0%/);
  assert.match(now.text, /按你现在的情况和记录，从今天算起 · 参考模型的估计/);
  const chart = walk(now).find(node => node.tag === "svg");
  assert.ok(walk(chart).some(node => node.tag === "polygon"));
  assert.match(now.text, /照现在这样/);

  assert.match(stations[8].text, /11 月 30 日[\s\S]*复查 · 肿瘤标志物[\s\S]*还有 12 天[\s\S]*上次 11 月 2 日 \+ 4 周/);
  assert.match(stations[8].text, /依据[\s\S]*模型按预期方向设定的参数/);
  assert.match(stations[9].text, /提醒线[\s\S]*升到 5.0 ng\/mL 以上[\s\S]*还没到[\s\S]*按正常上限算/);
  assert.match(stations[10].text, /12 月 4 日 09:30[\s\S]*复诊[\s\S]*内科/);
  assert.equal(walk(stations[11]).some(node => node.tag === "details"), false);
  const branch = stations[12];
  assert.match(branch.text, /如果出现进展[\s\S]*52 周内出现进展的可能 60%/);
  assert.match(branch.text, /指南里的做法[\s\S]*指南甲[\s\S]*学会乙 · 2025[\s\S]*第一段内容。/);
  assert.match(branch.text, /2 个正在招人的试验[\s\S]*试验一[\s\S]*可能符合[\s\S]*看全部试验/);
  assert.match(branch.text, /可以问医生[\s\S]*要不要提前做检查/);
  const links = walk(branch).filter(node => node.tag === "a").map(node => node.href);
  assert.deepEqual(links, ["https://guide.test/7", "/m/foryou?trial=NCT1", "/m/foryou?section=trials",
    "https://pmc.ncbi.nlm.nih.gov/articles/PMC5512835/"]);
});

test("a map without a condition draws the stations behind and next and its missing line", async t => {
  const bare = {...FULL, disease: null, now: null, early_signals: [], branches: [], missing: ["还缺你的病种记录。"],
    behind: FULL.behind.slice(0, 2), next: FULL.next.slice(1), start: [chat("chat:start:condition", "说说我的病情")]};
  const {nodes, requests} = mockPage(t, url => url === "/m/api/course-map/act"
    ? {ok: true, kind: "chat", message: "发到对话里了，回 SuperLine 看看。"} : bare);
  await import("../web/m/course.js?bare");
  await setImmediate();
  const kinds = nodes["#course-route"].children.map(node => node.className);
  assert.deepEqual(kinds, ["station past", "station past", "station next first", "station next"]);
  assert.match(nodes["#course-missing"].text, /还缺你的病种记录。/);
  // the way forward sits under the missing line: one button that opens the conversation about the condition
  const start = walk(nodes["#course-missing"]).find(node => node.tag === "button");
  assert.equal(start.textContent, "说说我的病情");
  await start.handlers.click();
  await setImmediate();
  assert.deepEqual(requests.at(-1), {url: "/m/api/course-map/act", body: {action: "chat:start:condition"}});
  assert.equal(nodes["#course-disease"].hidden, true);
  assert.doesNotMatch(nodes["#course-route"].text, /现在|如果/);
});

test("partial data shows what is missing where it belongs and keeps the rest", async t => {
  const partial = {
    ...FULL, behind: [], next: [], early_signals: [], missing: ["还缺当前治疗的开始日期。"],
    now: {...FULL.now, goal: [], state_share: null, marker: {...FULL.now.marker, curve: null, nadir: null}},
    branches: [{...FULL.branches[0], chances: [], guidelines: [], trials: null,
      missing: ["指南暂时查不到，过一会儿再看。", "试验暂时查不到，过一会儿再看。"]}],
  };
  const {nodes} = mockPage(t, () => partial);
  await import("../web/m/course.js?partial");
  await setImmediate();
  const route = nodes["#course-route"];
  assert.deepEqual(route.children.map(node => node.className), ["station now", "station branch"]);
  assert.match(nodes["#course-missing"].text, /还缺当前治疗的开始日期。/);
  assert.doesNotMatch(route.children[0].text, /参考模型的估计|照现在这样/);
  assert.match(route.children[1].text, /指南暂时查不到，过一会儿再看。[\s\S]*试验暂时查不到，过一会儿再看。/);
  assert.doesNotMatch(route.children[1].text, /指南里的做法|临床试验/);
});

test("an action posts its id, says what happened and a failed map offers a retry", async t => {
  let fail = false;
  const {nodes, requests} = mockPage(t, url => {
    if (url === "/m/api/course-map/act") return {ok: true, message: "提醒设好了：11 月 30 日 09:00。"};
    return fail ? {ok: false, error: {message: "路线图暂时打不开。"}} : FULL;
  });
  const module = await import("../web/m/course.js?act");
  await setImmediate();
  const station = nodes["#course-route"].children[8];
  const button = walk(station).find(node => node.tag === "button" && node.textContent === "到时提醒我");
  const pending = button.handlers.click();
  assert.equal(button.disabled, true);
  assert.equal(button.textContent, "正在设…");
  await pending;
  await setImmediate();
  assert.deepEqual(requests.at(-1), {url: "/m/api/course-map/act", body: {action: "remind:follow_up"}});
  assert.equal(nodes["#snackbar-text"].textContent, "提醒设好了：11 月 30 日 09:00。");
  assert.equal(nodes["#snackbar"].hidden, false);
  assert.equal(button.textContent, "提醒设好了");
  fail = true;
  await module.load();
  assert.equal(nodes["#course-route"].children.length, 0);
  assert.match(nodes["#course-status"].text, /路线图没打开[\s\S]*再试一次/);
});
