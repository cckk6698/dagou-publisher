"""T6 定时发表：一律按北京时间解释（本机是 UTC-8，按电脑时间比较会差 16 小时）。

用固定 +8 偏移而不是 zoneinfo：Windows 没有系统时区库，zoneinfo 要额外装 tzdata；中国无夏令时，固定偏移足够。
规则（2026-11-26 实测页面可选范围：打开发表页的时刻 ~ 30 天后）：
  - 至少比「现在」晚 MIN_LEAD 分钟：留出上传转码的时间，也避开平台可能有的最短提前量；
  - 最晚不超过今天 + MAX_DAYS 天（按日期算，和页面日历一致）。
建任务时校验一次，真正执行（打开发表页之前）再校验一次：排队太久已经过点的任务直接失败，不会悄悄变成立即发表。
"""
from __future__ import annotations

import datetime as _dt

BJ = _dt.timezone(_dt.timedelta(hours=8), "北京时间")
MIN_LEAD_MIN = 10
MAX_DAYS = 30
FMT = "%Y-%m-%d %H:%M"


def beijing_now() -> _dt.datetime:
    """当前北京时间（naive，便于和页面上的「YYYY-MM-DD HH:MM」直接比较）。"""
    return _dt.datetime.now(BJ).replace(tzinfo=None, second=0, microsecond=0)


def parse(text: str) -> _dt.datetime | None:
    """「2026-11-27 09:05」/「2026-11-27T09:05」/「2026/11/27 9:05」→ naive 北京时间；空串返回 None；格式错抛 ValueError。"""
    s = (text or "").strip().replace("T", " ").replace("/", "-")
    if not s:
        return None
    for fmt in (FMT, "%Y-%m-%d %H:%M:%S"):
        try:
            return _dt.datetime.strptime(s, fmt).replace(second=0)
        except ValueError:
            pass
    raise ValueError(f"定时格式不对：{text!r}，应为「YYYY-MM-DD HH:MM」（北京时间）")


def fmt(when: _dt.datetime) -> str:
    return when.strftime(FMT)


RUN_MIN_LEAD_MIN = 2  # T7：执行时的下限。批量里排在后面的任务要等前面的跑完，建时留的 10 分钟会被吃掉一部分


def check(when: _dt.datetime, now: _dt.datetime | None = None, min_lead: int = MIN_LEAD_MIN, days: int = MAX_DAYS, name: str = "视频号") -> str | None:
    """在允许范围内返回 None，否则返回给用户看的原因。min_lead：建任务用 10 分钟，执行前用 RUN_MIN_LEAD_MIN。"""
    now = now or beijing_now()
    earliest = now + _dt.timedelta(minutes=min_lead)
    latest_day = now.date() + _dt.timedelta(days=days)
    if when < earliest:
        return f"定时 {fmt(when)} 太近或已过：{'' if name == '视频号' else name}至少要比现在（北京时间 {fmt(now)}）晚 {min_lead} 分钟"
    if when.date() > latest_day:
        return f"定时 {fmt(when)} 太远：{name}最多只能定到 {days} 天内（最晚 {latest_day.isoformat()} 当天）"
    return None


FILL_MIN = 20   # 除视频号外：建任务时在平台的下限上再多留这么久，给上传和排队


def check_for(p, when: _dt.datetime, now: _dt.datetime | None = None, creating: bool = True) -> str | None:
    """按平台自己的范围查。creating = 正在建任务（多留上传的时间）；否则是执行时。"""
    if not p.sched:
        return f"{p.name}不支持定时"
    if p.code == "sph":
        return check(when, now, MIN_LEAD_MIN if creating else RUN_MIN_LEAD_MIN)
    if when.minute % p.sched_step:
        return f"定时 {fmt(when)} 不行：{p.name}的分钟只能选 {p.sched_step} 的倍数，比如 {when.minute // p.sched_step * p.sched_step:02d} 分"
    return check(when, now, p.sched[0] + (FILL_MIN if creating else 2), p.sched[1], p.name)


def normalize(text: str, now: _dt.datetime | None = None) -> str:
    """建任务用：空 → ''；合法 → 统一成「YYYY-MM-DD HH:MM」；不合法抛 ValueError（原因可直接给用户看）。"""
    when = parse(text)
    if when is None:
        return ""
    err = check(when, now)
    if err:
        raise ValueError(err)
    return fmt(when)
