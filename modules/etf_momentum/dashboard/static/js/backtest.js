/* ============================================================
 * 回测分析
 * ========================================================== */

import {
  $,
  $$,
  esc,
  fmtNum,
  fmtPct,
  loadDefaultCombo,
  pctCls,
  saveDefaultCombo,
  setSelectValue,
  shortName,
} from "./utils.js";
import { api, applyEnvelope, state, toast } from "./core.js";
import { drawLineChart } from "./charts.js";

let _historyItems = [];
let _historyLoaded = false;
let _historyPage = 0;
let _historyPageSize = 10;
let _historyTotal = 0;

async function ensurePools() {
  if (state.pools) return state.pools;
  const body = await api("/api/pools", { quiet: true });
  state.pools = body.data;
  return state.pools;
}

/* 把回测分析预设池加入信号池下拉（内容联动） */
function populateSignalPools(pools) {
  const sel = $("#sig-pool");
  if (sel.dataset.built) return;
  sel.dataset.built = "1";
  const presets = Object.entries(pools.backtest_presets || {});
  if (!presets.length) return;
  const group = document.createElement("optgroup");
  group.label = "回测预设池（与回测分析联动）";
  presets.forEach(([key, p]) => {
    const opt = document.createElement("option");
    opt.value = key;
    opt.textContent = `${key} — ${p.desc}`;
    group.appendChild(opt);
  });
  sel.appendChild(group);
}

function syncBacktestPreset(value) {
  const bp = $("#bt-preset");
  if (!bp || !bp.options.length) return;
  if ([...bp.options].some((o) => o.value === value)) bp.value = value;
}

function syncSignalPool(value) {
  const sp = $("#sig-pool");
  if (!sp) return;
  if ([...sp.options].some((o) => o.value === value)) sp.value = value;
}

function syncBacktestMomentum(value) {
  const bm = $("#bt-momentum");
  if (!bm) return;
  if ([...bm.options].some((o) => o.value === value)) bm.value = value;
}

function syncSignalMomentum(value) {
  const sm = $("#sig-momentum");
  if (!sm) return;
  if ([...sm.options].some((o) => o.value === value)) sm.value = value;
}

async function renderBacktest(force) {
  const pools = await ensurePools();
  const presetSel = $("#bt-preset");
  if (presetSel.options.length === 0) {
    Object.entries(pools.backtest_presets || {}).forEach(([key, p]) => {
      const opt = document.createElement("option");
      opt.value = key;
      opt.textContent = `${key} — ${p.desc}`;
      presetSel.appendChild(opt);
    });
    const combo = loadDefaultCombo();
    presetSel.value =
      combo && combo.preset && pools.backtest_presets[combo.preset]
        ? combo.preset
        : state.lastSignalsPool && pools.backtest_presets[state.lastSignalsPool]
          ? state.lastSignalsPool
          : "best4";
    presetSel.addEventListener("change", () => syncSignalPool(presetSel.value));
    if (combo) {
      setSelectValue("#bt-momentum", combo.momentum);
      setSelectValue("#bt-freq", combo.freq);
      setSelectValue("#bt-start", combo.start);
      setSelectValue("#bt-commission", combo.commission);
      setSelectValue("#bt-min-commission", combo.min_commission);
      setSelectValue("#bt-switch-buffer", combo.switch_buffer);
    }
  }
  const preset = presetSel.value;
  const momentum = $("#bt-momentum").value;
  const momentumType = $("#bt-momentum-type") ? $("#bt-momentum-type").value : "legacy";
  const freq = $("#bt-freq").value;
  const start = $("#bt-start").value;
  const commission = $("#bt-commission").value;
  const minCommission = $("#bt-min-commission").value;
  const switchBuffer = $("#bt-switch-buffer").value;
  const maxHold = $("#bt-max-hold") ? $("#bt-max-hold").value : "0";
  const positionMode = $("#bt-position-mode") ? $("#bt-position-mode").value : "full";
  const body = await api(
    `/api/backtest?preset=${preset}&momentum=${momentum}&momentum_type=${momentumType}&freq=${freq}` +
      `&start=${start}&commission=${commission}&min_commission=${minCommission}` +
      `&switch_buffer=${switchBuffer}&max_holding_days=${maxHold}` +
      `&position_mode=${positionMode}` +
      `${force ? "&refresh=1" : ""}`,
    {
      progress: "正在运行回测（首次可能需要 1-3 分钟）…",
      timeoutMs: force ? 600000 : 60000,
    }
  );
  state.backtest = applyEnvelope(body);
  if (!_historyLoaded) {
    _historyLoaded = true;
    loadBacktestHistory();
  }
  const bt = state.backtest;
  const perf = bt.performance || {};
  const period = bt.period || {};

  $("#dataAsOf").textContent = `回测区间: ${period.start || "—"} ~ ${period.end || "—"} · ${period.years || "—"} 年`;
  const startLabel = { full: "全部", "10y": "近10年", "7y": "近7年", "5y": "近5年", "3y": "近3年", "2y": "近2年", "1y": "近1年" }[start] || start;
  const commissionBp = Number(commission) * 10000;
  const commissionLabel =
    commissionBp === 0
      ? "免佣"
      : `佣金万${Number.isInteger(commissionBp) ? commissionBp : commissionBp.toFixed(1)}`;
  $("#bt-note").textContent =
    `${preset} · RSRS ${momentum}日 · ${freq} · 区间 ${startLabel} · ` +
    `${commissionLabel} · ${minCommission === "0" ? "免5" : "最低5元"} · ` +
    `迟滞 ${switchBuffer} · ` +
    `窗口截断 ${period.window_truncated ? "是" : "否"}`;

  const daily = perf.daily || {};
  const tail = bt.tail_metrics || {};
  const tbExits = (bt.trades || []).filter((t) => t.action === "时间障碍卖出").length;
  const cards = [
    ["总收益率", fmtPct(perf.total_return_pct, 1, true), "", pctCls(perf.total_return_pct)],
    ["年化收益", fmtPct(perf.annual_return_pct, 1, true), "", pctCls(perf.annual_return_pct)],
    ["超额收益", fmtPct(perf.excess_return_pct, 1, true), "vs 等权 B&H", pctCls(perf.excess_return_pct)],
    ["最大回撤", fmtPct(perf.max_dd_pct, 1), `${perf.max_dd_days || "—"} 天`, "down"],
    ["Sharpe", fmtNum(perf.sharpe), "", perf.sharpe >= 1 ? "up" : "warn"],
    ["Sortino", fmtNum(perf.sortino), "", ""],
    ["Calmar", fmtNum(perf.calmar), "", ""],
    ["年化波动", fmtPct(perf.annual_vol_pct, 1), "", ""],
    ["交易次数", fmtNum(perf.num_trades, 0), "", ""],
    ["最长连亏", tail.worst_streak ? `${tail.worst_streak} 笔` : "—", tail.worst_streak ? `合计 ${fmtNum(tail.worst_streak_loss, 0)} · ${esc(tail.worst_streak_start || "")}~${esc(tail.worst_streak_end || "")}` : "无亏损卖出", tail.worst_streak ? "down" : ""],
    ["时间障碍卖出", Number(maxHold) > 0 ? `${tbExits} 笔` : "关闭", Number(maxHold) > 0 ? `最长持有 ${maxHold} 天` : "未启用", tbExits ? "warn" : ""],
    ["胜率", fmtNum(perf.trade_win_rate_pct, 1) + "%", `${perf.trade_win_count || 0}/${perf.trade_sell_count || 0} 笔`, (perf.trade_win_rate_pct || 0) >= 50 ? "up" : "warn"],
    ["盈亏比", fmtNum(perf.profit_loss_ratio, 2), "平均盈利/平均亏损", (perf.profit_loss_ratio || 0) >= 1 ? "up" : "warn"],
    ["DSR 显著性", bt.dsr && bt.dsr.dsr_prob != null ? fmtPct(bt.dsr.dsr_prob * 100, 1) : "—", bt.dsr ? `按 ${bt.dsr.trials ?? "—"} 次试验校正 · ${bt.dsr.significance_label || ""}` : "未校正", bt.dsr && bt.dsr.dsr_prob >= 0.95 ? "up" : bt.dsr && bt.dsr.dsr_prob >= 0.9 ? "warn" : ""],
    ["最终净值", "¥" + fmtNum(perf.final_nav, 0), "初始 ¥100,000", ""],
  ];
  $("#bt-cards").innerHTML = cards
    .map(
      ([k, v, d, cls]) => `
      <div class="card">
        <div class="k">${esc(k)}</div>
        <div class="v ${cls}">${esc(v)}</div>
        <div class="d">${esc(d)}</div>
      </div>`
    )
    .join("");

  const nav = bt.daily_nav || [];
  drawLineChart(
    $("#bt-chart"),
    [
      {
        name: "策略净值",
        color: "#4c9aff",
        data: nav.map(([d, v]) => ({ x: d, y: v })),
        yFmt: (v) => "¥" + fmtNum(v, 0),
      },
    ],
    { yLabel: "净值(¥)", valueFmt: (v) => "¥" + fmtNum(v, 0) }
  );
  const bench = perf.benchmark_equal_weight_pct;
  $("#bt-legend").innerHTML = `
    <span><span class="sw" style="background:#4c9aff"></span>策略净值</span>
    <span class="muted">等权 B&H: ${fmtPct(bench, 1, true)} · 年化 ${fmtPct(perf.benchmark_annual_pct, 1, true)}</span>`;

  renderEnumTable();
  renderTradesTable(bt.trades || []);
  renderWalkForwardFromLatest();
  renderWalkForwardFixedFromLatest();
  renderMetaLabelFromLatest();
  renderSensitivityFromLatest();
  return body;
}

