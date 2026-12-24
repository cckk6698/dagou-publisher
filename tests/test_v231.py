"""0.23.1：B 站、微博。页面认不出时不能误报登录失效、不能关窗口、不能替用户点发布；整套填写按 2026-12-24 的真实页面做成模拟页。"""
import asyncio
import dataclasses
import datetime as dt

import pytest
from playwright.async_api import async_playwright

import tests.test_creator as tc
from app import config, creator, db, platforms, schedule, session  # noqa: F401
from tests.test_core import tmpdb  # noqa: F401
from tests.test_creator import drive, needs_chrome, rig  # noqa: F401


@pytest.fixture()
def beta(monkeypatch):
    """当成还没核验过的平台：以后再加新平台时走的就是这条路。"""
    for c in ("bilibili", "weibo"):
        monkeypatch.setitem(platforms.PLATFORMS, c, dataclasses.replace(platforms.get(c), beta=True, tag_style="#{}#" if c == "weibo" else ""))
        monkeypatch.delitem(session.SEL[c], "upload_first", raising=False)
        monkeypatch.delitem(session.SEL[c], "tag_old", raising=False)


HEAD = "<meta charset=utf-8><title>x</title>"
FORM = {"bilibili": '<input placeholder="请输入稿件标题"><div class="ql-editor" contenteditable="true"></div><input placeholder="按回车键Enter创建标签" onkeydown="if(event.key==\'Enter\'){let s=document.createElement(\'p\');s.className=\'label-item-v2-content\';s.textContent=this.value;old.append(s);this.value=\'\'}"><div id=old class=tag-pre-wrp></div>',
        "weibo": '<input placeholder="填写标题（0～30个字）"><textarea placeholder="有什么新鲜事想分享给大家？"></textarea>'}


def page(code, mode):
    form = "<p>这里换了写法</p>" if mode == "changed" else FORM[code] + ("" if mode == "noword" else "<p>上传完成</p>")
    return f"""{HEAD}<p>投稿视频，把文件拖进来</p><input type=file accept="video/mp4" onchange="f.style.display='block'">
<div id=f style="display:none">{form}<button onclick="fetch('/__pub',{{method:'POST',body:'{{}}'}})">发布</button></div>"""


@needs_chrome
@pytest.mark.parametrize("code", ["bilibili", "weibo"])
def test_login_seen_without_upload_button(beta, code):
    p = platforms.get(code)

    async def main():
        async with async_playwright() as pw:
            b = await pw.chromium.launch(executable_path=str(config.find_chrome()))
            pg = await b.new_page()
            body = {"t": f"{HEAD}<p>创作中心，欢迎回来，点这里投稿</p>"}
            await pg.route("**/*", lambda r: r.fulfill(content_type="text/html", body=body["t"]))
            out = []
            for url, t in ((p.home_url, body["t"]), (p.home_url, f"{HEAD}<p>请先立即登录再继续投稿</p>"), (p.home_url, HEAD),
                           (f"https://{p.host}/别的页", body["t"]), (f"https://{p.host}/newlogin?url={p.home_url}", body["t"])):
                body["t"] = t
                await pg.goto(url)
                out.append(await creator.login_status(pg, p))
            await pg.goto(platforms.get("douyin").home_url)   # 核验过的平台照旧：看不到上传入口不算登录
            body["t"] = f"{HEAD}<p>创作中心，欢迎回来，点这里投稿</p>"
            await pg.goto(platforms.get("douyin").home_url)
            out.append(await creator.login_status(pg, platforms.get("douyin")))
            await b.close()
            return out
    assert asyncio.run(main()) == ["ok", "need_scan", "unknown", "unknown", "need_scan", "unknown"]


