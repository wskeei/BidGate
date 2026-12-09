"""Generate synthetic bid-evaluation PDF fixtures.

Route: ReportLab (BSD-style license) draws text pages; Pillow renders the
one image-only scan page. Regenerate with:

    uv run --isolated --no-project --with reportlab --with pillow \
        python3 -B tests/fixtures/generate_fixtures.py

All entities, people and amounts are fictitious. Every page is labelled
合成测试样本，不可投标. PDFs are committed for convenience; rerun this
script to regenerate them. The Word sample is produced separately with
TypeCraft (see metadata.json for the exact route); TypeCraft is not a
runtime dependency of BidGate.
"""
from __future__ import annotations

import glob
import os
import pathlib

from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as rl_canvas

LABEL = "合成测试样本，不可投标"
OUT = pathlib.Path(__file__).parent
W, H = A4


def find_cjk_font() -> str:
    candidates = [os.environ.get("BIDGATE_CJK_FONT")]
    candidates += [
        str(pathlib.Path.home() / ".fonts/simhei.ttf"),
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    ]
    candidates += sorted(glob.glob(str(pathlib.Path.home() / ".fonts/*.ttf")))
    candidates += sorted(glob.glob("/usr/share/fonts/**/*CJK*.tt*", recursive=True))
    candidates += sorted(glob.glob("/usr/share/fonts/**/*NotoSansSC*.tt*", recursive=True))
    for c in candidates:
        if c and pathlib.Path(c).is_file():
            return c
    raise RuntimeError("no CJK font found; set BIDGATE_CJK_FONT")


FONT_PATH = find_cjk_font()
pdfmetrics.registerFont(TTFont("CJK", FONT_PATH))


def draw_text_page(c: rl_canvas.Canvas, title: str, lines: list[str]) -> None:
    c.setFillColorRGB(1, 0, 0)
    c.setFont("CJK", 11)
    c.drawString(56, H - 56, LABEL)
    c.setFillColorRGB(0, 0, 0)
    c.setFont("CJK", 17)
    c.drawString(56, H - 92, title)
    c.setFont("CJK", 13)
    y = H - 122
    for line in lines:
        c.drawString(56, y, line)
        y -= 24
    c.showPage()


def scan_page_image(title: str, lines: list[str]) -> Image.Image:
    img = Image.new("RGB", (1240, 1754), "white")
    d = ImageDraw.Draw(img)
    font_title = ImageFont.truetype(FONT_PATH, 36)
    font_body = ImageFont.truetype(FONT_PATH, 27)
    d.text((80, 60), LABEL, fill="red", font=font_body)
    d.text((80, 130), title, fill="black", font=font_title)
    y = 210
    for line in lines:
        d.text((80, y), line, fill="black", font=font_body)
        y += 52
    return img


def draw_scan_page(c: rl_canvas.Canvas, title: str, lines: list[str]) -> None:
    import tempfile

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
        tmp_path = tf.name
    try:
        scan_page_image(title, lines).save(tmp_path, format="PNG")
        c.drawImage(tmp_path, 0, 0, width=W, height=H)
    finally:
        pathlib.Path(tmp_path).unlink(missing_ok=True)
    c.showPage()


BID_P1 = [
    "投标文件（合成）",
    "投标人：示例科技有限公司（虚构）",
    "项目：虚构园区数字化运维服务采购项目",
]
AUTH_LINES = [
    "授权书",
    "投标人示例科技有限公司授权虚构测试员甲",
    "参加本项目投标，全权处理投标事宜。",
    "授权代表身份证明见下页（合成占位，无真实证件）。",
]
NO_SUBCONTRACT_LINES = [
    "本投标文件不拟分包。",
    "分包资质证明：不适用（不拟分包）。",
]


def bid_pages(price_line: str, middle: tuple[str, list[str]], last: list[str]):
    return [
        ("投标文件封面", BID_P1),
        ("开标一览表", [price_line, "币种：人民币。服务期：一年。"]),
        middle,
        ("其他声明", last),
    ]


def make_bid(name: str, pages, scan_middle: bool = False) -> None:
    c = rl_canvas.Canvas(str(OUT / name), pagesize=A4,
                         title=f"{LABEL} {name}", author="BidGate synthetic fixtures")
    for i, (title, lines) in enumerate(pages):
        if scan_middle and i == 2:
            draw_scan_page(c, title, lines)
        else:
            draw_text_page(c, title, lines)
    c.save()


def make_rfp() -> None:
    c = rl_canvas.Canvas(str(OUT / "rfp.pdf"), pagesize=A4,
                         title=f"{LABEL} rfp", author="BidGate synthetic fixtures")
    draw_text_page(c, "招标文件（合成）", [
        "项目名称：虚构园区数字化运维服务采购项目（合成）",
        "采购人：虚构示例采购中心",
        "说明：本文件为合成测试样本，不可投标。",
        "本文件中的实体、人名与金额均为虚构。",
    ])
    draw_text_page(c, "第二章 投标邀请", [
        "最高限价：10万元/年",
        "报价超过最高限价的投标将被认定为投标无效。",
        "服务期：一年。币种：人民币。",
    ])
    draw_text_page(c, "第三章 投标人须知（节选）", [
        "计量说明：1万元等于10000元；本项目价格以元/年表示进行比较。",
        "条件条款（分包）：投标人拟分包的，",
        "须提供分包承担主体的资质等级证明；",
        "未随投标文件提供的，投标无效。",
        "不拟分包的，无需提供此件。",
    ])
    draw_text_page(c, "第四章 资格与符合性审查", [
        "投标文件必须包含授权书扫描件。",
        "法定代表人参加投标的，无需提供授权书，",
        "提供身份证明即可。",
        "未提供授权书且非法定代表人参加的，投标无效。",
    ])
    draw_text_page(c, "第五章 投标文件格式", [
        "开标一览表须填写投标总价（元/年）。",
        "投标报价应为人民币报价，价格比较时须统一计量单位。",
        "投标人电子签章真实性须经外部CA核验（本测试集不支持此项核验）。",
    ])
    c.save()


def main() -> None:
    make_rfp()
    make_bid("bid_clean.pdf", bid_pages(
        "投标总价：95000元/年", ("授权书", AUTH_LINES), NO_SUBCONTRACT_LINES))
    make_bid("bid_over_limit.pdf", bid_pages(
        "投标总价：120000元/年", ("授权书", AUTH_LINES), NO_SUBCONTRACT_LINES))
    make_bid("bid_missing_auth.pdf", bid_pages(
        "投标总价：95000元/年",
        ("投标文件目录", ["投标文件目录：", "授权书：未提供",
                          "法定代表人参加情形：否（合成变体）。"]),
        NO_SUBCONTRACT_LINES))
    make_bid("bid_scan_unreadable.pdf", bid_pages(
        "投标总价：95000元/年", ("授权书", AUTH_LINES), NO_SUBCONTRACT_LINES),
        scan_middle=True)
    make_bid("bid_subcontract_missing.pdf", bid_pages(
        "投标总价：95000元/年",
        ("授权书", AUTH_LINES),
        ["拟分包声明：本投标文件拟将部分运维服务分包。",
         "分包承担主体资质证明：未提供。"]))
    print(f"font: {FONT_PATH}")
    print("generated PDFs in", OUT)


if __name__ == "__main__":
    main()
