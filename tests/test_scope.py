"""Scope, durable-report and harness-adapter contract tests.

Scope classification is tested on synthetic in-memory documents plus
generated ASCII PDFs (the tracked Chinese fixture is never modified).
Report tests use the tracked synthetic fixtures through the public
engine/CLI only.
"""
from __future__ import annotations

import copy
import json
import os
import pathlib

import pytest

from bidgate import cli as cli_module
from bidgate import reports
from bidgate.engine import run_check
from bidgate.pdfdoc import PageInfo, PdfDoc, normalize_text
from bidgate.scope import classify_scope

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
RFP = FIXTURES / "rfp.pdf"
CLEAN_FAKE = FIXTURES / "fake_responses" / "clean.json"


def _env(fake: pathlib.Path) -> dict:
    return {"BIDGATE_MODEL_MODE": "fake", "BIDGATE_FAKE_MODEL_FILE": str(fake)}


def make_doc(label: str, role: str, pages, path_name: str | None = None) -> PdfDoc:
    infos = tuple(
        PageInfo(page=i + 1, text="\n".join(lines),
                 normalized=normalize_text("\n".join(lines)))
        for i, lines in enumerate(pages)
    )
    return PdfDoc(role=role, label=label,
                  path=pathlib.Path(path_name or f"{label}.pdf"), pages=infos)


def full_pages(cover=None, extra_pages=()):
    pages = [
        cover or ["公开招标文件", "项目名称：虚构园区数字化运维服务采购项目",
                  "采购人：虚构示例采购中心", "项目编号：SYN-2026-001"],
        ["第二章 投标邀请", "最高限价：10万元/年"],
        ["第三章 投标人须知", "投标人须知正文。"],
        ["第四章 资格与符合性审查", "资格审查正文。"],
        ["第五章 投标文件格式", "投标文件格式正文。"],
    ]
    return pages + list(extra_pages)


def full_docs(main_pages=None, bid_pages=None, main_path=None, extra_docs=()):
    main = make_doc("rfp", "rfp", main_pages or full_pages(), main_path)
    bid = make_doc("bid", "bid", bid_pages or [["投标文件", "投标总价：95000元/年"]])
    return [main, *extra_docs, bid]


def missing(scope, kind):
    return [r for r in scope["missing_references"] if r["kind"] == kind]


# --- category classification -------------------------------------------------

def test_full_structure_is_full_and_complete():
    scope = classify_scope(full_docs())
    assert scope["category"] == "full"
    assert scope["complete"] is True
    assert scope["reasons"] == []


def test_notice_only_announcement():
    main = make_doc("rfp", "rfp", [["采购公告", "项目名称：虚构项目", "采购公告正文。"]])
    bid = make_doc("bid", "bid", [["投标文件"]])
    scope = classify_scope([main, bid])
    assert scope["category"] == "notice-only"
    assert scope["complete"] is False
    assert "notice_only_document" in scope["reasons"]


def test_procurement_need_excerpt_without_identity_is_unknown_not_draft():
    main = make_doc("rfp", "rfp",
                    [["采购需求", "本页为采购需求摘录。", "最高限价：10万元/年"]])
    bid = make_doc("bid", "bid", [["投标文件"]])
    scope = classify_scope([main, bid])
    assert scope["category"] == "unknown"
    assert scope["complete"] is False


@pytest.mark.parametrize("cover", [
    ["公开招标文件", "征求意见稿", "项目名称：虚构项目", "项目编号：SYN-1"],
    ["公开招标文件", "本招标文件为草稿，尚未正式发布。", "项目名称：虚构项目"],
    ["公开招标文件（草稿）", "项目名称：虚构项目", "项目编号：SYN-1"],
])
def test_first_page_proven_draft(cover):
    scope = classify_scope(full_docs(main_pages=full_pages(cover=cover)))
    assert scope["category"] == "draft"
    assert scope["complete"] is False
    assert "draft_document" in scope["reasons"]


def test_body_false_draft_hits_do_not_prove_draft():
    pages = full_pages(extra_pages=[[
        "技术要求",
        "系统应支持草稿箱与草稿纸管理功能。",
        "办理依据见《采购管理办法（征求意见稿）》。",
        "施工图纸及清单控制价未定稿，后续补充。",
    ]])
    scope = classify_scope(full_docs(main_pages=pages))
    assert scope["category"] == "full"
    assert scope["complete"] is True


def test_placeholder_id_with_other_identity_is_version_uncertain_not_draft():
    cover = ["公开招标文件", "项目名称：虚构项目", "采购人：虚构中心",
             "项目编号：EP-XXCG2026", "年 月"]
    scope = classify_scope(full_docs(main_pages=full_pages(cover=cover)))
    assert scope["category"] == "full"
    assert scope["complete"] is False
    assert "version_status_uncertain" in scope["reasons"]
    assert "draft_document" not in scope["reasons"]
    assert scope["diagnostics"]["cover"]["placeholders"]