@needs_chrome
@pytest.mark.parametrize("code", ["bilibili", "weibo"])
@pytest.mark.parametrize("mode", ["ok", "changed", "noword"])
def test_beta_stops_for_user(rig, beta, monkeypatch, code, mode):  # noqa: F811
    monkeypatch.setattr(tc, "html", page)
    monkeypatch.setitem(tc.DONE, code, "/__no")
    monkeypatch.setattr(creator, "BETA_FORM_SEC", 2)
    monkeypatch.setattr(creator, "BETA_UPLOAD_SEC", 2)
    _, tid = rig["make"](code, mode, ai=0, cover="", auto=1)
    seen = {}

    def look():
        seen.update(creator.live(tid))
        creator.act(tid, "not_sent") if hasattr(creator, "act") else setattr(creator.LIVE[tid], "action", "not_sent")
    drive(tid, ("ready", look))
    assert rig["pubs"] == []
    msg = seen["message"]
    assert {"ok": "填好了", "changed": "没认出填写的地方", "noword": "没认出视频传完没有"}[mode] in msg, msg
    if mode == "ok":
        assert "没成功" not in msg


BILI = HEAD + """<input type=file accept=".mp4" onchange="f.style.display='block';setTimeout(()=>note.style.display='block',400)">
<div id=note class=videoup-notification-dialog style="display:none;position:fixed;inset:0;background:#0008;z-index:9"><button onclick="note.style.display='none'">知道了</button></div>
<div id=f style="display:none"><p>上传完成</p>
<div class=cover-module-main><div class=cover-slot onclick="ed.style.display='block'"><span id=slot>添加封面</span></div></div>
<div id=ed class=cover-editor style="display:none"><input type=file accept="image/png, image/jpeg"><div class="sync ratio_4_3"><label class="bcc-checkbox">同步<input type=checkbox id=both></label></div>
 <div>取消</div><div class="button submit" onclick="if(both.checked){ed.style.display='none';slot.textContent=''}">完成</div></div>
<input placeholder="请输入稿件标题">
<div class=tag-pre-wrp id=tags><div class=label-item-v2-container><p class=label-item-v2-content>平台猜的</p><svg width=10 height=10 class=close onclick="this.parentElement.remove()"><rect width=10 height=10 /></svg></div></div>
<input placeholder="按回车键Enter创建标签" onkeydown="if(event.key=='Enter'){tags.insertAdjacentHTML('beforeend','<div class=label-item-v2-container><p class=label-item-v2-content>'+this.value+'</p></div>');this.value=''}">
<div class=statement-main><h3>创作声明</h3><input id=st class=bcc-select-input-inner readonly onclick="ul.style.display='block'"><ul id=ul style="display:none"><li onclick="st.value='内容无需标注'">内容无需标注</li><li onclick="st.value=this.innerText;ul.style.display='none'"><span>含AI生成内容</span></li></ul></div>
<div class="ql-editor" contenteditable="true"></div>
<div class=time-container><h3>定时发布</h3><div class=switch-container onclick="this.classList.add('switch-container-active');tp.style.display='block'" style="width:40px;height:20px;background:#aaa"></div>
<div class=time-picker id=tp style="display:none"><div class=date-picker-timezone-wrp><input value="ZONE"></div>
<div class=date-picker-date onclick="cal()"><p class=date-show id=dd>2020-01-01</p></div><div id=dc></div><div class=date-picker-timer onclick="clock()"><p class=date-show id=tt>00:00</p></div><div id=tc></div></div></div>
<button onclick="fetch('/__pub',{method:'POST',body:'{}'})">立即投稿</button></div><script>
let cur=new Date(NOWY,NOWM-1,1);const z=n=>String(n).padStart(2,'0');
function cal(){let y=cur.getFullYear(),m=cur.getMonth()+1,h='';for(let i=1;i<=new Date(y,m,0).getDate();i++)h+=`<div class=date-picker-body-item onclick="dd.textContent='${y}-${z(m)}-${z(i)}';dc.innerHTML=''"> ${i} </div>`;
 dc.innerHTML=`<div class=date-picker-container><p class=date-picker-nav-title>${y}年${m}月</p><svg width=10 height=10 class=next-btn-month onclick="cur=new Date(${y},${m},1);cal()"><rect width=10 height=10 /></svg><div class=date-wrp>${h}</div></div>`}
function clock(){const col=(n,s,k)=>'<div class=time-picker-panel-select-wrp>'+[...Array(n).keys()].map(i=>`<span class=time-picker-panel-select-item onclick="let t=tt.textContent.split(':');t[${k}]='${z(i*s)}';tt.textContent=t.join(':')">${z(i*s)}</span>`).join(' ')+'</div>';
 tc.innerHTML='<div class=time-picker-container>'+col(24,1,0)+col(12,5,1)+'</div>'}</script>"""

