"""0.19.1：密钥加密、企业微信智能机器人（本机假服务器）、平台报错说明、频率、排队原因、视频号验证时不关窗口。"""
import asyncio
import json
import sqlite3
import time

import websockets

from app import config, creator, db, notify, publisher, secretbox, server, session, settings, wecombot
from tests.test_core import tmpdb  # noqa: F401
from tests.test_v18 import FS, code, run

BOT, SEC = "aibBOTID_1234567890", "SecretValue_abcdefghijk1234"


def raw_db() -> str:
    c = sqlite3.connect(config.DB_PATH)
    try:
        return json.dumps(c.execute("SELECT * FROM settings").fetchall(), ensure_ascii=False) + str(c.execute("SELECT password FROM proxies").fetchall())
    finally:
        c.close()


# ---------- 密钥 ----------
def test_keys_encrypted_and_old_ones_converted(tmpdb):  # noqa: F811
    db.put_settings({"webhooks": [{"id": "a", "kind": "feishu", "url": FS, "secret": "OLDSECRET", "name": "", "on": True}]})
    db.execute("INSERT INTO proxies(label, server, username, password) VALUES('x','http://1.2.3.4:80','u','OLDPASS')")
    assert "OLDSECRET" in raw_db()
    assert settings.seal_old() == 2 and settings.seal_old() == 0
    pid = db.add_proxy("y", "http://1.2.3.4:81", "u", "NEWPASS")
    assert not any(k in raw_db() for k in ("OLDSECRET", "abcdefgh1234", "OLDPASS", "NEWPASS"))
    assert settings.get_bot("a")["secret"] == "OLDSECRET" and settings.get_bot("a")["url"] == FS
    assert session._proxy_args({"proxy_id": pid})["password"] == "NEWPASS"


def test_key_from_other_computer(tmpdb, monkeypatch):  # noqa: F811
    r = run(server.save_bot(server.BotIn(kind="feishu", url=FS, secret="S1")))["bot"]
    before = raw_db()
    with monkeypatch.context() as m:
        m.setattr(secretbox, "_crypt", lambda *a: (_ for _ in ()).throw(OSError("x")))
        pub = run(server.get_settings())["settings"]["webhooks"][0]
        assert pub["broken"] and "dpapi" not in json.dumps(pub)
        assert "重新填" in run(server.test_bot(r["id"]))["error"] and raw_db() == before   # 不清掉原值
    assert settings.get_bot(r["id"])["secret"] == "S1"


# ---------- 平台报错、长度、频率 ----------
def test_replies_explained():
    p = notify.parse_reply
    assert "签名" in p("feishu", 400, b'{"code":19021,"msg":"sign match fail"}') and "关键词" in p("feishu", 200, b'{"code":19024}')
    assert "移出群" in p("wecom", 200, b'{"errcode":93000,"errmsg":"invalid webhook url"}')
    assert p("feishu", 200, b'{"StatusCode":0,"code":0}') == "" and p("feishu", 502, b"<html>") == "HTTP 502" and p("feishu", 500, b'{"code":0}')


def test_long_and_at_all():
    for k in ("feishu", "wecom", "dingtalk"):
        b = json.dumps(notify.build_request({"kind": k, "url": "u"}, '<at user_id="all">x</at> <@all> ' + "字" * 20000)[1], ensure_ascii=False)
        assert len(b.encode()) < (2200 if k == "wecom" else 20000) and "<at" not in b and "<@" not in b


def test_spacing(tmpdb, monkeypatch):  # noqa: F811
    monkeypatch.setattr(notify, "GAPS", {"feishu": 0.3})
    h, t0 = {"id": "sp", "kind": "feishu", "url": FS}, time.monotonic()
    ok = lambda u, b: (200, b'{"code":0}')  # noqa: E731

    async def three():
        for _ in range(3):
            assert await notify.send_webhook(h, "x", ok) == ""
    run(three())
    assert time.monotonic() - t0 >= 0.55


# ---------- 企业微信智能机器人 ----------
class Fake:
    """照官方文档 101463 的格式回应。"""

    def __init__(self):
        self.subs, self.sent, self.live, self.mute = 0, [], None, False

    async def handler(self, ws):
        async for raw in ws:
            j = json.loads(raw)
            rid, b, err = j["headers"]["req_id"], j.get("body") or {}, 0
            if j["cmd"] == "aibot_subscribe":
                self.subs += 1
                self.live = ws
                err = 0 if (b["bot_id"], b["secret"]) == (BOT, SEC) else 853000
            elif j["cmd"] == "aibot_send_msg":
                if self.mute:
                    continue
                self.sent.append(b)
            await ws.send(json.dumps({"headers": {"req_id": rid}, "errcode": err, "errmsg": "ok" if not err else "invalid bot_id or secret, hint: [1], from ip: 1.1.1.1"}))

    async def push(self, cmd, body):
        await self.live.send(json.dumps({"cmd": cmd, "headers": {"req_id": "srv"}, "body": body}))


