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

test("trajectory draws history before either stream or peers and draws only the median and interquartile band", async t => {
  const nodes = mockPage(t, ["#status", "#forecast-status", "#recovery-chart", "#forecast-summary", "#peers-text", "#peers-chart", "#tasks", "#labs", "#page-loading", "#trajectory-content", "#peers-status",
    "#trend-select", "#trend-choice", "#recovery-title", ".legend .current", ".legend .training"]);
  nodes[".legend .current"].parentElement = new Element("span");
  nodes[".legend .training"].parentElement = {lastChild: {textContent: ""}};
  const peers = Promise.withResolvers();
  const streams = new Map();
  const requests = [];
  globalThis.fetch = async url => {
    requests.push(url);
    if (url === "/m/api/trajectory?include_peers=0") {
      return json({history: [{value: 2}], disease: {outcome: {zh: "随访指标", unit: "片"}, horizon: {default: 16},
        forks: [{zh: "训练情景"}]},
        tasks: [{id: "booking:B", kind: "lab", label: "抽血", date: "2026-11-19"}],
        labs: [{detail: "癌胚抗原 7.9 ↑", date: "2026-11-18", reference: "ng/mL · 参考 0–5"},
          {detail: "血红蛋白 128", date: "2026-11-18", reference: "g/L · ↓（报告标注）"}]});
    }
    if (url === "/m/api/trajectory/peers") return peers.promise;
    if (url.startsWith("/m/api/forecast?")) {
      const scenario = new URL(url, "http://test").searchParams.get("scenario");
      return {ok: true, body: new ReadableStream({start: controller => streams.set(scenario, controller)})};
    }
    throw new Error(`Unexpected request ${url}`);
  };
  await import("../web/m/trajectory.js");
  await setImmediate();
  const chart = nodes["#recovery-chart"];
  assert.equal(requests[0], "/m/api/trajectory?include_peers=0");
  assert.equal(streams.size, 2);
  assert.equal(chart.draws, 1);
  assert.match(chart.text, /最近记录/);
  assert.ok(chart.children.some(node => node.tag === "circle"));
  assert.match(nodes["#tasks"].text, /抽血/);
  assert.match(nodes["#labs"].text, /7.9 ↑[\s\S]*0–5/);
  assert.match(nodes["#labs"].text, /128[\s\S]*↓（报告标注）/);
  assert.equal(nodes["#peers-chart"].draws, 1);

  const encoder = new TextEncoder();
  for (const stream of streams.values()) {
    for (let i = 0; i < 3; i++) stream.enqueue(encoder.encode('{"type":"paths","paths":[[2,1.8]]}\n'));
  }
  await setImmediate();
  assert.equal(chart.draws, 1);
  assert.match(nodes["#forecast-status"].text, /正在算/);
  assert.equal(chart.children.find(node => node.tag === "g").children.length, 0);

  peers.resolve(json({ok: true, peers: {text: "模型参考组中的位置", position: {percentile: 75}}}));
  for (const stream of streams.values()) {
    stream.enqueue(encoder.encode('{"type":"summary","quantiles":{"p25":[2,1],"p50":[2,1.5],"p75":[2,2]},"goal":{"headline":{"text":"约第 9 周做到"}}}\n{"type":"end"}\n'));
    stream.close();
  }
  await setImmediate();
  assert.equal(chart.draws, 2);
  const paths = chart.children.find(node => node.tag === "g").children;
  assert.equal(paths.filter(node => node.tag === "polygon").length, 2);
  assert.equal(paths.filter(node => node.tag === "path").length, 2);
  assert.match(chart.text, /往后 26 周/);
  assert.match(nodes["#forecast-summary"].text, /约第 9 周做到/);
  assert.equal(nodes["#forecast-status"].textContent, "");
  assert.equal(nodes["#forecast-status"].children.length, 0);
  assert.match(nodes["#peers-text"].text, /模型参考组中的位置/);
});

test("trajectory draws any recorded lab series without a forecast spec", async t => {
  const nodes = mockPage(t, ["#status", "#forecast-status", "#recovery-chart", "#forecast-summary", "#peers-chart",
    "#tasks", "#labs", "#page-loading", "#trajectory-content", "#trend-select", "#trend-choice",
    "#recovery-title", ".legend .current", ".legend .training"]);
  nodes[".legend .current"].parentElement = new Element("span");
  nodes[".legend .training"].parentElement = new Element("span");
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
  assert.equal(nodes["#forecast-status"].hidden, true);
  assert.deepEqual(requests, ["/m/api/trajectory?include_peers=0"]);
});
