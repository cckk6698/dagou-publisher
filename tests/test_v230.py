"""0.23.0：定时、各平台文案、核实和链接、总检查、审核提醒、评论、日历、对比、最佳时间、日报、封面、B 站和微博。

页面部分用模拟页面（全部请求拦截），证明的是流程，不是真实平台页面。
"""
import asyncio
import base64
import datetime as dt
import struct

import pytest
import test_creator as tc
from fastapi import HTTPException
from test_core import tmpdb  # noqa: F401
from test_creator import drive, needs_chrome, rig  # noqa: F401

from app import comments, copytext, creator, db, insights, platforms, precheck, schedule, server, settings, verify, works

P = platforms.PLATFORMS


def bj(**kw) -> str:
    return schedule.fmt(schedule.beijing_now() + dt.timedelta(**kw))


def row(oid, **kw):
    kw.setdefault("publish_at", bj(hours=-1))
    kw.setdefault("visible_type", 1)
    extra = {k: kw.pop(k) for k in ("url", "review_state", "review", "state") if k in kw}
    return {**works._row(oid, **kw), **extra}


def acc(code="douyin", name="小号", ok=True):
    a = db.add_account(name, platform=code)
    if ok:
        db.set_account_state(a, login_state="ok")
    return a


# ---------------- 定时 ----------------
SCHED = {
    "douyin": '<label onclick="tb.style.display=\'block\'"><input type=radio>定时发布</label><b>发布时间</b><div id=tb style="display:none"><input class=when format="yyyy-MM-dd HH:mm" value="2020-01-01 00:00"></div>',
    "xiaohongshu": '<div class="post-time-switch-container"><div class="d-switch" onclick="tb.style.display=\'block\'">开关</div></div>'
                   '<div id=tb class="d-datepicker-main" style="display:none"><input class="d-text when" value="2020-01-01 00:00"></div>',
    "kuaishou": '<label class="ant-radio-wrapper" onclick="tb.style.display=\'block\'">定时发布</label>'
                '<div id=tb style="display:none"><input class=when placeholder="选择日期时间" readonly onclick="pk.style.display=\'block\'"></div>'
                '<div id=pk class="ant-picker-dropdown" style="display:none"><button class="ant-picker-header-next-btn" onclick="mon(1)">›</button>'
                '<table><tr id=days></tr></table>'
                '<ul class="ant-picker-time-panel-column" id=hh></ul><ul class="ant-picker-time-panel-column" id=mm></ul><div class="ant-picker-ok"><button onclick="ok1()">确 定</button></div></div>'
                '''<script>var D='',T=['',''],base=new Date('%s');
function mon(k){base=new Date(base.getFullYear(),base.getMonth()+k,1);days.innerHTML='';let d=new Date(base.getFullYear(),base.getMonth(),1);
 while(d.getMonth()==base.getMonth()){let t=d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
 let c=document.createElement('td');c.className='ant-picker-cell';c.title=t;c.textContent=d.getDate();c.onclick=()=>D=t;days.appendChild(c);d.setDate(d.getDate()+1)}}
for(const [u,n,i] of [[hh,24,0],[mm,60,1]])for(let k=0;k<n;k++){let l=document.createElement('li');l.textContent=String(k).padStart(2,'0');l.onclick=()=>T[i]=l.textContent;u.appendChild(l)}
function ok1(){document.querySelector('.when').value=D+' '+T[0]+':'+T[1];pk.style.display='none'} mon(0)</script>''',
}


def with_sched(monkeypatch, back=False, name="发布"):
    old = tc.html

    def html(code, mode):
        w = SCHED[code] % bj()[:10] if code == "kuaishou" else SCHED[code]
        body = old(code, mode).replace("<button onclick=\"fetch(", w + "<button onclick=\"window.WHEN=document.querySelector('.when').value;fetch(")
        body = body.replace("body:JSON.stringify({", "body:JSON.stringify({w:window.WHEN,").replace(">发布</button>", f">{name}</button>")
        body = body.replace("<script>function user(){ ", w + "<script>function user(){ window.WHEN=document.querySelector('.when').value;")
        if back:   # 页面过一会把时间改回去
            body += "<script>setInterval(()=>{let w=document.querySelector('.when');if(w.value.startsWith('202')&&!w.value.startsWith('2020'))setTimeout(()=>w.value='2020-01-01 00:00',2500)},100)</script>"
        return body
    monkeypatch.setattr(tc, "html", html)


