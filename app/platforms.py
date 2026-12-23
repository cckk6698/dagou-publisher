"""各平台的固定信息：名称、网址、字数上限、支持哪些功能。页面定位在 selectors.json，页面操作：
视频号在 publisher.py / session.py（没动），抖音、快手、小红书在 creator.py。

supports 没写的功能就是不支持：界面不显示或排队时说明会忽略，不假装支持。
字数和话题上限来自平台公开资料，以平台页面为准（待实测）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlparse

from . import config


@dataclass(frozen=True)
class Platform:
    code: str
    name: str
    home_url: str
    post_url: str
    title_max: int = 0          # 0 = 没有单独的标题栏
    descr_max: int = 1000
    tags_max: int = 0           # 0 = 不限
    one_click: bool = False     # 填好后能不能由用户在大o狗分发版里点一次「发布」；不能的在平台页面里自己点
    shell: bool = False         # True = 用软件自带的窗口（shellwin.py），不用本机 Chrome
    supports: frozenset = field(default_factory=frozenset)
    no_counts: tuple = ()       # 平台的作品列表里没有的数字，界面显示「—」，不当成 0

    @property
    def host(self) -> str:
        return urlparse(self.home_url).hostname or ""


SPH = "sph"
_ALL = [
    Platform(SPH, "视频号", config.SPH_PLATFORM, config.SPH_POST,
             supports=frozenset({"schedule", "draft", "location", "collection", "activity", "original",
                                 "short_title", "comment", "works", "profile", "keepalive", "ai"})),
    Platform("douyin", "抖音", "https://creator.douyin.com/creator-micro/content/upload",
             "https://creator.douyin.com/creator-micro/content/upload", 30, 1000, 5, True, shell=True, supports=frozenset({"title", "ai", "works"}), no_counts=("follows",)),
    Platform("kuaishou", "快手", "https://cp.kuaishou.com/article/publish/video",
             "https://cp.kuaishou.com/article/publish/video", 0, 500, 4, True, supports=frozenset({"title", "ai", "works"}), no_counts=("forwards", "favs", "follows")),
    # 小红书对程序代发查得最严，最后一步只能由用户在平台页面里点
    Platform("xiaohongshu", "小红书", "https://creator.xiaohongshu.com/publish/publish?from=homepage&target=video",
             "https://creator.xiaohongshu.com/publish/publish?from=homepage&target=video", 20, 1000, 10, False,
             supports=frozenset({"title", "ai", "works"}), no_counts=("follows",)),
]
PLATFORMS: dict[str, Platform] = {p.code: p for p in _ALL}


def get(code: str | None) -> Platform:
    """老数据没有平台或写错时按视频号处理（列默认值就是 sph）。"""
    return PLATFORMS.get(code or SPH, PLATFORMS[SPH])


def of(account: dict) -> Platform:
    return get(account.get("platform"))


def public() -> list[dict]:
    return [{"code": p.code, "name": p.name, "title_max": p.title_max, "descr_max": p.descr_max, "tags_max": p.tags_max,
             "one_click": p.one_click, "shell": p.shell, "supports": sorted(p.supports), "no_counts": p.no_counts} for p in _ALL]
