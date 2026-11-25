import assert from "node:assert/strict";
import {setImmediate} from "node:timers/promises";
import test from "node:test";

class Element {
  children = [];
  textContent = "";
  hidden = false;
  handlers = {};
  dataset = {};

  addEventListener(event, callback) { this.handlers[event] = callback; }
  append(...children) {
    this.children.push(...children);
    for (const child of children) child.parent = this;
  }
  replaceChildren(...children) {
    this.children = [];
    this.append(...children);
  }
  remove() { this.parent.children = this.parent.children.filter(child => child !== this); }
  setAttribute() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
  focus() {}

  get text() { return [this.textContent, ...this.children.map(child => child.text)].join(" "); }
}

test("memory renders flat records, edits without a category and offers a six-second undo", async t => {
  const nodes = Object.fromEntries(["status", "page-loading", "memory-content", "memory-list",
    "memory-sheet", "snackbar", "snackbar-text", "memory-enabled"].map(id => ["#" + id, new Element()]));
  const list = nodes["#memory-list"];
  const sheet = nodes["#memory-sheet"];
  const snackbar = nodes["#snackbar"];
  snackbar.append(nodes["#snackbar-text"]);
  const original = {document: globalThis.document, fetch: globalThis.fetch,
    setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout};
  t.after(() => Object.assign(globalThis, original));
  globalThis.document = {querySelector: selector => nodes[selector], createElement: () => new Element(), createElementNS: () => new Element()};
  const timers = new Map();
  let timerId = 0;
  globalThis.setTimeout = (callback, delay) => {
    timers.set(++timerId, {callback, delay});
    return timerId;
  };
  globalThis.clearTimeout = id => timers.delete(id);

  const line = {line_id: "mem:legacy~clause", text: "喜欢听戏", date: "2026-11-23",
    said: "you", original: "我喜欢听戏"};
  const pending = {line_id: "mem:pending", text: "喜欢喝温水", pending: true};
  let items = [line, pending];
  let first = true;
  let failed = false;
  const writes = [];
  globalThis.fetch = async (url, init) => {
    if (init.method === "POST") {
      const body = JSON.parse(init.body);
      writes.push([url, body]);
      if (url.endsWith("/edit")) line.text = body.text;
      if (url.endsWith("/forget")) items = [pending];
      if (url.endsWith("/restore")) items = [line, pending];
      return {ok: true, json: async () => ({result: {line_id: line.line_id, restorable: true}})};
    }
    if (failed) return {ok: false, json: async () => ({})};
    const syncing = first;
    first = false;
    return {ok: true, json: async () => ({items, syncing, memory_enabled: true})};
  };

  const page = await import("../web/m/memory.js");
  await setImmediate();
  const rows = () => (function walk(node) { return node.children.flatMap(child => typeof child === "object" ? [child, ...walk(child)] : []); })(list)
    .filter(node => node.dataset?.lineId);
  assert.match(list.text, /其他.*喜欢听戏.*喜欢喝温水.*刚记下/);
  assert.equal(rows()[1].handlers.click, undefined);
  assert.equal(nodes["#status"].children.length, 0);

  rows()[0].handlers.click();
  assert.match(sheet.text, /“我喜欢听戏”.*改一改.*忘掉.*取消/);
  sheet.children[2].handlers.click();
  const form = sheet.children[1];
  assert.equal(form.children[0].value, "喜欢听戏");
  form.children[0].value = "周末听戏";
  await form.handlers.submit({preventDefault() {}});
  assert.match(list.text, /周末听戏/);

  rows()[0].handlers.click();
  await sheet.children[3].handlers.click();
  assert.doesNotMatch(list.text, /周末听戏/);
  assert.match(snackbar.text, /已忘掉 ·.*撤销/);
  assert.ok([...timers.values()].some(timer => timer.delay === 6000));
  await snackbar.children[1].handlers.click();
  assert.match(list.text, /周末听戏/);
  assert.deepEqual(writes, [
    ["/m/api/memory/edit", {line_id: line.line_id, text: "周末听戏"}],
    ["/m/api/memory/forget", {line_id: line.line_id}],
    ["/m/api/memory/restore", {line_id: line.line_id}],
  ]);

  failed = true;
  await page.load();
  assert.match(list.text, /周末听戏/);
  assert.match(nodes["#status"].text, /这页没打开.*再试一次/);
  failed = false;
  await nodes["#status"].children[0].children[2].handlers.click();
  assert.equal(nodes["#status"].children.length, 0);
});
