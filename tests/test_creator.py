"""抖音 / 快手 / 小红书：用模拟页面跑完整流程（真 Chrome、无界面、网络全部拦截，不访问真实平台），外加纯逻辑测试。

模拟页面只按 selectors.json 里的定位搭出来，能证明流程和防重复逻辑，证明不了真实平台页面长这样。
"""
from __future__ import annotations

import asyncio
import shutil
import sqlite3
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import config, copytext, creator, db, media, platforms, publisher, server, session  # noqa: E402
from tests.test_core import tmpdb  # noqa: E402,F401

needs_chrome = pytest.mark.skipif(not config.find_chrome(), reason="没有 Chrome")

EDITOR = {"douyin": '<div class="zone-container" contenteditable="true"></div>',
          "kuaishou": '<span>作品描述</span><div contenteditable="true"></div>',
          "xiaohongshu": '<div class="tiptap" contenteditable="true"></div>'}
TITLE = {"douyin": '<input placeholder="填写作品标题，为作品获得更多流量">', "kuaishou": "",
         "xiaohongshu": '<input placeholder="填写标题会有更多赞哦">'}
COVER = {
    "douyin": '<div id=tile onclick="dlg.style.display=\'block\'">选择封面</div>'
              '<div id="dlg" class="dy-creator-content-modal" style="display:none"><div class="semi-upload">'
              '<span class="semi-upload-drag-area-main-text">拖</span><input type="file" accept="image/png" class="semi-upload-hidden-input" onchange="cov=1"></div>'
              '<button onclick="dlg.style.display=\'none\';if(!window.nocov)setTimeout(()=>tile.textContent=\'封面\',1500)">完成</button></div>',
    "kuaishou": '<div><span>封面设置</span></div><div><div onclick="dlg.style.display=\'block\'">点我</div></div>'
                '<div id="dlg" role="document" class="ant-modal" style="display:none"><div>上传封面</div>'
                '<input type="file" accept="image/png" onchange="cov=1"><button onclick="dlg.style.display=\'none\'">确 认</button></div>'
                # 真实页面过一会才弹新手引导，盖住整页
                '<div id="react-joyride-portal"></div><script>setTimeout(()=>{document.getElementById("react-joyride-portal").innerHTML='
                '\'<div style="position:fixed;inset:0;z-index:99;background:#0008">3/4 发文助手</div>\'},1500)</script>',
    "xiaohongshu": '<div class="upload-cover" onclick="dlg.style.display=\'block\'">封面</div>'
                   '<div id="dlg" class="d-modal" style="display:none"><div>上传封面</div>'
                   '<input type="file" accept="image/png" onchange="cov=1"><button onclick="dlg.style.display=\'none\'">确定</button></div>'}
AI = {"douyin": "添加自主声明", "kuaishou": "作者声明", "xiaohongshu": "添加内容类型声明"}
DONE = {"douyin": "/creator-micro/content/manage", "kuaishou": "/article/manage/video", "xiaohongshu": "/publish/success"}


def host(page: str) -> str:
    """小红书真实页面的发布按钮封在它自己的组件里（closed），页面上找不到按钮。user() = 用户用鼠标点它。"""
    head, _, tail = page.rpartition('<button onclick="')
    run, _, _ = tail.partition('">发布</button>')
    return head + f"""<xhs-publish-btn is-publish="true" submit-text="发布" submit-disabled="false" submit-loading="false"></xhs-publish-btn></div>
<script>function user(){{ {run} }}
customElements.define('xhs-publish-btn', class extends HTMLElement {{ connectedCallback() {{ const r = this.attachShadow({{mode:'closed'}});
 r.innerHTML = '<div style="display:flex;gap:24px;justify-content:center;padding:25px"><button style="width:120px;height:40px;border:0">暂存离开</button><button id=p style="width:120px;height:40px;border:0;border-radius:20px;color:#fff;background:#ff2442">发布</button></div>';
 r.getElementById('p').onclick = user; }} }});</script>"""


