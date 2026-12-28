let csrf = null;
let poolNames = {};
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const pct = (v) => (Number(v) * 100).toFixed(2) + '%';
const fmtTime = (s) => String(s || '').replace('T', ' ').slice(0, 19);
const nameOf = (code) => poolNames[code] || code;

async function api(path, opts = {}) {
  opts.headers = Object.assign({'Content-Type': 'application/json'}, opts.headers || {});
  if (csrf) opts.headers['X-CSRF-Token'] = csrf;
  const r = await fetch(path, opts);
  const j = await r.json().catch(() => ({}));
  if (r.status === 401) { showLogin(); throw new Error('unauthorized'); }
  if (!r.ok) throw new Error(j.message || j.error || r.status);
  return j;
}
function showLogin() {
  $('login-panel').hidden = false; $('app').hidden = true; $('logout').hidden = true; $('user').textContent = '';
}
function showApp(username) {
  $('login-panel').hidden = true; $('app').hidden = false; $('logout').hidden = false; $('user').textContent = username || '';
  if (!$('date').value) $('date').value = new Date(Date.now() + 8 * 3600e3).toISOString().slice(0, 10);
  refresh();
}
async function login(ev) {
  ev.preventDefault();
  try {
    const r = await api('api/dbp/login', {method: 'POST', body: JSON.stringify({username: $('login-user').value, password: $('login-pass').value})});
    $('login-pass').value = '';
    $('login-error').textContent = '';
    csrf = r.csrf; showApp(r.username);
  } catch (e) {
    const message = e.message === 'unauthorized' || e.message === 'invalid_credentials'
      ? '用户名或密码错误' : (e.message || '请稍后重试');
    $('login-error').textContent = '登录失败: ' + message;
  }
}
async function logout() {
  try {
    await api('api/dbp/logout', {method: 'POST', body: '{}'});
    csrf = null; showLogin();
  } catch (e) {
    $('risk-summary').textContent = '退出未完成，请刷新后重试。';
  }
}
function setPool(status) {
  poolNames = {};
  for (const item of (status.pool || [])) poolNames[item.symbol] = item.name;
}
async function refresh() {
  const date = $('date').value;
  try {
    const [status, orders, portfolio, history, backtest] = await Promise.all([
      api('api/dbp/status?date=' + date), api('api/dbp/orders?date=' + date),
      api('api/dbp/portfolio?date=' + date), api('api/dbp/history?limit=50'), api('api/dbp/backtest')
    ]);
    setPool(status);
    renderStatus(status, portfolio.paper?.positions); renderOrders(orders, status); renderPortfolio(portfolio); renderPool(status, portfolio);
    renderProgress(status); renderSummary(status, portfolio); renderHistory(history); renderBacktest(backtest);
    try {
      const logs = await api('api/dbp/logs?date=' + date + '&limit=100');
      if ($('date').value === date) renderLogs(logs);
    } catch (_) {
      if ($('date').value === date) $('logs').innerHTML = '<div class="empty">执行日志读取失败，请刷新重试</div>';
    }
  } catch (e) {
    for (const id of ['orders','portfolio','pool','history','logs','progress','backtest','delivery']) $(id).replaceChildren();
    for (const id of ['summary-nav','summary-leader','summary-sessions','summary-risk']) $(id).textContent = '—';
    $('plan').innerHTML = '<div class="empty">读取失败，请刷新重试</div>';
    $('plan-tag').textContent = '读取异常';
  }
}

const phases = {preopen:'盘前计划',auction:'竞价采集',open:'开盘确认',followup:'首轮撮合',close:'收盘核验'};
const planStates = {paper:'模拟中',closed:'已结算',cancelled:'已取消'};
const planKinds = {rebalance:'更新目标',retry:'继续处理剩余份额',stop:'辅助仓退出',hold:'维持持仓'};
const jobs = {preopen:'盘前计划',auction:'竞价采集',open:'开盘确认',followup:'首轮撮合',close:'收盘核验',prefetch:'海外预取',daily_backup:'日备份',alerts:'纸面提醒服务',reconcile:'收盘补账','ack-revision':'修订复核'};
const taskStates = {ok:'完成',duplicate:'重复跳过',skipped:'窗口外跳过',holiday:'休市',fail_closed:'拦截',failed:'失败',error:'失败',started:'已启动',startup_failed:'启动失败'};

