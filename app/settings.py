"""T15：界面里可改的设置。存 settings 表（JSON），没存过的用这里的默认值。

运行参数类（账号间隔、保鲜、登录时效）保存后写回 config 模块，队列下一条任务起生效；
默认值仍来自 config（环境变量 / 原默认），这里不改任何默认值。
"""
from __future__ import annotations

import re
import uuid
from urllib.parse import urlparse

from . import config, db, secretbox

WEBHOOK_HOSTS = {  # 只允许这三家的群机器人地址（https），防止把通知发到别的地方
    "wecom": ("qyapi.weixin.qq.com", "/cgi-bin/webhook/send"),
    "feishu": ("open.feishu.cn", "/open-apis/bot/v2/hook/"),
    "lark": ("open.larksuite.com", "/open-apis/bot/v2/hook/"),
    "dingtalk": ("oapi.dingtalk.com", "/robot/send"),
}
WEBHOOK_NAMES = {"wecom": "企业微信", "feishu": "飞书", "lark": "飞书（海外 Lark）", "dingtalk": "钉钉"}
BOT_NAMES = {"wecom_ai": "企业微信智能机器人", **WEBHOOK_NAMES, "wecom": "企业微信群机器人", "qq": "QQ 机器人"}
SECRETS = ("url", "secret")   # 存库前加密的两项（地址里带着密钥）
MAX_WEBHOOKS = 10
QQ_TARGETS = ("group", "user")


def defaults() -> dict:
    return {
        # 运行参数（默认 = 当前 config，不改默认值）
        "min_gap": config.MIN_GAP_SEC, "max_gap": config.MAX_GAP_SEC,
        "keepalive_hours": config.KEEPALIVE_HOURS, "login_ttl_hours": config.LOGIN_TTL_HOURS,
        # 自动同步作品：0.22.0 起默认开（用户要的：不用记着点同步）
        "monitor_on": True, "monitor_min": 30, "monitor_max": 60,
        "fresh_hours": 2, "fresh_min": 10, "fresh_max": 15,
        # 规则：0 = 不提醒
        "hot_rate": 0, "hot_likes": 0, "hot_comments": 0, "cold_hours": 2, "cold_views": 0,
        # 通知
        "notify_need_you": True, "notify_offline": True, "notify_task_failed": True, "notify_rules": True,
        "notify_review": True, "notify_comment": True,
        "comments_on": True,          # 同步作品时顺便读评论数变了的作品
        "daily_on": True, "daily_at": "21:00",   # 每日日报，北京时间
        "direct_net": True,     # 平台页面直接走网线，不经过代理软件，见 direct.py
        "toast_on": True, "sound_on": True, "webhooks": [],
        "category_first": "life",   # B 站分区、微博分类先选哪一类，见 CATEGORY_ORDER
    }


CATEGORY_ORDER = {"life": ("生活", "科普", "知识"), "know": ("科普", "知识", "生活")}


def categories() -> tuple[str, ...]:
    return CATEGORY_ORDER.get(get_all()["category_first"], CATEGORY_ORDER["life"])


# 数字项的范围：(最小, 最大)。监控频率的下限按功能对照第 24 项：每号不低于 30 分钟、新作品不低于 10 分钟
RANGES = {
    "min_gap": (30, 3600), "max_gap": (30, 7200), "keepalive_hours": (0, 48), "login_ttl_hours": (1, 240),
    "monitor_min": (30, 720), "monitor_max": (30, 1440), "fresh_hours": (0, 24), "fresh_min": (10, 120), "fresh_max": (10, 240),
    "hot_rate": (0, 10_000_000), "hot_likes": (0, 10_000_000), "hot_comments": (0, 10_000_000), "cold_hours": (1, 72), "cold_views": (0, 10_000_000),
}
BOOLS = ("monitor_on", "notify_need_you", "notify_offline", "notify_task_failed", "notify_rules", "toast_on", "sound_on", "direct_net", "notify_review", "notify_comment", "comments_on", "daily_on")
NAMES = {"min_gap": "账号间隔下限", "max_gap": "账号间隔上限", "keepalive_hours": "保鲜间隔", "login_ttl_hours": "登录时效提醒",
         "monitor_min": "监控间隔下限", "monitor_max": "监控间隔上限", "fresh_hours": "新作品时长", "fresh_min": "新作品间隔下限",
         "fresh_max": "新作品间隔上限", "hot_rate": "播放提醒阈值", "hot_likes": "点赞提醒阈值", "hot_comments": "评论提醒阈值", "cold_hours": "低播放检查时间", "cold_views": "低播放阈值"}


