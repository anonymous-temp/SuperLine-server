/** DOM panels for exact live counts, attention lists and selected person cards. */
import { getJson, postJson } from './data/api.js';
import { UNASSESSED_LABEL } from './data/population.js';
import { streamPredict } from './data/predict.js';
import { ForecastChart } from './forecast-chart.js';
import { GROUP_COLOURS, LEVEL_COLOURS } from './flat/canvas.js';

const LEVELS = ['干爽', '基本干爽', '轻度漏尿', '中度漏尿', '重度漏尿', '未评估'];
const GROUPS = {
  level: LEVELS,
  stage: ['一期', '二期', '三期', '四期', '未分期'],
  since_surgery: ['0–3 个月', '3–6 个月', '6–12 个月', '12 个月以上', '无手术日期'],
  regimen: ['无用药', '雄激素剥夺治疗', '二代雄激素受体抑制剂', '其他', '用药情况未知'],
};
const POINTS = {
  point_629: '漏尿频率', point_630: '每次漏尿量', point_638: '漏尿严重程度',
  point_643: '平均每天尿垫', point_646: '尿控自我评价', point_716: '过去一周盆底肌训练天数',
};
const VERDICTS = { eligible: '初筛适合，最终由研究医生判断', ineligible: '初筛不适合', uncertain: '需要进一步核对' };
const BEACONS = { glucose_high: '血糖升高', missed_checkins: '连续没打卡', overdue_visit: '到期没复诊' };
const numberFormat = new Intl.NumberFormat('zh-CN');
const FEEDS = {
  frontier: { url: '/api/v1/frontier/recent?limit=8', field: 'items', empty: '暂无前沿进展' },
  trial: { url: '/api/v1/trials/catalogue', field: 'trials', empty: '试验目录为空' },
};

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>'"]/g, (character) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' })[character]);
}

function shortTime(value) {
  return value ? String(value).slice(5, 16).replace('T', ' ') : '';
}

export function overviewValues(state) {
  const total = state.totals.patients;
  const portraitTotal = state.portrait.distributions.reduce((sum, { items }) =>
    sum + items.reduce((subtotal, { count }) => subtotal + count, 0), 0);
  return {
    totals: { ...state.totals, portrait_total: portraitTotal },
    levels: state.levels.map((count) => ({ count, percent: total ? count * 100 / total : 0 })),
    current: Object.fromEntries(Object.keys(POINTS).map((point) => [point, state.current[point] || {}])),
  };
}

export function personStatus(card) {
  const state = card.state || {};
  const days = state.surgery_at && card.today ? (Date.parse(card.today) - Date.parse(state.surgery_at)) / 86400000 : null;
  const weeks = state.weeks_since_surgery ?? (Number.isFinite(days) ? Math.max(0, Math.floor(days / 7))
    : state.months_since_surgery != null ? Math.floor(state.months_since_surgery * 30.4375 / 7) : null);
  const drugs = Array.isArray(card.regimen?.drugs) ? card.regimen.drugs.join('、') : card.regimen?.drugs;
  return {
    level: LEVELS[state.level] ?? '未评估',
    weeks: weeks ?? '未知',
    pads: state.points?.x_pads ?? state.points?.point_639 ?? state.pads ?? '未知',
    regimen: [typeof card.regimen === 'string' ? card.regimen : card.regimen?.group || state.regimen, drugs]
      .filter(Boolean).join(' · ') || '暂无用药方案',
  };
}

export function personSections(card) {
  const memory = card.memory?.groups ? Object.values(card.memory.groups).flat() : (card.memory?.lines || card.memory || []);
  const trialCounts = card.trials?.counts;
  const trials = Array.isArray(card.trials) ? card.trials : card.trials?.matches || [];
  return { memory, pushes: card.pushes || [], trials, trialCounts, unavailable: new Set(card.unavailable_fields) };
}

export function frontierItem(item) {
  return `<article class="news-item"><strong>${escapeHtml(item.title)}</strong><small>${escapeHtml(item.source || '来源未提供')} · 相关 ${numberFormat.format(item.relevant)} 位 · 已推送 ${numberFormat.format(item.pushed)} 位</small></article>`;
}

