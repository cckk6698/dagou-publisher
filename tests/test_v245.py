"""0.24.4 第二批：小红书声明原创并自动发、B 站自动截封面、微博作品列表、发完自己核对。"""
import asyncio
import subprocess

import pytest

import tests.test_creator as tc
from app import creator, db, media, monitor, platforms, progress, server, verify, works
from tests.test_core import tmpdb  # noqa: F401
from tests.test_creator import drive, needs_chrome, rig  # noqa: F401

ORIG = """<div class="custom-switch-card"><span>原创声明</span><div class="d-switch" onclick="if(!og.checked)om.style.display='block'">开关<input id=og type=checkbox style="pointer-events:none"></div></div>
<div id=om class="d-modal" style="display:none;position:fixed;inset:0;background:#fff;z-index:9">我已阅读并同意《原创声明须知》<span class="d-checkbox-simulator" onclick="ok1.checked=true;%s">□</span><input type="checkbox" id=ok1>
<button id=og2 disabled onclick="om.style.display='none';og.checked=true">声明原创</button></div>"""


def logs(tid):
    return " | ".join(x["message"] for x in db.list_logs(tid))


def xhs(rig, monkeypatch, *, dead=False, swap=("", ""), **kw):  # noqa: F811
    real = tc.html
    extra = ORIG % ("" if dead else "og2.disabled=false")
    monkeypatch.setattr(tc, "html", lambda c, m: real(c, m).replace("<xhs-publish-btn", extra + "<xhs-publish-btn", 1).replace(*swap))
    return rig["make"]("xiaohongshu", **{"auto": 1, "original": 1, **kw})[1]


@needs_chrome
def test_xiaohongshu_declares_and_posts_once(rig, monkeypatch):  # noqa: F811
    tid = xhs(rig, monkeypatch)
    assert drive(tid)["ok"], logs(tid)
    assert len(rig["pubs"]) == 1 and rig["pubs"][0]["aiOn"] and "声明了原创" in logs(tid)


@needs_chrome
def test_xiaohongshu_not_ticked_not_declared(rig, monkeypatch):  # noqa: F811
    tid = xhs(rig, monkeypatch, original=0)
    assert drive(tid)["ok"], logs(tid)
    assert "声明了原创" not in logs(tid) and len(rig["pubs"]) == 1


@needs_chrome
@pytest.mark.parametrize("why", ["agree", "disabled", "gray", "covered"])
def test_xiaohongshu_stops_when_not_sure(rig, monkeypatch, why):  # noqa: F811
    """声明没勾上、按钮不能点、认不出红色按钮、被挡住：都停下，不乱点。"""
    monkeypatch.setattr(creator, "AUTO_TRIES", 1)
    swap = {"agree": ("", ""), "disabled": ('submit-disabled="false"', 'submit-disabled="true"'), "gray": ("background:#ff2442", "background:#999"),
            "covered": ("<xhs-publish-btn", '<div style="position:fixed;inset:0;z-index:5;pointer-events:auto;background:transparent" id=mask></div><xhs-publish-btn')}[why]
    tid = xhs(rig, monkeypatch, dead=why == "agree", swap=swap, original=1 if why == "agree" else 0, cover="", ai=0)
    drive(tid, ("ready", lambda: None if creator.live(tid)["actions"] == [] else creator.act(tid, "not_sent")), ("ready", lambda: creator.act(tid, "not_sent")))
    assert rig["pubs"] == [] and db.get_task(tid)["state"] == "failed"


def test_original_goes_to_both_platforms(tmpdb):  # noqa: F811
    ids = [tmpdb["aid"], db.add_account("x", platform="xiaohongshu"), db.add_account("d", platform="douyin")]
    asyncio.run(server.publish(server.PublishIn(account_ids=ids, asset_ids=[tmpdb["asset"]], title="标题", descr="d", original=1, auto=True)))
    assert {t["platform"]: t["original"] for t in db.list_tasks()} == {"sph": 1, "xiaohongshu": 1, "douyin": 0}


def test_cover_from_video(tmpdb):  # noqa: F811
    if not media.find_ffmpeg():
        pytest.skip("没有 ffmpeg")
    v = tmpdb["tmp"] / "a.mp4"
    subprocess.run([media.find_ffmpeg(), "-y", "-v", "error", "-f", "lavfi", "-i", "color=black:s=640x360:d=1", "-f", "lavfi", "-i", "testsrc=s=640x360:d=4", "-filter_complex", "concat=n=2:v=1", str(v)], check=True)
    from PIL import Image
    b = platforms.get("bilibili")
    _, cover, notes = creator.prepare(b, str(v), "ff" * 32, "", False, True)
    im = Image.open(cover).convert("L")
    assert im.size == b.cover and im.getextrema()[1] > 100 and any("截了一张" in n for n in notes)
    assert creator.prepare(b, str(v), "ff" * 32, "", False)[1] == ""


WB = {"ok": 1, "data": {"since_id": "", "total": 3, "list": [
    {"mblogid": "Rx1", "created_at": "Sat Dec 26 17:51:02 +0800 2026", "text_raw": "正文一", "reads_count": 11, "attitudes_count": 2, "comments_count": 3, "reposts_count": 4, "user": {"idstr": "9"},
     "page_info": {"object_type": "video", "page_pic": "https://x/1.jpg", "media_info": {"video_title": "标题一", "duration": 178}}},
    {"mblogid": "Rx2", "created_at": "Sat Dec 26 17:51:02 +0800 2026", "text_raw": "只有字"},
    {"mblogid": "Rx3", "retweeted_status": {}, "page_info": {"object_type": "video"}, "text_raw": "转发别人的"}]}}