def with_fake(monkeypatch, fn):
    async def go():
        f = Fake()
        async with websockets.serve(f.handler, "127.0.0.1", 0) as srv:
            monkeypatch.setattr(wecombot, "URL", f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}")
            monkeypatch.setattr(wecombot, "BACKOFF", (0.1,))
            try:
                await fn(f)
            finally:
                await wecombot.sync([])
    run(go())


async def until(cond, sec=5):
    end = time.monotonic() + sec
    while not cond():
        assert time.monotonic() < end, "等不到"
        await asyncio.sleep(0.02)


def test_wecom_ai_whole_way(tmpdb, monkeypatch, caplog):  # noqa: F811
    caplog.set_level("DEBUG")

    async def fn(f):
        bid = (await server.save_bot(server.BotIn(kind="wecom_ai", app_id=BOT, secret=SEC, openid="坏人塞的")))["bot"]["id"]
        await until(lambda: wecombot.info(bid)["state"] == "ok")
        assert "会话" in (await server.test_bot(bid))["error"] and not f.sent
        t = asyncio.create_task(server.listen_bot(bid))
        await asyncio.sleep(0.2)
        await f.push("aibot_msg_callback", {"msgid": "1", "chattype": "group", "chatid": "CHAT1", "from": {"userid": "me"}, "msgtype": "text", "text": {"content": "你好"}})
        assert (await t)["confirm"] == {"target": "group", "who": "me", "said": "你好"}
        assert settings.get_bot(bid)["openid"] == ""       # 没确认之前不绑
        await server.bind_bot(bid)
        assert (await notify.send_webhook(settings.get_bot(bid), "标题 <@all> [点我](http://x.com)\n# 二")) == ""
        m = f.sent[-1]
        assert (m["chatid"], m["chat_type"], m["msgtype"]) == ("CHAT1", 2, "markdown")
        assert not any(x in m["markdown"]["content"] for x in ("<", "[", "http://", "# ")) and "大o狗分发版" in m["markdown"]["content"]
        await server.save_bot(server.BotIn(id=bid, app_id=BOT, name="改名"))     # 只改名：会话还在，也不重连
        assert settings.get_bot(bid)["openid"] == "CHAT1" and f.subs == 1
        assert await code_of(server.save_bot(server.BotIn(kind="wecom_ai", app_id=BOT, secret=SEC))) == 400   # 同一个不能加两次
        # 断线自动重连
        await f.live.close()
        await until(lambda: f.subs == 2 and wecombot.info(bid)["state"] == "ok")
        # 发出去没回应：不重发，写明不确定
        monkeypatch.setattr(wecombot, "REPLY_SEC", 0.2)
        f.mute = True
        assert "可能已送到" in (await server.test_bot(bid))["error"]
        f.mute = False
        # 被别的程序顶掉：停下不抢，点重新连接才连
        await f.push("aibot_event_callback", {"msgtype": "event", "event": {"eventtype": "disconnected_event"}})
        await until(lambda: wecombot.info(bid)["state"] == "kicked")
        await asyncio.sleep(0.5)
        assert f.subs == 2 and "顶掉" in (await server.test_bot(bid))["error"]
        await server.reconnect_bot(bid)
        await until(lambda: wecombot.info(bid)["state"] == "ok")
        await server.save_bot(server.BotIn(id=bid, app_id=BOT, on=False))
        assert wecombot.info(bid) is None and "关着" in (await server.test_bot(bid))["error"]
        shown = json.dumps(await server.get_settings(), ensure_ascii=False)
        assert SEC not in shown and "CHAT1" in raw_db() and SEC not in raw_db()
    with_fake(monkeypatch, fn)
    assert SEC not in caplog.text and BOT not in caplog.text


async def code_of(coro):
    try:
        await coro
    except server.HTTPException as e:
        return e.status_code


def test_wecom_ai_wrong_key_tried_once(tmpdb, monkeypatch):  # noqa: F811
    async def fn(f):
        bid = (await server.save_bot(server.BotIn(kind="wecom_ai", app_id=BOT, secret="WrongSecret")))["bot"]["id"]
        await until(lambda: wecombot.info(bid)["state"] == "bad")
        await asyncio.sleep(0.5)
        assert f.subs == 1 and "复制图标" in wecombot.info(bid)["text"] and "1.1.1.1" not in wecombot.info(bid)["text"]
        await server.save_bot(server.BotIn(id=bid, app_id=BOT, secret=SEC))
        await until(lambda: wecombot.info(bid)["state"] == "ok")
    with_fake(monkeypatch, fn)


