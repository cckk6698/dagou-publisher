"""所有测试都不许往外网发请求（机器人消息等）。"""
import sys
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    real = urllib.request.urlopen

    def local_only(req, *a, **kw):
        url = req if isinstance(req, str) else req.full_url
        if not url.startswith("http://127.0.0.1"):
            raise AssertionError(f"测试里不许访问外网：{url[:40]}")
        return real(req, *a, **kw)

    monkeypatch.setattr(urllib.request, "urlopen", local_only)

    from app import notify, publisher, wecombot
    from app import works
    monkeypatch.setattr(works, "LOOK", False)                                  # 发完不真的去读作品列表
    monkeypatch.setattr(publisher, "LAST", None)
    monkeypatch.setattr(wecombot, "URL", "ws://127.0.0.1:9")                   # 不连真的企业微信
    monkeypatch.setattr(notify, "GAPS", dict.fromkeys(notify.GAPS, 0))         # 不真等
