(() => {
  'use strict';

  const byId = id => document.getElementById(id);
  const NS = 'http://www.w3.org/2000/svg';
  const FREQS = [
    ['d', '日线'], ['w', '周线'], ['m', '月线'],
    ['15', '15分钟'], ['5', '5分钟'], ['1', '1分钟']
  ];
  const FREQ_SHORT = { d: '日', w: '周', m: '月', '15': '15', '5': '5', '1': '1' };
  const COVERAGE_LABELS = {
    available: '可用', partial: '部分', missing: '缺失',
    ok: '可用', none: '缺失', empty: '缺失'
  };
  const METRIC_RANGES = [
    ['price', 'stock-price-from', 'stock-price-to'],
    ['market_cap', 'stock-market-cap-from', 'stock-market-cap-to'],
    ['volume', 'stock-volume-from', 'stock-volume-to'],
    ['volume_ratio', 'stock-volume-ratio-from', 'stock-volume-ratio-to'],
    ['turnover', 'stock-turnover-from', 'stock-turnover-to']
  ];

  const state = {
    code: '', name: '', board: '', ipoDate: '',
    frequency: 'd',
    page: 1, pageSize: 30, items: [],
    bars: [], hoverIndex: null, selectedIndex: null, geom: null
  };
  let listSeq = 0, detailSeq = 0, barsSeq = 0;
  let listAbort = null, detailAbort = null, barsAbort = null;

  /* ---------- small, safe DOM helpers ---------- */
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = String(text);
    return node;
  }
  function finite(value) {
    return typeof value === 'number' && Number.isFinite(value);
  }
  // Numeric SVG attributes are only written when the value is a finite number.
  function svg(tag, parent, attrs, numbers) {
    const node = document.createElementNS(NS, tag);
    if (attrs) for (const key of Object.keys(attrs)) node.setAttribute(key, String(attrs[key]));
    if (numbers) for (const key of Object.keys(numbers)) {
      if (finite(numbers[key])) node.setAttribute(key, String(numbers[key]));
    }
    if (parent) parent.appendChild(node);
    return node;
  }
  function fmtPrice(value) { return finite(value) ? value.toFixed(2) : '—'; }
  function fmtVolume(value) { return finite(value) ? Math.round(value).toLocaleString('zh-CN') : '—'; }
  function fmtAmount(value) { return finite(value) ? Number(value).toLocaleString('zh-CN', { maximumFractionDigits: 0 }) : '—'; }
  function fmtMarketCapYi(value) { return finite(value) ? value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : '—'; }
  function fmtVolumeWan(value) { return finite(value) ? (value / 10000).toLocaleString('zh-CN', { maximumFractionDigits: 2 }) : '—'; }
  function fmtRatio(value) { return finite(value) ? value.toFixed(2) : '—'; }
  function fmtPercent(value) { return finite(value) ? `${value.toFixed(2)}%` : '—'; }
  function boardLabel(value) { return {'sh-main':'上交所主板','sz-main':'深交所主板'}[value] || value || '—'; }
  function coverageLabel(value) { return COVERAGE_LABELS[value] || value || '未知'; }
  function coverageState(value) {
    return value === 'available' || value === 'ok' ? 'ok'
      : value === 'partial' ? 'partial'
        : value === 'missing' || value === 'none' || value === 'empty' ? 'missing' : 'unknown';
  }
  function validDate(value) {
    return /^\d{4}-\d{2}-\d{2}$/.test(value) && !Number.isNaN(Date.parse(value + 'T00:00:00Z'));
  }
  function localDate(date) {
    return [date.getFullYear(), String(date.getMonth() + 1).padStart(2, '0'),
      String(date.getDate()).padStart(2, '0')].join('-');
  }
  function shiftDays(value, days) {
    const date = new Date(value + 'T00:00:00Z');
    date.setUTCDate(date.getUTCDate() + days);
    return date.toISOString().slice(0, 10);
  }
  function shiftMonths(value, months) {
    const date = new Date(value + 'T00:00:00Z');
    // setUTCMonth 直接对 31 日做加减会溢出（1/31 + 1 月 => 3/3），
    // 先锚定到 1 日再取目标月末，最后夹回原来的日。
    const day = date.getUTCDate();
    date.setUTCDate(1);
    date.setUTCMonth(date.getUTCMonth() + months);
    const lastDay = new Date(Date.UTC(date.getUTCFullYear(), date.getUTCMonth() + 1, 0)).getUTCDate();
    date.setUTCDate(Math.min(day, lastDay));
    return date.toISOString().slice(0, 10);
  }

  /* ---------- GET-only API client ---------- */
  async function readJSON(path, signal) {
    const response = await fetch(path, { method: 'GET', cache: 'no-store', signal, credentials: 'same-origin' });
    if (response.status === 401) {
      location.assign('/');
      throw new Error('登录已失效，正在返回登录页');
    }
    let value;
    try { value = await response.json(); }
    catch (_) { throw new Error('服务返回了无法解析的内容'); }
    if (!response.ok) throw new Error(value && value.error ? String(value.error) : '读取失败，请稍后重试');
    return value;
  }
  function isAbort(error) { return error && error.name === 'AbortError'; }

  /* ---------- list ---------- */
  function listURL() {
    const params = new URLSearchParams();
    const query = byId('stock-q').value.trim();
    if (query) params.set('q', query);
    params.set('board', byId('stock-board').value);
    params.set('frequency', byId('stock-frequency').value);
    params.set('coverage', byId('stock-coverage').value);
    const from = byId('stock-ipo-from').value;
    const to = byId('stock-ipo-to').value;
    if (validDate(from)) params.set('ipo_from', from);
    if (validDate(to)) params.set('ipo_to', to);
    // 指标默认只取当前页，避免无筛选时扫描全市场日线；填写任一范围后
    // 后端会在分页前按指标过滤。
    params.set('include_metrics', '1');
    for (const [key, fromId, toId] of METRIC_RANGES) {
      const lower = byId(fromId).value.trim();
      const upper = byId(toId).value.trim();
      if (lower !== '' && Number.isFinite(Number(lower))) params.set(`${key}_from`, lower);
      if (upper !== '' && Number.isFinite(Number(upper))) params.set(`${key}_to`, upper);
    }
    params.set('page', String(state.page));
    params.set('page_size', String(state.pageSize));
    return '/api/stocks?' + params.toString();
  }

  async function loadList() {
    const seq = ++listSeq;
    if (listAbort) listAbort.abort();
    const controller = new AbortController();
    listAbort = controller;
    byId('list-status').textContent = '读取股票池与最新日线指标…';
    byId('list-count').textContent = '读取中…';
    byId('stock-table').hidden = true;
    byId('pagination').hidden = true;
    try {
      const data = await readJSON(listURL(), controller.signal);
      if (seq !== listSeq) return;
      renderList(data);
    } catch (error) {
      if (isAbort(error) || seq !== listSeq) return;
      byId('list-status').textContent = error.message;
      byId('list-count').textContent = '读取失败';
      byId('universe-mode').textContent = '—';
    }
  }

  function renderList(data) {
    const items = Array.isArray(data.items) ? data.items : [];
    const total = finite(data.total) ? data.total : items.length;
    const page = finite(data.page) ? data.page : state.page;
    const pageSize = finite(data.page_size) ? data.page_size : state.pageSize;
    state.page = page;
    state.pageSize = pageSize;

    renderUniverse(data.universe);
    byId('list-count').textContent = `共 ${Number(total).toLocaleString('zh-CN')} 只`;
    const hasMetrics = items.some(item => item.metrics && finite(item.metrics.price));
    const missingMetrics = finite(data.metrics_missing) ? data.metrics_missing : 0;
    byId('list-status').textContent = data.universe && data.universe.available === false
      ? data.universe.reason || '股票基础信息暂不可用。'
      : items.length
        ? (hasMetrics ? '点击代码查看标的详情与K线。' : '已加载列表，但当前页没有可用的最新日线指标；指标范围筛选会排除这些标的。')
        : (missingMetrics > 0
          ? `无匹配标的，另有 ${Number(missingMetrics).toLocaleString('zh-CN')} 只因缺少对应指标未参与筛选。`
          : '无匹配标的，请放宽筛选条件。');

    const body = byId('stock-table').tBodies[0];
    body.replaceChildren();
    state.items = items;
    const codes = new Set();
    for (const item of items) {
      const code = String(item.code || '');
      codes.add(code);
      const row = el('tr');
      row.dataset.code = code;
      row.classList.toggle('is-selected', code === state.code);

      const cell = el('td');
      const line = el('div', 'stock-row');
      const id = el('div', 'stock-row-id');
      const button = el('button', 'stock-link', code || '—');
      button.type = 'button';
      button.dataset.code = code;
      button.setAttribute('aria-label', `查看 ${item.name || code} 详情与K线`);
      id.appendChild(button);
      id.appendChild(el('span', 'stock-name', item.name || '—'));
      line.appendChild(id);

      const metrics = item.metrics || {};
      line.appendChild(el('span', 'stock-row-price numeric', fmtPrice(metrics.price)));
      line.appendChild(coveragePoints(item.coverage));
      cell.appendChild(line);
      row.appendChild(cell);
      body.appendChild(row);
    }
    byId('stock-table').hidden = items.length === 0;

    const pages = Math.max(1, Math.ceil(total / pageSize));
    byId('page-info').textContent = `第 ${page} / ${pages} 页`;
    byId('page-prev').disabled = page <= 1;
    byId('page-next').disabled = page >= pages;
    byId('pagination').hidden = total === 0;

    // 空结果清空旧图；筛选后选中项不在结果中时自动选中当前页第一条。
    if (!items.length) clearSelection();
    else if (!codes.has(state.code)) selectStock(items[0]);
  }

  function coveragePoints(coverage) {
    const wrap = el('span', 'cov-points');
    for (const [key, label] of FREQS) {
      const cell = coverage && coverage[key] ? coverage[key] : null;
      const rows = cell && finite(cell.rows) ? cell.rows : 0;
      const point = el('span', 'cov-point', FREQ_SHORT[key] || label);
      point.dataset.state = rows > 0 ? coverageState(cell && cell.status) : 'missing';
      point.title = rows > 0
        ? `${label}：${coverageLabel(cell.status)}，${rows} 根，${cell.from || '—'} 至 ${cell.to || '—'}`
        : `${label}：无覆盖信息`;
      wrap.appendChild(point);
    }
    return wrap;
  }

  function renderUniverse(universe) {
    const info = universe || {};
    byId('universe-mode').textContent = info.mode === 'latest' ? '最新主板非ST' : (info.mode || '—');
    byId('universe-count').textContent = finite(info.stocks) ? `${Number(info.stocks).toLocaleString('zh-CN')} 只标的` : '标的数未知';
    byId('universe-updated').textContent = info.updated_at ? String(info.updated_at).slice(0, 10) : '—';
    byId('universe-note').textContent = info.note || '—';
    byId('pool-date-note').textContent = info.updated_at
      ? ` 池信息日期：${String(info.updated_at).slice(0, 10)}。`
      : ' 池信息日期暂无。';
  }

  /* ---------- selection / detail ---------- */
  function clearSelection() {
    state.code = ''; state.name = ''; state.board = ''; state.ipoDate = '';
    byId('selected-stock-name').textContent = '';
    byId('selected-stock-code').textContent = '';
    detailSeq += 1; if (detailAbort) detailAbort.abort();
    barsSeq += 1; if (barsAbort) barsAbort.abort();
    byId('detail-code').textContent = '';
    byId('chart-source').textContent = '';
    byId('detail-status').textContent = '选择股票后读取详情。';
    const info = byId('security-info');
    info.hidden = true; info.replaceChildren();
    byId('detail-coverage').replaceChildren();
    byId('detail-universe').textContent = '';
    resetChart('当前筛选结果为空，未显示K线。');
  }

  function selectStock(item) {
    const code = String(item.code || '');
    if (!code || code === state.code) return;
    state.code = code;
    document.querySelectorAll('#stock-table tbody tr').forEach(row => row.classList.toggle('is-selected',row.dataset.code===code));
    state.name = item.name || '';
    byId('selected-stock-name').textContent = state.name;
    byId('selected-stock-code').textContent = state.code;
    state.board = item.board || '';
    state.ipoDate = validDate(item.ipo_date) ? item.ipo_date : '';
    byId('detail-code').textContent = code;
    byId('chart-source').textContent = '';
    loadDetail(code);
    loadBars();
  }

  async function loadDetail(code) {
    const seq = ++detailSeq;
    if (detailAbort) detailAbort.abort();
    const controller = new AbortController();
    detailAbort = controller;
    const status = byId('detail-status');
    status.textContent = '读取详情…';
    byId('security-info').hidden = true;
    byId('detail-coverage').replaceChildren();
    byId('detail-universe').textContent = '';
    try {
      const data = await readJSON('/api/stocks/detail?' + new URLSearchParams({ code }), controller.signal);
      if (seq !== detailSeq || data.security && data.security.code !== state.code) return;
      renderDetail(data);
    } catch (error) {
      if (isAbort(error) || seq !== detailSeq) return;
      status.textContent = error.message;
    }
  }

  function renderDetail(data) {
    const security = data.security || {};
    if (validDate(security.ipo_date)) state.ipoDate = security.ipo_date;
    state.name = security.name || state.name;
    const info = byId('security-info');
    info.replaceChildren();
    const fields = [
      ['代码', security.code], ['名称', security.name], ['板块', boardLabel(security.board)],
      ['上市日期', security.ipo_date], ['更新于', security.updated_at]
    ];
    for (const [label, value] of fields) {
      info.appendChild(el('dt', null, label));
      info.appendChild(el('dd', null, value ? String(value).replace('T', ' ').slice(0, 19) : '—'));
    }
    info.hidden = false;
    byId('detail-status').textContent = '';

    const grid = byId('detail-coverage');
    grid.replaceChildren();
    for (const [key, label] of FREQS) {
      const cell = data.coverage && data.coverage[key] ? data.coverage[key] : null;
      const rows = cell && finite(cell.rows) ? cell.rows : 0;
      const box = el('div', 'coverage-cell');
      box.dataset.state = coverageState(cell && cell.status);
      const head = el('div', 'coverage-head');
      head.appendChild(el('span', null, label));
      head.appendChild(el('span', 'coverage-status', coverageLabel(cell && cell.status)));
      box.appendChild(head);
      box.appendChild(el('div', 'coverage-rows', rows > 0 ? `${rows.toLocaleString('zh-CN')} 根` : '0 根'));
      box.appendChild(el('div', 'coverage-range', cell && (cell.from || cell.to)
        ? `${cell.from || '—'} → ${cell.to || '—'}` : '无日期区间'));
      grid.appendChild(box);
    }
    const universe = data.universe || {};
    byId('detail-universe').textContent = universe.updated_at
      ? `股票池：当前名单 · ${universe.stocks != null ? universe.stocks + ' 只' : '只数未知'} · ${String(universe.updated_at).slice(0, 10)}${universe.note ? ' · ' + universe.note : ''}`
      : '';
  }

  /* ---------- bars loader with race guards ---------- */
  function resetChart(message) {
    state.bars = [];
    state.hoverIndex = null;
    state.selectedIndex = null;
    state.geom = null;
    byId('chart-status').textContent = message;
    byId('warning-box').hidden = true;
    byId('warning-box').textContent = '';
    byId('chart-host').hidden = true;
    byId('chart-host').replaceChildren();
    byId('bar-position').textContent = '—';
    for (const id of ['insp-time', 'insp-open', 'insp-high', 'insp-low', 'insp-close', 'insp-volume', 'insp-amount', 'insp-change']) {
      byId(id).textContent = '—';
      byId(id).className = '';
    }
    byId('bar-prev').disabled = true;
    byId('bar-next').disabled = true;
  }

  function barsURL() {
    let start = byId('bar-start').value;
    let end = byId('bar-end').value;
    if (!validDate(start) || !validDate(end) || start > end) {
      byId('chart-status').textContent = '日期范围无效：请填写 YYYY-MM-DD，且起始不晚于截止。';
      return null;
    }
    const limitRaw = Number(byId('bar-limit').value);
    const limit = finite(limitRaw) ? Math.min(2000, Math.max(1, Math.trunc(limitRaw))) : 500;
    const params = new URLSearchParams({
      code: state.code, frequency: state.frequency,
      start, end, limit: String(limit)
    });
    return '/api/stocks/bars?' + params.toString();
  }

  async function loadBars() {
    if (!state.code) { resetChart('请先选择股票。'); return; }
    const url = barsURL();
    if (!url) return;
    const seq = ++barsSeq;
    if (barsAbort) barsAbort.abort();
    const controller = new AbortController();
    barsAbort = controller;
    const expectedCode = state.code;
    const expectedFrequency = state.frequency;
    resetChart('读取K线…');
    try {
      const data = await readJSON(url, controller.signal);
      if (seq !== barsSeq) return;
      if (data.code && data.code !== expectedCode) return;
      if (data.frequency && data.frequency !== expectedFrequency) return;
      renderBars(data, expectedCode, expectedFrequency);
    } catch (error) {
      if (isAbort(error) || seq !== barsSeq) return;
      resetChart(error.message);
    }
  }

  function renderBars(data, code, frequency) {
    // 后端只返回真实落库的原始K线；没有数据时明确提示，前端绝不补造蜡烛或成交量。
    const warnings = Array.isArray(data.warnings) ? data.warnings : [];
    if (warnings.length) {
      const box = byId('warning-box');
      box.replaceChildren(...warnings.map(text => el('span', 'warning-line', String(text))));
      box.hidden = false;
    }
    byId('chart-source').textContent = [
      data.source ? `来源 ${String(data.source).split('+').map(source => ({'recent-one':'近期1分钟归档','baostock':'BaoStock','sina':'新浪','sina_daily_aggregate':'新浪（日线聚合）','eastmoney':'东方财富','eastmoney_daily_aggregate':'东方财富（日线聚合）','tencent':'腾讯','tencent_daily_aggregate':'腾讯（日线聚合）'}[source] || source)).join(' / ')}` : '',
      data.adjustment ? (data.adjustment==='raw'?'不复权':`复权 ${data.adjustment}`) : ''
    ].filter(Boolean).join(' · ');

    const bars = Array.isArray(data.bars) ? data.bars : [];
    state.bars = bars;
    if (!bars.length) {
      byId('chart-status').textContent = warnings.length
        ? '该周期在当前范围内无落库K线，上方已说明原因；不生成替代数据。'
        : '当前范围内无K线数据。';
      return;
    }
    byId('chart-status').textContent = `共 ${bars.length} 根原始K线 · ${FREQS.find(f => f[0] === frequency)[1]} · ${code}`;
    drawChart(bars);
    setSelected(bars.length - 1);
  }

  /* ---------- SVG candlestick + volume chart ---------- */
  function drawChart(bars) {
    const host = byId('chart-host');
    host.hidden = false; // Measure the visible container at its actual responsive width.
    const width = Math.max(220, Math.floor(host.clientWidth || 900));
    const height = 360;
    const padL = 52, padR = 14, padT = 14, padB = 28, gap = 14;
    const plotW = width - padL - padR;
    const priceH = Math.round((height - padT - padB - gap) * 0.68);
    const volTop = padT + priceH + gap;
    const volH = height - padB - volTop;
    const step = plotW / bars.length;

    // 保留原始 index：即使个别K线因 OHLC 非法不绘制，十字光标/明细仍与 bars 下标一致。
    const points = bars.map((bar, index) => ({
      index,
      open: finite(bar.open) ? bar.open : null,
      high: finite(bar.high) ? bar.high : null,
      low: finite(bar.low) ? bar.low : null,
      close: finite(bar.close) ? bar.close : null,
      volume: finite(bar.volume) ? bar.volume : null
    })).filter(point => point.open > 0 && point.high > 0 && point.low > 0 && point.close > 0
      // 任何不自洽的 OHLC 都不参与绘图，避免出现倒挂的影线或实体。
      && point.high >= Math.max(point.open,point.close) && point.low <= Math.min(point.open,point.close));

    let low = Infinity, high = -Infinity, volMax = 0;
    for (const point of points) {
      if (point.low < low) low = point.low;
      if (point.high > high) high = point.high;
      if (point.volume !== null && point.volume > volMax) volMax = point.volume;
    }
    if (!Number.isFinite(low) || !Number.isFinite(high)) {
      byId('chart-status').textContent = '返回数据缺少可绘制的价格字段，无法绘制K线。';
      return;
    }
    if (low === high) { const spread=Math.max(high*.01,.001);low-=spread;high+=spread; }
    const padding = (high - low) * 0.06;
    low -= padding; high += padding;
    // 价格与成交量各自独立缩放：量能为 0/缺失时不会把价格轴压扁。
    const priceY = value => padT + (high - value) / (high - low) * priceH;
    const volY = value => volTop + volH - (volMax > 0 ? value / volMax : 0) * volH;
    const centerX = index => padL + (index + 0.5) * step;
    const bodyW = Math.max(1, Math.min(14, step * 0.62));

    const svgRoot = document.createElementNS(NS, 'svg');
    svgRoot.setAttribute('viewBox', `0 0 ${width} ${height}`);
    svgRoot.setAttribute('width', String(width));
    svgRoot.setAttribute('height', String(height));
    svgRoot.setAttribute('class', 'stock-chart');
    svgRoot.setAttribute('aria-hidden', 'true');

    // horizontal grid + price axis labels
    for (let tick = 0; tick <= 4; tick++) {
      const value = high - (high - low) * tick / 4;
      const y = priceY(value);
      svg('line', svgRoot, { class: 'chart-grid' }, { x1: padL, x2: width - padR, y1: y, y2: y });
      const label = svg('text', svgRoot, { class: 'chart-label', 'text-anchor': 'end' }, { x: padL - 8, y: y + 4 });
      label.textContent = value.toFixed(2);
    }
    // separation and volume baseline
    svg('line', svgRoot, { class: 'chart-axis' }, { x1: padL, x2: width - padR, y1: volTop - 4, y2: volTop - 4 });
    svg('line', svgRoot, { class: 'chart-grid' }, { x1: padL, x2: width - padR, y1: volTop + volH, y2: volTop + volH });

    const selBand = svg('rect', svgRoot, { class: 'sel-band' }, { x: 0, y: padT, width: bodyW, height: priceH + gap + volH });
    const candleLayer = svg('g', svgRoot, {});
    const volLayer = svg('g', svgRoot, {});
    for (const point of points) {
      const x = centerX(point.index);
      const rising = point.close >= point.open;
      const candleClass = rising ? 'candle-up' : 'candle-down';
      const group = svg('g', candleLayer, { class: candleClass });
      svg('line', group, { class: 'cd-wick' },
        { x1: x, x2: x, y1: priceY(point.high), y2: priceY(point.low) });
      const top = Math.min(priceY(point.open), priceY(point.close));
      svg('rect', group, { class: 'cd-body' },
        { x: x - bodyW / 2, y: top, width: bodyW, height: Math.max(1, Math.abs(priceY(point.open) - priceY(point.close))) });
      if (point.volume !== null) {
        svg('rect', volLayer, { class: rising ? 'vol-up' : 'vol-down' },
          { x: x - bodyW / 2, y: volY(point.volume), width: bodyW, height: Math.max(0, volTop + volH - volY(point.volume)) });
      }
    }

    // time axis labels: first, middle positions and last
    // 时间轴只标首/中/尾（窄屏）或四分位（宽屏），避免分钟线标签互相重叠。
    const labelIndices = [...new Set(width < 480 ? [0,Math.floor((bars.length-1)/2),bars.length-1] : [0, Math.floor((bars.length - 1) / 4), Math.floor((bars.length - 1) / 2),
      Math.floor((bars.length - 1) * 3 / 4), bars.length - 1])];
    for (const index of labelIndices) {
      const raw = String(bars[index].time || '');
      const text = raw.includes(' ') ? raw.slice(5, 16) : raw.slice(5);
      const label = svg('text', svgRoot, { class: 'chart-label', 'text-anchor': index===0?'start':index===bars.length-1?'end':'middle' },
        { x: centerX(index), y: height - 8 });
      label.textContent = text;
    }

    const vLine = svg('line', svgRoot, { class: 'crosshair' }, { x1: 0, x2: 0, y1: padT, y2: volTop + volH });
    const marker = svg('circle', svgRoot, { class: 'cross-dot' }, { cx: 0, cy: 0, r: 3 });

    host.replaceChildren(svgRoot);
    host.hidden = false;
    state.geom = { width, height, padL, padR, padT, volTop, volH, plotW, step,
      count: bars.length, bodyW, vLine, marker, selBand, priceY };
    host.setAttribute('aria-label', `K线与成交量图，共 ${bars.length} 根，使用左右方向键选择K线`);
  }

  function displayIndex() {
    return state.hoverIndex != null ? state.hoverIndex : state.selectedIndex;
  }
  function setSelected(index) {
    if (!state.bars.length) return;
    state.selectedIndex = Math.max(0, Math.min(state.bars.length - 1, index));
    updateInspector();
  }
  function updateInspector() {
    const index = displayIndex();
    const geom = state.geom;
    const bar = index != null ? state.bars[index] : null;
    if (!bar || !geom) return;
    const x = geom.padL + (index + 0.5) * geom.step;
    geom.vLine.setAttribute('x1', String(x));
    geom.vLine.setAttribute('x2', String(x));
    const close = finite(bar.close) ? bar.close : null;
    if (close !== null) {
      geom.marker.setAttribute('cx', String(x));
      geom.marker.setAttribute('cy', String(geom.priceY(close)));
      geom.marker.style.display = '';
    } else {
      geom.marker.style.display = 'none';
    }
    geom.selBand.setAttribute('x', String(x - geom.bodyW / 2));

    byId('insp-time').textContent = bar.time || '—';
    byId('insp-open').textContent = fmtPrice(bar.open);
    byId('insp-high').textContent = fmtPrice(bar.high);
    byId('insp-low').textContent = fmtPrice(bar.low);
    byId('insp-close').textContent = fmtPrice(bar.close);
    byId('insp-volume').textContent = fmtVolume(bar.volume);
    byId('insp-amount').textContent = fmtAmount(bar.amount); // null amount stays as —

    let changeText = '—', changeClass = '';
    if (finite(bar.close)) {
      for (let previous = index - 1; previous >= 0; previous--) {
        const base = state.bars[previous].close;
        if (finite(base) && base !== 0) {
          const pct = (bar.close - base) / base * 100;
          changeText = `${pct > 0 ? '+' : ''}${pct.toFixed(2)}%`;
          changeClass = pct > 0 ? 'up' : pct < 0 ? 'down' : '';
          break;
        }
      }
    }
    const change = byId('insp-change');
    change.textContent = changeText;
    change.className = changeClass;
    byId('bar-position').textContent = `第 ${index + 1} / ${state.bars.length} 根`;
    byId('bar-prev').disabled = index <= 0;
    byId('bar-next').disabled = index >= state.bars.length - 1;
  }

  /* ---------- range controls ---------- */
  function updateFreqButtons() {
    document.querySelectorAll('#timeframe-group [data-freq]').forEach(button => {
      const active = button.dataset.freq === state.frequency;
      button.setAttribute('aria-pressed', String(active));
    });
  }
  function applyPreset(kind) {
    const end = validDate(byId('bar-end').value) ? byId('bar-end').value : localDate(new Date());
    byId('bar-end').value = end;
    if (kind === 'all') byId('bar-start').value = state.ipoDate && state.ipoDate>'2020-01-01' ? state.ipoDate : '2020-01-01';
    else if (kind === '1m') byId('bar-start').value = shiftMonths(end, -1);
    else if (kind === '3m') byId('bar-start').value = shiftMonths(end, -3);
    else byId('bar-start').value = shiftDays(end, -365);
    if (byId('bar-start').value < '2020-01-01') byId('bar-start').value = '2020-01-01';
    loadBars();
  }

  /* ---------- events ---------- */
  byId('stock-filter').addEventListener('submit', event => {
    event.preventDefault();
    state.page = 1;
    loadList();
  });
  byId('stock-reset').addEventListener('click', () => {
    byId('stock-q').value = '';
    byId('stock-board').value = 'all';
    byId('stock-frequency').value = 'all';
    byId('stock-coverage').value = 'all';
    byId('stock-ipo-from').value = '';
    byId('stock-ipo-to').value = '';
    byId('stock-price-from').value = '';
    byId('stock-price-to').value = '';
    byId('stock-market-cap-from').value = '';
    byId('stock-market-cap-to').value = '';
    byId('stock-volume-from').value = '';
    byId('stock-volume-to').value = '';
    byId('stock-volume-ratio-from').value = '';
    byId('stock-volume-ratio-to').value = '';
    byId('stock-turnover-from').value = '';
    byId('stock-turnover-to').value = '';
    byId('stock-page-size').value = '30';
    state.page = 1;
    state.pageSize = 30;
    loadList();
  });
  byId('stock-page-size').addEventListener('change', () => {
    state.pageSize = Number(byId('stock-page-size').value) || 30;
    state.page = 1;
    loadList();
  });
  byId('page-prev').addEventListener('click', () => {
    if (state.page > 1) { state.page -= 1; loadList(); }
  });
  byId('page-next').addEventListener('click', () => { state.page += 1; loadList(); });

  function setListExpanded(expanded) {
    document.querySelector('.list-panel').classList.toggle('list-is-collapsed', !expanded);
    byId('stock-list-toggle').setAttribute('aria-expanded', String(expanded));
    byId('stock-list-toggle').textContent = expanded ? '收起列表 ↑' : '展开列表 ↓';
  }
  byId('stock-list-toggle').addEventListener('click', () => {
    setListExpanded(byId('stock-list-toggle').getAttribute('aria-expanded') !== 'true');
  });

  // tbody 委托：保留 .stock-link 可点击 DOM，同时兼容整行点击。
  byId('stock-table').tBodies[0].addEventListener('click', event => {
    const target = event.target.closest ? event.target.closest('.stock-link, tr') : null;
    const row = target && target.closest('tr');
    if (!row) return;
    const item = state.items.find(entry => String(entry.code) === row.dataset.code);
    if (!item) return;
    selectStock(item);
    // 桌面列表与K线并排，点击不滚动；窄屏堆叠时才滚到图表。
    if (matchMedia('(max-width: 900px)').matches) {
      setListExpanded(false);
      byId('chart-title').closest('.panel').scrollIntoView({
        block: 'start',
        behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth'
      });
    }
  });

  byId('timeframe-group').addEventListener('click', event => {
    const button = event.target.closest('[data-freq]');
    if (!button || button.dataset.freq === state.frequency) return;
    state.frequency = button.dataset.freq;
    updateFreqButtons();
    loadBars();
  });
  byId('range-form').addEventListener('submit', event => { event.preventDefault(); loadBars(); });
  document.querySelectorAll('[data-preset]').forEach(button => {
    button.addEventListener('click', () => applyPreset(button.dataset.preset));
  });

  const host = byId('chart-host');
  host.addEventListener('pointermove', event => {
    const geom = state.geom;
    if (!geom) return;
    const rect = host.getBoundingClientRect();
    if (!rect.width) return;
    const px = (event.clientX - rect.left) * (geom.width / rect.width);
    const index = Math.floor((px - geom.padL) / geom.step);
    state.hoverIndex = Math.max(0, Math.min(geom.count - 1, index));
    updateInspector();
  });
  host.addEventListener('pointerleave', () => { state.hoverIndex = null; updateInspector(); });
  host.addEventListener('click', event => {
    if (state.hoverIndex != null) setSelected(state.hoverIndex);
    else if (event.detail === 0 && state.selectedIndex != null) updateInspector();
  });
  host.addEventListener('keydown', event => {
    const current = displayIndex();
    if (current == null) return;
    let next = current;
    if (event.key === 'ArrowLeft') next = current - 1;
    else if (event.key === 'ArrowRight') next = current + 1;
    else if (event.key === 'Home') next = 0;
    else if (event.key === 'End') next = state.bars.length - 1;
    else return;
    event.preventDefault();
    state.hoverIndex = null;
    setSelected(next);
  });
  byId('bar-prev').addEventListener('click', () => { state.hoverIndex = null; setSelected((state.selectedIndex || 0) - 1); });
  byId('bar-next').addEventListener('click', () => { state.hoverIndex = null; setSelected((state.selectedIndex || 0) + 1); });

  if (window.ResizeObserver) {
    let lastWidth = 0;
    let redrawFrame = 0;
    new ResizeObserver(() => {
      if (!state.bars.length || host.hidden) return;
      const width = Math.max(220, Math.floor(host.clientWidth || 900));
      if (Math.abs(width - lastWidth) < 2) return;
      lastWidth = width;
      cancelAnimationFrame(redrawFrame);
      redrawFrame = requestAnimationFrame(() => {
        const bars = state.bars;
        const selected = state.selectedIndex;
        drawChart(bars);
        if (selected != null) setSelected(selected);
      });
    }).observe(host);
  } else {
    window.addEventListener('resize', () => {
      if (state.bars.length && !host.hidden) {
        const selected = state.selectedIndex;
        drawChart(state.bars);
        if (selected != null) setSelected(selected);
      }
    });
  }

  /* ---------- init ---------- */
  const today = localDate(new Date());
  byId('bar-end').value = today;
  let defaultStart = shiftMonths(today, -3);
  if (defaultStart < '2020-01-01') defaultStart = '2020-01-01';
  byId('bar-start').value = defaultStart;
  resetChart('选择股票后显示K线。');
  updateFreqButtons();
  loadList();
})();