def test_placeholder_id_on_same_line_as_filled_identity_is_observed():
    cover = ["公开招标文件", "项目名称：虚构项目 项目编号：EP-XXCG2026",
             "采购人：虚构中心"]
    scope = classify_scope(full_docs(main_pages=full_pages(cover=cover)))
    assert scope["complete"] is False
    assert "version_status_uncertain" in scope["reasons"]


def test_actually_blank_project_number_on_first_page_is_placeholder():
    cover = ["公开招标文件", "项目名称：虚构项目", "采购人：虚构中心", "项目编号："]
    scope = classify_scope(full_docs(main_pages=full_pages(cover=cover)))
    assert scope["category"] == "full"
    assert scope["complete"] is False
    assert "version_status_uncertain" in scope["reasons"]
    assert any(p["signal"] == "placeholder:blank_项目编号"
               for p in scope["diagnostics"]["cover"]["placeholders"])


def test_body_prose_and_numbered_heading_labels_are_not_blank_cover_fields():
    pages = full_pages()
    pages[1] = ["第二章 投标邀请", "最高限价：10万元/年",
                "4.《示范文本》说明：对于因采购人依法组织采购活动，另行处理。",
                "一、项目名称"]
    scope = classify_scope(full_docs(main_pages=pages))
    assert scope["diagnostics"]["cover"]["placeholders"] == []
    assert scope["category"] == "full"
    assert scope["complete"] is True


def test_standalone_cover_label_with_value_on_next_line_is_identity():
    cover = ["公开招标文件", "项目名称", "虚构项目", "采购人：虚构中心",
             "项目编号：SYN-1"]
    scope = classify_scope(full_docs(main_pages=full_pages(cover=cover)))
    assert scope["complete"] is True
    assert scope["diagnostics"]["cover"]["placeholders"] == []


def test_year_only_code_is_review_not_draft_and_serial_year_code_passes():
    cover = ["公开招标文件", "项目名称：虚构项目", "采购人：虚构中心", "项目编号：2026"]
    scope = classify_scope(full_docs(main_pages=full_pages(cover=cover)))
    assert scope["category"] == "full"
    assert scope["complete"] is False
    assert "version_status_uncertain" in scope["reasons"]
    assert "draft_document" not in scope["reasons"]

    # Narrowness: a code merely ending in its year, with a serial/prefix
    # part such as SYN-2026-001 (the base fixture cover), is filled.
    assert classify_scope(full_docs())["complete"] is True


def test_toc_announcement_chapter_neither_notice_nor_proof_of_full():
    toc_page = ["目录", "第一章 招标公告 1", "第二章 投标人须知 3",
                "第三章 资格审查 7", "第四章 投标文件格式 11"]
    pages = full_pages()
    with_toc = pages[:1] + [toc_page] + pages[1:]
    scope = classify_scope(full_docs(main_pages=with_toc))
    assert scope["category"] == "full"
    assert scope["complete"] is True

    toc_only = classify_scope(full_docs(main_pages=pages[:1] + [toc_page]))
    assert toc_only["category"] == "unknown"
    assert toc_only["complete"] is False


def test_competitive_negotiation_file_is_full():
    pages = [
        ["竞争性磋商文件", "项目名称：虚构项目", "采购人：虚构中心", "项目编号：SYN-2026-002"],
        ["第一章 磋商邀请", "磋商邀请正文。"],
        ["第二章 供应商须知", "供应商须知正文。"],
        ["第三章 响应文件格式", "响应文件格式正文。"],
    ]
    scope = classify_scope(full_docs(main_pages=pages))
    assert scope["category"] == "full"
    assert scope["complete"] is True


def test_spaced_ocr_cover_text_is_full():
    cover = ["公 开 招 标 文 件", "项 目 名 称 ： 虚 构 项 目", "采 购 人 ： 虚 构 中 心"]
    scope = classify_scope(full_docs(main_pages=full_pages(cover=cover)))
    assert scope["category"] == "full"
    assert scope["complete"] is True


def test_template_marker_with_filled_identity_is_not_draft():
    cover = ["公开招标文件", "示范文本", "项目名称：虚构项目",
             "项目编号：SYN-2026-003", "2026年1月1日"]
    scope = classify_scope(full_docs(main_pages=full_pages(cover=cover)))
    assert scope["category"] == "full"
    assert scope["complete"] is True
    assert scope["diagnostics"]["cover"]["template_marker"] is not None
    assert scope["diagnostics"]["cover"]["placeholders"] == []


def test_filename_never_proves_category_but_strong_token_flags_uncertainty():
    named_announcement = classify_scope(full_docs(main_path="招标公告.pdf"))
    assert named_announcement["category"] == "full"
    assert named_announcement["complete"] is True

    pre_publicity = classify_scope(full_docs(main_path="项目预公示文件.pdf"))
    assert pre_publicity["category"] == "full"
    assert pre_publicity["complete"] is False
    assert "filename_version_uncertainty" in pre_publicity["reasons"]


# --- referenced attachments / addenda ----------------------------------------