async function renderWalkForwardFromLatest() {
  const panel = $("#wf-panel");
  if (!panel) return;
  try {
    const body = await api("/api/walk-forward/latest", { quiet: true });
    const wf = body.data;
    if (wf && (wf.candidates || []).length) {
      renderWalkForward(wf);
    }
  } catch {
    /* 未运行过或接口异常时保持面板隐藏 */
  }
}

async function renderEnumTable() {
  if (!state.enumData) {
    const body = await api("/api/enum", { quiet: true });
    state.enumData = body.data;
  }
  const enumData = state.enumData;
  const sub = $("#enum-sub");
  if (sub) {
    sub.textContent =
      `${enumData.config || ""} · 生成于 ${(enumData.generated_at || "").slice(0, 10)} · ` +
      `有效 ${enumData.valid_results ?? "—"} 组`;
  }
  const results = (enumData.results || []).slice(0, 10);
  const maxAnn = results.length ? Math.max(...results.map((r) => r.ann)) : 0;
  $("#bt-enum").innerHTML = results.length
    ? `
    <table>
      <thead><tr>
        <th>#</th><th>组合</th><th data-metric="annual">年化 ⓘ</th><th data-metric="total">总收益 ⓘ</th>
        <th data-metric="max_dd">最大回撤 ⓘ</th><th data-metric="sharpe">夏普 ⓘ</th><th data-metric="calmar">卡玛 ⓘ</th><th data-metric="dsr">DSR ⓘ</th><th data-metric="win_rate">胜率 ⓘ</th><th data-metric="trades">交易 ⓘ</th>
      </tr></thead>
      <tbody>
        ${results
          .map((r, i) => `
            <tr>
              <td class="dim">${i + 1}</td>
              <td class="num">${esc(r.label || r.combo)}</td>
              <td class="num ${r.ann === maxAnn ? "up" : ""}">${fmtPct(r.ann, 1, true)}</td>
              <td class="num">${fmtPct(r.total, 1, true)}</td>
              <td class="num down">${fmtPct(r.dd, 1)}</td>
              <td class="num">${fmtNum(r.sharpe)}</td>
              <td class="num">${fmtNum(r.calmar)}</td>
              <td class="num">${r.dsr != null ? r.dsr.toFixed(2) : "—"}</td>
              <td class="num">${fmtNum(r.wr, 1)}%</td>
              <td class="num">${r.trades}</td>
            </tr>`)
          .join("")}
      </tbody>
    </table>`
    : '<div class="empty">暂无枚举数据</div>';
}

async function pollJob(jobId, onMessage) {
  for (;;) {
    const body = await api(`/api/job?id=${encodeURIComponent(jobId)}`, {
      quiet: true,
      timeoutMs: 30000,
    });
    const job = body.data || {};
    if (onMessage && job.message) onMessage(job.message);
    if (job.status === "done") return job.result;
    if (job.status === "error") throw new Error(job.error || job.message || "任务失败");
    await new Promise((resolve) => setTimeout(resolve, 3000));
  }
}

async function recalcEnum() {
  const btn = $("#enum-recalc");
  const note = $("#enum-note");
  if (!btn) return;
  btn.disabled = true;
  note.textContent = "后台枚举中（约数分钟），请稍候…";
  try {
    const body = await api(
      "/api/enum/recalc?universe=veteran&min=3&max=5&momentum=25&top=30",
      { quiet: true, timeoutMs: 30000 }
    );
    const jobId = (body.data || {}).job_id;
    if (!jobId) throw new Error("服务未返回任务 ID");
    await pollJob(jobId, (msg) => (note.textContent = msg));
    // 任务完成即落盘 + 写 MySQL；这里清掉内存缓存，重新从 /api/enum 拉取归一化结果，
    // 避免直接使用任务原始字段（annual_pct/…）导致表格空值。
    state.enumData = null;
    await renderEnumTable();
    toast("枚举重算完成");
  } catch (err) {
    toast("枚举失败: " + err.message, true);
  } finally {
    btn.disabled = false;
    note.textContent = "";
  }
}

function renderWalkForward(wf) {
  const panel = $("#wf-panel");
  if (!panel) return;
  panel.hidden = false;
  const cands = wf.candidates || [];
  const follow = wf.follow_strategy || {};
  const folds = wf.folds || [];
  panel.innerHTML = `
    <div class="panel-title">样本外验证（Walk-Forward · ${wf.n_folds || 0} 折）</div>
    <div class="muted" style="margin-bottom:8px">
      跟随策略样本外 <b>${fmtPct(follow.oos_total_pct, 1, true)}</b>
      vs 等权基准 ${fmtPct(follow.benchmark_total_pct, 1, true)}
      · 超额 ${fmtPct(follow.excess_pct, 1, true)}
      · Sharpe ${follow.oos_sharpe != null ? fmtNum(follow.oos_sharpe) : "—"}
    </div>
    ${cands.length ? `
    <table>
      <thead><tr>
        <th>样本外#</th><th>组合</th><th data-metric="oos_total">样本外总收益 ⓘ</th>
        <th data-metric="oos_annual">样本外年化 ⓘ</th><th data-metric="oos_sharpe">样本外Sharpe ⓘ</th><th data-metric="selected">被选中 ⓘ</th>
      </tr></thead>
      <tbody>${cands.map((c) => `
        <tr>
          <td class="dim">${c.oos_rank ?? "—"}</td>
          <td class="num">${esc(c.label || c.combo)}</td>
          <td class="num ${(c.oos_total_pct || 0) >= 0 ? "up" : "down"}">${fmtPct(c.oos_total_pct, 1, true)}</td>
          <td class="num">${c.oos_annual_pct != null ? fmtPct(c.oos_annual_pct, 1, true) : "—"}</td>
          <td class="num">${c.oos_sharpe != null ? fmtNum(c.oos_sharpe) : "—"}</td>
          <td class="dim">${c.selected_count ?? 0}/${c.n_folds ?? 0}</td>
        </tr>`).join("")}</tbody>
    </table>` : '<div class="empty">无样本外数据</div>'}
    <div class="muted" style="margin-top:8px">选参：${folds.map((f) => `${f.train}→${f.test}=${f.selected}`).join(" · ")}</div>
  `;
}

async function recalcWalkForward() {
  const btn = $("#walk-forward");
  const note = $("#enum-note");
  if (!btn) return;
  btn.disabled = true;
  note.textContent = "样本外验证运行中（较慢），请稍候…";
  try {
    const body = await api(
      "/api/walk-forward?top=20&train-months=24&test-months=12&step-months=12&metric=sharpe",
      { quiet: true, timeoutMs: 30000 }
    );
    const jobId = (body.data || {}).job_id;
    if (!jobId) throw new Error("服务未返回任务 ID");
    const result = await pollJob(jobId, (msg) => (note.textContent = msg));
    renderWalkForward(result);
    toast("样本外验证完成");
  } catch (err) {
    toast("样本外验证失败: " + err.message, true);
  } finally {
    btn.disabled = false;
    note.textContent = "";
  }
}

/* ============================================================
 * 固定池滚动参数优化（best4 × 参数网格 walk-forward）
 * ========================================================== */

async function renderWalkForwardFixedFromLatest() {
  const box = $("#wf-fixed-result");
  if (!box) return;
  try {
    const body = await api("/api/walk-forward/fixed/latest", { quiet: true });
    const wf = body.data;
    if (wf && (wf.candidates || []).length) renderWalkForwardFixed(wf);
  } catch {
    /* 未运行过或接口异常时保持面板隐藏 */
  }
}

async function recalcWalkForwardFixed() {
  const btn = $("#wf-fixed-run");
  const note = $("#wf-fixed-note");
  if (!btn) return;
  btn.disabled = true;
  note.textContent = "滚动优化运行中（网格回测较多，需数分钟），请稍候…";
  try {
    const body = await api(
      "/api/walk-forward/fixed?momentum=25,40,60&freq=weekly,biweekly,monthly&switch=1.0,1.5" +
        "&train-months=24&test-months=12&step-months=12&metric=sharpe&switch-threshold=0.2",
      { quiet: true, timeoutMs: 30000 }
    );
    const jobId = (body.data || {}).job_id;
    if (!jobId) throw new Error("服务未返回任务 ID");
    const result = await pollJob(jobId, (msg) => (note.textContent = msg));
    renderWalkForwardFixed(result);
    toast("滚动优化完成");
  } catch (err) {
    toast("滚动优化失败: " + err.message, true);
  } finally {
    btn.disabled = false;
    note.textContent = "";
  }
}

const WF_FIXED_FREQ_LABEL = {
  daily: "日",
  weekly: "周",
  biweekly: "双周",
  monthly: "月",
};

function wfFixedParamLabel(c) {
  return `M${c.momentum} · ${WF_FIXED_FREQ_LABEL[c.freq] || c.freq} · 迟滞${c.switch_buffer}`;
}