def html(code: str, mode: str) -> str:
    return host(plain_html(code, mode)) if code == "xiaohongshu" and mode != "login" else plain_html(code, mode)


def plain_html(code: str, mode: str) -> str:
    if mode == "login":
        return "<meta charset=utf-8><h1>创作者中心</h1><div>扫码登录 <span>获取验证码</span></div><input type=file accept='video/mp4'>"
    ai = "" if mode == "no_ai" else (
        f'<div onclick="aiopt.style.display=\'block\'">{AI[code]}</div>'
        + ('<div class="ant-select-selector" onclick="aiopt.style.display=\'block\'">请选择</div>' if code == "kuaishou" else "")
        + '<div id="aiopt" style="display:none" onclick="aiOn=1">内容由AI生成</div>')
    go = "" if mode == "silent" else f"location.href='{DONE[code]}'"
    cap = '<div id="cap">请完成下方安全验证</div><script>setTimeout(()=>cap.remove(),2500)</script>' if mode == "captcha" else ""
    return f"""<meta charset=utf-8><script>var cov=0,aiOn=0;</script>{cap}
<input type="file" accept="video/mp4" onchange="box1.style.display='block'">
<div id="box1" style="display:none">重新上传 {TITLE[code]}{EDITOR[code]}{COVER[code]}{ai}
<button onclick="fetch('/__pub',{{method:'POST',keepalive:true,body:JSON.stringify({{cov,aiOn,
 t:(document.querySelector('input[placeholder]')||{{}}).value||'',d:document.querySelector('[contenteditable]').innerText}})}});{go}">发布</button></div>"""


@pytest.fixture()
def rig(tmpdb, monkeypatch):  # noqa: F811
    """建一个平台账号和任务，把浏览器换成「无界面 + 全部请求拦截」。"""
    real_ctx, real_pause = session.account_context, creator.Assist.pause
    box = {"pubs": [], "page": None, "tmp": tmpdb["tmp"]}

    async def pause(self, sec):
        await real_pause(self, sec * 0.25)

    monkeypatch.setattr(creator.Assist, "pause", pause)
    monkeypatch.setattr(creator, "RESULT_SEC", 2)
    video = tmpdb["tmp"] / "v.mp4"
    video.write_bytes(b"x" * 10)
    monkeypatch.setattr(creator, "prepare", lambda p, v, sha, cover, fit, need=False: (v, cover, []))
    cover = tmpdb["tmp"] / "c.png"
    cover.write_bytes(b"x")

    def make(code: str, mode: str = "ok", **kw):
        aid = db.add_account("小号", platform=code)
        db.set_account_state(aid, login_state="ok")
        asset = db.add_asset(str(video), "video", 10, "cd" * 32, title="t")
        args = dict(title="t", descr="第一行\n第二行", topics="#遛狗 #邻里", cover=str(cover), idem_key=f"{code}{mode}",
                    post_title="" if code == "kuaishou" else "谁来遛狗", ai=1, fit=0)
        args.update(kw)
        tid, _ = db.create_task(aid, asset, **args)

        @asynccontextmanager
        async def ctx(account, headless=None, minimized=False):
            async with real_ctx(account, headless=True) as c:
                async def handle(route):
                    r = route.request
                    if r.url.endswith("/__pub"):
                        box["pubs"].append(r.post_data_json)
                        return await route.fulfill(status=200, content_type="application/json", body=box.get("answer", "{}"))
                    if r.resource_type != "document":
                        return await route.abort()
                    done = DONE[code] in r.url
                    await route.fulfill(status=200, content_type="text/html", body="<p>ok" if done else html(code, mode))
                await c.route("**/*", handle)
                box["page"] = c.pages[0]
                yield c

        monkeypatch.setattr(session, "account_context", ctx)
        return aid, tid

    box["make"] = make
    return box


