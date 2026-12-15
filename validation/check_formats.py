"""Offline format validation: LaTeX, numbered Markdown, author-year Markdown and Word.

    uv run python validation/check_formats.py
    uv run python validation/check_formats.py --replay validation/recordings/2026-11-14.json.gz

Each format uses two entries from validation/references.bib without their PMID fields, so
the service requests are the ones in the existing validation recording. The script fails on
a wrong verdict or on a request that is not in the recording.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import tempfile
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

from run import Replayer

from starbuck import bibtex
from starbuck.check import check_document
from starbuck.parse import read_manuscript
from starbuck.sources import Sources

HERE = Path(__file__).parent
DEFAULT_RECORDING = HERE / "recordings" / "2026-11-14.json.gz"
KEYS = ("miller2005", "quanjer2012")
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def _entries() -> dict[str, dict]:
    entries, _ = bibtex.parse((HERE / "references.bib").read_text(encoding="utf-8"))
    return {e["key"]: e for e in entries}


def _bib(entries: dict[str, dict]) -> str:
    out = []
    for key in KEYS:
        fields = entries[key]["fields"]
        body = "".join(f"  {name} = {{{fields[name]}}},\n" for name in ("title", "author", "journal", "year", "doi"))
        out.append(f"@article{{{key},\n{body}}}\n")
    return "\n".join(out)


def _reference_line(key: str, e: dict, n: int | None = None) -> str:
    f = e["fields"]
    author = bibtex.authors(f)[0]
    title = bibtex.latex_to_text(f["title"])
    year = bibtex.latex_to_text(f["year"])
    doi = f["doi"].strip()
    line = f"{author}. {title}. {bibtex.latex_to_text(f['journal'])} {year}. doi:{doi}"
    return f"{n}. {line}" if n else line


def _word_docx(path: Path, entries: dict[str, dict]) -> None:
    def p(text: str = "", style: str = "", numbered: bool = False, runs: str = "") -> str:
        ppr = ""
        if style or numbered:
            ppr = "<w:pPr>" + (f'<w:pStyle w:val="{style}"/>' if style else "") + (
                '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>' if numbered else "") + "</w:pPr>"
        if runs:
            return f"<w:p>{ppr}{runs}</w:p>"
        return f'<w:p>{ppr}<w:r><w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>'

    def sup(n: str) -> str:
        return (f'<w:r><w:rPr><w:vertAlign w:val="superscript"/></w:rPr>'
                f'<w:t>{n}</w:t></w:r>')

    body = [
        p("Introduction", style="Heading1"),
        p(runs='<w:r><w:t xml:space="preserve">Spirometry needs standards </w:t></w:r>' + sup("1") +
          '<w:r><w:t xml:space="preserve">. Reference equations exist </w:t></w:r>' + sup("2") +
          '<w:r><w:t>.</w:t></w:r>'),
        p("References", style="Heading1"),
    ] + [p(_reference_line(k, entries[k]), numbered=True) for k in KEYS]
    document = f'<?xml version="1.0"?><w:document {W}><w:body>{"".join(body)}</w:body></w:document>'
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("word/document.xml", document)


def _manuscripts(folder: Path, entries: dict[str, dict]) -> list[tuple[str, Path, str]]:
    bib = folder / "refs.bib"
    bib.write_text(_bib(entries), encoding="utf-8")

    latex = folder / "paper.tex"
    latex.write_text(
        "\\begin{document}\n\\section{Introduction}\n"
        f"Spirometry needs standards\\cite{{{KEYS[0]}}}. Reference equations exist \\citep{{{KEYS[1]}}}.\n"
        f"\\bibliography{{{bib.with_suffix('')}}}\n\\end{{document}}\n", encoding="utf-8")

    numbered = folder / "numbered.md"
    numbered.write_text(
        "Spirometry needs standards [1]. Reference equations exist [2].\n\n## References\n\n"
        + "\n".join(_reference_line(k, entries[k], i) for i, k in enumerate(KEYS, 1)) + "\n", encoding="utf-8")

    author_year = folder / "author-year.md"
    a0, a1 = (bibtex.authors(entries[k]["fields"])[0] for k in KEYS)
    y0, y1 = (bibtex.latex_to_text(entries[k]["fields"]["year"]) for k in KEYS)
    author_year.write_text(
        f"Spirometry needs standards ({a0}, {y0}). Reference equations exist ({a1} et al., {y1}).\n\n"
        "## References\n\n" + "\n\n".join(_reference_line(k, entries[k]) for k in KEYS) + "\n", encoding="utf-8")

    word = folder / "paper.docx"
    _word_docx(word, entries)
    return [("latex", latex, "citekey"), ("numbered", numbered, "numbered"),
            ("author-year", author_year, "authoryear"), ("word", word, "numbered")]


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--replay", default=str(DEFAULT_RECORDING))
    args = ap.parse_args()
    recording = json.loads(gzip.decompress(Path(args.replay).read_bytes()))
    entries = _entries()
    total = 0
    with tempfile.TemporaryDirectory(prefix="starbuck-formats-") as tmp:
        for name, path, style in _manuscripts(Path(tmp), entries):
            replayer = Replayer(recording["responses"])
            doc = read_manuscript(path)
            assert doc.style == style, f"{name}: style {doc.style}, expected {style}"
            async with Sources(transport=replayer, pacing=False, retry_delay=0) as src:
                result = await check_document(doc, src)
            summary = result["summary"]
            problems = []
            if replayer.missing:
                problems.append(f"{len(replayer.missing)} request(s) not in the recording: {replayer.missing[0]}")
            if summary["references_checked"] != len(KEYS):
                problems.append(f"checked {summary['references_checked']}, expected {len(KEYS)}")
            if summary["pass"] != len(KEYS) or summary["fail"] or summary["error"] or summary["warn"]:
                findings = [f"{r['key']}: {f['message']}" for r in result["references"] for f in r["findings"]]
                problems.append("verdicts: " + "; ".join(findings or [str(summary)]))
            if doc.missing():
                problems.append(f"missing entries: {sorted(doc.missing())}")
            if problems:
                print(f"{name}: FAIL: " + " | ".join(problems))
                return 1
            total += summary["pass"]
            print(f"{name}: {summary['pass']}/{len(KEYS)} Pass")
    print(f"Format validation: {total}/{len(KEYS) * 4} Pass")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
