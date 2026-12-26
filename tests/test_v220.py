"""0.22.0：抖音私密作品不算进合计；点赞评论也看涨势；队列做完自动停；四个平台自动同步。"""
import asyncio
import time

import pytest

from app import db, monitor, publisher, server, session, settings, works
from test_core import tmpdb  # noqa: F401


def row(oid, vis=1, **n):
    return works._row(oid, publish_at="2026-12-01 10:00", visible_type=vis, **n)


@pytest.fixture
def clean():
    def wipe():
        for d in (monitor._last, monitor._factor, monitor._fails, server._works_jobs, server._works_auto):
            d.clear()
        server._worker = server._auto = None
    wipe()
    yield
    wipe()


def test_hidden_works_never_counted(tmpdb, clean):  # noqa: F811
    a = db.add_account("dy", platform="douyin")
    db.save_works(a, [row("p", views=100, likes=2, comments=1), row("h", 101, likes=32014, comments=1039)], 2, True)
    r = asyncio.run(server.list_works(account_id=a))
    assert r["summary"] == {"count": 1, "hidden": 1, "views": 100, "likes": 2, "comments": 1, "forwards": 0, "favs": 0}
    assert len(r["works"]) == 2                                              # 列表里还在，只是不算数
    by_likes = asyncio.run(server.list_works(account_id=a, sort="likes"))["works"]
    assert [w["object_id"] for w in by_likes] == ["p", "h"]                  # 按点赞排时不会排到最前
    assert [w["object_id"] for w in asyncio.run(server.list_works(account_id=a, state="hidden"))["works"]] == ["h"]
    st = next(x for x in db.works_stats() if x["id"] == a)
    assert (st["n"], st["hidden"], st["likes"]) == (1, 1, 2)
    d = next(x for x in db.daily_overview(3)["accounts"] if x["id"] == a)
    assert (d["synced"], d["likes"], d["comments"]) == (1, 2, 1)
    assert [w["object_id"] for w in db.work_flows(a)] == ["p"]
    acc = next(x for x in db.list_accounts() if x["id"] == a)
    assert (acc["synced_n"], acc["hidden_n"]) == (2, 1)


def test_old_wrong_totals_are_dropped_once(tmpdb):  # noqa: F811
    a = db.add_account("dy", platform="douyin")
    db.save_works(a, [row("p", likes=2), row("h", 101, likes=999)], 2, True)
    db.execute("INSERT INTO account_daily(account_id, day, fans, likes) VALUES(?, '2026-01-01', 5, 1001)", (a,))
    db.fix_hidden_snapshots()
    old = db.q1("SELECT * FROM account_daily WHERE account_id=? AND day='2026-01-01'", (a,))
    assert old["likes"] is None and old["fans"] == 5
    assert db.q1("SELECT likes FROM account_daily WHERE account_id=? AND day=?", (a, db.bj_today().isoformat()))["likes"] == 2
    db.execute("UPDATE account_daily SET likes=7 WHERE day='2026-01-01'")
    db.fix_hidden_snapshots()
    assert db.q1("SELECT likes FROM account_daily WHERE day='2026-01-01'")["likes"] == 7


def test_likes_and_comments_growth(tmpdb, monkeypatch):  # noqa: F811
    a, clock = db.add_account("ks", platform="kuaishou"), [1_800_000_000]
    monkeypatch.setattr(db._time, "time", lambda: clock[0])
    db.save_works(a, [row("x", views=10, likes=1, comments=0), row("y", views=5, likes=5)], 2, True)
    clock[0] += 1800
    db.save_works(a, [row("x", views=30, likes=4, comments=2), row("y", views=5, likes=4)], 2, True)
    r = asyncio.run(server.monitor_flows(account_id=a, sort="likes"))
    x = r["works"][0]
    assert x["object_id"] == "x" and x["gains"] == {"views": 20, "likes": 3, "comments": 2, "forwards": 0} and x["rates"]["likes"] == 6.0
    assert r["total"]["likes"] == {"now": 8, "gain": 2} and r["total"]["comments"] == {"now": 2, "gain": 2}
    assert r["total"]["forwards"] == {"now": None, "gain": None}             # 快手不给转发数，不能显示 0
    s = {**settings.defaults(), "hot_likes": 3, "hot_comments": 1}
    assert len(monitor.check_rules(a, s, clock[0])) == 2 and monitor.check_rules(a, s, clock[0]) == []
    assert monitor.check_rules(a, settings.defaults(), clock[0]) == []