async def _until(cond, sec=60):
    for _ in range(int(sec * 20)):
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("等不到")


def drive(tid, *steps):
    """steps：每一步等到指定 phase 后执行一个动作（函数，可以是异步的）。"""
    async def main():
        job = asyncio.create_task(publisher.run_task(db.get_task(tid)))
        for phase, do in steps:
            await _until(lambda: job.done() or (creator.live(tid) or {}).get("phase") == phase)
            assert not job.done(), db.get_task(tid)["error"]
            r = do()
            if asyncio.iscoroutine(r):
                await r
        return await asyncio.wait_for(job, 90)
    return asyncio.run(main())


@needs_chrome
@pytest.mark.parametrize("code", ["douyin", "kuaishou"])
def test_fill_wait_then_one_click(rig, code):
    aid, tid = rig["make"](code)

    def check():
        assert rig["pubs"] == [] and db.get_task(tid)["state"] == "ready"  # 用户没点之前绝不发
        assert creator.live(tid)["actions"] == ["publish", "sent", "not_sent"], [x["message"] for x in db.list_logs(tid)]
        assert creator.act(tid, "publish") == ""
    r = drive(tid, ("ready", check))
    assert r["ok"] and db.get_task(tid)["state"] == "done"
    assert len(rig["pubs"]) == 1
    got = rig["pubs"][0]
    assert got["cov"] == 1 and "第一行" in got["d"] and "第二行" in got["d"] and "#遛狗" in got["d"] and "#邻里" in got["d"]
    assert got["aiOn"] == 1 and got["t"] == ("" if code == "kuaishou" else "谁来遛狗")
    assert db.get_account(aid)["last_post_ts"] and db.get_account(aid)["status"] == "idle"
    assert creator.live(tid) is None


@needs_chrome
def test_xiaohongshu_user_clicks_in_page(rig):
    """没确认过自动发的老任务：停下，用户在页面里自己点也认得。"""
    _, tid = rig["make"]("xiaohongshu")

    async def user():
        assert rig["pubs"] == []
        await rig["page"].evaluate("user()")  # 模拟用户在平台页面点
    r = drive(tid, ("ready", user))
    assert r["ok"] and db.get_task(tid)["state"] == "done" and len(rig["pubs"]) == 1


@needs_chrome
def test_no_result_never_clicks_twice(rig):
    _, tid = rig["make"]("douyin", "silent")

    def unsure():
        assert "publish" not in creator.live(tid)["actions"] and creator.act(tid, "publish")
        assert db.get_task(tid)["state"] == "posting"
        assert creator.act(tid, "sent") == ""
    drive(tid, ("ready", lambda: creator.act(tid, "publish")), ("unsure", unsure))
    assert len(rig["pubs"]) == 1 and db.get_task(tid)["state"] == "done"


@needs_chrome
def test_window_closed_after_fill_is_unconfirmed(rig):
    _, tid = rig["make"]("xiaohongshu")
    drive(tid, ("ready", lambda: rig["page"].close()))
    t = db.get_task(tid)
    assert t["state"] == "failed" and db.UNCONFIRMED_MARK in t["error"]
    assert db.bulk_task_action("resend", [tid])["skipped"]  # 批量重发跳过


@needs_chrome
def test_login_expired(rig):
    aid, tid = rig["make"]("kuaishou", "login")
    drive(tid)
    assert "重新扫码" in db.get_task(tid)["error"] and db.get_account(aid)["login_state"] == "expired"
    assert "快手" in db.list_events()[-1]["body"] or any("快手" in e["body"] for e in db.list_events())


@needs_chrome
def test_missed_step_blocks_one_click_and_timeout_is_retryable(rig, monkeypatch):
    monkeypatch.setattr(creator, "WAIT_USER_SEC", 3)
    _, tid = rig["make"]("douyin", "no_ai")

    def check():
        assert "publish" not in creator.live(tid)["actions"] and "AI 声明" in creator.live(tid)["message"]
    drive(tid, ("ready", check))
    t = db.get_task(tid)
    assert t["state"] == "failed" and db.UNCONFIRMED_MARK not in t["error"] and rig["pubs"] == []