def get_all() -> dict:
    s = defaults()
    s.update({k: v for k, v in db.get_settings().items() if k in s})
    s["webhooks"] = [_open(h) for h in s["webhooks"]]
    return s


def _open(h: dict) -> dict:
    """解密；换了电脑解不开的，保留原样并标上 broken，等用户重新填。"""
    out = {**h}
    for k in SECRETS:
        v = secretbox.unseal(h.get(k) or "")
        if v is None:
            out["broken"] = True
        else:
            out[k] = v
    return out


def _put(values: dict) -> None:
    if "webhooks" in values:
        values = {**values, "webhooks": [{k: secretbox.seal(v) if k in SECRETS else v for k, v in h.items() if k != "broken"} for h in values["webhooks"]]}
    db.put_settings(values)


def seal_old() -> int:
    """旧版的机器人密钥、代理密码是明文：换成加密的。返回改了几个。"""
    raw = db.get_settings().get("webhooks") or []
    n = sum(any(secretbox.seal(h.get(k) or "") != (h.get(k) or "") for k in SECRETS) for h in raw)
    if n:
        _put({"webhooks": raw})
    for r in db.q("SELECT id, password FROM proxies WHERE password<>''"):
        if (s := secretbox.seal(r["password"])) != r["password"]:
            db.execute("UPDATE proxies SET password=? WHERE id=?", (s, r["id"]))
            n += 1
    return n


def check_webhook(w: dict) -> tuple[dict | None, str]:
    kind = (w.get("kind") or "").strip()
    url = (w.get("url") or "").strip()
    secret = (w.get("secret") or "").strip()
    extra = {"id": str(w.get("id") or uuid.uuid4().hex[:12]), "on": bool(w.get("on", True))}
    name = (w.get("name") or "").strip()[:20]
    if url.startswith(secretbox.HEAD) or secret.startswith(secretbox.HEAD):
        return None, "原来的密钥是在另一台电脑（或另一个 Windows 用户）上存的，这里解不开，请点「编辑」重新填一次"
    if re.search(r"\s", url + secret):
        return None, "地址或密钥中间有空格或换行，请重新复制"
    if kind == "wecom_ai":
        app_id, openid = str(w.get("app_id") or "").strip(), str(w.get("openid") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_\-]{8,80}", app_id):
            return None, "Bot ID 不对，请到企业微信智能机器人的「API 模式」里点复制图标"
        if not secret:
            return None, "还没填 Secret（和 Bot ID 在同一页，要选「使用长连接」）"
        return {**extra, "kind": kind, "url": "", "secret": secret, "name": name, "app_id": app_id, "openid": openid,
                "target": "group" if w.get("target") == "group" else "user"}, ""
    if kind == "qq":
        app_id, openid = str(w.get("app_id") or "").strip(), (w.get("openid") or "").strip()
        target = w.get("target") or "group"
        if not re.fullmatch(r"\d{5,20}", app_id):
            return None, "QQ 机器人的 AppID 应该是一串数字，请到 QQ 开放平台的「开发设置」里复制"
        if not secret:
            return None, "QQ 机器人还没填 AppSecret（QQ 开放平台「开发设置」里复制）"
        if target not in QQ_TARGETS:
            return None, "QQ 机器人只能发到群或个人"
        if openid and not re.fullmatch(r"[A-Za-z0-9_\-]{8,80}", openid):
            return None, "这不是 QQ 机器人用的会话 ID（不是群号或 QQ 号），请用「自动获取」"
        return {**extra, "kind": kind, "url": "", "secret": secret, "name": name, "app_id": app_id, "target": target, "openid": openid}, ""
    if kind not in WEBHOOK_HOSTS:
        return None, "机器人类型只能是 飞书 / 企业微信 / QQ / 钉钉"
    host, path = WEBHOOK_HOSTS[kind]
    u = urlparse(url)
    tail = u.path[len(path):].strip("/") if kind in ("feishu", "lark") else u.query
    if u.scheme != "https" or u.hostname != host or not u.path.startswith(path) or not tail:
        return None, f"{WEBHOOK_NAMES[kind]} 的地址应以 https://{host}{path} 开头，请从群机器人设置里复制完整地址"
    if kind == "wecom" and secret:
        return None, "企业微信群机器人没有「加签」，密钥留空"
    return {**extra, "kind": kind, "url": url, "secret": secret, "name": name}, ""


