"""0.24.4：视频号「声明原创」自动同意；「视频标注」没选上会再选；出错原因照实说。页面照 2026-12-26 的真实页面做。"""
import asyncio

import pytest
from playwright.async_api import async_playwright

from app import config, db, publisher
from tests.test_core import tmpdb  # noqa: F401
from tests.test_creator import needs_chrome

PAGE = """<meta charset=utf-8><div class=declare-original-checkbox><label class=ant-checkbox-wrapper><span class=ant-checkbox id=w><input type=checkbox id=o onclick="if(!w.classList.contains('ant-checkbox-checked')){event.preventDefault();dlg.style.display='block'}else w.classList.remove('ant-checkbox-checked')"></span></label></div>
<div class=mark-tag-select id=mk style="width:300px"><div onclick="ops.style.display=ops.style.display=='none'?'block':'none'" id=val>选择视频标注</div>
<div class=mark-tag-options id=ops style="display:none"><div class=mark-tag-option onclick="pick('无需标注')">无需标注</div><div class=mark-tag-option onclick="pick('含AI生成内容')">含AI生成内容</div></div></div>
<div class=weui-desktop-dialog__wrp id=dlg style="display:none;position:fixed;inset:0;background:#fff"><div class=weui-desktop-dialog><h3>TITLE</h3>
<div class=original-proto-wrapper><label class=ant-checkbox-wrapper><span class=ant-checkbox id=w2><input type=checkbox class=ant-checkbox-input onclick="w2.classList.toggle('ant-checkbox-checked');DEAD||go.classList.toggle('weui-desktop-btn_disabled')">勾</span></label><div>我已阅读并同意《原创声明须知》和《使用条款》</div></div>
<div class=weui-desktop-dialog__ft><button onclick="dlg.style.display='none'">取消</button><button id=go class="weui-desktop-btn_primary weui-desktop-btn_disabled" onclick="if(this.classList.contains('weui-desktop-btn_disabled'))return;n++;dlg.style.display='none';w.classList.add('ant-checkbox-checked')">声明原创</button></div></div></div>
<script>var n=0,miss=MISS;function pick(t){ops.style.display='none';if(miss-->0)return;val.textContent=t}</script>"""


def open_page(do, dead=False, miss=0):
    async def main():
        async with async_playwright() as pw:
            b = await pw.chromium.launch(executable_path=str(config.find_chrome()))
            pg = await b.new_page()
            await pg.set_content(PAGE.replace("TITLE", "原创权益").replace("DEAD", "true" if dead else "false").replace("MISS", str(miss)))
            try:
                return await do(pg)
            finally:
                await b.close()
    return asyncio.run(main())


@pytest.fixture()
def tid(tmpdb):  # noqa: F811
    return db.create_task(db.add_account("视"), db.add_asset("a.mp4", "video", 1, "h"), "t", "d", "", idem_key="k")[0]


def logs(tid):
    return " | ".join(x["message"] for x in db.list_logs(tid))


@needs_chrome
def test_agrees_once_by_itself(tid):
    async def do(pg):
        await publisher._set_original(pg, True, tid, 1)
        return await pg.evaluate("[n, dlg.style.display, w.classList.contains('ant-checkbox-checked')]")
    assert open_page(do) == [1, "none", True]
    assert "已按你的设置同意" in logs(tid) and "原创声明已勾选" in logs(tid) and not [e for e in db.list_events() if e["kind"] == "need_you"]


@needs_chrome
def test_not_wanted_never_agrees(tid):
    async def do(pg):
        await publisher._set_original(pg, False, tid, 1)
        return await pg.evaluate("[n, dlg.style.display]")
    assert open_page(do) == [0, "none"] and "同意" not in logs(tid)


@needs_chrome
def test_button_stays_grey_then_waits_for_user(tid, monkeypatch):
    monkeypatch.setattr(config, "WAIT_VERIFY_SEC", 1)

    async def do(pg):
        with pytest.raises(publisher.StepError, match="没有确认原创声明"):
            await publisher._set_original(pg, True, tid, 1)
        return await pg.evaluate("n")
    assert open_page(do, dead=True) == 0
    assert "软件没能自动点成" in logs(tid) and [e for e in db.list_events() if e["kind"] == "need_you"]


@needs_chrome
@pytest.mark.parametrize("miss,ok", [(0, True), (2, True), (3, False)])
def test_ai_mark_tries_again(tid, miss, ok):
    async def do(pg):
        if ok:
            await publisher._set_ai_mark(pg, tid)
        else:
            with pytest.raises(publisher.StepError, match="试了 3 次"):
                await publisher._set_ai_mark(pg, tid)
        return await pg.evaluate("val.textContent")
    assert open_page(do, miss=miss) == ("含AI生成内容" if ok else "选择视频标注")
    assert logs(tid).count("次没选上") == min(miss, 3)
