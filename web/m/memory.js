import {day, element, getJSON, postJSON, showStatus} from "./api.js?v=4&r=10";

const status = document.querySelector("#status");
const syncStatus = document.querySelector("#sync-status");
const groupsNode = document.querySelector("#memory-groups");
const forgottenNode = document.querySelector("#forgotten");
const rememberForm = document.querySelector("#remember-form");
const labels = {about: "关于我", habit: "我的习惯", doing: "我在办的事"};
let timer;
let latestLoad = 0;
let rendered;
let pendingPolls = 0;

function feedback(message, isError = false) {
  showStatus(status, message, isError);
  status.hidden = false;
}

function actionButton(text, className, action) {
  const button = element("button", text, className);
  button.type = "button";
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await action();
      await load(true);
    } catch (error) {
      feedback(error.message || "现在取不到记忆服务。", true);
    } finally {
      button.disabled = false;
    }
  });
  return button;
}

function editForm(line) {
  const form = element("form", "", "edit-form");
  form.hidden = true;
  const textLabel = element("label", "改成");
  const textarea = element("textarea");
  textarea.value = line.text;
  textarea.maxLength = 200;
  textarea.required = true;
  textarea.setAttribute("aria-label", "修改后的记忆内容");
  textLabel.append(textarea);
  const categoryLabel = element("label", "放在哪一组");
  const select = element("select");
  select.setAttribute("aria-label", "修改后的记忆分组");
  for (const [value, label] of Object.entries(labels)) {
    const option = element("option", label);
    option.value = value;
    option.selected = line.category === value;
    select.append(option);
  }
  categoryLabel.append(select);
  const actions = element("div", "", "card-actions");
  const save = element("button", "保存修改", "primary");
  save.type = "submit";
  const cancel = element("button", "取消", "secondary");
  cancel.type = "button";
  cancel.addEventListener("click", () => {
    form.hidden = true;
    load();
  });
  actions.append(save, cancel);
  form.append(textLabel, categoryLabel, actions);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    save.disabled = true;
    try {
      await postJSON("/m/api/memory/edit", {
        line_id: line.line_id,
        text: textarea.value,
        category: select.value,
        source_text: textarea.value,
      });
      feedback("已保存修改。");
      await load(true);
    } catch (error) {
      feedback(error.message || "修改没有完成，请稍后再试。", true);
    } finally {
      save.disabled = false;
    }
  });
  return form;
}

function memoryLine(line, forgotten = false) {
  const article = element("article", "", `memory-line${forgotten ? " forgotten" : ""}`);
  const paragraphs = line.category === "habit"
    ? line.text.trim().split(/\r?\n/).flatMap(text => {
      const trimmed = text.trim();
      return trimmed.startsWith("- ") ? trimmed.split(/\s+(?=-\s)/) : [trimmed];
    }).map(text => text.replace(/^-\s+/, "")).filter(Boolean)
    : [line.text];
  for (const text of paragraphs) article.append(element("p", text, "memory-text"));
  const sourceDate = line.source?.date || line.created_at;
  article.append(element("p", `${day(sourceDate)} · 来自这句话`, "provenance"));
  article.append(element("p", line.source?.text ? `“${line.source.text}”` : "原话现在取不到。", "provenance"));
  if (line.pending) {
    article.append(element("p", "正在记", "quiet"));
    return article;
  }
  if (forgotten) {
    if (!line.restorable) return article;
    const actions = element("div", "", "card-actions");
    actions.append(actionButton("恢复", "primary", async () => {
      const result = await postJSON("/m/api/memory/restore", {line_id: line.line_id});
      if (!result.ok) throw new Error("恢复没有完成。");
      feedback("已恢复这条记忆。");
    }));
    article.append(actions);
    return article;
  }
  const form = editForm(line);
  const actions = element("div", "", "card-actions");
  const edit = element("button", "修改", "secondary");
  edit.type = "button";
  edit.addEventListener("click", () => {
    form.hidden = !form.hidden;
    if (!form.hidden) form.querySelector("textarea").focus();
    else load();
  });
  actions.append(edit, actionButton("忘掉这条", "danger", async () => {
    const result = await postJSON("/m/api/memory/forget", {line_id: line.line_id});
    if (!result.ok) throw new Error("忘掉没有完成。");
    feedback("已忘掉。下面可以恢复。");
  }));
  article.append(actions, form);
  return article;
}

function render(data) {
  groupsNode.replaceChildren();
  for (const [category, label] of Object.entries(labels)) {
    const section = element("section", "", "card");
    section.setAttribute("aria-labelledby", `group-${category}`);
    const heading = element("h2", label);
    heading.id = `group-${category}`;
    section.append(heading);
    const lines = data.groups?.[category] || [];
    if (!lines.length && !data.syncing) section.append(element("p", "这一组现在没有记住的事。", "empty"));
    for (const line of lines) section.append(memoryLine(line));
    groupsNode.append(section);
  }
  forgottenNode.replaceChildren();
  const forgotten = data.forgotten || [];
  if (!forgotten.length && !data.syncing) forgottenNode.append(element("p", "没有已忘掉的内容。", "empty"));
  for (const line of forgotten) forgottenNode.append(memoryLine(line, true));
}

async function load(afterAction = false, poll = null) {
  clearTimeout(timer);
  const current = ++latestLoad;
  if (afterAction) pendingPolls = 0;
  try {
    const data = await getJSON(poll ? `/m/api/memory?poll=${poll}` : "/m/api/memory");
    if (latestLoad !== current) return;
    const snapshot = JSON.stringify([data.groups, data.forgotten, Boolean(data.syncing)]);
    if (snapshot !== rendered && (afterAction || !groupsNode.querySelector(".edit-form:not([hidden])"))) {
      render(data);
      rendered = snapshot;
    }
    const message = data.error?.message || (data.syncing ? "正在和云端同步" : "");
    showStatus(syncStatus, message, Boolean(data.error));
    syncStatus.hidden = !message;
    const hasPending = Object.values(data.groups).some(lines => lines.some(line => line.pending));
    if (!data.error && data.syncing) {
      timer = setTimeout(() => load(false, "1"), 2500);
    } else if (!data.error && hasPending && pendingPolls++ < 12) {
      timer = setTimeout(() => load(false, "pending"), 2500);
    }
  } catch (error) {
    if (latestLoad !== current) return;
    showStatus(syncStatus, rendered === undefined ? error.message || "现在取不到记忆内容。"
      : "云端暂时没连上，先显示本机记录", true);
    syncStatus.hidden = false;
  }
}

rememberForm.addEventListener("submit", async event => {
  event.preventDefault();
  const submit = rememberForm.querySelector("button");
  submit.disabled = true;
  try {
    const {text, category} = rememberForm.elements;
    await postJSON("/m/api/memory/remember", {text: text.value.trim(), category: category.value});
    rememberForm.reset();
    document.querySelector("#remember-panel").open = false;
    feedback("已记下。");
    await load(true);
  } catch (error) {
    feedback(error.message || "没有记下，请稍后再试。", true);
  } finally {
    submit.disabled = false;
  }
});

load();
