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
  replaceChildren() { this.children = []; this.draws++; }
  setAttribute(key, value) { this.attributes[key] = value; }
  addEventListener(event, callback) { this.handlers[event] = callback; }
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

test("trial cards render blocking and missing information in the professional details", async t => {
  const nodes = mockPage(t, ["#status", "#news", "#trials"]);
  globalThis.fetch = async () => json({trials: [
    {title: "试验一", plain: "这项试验有两项阻碍。", match: {status: "done", label: "不符合", count_text: "9 条里 2 条不符合",
      criteria: [
        {kind: "inclusion", text: "术后时间", verdict: "not-satisfied", reason: "超过规定时间"},
        {kind: "exclusion", text: "目前有感染", verdict: "satisfied", reason: "目前有感染"},
      ], open_questions: ["病理报告", "检查日期"]}},
    {title: "试验二", plain: "初筛可能符合。", match: {status: "done", label: "符合", criteria: [
      {kind: "inclusion", text: "术后时间", verdict: "satisfied", reason: "在方案范围内"},
    ], open_questions: []}},
  ]});
  await import("../web/m/foryou.js");
  await setImmediate();
  const [blocked, clear] = nodes["#trials"].children;
  assert.match(blocked.text, /不符合.*术后时间.*超过规定时间.*有排除情况.*目前有感染/);
  assert.match(blocked.text, /还缺什么：病理报告；检查日期/);
  assert.ok(blocked.children.some(node => node.tag === "details"));
  assert.match(clear.text, /可能符合.*术后时间.*在方案范围内/);
  assert.doesNotMatch(clear.text, /还缺什么：/);
});

test("trajectory draws history before either stream or the peers response and coalesces stream redraws", async t => {
  const nodes = mockPage(t, ["#status", "#forecast-status", "#recovery-chart", "#forecast-summary", "#peers-text", "#peers-chart", "#tasks"]);
  const frames = [];
  globalThis.requestAnimationFrame = callback => frames.push(callback);
  const peers = Promise.withResolvers();
  const streams = new Map();
  const requests = [];
  globalThis.fetch = async url => {
    requests.push(url);
    if (url === "/m/api/trajectory?include_peers=0") {
      return json({history: [{value: 2}], tasks: [{label: "抽血", date: "2026-11-19"}]});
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
  assert.match(chart.text, /过去 31 天/);
  assert.ok(chart.children.some(node => node.tag === "circle"));
  assert.match(nodes["#tasks"].text, /抽血/);
  assert.equal(nodes["#peers-chart"].draws, 0);

  const encoder = new TextEncoder();
  for (const stream of streams.values()) {
    for (let i = 0; i < 3; i++) stream.enqueue(encoder.encode('{"type":"paths","paths":[[2,1.8]]}\n'));
  }
  await setImmediate();
  assert.equal(chart.draws, 1);
  assert.equal(frames.length, 1);
  frames.shift()();
  assert.equal(chart.draws, 2);
  assert.match(chart.text, /往后 26 周/);
  assert.match(nodes["#forecast-status"].text, /已收到 6 条/);

  peers.resolve(json({peers: {text: "估计位置", position: {percentile: 75}}}));
  for (const stream of streams.values()) {
    stream.enqueue(encoder.encode('{"type":"summary","goal":{"weeks_to_goal":{"median":9}}}\n{"type":"end"}\n'));
    stream.close();
  }
  await setImmediate();
  assert.equal(frames.length, 1);
  frames.shift()();
  assert.equal(chart.draws, 3);
  assert.match(nodes["#forecast-summary"].text, /估计约 9 周后/);
  assert.equal(nodes["#forecast-status"].textContent, "");
  assert.equal(nodes["#forecast-status"].hidden, true);
  assert.match(nodes["#peers-text"].text, /估计位置/);
});
