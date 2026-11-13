# 会计红旗检测（11项）

每项评估后给出信号：✅正常 / ⚠关注 / 🔴严重 / 💀致命

> 参考: Beneish M-Score 和 Sloan Accrual 文献。以下阈值来自实证研究:
> Beneish (1999) "The Detection of Earnings Manipulation"
> Sloan (1996) "Do Stock Prices Fully Reflect Information in Accruals?"
> 红旗数量与财务重述概率: 0-1项≈5%, 2-3项≈20%, 4+项≈50%+ (Dechow et al. 2011)

## 致命红旗（任一触发 = 不建议投资）

| 红旗 | 检测逻辑 | 致命条件 |
|------|---------|---------|
| NI>0但OCF<0 | Net Income vs Operating Cash Flow | 有利润没现金 |
| NI>0但FCF≤0 | Net Income vs Free Cash Flow | 利润无法转化为自由现金 |
| SBC > Net Income | 股权激励 vs 净利润 | 股东被隐性稀释 |
| DSO > 120天 | AR/Revenue × 365 | 应收账款极度积压 |

## 严重红旗

| 红旗 | 检测逻辑 | 严重条件 |
|------|---------|---------|
| CFO/NI < 0.2 | OCF / Net Income | 盈利质量极差 |
| Sloan Accrual > 10% | (NI-OCF) / Total Assets | 应计利润过高 |
| Revenue Quality < 0% | OCF / Revenue | 收入没有现金支撑 |
| CapEx/Dep < 0.4 | CapEx / Depreciation | 资产饥渴 |
| Debt Ratio ↑ >10pp | 负债率趋势 | 杠杆快速上升 |
| SBC > 5% of Revenue | SBC / Revenue | 员工拿太多 |

## 关注级红旗

| 红旗 | 检测逻辑 | 关注条件 |
|------|---------|---------|
| DSO > 60天 | AR/Revenue × 365 | 回款偏慢 |
| DIO > 90天 | Inventory/Revenue × 365 | 库存积压 |
| 流动比率大降 | 当前 vs 去年 | 流动性恶化 |

## 解读

- 0-1个⚠ → 财务质量良好
- 2-3个⚠ → 需要进一步调查
- 1个🔴 → 有实质性风险
- 1个💀 → 触发硬否决