def test_ping_lost_reconnects(tmpdb, monkeypatch):  # noqa: F811
    monkeypatch.setattr(wecombot, "PING_SEC", 0.1)
    monkeypatch.setattr(wecombot, "REPLY_SEC", 0.2)

    async def fn(f):
        orig = f.handler

        async def deaf(ws):    # 第一次连上后不回 ping
            j = json.loads(await ws.recv())
            f.subs += 1
            await ws.send(json.dumps({"headers": j["headers"], "errcode": 0}))
            if f.subs > 1:
                async for raw in ws:
                    await ws.send(json.dumps({"headers": json.loads(raw)["headers"], "errcode": 0}))
            await asyncio.sleep(5)
        async with websockets.serve(deaf, "127.0.0.1", 0) as srv:
            monkeypatch.setattr(wecombot, "URL", f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}")
            bid = (await server.save_bot(server.BotIn(kind="wecom_ai", app_id=BOT, secret=SEC)))["bot"]["id"]
            await until(lambda: f.subs == 2)
            await asyncio.sleep(0.6)
            assert f.subs == 2 and wecombot.info(bid)["state"] == "ok"
            await wecombot.sync([])
        assert orig
    with_fake(monkeypatch, fn)


# ---------- 发布：排队的在等什么 ----------
def test_why_waiting(tmpdb, monkeypatch, tmp_path):  # noqa: F811
    f = tmp_path / "a.mp4"
    f.write_bytes(b"x")
    a, b = db.add_account("甲", platform="douyin"), db.add_account("乙", platform="kuaishou")
    s = db.add_asset(str(f), "video", 1, "h")
    ids = [db.create_task(x, s, "t", "d", "", idem_key=f"k{i}")[0] for i, x in enumerate((a, b, a))]
    why = lambda on=True: publisher.why_waiting(db.list_tasks(), on)  # noqa: E731
    assert all("启动队列" in v for v in why(False).values()) and len(why(False)) == 3
    monkeypatch.setattr(publisher, "MANUAL_OPEN", {b})
    assert "后台开着" in why()[ids[1]] and why()[ids[0]] == "马上开始"
    r = run(publisher.run_task(db.get_task(ids[1])))
    assert r["skipped"] and db.get_task(ids[1])["state"] == "queued"
    monkeypatch.setattr(publisher, "MANUAL_OPEN", set())
    monkeypatch.setattr(publisher, "RUNNING", {ids[0]})
    monkeypatch.setattr(creator, "live", lambda tid: {"phase": "ready"} if tid == ids[0] else None)
    assert "做完" in why()[ids[1]] and ids[0] not in why() and "同一个账号" in why()[ids[2]]
    monkeypatch.setattr(publisher.turn, "PARKED", {ids[0]})   # 停下等用户了：不挡别的账号
    assert why()[ids[1]] == "马上开始" and "同一个账号" in why()[ids[2]]
    monkeypatch.setattr(publisher.turn, "PARKED", set())
    monkeypatch.setattr(publisher, "RUNNING", set())
    db.mark_account_posting(a, time.time())
    assert "分钟后" in why()[ids[0]] and why()[ids[1]] == "马上开始"
    monkeypatch.setattr(publisher, "NEXT_AT", time.time() + 50)
    assert "秒后" in why()[ids[1]] and publisher.next_at(True) > time.time() * 1000 and publisher.next_at(False) == 0
    monkeypatch.setattr(publisher, "RUNNING", {ids[1]})   # 轮到了、页面还没开：要说正在打开，不能说在等
    monkeypatch.setattr(creator, "live", lambda tid: None)
    assert "正在打开" in why()[ids[1]] and publisher.next_at(True) == 0
    monkeypatch.setattr(publisher, "RUNNING", set())

    async def locked():
        async with session._lock_for(db.get_account(b)["profile_dir"]):
            assert "同步" in why()[ids[1]] and (await publisher.run_task(db.get_task(ids[1])))["skipped"]
    run(locked())


