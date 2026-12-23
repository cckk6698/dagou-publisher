"""画大o狗分发版的狗头图标：web/dog.png（界面用）和 web/dog.ico（桌面、窗口、任务栏用）。改样子后重跑：python tools/make_icon.py"""
from pathlib import Path

from PIL import Image, ImageDraw

WEB = Path(__file__).resolve().parent.parent / "web"
N = 1024
ORANGE, CREAM, BROWN, DARK, PINK = "#FF8A00", "#FFF3DF", "#8A4B1F", "#2B1A10", "#FF7F8E"

im = Image.new("RGBA", (N, N), (0, 0, 0, 0))
d = ImageDraw.Draw(im)
d.rounded_rectangle((16, 16, 1008, 1008), 220, fill=ORANGE)
d.ellipse((212, 190, 812, 850), fill=CREAM)                       # 头


def ear(flip: bool) -> None:
    lay = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    ImageDraw.Draw(lay).ellipse((130, 190, 350, 640), fill=BROWN)
    lay = lay.rotate(-16, center=(240, 300), resample=Image.BICUBIC)
    im.alpha_composite(lay.transpose(Image.FLIP_LEFT_RIGHT) if flip else lay)


ear(False)
ear(True)
d.ellipse((530, 350, 730, 580), fill="#E9B27A")                   # 眼斑
for x in (400, 624):                                              # 眼睛
    d.ellipse((x - 52, 412, x + 52, 524), fill=DARK)
    d.ellipse((x - 8, 430, x + 30, 468), fill="white")
d.rounded_rectangle((462, 690, 562, 812), 50, fill=PINK)          # 舌头
d.ellipse((352, 560, 522, 730), fill="white")                     # 嘴边
d.ellipse((502, 560, 672, 730), fill="white")
d.ellipse((422, 540, 602, 664), fill=DARK)                        # 鼻子
d.ellipse((462, 560, 512, 590), fill="#8C7A70")

im.resize((256, 256), Image.LANCZOS).save(WEB / "dog.png")
im.resize((256, 256), Image.LANCZOS).save(WEB / "dog.ico", sizes=[(s, s) for s in (16, 20, 24, 32, 40, 48, 64, 128, 256)])
