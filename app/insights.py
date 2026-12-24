"""发布日历、同一条视频跨平台对比、最佳发布时间、每日日报。全部用已经同步到本地的数据算，不打开平台。"""
from __future__ import annotations

import datetime as dt
import statistics

from . import db, platforms, schedule, verify

DAY = "%Y-%m-%d"
SLOT = 2            # 最佳时间按两小时一段看
NEED = 10           # 少于这么多条公开作品，不给建议
NEED_SLOT = 2       # 一段时间里至少几条才拿来比


# ---------------- 发布日历 ----------------
def calendar(start: str = "", days: int = 14) -> dict:
    """每个账号每天：已发的、平台上定时的、软件里排着的。日期都是北京时间。"""
    today = schedule.beijing_now().date()
    first = dt.date.fromisoformat(start) if start else today - dt.timedelta(days=today.weekday())
    span = [(first + dt.timedelta(days=i)).isoformat() for i in range(days)]
    cells: dict[int, dict[str, list]] = {}

    def put(aid: int, at: str, **kw) -> None:
        if span[0] <= at[:10] <= span[-1]:
            cells.setdefault(aid, {}).setdefault(at[:10], []).append({"at": at, **kw})

    linked = set()
    for w in db.q(f"SELECT w.* FROM works w WHERE w.gone=0 AND {db._SHOWN} AND substr(COALESCE(w.publish_at, w.created_at),1,10) BETWEEN ? AND ?", (span[0], span[-1])):
        linked.add((w["account_id"], w["object_id"]))
        put(w["account_id"], w["publish_at"] or w["created_at"], kind="scheduled" if w["state"] == "scheduled" else "done",
            title=w["short_title"] or w["descr"] or "（没有文案）", url=w["url"], bad=w["review_state"] in ("rejected", "limited"))
    for t in db.q("""SELECT t.*, CAST(strftime('%s', t.updated_at, 'utc') AS INTEGER) AS did FROM tasks t
                     WHERE t.as_draft=0 AND t.state IN ('queued','paused','uploading','transcoding','ready','posting','done')"""):
        if t["work_id"] and (t["account_id"], t["work_id"]) in linked:
            continue
        at = t["publish_at"] or (schedule.fmt(dt.datetime.fromtimestamp(t["did"], schedule.BJ)) if t["state"] == "done" else schedule.fmt(schedule.beijing_now()))
        put(t["account_id"], at, kind="queued" if t["state"] != "done" else "scheduled" if t["publish_at"] > schedule.fmt(schedule.beijing_now()) else "done",
            title=t["post_title"] or t["title"] or t["descr"], url="", bad=False)
    rows = []
    for a in db.list_accounts():
        got = {d: sorted(v, key=lambda x: x["at"]) for d, v in cells.get(a["id"], {}).items()}
        rows.append({"id": a["id"], "nickname": a["nickname"], "platform": platforms.of(a).code, "synced": bool(a["synced_at"]), "days": got,
                     "empty": sum(1 for d in span if d >= today.isoformat() and d not in got)})
    return {"today": today.isoformat(), "days": span, "accounts": rows}


# ---------------- 同一条视频跨平台对比 ----------------
def compare(limit: int = 60) -> list[dict]:
    """把各平台上的同一条视频放在一起。软件发的按同一个视频文件认；手动发的按时长和文案认，对不准就不放一起。"""
    works = db.q(f"""SELECT w.*, a.nickname, a.platform, s.sha256, s.title AS asset_title FROM works w JOIN accounts a ON a.id=w.account_id
                     LEFT JOIN tasks t ON t.account_id=w.account_id AND t.work_id=w.object_id
                     LEFT JOIN assets s ON s.id=t.asset_id
                     WHERE w.gone=0 AND w.state<>'scheduled' AND {db._SHOWN} ORDER BY COALESCE(w.publish_at, w.created_at) DESC""")
    groups: list[dict] = []

    def fits(g: dict, w: dict) -> bool:
        if w["sha256"] and g["sha"]:
            return w["sha256"] == g["sha"]
        if any(m["account_id"] == w["account_id"] for m in g["works"]):
            return False
        for m in g["works"]:
            if m["duration"] and w["duration"] and abs(m["duration"] - w["duration"]) <= 1 and verify.same_text(
                    {"descr": m["descr"], "short_title": m["short_title"]}, w):
                return True
        return False

    for w in works:
        g = next((g for g in groups if fits(g, w)), None)
        if g is None:
            g = {"sha": "", "title": "", "works": []}
            groups.append(g)
        g["sha"] = g["sha"] or w["sha256"] or ""
        g["title"] = g["title"] or w["asset_title"] or ""
        g["works"].append(w)
    out = []
    for g in groups:
        if len({w["platform"] for w in g["works"]}) < 2:
            continue
        keep = ("account_id", "object_id", "nickname", "platform", "views", "likes", "comments", "forwards", "favs", "publish_at", "url", "review_state", "review")
        ws = [{k: w[k] for k in keep} for w in g["works"]]
        first = g["works"][0]
        out.append({"title": g["title"] or first["short_title"] or first["descr"][:40], "at": max(w["publish_at"] or "" for w in ws), "works": ws,
                    "views": sum(w["views"] for w in ws), "best": max(ws, key=lambda w: w["views"])["platform"] if any(w["views"] for w in ws) else ""})
    return out[:limit]