function renderWalkForwardFixed(wf) {
  const box = $("#wf-fixed-result");
  if (!box) return;
  box.hidden = false;
  const follow = wf.follow_strategy || {};
  const folds = wf.folds || [];
  const candidates = wf.candidates || [];
  const drift = wf.param_drift || {};
  const grid = wf.grid || {};
  const windows = wf.windows || {};
  const followDsr = follow.dsr || null;
  const thr = wf.follow_strategy_thresholded || null;
  const thrDsr = thr && thr.dsr ? thr.dsr : null;
  box.innerHTML = `
    <div class="toolbar" style="margin-bottom:8px">
      <button class="btn mini" id="wf-fixed-apply">设为当前组合（首页/信号扫描跟随）</button>
      <span class="muted" id="wf-fixed-expiry"></span>
    </div>
    <div class="cards" style="grid-template-columns:repeat(auto-fit,minmax(180px,1fr))">
      <div class="metric">
        <div class="m-k">无门槛跟随（每折换最优）</div>
        <div class="m-v ${pctCls(follow.oos_total_pct)}">${fmtPct(follow.oos_total_pct, 1, true)}</div>
        <div class="m-d">Sharpe ${follow.oos_sharpe != null ? fmtNum(follow.oos_sharpe) : "—"}</div>
      </div>
      <div class="metric">
        <div class="m-k">超额 vs 等权基准</div>
        <div class="m-v ${pctCls(follow.excess_pct)}">${fmtPct(follow.excess_pct, 1, true)}</div>
        <div class="m-d">基准 ${fmtPct(follow.benchmark_total_pct, 1)}</div>
      </div>
      <div class="metric">
        <div class="m-k">折数 / 窗口</div>
        <div class="m-v">${wf.n_folds ?? "—"}</div>
        <div class="m-d">${windows.train_months || "—"}月训 · ${windows.test_months || "—"}月测 · 步长${windows.step_months || "—"}月</div>
      </div>
      <div class="metric">
        <div class="m-k">参数漂移</div>
        <div class="m-v">${drift.distinct ?? "—"} 组</div>
        <div class="m-d">${esc((drift.sequence || []).join(" → "))}</div>
      </div>
      <div class="metric">
        <div class="m-k">跟随策略 DSR</div>
        <div class="m-v ${followDsr && followDsr.dsr_prob >= 0.95 ? "up" : followDsr ? "warn" : ""}">${followDsr && followDsr.dsr_prob != null ? fmtPct(followDsr.dsr_prob * 100, 1) : "—"}</div>
        <div class="m-d">${followDsr ? `${esc(followDsr.significance_label || "")} · ${followDsr.trials || "—"} 组参数校正` : "样本不足"}</div>
      </div>
      <div class="metric">
        <div class="m-k">PBO（过拟合概率）</div>
        <div class="m-v ${wf.pbo && wf.pbo.pbo_probability < 0.25 ? "up" : wf.pbo && wf.pbo.pbo_probability < 0.5 ? "warn" : "down"}">${wf.pbo && wf.pbo.pbo_probability != null ? fmtPct(wf.pbo.pbo_probability * 100, 1) : "—"}</div>
        <div class="m-d">${wf.pbo ? `${wf.pbo.overfit_cases ?? "—"}/${wf.pbo.n_partitions ?? "—"} 条路径跑输 · 中位排名 ${wf.pbo.median_oos_rank ?? "—"}/${wf.pbo.n_strategies ?? "—"}` : "折数不足"}</div>
      </div>
    </div>
    ${thr ? `
    <div class="cards" style="grid-template-columns:repeat(auto-fit,minmax(180px,1fr))">
      <div class="metric">
        <div class="m-k">带门槛跟随（${wf.switch_threshold ?? "0.2"}）</div>
        <div class="m-v ${pctCls(thr.oos_total_pct)}">${fmtPct(thr.oos_total_pct, 1, true)}</div>
        <div class="m-d">Sharpe ${thr.oos_sharpe != null ? fmtNum(thr.oos_sharpe) : "—"}</div>
      </div>
      <div class="metric">
        <div class="m-k">超额 vs 基准</div>
        <div class="m-v ${pctCls(thr.excess_pct)}">${fmtPct(thr.excess_pct, 1, true)}</div>
        <div class="m-d">基准 ${fmtPct(thr.benchmark_total_pct, 1)}</div>
      </div>
      <div class="metric">
        <div class="m-k">参数切换次数</div>
        <div class="m-v">${thr.switches ?? "—"}</div>
        <div class="m-d">${esc(((drift.sequence_thresholded || [])).join(" → "))}</div>
      </div>
      <div class="metric">
        <div class="m-k">门槛 DSR</div>
        <div class="m-v ${thrDsr && thrDsr.dsr_prob >= 0.95 ? "up" : thrDsr ? "warn" : ""}">${thrDsr && thrDsr.dsr_prob != null ? fmtPct(thrDsr.dsr_prob * 100, 1) : "—"}</div>
        <div class="m-d">${thrDsr ? esc(thrDsr.significance_label || "") : "样本不足"}</div>
      </div>
    </div>` : ""}
    <div class="panel-title" style="margin-top:14px">逐折选参（train 段选优 → test 段样本外）</div>
    <div class="table-wrap">
      <table>
        <thead><tr><th>折</th><th>训练段</th><th>测试段</th><th>train 最优</th><th>执行参数</th><th>train ${esc(grid.metric || "sharpe")}</th></tr></thead>
        <tbody>${folds
          .map(
            (f, i) => `<tr>
              <td class="num">${i + 1}</td>
              <td class="dim">${esc(f.train)}</td>
              <td class="dim">${esc(f.test)}</td>
              <td>${esc(f.selected)}</td>
              <td>${f.executed && f.executed !== f.selected ? `<span class="tag warn">${esc(f.executed)}</span>` : esc(f.executed || f.selected)}</td>
              <td class="num">${fmtNum(f.selected_score, 3)}</td>
            </tr>`
          )
          .join("")}</tbody>
      </table>
    </div>
    <div class="panel-title" style="margin-top:14px">参数组合样本外表现（${esc(String(grid.codes || ""))}）</div>
    <div class="table-wrap">
      <table>
        <thead><tr><th>参数</th><th>样本外年化</th><th>样本外 Sharpe</th><th>选中次数</th><th>排名</th></tr></thead>
        <tbody>${candidates
          .map(
            (c) => `<tr>
              <td>${esc(wfFixedParamLabel(c))}</td>
              <td class="${pctCls(c.oos_annual_pct)}">${fmtPct(c.oos_annual_pct, 1, true)}</td>
              <td>${fmtNum(c.oos_sharpe)}</td>
              <td class="num">${c.selected_count ?? 0}/${c.n_folds ?? 0}</td>
              <td class="num">${c.oos_rank ?? "—"}</td>
            </tr>`
          )
          .join("")}</tbody>
      </table>
    </div>
    <div class="muted" style="margin-top:8px">
      无门槛：每折选 train 最优 → 测试段实盘拼接；带门槛：只有新参数 train 评分显著更优（差 ≥ ${wf.switch_threshold ?? "0.2"}）才切换。样本外数据仅供参考；正式生产建议带门槛 + DSR/PBO 校正。
    </div>
  `;
  const applyBtn = $("#wf-fixed-apply");
  if (applyBtn) {
    applyBtn.addEventListener("click", () => {
      const seq = drift.sequence_thresholded || drift.sequence || [];
      const lastExec = seq[seq.length - 1];
      const cand =
        (wf.candidates || []).find((x) => x.label === lastExec) ||
        (wf.candidates || [])[0];
      if (cand) setWalkForwardAsDefault(wf, cand);
      else toast("没有可用的参数组合", true);
    });
  }
  const expiryEl = $("#wf-fixed-expiry");
  if (expiryEl && wf.generated_at) {
    const gen = new Date(wf.generated_at);
    const testMonths = Number((wf.windows || {}).test_months || 12);
    const due = new Date(gen.getFullYear(), gen.getMonth() + testMonths, gen.getDate());
    const days = Math.ceil((due - new Date()) / 86400000);
    expiryEl.textContent =
      days <= 0
        ? `⚠ 测试窗口已于 ${due.toISOString().slice(0, 10)} 到期，建议重新运行滚动优化`
        : `距下次重优化约 ${days} 天（${due.toISOString().slice(0, 10)}）`;
  }
}

function setWalkForwardAsDefault(wf, cand) {
  if (!cand) return;
  const pools = state.pools || {};
  const want = String((wf.grid && wf.grid.codes) || "")
    .split(",")
    .map((s) => s.trim())
    .sort()
    .join(",");
  let preset = String((wf.grid && wf.grid.codes) || "");
  for (const [key, p] of Object.entries(pools.backtest_presets || {})) {
    if ([...(p.codes || [])].sort().join(",") === want) {
      preset = key;
      break;
    }
  }
  const combo = {
    preset,
    momentum: cand.momentum,
    momentum_type: $("#bt-momentum-type") ? $("#bt-momentum-type").value : "slope",
    freq: cand.freq,
    switch_buffer: cand.switch_buffer,
    start: "full",
    commission: 0.00025,
    min_commission: 0,
    max_holding_days: 0,
  };
  saveDefaultCombo(combo);
  saveLiveSignalConfig(combo, "backtest");
  const presetSel = $("#bt-preset");
  if (presetSel && ![...presetSel.options].some((o) => o.value === preset)) {
    const opt = document.createElement("option");
    opt.value = preset;
    opt.textContent = `${preset} — 滚动优化选出`;
    presetSel.appendChild(opt);
  }
  if (presetSel) presetSel.value = preset;
  setSelectValue("#bt-momentum", combo.momentum);
  setSelectValue("#bt-freq", combo.freq);
  setSelectValue("#bt-switch-buffer", combo.switch_buffer);
  syncSignalPool(preset);
  setSelectValue("#sig-momentum", combo.momentum);
  setSelectValue("#sig-switch-buffer", combo.switch_buffer);
  renderBacktestHistory();
  toast(
    `已设为默认组合：${preset} · M${cand.momentum} · ${cand.freq} · 迟滞${cand.switch_buffer}`
  );
}

/* ============================================================
 * 分段验证（走前验证）：训练段选参 → 验证段只跑一次
 * ========================================================== */