function planSnapshot(d, status, opening) {
  const kind = d?.kind || '';
  if (status === 'closed' || status === 'cancelled') return {kind, sells: [], buys: []};
  const wanted = d?.wanted || {};
  const banned = new Set(d?.banned || []);
  const sells = [], buys = [];
  if (kind === 'stop') {
    for (const symbol of (d?.exiting || [])) {
      const have = Number(opening[symbol] || 0);
      if (have > 0) sells.push({symbol, shares: have});
    }
  } else if (kind) {
    const symbols = new Set([...Object.keys(opening), ...Object.keys(wanted)]);
    for (const symbol of symbols) {
      const have = Number(opening[symbol] || 0);
      const want = Number(wanted[symbol] || 0);
      if (want < have) sells.push({symbol, shares: have - want});
      else if (want > have && d?.buy_active && !banned.has(symbol)) buys.push({symbol, shares: want - have});
    }
  }
  sells.sort((a, b) => b.shares - a.shares);
  buys.sort((a, b) => b.shares - a.shares);
  return {kind, sells, buys};
}

function planKindLabel(d, info, held) {
  const kind = d?.kind;
  if (!kind) return '参考';
  if (kind === 'hold') return info?.sells?.length ? '空信号 · 延续卖出' : held ? '空信号 · 维持持仓' : '空信号 · 维持现金';
  if (kind === 'stop') return '辅助仓退出（止损）';
  const hasWeights = Object.keys(d?.weights || {}).length > 0;
  if (kind === 'retry') return hasWeights ? '重试剩余调仓' : '重试清仓';
  if (kind === 'rebalance') {
    if (hasWeights) return '更新目标';
    return d?.signal && Object.keys(d.signal).length ? '目标清仓（信号标的受限）' : '显式清仓';
  }
  return planKinds[kind] || kind;
}

function planNote(d, info, held) {
  const hasWeights = Object.keys(d?.weights || {}).length > 0;
  if (!d?.kind) return '';
  if (d.kind === 'hold') {
    if (info?.sells?.length) return held ? '空信号，延续上一交易日剩余卖出份额。' : '空信号，当前空仓。';
    return held ? '空信号，维持当前持仓，不新增调仓。' : '空信号，当前空仓，维持现金。';
  }
  if (d.kind === 'stop') return info.sells.length ? '辅助仓触发退出条件，仅卖出，不新增买入。' : '辅助仓触发退出，当前无可卖持仓。';
  if (d.kind === 'retry') {
    if (!hasWeights) return held ? '延续上一交易日空目标，清空现有持仓。' : '延续上一交易日空目标，当前空仓。';
    return '延续上一交易日目标，继续处理剩余份额。';
  }
  if (d.kind === 'rebalance' && !hasWeights) {
    const limited = d.signal && Object.keys(d.signal).length > 0;
    if (limited) return held ? '信号标的受限，目标清空，卖出全部持仓。' : '信号标的受限，目标清空，当前空仓。';
    return held ? '显式空目标，清仓现有持仓。' : '显式空目标，当前空仓。';
  }
  return '';
}

