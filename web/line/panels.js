/** DOM panels for exact live counts, attention lists and selected person cards. */
import { getJson, postJson } from './data/api.js';
import { streamPredict } from './data/predict.js';
import { ForecastChart } from './forecast-chart.js';

const LEVELS = [
  ['干爽', '#55dfb0'], ['基本干爽', '#7bdff2'], ['轻度漏尿', '#70a7ff'],
  ['中度漏尿', '#b28dff'], ['重度漏尿', '#ff9d83'], ['未评估', '#74808e'],
];
const POINTS = {
  point_629: '漏尿频率', point_630: '每次漏尿量', point_638: '漏尿严重程度',
  point_643: '平均每天尿垫', point_646: '尿控自我评价', point_716: '每周盆底肌训练',
};
const BEACONS = { glucose_high: '血糖升高', missed_checkins: '连续没打卡', overdue_visit: '到期没复诊' };
const numberFormat = new Intl.NumberFormat('zh-CN');

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>'"]/g, (character) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' })[character]);
}

function shortTime(value) {
  return value ? String(value).slice(5, 16).replace('T', ' ') : '';
}

export class Panels {
  constructor(store, options) {
    this.store = store;
    this.options = options;
    this.right = document.getElementById('right-panel');
    this.overview = document.getElementById('overview-panel');
    this.person = document.getElementById('person-panel');
    this.selected = null;
    this.counterFrames = new Map();
    this.eventsDirty = true;
    this.chart = null;
    this.forecastAbort = null;
    this.buildLevels();
    this.buildLegend();
    this.store.on('change', () => {
      this.renderOverview();
      this.renderAttention();
      this.renderNews();
      this.eventsDirty = true;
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
    document.querySelectorAll('[data-days]').forEach((button) => button.addEventListener('click', () => this.changeClock({ advance_days: Number(button.dataset.days) }, button)));
    document.querySelectorAll('[data-rate]').forEach((button) => button.addEventListener('click', () => this.changeClock({ rate: Number(button.dataset.rate) }, button)));
    document.getElementById('group-buttons').addEventListener('click', (event) => {
      const button = event.target.closest('[data-mode]');
      if (button) this.options.onGroup(button.dataset.mode, button);
    });
    this.eventTimer = setInterval(() => {
      if (this.eventsDirty && !this.selected) {
        this.renderEvents();
        this.eventsDirty = false;
      }
    }, 1000);
    this.renderOverview();
  }

  buildLevels() {
    document.getElementById('level-list').innerHTML = LEVELS.map(([name, colour], index) => `
      <div class="level-row" data-level="${index}">
        <span class="level-name">${name}</span><div class="level-track"><i style="background:${colour};width:0"></i></div>
        <span class="level-value"><b>0</b><small>0.00%</small></span>
      </div>`).join('');
    document.getElementById('level-legend').innerHTML = LEVELS.map(([name, colour]) => `<span><i style="background:${colour}"></i>${name}</span>`).join('');
  }

  buildLegend() {}

  animateNumber(element, target) {
    const value = Number(target || 0);
    const previousFrame = this.counterFrames.get(element);
    if (previousFrame) cancelAnimationFrame(previousFrame);
    const start = Number(element.dataset.display || 0);
    if (start === value) {
      element.textContent = numberFormat.format(value);
      return;
    }
    const started = performance.now();
    const tick = (time) => {
      const progress = Math.min(1, (time - started) / 450);
      const eased = 1 - (1 - progress) ** 3;
      const display = Math.round(start + (value - start) * eased);
      element.dataset.display = String(display);
      element.textContent = numberFormat.format(display);
      if (progress < 1) this.counterFrames.set(element, requestAnimationFrame(tick));
      else this.counterFrames.delete(element);
    };
    this.counterFrames.set(element, requestAnimationFrame(tick));
  }

  renderOverview() {
    if (this.selected) return;
    const state = this.store.state;
    for (const [key, value] of Object.entries(state.totals)) {
      const element = document.querySelector(`[data-counter="${key}"]`);
      if (element) this.animateNumber(element, value);
    }
    const portraitTotal = state.portrait.distributions.reduce((total, field) => total + field.items.reduce((sum, item) => sum + item.count, 0), 0);
    this.animateNumber(document.querySelector('[data-counter="portrait_total"]'), portraitTotal);
    const percentages = this.store.levelPercentages();
    document.querySelectorAll('[data-level]').forEach((row) => {
      const index = Number(row.dataset.level);
      row.querySelector('.level-value b').textContent = numberFormat.format(state.levels[index]);
      row.querySelector('.level-value small').textContent = `${percentages[index].toFixed(2)}%`;
      row.querySelector('.level-track i').style.width = `${Math.min(100, percentages[index] * 2.5)}%`;
    });
    this.renderPortrait();
    document.getElementById('sim-time').textContent = state.simTime ? state.simTime.replace('T', ' ').slice(0, 19) : '正在同步';
    document.getElementById('sim-rate').textContent = `${state.rate}×`;
    document.querySelectorAll('[data-rate]').forEach((button) => button.classList.toggle('active', Number(button.dataset.rate) === state.rate));
  }

  renderPortrait() {
    const container = document.getElementById('portrait-bars');
    container.innerHTML = Object.entries(POINTS).map(([point, name]) => {
      const distribution = this.store.state.current[point] || {};
      const maximum = Math.max(1, ...Object.values(distribution));
      return `<section class="portrait-field"><h3 title="${escapeHtml(name)}">${escapeHtml(name)}</h3>${Object.entries(distribution).map(([option, count]) => `
        <div class="portrait-option"><span title="${escapeHtml(option)}">${escapeHtml(option)}</span><div class="bar-track"><i style="width:${Math.max(0, count) / maximum * 100}%"></i></div><b>${numberFormat.format(count)}</b></div>`).join('') || '<div class="empty-state">暂无分布</div>'}</section>`;
    }).join('');
  }

  renderAttention() {
    const beacons = this.store.state.beacons;
    document.getElementById('attention-count').textContent = numberFormat.format(beacons.length);
    document.getElementById('attention-list').innerHTML = beacons.map((item) => `
      <button class="attention-item" type="button" data-patient="${escapeHtml(item.patient)}"><i class="beacon-pip"></i><span><strong>${escapeHtml(item.patient)}</strong><small>${escapeHtml(BEACONS[item.kind] || item.kind)}</small></span><time>${escapeHtml(shortTime(item.since))}</time></button>`).join('') || '<div class="empty-state">当前没有待过问信标</div>';
  }

  renderNews() {
    const today = this.store.state.simTime.slice(0, 10);
    const events = this.store.state.recentEvents.filter((event) => !today || event.sim_time?.startsWith(today));
    const frontier = events.filter((event) => event.kind === 'frontier.publish' || event.kind === 'xiaoyin.news_push');
    const trials = events.filter((event) => event.kind.startsWith('trial.'));
    document.getElementById('frontier-list').innerHTML = frontier.map((event) => `<article class="news-item"><strong>${escapeHtml(event.data.title || event.text)}</strong><small>${escapeHtml(event.data.item_id || '')} · ${escapeHtml(shortTime(event.sim_time))}</small></article>`).join('') || '<div class="empty-state">今天暂无新进展</div>';
    document.getElementById('trial-list').innerHTML = trials.map((event) => `<article class="news-item"><strong>${escapeHtml(event.data.title || event.data.trial_id || event.text)}</strong><small>${event.data.eligible != null ? `初筛适合 ${numberFormat.format(event.data.eligible)} 人 · ` : ''}${escapeHtml(shortTime(event.sim_time))}</small></article>`).join('') || '<div class="empty-state">今天暂无新试验</div>';
  }

  renderEvents() {
    document.getElementById('event-list').innerHTML = this.store.state.recentEvents.slice(0, 18).map((event) => `<article class="event-item">${escapeHtml(event.text)}<time>${escapeHtml(shortTime(event.sim_time))}</time></article>`).join('') || '<div class="empty-state">等待事件流入</div>';
  }

  async changeClock(change, button) {
    button.disabled = true;
    try {
      await postJson('/api/v1/clock', change);
      await this.options.onClock();
    } catch {
      this.options.onError('时间机暂时不可用，请重试');
    } finally {
      button.disabled = false;
    }
  }

  async showPerson(patient) {
    this.selected = patient;
    this.overview.hidden = true;
    this.person.hidden = false;
    this.forecastAbort?.abort();
    this.chart?.destroy();
    this.forecastAbort = new AbortController();
    this.person.innerHTML = `<div class="person-header"><button type="button" id="back-overview">返回现状</button><strong>${escapeHtml(patient === 'P000043' ? '周叔 ' : '')}${escapeHtml(patient)}</strong></div><div class="empty-state">正在读取人物卡</div>`;
    document.getElementById('back-overview').addEventListener('click', () => this.showOverview());
    try {
      const card = await getJson(`/api/v1/patients/${encodeURIComponent(patient)}`);
      if (this.selected !== patient) return;
      this.renderPerson(card);
      this.startForecast(patient);
    } catch {
      if (this.selected === patient) this.person.insertAdjacentHTML('beforeend', '<div class="empty-state">人物卡暂时不可用</div>');
    }
  }

  renderPerson(card) {
    const level = card.state?.level == null ? '未评估' : LEVELS[card.state.level][0];
    const facts = card.latest_facts || [];
    const memory = card.memory?.groups ? Object.values(card.memory.groups).flat() : (card.memory?.lines || card.memory || []);
    const pushes = card.pushes || [];
    const trials = card.trials || [];
    this.person.innerHTML = `
      <div class="person-header"><button type="button" id="back-overview">返回现状</button><strong>${escapeHtml(card.patient === 'P000043' ? '周叔 ' : '')}${escapeHtml(card.patient)}</strong></div>
      <section class="panel-section"><div class="section-heading"><h2>当前状态</h2><span class="live-mark">个人</span></div><div class="person-status"><div><span>尿控档位</span><strong>${escapeHtml(level)}</strong></div><div><span>术后周数</span><strong>${escapeHtml(card.state?.weeks_since_surgery ?? '未知')}</strong></div><div><span>每天尿垫</span><strong>${escapeHtml(card.state?.pads ?? '未知')}</strong></div></div><p class="section-note">${escapeHtml(card.doctor?.dept || '')} · ${escapeHtml(card.doctor?.title || '')} ${escapeHtml(card.doctor?.id || '')}<br>${escapeHtml(card.regimen || '暂无用药方案')}</p></section>
      <section class="panel-section"><div class="section-heading"><h2>往后 16 周推演</h2><span class="forecast-note">估计</span></div><div class="forecast-frame"><canvas id="forecast-canvas"></canvas></div><p id="forecast-progress" class="section-note">正在接收推演路径</p><p id="forecast-summary" class="forecast-summary"></p></section>
      <section class="panel-section"><div class="section-heading"><h2>病程</h2><span class="section-note">最近事实</span></div><ul class="card-list">${facts.map((fact) => `<li><strong>${escapeHtml(fact.name || fact.point)}：${escapeHtml(fact.value)}${escapeHtml(fact.unit || '')}</strong><small>${escapeHtml(fact.observed_at)}</small></li>`).join('') || '<li>暂无病程事实</li>'}</ul></section>
      <section class="panel-section"><div class="section-heading"><h2>记忆</h2></div><ul class="card-list">${memory.map((line) => `<li>${escapeHtml(line.text || line.text_preview)}<br><small>${escapeHtml(line.created_at || '')}</small></li>`).join('') || '<li>暂无记忆</li>'}</ul></section>
      <section class="panel-section"><div class="section-heading"><h2>推送</h2></div><ul class="card-list">${pushes.map((item) => `<li><strong>${escapeHtml(item.title)}</strong><small>${escapeHtml(item.source?.name || item.source || '')}</small></li>`).join('') || '<li>暂无推送</li>'}</ul></section>
      <section class="panel-section"><div class="section-heading"><h2>试验</h2></div><ul class="card-list">${trials.map((item) => `<li><strong>${escapeHtml(item.title || item.trial_id)}</strong><small>${escapeHtml(item.verdict === 'eligible' ? '初筛适合，最终由研究医生判断' : item.verdict || '等待逐条核对')}</small></li>`).join('') || '<li>暂无匹配试验</li>'}</ul></section>`;
    document.getElementById('back-overview').addEventListener('click', () => this.showOverview());
    this.chart = new ForecastChart(document.getElementById('forecast-canvas'));
  }

  async startForecast(patient) {
    try {
      await streamPredict({ patient, weeks: 16, n: 1000, scenario: null }, async (line) => {
        if (this.selected !== patient) return;
        if (line.type === 'meta') this.chart?.setMeta(line);
        if (line.type === 'paths') {
          this.chart?.addPaths(line.paths);
          const progress = document.getElementById('forecast-progress');
          if (progress) progress.textContent = `已接收 ${this.chart?.totalPaths || 0} 条路径 · 数字均为估计`;
        }
        if (line.type === 'summary') {
          this.chart?.setSummary(line);
          const summary = document.getElementById('forecast-summary');
          const goal = line.goal?.weeks_to_goal;
          if (summary && goal) summary.textContent = `达到目标的中位时间：${goal.median} 周（估计）；区间 ${goal.p25}–${goal.p75} 周（估计）`;
        }
        if (line.type === 'end') {
          const progress = document.getElementById('forecast-progress');
          if (progress) progress.textContent = `推演完成 · ${this.chart?.totalPaths || 0} 条路径 · 估计`;
        }
      }, { signal: this.forecastAbort.signal });
    } catch (error) {
      if (error.name !== 'AbortError' && this.selected === patient) {
        const progress = document.getElementById('forecast-progress');
        if (progress) progress.textContent = '推演暂时不可用，请重新选择患者';
      }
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
    this.forecastAbort?.abort();
    this.chart?.destroy();
  }
}
