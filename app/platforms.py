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
    sched: tuple | None = None  # 平台自带定时：(最少多少分钟以后, 最多多少天内)，2026-12-24 在真实页面上看的
    link: str = ""              # 作品网页地址，{id} = 作品 ID；空 = 平台没有网页版
    cover: tuple = (1080, 1440) # 传给平台的封面大小
    tag_style: str = "#{}"      # 话题写法；空 = 有单独的标签栏
    max_sec: int = 0            # 视频最长多少秒，超过只提醒（各账号权限不一样）
    max_gb: float = 0
    login_url: str = ""         # 扫码页；空 = 打开发布页时自己会跳
    sched_step: int = 1         # 平台的分钟只能选这么多的倍数
    todo: str = ""              # 平台必填、只能由本人决定的项，填好后提醒用户在页面里选
    beta: bool = False          # 发布页还没有在真实账号上核验过，界面要写明
    no_counts: tuple = ()       # 平台的作品列表里没有的数字，界面显示「—」，不当成 0

    @property
    def host(self) -> str:
        return urlparse(self.home_url).hostname or ""


SPH = "sph"
_ALL = [
    Platform(SPH, "视频号", config.SPH_PLATFORM, config.SPH_POST,
             supports=frozenset({"schedule", "draft", "location", "collection", "activity", "original",
                                 "short_title", "comment", "works", "profile", "keepalive", "ai", "comments"}), sched=(10, 30), max_sec=8 * 3600, max_gb=20),
    Platform("douyin", "抖音", "https://creator.douyin.com/creator-micro/content/upload",
             "https://creator.douyin.com/creator-micro/content/upload", 30, 1000, 5, True, shell=True, supports=frozenset({"title", "ai", "works", "schedule", "comments"}), no_counts=("follows",),
             sched=(120, 14), link="https://www.douyin.com/video/{id}", max_sec=3600, max_gb=16),
    Platform("kuaishou", "快手", "https://cp.kuaishou.com/article/publish/video",
             "https://cp.kuaishou.com/article/publish/video", 0, 500, 4, True, supports=frozenset({"title", "ai", "works", "schedule", "comments"}), no_counts=("forwards", "favs", "follows"),
             sched=(60, 12), link="https://www.kuaishou.com/short-video/{id}", max_sec=1800, max_gb=12),
    # 小红书对程序代发查得最严，封号风险比别的平台高。0.24.4 起按用户的要求也自动发
    Platform("xiaohongshu", "小红书", "https://creator.xiaohongshu.com/publish/publish?from=homepage&target=video",
             "https://creator.xiaohongshu.com/publish/publish?from=homepage&target=video", 20, 1000, 10, True,
             supports=frozenset({"title", "ai", "works", "schedule", "original"}), no_counts=("follows",),
             sched=(60, 14), link="https://www.xiaohongshu.com/explore/{id}", max_sec=3600, max_gb=20),
    # 0.24.3 起也自动发（用户要的）：分区 / 分类按设置里的先后选，选不上或 AI 声明没勾成就停下，见 creator.choose_category
    Platform("bilibili", "B 站", "https://member.bilibili.com/platform/upload/video/frame",
             "https://member.bilibili.com/platform/upload/video/frame", 80, 2000, 10, True, supports=frozenset({"title", "ai", "works", "schedule"}), sched=(5, 15), sched_step=5,
             link="https://www.bilibili.com/video/{id}", cover=(1440, 1080), tag_style="", max_sec=36000, max_gb=16),
    Platform("weibo", "微博", "https://weibo.com/upload/channel", "https://weibo.com/upload/channel", 30, 2000, 5, True,
             supports=frozenset({"title", "ai", "works"}), no_counts=("favs", "follows"), login_url="https://passport.weibo.com/sso/signin?entry=miniblog&source=miniblog&url=https%3A%2F%2Fweibo.com%2Fupload%2Fchannel",
             cover=(1080, 1440), tag_style="#{}#", max_sec=36000, max_gb=15),
]
PLATFORMS: dict[str, Platform] = {p.code: p for p in _ALL}


def get(code: str | None) -> Platform:
    """老数据没有平台或写错时按视频号处理（列默认值就是 sph）。"""
    return PLATFORMS.get(code or SPH, PLATFORMS[SPH])


def of(account: dict) -> Platform:
    return get(account.get("platform"))


def public() -> list[dict]:
    return [{"code": p.code, "name": p.name, "title_max": p.title_max, "descr_max": p.descr_max, "tags_max": p.tags_max,
             "one_click": p.one_click, "shell": p.shell, "tag_style": p.tag_style, "supports": sorted(p.supports), "sched": p.sched, "beta": p.beta, "cover": p.cover, "no_counts": p.no_counts} for p in _ALL]
