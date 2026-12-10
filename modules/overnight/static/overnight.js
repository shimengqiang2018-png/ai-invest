const byId = id => document.getElementById(id);
const currency = amount => Number(amount).toFixed(2);
let snapshot = null;

async function read(path) {
  const response = await fetch(path, { cache: 'no-store' });
  if (response.status === 401) {
    location.assign('/');
    throw new Error('请先登录');
  }
  const text = await response.text();
  let value;
  try { value = JSON.parse(text); }
  catch (_) {
    if ([502, 503, 504].includes(response.status)) throw new Error(`服务暂不可用（HTTP ${response.status}），请稍后重试`);
    throw new Error(`服务器返回了非JSON响应（HTTP ${response.status}），请刷新后重试`);
  }
  if (!response.ok) throw new Error(value.error || '暂时无法读取结果');
  return value;
}

function showTable(id, rows) {
  const table = byId(id);
  const body = table.tBodies[0];
  body.replaceChildren();
  for (const fields of rows) {
    const row = body.insertRow();
    for (const text of fields) row.insertCell().textContent = text;
  }
  table.hidden = rows.length === 0;
}

/* 当天尾盘交易信号：与下方历史筛选完全独立，只读取 status 的 live_tail 字段。 */
const LT_STATUS = {not_started:'等待首次尾盘扫描', preparing:'行情准备中', ready:'数据就绪，等待规则时点',
  running:'尾盘信号计算中…', signals:'已生成当天尾盘信号', no_signal:'按规则无通过候选',
  data_unavailable:'行情数据不可用，停止判断', partial:'数据覆盖不完整，仅供参考',
  expired:'信号已过期', market_closed:'当前休市，无当天实时信号', failed:'尾盘信号生成失败'};
const LT_DELIVERY = {pending:'等待飞书受理', sent:'飞书已受理（非成交确认）', failed:'发送失败', unknown:'受理未确认，请查看工作台', disabled:'通知未启用'};
const LT_PLAN = {pending:'待人工决策', ready:'待人工决策', reference:'参考', manual:'待人工决策', needs_account_inputs:'待输入账户资金测算仓位', sized:'已测算条件仓位', no_trade:'不形成仓位'};

const hasNum = value => value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value));
const ltTime = value => String(value).replace('T', ' ').slice(0, 19);
const fmtPrice = value => hasNum(value) ? currency(value) : '—';
const fmtPct = value => hasNum(value) ? `${Number(value).toFixed(2)}%` : '—';
const fmtRatio = value => hasNum(value) ? Number(value).toFixed(2) : '—';
function todayISO(now = new Date()) {
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  }).formatToParts(now);
  const value = type => parts.find(part => part.type === type).value;
  return `${value('year')}-${value('month')}-${value('day')}`;
}

function liveTailExpired(result, now = new Date()) {
  if (result.status === 'expired' || result.current_day === false) return true;
  if (result.day && result.day !== todayISO(now)) return true;
  const deadline = result.deadline || '14:55';
  const expires = /^\d{4}-\d{2}-\d{2}$/.test(result.day || '') && /^\d{2}:\d{2}$/.test(deadline)
    ? Date.parse(`${result.day}T${deadline}:00+08:00`) : NaN;
  return Number.isFinite(expires) && now.getTime() >= expires;
}

