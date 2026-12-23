"""T4 最小测试：幂等、状态迁移、重试清零、hash 稳定性、本地定时、中断复位、列表匹配、Cookie 判定、定位规范。

全部用临时数据库（monkeypatch config.DB_PATH），不碰 data/sph.db，不开浏览器。
运行：python -m pytest -q
"""
from __future__ import annotations

import datetime
import hashlib
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import config, db, publisher, session  # noqa: E402


@pytest.fixture()
def tmpdb(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(config, "PROFILES", tmp_path / "profiles")
    monkeypatch.setattr(config, "ASSETS_DIR", tmp_path / "assets")
    monkeypatch.setattr(config, "DEBUG_DIR", tmp_path / "debug")
    monkeypatch.setattr(config, "LEGACY_DATA", tmp_path / "no_legacy")
    (tmp_path / "profiles").mkdir()
    db.init_db()
    aid = db.add_account("测试号")
    (tmp_path / "a.mp4").write_bytes(b"x")
    asset = db.add_asset(str(tmp_path / "a.mp4"), "video", 1, "ab" * 32, title="a")
    return {"aid": aid, "asset": asset, "tmp": tmp_path}


def _task(env, key="k1", **kw):
    args = dict(title="", descr="d", topics="", location="", cover="", original=0, publish_at="", idem_key=key)
    args.update(kw)
    return db.create_task(env["aid"], env["asset"], **args)


# ---------- 幂等（缺陷 #2） ----------
def test_create_task_idempotent_returns_real_id(tmpdb):
    tid, new = _task(tmpdb, "same")
    assert new is True and tid > 0
    other, new2 = _task(tmpdb, "other")
    assert new2 is True and other != tid
    dup, new3 = _task(tmpdb, "same")
    assert new3 is False and dup == tid  # 返回已有任务 id，不是陈旧 lastrowid
    assert len(db.q("SELECT id FROM tasks")) == 2


def test_add_group_duplicate_returns_existing_id(tmpdb):
    g1 = db.add_group("A组")
    db.add_group("B组")
    assert db.add_group("A组") == g1


def test_idem_key_format_same_day():
    k = publisher.idem_key(3, "0123456789abcdef" * 4)
    assert k == f"3:0123456789abcdef:{datetime.date.today().isoformat()}"
    assert publisher.idem_key(3, "0123456789abcdef" + "f" * 48) == k  # 只取前 16 位


# ---------- 状态机（缺陷 #1） ----------
def test_full_path_does_not_bump_attempt(tmpdb):
    tid, _ = _task(tmpdb)
    for s in ("uploading", "transcoding", "ready", "posting", "done"):
        db.set_task_state(tid, s)
    t = db.get_task(tid)
    assert t["state"] == "done" and t["attempt"] == 0
    db.bump_attempt(tid)  # run_task 开头调一次
    assert db.get_task(tid)["attempt"] == 1


@pytest.mark.parametrize(
    "path, bad",
    [
        ([], "done"),                                   # queued 不能直接 done
        ([], "posting"),                                # 跳过上传
        (["uploading", "transcoding", "ready", "posting", "done"], "queued"),  # done 是终态
        (["uploading", "transcoding", "ready", "posting"], "queued"),           # 发表中不能回队列（防重复发）
        ([], "nonsense"),
    ],
)
def test_illegal_transitions_rejected(tmpdb, path, bad):
    tid, _ = _task(tmpdb)
    for s in path:
        db.set_task_state(tid, s)
    with pytest.raises(db.InvalidTransition):
        db.set_task_state(tid, bad)


def test_every_state_can_fail(tmpdb):
    for i, path in enumerate([[], ["uploading"], ["uploading", "transcoding"],
                              ["uploading", "transcoding", "ready"],
                              ["uploading", "transcoding", "ready", "posting"]]):
        tid, _ = _task(tmpdb, f"f{i}")
        for s in path:
            db.set_task_state(tid, s)
        db.set_task_state(tid, "failed", "x")
        assert db.get_task(tid)["state"] == "failed"


# ---------- 重试清零（缺陷 #7） ----------
def test_retry_resets_attempt_and_error(tmpdb):
    tid, _ = _task(tmpdb)
    db.bump_attempt(tid)
    db.bump_attempt(tid)
    db.set_task_state(tid, "failed", "找不到上传控件")
    db.reset_for_retry(tid)
    t = db.get_task(tid)
    assert (t["state"], t["error"], t["attempt"]) == ("queued", None, 0)


def test_retry_only_from_failed(tmpdb):
    tid, _ = _task(tmpdb)
    for s in ("uploading", "transcoding", "ready", "posting", "done"):
        db.set_task_state(tid, s)
    with pytest.raises(db.InvalidTransition):
        db.reset_for_retry(tid)


# ---------- 中断复位 ----------
def test_recover_interrupted(tmpdb):
    a, _ = _task(tmpdb, "a")
    b, _ = _task(tmpdb, "b")
    c, _ = _task(tmpdb, "c")
    db.set_task_state(a, "uploading")
    for s in ("uploading", "transcoding", "ready", "posting"):
        db.set_task_state(b, s)
    assert db.recover_interrupted() == 2
    assert db.get_task(a)["state"] == "failed"
    assert "结果未确认" in db.get_task(b)["error"]
    assert db.get_task(c)["state"] == "queued"  # 排队中的不动


# ---------- 定时（T6：平台定时 + 北京时间） ----------
def test_pending_tasks_includes_scheduled(tmpdb):
    """T6 起定时交给平台：有 publish_at 的任务也立刻取出去上传，不再按本机时钟等到点（缺陷 #9）。"""
    t_now, _ = _task(tmpdb, "n")
    t_sched, _ = _task(tmpdb, "f", publish_at="2099-01-01 08:00")
    ids = [t["id"] for t in db.pending_tasks()]
    assert t_now in ids and t_sched in ids


def test_beijing_now_ignores_pc_timezone():
    from app import schedule

    utc = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    diff = schedule.beijing_now() - utc
    assert abs(diff - datetime.timedelta(hours=8)) < datetime.timedelta(minutes=2)  # 本机 UTC-8 也是 +8


@pytest.mark.parametrize("text, ok", [
    ("2026-11-26 12:10", True),     # 正好 10 分钟后
    ("2026-11-26 12:09", False),    # 不足 10 分钟
    ("2026-11-26 11:00", False),    # 已过
    ("2026-12-26 23:59", True),     # 第 30 天最后一分钟（页面实测可选到 12-26）
    ("2026-12-27 00:00", False),    # 超过 30 天
])
def test_schedule_window(text, ok):
    from app import schedule

    now = datetime.datetime(2026, 11, 26, 12, 0)
    assert (schedule.check(schedule.parse(text), now) is None) == ok


def test_schedule_normalize_formats():
    from app import schedule

    now = datetime.datetime(2026, 11, 26, 12, 0)
    assert schedule.normalize("", now) == ""
    assert schedule.normalize("2026-11-27T09:05", now) == "2026-11-27 09:05"
    assert schedule.normalize("2026/11/27 9:05", now) == "2026-11-27 09:05"
    with pytest.raises(ValueError, match="格式不对"):
        schedule.normalize("明天早上", now)
    with pytest.raises(ValueError, match="30 天"):
        schedule.normalize("2027-01-30 09:00", now)


def test_run_task_rejects_stale_schedule_without_browser(tmpdb):
    """排队太久已过点的定时任务：不开浏览器直接失败，不会变成立即发表。"""
    import asyncio

    Path(tmpdb["tmp"] / "a.mp4").write_bytes(b"x")
    tid, _ = _task(tmpdb, "stale", publish_at="2020-01-01 08:00")
    r = asyncio.run(publisher.run_task(db.get_task(tid)))
    t = db.get_task(tid)
    assert r["ok"] is False and t["state"] == "failed" and "已过" in t["error"]
    assert t["attempt"] == 0  # 没有真正执行
    assert db.get_account(tmpdb["aid"])["status"] != "busy"


def test_run_time_schedule_lead_is_shorter():
    """T7：批量里后排的任务执行时只要求比现在晚 2 分钟（建任务时仍是 10 分钟）。"""
    from app import schedule

    now = datetime.datetime(2026, 11, 26, 12, 0)
    when = datetime.datetime(2026, 11, 26, 12, 5)
    assert schedule.check(when, now) is not None
    assert schedule.check(when, now, min_lead=schedule.RUN_MIN_LEAD_MIN) is None
    assert schedule.check(datetime.datetime(2026, 11, 26, 12, 1), now, min_lead=schedule.RUN_MIN_LEAD_MIN)


# ---------- T7 批量分发 ----------
from app import dispatch  # noqa: E402


def _pairs(planned):
    return [(p.account_id, p.asset_id, p.round) for p in planned]


def test_plan_all_interleaves_accounts():
    # 每个账号都发全部；按轮交错，同号的两条之间夹着别的账号
    assert _pairs(dispatch.plan("all", [10, 11], [1, 2])) == [(1, 10, 0), (2, 10, 0), (1, 11, 1), (2, 11, 1)]
    # 多对一 = 1 个账号多个素材；一对多 = 1 个素材多个账号
    assert _pairs(dispatch.plan("all", [10, 11, 12], [1])) == [(1, 10, 0), (1, 11, 1), (1, 12, 2)]
    assert _pairs(dispatch.plan("all", [10], [1, 2, 3])) == [(1, 10, 0), (2, 10, 0), (3, 10, 0)]


def test_plan_one_to_one_and_even():
    assert _pairs(dispatch.plan("one_to_one", [10, 11], [1, 2])) == [(1, 10, 0), (2, 11, 0)]
    with pytest.raises(ValueError, match="素材数 = 账号数"):
        dispatch.plan("one_to_one", [10, 11, 12], [1, 2])
    # 均分 5 个素材给 2 个账号：1 号 3 条、2 号 2 条，每个素材只出现一次
    out = _pairs(dispatch.plan("even", [10, 11, 12, 13, 14], [1, 2]))
    assert out == [(1, 10, 0), (2, 11, 0), (1, 12, 1), (2, 13, 1), (1, 14, 2)]
    assert sorted(a for _, a, _ in out) == [10, 11, 12, 13, 14]


def test_plan_rejects_bad_input_and_dedups():
    with pytest.raises(ValueError, match="素材"):
        dispatch.plan("all", [], [1])
    with pytest.raises(ValueError, match="账号"):
        dispatch.plan("all", [10], [])
    with pytest.raises(ValueError, match="未知"):
        dispatch.plan("random", [10], [1])
    assert _pairs(dispatch.plan("all", [10, 10], [1, 1])) == [(1, 10, 0)]


def test_check_gaps_defaults_and_floors():
    assert dispatch.check_gaps(None, None, None, 30, 120) == (30, 120, 600)
    assert dispatch.check_gaps(60, 90, 300, 30, 120) == (60, 90, 300)
    for bad in [(29, 60, 600), (60, 50, 600), (60, 90, 299)]:
        with pytest.raises(ValueError):
            dispatch.check_gaps(*bad, 30, 120)


def test_stagger_rounds_up_to_minutes():
    s = datetime.datetime(2026, 11, 27, 20, 0)
    assert dispatch.stagger(s, 0, 600) == s
    assert dispatch.stagger(s, 2, 600) == datetime.datetime(2026, 11, 27, 20, 20)
    assert dispatch.stagger(s, 1, 330) == datetime.datetime(2026, 11, 27, 20, 6)  # 5.5 分钟 → 6
    assert dispatch.stagger(None, 3, 600) is None


def test_render_descr():
    assert dispatch.render_descr("今天：{标题} #日常", "海边") == "今天：海边 #日常"
    assert dispatch.render_descr("", "x") == ""


def test_next_runnable_skips_account_in_same_gap():
    now = 10_000.0
    tasks = [
        {"id": 1, "account_id": 1, "last_post_ts": now - 100, "same_gap": 600},   # 1 号刚发过，还差 500 秒
        {"id": 2, "account_id": 2, "last_post_ts": None, "same_gap": 600},
    ]
    t, wait = dispatch.next_runnable(tasks, now)
    assert t["id"] == 2 and wait == 0
    t, wait = dispatch.next_runnable(tasks[:1], now)
    assert t is None and wait == pytest.approx(500)
    t, _ = dispatch.next_runnable(tasks[:1], now + 500)
    assert t["id"] == 1
    assert dispatch.next_runnable([], now) == (None, 0.0)
    # 没批次的老任务 same_gap 为空 → 用默认 10 分钟
    t, wait = dispatch.next_runnable([{"id": 3, "account_id": 1, "last_post_ts": now, "same_gap": None}], now)
    assert t is None and wait == pytest.approx(600)


def test_init_db_adds_t7_columns_to_old_db(tmp_path, monkeypatch):
    """老库（T6 及以前）没有 last_post_ts / batches / batch_id：启动时补齐，老数据不丢。"""
    import sqlite3

    for k, v in {"DATA": tmp_path, "DB_PATH": tmp_path / "old.db", "PROFILES": tmp_path / "p",
                 "ASSETS_DIR": tmp_path / "as", "DEBUG_DIR": tmp_path / "d", "LEGACY_DATA": tmp_path / "none"}.items():
        monkeypatch.setattr(config, k, v)
    old = sqlite3.connect(tmp_path / "old.db")
    old.executescript("""
        CREATE TABLE accounts(id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL DEFAULT 'sph',
          nickname TEXT NOT NULL, group_id INTEGER, proxy_id INTEGER, profile_dir TEXT NOT NULL,
          login_state TEXT NOT NULL DEFAULT 'unknown', last_check_at TEXT, status TEXT NOT NULL DEFAULT 'idle',
          note TEXT, created_at TEXT);
        CREATE TABLE tasks(id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER NOT NULL, asset_id INTEGER,
          title TEXT, descr TEXT, topics TEXT, location TEXT, cover TEXT, original INTEGER NOT NULL DEFAULT 0,
          publish_at TEXT, state TEXT NOT NULL DEFAULT 'queued', idem_key TEXT UNIQUE,
          attempt INTEGER NOT NULL DEFAULT 0, error TEXT, remote_id TEXT, created_at TEXT, updated_at TEXT);
        INSERT INTO accounts(nickname, profile_dir) VALUES('老号', 'x');
        INSERT INTO tasks(account_id, idem_key) VALUES(1, 'old');
    """)
    old.commit()
    old.close()
    db.init_db()
    assert db.q1("SELECT last_post_ts FROM accounts WHERE id=1") == {"last_post_ts": None}
    assert db.q1("SELECT batch_id, idem_key FROM tasks WHERE id=1") == {"batch_id": None, "idem_key": "old"}
    assert [t["id"] for t in db.pending_tasks()] == [1]
    db.init_db()  # 可重复执行


def _publish(**kw):
    import asyncio

    from app import server

    return asyncio.run(server.publish(server.PublishIn(**kw)))


def test_api_preview_creates_nothing_and_staggers(tmpdb):
    from app import schedule

    a2 = db.add_account("二号")
    (tmpdb["tmp"] / "b.mp4").write_bytes(b"x")
    s2 = db.add_asset(str(tmpdb["tmp"] / "b.mp4"), "video", 1, "cd" * 32, title="b")
    start = schedule.fmt(schedule.beijing_now() + datetime.timedelta(days=1))
    r = _publish(account_ids=[tmpdb["aid"], a2], asset_ids=[tmpdb["asset"], s2], mode="all",
                 same_gap=900, descr="{标题} 来了", publish_at=start, preview=True)
    assert r["preview"] is True and len(r["plan"]) == 4
    assert db.q("SELECT id FROM tasks") == [] and db.q("SELECT id FROM batches") == []
    later = schedule.fmt(schedule.parse(start) + datetime.timedelta(minutes=15))
    assert [(p["nickname"], p["title"], p["publish_at"]) for p in r["plan"]] == [
        ("测试号", "a", start), ("二号", "a", start), ("测试号", "b", later), ("二号", "b", later)]
    assert r["plan"][2]["descr"] == "b 来了" and "idem_key" not in r["plan"][0]

    # 正式建：一个批次、4 条任务；再提交一次全部命中去重，不留空批次
    r2 = _publish(account_ids=[tmpdb["aid"], a2], asset_ids=[tmpdb["asset"], s2], mode="all",
                  same_gap=900, descr="{标题} 来了", publish_at=start)
    assert len(r2["created"]) == 4 and r2["same_gap"] == 900
    rows = db.q("SELECT batch_id, publish_at, descr FROM tasks ORDER BY id")
    assert {x["batch_id"] for x in rows} == {r2["batch_id"]} and rows[3]["publish_at"] == later
    r3 = _publish(account_ids=[tmpdb["aid"], a2], asset_ids=[tmpdb["asset"], s2], mode="all", publish_at=start)
    assert r3["created"] == [] and len(r3["existing"]) == 4
    assert len(db.q("SELECT id FROM batches")) == 1
    pv = _publish(account_ids=[tmpdb["aid"]], asset_ids=[tmpdb["asset"]], preview=True)
    assert pv["plan"][0]["duplicate"] is True


def test_api_rejects_bad_batch(tmpdb):
    from fastapi import HTTPException

    from app import schedule

    with pytest.raises(HTTPException) as e:
        _publish(account_ids=[tmpdb["aid"]], asset_ids=[tmpdb["asset"], 999], mode="all")
    assert e.value.status_code == 404 and "素材 999" in e.value.detail
    with pytest.raises(HTTPException) as e:
        _publish(account_ids=[tmpdb["aid"]], asset_ids=[tmpdb["asset"]], gap_min=10)
    assert e.value.status_code == 400 and "30 秒" in e.value.detail
    # 顺延后超出 30 天：起点第 29 天，同号间隔 1 天 × 第 3 条 → 第 31 天
    for i in range(3):
        (tmpdb["tmp"] / f"{i}.mp4").write_bytes(b"x")
    ids = [db.add_asset(str(tmpdb["tmp"] / f"{i}.mp4"), "video", 1, f"{i:02d}" * 32, title=str(i)) for i in range(3)]
    start = schedule.fmt(schedule.beijing_now() + datetime.timedelta(days=29))
    with pytest.raises(HTTPException) as e:
        _publish(account_ids=[tmpdb["aid"]], asset_ids=ids, same_gap=86400, publish_at=start, preview=True)
    assert "超出" in e.value.detail
    assert db.q("SELECT id FROM tasks") == []
    # 旧接口：单个 asset_id 仍可用
    assert len(_publish(account_ids=[tmpdb["aid"]], asset_id=tmpdb["asset"])["created"]) == 1


def test_worker_loop_respects_gaps(tmpdb, monkeypatch):
    """模拟跑队列（不开浏览器）：顺序交错账号，同号间隔没到就先跑别的号，都没到就睡到最早那条。"""
    import asyncio

    a2 = db.add_account("二号")
    (tmpdb["tmp"] / "b.mp4").write_bytes(b"x")
    s2 = db.add_asset(str(tmpdb["tmp"] / "b.mp4"), "video", 1, "cd" * 32, title="b")
    r = _publish(account_ids=[tmpdb["aid"], a2], asset_ids=[tmpdb["asset"], s2], mode="all",
                 gap_min=30, gap_max=30, same_gap=300)
    assert len(r["created"]) == 4

    clock = {"t": 1_000_000.0}
    ran, sleeps = [], []

    async def fake_run(task, dry_run=False):
        ran.append((task["id"], task["account_id"], clock["t"]))
        for s in ("uploading", "transcoding", "ready", "posting"):
            db.set_task_state(task["id"], s)
        db.mark_account_posting(task["account_id"], clock["t"])
        clock["t"] += 60  # 每条执行 1 分钟
        db.set_task_state(task["id"], "done")
        return {"ok": True}

    async def fake_sleep(sec):
        sleeps.append(sec)
        clock["t"] += sec
        if not db.pending_tasks():
            raise asyncio.CancelledError

    monkeypatch.setattr(publisher, "run_task", fake_run)
    monkeypatch.setattr(publisher.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(publisher.time, "time", lambda: clock["t"])
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(publisher.worker_loop(poll_sec=5, max_idle_wait=30))

    assert [acc for _, acc, _ in ran] == [tmpdb["aid"], a2, tmpdb["aid"], a2]
    # 同一账号两次进入发表至少隔 300 秒；任意两条之间至少有 30 秒账号间隔
    for acc in (tmpdb["aid"], a2):
        ts = [t for _, a, t in ran if a == acc]
        assert ts[1] - ts[0] >= 300
    assert all(b[2] - a[2] >= 60 + 30 for a, b in zip(ran, ran[1:]))
    assert 30 in sleeps and max(sleeps) <= 30  # 账号间隔 30 秒；空等每次最多 30 秒再看一眼
    logs = " ".join(m["message"] for tid in r["created"] for m in db.list_logs(tid))
    assert "同号间隔未到" in logs and "账号间隔 30~30 秒" in logs


# ---------- T8 草稿 / 短标题 / 活动 ----------
@pytest.mark.parametrize("text, ok", [
    ("", True),                          # 不填
    ("这是正常的短标题", True),
    ("一二三四五 ", True),                # 实测：6 个字符（含空格）可过
    ("abcdef", True),                    # 实测：6 个英文字母可过
    ("abcdefghijklmnopq", True),         # 实测：17 个英文按半个算，没超 16
    ("Test 短标题 123 abc", True),        # 实测可过
    ("《书名》：多少％？+℃", True),       # 页面列出的允许符号
    ("短", False),                       # 实测「标题至少6个字」
    ("abcde", False),
    ("一二三四五六七八九十一二三四五六a", False),  # 实测「标题超过16字限制」
    ("测试短标题#话题@某人", False),       # 实测「标题包含特殊字符」
    ("测试短标题，带标点！", False),
    ("测试短标题😀表情", False),
])
def test_short_title_rules_match_page(text, ok):
    from app import postfields

    assert (postfields.check_short_title(text) is None) == ok


def test_draft_and_schedule_exclusive():
    from app import postfields

    assert postfields.check_draft(True, "2026-11-27 20:00")
    assert postfields.check_draft(True, "") is None
    assert postfields.check_draft(False, "2026-11-27 20:00") is None


def test_draft_idem_key_separate_from_publish():
    sha = "0123456789abcdef" * 4
    assert publisher.idem_key(1, sha, draft=True) == publisher.idem_key(1, sha) + ":draft"


def test_api_t8_fields(tmpdb):
    from fastapi import HTTPException

    from app import schedule

    r = _publish(account_ids=[tmpdb["aid"]], asset_ids=[tmpdb["asset"]], short_title="  这是正常的短标题 ",
                 collection="我的合集", activity="京房研究生 · 北京新房选房攻略", as_draft=True)
    t = db.get_task(r["created"][0])
    assert (t["short_title"], t["collection"], t["activity"], t["as_draft"]) == \
        ("这是正常的短标题", "我的合集", "京房研究生 · 北京新房选房攻略", 1)
    assert t["idem_key"].endswith(":draft")
    # 同素材当天正式发表不被草稿挡住
    r2 = _publish(account_ids=[tmpdb["aid"]], asset_ids=[tmpdb["asset"]])
    assert len(r2["created"]) == 1 and db.get_task(r2["created"][0])["as_draft"] == 0
    start = schedule.fmt(schedule.beijing_now() + datetime.timedelta(days=1))
    for kw, word in [(dict(as_draft=True, publish_at=start), "定时"), (dict(short_title="短"), "至少")]:
        with pytest.raises(HTTPException) as e:
            _publish(account_ids=[tmpdb["aid"]], asset_ids=[tmpdb["asset"]], preview=True, **kw)
        assert e.value.status_code == 400 and word in e.value.detail


def test_run_task_rejects_draft_with_schedule_without_browser(tmpdb):
    import asyncio

    Path(tmpdb["tmp"] / "a.mp4").write_bytes(b"x")
    from app import schedule

    tid, _ = _task(tmpdb, "dr", publish_at=schedule.fmt(schedule.beijing_now() + datetime.timedelta(days=1)))
    db.execute("UPDATE tasks SET as_draft=1 WHERE id=?", (tid,))
    r = asyncio.run(publisher.run_task(db.get_task(tid)))
    t = db.get_task(tid)
    assert r["ok"] is False and "草稿" in t["error"] and t["attempt"] == 0


def test_match_listed_checks_short_title_and_activity():
    task = {"descr": "d", "topics": "", "publish_at": "", "short_title": "这是正常的短标题", "activity": "某人 · 某活动"}
    item = {"objectId": "x", "createTime": 2000, "desc": {"description": "d", "media": [{"fileSize": "10"}],
            "shortTitle": [{"shortTitle": "这是正常的短标题"}], "event": {"eventName": "某活动"}}}
    m = publisher._match_listed([{"data": {"list": [item]}}], task, 10, 2000)
    assert m["mismatch"] == ""
    item["desc"]["shortTitle"] = [{"shortTitle": "别的"}]
    item["desc"]["event"] = {"eventName": ""}
    m = publisher._match_listed([{"data": {"list": [item]}}], task, 10, 2000)
    assert "短标题" in m["mismatch"] and "活动" in m["mismatch"]


# ---------- hash 稳定性 ----------
def test_file_sha256_stable_across_chunks(tmp_path):
    p = tmp_path / "v.bin"
    data = bytes(range(256)) * 9000  # 约 2.3MB，跨过 1MB 分块边界
    p.write_bytes(data)
    h = publisher.file_sha256(str(p))
    assert h == publisher.file_sha256(str(p)) == hashlib.sha256(data).hexdigest()


def test_parse_topics():
    assert publisher.parse_topics("#话题1 #话题2") == ["话题1", "话题2"]
    assert publisher.parse_topics("话题1，话题2、#话题3") == ["话题1", "话题2", "话题3"]
    assert publisher.parse_topics("") == []


# ---------- 发表后列表匹配（T3 实测结构） ----------
def test_match_listed_picks_our_post():
    click = 1_800_000_000
    def item(oid, size, ct, desc):
        return {"objectId": oid, "createTime": ct,
                "desc": {"description": desc, "media": [{"fileSize": str(size)}]}}
    data = [{"data": {"list": [
        item("old", 100, click - 3600, "旧作品 #测试"),        # 时间太早
        item("other", 999, click + 5, "别的 #测试"),           # 大小不同
        item("ours", 100, click + 3, "大o狗测试 #测试 "),
    ]}}]
    task = {"descr": "大o狗测试", "topics": "#测试"}
    m = publisher._match_listed(data, task, 100, click)
    assert m["objectId"] == "ours" and m["mismatch"] == ""
    assert publisher._match_listed(data, task, 12345, click) is None


def test_match_listed_checks_platform_schedule():
    """T6 实测：定时作品的 effectiveTime 是定时时刻；和任务的 publish_at（北京时间）对不上要报出入。"""
    click = 1795671950                      # 北京 2026-11-26 13:45:50
    item = {"objectId": "x", "createTime": click + 2, "effectiveTime": 1795786620,   # 北京 11-27 21:37:00
            "desc": {"description": "大o狗定时测试 #测试", "media": [{"fileSize": "64896"}]}}
    data = [{"data": {"list": [item]}}]
    ok = publisher._match_listed(data, {"descr": "大o狗定时测试", "topics": "#测试", "publish_at": "2026-11-27 21:37"}, 64896, click)
    assert ok["mismatch"] == "" and ok["effective"] == "2026-11-27 21:37" and ok["when"] == "11-26 13:45:52"
    bad = publisher._match_listed(data, {"descr": "大o狗定时测试", "topics": "#测试", "publish_at": "2026-11-27 21:38"}, 64896, click)
    assert "平台定时是 2026-11-27 21:37" in bad["mismatch"]


# ---------- Cookie 文件快速判定（T2） ----------
def test_reconcile_cookie_state(tmpdb):
    aid = tmpdb["aid"]
    db.set_account_state(aid, login_state="ok")
    assert session.reconcile_cookie_state() == [aid]
    assert db.get_account(aid)["login_state"] == "expired"

    prof = Path(db.get_account(aid)["profile_dir"]) / "Default" / "Network"
    prof.mkdir(parents=True)
    (prof / "Cookies").write_bytes(b"x")
    db.set_account_state(aid, login_state="ok")
    assert session.reconcile_cookie_state() == []
    assert db.get_account(aid)["login_state"] == "ok"


# ---------- T5 数据目录迁移 ----------
def _legacy(tmp_path):
    from app import migrate  # noqa: F401

    src = tmp_path / "old"
    prof = src / "profiles" / "sph_abc" / "Default" / "Network"
    prof.mkdir(parents=True)
    (prof / "Cookies").write_bytes(b"c")
    (src / "profiles" / "sph_abc" / "SingletonLock").write_bytes(b"")
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(src / "sph.db")) as c, c:
        c.executescript(config.SCHEMA_PATH.read_text(encoding="utf-8"))
        c.execute("INSERT INTO accounts(platform,nickname,profile_dir,login_state) VALUES('sph','老号',?, 'ok')",
                  (str(src / "profiles" / "sph_abc"),))
    return src


def test_migrate_legacy_copies_and_rewrites(tmp_path, monkeypatch):
    from app import migrate

    src, dst = _legacy(tmp_path), tmp_path / "appdata"
    monkeypatch.setattr(config, "LEGACY_DATA", src)
    monkeypatch.setattr(config, "DATA", dst)
    monkeypatch.setattr(config, "DB_PATH", dst / "sph.db")
    for k, sub in (("PROFILES", "profiles"), ("ASSETS_DIR", "assets"), ("DEBUG_DIR", "debug")):
        monkeypatch.setattr(config, k, dst / sub)
    db.init_db()  # 任何入口建库前自动迁
    acc = db.q1("SELECT * FROM accounts")
    assert acc["nickname"] == "老号" and acc["login_state"] == "ok"
    assert acc["profile_dir"] == str(dst / "profiles" / "sph_abc")
    assert session.cookie_file(acc["profile_dir"]) is not None
    assert not (dst / "profiles" / "sph_abc" / "SingletonLock").exists()  # Chrome 锁文件不带过去
    assert (src / "sph.db").exists()  # 旧目录保留
    assert migrate.migrate_legacy() is None  # 只迁一次


def test_migrate_failure_leaves_no_db(tmp_path, monkeypatch):
    from app import migrate

    src, dst = _legacy(tmp_path), tmp_path / "appdata"
    monkeypatch.setattr(config, "DB_PATH", dst / "sph.db")
    monkeypatch.setattr(migrate.shutil, "copytree", lambda *a, **k: (_ for _ in ()).throw(PermissionError("locked")))
    with pytest.raises(migrate.MigrationError):
        migrate.migrate_legacy(src, dst)
    assert not (dst / "sph.db").exists() and not (dst / "sph.db.migrating").exists()  # 下次启动还会重迁


def test_no_migration_when_db_redirected(tmpdb, monkeypatch):
    from app import migrate

    monkeypatch.setattr(config, "LEGACY_DATA", _legacy(tmpdb["tmp"]))
    assert migrate.needed() is False  # tmpdb 的 DB_PATH 不是 DATA/sph.db → 测试库不会被灌入真实数据


# ---------- 定位规范：代码里不许硬编码选择器 / 页面文案 ----------
def test_no_hardcoded_locators_in_app():
    bad = []
    # 1) 定位 API 直接收字面量；2) 长得像 CSS 的字面量（带连字符的 class、伪类、属性选择器）
    call = re.compile(r"""\b(locator|get_by_text|get_by_role|query_selector(_all)?|wait_for_selector)\(\s*[frbu]*["']""")
    css = re.compile(r"""["'][^"'\n]*(\.[a-z]+-[a-z][\w-]*|:has\(|:text-is\(|:has-text\(|\[(type|class|placeholder)[*^$]?=)[^"'\n]*["']""")
    for f in (ROOT / "app").glob("*.py"):
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if call.search(line) or css.search(line):
                bad.append(f"{f.name}:{n}: {line.strip()}")
    assert not bad, "选择器/文案必须来自 selectors.json：\n" + "\n".join(bad)


# ---------- T9：同名文件配对 / 多条描述轮换 / 批量暂停取消重发 ----------
from app import assetmeta  # noqa: E402


def test_sidecar_finds_same_name_text_and_cover(tmp_path):
    v = tmp_path / "1.mp4"
    v.write_bytes(b"x")
    (tmp_path / "1.TXT").write_bytes("第一条\r\n#好物 #日常".encode("gb18030"))  # 大小写、GBK 编码、CRLF 都认
    (tmp_path / "1.png").write_bytes(b"p")
    (tmp_path / "11.txt").write_text("别人的", encoding="utf-8")                 # 名字只是前缀相同，不算
    sc = assetmeta.find_sidecar(str(v))
    assert sc.descr == "第一条\n#好物 #日常" and Path(sc.descr_file).name == "1.TXT"
    assert Path(sc.cover_file).name == "1.png" and sc.notes == []
    # 没有同名文件
    (tmp_path / "2.mp4").write_bytes(b"x")
    assert assetmeta.find_sidecar(str(tmp_path / "2.mp4")).descr is None
    # 读不出的文件：返回原因，不抛
    (tmp_path / "3.mp4").write_bytes(b"x")
    (tmp_path / "3.txt").write_bytes(b"a" * (assetmeta.MAX_TEXT_BYTES + 1))
    sc3 = assetmeta.find_sidecar(str(tmp_path / "3.mp4"))
    assert sc3.descr is None and "太大" in sc3.notes[0]


@pytest.mark.parametrize("text, rest, topics", [
    ("今天出门 #日常 #好物分享 真好", "今天出门 真好", ["日常", "好物分享"]),
    ("学C#编程 ＃全角话题，结尾", "学C#编程 ，结尾", ["全角话题"]),
    ("#a #a #b", "", ["a", "b"]),
    ("没有话题", "没有话题", []),
])
def test_extract_topics(text, rest, topics):
    assert assetmeta.extract_topics(text) == (rest, topics)


def test_merge_topics_dedups():
    assert assetmeta.merge_topics("#日常 好物", ["好物", "新"]) == "#日常 #好物 #新"
    assert assetmeta.merge_topics("", []) == ""


def test_split_and_pick_variants():
    assert dispatch.split_variants("一\n---\n二\n  -----  \n\n三\n---\n") == ["一", "二", "三"]
    assert dispatch.split_variants("只有一条") == ["只有一条"] and dispatch.split_variants("") == [""]
    assert dispatch.pick_variants(5, 3, "order") == [0, 1, 2, 0, 1]
    assert dispatch.pick_variants(4, 1, "random", 7) == [0, 0, 0, 0]
    r1 = dispatch.pick_variants(7, 3, "random", 42)
    assert r1 == dispatch.pick_variants(7, 3, "random", 42)          # 同种子 → 预览和排队一致
    assert sorted(r1[:3]) == [0, 1, 2] and sorted(r1[3:6]) == [0, 1, 2]  # 每轮不重复
    with pytest.raises(ValueError):
        dispatch.pick_variants(2, 2, "bogus")


def test_api_t9_sidecar_variants_topics(tmpdb):
    from fastapi import HTTPException

    tmp = tmpdb["tmp"]
    (tmp / "a.txt").write_text("{标题} 的同名描述 #旅行", encoding="utf-8")
    (tmp / "a.jpg").write_bytes(b"j")
    (tmp / "b.mp4").write_bytes(b"x")
    s2 = db.add_asset(str(tmp / "b.mp4"), "video", 1, "cd" * 32, title="b")
    a2 = db.add_account("二号")
    kw = dict(account_ids=[tmpdb["aid"], a2], asset_ids=[tmpdb["asset"], s2], mode="all",
              descr="甲 #通用\n---\n乙", topics="#固定", use_sidecar=True, topics_from_descr=True, preview=True)
    r = _publish(**kw)
    rows = [(p["nickname"], p["title"], p["descr"], p["topics"], p["descr_src"]) for p in r["plan"]]
    assert rows == [
        ("测试号", "a", "a 的同名描述", "#固定 #旅行", "同名文本 a.txt"),
        ("二号", "a", "a 的同名描述", "#固定 #旅行", "同名文本 a.txt"),
        ("测试号", "b", "甲", "#固定 #通用", "第 1/2 条描述"),   # 按计划行号轮：第 3 行（下标 2）→ 2 % 2 = 第 1 条
        ("二号", "b", "乙", "#固定", "第 2/2 条描述"),
    ]
    # T12 起同名图片真的当封面用（原先只提示「封面还没做」）
    assert r["plan"][0]["cover"] == str(tmp / "a.jpg") and r["plan"][0]["cover_src"] == "同名图片 a.jpg"
    assert r["plan"][2]["cover"] == "" and r["plan"][2]["cover_src"] == "平台默认首帧"
    assert any("没找到同名文本" in n for n in r["plan"][2]["notes"])
    assert r["descr_variants"] == 2 and r["use_sidecar"] is True
    # 正式排队：任务里存的是逐条算好的描述 / 话题
    kw["preview"] = False
    created = _publish(**kw)["created"]
    assert [(t["descr"], t["topics"]) for t in (db.get_task(i) for i in created)][2:] == [("甲", "#固定 #通用"), ("乙", "#固定")]
    # 随机：同一个种子，预览和排队一样
    rk = dict(account_ids=[tmpdb["aid"]], asset_ids=[tmpdb["asset"], s2], descr="一\n---\n二\n---\n三",
              descr_pick="random", descr_seed=99, as_draft=True)
    pv = [p["descr"] for p in _publish(preview=True, **rk)["plan"]]
    made = [db.get_task(i)["descr"] for i in _publish(**rk)["created"]]
    assert pv == made and len(set(pv)) == 2
    # 短标题 {标题}：按素材替换后逐条校验
    with pytest.raises(HTTPException) as e:
        _publish(account_ids=[tmpdb["aid"]], asset_ids=[s2], short_title="{标题}", preview=True)
    assert e.value.status_code == 400 and e.value.detail.startswith("b：短标题至少")
    ok = _publish(account_ids=[tmpdb["aid"]], asset_ids=[s2], short_title="{标题} 的短标题哦", preview=True)
    assert ok["plan"][0]["short_title"] == "b 的短标题哦"
    # 描述超 1000 字
    (tmp / "b.txt").write_text("长" * 1001, encoding="utf-8")
    with pytest.raises(HTTPException) as e:
        _publish(account_ids=[tmpdb["aid"]], asset_ids=[s2], use_sidecar=True, preview=True)
    assert "1000" in e.value.detail and "b.txt" in e.value.detail


def test_bulk_pause_resume_cancel_resend(tmpdb):
    q1, _ = _task(tmpdb, "q1")
    q2, _ = _task(tmpdb, "q2")
    f1, _ = _task(tmpdb, "f1")
    f2, _ = _task(tmpdb, "f2")
    dn, _ = _task(tmpdb, "dn")
    for t in (q1, q2, f1, f2, dn):   # 每条用不同的视频，同一个视频的重复另有测试
        db.execute("UPDATE tasks SET asset_id=? WHERE id=?", (db.add_asset(f"C:/v{t}.mp4", "video", 1, f"{t:064d}"), t))
    db.set_task_state(f1, "failed", "找不到上传控件")
    db.execute("UPDATE tasks SET attempt=3 WHERE id=?", (f1,))
    db.set_task_state(f2, "failed", "结果未确认：可能已发出")
    for s in ("uploading", "transcoding", "ready", "posting", "done"):
        db.set_task_state(dn, s)

    r = db.bulk_task_action("pause", [q1, q2, f1, dn], running={q2})
    assert r["done"] == [q1] and {s["id"] for s in r["skipped"]} == {q2, f1, dn}
    assert "正在执行" in next(s["reason"] for s in r["skipped"] if s["id"] == q2)
    assert [t["id"] for t in db.pending_tasks()] == [q2]          # 暂停的不会被队列取

    assert db.bulk_task_action("resume", [q1])["done"] == [q1]
    assert db.bulk_task_action("cancel", [q1, f1, dn])["done"] == [q1, f1]
    r = db.bulk_task_action("resend", [q1, f1, f2, dn])
    assert r["done"] == [q1, f1]
    reasons = {s["id"]: s["reason"] for s in r["skipped"]}
    assert "未确认" in reasons[f2] and "已完成" in reasons[dn]     # 可能已发出的、已完成的都不重发
    assert db.get_task(f1)["state"] == "queued" and db.get_task(f1)["attempt"] == 0 and db.get_task(f1)["error"] is None
    assert any("批量重发" in x["message"] for x in db.list_logs(f1))
    with pytest.raises(ValueError):
        db.bulk_task_action("delete", [q1])


def test_api_bulk_uses_running_set(tmpdb, monkeypatch):
    import asyncio

    from fastapi import HTTPException

    from app import server

    tid, _ = _task(tmpdb, "r1")
    monkeypatch.setattr(publisher, "RUNNING", {tid})
    r = asyncio.run(server.tasks_bulk(server.BulkIn(action="pause", ids=[tid])))
    assert r["done"] == [] and "正在执行" in r["skipped"][0]["reason"]
    with pytest.raises(HTTPException):
        asyncio.run(server.tasks_bulk(server.BulkIn(action="pause", ids=[])))


def test_run_task_skips_paused_without_browser(tmpdb):
    import asyncio

    tid, _ = _task(tmpdb, "p1")
    db.bulk_task_action("pause", [tid])
    r = asyncio.run(publisher.run_task(db.get_task(tid)))
    assert r["skipped"] is True and db.get_task(tid)["state"] == "paused" and db.get_task(tid)["attempt"] == 0
    assert tid not in publisher.RUNNING


def test_failure_after_posting_marked_unconfirmed(tmpdb):
    tid, _ = _task(tmpdb, "u1")
    assert publisher._fail_text(tid, "网络断了") == "网络断了"
    for s in ("uploading", "transcoding", "ready", "posting"):
        db.set_task_state(tid, s)
    assert publisher._fail_text(tid, "网络断了").startswith(db.UNCONFIRMED_MARK)
    assert publisher._fail_text(tid, "结果未确认：xx") == "结果未确认：xx"


# ---------- T10：界面改版后 app.js 用到的 id 必须都在 index.html 里 ----------
def test_ui_ids_consistent():
    js = (ROOT / "web" / "app.js").read_text(encoding="utf-8")
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
    used = set(re.findall(r"""\$\(\s*["'`]#([A-Za-z][\w-]*)["'`]\s*\)""", js))
    used |= set(re.findall(r"""getElementById\(\s*["']([\w-]+)["']\s*\)""", js))
    defined = set(re.findall(r"""\bid="([\w-]+)\"""", html))
    defined |= set(re.findall(r"""\bid="([\w-]+)\"""", js))  # 模板里动态生成的（如详情卡的按钮）
    assert len(used) > 40  # 正则失效时别空跑通过
    assert sorted(used - defined) == []
    # 每个顶部导航模块、每个子页按钮都要有对应的区块
    for m in re.findall(r'class="nav-item[^"]*" data-mod="(\w+)"', html):
        assert f'id="mod-{m}"' in html
    for block in re.findall(r'<aside class="subnav" data-mod="(\w+)">(.*?)</aside>', html, re.S):
        for s in re.findall(r'data-sub="(\w+)"', block[1]):
            assert f'id="sub-{block[0]}-{s}"' in html

# ---------- T11：账号资料 / 编辑 / 代理 / 手动打开后台 ----------
@pytest.mark.parametrize("text,want", [("68", 68), ("1,234", 1234), ("1.2万", 12000), ("3w", 30000), ("10万+", 100000),
                                       ("", None), ("—", None)])
def test_parse_count(text, want):
    assert session.parse_count(text, session.SEL["profile"]["count_units"]) == want


def test_profile_keeps_old_values_when_missing(tmpdb):
    aid = tmpdb["aid"]
    assert sorted(db.set_account_profile(aid, {"sph_name": "甲", "sph_id": "sphX", "fans": 5, "works": 0})) == ["fans", "sph_id", "sph_name", "works"]
    got = db.set_account_profile(aid, {"sph_name": None, "sph_id": "", "fans": 9, "works": None, "avatar_url": None})
    a = db.get_account(aid)
    assert got == ["fans"] and a["sph_name"] == "甲" and a["sph_id"] == "sphX" and a["fans"] == 9 and a["works"] == 0
    assert a["profile_at"]
    assert db.set_account_profile(aid, {k: None for k in db.PROFILE_FIELDS}) == []


def test_profile_selectors_present():
    pf = session.SEL["profile"]
    for k in ("ready", "name", "id", "avatar", "works", "fans"):
        assert pf[k], k


def test_api_edit_account(tmpdb):
    import asyncio

    from fastapi import HTTPException

    from app import server

    aid = tmpdb["aid"]
    gid = db.add_group("组1")
    r = asyncio.run(server.edit_account(aid, server.AccountEditIn(note=" 备注A ", group_id=gid)))
    a = db.get_account(aid)
    assert r["changed"] == ["group_id", "note"] and a["note"] == "备注A" and a["group_id"] == gid
    asyncio.run(server.edit_account(aid, server.AccountEditIn(group_id=None)))  # 显式传 null = 未分组
    assert db.get_account(aid)["group_id"] is None and db.get_account(aid)["note"] == "备注A"
    for bad in (dict(nickname="  "), dict(note="x" * 201), dict(group_id=999), dict(proxy_id=999)):
        with pytest.raises(HTTPException):
            asyncio.run(server.edit_account(aid, server.AccountEditIn(**bad)))
    assert db.update_account(aid, {"profile_dir": "x", "login_state": "ok"}) == 0  # 白名单外的列不让改


def test_api_proxies(tmpdb):
    import asyncio

    from fastapi import HTTPException

    from app import server

    for bad in (dict(label="a", server="127.0.0.1:8080"), dict(label="", server="http://h:1"),
                dict(label="a", server="socks5://h:1080", username="u", password="p")):
        with pytest.raises(HTTPException):
            asyncio.run(server.add_proxy(server.ProxyIn(**bad)))
    pid = asyncio.run(server.add_proxy(server.ProxyIn(label="家", server="http://10.0.0.2:3128", username="u", password="secret")))["id"]
    asyncio.run(server.edit_account(tmpdb["aid"], server.AccountEditIn(proxy_id=pid)))
    st = asyncio.run(server.state())
    p = st["proxies"][0]
    assert p["has_password"] == 1 and p["used"] == 1 and "password" not in p and "secret" not in str(st["proxies"])
    assert session._proxy_args(db.get_account(tmpdb["aid"])) == {"server": "http://10.0.0.2:3128", "username": "u", "password": "secret"}
    asyncio.run(server.del_proxy(pid))
    assert db.get_account(tmpdb["aid"])["proxy_id"] is None  # 删代理后账号回直连


def test_manual_open_blocks_queue_and_login(tmpdb, monkeypatch):
    import asyncio

    from fastapi import HTTPException

    from app import server

    tid, _ = _task(tmpdb, "m1")
    monkeypatch.setattr(publisher, "MANUAL_OPEN", {tmpdb["aid"]})
    r = asyncio.run(publisher.run_task(db.get_task(tid)))
    assert r["skipped"] is True and db.get_task(tid)["state"] == "queued" and db.get_task(tid)["attempt"] == 0
    with pytest.raises(HTTPException) as e:
        asyncio.run(server.login_account(tmpdb["aid"]))
    assert e.value.status_code == 409
    assert server._account_occupied(tmpdb["aid"])


def test_mark_login_and_new_columns_on_old_db(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setattr(config, "DB_PATH", tmp_path / "old.db")
    with sqlite3.connect(tmp_path / "old.db") as c:  # 模拟 T10 之前的老库：accounts 没有 T11 的列
        c.execute("CREATE TABLE accounts (id INTEGER PRIMARY KEY, platform TEXT, nickname TEXT, group_id INTEGER, proxy_id INTEGER,"
                  " profile_dir TEXT, login_state TEXT, last_check_at TEXT, status TEXT, note TEXT, created_at TEXT)")
        c.execute("INSERT INTO accounts(id, nickname, profile_dir) VALUES(1, 'a', 'p')")
    with db.conn() as c:
        db._add_missing_columns(c)
    db.mark_login(1)
    a = db.get_account(1)
    assert a["login_at"] and a["sph_id"] is None and "fans" in a

# ---------- T12：按账号单独设置 / 封面 / 本地草稿箱 / 任务统计 ----------
def test_api_overrides_win_and_stray_rejected(tmpdb):
    from fastapi import HTTPException

    tmp = tmpdb["tmp"]
    (tmp / "a.txt").write_text("同名描述", encoding="utf-8")
    a2 = db.add_account("二号")
    kw = dict(account_ids=[tmpdb["aid"], a2], asset_ids=[tmpdb["asset"]], descr="通用 {标题}", topics="#通用",
              use_sidecar=True, overrides={a2: {"descr": "二号专用 {标题} #自带", "topics": "#二号"}},
              topics_from_descr=True, preview=True)
    r = _publish(**kw)
    p1, p2 = r["plan"]
    assert (p1["descr"], p1["topics"], p1["descr_src"]) == ("同名描述", "#通用", "同名文本 a.txt")
    assert (p2["descr"], p2["topics"], p2["descr_src"]) == ("二号专用 a", "#二号 #自带", "账号单独描述")
    assert any("被该账号的单独描述覆盖" in n for n in p2["notes"]) and r["overrides"] == 1
    # 只填了话题：描述照常走通用，话题用单独的
    r = _publish(**{**kw, "use_sidecar": False, "overrides": {a2: {"topics": "#只改话题"}}})
    assert (r["plan"][1]["descr"], r["plan"][1]["topics"]) == ("通用 a", "#只改话题")
    with pytest.raises(HTTPException) as e:  # 单独设置了却没选这个账号
        _publish(**{**kw, "account_ids": [tmpdb["aid"]]})
    assert e.value.status_code == 400 and "二号" in e.value.detail
    created = _publish(**{**kw, "preview": False})["created"]
    assert db.get_task(created[1])["descr"] == "二号专用 a"


def test_api_cover_choice_and_validation(tmpdb):
    from fastapi import HTTPException

    tmp = tmpdb["tmp"]
    common = tmp / "通用封面.png"
    common.write_bytes(b"p")
    base = dict(account_ids=[tmpdb["aid"]], asset_ids=[tmpdb["asset"]], preview=True)
    r = _publish(**base, cover=f'"{common}"')  # 资源管理器「复制为路径」带引号也认
    assert r["plan"][0]["cover"] == str(common) and r["plan"][0]["cover_src"] == "通用封面 通用封面.png"
    (tmp / "a.jpg").write_bytes(b"j")
    r = _publish(**base, cover=str(common), use_sidecar=True)  # 同名图片优先于通用封面
    assert r["plan"][0]["cover_src"] == "同名图片 a.jpg"
    (tmp / "a.jpg").unlink()
    (tmp / "a.webp").write_bytes(b"w")
    r = _publish(**base, use_sidecar=True)
    assert r["plan"][0]["cover"] == "" and any("不是 jpg/png" in n for n in r["plan"][0]["notes"])
    for bad in (str(tmp / "没有.jpg"), str(tmp / "a.webp")):
        with pytest.raises(HTTPException) as e:
            _publish(**base, cover=bad)
        assert e.value.status_code == 400


def test_run_task_fails_early_when_cover_missing(tmpdb):
    import asyncio

    tid, _ = _task(tmpdb, "c1", cover=str(tmpdb["tmp"] / "删掉了.jpg"))
    Path(db.q1("SELECT path FROM assets WHERE id=?", (tmpdb["asset"],))["path"]).write_bytes(b"v")  # 素材在，只有封面没了
    r = asyncio.run(publisher.run_task(db.get_task(tid)))
    t = db.get_task(tid)
    assert r["ok"] is False and t["state"] == "failed" and "封面图片不存在" in t["error"] and t["attempt"] == 0


def test_cover_selectors_present():
    for k in ("cover_preview_img", "cover_edit_btn", "cover_dialog", "cover_file_input", "cover_confirm", "cover_cancel"):
        assert publisher.P[k], k


def test_api_drafts(tmpdb):
    import asyncio

    from fastapi import HTTPException

    from app import server

    payload = {"account_ids": [1], "descr": "草稿描述", "overrides": {"1": {"descr": "x"}}}
    did = asyncio.run(server.save_draft(server.DraftIn(name=" 周末出游 ", payload=payload)))["id"]
    lst = asyncio.run(server.drafts())["drafts"]
    assert lst[0]["name"] == "周末出游" and lst[0]["payload"] == payload
    asyncio.run(server.save_draft(server.DraftIn(id=did, name="改名", payload={"descr": "新"})))
    lst = asyncio.run(server.drafts())["drafts"]
    assert len(lst) == 1 and lst[0]["name"] == "改名" and lst[0]["payload"] == {"descr": "新"}
    for bad in (server.DraftIn(name="  ", payload={}), server.DraftIn(id=999, name="a", payload={}),
                server.DraftIn(name="大", payload={"descr": "字" * 100_000})):
        with pytest.raises(HTTPException):
            asyncio.run(server.save_draft(bad))
    db.execute("UPDATE drafts SET payload='{坏了' WHERE id=?", (did,))
    assert asyncio.run(server.drafts())["drafts"][0]["broken"] is True
    assert asyncio.run(server.del_draft(did))["ok"] and asyncio.run(server.drafts())["drafts"] == []


def test_task_stats(tmpdb):
    t1, _ = _task(tmpdb, "s1")
    t2, _ = _task(tmpdb, "s2")
    t3, _ = _task(tmpdb, "s3")
    db.execute("UPDATE tasks SET state='done' WHERE id=?", (t1,))
    db.execute("UPDATE tasks SET state='failed', error='网络断了' WHERE id IN (?,?)", (t2, t3))
    db.add_account("没任务的号")
    s = db.task_stats(7)
    assert s["by_state"] == {"done": 1, "failed": 2}
    acc = {a["nickname"]: a for a in s["by_account"]}
    assert (acc["测试号"]["done"], acc["测试号"]["failed"], acc["测试号"]["total"]) == (1, 2, 3)
    assert acc["没任务的号"]["total"] == 0
    assert s["by_day"][-1]["done"] == 1 and s["by_day"][-1]["failed"] == 2
    assert s["top_errors"] == [{"error": "网络断了", "n": 2}]


# ---------- T13 作品管理 ----------
def _post(oid, created=1795608049, eff=None, views=0, disabled=False, short="", descr="描述 #测试"):
    """结构照 2026-11-26 实测的 post_list 条目（字段名、嵌套一致，值是造的）。"""
    it = {"objectId": oid, "exportId": oid, "createTime": created, "readCount": views, "likeCount": 2, "commentCount": "3",
          "forwardCount": 4, "favCount": 5, "followCount": 1, "visibleType": 1, "status": 1,
          "disableInfo": {"isDisabled": disabled},
          "desc": {"description": descr, "shortTitle": [{"shortTitle": short}],
                   "media": [{"coverUrl": "https://example.invalid/c.jpg", "thumbUrl": "t", "videoPlayLen": 5}]}}
    if eff:
        it["effectiveTime"] = eff
        it["handleStatus"] = 2
    return it


def _page_body(items, total=None, more=False, err=0):
    return {"errCode": err, "errMsg": "busy" if err else "", "data": {"list": items, "totalCount": len(items) if total is None else total,
                                                                         "continueFlag": more, "lastBuff": "x"}}


def test_works_parse_item():
    from app import works

    now = 1795689000
    p = works.parse_item(_post("export/a", views="12", short="短标题"), now=now)
    assert p["object_id"] == "export/a" and p["state"] == "published" and p["views"] == 12 and p["comments"] == 3
    assert p["created_at"] == "2026-11-25 20:00" and p["publish_at"] == p["created_at"]  # 北京时间，和后台页面显示一致
    assert p["short_title"] == "短标题" and p["duration"] == 5 and p["cover_url"].endswith("c.jpg")
    s = works.parse_item(_post("export/b", created=1795671952, eff=1795786620), now=now)
    assert s["state"] == "scheduled" and s["publish_at"] == "2026-11-27 21:37"
    assert works.parse_item(_post("export/b", eff=now - 60), now=now)["state"] == "published"  # 定时时间已过 = 已发
    assert works.parse_item(_post("export/c", disabled=True), now=now)["state"] == "disabled"
    assert works.parse_item({"desc": {}}) is None and works.parse_item("坏") is None
    bare = works.parse_item({"objectId": "x"})  # 字段全缺也不抛
    assert bare["views"] == 0 and bare["descr"] == "" and bare["created_at"] is None


def test_works_parse_page_errors():
    from app import works

    items, total, more = works.parse_page(_page_body([_post("a")], total=7, more=True))
    assert len(items) == 1 and total == 7 and more is True
    for bad in ([], {"errCode": 0, "data": {}}, {"errCode": 0}):
        with pytest.raises(works.SyncError, match="格式变了"):
            works.parse_page(bad)
    with pytest.raises(works.SyncError, match="busy"):
        works.parse_page(_page_body([], err=-1))


def test_save_works_upsert_gone_and_query(tmpdb):
    from app import works

    aid = tmpdb["aid"]
    rows = [works.parse_item(_post(f"o{i}", created=1795608049 + i * 60, views=v, descr=d))
            for i, (v, d) in enumerate([(10, "春天 #旅行"), (50, "夜景"), (5, "美食")])]
    r = db.save_works(aid, rows, total=3, complete=True)
    assert r == {"fetched": 3, "new": 3, "gone": 0}
    # 第二次：o1 播放涨了，o2 不在了（完整同步 → 标已没有）
    rows2 = [dict(rows[0]), dict(rows[1], views=80)]
    assert db.save_works(aid, rows2, total=2, complete=True) == {"fetched": 2, "new": 0, "gone": 1}
    got = {w["object_id"]: w for w in db.list_works(aid, include_gone=True)}
    assert got["o1"]["views"] == 80 and got["o2"]["gone"] == 1 and got["o0"]["gone"] == 0
    # 只同步到一部分：不能据此标删除
    assert db.save_works(aid, [rows[0]], total=2, complete=False, note="翻不了页")["gone"] == 0
    assert db.list_works(aid, include_gone=True, state="gone")[0]["object_id"] == "o2"
    assert db.q1("SELECT complete, note, fetched FROM works_sync WHERE account_id=?", (aid,)) == {"complete": 0, "note": "翻不了页", "fetched": 1}
    # 重新出现 → 清掉 gone
    db.save_works(aid, rows, total=3, complete=True)
    assert all(w["gone"] == 0 for w in db.list_works(aid, include_gone=True))
    # 查询：关键字 / 排序 / 状态；排序 key 不在白名单回落到时间
    assert [w["object_id"] for w in db.list_works(aid, sort="views")] == ["o1", "o0", "o2"]
    assert [w["object_id"] for w in db.list_works(aid, sort="'; DROP TABLE works; --")] == ["o2", "o1", "o0"]
    assert [w["object_id"] for w in db.list_works(aid, keyword="旅行")] == ["o0"]
    assert db.list_works(aid, state="scheduled") == []
    st = {a["nickname"]: a for a in db.works_stats()}
    assert st["测试号"]["n"] == 3 and st["测试号"]["views"] == 65 and st["测试号"]["complete"] == 1  # 最后一次同步写回了 50
    other = db.add_account("没同步的号")
    assert st.get("没同步的号") is None and {a["id"] for a in db.works_stats()} >= {aid, other}
    db.del_account(aid)  # 删账号连带删作品
    assert db.q1("SELECT COUNT(*) n FROM works")["n"] == 0 and db.q1("SELECT COUNT(*) n FROM works_sync")["n"] == 0


class _FakeResp:
    def __init__(self, url, req, body):
        self.url = url
        self.request = type("R", (), {"post_data": req})()
        self._body = body

    async def json(self):
        return self._body


class _FakeLoc:
    async def count(self):
        return 0


class _FakeWorksPage:
    """假的列表页：goto 时页面「自己」发第一页（外加一条图文列表响应，应被忽略），滚到底时发下一页。"""

    def __init__(self, pages, login=False, silent=False):
        import json as _json

        self._json = _json
        self.pages, self.login, self.silent = pages, login, silent
        self.handlers, self.url, self.sent = [], "about:blank", 0
        self.mouse = type("M", (), {"wheel": self._wheel})()

    def on(self, ev, fn):
        self.handlers.append(fn)

    def remove_listener(self, ev, fn):
        self.handlers.remove(fn)

    def _emit(self, kind, body):
        req = self._json.dumps({"pageSize": 20, "currentPage": self.sent + 1, "userpageType": kind})
        for h in list(self.handlers):
            h(_FakeResp("https://channels.weixin.qq.com/micro/content/cgi-bin/mmfinderassistant-bin/post/post_list?_aid=1", req, body))

    async def goto(self, url, **_kw):
        self.url = "https://channels.weixin.qq.com/login.html" if self.login else url
        if not self.login and not self.silent:
            self._emit(10, _page_body([_post("tuwen")]))  # 图文列表，不该算进来
            self._emit(11, self.pages[0])
            self.sent = 1

    async def _wheel(self, _x, _y):
        if self.sent < len(self.pages):
            self._emit(11, self.pages[self.sent])
            self.sent += 1

    async def wait_for_timeout(self, _ms):
        return None

    def locator(self, _css):
        return type("L", (), {"first": _FakeLoc()})()


def test_read_works_paging_and_failures(monkeypatch):
    import asyncio

    from app import works

    pages = [_page_body([_post("a"), _post("b")], total=3, more=True), _page_body([_post("c")], total=3, more=False)]
    r = asyncio.run(works.read_works(_FakeWorksPage(pages)))
    assert sorted(x["object_id"] for x in r["rows"]) == ["a", "b", "c"] and r["complete"] is True and r["total"] == 3
    # 还有下一页但滚动、翻页按钮都没反应 → 已读的保留，complete=False，写明原因
    r = asyncio.run(works.read_works(_FakeWorksPage(pages[:1])))
    assert len(r["rows"]) == 2 and r["complete"] is False and "翻不了页" in r["note"]
    # 被跳到登录页
    with pytest.raises(works.NeedLogin):
        asyncio.run(works.read_works(_FakeWorksPage(pages, login=True)))
    # 页面没发列表请求（改版 / 断网）→ 超时报错，提示校准
    monkeypatch.setattr(works, "FIRST_WAIT_SEC", 0.05)

    async def _ok(_page):
        return session.OK

    monkeypatch.setattr(session, "login_status", _ok)
    with pytest.raises(works.SyncError, match="selectors.json"):
        asyncio.run(works.read_works(_FakeWorksPage(pages, silent=True)))
    # 平台返回错误
    with pytest.raises(works.SyncError, match="busy"):
        asyncio.run(works.read_works(_FakeWorksPage([_page_body([], err=1)])))


def test_api_works_guards(tmpdb):
    import asyncio

    from fastapi import HTTPException

    from app import server

    aid = tmpdb["aid"]
    with pytest.raises(HTTPException) as e:
        asyncio.run(server.sync_works(999))
    assert e.value.status_code == 404
    with pytest.raises(HTTPException) as e:  # 未登录
        asyncio.run(server.sync_works(aid))
    assert e.value.status_code == 400
    db.set_account_state(aid, login_state="ok")
    other = db.add_account("别的号")
    server._works_jobs[other] = "reading"  # 另一个号正在同步 → 不同时开两个浏览器
    try:
        with pytest.raises(HTTPException) as e:
            asyncio.run(server.sync_works(aid))
        assert e.value.status_code == 409
        assert server._account_occupied(other) and not server._account_occupied(aid)
        server._works_jobs[aid] = "已读 3 / 3"  # 本号正在同步 → 直接返回进度
        assert asyncio.run(server.sync_works(aid))["state"] == "已读 3 / 3"
    finally:
        server._works_jobs.clear()
    publisher.MANUAL_OPEN.add(aid)
    try:
        with pytest.raises(HTTPException) as e:
            asyncio.run(server.sync_works(aid))
        assert e.value.status_code == 409
    finally:
        publisher.MANUAL_OPEN.discard(aid)
    with pytest.raises(HTTPException) as e:
        asyncio.run(server.list_works(account_id=aid, state="随便"))
    assert e.value.status_code == 400
    r = asyncio.run(server.list_works(account_id=aid))
    assert r["works"] == [] and r["summary"]["count"] == 0 and r["sync"] is None


def test_works_selectors_present():
    w = session.SEL["works"]
    for k in ("list_url", "api_path", "page_type_key", "video_page_type", "pager_next"):
        assert w.get(k), k
    assert w["list_url"].startswith("https://channels.weixin.qq.com/")

# ---------- T14 数据统计 ----------
def test_snapshot_from_profile_and_works(tmpdb):
    from app import works

    aid = tmpdb["aid"]
    db.set_account_profile(aid, {"fans": 68, "works": 35})
    rows = db.q("SELECT * FROM account_daily WHERE account_id=?", (aid,))
    assert len(rows) == 1 and rows[0]["fans"] == 68 and rows[0]["works"] == 35
    assert rows[0]["views"] is None and rows[0]["synced"] is None  # 没同步过作品 ≠ 0
    assert rows[0]["day"] == db.bj_today().isoformat()
    db.save_works(aid, [works.parse_item(_post("a", views=10)), works.parse_item(_post("b", views=5))], 2, True)
    db.set_account_profile(aid, {"fans": 70})  # 同一天再读到 → 覆盖，不新增行
    rows = db.q("SELECT * FROM account_daily WHERE account_id=?", (aid,))
    assert len(rows) == 1 and (rows[0]["fans"], rows[0]["views"], rows[0]["synced"], rows[0]["likes"]) == (70, 15, 2, 4)
    db.set_account_profile(aid, {"sph_name": "只改名字"})  # 没有数字变化不写快照（也不报错）
    assert db.q1("SELECT COUNT(*) n FROM account_daily")["n"] == 1


def _snap(aid, day, **vals):
    cols = ", ".join(vals)
    db.execute(f"INSERT INTO account_daily(account_id, day, {cols}) VALUES(?, ?, {', '.join('?' for _ in vals)})",
               (aid, day, *vals.values()))


def test_daily_overview_delta_and_carry_forward(tmpdb):
    a1 = tmpdb["aid"]
    a2 = db.add_account("第二个号")
    db.add_account("没数据的号")
    t = db.bj_today()
    d = lambda n: (t - datetime.timedelta(days=n)).isoformat()  # noqa: E731
    _snap(a1, d(3), fans=60, views=100)
    _snap(a1, d(1), fans=68, views=130)
    _snap(a2, d(2), fans=10, views=None)
    o = db.daily_overview(7)
    assert o["days"][-1] == t.isoformat() and len(o["days"]) == 7
    acc = {a["nickname"]: a for a in o["accounts"]}
    x = acc["测试号"]
    assert (x["day"], x["prev_day"], x["fans"], x["delta"]["fans"], x["delta"]["views"]) == (d(1), d(3), 68, 8, 30)
    assert acc["第二个号"]["delta"]["fans"] is None and acc["没数据的号"]["day"] is None
    fans = dict(zip(o["days"], o["series"]["fans"]))
    assert fans[d(4)] is None          # 所有账号都还没数据
    assert fans[d(3)] == 60            # 只有 a1
    assert fans[d(2)] == 70            # a1 沿用 d(3) 的 60 + a2 的 10
    assert fans[d(1)] == 78 and fans[t.isoformat()] == 78  # 今天没快照 → 沿用
    cnt = dict(zip(o["days"], o["counted"]["fans"]))
    assert (cnt[d(4)], cnt[d(3)], cnt[d(2)]) == (0, 1, 2)  # 合计里的账号数，界面据此提示「跳变不是增长」
    views = dict(zip(o["days"], o["series"]["views"]))
    assert views[d(2)] == 100          # a2 的播放是 NULL（没同步过作品），不算 0 也不算进去
    assert o["totals"]["fans"] == 78 and o["totals_delta"]["fans"] == 8 and o["totals"]["views"] == 130
    one = db.daily_overview(7, a2)
    assert one["totals"]["fans"] == 10 and one["series"]["fans"][-1] == 10 and one["totals"]["views"] is None


def test_backfill_snapshots(tmpdb):
    aid = tmpdb["aid"]
    db.add_account("从没读过资料")
    db.execute("UPDATE accounts SET fans=5 WHERE id=?", (aid,))  # 老版本读到过资料，但没有快照
    assert db.backfill_snapshots() == 1
    assert db.backfill_snapshots() == 0  # 可重复执行
    assert db.q1("SELECT fans FROM account_daily WHERE account_id=?", (aid,))["fans"] == 5


def test_sync_all_sequential_and_skips(tmpdb, monkeypatch):
    import asyncio

    from fastapi import HTTPException

    from app import server, works

    a1 = tmpdb["aid"]
    a2 = db.add_account("号二")
    db.add_account("未登录的号")
    for a in (a1, a2):
        db.set_account_state(a, login_state="ok")
    order = []

    async def fake_sync(acc, report=None):
        order.append(acc["id"])
        assert not any(server._works_running(i) for i in (a1, a2) if i != acc["id"])  # 一次只开一个
        if acc["id"] == a2:
            raise works.SyncError("登录已失效，请先在账号管理里重新扫码")
        return {"fetched": 3, "new": 3, "gone": 0, "total": 3, "complete": True, "note": ""}

    monkeypatch.setattr(works, "sync_account", fake_sync)
    monkeypatch.setattr(server, "SYNC_ALL_GAP", (0, 0))
    server._works_jobs.clear()

    async def main():
        r = await server.sync_all()
        assert r["state"]["total"] == 2  # 只算已登录的
        with pytest.raises(HTTPException) as e:  # 全部同步进行中，单个同步要等
            await server.sync_works(a1)
        assert e.value.status_code == 409
        await server._sync_all
        return server._sync_all_state

    try:
        st = asyncio.run(main())
        assert order == [a1, a2] and st["done"] == 2 and st["finished_at"]
        assert [x["ok"] for x in st["results"]] == [True, False] and "登录已失效" in st["results"][1]["result"]
        assert server._works_jobs[a1].startswith("ok") and server._works_jobs[a2].startswith("error")
    finally:
        server._works_jobs.clear()
        server._sync_all = None
    db.set_account_state(a1, login_state="expired")
    db.set_account_state(a2, login_state="expired")
    with pytest.raises(HTTPException) as e:
        asyncio.run(server.sync_all())
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        asyncio.run(server.stats_overview(account_id=999))
    assert e.value.status_code == 404
    assert asyncio.run(server.stats_overview(days=1000))["days"].__len__() == 90  # 天数夹在 7~90


def test_sync_all_stop(tmpdb, monkeypatch):
    import asyncio

    from app import server, works

    aid = tmpdb["aid"]
    db.set_account_state(aid, login_state="ok")

    async def slow(acc, report=None):
        await asyncio.sleep(30)

    monkeypatch.setattr(works, "sync_account", slow)

    async def main():
        await server.sync_all()
        await asyncio.sleep(0.05)
        r = await server.sync_all_stop()
        return r, server._works_jobs.get(aid)

    try:
        r, job = asyncio.run(main())
        assert r["ok"] and job == "error: 已停止" and server._sync_all_state.get("stopped")
    finally:
        server._works_jobs.clear()
        server._sync_all = None


# ---------- T15 数据监控 / 提醒 / 设置 ----------
@pytest.fixture()
def keepcfg(monkeypatch):
    """settings.apply() 会改 config 模块，测试完还原。"""
    for k in ("MIN_GAP_SEC", "MAX_GAP_SEC", "KEEPALIVE_HOURS", "LOGIN_TTL_HOURS"):
        monkeypatch.setattr(config, k, getattr(config, k))


def test_settings_validate_and_apply(tmpdb, keepcfg):
    from app import settings

    s = settings.get_all()
    assert s["min_gap"] == config.MIN_GAP_SEC and s["monitor_on"] is False and s["webhooks"] == []
    # 越界 / 非数字 / 上下限颠倒 / 未知键：一项都不存
    errs = settings.save({"monitor_min": 5, "fresh_min": "abc", "min_gap": 200, "max_gap": 100, "eval": 1, "hot_rate": 50})
    assert len(errs) == 4 and any("监控间隔下限" in e for e in errs) and any("不能大于" in e for e in errs)
    assert db.get_settings() == {}
    assert settings.save({"min_gap": 40, "max_gap": 90, "keepalive_hours": 0, "monitor_on": 1, "monitor_min": 45}) == []
    assert (config.MIN_GAP_SEC, config.MAX_GAP_SEC, config.KEEPALIVE_HOURS) == (40, 90, 0.0)
    s = settings.get_all()
    assert s["monitor_on"] is True and s["monitor_min"] == 45 and s["monitor_max"] == 60  # 没改的仍是默认
    assert settings.save({"monitor_max": 40}) and settings.get_all()["monitor_max"] == 60  # 下限 45 > 上限 40 → 拒


@pytest.mark.parametrize("hook, ok", [
    ({"kind": "wecom", "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x"}, True),
    ({"kind": "feishu", "url": "https://open.feishu.cn/open-apis/bot/v2/hook/abc", "secret": "s"}, True),
    ({"kind": "dingtalk", "url": "https://oapi.dingtalk.com/robot/send?access_token=t", "secret": "SEC1"}, True),
    ({"kind": "wecom", "url": "http://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x"}, False),   # 不是 https
    ({"kind": "feishu", "url": "https://open.feishu.cn.evil.com/open-apis/bot/v2/hook/a"}, False),  # 域名不对
    ({"kind": "dingtalk", "url": "https://oapi.dingtalk.com/other"}, False),                     # 路径不对
    ({"kind": "wecom", "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x", "secret": "s"}, False),
    ({"kind": "slack", "url": "https://hooks.slack.com/x"}, False),
])
def test_check_webhook(hook, ok):
    from app import settings

    h, err = settings.check_webhook(hook)
    assert (h is not None) == ok and bool(err) != ok


def test_webhook_secret_kept_and_hidden(tmpdb, keepcfg):
    from app import settings

    url = "https://oapi.dingtalk.com/robot/send?access_token=t"
    assert settings.save({"webhooks": [{"kind": "dingtalk", "url": url, "secret": "SEC1", "name": "运营群"}]}) == []
    pub = settings.public()["webhooks"][0]
    assert pub["secret"] == "" and pub["has_secret"] is True  # 界面拿不到密钥
    assert settings.save({"webhooks": [{"kind": "dingtalk", "url": url, "secret": "", "keep_secret": True, "name": "改名"}]}) == []
    got = settings.get_all()["webhooks"][0]
    assert got.pop("id") and got.pop("on") is True and got == {"kind": "dingtalk", "url": url, "secret": "SEC1", "name": "改名"}
    many = [{"kind": "wecom", "url": f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={i}"} for i in range(11)]
    assert settings.save({"webhooks": many})  # 最多 10 个


def test_build_request_and_sign():
    import base64
    import hashlib
    import hmac
    import urllib.parse

    from app import notify

    now = 1795608049.123
    url, body = notify.build_request({"kind": "wecom", "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=k"}, "你好", now)
    assert body == {"msgtype": "text", "text": {"content": "【大o狗分发版】你好"}} and url.endswith("key=k")
    url, body = notify.build_request({"kind": "dingtalk", "url": "https://oapi.dingtalk.com/robot/send?access_token=t", "secret": "SEC"}, "x", now)
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    ts = "1795608049123"
    want = base64.b64encode(hmac.new(b"SEC", f"{ts}\nSEC".encode(), hashlib.sha256).digest()).decode()
    assert qs["timestamp"] == [ts] and qs["sign"] == [want] and qs["access_token"] == ["t"]
    url, body = notify.build_request({"kind": "feishu", "url": "https://open.feishu.cn/open-apis/bot/v2/hook/a", "secret": "S"}, "x", now)
    want = base64.b64encode(hmac.new(b"1795608049\nS", b"", hashlib.sha256).digest()).decode()
    assert body["msg_type"] == "text" and body["timestamp"] == "1795608049" and body["sign"] == want
    assert "sign" not in notify.build_request({"kind": "feishu", "url": "u"}, "x", now)[1]  # 没开加签不带


@pytest.mark.parametrize("kind, status, raw, ok", [
    ("wecom", 200, b'{"errcode":0,"errmsg":"ok"}', True),
    ("wecom", 200, b'{"errcode":93000,"errmsg":"invalid webhook url"}', False),
    ("feishu", 200, b'{"code":0,"msg":"success"}', True),
    ("feishu", 200, b'{"code":19021,"msg":"sign match fail"}', False),
    ("feishu", 200, b'{"StatusCode":0}', True),
    ("dingtalk", 200, b'{"errcode":310000,"errmsg":"keywords not in content"}', False),
    ("dingtalk", 502, b"", False),
    ("dingtalk", 200, b"<html>", False),
])
def test_parse_reply(kind, status, raw, ok):
    from app import notify

    assert (notify.parse_reply(kind, status, raw) == "") == ok


def test_dispatch_channels_and_failures(tmpdb):
    import asyncio
    import urllib.error

    from app import notify, settings

    sent, toasts = [], []

    def poster(url, body):
        sent.append((url, body))
        if "bad" in url:
            raise urllib.error.URLError("timed out")
        return 200, b'{"errcode":0}'

    async def toaster(t, b):
        toasts.append(t)
        return ""

    s = {**settings.defaults(), "webhooks": [
        {"kind": "wecom", "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=ok", "name": "运营群"},
        {"kind": "wecom", "url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=bad"},
        {"kind": "wecom", "url": "https://evil.example.com/cgi-bin/webhook/send"},  # 手改数据库的坏地址 → 不发
    ]}
    ev = {"kind": "offline", "title": "账号掉线：A", "body": "要重扫"}
    note = asyncio.run(notify.dispatch(ev, s, poster=poster, toaster=toaster))
    assert toasts == ["账号掉线：A"] and len(sent) == 2
    assert "Windows 通知 ✓" in note and "运营群 ✓" in note and "企业微信群机器人 ✗ 超时" in note and note.count("✗") == 2
    assert asyncio.run(notify.dispatch(ev, {**s, "notify_offline": False}, poster=poster, toaster=toaster)) == "这类提醒已关闭"
    s2 = {**settings.defaults(), "toast_on": False}
    assert "没有开启" in asyncio.run(notify.dispatch(ev, s2, poster=poster, toaster=toaster))


def test_notify_loop_marks_sent(tmpdb, monkeypatch):
    import asyncio

    from app import notify

    db.add_event("hot", "播放上涨", "x")

    async def fake(ev, s=None, **kw):
        return "Windows 通知 ✓"

    monkeypatch.setattr(notify, "dispatch", fake)

    async def main():
        t = asyncio.create_task(notify.notify_loop(tick=0.01))
        await asyncio.sleep(0.1)
        t.cancel()

    asyncio.run(main())
    e = db.list_events()[0]
    assert e["sent"] == 1 and e["sent_note"] == "Windows 通知 ✓"


def test_toast_script_escapes():
    from app import notify

    s = notify.toast_script("A<b>&'c", "x")
    assert "A&lt;b&gt;&amp;''c" in s and "<b>" not in s  # ' 在 PowerShell 单引号串里写成 ''
    assert 'template="ToastGeneric"' in s  # 属性用双引号，不受 ' 转义影响（第一版这里坏了，实机验证发现）
    raw = ('#< CLIXML\r\n<Objs><Obj S="progress"></Obj><S S="Error">Exception calling "Show"_x000D__x000A_</S>'
           '<S S="Error">At line:1_x000D__x000A_</S></Objs>').encode()
    assert notify.ps_error(raw) == 'Exception calling "Show"'


def test_offline_and_failed_events(tmpdb):
    aid = tmpdb["aid"]
    db.set_account_state(aid, login_state="expired")  # unknown → expired：没登录过，不算掉线
    assert db.list_events() == []
    db.set_account_state(aid, login_state="ok")
    db.set_account_state(aid, login_state="expired")
    db.set_account_state(aid, login_state="expired")  # 已经 expired 再写不重复
    ev = db.list_events()
    assert len(ev) == 1 and ev[0]["kind"] == "offline" and "测试号" in ev[0]["title"]
    tid, _ = _task(tmpdb, "f1")
    db.set_task_state(tid, "failed", error="上传超时")
    db.set_task_state(tid, "failed", error="上传超时")
    t2, _ = _task(tmpdb, "f2")
    db.set_task_state(t2, "failed", error="演练：到发表按钮为止")
    f = [e for e in db.list_events() if e["kind"] == "task_failed"]
    assert len(f) == 1 and "a.mp4" in f[0]["title"] and f[0]["body"] == "上传超时"


def test_work_flows_rate(tmpdb, monkeypatch):
    from app import works

    aid = tmpdb["aid"]
    clock = [1_800_000_000]
    monkeypatch.setattr(db._time, "time", lambda: clock[0])
    db.save_works(aid, [works.parse_item(_post("a", views=100)), works.parse_item(_post("b", views=7))], 2, True)
    f = {w["object_id"]: w for w in db.work_flows(aid)}
    assert f["a"]["rate"] is None and f["a"]["samples"] == 1  # 一次采样算不出
    clock[0] += 120
    db.save_works(aid, [works.parse_item(_post("a", views=110))], 2, False)  # 隔 2 分钟：太近，不算
    assert db.work_flows(aid)[0]["rate"] is None or {w["object_id"]: w for w in db.work_flows(aid)}["a"]["rate"] is None
    clock[0] += 1800
    db.save_works(aid, [works.parse_item(_post("a", views=400))], 2, False)
    a = {w["object_id"]: w for w in db.work_flows(aid)}["a"]
    assert (a["gain"], a["gain_minutes"], a["rate"]) == (290, 30, 580.0)  # 跟「最近一次 ≥5 分钟前」的采样（110）比
    clock[0] += 8 * 86400
    db.save_works(aid, [works.parse_item(_post("a", views=500))], 2, False)
    assert db.q1("SELECT COUNT(*) n FROM work_samples WHERE object_id='a'")["n"] == 1  # 7 天前的清掉


def test_monitor_due_and_fresh(tmpdb, monkeypatch):
    from app import monitor, schedule, settings

    monitor._last.clear(); monitor._factor.clear()
    a1, a2 = tmpdb["aid"], db.add_account("号二")
    s = {**settings.defaults(), "monitor_min": 30, "monitor_max": 60, "fresh_hours": 2, "fresh_min": 10, "fresh_max": 15}
    now = 1_800_000_000.0
    assert monitor.pick_due([a1, a2], s, now) in (a1, a2)  # 都没同步过 → 马上
    monkeypatch.setattr(monitor.random, "random", lambda: 0.5)
    monitor.mark_tried(a1, now); monitor.mark_tried(a2, now)
    assert monitor.due_at(a1, s, now) == (now + 45 * 60, False)
    assert monitor.pick_due([a1, a2], s, now + 44 * 60) is None
    # a2 有刚发的作品 → 新作品频率 10~15 分钟
    pub = schedule.fmt(datetime.datetime.fromtimestamp(now - 3600, schedule.BJ))
    db.execute("INSERT INTO works(account_id, object_id, publish_at, state) VALUES(?,?,?,'published')", (a2, "n1", pub))
    assert monitor.due_at(a2, s, now) == (now + 12.5 * 60, True)
    assert monitor.pick_due([a1, a2], s, now + 13 * 60) == a2
    assert monitor.due_at(a2, s, now + 3 * 3600)[1] is False  # 过了 2 小时恢复正常频率
    assert monitor.due_at(a2, {**s, "fresh_hours": 0}, now)[1] is False
    monitor._last.clear(); monitor._factor.clear()


def test_monitor_rules_dedupe(tmpdb, monkeypatch):
    from app import monitor, schedule, settings, works

    aid = tmpdb["aid"]
    clock = [1_800_000_000]
    monkeypatch.setattr(db._time, "time", lambda: clock[0])
    old = int(clock[0] - 5 * 3600)  # 5 小时前发的
    db.save_works(aid, [works.parse_item(_post("hot", created=old, views=100)), works.parse_item(_post("cold", created=old, views=3))], 2, True)
    clock[0] += 3600
    db.save_works(aid, [works.parse_item(_post("hot", created=old, views=1100)), works.parse_item(_post("cold", created=old, views=4))], 2, True)
    s = {**settings.defaults(), "hot_rate": 500, "cold_hours": 2, "cold_views": 50}
    made = monitor.check_rules(aid, s, clock[0])
    kinds = sorted(e["kind"] for e in db.list_events())
    assert len(made) == 2 and kinds == ["cold", "hot"]
    assert monitor.check_rules(aid, s, clock[0] + 600) == []  # 同一天 / 同一作品不重复
    hot = [e for e in db.list_events() if e["kind"] == "hot"][0]
    assert "+1000" in hot["body"] and "1000 / 小时" in hot["body"]
    assert monitor.check_rules(aid, {**s, "hot_rate": 0, "cold_views": 0}, clock[0] + 86400 * 2) == []  # 0 = 不提醒


def test_monitor_tick_skips_and_runs(tmpdb, monkeypatch):
    import asyncio

    from app import monitor, server, settings, works

    monitor._last.clear(); monitor._factor.clear()
    a1, a2 = tmpdb["aid"], db.add_account("号二")
    for a in (a1, a2):
        db.set_account_state(a, login_state="ok")
    calls = []

    async def fake_sync(acc, report=None):
        calls.append(acc["id"])
        if acc["id"] == a2:
            db.set_account_state(a2, login_state="expired")  # 同步时发现掉线
            raise works.NeedLogin("登录已失效")
        return {"fetched": 0, "new": 0, "gone": 0, "total": 0, "complete": True, "note": ""}

    async def nosleep(_):
        return None

    monkeypatch.setattr(works, "sync_account", fake_sync)
    s = {**settings.defaults(), "monitor_on": True}
    server._works_jobs.clear()
    try:
        monkeypatch.setattr(publisher, "RUNNING", {999})
        assert asyncio.run(server._monitor_tick(s, sleep=nosleep)) is None and calls == []  # 队列在发 → 让路
        monkeypatch.setattr(publisher, "RUNNING", set())
        publisher.MANUAL_OPEN.add(a1)
        got = asyncio.run(server._monitor_tick(s, sleep=nosleep))
        assert got == a2 and calls == [a2]  # a1 后台窗口开着 → 跳过；a2 掉线
        publisher.MANUAL_OPEN.discard(a1)
        assert server._works_jobs[a2].startswith("error") and any(e["kind"] == "offline" for e in db.list_events())
        assert asyncio.run(server._monitor_tick(s, sleep=nosleep)) == a1
        assert asyncio.run(server._monitor_tick(s, sleep=nosleep)) is None  # 都刚刷过，没到点
        st = asyncio.run(server.monitor_status())
        assert st["on"] is False  # 状态接口读的是存的设置（这里没存）
        assert {r["id"]: r["next_in_min"] for r in st["accounts"]}[a2] is None  # 掉线的不排下一次
    finally:
        publisher.MANUAL_OPEN.discard(a1)
        server._works_jobs.clear()
        monitor._last.clear(); monitor._factor.clear()


def test_api_t15_guards(tmpdb, keepcfg):
    import asyncio

    from fastapi import HTTPException

    from app import server

    with pytest.raises(HTTPException) as e:
        asyncio.run(server.put_settings({"monitor_min": 1}))
    assert e.value.status_code == 400 and "30" in e.value.detail
    assert asyncio.run(server.put_settings({"monitor_on": True}))["settings"]["monitor_on"] is True
    with pytest.raises(HTTPException) as e:
        asyncio.run(server.monitor_flows(sort="eval"))
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        asyncio.run(server.events_read(server.ReadIn()))
    assert e.value.status_code == 400
    db.add_event("hot", "a"); db.add_event("cold", "b")
    assert asyncio.run(server.state())["unread"] == 2
    asyncio.run(server.events_read(server.ReadIn(all=True)))
    assert asyncio.run(server.state())["unread"] == 0
    asyncio.run(server.put_settings({"toast_on": False}))
    with pytest.raises(HTTPException) as e:  # 没有可测试的渠道
        asyncio.run(server.notify_test())
    assert e.value.status_code == 400
    g = asyncio.run(server.get_settings())
    assert g["ranges"]["monitor_min"][0] == 30 and g["max_webhooks"] == 10


# ---------- T16 发表后追加首条评论 ----------
class _CReq:
    def __init__(self, url, post_data, method="POST"):
        self.url, self.post_data, self.method = url, post_data, method


class _CResp:
    def __init__(self, url, body):
        self.url, self._body = url, body
        self.request = _CReq(url, "{}")

    async def json(self):
        return self._body


class _CLoc:
    def __init__(self, page, css, idx=0):
        self.p, self.css, self.idx = page, css, idx

    @property
    def first(self):
        return _CLoc(self.p, self.css, 0)

    def nth(self, i):
        return _CLoc(self.p, self.css, i)

    def _kind(self):
        from app import comment

        C = comment.C
        if self.css in C["feed_item"]:
            return "feed"
        if self.css in C["write_btn"]:
            return "write"
        if self.css in C["input"]:
            return "input"
        if self.css in C["submit_btn"]:
            return "submit"
        return "other"

    async def count(self):
        p, k = self.p, self._kind()
        return {"feed": len(p.visible()), "write": int(p.has_write and p.selected is not None),
                "input": int(p.editor), "submit": int(p.editor)}.get(k, 0)

    async def wait_for(self, state="visible", timeout=0):
        from playwright.async_api import Error as PlaywrightError

        if not await self.count():
            raise PlaywrightError(f"Timeout {timeout}ms waiting for {self.css}")

    async def click(self, timeout=0):
        import asyncio
        import json as _json

        p, k = self.p, self._kind()
        if k == "feed":
            p.selected = p.visible()[self.idx]
            for h in list(p.handlers["request"]):
                h(_CReq("https://channels.weixin.qq.com/micro/interaction/cgi-bin/mmfinderassistant-bin/comment/comment_list",
                        _json.dumps({"lastBuff": "", "exportId": p.selected})))
        elif k == "write":
            p.editor = True
        elif k == "submit":
            p.submits += 1
            if p.reply is not None:
                for h in list(p.handlers["response"]):
                    await asyncio.ensure_future(h(_CResp(
                        "https://channels.weixin.qq.com/micro/interaction/cgi-bin/mmfinderassistant-bin/comment/create_comment", p.reply)))
            if p.echo:
                p.posted.append(p.value)

    async def fill(self, v):
        self.p.value = "" if self.p.fill_broken else v

    async def input_value(self):
        return self.p.value

    async def get_attribute(self, name):
        return "tag-wrap primary" + (" disabled" if self.p.disabled else "")


class _FakeCommentPage:
    """假的评论管理页：goto 第 appear_after+1 次起列表里才有 feeds；点作品页面「自己」发 comment_list（带 exportId）；
    点「评论」回 reply（None = 没有回包），echo=True 时评论出现在列表里。"""

    def __init__(self, feeds, appear_after=0, login=False, reply=None, echo=False, has_write=True,
                 disabled=False, fill_broken=False, net_err=False):
        self.feeds, self.appear_after, self.login, self.reply, self.echo = feeds, appear_after, login, reply, echo
        self.has_write, self.disabled, self.fill_broken, self.net_err = has_write, disabled, fill_broken, net_err
        self.handlers = {"request": [], "response": []}
        self.url, self.gotos, self.selected, self.editor, self.value, self.submits, self.posted = "about:blank", 0, None, False, "", 0, []

    def visible(self):
        return self.feeds if self.gotos > self.appear_after else []

    def on(self, ev, fn):
        self.handlers[ev].append(fn)

    def remove_listener(self, ev, fn):
        self.handlers[ev].remove(fn)

    async def goto(self, url, **_kw):
        from playwright.async_api import Error as PlaywrightError

        if self.net_err:
            raise PlaywrightError("net::ERR_INTERNET_DISCONNECTED at https://channels.weixin.qq.com/")
        self.gotos += 1
        self.selected, self.editor = None, False
        self.url = "https://channels.weixin.qq.com/login.html" if self.login else url

    async def wait_for_timeout(self, _ms):
        import asyncio

        await asyncio.sleep(0)

    def locator(self, css):
        return _CLoc(self, css)

    def get_by_text(self, t, exact=False):
        n = sum(1 for x in self.posted if t in x)

        class _T:
            async def count(self_inner):
                return n
        return _T()


@pytest.fixture()
def fastcomment(monkeypatch):
    from app import comment

    monkeypatch.setattr(comment, "CLICK_WAIT_SEC", 1)
    monkeypatch.setattr(comment, "REFRESH_SEC", 0)
    monkeypatch.setattr(comment, "SUBMIT_WAIT_SEC", 1)
    orig = comment._feeds
    monkeypatch.setattr(comment, "_feeds", lambda page, wait_ms=0: orig(page, 0))  # 假页面不用真等列表
    return comment


def test_comment_check_text_and_export():
    from app import comment

    assert comment.check_text("") == "" and comment.check_text("  好看 ") == ""
    assert "超过" in comment.check_text("字" * (comment.C["max_len"] + 1))
    assert comment.export_of('{"exportId":"export/abc","lastBuff":""}') == "export/abc"
    assert comment.export_of("not json") == "" and comment.export_of(None) == ""


def test_comment_create_api_only_by_path(monkeypatch):
    from app import comment

    base = "https://channels.weixin.qq.com/micro/interaction/cgi-bin/mmfinderassistant-bin/"
    trap = "https://channels.weixin.qq.com/cgi-bin/mmfinderassistant-bin/helper/helper_mmdata?_pageUrl=https%3A//channels.weixin.qq.com/platform/interaction/comment"
    assert comment._is_create(base + "comment/create_comment?_rid=1")
    assert not comment._is_create(trap)                     # 实测踩到的坑：query 里带页面地址
    assert not comment._is_create(base + "comment/comment_list")
    monkeypatch.setitem(comment.C, "create_api", "")       # 接口名未知时的后备规则也只看路径
    assert comment._is_create(base + "comment/create_comment")
    assert not comment._is_create(trap) and not comment._is_create(base + "comment/update_feed_comment")


def test_comment_selectors_present():
    c = session.SEL["comment"]
    for k in ("list_url", "menu_path", "feed_item", "list_api", "export_key", "write_btn", "input", "submit_btn", "max_len"):
        assert c.get(k), k
    assert c["list_url"].startswith("https://channels.weixin.qq.com/")


def test_find_feed_by_export_id(fastcomment):
    import asyncio

    comment = fastcomment
    page = _FakeCommentPage(["export/a", "export/b", "export/c"])
    assert asyncio.run(comment.find_feed(page, "export/b", wait_sec=5)) == 1
    assert page.selected == "export/b" and page.handlers == {"request": [], "response": []}  # 监听已撤
    with pytest.raises(comment.CommentError) as e:  # 标题再像也不认，只认 exportId
        asyncio.run(comment.find_feed(_FakeCommentPage(["export/a"]), "export/zzz", wait_sec=0))
    assert "没找到这条作品" in str(e.value)
    late = _FakeCommentPage(["export/new", "export/a"], appear_after=2)  # 刚发的作品过一会儿才出现在列表里
    msgs = []
    assert asyncio.run(comment.find_feed(late, "export/new", wait_sec=10, say=msgs.append)) == 0
    assert late.gotos == 3 and any("刷新再找" in m for m in msgs)


def test_find_feed_login_and_network(fastcomment):
    import asyncio

    comment = fastcomment
    with pytest.raises(comment.NeedLogin):
        asyncio.run(comment.find_feed(_FakeCommentPage(["export/a"], login=True), "export/a", wait_sec=5))
    with pytest.raises(comment.CommentError) as e:
        asyncio.run(comment.find_feed(_FakeCommentPage(["export/a"], net_err=True), "export/a", wait_sec=5))
    assert "打不开评论管理页" in str(e.value)


@pytest.mark.parametrize("kw, ok, words", [
    ({"reply": {"errCode": 0}}, True, "errCode=0"),
    ({"reply": None, "echo": True}, True, "已出现这条"),
    ({"reply": {"errCode": 300001, "errMsg": "comment too frequent"}}, False, "平台拒绝了这条评论"),
    ({"reply": None}, False, "结果未确认"),
    ({"has_write": False}, False, "找不到「写评论」"),
    ({"disabled": True}, False, "一直是灰的"),
    ({"fill_broken": True}, False, "没填进去"),
])
def test_write_comment_paths(fastcomment, kw, ok, words):
    import asyncio

    comment = fastcomment
    page = _FakeCommentPage(["export/a"], **kw)

    async def go():
        await comment.find_feed(page, "export/a", wait_sec=5)
        return await comment.write(page, "大o狗评论测试")

    if ok:
        assert words in asyncio.run(go())
        assert page.submits == 1
    else:
        with pytest.raises(comment.CommentError) as e:
            asyncio.run(go())
        assert words in str(e.value)
        # 内容没填进去 / 按钮灰的 / 找不到写评论 → 一定没点提交
        if words in ("找不到「写评论」", "一直是灰的", "没填进去"):
            assert page.submits == 0


def _done_task(env, key, comment="来看看 {标题}", remote="export/a", **kw):
    tid, _ = _task(env, key, comment=comment, **kw)
    db.execute("UPDATE tasks SET state='done', remote_id=? WHERE id=?", (remote, tid))
    return db.get_task(tid)


def test_run_for_task_states_and_events(tmpdb, fastcomment):
    import asyncio

    comment = fastcomment
    t = _done_task(tmpdb, "c1", comment="第一条评论")
    page = _FakeCommentPage(["export/x", "export/a"], reply={"errCode": 0})
    assert asyncio.run(comment.run_for_task(page, t)) is True
    t = db.get_task(t["id"])
    assert (t["state"], t["comment_state"], t["comment_error"]) == ("done", "done", None)
    assert page.submits == 1 and page.value == "第一条评论" and db.list_events() == []
    logs = " ".join(x["message"] for x in db.q("SELECT message FROM task_logs WHERE task_id=?", (t["id"],)))
    assert "列表第 2 条" in logs and "评论成功" in logs

    t2 = _done_task(tmpdb, "c2", comment="x", remote="export/a")  # 平台报错：任务仍是 done，只有评论失败 + 提醒
    assert asyncio.run(comment.run_for_task(_FakeCommentPage(["export/a"], reply={"errCode": 1, "errMsg": "bad"}), t2)) is False
    t2 = db.get_task(t2["id"])
    assert t2["state"] == "done" and t2["comment_state"] == "failed" and "errCode=1" in t2["comment_error"]
    ev = [e for e in db.list_events() if e["kind"] == "comment_failed"]
    assert len(ev) == 1 and "补发评论" in ev[0]["body"]

    t3 = _done_task(tmpdb, "c3", comment="x", remote=None)  # 没核对到作品 ID：不开页面
    page3 = _FakeCommentPage(["export/a"])
    assert asyncio.run(comment.run_for_task(page3, t3)) is False
    assert page3.gotos == 0 and "没核对到作品 ID" in db.get_task(t3["id"])["comment_error"]

    t4 = _done_task(tmpdb, "c4", comment="x")  # 评论时掉登录 → 账号标 expired
    db.set_account_state(tmpdb["aid"], login_state="ok")
    assert asyncio.run(comment.run_for_task(_FakeCommentPage(["export/a"], login=True), t4)) is False
    assert db.get_account(tmpdb["aid"])["login_state"] == "expired"


def test_comment_after_post_scheduled_and_crash(tmpdb, monkeypatch):
    import asyncio

    from app import comment, publisher

    t = _done_task(tmpdb, "s1", comment="x", publish_at="2026-12-01 20:00")
    asyncio.run(publisher._comment_after_post(None, t, t["id"]))
    assert db.get_task(t["id"])["comment_state"] == "waiting"

    async def boom(page, task, wait_sec=120):
        raise TimeoutError("意外")

    monkeypatch.setattr(comment, "run_for_task", boom)
    t2 = _done_task(tmpdb, "s2", comment="x")
    asyncio.run(publisher._comment_after_post(None, t2, t2["id"]))  # 评论出任何异常都不能把已发表的任务改成失败
    t2 = db.get_task(t2["id"])
    assert t2["state"] == "done" and t2["comment_state"] == "failed" and "TimeoutError" in t2["comment_error"]


def test_publish_plan_comment(tmpdb):
    from fastapi import HTTPException

    from app import schedule

    a2 = db.add_account("二号")
    r = _publish(account_ids=[tmpdb["aid"], a2], asset_ids=[tmpdb["asset"]], comment="{标题} 的幕后",
                 overrides={a2: {"comment": "二号自己的评论"}}, preview=True)
    assert [p["comment"] for p in r["plan"]] == ["a 的幕后", "二号自己的评论"] and r["comments"] == 2 and r["overrides"] == 1
    with pytest.raises(HTTPException) as e:
        _publish(account_ids=[tmpdb["aid"]], asset_ids=[tmpdb["asset"]], comment="x", as_draft=True, preview=True)
    assert e.value.status_code == 400 and "草稿" in e.value.detail
    with pytest.raises(HTTPException) as e:
        _publish(account_ids=[tmpdb["aid"]], asset_ids=[tmpdb["asset"]], comment="字" * 501, preview=True)
    assert e.value.status_code == 400 and "超过" in e.value.detail
    start = schedule.fmt(schedule.beijing_now() + datetime.timedelta(days=1))
    r = _publish(account_ids=[tmpdb["aid"]], asset_ids=[tmpdb["asset"]], comment="x", publish_at=start, preview=True)
    assert any("补发评论" in n for n in r["plan"][0]["notes"])
    r = _publish(account_ids=[tmpdb["aid"]], asset_ids=[tmpdb["asset"]], comment="  正式评论  ")
    t = db.get_task(r["created"][0])
    assert t["comment"] == "正式评论" and t["comment_state"] is None
    r = _publish(account_ids=[a2], asset_ids=[tmpdb["asset"]])  # 不填评论 → NULL
    assert db.get_task(r["created"][0])["comment"] is None


def test_api_comment_again_guards(tmpdb, monkeypatch):
    import asyncio

    from fastapi import HTTPException

    from app import comment, server

    aid = tmpdb["aid"]

    def code(tid):
        with pytest.raises(HTTPException) as e:
            asyncio.run(server.comment_again(tid))
        return e.value.status_code

    assert code(999) == 404
    q, _ = _task(tmpdb, "g1", comment="x")
    assert code(q) == 400                                  # 还没发表
    assert code(_done_task(tmpdb, "g2", comment="")["id"]) == 400   # 没填评论
    done = _done_task(tmpdb, "g3")
    db.set_comment_state(done["id"], "done")
    assert code(done["id"]) == 409                         # 已经评论过
    future = schedule_str = None
    from app import schedule

    schedule_str = schedule.fmt(schedule.beijing_now() + datetime.timedelta(hours=3))
    future = _done_task(tmpdb, "g4", publish_at=schedule_str)
    assert code(future["id"]) == 400                       # 定时还没到点
    t = _done_task(tmpdb, "g5")
    assert code(t["id"]) == 400                            # 账号未登录
    db.set_account_state(aid, login_state="ok")
    publisher.MANUAL_OPEN.add(aid)
    try:
        assert code(t["id"]) == 409                        # 后台窗口开着
    finally:
        publisher.MANUAL_OPEN.discard(aid)
    seen = {}

    async def fake_later(task, account):
        seen["occupied"] = server._account_occupied(account["id"])
        db.set_comment_state(task["id"], "done")
        return True

    monkeypatch.setattr(comment, "comment_later", fake_later)

    async def main():
        r = await server.comment_again(t["id"])
        again = await server.comment_again(t["id"])  # 进行中再点 → 直接返回进度
        await asyncio.sleep(0.05)
        return r, again

    r, again = asyncio.run(main())
    assert r["state"] == "running" and again["state"] == "running"
    assert seen["occupied"] is True and not server._comment_accounts  # 跑的时候占着账号，结束释放
    assert db.get_task(t["id"])["comment_state"] == "done"
