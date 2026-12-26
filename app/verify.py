"""发布后核实：每次同步完作品，把「已完成」的任务和平台作品列表对上号，存下作品链接；列表里找不到的提醒用户。

只看已经同步到本地的 works 表，不另外打开平台。对不准就不认，绝不猜一条链接给用户。
"""
from __future__ import annotations

import datetime as dt
import re
import time

from . import db, platforms, schedule

EARLY = 15 * 60          # 平台记的时间可能比我们记的早一点
LATE = 24 * 3600         # 审核慢的，过后才出现
MISSING_AFTER = 60 * 60  # 发完这么久还不在列表里才说找不到
SURE_AFTER = {"weibo": 60 * 60}   # 点了发布没看到结果的：过这么久、列表读全了还没有，才算没发出去
SURE_ELSE = 30 * 60
CHECKS = {"failed": (60, 180, 600, 1200, SURE_ELSE + 30, 3630), "done": (180, 900, 3630)}   # 发完过这么多秒各查一次，查到就停
ALERT_WITHIN = 3 * 86400 # 更早的任务只补链接，不提醒


def _flat(s: str | None) -> str:
    """只留字，不管空格、标点、话题。"""
    return re.sub(r"[\W_]+", "", re.sub(r"[#＃]\S+", "", s or ""))


def _ts(text: str | None) -> float | None:
    try:
        return dt.datetime.strptime(text or "", schedule.FMT).replace(tzinfo=schedule.BJ).timestamp()
    except ValueError:
        return None


def same_text(t: dict, w: dict) -> bool | None:
    """文案像不像同一条。None = 两边都没有文案，没法比。"""
    a = [x for x in (_flat(t.get("post_title")), _flat(t.get("short_title")), _flat(t.get("descr"))) if x]
    b = [x for x in (_flat(w["short_title"]), _flat(w["descr"])) if x]
    if not a or not b:
        return None
    return any(x[:12] == y[:12] or min(len(x), len(y)) >= 6 and (x[:30] in y or y[:30] in x) for x in a for y in b)


def after_sync(aid: int, complete: bool = True, now: float | None = None) -> dict:
    """返回 {"ok": [任务 id], "missing": [任务 id]}。"""
    now = time.time() if now is None else now
    acc = db.get_account(aid)
    if not acc:
        return {"ok": [], "missing": []}
    p = platforms.of(acc)
    tasks = db.q("""SELECT *, CAST(strftime('%s', updated_at, 'utc') AS INTEGER) AS did FROM tasks
                    WHERE account_id=? AND state='done' AND as_draft=0 AND work_id IS NULL ORDER BY id""", (aid,))
    works = {w["object_id"]: w for w in db.q("SELECT * FROM works WHERE account_id=? AND gone=0", (aid,))}
    used = {r["work_id"] for r in db.q("SELECT work_id FROM tasks WHERE account_id=? AND work_id IS NOT NULL", (aid,))}
    out = {"ok": [], "missing": []}
    for t in tasks:
        plan = _ts(t["publish_at"])
        hit = works.get(t["remote_id"] or "")
        if hit is None:
            near = []
            for w in works.values():
                if w["object_id"] in used or (at := _ts(w["publish_at"])) is None:
                    continue
                # 定时的：平台列表里的时间就是定的时间；到点前有的平台显示提交时间
                gap = min(abs(at - x) for x in ((plan, t["did"]) if plan else (t["did"],)))
                late = at - t["did"] if not plan else gap
                like = same_text(t, w)
                if like and -EARLY <= late <= LATE or like is None and gap <= EARLY:
                    near.append((gap, w["object_id"], w))
            near.sort(key=lambda x: x[:2])
            if near and (near[0][0] < 3600 or len(near) == 1):
                hit = near[0][2]
        if hit:
            used.add(hit["object_id"])
            db.execute("UPDATE tasks SET work_id=?, verify='ok' WHERE id=?", (hit["object_id"], t["id"]))
            db.log(t["id"], f"已在{p.name}的作品列表里核对到这一条" + (f"（平台定时 {hit['publish_at']}）" if hit["state"] == "scheduled" else "")
                   + (f"，链接 {hit['url'].split('?')[0]}" if hit["url"] else ""))
            out["ok"].append(t["id"])
        elif complete and t["verify"] != "missing" and MISSING_AFTER < now - (plan or t["did"]) < ALERT_WITHIN:
            db.execute("UPDATE tasks SET verify='missing' WHERE id=?", (t["id"],))
            db.log(t["id"], f"发出已经超过 1 小时，{p.name}的作品列表里还没有这一条，请到平台看一眼", "warn")
            db.add_event("review", f"没找到刚发的作品：{p.name} · {acc['nickname']}", f"任务 #{t['id']} 发出超过 1 小时，作品列表里还没有它。可能还在审核，也可能没发成，请到平台看一眼，先不要重发。",
                         account_id=aid, dedupe=f"missing:{t['id']}")
            out["missing"].append(t["id"])
    settle(acc, complete, now)
    return out