function renderLiveTail(result) {
  const banner = byId('live-tail-banner');
  const statusEl = byId('live-tail-status');
  const meta = byId('live-tail-meta');
  const coverage = byId('live-tail-coverage');
  const delivery = byId('live-tail-delivery');
  banner.hidden = true;
  banner.textContent = '';
  meta.textContent = '';
  coverage.textContent = '';
  delivery.textContent = '';
  showTable('live-tail-rows', []);
  if (!result || typeof result !== 'object') {
    statusEl.textContent = '当天尾盘信号尚未接入 / 等待数据。';
    return;
  }
  const status = result.status;
  const day = result.day || '';
  const stale = liveTailExpired(result);
  const reason = result.reason ? ` · ${result.reason}` : '';
  statusEl.textContent = `${LT_STATUS[status] || status || '等待数据'}${result.at ? ` · 生成 ${ltTime(result.at)}` : ''}${reason}`;
  meta.textContent = `信号日 ${day || '—'} · 生成时点 ${result.at ? ltTime(result.at) : '—'} · 规则 ${result.profile || 'enhanced'} · 形态截止 ${result.cutoff || '14:50'} · 买入有效至 ${result.deadline || '14:55'}（北京时间）${result.context_note ? ` · ${result.context_note}` : ''}`;
  if (result.industry?.status === 'cached') meta.textContent += ` · 行业分类沿用${result.industry.age_days}日前快照（官方刷新未确认）`;
  if (stale) {
    banner.hidden = false;
    banner.textContent = `⚠ 过期或非当天历史结果（信号日 ${day || '—'}）：不可作为当前交易信号，仅供复盘参考。`;
  } else if (status === 'partial') {
    banner.hidden = false;
    banner.textContent = '⚠ 数据覆盖不完整：当前结果仅供参考，不可作为当天完整信号。';
  }
  const cov = result.coverage || {};
  coverage.textContent = `覆盖：目标 ${cov.target_stocks ?? '—'} 只 · 有效报价 ${cov.quote_stocks ?? '—'} 只 · 需分钟线 ${cov.minute_required ?? '—'} 只 · 完整 ${cov.minute_complete ?? '—'} 只`;
  const d = result.delivery || {};
  delivery.textContent = `通知：${LT_DELIVERY[d.status] || d.status || '状态未知'}${d.at ? ` · ${ltTime(d.at)}` : ''}${d.reason ? ` · ${d.reason}` : ''}`;
  const candidates = Array.isArray(result.candidates) ? result.candidates : [];
  showTable('live-tail-rows', candidates.map(row => {
    const structure = row.structure || {};
    const plan = row.trade_plan || {};
    const structureText = (structure.breakout_time || structure.retest_time || structure.support != null)
      ? `${structure.breakout_time || '—'} 突破 → ${structure.retest_time || '—'} 回踩；支撑 ${fmtPrice(structure.support)}`
      : '—';
    const planText = hasNum(plan.shares)
      ? `${LT_PLAN[plan.status] || plan.status || '参考'} · 参考 ${Number(plan.shares)} 股（未成交·需人工决策）`
      : (plan.status ? `${LT_PLAN[plan.status] || plan.status}（未成交·需人工决策）` : '—');
    return [
      `${row.code || ''}${row.name ? ' ' + row.name : ''}`.trim() || '—',
      row.industry || '—', fmtPrice(row.price),
      `${fmtPrice(row.current_price)}${row.quote_at ? ` · ${ltTime(row.quote_at)}` : ''}`, fmtPrice(row.limit_price),
      fmtPct(row.change_pct), fmtRatio(row.volume_ratio), structureText, planText,
    ];
  }));
}

function requirements(lines) {
  byId('data-requirements').replaceChildren(...lines.map(text => {
    const row = document.createElement('li');
    row.textContent = text;
    return row;
  }));
}

function showMode() {
  if (byId('scan-profile').value === 'enhanced') {
    byId('mode-description').textContent = '5分钟研究增强版：先看全池市场和申万行业，再确认独立K线的突破、缩量回踩、支撑企稳。参数尚未验证收益提升；缺数据停止判断。仓位需另填账户资金，不自动下单。';
    requirements(['市场覆盖至少95%，采用主板样本中位数作基准；不是官方指数。','行业覆盖至少90%，行业上涨比例至少60%。','突破、回踩、14:50确认须分属先后K线。','沿用当前股票池，行业按历史生效日期重建，存在回测偏差。']);
    return;
  }
  byId('mode-description').textContent = '独立5分钟历史观察规则，读取收盘后回填的行情，非盘中实时选股。不发送买卖提醒；未使用行业、市值和换手率过滤。';
  requirements(snapshot?.five_minute?.rules || []);
}