async function recalcSplitValidation() {
  const btn = $("#bt-split-run");
  const note = $("#bt-split-note");
  if (!btn) return;
  btn.disabled = true;
  note.textContent = "分段回测运行中（训练段 + 验证段各一次），请稍候…";
  try {
    const c = currentBacktestCombo();
    const body = await api(
      `/api/backtest/split?preset=${encodeURIComponent(c.preset || "best4")}` +
        `&momentum=${c.momentum}&freq=${c.freq}&commission=${c.commission}` +
        `&min_commission=${c.min_commission}&switch_buffer=${c.switch_buffer}` +
        `&max_holding_days=${c.max_holding_days ?? 0}` +
        "&train-start=2013-01-01&train-end=2019-12-31&test-start=2020-01-01&trials=118",
      { quiet: true, timeoutMs: 180000 }
    );
    renderSplitValidation(body.data);
    toast("分段验证完成");
  } catch (err) {
    toast("分段验证失败: " + err.message, true);
  } finally {
    btn.disabled = false;
    note.textContent = "";
  }
}

function renderSplitValidation(data) {
  const box = $("#bt-split-result");
  if (!box || !data) return;
  box.hidden = false;
  const train = data.train || {};
  const test = data.test || {};
  const verdict = data.verdict || {};
  const verdictCls = {
    robust: "up",
    decay: "warn",
    overfit: "down",
    unknown: "",
  }[verdict.level] || "";
  const pctFmt = (v) => fmtPct(v, 1, true);
  const numFmt = (v) => fmtNum(v);
  const dsrFmt = (v) => (v == null ? "—" : fmtPct(v * 100, 1));
  const rows = [
    ["年化收益", train.annual_return_pct, test.annual_return_pct, pctFmt],
    ["Sharpe", train.sharpe, test.sharpe, numFmt],
    ["最大回撤", train.max_dd_pct, test.max_dd_pct, fmtPct],
    ["总收益", train.total_return_pct, test.total_return_pct, pctFmt],
    ["交易次数", train.num_trades, test.num_trades, numFmt],
    ["最长连亏", train.tail_metrics && train.tail_metrics.worst_streak, test.tail_metrics && test.tail_metrics.worst_streak, (v) => (v ? `${v} 笔` : "—")],
    ["连亏合计", train.tail_metrics && train.tail_metrics.worst_streak_loss, test.tail_metrics && test.tail_metrics.worst_streak_loss, (v) => (v ? fmtNum(v, 0) : "—")],
    ["DSR 概率（118 次校正）", train.dsr && train.dsr.dsr_prob, test.dsr && test.dsr.dsr_prob, dsrFmt],
  ];
  box.innerHTML = `
    <div class="cards" style="grid-template-columns:repeat(auto-fit,minmax(220px,1fr))">
      <div class="metric">
        <div class="m-k">验证段结论</div>
        <div class="m-v ${verdictCls}">${esc(verdict.label || "—")}</div>
        <div class="m-d">${esc((verdict.notes || []).join("；"))}</div>
      </div>
      <div class="metric">
        <div class="m-k">训练段</div>
        <div class="m-v">${esc(train.start || "—")} ~ ${esc(train.end || "—")}</div>
        <div class="m-d">${train.years != null ? fmtNum(train.years, 1) + " 年" : ""} · ${train.num_trades ?? "—"} 笔</div>
      </div>
      <div class="metric">
        <div class="m-k">验证段</div>
        <div class="m-v">${esc(test.start || "—")} ~ ${esc(test.end || "—")}</div>
        <div class="m-d">${test.years != null ? fmtNum(test.years, 1) + " 年" : ""} · ${test.num_trades ?? "—"} 笔</div>
      </div>
    </div>
    <div class="table-wrap">
      <table>
        <thead><tr><th>指标</th><th>训练段</th><th>验证段</th></tr></thead>
        <tbody>${rows
          .map(
            ([k, tv, vv, fmt]) =>
              `<tr><td>${esc(k)}</td><td class="num">${fmt(tv)}</td><td class="num">${fmt(vv)}</td></tr>`
          )
          .join("")}</tbody>
      </table>
    </div>
    <div class="muted" style="margin-top:8px">
      DSR 概率按 118 次试验校正（含参数矩阵/区间/日频对照）；结论阈值：验证段年化不足训练段 40% 或 Sharpe 转负 → 疑似过拟合。
    </div>
  `;
}

/* ============================================================
 * 元标签（信号裁判）
 * ========================================================== */

const ML_FEATURE_HINT = {
  rsrs: "RSRS 原始分",
  slope: "年化斜率",
  r2: "回归 R²",
  lead: "与第二名分差（领先幅度）",
  vol_ratio: "波动率 / 历史中位数",
  volume_ratio: "量比",
  rsi: "RSI",
  above_ma: "站上 MA20",
  golden_cross: "金叉（MA20>MA60）",
  breadth: "池内通过率",
  price_ma_dist: "价格距 MA20 距离",
  days_to_month_end: "距月末天数",
};

async function renderMetaLabelFromLatest() {
  const box = $("#ml-result");
  if (!box) return;
  try {
    const body = await api("/api/meta-label/latest", { quiet: true });
    const ml = body.data;
    if (ml && ml.cv) renderMetaLabel(ml);
  } catch {
    /* 未运行过或接口异常时保持面板隐藏 */
  }
}

async function recalcMetaLabel() {
  const btn = $("#ml-run");
  const note = $("#ml-note");
  if (!btn) return;
  btn.disabled = true;
  note.textContent = "元标签运行中（历史信号重放 + 交叉验证），请稍候…";
  try {
    const body = await api(
      "/api/meta-label?codes=518880,513100,159915,510300&freq=monthly" +
        "&switch_buffer=1.5&momentum=25&k-folds=5&embargo-days=15",
      { quiet: true, timeoutMs: 30000 }
    );
    const jobId = (body.data || {}).job_id;
    if (!jobId) throw new Error("服务未返回任务 ID");
    const result = await pollJob(jobId, (msg) => (note.textContent = msg));
    renderMetaLabel(result);
    toast("元标签完成");
  } catch (err) {
    toast("元标签失败: " + err.message, true);
  } finally {
    btn.disabled = false;
    note.textContent = "";
  }
}

function renderMetaLabel(ml) {
  const box = $("#ml-result");
  if (!box) return;
  box.hidden = false;
  const cv = ml.cv || {};
  const weights = ml.weights || {};
  const rows = ml.threshold_analysis || [];
  const topWeights = Object.entries(weights).sort(
    (a, b) => Math.abs(b[1]) - Math.abs(a[1])
  );
  const hasSignal = (ml.interpretation || "").includes("区分度") &&
    !(ml.interpretation || "").includes("不足");
  box.innerHTML = `
    <div class="cards" style="grid-template-columns:repeat(auto-fit,minmax(180px,1fr))">
      <div class="metric">
        <div class="m-k">信号样本</div>
        <div class="m-v">${ml.n_samples ?? "—"}</div>
        <div class="m-d">${esc(ml.freq || "")} · ${esc((ml.date_range || []).join(" ~ "))}</div>
      </div>
      <div class="metric">
        <div class="m-k">全量胜率</div>
        <div class="m-v">${ml.base_win_rate != null ? fmtPct(ml.base_win_rate * 100, 1) : "—"}</div>
        <div class="m-d">平均收益 ${ml.base_avg_return_pct != null ? fmtPct(ml.base_avg_return_pct, 2, true) : "—"}</div>
      </div>
      <div class="metric">
        <div class="m-k">CV AUC</div>
        <div class="m-v ${cv.auc != null && cv.auc >= 0.6 ? "up" : cv.auc != null ? "warn" : ""}">${cv.auc != null ? fmtNum(cv.auc) : "—"}</div>
        <div class="m-d">准确率 ${cv.accuracy != null ? fmtPct(cv.accuracy * 100, 1) : "—"} · 精确率 ${cv.precision != null ? fmtPct(cv.precision * 100, 1) : "—"}</div>
      </div>
      <div class="metric">
        <div class="m-k">裁判结论</div>
        <div class="m-v ${hasSignal ? "up" : "warn"}">${hasSignal ? "有区分度" : "区分度不足"}</div>
        <div class="m-d">${esc(ml.interpretation || "—")}</div>
      </div>
    </div>
    <div class="panel-title" style="margin-top:14px">特征权重（标准化系数，绝对值越大越重要）</div>
    <div class="table-wrap">
      <table>
        <thead><tr><th>特征</th><th>权重</th><th>含义</th></tr></thead>
        <tbody>${topWeights
          .map(
            ([k, v]) => `<tr>
              <td>${esc(k)}</td>
              <td class="num ${v > 0 ? "up" : v < 0 ? "down" : ""}">${fmtNum(v, 3)}</td>
              <td class="dim">${esc(ML_FEATURE_HINT[k] || "")}</td>
            </tr>`
          )
          .join("")}</tbody>
      </table>
    </div>
    <div class="panel-title" style="margin-top:14px">阈值分析（P≥t 才执行时的表现）</div>
    <div class="table-wrap">
      <table>
        <thead><tr><th>阈值</th><th>执行笔数</th><th>占比</th><th>胜率</th><th>平均收益</th></tr></thead>
        <tbody>${rows
          .map(
            (r) => `<tr>
              <td>P≥${fmtNum(r.threshold, 2)}</td>
              <td class="num">${r.trades}</td>
              <td class="num">${fmtPct(r.share * 100, 1)}</td>
              <td class="${r.win_rate >= (ml.base_win_rate || 0) ? "up" : "down"}">${fmtPct(r.win_rate * 100, 1)}</td>
              <td class="${(r.avg_return_pct || 0) >= 0 ? "up" : "down"}">${fmtPct(r.avg_return_pct, 2, true)}</td>
            </tr>`
          )
          .join("")}</tbody>
      </table>
    </div>
    <div class="muted" style="margin-top:8px">
      元标签不改变主信号；AUC ≥ 0.6 且高阈值段胜率显著提升时，可作为"强信号全仓 / 弱信号半仓或放弃"的仓位依据。Purged K-Fold + Embargo 避免相邻样本重叠泄漏。
    </div>
  `;
}

