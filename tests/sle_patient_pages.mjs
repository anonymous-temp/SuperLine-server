import assert from "node:assert/strict";
import {setImmediate} from "node:timers/promises";
import test from "node:test";

class Element {
  children = [];
  textContent = "";
  attributes = {};
  dataset = {};
  handlers = {};
  classList = {toggle() {}};
  draws = 0;

  constructor(tag) { this.tag = tag; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; this.draws++; }
  setAttribute(key, value) { this.attributes[key] = value; }
  addEventListener(event, callback) { this.handlers[event] = callback; }
  closest() { return this.parentElement ??= new Element("section"); }
  querySelector(selector) { return this.children.find(node => node.attributes?.id === selector.slice(1)); }

  get text() {
    return [this.textContent, ...this.children.map(child => child.text ?? String(child))].join(" ");
  }
}

function mockPage(t, ids) {
  const nodes = Object.fromEntries(ids.map(id => [id, new Element(id)]));
  const original = {document: globalThis.document, fetch: globalThis.fetch, requestAnimationFrame: globalThis.requestAnimationFrame};
  globalThis.document = {
    querySelector: id => nodes[id], createElement: tag => new Element(tag), createElementNS: (_, tag) => new Element(tag),
  };
  t.after(() => Object.assign(globalThis, original));
  return nodes;
}

const json = data => ({ok: true, json: async () => data});

test("a trial opens its detail with blocking and missing information", async t => {
  const nodes = mockPage(t, ["#status", "#news", "#trials", "#page-loading", "#feed-content", "#news-section", "#trials-section", "#detail-section"]);
  globalThis.fetch = async () => json({trials: [
    {trial_id: "NCT1", title: "试验一", recruiting: "正在招人", match: {status: "done", label: "不符合", count_text: "9 条里 2 条不符合",
      criteria: [
        {kind: "inclusion", text: "术后时间", effect: "blocks", reason: "超过规定时间"},
        {kind: "exclusion", text: "目前有感染", effect: "blocks", reason: "目前有感染"},
      ], open_questions: ["病理报告", "检查日期"]},
      visual: {counts: {pass: 0, unknown: 2, blocks: 2}, checked: true, missing: ["病理报告", "检查日期"], criteria: [
        {kind: "inclusion", text: "术后时间", effect: "blocks", reason: "超过规定时间"},
        {kind: "exclusion", text: "目前有感染", effect: "blocks", reason: "目前有感染"}]}},
  ]});
  const module = await import("../web/m/foryou.js?sle-trial");
  await setImmediate();
  const [card] = nodes["#trials"].children;
  assert.match(card.text, /试验一[\s\S]*符合 0[\s\S]*不符合 2[\s\S]*病理报告/);
  const detail = module.trialDetail({trial_id: "NCT1", title: "试验一", visual: {counts: {pass: 0, unknown: 2, blocks: 2}, missing: ["病理报告", "检查日期"], criteria: [
    {kind: "inclusion", text: "术后时间", effect: "blocks", reason: "超过规定时间"},
    {kind: "exclusion", text: "目前有感染", effect: "blocks", reason: "目前有感染"}]}});
  assert.match(detail.text, /术后时间[\s\S]*超过规定时间[\s\S]*目前有感染/);
  assert.match(detail.text, /还缺什么[\s\S]*病理报告[\s\S]*检查日期/);
});

test("trajectory draws recorded series, tasks and peers and leaves the forecast to the course map", async t => {
  const nodes = mockPage(t, ["#status", "#recovery-chart", "#peers-text", "#peers-chart", "#tasks", "#labs", "#page-loading",
    "#trajectory-content", "#peers-status", "#trend-select", "#trend-choice", "#recovery-title"]);
  const peers = Promise.withResolvers();
  const requests = [];
  globalThis.fetch = async url => {
    requests.push(url);
    if (url === "/m/api/trajectory?include_peers=0") {
      return json({history: [{value: 2}], disease: {outcome: {zh: "随访指标", unit: "片"}, horizon: {default: 16}},
        lab_trends: [{point: "x_cea", label: "CEA", unit: "ng/mL", history: [{value: 4.6}, {value: 7.9}]}],
        tasks: [{id: "booking:B", kind: "lab", label: "抽血", date: "2026-11-19"}],
        labs: [{detail: "癌胚抗原 7.9 ↑", date: "2026-11-18", reference: "ng/mL · 参考 0–5"},
          {detail: "血红蛋白 128", date: "2026-11-18", reference: "g/L · ↓（报告标注）"}]});
    }
    if (url === "/m/api/trajectory/peers") return peers.promise;
    throw new Error(`Unexpected request ${url}`);
  };
  await import("../web/m/trajectory.js");
  await setImmediate();
  const chart = nodes["#recovery-chart"];
  assert.deepEqual(requests, ["/m/api/trajectory?include_peers=0", "/m/api/trajectory/peers"]);
  assert.equal(chart.children.filter(node => node.tag === "circle").length, 2);
  assert.match(chart.text, /最近记录/);
  assert.doesNotMatch(chart.text, /往后/);
  assert.equal(nodes["#recovery-title"].textContent, "CEA · ng/mL");
  assert.match(nodes["#tasks"].text, /抽血/);
  assert.match(nodes["#labs"].text, /7.9 ↑[\s\S]*0–5/);
  assert.match(nodes["#labs"].text, /128[\s\S]*↓（报告标注）/);
  peers.resolve(json({ok: true, peers: {text: "模型参考组中的位置", position: {percentile: 75}}}));
  await setImmediate();
  assert.match(nodes["#peers-text"].text, /模型参考组中的位置/);
  assert.ok(!requests.some(url => url.startsWith("/m/api/forecast")));
});

test("trajectory draws any recorded lab series without a forecast spec", async t => {
  const nodes = mockPage(t, ["#status", "#recovery-chart", "#peers-chart", "#tasks", "#labs", "#page-loading",
    "#trajectory-content", "#trend-select", "#trend-choice", "#recovery-title"]);
  const requests = [];
  globalThis.fetch = async url => {
    requests.push(url);
    return json({disease: null, lab_trends: [
      {point: "x_glucose", label: "血糖", unit: "mmol/L", history: [{value: 5.7}, {value: 6.1}]},
      {point: "x_cea", label: "CEA", unit: "ng/mL", history: [{value: 4.6}, {value: 7.9}]},
    ]});
  };
  await import("../web/m/trajectory.js?lab-only");
  await setImmediate();
  const chart = nodes["#recovery-chart"];
  assert.equal(chart.closest().hidden, false);
  assert.equal(chart.children.filter(node => node.tag === "circle").length, 2);
  assert.equal(nodes["#recovery-title"].textContent, "血糖 · mmol/L");
  nodes["#trend-select"].value = "x_cea";
  nodes["#trend-select"].onchange();
  assert.equal(nodes["#recovery-title"].textContent, "CEA · ng/mL");
  assert.deepEqual(requests, ["/m/api/trajectory?include_peers=0"]);
});