async function refreshStatus() {
  try {
    snapshot = await read('/api/overnight/status');
    renderLiveTail(snapshot.live_tail);
    const {status, five_minute: five, five_monitor: live} = snapshot;
    const realtime = snapshot.live_quotes;
    const providerNames = {tencent:'腾讯',eastmoney:'东财',sina:'新浪'};
    const quoteLabels = {ready:'双源时效条件通过',single_source:'仅单源，暂停判断',stale:'报价过期',
      stale_cache:'采集缓存过期',unsynchronized:'源时点不同步',price_conflict:'源价格分歧',
      identity_conflict:'标的名称分歧',excluded:'风险资格剔除',market_closed:'休市'};
    byId('realtime-status').textContent = realtime?.status === 'market_closed'
      ? '当前休市，不请求实时快照；交易时段再核验时效。'
      : `实时采集：${({running:'运行中',degraded:'部分标的有效',no_valid_quotes:'暂无双源有效报价',stale:'缓存过期',data_unavailable:'数据不可用'})[realtime?.status] || '等待数据'} · 当前时效条件通过 ${realtime?.usable_stocks || 0} 只。目标5秒轮询，盘中延迟尚未验收。`;
    byId('realtime-sources').replaceChildren(...Object.keys(providerNames).map(source => {
      const state = realtime?.providers?.[source] || {};
      const item = document.createElement('li');
      item.dataset.state = state.status || 'waiting';
      const heading = document.createElement('div');
      heading.className = 'source-heading';
      const name = document.createElement('strong');
      name.textContent = providerNames[source];
      const badge = document.createElement('span');
      badge.className = 'source-badge';
      badge.textContent = state.status === 'ok' ? '已连接' : state.status === 'partial' ? '部分有效' : state.status === 'cooldown' ? '冷却中' : realtime?.status === 'market_closed' ? '休市' : '等待采集';
      heading.append(name, badge);
      const meta = document.createElement('span');
      meta.className = 'source-meta';
      meta.textContent = state.last_error || (state.response_ms != null ? `HTTP ${state.response_ms}ms` : '双源校验');
      item.append(heading, meta);
      return item;
    }));
    showTable('realtime-rows',(realtime?.rows || []).map(row => [
      `${row.code} ${row.name || ''}`,quoteLabels[row.status] || row.status,
      (row.source_quotes || []).map(q => `${providerNames[q.source]} ${currency(q.price)}`).join(' / ') || '—',
      row.max_age_seconds != null ? `${Number(row.max_age_seconds).toFixed(1)}秒` : '—',
      row.spread_pct != null ? `${Number(row.spread_pct).toFixed(2)}%` : '—',
    ]));
    const liveLabels = {ok: '监测运行中', partial: '部分数据不可用', stale: '数据已过期，停止判断',
      market_closed: '当前休市，等待下一交易时段', not_started: '等待首次定时运行',
      cooldown: '行情源冷却中', source_error: '行情源异常，冷却后重试', data_unavailable: '监测池数据不足',
      calendar_unavailable: '交易日历尚未覆盖当前年份'};
    byId('monitor-status').textContent = `${liveLabels[live?.status] || '等待数据'}${live?.at ? ` · 更新 ${live.at.replace('T', ' ').slice(0, 19)}` : ''}${live?.reason ? ` · ${live.reason}` : ''}`;
    const pool = live?.pool;
    byId('monitor-pool').textContent = pool
      ? `日线截止 ${pool.as_of} · 原始主板池 ${pool.target_stocks} 只 · 日线不足 ${pool.missing_daily} 只 · 预筛符合 ${pool.qualified_stocks} 只 · 本轮监测上限 ${pool.limit} 只`
      : '监测池只使用上一交易日及此前日线生成；休市期间不请求盘中行情。';
    const one = snapshot.recent_one;
    const oneLabels = {ok:'最近采集完成', partial:'部分采集完成', market_closed:'休市，保留近期归档',
      not_started:'等待首次采集', cooldown:'行情源冷却中', source_error:'行情源异常', internal_error:'采集程序异常',
      data_unavailable:'采集数据暂不可用', stale:'采集状态已过期'};
    const archive = one?.archive || {};
    byId('live-summary-value').textContent = realtime?.status === 'market_closed' ? '休市' : `${realtime?.usable_stocks || 0} / ${realtime?.codes?.length || 0}`;
    byId('live-summary-note').textContent = realtime?.status === 'market_closed' ? '交易时段自动恢复观察' : '通过时效条件的观察标的';
    byId('one-summary-value').textContent = `${Number(archive.rows || 0).toLocaleString('zh-CN')} 根`;
    byId('one-summary-note').textContent = `${archive.stocks || 0} 只 · ${archive.latest_day || '尚无归档'}`;
    byId('five-summary-value').textContent = `${Number(five?.stocks_with_bars || 0).toLocaleString('zh-CN')} 只`;
    byId('five-summary-note').textContent = `最近日期 ${five?.latest_day || '尚无行情'}`;
    byId('recent-one-status').textContent = `近期1分钟（腾讯归档）：${oneLabels[one?.status] || '等待数据'} · 已归档 ${archive.stocks || 0} 只 / ${archive.rows || 0} 根 · 日期 ${archive.first_day || '—'} 至 ${archive.latest_day || '—'}。每半小时拉取；腾讯无分钟成交额，此处仅展示独立观察数据。`;
    const backups = Object.entries(one?.backup_archives || {}).map(([source,a]) => `${providerNames[source] || source} ${a.stocks || 0}只/${a.rows || 0}根`);
    if (backups.length) byId('recent-one-status').textContent += ` 备用源独立归档：${backups.join('；')}。`;
    const rowLabels = {ok:'已完成', stale:'过期，停止判断', excluded:'资格剔除', source_error:'行情异常'};
    showTable('monitor-rows', (live?.rows || []).map(row => [
      `${row.code} ${row.name || ''}`, live.status === 'market_closed' ? '历史快照' : rowLabels[row.status] || row.status,
      row.latest_bar || '—', row.price != null ? currency(row.price) : '—',
      row.bar_change_pct != null ? `${Number(row.bar_change_pct).toFixed(2)}%` : '—',
      row.volume_ratio != null ? Number(row.volume_ratio).toFixed(2) : '—',
    ]));
    if (!byId('scan-date').value) {
      byId('scan-date').value = five?.latest_day || snapshot.suggested_day || '';
    }
    byId('coverage').textContent = [
      `5分钟历史：${five?.stocks_with_bars || 0}只股票曾有数据，最近日期 ${five?.latest_day || '尚无'}`,
      `最新主板非ST池：${snapshot.universe?.stocks || 0}只 · 更新 ${snapshot.universe?.updated_at || '尚无'}`,
      '历史筛选沿用最新股票信息，不代表严格时点回测',
    ].join('。');
    const labels = {update: '日线更新'};
    byId('job-status').replaceChildren(...Object.entries(status).filter(([kind]) => kind === 'update').map(([kind, state]) => {
      const row = document.createElement('li');
      let detail = state.detail;
      try {
        const update = JSON.parse(detail);
        if (update.daily_rows != null) detail = `${update.day} · 已有 ${update.daily_rows} 只日线（${update.source || '已落库'}）`;
      } catch (_) { /* Worker messages are also valid plain text. */ }
      row.textContent = `${labels[kind] || kind} · ${state.at.replace('T', ' ').slice(0, 19)} · ${detail}`;
      return row;
    }));
    if (!byId('data-requirements').children.length) showMode();
  } catch (error) {
    byId('coverage').textContent = error.message;
    renderLiveTail(null);
  }
}

