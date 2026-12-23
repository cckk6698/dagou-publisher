"""页面文案/元素探测的公共工具（缺陷 #3：原为 session._has_any_text，被 publisher 跨模块调用）。

只接收调用方传入的候选列表（来自 selectors.json），本模块不写任何页面文案或选择器。
"""
from __future__ import annotations

from playwright.async_api import Page


async def has_any_text(page: Page, texts: list[str], timeout_ms: int = 1500) -> str | None:
    """返回第一个在页面上可见的文案；都不可见返回 None。单个候选出错（页面跳转中等）不影响后续候选。"""
    for t in texts:
        try:
            loc = page.get_by_text(t, exact=False).first
            if await loc.is_visible(timeout=timeout_ms):
                return t
        except Exception:
            continue
    return None


async def has_any_css(page: Page, css: list[str], timeout_ms: int = 800) -> str | None:
    """返回第一个可见元素对应的选择器；都不可见返回 None。"""
    for c in css:
        try:
            if await page.locator(c).first.is_visible(timeout=timeout_ms):
                return c
        except Exception:
            continue
    return None