# ---------------- 最佳发布时间 ----------------
def best_times() -> list[dict]:
    """每个账号：哪个时间段发的播放更高。

    同一账号里比，用中位数，免得一条爆款把整段带偏；只看公开、发出满一天的作品。数据不够就如实说还差几条。
    """
    day_ago = schedule.fmt(schedule.beijing_now() - dt.timedelta(days=1))
    out = []
    for a in db.list_accounts():
        ws = db.q(f"""SELECT views, publish_at FROM works w WHERE account_id=? AND gone=0 AND state='published' AND {db._SHOWN} AND publish_at<=?""", (a["id"], day_ago))
        r = {"id": a["id"], "nickname": a["nickname"], "platform": platforms.of(a).code, "n": len(ws), "need": max(0, NEED - len(ws)), "slots": [], "days": [], "tip": ""}
        out.append(r)
        if not ws:
            continue
        base = statistics.median(w["views"] for w in ws)
        slots: dict[int, list] = {}
        week: dict[int, list] = {}
        for w in ws:
            at = dt.datetime.strptime(w["publish_at"], schedule.FMT)
            slots.setdefault(at.hour // SLOT * SLOT, []).append(w["views"])
            week.setdefault(at.weekday(), []).append(w["views"])
        r["base"] = round(base)
        r["slots"] = [{"h": h, "n": len(v), "views": round(statistics.median(v))} for h, v in sorted(slots.items())]
        r["days"] = [{"d": d, "n": len(v), "views": round(statistics.median(v))} for d, v in sorted(week.items())]
        if r["need"]:
            continue
        ok = [s for s in r["slots"] if s["n"] >= NEED_SLOT]
        if len(ok) < 2:
            r["tip"] = "作品都挤在差不多的时间发，比不出来。换几个时间段发发看"
            continue
        top = max(ok, key=lambda s: s["views"])
        if top["views"] <= base * 1.1:
            r["tip"] = "各个时间段差不多，时间影响不大"
            continue
        r["best"] = top["h"]
        r["tip"] = f"{top['h']:02d}:00～{top['h'] + SLOT:02d}:00 发的播放更高：中位数 {top['views']}，全部作品是 {round(base)}（{top['n']} 条）"
    return out


def next_slot(best: int, p, now: dt.datetime | None = None) -> str:
    """最近一个落在推荐时间段、平台又允许定时的时间。"""
    now = now or schedule.beijing_now()
    for i in range(3):
        when = (now + dt.timedelta(days=i)).replace(hour=best, minute=30)
        if schedule.check_for(p, when, now) is None:
            return schedule.fmt(when)
    return ""


# ---------------- 每日日报 ----------------
def daily_report(day: str = "") -> dict:
    """{title, body}。只写有数字的；没有前一天可比就不写涨了多少。"""
    day = day or db.bj_today().isoformat()
    lines, rows = [], db.daily_overview(2)["accounts"]
    accs = {a["id"]: a for a in db.list_accounts()}
    tasks = db.q("SELECT t.*, CAST(strftime('%s', t.updated_at, 'utc') AS INTEGER) AS did FROM tasks t WHERE t.state IN ('done','failed') AND t.as_draft=0")
    mine = [t for t in tasks if dt.datetime.fromtimestamp(t["did"], schedule.BJ).date().isoformat() == day]
    done, fail = sum(t["state"] == "done" for t in mine), sum(t["state"] == "failed" for t in mine)
    lines.append(f"今天软件发出 {done} 条" + (f"，失败 {fail} 条" if fail else ""))
    names = (("views", "播放"), ("likes", "点赞"), ("comments", "评论"), ("fans", "粉丝"))
    for r in rows:
        a = accs[r["id"]]
        p = platforms.of(a)
        bits = [f"{n} {r[k]}" + (f"（{r['delta'][k]:+d}）" if r["delta"][k] else "") for k, n in names if r[k] is not None]
        if a["login_state"] != "ok":
            bits.append("登录失效，要重新扫码")
        if bits:
            old = "" if r["day"] in (None, day) else f"，数据是 {r['day'][5:]} 的"
            since = f"，和 {r['prev_day'][5:]} 比" if r["prev_day"] and any(r["delta"][k] for k, _ in names) else ""
            lines.append(f"{p.name} · {a['nickname']}：{'，'.join(bits)}{since}{old}")
    bad = db.q("SELECT w.*, a.nickname, a.platform FROM works w JOIN accounts a ON a.id=w.account_id WHERE w.gone=0 AND w.review_state IN ('rejected','limited') AND w.publish_at>=?",
               ((dt.date.fromisoformat(day) - dt.timedelta(days=7)).isoformat(),))
    for w in bad[:5]:
        lines.append(f"注意：{platforms.get(w['platform']).name}「{(w['short_title'] or w['descr'])[:16]}」{verify.REVIEW[w['review_state']]}{'：' + w['review'] if w['review'] else ''}")
    n = db.q1("SELECT COUNT(*) n FROM comments WHERE mine=0 AND seen=0")["n"]
    if n:
        lines.append(f"有 {n} 条新评论还没看")
    plan = calendar((dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat(), 1)["accounts"]
    free = [f"{platforms.get(r['platform']).name} · {r['nickname']}" for r in plan if r["empty"]]
    if free:
        lines.append("明天还空着：" + "、".join(free[:6]) + ("…" if len(free) > 6 else ""))
    return {"title": f"{day[5:]} 日报", "body": "\n".join(lines)}


def daily_due(s: dict, now: dt.datetime | None = None) -> str:
    """该发今天的日报了就返回日期。软件那会儿没开着的，当天晚些时候打开会补发，过了当天不补。"""
    now = now or schedule.beijing_now()
    if not s["daily_on"] or now.strftime("%H:%M") < s["daily_at"]:
        return ""
    return now.date().isoformat()
