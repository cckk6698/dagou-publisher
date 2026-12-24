"""SQLite 数据层：无 ORM，直接 sqlite3，线程安全用每次连接。"""
from __future__ import annotations

import datetime as _dt
import sqlite3
import time as _time
from typing import Any, Iterable

from . import config, platforms, secretbox


def conn() -> sqlite3.Connection:
    c = sqlite3.connect(config.DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def init_db() -> None:
    from . import migrate  # T5：任何入口第一次建库前先把工程内 data/ 迁过来

    # 失败直接抛 MigrationError：不建空库，否则下次启动会以为已迁过、账号就「丢」了；旧目录未动，关掉 Chrome 重启即重迁
    migrate.migrate_legacy()
    for p in (config.DATA, config.PROFILES, config.ASSETS_DIR, config.DEBUG_DIR):
        p.mkdir(parents=True, exist_ok=True)
    sql = config.SCHEMA_PATH.read_text(encoding="utf-8")
    _backup_before_upgrade()
    with conn() as c:
        _add_missing_columns(c)  # 先补列：老库的 tasks 没有 batch_id，建表脚本里的索引等可能引用新列
        c.executescript(sql)
        _add_missing_columns(c)


def _backup_before_upgrade() -> None:
    """老库缺新列（= 要升级）时，先把整个库备份到 DATA/backup，再改表。备份失败就不升级，直接抛错。"""
    if not config.DB_PATH.exists():
        return
    src = sqlite3.connect(config.DB_PATH, timeout=15)
    try:
        def lacks(table: str, cols: list) -> bool:
            have = {r[1] for r in src.execute(f"PRAGMA table_info({table})")}
            return bool(have) and any(n not in have for n, _ in cols)

        if not any(lacks(t, cols) for t, cols in _NEW_COLUMNS.items()):
            return
        folder = config.DATA / "backup"
        folder.mkdir(parents=True, exist_ok=True)
        dst = sqlite3.connect(folder / f"sph_升级到{config.VERSION}前_{_dt.datetime.now():%Y%m%d_%H%M%S}.db")
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


# 新版本加的列：老库 CREATE TABLE IF NOT EXISTS 不会补，这里按需 ALTER（只加列，不删不改，可重复执行）
_NEW_COLUMNS = {
    "accounts": [
        ("last_post_ts", "REAL"),
        # T11：扫码成功时间 + 视频号助手首页读到的资料
        ("login_at", "TEXT"),
        ("sph_name", "TEXT"),
        ("sph_id", "TEXT"),
        ("avatar_url", "TEXT"),
        ("fans", "INTEGER"),
        ("works", "INTEGER"),
        ("profile_at", "TEXT"),
    ],
    "tasks": [
        ("batch_id", "INTEGER REFERENCES batches(id) ON DELETE SET NULL"),
        ("short_title", "TEXT"),
        ("collection", "TEXT"),
        ("activity", "TEXT"),
        ("as_draft", "INTEGER NOT NULL DEFAULT 0"),
        # T16：发表后追加首条评论
        ("comment", "TEXT"),
        ("comment_state", "TEXT"),
        ("comment_error", "TEXT"),
        # 抖音 / 快手 / 小红书：标题、是否勾 AI 声明、是否适配竖屏画面
        ("post_title", "TEXT"),
        ("ai", "INTEGER NOT NULL DEFAULT 0"),
        ("fit", "INTEGER NOT NULL DEFAULT 0"),
        # 用户在预览页确认过「自动发」：填全后程序替用户点一次发布。旧任务是 0，仍停下等用户点
        ("auto", "INTEGER NOT NULL DEFAULT 0"),
        # 0.23.0：发布后在平台作品列表里核对到的是哪条。verify：ok / missing
        ("work_id", "TEXT"),
        ("verify", "TEXT"),
    ],
    "works": [
        ("url", "TEXT NOT NULL DEFAULT ''"),
        ("review_state", "TEXT"),
        ("review", "TEXT NOT NULL DEFAULT ''"),
    ],
}


def _add_missing_columns(c: sqlite3.Connection) -> None:
    for table, cols in _NEW_COLUMNS.items():
        have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
        if not have:
            continue  # 表还没建，建表脚本会带上新列
        for name, decl in cols:
            if name not in have:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def q(sql: str, args: Iterable[Any] = ()) -> list[dict]:
    with conn() as c:
        return [dict(r) for r in c.execute(sql, tuple(args)).fetchall()]


def q1(sql: str, args: Iterable[Any] = ()) -> dict | None:
    rows = q(sql, args)
    return rows[0] if rows else None


def insert(sql: str, args: Iterable[Any] = ()) -> int:
    """执行 INSERT，返回新行 id（缺陷 #8：不再和 rowcount 混用）。"""
    with conn() as c:
        return c.execute(sql, tuple(args)).lastrowid


def execute(sql: str, args: Iterable[Any] = ()) -> int:
    """执行 UPDATE / DELETE，返回影响行数。"""
    with conn() as c:
        return c.execute(sql, tuple(args)).rowcount


def _insert_or_get(sql: str, args: tuple, lookup_sql: str, lookup_args: tuple) -> tuple[int, bool]:
    """INSERT OR IGNORE 之后用 rowcount 判断是否真插入，被忽略则查出已有行 id。

    缺陷 #2：被忽略时 lastrowid 是本连接上一次插入的陈旧值，不能用。
    同一个连接、同一个事务里做，避免先查后插的竞态。
    """
    with conn() as c:
        cur = c.execute(sql, args)
        if cur.rowcount == 1:
            return cur.lastrowid, True
        row = c.execute(lookup_sql, lookup_args).fetchone()
        return (row[0] if row else 0), False


# ---------------- groups ----------------
def list_groups() -> list[dict]:
    return q("SELECT * FROM groups ORDER BY sort, id")


def add_group(name: str) -> int:
    gid, _ = _insert_or_get(
        "INSERT OR IGNORE INTO groups(name) VALUES(?)", (name,),
        "SELECT id FROM groups WHERE name=?", (name,),
    )
    return gid


def rename_group(gid: int, name: str) -> bool:
    """改名；和别的分组重名返回 False。"""
    if q1("SELECT id FROM groups WHERE name=? AND id<>?", (name, gid)):
        return False
    execute("UPDATE groups SET name=? WHERE id=?", (name, gid))
    return True


def del_group(gid: int) -> int:
    return execute("DELETE FROM groups WHERE id=?", (gid,))  # 外键 ON DELETE SET NULL：里面的账号变成未分组


# ---------------- accounts ----------------
def list_accounts() -> list[dict]:
    return q(
        f"""SELECT a.*, g.name AS group_name, p.label AS proxy_label, s.synced_at,
                  CASE WHEN s.complete=0 THEN s.note END AS sync_partial,
                  (SELECT COUNT(*) FROM works w WHERE w.account_id=a.id AND w.gone=0) AS synced_n,
                  (SELECT COUNT(*) FROM works w WHERE w.account_id=a.id AND w.gone=0 AND w.visible_type={HIDDEN}) AS hidden_n
           FROM accounts a
           LEFT JOIN works_sync s ON s.account_id=a.id
           LEFT JOIN groups  g ON g.id = a.group_id
           LEFT JOIN proxies p ON p.id = a.proxy_id
           ORDER BY g.sort, a.id"""
    )


def get_account(aid: int) -> dict | None:
    return q1("SELECT * FROM accounts WHERE id=?", (aid,))


def add_account(nickname: str, group_id: int | None = None, proxy_id: int | None = None, platform: str = "sph") -> int:
    import uuid

    profile = config.PROFILES / f"{platform}_{uuid.uuid4().hex[:12]}"
    profile.mkdir(parents=True, exist_ok=True)
    return insert(
        "INSERT INTO accounts(platform, nickname, group_id, proxy_id, profile_dir) VALUES(?,?,?,?,?)",
        (platform, nickname, group_id, proxy_id, str(profile)),
    )


def set_account_state(aid: int, login_state: str | None = None, status: str | None = None) -> None:
    sets, args = [], []
    if login_state == "expired":
        prev = q1("SELECT platform, nickname, login_state FROM accounts WHERE id=?", (aid,))
        if prev and prev["login_state"] == "ok":  # T15：从已登录变成需重扫 = 掉线，记一条提醒（每次掉线一条）
            add_event("offline", f"账号掉线：{prev['nickname']}", f"{platforms.get(prev['platform']).name}登录已失效，需要重新扫码。掉线期间这个号的任务会失败。",
                      account_id=aid)
    if login_state:
        sets.append("login_state=?")
        args.append(login_state)
        sets.append("last_check_at=datetime('now','localtime')")
    if status:
        sets.append("status=?")
        args.append(status)
    if not sets:
        return
    execute(f"UPDATE accounts SET {', '.join(sets)} WHERE id=?", (*args, aid))


def del_account(aid: int) -> None:
    execute("DELETE FROM accounts WHERE id=?", (aid,))


# T11：界面能改的账号字段（白名单，其余列只由程序写）
ACCOUNT_EDITABLE = ("nickname", "group_id", "proxy_id", "note")
PROFILE_FIELDS = ("sph_name", "sph_id", "avatar_url", "fans", "works")


def update_account(aid: int, fields: dict) -> int:
    sets = {k: v for k, v in fields.items() if k in ACCOUNT_EDITABLE}
    if not sets:
        return 0
    cols = ", ".join(f"{k}=?" for k in sets)
    return execute(f"UPDATE accounts SET {cols} WHERE id=?", (*sets.values(), aid))


def mark_login(aid: int) -> None:
    """扫码成功：记登录时间（视频号助手登录有时效，界面据此提示）。"""
    execute("UPDATE accounts SET login_at=datetime('now','localtime') WHERE id=?", (aid,))


def set_account_profile(aid: int, prof: dict) -> list[str]:
    """写入读到的资料；读不到（None / 空串）的字段保留旧值，不清空。返回实际写入的字段名。"""
    sets = {k: prof[k] for k in PROFILE_FIELDS if prof.get(k) not in (None, "")}
    if not sets:
        return []
    cols = ", ".join(f"{k}=?" for k in sets)
    execute(f"UPDATE accounts SET {cols}, profile_at=datetime('now','localtime') WHERE id=?", (*sets.values(), aid))
    if "fans" in sets or "works" in sets:
        snapshot(aid)  # T14：粉丝 / 作品数变了就记进当天快照
    return list(sets)


# ---------------- drafts（T12 本地草稿箱） ----------------
def list_drafts() -> list[dict]:
    return q("SELECT * FROM drafts ORDER BY updated_at DESC, id DESC")


def save_draft(name: str, payload: str, did: int | None = None) -> int:
    """did 为空 = 新建；否则覆盖该草稿（不存在返回 0）。"""
    if did:
        n = execute("UPDATE drafts SET name=?, payload=?, updated_at=datetime('now','localtime') WHERE id=?",
                    (name, payload, did))
        return did if n else 0
    return insert("INSERT INTO drafts(name, payload) VALUES(?,?)", (name, payload))


def del_draft(did: int) -> int:
    return execute("DELETE FROM drafts WHERE id=?", (did,))


# ---------------- 任务统计（T12） ----------------
def task_stats(days: int = 14) -> dict:
    """按状态 / 按账号 / 按天（最近 days 天，按最后更新日期）汇总。只读，不碰任务。"""
    by_state = {r["state"]: r["n"] for r in q("SELECT state, COUNT(*) n FROM tasks GROUP BY state")}
    by_account = q(
        """SELECT a.id, a.nickname,
                  SUM(t.state='done') done, SUM(t.state='failed') failed,
                  SUM(t.state IN ('queued','ready','paused','uploading','transcoding','posting')) pending,
                  SUM(t.state='cancelled') cancelled, COUNT(t.id) total,
                  MAX(CASE WHEN t.state='done' THEN t.updated_at END) last_done
           FROM accounts a LEFT JOIN tasks t ON t.account_id=a.id
           GROUP BY a.id ORDER BY total DESC, a.id""")
    by_day = q(
        """SELECT substr(updated_at,1,10) day, SUM(state='done') done, SUM(state='failed') failed
           FROM tasks WHERE updated_at >= date('now','localtime', ?)
           GROUP BY day ORDER BY day""", (f"-{max(1, days) - 1} days",))
    top_errors = q(
        """SELECT substr(error,1,60) error, COUNT(*) n FROM tasks
           WHERE state='failed' AND error IS NOT NULL GROUP BY substr(error,1,60) ORDER BY n DESC LIMIT 5""")
    return {"by_state": by_state, "by_account": by_account, "by_day": by_day, "top_errors": top_errors, "days": days}


# ---------------- 作品（T13） ----------------
WORK_FIELDS = ("descr", "short_title", "cover_url", "duration", "created_at", "publish_at", "state", "visible_type",
               "views", "likes", "comments", "forwards", "favs", "follows", "url", "review_state", "review")
# 排序白名单：界面传 key，SQL 里只用这里的值
WORK_SORTS = {"time": "COALESCE(w.publish_at, w.created_at) DESC", "views": "w.views DESC", "likes": "w.likes DESC",
              "comments": "w.comments DESC", "forwards": "w.forwards DESC"}


HIDDEN = 101   # 抖音「私密」作品的 visible_type。抖音后台对它们一个数字都不显示（接口里播放是 0，点赞却是老数字），所以不算进任何合计
_SHOWN = f"COALESCE(w.visible_type,1)<>{HIDDEN}"


def save_works(aid: int, rows: list[dict], total: int | None, complete: bool, note: str = "") -> dict:
    """一次同步的结果写库（同一事务）。已有的更新数字，新的插入。

    只有「全部翻完」时才把这次没出现的作品标 gone=1（只同步到一部分时不能据此判断删除）；再次出现会清掉 gone。
    """
    seen = [r["object_id"] for r in rows]
    cols = ", ".join(WORK_FIELDS)
    marks = ", ".join("?" for _ in WORK_FIELDS)
    upd = ", ".join(f"{k}=excluded.{k}" for k in WORK_FIELDS)
    with conn() as c:
        old = {r[0]: r[1] for r in c.execute("SELECT object_id, review_state FROM works WHERE account_id=?", (aid,))}
        before = set(old)
        for r in rows:
            r = {**r, "url": r.get("url") or "", "review": r.get("review") or "", "review_state": r.get("review_state") or ""}
            c.execute(
                f"""INSERT INTO works(account_id, object_id, {cols}) VALUES(?, ?, {marks})
                    ON CONFLICT(account_id, object_id) DO UPDATE SET {upd}, gone=0,
                    synced_at=datetime('now','localtime')""",
                (aid, r["object_id"], *(r.get(k) for k in WORK_FIELDS)))
        gone = 0
        if complete:
            ph = ", ".join("?" for _ in seen) or "''"
            gone = c.execute(f"UPDATE works SET gone=1 WHERE account_id=? AND gone=0 AND object_id NOT IN ({ph})",
                             (aid, *seen)).rowcount
        c.execute(
            """INSERT INTO works_sync(account_id, synced_at, total, fetched, complete, note)
               VALUES(?, datetime('now','localtime'), ?, ?, ?, ?)
               ON CONFLICT(account_id) DO UPDATE SET synced_at=excluded.synced_at, total=excluded.total,
               fetched=excluded.fetched, complete=excluded.complete, note=excluded.note""",
            (aid, total, len(rows), int(complete), note))
        # T15：播放采样（算流速）；同一秒重复同步覆盖；7 天前的删掉
        ts = int(_time.time())
        c.executemany(
            "INSERT OR REPLACE INTO work_samples(account_id, object_id, ts, views, likes, comments, forwards) VALUES(?,?,?,?,?,?,?)",
            [(aid, r["object_id"], ts, r.get("views") or 0, r.get("likes") or 0, r.get("comments") or 0, r.get("forwards") or 0)
             for r in rows])
        c.execute("DELETE FROM work_samples WHERE ts < ?", (ts - 7 * 86400,))
    snapshot(aid)  # T14：作品数字更新后记进当天快照
    recent = (_dt.datetime.now(_BJ) - _dt.timedelta(days=7)).strftime("%Y-%m-%d %H:%M")
    bad = [r for r in rows if r.get("review_state") in ("rejected", "limited") and old.get(r["object_id"]) != r["review_state"]
           # 第一次读到的旧作品早就这样了，不提醒；刚发的、或以前正常现在变了的才提醒
           and (old.get(r["object_id"]) is not None or (r.get("publish_at") or "") >= recent)]
    return {"fetched": len(rows), "new": len(set(seen) - before), "gone": gone, "bad": bad}


def _in(col: str, aid) -> tuple[str, list]:
    """账号条件：None = 全部；一个 id；或一组 id（空组 = 一个都没有）。"""
    if aid is None:
        return "", []
    ids = [aid] if isinstance(aid, int) else list(aid)
    return f"{col} IN ({','.join('?' * len(ids)) or 'NULL'})", ids


def list_works(aid=None, keyword: str = "", state: str = "", sort: str = "time",
               include_gone: bool = False, limit: int = 500) -> list[dict]:
    where, args = [], []
    cond, ids = _in("w.account_id", aid)
    if cond:
        where.append(cond); args += ids
    if keyword:
        like = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")  # 搜「100%」就是找这几个字，不当通配符
        where.append("(w.descr LIKE ? ESCAPE '\\' OR w.short_title LIKE ? ESCAPE '\\')"); args += [f"%{like}%"] * 2
    if state == "gone":
        where.append("w.gone=1")
    elif state == "hidden":
        where.append(f"w.gone=0 AND NOT {_SHOWN}")
    else:
        if state:
            where.append(f"w.state=? AND {_SHOWN}"); args.append(state)
        if not include_gone:
            where.append("w.gone=0")
    sql = ("SELECT w.*, a.nickname FROM works w JOIN accounts a ON a.id=w.account_id"
           + (" WHERE " + " AND ".join(where) if where else "")
           + f" ORDER BY {'' if sort == 'time' else f'{_SHOWN} DESC, '}{WORK_SORTS.get(sort, WORK_SORTS['time'])}, w.object_id LIMIT ?")
    return q(sql, (*args, max(1, min(limit, 2000))))


# ---------------- 提醒 / 播放流速 / 设置（T15） ----------------
def add_event(kind: str, title: str, body: str = "", account_id: int | None = None, dedupe: str | None = None) -> int:
    """记一条提醒；dedupe 相同的只记一次（返回 0）。通知由 notify 循环异步发出。"""
    with conn() as c:
        cur = c.execute("INSERT OR IGNORE INTO events(kind, account_id, title, body, dedupe) VALUES(?,?,?,?,?)",
                        (kind, account_id, title, body, dedupe))
        return cur.lastrowid if cur.rowcount == 1 else 0


def list_events(limit: int = 100, unread_only: bool = False) -> list[dict]:
    return q("SELECT e.*, a.nickname FROM events e LEFT JOIN accounts a ON a.id=e.account_id"
             + (" WHERE e.read=0" if unread_only else "") + " ORDER BY e.id DESC LIMIT ?", (limit,))


FLOW_METRICS = ("views", "likes", "comments", "forwards")


def work_flows(aid=None, within_days: int = 7) -> list[dict]:
    """每个作品最近两次采样之间，播放 / 点赞 / 评论 / 转发各涨了多少、折算每小时多少。只有一次采样的都是 None。

    两次采样间隔不到 5 分钟时不算流速（手动连点同步，时间太短，算出来没意义）。
    """
    since = int(_time.time()) - within_days * 86400
    cond, ids = _in("account_id", aid)
    rows = q(
        f"""SELECT w.*, a.nickname FROM works w JOIN accounts a ON a.id=w.account_id
            WHERE w.gone=0 AND {_SHOWN} {"AND w." + cond if cond else ""}""", ids)
    samples: dict[tuple, list] = {}
    for s in q("SELECT * FROM work_samples WHERE ts >= ?" + (" AND " + cond if cond else "") + " ORDER BY ts",
               (since, *ids)):
        samples.setdefault((s["account_id"], s["object_id"]), []).append(s)
    out = []
    for w in rows:
        ss = samples.get((w["account_id"], w["object_id"]), [])
        last = ss[-1] if ss else None
        prev = next((p for p in reversed(ss[:-1]) if last and last["ts"] - p["ts"] >= 300), None)
        mins, gains, rates = None, dict.fromkeys(FLOW_METRICS), dict.fromkeys(FLOW_METRICS)
        if last and prev:
            mins = round((last["ts"] - prev["ts"]) / 60)
            for k in FLOW_METRICS:
                gains[k] = last[k] - prev[k]
                rates[k] = round(gains[k] * 3600 / (last["ts"] - prev["ts"]), 1)
        out.append({**w, "samples": len(ss), "gain": gains["views"], "gain_minutes": mins, "rate": rates["views"], "gains": gains, "rates": rates,
                    "sampled_at": last and _dt.datetime.fromtimestamp(last["ts"]).strftime("%Y-%m-%d %H:%M")})
    return out


def get_settings() -> dict:
    import json as _json

    return {r["key"]: _json.loads(r["value"]) for r in q("SELECT key, value FROM settings")}


def put_settings(values: dict) -> None:
    import json as _json

    with conn() as c:
        c.executemany("INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      [(k, _json.dumps(v, ensure_ascii=False)) for k, v in values.items()])


# ---------------- 每日快照（T14） ----------------
DAILY_METRICS = ("fans", "works", "views", "likes", "comments", "forwards", "favs", "follows")
_BJ = _dt.timezone(_dt.timedelta(hours=8))


def bj_today() -> _dt.date:
    return _dt.datetime.now(_BJ).date()


def snapshot(aid: int, day: str | None = None) -> None:
    """把账号当前的数字写进当天（北京时间）快照；同一天多次调用，以最后一次为准。

    粉丝 / 作品数取 accounts 表（首页资料卡）；播放等取本地 works 表里平台上还在的作品之和。
    从没同步过作品（works_sync 没记录）→ 播放等写 NULL，界面显示「—」而不是 0。
    """
    acc = q1("SELECT fans, works FROM accounts WHERE id=?", (aid,))
    if not acc:
        return
    synced = q1("SELECT 1 FROM works_sync WHERE account_id=?", (aid,)) is not None
    s = q1(f"""SELECT COUNT(*) n, COALESCE(SUM(views),0) views, COALESCE(SUM(likes),0) likes, COALESCE(SUM(comments),0) comments,
                     COALESCE(SUM(forwards),0) forwards, COALESCE(SUM(favs),0) favs, COALESCE(SUM(follows),0) follows
              FROM works w WHERE account_id=? AND gone=0 AND {_SHOWN}""", (aid,)) if synced else {}
    keys = ("views", "likes", "comments", "forwards", "favs", "follows")
    execute(
        f"""INSERT INTO account_daily(account_id, day, fans, works, synced, {", ".join(keys)}, updated_at)
            VALUES(?, ?, ?, ?, ?, {", ".join("?" for _ in keys)}, datetime('now','localtime'))
            ON CONFLICT(account_id, day) DO UPDATE SET fans=excluded.fans, works=excluded.works, synced=excluded.synced,
            {", ".join(f"{k}=excluded.{k}" for k in keys)}, updated_at=excluded.updated_at""",
        (aid, day or bj_today().isoformat(), acc["fans"], acc["works"], s.get("n"), *(s.get(k) for k in keys)))


def fix_hidden_snapshots() -> None:
    """0.22.0：以前把抖音私密作品的老点赞算进了每天的合计。没法知道当天公开的是多少，旧的几天改成「没有数据」，当天的重算。只做一次。"""
    if get_settings().get("hidden_fixed"):
        return
    for r in q("SELECT DISTINCT account_id FROM works WHERE visible_type=?", (HIDDEN,)):
        execute("""UPDATE account_daily SET synced=NULL, views=NULL, likes=NULL, comments=NULL, forwards=NULL, favs=NULL, follows=NULL
                   WHERE account_id=?""", (r["account_id"],))
        snapshot(r["account_id"])
    put_settings({"hidden_fixed": True})


def backfill_snapshots() -> int:
    """升级到 T14 时：已经读过资料、但还没有任何快照的账号，补一行当天快照（只在启动时跑，可重复执行）。"""
    ids = [r["id"] for r in q("""SELECT id FROM accounts a WHERE (fans IS NOT NULL OR works IS NOT NULL
                                 OR EXISTS (SELECT 1 FROM works_sync s WHERE s.account_id=a.id))
                                 AND NOT EXISTS (SELECT 1 FROM account_daily d WHERE d.account_id=a.id)""")]
    for i in ids:
        snapshot(i)
    return len(ids)


def daily_overview(days: int = 30, aid: int | None = None) -> dict:
    """数据统计页：每个账号的最新快照、和上一次快照相比的变化，以及最近 days 天的趋势。

    「变化」= 最新快照 − 它之前最近的一天快照（不一定是昨天，界面写明「较 MM-DD」）。
    趋势：某账号某天没有快照时沿用它之前最近一天的值（数字是累计值，没刷新 ≠ 变成 0）；
    这个账号在那天之前完全没有快照则不计入。所有账号都没数据的那天为 None。
    """
    today = bj_today()
    span = [(today - _dt.timedelta(days=i)).isoformat() for i in range(max(1, days) - 1, -1, -1)]
    accounts = q("SELECT id, nickname, sph_name FROM accounts ORDER BY id")
    snaps: dict[int, list[dict]] = {}
    for r in q("SELECT * FROM account_daily ORDER BY account_id, day"):
        snaps.setdefault(r["account_id"], []).append(r)
    rows = []
    for a in accounts:
        lst = snaps.get(a["id"], [])
        latest = lst[-1] if lst else None
        prev = lst[-2] if len(lst) > 1 else None
        delta = {k: (latest[k] - prev[k]) if latest and prev and latest[k] is not None and prev[k] is not None else None
                 for k in DAILY_METRICS}
        rows.append({**a, "day": latest and latest["day"], "prev_day": prev and prev["day"],
                     "updated_at": latest and latest["updated_at"],
                     **{k: latest and latest[k] for k in DAILY_METRICS}, "synced": latest and latest["synced"], "delta": delta})
    pick = [a["id"] for a in accounts if aid is None or a["id"] == aid]
    series = {k: [] for k in DAILY_METRICS}
    counted = {k: [] for k in DAILY_METRICS}  # 每天合计里算了几个账号：账号中途开始有数据时合计会跳，界面要说明
    for d in span:
        for k in DAILY_METRICS:
            vals = []
            for i in pick:
                before = [s for s in snaps.get(i, []) if s["day"] <= d and s[k] is not None]
                if before:
                    vals.append(before[-1][k])
            series[k].append(sum(vals) if vals else None)
            counted[k].append(len(vals))
    chosen = [r for r in rows if r["id"] in pick]
    totals = {k: (sum(r[k] for r in chosen if r[k] is not None) if any(r[k] is not None for r in chosen) else None)
              for k in DAILY_METRICS}
    tdelta = {k: (sum(r["delta"][k] for r in chosen if r["delta"][k] is not None)
                  if any(r["delta"][k] is not None for r in chosen) else None) for k in DAILY_METRICS}
    return {"today": today.isoformat(), "days": span, "series": series, "counted": counted, "accounts": rows,
            "totals": totals, "totals_delta": tdelta, "account_id": aid}


def works_stats() -> list[dict]:
    """按账号汇总（不含已删除的），带最近一次同步结果。没同步过的账号也列出来。"""
    return q(
        f"""SELECT a.id, a.nickname, s.synced_at, s.total, s.fetched, s.complete, s.note,
                  COUNT(w.object_id) n, (SELECT COUNT(*) FROM works h WHERE h.account_id=a.id AND h.gone=0 AND h.visible_type={HIDDEN}) hidden, SUM(w.state='scheduled') scheduled,
                  COALESCE(SUM(w.views),0) views, COALESCE(SUM(w.likes),0) likes, COALESCE(SUM(w.comments),0) comments,
                  COALESCE(SUM(w.forwards),0) forwards, COALESCE(SUM(w.favs),0) favs, COALESCE(SUM(w.follows),0) follows,
                  MAX(COALESCE(w.publish_at, w.created_at)) latest
           FROM accounts a
           LEFT JOIN works_sync s ON s.account_id=a.id
           LEFT JOIN works w ON w.account_id=a.id AND w.gone=0 AND {_SHOWN}
           GROUP BY a.id ORDER BY views DESC, a.id""")


# ---------------- proxies（T11 界面） ----------------
def list_proxies() -> list[dict]:
    """不返回密码，只告诉界面有没有设。"""
    rows = q("""SELECT p.id, p.label, p.server, p.username, p.enabled, (p.password IS NOT NULL AND p.password<>'') AS has_password,
                       (SELECT COUNT(*) FROM accounts a WHERE a.proxy_id=p.id) AS used
                FROM proxies p ORDER BY p.id""")
    return rows


def add_proxy(label: str, server: str, username: str = "", password: str = "") -> int:
    return insert("INSERT INTO proxies(label, server, username, password) VALUES(?,?,?,?)",
                  (label, server, username or None, secretbox.seal(password) or None))


def del_proxy(pid: int) -> int:
    return execute("DELETE FROM proxies WHERE id=?", (pid,))  # 外键 ON DELETE SET NULL：用它的账号改回直连


# ---------------- assets ----------------
def add_asset(path: str, kind: str, size: int, sha256: str, title: str = "", cover: str = "") -> int:
    return insert(
        "INSERT INTO assets(path,kind,size,sha256,title,cover) VALUES(?,?,?,?,?,?)",
        (path, kind, size, sha256, title, cover),
    )


def find_asset(path: str, sha256: str) -> int:
    """同一个文件、内容没变 = 已经在素材库里。"""
    r = q1("SELECT id FROM assets WHERE path=? COLLATE NOCASE AND sha256=? ORDER BY id DESC", (path, sha256))
    return r["id"] if r else 0


def del_asset(aid: int) -> str:
    """从素材库里去掉这条记录，不删原文件。还有没发完的任务在用就不去掉，返回原因。"""
    t = q1("""SELECT id FROM tasks WHERE asset_id=? AND state IN ('queued','uploading','transcoding','ready','posting','paused')""", (aid,))
    if t:
        return f"任务 #{t['id']} 还要用它，先取消那条任务"
    execute("DELETE FROM assets WHERE id=?", (aid,))
    return ""


def list_assets() -> list[dict]:
    return q("SELECT * FROM assets ORDER BY id DESC")


# ---------------- tasks ----------------
def create_task(
    account_id: int,
    asset_id: int,
    title: str,
    descr: str,
    topics: str,
    location: str = "",
    cover: str = "",
    original: int = 0,
    publish_at: str = "",
    idem_key: str = "",
    batch_id: int | None = None,
    short_title: str = "",
    collection: str = "",
    activity: str = "",
    as_draft: int = 0,
    comment: str = "",
    post_title: str = "",
    ai: int = 0,
    fit: int = 0,
    auto: int = 0,
) -> tuple[int, bool]:
    """返回 (任务 id, 是否新建)。幂等键命中时返回已有任务的 id 和 False（缺陷 #2）。"""
    return _insert_or_get(
        """INSERT OR IGNORE INTO tasks(account_id,asset_id,title,descr,topics,location,cover,original,publish_at,idem_key,batch_id,
                                       short_title,collection,activity,as_draft,comment,post_title,ai,fit,auto)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (account_id, asset_id, title, descr, topics, location, cover, original, publish_at, idem_key, batch_id,
         short_title, collection, activity, as_draft, comment or None, post_title or None, ai, fit, auto),
        "SELECT id FROM tasks WHERE idem_key=?", (idem_key,),
    )


def set_comment_state(tid: int, state: str, error: str = "") -> None:
    """T16：评论结果单独记，不动任务状态（评论失败 ≠ 发表失败）。"""
    execute("UPDATE tasks SET comment_state=?, comment_error=? WHERE id=?", (state, error[:300] or None, tid))
    if state == "failed":
        t = q1("SELECT t.account_id, a.nickname FROM tasks t JOIN accounts a ON a.id=t.account_id WHERE t.id=?", (tid,))
        if t:
            add_event("comment_failed", f"评论没发出：{t['nickname']} · 任务 #{tid}",
                      f"作品已发表，首条评论失败：{error[:200]}。可在任务记录里点「补发评论」", account_id=t["account_id"])


def add_batch(mode: str, gap_min: int, gap_max: int, same_gap: int) -> int:
    """T7：批次及其间隔设置。"""
    return insert("INSERT INTO batches(mode,gap_min,gap_max,same_gap) VALUES(?,?,?,?)", (mode, gap_min, gap_max, same_gap))


def mark_account_posting(aid: int, ts: float) -> None:
    """T7：账号进入「点发表」那一刻记时间（失败也算：可能已经发出去了），同号间隔从这里起算。"""
    execute("UPDATE accounts SET last_post_ts=? WHERE id=?", (ts, aid))


def list_tasks(limit: int = 200) -> list[dict]:
    return q(
        """SELECT t.*, a.nickname, a.platform, s.path AS asset_path, b.mode AS batch_mode, w.url AS work_url, w.state AS work_state, w.review_state, w.review
           FROM tasks t
           LEFT JOIN works w ON w.account_id=t.account_id AND w.object_id=t.work_id
           JOIN accounts a ON a.id=t.account_id
           LEFT JOIN assets s ON s.id=t.asset_id
           LEFT JOIN batches b ON b.id=t.batch_id
           ORDER BY t.id DESC LIMIT ?""",
        (limit,),
    )


def get_task(tid: int) -> dict | None:
    return q1("SELECT * FROM tasks WHERE id=?", (tid,))


# 状态机唯一合法迁移。同状态重复写（只更新 error）视为合法。
#   ready → uploading：程序中断后 ready 任务会被队列重新取，从上传重来
#   T9：paused（已暂停，队列不取）/ cancelled（已取消，不再发）只能从「没在执行」的状态进入，
#   正在执行的那条由 server 用 publisher.RUNNING 拦住
TRANSITIONS: dict[str, set[str]] = {
    "queued": {"uploading", "failed", "paused", "cancelled"},
    "uploading": {"transcoding", "failed", "cancelled"},      # cancelled：用户中途停下，这时还没点发布
    "transcoding": {"ready", "failed", "cancelled", "uploading"},   # uploading：上传失败自动重传
    "ready": {"posting", "uploading", "failed", "paused", "cancelled"},
    "posting": {"done", "failed"},
    "failed": {"queued", "cancelled"},
    "paused": {"queued", "cancelled"},
    "cancelled": {"queued"},
    "done": set(),
}

# T9 批量操作：动作 → (允许的当前状态, 目标状态, 日志文字)
BULK_ACTIONS: dict[str, tuple[set[str], str, str]] = {
    "pause": ({"queued", "ready"}, "paused", "已暂停（队列不会取它，点「继续」恢复）"),
    "resume": ({"paused"}, "queued", "已继续，重新排队"),
    "cancel": ({"queued", "ready", "paused", "failed"}, "cancelled", "已取消，不会再发"),
    "resend": ({"failed", "cancelled", "paused"}, "queued", "批量重发，重新排队"),
}
UNCONFIRMED_MARK = "结果未确认"
STATE_NAMES = {"queued": "排队中", "uploading": "上传中", "transcoding": "转码中", "ready": "填表中", "posting": "发表中",
               "done": "已完成", "failed": "失败", "paused": "已暂停", "cancelled": "已取消"}


class InvalidTransition(ValueError):
    pass


def set_task_state(tid: int, state: str, error: str | None = None, remote_id: str | None = None) -> None:
    """只改状态，不动 attempt（缺陷 #1）。非法迁移抛 InvalidTransition。"""
    if state not in TRANSITIONS:
        raise InvalidTransition(f"未知状态 {state!r}")
    with conn() as c:
        row = c.execute("SELECT state FROM tasks WHERE id=?", (tid,)).fetchone()
        if row is None:
            raise InvalidTransition(f"任务 {tid} 不存在")
        cur = row[0]
        if state != cur and state not in TRANSITIONS.get(cur, set()):
            raise InvalidTransition(f"任务 {tid} 不能从 {cur} 变为 {state}")
        c.execute(
            """UPDATE tasks SET state=?, error=?, remote_id=COALESCE(?,remote_id),
               updated_at=datetime('now','localtime') WHERE id=?""",
            (state, error, remote_id, tid),
        )
    # T15：任务失败提醒。队列不自动重试（重试要人点），所以进入 failed 就是最终失败；演练不算
    if state == "failed" and cur != "failed" and not (error or "").startswith("演练"):
        t = q1("SELECT t.account_id, a.nickname, s.path FROM tasks t JOIN accounts a ON a.id=t.account_id "
               "LEFT JOIN assets s ON s.id=t.asset_id WHERE t.id=?", (tid,))
        if t:
            name = (t["path"] or "").replace("/", "\\").split("\\")[-1]
            add_event("task_failed", f"发布失败：{t['nickname']} · {name or f'任务 #{tid}'}", (error or "")[:300],
                      account_id=t["account_id"])  # 重试后再失败会再提醒一次，这是想要的


def bump_attempt(tid: int) -> None:
    """每真正执行一次任务 +1（run_task 开头调用一次）。"""
    execute("UPDATE tasks SET attempt=attempt+1 WHERE id=?", (tid,))


def same_video(account_id: int, asset_id: int, draft: int = 0, skip: int = 0) -> dict | None:
    """同一个账号、同一个视频（按内容认，换名字、重新拖进来也认得）有没有已经发过、可能发过、或还在排的任务。不分哪天。

    只算会造成重复的：失败（确定没发出）和取消的不算。返回最近一条 {id, state, updated_at, why}。
    """
    t = q1(
        """SELECT t.id, t.state, t.updated_at FROM tasks t JOIN assets s ON s.id=t.asset_id JOIN assets me ON me.id=?
           WHERE t.account_id=? AND t.as_draft=? AND t.id<>? AND (t.asset_id=me.id OR (me.sha256<>'' AND s.sha256=me.sha256))
             AND (t.state NOT IN ('failed','cancelled') OR (t.state='failed' AND t.error LIKE ?))
           ORDER BY t.state='done' DESC, t.id DESC LIMIT 1""", (asset_id, account_id, int(draft), skip, f"%{UNCONFIRMED_MARK}%"))
    if t:
        done = "存过草稿" if draft else "发过"
        t["why"] = (f"{t['updated_at'][5:16]} 已经{done}了" if t["state"] == "done" else "上次结果未确认，可能已经发出去了" if t["state"] == "failed"
                    else f"#{t['id']} 还在{'暂停着' if t['state'] == 'paused' else '排队' if t['state'] == 'queued' else '发'}")
    return t


def free_idem(key: str) -> str:
    """同一天里取消或失败过的，再排一次要换个键，不然会被当成同一条而加不进去。"""
    n = q1("SELECT COUNT(*) n FROM tasks WHERE idem_key=? OR idem_key LIKE ?", (key, key + "#%"))["n"]
    return f"{key}#{n + 1}" if n else key


def reset_for_retry(tid: int) -> None:
    """重试：failed → queued，清 error、attempt 归零（缺陷 #7）。"""
    set_task_state(tid, "queued", None)
    execute("UPDATE tasks SET attempt=0 WHERE id=?", (tid,))


def bulk_task_action(action: str, ids: list[int], running: set[int] | frozenset = frozenset()) -> dict:
    """T9：暂停 / 继续 / 取消 / 重发。逐条判断，能做的做、不能做的写明原因，不会整批失败。

    安全规则：正在执行的（running）一律不动；重发跳过「结果未确认」的失败任务（可能已经发出去了，
    批量重发会重复发表），这类只能看过后台后单条点「重试」。
    """
    if action not in BULK_ACTIONS:
        raise ValueError(f"未知操作 {action!r}")
    allowed, target, msg = BULK_ACTIONS[action]
    done, skipped = [], []
    for tid in dict.fromkeys(ids):
        t = get_task(tid)
        if t is None:
            skipped.append({"id": tid, "reason": "任务不存在"})
            continue
        if tid in running:
            skipped.append({"id": tid, "reason": "正在执行，不能改"})
            continue
        if t["state"] not in allowed:
            skipped.append({"id": tid, "reason": f"当前「{STATE_NAMES.get(t['state'], t['state'])}」，不能{ACTION_NAMES[action]}"})
            continue
        if action == "resend" and t["state"] == "failed" and UNCONFIRMED_MARK in (t["error"] or ""):
            skipped.append({"id": tid, "reason": "上次结果未确认，可能已发出：先到后台核对，再单条点「重试」"})
            continue
        if action == "resend" and (old := same_video(t["account_id"], t["asset_id"], t["as_draft"], tid)):
            skipped.append({"id": tid, "reason": f"同一个账号同一个视频{old['why']}，再发就重复了"})
            continue
        try:
            set_task_state(tid, target, None)
        except InvalidTransition as e:  # 刚好被队列取走等竞态
            skipped.append({"id": tid, "reason": str(e)})
            continue
        if action == "resend":
            execute("UPDATE tasks SET attempt=0 WHERE id=?", (tid,))
        was = STATE_NAMES.get(t["state"], t["state"])
        log(tid, msg + (f"（原来「{was}」，原因：{t['error']}）" if t["error"] else f"（原来「{was}」）"))
        done.append(tid)
    return {"done": done, "skipped": skipped}


ACTION_NAMES = {"pause": "暂停", "resume": "继续", "cancel": "取消", "resend": "重发"}


def recover_interrupted() -> int:
    """程序上次中途退出：卡在 uploading/transcoding 的任务置 failed；卡在 posting 的标「结果未确认」。"""
    n = execute(
        """UPDATE tasks SET state='failed', error='程序中断（上传/转码阶段），可直接重试',
           updated_at=datetime('now','localtime') WHERE state IN ('uploading','transcoding')"""
    )
    n += execute(
        """UPDATE tasks SET state='failed', error='程序在发表阶段中断，结果未确认：请先到后台「内容管理」核对再决定是否重试',
           updated_at=datetime('now','localtime') WHERE state='posting'"""
    )
    # 抖音 / 快手 / 小红书的 ready = 填好了在等用户，用户可能已经在平台页面里自己点了发布，不能自动重来
    n += execute(
        """UPDATE tasks SET state='failed', error='程序在等你点发布时中断，结果未确认：请先到平台作品列表核对再决定是否重试',
           updated_at=datetime('now','localtime')
           WHERE state='ready' AND account_id IN (SELECT id FROM accounts WHERE platform<>'sph')"""
    )
    return n


def log(tid: int, message: str, level: str = "info") -> None:
    insert("INSERT INTO task_logs(task_id,level,message) VALUES(?,?,?)", (tid, level, message))


def list_logs(tid: int) -> list[dict]:
    return q("SELECT * FROM task_logs WHERE task_id=? ORDER BY id", (tid,))


def pending_tasks() -> list[dict]:
    """待执行任务。T6 起定时用平台自带定时：有 publish_at 的任务也立刻执行（上传并在页面上设定时），
    不再按本机时间等到点（旧做法按电脑时区比较，见缺陷 #9）。"""
    # T7：带上账号上次发表时间和批次间隔，供 dispatch.next_runnable 判断同号间隔
    return q(
        """SELECT t.*, a.last_post_ts, b.gap_min, b.gap_max, b.same_gap
           FROM tasks t
           JOIN accounts a ON a.id=t.account_id
           LEFT JOIN batches b ON b.id=t.batch_id
           WHERE t.state IN ('queued','ready') ORDER BY t.id"""
    )