function renderAnalysisEvidence(d) {
  const a = d?.analysis || {};
  const scores = a.scores || d?.scores || {};
  const candidates = a.candidates || {};
  const macro = a.macro || {};
  const target = a.target || d?.target || {};
  const targetText = Object.entries(target)
    .map(([symbol, weight]) => `${nameOf(symbol)} ${symbol} ${pct(weight)}`).join('、');
  const observed = d?.observed || macro.observed || {};
  const observedText = Object.entries(observed)
    .map(([name, stamp]) => `${name} ${stamp}`).join(' · ');
  const provenance = d?.provenance || {};
  const conclusion = a.no_rebalance_reason || (d?.kind === 'hold'
    ? '空信号，当前无新开仓指令。'
    : '');
  const selection = a.selection_note || (Object.keys(scores).length
    ? `合格动量候选 ${Object.keys(scores).length} 只`
    : '没有标的通过动量、趋势、期限结构与冷却期筛选');
  const facts = [
    ['计划类型', planKinds[d?.kind] || '—'],
    ...(conclusion ? [['未调仓原因', conclusion]] : []),
    ['筛选结论', selection],
    ['动量首选', d?.leader ? `${nameOf(d.leader)} ${d.leader}` : '无'],
    ['合格候选', `${Object.keys(scores).length} 只${Object.keys(scores).length ? '：' + Object.keys(scores).join('、') : ''}`],
    ['动态债券', d?.bond ? `${nameOf(d.bond)} ${d.bond}` : '现金'],
    ['VXN / VIX 分位', (() => {
      const parts = [];
      if (macro.nas != null) parts.push(`当日观测 ${(Number(macro.nas) * 100).toFixed(2)}%`);
      if (d?.nas != null) parts.push(`策略周度采用 ${(Number(d.nas) * 100).toFixed(2)}%`);
      return parts.length ? parts.join(' · ') : '—';
    })()],
    ['VIX 期限结构', macro.term === true ? '正常（未触发商品外排除）'
      : macro.term === false ? '不利（仅黄金/豆粕豁免）' : '—'],
    ['行情截至', `${d?.asof || '—'}（决策参考日 ${d?.reference_day || '—'}）`],
    ...(Object.keys(provenance).length ? [['因子来源版本', Object.entries(provenance)
      .map(([name, item]) => `${name} ${item.source || item}${item.latest ? ' @' + item.latest : ''}`).join(' · ')]] : []),
  ];
  const factHtml = facts.map(([label, value]) =>
    `<div class="evidence-item"><span>${esc(label)}</span><strong>${esc(value)}</strong></div>`).join('');
  const candidateRows = Object.entries(candidates).map(([symbol, info]) =>
    `<tr><td><div class="symbol"><strong>${esc(nameOf(symbol))}</strong><span>${esc(symbol)}</span></div></td>
      <td>${info.score == null ? '—' : Number(info.score).toFixed(4)}</td>
      <td><span class="group-tag">${info.eligible ? '合格' : '过滤'}</span></td>
      <td>${esc(info.reason || '—')}</td></tr>`).join('');
  const candidateHtml = candidateRows
    ? `<div class="table-wrap candidate-wrap"><table class="data-table">
        <thead><tr><th>核心标的</th><th>动量分</th><th>结果</th><th>原因</th></tr></thead>
        <tbody>${candidateRows}</tbody></table></div>`
    : '<p class="muted small">该计划由旧版本生成，未保存逐标的筛选明细；已保存证据如上。下一交易日计划将记录完整候选原因。</p>';
  return `<details class="details evidence" open>
    <summary>筛选与决策依据</summary>
    <div class="evidence-grid">${factHtml}</div>
    <p class="evidence-target"><span>${d?.kind === 'rebalance' ? '本次信号目标' : '上次调仓目标（参考）'}</span><strong>${targetText ? esc(targetText) : '无'}</strong></p>
    ${candidateHtml}
    ${observedText ? `<p class="muted small evidence-observed">海外观测：${esc(observedText)}</p>` : ''}
  </details>`;
}

function riskDisplay(s) {
  const risk = s.risk || {};
  const r = s.readiness || {};
  const paused = Number(risk.manual_paused ?? risk.paused) === 1;
  const warnings = [];
  if (Number(risk.breaker_active)) warnings.push('回撤熔断');
  if (Number(risk.pending_reconcile) || r.historical_unsettled?.length) warnings.push('待补账');
  if (paused) warnings.push('人工暂停');
  if (s.error) warnings.push(s.error.job === 'daily_backup' ? '日备份失败' : '任务失败');
  const stages = {holiday:'休市', waiting:'待执行', running:'纸面运行', settled:'已结算',
    cancelled:'已取消', overdue:'已逾期', unverified:'待核验'};
  const stage = r.stage === 'settled' && r.minute_review
    ? '已结算 · 已复核（不计入验证）' : stages[r.stage] || '仅纸面运行';
  const pending = r.expected_window === 'prefetch' ? '预取' : phases[r.expected_window];
  if (r.stage === 'overdue') warnings.push('窗口逾期');
  if (r.reasons?.some(x => ['no_data_coverage','stale_data','incomplete_auction','incomplete_session',
    'strategy_version_mismatch','verification_failed'].includes(x))) warnings.push('数据待核验');
  const text = warnings.length ? warnings.join(' · ') :
    (r.stage === 'waiting' && pending ? stage + ' · ' + pending : stage);
  return {text, paused, warning: warnings.length > 0};
}