def find_work(t: dict) -> dict | None:
    """在已经同步下来的作品里，找开始发这条任务以后才出现、文案一样的那一条。"""
    start = _ts(schedule.fmt(dt.datetime.fromtimestamp(t["began"], schedule.BJ))) or 0
    used = {r["work_id"] for r in db.q("SELECT work_id FROM tasks WHERE account_id=? AND work_id IS NOT NULL", (t["account_id"],))}
    plan = _ts(t["publish_at"])
    for w in db.q("SELECT * FROM works WHERE account_id=? AND gone=0 ORDER BY publish_at DESC", (t["account_id"],)):
        at = _ts(w["created_at"] or w["publish_at"])
        fits = plan is not None and _ts(w["publish_at"]) == plan or at and start <= at <= start + LATE
        if w["object_id"] not in used and fits and same_text(t, w):
            return w
    return None


_OPEN = """SELECT *, CAST(strftime('%s', created_at, 'utc') AS INTEGER) AS began, CAST(strftime('%s', updated_at, 'utc') AS INTEGER) AS did
           FROM tasks WHERE state='failed' AND as_draft=0 AND work_id IS NULL AND (error LIKE ? OR error LIKE '%窗口被关掉%')"""


def pending(tid: int) -> dict | None:
    """这条失败任务在作品列表里是不是其实已经有了。"""
    t = db.q1(_OPEN + " AND id=?", (f"%{db.UNCONFIRMED_MARK}%", tid))
    return t and find_work(t)


def settle(acc: dict, complete: bool, now: float) -> None:
    """「结果未确认」的，用作品列表给个结论：有 = 已完成；读全了、过了半小时（微博 1 小时）还没有 = 没发出去。"""
    p = platforms.of(acc)
    for t in db.q(_OPEN + " AND account_id=?", (f"%{db.UNCONFIRMED_MARK}%", acc["id"])):
        if w := find_work(t):
            db.execute("UPDATE tasks SET state='done', error=NULL, work_id=?, verify='ok' WHERE id=?", (w["object_id"], t["id"]))
            db.log(t["id"], f"已在{p.name}的作品列表里找到这一条，其实发出去了，改成「已完成」" + (f"，链接 {w['url'].split('?')[0]}" if w["url"] else ""))
        elif complete and not t["publish_at"] and db.UNCONFIRMED_MARK in t["error"] and SURE_AFTER.get(p.code, SURE_ELSE) < now - t["did"] < ALERT_WITHIN:
            db.execute("UPDATE tasks SET error=? WHERE id=?", (f"核对过了，{p.name}的作品列表里没有这一条", t["id"]))
            db.log(t["id"], f"过了 {int(now - t['did']) // 60} 分钟，{p.name}的作品列表里还是没有这一条，没有发出去，可以重试", "warn")


def unsure(aid: int) -> list[dict]:
    """这个账号点过发布、还不知道发没发出去的任务。"""
    return db.q(_OPEN + " AND account_id=?", (f"%{db.UNCONFIRMED_MARK}%", aid))


def next_check(aid: int, last: float | None) -> float | None:
    """刚发完的任务下次该什么时候去作品列表里查。last = 上次查这个账号的时间；都查过或都有结果了返回 None。"""
    done = db.q("""SELECT state, CAST(strftime('%s', updated_at, 'utc') AS INTEGER) AS did FROM tasks
                   WHERE account_id=? AND state='done' AND as_draft=0 AND publish_at='' AND work_id IS NULL ORDER BY id DESC LIMIT 20""", (aid,))
    at = [next((t["did"] + c for c in CHECKS[t["state"]] if last is None or t["did"] + c > last), None) for t in [*unsure(aid), *done] if t["did"]]
    return min((x for x in at if x is not None), default=None)


REVIEW = {"rejected": "审核没通过", "limited": "平台限流", "reviewing": "审核中"}


def alert_review(aid: int, bad: list[dict]) -> int:
    """审核没通过、被限流的，提醒一次。"""
    acc, n = db.get_account(aid) or {}, 0
    p = platforms.of(acc)
    for r in bad:
        title = (r.get("short_title") or r.get("descr") or r["object_id"])[:24]
        n += bool(db.add_event("review", f"{REVIEW[r['review_state']]}：{p.name} · {acc.get('nickname')} ·「{title}」",
                               f"平台给的原因：{r['review']}" if r.get("review") else "平台没有写原因，到它的后台看详情",
                               account_id=aid, dedupe=f"review:{aid}:{r['object_id']}:{r['review_state']}"))
    return n