export function trialItem(item, selected) {
  return `<button class="news-item" type="button" data-trial="${escapeHtml(item.trial_id)}" aria-pressed="${item.trial_id === selected}"><strong>${escapeHtml(item.title)}</strong><small>初筛符合 ${numberFormat.format(item.eligible)} 位 · 待核对 ${numberFormat.format(item.uncertain)} 位</small></button>`;
}

function visibleEvent(text) {
  return text?.replaceAll('周叔', 'P000043') || '';
}

function goalText(goal, weeks) {
  if (goal?.median == null) {
    return goal?.never_within_horizon == null ? '资料不足，无法估计达标时间' : `估计 ${weeks} 周内达到目标的比例不足一半`;
  }
  const range = goal.p25 != null && goal.p75 != null ? ` · 四分位区间 ${goal.p25}–${goal.p75} 周（估计）` : '';
  return `达标中位时间 ${goal.median} 周（估计）${range}`;
}

export class Panels {
  constructor(store, options) {
    this.store = store;
    this.options = options;
    this.capture = options.capture;
    this.now = this.capture?.now ?? (() => performance.now());
    this.requestFrame = this.capture?.requestFrame ?? ((callback) => requestAnimationFrame(callback));
    this.cancelFrame = this.capture?.cancelFrame ?? ((id) => cancelAnimationFrame(id));
    this.track = (promise) => this.capture?.track(promise) ?? promise;
    this.nextRefresh = 0;
    this.overview = document.getElementById('overview-panel');
    this.person = document.getElementById('person-panel');
    this.selected = null;
    this.counterFrames = new Map();
    this.eventsDirty = true;
    this.reducedMotion = globalThis.matchMedia?.('(prefers-reduced-motion: reduce)');
    this.chart = null;
    this.forecastAbort = null;
    this.feedLifetime = new AbortController();
    this.feeds = Object.fromEntries(Object.keys(FEEDS).map((kind) => [kind, {
      element: document.getElementById(`${kind}-list`), next: 0,
    }]));
    this.buildLevels();
    this.counterElements = new Map([...document.querySelectorAll('[data-counter]')].map((element) => [element.dataset.counter, element]));
    this.levelRows = [...document.querySelectorAll('[data-level]')];
    this.portraitFields = this.buildPortrait();
    this.store.on('change', ({ type, batch }) => {
      if (type !== 'attention') this.renderOverview();
      this.eventsDirty = true;
      if (type === 'snapshot') {
        this.feedsReady = true;
        for (const feed of Object.values(this.feeds)) feed.next = 0;
        this.refreshFeeds();
      }
      for (const { kind } of batch?.events ?? []) {
        if (kind === 'frontier.publish' || kind === 'xiaoyin.news_push') this.feeds.frontier.next = 0;
        if (kind === 'trial.prescreen') this.feeds.trial.next = 0;
      }
    });
    this.store.on('status', (status) => {
      const element = document.getElementById('connection-status');
      element.hidden = status.connected;
      element.textContent = status.message;
    });
    document.getElementById('attention-list').addEventListener('click', (event) => {
      const button = event.target.closest('[data-patient]');
      if (button) this.options.onSelect(button.dataset.patient);
    });
    this.feeds.trial.element.addEventListener('click', (event) => {
      const button = event.target.closest('[data-trial]');
      if (button) this.selectTrial(button.dataset.trial === this.selectedTrial ? null : button.dataset.trial);
    });
    document.querySelectorAll('[data-days]').forEach((button) => button.addEventListener('click', () => this.changeClock({ advance_days: Number(button.dataset.days) })));
    document.querySelectorAll('[data-rate]').forEach((button) => button.addEventListener('click', () => this.changeClock({ rate: Number(button.dataset.rate) })));
    document.getElementById('group-buttons').addEventListener('click', (event) => {
      const button = event.target.closest('[data-mode]');
      if (button) this.options.onGroup(button.dataset.mode, button);
    });
    this.clockButtons = [...document.querySelectorAll('[data-days], [data-rate]')];
    if (!this.capture) this.eventTimer = setInterval(() => this.refresh(), 1000);
    this.renderOverview();
  }