def test_weibo_rows():
    items, total, more = works.wb_page(WB)
    rows = [r for r in map(works.wb_item, items) if r]
    assert total is None and more is False and [r["object_id"] for r in rows][0] == "Rx1"
    r = rows[0]
    assert (r["publish_at"], r["short_title"], r["duration"], r["views"], r["likes"], r["comments"], r["forwards"], r["url"]) == ("2026-12-26 17:51", "标题一", 178, 11, 2, 3, 4, "https://weibo.com/9/Rx1")
    with pytest.raises(works.SyncError):
        works.wb_page({"ok": 0})


# ---------------- 发完自己核对 ----------------
class Page:
    async def wait_for_timeout(self, _ms):
        pass


def unsure_task(env, ago, state="failed", **kw):
    tid, _ = db.create_task(env["aid"], env["asset"], title="t", descr="周末爬山噼里啪啦", topics="", idem_key=f"k{ago}{state}", **kw)
    db.execute("UPDATE tasks SET state=?, error=?, created_at=datetime('now','localtime',?), updated_at=datetime('now','localtime',?) WHERE id=?",
               (state, db.UNCONFIRMED_MARK if state == "failed" else None, f"-{ago + 60} seconds", f"-{ago} seconds", tid))
    return tid


@pytest.mark.parametrize("when", [1, 2, 0])
def test_look_finds_it_first_or_second_time(tmpdb, monkeypatch, when):  # noqa: F811
    tid, n = unsure_task(tmpdb, 5), []
    from app import schedule

    async def read(_page):
        n.append(1)
        now = schedule.fmt(schedule.beijing_now())
        rows = [works._row("obj1", descr="周末爬山噼里啪啦", created_at=now, publish_at=now)] if when and len(n) >= when else []
        return {"rows": rows, "total": len(rows), "complete": True, "note": ""}
    monkeypatch.setattr(works, "LOOK", True)
    monkeypatch.setattr(works, "read_works", read)
    assert asyncio.run(works.look(Page(), db.get_account(tmpdb["aid"]), tid)) is bool(when)
    t = db.get_task(tid)
    assert t["state"] == ("done" if when else "failed") and len(n) == (when or 2)


def test_look_failing_changes_nothing(tmpdb, monkeypatch):  # noqa: F811
    tid = unsure_task(tmpdb, 5)

    async def bad(_page):
        raise works.SyncError("没等到")
    monkeypatch.setattr(works, "LOOK", True)
    monkeypatch.setattr(works, "read_works", bad)
    assert asyncio.run(works.look(Page(), db.get_account(tmpdb["aid"]), tid)) is False and db.get_task(tid)["state"] == "failed"


def test_checks_again_later_then_stops(tmpdb):  # noqa: F811
    import time
    a, now = tmpdb["aid"], time.time()
    assert verify.next_check(a, None) is None
    tid = unsure_task(tmpdb, 100)
    did = now - 100
    assert abs(verify.next_check(a, did) - (did + 60)) < 3 and abs(verify.next_check(a, did + 70) - (did + 180)) < 3
    assert verify.next_check(a, did + 4000) is None
    s = {"fresh_hours": 0, "fresh_min": 10, "fresh_max": 10, "monitor_min": 60, "monitor_max": 60}
    monitor._last.pop(a, None)
    monitor.mark_tried(a, did + 70)
    assert abs(monitor.due_at(a, s, now)[0] - (did + 180)) < 3
    monitor._last.pop(a, None)
    asyncio.run(server.task_mark(tid, server.MarkIn(sent=True)))
    assert db.get_task(tid)["state"] == "done"


def test_verdict_not_posted_after_half_an_hour(tmpdb):  # noqa: F811
    early, late = unsure_task(tmpdb, 600), unsure_task(tmpdb, 2000)
    verify.after_sync(tmpdb["aid"], complete=False)
    assert db.UNCONFIRMED_MARK in db.get_task(late)["error"]          # 列表没读全，不下结论
    verify.after_sync(tmpdb["aid"], complete=True)
    assert db.UNCONFIRMED_MARK in db.get_task(early)["error"] and "没有这一条" in db.get_task(late)["error"]
    assert progress.explain({**db.get_task(late), "platform": "sph"})["sent"] == "没有发出去"


def test_mark_only_when_unsure(tmpdb):  # noqa: F811
    tid = unsure_task(tmpdb, 9000)
    x = progress.explain({**db.get_task(tid), "platform": "sph"})
    assert x["unsure"] and "没能核对出来" in x["sent"]
    asyncio.run(server.task_mark(tid, server.MarkIn(sent=False)))
    x = progress.explain({**db.get_task(tid), "platform": "sph"})
    assert x["sent"] == "没有发出去" and "unsure" not in x
    with pytest.raises(server.HTTPException):
        asyncio.run(server.task_mark(tid, server.MarkIn(sent=True)))


@needs_chrome
def test_left_the_page_checks_by_itself(rig, monkeypatch):  # noqa: F811
    """点了发布、页面换掉了却没有成功提示：不问用户，直接去核对。"""
    async def found(_page, _acc, tid):
        db.execute("UPDATE tasks SET state='done', error=NULL WHERE id=?", (tid,))
        return True
    monkeypatch.setattr(works, "look", found)
    monkeypatch.setitem(tc.DONE, "kuaishou", "/somewhere/else")
    _, tid = rig["make"]("kuaishou", auto=1)
    assert drive(tid)["ok"] and db.get_task(tid)["state"] == "done" and len(rig["pubs"]) == 1
