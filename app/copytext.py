"""抖音 / 快手 / 小红书的文案整理：查禁用词，按各平台字数整理标题、简介、话题。纯函数。

缩短和忽略都写进 notes，排队前在「发布计划」里给用户看，不会悄悄改。
"""
from __future__ import annotations

import re

from .platforms import Platform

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
    everything_tags = split_tags(topics)
    tags = everything_tags[: p.tags_max] if p.tags_max else everything_tags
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

    line = " ".join("#" + t for t in tags)
    if p.title_max:
        out_title, text = shorten(title, p.title_max), descr
        if out_title != title:
            notes.append(f"标题超过 {p.title_max} 字，已缩短")
    else:
        out_title, text = "", f"{title}\n{descr}".strip()
        notes.append(f"{p.name}没有标题栏，标题放在描述第一行")
    body = shorten(text, p.descr_max - len(line) - 1)  # 话题和描述在同一个输入框里，一起算字数
    if body != text:
        notes.append(f"描述加话题超过 {p.descr_max} 字，描述已缩短")
    if len(tags) < len(everything_tags):
        notes.append(f"话题只保留前 {p.tags_max} 个")
    return {"title": out_title, "descr": body, "tags": tags, "errors": errors, "notes": notes}
