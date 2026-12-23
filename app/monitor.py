"""T15：数据监控——什么时候该刷哪个账号、播放规则提醒。真正的同步走 works.sync_account（server 里串行调度）。

频率（功能对照第 24 项）：每个账号 monitor_min~monitor_max 分钟刷一次；有「新作品」（发表不到 fresh_hours 小时）的账号
fresh_min~fresh_max 分钟一次。下限写死在 settings.RANGES（30 / 10 分钟），不做每分钟刷新。
间隔在区间里随机：每个账号每轮抽一个比例，下一轮重新抽，避免所有账号同一时刻打开。
"""
from __future__ import annotations

import datetime as dt
import random
import time

from . import db, schedule

_last: dict[int, float] = {}    # 账号 → 上次尝试同步的时间（成功失败都算，失败不立刻重来）
_factor: dict[int, float] = {}  # 账号 → 本轮在区间里的随机位置 0~1


def _bj(s: str | None) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(s, schedule.FMT).replace(tzinfo=schedule.BJ) if s else None
    except ValueError:
        return None


def has_fresh_work(aid: int, s: dict, now: float | None = None) -> bool:
    if s["fresh_hours"] <= 0:
        return False
    now = time.time() if now is None else now
    for w in db.q("SELECT publish_at FROM works WHERE account_id=? AND gone=0 AND state='published'", (aid,)):
        t = _bj(w["publish_at"])
        if t and 0 <= now - t.timestamp() <= s["fresh_hours"] * 3600:
            return True
    return False


def _last_sync(aid: int) -> float | None:
    if aid in _last:
        return _last[aid]
    r = db.q1("SELECT synced_at FROM works_sync WHERE account_id=?", (aid,))
    if not r:
        return None
    try:  # synced_at 是 SQLite 本机时间
        return time.mktime(time.strptime(r["synced_at"], "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return None


def due_at(aid: int, s: dict, now: float | None = None) -> tuple[float, bool]:
    """返回 (该账号下次该刷的时间, 是否按新作品频率)。从没同步过 = 现在就该刷。"""
    now = time.time() if now is None else now
    fresh = has_fresh_work(aid, s, now)
    lo, hi = (s["fresh_min"], s["fresh_max"]) if fresh else (s["monitor_min"], s["monitor_max"])
    f = _factor.setdefault(aid, random.random())
    last = _last_sync(aid)
    return (now if last is None else last + (lo + f * (hi - lo)) * 60), fresh


def pick_due(account_ids: list[int], s: dict, now: float | None = None) -> int | None:
    """到点的账号里最早的一个；没有返回 None。"""
    now = time.time() if now is None else now
    due = [(due_at(a, s, now)[0], a) for a in account_ids]
    due = [d for d in due if d[0] <= now]
    return min(due)[1] if due else None


def mark_tried(aid: int, now: float | None = None) -> None:
    _last[aid] = time.time() if now is None else now
    _factor[aid] = random.random()


def check_rules(aid: int, s: dict, now: float | None = None) -> list[int]:
    """同步完调用：按规则记提醒（同一作品：流速每天最多一次，低播放只一次）。返回新提醒 id。"""
    now = time.time() if now is None else now
    acc = db.get_account(aid) or {}
    name = acc.get("nickname", f"#{aid}")
    today = dt.datetime.fromtimestamp(now, schedule.BJ).date().isoformat()
    made = []
    for w in db.work_flows(aid):
        title = (w["short_title"] or w["descr"] or w["object_id"])[:24]
        if s["hot_rate"] and w["rate"] is not None and w["rate"] >= s["hot_rate"]:
            made.append(db.add_event(
                "hot", f"播放上涨：{name} ·「{title}」",
                f"最近 {w['gain_minutes']} 分钟播放 +{w['gain']}，约 {w['rate']:.0f} / 小时（阈值 {s['hot_rate']}），当前播放 {w['views']}",
                account_id=aid, dedupe=f"hot:{aid}:{w['object_id']}:{today}"))
        t = _bj(w["publish_at"])
        if s["cold_views"] and t and w["state"] == "published":
            age = (now - t.timestamp()) / 3600
            if s["cold_hours"] <= age <= s["cold_hours"] + 24 and w["views"] < s["cold_views"]:
                made.append(db.add_event(
                    "cold", f"播放偏低：{name} ·「{title}」",
                    f"发表 {age:.0f} 小时，播放 {w['views']}，低于 {s['cold_views']}",
                    account_id=aid, dedupe=f"cold:{aid}:{w['object_id']}"))
    return [m for m in made if m]


def account_rows(s: dict, now: float | None = None) -> list[dict]:
    """账号监控页：每个账号的登录态、上次 / 下次刷新、是否新作品频率。"""
    now = time.time() if now is None else now
    out = []
    for a in db.list_accounts():
        nxt, fresh = due_at(a["id"], s, now)
        last = _last_sync(a["id"])
        out.append({"id": a["id"], "nickname": a["nickname"], "login_state": a["login_state"], "last_check_at": a.get("last_check_at"),
                    "last_sync": time.strftime("%Y-%m-%d %H:%M", time.localtime(last)) if last else None,
                    "next_in_min": max(0, round((nxt - now) / 60)) if a["login_state"] == "ok" else None, "fresh": fresh})
    return out