function renderStatus(s, positions) {
  const p = s.plan, d = p?.diagnostics;
  const state = planStates[p?.status] || '参考';
  const closed = p?.status === 'closed' || p?.status === 'cancelled';
  const actual = s.closing_positions ?? positions;
  const opening = actual ?? d?.opening ?? {};
  const held = Object.values(opening).some(x => Number(x) > 0);
  const info = planSnapshot(d, p?.status, opening);
  const kind = planKindLabel(d, info, held);
  let html = '';
  if (s.error) {
    const at = s.error.at ? fmtTime(s.error.at) : '';
    const title = s.error.job === 'daily_backup' ? '日备份失败' : '已拦截';
    html += `<div class="notice warning" role="status"><span>${title}${at ? ' · ' + esc(at) : ''}</span><span>${esc(s.error.reason)}</span></div>`;
  }
  if (p) {
    $('plan-tag').textContent = state + (d?.kind ? ' · ' + kind : '');
    const weights = Object.entries(p.weights || {}).sort((a, b) => b[1] - a[1]);
    html += `<div class="plan-top"><span class="status-badge paper">${esc(state)}</span><span class="status-badge">${esc(kind)}</span></div>
      <p class="plan-meta"><span>行情截至 ${esc(d?.asof || '—')}</span><span>上次调仓信号 ${esc(d?.reference_day || '—')}</span></p>`;
    html += `<div class="highlight-grid">
      <div class="highlight"><span>动量首选</span><strong>${d?.leader ? esc(nameOf(d.leader)) : '无'}</strong><small>${d?.leader ? esc(d.leader) : '无动量首选'}</small></div>
      <div class="highlight"><span>动态债券</span><strong>${d?.bond ? esc(nameOf(d.bond)) : '现金'}</strong><small>${d?.bond ? esc(d.bond) : '无合格债券'}</small></div>
    </div>`;
    const note = closed
      ? (actual == null ? '' : (held ? '账本仍有持仓。' : '账本显示当前空仓。'))
      : planNote(d, info, held);
    if (note) html += `<p class="muted small">${esc(note)}</p>`;
    if (d) html += renderAnalysisEvidence(d);
    if (!closed && !riskDisplay(s).warning && (info.sells.length || info.buys.length)) {
      const parts = [];
      if (info.sells.length) parts.push('待卖 ' + info.sells.map(x => `${esc(nameOf(x.symbol))} ${esc(x.shares)} 份`).join('、'));
      if (info.buys.length) parts.push('待买 ' + info.buys.map(x => `${esc(nameOf(x.symbol))} ${esc(x.shares)} 份`).join('、'));
      html += `<p class="muted small">${parts.join('；')}</p>`;
    }
    if (weights.length) {
      html += `<p class="subheading">目标权重 · 合计 ${pct(weights.reduce((sum, [, w]) => sum + Number(w), 0))}</p>
        <div class="weight-list">` + weights.map(([code, weight]) => {
          const percent = Math.max(0, Math.min(100, Number(weight) * 100));
          return `<div class="weight-row">
            <div class="weight-name"><strong>${esc(nameOf(code))}</strong><span>${esc(code)}</span></div>
            <div class="bar-track" aria-hidden="true"><span class="bar-fill" style="width:${percent.toFixed(2)}%"></span></div>
            <span class="weight-pct">${pct(weight)}</span>
          </div>`;
        }).join('') + '</div>';
    } else if (!note) {
      html += '<div class="empty">暂无目标权重</div>';
    }
    if (d?.source) {
      const sources = Object.entries(d.source).map(([k, v]) => {
        const observed = d.observed?.[k] || (k === 'VXN' ? d.observed?.ratio : k.startsWith('VIX') ? d.observed?.term : '');
        return `<div class="source-item"><span>${esc(k)} · ${esc(v)}</span><span>${esc(observed || '—')}</span></div>`;
      }).join('');
      html += `<details class="details"><summary>数据来源及截止日</summary><div class="source-list">${sources}</div></details>`;
    }
  } else {
    $('plan-tag').textContent = s.error ? '已拦截' : '暂无计划';
    html += '<div class="empty">当日暂无有效计划</div>';
  }
  $('plan').innerHTML = html;
  const {text, paused, warning} = riskDisplay(s);
  $('risk-summary').textContent = text;
  $('risk-summary').classList.toggle('warning', warning);
  $('pause').textContent = paused ? '解除人工暂停' : '暂停纸面验证';
  $('pause').dataset.paused = paused ? '1' : '0';
  $('pause').classList.toggle('warning', paused);
  $('run-dot').classList.toggle('warning', warning);
  $('run-label').textContent = text;
}