/* ============================================================
 * 参数体检：时间障碍 A/B + 费率/滑点敏感性
 * ========================================================== */

async function recalcTimeBarrierAB() {
  const btn = $("#bt-ab-run");
  const note = $("#bt-ab-note");
  if (!btn) return;
  btn.disabled = true;
  note.textContent = "运行中（关闭/开启各一次回测）…";
  try {
    const c = currentBacktestCombo();
    const base =
      `/api/backtest?preset=${encodeURIComponent(c.preset || "best4")}` +
      `&momentum=${c.momentum}&freq=${c.freq}&start=${c.start}&commission=${c.commission}` +
      `&min_commission=${c.min_commission}&switch_buffer=${c.switch_buffer}`;
    const [off, on] = await Promise.all([
      api(base + "&max_holding_days=0", { quiet: true, timeoutMs: 180000 }),
      api(base + `&max_holding_days=${c.max_holding_days || 60}`, {
        quiet: true,
        timeoutMs: 180000,
      }),
    ]);
    renderTimeBarrierAB(off.data, on.data);
    toast("时间障碍 A/B 完成");
  } catch (err) {
    toast("A/B 失败: " + err.message, true);
  } finally {
    btn.disabled = false;
    note.textContent = "";
  }
}

function renderTimeBarrierAB(off, on) {
  const box = $("#bt-ab-result");
  if (!box) return;
  box.hidden = false;
  const pick = (d) => {
    const tail = d.tail_metrics || {};
    const perf = d.performance || {};
    return {
      annual: perf.annual_return_pct,
      sharpe: perf.sharpe,
      maxdd: perf.max_dd_pct,
      trades: perf.num_trades,
      tb: (d.trades || []).filter((t) => t.action === "时间障碍卖出").length,
      streak: tail.worst_streak,
    };
  };
  const a = pick(off);
  const b = pick(on);
  const holdDays = on.max_holding_days || 60;
  const pctFmt = (v) => fmtPct(v, 1, true);
  const numFmt = (v) => fmtNum(v);
  const ddFmt = (v) => fmtPct(v, 1);
  const streakFmt = (v) => (v ? `${v} 笔` : "—");
  const rows = [
    ["年化收益", a.annual, b.annual, pctFmt],
    ["Sharpe", a.sharpe, b.sharpe, numFmt],
    ["最大回撤", a.maxdd, b.maxdd, ddFmt],
    ["交易次数", a.trades, b.trades, numFmt],
    ["时间障碍卖出", a.tb, b.tb, (v) => `${v} 笔`],
    ["最长连亏", a.streak, b.streak, streakFmt],
  ];
  box.innerHTML = `
    <div class="table-wrap">
      <table>
        <thead><tr><th>指标</th><th>关闭时间障碍</th><th>${holdDays} 天时间障碍</th></tr></thead>
        <tbody>${rows
          .map(
            ([k, av, bv, fmt]) =>
              `<tr><td>${esc(k)}</td><td class="num">${fmt(av)}</td><td class="num">${fmt(bv)}</td></tr>`
          )
          .join("")}</tbody>
      </table>
    </div>`;
}

async function renderSensitivityFromLatest() {
  const box = $("#bt-sens-result");
  if (!box) return;
  try {
    const body = await api("/api/backtest/sensitivity/latest", { quiet: true });
    const s = body.data;
    if (s && (s.rows || []).length) renderSensitivity(s);
  } catch {
    /* 未运行过或接口异常时保持隐藏 */
  }
}

async function recalcSensitivity() {
  const btn = $("#bt-sens-run");
  const note = $("#bt-sens-note");
  if (!btn) return;
  btn.disabled = true;
  note.textContent = "敏感性运行中（6 组配置，需 1-3 分钟）…";
  try {
    const c = currentBacktestCombo();
    const body = await api(
      `/api/backtest/sensitivity?preset=${encodeURIComponent(c.preset || "best4")}` +
        `&momentum=${c.momentum}&freq=${c.freq}&start=${c.start}&min_commission=${c.min_commission}` +
        `&switch_buffer=${c.switch_buffer}&max_holding_days=${c.max_holding_days || 0}` +
        "&commission_grid=0.00025,0.0001,0&slippage_grid=0,0.0005",
      { quiet: true, timeoutMs: 30000 }
    );
    const jobId = (body.data || {}).job_id;
    if (!jobId) throw new Error("服务未返回任务 ID");
    const result = await pollJob(jobId, (msg) => (note.textContent = msg));
    renderSensitivity(result);
    toast("敏感性完成");
  } catch (err) {
    toast("敏感性失败: " + err.message, true);
  } finally {
    btn.disabled = false;
    note.textContent = "";
  }
}

function renderSensitivity(s) {
  const box = $("#bt-sens-result");
  if (!box) return;
  box.hidden = false;
  const rows = s.rows || [];
  const c = s.combo || {};
  const anns = rows.map((r) => r.annual_return_pct ?? 0);
  const min = Math.min(...anns);
  const max = Math.max(...anns);
  box.innerHTML = `
    <div class="muted" style="margin-bottom:8px">
      ${esc(c.pool_label || c.preset || "")} · 年化区间 ${fmtPct(min, 1, true)} ~ ${fmtPct(max, 1, true)}
    </div>
    <div class="table-wrap">
      <table>
        <thead><tr><th>佣金</th><th>滑点</th><th>年化</th><th>Sharpe</th><th>最大回撤</th><th>交易</th><th>期末净值</th></tr></thead>
        <tbody>${rows
          .map(
            (r) => `<tr>
              <td>${r.commission === 0 ? "免佣" : `万${r.commission * 10000}`}</td>
              <td>${r.slippage === 0 ? "无" : `万${r.slippage * 10000}`}</td>
              <td class="${pctCls(r.annual_return_pct)}">${fmtPct(r.annual_return_pct, 1, true)}</td>
              <td>${fmtNum(r.sharpe)}</td>
              <td class="down">${fmtPct(r.max_dd_pct, 1)}</td>
              <td class="num">${fmtNum(r.num_trades, 0)}</td>
              <td class="num">¥${fmtNum(r.final_nav, 0)}</td>
            </tr>`
          )
          .join("")}</tbody>
      </table>
    </div>`;
}

async function recalcSizingAB() {
  const btn = $("#bt-sizing-run");
  const note = $("#bt-sizing-note");
  if (!btn) return;
  btn.disabled = true;
  note.textContent = "运行中（全仓/规则化各一次回测）…";
  try {
    const c = currentBacktestCombo();
    const base =
      `/api/backtest?preset=${encodeURIComponent(c.preset || "best4")}` +
      `&momentum=${c.momentum}&freq=${c.freq}&start=${c.start}&commission=${c.commission}` +
      `&min_commission=${c.min_commission}&switch_buffer=${c.switch_buffer}` +
      `&max_holding_days=${c.max_holding_days || 0}`;
    const [full, rule] = await Promise.all([
      api(base + "&position_mode=full", { quiet: true, timeoutMs: 180000 }),
      api(base + "&position_mode=rule", { quiet: true, timeoutMs: 180000 }),
    ]);
    renderSizingAB(full.data, rule.data);
    toast("仓位规则 A/B 完成");
  } catch (err) {
    toast("A/B 失败: " + err.message, true);
  } finally {
    btn.disabled = false;
    note.textContent = "";
  }
}

function renderSizingAB(full, rule) {
  const box = $("#bt-sizing-result");
  if (!box) return;
  box.hidden = false;
  const pick = (d) => {
    const tail = d.tail_metrics || {};
    const perf = d.performance || {};
    return {
      annual: perf.annual_return_pct,
      sharpe: perf.sharpe,
      maxdd: perf.max_dd_pct,
      trades: perf.num_trades,
      streak: tail.worst_streak,
      nav: perf.final_nav,
    };
  };
  const a = pick(full);
  const b = pick(rule);
  const pctFmt = (v) => fmtPct(v, 1, true);
  const numFmt = (v) => fmtNum(v);
  const ddFmt = (v) => fmtPct(v, 1);
  const streakFmt = (v) => (v ? `${v} 笔` : "—");
  const rows = [
    ["年化收益", a.annual, b.annual, pctFmt],
    ["Sharpe", a.sharpe, b.sharpe, numFmt],
    ["最大回撤", a.maxdd, b.maxdd, ddFmt],
    ["交易次数", a.trades, b.trades, numFmt],
    ["最长连亏", a.streak, b.streak, streakFmt],
    ["期末净值", a.nav, b.nav, (v) => "¥" + fmtNum(v, 0)],
  ];
  box.innerHTML = `
    <div class="table-wrap">
      <table>
        <thead><tr><th>指标</th><th>全仓</th><th>规则化（strong 100% / medium 70%·50%）</th></tr></thead>
        <tbody>${rows
          .map(
            ([k, av, bv, fmt]) =>
              `<tr><td>${esc(k)}</td><td class="num">${fmt(av)}</td><td class="num">${fmt(bv)}</td></tr>`
          )
          .join("")}</tbody>
      </table>
    </div>`;
}

