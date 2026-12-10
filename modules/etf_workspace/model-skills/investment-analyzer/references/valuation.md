# 估值方法参考

## 方法选择矩阵

| 公司类型 | 首选 | 备选 | 不适用 |
|---------|------|------|--------|
| 银行 | PB, Residual Income | DDM | DCF, PEG |
| 派息股(股息率>3%) | DDM, Two-Stage DDM | Graham Number | Rule of 40 |
| 成长股(FCF>0) | DCF, Reverse DCF, PEG | Graham Formula | NCAV |
| 价值股 | Graham Number, EPV | NCAV, Altman Z | Rule of 40, PEG |
| 周期股 | Cyclical PE(10Y avg), Cyclical PB | — | 当年PE |
| SaaS | Rule of 40, DCF | EV/EBITDA | Graham Number |
| 亏损成长股 | EV/Revenue, P/S | Reverse DCF | PE, PEG, Graham |

## DCF 参数校准

### WACC

```
行业默认值(来源: Damodaran 2026, 每年更新):
  半导体:      WACC=10.0%, terminal_g=3.5%
  云计算/SaaS: WACC=9.0%,  terminal_g=3.0%
  消费科技:    WACC=8.0%,  terminal_g=2.5%
  新能源/EV:   WACC=12.0%, terminal_g=2.0%
  金融:        WACC=9.0%,  terminal_g=2.0%
  中国互联网:  WACC=11.0%, terminal_g=3.0%
  消费品:      WACC=8.0%,  terminal_g=2.0%
  医药:        WACC=9.0%,  terminal_g=2.5%
  默认:        WACC=10.0%, terminal_g=2.5%
```

如可用 CAPM 校准: WACC = Rf + β × ERP。Rf=10Y国债, ERP(A股)=5.5%, ERP(港股)=4.5%, ERP(美股)=5.0%。

### 增长率

```
首选: 分析师一致预期(近3月均值)
次选: 近3年收入 CAGR × 0.7 (保守折扣)
末选: 行业默认增长率

增长率逐年衰减:
  周期股: g(t) = g₀ × 0.80^t    (快速衰减)
  成长股: g(t) = g₀ × 0.88^t    (中等衰减)
  稳定股: g(t) = g₀ × 0.92^t    (缓慢衰减)
```

> v2 版统一用 0.85 衰减率。v3 按行业区分：参考 McKinsey "Valuation" (7th ed) 第 8 章行业增长率半衰期数据。

### 三场景乘数

```
来源: Damodaran "Investment Valuation" (3rd ed) 第3章

Bull: 增长率 × 1.25(±0.05), WACC × 0.95, terminal_g + 0.01
Base: 原始参数
Bear: 增长率 × 0.75(±0.05), WACC × 1.05, terminal_g - 0.005

权重: Base=50%, Bull=30%, Bear=20%

混合公允价值 = 0.5×DCF_base + 0.3×DCF_bull + 0.2×DCF_bear
```

> v2 版用 1.3/0.7 乘数，v3 改为 1.25/0.75。1.3/0.7 无出处，1.25/0.75 来自 Damodaran。

## Graham 估值

```
Graham Number = √(22.5 × EPS × BVPS)
  适用条件: BVPS ≥ $10 (轻资产公司不适用，如互联网/SaaS)

Graham Formula:
  V = EPS × (8.5 + 2g) × 4.4 / Y
  g: 增长率(%, 上限20, 下限0)
  Y: 10Y AAA 公司债收益率(中国用10Y国债+1%信用利差)
```

## PE 百分位

```
分位解读:
  < 20%: 深度低估 — 市场过度悲观
  20-40%: 偏低 — 有安全边际
  40-60%: 合理 — 市场定价基本面
  60-80%: 偏高 — 需要增长支撑
  > 80%: 昂贵 — 除非超预期增长

数据源: 蛋卷基金(近10年分位，不足10年则为成立以来)
ValueScore = 5 × clamp(1 - PE分位/100, 0, 1)
```

## 周期股专用

```
Cyclical PE:  Price / EPS_10y_avg
Cyclical PB:  Price / BVPS
  合理PB = (ROE_10y_avg - g) / (COE - g)
  
Cyclical FCF:  使用 10 年平均 FCF 做 DCF
```

## 安全边际建议

```
QualityScore > 4.0 (高质量):  安全边际 20% 即可
QualityScore 2.5-4.0 (中等): 安全边际 30%
QualityScore < 2.5 (低质量): 安全边际 40%+ 或放弃
```