def test_missing_numbered_attachment_has_precise_citation():
    pages = full_pages(extra_pages=[["详见附件1：技术规格要求。"]])
    scope = classify_scope(full_docs(main_pages=pages))
    assert scope["complete"] is False
    found = missing(scope, "attachment")
    assert len(found) == 1
    assert found[0]["identifier"] == "1"
    assert found[0]["label"] == "rfp"
    assert found[0]["page"] == 6
    assert "附件1" in found[0]["snippet"]
    assert found[0]["source"]["page"] == 6


def test_unrelated_attachment_and_filename_do_not_clear_numbered_ref():
    pages = full_pages(extra_pages=[["详见附件1：技术规格要求。"]])
    for attachment_pages, path_name in (
        ([["无关说明", "本文件与附件无关的普通说明。"]], "attachment1.pdf"),
        ([["无关说明", "本说明提到详见附件1的要求，但这不是本附件编号。"]], "spec.pdf"),
    ):
        attachment = make_doc("attachment1", "rfp", attachment_pages, path_name)
        scope = classify_scope(full_docs(main_pages=pages, extra_docs=[attachment]))
        # The main document's 附件1 reference is still missing (the
        # second variant's own body mention may add its own reference,
        # which is likewise unsatisfied).
        assert any(r["label"] == "rfp" and r["identifier"] == "1"
                   for r in missing(scope, "attachment")), path_name


def test_titled_attachment_clears_numbered_ref():
    pages = full_pages(extra_pages=[["详见附件1：技术规格要求。"]])
    attachment = make_doc("attachment1", "rfp",
                          [["附件1 技术规格", "规格正文。"]], "spec.pdf")
    scope = classify_scope(full_docs(main_pages=pages, extra_docs=[attachment]))
    assert missing(scope, "attachment") == []
    assert scope["complete"] is True


def test_letter_identifier_never_aliases_digit():
    pages = full_pages(extra_pages=[["见附件A：规格要求。"]])
    digit_attachment = make_doc("attachment1", "rfp",
                                [["附件1 技术规格", "规格正文。"]], "spec.pdf")
    scope = classify_scope(full_docs(main_pages=pages, extra_docs=[digit_attachment]))
    assert len(missing(scope, "attachment")) == 1

    letter_attachment = make_doc("attachment1", "rfp",
                                 [["附件A 规格", "规格正文。"]], "spec.pdf")
    scope2 = classify_scope(full_docs(main_pages=pages, extra_docs=[letter_attachment]))
    assert missing(scope2, "attachment") == []


def test_addendum_ref_requires_titled_addendum_not_position_or_filename():
    pages = full_pages(extra_pages=[["按第1号补遗执行。"]])
    scope = classify_scope(full_docs(main_pages=pages))
    assert len(missing(scope, "addendum")) == 1

    positional_only = make_doc("addendum1", "rfp",
                               [["普通说明", "无关正文。"]], "addendum1.pdf")
    scope2 = classify_scope(full_docs(main_pages=pages, extra_docs=[positional_only]))
    assert len(missing(scope2, "addendum")) == 1

    titled = make_doc("addendum1", "rfp", [["第1号补遗", "补遗正文。"]], "whatever.pdf")
    scope3 = classify_scope(full_docs(main_pages=pages, extra_docs=[titled]))
    assert missing(scope3, "addendum") == []
    assert scope3["complete"] is True


def test_generic_unnamed_ref_never_clears_and_named_ref_matches_title():
    unnamed_pages = full_pages(extra_pages=[["投标文件见附件。"]])
    attachment = make_doc("attachment1", "rfp",
                          [["附件1 技术规格", "规格正文。"]], "spec.pdf")
    scope = classify_scope(full_docs(main_pages=unnamed_pages, extra_docs=[attachment]))
    found = missing(scope, "attachment")
    assert len(found) == 1
    assert found[0]["identifier"] is None
    assert found[0]["name"] is None

    named_pages = full_pages(extra_pages=[["详见附件：技术规格要求。"]])
    named_attachment = make_doc("attachment1", "rfp",
                                [["技术规格要求", "规格正文。"]], "whatever.pdf")
    scope2 = classify_scope(full_docs(main_pages=named_pages, extra_docs=[named_attachment]))
    assert missing(scope2, "attachment") == []
    assert scope2["complete"] is True

    unrelated = make_doc("attachment1", "rfp", [["无关说明", "正文。"]], "whatever.pdf")
    scope3 = classify_scope(full_docs(main_pages=named_pages, extra_docs=[unrelated]))
    assert len(missing(scope3, "attachment")) == 1


def test_internal_appendix_heading_satisfies_numbered_ref():
    pages = full_pages(extra_pages=[
        ["详见附件1。"],
        ["附件1 开标一览表", "表格正文。"],
    ])
    scope = classify_scope(full_docs(main_pages=pages))
    assert missing(scope, "attachment") == []


def test_internal_appendix_heading_after_headers_satisfies_quoted_ref():
    pages = full_pages(extra_pages=[
        ["提交方式见本章附件一“虚构平台提交要求”。"],
        ["虚构采购中心", "虚构项目公开招标文件", "第三章 采购程序",
         "附件一：虚构平台提交要求", "虚构平台提交要求正文。"],
    ])
    scope = classify_scope(full_docs(main_pages=pages))
    assert missing(scope, "attachment") == []
    assert scope["complete"] is True
    refs = [r for r in scope["diagnostics"]["references"]
            if r["kind"] == "attachment"]
    assert refs and all(r["satisfied"] for r in refs)