  refresh(time = this.now()) {
    if (this.capture && time < this.nextRefresh) return;
    this.nextRefresh = time + 1000;
    this.refreshFeeds();
    if (!this.eventsDirty) return;
    this.renderAttention();
    if (!this.selected) this.renderEvents();
    this.eventsDirty = false;
  }

  buildLevels() {
    document.getElementById('level-list').innerHTML = LEVELS.map((name, index) => `
      <div class="level-row" data-level="${index}">
        <span class="level-name">${name}</span><div class="level-track"><i style="background:${LEVEL_COLOURS[index]};width:0"></i></div>
        <span class="level-value"><b>0</b><small>0.00%</small></span>
      </div>`).join('');
  }

  buildLegend(mode) {
    const colours = mode === 'level' ? LEVEL_COLOURS : GROUP_COLOURS;
    document.getElementById('level-legend').innerHTML = GROUPS[mode].map((name, i) =>
      `<span><i style="background:${colours[i]}"></i>${mode === 'level' && i === 5 ? UNASSESSED_LABEL : name}</span>`).join('');
  }

  buildPortrait() {
    const container = document.getElementById('portrait-bars');
    return new Map(Object.entries(POINTS).map(([point, name]) => {
      const field = document.createElement('section');
      field.className = 'portrait-field';
      field.innerHTML = `<h3>${name}</h3><div class="empty-state">暂无分布</div>`;
      container.append(field);
      return [point, { field, rows: new Map() }];
    }));
  }

  animateNumber(element, value) {
    if (Number(element.dataset.target) === value) return;
    element.dataset.target = String(value);
    const start = Number(element.dataset.display || 0);
    const display = (value) => {
      const rounded = Math.round(value);
      element.dataset.display = String(rounded);
      element.textContent = numberFormat.format(rounded);
    };
    this.animateValue(element, start, value, start === value || (!this.capture && this.reducedMotion?.matches) ? 0 : 360, display);
  }

  setBarWidth(element, percent, duration) {
    if (!this.capture) {
      element.style.width = `${percent}%`;
      return;
    }
    if (Number(element.dataset.target) === percent) return;
    element.dataset.target = String(percent);
    const start = parseFloat(element.style.width) || 0;
    this.animateValue(element, start, percent, duration, (width) => { element.style.width = `${width}%`; });
  }

  animateValue(element, start, value, duration, display) {
    this.cancelAnimation(element);
    if (!duration) {
      display(value);
      return;
    }
    const started = this.now();
    const tick = (time) => {
      const progress = Math.min(1, (time - started) / duration);
      display(start + (value - start) * (1 - (1 - progress) ** 3));
      if (progress < 1) this.counterFrames.set(element, this.requestFrame(tick));
      else this.counterFrames.delete(element);
    };
    this.counterFrames.set(element, this.requestFrame(tick));
  }

  cancelAnimation(element) {
    const id = this.counterFrames.get(element);
    if (id != null) this.cancelFrame(id);
    this.counterFrames.delete(element);
  }

  renderOverview() {
    const state = this.store.state;
    const time = document.getElementById('sim-time');
    time.textContent = state.simTime ? state.simTime.replace('T', ' ').slice(0, 19) : '正在同步';
    document.getElementById('sim-rate').textContent = `${state.rate}×`;
    document.querySelectorAll('[data-rate]').forEach((button) => {
      const active = Number(button.dataset.rate) === state.rate;
      button.classList.toggle('active', active);
      button.setAttribute('aria-pressed', String(active));
    });
    if (this.selected) return;
    const { totals, levels, current } = overviewValues(state);
    for (const [name, element] of this.counterElements) this.animateNumber(element, totals[name]);
    this.levelRows.forEach((row, index) => {
      const { count, percent } = levels[index];
      this.animateNumber(row.querySelector('.level-value b'), count);
      row.querySelector('.level-value small').textContent = `${percent.toFixed(2)}%`;
      this.setBarWidth(row.querySelector('.level-track i'), percent, 500);
    });
    this.renderPortrait(current);
  }