function renderSummary(s, p) {
  const a = p.paper, d = s.plan?.diagnostics;
  $('summary-nav').textContent = a ? `${a.nav} 元` : '—';
  $('summary-cash').textContent = a ? `现金 ${a.cash} 元` : '等待当日估值';
  $('summary-leader').textContent = d?.leader || '—';
  $('summary-bond').textContent = d?.leader || d?.bond
    ? `首选 ${d.leader ? nameOf(d.leader) : '无'} · 债券 ${d.bond ? nameOf(d.bond) + ' ' + d.bond : '现金'}`
    : '等待今日信号';
  $('summary-sessions').textContent = `${s.sessions} / 60`;
  $('summary-drawdown').textContent = s.max_drawdown == null ? '分钟回撤待收盘' : `分钟回撤 ${pct(s.max_drawdown)}`;
  const {text, warning} = riskDisplay(s);
  $('summary-risk').textContent = text;
  $('summary-risk').classList.toggle('paused', warning);
  $('summary-asof').textContent = d?.asof ? `行情截至 ${d.asof}` : (s.error ? '等待故障恢复' : '等待当日行情');
}

function renderOrders(o, s) {
  $('orders').innerHTML = o.stages.length ? `<div class="timeline">` + o.stages.map(r => {
    const blocked = r.blocked || [];
    const notes = [];
    if (r.unverified) notes.push(`<div class="stage-warn">缺少竞价记录 ${esc(r.unverified)} 条</div>`);
    if (r.minute_review) {
      notes.push(`<div>分钟数据已自动复核，净值最大差额 ${esc(r.minute_review.max_nav_delta)} 元</div>`);
    } else if (r.phase === 'close' && blocked.includes('minute_revision')) {
      notes.push(r.reviewed ? '<div>分钟证据变更，已完成复核</div>' : '<div class="stage-warn">分钟证据变更，需复核收盘证据</div>');
    }
    if (r.complete === false) notes.push('<div class="stage-warn">该日不计入验证进度</div>');
    const unresolved = blocked.filter(x => x !== 'minute_revision' || !r.reviewed);
    if (unresolved.length) notes.push(`<div class="stage-error">风控已拦截 ${esc(unresolved.length)} 项</div>`);
    return `<div class="stage">
      <div class="stage-head"><span class="phase">${esc(phases[r.phase] || r.phase)}</span><span class="stage-time">${esc(fmtTime(r.at))}</span></div>
      <div class="stage-stats"><span>模拟申报 <b>${esc(r.attempts)}</b></span><span>模拟成交 <b>${esc(r.receipts)}</b></span></div>
      ${notes.join('')}
    </div>`;
  }).join('') + '</div>' : '<div class="empty">等待本日行情与阶段任务</div>';
  const delivery = s?.delivery;
  if (delivery) {
    const checks = delivery.checks || {};
    $('delivery').textContent = '飞书纸面提醒 · 已受理 ' + delivery.accepted +
      ' 条，发送中 ' + delivery.sending + ' 条，失败 ' + delivery.failed +
      ' 条，待核实 ' + (delivery.unknown || 0) + ' 条，重试 ' + delivery.retries + ' 次' +
      (Object.keys(checks).some(k => checks[k]) ?
        ` · 分钟已查 ${checks.checked || 0}，等待 ${checks.waiting || 0}，失败 ${checks.failed || 0}，漏检 ${checks.missed || 0}，事后核对 ${checks.recovered || 0}` : '') +
      (delivery.last ? ' · 最近更新 ' + fmtTime(delivery.last).slice(11, 19) : '');
  } else {
    $('delivery').textContent = '';
  }
}

