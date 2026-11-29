/**
 * The ring's frame: the categories it holds, each a switch; the last 24 hours by the hour; the log; the figures.
 * Every row and number is counted from the document (`memory-ring.js`). Nothing here animates by itself: a new
 * log row's glow is set from the page's clock by `tick`, so a recording is the same every time.
 */
import { ringFigures, ringHeat, ringLog, segmentsOf, timeOf } from './memory-ring.js';

const LOG_ROWS = 40;
const GLOW_MS = 4200;
const number = new Intl.NumberFormat('zh-CN');
const ZONE = 'Asia/Shanghai';
const day = new Intl.DateTimeFormat('zh-CN', { timeZone: ZONE, year: 'numeric', month: '2-digit', day: '2-digit' });
const clock = new Intl.DateTimeFormat('zh-CN', { timeZone: ZONE, hour: '2-digit', minute: '2-digit', hour12: false });

export function parts(at) {
  const get = (type) => day.formatToParts(at).find((part) => part.type === type)?.value ?? '';
  return { year: get('year'), month: get('month'), day: get('day') };
}

export function isoDay(at) {
  const { year, month, day: d } = parts(at);
  return `${year}-${month}-${d}`;
}

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

const heading = (zh, en) => {
  const head = element('h2', 'panel-head', zh);
  head.append(element('span', 'panel-sub', en));
  return head;
};

const dot = (tone) => {
  const node = element('i', 'dot');
  node.style.background = `var(--star-${tone})`;
  return node;
};

export class Panels {
  #roots;
  #onToggle;
  #hidden = new Set();
  #seen = null;
  #fresh = new Map();
  #rows = new Map();
  #now = 0;
  #history = false;

  constructor(roots, { onToggle }) {
    this.#roots = roots;
    this.#onToggle = onToggle;
  }

  get hidden() { return this.#hidden; }

  /** `history`: a replay is drawing the past, so rows say the day and nothing glows by its arrival. */
  render(doc, now, { history = false } = {}) {
    this.#now = now;
    this.#history = history;
    this.#title(doc);
    this.#legend(doc);
    const all = ringLog(doc, Math.max(now, ...doc.events.map((event) => timeOf(event.at) ?? 0)));
    this.#heat(doc, all, now);
    this.#log(all, now);
    this.#figures(doc, now);
  }

  /** Newly written rows glow and settle, by the page's clock. */
  tick(now) {
    this.#now = now;
    for (const [key, since] of this.#fresh) {
      const row = this.#rows.get(key);
      const left = 1 - (now - since) / GLOW_MS;
      if (!row || left <= 0) {
        row?.style.removeProperty('--glow');
        this.#fresh.delete(key);
        continue;
      }
      row.style.setProperty('--glow', String(Math.max(0, Math.min(1, left)).toFixed(3)));
    }
  }

  /** Forget what has been seen, so a replay or a hold does not read as news. */
  settle() {
    this.#seen = null;
    this.#fresh.clear();
  }

  #title(doc) {
    this.#roots.who.textContent = `SuperLine 记得的 · ${doc.you}`;
  }

  #legend(doc) {
    const counts = new Map();
    for (const node of doc.nodes) counts.set(node.group, (counts.get(node.group) ?? 0) + (node.count ?? 1));
    const list = element('div', 'legend-list');
    for (const segment of segmentsOf(doc)) {
      const button = element('button', 'legend-item');
      button.type = 'button';
      button.setAttribute('aria-pressed', String(!this.#hidden.has(segment.id)));
      const words = element('span', 'legend-words', segment.label);
      words.append(element('span', 'legend-code', segment.code));
      button.append(dot(segment.tone), words, element('span', 'legend-count', number.format(counts.get(segment.id) ?? 0)));
      button.addEventListener('click', () => {
        if (this.#hidden.has(segment.id)) this.#hidden.delete(segment.id); else this.#hidden.add(segment.id);
        button.setAttribute('aria-pressed', String(!this.#hidden.has(segment.id)));
        this.#onToggle(this.#hidden);
      });
      list.append(button);
    }
    this.#roots.legend.replaceChildren(heading('记忆类型', 'KINDS'), list);
  }

  #heat(doc, log, now) {
    const rows = ringHeat(doc, log, now);
    const body = element('div', 'heat');
    const peak = Math.max(1, ...rows.flatMap((row) => row.hours));
    for (const row of rows) {
      const line = element('div', 'heat-row');
      const cells = element('span', 'heat-cells');
      for (const value of row.hours) {
        const cell = element('i', value ? 'heat-cell is-on' : 'heat-cell');
        if (value) {
          cell.style.background = `var(--star-${row.tone})`;
          cell.style.opacity = String(0.3 + (0.7 * value) / peak);
        }
        cells.append(cell);
      }
      line.append(element('span', 'heat-word', row.word), cells);
      body.append(line);
    }
    if (!rows.length) body.append(element('p', 'quiet', '这一天很安静'));
    this.#roots.heat.replaceChildren(heading('近 24 小时', 'LAST 24 HOURS'), body);
  }

  #log(all, now) {
    const entries = all.slice(0, LOG_ROWS);
    const first = this.#seen === null;
    if (first) this.#seen = new Set(all.map((entry) => entry.key));
    const list = element('ol', 'log');
    this.#rows = new Map();
    const today = isoDay(now);
    for (const entry of entries) {
      if (!first && !this.#history && !this.#seen.has(entry.key)) {
        this.#seen.add(entry.key);
        this.#fresh.set(entry.key, now);
      }
      const row = element('li', 'log-row');
      const date = parts(entry.at);
      const when = !this.#history && isoDay(entry.at) === today ? clock.format(entry.at) : `${date.month}-${date.day}`;
      const words = element('span', 'log-text');
      if (entry.word && entry.change !== 'recalled') words.append(element('b', 'log-word', entry.word), ' ');
      words.append(entry.text);
      row.append(element('time', 'log-time', when), dot(entry.tone), element('span', 'log-verb', entry.verb), words);
      if (this.#fresh.has(entry.key)) row.style.setProperty('--glow', '1');
      this.#rows.set(entry.key, row);
      list.append(row);
    }
    // A fresh entry is shown even when it is older than the rows listed: it arrived now.
    const late = all.slice(LOG_ROWS).filter((entry) => !first && !this.#seen.has(entry.key));
    for (const entry of late) this.#seen.add(entry.key);
    const body = entries.length ? list : element('p', 'quiet', '还没有记录');
    this.#roots.log.replaceChildren(heading('记忆日志', 'LIVE LOG'), body);
    this.tick(now);
  }

  #figures(doc, now) {
    const figures = ringFigures(doc, now).map((figure) => {
      const box = element('div', 'figure');
      const label = element('dt', 'figure-label', figure.label);
      label.append(element('span', 'panel-sub', figure.code));
      const value = element('dd', 'figure-value', figure.value === null ? '—' : number.format(figure.value));
      if (figure.value !== null) value.append(element('span', 'figure-unit', figure.unit));
      box.append(label, value, element('dd', 'figure-note', figure.note));
      return box;
    });
    this.#roots.figures.replaceChildren(...figures);
  }
}
