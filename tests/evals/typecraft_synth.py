"""Paired synthetic bid synthesis: one Markdown source, DOCX + PDF.

The Markdown file is the single source. TypeCraft renders it to DOCX.
ReportLab renders the same source to the final single-file test PDF
that the BidGate CLI consumes. The pair therefore differs only in
format, never in content, which is what a repair/restore triplet
needs: fix the Markdown once, regenerate both, rerun the check.

TypeCraft is optional local tooling. An explicit ``--typecraft`` path
wins over ``BIDGATE_TYPECRAFT_DIR``, which wins over discovery at
``<repo-root>/tools/TypeCraft``. A configured path is exclusive: when
it is set but has no ``cli.py``, lookup fails instead of silently
falling back to a different checkout copy. It is gitignored in this repository,
so a fresh checkout does not have it. Offline tests skip the DOCX leg
when it is absent and still exercise the PDF leg. The PDF leg needs
the ``fixtures`` dependency group (reportlab, pillow) and a CJK font,
the same prerequisites as ``tests/fixtures/generate_fixtures.py``.

Runnable forms, from the repository root:

```bash
python3 -m tests.evals.typecraft_synth --source tests/fixtures/source/bid_clean.md --out-dir /tmp/bidgate-synth
python3 tests/evals/typecraft_synth.py --source SRC.md --out-dir DIR --typecraft /path/to/TypeCraft
```
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import pathlib
import subprocess
import sys

LABEL = "合成测试样本，不可投标"


def find_typecraft(explicit: str | pathlib.Path | None = None,
                   repo_root: pathlib.Path | None = None) -> pathlib.Path:
    """Locate the TypeCraft directory or raise with repair instructions.

    A configured path (explicit argument, then environment) is
    exclusive. An invalid configured path raises instead of falling
    back to ``<repo-root>/tools/TypeCraft``.
    """
    candidates: list[pathlib.Path] = []
    env_dir = os.environ.get("BIDGATE_TYPECRAFT_DIR", "").strip()
    if explicit is not None and str(explicit).strip():
        candidates.append(pathlib.Path(explicit))
    elif env_dir:
        candidates.append(pathlib.Path(env_dir))
    else:
        if repo_root is not None:
            candidates.append(repo_root / "tools" / "TypeCraft")
        candidates.append(pathlib.Path("tools") / "TypeCraft")
    for candidate in candidates:
        cli = candidate / "cli.py"
        if cli.is_file():
            return candidate.resolve()
    raise FileNotFoundError(
        "TypeCraft not found. Pass --typecraft PATH, set BIDGATE_TYPECRAFT_DIR, "
        "or place it at <repo-root>/tools/TypeCraft. Tried: "
        + ", ".join(str(c) for c in candidates))


def parse_markdown(text: str) -> list[tuple[str, list[str]]]:
    """Split Markdown into pages. ``#`` starts page 1; each ``##`` a new page."""
    pages: list[tuple[str, list[str]]] = []
    title = ""
    lines: list[str] = []
    started = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if line.startswith("## "):
            if started:
                pages.append((title, lines))
            title, lines = line[3:].strip(), []
            started = True
        elif line.startswith("# "):
            if not started:
                title, lines, started = line[2:].strip(), [], True
            else:
                lines.append(line)
        elif line.strip():
            if not started:
                title, lines, started = "", [], True
            lines.append(line.strip())
    if started:
        pages.append((title, lines))
    return pages or [(title, lines)]


def find_cjk_font(explicit: str | None = None) -> pathlib.Path:
    candidates = [explicit, os.environ.get("BIDGATE_CJK_FONT")]
    candidates += [
        str(pathlib.Path.home() / ".fonts" / "simhei.ttf"),
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    ]
    candidates += sorted(glob.glob(str(pathlib.Path.home() / ".fonts" / "*.ttf")))
    candidates += sorted(
        glob.glob("/usr/share/fonts/**/*CJK*.tt*", recursive=True))
    candidates += sorted(
        glob.glob("/usr/share/fonts/**/*NotoSansSC*.tt*", recursive=True))
    for candidate in candidates:
        if candidate and pathlib.Path(candidate).is_file():
            return pathlib.Path(candidate)
    raise FileNotFoundError(
        "no CJK font found; set BIDGATE_CJK_FONT to a .ttf/.ttc path")


