export function element(tag, text = "", className = "") {
  const node = document.createElement(tag);
  if (text !== "") node.textContent = text;
  if (className) node.className = className;
  return node;
}

export async function responseJSON(response) {
  const data = await response.json();
  if (!response.ok) throw new Error(data.error?.message || "现在取不到，请稍后再试。");
  return data;
}

export async function getJSON(url) {
  const response = await fetch(url, {headers: {"Accept": "application/json"}});
  return responseJSON(response);
}

export async function postJSON(url, body) {
  const response = await fetch(url, {
    method: "POST",
    headers: {"Accept": "application/json", "Content-Type": "application/json"},
    body: JSON.stringify(body),
  });
  return responseJSON(response);
}

export async function readLines(url, onLine) {
  const response = await fetch(url, {headers: {"Accept": "application/x-ndjson"}});
  if (!response.ok) return responseJSON(response);
  if (!response.body) throw new Error("这个浏览器读不到分批数据，请稍后再试。");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const {done, value} = await reader.read();
    buffer += decoder.decode(value || new Uint8Array(), {stream: !done});
    const lines = buffer.split("\n");
    buffer = lines.pop() || "";
    for (const line of lines) if (line.trim()) onLine(JSON.parse(line));
    if (done) break;
  }
  if (buffer.trim()) onLine(JSON.parse(buffer));
}

export function day(value) {
  if (!value) return "日期未记录";
  const match = String(value).match(/^(\d{4})-(\d{2})-(\d{2})/);
  return match ? `${Number(match[2])}月${Number(match[3])}日` : String(value);
}

export function showStatus(node, message, isError = false) {
  node.textContent = message;
  node.classList.toggle("error", isError);
}