@needs_chrome
def test_captcha_waits_for_user(rig):
    _, tid = rig["make"]("douyin", "captcha")
    drive(tid, ("verify", lambda: None), ("ready", lambda: creator.act(tid, "not_sent")))
    assert any("安全验证" in x["message"] for x in db.list_logs(tid)) and rig["pubs"] == []


@needs_chrome
def test_stop_queue_while_waiting(rig):
    _, tid = rig["make"]("douyin")

    async def main():
        job = asyncio.create_task(publisher.run_task(db.get_task(tid)))
        await _until(lambda: (creator.live(tid) or {}).get("phase") == "ready")
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
    asyncio.run(main())
    assert db.get_task(tid)["state"] == "failed" and db.UNCONFIRMED_MARK in db.get_task(tid)["error"]


# ---------- 纯逻辑 ----------
def test_browser_args_per_platform(tmpdb, monkeypatch):  # noqa: F811
    """新平台不带「降低自动化特征」的参数；视频号原来的参数不变。"""
    seen = {}

    class Stop(Exception):
        pass

    class Fake:
        chromium = None

        async def __aenter__(self):
            self.chromium = self
            return self

        async def __aexit__(self, *a):
            return False

        async def launch_persistent_context(self, **kw):
            seen["args"] = kw["args"]
            raise Stop

    monkeypatch.setattr(session, "async_playwright", Fake)

    async def go(aid):
        with pytest.raises(Stop):
            async with session.account_context(db.get_account(aid)):
                pass
    for code in ("kuaishou", "xiaohongshu"):
        asyncio.run(go(db.add_account("x", platform=code)))
        assert not any("AutomationControlled" in a for a in seen["args"])
    asyncio.run(go(tmpdb["aid"]))
    assert seen["args"] == config.CHROME_ARGS


def test_adapt_copy():
    p = platforms.get("douyin")
    r = copytext.adapt(p, "标题" * 20, "正文", "#a #b #c #d #e #f")
    assert len(r["title"]) <= 30 and r["tags"] == ["a", "b", "c", "d", "e"] and len(r["notes"]) == 2 and not r["errors"]
    k = copytext.adapt(platforms.get("kuaishou"), "标题", "正文", "")
    assert k["title"] == "" and k["descr"] == "标题\n正文"
    assert copytext.adapt(p, "日 结", "", "")["errors"] and copytext.adapt(p, "t", "加微信聊", "")["errors"]


def _plan(env, aid, **kw):
    return server._plan_rows(server.PublishIn(account_ids=[aid], asset_ids=[env["asset"]], **kw))[0][0]


def test_plan_rows(tmpdb):  # noqa: F811
    from fastapi import HTTPException
    dy = db.add_account("抖", platform="douyin")
    r = _plan(tmpdb, dy, title="{标题}好", descr="d", topics="x y", ai=True, fit=True, short_title="短", comment="hi")
    assert r["post_title"] == "a好" and r["topics"] == "#x #y" and r["ai"] and r["fit"] and not r["comment"] and not r["short_title"]
    assert any("会忽略" in n for n in r["notes"])
    for bad in (dict(as_draft=True), dict(publish_at="2099-01-01 10:00")):
        with pytest.raises(HTTPException):
            _plan(tmpdb, dy, **bad)
    s = _plan(tmpdb, tmpdb["aid"], title="x", ai=True, fit=True, descr="赚钱")  # 视频号没有单独标题，也不适配竖屏；AI 声明 0.20.0 起有
    assert (s["post_title"], s["ai"], s["fit"], s["descr"]) == ("", 1, 0, "赚钱")