@needs_chrome
@pytest.mark.parametrize("code,days", [("douyin", 3), ("kuaishou", 3), ("kuaishou", 11)])
def test_schedule_is_set_read_back_and_published(rig, monkeypatch, code, days):  # noqa: F811
    with_sched(monkeypatch, name="定时发布" if code == "douyin" and days == 99 else "发布")
    when = bj(days=days)
    _, tid = rig["make"](code, publish_at=when)
    seen = []
    r = drive(tid, ("ready", lambda: (seen.append(creator.live(tid)["message"]), creator.act(tid, "publish"))))
    assert r["ok"], (r, [x["message"] for x in db.list_logs(tid)])
    assert [p["w"] for p in rig["pubs"]] == [when] and "没成功" not in seen[0]


@needs_chrome
def test_xiaohongshu_schedule_filled_then_user_clicks(rig, monkeypatch):  # noqa: F811
    with_sched(monkeypatch)
    when = bj(days=2)
    _, tid = rig["make"]("xiaohongshu", publish_at=when)

    async def user():
        assert rig["pubs"] == []
        await rig["page"].evaluate("user()")
    assert drive(tid, ("ready", user))["ok"]
    assert rig["pubs"][0]["w"] == when


@needs_chrome
def test_schedule_changed_back_is_never_published(rig, monkeypatch):  # noqa: F811
    """平台把时间改回去了：不能变成马上发。"""
    with_sched(monkeypatch, back=True)
    _, tid = rig["make"]("douyin", publish_at=bj(days=2))

    async def click():
        await asyncio.sleep(3.5)
        creator.act(tid, "publish")
        await asyncio.sleep(2)
        assert rig["pubs"] == [], "时间不对还是发了"
        creator.act(tid, "not_sent")
    r = drive(tid, ("ready", click))
    assert not r["ok"] and rig["pubs"] == []


@needs_chrome
def test_no_schedule_control_stops(rig, monkeypatch):  # noqa: F811
    _, tid = rig["make"]("douyin", publish_at=bj(days=2))   # 页面上没有定时选项
    monkeypatch.setattr(creator.Assist, "wait", _short(creator.Assist.wait))

    def look():
        assert "设定时间" in creator.live(tid)["message"] and creator.act(tid, "publish")
        creator.act(tid, "not_sent")
    drive(tid, ("ready", look))
    assert rig["pubs"] == []


def _short(real):
    async def wait(self, sel, sec=2, *a, **kw):
        return await real(self, sel, min(sec, 2), *a, **kw)
    return wait


def test_schedule_range_per_platform():
    now = schedule.beijing_now()
    t = lambda **kw: now + dt.timedelta(**kw)  # noqa: E731
    assert schedule.check_for(P["sph"], t(minutes=30), now) is None and schedule.check_for(P["sph"], t(days=29), now) is None
    assert schedule.check_for(P["douyin"], t(minutes=130), now) and schedule.check_for(P["douyin"], t(minutes=145), now) is None
    assert schedule.check_for(P["douyin"], t(minutes=130), now, creating=False) is None          # 真填的时候不再多留
    assert schedule.check_for(P["douyin"], t(days=15), now) and schedule.check_for(P["kuaishou"], t(days=13), now)
    b = (now + dt.timedelta(days=2)).replace(minute=35)
    assert schedule.check_for(P["bilibili"], b, now) is None and "倍数" in schedule.check_for(P["bilibili"], b.replace(minute=33), now)
    assert schedule.check_for(P["bilibili"], b + dt.timedelta(days=14), now)
    assert schedule.check_for(P["xiaohongshu"], t(minutes=70), now) and schedule.check_for(P["xiaohongshu"], t(days=13), now) is None


