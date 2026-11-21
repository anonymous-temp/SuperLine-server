import assert from "node:assert/strict";
import { setImmediate } from "node:timers/promises";
import test from "node:test";

class Element {
  children = [];
  textContent = "";
  hidden = false;
  handlers = {};
  classList = { toggle: (_, enabled) => { this.error = enabled; } };

  addEventListener(event, callback) { this.handlers[event] = callback; }
  append(...children) { this.children.push(...children); }
  querySelector() { return null; }
  replaceChildren() { this.children = []; }
  setAttribute() {}

  get text() { return [this.textContent, ...this.children.map(child => child.text)].join(" "); }
}

test("memory page renders the local list, refreshes after sync and keeps records on failure", async () => {
  const nodes = new Map(["status", "sync-status", "memory-groups", "forgotten", "remember-form"]
    .map(id => ["#" + id, new Element()]));
  const response = (text, extra) => ({
    groups: { about: [text], habit: [{
      line_id: "mem:habits", category: "habit",
      text: "- 喜欢听京剧。 - 周末喜欢去公园走走。\n每天散步一会儿。\n- 喜欢喝温水。",
    }], doing: [] },
    forgotten: [],
    ...extra,
  });
  const line = (id, text) => ({ line_id: id, text, category: "about", source: { text } });
  const local = line("mem:local", "喜欢听戏");
  const cloud = line("mem:cloud", "喜欢散步");
  const status = nodes.get("#sync-status");
  const content = nodes.get("#memory-groups");
  const payloads = [
    response(local, { syncing: true }),
    ...Array.from({length: 4}, () => response(local, { syncing: true })),
    response(cloud, { syncing: false }),
    response(cloud, { syncing: false }),
    response(cloud, { syncing: true }),
    response(cloud, { syncing: false, error: { message: "云端暂时没连上，先显示本机记录" } }),
  ];
  const urls = ["/m/api/memory", ...Array(5).fill("/m/api/memory?poll=1"),
    "/m/api/memory", "/m/api/memory", "/m/api/memory?poll=1"];
  const original = { document: globalThis.document, fetch: globalThis.fetch,
    setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout };
  let poll = null;
  const mutations = [];
  globalThis.document = { querySelector: selector => nodes.get(selector), createElement: () => new Element() };
  globalThis.fetch = async (url, init) => {
    if (init.method === "POST") {
      mutations.push([url, JSON.parse(init.body)]);
      return {ok: true, json: async () => ({ok: true})};
    }
    assert.equal(url, urls.shift());
    assert.ok(payloads.length, "unexpected network request");
    return { ok: true, json: async () => payloads.shift() };
  };
  globalThis.setTimeout = (callback, delay) => {
    assert.equal(delay, 2500);
    poll = callback;
  };
  globalThis.clearTimeout = () => { poll = null; };

  try {
    await import("../web/m/memory.js");
    await setImmediate();
    assert.match(content.text, /喜欢听戏/);
    const habits = content.children[1].children[1];
    assert.deepEqual(habits.children.filter(el => el.className === "memory-text").map(el => el.textContent),
      ["喜欢听京剧。", "周末喜欢去公园走走。", "每天散步一会儿。", "喜欢喝温水。"]);
    assert.equal(habits.children.find(el => el.className === "edit-form").children[0].children[0].value,
      "- 喜欢听京剧。 - 周末喜欢去公园走走。\n每天散步一会儿。\n- 喜欢喝温水。");
    assert.equal(habits.children.filter(el => el.className === "card-actions").length, 1);
    assert.equal(status.textContent, "正在和云端同步");
    for (let elapsed = 2500; elapsed <= 10000; elapsed += 2500) {
      await poll();
      assert.match(content.text, /喜欢听戏/);
      assert.equal(status.textContent, "正在和云端同步");
      assert.equal(status.error, false);
    }
    await poll();
    assert.match(content.text, /喜欢散步/);
    assert.doesNotMatch(content.text, /喜欢听戏/);
    assert.equal(status.hidden, true);
    assert.equal(poll, null);

    // Reopening runs the page's regular initial load after the previous snapshot.
    await import("../web/m/memory.js?reopened");
    await setImmediate();
    assert.match(content.text, /喜欢散步/);
    assert.equal(poll, null);
    assert.equal(status.hidden, true);

    await import("../web/m/memory.js?expired");
    await setImmediate();
    assert.equal(status.textContent, "正在和云端同步");
    await poll();
    assert.match(content.text, /喜欢散步/);
    assert.equal(status.textContent, "云端暂时没连上，先显示本机记录");
    assert.equal(status.error, true);
    assert.deepEqual(urls, []);
    assert.equal(poll, null);

    const record = content.children[1].children[1];
    const form = record.children.find(el => el.className === "edit-form");
    form.children[0].children[0].value = "周末去公园。";
    form.children[1].children[0].value = "habit";
    urls.push("/m/api/memory", "/m/api/memory");
    payloads.push(response(cloud, {syncing: false}), response(cloud, {syncing: false}));
    await form.handlers.submit({preventDefault() {}});
    const forget = record.children.find(el => el.className === "card-actions").children[1];
    await forget.handlers.click();
    assert.deepEqual(mutations, [
      ["/m/api/memory/edit", {line_id: "mem:habits", text: "周末去公园。", category: "habit", source_text: "周末去公园。"}],
      ["/m/api/memory/forget", {line_id: "mem:habits"}],
    ]);
  } finally {
    Object.assign(globalThis, original);
  }
});
