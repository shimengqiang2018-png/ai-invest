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
    renderStatus(status); renderOrders(orders); renderPortfolio(portfolio); renderHistory(history); renderBacktest(backtest);
  } catch (e) { console.error(e); }
}
function renderStatus(s) {
  const p = s.plan;
  $('plan').innerHTML = p ? `<p class="muted">生成时间 ${esc(p.created_at)} · 数据截止 ${esc(p.data_asof)}</p>
    <p>状态：<b>${esc(p.status)}</b> · 动态债券：<b>${esc(p.bond_pick)}</b></p>
    <table><tr><th>标的</th><th>目标权重</th></tr>${Object.entries(p.weights).sort((a,b)=>b[1]-a[1]).map(([k,v])=>`<tr><td>${esc(k)}</td><td>${(v*100).toFixed(2)}%</td></tr>`).join('')}</table>`
    : '<p class="muted">当日暂无计划（盘前任务未运行或 fail-closed）</p>';
  const r = s.risk;
  $('risk-summary').textContent = `峰值 ${r.peak_nav} · 回撤 ${(Number(r.last_drawdown)*100).toFixed(2)}% · ${Number(r.paused) ? '已暂停' : '运行中'}`;
  $('pause').textContent = Number(r.paused) ? '恢复生成' : '暂停生成';
  $('pause').dataset.paused = Number(r.paused);
}
function renderOrders(o) {
  const rows = o.orders || [];
  $('orders').innerHTML = rows.length ? `<table><tr><th>窗口</th><th>方向</th><th>标的</th><th>数量</th><th>限价</th><th>状态</th></tr>
    ${rows.map(r => `<tr><td>${esc(r.window)}</td><td>${esc(r.side)}</td><td>${esc(r.symbol)}</td><td>${r.shares}</td><td>${esc(r.limit_price)}</td><td>${esc(r.status)}</td></tr>`).join('')}</table>`
    : '<p class="muted">暂无委托建议</p>';
}
function renderPortfolio(p) {
  const row = (label, x) => `<tr><td>${label}</td><td>${x.nav}</td><td>${(Number(x.drawdown)*100).toFixed(3)}%</td><td>${x.cash}</td><td>${x.wins}/${x.closed} (${(x.win_rate*100).toFixed(1)}%)</td></tr>`;
  $('portfolio').innerHTML = `<table><tr><th>账户</th><th>净值</th><th>回撤</th><th>现金</th><th>胜率周期</th></tr>${row('手动实盘', p.manual)}${row('纸面', p.paper)}</table>
    <p class="muted">手动持仓：${esc(JSON.stringify(p.manual.positions))}</p>`;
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
$('fill-form').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  const body = {account: $('fill-account').value, side: $('fill-side').value, symbol: $('fill-symbol').value.trim(),
    shares: Number($('fill-shares').value), price: $('fill-price').value, note: $('fill-note').value,
    trade_date: $('date').value, idempotency_key: crypto.randomUUID ? crypto.randomUUID() : String(Date.now())};
  if ($('fill-fee').value) body.fee = $('fill-fee').value;
  try { await api('api/dbp/fills', {method: 'POST', body: JSON.stringify(body)}); $('fill-msg').textContent = '已登记'; $('fill-form').reset(); refresh(); }
  catch (e) { $('fill-msg').textContent = '失败: ' + e.message; }
});
(async function init() {
  try {
    const s = await (await fetch('api/dbp/session', {credentials: 'same-origin'})).json();
    if (s.authenticated) { csrf = s.csrf; showApp(s.username); } else showLogin();
  } catch (e) { showLogin(); }
})();