def plan(**kw):
    kw.setdefault("descr", "描述")
    return server._plan_rows(server.PublishIn(**kw))[0]


def test_plan_schedules_every_platform_and_blocks_beta(tmpdb):  # noqa: F811
    ids = [tmpdb["aid"], acc("douyin"), acc("kuaishou"), acc("xiaohongshu")]
    when = bj(days=1)
    rows = plan(account_ids=ids, asset_ids=[tmpdb["asset"]], publish_at=when, title="标题")
    assert {r["publish_at"] for r in rows} == {when} and rows[-1]["platform"] == "xiaohongshu"
    with pytest.raises(HTTPException, match="抖音"):
        plan(account_ids=ids, asset_ids=[tmpdb["asset"]], publish_at=bj(minutes=60), title="标题")
    with pytest.raises(HTTPException, match="微博"):
        plan(account_ids=[acc("weibo")], asset_ids=[tmpdb["asset"]], publish_at=when, title="标题")


# ---------------- 各平台文案 ----------------
def test_adapt_versions_and_edited_version_is_used(tmpdb):  # noqa: F811
    long = "秋天自驾山路风景太美了赶紧收藏起来以后一定要去一次的地方啊真的"
    v = asyncio.run(server.adapt(server.AdaptIn(codes=["sph", "douyin", "kuaishou", "xiaohongshu", "weibo", "bilibili"], title=long, descr="正文", topics="#一 #二 #三 #四 #五 #六")))["versions"]
    assert len(v["xiaohongshu"]["title"]) <= 20 and len(v["douyin"]["title"]) <= 30 and v["bilibili"]["title"] == long
    assert v["kuaishou"]["title"] == "" and v["kuaishou"]["descr"].startswith(long) and v["kuaishou"]["topics"].count("#") == 4
    assert v["sph"]["title"] == "" or 6 <= copytext.width(v["sph"]["title"]) <= 16 if hasattr(copytext, "width") else True
    ids = [tmpdb["aid"], acc("douyin"), acc("kuaishou")]
    opts = {c: {"title": v[c]["title"], "descr": v[c]["descr"], "topics": v[c]["topics"]} for c in ("sph", "douyin", "kuaishou")}
    opts["douyin"]["title"], opts["kuaishou"]["descr"] = "手改的标题", "手改的第一行\n第二行"
    got = {r["platform"]: r for r in plan(account_ids=ids, asset_ids=[tmpdb["asset"]], title=long, descr="正文", plat_opts=opts)}
    assert got["douyin"]["post_title"] == "手改的标题"
    assert got["kuaishou"]["descr"] == "手改的第一行\n第二行"      # 不会又把素材名或通用标题加到前面
    assert got["sph"]["short_title"] == v["sph"]["title"]


# ---------------- 总检查 ----------------
def _mp4(path, w=1080, h=1920, sec=20):
    def b(k, d):
        return struct.pack(">I4s", len(d) + 8, k) + d
    mvhd = b(b"mvhd", bytes(12) + struct.pack(">II", 1000, sec * 1000) + bytes(80))
    tkhd = b(b"tkhd", struct.pack(">I", 7) + bytes(72) + struct.pack(">II", w << 16, h << 16))
    mdia = b(b"mdia", b(b"hdlr", bytes(8) + b"vide" + bytes(13)))
    path.write_bytes(b(b"ftyp", b"isom" + bytes(4)) + b(b"moov", mvhd + b(b"trak", tkhd + mdia)) + b(b"mdat", bytes(64)))
    return str(path)