def test_other_platforms_are_read_less_often(tmpdb, clean, monkeypatch):  # noqa: F811
    s, now = settings.defaults(), 1_800_000_000.0
    d = db.add_account("dy", platform="douyin")
    monkeypatch.setattr(monitor.random, "random", lambda: 0.0)
    for i in (tmpdb["aid"], d):
        monitor.mark_tried(i, now)
    assert monitor.due_at(tmpdb["aid"], s, now)[0] == now + 30 * 60 and monitor.due_at(d, s, now)[0] == now + 60 * 60
    monitor.mark_result(d, False); monitor.mark_result(d, False); monitor.mark_result(d, False)
    assert monitor.due_at(d, s, now)[0] == now + 4 * 60 * 60                 # 一直失败就越隔越久
    monitor.mark_result(d, True)
    # 用软件发完一条，约 3 分钟后读
    t, _ = db.create_task(d, tmpdb["asset"], "", "", "", idem_key="z")
    db.execute("UPDATE tasks SET state='done', updated_at=datetime(?, 'unixepoch', 'localtime') WHERE id=?", (int(now) + 60, t))
    assert monitor.due_at(d, s, now)[0] == now + 60 + 180
    monitor.mark_tried(d, now + 300)
    assert monitor.due_at(d, s, now)[0] == now + 60 + 900                    # 没核对到，隔一会再查
    db.execute("UPDATE tasks SET work_id='x' WHERE id=?", (t,))
    assert monitor.due_at(d, s, now)[0] > now + 3000                         # 核对到了就不急着读


def test_manual_sync_counts_for_next_auto(tmpdb, clean):  # noqa: F811
    a, now = tmpdb["aid"], time.time()
    monitor.mark_tried(a, now - 7200)
    db.save_works(a, [], 0, True)
    assert monitor.due_at(a, settings.defaults())[0] > now + 29 * 60


def test_auto_sync_gives_way(tmpdb, clean, monkeypatch):  # noqa: F811
    a, closed = tmpdb["aid"], []
    db.set_account_state(a, login_state="ok")

    async def slow(acc, report=None, **kw):
        report("reading")
        try:
            await asyncio.sleep(30)
        finally:
            await asyncio.sleep(0.2); closed.append(1)

    async def fake_open(acc, stop, on_state=None):
        assert closed == [1]                                                  # 同步的浏览器关了才开后台
    monkeypatch.setattr(works, "sync_account", slow)
    monkeypatch.setattr(session, "open_backend", fake_open)

    async def main():
        tick = asyncio.create_task(server._monitor_tick(settings.defaults()))
        await asyncio.sleep(0.1)
        assert server._works_running(a) and (await server.state())["accounts"][0]["works_auto"]
        await server.open_backend(a)
        assert await tick is None and not server._works_running(a)
        await asyncio.gather(*server._open_tasks.values())
        assert monitor.due_at(a, settings.defaults())[0] <= time.time()        # 没做完，过后会补
    asyncio.run(main())


def test_queue_stops_itself_and_goes_on_after_retry(tmpdb, clean, monkeypatch):  # noqa: F811
    monkeypatch.setattr(publisher.config, "MIN_GAP_SEC", 0); monkeypatch.setattr(publisher.config, "MAX_GAP_SEC", 0)
    k = db.add_account("ks", platform="kuaishou")
    ran = []

    async def fake_run(task, dry_run=False):
        ran.append(task["id"])
        if len(ran) == 1:
            db.set_task_state(task["id"], "failed", error="测试")
        else:
            for s in ("uploading", "transcoding", "ready", "posting", "done"):
                db.set_task_state(task["id"], s)
        return {"ok": True}
    monkeypatch.setattr(publisher, "run_task", fake_run)

    async def main():
        assert (await server.worker_start()) == {"worker": False, "hint": "没有要发的"}
        t, _ = db.create_task(k, tmpdb["asset"], "", "", "", idem_key="q")
        assert not server._worker_on()                                        # 排进去不会自己开
        await server.worker_start()
        await asyncio.wait({server._worker}, timeout=5)
        assert ran == [t] and not (await server.state())["worker"]            # 做完自己停
        assert (await server.retry(t))["worker"] is True                      # 自动停的：点重试接着发
        await asyncio.wait({server._worker}, timeout=5)
        assert ran == [t, t] and db.get_task(t)["state"] == "done"
        await server.worker_stop()
        t2, _ = db.create_task(k, tmpdb["asset"], "", "", "", idem_key="q2")
        db.set_task_state(t2, "paused")
        r = await server.tasks_bulk(server.BulkIn(action="resume", ids=[t2]))
        assert r["done"] == [t2] and r["worker"] is False                     # 用户自己停的：不替他开
    asyncio.run(main())
