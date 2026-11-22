"""Current mainboard membership shared by download and manual screening."""
import re

MAINBOARD = re.compile(r'(?:sh\.60[0135]|sz\.00[0123])\d{3}')


def is_current_mainboard(code, name, kind, status, ipo_date, out_date, asof):
    """判断一条证券基础信息在 asof 当天是否属于「主板、在市、非 ST/退市」。

    只有同时满足以下条件才返回 True：
    * 代码匹配沪深主板前缀（sh.60[0135] / sz.00[0123]）；
    * 证券类型 type=1、状态 status=1；
    * 上市日 <= asof 且（退市日为空或晚于 asof）；
    * 名称非空，且不以 ST/*ST/退 开头或「退」结尾。
    """
    upper = str(name or '').upper().strip()
    return bool(MAINBOARD.fullmatch(str(code or '')) and upper and kind == '1'
                and status == '1' and (not ipo_date or ipo_date <= asof)
                and (not out_date or out_date > asof)
                and not upper.startswith(('ST', '*ST', 'SST', 'S*ST', '退'))
                and not upper.endswith('退'))