async function recalcScan() {
  const btn = $("#sc-recalc");
  const note = $("#sc-note");
  if (!btn) return;
  btn.disabled = true;
  note.textContent = "全市场扫描运行中（约数分钟），请稍候…";
  try {
    const minSizeYi = parseFloat($("#sc-min-size") ? $("#sc-min-size").value : "") || 0;
    const minTurnoverYi =
      parseFloat($("#sc-min-turnover") ? $("#sc-min-turnover").value : "") || 0;
    const body = await api(
      `/api/etf-scan/recalc?top=640&min-days=500` +
        `&min-size=${minSizeYi * 1e8}&min-turnover=${minTurnoverYi}`,
      { quiet: true, timeoutMs: 30000 }
    );
    const jobId = (body.data || {}).job_id;
    if (!jobId) throw new Error("服务未返回任务 ID");
    await pollJob(jobId, (msg) => (note.textContent = msg));
    await renderScreener(false);
    toast("全市场扫描完成");
  } catch (err) {
    toast("扫描失败: " + err.message, true);
  } finally {
    btn.disabled = false;
    note.textContent = "";
  }
}

function renderTradesTable(trades) {
  const rows = [...trades].reverse().slice(0, 20);
  const buy = (t) => (t.action || "").includes("买入");
  const sell = (t) => (t.action || "").includes("卖出");
  $("#bt-trades").innerHTML = rows.length
    ? `
    <table>
      <thead><tr>
        <th>日期</th><th>动作</th><th>代码</th><th>名称</th>
        <th>价格</th><th>数量</th><th>金额</th><th>盈亏</th><th>原因</th>
      </tr></thead>
      <tbody>
        ${rows
          .map((t) => {
            const pnlTxt = sell(t) && t.pnl != null
              ? `${t.pnl >= 0 ? "+" : ""}${fmtNum(t.pnl, 0)} (${fmtPct(t.pnl_pct, 1, true)})`
              : "—";
            const pnlCls = sell(t) && t.pnl != null ? (t.pnl >= 0 ? "up" : "down") : "dim";
            return `
            <tr>
              <td class="num">${esc(t.date)}</td>
              <td class="${buy(t) ? "up" : "down"}">${esc(t.action)}</td>
              <td>${esc(t.code)}</td>
              <td>${esc(shortName(t.name, t.code))}</td>
              <td class="num">${fmtNum(t.price)}</td>
              <td class="num">${fmtNum(t.shares, 0)}</td>
              <td class="num">${fmtNum(t.amount, 0)}</td>
              <td class="num ${pnlCls}">${pnlTxt}</td>
              <td class="dim">${esc(t.reason || "")}</td>
            </tr>`;
          })
          .join("")}
      </tbody>
    </table>`
    : '<div class="empty">暂无交易记录</div>';
}

async function renderPresetPoolState() {
  const sub = $("#pp-sub");
  const box = $("#pp-current");
  if (!sub && !box) return;
  try {
    const body = await api("/api/preset-pool", { quiet: true });
    const data = body.data || {};
    const presets = data.presets || [];
    const scanGen = data.scan && data.scan.generated_at;
    if (sub) {
      sub.textContent = presets.length
        ? `${presets.length} 个预设池 · 全市场扫描 ${scanGen ? String(scanGen).slice(0, 10) : "—"}`
        : "尚未保存预设池";
    }
    if (box) {
      box.innerHTML = presets.length
        ? `
        <table>
          <thead><tr><th>池名</th><th>描述</th><th>标的（名称 + 代码）</th><th>状态</th></tr></thead>
          <tbody>
            ${presets
              .map(
                (p) => `
                <tr>
                  <td>${esc(p.pool_key)}</td>
                  <td class="dim">${esc(p.description || "")}</td>
                  <td>${(p.codes || [])
                    .map((c, i) => `${esc((p.names || [])[i] || c)}(${esc(c)})`)
                    .join("、")}</td>
                  <td class="dim">${p.enabled ? "启用" : "停用"}</td>
                </tr>`
              )
              .join("")}
          </tbody>
        </table>`
        : '<span class="muted">暂无预设池（先点「生成预设池」，预览后保存）</span>';
    }
  } catch {
    /* 服务不可用时不打扰页面 */
  }
}

function renderPresetCandidates(result) {
  const box = $("#pp-candidates");
  if (!box) return;
  const cands = (result || {}).candidates || [];
  if (!cands || !cands.length) {
    box.innerHTML = '<div class="empty">未生成候选</div>';
    return;
  }
  const maxScore = Math.max(...cands.map((c) => c.composite_score || 0));
  box.innerHTML = `
    <table>
      <thead><tr>
        <th>#</th><th>代码</th><th>名称</th><th>类别</th>
        <th data-metric="composite">综合分 ⓘ</th><th>平均相关</th><th>四维分</th>
        <th data-metric="annual_vol">年化波动 ⓘ</th><th data-metric="annual">年化收益 ⓘ</th><th data-metric="sharpe">Sharpe ⓘ</th><th data-metric="max_dd">MaxDD ⓘ</th>
      </tr></thead>
      <tbody>
        ${cands
          .map(
            (c, i) => `
              <tr>
                <td class="dim">${i + 1}</td>
                <td>${esc(c.code)}</td>
                <td>${esc(c.name)}</td>
                <td class="dim">${esc(c.category)}</td>
                <td class="num ${c.composite_score === maxScore ? "up" : ""}">${fmtNum(c.composite_score, 1)}</td>
                <td class="num ${c.avg_corr != null && c.avg_corr > 0.6 ? "warn" : ""}">${c.avg_corr != null ? c.avg_corr.toFixed(2) : "—"}${c.corr_override ? " ⚠" : ""}</td>
                <td class="num">${c.screener_total != null ? c.screener_total + "/20" : "—"}</td>
                <td class="num">${fmtPct((c.volatility || 0) * 100, 1)}</td>
                <td class="num ${(c.annual_return || 0) >= 0 ? "up" : "down"}">${fmtPct((c.annual_return || 0) * 100, 1, true)}</td>
                <td class="num">${fmtNum(c.sharpe_ratio)}</td>
                <td class="num down">${fmtPct((c.max_drawdown || 0) * 100, 1)}</td>
              </tr>`
          )
          .join("")}
      </tbody>
    </table>
    <div class="toolbar" style="margin-top:8px">
      <button class="btn ghost" id="pp-apply">保存为预设池</button>
      <span class="muted">保存后写入 MySQL momentum_pools，枚举/回测/扫描自动使用该池</span>
    </div>`;
  const removedCorr = (result || {}).removed_corr || [];
  const removedNoData = (result || {}).removed_no_data || [];
  if (removedCorr.length || removedNoData.length) {
    box.innerHTML += `
      <div class="muted" style="margin-top:8px;font-size:12.5px">
        ${removedCorr.length ? `<div>⚠ 相关性超限剔除：${removedCorr.map((d) => `${d.code} ${d.name}（与 ${d.with_code} 相关 ${d.max_corr}）`).join("；")}</div>` : ""}
        ${removedNoData.length ? `<div>⚠ 无本地行情剔除：${removedNoData.map((d) => `${d.code} ${d.name}`).join("；")}（请先联网重新扫描全市场）</div>` : ""}
      </div>`;
  }
  const applyBtn = $("#pp-apply");
  if (applyBtn) applyBtn.addEventListener("click", applyPresetPool);
}

async function buildPresetPool() {
  const btn = $("#pp-build");
  const note = $("#pp-note");
  if (!btn) return;
  btn.disabled = true;
  note.textContent = "正在从全市场评分生成候选…";
  try {
    const minBars = $("#pp-exclude-new") && $("#pp-exclude-new").checked ? 1000 : 0;
    const minSizeYi = parseFloat($("#pp-min-size") ? $("#pp-min-size").value : "") || 0;
    const minTurnoverYi = parseFloat($("#pp-min-turnover") ? $("#pp-min-turnover").value : "") || 0;
    const body = await api(
      `/api/preset-pool/build?target-size=10&min-bars=${minBars}` +
        `&min-size=${minSizeYi * 1e8}&min-turnover=${minTurnoverYi * 1e8}`,
      {
      quiet: true,
      timeoutMs: 30000,
      }
    );
    const jobId = (body.data || {}).job_id;
    if (!jobId) throw new Error("服务未返回任务 ID");
    const result = await pollJob(jobId, (msg) => (note.textContent = msg));
    renderPresetCandidates(result || {});
    toast(`已生成 ${((result || {}).candidates || []).length} 只候选，可预览后保存`);
  } catch (err) {
    toast("生成失败: " + err.message, true);
  } finally {
    btn.disabled = false;
    note.textContent = "";
  }
}

async function applyPresetPool() {
  const rows = [...$$("#pp-candidates tbody tr")];
  const codes = rows
    .map((tr) => (tr.cells[1] ? tr.cells[1].textContent.trim() : ""))
    .filter(Boolean);
  const poolKey = ($("#pp-key").value || "veteran").trim();
  if (!codes.length) {
    toast("没有可保存的候选", true);
    return;
  }
  try {
    const body = await api("/api/preset-pool/apply", {
      method: "POST",
      body: {
        pool_key: poolKey,
        codes,
        description: `预设池 ${poolKey}（${codes.length} 只）`,
      },
      timeoutMs: 30000,
    });
    toast(`预设池 ${body.data.pool_key} 已保存到 MySQL（${codes.length} 只）`);
    await renderPresetPoolState();
  } catch (err) {
    toast("保存失败: " + err.message, true);
  }
}

/* ============================================================
 * 选品池
 * ========================================================== */

