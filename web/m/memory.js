import {day, element, getJSON, postJSON, showStatus} from "./api.js";

const status = document.querySelector("#status");
const groupsNode = document.querySelector("#memory-groups");
const forgottenNode = document.querySelector("#forgotten");
const labels = {about: "关于我", habit: "我的习惯", doing: "我在办的事"};

function actionButton(text, className, action) {
  const button = element("button", text, className);
  button.type = "button";
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await action();
      await load();
    } catch (error) {
      showStatus(status, error.message || "现在取不到记忆服务。", true);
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
  cancel.addEventListener("click", () => { form.hidden = true; });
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
      showStatus(status, "已修改：旧内容已忘掉，新内容已记住。");
      await load();
    } catch (error) {
      showStatus(status, error.message || "修改没有完成，请稍后再试。", true);
      save.disabled = false;
    }
  });
  return form;
}

function memoryLine(line, forgotten = false) {
  const article = element("article", "", `memory-line${forgotten ? " forgotten" : ""}`);
  article.append(element("p", line.text, "memory-text"));
  const sourceDate = line.source?.date || line.created_at;
  article.append(element("p", `${day(sourceDate)} · 来自这句话`, "provenance"));
  article.append(element("p", line.source?.text ? `“${line.source.text}”` : "原话现在取不到。", "provenance"));
  if (forgotten) {
    article.append(element("p", "已忘掉 · 恢复", "quiet"));
    const actions = element("div", "", "card-actions");
    actions.append(actionButton("恢复", "primary", async () => {
      const result = await postJSON("/m/api/memory/restore", {line_id: line.line_id});
      if (!result.ok) throw new Error("恢复没有完成。");
      showStatus(status, "已恢复这条记忆。");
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
  });
  actions.append(edit, actionButton("忘掉这条", "danger", async () => {
    const result = await postJSON("/m/api/memory/forget", {line_id: line.line_id});
    if (!result.ok) throw new Error("忘掉没有完成。");
    showStatus(status, "已忘掉。下面可以随时恢复。");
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
    if (!lines.length) section.append(element("p", "这一组现在没有记住的事。", "empty"));
    for (const line of lines) section.append(memoryLine(line));
    groupsNode.append(section);
  }
  forgottenNode.replaceChildren();
  const forgotten = data.forgotten || [];
  if (!forgotten.length) forgottenNode.append(element("p", "没有已忘掉的内容。", "empty"));
  for (const line of forgotten) forgottenNode.append(memoryLine(line, true));
}

async function load() {
  try {
    const data = await getJSON("/m/api/memory");
    render(data);
    showStatus(status, data.error?.message || "每条都标了日期和来源原话。", Boolean(data.error));
  } catch (error) {
    render({groups: {}, forgotten: []});
    showStatus(status, error.message || "现在取不到记忆内容。", true);
  }
}

load();
