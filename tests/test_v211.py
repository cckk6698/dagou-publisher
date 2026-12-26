"""0.21.1：发布进度、失败说明。"""
import asyncio

import pytest

from app import creator, db, progress, publisher
from tests.test_core import tmpdb  # noqa: F401


def T(err, state="failed", platform="douyin", tid=1):
    return {"id": tid, "state": state, "error": err, "platform": platform}


def test_progress_is_steps_plus_real_upload():
    progress.begin(1, ["打开平台页面", "上传视频", "填描述"])   # 加上最后的「发布」共 4 步
    g = lambda st="uploading": progress.get({"id": 1, "state": st})  # noqa: E731
    assert g()["pct"] == 0 and g()["total"] == 4
    progress.at(1, "上传视频")
    assert g()["pct"] == 25 and g()["up"] is None          # 页面上读不到就只按步数
    progress.NOW[1]["up"] = 60
    assert g()["pct"] == 40 and g()["up"] == 60
    progress.at(1, "打开平台页面")                           # 不往回走
    progress.at(1, "单子里没有的")
    assert g()["step"] == 2
    progress.at(1, "发布")
    assert g()["pct"] == 75 and g("done")["pct"] == 100 and progress.get(T("", "queued")) is None


def test_read_upload_only_near_upload_words():
    from playwright.async_api import async_playwright

    async def go():
        async with async_playwright() as pw:
            b = await pw.chromium.launch(channel="chrome")
            pg = await b.new_page()
            for html, want in (("<p>完播率 88%</p>", None), ("<div><span>上传中</span><div><i>37%</i></div></div>", 37),
                               ("<div>已上传 12.5%</div><p>90%</p>", 12.5), ("<div style='display:none'>上传中 50%</div>", None)):
                progress.begin(2, ["上传视频"])
                await pg.set_content(html)
                await progress.read_upload(pg, 2, creator.UP_WORDS)
                assert progress.NOW[2]["up"] == want, html
            await b.close()
    asyncio.run(go())


@pytest.mark.parametrize("err,why,todo", [
    ("登录已失效，请重新扫码", "登录过期", "重新扫码"),
    ("登录态失效，请重新扫码", "登录过期", "重新扫码"),
    ("TimeoutError: Locator.set_input_files: Timeout 20000ms exceeded.", "反应太慢", "重试"),
    ("素材文件不存在", "找不到视频", "重新拖"),
    ("封面图片不存在：D:\\a.jpg", "封面", "重新选"),
    ("找不到描述输入框（需重新校准 selectors.json 的 desc_box）", "不一样", "日志"),
    ("位置搜索「北京」没有任何候选", "没有任何候选", "改好"),
    ("KeyError: 'title'", "软件在这一步出错", "日志"),
    ("打不开抖音发布页（断网或平台异常）", "网络", "网页"),
])
def test_explain_plain_words(err, why, todo):
    r = progress.explain(T(err))
    assert why in r["why"] and todo in r["todo"] and r["sent"] == "没有发出去"
    assert "Error" not in r["why"] and "selectors" not in r["why"]


def test_explain_unsure_never_says_not_sent():
    r = progress.explain(T(f"{db.UNCONFIRMED_MARK}（可能已经发出，请先到抖音作品列表核对）：队列被停止，窗口已关"))
    assert r["unsure"] and "没有发出去" not in r["sent"] and "作品列表" in r["todo"]
    r = progress.explain(T(f"{db.UNCONFIRMED_MARK}（软件没有点过发布，多半没发出，重试前先到抖音作品列表看一眼）：队列被停止，窗口已关"))
    assert "多半没" in r["sent"] and "关掉" in r["why"] and "作品列表" in r["todo"]
    assert "没有发出去" not in progress.explain(T(f"{db.UNCONFIRMED_MARK}：可能已经发出，请先到快手作品列表核对，再决定要不要重试"))["sent"]
    assert progress.explain(T("", "done")) is None


def test_every_step_name_is_known():
    """步骤名写错的话百分比就不动了：代码里走到的每一步，都要在单子里。"""
    import inspect
    import re
    src = inspect.getsource(creator)
    names = re.search(r"steps = \[(.*?)\]\n", src, re.S)[1]
    for n in re.findall(r'self\.step\("([^"]+)"', src) + re.findall(r'progress\.at\(self\.tid, "([^"]+)"\)', src):
        assert f'"{n}"' in names, n
    for n in re.findall(r'progress\.at\(tid, "([^"]+)"\)', inspect.getsource(publisher)):
        assert n in publisher.SPH_STEPS, n