def test_internal_appendix_heading_after_headers_satisfies_unnamed_ref():
    pages = full_pages(extra_pages=[
        ["详见附件一。"],
        ["虚构采购中心", "虚构项目公开招标文件", "第三章 采购程序",
         "附件一：虚构平台提交要求", "虚构平台提交要求正文。"],
    ])
    scope = classify_scope(full_docs(main_pages=pages))
    assert missing(scope, "attachment") == []
    assert scope["complete"] is True


def test_paragraph_beginning_with_appendix_number_is_not_a_heading():
    pages = full_pages(extra_pages=[
        ["附件一的虚构平台提交要求由采购人另行提供。"],
    ])
    scope = classify_scope(full_docs(main_pages=pages))
    found = missing(scope, "attachment")
    assert len(found) == 1
    assert found[0]["identifier"] == "1"
    assert scope["complete"] is False
    assert "missing_referenced_attachment" in scope["reasons"]


def test_internal_heading_with_different_name_does_not_clear_quoted_ref():
    pages = full_pages(extra_pages=[
        ["提交方式见本章附件一“虚构平台提交要求”。"],
        ["虚构采购中心", "虚构项目公开招标文件", "第三章 采购程序",
         "附件一：其他虚构说明要求", "其他虚构说明要求正文。"],
    ])
    scope = classify_scope(full_docs(main_pages=pages))
    found = missing(scope, "attachment")
    assert len(found) == 1
    assert found[0]["identifier"] == "1"
    assert found[0]["page"] == 6
    assert "虚构平台提交要求" in found[0]["snippet"]
    assert scope["complete"] is False
    assert "missing_referenced_attachment" in scope["reasons"]


def test_duplicate_titled_addendum_with_different_bytes_is_ambiguity(tmp_path):
    path_a = tmp_path / "a.pdf"
    path_b = tmp_path / "b.pdf"
    path_a.write_bytes(b"first-bytes")
    path_b.write_bytes(b"second-bytes-different")
    add_a = make_doc("addendum1", "rfp", [["第1号补遗", "正文甲。"]], str(path_a))
    add_b = make_doc("addendum2", "rfp", [["第1号补遗", "正文乙。"]], str(path_b))
    scope = classify_scope(full_docs(extra_docs=[add_a, add_b]))
    assert "duplicate_supplied_version" in scope["reasons"]
    assert scope["complete"] is False


# --- lots and versions ---------------------------------------------------------

def test_lot_alignment_mismatch_and_confirmation():
    main_pages = full_pages()
    main_pages[1] = ["第二章 投标邀请", "本项目标段一招标。"]
    aligned_bid = [["投标文件", "本投标为标段一。"]]
    scope = classify_scope(full_docs(main_pages=main_pages, bid_pages=aligned_bid))
    assert scope["diagnostics"]["lots"]["status"] == "ok"
    assert scope["complete"] is True

    mismatch_bid = [["投标文件", "本投标为标段二。"]]
    scope2 = classify_scope(full_docs(main_pages=main_pages, bid_pages=mismatch_bid))
    assert "lot_mismatch" in scope2["reasons"]
    assert scope2["complete"] is False

    ambiguous_main = full_pages()
    ambiguous_main[1] = ["第二章 投标邀请", "标段一与标段二分别招标。"]
    ambiguous = classify_scope(full_docs(main_pages=ambiguous_main,
                                         bid_pages=aligned_bid))
    assert "lot_ambiguity" in ambiguous["reasons"]

    confirmed = classify_scope(
        full_docs(main_pages=ambiguous_main, bid_pages=aligned_bid),
        confirmations={"lot": "1", "reason": "bid covers lot one"})
    assert confirmed["complete"] is True
    assert confirmed["confirmations_applied"][0]["kind"] == "lot"

    unreasoned = classify_scope(
        full_docs(main_pages=ambiguous_main, bid_pages=aligned_bid),
        confirmations={"lot": "1"})
    assert "invalid_confirmation" in unreasoned["reasons"]
    assert unreasoned["complete"] is False


def test_package_designations_are_lot_signals_without_guessing_bare_package():
    main_pages = full_pages()
    main_pages[1] = ["第二章 投标邀请", "本项目（一包）采购。"]

    mismatch = classify_scope(full_docs(
        main_pages=main_pages,
        bid_pages=[["投标文件", "包号：2", "投标文件正文。"]]))
    assert mismatch["diagnostics"]["lots"]["rfp"] == ["1"]
    assert mismatch["diagnostics"]["lots"]["bid"] == ["2"]
    assert "lot_mismatch" in mismatch["reasons"]

    aligned = classify_scope(full_docs(
        main_pages=main_pages,
        bid_pages=[["投标文件", "包别：1", "投标文件正文。"]]))
    assert aligned["diagnostics"]["lots"]["status"] == "ok"
    assert aligned["complete"] is True

    first_package = classify_scope(full_docs(
        main_pages=main_pages,
        bid_pages=[["投标文件", "本投标为第1包。"]]))
    assert first_package["diagnostics"]["lots"]["status"] == "ok"

    bare = classify_scope(full_docs(
        main_pages=main_pages,
        bid_pages=[["投标文件", "货物打包出售，一包纸张，拟分包。"]]))
    assert bare["diagnostics"]["lots"]["bid"] == []


