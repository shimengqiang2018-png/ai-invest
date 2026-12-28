import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest import TestCase, skipUnless

APP = Path(__file__).resolve().parents[1] / "static" / "app.js"
NODE = shutil.which("node")

APP_CONTEXT = r"""
const fs = require('fs');
const vm = require('vm');
const app = fs.readFileSync(process.env.DBP_APP_JS, 'utf8');
const els = {};
function el() {
  return {
    textContent: '', innerHTML: '', value: '', hidden: false,
    dataset: {}, style: {},
    classList: { toggle() {} },
    addEventListener() {}, replaceChildren() {},
  };
}
const ctx = {
  console,
  setInterval: () => 0,
  fetch: () => Promise.resolve({ status: 401, json: async () => ({}) }),
  document: { getElementById(id) { return els[id] || (els[id] = el()); } },
};
vm.createContext(ctx);
vm.runInContext(app, ctx);
"""


@skipUnless(NODE, "node not installed")
class DbpUiRenderTests(TestCase):
    def run_js(self, script, payload=None):
        proc = subprocess.run(
            [NODE, "-e", APP_CONTEXT + script],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            env=dict(os.environ, DBP_APP_JS=str(APP)),
            check=True,
        )
        return json.loads(proc.stdout)

    def render(self, diagnostics):
        plan = {"status": "paper", "weights": diagnostics["weights"], "diagnostics": diagnostics}
        return self.run_js(r"""
ctx.renderStatus(JSON.parse(fs.readFileSync(0, 'utf8')));
process.stdout.write(JSON.stringify({ html: els.plan.innerHTML, tag: els['plan-tag'].textContent }));
""", {"plan": plan, "risk": {"paused": 0}})

    def test_execution_logs_render_status_elapsed_and_reason(self):
        out = self.run_js(r"""
ctx.renderLogs({rows: [
  {at: '2026-12-16T09:33:05+08:00', job: 'open', status: 'fail_closed', elapsed_ms: 120, summary: {reason: 'stale <data>'}},
  {at: '2026-12-16T09:30:00+08:00', job: 'alerts', status: 'started', elapsed_ms: 1, summary: {channel: 'feishu'}},
  {at: '2026-12-16T08:45:00+08:00', job: 'preopen', status: 'ok', elapsed_ms: 90, summary: {orders: 2, fills: 1}},
]});
process.stdout.write(JSON.stringify({html: els.logs.innerHTML}));
""")
        html = out["html"]
        for text in ("开盘确认", "拦截", "120ms", "stale &lt;data&gt;", "纸面提醒服务", "已启动", "盘前计划", "申报 2", "成交 1"):
            self.assertIn(text, html)

    def test_execution_logs_render_reconcile_and_review_hint(self):
        out = self.run_js(r"""
ctx.renderLogs({rows: [
  {at: '2026-12-16T15:30:00+08:00', job: 'reconcile', status: 'ok', elapsed_ms: 100, summary: {}},
  {at: '2026-12-16T15:10:00+08:00', job: 'close', status: 'fail_closed', elapsed_ms: 300, summary: {blocked: ['minute_revision']}},
  {at: '2026-12-16T09:33:05+08:00', job: 'alerts', status: 'error', elapsed_ms: 2, summary: {slot: '0933', reason: 'tick failed'}},
]});
ctx.renderOrders({stages: [
  {phase: 'close', at: '2026-12-16T15:00:00+08:00', attempts: 0, receipts: 0, blocked: ['minute_revision'], complete: false},
]});
const orders = els.orders.innerHTML;
ctx.renderOrders({stages: [{phase: 'close', blocked: ['minute_revision'], reviewed: true}]});
const reviewed = els.orders.innerHTML;
ctx.renderOrders({stages: [{phase: 'close', complete: false, minute_review: {max_nav_delta: '0.20'}}]});
process.stdout.write(JSON.stringify({logs: els.logs.innerHTML, orders, reviewed, auto: els.orders.innerHTML}));
""")
        for text in ("收盘补账", "收盘核验", "需复核", "时段 0933", "tick failed"):
            self.assertIn(text, out["logs"])
        self.assertIn("需复核收盘证据", out["orders"])
        self.assertIn("已完成复核", out["reviewed"])
        self.assertNotIn("风控已拦截", out["reviewed"])
        self.assertIn("自动复核", out["auto"])
        self.assertIn("0.20 元", out["auto"])
        self.assertIn("不计入验证", out["auto"])

    def test_logs_failure_does_not_blank_main_panel(self):
        out = self.run_js(r"""
const payloads = {
  'api/dbp/status': {plan: {status: 'paper', weights: {}, diagnostics: {kind: 'hold', asof: '2026-12-15'}},
    risk: {paused: 0}, readiness: {}, sessions: 0, pool: []},
  'api/dbp/orders': {stages: []},
  'api/dbp/portfolio': {paper: {nav: '60000', cash: '60000', positions: {}, wins: 0, closed: 0, win_rate: 0}},
  'api/dbp/history': {plans: [], fills: []},
  'api/dbp/backtest': {metrics: {}},
};
ctx.fetch = async (path) => path.startsWith('api/dbp/logs')
  ? {status: 500, ok: false, json: async () => ({error: 'logs broken'})}
  : {status: 200, ok: true, json: async () => payloads[path.split('?')[0]] || {}};
els.date.value = '2026-12-16';
ctx.refresh().then(() => {
  process.stdout.write(JSON.stringify({plan: els.plan.innerHTML, tag: els['plan-tag'].textContent, logs: els.logs.innerHTML}));
});
""")
        self.assertIn("空信号", out["plan"])
        self.assertNotIn("读取异常", out["tag"])
        self.assertIn("执行日志读取失败", out["logs"])

    def test_login_error_is_localized(self):
        out = self.run_js(r"""
ctx.fetch = async () => ({ status: 401, ok: false, json: async () => ({ error: 'invalid_credentials' }) });
ctx.login({ preventDefault() {} }).then(() => {
  process.stdout.write(JSON.stringify({ error: els['login-error'].textContent }));
});
""")
        self.assertEqual(out["error"], "登录失败: 用户名或密码错误")

    def test_hold_none_signal_keeps_positions(self):
        out = self.render({
            "kind": "hold", "signal": None, "asof": "2026-12-15",
            "opening": {"510300": 1000}, "wanted": {"510300": 1000},
            "weights": {}, "buy_active": False, "exiting": [], "banned": [],
        })
        self.assertIn("维持持仓", out["tag"])
        self.assertIn("空信号", out["html"])
        self.assertIn("维持当前持仓", out["html"])
        self.assertNotIn("清仓", out["html"])
        self.assertNotIn("待卖", out["html"])
        self.assertNotIn("无新调仓", out["html"])

    def test_explicit_empty_target_clears_positions(self):
        out = self.render({
            "kind": "rebalance", "signal": {}, "asof": "2026-12-15",
            "opening": {"510300": 1000}, "wanted": {},
            "weights": {}, "buy_active": True, "exiting": [], "banned": [],
        })
        self.assertIn("显式清仓", out["tag"])
        self.assertIn("显式空目标", out["html"])
        self.assertIn("清仓现有持仓", out["html"])
        self.assertIn("待卖", out["html"])
        self.assertIn("510300 1000 份", out["html"])
        self.assertNotIn("无新调仓", out["html"])

    def test_stop_sells_only_exiting_positions(self):
        out = self.render({
            "kind": "stop", "signal": None, "asof": "2026-12-15",
            "opening": {"513100": 500, "510300": 1000},
            "wanted": {"513100": 0, "510300": 1000},
            "weights": {}, "buy_active": False, "exiting": ["513100"], "banned": [],
        })
        self.assertIn("辅助仓退出", out["tag"])
        self.assertIn("仅卖出", out["html"])
        self.assertIn("待卖", out["html"])
        self.assertIn("513100 500 份", out["html"])
        self.assertNotIn("待买", out["html"])
        self.assertNotIn("510300", out["html"])

    def test_retry_shows_pending_sell_and_buy(self):
        out = self.render({
            "kind": "retry", "signal": None, "asof": "2026-12-15",
            "opening": {"510300": 1000},
            "wanted": {"510300": 500, "518880": 200},
            "weights": {"518880": 0.2}, "buy_active": True, "exiting": [], "banned": [],
        })
        self.assertIn("重试剩余调仓", out["tag"])
        self.assertIn("继续处理剩余份额", out["html"])
        self.assertIn("待卖 510300 500 份", out["html"])
        self.assertIn("待买 518880 200 份", out["html"])

    def test_retry_empty_target_shows_clear(self):
        out = self.render({
            "kind": "retry", "signal": None, "asof": "2026-12-15",
            "opening": {"510300": 1000}, "wanted": {},
            "weights": {}, "buy_active": True, "exiting": [], "banned": [],
        })
        self.assertIn("重试清仓", out["tag"])
        self.assertIn("清空现有持仓", out["html"])
        self.assertIn("待卖 510300 1000 份", out["html"])

    def test_rebalance_renders_weights_and_skips_banned_buy(self):
        out = self.render({
            "kind": "rebalance", "signal": {"511010": 0.35}, "asof": "2026-12-15",
            "opening": {}, "wanted": {"511010": 200, "510300": 100},
            "weights": {"511010": 0.35}, "buy_active": True,
            "exiting": [], "banned": ["510300"],
        })
        self.assertIn("更新目标", out["tag"])
        self.assertIn("目标权重", out["html"])
        self.assertIn("待买 511010 200 份", out["html"])
        self.assertNotIn("510300", out["html"])
