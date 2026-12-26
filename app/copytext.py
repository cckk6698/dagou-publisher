"""抖音 / 快手 / 小红书的文案整理：查禁用词，按各平台字数整理标题、简介、话题。纯函数。

缩短和忽略都写进 notes，排队前在「发布计划」里给用户看，不会悄悄改。
"""
from __future__ import annotations

import re

from . import postfields
from .platforms import SPH, Platform

BANNED = ("悬赏", "赏金", "赚钱", "赚零花", "日结", "秒提现", "零门槛", "结算", "报酬")
ABSOLUTE = re.compile(r"国家级|世界级|全网最|全国最|史上最|最便宜|最低价|最好用|第一品牌|全网第一|销量第一|顶级|百分百|100%|绝对有效|稳赚|保本")
CONTACT = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)|https?://|www\.|微信号|加微信|加我微|\bvx\b|V信|QQ群|扫码加", re.I)


def split_tags(text: str) -> list[str]:
    tags: list[str] = []
    for item in re.split(r"[\s,，、;；#＃]+", text or ""):
        item = "".join(c for c in item if c.isalnum())
        if item and item not in tags:
            tags.append(item)
    return tags


def tail_tags(text: str) -> tuple[str, list[str]]:
    """描述最后几行如果全是 #话题，拿出来当话题。平台把它们也算进话题个数，分开算会超。"""
    lines, tags = (text or "").rstrip().split("\n"), []
    while lines and (not lines[-1].strip() or re.fullmatch(r"\s*([#＃][^\s#＃]+[#＃]?\s*)+", lines[-1])):
        tags = split_tags(lines.pop()) + tags
    return "\n".join(lines).rstrip(), tags


def risky(text: str) -> list[str]:
    """容易被限流、删除的词，按出现的原样返回。"""
    packed = "".join(c for c in text if c.isalnum())
    hits = [w for w in BANNED if w in text or w in packed] + ABSOLUTE.findall(text) + [m[0] for m in CONTACT.finditer(text)]
    return list(dict.fromkeys(hits))


def short_title(title: str) -> str:
    """从标题里取一段当视频号短标题（6~16 字，只能有几种标点）。取不出合规的就不填。"""
    s = re.sub(r"[，,、。；;！!~～|｜\-—_/·…\s]+", " ", title or "").strip()
    s = "".join(c for c in s if postfields.check_short_title(c * postfields.SHORT_MIN) is None or c == " ")
    while s and postfields._weight(s) > postfields.SHORT_MAX:
        cut = s.rstrip().rfind(" ")
        s = s[:cut] if cut >= postfields.SHORT_MIN else s[:-1]
    s = s.strip()
    return s if s and postfields.check_short_title(s) is None else ""


def version(p: Platform, title: str, descr: str, topics: str) -> dict:
    """一份文案改成这个平台的版本，给用户看和改。按规则改字数、标题位置、话题个数和写法，不改写句子。"""
    title = (title or "").strip()
    if p.code == SPH:
        tags, st = split_tags(topics), short_title(title)
        return {"title": st, "descr": (descr or "").strip() or title, "topics": " ".join("#" + t for t in tags), "errors": [],
                "notes": [f"标题变成短标题「{st}」" if st else "标题太短或有不能用的符号，短标题留空"] if title else []}
    c = adapt(p, title, descr, topics)
    return {"title": c["title"], "descr": c["descr"], "topics": " ".join("#" + t for t in c["tags"]), "errors": c["errors"], "notes": c["notes"]}


def shorten(text: str, limit: int, least: int = 6) -> str:
    """超长时在标点处断开；找不到合适的标点才硬截。"""
    if len(text) <= limit:
        return text
    cut = text[:max(limit, 0)]
    for i in range(len(cut) - 1, least - 1, -1):
        if cut[i] in "。！？!?":
            return cut[: i + 1]
        if cut[i] in "，；、,; ：:|｜\n":
            return cut[:i].rstrip()
    return cut.rstrip()


def adapt(p: Platform, title: str, descr: str, topics: str) -> dict:
    """返回 {title, descr, tags, errors, notes}。errors 非空就不能排队。"""
    title, descr = (title or "").strip(), (descr or "").strip()
    descr, more = tail_tags(descr)
    everything_tags = split_tags(" ".join([topics or "", *more]))
    inside = len(set(re.findall(r"[#＃]([^\s#＃，。！？、,.!?]+)", descr)))   # 夹在句子里的话题平台也算个数
    tags = everything_tags[: max(p.tags_max - inside, 0)] if p.tags_max else everything_tags
    errors, notes = [], []
    if not title:
        errors.append("没有标题")
    everything = "\n".join([title, descr, *everything_tags])
    packed = "".join(c for c in everything if c.isalnum())  # 去掉空格标点再查，避免「日 结」漏掉
    if hits := [w for w in BANNED if w in everything or w in packed]:
        errors.append("文案里有禁用词：" + "、".join(hits))
    if m := CONTACT.search(everything):
        errors.append(f"文案里有联系方式或外部链接：{m[0]}")
    if words := sorted(set(ABSOLUTE.findall(everything))):
        notes.append("有绝对化用词：" + "、".join(words))

    line = " ".join(p.tag_style.format(t) for t in tags) if p.tag_style else ""   # 有单独标签栏的不占描述字数
    if p.title_max:
        out_title, text = shorten(title, p.title_max), descr
        if out_title != title:
            notes.append(f"标题超过 {p.title_max} 字，已缩短")
    else:
        out_title, text = "", f"{title}\n{descr}".strip()
        if title and descr.startswith(title):
            text = descr           # 已经是改好的版本，别再加一遍标题
        notes.append(f"{p.name}没有标题栏，标题放在描述第一行")
    body = shorten(text, p.descr_max - (len(line) + 1 if line else 0))  # 话题和描述在同一个输入框里，一起算字数
    if body != text:
        notes.append(f"描述加话题超过 {p.descr_max} 字，描述已缩短")
    if len(tags) < len(everything_tags):
        notes.append(f"{p.name}最多 {p.tags_max} 个话题，去掉了：" + "、".join(everything_tags[len(tags):]))
    return {"title": out_title, "descr": body, "tags": tags, "errors": errors, "notes": notes}