function renderPortfolio(p) {
  const a = p.paper;
  if (!a) {
    $('portfolio').innerHTML = '<div class="empty">等待当日价格，暂不估值</div>';
    return;
  }
  const positions = Object.entries(a.positions || {});
  const positionHtml = positions.length ? `<div class="positions">` + positions.map(([s, n]) =>
    `<div class="position-row"><span>${esc(nameOf(s))} · ${esc(s)}</span><span>${esc(n)} 份</span></div>`).join('') + '</div>'
    : '<div class="empty">当前空仓</div>';
  $('portfolio').innerHTML = `<div class="metric-row">
      <div class="metric-box"><span class="metric-label">账户净值</span><span class="metric-value">${esc(a.nav)}<span class="metric-unit">元</span></span></div>
      <div class="metric-box"><span class="metric-label">可用现金</span><span class="metric-value">${esc(a.cash)}<span class="metric-unit">元</span></span></div>
    </div>
    <div class="portfolio-meta"><span>盈利周期 ${esc(a.wins)}/${esc(a.closed)}</span><span>完整周期胜率 ${a.closed ? pct(a.win_rate) : '待统计'}</span></div>
    ${positionHtml}
    <p class="muted small" style="margin:12px 0 0">估值时间 ${esc(p.asof || '等待当日行情')}</p>`;
}

function renderProgress(s) {
  const sessions = Math.max(0, Math.min(60, Number(s.sessions) || 0));
  const percent = sessions / 60 * 100;
  const drawdown = s.max_drawdown == null ? '待收盘' : pct(s.max_drawdown);
  $('progress').innerHTML = `<div class="progress-head"><strong>${sessions}<span>/ 60</span></strong><em>${percent.toFixed(0)}%</em></div>
    <div class="progress-track" role="progressbar" aria-label="纸面验证进度" aria-valuemin="0" aria-valuemax="60" aria-valuenow="${sessions}"><span class="progress-fill" style="width:${percent.toFixed(2)}%"></span></div>
    <div class="progress-meta"><span>分钟最大回撤</span><strong>${drawdown}</strong></div>`;
}

function renderPool(status, p) {
  const weights = status.plan?.weights || {};
  const positions = p.paper?.positions || {};
  const rows = (status.pool || []).map(item => {
    const weight = weights[item.symbol];
    const shares = Number(positions[item.symbol] || 0);
    const active = (weight || 0) > 0 || shares > 0;
    const weightHtml = weight == null ? '<span class="holding zero">—</span>' :
      `<div class="weight-cell"><span>${pct(weight)}</span><div class="bar-track" aria-hidden="true">${weight > 0 ? `<span class="bar-fill" style="width:${Math.min(100, weight * 100).toFixed(2)}%"></span>` : ''}</div></div>`;
    return `<tr${active ? ' class="active"' : ''}>
      <td><div class="symbol"><strong>${esc(item.name)}</strong><span>${esc(item.symbol)}</span></div></td>
      <td><span class="group-tag">${esc(item.group)}</span></td>
      <td>${weightHtml}</td>
      <td><span class="holding${shares ? '' : ' zero'}">${shares ? esc(shares) + ' 份' : '—'}</span></td>
    </tr>`;
  }).join('');
  $('pool').innerHTML = rows ? `<div class="pool-summary"><span>共 ${status.pool.length} 只 ETF</span><span>风险池 12 只</span><span>债券池 3 只</span></div>
    <div class="table-wrap"><table class="data-table">
      <thead><tr><th>标的</th><th>分组</th><th>目标权重</th><th>持仓</th></tr></thead>
      <tbody>${rows}</tbody>
    </table></div>` : '<div class="empty">策略池暂不可用</div>';
}