def test_precheck_reports_real_problems(tmp_path):
    base = {"fit": 0, "cover": "", "cover_src": "", "post_title": "全网最好", "short_title": "", "descr": "d", "topics": "", "comment": "", "ai": 0, "publish_at": ""}
    c = {x["name"]: x for x in precheck.check(base, _mp4(tmp_path / "a.mp4", 1280, 640, 3), {"platform": "douyin", "login_state": "expired"})}
    assert not c["登录"]["ok"] and "1280×640" in c["尺寸"]["text"] and not c["尺寸"]["ok"] and not c["时长"]["ok"] and not c["用词"]["ok"]
    assert c["封面"]["tip"] and c["AI 声明"]["tip"] and not c["用词"]["tip"]
    good = {**base, "post_title": "山路", "cover": "x", "cover_src": "通用封面 x", "ai": 1, "publish_at": "2026-12-30 20:00"}
    assert all(x["ok"] for x in precheck.check(good, _mp4(tmp_path / "b.mp4"), {"platform": "douyin", "login_state": "ok"}))
    (tmp_path / "bad.mp4").write_bytes(b"not a video")
    assert not next(x for x in precheck.check(good, str(tmp_path / "bad.mp4"), {"platform": "sph"}) if x["name"] == "视频")["ok"]


# ---------------- 核实、链接、审核提醒 ----------------
def done(aid, asset, ago=0, key="k", **kw):
    tid, _ = db.create_task(aid, asset, title="t", descr=kw.pop("descr", "秋天的山路"), topics="", idem_key=key, **kw)
    db.execute("UPDATE tasks SET state='done', updated_at=datetime('now','localtime',?) WHERE id=?", (f"-{ago} seconds", tid))
    return tid


def test_verify_links_work_once_and_alerts_missing_once(tmpdb):  # noqa: F811
    a = acc()
    t1, t2 = done(a, tmpdb["asset"], 600, "a"), done(a, tmpdb["asset"], 7200, "b", descr="另一条完全不同")
    db.save_works(a, [row("w1", descr="秋天的山路 #旅行", publish_at=bj(seconds=-600), url="https://www.douyin.com/video/w1"),
                      row("w2", descr="很久以前的作品", publish_at=bj(days=-30))], 2, True)
    assert verify.after_sync(a) == {"ok": [t1], "missing": [t2]}
    assert verify.after_sync(a) == {"ok": [], "missing": []}
    got = {t["id"]: t for t in db.list_tasks()}
    assert got[t1]["work_url"].endswith("/w1") and got[t1]["verify"] == "ok" and got[t2]["verify"] == "missing"
    assert len([e for e in db.list_events() if e["kind"] == "review"]) == 1
    db.save_works(a, [row("w3", descr="另一条完全不同", publish_at=bj(seconds=-7100))], 1, False)     # 审核完才出现
    assert verify.after_sync(a, False)["ok"] == [t2]


def test_partial_sync_never_says_missing(tmpdb):  # noqa: F811
    a = acc()
    done(a, tmpdb["asset"], 7200)
    assert verify.after_sync(a, complete=False)["missing"] == []


def test_review_alert_only_for_changes(tmpdb):  # noqa: F811
    a = acc()
    old = row("o", publish_at=bj(days=-60), review_state="rejected")
    r = db.save_works(a, [old, row("n", descr="新的")], 2, True)
    assert r["bad"] == []                                                       # 早就没过的旧作品不翻出来提醒
    r = db.save_works(a, [old, row("n", descr="新的", review_state="limited", review="搬运")], 2, True)
    assert [x["object_id"] for x in r["bad"]] == ["n"] and verify.alert_review(a, r["bad"]) == 1 and verify.alert_review(a, r["bad"]) == 0
    e = db.list_events()[0]
    assert "限流" in e["title"] and "搬运" in e["body"]