def run_typecraft_md(typecraft_dir: pathlib.Path, source: pathlib.Path,
                     out_docx: pathlib.Path, preset: str = "bid-h1") -> dict:
    cli = typecraft_dir / "cli.py"
    cmd = [sys.executable, "-B", str(cli), "md", str(source),
           "-o", str(out_docx), "--preset", preset, "--force", "--json"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(
            f"TypeCraft failed (rc={proc.returncode}); "
            f"stdout: {proc.stdout[-2000:]!r} stderr: {proc.stderr[-2000:]!r}")
    if not out_docx.is_file() or out_docx.stat().st_size == 0:
        raise RuntimeError(f"TypeCraft produced no DOCX at {out_docx}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"raw_stdout_tail": proc.stdout[-500:]}


def _wrap(text: str, font_name: str, size: int, max_width: float) -> list[str]:
    from reportlab.pdfbase.pdfmetrics import stringWidth

    out: list[str] = []
    current = ""
    for char in text:
        trial = current + char
        if stringWidth(trial, font_name, size) <= max_width or not current:
            current = trial
        else:
            out.append(current)
            current = char
    if current:
        out.append(current)
    return out


def render_pdf_from_markdown(source: pathlib.Path, out_pdf: pathlib.Path,
                             font_path: str | pathlib.Path | None = None) -> dict:
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.pdfgen import canvas as rl_canvas
    except ImportError as exc:
        raise RuntimeError(
            "reportlab is not installed; use the fixtures dependency group, "
            "for example: uv run --with reportlab --with pillow python3 ...") from exc
    font = find_cjk_font(str(font_path) if font_path else None)
    pdfmetrics.registerFont(TTFont("CJK", str(font)))
    pages = parse_markdown(source.read_text(encoding="utf-8"))
    width, height = A4
    canvas = rl_canvas.Canvas(str(out_pdf), pagesize=A4,
                              title=f"{LABEL} {source.name}",
                              author="BidGate synthetic fixtures")
    for title, lines in pages:
        canvas.setFillColorRGB(1, 0, 0)
        canvas.setFont("CJK", 11)
        canvas.drawString(56, height - 56, LABEL)
        canvas.setFillColorRGB(0, 0, 0)
        canvas.setFont("CJK", 17)
        y = height - 92
        for wrapped in _wrap(title, "CJK", 17, width - 112) if title else []:
            canvas.drawString(56, y, wrapped)
            y -= 24
        canvas.setFont("CJK", 13)
        y -= 6
        for line in lines:
            for wrapped in _wrap(line, "CJK", 13, width - 112):
                canvas.drawString(56, y, wrapped)
                y -= 24
        canvas.showPage()
    canvas.save()
    return {"pdf": str(out_pdf), "pages": len(pages), "font": str(font)}


def synthesize(source: pathlib.Path, out_dir: pathlib.Path,
               typecraft: str | pathlib.Path | None = None,
               repo_root: pathlib.Path | None = None,
               preset: str = "bid-h1", skip_typecraft: bool = False,
               font: str | None = None) -> dict:
    source = source.resolve()
    if not source.is_file():
        raise FileNotFoundError(f"source Markdown not found: {source}")
    out_dir.mkdir(parents=True, exist_ok=True)
    result: dict = {"source": str(source), "preset": preset}
    if not skip_typecraft:
        typecraft_dir = find_typecraft(typecraft, repo_root)
        docx_path = out_dir / f"{source.stem}.docx"
        info = run_typecraft_md(typecraft_dir, source, docx_path, preset)
        result["docx"] = str(docx_path)
        result["typecraft_dir"] = str(typecraft_dir)
        result["typecraft_result"] = info
    pdf_info = render_pdf_from_markdown(
        source, out_dir / f"{source.stem}.pdf", font)
    result.update(pdf_info)
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="typecraft_synth",
        description="Render one Markdown source to a paired DOCX (TypeCraft) "
                    "and final test PDF (ReportLab).")
    parser.add_argument("--source", required=True, help="Markdown source path")
    parser.add_argument("--out-dir", required=True,
                        help="output directory; keep generated files outside "
                             "tracked fixture directories")
    parser.add_argument("--typecraft", default=None,
                        help="explicit TypeCraft directory (contains cli.py)")
    parser.add_argument("--preset", default="bid-h1",
                        help="TypeCraft preset (default bid-h1)")
    parser.add_argument("--font", default=None, help="CJK font path override")
    parser.add_argument("--skip-typecraft", action="store_true",
                        help="render only the PDF; never looks for TypeCraft")
    parser.add_argument("--repo-root", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    repo_root = pathlib.Path(args.repo_root).resolve() if args.repo_root else None
    if repo_root is None:
        try:
            try:
                from . import eval_runner
            except ImportError:
                sys.path.insert(
                    0, str(pathlib.Path(__file__).resolve().parent.parent))
                from evals import eval_runner  # type: ignore[no-redef]
            repo_root = eval_runner.find_repo_root(pathlib.Path.cwd())
        except Exception:
            repo_root = None
    try:
        result = synthesize(pathlib.Path(args.source), pathlib.Path(args.out_dir),
                            typecraft=args.typecraft, repo_root=repo_root,
                            preset=args.preset, skip_typecraft=args.skip_typecraft,
                            font=args.font)
    except (FileNotFoundError, RuntimeError, OSError) as exc:
        print(f"typecraft_synth: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
