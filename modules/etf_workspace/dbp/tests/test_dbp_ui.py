import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest import TestCase, skipUnless

APP = Path(__file__).resolve().parents[1] / "static" / "app.js"
NODE = shutil.which("node")

RUNNER = r"""
const fs = require('fs');
const vm = require('vm');
const app = fs.readFileSync(process.env.DBP_APP_JS, 'utf8');
const payload = JSON.parse(fs.readFileSync(0, 'utf8'));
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
const out = payload.statuses.map((s) => {
  ctx.renderStatus(s);
  return { html: els.plan.innerHTML, tag: els['plan-tag'].textContent };
});
process.stdout.write(JSON.stringify(out));
"""


def status(diagnostics, weights=None, **extra):
    plan = {
        "status": "paper",
        "weights": weights if weights is not None else diagnostics.get("weights", {}),
        "diagnostics": diagnostics,
    }
    return {"plan": plan, "risk": {"paused": 0}, **extra}


class DbpUiRenderTests(TestCase):
    def render(self, statuses):
        env = dict(os.environ, DBP_APP_JS=str(APP))
        proc = subprocess.run(
            [NODE, "-e", RUNNER],
            input=json.dumps({"statuses": statuses}),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        return json.loads(proc.stdout)

    @skipUnless(NODE, "node not installed")
    def test_execution_logs_render_status_elapsed_and_reason(self):
        runner = r"""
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
ctx.renderLogs({rows: [
  {at: '2026-12-16T09:33:05+08:00', job: 'open', status: 'fail_closed', elapsed_ms: 120, summary: {reason: 'stale <data>'}},
  {at: '2026-12-16T09:30:00+08:00', job: 'alerts', status: 'started', elapsed_ms: 1, summary: {channel: 'feishu'}},
  {at: '2026-12-16T08:45:00+08:00', job: 'preopen', status: 'ok', elapsed_ms: 90, summary: {orders: 2, fills: 1}},
]});
process.stdout.write(JSON.stringify({html: els.logs.innerHTML}));
"""
        env = dict(os.environ, DBP_APP_JS=str(APP))
        proc = subprocess.run(
            [NODE, "-e", runner], text=True, capture_output=True, env=env, check=True
        )
        html = json.loads(proc.stdout)["html"]
        for text in ("开盘确认", "拦截", "120ms", "stale &lt;data&gt;", "纸面提醒服务", "已启动", "盘前计划", "申报 2", "成交 1"):
            self.assertIn(text, html)

    @skipUnless(NODE, "node not installed")
    def test_login_error_is_localized(self):
        runner = r"""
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
  fetch: async () => ({ status: 401, ok: false, json: async () => ({ error: 'invalid_credentials' }) }),
  document: { getElementById(id) { return els[id] || (els[id] = el()); } },
};
vm.createContext(ctx);
vm.runInContext(app, ctx);
ctx.login({ preventDefault() {} }).then(() => {
  process.stdout.write(JSON.stringify({ error: els['login-error'].textContent }));
});
"""
        env = dict(os.environ, DBP_APP_JS=str(APP))
        proc = subprocess.run(
            [NODE, "-e", runner], text=True, capture_output=True, env=env, check=True
        )
        self.assertEqual(json.loads(proc.stdout)["error"], "登录失败: 用户名或密码错误")

    @skipUnless(NODE, "node not installed")
    def test_hold_none_signal_keeps_positions(self):
        out = self.render([
            status({
                "kind": "hold", "signal": None, "asof": "2026-12-15",
                "opening": {"510300": 1000}, "wanted": {"510300": 1000},
                "weights": {}, "buy_active": False, "exiting": [], "banned": [],
            })
        ])[0]
        self.assertIn("维持持仓", out["tag"])
        self.assertIn("空信号", out["html"])
        self.assertIn("维持当前持仓", out["html"])
        self.assertNotIn("清仓", out["html"])
        self.assertNotIn("待卖", out["html"])
        self.assertNotIn("无新调仓", out["html"])

    @skipUnless(NODE, "node not installed")
    def test_explicit_empty_target_clears_positions(self):
        out = self.render([
            status({
                "kind": "rebalance", "signal": {}, "asof": "2026-12-15",
                "opening": {"510300": 1000}, "wanted": {},
                "weights": {}, "buy_active": True, "exiting": [], "banned": [],
            })
        ])[0]
        self.assertIn("显式清仓", out["tag"])
        self.assertIn("显式空目标", out["html"])
        self.assertIn("清仓现有持仓", out["html"])
        self.assertIn("待卖", out["html"])
        self.assertIn("510300 1000 份", out["html"])
        self.assertNotIn("无新调仓", out["html"])

    @skipUnless(NODE, "node not installed")
    def test_stop_sells_only_exiting_positions(self):
        out = self.render([
            status({
                "kind": "stop", "signal": None, "asof": "2026-12-15",
                "opening": {"513100": 500, "510300": 1000},
                "wanted": {"513100": 0, "510300": 1000},
                "weights": {}, "buy_active": False, "exiting": ["513100"], "banned": [],
            })
        ])[0]
        self.assertIn("辅助仓退出", out["tag"])
        self.assertIn("仅卖出", out["html"])
        self.assertIn("待卖", out["html"])
        self.assertIn("513100 500 份", out["html"])
        self.assertNotIn("待买", out["html"])
        self.assertNotIn("510300", out["html"])

    @skipUnless(NODE, "node not installed")
    def test_retry_shows_pending_sell_and_buy(self):
        out = self.render([
            status({
                "kind": "retry", "signal": None, "asof": "2026-12-15",
                "opening": {"510300": 1000},
                "wanted": {"510300": 500, "518880": 200},
                "weights": {"518880": 0.2}, "buy_active": True, "exiting": [], "banned": [],
            })
        ])[0]
        self.assertIn("重试剩余调仓", out["tag"])
        self.assertIn("继续处理剩余份额", out["html"])
        self.assertIn("待卖 510300 500 份", out["html"])
        self.assertIn("待买 518880 200 份", out["html"])

    @skipUnless(NODE, "node not installed")
    def test_retry_empty_target_shows_clear(self):
        out = self.render([
            status({
                "kind": "retry", "signal": None, "asof": "2026-12-15",
                "opening": {"510300": 1000}, "wanted": {},
                "weights": {}, "buy_active": True, "exiting": [], "banned": [],
            })
        ])[0]
        self.assertIn("重试清仓", out["tag"])
        self.assertIn("清空现有持仓", out["html"])
        self.assertIn("待卖 510300 1000 份", out["html"])

    @skipUnless(NODE, "node not installed")
    def test_rebalance_renders_weights_and_skips_banned_buy(self):
        out = self.render([
            status({
                "kind": "rebalance", "signal": {"511010": 0.35}, "asof": "2026-12-15",
                "opening": {}, "wanted": {"511010": 200, "510300": 100},
                "weights": {"511010": 0.35}, "buy_active": True,
                "exiting": [], "banned": ["510300"],
            })
        ])[0]
        self.assertIn("更新目标", out["tag"])
        self.assertIn("目标权重", out["html"])
        self.assertIn("待买 511010 200 份", out["html"])
        self.assertNotIn("510300", out["html"])