# ---------------- 评论 ----------------
def test_comments_store_seen_and_list(tmpdb):  # noqa: F811
    a = acc()
    db.save_works(a, [row("w", comments=2)], 1, True)
    assert [w["object_id"] for w in comments.changed_works(a)] == ["w"]
    R = comments._row
    first = [R("1", "甲", "旧的", bj(days=-9)), R("2", "乙", "新的", bj()), R("3", "小号", "自己回的", bj(), parent="2", mine=True)]
    assert comments.store(a, "w", first, 2, True) == 1 and comments.changed_works(a) == []
    assert comments.store(a, "w", first, 2, False) == 0                         # 重复读不算新的
    top = comments.listing([a])
    assert {c["comment_id"] for c in top} == {"1", "2"} and next(c for c in top if c["comment_id"] == "2")["subs"][0]["text"] == "自己回的"
    assert [c["comment_id"] for c in comments.listing([a], unread=True)] == ["2"]
    asyncio.run(server.comments_seen(server.SeenIn(ids=None)))
    assert comments.listing([a], unread=True) == []


def test_reply_sends_once_and_unsure_is_not_resent(tmpdb, monkeypatch):  # noqa: F811
    from contextlib import asynccontextmanager
    a, sent = acc(), []
    comments.store(a, "w", [comments._row("1", "甲", "问", bj())], 1, True)
    cid = db.q1("SELECT id FROM comments")["id"]

    @asynccontextmanager
    async def ctx(*_a, **_k):
        yield type("C", (), {"pages": [object()]})()

    async def reply(_page, _acc, i, text, dry=False):
        sent.append((i, text))
        if text == "不明":
            raise comments.CommentsError(comments.UNSURE)
    monkeypatch.setattr(server.session, "account_context", ctx)
    monkeypatch.setattr(server.comments, "reply", reply)

    async def go(text):
        await server.reply_comment(cid, server.ReplyIn(text=text))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if db.q1("SELECT reply_state s FROM comments")["s"] != "sending":
                break
        return db.q1("SELECT reply_state s FROM comments")["s"]
    assert asyncio.run(go("你好")) == "done" and asyncio.run(go("不明")) == "unsure"
    with pytest.raises(HTTPException, match="上一次可能已经发出去了"):
        asyncio.run(server.reply_comment(cid, server.ReplyIn(text="不明")))
    with pytest.raises(HTTPException):
        asyncio.run(server.reply_comment(cid, server.ReplyIn(text="  ")))
    assert sent == [(cid, "你好"), (cid, "不明")]


# ---------------- 日历、对比、最佳时间、日报 ----------------
def test_calendar_counts_each_post_once(tmpdb):  # noqa: F811
    a, b = acc(), acc("kuaishou", "空号")
    t = done(a, tmpdb["asset"], 60, "a")
    db.save_works(a, [row("w1", descr="秋天的山路", publish_at=bj(seconds=-60)), row("w2", descr="定时", publish_at=bj(days=1), state="scheduled")], 2, True)
    verify.after_sync(a)
    db.create_task(a, tmpdb["asset"], title="q", descr="d", topics="", idem_key="q", publish_at=bj(days=2))
    assert db.get_task(t)["work_id"] == "w1"
    c = insights.calendar(bj()[:10], 5)
    me, empty = (next(x for x in c["accounts"] if x["id"] == i) for i in (a, b))
    assert [[x["kind"] for x in me["days"].get(d, [])] for d in c["days"][:3]] == [["done"], ["scheduled"], ["queued"]]
    assert empty["empty"] == 5 and empty["days"] == {}


def test_compare_same_file_and_never_mixes(tmpdb):  # noqa: F811
    a, b = acc(), acc("kuaishou")
    ta, tb = done(a, tmpdb["asset"], 60, "a", descr="甲"), done(b, tmpdb["asset"], 60, "b", descr="乙")
    db.save_works(a, [row("a1", descr="甲", views=5), row("a2", descr="山路上的日落", duration=30, views=1), row("a3", descr="毫不相干", duration=30)], 3, True)
    db.save_works(b, [row("b1", descr="乙", views=9), row("b2", descr="山路上的日落！#话题", duration=31, views=2)], 2, True)
    db.execute("UPDATE tasks SET work_id='a1' WHERE id=?", (ta,))
    db.execute("UPDATE tasks SET work_id='b1' WHERE id=?", (tb,))
    got = sorted(sorted(w["object_id"] for w in g["works"]) for g in insights.compare())
    assert got == [["a1", "b1"], ["a2", "b2"]]
    assert next(g for g in insights.compare() if g["views"] == 14)["best"] == "kuaishou"


