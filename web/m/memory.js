import {actionSheet, day, element, getJSON, postJSON, retryCard} from "./api.js?v=5";

const status = document.querySelector("#status");
const progress = document.querySelector("#page-loading");
const content = document.querySelector("#memory-content");
const list = document.querySelector("#memory-list");
const sheet = document.querySelector("#memory-sheet");
const bar = document.querySelector("#snackbar");
const notice = document.querySelector("#snackbar-text");
const toggle = document.querySelector("#memory-enabled");
let noticeTimer;
let pollTimer;
let generation = 0;
let latest = [];
let undoButton;

function toast(message, duration = 2000, restore) {
  clearTimeout(noticeTimer);
  undoButton?.remove();
  undoButton = null;
  notice.textContent = message;
  bar.hidden = false;
  if (restore) {
    undoButton = element("button", "撤销");
    undoButton.type = "button";
    undoButton.addEventListener("click", () => restore(undoButton));
    bar.append(undoButton);
  }
  noticeTimer = setTimeout(() => {
    bar.hidden = true;
    undoButton?.remove();
    undoButton = null;
  }, duration);
}

function button(label, handler, style = "") {
  const action = element("button", label, style);
  action.type = "button";
  action.addEventListener("click", handler);
  return action;
}

function itemHeading(item) {
  const caption = element("div", "", "sheet-caption");
  caption.append(element("p", item.text));
  if (item.original) caption.append(element("p", `“${item.original}”`, "original-quote"));
  return caption;
}

function edit(item) {
  const form = element("form", "", "sheet-form");
  const input = element("textarea");
  input.value = item.text;
  input.maxLength = 200;
  input.required = true;
  input.setAttribute("aria-label", "改成什么");
  const error = element("p", "", "quiet");
  error.setAttribute("role", "status");
  const actions = element("div", "", "card-actions");
  const save = element("button", "保存", "primary");
  save.type = "submit";
  actions.append(button("取消", () => sheet.close(), "secondary"), save);
  form.append(input, error, actions);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (save.disabled) return;
    save.disabled = true;
    try {
      await postJSON("/m/api/memory/edit", {line_id: item.line_id, text: input.value});
      sheet.close();
      await load({background: true});
      toast("改好了");
    } catch (failure) {
      error.textContent = failure.message || "没改成，等会儿再试。";
    } finally {
      save.disabled = false;
    }
  });
  actionSheet(sheet, form);
  input.focus();
}

async function forget(item, control) {
  control.disabled = true;
  try {
    const {result} = await postJSON("/m/api/memory/forget", {line_id: item.line_id});
    sheet.close();
    const row = [...list.children].find(node => node.dataset.lineId === item.line_id);
    const animation = row?.animate?.([{opacity: 1}, {opacity: 0}], {
      duration: matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 200,
    });
    if (animation) await animation.finished;
    latest = latest.filter(line => line.line_id !== item.line_id);
    render(latest);
    const restore = async undo => {
      clearTimeout(noticeTimer);
      undo.disabled = true;
      try {
        await postJSON("/m/api/memory/restore", {line_id: result.line_id});
        await load({background: true});
        toast("恢复了");
      } catch {
        toast("没恢复成，再点一次。", 6000, restore);
      }
    };
    const undo = result.restorable && result.line_id ? restore : null;
    toast(undo ? "已忘掉 ·" : "已忘掉", 6000, undo);
    void load({background: true});
  } catch {
    toast("没忘掉，再点一次。");
  } finally {
    control.disabled = false;
  }
}

function openItem(item) {
  const forgetAction = button("忘掉", () => forget(item, forgetAction), "sheet-action danger");
  actionSheet(sheet, itemHeading(item), button("改一改", () => edit(item), "sheet-action"),
    forgetAction, button("取消", () => sheet.close(), "sheet-action cancel"));
}

function render(items) {
  list.replaceChildren();
  if (!items.length) {
    list.append(element("p", "还没记下什么。跟小茵聊天时，她会记住要紧的事。", "empty"));
    return;
  }
  for (const item of items) {
    const row = item.pending ? element("div", "", "row") : button("", () => openItem(item), "row row-button");
    row.dataset.lineId = item.line_id;
    const body = element("div", "", "row-text");
    const date = item.date ? `${day(item.date)} · ` : "";
    const subtitle = item.pending ? "刚记下" : date + (item.said === "you" ? "你说的" : "聊天时记下");
    body.append(element("div", item.text, "row-title clamp-two"), element("div", subtitle, "row-sub"));
    row.append(body);
    if (!item.pending) row.append(element("i", "", "chevron"));
    list.append(row);
  }
}

export async function load({background = false, pending = false} = {}) {
  clearTimeout(pollTimer);
  const current = ++generation;
  if (!background) {
    progress.hidden = false;
    status.replaceChildren();
  }
  try {
    const data = await getJSON(`/m/api/memory${background ? (pending ? "?poll=pending" : "?poll=1") : ""}`);
    if (current !== generation) return;
    if (data.error && !data.items?.length) throw new Error();
    latest = data.items || [];
    if (!toggle.disabled) toggle.checked = data.memory_enabled !== false;
    if (data.syncing && !latest.length && content.hidden) {
      pollTimer = setTimeout(() => load({background: true}), 500);
      return;
    }
    status.replaceChildren();
    render(latest);
    content.hidden = false;
    progress.hidden = true;
    if (data.syncing || latest.some(item => item.pending)) {
      pollTimer = setTimeout(() => load({background: true, pending: true}), 5000);
    }
  } catch {
    if (current !== generation) return;
    progress.hidden = true;
    retryCard(status, () => load());
  }
}

toggle.addEventListener("change", async () => {
  const enabled = toggle.checked;
  toggle.disabled = true;
  try {
    await postJSON("/m/api/memory/use", {enabled});
  } catch {
    toggle.checked = !enabled;
    toast("没改成，再点一次。");
  } finally {
    toggle.disabled = false;
  }
});

load();
