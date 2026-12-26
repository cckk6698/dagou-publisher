"""用 tools/dog_src.jpg（豆包画的小奶狗）做大o狗分发版的图标：web/dog.png（界面用）和 web/dog.ico（桌面、窗口、任务栏用）。换图后重跑：python tools/make_icon.py"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance

HERE = Path(__file__).resolve().parent
WEB = HERE.parent / "web"
src = ImageEnhance.Brightness(Image.open(HERE / "dog_src.jpg").convert("RGB")).enhance(1.08)
K = src.width / 1536


def icon(size: int, box: tuple[int, int, int, int]) -> Image.Image:
    im = src.crop(tuple(int(v * K) for v in box)).resize((size * 4, size * 4), Image.LANCZOS)
    mask = Image.new("L", im.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, size * 4 - 1, size * 4 - 1], radius=int(size * 4 * .23), fill=255)
    im = im.convert("RGBA")
    im.putalpha(mask)
    return im.resize((size, size), Image.LANCZOS)


WHOLE, FACE = (50, 70, 1480, 1500), (150, 130, 1390, 1370)   # 小尺寸只留脸，不然看不清
icon(256, WHOLE).save(WEB / "dog.png", optimize=True)
sizes = (16, 20, 24, 32, 40, 48, 64, 128, 256)
ims = [icon(s, FACE if s <= 48 else WHOLE) for s in sizes]
ims[-1].save(WEB / "dog.ico", sizes=[(s, s) for s in sizes], append_images=ims[:-1])
