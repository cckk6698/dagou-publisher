"""T15：数据监控——什么时候该刷哪个账号、播放规则提醒。真正的同步走 works.sync_account（server 里串行调度）。

四个平台都自动读（0.22.0 起默认开）。用软件发完一条，当场读一次；没核对到的按 verify.CHECKS 再查几次。连续失败时间隔加倍，最多 4 倍。
抖音 / 快手 / 小红书开得比视频号稀（OTHER）：最快一小时一次，有新作品时半小时一次，设置里填得更密也不听。
频率（功能对照第 24 项）：每个账号 monitor_min~monitor_max 分钟刷一次；有「新作品」（发表不到 fresh_hours 小时）的账号
fresh_min~fresh_max 分钟一次。下限写死在 settings.RANGES（30 / 10 分钟），不做每分钟刷新。
间隔在区间里随机：每个账号每轮抽一个比例，下一轮重新抽，避免所有账号同一时刻打开。
"""
from __future__ import annotations

import datetime as dt
import random
import time

from . import db, platforms, schedule, verify

_last: dict[int, float] = {}    # 账号 → 上次尝试同步的时间（成功失败都算，失败不立刻重来）
_fails: dict[int, int] = {}     # 账号 → 连续失败次数
OTHER = {False: (60, 120), True: (30, 45)}   # 抖音 / 快手 / 小红书每次至少隔多久（分钟）；True = 有新作品
AFTER_POST = 180                # 用软件发完一条后，过这么多秒读一次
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
    """上次自动试过、或上次真的同步成功（手动点的也算），取晚的。"""
    a, b = _last.get(aid), _synced(aid)
    return max(a, b) if a is not None and b is not None else b if a is None else a


def _synced(aid: int) -> float | None:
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
    if platforms.of(db.get_account(aid) or {}).code != platforms.SPH:
        lo, hi = max(lo, OTHER[fresh][0]), max(hi, OTHER[fresh][1])
    f = _factor.setdefault(aid, random.random())
    last = _last_sync(aid)
    if last is None:
        return now, fresh
    at = last + (lo + f * (hi - lo)) * 60 * 2 ** min(_fails.get(aid, 0), 2)
    r = db.q1("SELECT CAST(strftime('%s', MAX(updated_at), 'utc') AS INTEGER) t FROM tasks WHERE account_id=? AND state='done' AND as_draft=0", (aid,))
    if r and r["t"] and r["t"] > last:
        at = min(at, r["t"] + AFTER_POST)
    if (c := verify.next_check(aid, last)) is not None:   # 刚发的还没核对到，隔一会再查
        at = min(at, c)
    return at, fresh


def pick_due(account_ids: list[int], s: dict, now: float | None = None) -> int | None:
    """到点的账号里最早的一个；没有返回 None。"""
    now = time.time() if now is None else now
    due = [(due_at(a, s, now)[0], a) for a in account_ids]
    due = [d for d in due if d[0] <= now]
    return min(due)[1] if due else None


def mark_tried(aid: int, now: float | None = None) -> None:
    _last[aid] = time.time() if now is None else now
    _factor[aid] = random.random()


def mark_result(aid: int, ok: bool) -> None:
    if ok:
        _fails.pop(aid, None)
    else:
        _fails[aid] = _fails.get(aid, 0) + 1


def forget(aid: int) -> None:
    """这次没做完就让开了：当没试过，过后重新来。"""
    _last.pop(aid, None)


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
        for key, m, word in (("hot_likes", "likes", "点赞"), ("hot_comments", "comments", "评论")):
            if s[key] and (w["gains"][m] or 0) >= s[key]:
                made.append(db.add_event(
                    "hot", f"{word}增加：{name} ·「{title}」", f"最近 {w['gain_minutes']} 分钟{word} +{w['gains'][m]}，现在 {w[m]}",
                    account_id=aid, dedupe=f"{key}:{aid}:{w['object_id']}:{w[m]}"))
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
        last = _synced(a["id"])
        out.append({"id": a["id"], "nickname": a["nickname"], "login_state": a["login_state"], "last_check_at": a.get("last_check_at"),
                    "last_sync": time.strftime("%Y-%m-%d %H:%M", time.localtime(last)) if last else None,
                    "next_in_min": max(0, round((nxt - now) / 60)) if a["login_state"] == "ok" else None, "fresh": fresh})
    return out
