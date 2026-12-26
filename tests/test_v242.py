"""0.24.2：真实发布时见过的误报。"""
import asyncio
from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException

from app import copytext, creator, db, platforms, progress, publisher, server, session, verify
from tests.test_core import tmpdb  # noqa: F401
from tests.test_creator import drive, needs_chrome, rig  # noqa: F401
from tests.test_v230 import acc, bj, row

KS, DY, BILI = (platforms.PLATFORMS[c] for c in ("kuaishou", "douyin", "bilibili"))
DESCR = "周末去爬山，山顶的风特别大。\n#冷知识 #静电 #冬天 #科普"


def test_tags_in_descr_count_toward_the_limit():
    c = copytext.adapt(KS, "周末爬山", DESCR, "#示例号")
    assert c["tags"] == ["示例号", "冷知识", "静电", "冬天"] and "#" not in c["descr"]
    assert any("最多 4 个话题" in n and "科普" in n for n in c["notes"])
    assert len(copytext.adapt(DY, "t", DESCR, "#示例号")["tags"]) == 5
    assert "科普" in copytext.adapt(BILI, "t", DESCR, "")["tags"]          # B 站进标签栏
    inline = copytext.adapt(KS, "t", "今天 #静电 又来了，#冬天 真干", "#a1 #b2 #c3")
    assert "#静电" in inline["descr"] and inline["tags"] == ["a1", "b2"]     # 句子里的不搬走，但算个数
    again = copytext.adapt(KS, "周末爬山", c["descr"], " ".join("#" + t for t in c["tags"]))
    assert again["tags"] == c["tags"] and again["descr"] == c["descr"]


@needs_chrome
def test_invisible_chars_are_not_a_missing_descr(rig):  # noqa: F811
    _, tid = rig["make"]("douyin", descr="第一行 #冬天 末尾")

    async def go():
        real = creator.Assist.fill_text

        async def fill(self):
            await self.page.evaluate("""() => { const e = document.querySelector('.zone-container');
                e.addEventListener('input', () => setTimeout(() => { const w = document.createTreeWalker(e, 4); let n;
                    while (n = w.nextNode()) if (n.data.includes('#冬天') && !n.data.includes('\\u200b')) n.data = n.data.replace('#冬天', '#冬天\\u200b'); }, 50)) }""")
            await real(self)
        creator.Assist.fill_text = fill
        try:
            return await asyncio.wait_for(publisher.run_task(db.get_task(tid), dry_run=True), 120)
        finally:
            creator.Assist.fill_text = real
    asyncio.run(go())
    assert not [x for x in db.list_logs(tid) if "没有完整填入" in x["message"]]


@needs_chrome
def test_unsure_tells_what_the_platform_said(rig):  # noqa: F811
    _, tid = rig["make"]("kuaishou", "silent")

    async def click():
        await rig["page"].evaluate("""() => [...document.querySelectorAll('button')].pop().addEventListener('click', () => {
            const d = document.createElement('div'); d.className = 'ant-message-notice'; d.textContent = '话题数量超过上限'; document.body.append(d); })""")
        creator.act(tid, "publish")
    seen = []
    drive(tid, ("ready", click), ("unsure", lambda: (seen.append(creator.live(tid)["message"]), creator.act(tid, "not_sent"))))
    assert "话题数量超过上限" in seen[0] and "自己到作品列表核对" in seen[0] and len(rig["pubs"]) == 1


@needs_chrome
def test_retry_of_old_task_also_limits_tags(rig):  # noqa: F811
    _, tid = rig["make"]("kuaishou", descr="第一行\n#a1 #b2 #c3 #d4", topics="#示例号")
    assert drive(tid, ("ready", lambda: creator.act(tid, "publish")))["ok"]
    d = rig["pubs"][0]["d"]
    assert "#示例号" in d and "#c3" in d and "#d4" not in d and d.count("#") == 4