  renderPortrait(current) {
    for (const [point, distribution] of Object.entries(current)) {
      const { field, rows } = this.portraitFields.get(point);
      const entries = Object.entries(distribution);
      field.querySelector('.empty-state').hidden = entries.length > 0;
      const maximum = Math.max(1, ...Object.values(distribution));
      for (const [option, count] of entries) {
        if (!rows.has(option)) {
          const row = document.createElement('div');
          row.className = 'portrait-option';
          row.innerHTML = `<span title="${escapeHtml(option)}">${escapeHtml(option)}</span><div class="bar-track"><i></i></div><b>0</b>`;
          field.append(row);
          rows.set(option, row);
        }
        const row = rows.get(option);
        this.setBarWidth(row.querySelector('i'), count / maximum * 100, 600);
        this.animateNumber(row.querySelector('b'), count);
      }
      for (const [option, row] of rows) {
        if (Object.hasOwn(distribution, option)) continue;
        this.cancelAnimation(row.querySelector('b'));
        this.cancelAnimation(row.querySelector('i'));
        row.remove();
        rows.delete(option);
      }
    }
  }

  renderAttention() {
    const source = this.store.state.beacons;
    if (this.lastBeacons === source) return;
    this.lastBeacons = source;
    const beacons = source.slice(0, 200);
    document.getElementById('attention-count').textContent = numberFormat.format(beacons.length);
    document.getElementById('attention-list').innerHTML = beacons.map((item) => `
      <button class="attention-item" type="button" data-patient="${escapeHtml(item.patient)}"><i class="beacon-pip"></i><span><strong>${escapeHtml(item.patient)}</strong><small>${escapeHtml(BEACONS[item.kind] || '待过问')}</small></span><time>${escapeHtml(shortTime(item.since))}</time></button>`).join('') || '<div class="empty-state">当前没有待过问信标</div>';
  }

  refreshFeeds() {
    if (!this.feedsReady) return;
    const now = this.now();
    for (const [kind, feed] of Object.entries(this.feeds)) {
      if (!feed.pending && now >= feed.next) void this.track(this.refreshFeed(kind, feed, now));
    }
  }

  async refreshFeed(kind, feed, now) {
    const { url, field, empty } = FEEDS[kind];
    const { signal } = this.feedLifetime;
    feed.pending = true;
    feed.next = now + 30_000;
    try {
      const rows = (await getJson(url, { signal }))[field];
      if (signal.aborted) return;
      const html = rows.map((row) => kind === 'frontier' ? frontierItem(row) : trialItem(row, this.selectedTrial)).join('')
        || `<div class="empty-state">${empty}</div>`;
      feed.rows = rows;
      if (html === feed.html) return;
      const previous = feed.element.contains(document.activeElement) ? document.activeElement.dataset.trial : null;
      feed.element.innerHTML = feed.html = html;
      if (previous) [...feed.element.querySelectorAll('[data-trial]')]
        .find((button) => button.dataset.trial === previous)?.focus({ preventScroll: true });
    } catch {
      if (signal.aborted) return;
      feed.next = this.now() + 5_000;
      if (!feed.rows) feed.element.innerHTML = '<div class="empty-state">暂时取不到，正在重试</div>';
    } finally {
      feed.pending = false;
    }
  }

  selectTrial(id) {
    const feed = this.feeds.trial;
    const row = feed.rows?.find(({ trial_id }) => trial_id === id) ?? null;
    this.selectedTrial = row?.trial_id;
    for (const button of feed.element.querySelectorAll('[data-trial]')) {
      button.setAttribute('aria-pressed', String(button.dataset.trial === this.selectedTrial));
    }
    this.options.onTrial(row);
  }

  focusFeed(kind) {
    this.focusedFeed?.classList.remove('tour-focus');
    this.focusedFeed = this.feeds[kind]?.element.closest('section');
    this.focusedFeed?.classList.add('tour-focus');
    this.focusedFeed?.scrollIntoView({ block: 'nearest' });
    if (kind === 'trial') this.selectTrial(this.feeds.trial.rows?.find((trial) => trial.eligible > 0)?.trial_id
      ?? this.feeds.trial.rows?.[0]?.trial_id);
  }

