"""0.20.0：预览页确认一次后自动发（抖音 / 快手），小红书仍由用户点；按平台单独设选项；发布窗口放进软件里。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest

from app import creator, db, dock, publisher, server, session
from tests.test_core import tmpdb  # noqa: F401
from tests.test_creator import drive, needs_chrome, rig  # noqa: F401


@needs_chrome
@pytest.mark.parametrize("code", ["douyin", "kuaishou"])
def test_confirmed_posts_once(rig, code):  # noqa: F811
    _, tid = rig["make"](code, auto=1)
    assert drive(tid)["ok"] and db.get_task(tid)["state"] == "done" and len(rig["pubs"]) == 1
    assert rig["pubs"][0]["cov"] == 1 and rig["pubs"][0]["aiOn"] == 1


@needs_chrome
def test_confirmed_but_not_filled_stops(rig, monkeypatch):  # noqa: F811
    monkeypatch.setattr(creator, "WAIT_USER_SEC", 3)
    _, tid = rig["make"]("douyin", "no_ai", auto=1)
    drive(tid, ("ready", lambda: None))
    assert rig["pubs"] == [] and db.UNCONFIRMED_MARK not in db.get_task(tid)["error"]


@needs_chrome
def test_confirmed_no_result_never_twice(rig, monkeypatch):  # noqa: F811
    monkeypatch.setattr(creator, "AUTO_UNSURE_SEC", 2)
    _, tid = rig["make"]("kuaishou", "silent", auto=1)
    drive(tid, ("unsure", lambda: None))
    assert len(rig["pubs"]) == 1 and db.UNCONFIRMED_MARK in db.get_task(tid)["error"]
    assert db.bulk_task_action("resend", [tid])["skipped"]


@needs_chrome
def test_confirmed_waits_for_captcha(rig):  # noqa: F811
    _, tid = rig["make"]("douyin", "captcha", auto=1)

    def check():
        assert rig["pubs"] == []
    assert drive(tid, ("verify", check))["ok"] and len(rig["pubs"]) == 1


@needs_chrome
def test_button_off_never_forced(rig, monkeypatch):  # noqa: F811
    monkeypatch.setattr(creator, "AUTO_TRIES", 2)

    async def off(self, b):
        return "发布" != (await b.inner_text()).strip()
    monkeypatch.setattr(creator.Assist, "_enabled", off)
    _, tid = rig["make"]("douyin", auto=1)

    def check():
        assert rig["pubs"] == [] and creator.act(tid, "not_sent") == ""

    async def wait_free():
        while not creator.live(tid)["actions"]:
            await asyncio.sleep(.05)
        check()
    drive(tid, ("ready", wait_free))
    assert rig["pubs"] == []


def _publish(env, ids, **kw):
    return asyncio.run(server.publish(server.PublishIn(account_ids=ids, asset_ids=[env["asset"]], title="标题", descr="d", **kw)))


def test_auto_only_after_confirm(tmpdb):  # noqa: F811
    ids = {c: db.add_account(c, platform=c) for c in ("xiaohongshu", "douyin", "kuaishou")}
    r = _publish(tmpdb, [*ids.values(), tmpdb["aid"]], preview=True, auto=True, plat_opts={"douyin": {"ai": True, "fit": False}, "kuaishou": {"ai": False, "fit": True}})
    assert not db.list_tasks()                                    # 预览不建任务
    plan = {p["platform"]: p for p in r["plan"]}
    assert r["plan"][-1]["platform"] == "xiaohongshu"             # 要用户点的排最后
    assert (plan["douyin"]["ai"], plan["douyin"]["fit"], plan["kuaishou"]["ai"], plan["kuaishou"]["fit"]) == (1, 0, 0, 1)
    _publish(tmpdb, [*ids.values(), tmpdb["aid"]], auto=True)
    assert {t["platform"]: t["auto"] for t in db.list_tasks()} == {"sph": 0, "douyin": 1, "kuaishou": 1, "xiaohongshu": 0}


def test_no_auto_without_confirm(tmpdb):  # noqa: F811
    _publish(tmpdb, [db.add_account("d", platform="douyin")])
    assert db.list_tasks()[0]["auto"] == 0


def _set(tid, *states):
    for s in states:
        db.set_task_state(tid, s)


def test_same_video_other_day_not_added(tmpdb):  # noqa: F811
    """2026-12-23 用户遇到：过了零点再排一次，同一条视频没被拦住。"""
    aid = db.add_account("d", platform="douyin")
    tid = _publish(tmpdb, [aid], auto=True)["created"][0]
    db.execute("UPDATE tasks SET idem_key='昨天的' WHERE id=?", (tid,))
    r = _publish(tmpdb, [aid], preview=True)["plan"][0]
    assert r["duplicate"] and "排队" in r["before"]
    assert _publish(tmpdb, [aid], auto=True)["created"] == []
    _set(tid, "uploading", "transcoding", "ready", "posting", "done")
    again = [f"{aid}:{tmpdb['asset']}"]
    assert "已经发过" in _publish(tmpdb, [aid], preview=True)["plan"][0]["before"]
    assert len(_publish(tmpdb, [aid], again=again)["created"]) == 1        # 用户自己勾了才会再发
    assert _publish(tmpdb, [aid], as_draft=False)["created"] == []


def test_cancelled_same_day_can_be_added_again(tmpdb):  # noqa: F811
    from fastapi import HTTPException
    aid = db.add_account("d", platform="douyin")
    old = _publish(tmpdb, [aid])["created"][0]
    _set(old, "failed")
    new = _publish(tmpdb, [aid])["created"]
    assert len(new) == 1 and new[0] != old
    with pytest.raises(HTTPException):                                     # 新的还在排，旧的不能再重试
        asyncio.run(server.retry(old))
    assert "重复" in db.bulk_task_action("resend", [old])["skipped"][0]["reason"]
    _set(new[0], "cancelled")
    asyncio.run(server.retry(old))


@needs_chrome
def test_stop_while_filling_and_not_after_click(rig, monkeypatch):  # noqa: F811
    _, tid = rig["make"]("douyin", "captcha", auto=1)

    async def stop():
        r = await server.tasks_bulk(server.BulkIn(action="cancel", ids=[tid]))
        assert r["done"] == [tid] and r["stopping"] == [tid]
    r = drive(tid, ("verify", stop))
    assert r["skipped"] and db.get_task(tid)["state"] == "cancelled" and rig["pubs"] == []
    assert not any("发布失败" in e["title"] for e in db.list_events()) and creator.live(tid) is None

    _, t2 = rig["make"]("kuaishou", "silent", auto=1)

    async def late():
        r = await server.tasks_bulk(server.BulkIn(action="cancel", ids=[t2]))
        assert r["done"] == [] and "已经点了发布" in r["skipped"][0]["reason"]
        assert creator.act(t2, "sent") == ""
    drive(t2, ("unsure", late))
    assert db.get_task(t2)["state"] == "done" and len(rig["pubs"]) == 1


def test_task_window_docks_and_cleans(tmpdb, monkeypatch):  # noqa: F811
    aid = db.add_account("k", platform="kuaishou")
    seen = {}

    class Ctx:
        pages = []

    @asynccontextmanager
    async def ctx(account, headless=None, docked=False):
        seen["docked"] = docked
        yield Ctx()

    async def put(account, c, shell, keep=False):
        seen["keep"] = keep
        return True
    monkeypatch.setattr(session, "account_context", ctx)
    monkeypatch.setattr(session, "_dock", put)
    monkeypatch.setattr(session, "_pick_page", lambda c, code: None)
    monkeypatch.setattr(dock, "host", 1)

    async def go():
        async with session.task_window(db.get_account(aid)):
            assert session.backend_info(aid) == {"docked": True, "url": "", "task": True}
            with pytest.raises(session.LoginAborted):
                await session.backend_nav(aid, "reload")
    asyncio.run(go())
    assert seen == {"docked": True, "keep": True} and session.backend_info(aid) is None
    assert publisher.dock is dock


@needs_chrome
def test_sph_original_box_and_ai_mark(tmpdb):  # noqa: F811
    """按 2026-12-24 真实页面的结构：点取消后 input.checked 还是 true、框是空的；「视频标注」选含AI生成内容。"""
    from playwright.async_api import async_playwright
    html = """<div class="declare-original-checkbox"><span class="ant-checkbox"><input type="checkbox" checked></span></div>
    <div class="mark-tag-select" onclick="this.querySelector('.mark-tag-options').style.display='block'"><span id="cur">选择视频标注</span>
      <div class="mark-tag-options" style="display:none"><div class="mark-tag-option"><div class="option-main">无需标注</div></div>
      <div class="mark-tag-option" onclick="if(!window.bad)cur.textContent='含AI生成内容';this.parentElement.style.display='none';event.stopPropagation()"><div class="option-main">含AI生成内容</div></div></div></div>"""
    tid = db.create_task(db.add_account("视"), db.add_asset("a.mp4", "video", 1, "h"), "t", "d", "", idem_key="k")[0]

    async def go():
        async with async_playwright() as pw:
            b = await pw.chromium.launch(channel="chrome")
            page = await b.new_page()
            await page.set_content(html)
            assert not await publisher._box_on(page.locator("input"))
            await publisher._set_ai_mark(page, tid)
            await page.set_content(html)
            await page.evaluate("window.bad = 1")
            with pytest.raises(publisher.StepError):
                await publisher._set_ai_mark(page, tid)
            await b.close()
    asyncio.run(go())


@needs_chrome
def test_cover_never_shows_stops(rig, monkeypatch):  # noqa: F811
    """封面窗口关了但页面上还是空的：不能自动发出去。"""
    monkeypatch.setattr(creator, "COVER_SEC", 4)
    monkeypatch.setattr(creator, "WAIT_USER_SEC", 3)
    from tests import test_creator
    monkeypatch.setitem(test_creator.COVER, "douyin", test_creator.COVER["douyin"].replace("!window.nocov", "false"))
    _, tid = rig["make"]("douyin", auto=1)
    drive(tid, ("ready", lambda: None))
    assert rig["pubs"] == []