@pytest.mark.parametrize("how", ["left", "closed", "early", "mark"])
def test_sph_user_posts_before_the_software(tmpdb, monkeypatch, how):  # noqa: F811
    """用户处理完原创声明，自己在页面里点了发表：不能说「没有发出去」。"""
    class Frame:
        parent_frame, url = None, "https://channels.weixin.qq.com/platform/post/list"

    class Page:
        url, shut, cb = "https://channels.weixin.qq.com/platform/post/create", False, None

        def on(self, _e, f):
            self.cb = f

        def is_closed(self):
            return self.shut

        async def goto(self, *a, **k):
            pass

        async def wait_for_timeout(self, ms):
            pass
    page = Page()

    @asynccontextmanager
    async def window(_a):
        class C:
            pages = [page]
        try:
            yield C()
        finally:
            page.shut = True      # 真实情况：出了这里浏览器一定关了，不能当成用户关的

    class Box:
        async def set_input_files(self, _p):
            pass

    async def yes(*a, **k):
        return "ok"

    async def no(*a, **k):
        return False

    async def css(*a, **k):
        return Box()

    async def waited(*a):
        if how == "early":
            page.shut = True
            raise RuntimeError("closed")

    async def fill(*a):
        if how == "mark":     # 软件自己选 AI 没选上，窗口好好的
            raise publisher.StepError("「视频标注」没选上")
        if how == "left":
            page.cb(Frame())
            raise publisher.StepError("找不到「视频标注」")
        page.shut = True
        raise RuntimeError("Target closed")
    for k, v in {"_first_css": css, "_wait_transcoded": waited, "_fill_form": fill, "_human_check": no, "_snapshot": yes}.items():
        monkeypatch.setattr(publisher, k, v)
    monkeypatch.setattr(session, "task_window", window)
    monkeypatch.setattr(session, "check_login_on_page", yes, raising=False)
    monkeypatch.setattr(session, "login_status", yes, raising=False)
    a = db.add_account("视")
    db.set_account_state(a, login_state="ok")
    tid = db.create_task(a, tmpdb["asset"], "t", "d", "", idem_key="k")[0]
    r = asyncio.run(publisher._run_task(db.get_task(tid), False))
    t = db.get_task(tid)
    assert not r["ok"] and t["state"] == "failed", t["error"]
    assert (db.UNCONFIRMED_MARK in t["error"]) == (how not in ("early", "mark")), (t["error"], [x["message"] for x in db.list_logs(tid)])
    if how == "mark":
        assert "视频标注" in t["error"] and "关掉" not in t["error"]
    elif how != "early":
        x = progress.explain({**t, "platform": "sph"})
        assert x["unsure"] and "正在自己核对" in x["sent"]


def failed(a, asset, err, ago, key, descr="周末爬山噼里啪啦"):
    tid, _ = db.create_task(a, asset, title="t", descr=descr, topics="", idem_key=key)
    db.execute("UPDATE tasks SET state='failed', error=?, created_at=datetime('now','localtime',?), updated_at=datetime('now','localtime',?) WHERE id=?",
               (err, f"-{ago} seconds", f"-{ago - 60} seconds", tid))
    return tid


def test_sync_settles_unsure_tasks(tmpdb):  # noqa: F811
    a = acc()
    found = failed(a, tmpdb["asset"], "视频号的浏览器窗口被关掉了", 7200, "a")
    gone = failed(a, tmpdb["asset"], db.UNCONFIRMED_MARK + "：可能已经发出", 7200, "b", "完全不一样的另一条文案")
    fresh = failed(a, tmpdb["asset"], db.UNCONFIRMED_MARK, 600, "c", "刚刚才发的第三条文案")
    other = failed(a, tmpdb["asset"], "登录已失效", 7200, "d")
    db.save_works(a, [row("w1", descr="周末爬山噼里啪啦 #静电", publish_at=bj(seconds=-6000)), row("w0", descr="完全不一样的另一条文案", publish_at=bj(days=-9))], 2, True)
    with pytest.raises(HTTPException) as e:      # 还没核对就点重试也拦得住
        asyncio.run(server.retry(found))
    assert e.value.status_code == 409 and "重复" in e.value.detail
    verify.after_sync(a, complete=False)
    assert db.UNCONFIRMED_MARK in db.get_task(gone)["error"]     # 没读全不下结论
    verify.after_sync(a)
    t = db.get_task(found)
    assert t["state"] == "done" and t["work_id"] == "w1" and not t["error"]
    t = db.get_task(gone)
    assert t["state"] == "failed" and progress.explain({**t, "platform": "douyin"})["sent"] == "没有发出去"
    assert db.UNCONFIRMED_MARK in db.get_task(fresh)["error"] and db.get_task(other)["error"] == "登录已失效"
