let csrf = null;
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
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
    csrf = r.csrf; showApp(r.username);
  } catch (e) { $('login-error').textContent = '登录失败: ' + e.message; }
}
async function logout() {
  try { await api('api/dbp/logout', {method: 'POST', body: '{}'}); } catch (e) {}
  csrf = null; showLogin();
}
async function refresh() {
  const date = $('date').value;
  try {
    const [status, orders, portfolio, history, backtest] = await Promise.all([
      api('api/dbp/status?date=' + date), api('api/dbp/orders?date=' + date),
      api('api/dbp/portfolio?date=' + date), api('api/dbp/history?limit=50'), api('api/dbp/backtest')
    ]);
    renderStatus(status); renderOrders(orders); renderPortfolio(portfolio); renderPool(status, portfolio); renderHistory(history); renderBacktest(backtest);
  } catch (e) {
    for(const id of ['orders','portfolio','pool','history','progress','backtest','delivery']) $(id).replaceChildren();
    $('plan').textContent='读取失败，请刷新重试';
  }
}
const phases = {preopen:'盘前',auction:'竞价采集',open:'开盘确认',followup:'首轮撮合',close:'收盘核验'};
function renderStatus(s) {
  const p=s.plan, d=p?.diagnostics;
  const types={rebalance:'更新目标',retry:'继续处理剩余份额',stop:'辅助仓退出',hold:'维持持仓，无新调仓'};
  const state={paper:'模拟中',closed:'已结算',cancelled:'已取消'};
  $('plan').innerHTML=s.error ? '<p class="error">已拦截 · '+esc(s.error.reason)+'</p>' : '';
  $('plan').innerHTML+=p ? `<p><b>${state[p.status]||'参考'}</b> · ${types[d.kind]||'无新调仓'}</p>
     <p class="muted">行情截至 ${esc(d.asof)} · 上次调仓信号 ${esc(d.reference_day)}</p>
     <p>动量首选 ${esc(d.leader||'无')} · 债券 ${esc(d.bond||'现金')}</p>
     ${Object.entries(p.weights).map(([k,v])=>'<div>'+esc(k)+' · '+(v*100).toFixed(2)+'%</div>').join('')}
     <details><summary>数据来源及截止日</summary>${Object.entries(d.source||{}).map(([k,v])=>'<p>'+esc(k)+' · '+esc(v)+' '+esc(d.observed?.[k] || (k==='VXN'?d.observed?.ratio:k.startsWith('VIX')?d.observed?.term:''))+'</p>').join('')}</details>` : '<p>当日暂无有效计划</p>';
  $('progress').innerHTML=`<p><b>${s.sessions} / 60</b> 个完整交易日</p><progress max="60" value="${s.sessions}"></progress>
    <p>分钟最大回撤 ${s.max_drawdown==null?'待收盘':(s.max_drawdown*100).toFixed(2)+'%'}</p>`;
  const delivery = s.delivery;
  if (delivery) {
    $('delivery').textContent = '飞书纸面提醒 · 已受理 ' + delivery.accepted +
      ' 条，发送中 ' + delivery.sending + ' 条，失败 ' + delivery.failed +
      ' 条，重试 ' + delivery.retries + ' 次' +
      (delivery.last ? ' · 最近更新 ' + delivery.last.slice(11,19) : '');
  }
  $('risk-summary').textContent=Number(s.risk.paused)?'已暂停':'仅纸面运行';
  $('pause').textContent=Number(s.risk.paused)?'恢复纸面验证':'暂停纸面验证';
  $('pause').dataset.paused=s.risk.paused;
}
function renderOrders(o) {
  $('orders').innerHTML=o.stages.length ? o.stages.map(r=>`<p><b>${phases[r.phase]}</b> · 模拟申报 ${r.attempts} · 成交 ${r.receipts}
    ${r.unverified?' · 缺少竞价记录 '+r.unverified:''} ${r.complete===false?'该日不计入验证进度':''} ${r.blocked.length?'风控已拦截':''}</p>`).join('') : '<p>等待本日行情</p>';
}
function renderPortfolio(p) {
  const a=p.paper;
  $('portfolio').innerHTML=a ? `<p>净值 <b>${esc(a.nav)} 元</b> · 现金 ${esc(a.cash)} 元</p>
    <p>盈利周期 ${a.wins}/${a.closed} · 胜率 ${a.closed?(100*a.win_rate).toFixed(2)+'%':'待统计'}</p>
    <p>${Object.entries(a.positions).map(([s,n])=>esc(s)+' · '+n+' 份').join('<br>')||'当前空仓'}</p>
    <p class="muted">估值时间 ${esc(p.asof||'等待当日行情')}</p>` : '<p>等待当日价格，暂不估值</p>';
}
function renderPool(status, p) {
  const weights = status.plan?.weights || {};
  const positions = p.paper?.positions || {};
  const rows = (status.pool || []).map(item => {
    const weight = weights[item.symbol];
    const shares = Number(positions[item.symbol] || 0);
    const active = (weight || 0) > 0 || shares > 0;
    return `<tr${active?' class="active"':''}><td>${esc(item.symbol)}</td><td>${esc(item.name)}</td>
      <td>${esc(item.group)}</td><td>${weight==null?'—':(weight*100).toFixed(2)+'%'}</td>
      <td>${shares || '—'}</td></tr>`;
  }).join('');
  $('pool').innerHTML = rows ? `<table><tr><th>代码</th><th>名称</th><th>分组</th><th>目标</th><th>持仓</th></tr>${rows}</table>` : '<p>策略池暂不可用</p>';
}
function renderHistory(h) {
  $('history').innerHTML = `<h3>最近计划</h3><ul>${h.plans.slice(0, 10).map(p=>`<li>${esc(p.plan_date)} · ${esc(p.status)} · 债券 ${esc(p.bond_pick)}</li>`).join('')}</ul>
    <h3>最近成交</h3><ul>${h.fills.slice(0, 10).map(f=>`<li>${esc(f.trade_date)} ${esc(f.trade_time)} ${esc(f.side)} ${esc(f.symbol)} ${f.shares}@${esc(f.price)}</li>`).join('')}</ul>`;
}
function renderBacktest(b) {
  const m = b.metrics;
  $('backtest').innerHTML = `<table><tr><th>指标</th><th>冻结回测</th></tr>
    <tr><td>年化</td><td>${(m.cagr*100).toFixed(2)}%</td></tr>
    <tr><td>分钟最大回撤</td><td>${(m.minute_drawdown*100).toFixed(3)}%</td></tr>
    <tr><td>收益回撤比</td><td>${m.minute_ratio.toFixed(3)}</td></tr>
    <tr><td>完整周期胜率</td><td>${(m.win_rate*100).toFixed(2)}% (${m.wins}/${m.closed})</td></tr></table>
    <p class="muted">${esc(b.note)}</p>`;
}
$('login-form').addEventListener('submit', login);
$('logout').addEventListener('click', logout);
$('refresh').addEventListener('click', refresh);
$('date').addEventListener('change', refresh);
$('pause').addEventListener('click', async () => {
  const paused = $('pause').dataset.paused === '1';
  await api('api/dbp/control', {method: 'POST', body: JSON.stringify({paused: !paused, reason: 'ui_toggle'})});
  refresh();
});
(async function init() {
  try {
    const s = await (await fetch('api/dbp/session', {credentials: 'same-origin'})).json();
    if (s.authenticated) { csrf = s.csrf; showApp(s.username); } else showLogin();
  } catch (e) { showLogin(); }
})();