async function renderScreener(force) {
  const body = await api(`/api/etf-scan?top=640${force ? "" : ""}`);
  state.etfScan = applyEnvelope(body);
  const scan = state.etfScan;
  const results = scan.results || [];

  const cats = [...new Set(results.map((r) => r.category || "其他"))].sort();
  const catSel = $("#sc-category");
  if (catSel.options.length <= 1) {
    cats.forEach((c) => {
      const opt = document.createElement("option");
      opt.value = c;
      opt.textContent = c;
      catSel.appendChild(opt);
    });
  }
  $("#sc-subtitle").textContent =
    `共 ${scan.total_tested || results.length} 只候选 · 生成于 ${scan.generated_at || "—"}`;

  const topN = Math.min(Number($("#sc-top").value), results.length);
  const cat = catSel.value;
  let filtered = results;
  if (cat) filtered = filtered.filter((r) => r.category === cat);
  filtered = [...filtered]
    .sort((a, b) => (b.composite_score || 0) - (a.composite_score || 0))
    .slice(0, topN);

  $("#sc-table").innerHTML = `
    <table>
      <thead><tr>
        <th>#</th><th>代码</th><th>名称</th><th>类别</th><th>子类</th>
        <th data-metric="annual">年化 ⓘ</th><th data-metric="max_dd">最大回撤 ⓘ</th><th data-metric="sharpe">夏普 ⓘ</th><th data-metric="annual_vol">波动 ⓘ</th>
        <th data-metric="signal_wr10">信号胜率10d ⓘ</th><th data-metric="signal_wr20">信号胜率20d ⓘ</th><th data-metric="composite">综合评分 ⓘ</th>
      </tr></thead>
      <tbody>
        ${filtered
          .map((r, i) => `
            <tr>
              <td class="dim">${i + 1}</td>
              <td>${esc(r.code)}</td>
              <td>${esc(r.name)}</td>
              <td>${esc(r.category || "")}</td>
              <td class="dim">${esc(r.subcategory || "")}</td>
              <td class="num ${pctCls(r.annual_return)}">${fmtPct(r.annual_return * 100, 1, true)}</td>
              <td class="num down">${fmtPct(r.max_drawdown * 100, 1)}</td>
              <td class="num">${fmtNum(r.sharpe_ratio)}</td>
              <td class="num">${fmtPct(r.volatility * 100, 1)}</td>
              <td class="num">${fmtPct((r.signal_win_rate_10d || 0) * 100, 1)}</td>
              <td class="num">${fmtPct((r.signal_win_rate_20d || 0) * 100, 1)}</td>
              <td class="num"><b>${fmtNum(r.composite_score, 1)}</b></td>
            </tr>`)
          .join("")}
      </tbody>
    </table>`;

  // 四维选品（按需加载）
  try {
    if (!state.screener || force) {
      const sbody = await api("/api/screener" + (force ? "?refresh=1" : ""), {
        quiet: !force,
        progress: "正在运行四维选品（首次可能需要 1-3 分钟）…",
        timeoutMs: force ? 600000 : 60000,
      });
      state.screener = applyEnvelope(sbody);
    }
    renderScreenerRecommend(state.screener);
  } catch (err) {
    $("#sc-recommend").innerHTML = `<div class="empty">四维选品不可用：${esc(err.message)}</div>`;
    $("#sc-corr").innerHTML = "";
  }
  renderPresetPoolState();
}

function renderScreenerRecommend(sc) {
  const rec = sc.recommended || [];
  $("#sc-recommend").innerHTML = rec.length
    ? `
    <table>
      <thead><tr>
        <th>代码</th><th>名称</th><th>类别</th><th>方向</th><th>流动</th>
        <th>独立</th><th data-metric="annual_vol">波动 ⓘ</th><th data-metric="composite">总分 ⓘ</th><th data-metric="cagr">CAGR ⓘ</th><th data-metric="amount">日均额 ⓘ</th>
      </tr></thead>
      <tbody>
        ${rec
          .map((r) => `
            <tr>
              <td>${esc(r.code)}</td>
              <td>${esc(r.name)}</td>
              <td>${esc(r.category)}</td>
              <td class="num">${r.s_dir}/5</td>
              <td class="num">${r.s_liq}/5</td>
              <td class="num">${r.s_corr}/5</td>
              <td class="num">${r.s_vol}/5</td>
              <td class="num"><b>${r.total}/20</b></td>
              <td class="num ${pctCls(r.cagr)}">${fmtPct(r.cagr * 100, 0, true)}</td>
              <td class="num">${fmtNum(r.avg_amt, 0)}亿</td>
            </tr>`)
          .join("")}
      </tbody>
    </table>`
    : '<div class="empty">暂无推荐</div>';

  renderCorrMatrix(sc.correlation_matrix || {});
}

function renderCorrMatrix(matrix) {
  const codes = Object.keys(matrix).sort();
  if (!codes.length) {
    $("#sc-corr").innerHTML = '<div class="empty">无相关性数据</div>';
    return;
  }
  const cellColor = (v) => {
    const t = Math.max(0, Math.min(1, (v - 0.2) / 0.8));
    const r = Math.round(40 + t * 190);
    const g = Math.round(60 + (1 - t) * 90);
    const b = Math.round(120 + (1 - t) * 90);
    return `rgba(${r},${g},${b},0.85)`;
  };
  const header = `<div class="corr-row"><span class="corr-code"></span>` +
    codes.map((c) => `<span class="corr-cell dim">${esc(c.slice(2))}</span>`).join("") + `</div>`;
  const rows = codes
    .map((c1) => {
      const cells = codes
        .map((c2) => {
          const v = matrix[c1]?.[c2];
          if (v == null) return `<span class="corr-cell">—</span>`;
          return `<span class="corr-cell" style="background:${cellColor(v)};color:#fff" title="${esc(c1)}/${esc(c2)} = ${fmtNum(v, 2)}">${fmtNum(v, 2)}</span>`;
        })
        .join("");
      return `<div class="corr-row"><span class="corr-code">${esc(c1)}</span>${cells}</div>`;
    })
    .join("");
  $("#sc-corr").innerHTML = `<div class="corr-grid">${header}${rows}</div>`;
}

/* ============================================================
 * 回测历史：展示 + 选中设为默认组合（首页/信号扫描联动）
 * ========================================================== */

function comboFromParams(p) {
  return {
    preset: p.preset || p.pool || "",
    momentum: p.momentum ?? 25,
    momentum_type: p.momentum_type || "legacy",
    freq: p.freq || "monthly",
    start: p.start || "full",
    commission: p.commission ?? 0.00025,
    min_commission: p.min_commission ?? 0,
    switch_buffer: p.switch_buffer ?? 1.0,
    max_holding_days: p.max_holding_days ?? 0,
    position_mode: p.position_mode || "full",
    // 表单不暴露这两个参数，选中历史记录时归一化为当前默认值
    position_fractions: "1.0,0.7,0.5",
    slippage_rate: "0.0005",
  };
}

function currentBacktestCombo() {
  const presetSel = $("#bt-preset");
  return {
    preset: presetSel ? presetSel.value : "",
    momentum: $("#bt-momentum") ? $("#bt-momentum").value : 25,
    freq: $("#bt-freq") ? $("#bt-freq").value : "monthly",
    start: $("#bt-start") ? $("#bt-start").value : "full",
    commission: $("#bt-commission") ? $("#bt-commission").value : 0.00025,
    min_commission: $("#bt-min-commission") ? $("#bt-min-commission").value : 0,
    switch_buffer: $("#bt-switch-buffer") ? $("#bt-switch-buffer").value : 1.0,
    max_holding_days: $("#bt-max-hold") ? $("#bt-max-hold").value : "0",
    position_mode: $("#bt-position-mode") ? $("#bt-position-mode").value : "full",
    position_fractions: "1.0,0.7,0.5",
    slippage_rate: "0.0005",
  };
}

function comboMatches(a, b) {
  // ✓「当前默认」匹配策略（曾出现多条同标问题，规则如下）：
  // 1) 只要有一方带 params_key，就按服务端唯一 key 精确比对 —— 同配置只可能一条 ✓；
  // 2) 双方都无 key（如滚动优化直接设置的默认）才退化为全字段比较，
  //    且历史记录缺失 hidden 参数（时间障碍/滑点/仓位）视为不可验证，不参与匹配。
  if (a.params_key || b.params_key) {
    return Boolean(a.params_key && b.params_key && String(a.params_key) === String(b.params_key));
  }
  const norm = (v, d) =>
    v === null || v === undefined || v === "" ? d : v;
  const hasAll = (o) =>
    o.max_holding_days !== undefined &&
    o.position_mode !== undefined &&
    o.position_fractions !== undefined &&
    o.slippage_rate !== undefined;
  if (!hasAll(a) || !hasAll(b)) return false;
  return (
    String(a.preset || a.pool || "") === String(b.preset || b.pool || "") &&
    String(a.momentum ?? "") === String(b.momentum ?? "") &&
    String(norm(a.momentum_type, "legacy")) === String(norm(b.momentum_type, "legacy")) &&
    String(a.freq ?? "") === String(b.freq ?? "") &&
    String(a.start ?? "") === String(b.start ?? "") &&
    String(a.commission ?? "") === String(b.commission ?? "") &&
    String(a.min_commission ?? "") === String(b.min_commission ?? "") &&
    String(a.switch_buffer ?? "") === String(b.switch_buffer ?? "") &&
    String(norm(a.max_holding_days, 0)) === String(norm(b.max_holding_days, 0)) &&
    String(norm(a.position_mode, "full")) === String(norm(b.position_mode, "full")) &&
    String(norm(a.position_fractions, "1.0,0.7,0.5")) ===
      String(norm(b.position_fractions, "1.0,0.7,0.5")) &&
    String(norm(a.slippage_rate, "0.0005")) ===
      String(norm(b.slippage_rate, "0.0005"))
  );
}

