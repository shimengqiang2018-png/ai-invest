"""Shared exchange calendar; unknown years fail closed."""
from datetime import timedelta

CALENDAR_SOURCE = 'https://www.sse.com.cn/disclosure/announcement/general/c/c_20251222_10802507.shtml'
HOLIDAYS = {2026: [('01-01','01-03'),('02-15','02-23'),('04-04','04-06'),('05-01','05-05'),('06-19','06-21'),('09-25','09-27'),('10-01','10-07')]}

def trading_day(day):
    if day.year not in HOLIDAYS:
        raise ValueError('交易日历未覆盖该年份，请按交易所公告更新，禁止猜测开市日')
    return day.weekday() < 5 and not any(f'{day.year}-{a}' <= day.isoformat() <= f'{day.year}-{b}' for a,b in HOLIDAYS[day.year])

def previous_session(day):
    day -= timedelta(days=1)
    while not trading_day(day):
        day -= timedelta(days=1)
    return day