WEIBO = HEAD + """<button id=up>上传视频</button><input type=file id=vf accept="image/*, video/mp4" style="display:none" onchange="f.style.display='block'"><script>setTimeout(()=>up.onclick=()=>vf.click(),3000)</script>
<div id=f style="display:none"><p>上传完成</p><input placeholder="填写标题（0～30个字）"><a href="#" onclick="cf.click();return false">上传封面</a><input type=file id=cf accept="image/*" style="display:none" onchange="lay.style.display='block'">
<div id=lay class=wbpro-layer style="display:none">编辑封面<div class=wb_cropper></div><button onclick="lay.style.display='none';okc.textContent='封面好了'">完成</button></div><p id=okc></p>
<textarea placeholder="有什么新鲜事想分享给大家？"></textarea><span class=woo-pop-ctrl onclick="pop.style.display='block'"><div id=sm>内容声明 </div></span><div id=pop style="display:none"><button onclick="sm.textContent='内容由AI生成';pop.style.display='none'">内容由AI生成</button></div>
<button onclick="fetch('/__pub',{method:'POST',body:'{}'})">发布</button></div>"""


def full(rig, monkeypatch, code, zone="(UTC+08:00) Beijing", **kw):  # noqa: F811
    now = schedule.beijing_now()
    body = (BILI.replace("ZONE", zone).replace("NOWY", str(now.year)).replace("NOWM", str(now.month)) if code == "bilibili" else WEIBO)
    monkeypatch.setattr(tc, "html", lambda *_: body)
    monkeypatch.setitem(tc.DONE, code, "/__no")
    _, tid = rig["make"](code, "full", auto=1, **kw)
    seen = {}

    async def look():
        seen.update(creator.live(tid))
        seen["page"] = await rig["page"].evaluate("({dd:(window.dd||{}).textContent,tt:(window.tt||{}).textContent,st:(window.st||{}).value,sm:(window.sm||{}).textContent,okc:(window.okc||{}).textContent,"
                                                  "tags:[...document.querySelectorAll('.label-item-v2-content')].map(e=>e.textContent),txt:(document.querySelector('textarea')||{}).value})")
        creator.act(tid, "not_sent")
    drive(tid, ("ready", look))
    assert rig["pubs"] == []
    return seen


@needs_chrome
@pytest.mark.parametrize("days", [2, 14])
def test_bilibili_whole_form(rig, monkeypatch, days):  # noqa: F811
    when = (schedule.beijing_now() + dt.timedelta(days=days)).replace(hour=21, minute=35)
    r = full(rig, monkeypatch, "bilibili", publish_at=schedule.fmt(when))
    assert "没成功" not in r["message"] and "创作声明" in r["message"], r["message"]
    assert (r["page"]["dd"] + " " + r["page"]["tt"], r["page"]["st"], r["page"]["tags"]) == (schedule.fmt(when), "含AI生成内容", ["遛狗", "邻里"])


@needs_chrome
def test_bilibili_other_time_zone_is_not_touched(rig, monkeypatch):  # noqa: F811
    r = full(rig, monkeypatch, "bilibili", zone="(UTC-08:00) Pacific", publish_at=schedule.fmt((schedule.beijing_now() + dt.timedelta(days=2)).replace(minute=0)))
    assert "不是北京时间" in r["message"] and r["page"]["tt"] == "00:00"


@needs_chrome
def test_weibo_whole_form(rig, monkeypatch):  # noqa: F811
    r = full(rig, monkeypatch, "weibo")
    assert "没成功" not in r["message"] and "类型" in r["message"], r["message"]
    assert r["page"]["sm"] == "内容由AI生成" and r["page"]["okc"] == "封面好了" and "#遛狗# #邻里#" in r["page"]["txt"] and "第一行" in r["page"]["txt"]
