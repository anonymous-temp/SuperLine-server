import assert from "node:assert/strict";
import {setImmediate} from "node:timers/promises";
import test from "node:test";

class Element {
  children = [];
  textContent = "";
  handlers = {};
  classList = {toggle() {}};

  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  addEventListener(event, callback) { this.handlers[event] = callback; }
  setAttribute() {}

  get text() {
    return [this.textContent, ...this.children.map(child => child.text ?? String(child))].join(" ");
  }
}

test("trial cards show v2 matching results, progress or failure instead of old prescreening sections", async () => {
  const nodes = Object.fromEntries(["#status", "#news", "#trials", "#page-loading", "#feed-content",
    "#news-section", "#trials-section", "#detail-section"].map(id => [id, new Element()]));
  const match = [
    {status: "done", label: "不符合", count_text: "9 条里 2 条不符合", criteria: [
      {kind: "入选", text: "术后时间", verdict: "不符合", reason: "超过规定时间"},
      {kind: "入选", text: "检查结果", effect: "unknown", needs: "请补充检查结果"},
      {kind: "排除", text: "手术史", effect: "pass", reason: "没有相关手术史"},
    ]},
    {status: "running", label: "正在一条条核对"},
    {status: "failed", label: "这次没核对完", error: {message: "这次核对太久没结果，等会儿再试。"}},
  ];
  const trials = [...match, null].map((state, i) => ({
    title: `试验 ${i}`,
    match: state,
    fit_status: "uncertain",
    recruiting: "进行中",
  }));
  const original = {document: globalThis.document, fetch: globalThis.fetch};
  globalThis.document = {querySelector: id => nodes[id], createElement: () => new Element()};
  globalThis.fetch = async url => {
    assert.equal(url, "/m/api/foryou");
    return {ok: true, json: async () => ({trials})};
  };

  try {
    const {render} = await import("../web/m/foryou.js");
    await setImmediate();
    const [done, running, failed, suggested] = nodes["#trials"].children.map(card => card.text);
    assert.match(done, /试验 0[\s\S]*详情[\s\S]*整理给医生/);
    assert.match(running, /正在一条条核对/);
    assert.match(failed, /这次核对太久没结果/);
    for (const text of [done, running, failed, suggested]) {
      assert.doesNotMatch(text, /为什么可能适合|还不知道什么|下一步|最终能否参加由研究医生判断/);
    }
    assert.match(suggested, /试验 3[\s\S]*进行中/);

    render({news: [], news_timed_out: true});
    assert.match(nodes["#news"].text, /这次没查完，过一会儿再来看看。/);
    assert.doesNotMatch(nodes["#news"].text, /最近一个月没有跟你相关的新进展/);
    render({news: [{title: "新的研究"}], news_timed_out: true});
    assert.match(nodes["#news"].text, /新的研究[\s\S]*还没查完，过一会儿会多一些。/);
  } finally {
    Object.assign(globalThis, original);
  }
});