def test_version_mismatch_ambiguity_and_supersession():
    mismatch_main = full_pages(extra_pages=[["招标文件第2版说明。"]])
    mismatch_bid = [["投标文件", "依据第1版编制投标文件。"]]
    scope = classify_scope(full_docs(main_pages=mismatch_main, bid_pages=mismatch_bid))
    assert "version_mismatch" in scope["reasons"]

    ambiguous_pages = full_pages(extra_pages=[["第1版说明。", "第2版说明。"]])
    scope2 = classify_scope(full_docs(main_pages=ambiguous_pages))
    assert "version_ambiguity" in scope2["reasons"]

    confirmed = classify_scope(full_docs(main_pages=ambiguous_pages),
                               confirmations={"version": "2", "reason": "use v2"})
    assert confirmed["complete"] is True

    superseded_pages = full_pages(extra_pages=[["第2版替代第1版。"]])
    scope3 = classify_scope(full_docs(main_pages=superseded_pages))
    assert "version_ambiguity" not in scope3["reasons"]
    assert scope3["complete"] is True


# --- generated ASCII PDFs through the engine ----------------------------------

def _write_pdf(path: pathlib.Path, pages) -> pathlib.Path:
    def esc(text: str) -> str:
        return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    page_ids = [4 + 2 * i for i in range(len(pages))]
    content_ids = [5 + 2 * i for i in range(len(pages))]
    objs = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: ("<< /Type /Pages /Kids ["
            + " ".join(f"{i} 0 R" for i in page_ids)
            + f"] /Count {len(pages)} >>").encode(),
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
           b"/Encoding /WinAnsiEncoding >>",
    }
    for idx, lines in enumerate(pages):
        objs[page_ids[idx]] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            f"/Contents {content_ids[idx]} 0 R "
            f"/Resources << /Font << /F1 3 0 R >> >> >>").encode()
        stream = "BT /F1 12 Tf 50 800 Td\n" + "\n".join(
            f"({esc(line)}) Tj 0 -18 Td" for line in lines) + "\nET"
        body = stream.encode("ascii")
        objs[content_ids[idx]] = (b"<< /Length " + str(len(body)).encode()
                                  + b" >>\nstream\n" + body + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for obj_id in range(1, max(objs) + 1):
        offsets[obj_id] = len(out)
        out += f"{obj_id} 0 obj\n".encode() + objs[obj_id] + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {max(objs) + 1}\n".encode() + b"0000000000 65535 f \n"
    for obj_id in range(1, max(objs) + 1):
        out += f"{offsets[obj_id]:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {max(objs) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref}\n%%EOF\n").encode()
    path.write_bytes(bytes(out))
    return path


def _ascii_full_pages(ref_line=None):
    page2 = ["Chapter 2 Invitation to Bid", "Authorization letter required"]
    if ref_line:
        page2.append(ref_line)
    return [
        ["Tender Document", "Project Name: Synthetic Project",
         "Purchaser: Synthetic Center", "Project No: SYN-2026-001"],
        page2,
        ["Chapter 3 Instructions to Bidders", "Instructions body sentence."],
        ["Chapter 4 Qualification Criteria", "Qualification body sentence."],
        ["Chapter 5 Bid Format", "Format body sentence."],
    ]


def _ascii_bid(path: pathlib.Path) -> pathlib.Path:
    return _write_pdf(path, [["Bid Document", "Authorization letter attached"]])


def _auth_payload(rfp_page=2, extra=None):
    payload = {
        "rfp": {
            "rules": [{
                "id": "authorization_required", "kind": "required_material",
                "mandatory": True, "description": "Authorization letter required",
                "amount": None, "unit": None, "currency": None,
                "material_key": "authorization_letter", "exception_key": None,
                "condition_key": None,
                "evidence": [{"role": "rfp", "page": rfp_page,
                              "snippet": "Authorization letter required"}],
            }],
            "facts": [],
        },
        "bid": {
            "rules": [],
            "facts": [{
                "id": "auth_fact", "kind": "material_presence",
                "material_key": "authorization_letter", "amount": None,
                "unit": None, "currency": None, "present": True,
                "exception_applies": False, "condition_met": None,
                "evidence": [{"role": "bid", "page": 1,
                              "snippet": "Authorization letter attached"}],
            }],
        },
    }
    if extra:
        payload.update(extra)
    return payload


