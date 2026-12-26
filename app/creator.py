"""抖音 / 快手 / 小红书：登录判断、上传、填写、停下等用户、发布。

规矩：
  1. 用户在预览页确认过的（任务的 auto=1），全部填好后替他点一次平台的发布；没确认过的、没填全的停下等用户点。
     平台的按钮只点一下，绝不点第二次。小红书 0.24.4 起也这样（用户要求的，封号风险已告诉他）。
  2. 填写时从不点「发布」类按钮，点任何按钮前都核对文字。
  3. 登录、验证码、滑块、扫脸都停下等用户处理，不读取也不代填。
  4. 不隐藏自动化特征（见 session.account_context），平台不接受就如实报错，不绕。
  5. 可能已经发出去的一律标「结果未确认」，批量重发会跳过。
页面定位全在 selectors.json 的 creator 段和各平台自己的段。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlparse

from playwright.async_api import Error, Frame, Locator, Page, TimeoutError

from . import config, db, media, platforms, progress, schedule, turn

log = logging.getLogger("sph.creator")

WAIT_USER_SEC = config.WAIT_USER_SEC      # 填好后等用户看、点发布
COVER_SEC = 240                           # 等平台把封面显示出来
AUTO_TRIES = 6                            # 自动发：按钮还没亮时隔 5 秒再看，最多几次（只看，点只点一次）
AUTO_UNSURE_SEC = 120                     # 自动发点过了没看到结果、页面还在：留给用户看页面提示多久，过后自己去作品列表核对
WAIT_VERIFY_SEC = config.WAIT_VERIFY_SEC  # 等用户过验证
BUTTON = "button"
ENTRY_SEC = 120                           # 等发布页加载出上传入口（网络慢时要一分多钟）
RESULT_SEC = 60                           # 点了发布以后看结果


class CreatorError(RuntimeError):
    """某一步失败，原因直接给用户看。"""


class WindowClosed(CreatorError):
    pass


def _sel(code: str) -> tuple[dict, dict]:
    from .session import SEL

    if "creator" not in SEL or code not in SEL:
        raise CreatorError("selectors.json 是旧版，没有这个平台的页面定位，请换成新版自带的那份")
    return SEL["creator"], SEL[code]


# ---------------- 页面查找（含嵌套页面） ----------------
async def find(page: Page, selector: str, visible: bool = True) -> Locator | None:
    for frame in page.frames:
        try:
            for loc in (await frame.locator(selector).all())[:6]:
                if not visible or await loc.is_visible():
                    return loc
        except Error:
            continue
    return None


async def shown(page: Page, pattern: re.Pattern) -> bool:
    for frame in page.frames:
        try:
            for loc in (await frame.get_by_text(pattern).all())[:8]:
                if await loc.is_visible():
                    return True
        except Error:
            continue
    return False


async def typed(loc: Locator) -> str:
    """输入框里现在的字。微博是普通文本框，它的字要另外读，inner_text 读出来是空的。"""
    return re.sub("[\u200b-\u200d\u2060\ufeff]", "", await loc.evaluate("e => 'value' in e ? e.value : e.innerText") or "")   # 看不见的字符是平台塞的


async def video_input(page: Page, code: str) -> Locator | None:
    common, _ = _sel(code)
    for frame in page.frames:
        try:
            for loc in await frame.locator(common["file_input"]).all():
                accept = await loc.get_attribute("accept", timeout=1000) or ""
                if "image" not in accept or "video" in accept or "mp4" in accept:
                    return loc
        except Error:
            continue
    return None


async def needs_human(page: Page, code: str) -> bool:
    """平台要求安全验证。用户自己的文案里可能有「验证码」，所以只认提示语和验证用的嵌套页面。"""
    common, _ = _sel(code)
    for frame in page.frames:
        if frame != page.main_frame and re.search(common["verify_frame_re"], frame.url, re.I):
            try:
                if await (await frame.frame_element()).is_visible():
                    return True
            except Error:
                pass
    return await shown(page, re.compile(common["verify_re"]))


async def login_status(page: Page, p: platforms.Platform) -> str:
    """ok / need_scan / unknown。未登录时网址可能不变，所以看登录文字和上传入口，不只看网址。"""
    common, own = _sel(p.code)
    if await page.evaluate("location.protocol") == "chrome-error:":  # 浏览器自己的「无法访问此网站」
        return "unknown"
    if re.search(common["login_url_re"], page.url) or await shown(page, re.compile(common["login_re"])):
        return "need_scan"
    if not page.url.startswith(f"https://{p.host}/"):
        return "unknown"
    if await video_input(page, p.code) or ("upload_btn" in own and await find(page, own["upload_btn"])):
        return "ok"
    # B 站、微博没登录时一定会被带到登录页（2026-12-24 看过）；停在发布页就是登录了，不靠还没核验过的上传按钮
    if p.beta and urlparse(page.url).path == urlparse(p.home_url).path and await page.evaluate("document.readyState === 'complete' && document.body.innerText.trim().length > 10"):
        return "ok"
    return "unknown"


async def to_qr(page: Page, code: str) -> bool:
    """登录页默认不是扫码时，帮用户切到扫码那一页。只点切换，不碰账号密码。返回二维码是否已经出来。"""
    _, own = _sel(code)
    if await find(page, own["login_qr"]):
        return True
    for step in own.get("login_steps", []):
        if loc := await find(page, step):
            try:
                await loc.click(timeout=2500, no_wait_after=True)
            except Error:
                pass
            break
    return False


async def renew_qr(page: Page, code: str) -> None:
    """二维码过期（网络慢时一出来就可能过期）就点平台自己的「刷新」。"""
    _, own = _sel(code)
    if loc := await find(page, own["login_refresh"]):
        try:
            await loc.click(timeout=2500, no_wait_after=True)
        except Error:
            pass


# ---------------- 正在跑的任务：界面看进度、用户点按钮 ----------------
LIVE: dict[int, "Assist"] = {}
RETRY_UPLOAD_SEC = 10
BETA_FORM_SEC, BETA_UPLOAD_SEC = 60, 600   # B 站、微博：页面没核验过，认不出时最多等这么久就停下交给用户
UP_WORDS = "上传|传输|已传"   # 页面上哪种百分比才算上传进度
STOPPED: set[int] = set()    # 用户点了「停下」的任务，见 publisher.stop_task
ACTIONS = {"publish", "sent", "not_sent"}


def live(tid: int) -> dict | None:
    a = LIVE.get(tid)
    return a and {"phase": a.phase, "message": a.message, "actions": a.allowed()}


def act(tid: int, action: str) -> str:
    """用户在界面点了按钮。空串 = 收下，否则是不能做的原因。"""
    a = LIVE.get(tid)
    if a is None:
        return "这条任务现在没有打开的平台窗口"
    if action not in ACTIONS or action not in a.allowed():
        return "现在不能做这一步：" + a.message
    a.action = action
    return ""


def zh(name: str) -> re.Pattern:
    """按钮文字。有的平台会在两个字中间自动加空格（「确 认」），看起来一样，按原样找却找不到。"""
    return re.compile(r"^\s*" + r"\s*".join(map(re.escape, name)) + r"\s*$")


def plain(e: Exception) -> str:
    """失败原因给用户看：程序自己写的中文原样，英文报错换成人话（原文记在 app.log）。"""
    s = str(e).splitlines()[0][:120] if str(e) else ""
    if isinstance(e, CreatorError) and s:
        return s
    log.warning("页面操作失败：%s", str(e)[:600])
    return "页面反应太慢，或被别的窗口挡住了，没点到" if re.search("Timeout|intercept", s) else "页面当时不听使唤"


class UploadFailed(CreatorError):
    """视频没传上去。后面的步骤都没有意义，不再往下填。"""


class HostButton:
    """小红书的发布按钮封在它自己的组件里，里面的东西读不到。看组件写的状态，再按画面上红色按钮的位置点。"""

    def __init__(self, page: Page, host: Locator, cfg: dict):
        self.page, self.host, self.cfg = page, host, cfg

    async def is_enabled(self) -> bool:
        for k, v in self.cfg["must"].items():
            if await self.host.get_attribute(k) != v:
                return False
        return True

    async def get_attribute(self, _name: str) -> str:
        return ""

    async def spot(self) -> tuple[float, float]:
        import io

        from PIL import Image

        await self.page.mouse.move(2, 2)
        box = await self.host.bounding_box()
        im = Image.open(io.BytesIO(await self.host.screenshot(scale="css", timeout=8000))).convert("RGB")
        w = im.width
        red = [(i % w, i // w) for i, (r, g, b) in enumerate(im.getdata()) if r > 230 and g < 80 and b < 110]
        if not box or not red:
            raise CreatorError("没有认准平台的发布按钮，请在平台页面里自己点")
        xs, ys = sorted(p[0] for p in red), sorted(p[1] for p in red)
        x0, x1, y0, y1 = xs[0], xs[-1] + 1, ys[0], ys[-1] + 1
        if not (60 <= x1 - x0 <= 260 and 24 <= y1 - y0 <= 80) or len(red) < 0.6 * (x1 - x0) * (y1 - y0):   # 不是一整块按钮
            raise CreatorError("没有认准平台的发布按钮，请在平台页面里自己点")
        x, y = box["x"] + (x0 + x1) / 2, box["y"] + (y0 + y1) / 2
        if not await self.host.evaluate("(e, p) => document.elementFromPoint(...p) === e", [x, y]):
            raise CreatorError("发布按钮被别的提示挡住了")
        return x, y

    async def click(self, trial: bool = False, **_kw) -> None:
        x, y = await self.spot()
        if not trial:
            await self.page.mouse.click(x, y)


class Assist:
    def __init__(self, tid: int, page: Page, job: dict, snap: Callable[[str], Awaitable[str]]):
        self.tid, self.page, self.job, self.snap = tid, page, job, snap
        self.p: platforms.Platform = job["platform"]
        self.common, self.own = _sel(self.p.code)
        self.phase, self.message, self.action = "opening", "正在打开发布页", ""
        self.missed: list[str] = []
        self.whys: dict[str, str] = {}   # 没成功的那几步各是为什么
        self.filled = self.clicked = self.sent = self.busy = False
        self.refused = ""       # 平台不收时说的原因
        self.proved = False     # 平台明确说发好了（接口回答或成功提示），不只是换了页面
        self.category = ""      # 选好的分区 / 分类，点发布前再核对一次
        page.on("framenavigated", self._moved)
        if "done_api" in self.own:
            page.on("response", self._answered)

    # ---------- 状态 ----------
    def tell(self, phase: str, message: str) -> None:
        if (phase, message) != (self.phase, self.message):
            self.phase, self.message = phase, message
            db.log(self.tid, message, "warn" if phase in ("verify", "unsure") else "info")

    def allowed(self) -> list[str]:
        if self.busy:
            return []
        if self.phase == "ready":
            can = self.p.one_click and not self.missed
            return (["publish"] if can else []) + ["sent", "not_sent"]
        return ["sent", "not_sent"] if self.phase in ("check", "unsure") else []

    async def _done_text(self) -> None:
        """有的平台发完不换网址，只在页面上写「投递成功」。"""
        if not self.sent and "done_text_re" in self.own and await shown(self.page, re.compile(self.own["done_text_re"])):
            self.sent = self.proved = True

    def _answered(self, r) -> None:
        """平台页面自己提交后收到的回答：微博发完停在原页，只有这里说得准。"""
        if self.filled and self.own["done_api"][0] in r.url and r.request.method == "POST":
            t = asyncio.ensure_future(self._read_answer(r))
            t.add_done_callback(lambda t: t.cancelled() or t.exception())

    async def _read_answer(self, r) -> None:
        _, key, good = self.own["done_api"]
        got = await r.json()
        if isinstance(got, dict) and key in got and got[key] == good:
            self.sent = self.proved = True
        elif isinstance(got, dict) and (why := got.get("msg") or got.get("message")):
            self.refused = str(why)[:80]

    def _moved(self, frame: Frame) -> None:
        if self.filled and frame == self.page.main_frame and re.search(self.own["done_url_re"], frame.url):
            self.sent = True

    def call(self, title: str) -> None:
        """要用户过来处理：走现有的提醒（Windows 通知等，按用户的设置）。"""
        db.add_event("need_you", title, self.message, account_id=self.job["account_id"])

    async def pause(self, sec: float) -> None:
        if self.page.is_closed():
            raise WindowClosed("平台窗口被关掉了")
        await self.page.wait_for_timeout(sec * 1000)

    # ---------- 页面 ----------
    async def guard(self) -> bool:
        """出现安全验证就停住，等用户自己处理完再继续。"""
        if not await needs_human(self.page, self.p.code):
            return False
        before = (self.phase, self.message)
        self.tell("verify", f"{self.p.name}要求安全验证，请在「正在发布」页里自己完成，完成后会自动继续")
        self.call(f"{self.p.name}要求安全验证")
        end = time.monotonic() + WAIT_VERIFY_SEC
        async with turn.away(self.tid):
            while await needs_human(self.page, self.p.code):
                if time.monotonic() > end:
                    raise CreatorError("等安全验证超时，已停下")
                await self.pause(2)
            self.tell("filling", "验证好了，等正在填的那条做完就接着做")
        self.tell(*before)
        await self.pause(1)
        return True

    async def wait(self, selectors: str | list[str], sec: float) -> Locator:
        end = time.monotonic() + sec
        while time.monotonic() < end:
            for s in [selectors] if isinstance(selectors, str) else selectors:
                if loc := await find(self.page, s):
                    return loc
            await self.guard()
            await self.pause(0.5)
        raise CreatorError("页面上没找到对应位置（可能改版了）")

    async def click(self, loc: Locator) -> None:
        text = re.sub(r"\s", "", await loc.inner_text(timeout=3000) or "")
        if re.match(self.common["never_click_re"], text):
            raise CreatorError("这是发布按钮，填写时不点")
        await self.guard()
        await loc.click(timeout=5000)

    async def step(self, name: str, func: Callable[[], Awaitable[None]]) -> None:
        """每一步单独算，一步没成不影响别的步骤，最后告诉用户补哪几项。"""
        await self.guard()
        await self.tidy()   # 新手引导会过一会才弹出来，每一步都看一眼（2026-12-23 快手真实遇到，挡住了 AI 声明）
        progress.at(self.tid, name)
        self.tell("filling", f"正在{name}")
        try:
            await func()
        except (WindowClosed, UploadFailed):
            raise
        except (Error, CreatorError) as e:
            if self.page.is_closed():
                raise WindowClosed("平台窗口被关掉了") from e
            why = plain(e)
            self.whys[name] = why
            db.log(self.tid, f"{name}没成功：{why}", "warn")
            self.missed.append(name)
            db.log(self.tid, f"这一步的截图：{await self.snap(self.page, self.tid, 'missed')}", "warn")
            try:
                await self.page.keyboard.press("Escape")
            except Error:
                pass

    async def tidy(self) -> None:
        """关掉新手引导。只处理引导层，不动平台的其他弹窗。"""
        for s in self.common["guide_btn"]:
            if loc := await find(self.page, s):
                try:
                    await self.click(loc)
                except (Error, CreatorError):
                    pass
        try:
            await self.page.evaluate("""s => { if (document.getElementById('__dagou_guide')) return;
                const e = document.createElement('style'); e.id = '__dagou_guide'; e.textContent = s + '{display:none!important}'; document.head.append(e) }""",
                                     self.common["guide_layers"])   # 只藏引导层；之后再弹出来的也一起藏
        except Error:
            pass

    # ---------- 打开发布页 ----------
    async def entry(self) -> Locator:
        try:
            await self.page.goto(self.p.post_url, wait_until="domcontentloaded")
        except Error as e:
            log.warning("第一次没打开%s发布页：%s", self.p.name, str(e)[:200])   # 网络偶尔断一下，再开一次
            await self.pause(3)
            try:
                await self.page.goto(self.p.post_url, wait_until="domcontentloaded")
            except Error as e2:
                raise CreatorError(f"打不开{self.p.name}发布页（断网或平台异常）") from e2
        scans, start = 0, time.monotonic()
        while time.monotonic() - start < ENTRY_SEC:
            # 先看登录再看验证：登录框里本来就有「获取验证码」，不能当成安全验证去等
            st = await login_status(self.page, self.p)
            if st != "need_scan" and await self.guard():
                start = time.monotonic()
            scans = scans + 1 if st == "need_scan" else 0
            if scans >= 3:  # 连看三次都是登录框，不是加载中途闪过
                db.set_account_state(self.job["account_id"], login_state="expired")
                raise CreatorError("登录已失效，请重新扫码")
            if st == "ok" and "upload_first" in self.own:   # 微博：直接塞进上传框没反应，要点它的按钮选文件
                if loc := await find(self.page, self.own["upload_first"]):
                    return loc
            elif st == "ok":
                if loc := await video_input(self.page, self.p.code):
                    return loc
                if time.monotonic() - start > 6 and (loc := await find(self.page, self.own.get("upload_btn", []))):
                    return loc
            await self.pause(1)
        raise CreatorError(f"没有找到{self.p.name}的上传入口（页面可能改版，或账号没有发布权限）")

    # ---------- 填写 ----------
    async def fill_title(self) -> None:
        loc = await self.wait(self.own["title"], 30)
        await loc.fill(self.job["title"])
        if await loc.input_value() != self.job["title"]:
            raise CreatorError("标题没有完整填入")

    async def fill_text(self) -> None:
        loc = await self.wait(self.own["editor"], 30)
        await loc.click(timeout=8000)
        key = self.page.keyboard
        await key.press("Control+A")
        await key.press("Delete")
        for i, line in enumerate(self.job["descr"].split("\n")):
            if i:
                await key.press("Enter")
            await key.insert_text(line)
        await key.press("Enter")
        await self.pause(0.5)
        flat = lambda s: re.sub(r"\s", "", s)  # noqa: E731
        if flat(self.job["descr"]) not in flat(await typed(loc)):
            raise CreatorError("描述没有完整填入")

    async def fill_tags(self) -> None:
        loc = await self.wait(self.own["editor"], 10)
        if "tag_input" in self.own:
            return await self._tag_box()
        for tag in self.job["tags"]:
            if await self.guard():  # 验证时焦点会移走，回到正文末尾再接着打
                await loc.click(timeout=8000)
                await self.page.keyboard.press("Control+End")
            await self.page.keyboard.type(self.p.tag_style.format(tag), delay=60)
            await self.pause(1.5)
            hit = await self._topic(tag)
            if hit:
                await hit.click(timeout=3000)
            else:
                await self.page.keyboard.press("Space")
            await self.pause(0.4)
        text = await typed(loc)
        if missing := [t for t in self.job["tags"] if "#" + t not in text]:
            raise CreatorError("话题没有填全：" + "、".join(missing))

    async def _tag_box(self) -> None:
        """标签有单独的输入框（B 站）：填一个按一次回车。"""
        box = await self.wait(self.own["tag_input"], 10)
        old = self.page.locator(self.own["tag_old"]) if "tag_old" in self.own else None
        for _ in range(12):   # 平台自己猜的标签去掉，只留用户写的，也免得超过上限
            if old is None or not await old.count():
                break
            await old.first.click(timeout=4000)
            await self.pause(0.3)
        for tag in self.job["tags"]:
            await box.click(timeout=5000)
            await self.page.keyboard.insert_text(tag)
            await self.page.keyboard.press("Enter")
            await self.pause(0.5)
        have = {x.strip().lstrip("#") for x in await self.page.locator(self.own["tag_list"]).all_inner_texts()}
        if missing := [t for t in self.job["tags"] if t not in have]:
            raise CreatorError("标签没有填全：" + "、".join(missing))

    async def _topic(self, tag: str) -> Locator | None:
        """小红书要从候选里点选才算话题，只选文字完全一样的，免得挂错。别的平台打空格就行。"""
        if "topic_item" not in self.own:
            return None
        for item in (await self.page.locator(self.own["topic_item"]).all())[:10]:
            if re.split(r"\s", (await item.inner_text()).strip().lstrip("#"))[0] == tag:
                return item
        return None

    async def wait_uploaded(self) -> None:
        end = time.monotonic() + (BETA_UPLOAD_SEC if self.p.beta else config.UPLOAD_TIMEOUT_SEC + config.TRANSCODE_TIMEOUT_SEC)
        fail = re.compile(self.common["upload_fail_re"])
        while time.monotonic() < end:
            await self.guard()
            if await shown(self.page, fail):
                raise UploadFailed(f"{self.p.name}页面提示上传失败")
            await progress.read_upload(self.page, self.tid, UP_WORDS)
            if "uploading_re" in self.own:
                if not await shown(self.page, re.compile(self.own["uploading_re"])):
                    await self.pause(1)   # 「上传中」没了也可能是失败了，再看一眼
                    if await shown(self.page, fail):
                        continue
                    return
            elif await shown(self.page, re.compile(self.own["uploaded_re"])):
                return
            await self.pause(2)
        if self.p.beta:   # 提示语还没核验过，认不出不等于没传上去
            raise CreatorError("没认出视频传完没有，请在页面里看一眼")
        raise UploadFailed("等视频传完超时")

    async def declare_ai(self) -> None:
        entry = None
        for text in self.own["ai_entry"]:
            for frame in self.page.frames:
                loc = frame.get_by_text(text, exact=True).first
                if await loc.count() and await loc.is_visible():
                    entry = loc
                    break
            if entry:
                break
        if not entry:
            raise CreatorError("没找到声明入口")
        if "ai_entry_box" in self.own:  # 快手的「作者声明」是标签，旁边的下拉框才能点
            box = entry.locator(self.own["ai_entry_box"])
            entry = box if await box.count() else entry
        await self.click(entry)
        await self.pause(1.2)
        option = None
        for frame in self.page.frames:
            for loc in await frame.get_by_text(re.compile(self.common["ai_option_re"], re.I)).all():
                if await loc.is_visible():
                    option = loc
        if not option:
            raise CreatorError("没找到 AI 声明选项")
        name = (await option.inner_text()).strip()
        label = option.locator(self.common["ai_option_label"])   # 抖音的单选：文字点不到，要点外面整条
        await self.click(label if await label.count() else option)
        await self.pause(0.6)
        for s in self.common["ai_confirm"]:
            if b := await find(self.page, s):
                await self.click(b)
                await self.pause(0.8)
                break
        if "ai_value" in self.own:   # B 站选完，字在输入框里
            if name not in await self.page.locator(self.own["ai_value"]).first.input_value():
                raise CreatorError("声明没有选上")
        elif not await shown(self.page, re.compile(re.escape(name))):
            raise CreatorError("声明没有选上")

    async def choose_kind(self) -> None:
        """微博「类型」：默认「原创」。"""
        k = self.own["kind"]
        label = self.page.locator(k["label"]).filter(has_text=zh(k["name"])).first
        await self.click(label)
        await self.pause(0.6)
        if not await label.locator(k["input"]).is_checked():
            raise CreatorError(f"「{k['name']}」没有选上")

    async def _pick(self, items: str, names: list[str], word: str) -> str:
        """在展开的列表里挑一个：先按写好的名字，再按一样的字，最后按带这两个字的。没有就返回空。"""
        have: dict[str, Locator] = {}
        for x in await self.page.locator(items).all():
            if await x.is_visible():
                have.setdefault((await x.inner_text()).strip(), x)
        for name in [*names, word, *(n for n in have if n.startswith(word)), *(n for n in have if word in n)]:
            if name in have:
                await self.click(have[name])
                await self.pause(0.6)
                return name
        return ""

    async def choose_category(self) -> None:
        """B 站分区、微博分类：按设置的先后（默认 生活 → 科普 → 知识）选第一个有的，选完再读回来核对。"""
        c = self.own["category"]
        await self.click(await self.wait(c["open"], 10))
        await self.pause(0.8)
        for word in self.job["categories"]:
            top = await self._pick(c["items"], c["words"].get(word, []), word)
            if not top:
                continue
            want = [top]
            if "subs" in c:
                if not (sub := await self._pick(c["subs"], c["sub_words"].get(word, []), word)):
                    continue
                want.append(sub)
            got = await self._category_now()
            if not all(w in got for w in want):
                raise CreatorError(f"分类没有选上，页面上是「{got or '空的'}」")
            self.category = got
            return db.log(self.tid, f"分类选了「{got}」")
        raise CreatorError(f"没有找到{'、'.join(self.job['categories'])}这几类")

    async def _category_now(self) -> str:
        box = await find(self.page, self.own["category"]["value"], visible=False)   # 微博这一格高度是 0，字看得到但算「看不见」
        return " ".join((await box.inner_text()).split()) if box else ""

    async def set_cover(self) -> None:
        own = self.own
        if "cover_dialog" not in own:
            raise CreatorError(f"{self.p.name}的封面请在页面里自己放")
        if "cover_chooser" in own:    # 微博：点「上传封面」直接弹选文件，选完再裁剪
            async with self.page.expect_file_chooser(timeout=8000) as chooser:
                await (await self.wait(own["cover_chooser"], 8)).click(timeout=5000)
            await (await chooser.value).set_files(self.job["cover"])
        elif "cover_label" in own:    # 快手
            label = await self.wait(own["cover_label"], 8)
            await label.locator(own["cover_box"]).first.click(timeout=5000)
        elif "cover_entry" in own:    # 小红书：鼠标移到封面上才出现「编辑封面」（2026-12-23 改版后）
            if box := await find(self.page, own.get("cover_hover", "")) if own.get("cover_hover") else None:
                await box.hover(timeout=4000)
                await self.pause(0.5)
            await (await self.wait(own["cover_entry"], 8)).click(timeout=5000)
        else:                         # 抖音
            for text in own["cover_entry_text"]:
                entry = self.page.get_by_text(text, exact=True).first
                if await entry.count():
                    break
            else:
                raise CreatorError("没找到封面入口")
            await entry.hover(timeout=4000)
            await self.click(entry)
        dialog = self.page.locator(own["cover_dialog"]).first
        await dialog.wait_for(state="visible", timeout=8000)
        if "cover_tab_text" in own:
            tab = dialog.get_by_text(own["cover_tab_text"], exact=True).first
            if await tab.count() and await tab.is_visible():   # 小红书新版没有这个标签，直接就能放
                await self.click(tab)
                await self.pause(1)
        placed, end = "cover_chooser" in own, time.monotonic() + 12
        while not placed:      # 窗口先出来，里面的上传位置要过一会才有（2026-12-23 小红书真实遇到）
            for i, s in enumerate(own["cover_file"]):
                inputs = dialog.locator(s)
                if await inputs.count():
                    last = own.get("cover_file_last") or i > 0
                    await (inputs.last if last else inputs.first).set_input_files(self.job["cover"], timeout=10000)
                    placed = True
                    break
            else:
                if time.monotonic() > end:
                    raise CreatorError("封面窗口里没找到上传位置")
                await self.pause(0.5)
        await self.pause(3)
        if "cover_tick" in own:   # B 站要横竖两张，勾上「双比例同步」用同一张图
            tick = dialog.locator(own["cover_tick"]).first
            if await tick.count() and not await dialog.locator(own["cover_ticked"]).first.is_checked():
                await tick.click(timeout=5000)
                await self.pause(1.5)
        end = time.monotonic() + 60
        while time.monotonic() < end:
            await self.guard()
            if b := await self._cover_asks():
                await self.click(b)
                await self.pause(1.5)
            if not await dialog.is_visible():
                return
            for name in own["cover_ok"]:
                b = dialog.locator(own["cover_ok_css"]).filter(has_text=zh(name)).first if "cover_ok_css" in own else dialog.get_by_role(BUTTON, name=zh(name)).first
                if await b.count() and await b.is_visible() and await self._enabled(b):
                    await self.click(b)
                    for _ in range(8):   # 电脑忙时窗口要几秒才关，别急着再点
                        await self.pause(1)
                        if not await dialog.is_visible():
                            return
                        if await self._cover_asks():
                            break
            await self.pause(0.5)
        raise CreatorError("封面窗口没有关上")

    async def close_cover(self) -> None:
        """封面没放成时把那个窗口关掉，别挡着后面的步骤。只点「取消」。"""
        try:
            d = self.page.locator(self.own.get("cover_dialog") or "#none").first
            b = (d.locator(self.own["cover_cancel"]) if "cover_cancel" in self.own else d.get_by_role(BUTTON, name=zh("取消"))).first
            if await d.is_visible() and await b.count():
                await self.click(b)
                await self.pause(1)
        except (Error, CreatorError):
            pass

    async def declare_original(self) -> None:
        """小红书「原创声明」：用户勾了「声明原创」才来。打开开关 → 勾同意 → 点「声明原创」→ 读回来核对。"""
        o = self.own["original"]
        card = await self.wait(o["card"], 10)
        if await card.locator(o["input"]).first.is_checked():
            return
        await card.locator(o["switch"]).first.click(timeout=5000)
        d = await self.wait(o["dialog"], 8)
        await d.locator(o["agree"]).first.click(timeout=5000)
        await self.pause(0.6)
        go = d.locator(o["go"]).first
        if not await d.locator(o["agreed"]).first.is_checked() or not await go.is_enabled():
            raise CreatorError("同意声明没有勾上")
        await go.click(timeout=5000)
        await d.wait_for(state="hidden", timeout=8000)
        await self.pause(0.5)
        if not await card.locator(o["input"]).first.is_checked():
            raise CreatorError("原创声明没有打开")
        db.log(self.tid, "已按你的设置同意《原创声明须知》，声明了原创")

    async def _cover_asks(self) -> Locator | None:
        """抖音点「完成」后会再问要不要设横封面（2026-12-23 真实遇到）。选不设，平台自己按竖封面生成。"""
        for name in self.common["cover_skip"]:
            for b in await self.page.get_by_role(BUTTON, name=zh(name)).all():
                if await b.is_visible():
                    return b
        return None

    async def check_cover(self) -> None:
        """封面窗口关了不等于封面放好了：抖音要等它自己的智能封面算完才显示，实测要一两分钟。看到「选择封面」的空框没了才算。"""
        end = time.monotonic() + COVER_SEC
        while time.monotonic() < end:
            await self.guard()
            if not await shown(self.page, re.compile(f"^\\s*{self.own['cover_empty_text']}\\s*$")):
                return
            await self.pause(2)
        raise CreatorError("封面没有显示出来")

    # ---------- 定时 ----------
    async def set_schedule(self) -> None:
        """选「定时发布」、填时间，再读回来核对。对不上就算没成功，不会变成马上发。"""
        s, want = self.own["sched"], self.job["publish_at"]
        when = schedule.parse(want)
        if bad := schedule.check_for(self.p, when, creating=False):
            raise CreatorError(bad)
        box = await find(self.page, s["input"])
        if box is None:
            on = await self.wait(s["on"], 15)
            await on.scroll_into_view_if_needed(timeout=5000)
            await on.click(timeout=8000, force=True)     # 只是选项，不是发布按钮
            box = await self.wait(s["input"], 10)
        if "dates" in s:
            await self._pick_parts(box, when)
        elif "panel" in s:
            await self._pick_time(s, box, when)
        else:
            await box.click(timeout=8000)
            await self.page.keyboard.press("Control+A")
            await self.page.keyboard.type(want, delay=40)
            await self.page.keyboard.press("Enter")
        if "close" in s:   # 日历还开着，点一下别处收起来，免得挡住发布按钮
            await self.pause(0.5)
            if (away := await find(self.page, s["close"])) is not None:
                await away.click(timeout=5000)
        await self.pause(1)
        await self.same_time()
        db.log(self.tid, f"已设好{self.p.name}的定时：北京时间 {want}，到点由平台自己发，电脑可以关")

    async def _pick_time(self, s: dict, box: Locator, when) -> None:
        """快手的时间框不能打字，要在日历里点。"""
        await box.click(timeout=8000)
        panel = self.page.locator(s["panel"]).first
        await panel.wait_for(state="visible", timeout=8000)
        day = panel.locator(s["day"].format(day=when.strftime("%Y-%m-%d"))).first
        if not await day.count():     # 跨月：往后翻一页
            await panel.locator(s["next"]).first.click(timeout=5000)
            await self.pause(0.6)
        if not await day.count() or "disabled" in (await day.get_attribute("class") or ""):
            raise CreatorError(f"{self.p.name}的日历里不能选 {when:%m-%d}")
        await day.click(timeout=5000)
        for i, v in enumerate((when.hour, when.minute)):
            await panel.locator(s["col"]).nth(i).locator(s["cell"]).filter(has_text=re.compile(rf"^\s*{v:02d}\s*$")).first.click(timeout=5000)
            await self.pause(0.3)
        await panel.locator(s["ok"]).first.click(timeout=5000)

    async def _pick_parts(self, box: Locator, when) -> None:
        """B 站：日期和时间分两个框点选，还能选时区，必须是北京时间。"""
        s = self.own["sched"]
        if not re.search(s["zone_re"], await box.locator(s["zone"]).first.input_value()):
            raise CreatorError(f"{self.p.name}页面上选的不是北京时间，请自己设定时")
        await box.locator(s["date"]).first.click(timeout=5000)
        panel = box.locator(s["dates"]).first
        await panel.wait_for(state="visible", timeout=5000)
        want = s["title_fmt"].format(y=when.year, m=when.month)
        for _ in range(2):
            if (await panel.locator(s["title"]).first.inner_text()).strip() == want:
                break
            await panel.locator(s["next"]).first.click(timeout=5000)
            await self.pause(0.6)
        else:
            if (await panel.locator(s["title"]).first.inner_text()).strip() != want:
                raise CreatorError(f"{self.p.name}的日历翻不到 {when:%m} 月")
        await self._cell(panel.locator(s["cells"]), str(when.day), f"{when:%m-%d}")
        await self.pause(0.5)
        if not await box.locator(s["times"]).count():
            await box.locator(s["time"]).first.click(timeout=5000)
            await self.pause(0.5)
        for i, v in enumerate((when.hour, when.minute)):
            await self._cell(box.locator(s["cols"]).nth(i).locator(s["cell"]), f"{v:02d}", f"{when:%H:%M}")
            await self.pause(0.4)

    async def _cell(self, cells: Locator, text: str, what: str) -> None:
        c = cells.filter(has_text=re.compile(rf"^\s*{text}\s*$")).first
        if not await c.count() or "disabled" in (await c.get_attribute("class") or ""):
            raise CreatorError(f"{self.p.name}不能选 {what}")
        await c.click(timeout=5000)

    async def same_time(self) -> None:
        s = self.own["sched"]
        box = await find(self.page, s["input"])
        if "read" in s:
            got = " ".join(t.strip() for t in (await self.page.locator(s["read"]).all_inner_texts())[:2]) if box else ""
        else:
            got = (await box.input_value()).strip()[:16] if box else ""
        if got != self.job["publish_at"]:
            raise CreatorError(f"定时没设对：要 {self.job['publish_at']}，页面上是「{got or '没有时间'}」")

    async def _enabled(self, b: Locator) -> bool:
        return await b.is_enabled() and self.common["disabled_class"] not in (await b.get_attribute("class") or "")

    async def fill(self) -> None:
        """填写整页。视频没传上去就停在那一步，还没点发布，所以重新打开页面从头传一次，再不行就算失败。"""
        try:
            return await self._fill()
        except UploadFailed as e:
            db.log(self.tid, f"上传没成功：{e}。截图：{await self.snap(self.page, self.tid, 'upload_failed')}", "warn")
            if "超时" in str(e):   # 已经等了很久，不再从头等一遍
                raise
        self.missed.clear()
        self.whys.clear()
        self.tell("filling", "上传失败了，10 秒后自动重新传一次")
        await self.pause(RETRY_UPLOAD_SEC)
        progress.again(self.tid)
        try:
            await self._fill()
        except UploadFailed as e:
            raise UploadFailed(f"{e}，自动重传了一次还是不行") from e

    async def _fill(self) -> None:
        target = await self.entry()
        db.log(self.tid, f"已打开{self.p.name}发布页，登录正常")
        db.set_task_state(self.tid, "uploading")
        progress.at(self.tid, "上传视频")
        self.tell("filling", "正在上传视频")
        if ready := self.job.get("ready"):   # 开窗口的同时在检查视频，多半已经好了
            self.job.update(await ready)
        progress.uploading(self.tid, self.job["account_id"], self.job["video"])
        if await target.evaluate("e => e.tagName") == "INPUT":
            await put_file(self.page, target, self.job["video"])
        else:
            for left in (3, 2, 1, 0):   # 微博页面刚出来时按钮点了没反应，过几秒才行（2026-12-24 真实遇到）
                try:
                    async with self.page.expect_file_chooser(timeout=5000) as chooser:
                        await target.click(timeout=8000)
                    await (await chooser.value).set_files(self.job["video"])
                    break
                except TimeoutError as e:
                    if not left:
                        raise CreatorError("点了上传按钮，但没有出现选文件的窗口（页面可能改版，或被别的提示挡住）") from e
                    await self.guard()
        try:
            await self.wait(self.own["editor"], BETA_FORM_SEC if self.p.beta else 300)
        except CreatorError:
            if not self.p.beta:
                raise
            # 页面还没核验过，认不出填写的地方：视频已经在传，停下让用户在页面里填，不关窗口
            self.missed.append("填写内容")
            self.whys["填写内容"] = "没认出填写的地方，视频已经选好了"
            db.log(self.tid, f"没认出{self.p.name}填写的地方，截图：{await self.snap(self.page, self.tid, 'missed')}", "warn")
            db.set_task_state(self.tid, "transcoding")
            return db.set_task_state(self.tid, "ready")
        db.set_task_state(self.tid, "transcoding")
        await self.pause(1.5)
        await self.tidy()
        if self.job["title"]:
            await self.step("填标题", self.fill_title)
        await self.step("填描述", self.fill_text)
        if self.job["tags"]:
            await self.step("打话题", self.fill_tags)
        await self.step("等视频传完", self.wait_uploaded)
        await self.tidy()
        if self.job["cover"]:
            await self.step("放封面", self.set_cover)
            if "放封面" in self.missed:
                await self.close_cover()
        elif self.own.get("cover_need"):
            self.missed.append("放封面")
            self.whys["放封面"] = "平台要有封面，这次没能从视频里截出来，请自己放一张"
        if "kind" in self.own:
            await self.step("选类型", self.choose_kind)
        if "category" in self.own:
            await self.step("选分类", self.choose_category)
        if self.job.get("original") and "original" in self.own:
            await self.step("声明原创", self.declare_original)
        if self.job["ai"]:
            await self.step("勾选 AI 声明", self.declare_ai)
        elif self.own.get("ai_required"):   # 平台必填。没勾 AI 就不知道该选哪一项，不替用户声明
            self.missed.append("选创作声明")
            self.whys["选创作声明"] = "平台必填，你没勾「含 AI 生成内容」，要你自己选一项"
        if self.job["cover"] and "放封面" not in self.missed and "cover_empty_text" in self.own:
            await self.step("核对封面", self.check_cover)
        if self.job.get("publish_at"):   # 放在最后：上传慢的话，前面设好的时间可能已经太近了
            await self.step("设定时间", self.set_schedule)
        await self.guard()
        db.set_task_state(self.tid, "ready")

    # ---------- 停下等用户 ----------
    def _ready_message(self) -> str:
        if self.missed:
            return f"停在发布前了。这几步没成功：{'、'.join(m + (f'（{self.whys[m]}）' if self.whys.get(m) else '') for m in self.missed)}。请在{self.p.name}页面里补好{'，再看一下' + self.p.todo if self.p.todo else ''}，再自己点发布"
        if self.p.one_click:
            return "填好了，请看一眼页面，没问题就点「发布」"
        if self.p.todo:
            return f"填好了。请在{self.p.name}页面里看一下{self.p.todo}，再自己点发布"
        return f"填好了，请看一眼，没问题就在{self.p.name}页面里自己点发布"

    async def _editor_here(self) -> bool:
        return not self.sent and await find(self.page, self.own["editor"]) is not None

    async def hold(self) -> dict:
        """停在发布前，等用户点发布 / 在页面里自己发 / 登记结果。"""
        self.filled = True
        progress.at(self.tid, progress.LAST)
        if re.search(self.own["done_url_re"], self.page.url):  # 填完到这里之间用户已经自己点了
            self.sent = True
        if r := await self._auto():
            return r
        if not self.clicked:
            self.tell(*(("ready", self._ready_message()) if self.phase != "ready" else (self.phase, self.message)))
            self.call(f"{self.p.name}填好了，等你发布：{self.job['nickname']}")
        turn.park(self.tid)   # 后面只等用户，不再自动填，让别的账号先做
        # 自动发的点过了却没看到结果：少等一会，免得后面的平台一直排着
        end, warned = time.monotonic() + (min(WAIT_USER_SEC, WAIT_USER_SEC if self.refused else AUTO_UNSURE_SEC) if self.clicked else WAIT_USER_SEC), self.clicked and not self.refused
        while time.monotonic() < end:
            if not warned and end - time.monotonic() < min(600, WAIT_USER_SEC / 2):   # 快到点了再叫一次
                warned = True
                self.call(f"{self.p.name}还在等你，10 分钟后会关掉窗口：{self.job['nickname']}")
            action, self.action = self.action, ""
            await self._done_text()
            if action == "publish":
                self.busy = True
                try:
                    if r := await self.publish():
                        return r
                finally:
                    self.busy = False
                end, warned = time.monotonic() + (AUTO_UNSURE_SEC if self.clicked and not self.refused else WAIT_USER_SEC), self.clicked
            elif action == "sent":
                self._posting()
                return {"ok": True, "evidence": "你登记为已发布"}
            elif action == "not_sent":
                return {"ok": False, "error": "你登记为没有发布，窗口已关，可以重试"}
            elif self.sent and self.phase != "check":
                self._posting()
                if self.clicked or self.proved or self.own.get("done_sure") or not self.p.one_click:  # 程序点过发布，平台说发好了，或小红书专门的成功页
                    return {"ok": True, "evidence": self._evidence()}
                # 抖音、快手、B 站跳的是作品管理页，用户自己也可能点进去，所以去作品列表里核对，不问用户
                self.tell("check", "看起来已经发布了，正在自己核对")
                return {"ok": False, "error": f"{db.UNCONFIRMED_MARK}：你可能在页面里自己点了发布，{self.p.name}已经跳到作品列表"}
            await self.pause(1)
        if self.clicked or self.phase == "check" or not await self._editor_here():
            return {"ok": False, "error": f"{db.UNCONFIRMED_MARK}：点了发布，没看到{self.p.name}的成功提示"}
        return {"ok": False, "error": f"等了 {WAIT_USER_SEC // 60} 分钟没有点发布，窗口已关，没有发出，可以重试"}

    async def _auto(self) -> dict | None:
        """用户在预览页确认过自动发：全部填好才替他点一次发布。没填全、按钮点不了就返回 None，照旧停下等用户。"""
        if not self.job.get("auto") or not self.p.one_click or self.missed or self.sent:
            return None
        self.busy = True
        try:
            self.tell("publishing", "都填好了，按你确认过的自动发布")
            for i in range(AUTO_TRIES):   # 刚填完平台可能还在检查，按钮要等几秒才亮
                if i:
                    await self.pause(5)
                if (r := await self.publish()) or self.clicked or self.sent:
                    return r
        finally:
            self.busy = False
        return None

    async def _notices(self) -> list[str]:
        """平台弹出来的短提示。读不到就算了。"""
        out = []
        for f in self.page.frames:
            try:
                out += [" ".join((await x.inner_text(timeout=300)).split()) for x in (await f.locator(self.common["notice"]).all())[:6] if await x.is_visible()]
            except Error:
                continue
        return [w for w in out if 1 < len(w) <= 80]

    def _evidence(self) -> str:
        return f"{self.p.name}回答发布成功" if self.proved else f"{self.p.name}已跳到发布完成的页面"

    def _posting(self) -> None:
        """进入「可能已发出」：先落库再动手，中途崩溃也会标结果未确认。"""
        if db.get_task(self.tid)["state"] != "posting":
            db.set_task_state(self.tid, "posting")
            db.mark_account_posting(self.job["account_id"], time.time())

    async def _publish_button(self) -> Locator:
        name = zh(self.own.get("publish_name") or self.common["publish_name"])
        if h := self.own.get("publish_host"):
            hosts = [x for x in await self.page.locator(h["css"]).all() if await x.is_visible()]
            text = re.sub(r"\s", "", (await hosts[0].get_attribute(h["text"]) or "")) if len(hosts) == 1 else ""
            if text == "发布" or self.job.get("publish_at") and text == "定时发布":
                return HostButton(self.page, hosts[0], h)
            raise CreatorError("没有认准平台的发布按钮，请在平台页面里自己点")
        ways = [lambda f: f.get_by_role(BUTTON, name=name), lambda f: f.get_by_text(name)]
        if self.job.get("publish_at"):   # 选了定时，有的平台按钮会改叫「定时发布」
            ways.insert(0, lambda f: f.get_by_role(BUTTON, name=zh("定时发布")))
        for find_by in ways:
            found = [x for f in self.page.frames for x in await find_by(f).all() if await x.is_visible()]
            if len(found) == 1:
                return found[0]
            if found:
                break
        raise CreatorError("没有认准平台的发布按钮，请在平台页面里自己点")

    async def publish(self) -> dict | None:
        """点一次发布，然后只看结果。点过之后无论如何都不再点。返回 None = 还没有结论，继续等用户。"""
        if self.clicked or self.missed or not self.p.one_click:
            return None
        try:
            await self.guard()
            if not await self._editor_here():
                raise CreatorError("页面已经不是填好的内容了，没有点发布")
            if self.job.get("publish_at"):   # 平台有时会把时间悄悄改回去，点之前再看一眼
                await self.same_time()
            if self.category and (now := await self._category_now()) != self.category:
                raise CreatorError(f"分类被页面改成了「{now or '空的'}」，原来选的是「{self.category}」")
            button = await self._publish_button()
            if not await self._enabled(button):
                raise CreatorError("平台的发布按钮还不能点，没有点发布，请看页面提示")
            await button.click(timeout=5000, trial=True)  # 先确认点得到
        except (Error, CreatorError) as e:
            if self.page.is_closed():
                raise WindowClosed("平台窗口被关掉了") from e
            if self.sent:
                return None
            self.tell("ready", f"没有点发布：{plain(e)}。可以在平台页面里处理好再点，或自己发")
            return None
        self.clicked = True
        self._posting()
        said = set(await self._notices())   # 点之前就有的提示不算
        self.tell("publishing", "已点发布，正在等平台返回结果")
        try:
            await button.click(timeout=8000, no_wait_after=True)
        except Error as e:
            if self.page.is_closed():
                raise WindowClosed("平台窗口被关掉了") from e
        end = time.monotonic() + RESULT_SEC
        words: list[str] = []
        heard = False
        while time.monotonic() < end and not self.sent:
            if self.refused and not heard:   # 平台说不收：再等几秒，看是不是要安全验证
                heard, end = True, min(end, time.monotonic() + 5)
            await self._done_text()
            words += [w for w in await self._notices() if w not in said and w not in words]
            if await self.guard():
                end = time.monotonic() + RESULT_SEC
            await self.pause(0.5)
        if self.sent:
            return {"ok": True, "evidence": self._evidence()}
        if self.refused and self.refused not in words:
            words.insert(0, self.refused)
        db.log(self.tid, f"点过发布以后的截图：{await self.snap(self.page, self.tid, 'unsure')}", "warn")
        hint = f"平台当时提示「{'；'.join(words)[:80]}」。" if words else ""
        if self.refused:      # 平台明说不收，要用户看怎么改
            self.tell("unsure", f"平台没有收下这一条。{hint}在页面里处理好再自己点发布，或点「没发布」")
            self.call(f"{self.p.name}没有收下，要你看一下")
            return None
        if not await self._editor_here():   # 页面已经换了，留着也没用，马上去作品列表核对
            db.log(self.tid, f"点过发布，没看到成功提示。{hint}", "warn")
            return {"ok": False, "error": f"{db.UNCONFIRMED_MARK}：点了发布，没看到{self.p.name}的成功提示"}
        self.tell("unsure", f"已点过发布，还没看到成功提示。{hint}页面上有要处理的就处理一下；{max(1, AUTO_UNSURE_SEC // 60)} 分钟后软件自己到作品列表核对，不用你查")
        return None


# ---------------- 备素材 ----------------
def prepare(p: platforms.Platform, video: str, sha: str, cover: str, fit: bool, need: bool = False) -> tuple[str, str, list[str]]:
    """返回 (要上传的视频, 封面, 说明)。在线程里跑（要调 ffmpeg）。视频坏了直接报错，不上传。"""
    folder, notes = config.DATA / "prepared" / (sha or "nosha")[:16], []
    out = Path(video)
    if not media.find_ffmpeg():
        notes.append("这台电脑没有 ffmpeg，没做画面适配和检查，直接用原片")
    else:
        info = media.probe(video)
        size = None
        if fit:
            out, note = media.render(video, info, p.code, folder)
            notes.append(note)
            if out != Path(video):
                size = media.target_size(p.code, info)[0]
        errors, warnings = media.check_video(out, info, size)
        if errors:
            raise CreatorError("视频检查没通过：" + "；".join(errors))
        notes += warnings
        if need and not cover:   # B 站没有封面不让发，用户没放就从视频里截一张
            try:
                shot = folder / "frame.png"
                cover = str(shot if shot.is_file() else media.frame(video, shot))
                notes.append(f"没放封面，从视频里截了一张画面给{p.name}当封面")
            except (RuntimeError, OSError) as e:
                notes.append(f"没能从视频里截封面：{str(e)[:80]}")
    if cover:
        try:
            tag = f"{Path(cover).stat().st_mtime_ns:x}_{Path(cover).stat().st_size:x}"
            made = folder / f"cover_{tag}_{p.cover[0]}x{p.cover[1]}.jpg"
            cover = str(made if made.exists() else media.make_cover(cover, p.cover, made))
        except ImportError:
            notes.append("没有装 Pillow，封面没改比例，直接用原图")
        except OSError as e:
            raise CreatorError(f"封面图片打不开：{e}") from e
    return str(out), cover, notes


async def put_file(page, target, path: str) -> None:
    """把文件放进上传框。软件自带的窗口由它自己从硬盘读：Playwright 会把整个文件转成文字塞过去，
    超过 50MB 不肯传，30MB 在忙的电脑上也会超时（2026-12-23 抖音真实遇到）。"""
    if not getattr(page.context, "dagou_pid", 0):
        return await target.set_input_files(path)
    key = "__dagou_file"
    await target.evaluate("(e, k) => { e.ownerDocument.defaultView[k] = e }", key)
    cdp = await page.context.new_cdp_session(page)
    try:
        r = await cdp.send("Runtime.evaluate", {"expression": f"""(function find(w) {{
            try {{ if (w.{key}) return w.{key}; }} catch {{ return null; }}
            for (let i = 0; i < w.frames.length; i++) {{ const x = find(w.frames[i]); if (x) return x; }}
            return null; }})(window)"""})
        oid = r["result"].get("objectId")
        if not oid:
            raise CreatorError("上传框不见了，没有放进视频")
        await cdp.send("DOM.setFileInputFiles", {"files": [path], "objectId": oid})
    finally:
        await cdp.detach()
        for f in page.frames:   # 放进视频后上传框往往就没了，所以按页面清，清不掉也不算错
            try:
                await f.evaluate("k => { delete window[k] }", key)
            except Error:
                pass


# ---------------- 一条任务 ----------------
async def run(task: dict, account: dict, asset_path: str, snapshot: Callable, dry_run: bool = False) -> dict:
    """备素材 → 打开窗口 → 上传填写 → 停下等用户 → 记结果。任务状态、去重、日志都用大o狗分发版原有的。"""
    from . import session, settings, works
    from .copytext import split_tags, tail_tags

    tid, p = task["id"], platforms.of(account)
    text, more = tail_tags(task.get("descr") or "")   # 老任务点「重试」时文案还是旧的，话题个数在这里再管一次
    tags = split_tags(" ".join([task.get("topics") or "", *more]))
    if p.tags_max and len(tags) > p.tags_max:
        db.log(tid, f"{p.name}最多 {p.tags_max} 个话题，去掉了：" + "、".join(tags[p.tags_max:]), "warn")
        tags = tags[:p.tags_max]
    a: Assist | None = None

    def fail(msg: str) -> dict:
        t = db.get_task(tid)
        maybe = t["state"] == "posting" or (a is not None and a.filled)
        if maybe and db.UNCONFIRMED_MARK not in msg:
            untouched = a is not None and a.phase == "ready" and not (a.clicked or a.sent) and t["state"] != "posting"
            why = f"软件没有点过发布，多半没发出，重试前先到{p.name}作品列表看一眼" if untouched else f"可能已经发出，请先到{p.name}作品列表核对"
            msg = f"{db.UNCONFIRMED_MARK}（{why}）：{msg}"
        db.set_task_state(tid, "failed", msg[:300])
        db.log(tid, msg[:500], "error")
        return {"ok": False, "error": msg}

    own = _sel(p.code)[1]
    steps = [("打开平台页面", True), ("上传视频", True), ("填标题", task.get("post_title")), ("填描述", True), ("打话题", tags),
             ("等视频传完", True), ("放封面", task.get("cover") or own.get("cover_need")), ("选类型", "kind" in own), ("选分类", "category" in own), ("声明原创", task.get("original") and "original" in own), ("勾选 AI 声明", task.get("ai")), ("核对封面", (task.get("cover") or own.get("cover_need")) and "cover_empty_text" in own), ("设定时间", task.get("publish_at"))]
    progress.begin(tid, [n for n, want in steps if want])
    if task.get("publish_at") and (bad := schedule.check_for(p, schedule.parse(task["publish_at"]), creating=False)):
        return fail(f"{bad}。没有发出，请重新选时间再发")   # 排队太久，平台已经不收这个时间了
    db.set_account_state(account["id"], status="busy")
    db.bump_attempt(tid)
    db.log(tid, f"开始执行，{p.name}账号={account['nickname']}{'（演练，不发布）' if dry_run else ''}")
    try:
        sha = (db.q1("SELECT sha256 FROM assets WHERE id=?", (task["asset_id"],)) or {}).get("sha256") or ""
        async def material() -> dict:
            v, c, notes = await asyncio.to_thread(prepare, p, asset_path, sha, (task.get("cover") or "").strip(), bool(task.get("fit")), bool(own.get("cover_need")))
            for n in notes:
                db.log(tid, f"素材：{n}")
            return {"video": v, "cover": c, "ready": None}

        ready = asyncio.create_task(material())   # 和开窗口同时做，省几秒
        ready.add_done_callback(lambda t: t.cancelled() or t.exception())
        async with session.task_window(account) as ctx:
            page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            job = {"platform": p, "account_id": account["id"], "nickname": account["nickname"], "video": asset_path, "cover": (task.get("cover") or "").strip(), "ready": ready,
                   "title": task.get("post_title") or "", "descr": text,
                   "tags": tags, "ai": bool(task.get("ai")), "original": bool(task.get("original")), "auto": bool(task.get("auto")), "publish_at": task.get("publish_at") or "", "categories": settings.categories()}
            a = LIVE[tid] = Assist(tid, page, job, snapshot)
            try:
                await a.fill()
                db.log(tid, f"填好后的截图：{await snapshot(page, tid, 'filled')}")
                if dry_run:
                    db.set_task_state(tid, "failed", "演练模式，未点发布")
                    return {"ok": True, "dry_run": True}
                r = await a.hold()
                if r["ok"]:
                    db.set_task_state(tid, "done")
                    db.log(tid, f"{'已交给平台定时，到点自动发' if job['publish_at'] else '发布完成'}：{r['evidence']}")
                else:
                    db.set_task_state(tid, "failed", r["error"])
                    db.log(tid, r["error"], "warn")
                if r["ok"] or db.UNCONFIRMED_MARK in r["error"]:
                    LIVE.pop(tid, None)     # 已经有结果，界面不再显示要用户点的按钮
                    if await works.look(page, account, tid) and not r["ok"]:
                        return {"ok": True, "evidence": "作品列表里有这一条"}
                return r
            except (Error, CreatorError) as e:
                if not page.is_closed():
                    db.log(tid, f"失败截图：{await snapshot(page, tid, 'failed')}", "warn")
                    raise
                raise WindowClosed("平台窗口被关掉了") from e
    except asyncio.CancelledError:
        if tid not in STOPPED and db.get_task(tid)["state"] not in ("done", "failed"):   # 已经有结果的不改
            fail("队列被停止，窗口已关")
        raise
    except session.ProfileBusyError as e:
        return fail(str(e))
    except CreatorError as e:
        return fail(str(e))
    except Exception as e:  # noqa: BLE001
        log.exception("任务 %s 异常", tid)
        return fail(f"{type(e).__name__}: {str(e).splitlines()[0][:200] if str(e) else ''}")
    finally:
        LIVE.pop(tid, None)
        db.set_account_state(account["id"], status="idle")