  renderEvents() {
    document.getElementById('event-list').innerHTML = this.store.state.recentEvents.slice(0, 18).map((event) => `<article class="event-item">${escapeHtml(visibleEvent(event.text))}<time>${escapeHtml(shortTime(event.sim_time))}</time></article>`).join('') || '<div class="empty-state">等待事件流入</div>';
  }

  async changeClock(change) {
    for (const button of this.clockButtons) button.disabled = true;
    try {
      await postJson('/api/v1/clock', change);
    } catch {
      this.options.onError('时间机暂时不可用，请重试');
    } finally {
      for (const button of this.clockButtons) button.disabled = false;
    }
  }

  async showPerson(patient) {
    this.selected = patient;
    this.overview.hidden = true;
    this.person.hidden = false;
    document.getElementById('right-panel').scrollTop = 0;
    this.forecastAbort?.abort();
    this.chart?.destroy();
    this.chart = null;
    const request = new AbortController();
    this.forecastAbort = request;
    this.person.innerHTML = `<div class="person-header"><button type="button" id="back-overview">返回现状</button><strong>${escapeHtml(patient === 'P000043' ? '周叔 ' : '')}${escapeHtml(patient)}</strong></div><div class="empty-state">正在读取人物卡</div>`;
    document.getElementById('back-overview').addEventListener('click', () => this.showOverview());
    try {
      const card = await this.track(this.options.fetchPatient(patient, { signal: request.signal }));
      if (request.signal.aborted) return;
      this.renderPerson(card);
      void this.track(this.startForecast(patient, request));
    } catch {
      if (!request.signal.aborted) this.person.querySelector('.empty-state').textContent = '人物卡暂时不可用，请返回后重新选择';
    }
  }

  restartForecast() {
    if (!this.chart) return;
    this.forecastAbort?.abort();
    const request = new AbortController();
    this.forecastAbort = request;
    const canvas = this.chart.canvas;
    this.chart.destroy();
    this.chart = new ForecastChart(canvas, this.capture);
    const progress = document.getElementById('forecast-progress');
    progress.textContent = '正在接收推演路径';
    document.getElementById('forecast-summary').textContent = '';
    progress.closest('section').scrollIntoView({ block: 'nearest' });
    void this.track(this.startForecast(this.selected, request));
  }