byId('scan-form').addEventListener('submit', async event => {
  event.preventDefault();
  const button = byId('scan-button');
  button.disabled = true;
  byId('scan-date').disabled = true;
  byId('scan-profile').disabled = true;
  byId('scan-context').textContent = '';
  showTable('candidates', []);
  byId('scan-status').textContent = '筛选中…';
  try {
    const query = new URLSearchParams({date: byId('scan-date').value, mode: '5m', profile: byId('scan-profile').value});
    let result;
    do {
      result = await read(`/api/overnight/scan?${query}`);
      if (result.job_id) query.set('job', result.job_id);
      if (['running', 'busy'].includes(result.status)) {
        const progress = result.progress;
        byId('scan-status').textContent = progress?.total
          ? `筛选中：已处理 ${progress.processed}/${progress.total} 只…`
          : result.reason || '正在筛选…';
        await new Promise(resolve => setTimeout(resolve, 2000));
      }
    } while (['running', 'busy'].includes(result.status));
    byId('scan-status').textContent = result.reason ||
      (result.candidates.length ? `入选 ${result.candidates.length} 只` : '无合格标的');
    const market = result.market;
    byId('scan-context').textContent = market ? `${market.benchmark} · 有效 ${market.paired_stocks}/${market.expected_stocks} 只 · 覆盖 ${(Number(market.coverage)*100).toFixed(2)}%${market.breadth != null ? ` · 上涨比例 ${(Number(market.breadth)*100).toFixed(2)}% · 成交额比 ${Number(market.amount_ratio).toFixed(2)}` : ''}。${result.industry?.note || ''}` : '';
    requirements([...(result.limitations || []), ...(result.rules || [])]);
    showTable('candidates', result.candidates.map(row => [
      `${row.code} ${row.name}`, row.industry, currency(row.price), currency(row.limit_price),
      `${row.above_vwap_minutes}/${row.tail_bar_count} 根5分钟线`,
      `${Number(row.pullback_pct).toFixed(2)}%`,
      row.structure ? `${row.structure.breakout_time}突破 → ${row.structure.retest_time}回踩 → 14:50确认；支撑 ${currency(row.structure.support)}；待输入资金测算仓位，未确认成交` : '—',
    ]));
  } catch (error) {
    byId('scan-status').textContent = error.message;
  } finally {
    button.disabled = false;
    byId('scan-date').disabled = false;
    byId('scan-profile').disabled = false;
  }
});

byId('scan-profile').addEventListener('change', () => {
  showMode();
  showTable('candidates', []);
  byId('scan-context').textContent = '';
  byId('scan-status').textContent = '版本已切换，请重新运行筛选。';
});
showMode();
refreshStatus();
setInterval(refreshStatus, 5000);