def test_best_time_needs_data_then_suggests(tmpdb):  # noqa: F811
    a, day = acc(), schedule.beijing_now().date()
    at = lambda d, h: f"{day - dt.timedelta(days=d)} {h:02d}:10"  # noqa: E731
    db.save_works(a, [row(f"x{i}", publish_at=at(i + 2, 9), views=10) for i in range(4)], 4, True)
    r = next(x for x in insights.best_times() if x["id"] == a)
    assert r["need"] == 6 and "best" not in r
    db.save_works(a, [row(f"x{i}", publish_at=at(i + 2, 9 if i % 2 else 20), views=10 if i % 2 else 100) for i in range(12)], 12, True)
    r = next(x for x in insights.best_times() if x["id"] == a)
    assert r["best"] == 20 and "20:00" in r["tip"]
    nxt = insights.next_slot(20, P["douyin"])
    assert nxt.endswith("20:30") and schedule.check_for(P["douyin"], schedule.parse(nxt)) is None


def test_daily_report_text_and_time(tmpdb):  # noqa: F811
    a = acc()
    done(a, tmpdb["asset"], 5)
    db.save_works(a, [row("w", views=7, review_state="rejected", review="有二维码", descr="山路")], 1, True)
    comments.store(a, "w", [comments._row("1", "甲", "问", bj())], 1, True)
    r = insights.daily_report()
    assert "发出 1 条" in r["body"] and "播放 7" in r["body"] and "有二维码" in r["body"] and "1 条新评论" in r["body"] and "明天还空着" in r["body"]
    s, d = {**settings.defaults(), "daily_at": "21:00"}, dt.datetime(2026, 12, 24, 20, 59, tzinfo=schedule.BJ)
    assert insights.daily_due(s, d) == "" and insights.daily_due(s, d + dt.timedelta(minutes=2)) == "2026-12-24"
    assert insights.daily_due({**s, "daily_on": False}, d + dt.timedelta(hours=1)) == ""


# ---------------- 封面 ----------------
def test_cover_saved_and_picked_per_platform(tmpdb):  # noqa: F811
    jpg = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8\xff" + bytes(50)).decode()
    aid = tmpdb["asset"]
    asyncio.run(server.save_cover(aid, server.CoverIn(images={"3x4": jpg, "4x3": jpg, "16x9": jpg})))
    ids = [tmpdb["aid"], acc("douyin"), acc("bilibili"), acc("weibo")]
    got = {r["platform"]: r["cover"].replace("\\", "/").rsplit("/", 1)[-1] for r in plan(account_ids=ids, asset_ids=[aid], title="标题")}
    assert got == {"sph": "3x4.jpg", "douyin": "3x4.jpg", "bilibili": "4x3.jpg", "weibo": "3x4.jpg"}
    for bad in ({"3x4": "data:image/png;base64,AAAA"}, {"../x": jpg, "3x4": jpg}, {"4x3": jpg}):
        with pytest.raises(HTTPException):
            asyncio.run(server.save_cover(aid, server.CoverIn(images=bad)))
    asyncio.run(server.drop_cover(aid))
    assert plan(account_ids=ids[:1], asset_ids=[aid])[0]["cover"] == ""


# ---------------- B 站、微博 ----------------
def test_bilibili_and_weibo_post_by_themselves(tmpdb):  # noqa: F811
    for c in ("bilibili", "weibo"):
        assert P[c].one_click
    rows = plan(account_ids=[acc("bilibili"), acc("weibo"), acc("douyin")], asset_ids=[tmpdb["asset"]], title="标题", topics="#一 #二")
    assert [r["one_click"] for r in rows] == [True, True, True]
    assert all((server.config.ROOT if hasattr(server.config, "ROOT") else __import__("pathlib").Path(server.__file__).parents[1]).joinpath("web", "platforms", f"{c}.svg").is_file() for c in ("bilibili", "weibo"))


