"""As-of joins for the China morning review. No same-day overseas bars."""

from bisect import bisect_right
from datetime import date, timedelta
from math import isfinite


EUR_LAG_DAYS = 10
MAX_STALE_DAYS = 3


class Overseas:
    def __init__(self, series):
        self.series = series
        self.keys = {s: sorted(values) for s, values in series.items()}
        self.keys["term"] = sorted(set(series["VIX"]) & set(series["VIX3M"]) & set(series["VIX9D"]))
        self.keys["ratio"] = sorted(set(series["VXN"]) | set(series["VIX_OPTIONS"]))

    def before(self, state, day, strict=True):
        today = date.fromisoformat(day)
        values = self.series
        observed = {}

        def window(code, n, lag=1):
            stop = today - timedelta(days=lag)
            keys = self.keys[code]
            i = bisect_right(keys, stop.isoformat())
            if i < n:
                raise ValueError("历史长度不足 " + code)
            latest = keys[i - 1]
            observed[code] = latest
            if (stop - date.fromisoformat(latest)).days > (MAX_STALE_DAYS if strict else 7):
                raise ValueError("海外数据过期 " + code + " " + latest)
            return keys[i - n : i]

        out = {}
        last = state.setdefault("observed", {})
        for s in ("QQQ", "SPY"):
            end = window(s, 1)[0]
            keys = self.keys[s]
            start = bisect_right(keys, last.get(s, ""))
            out[s] = [values[s][d] for d in keys[start : bisect_right(keys, end)]]
            last[s] = end
        fx = window("CNY=X", 21)
        out["fx"] = min(1.3, max(0.7, (values["CNY=X"][fx[-1]] / values["CNY=X"][fx[0]]) ** 10))
        eur = window("DEXUSEU", 21, EUR_LAG_DAYS)
        out["eur"] = values["DEXUSEU"][eur[-1]] / values["DEXUSEU"][eur[0]] - 1
        t = window("term", 1)[0]
        out["term"] = (
            values["VIX"][t] <= values["VIX3M"][t] and (today - date.fromisoformat(t)).days <= 7
        )
        ratios = window("ratio", 252)
        valid = [
            values["VXN"][d] / values["VIX_OPTIONS"][d]
            for d in ratios
            if d in values["VXN"] and d in values["VIX_OPTIONS"]
        ]
        if strict and (
            len(valid) < 240
            or ratios[-1] not in values["VXN"]
            or ratios[-1] not in values["VIX_OPTIONS"]
        ):
            raise ValueError("VXN/VIX 配对数据不足")
        if strict and len({observed[k] for k in ("QQQ", "SPY", "term", "ratio")}) != 1:
            raise ValueError("海外 ETF 和波动率数据截止日期不一致")
        out["nas"] = (
            (sum(x < valid[-1] for x in valid) + (valid.count(valid[-1]) + 1) * 0.5) / len(valid)
            if len(valid) >= 240
            else 0.5
        )
        if not all(isfinite(x) for x in (out["nas"], out["fx"], out["eur"])):
            raise ValueError("非有限宏观因子")
        out["sources"] = observed
        return out
