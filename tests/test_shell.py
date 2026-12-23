"""软件自带的窗口（抖音用）：真的打开它，只访问本机的测试页面，不碰抖音。没有窗口程序时跳过。"""
from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import creator, db, session, shellwin
from tests.test_core import tmpdb  # noqa: F401

pytestmark = pytest.mark.skipif(not (shellwin.RUNTIME / shellwin.EXE).is_file(), reason="没有内置窗口程序")


@pytest.fixture()
def site():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            if self.path == "/set":
                self.send_header("Set-Cookie", "keep=1; Max-Age=99999; Path=/")
                self.send_header("Set-Cookie", "sess=2; Path=/")
            self.end_headers()
            self.wfile.write(f"<input type=file><p id=c>{self.headers.get('Cookie', '')}</p>"
                             "<script>onbeforeunload=e=>e.preventDefault()</script>".encode())
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_window_login_kept_and_big_upload(tmpdb, site):  # noqa: F811
    a = db.get_account(db.add_account("抖 '1'", platform="douyin"))
    big = tmpdb["tmp"] / "大 视频.mp4"
    with big.open("wb") as f:
        f.truncate(80 << 20)

    async def main():
        async with session.account_context(a, headless=True) as ctx:
            page = ctx.pages[0]
            await page.goto(site + "/set")
            await creator.put_file(page, page.locator("input"), str(big))   # 超过 50MB 也能放进去
            assert await page.evaluate("document.querySelector('input').files[0].size") == 80 << 20
            ua = await page.evaluate("navigator.userAgent")
            assert "Electron" in ua   # 如实表明是软件内置的窗口
            assert session.profile_in_use(a)
        async with session.account_context(a, headless=True) as ctx:   # 关掉再开：两种登录 Cookie 都还在
            page = ctx.pages[0]
            await page.goto(site + "/")
            got = await page.inner_text("#c")
            assert "keep=1" in got and "sess=2" in got, got
    asyncio.run(asyncio.wait_for(main(), 90))
    assert session.cookie_file(a["profile_dir"])
    raw = b"".join(p.read_bytes() for p in __import__("pathlib").Path(a["profile_dir"]).glob("会话.dat"))
    assert raw and b"sess" not in raw   # 存的是加密的


def test_missing_program_is_explained(tmpdb, monkeypatch):  # noqa: F811
    monkeypatch.setattr(shellwin, "RUNTIME", tmpdb["tmp"] / "没有")
    a = db.get_account(db.add_account("抖", platform="douyin"))

    async def main():
        async with session.account_context(a, headless=True):
            pass
    with pytest.raises(session.ProfileBusyError, match="缺少抖音窗口"):
        asyncio.run(main())
    assert not session.profile_in_use(a)


def test_window_closed_by_user(tmpdb, site):  # noqa: F811
    """窗口被关掉：不卡住，能马上再开。"""
    a = db.get_account(db.add_account("抖", platform="douyin"))

    async def main():
        async with session.account_context(a, headless=True) as ctx:
            page = ctx.pages[0]
            await page.goto(site + "/")
            closed = asyncio.Event()
            ctx.on("close", lambda *_: closed.set())
            await page.close()
            await asyncio.wait_for(closed.wait(), 15)
            assert page.is_closed()
        async with session.account_context(a, headless=True) as ctx:
            assert ctx.pages
    asyncio.run(asyncio.wait_for(main(), 60))