  renderPerson(card) {
    const status = personStatus(card);
    const facts = (card.latest_facts || []).slice(0, 16);
    const { memory, pushes, trials, trialCounts, unavailable } = personSections(card);
    const empty = (key, fallback) => `<li>${unavailable.has(key) ? '服务暂时无法提供此项' : fallback}</li>`;
    const prescreen = trialCounts ? `<p class="section-note">初筛适合 ${numberFormat.format(trialCounts.eligible ?? 0)} 项 · 待核对 ${numberFormat.format(trialCounts.uncertain ?? 0)} 项 · 不适合 ${numberFormat.format(trialCounts.ineligible ?? 0)} 项</p>` : '';
    this.person.innerHTML = `
      <div class="person-header"><button type="button" id="back-overview">返回现状</button><strong>${escapeHtml(card.patient === 'P000043' ? '周叔 ' : '')}${escapeHtml(card.patient)}</strong></div>
      <section class="panel-section"><div class="section-heading"><h2>当前状态</h2><span class="live-mark">个人</span></div><div class="person-status"><div><span>尿控档位</span><strong>${escapeHtml(status.level)}</strong></div><div><span>术后周数</span><strong>${escapeHtml(status.weeks)}</strong></div><div><span>每天尿垫</span><strong>${escapeHtml(status.pads)}</strong></div></div><p class="section-note">${escapeHtml(card.doctor?.dept || '')} · ${escapeHtml(card.doctor?.title || '')} ${escapeHtml(card.doctor?.id || '')}<br>${escapeHtml(status.regimen)}</p></section>
      <section class="panel-section"><div class="section-heading"><h2>往后 16 周推演</h2><span class="forecast-note">估计</span></div><div class="forecast-frame"><canvas id="forecast-canvas" aria-label="每周尿垫用量推演，估计"></canvas></div><p id="forecast-progress" class="section-note">正在接收推演路径</p><p id="forecast-summary" class="forecast-summary"></p></section>
      <section class="panel-section"><div class="section-heading"><h2>病程</h2><span class="section-note">最近事实</span></div><ul class="card-list">${facts.map((fact) => `<li><strong>${escapeHtml(fact.name || fact.point)}：${escapeHtml(fact.value)}${escapeHtml(fact.unit || '')}</strong><small>${escapeHtml(fact.observed_at?.replace('T', ' ').slice(0, 16))}${fact.source_label ? ` · ${escapeHtml(fact.source_label)}` : ''}</small></li>`).join('') || '<li>暂无病程事实</li>'}</ul></section>
      <section class="panel-section"><div class="section-heading"><h2>记忆</h2></div><ul class="card-list">${memory.map((line) => `<li>${escapeHtml(line.status === 'forgotten' ? '已撤回' : line.text || line.text_preview)}<br><small>${escapeHtml(line.date || line.created_at || '')}</small></li>`).join('') || empty('memory', '暂无记忆')}</ul></section>
      <section class="panel-section"><div class="section-heading"><h2>推送</h2></div><ul class="card-list">${pushes.map((item) => `<li><strong>${escapeHtml(item.title)}</strong><small>${escapeHtml(item.source?.name || (typeof item.source === 'string' ? item.source : ''))}</small></li>`).join('') || empty('pushes', '暂无推送')}</ul></section>
      <section class="panel-section"><div class="section-heading"><h2>试验</h2></div>${prescreen}<ul class="card-list">${trials.map((item) => `<li><strong>${escapeHtml(item.title || item.trial_id)}</strong><small>${escapeHtml(item.historical ? `${item.finished_at?.slice(0, 10) || ''} 历史核对 · ${VERDICTS[item.verdict] || '已完成'}` : VERDICTS[item.verdict] || '等待逐条核对')}</small></li>`).join('') || empty('trials', '暂无逐项核对记录')}</ul></section>`;
    document.getElementById('back-overview').addEventListener('click', () => this.showOverview());
    this.chart = new ForecastChart(document.getElementById('forecast-canvas'), this.capture);
  }

  async startForecast(patient, request) {
    const chart = this.chart;
    const progress = document.getElementById('forecast-progress');
    const summary = document.getElementById('forecast-summary');
    let complete = false;
    try {
      await streamPredict({ patient, weeks: 16, n: 1000, scenario: null }, (line) => {
        if (request.signal.aborted) return;
        if (line.type === 'meta') chart.setMeta(line);
        if (line.type === 'paths') {
          chart.addPaths(line.paths);
          progress.textContent = `已接收 ${numberFormat.format(chart.totalPaths)} 条路径 · 估计`;
        }
        if (line.type === 'summary') {
          chart.setSummary(line);
          summary.textContent = goalText(line.goal?.weeks_to_goal, chart.meta?.weeks ?? 16);
          const input = chart.meta?.start?.lab_input;
          if (input?.source_label) {
            summary.textContent += ` 漏尿量：${input.observed_at.slice(0, 10)} · ${input.source_label}。`;
          }
        }
        if (line.type === 'end') {
          complete = true;
          progress.textContent = chart.hasValues ? `推演完成 · ${numberFormat.format(chart.totalPaths)} 条路径 · 估计` : '暂无可估计的推演路径';
        }
      }, { signal: request.signal });
      if (!complete && !request.signal.aborted) progress.textContent = '推演连接中断，请重新选择患者';
    } catch {
      if (!request.signal.aborted) progress.textContent = '推演暂时不可用，请重新选择患者';
    }
  }

  showOverview() {
    this.selected = null;
    this.forecastAbort?.abort();
    this.chart?.destroy();
    this.chart = null;
    this.person.hidden = true;
    this.overview.hidden = false;
    this.options.onSelect(null);
    this.renderOverview();
    this.renderEvents();
  }

  destroy() {
    clearInterval(this.eventTimer);
    this.feedLifetime.abort();
    for (const frame of this.counterFrames.values()) this.cancelFrame(frame);
    this.forecastAbort?.abort();
    this.chart?.destroy();
  }
}