# ---------------- 评论页（模拟页面） ----------------
SPH_PAGE = """<meta charset=utf-8><div id=l></div><div id=c></div><script>
const W=[['e1','甲作品'],['e2','乙作品']];
fetch('/cgi/post/post_list',{method:'POST'}).then(r=>r.json()).then(()=>W.forEach(([i,t])=>{let d=document.createElement('div');d.className='feed-title';d.textContent=t;
 d.onclick=()=>fetch('/cgi/comment/comment_list',{method:'POST',body:JSON.stringify({exportId:i})}).then(r=>r.json()).then(b=>{c.innerHTML='';b.data.comment.forEach(x=>{let e=document.createElement('div');e.className='comment-item';
 e.innerHTML=`<span class=comment-user-name>${x.commentNickname}</span><span class=comment-content>${x.commentContent}</span><div class=comment-actions><div class=action-item onclick="this.closest('.comment-item').querySelector('.comment-create-wrap').style.display='block'"><i class=weui-icon-outlined-comment>回</i></div></div>
 <div class=comment-create-wrap style="display:none"><textarea class=create-input></textarea><div class="tag-wrap primary" onclick="fetch('/cgi/comment/create_comment',{method:'POST',body:this.previousSibling.value})">发送</div></div>`;c.appendChild(e)})});
 l.appendChild(d)}))</script>"""


def desk(answer, text="谢谢", who=("甲", "在哪里"), dup=False):
    """answer：平台对发送的回答；None = 不回答；'close' = 窗口关了。返回 (结果或异常文字, 发出去的内容)。"""
    from playwright.async_api import async_playwright
    sent = []

    async def main():
        async with async_playwright() as pw:
            b = await pw.chromium.launch(channel="chrome", headless=True)
            page = await b.new_page()

            async def handle(route):
                u = route.request.url
                if "post_list" in u:
                    return await route.fulfill(json={"data": {"list": [{"exportId": "e1"}, {"exportId": "e2"}]}})
                if "comment_list" in u:
                    one = {"commentId": "c1", "commentNickname": who[0], "commentContent": who[1], "commentCreatetime": 1}
                    return await route.fulfill(json={"data": {"comment": [one, {**one, "commentId": "c2", **({} if dup else {"commentContent": "别的"})}]}})
                if "create_comment" in u:
                    sent.append(route.request.post_data)
                    if answer == "close":
                        return await page.close()
                    return None if answer is None else await route.fulfill(json=answer)
                await route.fulfill(content_type="text/html", body=SPH_PAGE)
            await page.route("**/*", handle)
            a = db.get_account(1)
            cid = db.q1("SELECT id FROM comments WHERE comment_id='c1'")["id"]
            try:
                return await comments.reply(page, a, cid, text)
            except comments.CommentsError as e:
                return str(e)
            finally:
                await b.close()
    return asyncio.run(main()), sent


@needs_chrome
def test_reply_page_flow(tmpdb, monkeypatch):  # noqa: F811
    monkeypatch.setattr(comments, "SEND_SEC", 3)
    db.save_works(1, [row("e1", comments=2)], 1, True)
    comments.store(1, "e1", [comments._row("c1", "甲", "在哪里", bj())], 2, True)
    assert desk({"errCode": 0}) == ("平台返回成功", ["谢谢"])
    r, sent = desk({"errCode": 7, "errMsg": "太频繁"})
    assert "没有接受" in r and "太频繁" in r and comments.UNSURE not in r and len(sent) == 1
    for a in (None, "close"):                                    # 不知道结果的一律当「可能发出去了」
        r, sent = desk(a)
        assert comments.UNSURE in r and len(sent) == 1
    r, sent = desk({"errCode": 0}, dup=True)
    assert "分不清" in r and sent == []
