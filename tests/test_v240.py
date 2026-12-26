"""0.24.0 暖色小狗风：图标不缺，颜色对比够，停上去的颜色和平时拉得开。"""
import re
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parent.parent / "web"
CSS = (WEB / "style.css").read_text(encoding="utf-8")


def _vars(start: str) -> dict:
    block = CSS[CSS.index(start):]
    return dict(re.findall(r"--([\w-]+):(#[0-9a-f]{3,6})", block[:block.index("}")]))


THEMES = {"light": _vars(":root, [data-theme=light]{"), "dark": _vars("[data-theme=dark]{")}


def _lum(c: str) -> float:
    c = c.lstrip("#")
    c = "".join(x * 2 for x in c) if len(c) == 3 else c
    v = [int(c[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    v = [x / 12.92 if x <= .03928 else ((x + .055) / 1.055) ** 2.4 for x in v]
    return .2126 * v[0] + .7152 * v[1] + .0722 * v[2]


def ratio(a: str, b: str) -> float:
    x, y = sorted((_lum(a), _lum(b)), reverse=True)
    return (x + .05) / (y + .05)


def test_every_icon_exists():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    names = set(re.findall(r'data-pp="(\w+)"', html))
    assert len(names) > 25
    assert not names - set(re.findall(r"\[data-pp=(\w+)\]\{", CSS))
    missing = {f for f in re.findall(r"url\((pup/\w+\.png)\)", CSS) if not (WEB / f).exists()}
    assert not missing
    assert (WEB / "pup/hello.png").exists()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_text_is_readable(theme):
    v = THEMES[theme]
    pairs = [("text", "bg"), ("text", "card"), ("muted", "card"), ("muted", "soft"), ("text2", "hover"), ("b-text", "b"),
             ("b-h-text", "b-h"), ("on-primary", "primary"), ("on-primary", "primary-d"), ("primary", "sel"), ("primary", "card"),
             ("ok", "ok-bg"), ("bad", "bad-bg"), ("warn", "warn-bg"), ("info", "info-bg")]
    low = {f"{a}/{b}": round(ratio(v[a], v[b]), 2) for a, b in pairs if ratio(v[a], v[b]) < 4}
    assert not low


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_hover_is_clearly_different(theme):
    v = THEMES[theme]
    assert ratio(v["b"], v["b-h"]) > 1.45
    assert ratio(v["card"], v["b-h"]) > 1.8
    assert ratio(v["primary"], v["primary-d"]) > (1.6 if theme == "light" else 1.2)
