"""Shared exchange calendar; unknown years fail closed."""
from datetime import timedelta

CALENDAR_SOURCE = 'https://www.sse.com.cn/disclosure/announcement/general/c/c_20251222_10802507.shtml'
HOLIDAYS = {
    2026: [('01-01','01-03'),('02-15','02-23'),('04-04','04-06'),('05-01','05-05'),('06-19','06-21'),('09-25','09-27'),('10-01','10-07')],
    # 2027：按国务院办公厅 2027 年部分节假日安排推导；交易所正式休市公告发布后请核对更新。
    2027: [('01-01','01-03'),('02-05','02-13'),('04-03','04-05'),('05-01','05-05'),('06-09','06-09'),('09-15','09-15'),('10-01','10-07')],
}

def trading_day(day):
    if day.year not in HOLIDAYS:
        raise ValueError('交易日历未覆盖该年份，请按交易所公告更新，禁止猜测开市日')
    return day.weekday() < 5 and not any(f'{day.year}-{a}' <= day.isoformat() <= f'{day.year}-{b}' for a,b in HOLIDAYS[day.year])

def previous_session(day):
    day -= timedelta(days=1)
    while not trading_day(day):
        day -= timedelta(days=1)
    return day