def validate(changes: dict) -> tuple[dict, list[str]]:
    """校验界面提交的修改，返回 (可以保存的, 错误列表)。有错就一项都不存。"""
    cur = get_all()
    out, errs = {}, []
    for k, v in changes.items():
        if k not in cur:
            errs.append(f"未知设置项 {k}")
        elif k in BOOLS:
            out[k] = bool(v)
        elif k == "category_first":
            if v not in CATEGORY_ORDER:
                errs.append("分类只能选「生活优先」或「知识优先」")
                continue
            out[k] = v
        elif k == "daily_at":
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(v)):
                errs.append("日报时间要写成 21:00 这样")
                continue
            out[k] = str(v)
        elif k in RANGES:
            try:
                n = float(v)
            except (TypeError, ValueError):
                errs.append(f"{NAMES.get(k, k)} 要填数字")
                continue
            lo, hi = RANGES[k]
            if not lo <= n <= hi:
                errs.append(f"{NAMES.get(k, k)} 要在 {lo} ~ {hi} 之间")
                continue
            out[k] = int(n) if n == int(n) else n
        elif k == "webhooks":
            if not isinstance(v, list) or len(v) > MAX_WEBHOOKS:
                errs.append(f"机器人最多 {MAX_WEBHOOKS} 个")
                continue
            hooks = []
            old = {h["url"]: h.get("secret", "") for h in cur["webhooks"] if h["url"]}
            for w in v:
                w = dict(w) if isinstance(w, dict) else {}
                if w.get("keep_secret") and not w.get("secret"):  # 界面拿不到旧密钥：没改就沿用
                    w["secret"] = old.get((w.get("url") or "").strip(), "")
                h, e = check_webhook(w)
                if e:
                    errs.append(e)
                else:
                    hooks.append(h)
            out[k] = hooks
    merged = {**cur, **out}
    for lo, hi in (("min_gap", "max_gap"), ("monitor_min", "monitor_max"), ("fresh_min", "fresh_max")):
        if merged[lo] > merged[hi]:
            errs.append(f"{NAMES[lo]}不能大于{NAMES[hi]}")
    return (out if not errs else {}), errs


def save(changes: dict) -> list[str]:
    out, errs = validate(changes)
    if errs:
        return errs
    _put(out)
    apply()
    return []


def apply() -> None:
    """把运行参数写回 config（启动时和保存后调用）。保鲜间隔要重启才生效（保鲜循环启动时读一次）。"""
    s = get_all()
    config.MIN_GAP_SEC = int(s["min_gap"])
    config.MAX_GAP_SEC = int(s["max_gap"])
    config.KEEPALIVE_HOURS = float(s["keepalive_hours"])
    config.LOGIN_TTL_HOURS = float(s["login_ttl_hours"])