export async function saveLiveSignalConfig(combo, source = "manual", paramsKey = null) {
  // 回测选中的组合写入实盘信号默认配置（signal_default_config）：
  // 调度 14:30 / 其余时段 / 首页 / 手动扫描共用同一份。
  const pools = state.pools || {};
  const preset = combo.preset || "";
  const knownPool =
    !!(pools.signal_pools && pools.signal_pools[preset]) ||
    /^\d{6}$/.test(preset);
  if (!knownPool) return; // 自定义多代码池无法作为信号池 key，跳过
  const body = {
    pool_key: preset,
    momentum: Number(combo.momentum),
    momentum_type: combo.momentum_type || ($("#bt-momentum-type") ? $("#bt-momentum-type").value : "slope"),
    switch_buffer: Number(combo.switch_buffer ?? 1.5),
    source,
  };
  if (paramsKey) body.params_key = paramsKey;
  try {
    await api("/api/signal-config", { method: "POST", quiet: true, body });
  } catch (err) {
    toast("默认信号配置保存失败: " + err.message, true);
  }
}

const FREQ_LABEL = { daily: "日频", weekly: "周频", biweekly: "双周", monthly: "月频" };
const MOM_TYPE_LABEL = {
  legacy: "原版RSRS",
  simple: "区间涨幅",
  slope: "斜率",
  weighted_slope: "加权斜率",
  weighted_slope_v2: "加权斜率-V2",
  rsrs: "RSRS",
};
const START_LABEL = {
  full: "全部",
  "10y": "近10年",
  "7y": "近7年",
  "5y": "近5年",
  "3y": "近3年",
  "2y": "近2年",
  "1y": "近1年",
};

function formatComboParams(p) {
  const parts = [];
  if (p.momentum_type) {
    parts.push(MOM_TYPE_LABEL[p.momentum_type] || p.momentum_type);
  }
  parts.push(FREQ_LABEL[p.freq] || p.freq || "月频");
  parts.push(START_LABEL[p.start] || p.start || "全部");
  const commissionBp = Number(p.commission ?? 0.00025) * 10000;
  parts.push(
    commissionBp === 0
      ? "免佣"
      : `万${Number.isInteger(commissionBp) ? commissionBp : commissionBp.toFixed(1)}`
  );
  parts.push(String(p.min_commission ?? 0) === "0" ? "免5" : "最低5元");
  if (p.switch_buffer != null && Number(p.switch_buffer) > 1) {
    parts.push(`迟滞${p.switch_buffer}`);
  }
  if (p.max_holding_days && Number(p.max_holding_days) > 0) {
    parts.push(`${p.max_holding_days}天障碍`);
  }
  if (p.position_mode === "rule") {
    const fracs = String(p.position_fractions || "1.0,0.7,0.5")
      .split(",")
      .map((x) => Math.round(Number(x) * 100))
      .join("/");
    parts.push(`规则仓${fracs}`);
  } else if (p.position_mode && p.position_mode !== "full") {
    parts.push(String(p.position_mode));
  }
  if (p.slippage_rate != null) {
    parts.push(
      Number(p.slippage_rate) === 0
        ? "无滑点"
        : `滑点万${Number(p.slippage_rate) * 10000}`
    );
  }
  return parts.join(" · ");
}

async function loadBacktestHistory() {
  const box = $("#bt-history");
  if (!box) return;
  try {
    const body = await api(
      `/api/backtest/history?limit=${_historyPageSize}&offset=${_historyPage * _historyPageSize}`,
      { quiet: true }
    );
    const data = body.data || {};
    _historyItems = (data.items || []).filter(
      (it) => it.params && (it.params.preset || it.params.pool)
    );
    _historyTotal = data.total ?? _historyItems.length;
    const totalPages = Math.max(1, Math.ceil(_historyTotal / _historyPageSize));
    if (_historyPage >= totalPages && _historyPage > 0) {
      _historyPage = totalPages - 1;
      loadBacktestHistory();
      return;
    }
    renderBacktestHistory();
  } catch (err) {
    box.innerHTML = `<div class="empty">历史加载失败：${esc(err.message)}</div>`;
  }
}

function renderBacktestHistory() {
  const box = $("#bt-history");
  if (!box) return;
  if (!_historyItems.length) {
    box.innerHTML = '<div class="empty">暂无历史（运行回测后自动记录）</div>';
    return;
  }
  const combo = loadDefaultCombo();
  const totalPages = Math.max(1, Math.ceil(_historyTotal / _historyPageSize));
  box.innerHTML = `
    <div class="toolbar" style="margin-bottom:8px">
      <span class="muted">共 ${_historyTotal} 条 · 第 ${_historyPage + 1}/${totalPages} 页</span>
      <label>每页
        <select id="bt-history-size">
          ${[10, 20, 50]
            .map(
              (n) =>
                `<option value="${n}"${n === _historyPageSize ? " selected" : ""}>${n} 条</option>`
            )
            .join("")}
        </select>
      </label>
      <button class="btn mini" id="bt-history-prev" ${_historyPage === 0 ? "disabled" : ""}>上一页</button>
      <button class="btn mini" id="bt-history-next" ${_historyPage >= totalPages - 1 ? "disabled" : ""}>下一页</button>
    </div>
    <table>
      <thead><tr>
        <th>组合</th><th>参数</th><th>年化</th><th>最大回撤</th><th>Sharpe</th><th>交易</th><th>时间</th>
      </tr></thead>
      <tbody>
        ${_historyItems.map((it, i) => historyRowHtml(it, i, combo)).join("")}
      </tbody>
    </table>`;
  const sizeSel = $("#bt-history-size");
  if (sizeSel) {
    sizeSel.addEventListener("change", (ev) => {
      _historyPageSize = Number(ev.target.value);
      _historyPage = 0;
      loadBacktestHistory();
    });
  }
  const prevBtn = $("#bt-history-prev");
  if (prevBtn) {
    prevBtn.addEventListener("click", () => {
      if (_historyPage > 0) {
        _historyPage -= 1;
        loadBacktestHistory();
      }
    });
  }
  const nextBtn = $("#bt-history-next");
  if (nextBtn) {
    nextBtn.addEventListener("click", () => {
      if (_historyPage < totalPages - 1) {
        _historyPage += 1;
        loadBacktestHistory();
      }
    });
  }
  box.querySelectorAll("button[data-select]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const item = _historyItems[Number(btn.dataset.select)];
      if (item) selectBacktestHistory(item);
    });
  });
}

function historyRowHtml(it, i, combo) {
  const p = it.params || {};
  const s = it.summary || {};
  const label = p.preset || p.pool || "自定义";
  const isDefault = !!(combo && comboMatches({ ...p, params_key: it.params_key }, combo));
  const sel = isDefault ? ' class="sel"' : "";
  return `<tr data-i="${i}"${sel}>
    <td>${esc(label)}</td>
    <td class="dim">${esc(formatComboParams(p))} · ${esc(String(p.momentum ?? 25))}日</td>
    <td class="${pctCls(s.annual_return_pct)}">${fmtPct(s.annual_return_pct, 1, true)}</td>
    <td class="down">${fmtPct(s.max_dd_pct, 1)}</td>
    <td>${fmtNum(s.sharpe)}</td>
    <td class="num">${fmtNum(s.num_trades, 0)}</td>
    <td class="dim num">${esc(String(it.updated_at || "").slice(0, 16))}</td>
    <td><button class="btn mini" data-select="${i}" ${isDefault ? "disabled" : ""}>${isDefault ? "✓ 当前默认" : "设为默认"}</button></td>
  </tr>`;
}

function selectBacktestHistory(item) {
  const combo = comboFromParams(item.params || {});
  combo.params_key = item.params_key || null;
  saveDefaultCombo(combo);
  saveLiveSignalConfig(combo, "backtest", combo.params_key);
  const presetSel = $("#bt-preset");
  if (combo.preset && presetSel && ![...presetSel.options].some((o) => o.value === combo.preset)) {
    const opt = document.createElement("option");
    opt.value = combo.preset;
    opt.textContent = `${combo.preset} — 历史组合`;
    presetSel.appendChild(opt);
  }
  if (combo.preset) presetSel.value = combo.preset;
  setSelectValue("#bt-momentum", combo.momentum);
  setSelectValue("#bt-freq", combo.freq);
  setSelectValue("#bt-start", combo.start);
  setSelectValue("#bt-commission", combo.commission);
  setSelectValue("#bt-min-commission", combo.min_commission);
  setSelectValue("#bt-switch-buffer", combo.switch_buffer);
  // 信号扫描联动
  syncSignalPool(combo.preset);
  setSelectValue("#sig-momentum", combo.momentum);
  setSelectValue("#sig-switch-buffer", combo.switch_buffer);
  renderBacktestHistory();
  toast(`已选择组合 ${combo.preset || "自定义"}，设为首页/信号扫描默认`);
  renderBacktest(false);
}

export {
  applyPresetPool,
  buildPresetPool,
  currentBacktestCombo,
  ensurePools,
  pollJob,
  populateSignalPools,
  recalcEnum,
  recalcMetaLabel,
  recalcScan,
  recalcSensitivity,
  recalcSizingAB,
  recalcSplitValidation,
  recalcTimeBarrierAB,
  recalcWalkForward,
  recalcWalkForwardFixed,
  renderBacktest,
  renderCorrMatrix,
  renderEnumTable,
  renderPresetCandidates,
  renderPresetPoolState,
  renderScreener,
  renderScreenerRecommend,
  renderTradesTable,
  renderWalkForward,
  renderWalkForwardFromLatest,
  syncBacktestMomentum,
  syncBacktestPreset,
  syncSignalMomentum,
  syncSignalPool,
};