def test_works_sync_allowed_for_new_platforms(tmpdb):  # noqa: F811
    aid = db.add_account("快", platform="kuaishou")
    db.set_account_state(aid, login_state="ok")
    assert server._sync_block_reason(db.get_account(aid)) == ""


def test_interrupted_ready_is_unconfirmed(tmpdb):  # noqa: F811
    dy = db.add_account("抖", platform="douyin")
    ids = [db.create_task(a, tmpdb["asset"], "", "", "", idem_key=str(a))[0] for a in (dy, tmpdb["aid"])]
    for t in ids:
        for s in ("uploading", "transcoding", "ready"):
            db.set_task_state(t, s)
    db.recover_interrupted()
    assert db.get_task(ids[0])["state"] == "failed" and db.UNCONFIRMED_MARK in db.get_task(ids[0])["error"]
    assert db.get_task(ids[1])["state"] == "ready"  # 视频号照旧


def test_upgrade_backs_up_and_keeps_rows(tmpdb):  # noqa: F811
    tid, _ = db.create_task(tmpdb["aid"], tmpdb["asset"], "", "老任务", "", idem_key="k")
    with sqlite3.connect(config.DB_PATH) as c:
        for col in ("post_title", "ai", "fit"):
            c.execute(f"ALTER TABLE tasks DROP COLUMN {col}")
    db.init_db()
    assert db.get_task(tid)["descr"] == "老任务" and db.get_task(tid)["ai"] == 0
    files = list((config.DATA / "backup").glob("*.db"))
    assert len(files) == 1
    c = sqlite3.connect(files[0])
    assert c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1
    c.close()
    db.init_db()
    assert len(list((config.DATA / "backup").glob("*.db"))) == 1  # 没有要升级的就不再备份


@pytest.mark.skipif(not media.find_ffmpeg(), reason="没有 ffmpeg")
def test_prepare_media(tmpdb):  # noqa: F811
    from PIL import Image
    tmp = tmpdb["tmp"]
    for name, size in (("h", "640x360"), ("v", "1080x1920")):
        subprocess.run([shutil.which("ffmpeg") or media.find_ffmpeg(), "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc2=s={size}:d=2:r=10",
                        "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast", str(tmp / f"{name}.mp4")], check=True)
    Image.effect_noise((400, 400), 60).save(tmp / "c.png")
    dy = platforms.get("douyin")
    v, c, notes = creator.prepare(dy, str(tmp / "h.mp4"), "ab" * 32, str(tmp / "c.png"), True)
    assert (media.probe(v)["w"], media.probe(v)["h"]) == (1080, 1920) and Image.open(c).size == (1080, 1440) and notes
    assert creator.prepare(dy, str(tmp / "v.mp4"), "cd" * 32, "", True)[0] == str(tmp / "v.mp4")  # 合规格用原片，不复制
    assert creator.prepare(dy, str(tmp / "h.mp4"), "ef" * 32, "", False)[0] == str(tmp / "h.mp4")
    (tmp / "bad.mp4").write_bytes(b"not a video")
    with pytest.raises(RuntimeError):
        creator.prepare(dy, str(tmp / "bad.mp4"), "", "", True)


@needs_chrome
def test_scan_login_flow(rig):
    """未登录（网址不变、只有登录框）→ 等扫码 → 页面变成上传页 → 记为已登录。"""
    aid, _ = rig["make"]("xiaohongshu", "login")
    db.set_account_state(aid, login_state="unknown")
    states = []

    async def main():
        job = asyncio.create_task(session.ensure_login(db.get_account(aid), wait_sec=20, on_state=states.append))
        await _until(lambda: "waiting_scan" in states)
        assert db.get_account(aid)["login_state"] == "unknown"
        await rig["page"].evaluate("document.querySelector('div').remove()")  # 模拟扫码成功，登录框消失
        return await job
    assert asyncio.run(main()) is True
    assert states == ["opening", "waiting_scan", "ok"] and db.get_account(aid)["login_state"] == "ok"
