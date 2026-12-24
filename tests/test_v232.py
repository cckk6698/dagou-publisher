"""0.23.2：一个平台停下等用户时，后面的平台接着做。"""
import asyncio

import pytest

from app import db, publisher, turn
from tests.test_core import tmpdb  # noqa: F401


@pytest.fixture(autouse=True)
def free(monkeypatch):
    for k, v in {"OTHER_GAP": (0, 0), "LAST": None, "NEXT_AT": 0.0}.items():
        monkeypatch.setattr(publisher, k, v)
    turn.owner = None
    turn.PARKED.clear()
    turn.BACK.clear()
    publisher.RUNNING.clear()
    yield
    assert turn.owner is None and not turn.PARKED and not turn.BACK      # 每次都要还干净


def _queue(tmpdb, codes):  # noqa: F811
    ids = [db.add_account(c, platform=c) for c in codes]
    return [db.create_task(a, tmpdb["asset"], "", "", "", idem_key=f"w{i}")[0] for i, a in enumerate(ids)]


def _finish(tid):
    for s in ("uploading", "transcoding", "ready", "posting", "done"):
        db.set_task_state(tid, s)
    return {"ok": True}


def test_waiting_for_user_lets_others_go_on(tmpdb, monkeypatch):  # noqa: F811
    one, two, three = _queue(tmpdb, ("sph", "douyin", "kuaishou"))
    log, scanned, posted = [], asyncio.Event(), asyncio.Event()
    acting = set()

    async def work(tid, sec=0.05):
        assert not acting, "同一时间只能操作一个账号"
        acting.add(tid)
        await asyncio.sleep(sec)
        acting.discard(tid)

    async def fake(task, _dry):
        t = task["id"]
        log.append(f"开{t}")
        await work(t)
        if t == one:                       # 要扫码：扫完还要接着填
            async with turn.away(t):
                await scanned.wait()
            await work(t)
        if t == two:                       # 填好等用户点，之后不用再填
            turn.park(t)
            await posted.wait()
        if t == three:
            scanned.set()                  # 扫码完成时，这一条正在填：要等它做完
            await work(t, 1.2)
        log.append(f"完{t}")
        return _finish(t)
    monkeypatch.setattr(publisher, "_run_task", fake)

    async def main():
        w = asyncio.create_task(publisher.worker_loop())
        for _ in range(100):
            await asyncio.sleep(0.1)
            if f"完{one}" in log:
                break
        assert log == [f"开{one}", f"开{two}", f"开{three}", f"完{three}", f"完{one}"]
        assert not w.done() and turn.PARKED == {two}          # 还有等用户的，队列不算做完
        posted.set()
        await asyncio.wait_for(w, 5)
    asyncio.run(main())
    assert all(db.get_task(t)["state"] == "done" for t in (one, two, three))


def test_stop_queue_stops_the_waiting_ones(tmpdb, monkeypatch):  # noqa: F811
    ids, ended = _queue(tmpdb, ("sph", "douyin")), []

    async def fake(task, _dry):
        try:
            turn.park(task["id"])
            await asyncio.sleep(60)
        finally:
            ended.append(task["id"])
    monkeypatch.setattr(publisher, "_run_task", fake)

    async def main():
        w = asyncio.create_task(publisher.worker_loop())
        for _ in range(60):
            await asyncio.sleep(0.1)
            if len(publisher.RUNNING) == 2:
                break
        assert publisher.RUNNING == set(ids)
        w.cancel()
        with pytest.raises(asyncio.CancelledError):
            await w
    asyncio.run(main())
    assert sorted(ended) == ids and not publisher.RUNNING


def test_same_account_and_page_limit(tmpdb, monkeypatch):  # noqa: F811
    a, b = db.add_account("甲", platform="douyin"), db.add_account("乙", platform="kuaishou")
    first, same, other = [db.create_task(x, tmpdb["asset"], "", "", "", idem_key=f"s{i}")[0] for i, x in enumerate((a, a, b))]
    go, started = asyncio.Event(), []
    monkeypatch.setattr(publisher, "MAX_PARKED", 1)

    async def fake(task, _dry):
        started.append(task["id"])
        if task["id"] == first:
            turn.park(first)
            await go.wait()
        return _finish(task["id"])
    monkeypatch.setattr(publisher, "_run_task", fake)

    async def main():
        w = asyncio.create_task(publisher.worker_loop())
        await asyncio.sleep(1.5)
        assert started == [first]                              # 到上限了，先不开新的
        publisher.MAX_PARKED = 6
        await asyncio.sleep(2.5)
        assert started == [first, other]                       # 同一个账号的要等前一条，别的账号照发
        assert "同一个账号" in publisher.why_waiting(db.list_tasks(), True)[same]
        w.cancel()
        with pytest.raises(asyncio.CancelledError):
            await w
    asyncio.run(main())