function renderHistory(h) {
  const plans = (h.plans || []).slice(0, 10).map(p =>
    `<div class="history-row"><span>${esc(p.plan_date)}</span><span>${esc(planStates[p.status] || p.status)} · 债券 ${esc(p.bond_pick ? nameOf(p.bond_pick) : '现金')}</span></div>`).join('')
    || '<div class="empty">暂无历史计划</div>';
  const fills = (h.fills || []).slice(0, 10).map(f =>
    `<div class="history-row"><span>${esc(f.trade_date)} ${esc(f.trade_time)}</span><span>${esc(f.side)} ${esc(nameOf(f.symbol))} ${esc(f.shares)}@${esc(f.price)}</span></div>`).join('')
    || '<div class="empty">暂无纸面成交</div>';
  $('history').innerHTML = `<div class="history-grid">
    <div><h3>最近计划</h3><div class="history-list">${plans}</div></div>
    <div><h3>最近成交</h3><div class="history-list">${fills}</div></div>
  </div>`;
}

function renderLogs(l) {
  const rows = (l?.rows || []).map(r => {
    const s = r.summary || {};
    const notes = [];
    if (s.orders != null) notes.push(`申报 ${s.orders}`);
    if (s.fills != null) notes.push(`成交 ${s.fills}`);
    if (Array.isArray(s.blocked) && s.blocked.length) notes.push(`拦截 ${s.blocked.length}`);
    if (['close', 'reconcile'].includes(r.job) && Array.isArray(s.blocked) && s.blocked.includes('minute_revision')) notes.push('分钟证据变更，收盘时需复核');
    if (s.skipped) notes.push('非观察窗口');
    if (s.slot) notes.push(`时段 ${s.slot}`);
    if (s.channel) notes.push(`渠道 ${s.channel}`);
    if (s.reason) notes.push(s.reason);
    const elapsed = r.elapsed_ms == null ? '' : ` · ${r.elapsed_ms}ms`;
    return `<div class="history-row"><span>${esc(fmtTime(r.at).slice(11, 19))} · ${esc(jobs[r.job] || r.job)}</span><span>${esc(taskStates[r.status] || r.status)}${esc(elapsed)}${notes.length ? ' · ' + esc(notes.join(' / ')) : ''}</span></div>`;
  }).join('') || '<div class="empty">该日暂无执行日志</div>';
  $('logs').innerHTML = `<div class="history-list">${rows}</div>`;
}

function renderBacktest(b) {
  const m = b.metrics || {};
  $('backtest').innerHTML = `<div class="metric-grid">
      <div class="metric-box"><span class="metric-label">年化收益</span><strong class="metric-value">${pct(m.cagr)}</strong></div>
      <div class="metric-box"><span class="metric-label">分钟最大回撤</span><strong class="metric-value">${(Number(m.minute_drawdown) * 100).toFixed(3)}%</strong></div>
      <div class="metric-box"><span class="metric-label">收益回撤比</span><strong class="metric-value">${Number(m.minute_ratio).toFixed(3)}</strong></div>
      <div class="metric-box"><span class="metric-label">完整周期胜率</span><strong class="metric-value">${pct(m.win_rate)}</strong><span class="metric-unit">${esc(m.wins)}/${esc(m.closed)}</span></div>
    </div>
    <p class="backtest-note">${esc(b.note)}</p>`;
}

$('login-form').addEventListener('submit', login);
$('logout').addEventListener('click', logout);
$('refresh').addEventListener('click', refresh);
$('date').addEventListener('change', refresh);
$('pause').addEventListener('click', async () => {
  const paused = $('pause').dataset.paused === '1';
  try {
    await api('api/dbp/control', {method: 'POST', body: JSON.stringify({paused: !paused, reason: 'ui_toggle'})});
    refresh();
  } catch (e) {
    $('risk-summary').textContent = '操作失败: ' + e.message;
  }
});

function updateClock() {
  const stamp = new Date().toLocaleTimeString('zh-CN', {hour12: false, timeZone: 'Asia/Shanghai'});
  if ($('clock')) $('clock').textContent = stamp;
}
updateClock();
setInterval(updateClock, 30000);

(async function init() {
  try {
    const s = await (await fetch('api/dbp/session', {credentials: 'same-origin'})).json();
    if (s.authenticated) { csrf = s.csrf; showApp(s.username); } else showLogin();
  } catch (e) { showLogin(); }
})();