def _write_fake(tmp_path: pathlib.Path, payload, name="fake.json") -> pathlib.Path:
    path = tmp_path / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_one_page_notice_cannot_false_green(tmp_path):
    rfp = _write_pdf(tmp_path / "notice.pdf",
                     [["Invitation to Bid", "Authorization letter required"]])
    bid = _ascii_bid(tmp_path / "bid.pdf")
    fake = _write_fake(tmp_path, _auth_payload(rfp_page=1))
    report, code = run_check(rfp, bid, env=_env(fake),
                             report_dir=tmp_path / "runs")
    assert code == 2
    assert report["status"] == "incomplete"
    assert report["scope"]["category"] == "notice-only"
    assert report["scope"]["complete"] is False
    assert report["coverage"]["complete"] is False
    finding = report["findings"][0]
    assert finding["status"] == "pass"  # within-scope verdict retained
    assert finding["next_action"]
    assert set(report["coverage"]) >= {"scope", "processing", "findings"}
    assert report["processing"]["pages"]


def test_ascii_full_pass_and_attachment_matching(tmp_path):
    bid = _ascii_bid(tmp_path / "bid.pdf")
    fake = _write_fake(tmp_path, _auth_payload(
        extra={"attachment1": {"rules": [], "facts": []}}))

    plain = _write_pdf(tmp_path / "full.pdf", _ascii_full_pages())
    report, code = run_check(plain, bid, env=_env(fake))
    assert (code, report["status"], report["scope"]["category"]) == (0, "pass", "full")

    referenced = _write_pdf(tmp_path / "full-ref.pdf",
                            _ascii_full_pages("See Attachment 1 for specification"))
    report2, code2 = run_check(referenced, bid, env=_env(fake))
    assert code2 == 2 and report2["status"] == "incomplete"
    assert len(missing(report2["scope"], "attachment")) == 1

    unrelated = _write_pdf(tmp_path / "unrelated.pdf",
                           [["Unrelated memo", "Nothing about attachments."]])
    report3, code3 = run_check(referenced, bid, env=_env(fake),
                               attachments=[unrelated])
    assert code3 == 2 and report3["status"] == "incomplete"
    assert len(missing(report3["scope"], "attachment")) == 1

    titled = _write_pdf(tmp_path / "spec.pdf",
                        [["Attachment 1 Specification", "Specification body."]])
    report4, code4 = run_check(referenced, bid, env=_env(fake),
                               attachments=[titled])
    assert code4 == 0 and report4["status"] == "pass"


def test_addendum_positional_env_and_titled_addendum(tmp_path):
    bid = _ascii_bid(tmp_path / "bid.pdf")
    fake = _write_fake(tmp_path, _auth_payload(
        extra={"addendum1": {"rules": [], "facts": []}}))
    referenced = _write_pdf(tmp_path / "full-ref.pdf",
                            _ascii_full_pages("See Addendum No. 1"))
    titled = _write_pdf(tmp_path / "whatever.pdf",
                        [["Addendum No. 1", "Addendum body sentence."]])
    # Legacy positional compatibility: env stays the 4th argument.
    report, code = run_check(referenced, bid, [titled], _env(fake))
    assert code == 0 and report["status"] == "pass"

    report2, code2 = run_check(referenced, bid, env=_env(fake))
    assert code2 == 2 and len(missing(report2["scope"], "addendum")) == 1