def public() -> dict:
    """给界面看：webhook 的密钥不回传，只说有没有。"""
    s = get_all()
    s["webhooks"] = [public_bot(w) for w in s["webhooks"]]
    return s


# ---------------- 机器人（存在 webhooks 里，一个一个改） ----------------
def public_bot(w: dict) -> dict:
    """地址里带着密钥（key= / hook/ 后面那串），也不回传，只给开头和末四位认一认。"""
    if w.get("broken"):
        return {**w, "url": "", "url_hint": "", "secret": "", "has_secret": False, "on": w.get("on", True)}
    url = w.get("url") or ""
    cut = max(url.rfind("="), url.rfind("/")) + 1
    return {**w, "url": "", "url_hint": f"{url[:cut]}****{url[-4:]}" if url else "", "secret": "", "has_secret": bool(w.get("secret")),
            "on": w.get("on", True)}


def bots() -> list[dict]:
    """老数据没有 id / 开关，补上再存一次。"""
    hooks = get_all()["webhooks"]
    if any(not h.get("id") for h in hooks):
        hooks = [{**h, "id": h.get("id") or uuid.uuid4().hex[:12], "on": h.get("on", True)} for h in hooks]
        _put({"webhooks": hooks})
    return hooks


def get_bot(bid: str) -> dict | None:
    return next((h for h in bots() if h["id"] == bid), None)


def save_bot(w: dict) -> tuple[dict | None, str]:
    """新增或修改一个。地址、密钥留空 = 沿用原来的（界面拿不到旧的）。"""
    hooks = bots()
    old = next((h for h in hooks if h["id"] == w.get("id")), None)
    if w.get("id") and not old:
        return None, "这个机器人已经删掉了"
    w = {**w}
    if old:
        w["kind"] = old["kind"]
        w["url"] = (w.get("url") or "").strip() or old["url"]
        if not (w.get("secret") or "").strip():
            w["secret"] = "" if w.get("clear_secret") else old.get("secret", "")
        if old["kind"] == "qq" and str(w.get("app_id") or "").strip() != old.get("app_id"):
            w["openid"] = ""   # 会话 ID 每个机器人都不一样，换了 AppID 就作废
        if old["kind"] == "wecom_ai":   # 会话只能经「获取会话」确认后改，不收界面传来的
            same_bot = str(w.get("app_id") or "").strip() == old["app_id"]
            w["openid"], w["target"] = (old["openid"], old["target"]) if same_bot else ("", "user")
    elif w.get("kind") == "wecom_ai":
        w["openid"] = ""
    h, err = check_webhook(w)
    if err:
        return None, err
    same = [x for x in hooks if x["id"] != h["id"] and x["kind"] == h["kind"] and (
        x["app_id"] == h["app_id"] if h["kind"] == "wecom_ai" else x["url"] == h["url"] if h["kind"] != "qq" else (x["app_id"], x["openid"]) == (h["app_id"], h["openid"]))]
    if same:
        return None, f"已经加过这个机器人了（{same[0]['name'] or BOT_NAMES[h['kind']]}），不用重复加，不然每条消息会发两遍"
    if not old and len(hooks) >= MAX_WEBHOOKS:
        return None, f"机器人最多 {MAX_WEBHOOKS} 个"
    _put({"webhooks": [h if x["id"] == h["id"] else x for x in hooks] if old else [*hooks, h]})
    return h, ""


def bind_bot(bid: str, openid: str, target: str) -> None:
    """用户确认后，记下企业微信智能机器人发到哪个会话。"""
    _put({"webhooks": [{**h, "openid": openid, "target": target} if h["id"] == bid else h for h in bots()]})


def del_bot(bid: str) -> bool:
    hooks = bots()
    left = [h for h in hooks if h["id"] != bid]
    _put({"webhooks": left})
    return len(left) < len(hooks)