def test_sph_verify_keeps_window(tmpdb, monkeypatch):  # noqa: F811
    """点了发表后平台要扫码验证：不在 40 秒时关窗口，叫用户，验证完再看结果。"""
    n, cbs = [0], []

    class Req:
        method = "POST"

    class Resp:
        request, url, status = Req(), "https://channels.weixin.qq.com/x/post/post_create", 200

        async def text(self):
            return '{"errCode":0}'

    class Btn:
        async def click(self):
            pass

    class Page:
        url = "https://channels.weixin.qq.com/platform/post/create"

        def on(self, _e, f):
            cbs.append(f)

        def remove_listener(self, *a):
            pass

        async def wait_for_timeout(self, ms):
            n[0] += 1
            if n[0] == 30:
                await cbs[0](Resp())
            await asyncio.sleep(0.05)

    async def pop(_p):
        return "扫码验证 请管理员扫码" if n[0] < 28 else ""

    async def btn(_p):
        return Btn()
    monkeypatch.setattr(publisher, "_popup_text", pop)
    monkeypatch.setattr(publisher, "_submit_btn", btn)
    acc = db.add_account("视")
    s = db.add_asset("a.mp4", "video", 1, "h")
    tid = db.create_task(acc, s, "t", "d", "", idem_key="k")[0]
    r = run(publisher._post_and_read(Page(), tid, db.get_task(tid), 1, wait_sec=1))
    assert r["ok"] and n[0] >= 30
    ev = [e for e in db.list_events() if e["kind"] == "need_you"]
    assert len(ev) == 1 and "验证" in ev[0]["title"]


def test_sph_verify_at_open(tmpdb, monkeypatch):  # noqa: F811
    """真实页面见过：发表页一打开就盖着「管理员本人验证」。停下叫用户，扫完接着做；一直不扫就说清楚。"""
    left = [3]

    class Page:
        async def wait_for_timeout(self, ms):
            left[0] -= 1
            await asyncio.sleep(0.01)

    async def pop(_p):
        return "管理员本人验证 为保障账号安全，需管理员扫码验证通过后可继续发表作品" if left[0] > 0 else ""
    monkeypatch.setattr(publisher, "_popup_text", pop)
    tid = db.create_task(db.add_account("视"), db.add_asset("a.mp4", "video", 1, "h"), "t", "d", "", idem_key="k")[0]

    async def go():
        t = asyncio.create_task(publisher._human_check(Page(), tid, 1))
        await asyncio.sleep(0.005)
        assert "微信扫一扫" in next(x for x in (await server.state())["tasks"] if x["id"] == tid)["live"]["message"]
        assert await t and publisher.live(tid) is None and not await publisher._human_check(Page(), tid, 1)
        left[0] = 10 ** 9
        monkeypatch.setattr(config, "WAIT_VERIFY_SEC", 0)
        try:
            await publisher._human_check(Page(), tid, 1)
        except publisher.StepError as e:
            assert "没有发出" in str(e)
        else:
            raise AssertionError
    run(go())
    assert len([e for e in db.list_events() if e["kind"] == "need_you"]) == 2


def test_sph_original_dialog(tmpdb, monkeypatch):  # noqa: F811
    """自动点「声明原创」没点成时：等用户点完接着做；点取消就不带原创。自动点成的见 test_v244。"""
    async def cannot(*a): return False
    monkeypatch.setattr(publisher, "_agree_original", cannot)
    st = {}

    class Box:
        async def evaluate(self, _js, _arg=None): return st["checked"]
        async def click(self, **k): st["left"] = 3

    class Page:
        async def wait_for_timeout(self, ms):
            if st["left"] > 0:
                st["left"] -= 1
                if not st["left"]:
                    st["checked"] = st["agree"]
            await asyncio.sleep(0)

    async def css(*a, **k): return Box()
    async def pop(_p): return st.get("pop", "我已阅读并同意《原创声明须知》和《使用条款》 取消声明原创") if st["left"] > 0 else ""
    monkeypatch.setattr(publisher, "_first_css", css)
    monkeypatch.setattr(publisher, "_popup_text", pop)
    tid = db.create_task(db.add_account("视"), db.add_asset("a.mp4", "video", 1, "h"), "t", "d", "", idem_key="k")[0]
    logs = lambda: " ".join(x["message"] for x in db.list_logs(tid))
    st.update(checked=False, agree=True, left=0)
    run(publisher._set_original(Page(), True, tid, 1))
    assert "原创声明已勾选" in logs() and "按不带原创" not in logs() and publisher.live(tid) is None
    st.update(checked=False, agree=False, left=0)
    run(publisher._set_original(Page(), True, tid, 1))
    assert "不带原创接着发" in logs()
    st.update(checked=False, agree=True, left=0, pop="别的弹窗")
    try:
        run(publisher._set_original(Page(), True, tid, 1))
    except publisher.StepError as e:
        assert "没有发出" in str(e)
    else:
        raise AssertionError