def test_cli_check_attachment_and_report_show_verify(tmp_path, monkeypatch, capsys):
    bid = _ascii_bid(tmp_path / "bid.pdf")
    fake = _write_fake(tmp_path, _auth_payload(
        extra={"attachment1": {"rules": [], "facts": []}}))
    monkeypatch.setenv("BIDGATE_MODEL_MODE", "fake")
    monkeypatch.setenv("BIDGATE_FAKE_MODEL_FILE", str(fake))
    rfp = _write_pdf(tmp_path / "full-ref.pdf",
                     _ascii_full_pages("See Attachment 1 for specification"))
    titled = _write_pdf(tmp_path / "spec.pdf",
                        [["Attachment 1 Specification", "Specification body."]])
    runs = tmp_path / "runs"

    code = cli_module.main(["check", "--rfp", str(rfp), "--bid", str(bid),
                            "--attachment", str(titled),
                            "--report-dir", str(runs), "--json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 0 and report["status"] == "pass"
    assert (runs / f"{report['run_id']}.json").is_file()

    code = cli_module.main(["report", "show", report["run_id"],
                            "--report-dir", str(runs), "--json"])
    shown = json.loads(capsys.readouterr().out)
    assert code == 0 and shown["run_id"] == report["run_id"]
    assert shown["status"] == "pass"

    code = cli_module.main(["report", "verify", report["run_id"],
                            "--report-dir", str(runs), "--json"])
    diag = json.loads(capsys.readouterr().out)
    assert code == 0 and diag["valid"] is True and diag["status"] == "ok"

    code = cli_module.main(["report", "verify", "--report-dir", str(runs), "--json"])
    diag2 = json.loads(capsys.readouterr().out)
    assert code == 0 and diag2["run_id"] == report["run_id"]


def test_reports_same_fingerprint_different_run_ids_and_latest(tmp_path):
    env = _env(CLEAN_FAKE)
    runs = tmp_path / "runs"
    first, _ = run_check(RFP, FIXTURES / "bid_clean.pdf", env=env, report_dir=runs)
    second, _ = run_check(RFP, FIXTURES / "bid_clean.pdf", env=env, report_dir=runs)
    assert first["status"] == second["status"] == "pass"
    assert first["fingerprint"] == second["fingerprint"]
    assert first["run_id"] != second["run_id"]
    assert (runs / f"{first['run_id']}.json").is_file()
    assert (runs / f"{second['run_id']}.json").is_file()
    first_path = runs / f"{first['run_id']}.json"
    os.utime(first_path, ns=(1_000_000_000, 1_000_000_000))
    assert reports.latest_report(runs).stem == second["run_id"]
    assert reports.read_latest_report(runs)["run_id"] == second["run_id"]


def test_byte_change_stale_report_is_never_presented_as_pass(tmp_path, monkeypatch, capsys):
    bid_copy = tmp_path / "bid_clean.pdf"
    bid_copy.write_bytes((FIXTURES / "bid_clean.pdf").read_bytes())
    runs = tmp_path / "runs"
    report, code = run_check(RFP, bid_copy, env=_env(CLEAN_FAKE), report_dir=runs)
    assert code == 0 and report["status"] == "pass"

    with open(bid_copy, "ab") as fh:
        fh.write(b"X")

    diag = reports.validate_saved_report(runs, report["run_id"])
    assert diag["valid"] is False and diag["status"] == "stale"
    assert "source_changed" in diag["reasons"]
    assert diag["current_fingerprint"] != diag["fingerprint"]

    monkeypatch.setenv("BIDGATE_MODEL_MODE", "fake")
    monkeypatch.setenv("BIDGATE_FAKE_MODEL_FILE", str(CLEAN_FAKE))
    code = cli_module.main(["report", "show", report["run_id"],
                            "--report-dir", str(runs), "--json"])
    shown = json.loads(capsys.readouterr().out)
    assert code == 2
    assert shown["status"] == "stale"
    assert "findings" not in shown

    with pytest.raises(ValueError):
        reports.read_latest_report(runs)


def test_pass_report_shape_requires_real_sources(tmp_path):
    runs = tmp_path / "runs"
    report, code = run_check(RFP, FIXTURES / "bid_clean.pdf",
                             env=_env(CLEAN_FAKE), report_dir=runs)
    assert code == 0

    emptied = copy.deepcopy(report)
    emptied["inputs"]["sources"] = []
    diag = reports.verify_report(emptied)
    assert diag["valid"] is False and diag["status"] == "invalid"
    assert "missing_input_sources" in diag["reasons"]

    duplicated = copy.deepcopy(report)
    duplicated["inputs"]["sources"].append(copy.deepcopy(report["inputs"]["sources"][0]))
    assert reports.verify_report(duplicated)["valid"] is False

    digestless = copy.deepcopy(report)
    for source in digestless["inputs"]["sources"]:
        if source["id"] == "bid":
            source["sha256"] = "abc"
            source["pages"] = 0
    diag2 = reports.verify_report(digestless)
    assert diag2["valid"] is False
    assert any(r.startswith("invalid_source_sha256") for r in diag2["reasons"])

    # The persisted original still loads and verifies.
    loaded = reports.load_report(runs, report["run_id"])
    assert loaded["run_id"] == report["run_id"]
    assert reports.verify_report(loaded)["valid"] is True


def test_safe_run_id_validation_before_reading(tmp_path):
    runs = tmp_path / "runs"
    runs.mkdir()
    for bad in ("../evil", "run-../x", "/etc/passwd", "run-a/b"):
        diag = reports.validate_saved_report(runs, bad)
        assert diag["status"] == "invalid", bad
        with pytest.raises(ValueError):
            reports.load_report(runs, bad)


def test_provider_failure_and_invalid_path_fail_closed(tmp_path):
    bad_fake = _write_fake(tmp_path, {"rfp": {"error": "boom"},
                                      "bid": {"error": "boom"}})
    report, code = run_check(RFP, FIXTURES / "bid_clean.pdf", env=_env(bad_fake))
    assert code == 2 and report["status"] == "incomplete"
    assert report["coverage"]["model_failures"]

    report2, code2 = run_check(tmp_path / "missing.pdf", FIXTURES / "bid_clean.pdf",
                               env=_env(CLEAN_FAKE))
    assert code2 == 2 and report2["status"] == "error"
    assert report2["scope"]["category"] == "unknown"


def test_harness_adapter_keyword_only_harness_mode_and_ident_fingerprint(tmp_path):
    clean_data = json.loads(CLEAN_FAKE.read_text(encoding="utf-8"))

    class FakeHarness:
        def __init__(self):
            self.calls = []

        def extract_document(self, doc):
            self.calls.append(doc.label)
            entry = clean_data.get(doc.label) or clean_data.get(doc.role)
            return {"rules": entry.get("rules", []), "facts": entry.get("facts", [])}

        def report_config(self):
            return {"mode": "configured-live", "model": "harness-model-1",
                    "harness": "test-harness", "session_id": "SECRET-SESSION",
                    "api_key": "SECRET-KEY",
                    "nested": {"token": "SECRET-TOKEN", "region": "local"}}

    harness = FakeHarness()
    report, code = run_check(RFP, FIXTURES / "bid_clean.pdf", env={},
                             extraction_adapter=harness)
    assert code == 0 and report["status"] == "pass"
    assert harness.calls == ["rfp", "bid"]
    assert report["model"]["mode"] == "harness"
    assert report["model"]["model"] == "harness-model-1"
    assert "SECRET" not in json.dumps(report["model"])
    canonical = [{"id": s["id"], "role": s["role"], "sha256": s["sha256"],
                  "pages": s["pages"]} for s in report["inputs"]["sources"]]
    expected = reports.compute_fingerprint(
        canonical,
        {"mode": "harness", "model": "harness-model-1", "harness": "test-harness",
         "nested": {"region": "local"}}, None)
    assert report["fingerprint"] == expected

    with pytest.raises(TypeError):
        run_check(RFP, FIXTURES / "bid_clean.pdf", None, None, None, None, None, harness)


def test_harness_adapter_failures_fail_closed(tmp_path):
    class BadHarness:
        def extract_document(self, doc):
            raise RuntimeError("harness down")

        def report_config(self):
            return {"model": "harness-model-1"}

    report, code = run_check(RFP, FIXTURES / "bid_clean.pdf",
                             extraction_adapter=BadHarness())
    assert code == 2 and report["status"] == "incomplete"
    assert report["model"]["mode"] == "harness"
    assert any("model_extraction_failed" in f["reason"]
               for f in report["coverage"]["model_failures"])

    class NoConfigHarness:
        def extract_document(self, doc):  # pragma: no cover - never called
            return {"rules": [], "facts": []}

        def report_config(self):
            raise RuntimeError("no identity")

    report2, code2 = run_check(RFP, FIXTURES / "bid_clean.pdf",
                               extraction_adapter=NoConfigHarness())
    assert code2 == 2 and report2["status"] == "incomplete"
    assert any("model_not_configured" in f["reason"]
               for f in report2["coverage"]["model_failures"])


def test_secret_url_components_never_enter_fingerprint():
    inputs = [{"id": "rfp", "role": "rfp", "sha256": "a" * 64, "pages": 1},
              {"id": "bid", "role": "bid", "sha256": "b" * 64, "pages": 1}]
    secret_url = {"mode": "live", "model": "m",
                  "base_url": "https://user:pass@example.com:8443/v1?api_key=S3CRET#frag"}
    clean_url = {"mode": "live", "model": "m",
                 "base_url": "https://example.com:8443/v1"}
    other_host = {"mode": "live", "model": "m",
                  "base_url": "https://other.example.com:8443/v1"}
    assert reports.compute_fingerprint(inputs, secret_url) == \
        reports.compute_fingerprint(inputs, clean_url)
    assert reports.compute_fingerprint(inputs, secret_url) != \
        reports.compute_fingerprint(inputs, other_host)
    assert "S3CRET" not in json.dumps(reports.sanitize_model_config(secret_url))
    assert "pass" not in json.dumps(reports.sanitize_model_config(secret_url))


def test_source_replaced_during_model_calls_cannot_pass(tmp_path, monkeypatch):
    from bidgate.model import FakeFileAdapter

    bid_copy = tmp_path / "bid_clean.pdf"
    bid_copy.write_bytes((FIXTURES / "bid_clean.pdf").read_bytes())
    inner = FakeFileAdapter.from_file(str(CLEAN_FAKE))

    class ReplacingAdapter:
        def extract_document(self, doc):
            result = inner.extract_document(doc)
            if doc.label == "bid":
                with open(bid_copy, "ab") as fh:
                    fh.write(b"X")
            return result

        def report_config(self):
            return {"model": "replacing-harness"}

    report, code = run_check(RFP, bid_copy, extraction_adapter=ReplacingAdapter(),
                             report_dir=tmp_path / "runs")
    assert code == 2 and report["status"] == "incomplete"
    assert "source_changed_during_run" in report["coverage"]["reasons"]
    assert any(e["reason"] == "source_changed_during_run" for e in report["errors"])
    diag = reports.validate_saved_report(tmp_path / "runs", report["run_id"])
    assert diag["status"] == "stale"


def test_cli_invalid_confirmations_file_fails_closed(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BIDGATE_MODEL_MODE", "fake")
    monkeypatch.setenv("BIDGATE_FAKE_MODEL_FILE", str(CLEAN_FAKE))
    code = cli_module.main(["check", "--rfp", str(RFP),
                            "--bid", str(FIXTURES / "bid_clean.pdf"),
                            "--confirmations-file", str(tmp_path / "nope.json"),
                            "--report-dir", str(tmp_path / "runs"), "--json"])
    report = json.loads(capsys.readouterr().out)
    assert code == 2 and report["status"] == "error"


def test_reports_module_has_no_gratuitous_aliases():
    for name in ("save_report", "read_report", "validate_report",
                 "verify_saved_report", "hash_file", "new_run_id",
                 "latest_report_path", "get_latest_report", "bytes_sha256"):
        assert not hasattr(reports, name), name
