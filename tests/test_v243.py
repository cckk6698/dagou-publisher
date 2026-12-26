"""0.24.3：B 站、微博自动选分区 / 分类和类型，填全了自动发；选不上、没勾 AI、平台不收就停下。"""
import json

import pytest

import tests.test_creator as tc
from app import creator, db, settings
from tests.test_core import tmpdb  # noqa: F401
from tests.test_creator import drive, needs_chrome, rig  # noqa: F401
from tests.test_v231 import body_of

GOOD = {"bilibili": {"code": 0, "data": {"bvid": "BV1"}}, "weibo": {"ok": 1, "data": {}}}
BAD = {"bilibili": {"code": 21020, "message": "投稿过于频繁"}, "weibo": {"ok": 0, "message": "内容重复"}}
BOTH = pytest.mark.parametrize("code", ["bilibili", "weibo"])


def make(rig, monkeypatch, code, answer=None, page=None, **kw):  # noqa: F811
    body = body_of(code, **(page or {}))
    monkeypatch.setattr(tc, "html", lambda *_: body)
    monkeypatch.setitem(tc.DONE, code, "/__no")
    rig["answer"] = json.dumps(answer or GOOD[code], ensure_ascii=False)
    return rig["make"](code, "auto", **{"auto": 1, **kw})[1]


def logs(tid):
    return " | ".join(x["message"] for x in db.list_logs(tid))


@needs_chrome
@BOTH
@pytest.mark.parametrize("first,want", [("life", {"bilibili": "生活兴趣", "weibo": "生活 - 生活百科"}), ("know", {"bilibili": "知识", "weibo": "知识 - 科学科普"})])
def test_filled_and_posted_once(rig, monkeypatch, code, first, want):  # noqa: F811
    assert settings.save({"category_first": first}) == []
    tid = make(rig, monkeypatch, code)
    assert drive(tid)["ok"], logs(tid)
    assert len(rig["pubs"]) == 1 and db.get_task(tid)["state"] == "done" and "回答发布成功" in logs(tid)
    got = rig["pubs"][0]
    assert got["zone"] == want[code] and "AI生成" in got["st"] and got.get("k", True)


@needs_chrome
@BOTH
def test_no_life_falls_back_to_knowledge(rig, monkeypatch, code):  # noqa: F811
    tid = make(rig, monkeypatch, code, page={"names": ["游戏", "知识"]})
    assert drive(tid)["ok"], logs(tid)
    assert rig["pubs"][0]["zone"].startswith("知识")


@needs_chrome
@BOTH
@pytest.mark.parametrize("why", ["none", "no_ai", "ai_gone", "stuck"])
def test_stops_for_user_and_never_posts(rig, monkeypatch, code, why):  # noqa: F811
    if why == "stuck" and code == "weibo":
        pytest.skip("只做了 B 站的模拟")
    page = {"none": {"names": ["游戏"]}, "stuck": {"stuck": True}}.get(why)
    tid = make(rig, monkeypatch, code, page=page, ai=0 if why == "no_ai" else 1)
    if why == "ai_gone":
        real = body_of(code).replace("AI生成", "别的")
        monkeypatch.setattr(tc, "html", lambda *_: real)
    seen = {}

    def look():
        seen.update(creator.live(tid))
        assert creator.act(tid, "publish")   # 软件里也点不了
        creator.act(tid, "not_sent")
    drive(tid, ("ready", look))
    assert rig["pubs"] == [] and "publish" not in seen["actions"]
    assert {"none": "没有找到生活、科普、知识这几类", "no_ai": "要你自己选一项", "ai_gone": "勾选 AI 声明", "stuck": "分类没有选上"}[why] in seen["message"], seen["message"]


@needs_chrome
@BOTH
def test_refused_says_why_and_clicks_once(rig, monkeypatch, code):  # noqa: F811
    monkeypatch.setattr(creator, "RESULT_SEC", 20)
    tid = make(rig, monkeypatch, code, answer=BAD[code])
    seen = {}

    def look():
        seen.update(creator.live(tid))
        creator.act(tid, "not_sent")
    drive(tid, ("unsure", look))
    assert len(rig["pubs"]) == 1 and BAD[code]["message"] in seen["message"] and "publish" not in seen["actions"]


@needs_chrome
@BOTH
def test_user_clicks_in_page_is_seen(rig, monkeypatch, code):  # noqa: F811
    """老任务没带「自动发」：停下，用户在平台页面里自己点，也能认出发好了，不用再登记。"""
    tid = make(rig, monkeypatch, code, auto=0)
    word = "立即投稿" if code == "bilibili" else "发布"
    r = drive(tid, ("ready", lambda: rig["page"].get_by_text(word, exact=True).last.click()))
    assert r["ok"] and "回答发布成功" in logs(tid) and len(rig["pubs"]) == 1


@needs_chrome
def test_category_changed_by_page_is_caught(rig, monkeypatch):  # noqa: F811
    tid = make(rig, monkeypatch, "bilibili", auto=0)

    async def swap():
        await rig["page"].evaluate("zone.textContent='影视'")
        creator.act(tid, "publish")
        await tc._until(lambda: "被页面改成了" in creator.live(tid)["message"])
        creator.act(tid, "not_sent")
    drive(tid, ("ready", swap))
    assert rig["pubs"] == []


def test_setting_checked(tmpdb):  # noqa: F811
    assert settings.categories() == ("生活", "科普", "知识")
    assert settings.save({"category_first": "别的"}) and settings.categories()[0] == "生活"
    assert settings.save({"category_first": "know"}) == [] and settings.categories()[0] == "科普"
