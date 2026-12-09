"""Generate synthetic high-risk PDF fixtures for PR3 (tests/test_high_risk.py).

Route: ReportLab draws text pages; Pillow draws the one image-only scan
page. Regenerate with:

    uv run --group fixtures python tests/fixtures/high_risk/generate_high_risk_fixtures.py

All entities, people, codes and dates are fictitious. Every text page is
labelled 合成测试样本，不可投标. PDFs are committed for convenience.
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
PROJECT = "虚构园区数字化运维服务采购项目（合成）"


def find_cjk_font() -> str:
    candidates = [os.environ.get("BIDGATE_CJK_FONT")]
    candidates += [
        str(pathlib.Path.home() / ".fonts/simhei.ttf"),
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    ]
    candidates += sorted(glob.glob(str(pathlib.Path.home() / ".fonts/*.ttf")))
    for c in candidates:
        if c and pathlib.Path(c).is_file():
            return c
    raise RuntimeError("no CJK font found; set BIDGATE_CJK_FONT")


FONT_PATH = find_cjk_font()
pdfmetrics.registerFont(TTFont("CJK", FONT_PATH))


def text_page(c: rl_canvas.Canvas, title: str, lines: list[str]) -> None:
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


def scan_page(c: rl_canvas.Canvas, title: str, lines: list[str]) -> None:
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
    # Apparent seal/signature only (drawn shapes; no validity meaning).
    d.rectangle([760, 520, 1120, 700], outline="red", width=4)
    d.text((790, 590), "示例印章（表观）", fill="red", font=font_body)
    d.line([120, 760, 420, 740], fill="black", width=3)
    d.text((120, 780), "签名（表观）", fill="black", font=font_body)
    tmp = OUT / "_scan_tmp.png"
    img.save(tmp, format="PNG")
    try:
        c.drawImage(str(tmp), 0, 0, width=W, height=H)
    finally:
        tmp.unlink(missing_ok=True)
    c.showPage()


def make(name: str, pages: list[tuple[str, list[str]]], scan_last: bool = False) -> None:
    c = rl_canvas.Canvas(str(OUT / name), pagesize=A4,
                         title=f"{LABEL} {name}", author="BidGate synthetic fixtures")
    for i, (title, lines) in enumerate(pages):
        if scan_last and i == len(pages) - 1:
            scan_page(c, title, lines)
        else:
            text_page(c, title, lines)
    c.save()


def project_lines() -> list[str]:
    return [
        f"项目名称：{PROJECT}",
        "项目编号：SYNTH-2026-001",
        "标段：第一标段",
        "文件日期：2026年01月15日（合成）",
    ]


REPLACEMENT = [
    "原第四章授权书要求作废，替代为：本项目无需提供授权书，",
    "提供身份证明即可。",
]


def main() -> None:
    make("rfp_high_risk.pdf", [
        ("招标文件（合成）", project_lines()),
        ("材料要求表（合成）", [
            "| 材料 | 提供要求 |",
            "| 授权书 | 投标文件必须包含授权书扫描件 |",
            "| 资质证书 | 须提供资质证书 |",
            "注：授权书须随投标文件一并提供，未提供授权书的，投标无效。",
        ]),
        ("资格例外（合成）", [
            "法定代表人参加投标的，无需提供授权书，",
            "提供身份证明即可。",
        ]),
        ("分包条件（合成）", [
            "条件条款（分包）：投标人拟分包的，",
        ]),
        ("分包材料（合成续页）", [
            "须提供分包承担主体的资质等级证明；",
            "未随投标文件提供的，投标无效。",
            "不拟分包的，无需提供此件。",
        ]),
    ])
    make("bid_high_risk_clean.pdf", [
        ("投标文件（合成）", [
            "投标人：示例科技有限公司（虚构）",
            f"项目名称：{PROJECT}",
            "标段：第一标段",
        ]),
        ("授权书", [
            "授权书",
            "投标人示例科技有限公司授权虚构测试员甲",
            "参加本项目投标，全权处理投标事宜。",
        ]),
        ("其他声明", ["本投标文件不拟分包。"]),
    ])
    make("bid_high_risk_missing.pdf", [
        ("投标文件（合成）", [
            "投标人：示例科技有限公司（虚构）",
            f"项目名称：{PROJECT}",
            "标段：第一标段",
        ]),
        ("投标文件目录", [
            "投标文件目录：",
            "授权书：未提供",
            "法定代表人参加情形：否（合成变体）。",
        ]),
        ("其他声明", ["本投标文件不拟分包。"]),
    ])
    make("rfp_addendum_supersede_auth.pdf", [
        ("补遗（合成）", project_lines() + ["补遗日期：2026年01月15日"]),
        ("补遗修改（合成）", REPLACEMENT),
    ])
    make("rfp_addendum_conflict_scope.pdf", [
        ("补遗（合成）", [
            "项目名称：虚构另一园区网络采购项目（合成）",
            "项目编号：SYNTH-2026-999",
            "标段：第二标段",
            "补遗日期：2026年01月15日",
        ]),
        ("补遗修改（合成）", REPLACEMENT),
    ])
    make("rfp_addendum_date_only.pdf", [
        ("补遗（合成）", [
            "补遗日期：2026年01月15日",
            "说明：本页不含项目名称、项目编号或标段信息。",
        ]),
        ("补遗修改（合成）", REPLACEMENT),
    ])
    make("rfp_conflicting_auth.pdf", [
        ("招标文件（合成）", project_lines()),
        ("资格要求（合成）", ["投标文件必须包含授权书扫描件。"]),
        ("资格例外（合成）", ["本项目无需提供授权书，提供身份证明即可。"]),
    ])
    make("rfp_ambiguous_alt.pdf", [
        ("招标文件（合成）", project_lines()),
        ("材料要求（合成）", ["投标文件须提供授权书或法定代表人身份证明，"]),
        ("材料要求续页（合成）", ["二者任一均可。"]),
    ])
    make("bid_scan_auth.pdf", [
        ("投标文件（合成）", [
            "投标人：示例科技有限公司（虚构）",
            f"项目名称：{PROJECT}",
            "标段：第一标段",
        ]),
        ("授权信息（合成文本页）", [
            "授权代表：虚构测试员甲",
            "授权书有效期至：2027-12-31",
            "标段：第一标段",
        ]),
        ("授权书（合成扫描页）", [
            "投标人：示例科技有限公司（虚构）",
            "被授权人：虚构测试员甲",
            "有效期至：2027-12-31",
            "标段：第一标段",
        ]),
    ], scan_last=True)
    print(f"font: {FONT_PATH}")
    print("generated PDFs in", OUT)


if __name__ == "__main__":
    main()
