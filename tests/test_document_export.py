import asyncio
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from agent.runtime.tools import documents_export
from agent.runtime.tools.documents import register_document_tools
from agent.runtime.tools.documents_export import (
    ExportError,
    check_images,
    export_document,
    prepare_markdown,
)
from agent.runtime.tools.files import register_file_tools
from agent.runtime.tools.registry import ToolRegistry

needs_docx = pytest.mark.skipif(
    not documents_export.python_docx_available(), reason="documents extra (python-docx) not installed"
)
needs_markdown_it = pytest.mark.skipif(
    not documents_export.markdown_it_available(), reason="markdown-it-py not installed"
)
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def run(coro):
    return asyncio.run(coro)


def png(path: Path, size: tuple[int, int] = (320, 160)) -> Path:
    from PIL import Image

    Image.new("RGB", size, (30, 120, 200)).save(path, "PNG")
    return path


def inside(base: Path):
    def resolve(src: str) -> Path:
        candidate = Path(src)
        if not candidate.is_absolute():
            candidate = base / candidate
        resolved = candidate.resolve()
        if base.resolve() not in (resolved, *resolved.parents):
            raise ValueError("outside the workspace")
        return resolved
    return resolve


SAMPLE = """# Proposal

The plan in one line.

<!-- astra:section id="goals" -->
## Goals

1. First goal with **bold** and `code`.
2. Second goal with a [link](https://example.com/a).
    - nested bullet
- [x] done item
- [ ] open item

<!-- astra:section id="data" status="pending" intent="Participants and labels" -->
## Data

*Pending: Participants and labels*

<!-- astra:section id="results" -->
## Results

| Method | F1 |
| --- | ---: |
| Rules | 0.80 |
| CNN | 0.91 |

![Rotation chart](figures/chart.png)

> A quoted remark. <!-- @astra: soften this -->

```python
# not a heading
print("hi")
```

---

Final paragraph.
"""


def test_prepare_markdown_strips_markers_and_comments_but_keeps_placeholders():
    markdown, pending, title = prepare_markdown(SAMPLE)
    assert title == "Proposal"
    assert pending == 1
    assert "astra:section" not in markdown and "@astra" not in markdown
    assert "*Pending: Participants and labels*" in markdown
    assert "# not a heading" in markdown


def test_check_images_keeps_local_files_and_replaces_the_rest(tmp_path):
    png(tmp_path / "ok.png")
    (tmp_path / "vector.svg").write_text("<svg/>", encoding="utf-8")
    warnings: list[str] = []
    markdown, images = check_images(
        "![ok](ok.png)\n![remote](https://example.com/x.png)\n![gone](missing.png)\n"
        "![vector](vector.svg)\n![escape](../../etc/passwd.png)\n```\n![code](code.png)\n```\n",
        inside(tmp_path),
        warnings,
    )
    assert list(images) == ["ok.png"]
    assert "![ok](ok.png)" in markdown
    assert "[image: remote]" in markdown and "[image: gone]" in markdown
    assert "[image: vector]" in markdown and "[image: escape]" in markdown
    assert "![code](code.png)" in markdown  # fenced code is left alone
    assert len(warnings) == 4


@needs_markdown_it
@pytest.mark.parametrize("engine", ["pandoc", "python-docx"])
def test_reference_images_are_checked_before_either_exporter(tmp_path, monkeypatch, engine):
    import socket

    workspace = tmp_path / "project"
    workspace.mkdir()
    allowed = workspace / "ok.png"
    allowed.write_bytes(b"fixture")
    outside = tmp_path / "outside.png"
    source = (
        "# Notes\n\n![plot][Graph]\n\n![outside][secret]\n\n![web][]\n\n![shortcut]\n\n"
        "[graph]: ok.png \"Caption\"\n"
        "[secret]: ../outside.png\n"
        "[web]: https://example.invalid/remote.png\n"
        "[shortcut]: //example.invalid/cdn.png\n\n"
        "[normal link][info]\n\n[info]: https://example.invalid/docs\n\n"
        "```md\n![sample][not-used]\n[not-used]: skip.png\n```\n"
    )
    reads, exported = [], []
    original_stat = Path.stat

    def stat(path, *args, **kwargs):
        if path == outside:
            pytest.fail("unauthorized image reached the filesystem")
        return original_stat(path, *args, **kwargs)

    def resolve(src):
        reads.append(src)
        if src == "../outside.png":
            raise PermissionError("outside the workspace")
        assert src == "ok.png"
        return allowed

    def capture(markdown, **kwargs):
        exported.append((markdown, kwargs.get("images")))

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_kw: pytest.fail("unexpected connection"))
    monkeypatch.setattr(documents_export, "find_pandoc", lambda: "mock-pandoc")
    monkeypatch.setattr(documents_export, "python_docx_available", lambda: True)
    monkeypatch.setattr(documents_export, "export_with_python_docx", capture)
    monkeypatch.setattr(documents_export, "export_with_pandoc", lambda _, markdown, **kw: capture(markdown, **kw))
    result = export_document(source, base_dir=workspace, output=workspace / "result.docx",
                             fmt="docx", resolve_image=resolve, engine=engine)
    assert reads == ["ok.png", "../outside.png"]
    assert len(result.warnings) == 3
    (checked, images), = exported
    assert "ok.png" in checked and "[info]: https://example.invalid/docs" in checked
    assert "![sample][not-used]\n[not-used]: skip.png" in checked
    assert all(name not in checked for name in ("outside.png", "remote.png", "cdn.png"))
    assert all(f"[image: {alt}]" in checked for alt in ("outside", "web", "shortcut"))
    if engine == "python-docx":
        assert images == {"ok.png": allowed}


@needs_markdown_it
@pytest.mark.parametrize("engine", ["pandoc", "python-docx"])
def test_footnote_images_follow_the_same_policy_as_body_images(tmp_path, monkeypatch, engine):
    workspace = tmp_path / "project"
    workspace.mkdir()
    allowed = png(workspace / "chart.png")
    markdown = (
        "Three notes[^1][^2][^3].\n\n"
        "[^1]: ![good](chart.png)\n\n"
        "[^2]: ![other](../unapproved.png)\n\n"
        "[^3]: ![web](https://example.invalid/test.png)\n"
    )
    checked = []

    def capture(text, **kwargs):
        checked.append(text)
        assert kwargs["images"] == {"chart.png": allowed}

    monkeypatch.setattr(documents_export, "find_pandoc", lambda: "fixture")
    monkeypatch.setattr(documents_export, "python_docx_available", lambda: True)
    monkeypatch.setattr(documents_export, "export_with_python_docx", capture)
    monkeypatch.setattr(documents_export, "export_with_pandoc", lambda _, md, **kw: capture(md, **kw))
    result = export_document(markdown, base_dir=workspace, output=workspace / "result.docx",
                             fmt="docx", resolve_image=inside(workspace), engine=engine)
    assert len(result.warnings) == 2
    assert "[^1]: ![good](chart.png)" in checked[0]
    assert "unapproved.png" not in checked[0] and "example.invalid" not in checked[0]
    assert "[image: web]" in checked[0] and "[image: other]" in checked[0]


@needs_docx
@pytest.mark.parametrize("engine", ["pandoc", "python-docx"])
def test_exported_footnote_contains_only_the_approved_image(tmp_path, engine):
    if engine == "pandoc" and not documents_export.find_pandoc():
        pytest.skip("pandoc is not installed")
    workspace = tmp_path / "project"
    workspace.mkdir()
    png(workspace / "chart.png")
    png(tmp_path / "unapproved.png", size=(100, 50))
    output = workspace / "result.docx"
    result = export_document(
        "Notes[^1][^2].\n\n[^1]: ![plot](chart.png)\n\n[^2]: ![skip](../unapproved.png)\n",
        base_dir=workspace, output=output, fmt="docx", resolve_image=inside(workspace), engine=engine,
    )
    assert any("unapproved.png" in warning for warning in result.warnings)
    with zipfile.ZipFile(output) as doc:
        media = [doc.read(name) for name in doc.namelist() if name.startswith("word/media/")]
    assert media == [(workspace / "chart.png").read_bytes()]


@needs_markdown_it
def test_pandoc_writer_never_runs_for_an_image_missing_from_the_checked_set(tmp_path, monkeypatch):
    from types import SimpleNamespace

    chart = png(tmp_path / "plot.png")
    output = tmp_path / "result.docx"
    output.write_bytes(b"previous export")

    def parse_only(args, **kwargs):
        assert "--sandbox" in args and args[args.index("--to") + 1] == "json"
        dest = Path(args[args.index("--output") + 1])
        image = {"t": "Image", "c": [["", [], []], [], ["unreviewed.png", ""]]}
        dest.write_text(json.dumps({"blocks": [{"t": "Note", "c": [image]}]}), encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(documents_export, "_run", parse_only)
    monkeypatch.setattr(documents_export, "find_pandoc", lambda: "fixture")
    with pytest.raises(ExportError, match="unchecked image"):
        export_document("![chart](plot.png)", base_dir=tmp_path, output=output, fmt="docx",
                        resolve_image=lambda _: chart, engine="pandoc")
    assert output.read_bytes() == b"previous export"


@needs_markdown_it
def test_check_images_uses_markdown_reference_resolution_and_skips_literal_examples(tmp_path):
    allowed = tmp_path / "ok.png"
    allowed.write_bytes(b"fixture")
    markdown = "`![literal](code.png)`\n\n![x][a B]\n\n[A  b]:\n  ok.png\n"
    warnings = []
    checked, images = check_images(markdown, inside(tmp_path), warnings)
    assert images == {"ok.png": allowed} and not warnings
    assert "`![literal](code.png)`" in checked


@needs_markdown_it
def test_skipped_reference_does_not_activate_a_second_definition(tmp_path):
    markdown = ("![plot][same]\r\n\r\n[Same]: https://example.invalid/one.png\r\n"
                "[same]: https://example.invalid/two.png\r\n")
    warnings = []
    checked, images = check_images(markdown, lambda _: pytest.fail("remote asset reached local resolver"), warnings)
    assert not images and warnings and "example.invalid" not in checked
    assert "[image: plot]" in checked


@needs_docx
def test_python_docx_export_renders_structure(tmp_path, monkeypatch):
    from docx import Document

    monkeypatch.setattr(documents_export, "find_pandoc", lambda: None)
    (tmp_path / "figures").mkdir()
    png(tmp_path / "figures" / "chart.png")
    output = tmp_path / "proposal.docx"
    result = export_document(
        SAMPLE, base_dir=tmp_path, output=output, fmt="docx", resolve_image=inside(tmp_path),
    )
    assert result.engine == "python-docx"
    assert any("pending" in warning for warning in result.warnings)

    document = Document(str(output))
    paragraphs = [(item.style.name, item.text) for item in document.paragraphs]
    assert ("Title", "Proposal") in paragraphs
    assert ("Heading 1", "Goals") in paragraphs and ("Heading 1", "Results") in paragraphs
    texts = [text for _, text in paragraphs]
    assert "1. First goal with bold and code." in texts
    assert any(text.startswith("2. Second goal with a link") for text in texts)
    # Task items show their box instead of a bullet.
    assert ("List Paragraph", "☒ done item") in paragraphs and ("List Paragraph", "☐ open item") in paragraphs
    assert "A quoted remark." in texts
    assert not any("@astra" in text or "astra:section" in text for text in texts)
    table = document.tables[0]
    assert [cell.text for cell in table.rows[0].cells] == ["Method", "F1"]
    assert table.rows[0].cells[0].paragraphs[0].runs[0].bold
    assert len(document.inline_shapes) == 1
    assert any("hyperlink" in rel.reltype for rel in document.part.rels.values())
    code = next(item for item in document.paragraphs if "print(" in item.text)
    assert code.runs[0].font.name == "Consolas"
    assert document.core_properties.title == "Proposal"
    width = document.sections[0].page_width
    assert width is not None and round(width.mm) == 210


@needs_docx
def test_python_docx_export_reuses_template_styles(tmp_path, monkeypatch):
    from docx import Document
    from docx.shared import Pt

    monkeypatch.setattr(documents_export, "find_pandoc", lambda: None)
    template = Document()
    template.styles["Normal"].font.name = "Times New Roman"
    template.styles["Normal"].font.size = Pt(13)
    template.add_paragraph("template body is dropped")
    template.save(str(tmp_path / "template.docx"))
    output = tmp_path / "out.docx"
    export_document(
        "# T\n\nBody text.\n", base_dir=tmp_path, output=output, fmt="docx",
        template=tmp_path / "template.docx", resolve_image=inside(tmp_path),
    )
    document = Document(str(output))
    assert document.styles["Normal"].font.name == "Times New Roman"
    assert [item.text for item in document.paragraphs] == ["T", "Body text."]


@needs_markdown_it
def test_html_export_links_images_relative_to_the_output(tmp_path, monkeypatch):
    monkeypatch.setattr(documents_export, "find_pandoc", lambda: None)
    (tmp_path / "figures").mkdir()
    png(tmp_path / "figures" / "chart.png")
    output = tmp_path / "out" / "page.html"
    result = export_document(SAMPLE, base_dir=tmp_path, output=output, fmt="html", resolve_image=inside(tmp_path))
    html = output.read_text(encoding="utf-8")
    assert result.engine == "markdown-it"
    assert "<title>Proposal</title>" in html and "<table>" in html
    assert 'src="../figures/chart.png"' in html
    assert "@astra" not in html and "astra:section" not in html


def fake_pandoc(tmp_path: Path) -> Path:
    script = tmp_path / "fake_pandoc.py"
    log = tmp_path / "pandoc-args.json"
    script.write_text(
        "import json, shutil, sys\n"
        "args = sys.argv[1:]\n"
        f"json.dump({{'args': args, 'input': open(args[0], encoding='utf-8').read()}}, open({str(log)!r}, 'w'))\n"
        "open(args[args.index('--output') + 1], 'wb').write(b'fake docx')\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        wrapper = tmp_path / "fake_pandoc.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
        return wrapper
    wrapper = tmp_path / "fake_pandoc"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return wrapper


def test_auto_engine_prefers_pandoc_with_safe_arguments(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_PANDOC", str(fake_pandoc(tmp_path)))
    template = tmp_path / "template.docx"
    template.write_bytes(b"template")
    output = tmp_path / "out.docx"
    result = export_document(
        "# T\n\n![remote](https://example.com/a.png)\n\nText <!-- @astra: note -->\n",
        base_dir=tmp_path, output=output, fmt="docx", template=template, resolve_image=inside(tmp_path),
    )
    assert result.engine == "pandoc"
    assert output.read_bytes() == b"fake docx"
    record = json.loads((tmp_path / "pandoc-args.json").read_text(encoding="utf-8"))
    args = record["args"]
    assert args[1:5] == ["--from", "gfm", "--to", "docx"]
    assert f"--resource-path={tmp_path}" in args
    assert args[args.index("--reference-doc") + 1] == str(template)
    assert "https://example.com" not in record["input"] and "[image: remote]" in record["input"]
    assert "@astra" not in record["input"]


def test_exported_file_is_flushed_through_a_handle_windows_accepts(tmp_path, monkeypatch):
    """Windows flushes only a handle that may write: every export there ended in
    "OSError: [Errno 9] Bad file descriptor" after the engine had produced the file."""
    if os.name != "nt":
        # Give the flush the Windows rule, so the same failure shows on this platform.
        import fcntl

        real_fsync = os.fsync

        def fsync_as_windows(descriptor):
            if fcntl.fcntl(descriptor, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
                raise OSError(9, "Bad file descriptor")
            real_fsync(descriptor)

        monkeypatch.setattr(os, "fsync", fsync_as_windows)
    monkeypatch.setenv("ASTRA_PANDOC", str(fake_pandoc(tmp_path)))
    output = tmp_path / "out.docx"

    result = export_document("# T\n\nText\n", base_dir=tmp_path, output=output, fmt="docx", resolve_image=inside(tmp_path))

    assert result.engine == "pandoc"
    assert output.read_bytes() == b"fake docx"
    assert [path.name for path in tmp_path.iterdir() if path.name.endswith(".tmp")] == []


def test_pandoc_takes_the_title_only_from_a_document_that_opens_with_it(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_PANDOC", str(fake_pandoc(tmp_path)))
    log = tmp_path / "pandoc-args.json"
    cases = {
        "# T\n\n## A\n\n```sh\n# not a heading\n```\n": True,
        "Draft note.\n\n# T\n\n## A\n": False,
        "# One\n\n# Two\n": False,
        "## A\n\n# T\n": False,
    }
    for markdown, shifted in cases.items():
        export_document(markdown, base_dir=tmp_path, output=tmp_path / "out.docx", fmt="docx", resolve_image=inside(tmp_path))
        args = json.loads(log.read_text(encoding="utf-8"))["args"]
        assert ("--shift-heading-level-by=-1" in args) is shifted, markdown
    export_document("# T\n\n## A\n", base_dir=tmp_path, output=tmp_path / "out.html", fmt="html", resolve_image=inside(tmp_path))
    assert "--shift-heading-level-by=-1" not in json.loads(log.read_text(encoding="utf-8"))["args"]


PANDOC_TABLE = (
    '<w:tbl><w:tblPr><w:tblStyle w:val="Table" /><w:tblW w:type="auto" w:w="0" /><w:tblLook w:firstRow="1" /></w:tblPr>'
    '<w:tblGrid><w:gridCol w:w="2640" /><w:gridCol w:w="5280" /></w:tblGrid>'
    "<w:tr><w:tc><w:p /></w:tc><w:tc><w:p /></w:tc></w:tr></w:tbl>"
)


@pytest.mark.parametrize(("section", "paper", "size"), [
    ('<w:sectPr><w:footnotePr><w:numRestart w:val="eachSect" /></w:footnotePr></w:sectPr>', "a4", ("11906", "16838")),
    ("<w:sectPr />", "letter", ("12240", "15840")),
    ("", "a4", ("11906", "16838")),
], ids=["footnote-section", "empty-section", "no-section"])
def test_pandoc_word_output_gets_the_page_and_table_layout(tmp_path, section, paper, size):
    docx = tmp_path / "out.docx"
    with zipfile.ZipFile(docx, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types />")
        archive.writestr(
            "word/document.xml",
            f'<w:document xmlns:w="{W[1:-1]}"><w:body>{PANDOC_TABLE}<w:p />{section}</w:body></w:document>',
        )
    documents_export._polish_pandoc_docx(docx, paper)
    with zipfile.ZipFile(docx) as archive:
        assert archive.read("[Content_Types].xml") == b"<Types />"
        root = ET.fromstring(archive.read("word/document.xml"))
    properties = root.find(f".//{W}tblPr")
    assert [child.tag for child in properties] == [f"{W}tblStyle", f"{W}tblW", f"{W}tblBorders", f"{W}tblLook"]
    assert properties[1].attrib == {f"{W}type": "pct", f"{W}w": "5000"}
    assert [border.tag for border in properties[2]] == [
        f"{W}{side}" for side in ("top", "left", "bottom", "right", "insideH", "insideV")
    ]
    columns = [int(column.get(f"{W}w")) for column in root.iter(f"{W}gridCol")]
    text_width = int(size[0]) - 2 * 1417
    assert abs(sum(columns) - text_width) <= 1 and abs(columns[1] - 2 * columns[0]) <= 1
    sections = list(root.iter(f"{W}sectPr"))
    assert len(sections) == 1
    page, margins = sections[0][-2:]
    assert (page.tag, page.get(f"{W}w"), page.get(f"{W}h")) == (f"{W}pgSz", *size)
    assert margins.tag == f"{W}pgMar" and margins.get(f"{W}left") == "1417"


def test_missing_engines_report_how_to_install(tmp_path, monkeypatch):
    monkeypatch.setattr(documents_export, "find_pandoc", lambda: None)
    monkeypatch.setattr(documents_export, "python_docx_available", lambda: False)
    with pytest.raises(ExportError) as missing:
        export_document("# T\n", base_dir=tmp_path, output=tmp_path / "t.docx", fmt="docx", resolve_image=inside(tmp_path))
    assert missing.value.code == "export_unavailable"
    assert "--extra documents" in missing.value.hint
    with pytest.raises(ExportError) as no_pandoc:
        export_document(
            "# T\n", base_dir=tmp_path, output=tmp_path / "t.docx", fmt="docx",
            engine="pandoc", resolve_image=inside(tmp_path),
        )
    assert no_pandoc.value.code == "export_unavailable"
    monkeypatch.setattr(documents_export, "python_docx_available", lambda: True)
    monkeypatch.setattr(documents_export, "find_soffice", lambda: None)
    with pytest.raises(ExportError) as no_office:
        export_document("# T\n", base_dir=tmp_path, output=tmp_path / "t.pdf", fmt="pdf", resolve_image=inside(tmp_path))
    assert no_office.value.code == "export_unavailable" and "LibreOffice" in str(no_office.value)


@needs_docx
@pytest.mark.skipif(documents_export.find_soffice() is None, reason="LibreOffice not installed")
def test_pdf_export_through_libreoffice(tmp_path, monkeypatch):
    pypdf = pytest.importorskip("pypdf")
    monkeypatch.setattr(documents_export, "find_pandoc", lambda: None)
    (tmp_path / "figures").mkdir()
    png(tmp_path / "figures" / "chart.png")
    output = tmp_path / "proposal.pdf"
    result = export_document(SAMPLE, base_dir=tmp_path, output=output, fmt="pdf", resolve_image=inside(tmp_path))
    assert result.engine == "python-docx + LibreOffice"
    assert output.read_bytes().startswith(b"%PDF")
    reader = pypdf.PdfReader(str(output))
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "Proposal" in text and "Results" in text


# ---- the doc_export tool ---------------------------------------------------------------------


def make_registry(workspace: Path) -> ToolRegistry:
    registry = ToolRegistry()
    register_file_tools(registry, workdir=str(workspace))
    register_document_tools(registry)
    return registry


@needs_markdown_it
@pytest.mark.parametrize("folder,filename,source", [
    ("项目 A", "plot.png", "plot.png"),
    ("project", "图.png", "图.png"),
    ("project", "plot A.png", "<plot A.png>"),
    ("project", "plot A.png", "plot%20A.png"),
])
def test_pandoc_exports_the_checked_file_for_unicode_and_spaced_paths(tmp_path, folder, filename, source):
    if not documents_export.find_pandoc():
        pytest.skip("pandoc is not installed")
    workspace = tmp_path / folder
    workspace.mkdir()
    allowed = png(workspace / filename)
    if filename == "plot A.png":
        png(workspace / "plot%20A.png", size=(10, 20))
    (workspace / "doc.md").write_text(f"# Title\n\nNote[^1].\n\n[^1]: ![chart]({source})\n", encoding="utf-8")
    result = run(make_registry(workspace).execute("doc_export", {"path": "doc.md", "engine": "pandoc"}))
    assert not result["error"], result
    data = json.loads(result["output"])
    with zipfile.ZipFile(data["path"]) as doc:
        media = [doc.read(name) for name in doc.namelist() if name.startswith("word/media/")]
    assert media == [allowed.read_bytes()], data["warnings"]


@needs_docx
@pytest.mark.parametrize("engine", ["pandoc", "python-docx"])
def test_footnote_continuation_checks_images_and_preserves_code_examples(tmp_path, engine):
    if engine == "pandoc" and not documents_export.find_pandoc():
        pytest.skip("pandoc is not installed")
    workspace = tmp_path / "project"
    workspace.mkdir()
    allowed = png(workspace / "plot.png")
    png(tmp_path / "other.png", size=(10, 20))
    markdown = (
        "Note[^1].\n\n"
        "    ![example](literal.png)\n\n"
        "[^1]: First paragraph.\n\n"
        "    ![plot](plot.png)\n\n"
        "    ![unavailable](../other.png)\n\n"
        "    ```md\n    ![example](literal.png)\n    ```\n"
    )
    output = workspace / "out.docx"
    result = export_document(markdown, base_dir=workspace, output=output, fmt="docx",
                             resolve_image=inside(workspace), engine=engine)
    assert len(result.warnings) == 1 and "other.png" in result.warnings[0]
    with zipfile.ZipFile(output) as doc:
        media = [doc.read(name) for name in doc.namelist() if name.startswith("word/media/")]
    assert media == [allowed.read_bytes()]


@needs_markdown_it
@pytest.mark.parametrize("engine", ["pandoc", "python-docx"])
def test_export_tool_never_opens_an_unapproved_configured_image(tmp_path, monkeypatch, engine):
    from agent.runtime.tools.files import FilesystemPolicy, FilesystemRoot

    workspace, other = tmp_path / "ws", tmp_path / "outside"
    workspace.mkdir()
    other.mkdir()
    forbidden = other / "unapproved.png"
    forbidden.write_bytes(b"private fixture")
    (workspace / "doc.md").write_text("# Notes\n\n![chart][id]\n\n[id]: ../outside/unapproved.png\n")
    policy = FilesystemPolicy(workspace, [FilesystemRoot(other, "ro")])
    registry = ToolRegistry()
    register_file_tools(registry, policy=policy)
    register_document_tools(registry)
    original = Path.stat

    def stat(path, *args, **kwargs):
        if path == forbidden:
            pytest.fail("unapproved image reached a filesystem probe")
        return original(path, *args, **kwargs)

    def render(markdown, *, output, **kwargs):
        assert "unapproved.png" not in markdown and "[image: chart]" in markdown
        assert not kwargs.get("images")
        output.write_bytes(b"mock document")

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(documents_export, "find_pandoc", lambda: "mock")
    monkeypatch.setattr(documents_export, "python_docx_available", lambda: True)
    monkeypatch.setattr(documents_export, "export_with_python_docx", render)
    monkeypatch.setattr(documents_export, "export_with_pandoc", lambda _, md, **kw: render(md, **kw))
    result = run(registry.execute("doc_export", {"path": "doc.md", "engine": engine}))
    assert not result["error"] and json.loads(result["output"])["warnings"]


def test_export_without_markdown_parser_refuses_unverified_references(tmp_path, monkeypatch):
    monkeypatch.setattr(documents_export, "markdown_it_available", lambda: False)
    monkeypatch.setattr(documents_export, "export_with_pandoc", lambda *_a, **_kw: pytest.fail("unexpected dispatch"))
    with pytest.raises(ExportError, match="markdown-it-py"):
        export_document("![plot][ref]\n\n[ref]: local.png\n", base_dir=tmp_path, output=tmp_path / "out.docx",
                        fmt="docx", engine="pandoc", resolve_image=inside(tmp_path))


def test_export_tool_validates_output_and_needs_approval_outside_the_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRA_PANDOC", str(fake_pandoc(tmp_path)))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "plan.md").write_text(
        '# Plan\n\n<!-- astra:section id="a" status="pending" intent="Later" -->\n## A\n\n*Pending: Later*\n',
        encoding="utf-8",
    )
    registry = make_registry(workspace)

    exported = json.loads(run(registry.execute("doc_export", {"path": "plan.md"}))["output"])
    assert exported["path"] == str(workspace / "plan.docx")
    assert exported["engine"] == "pandoc" and exported["pending_sections"] == 1
    assert exported["checkpoint_id"] and exported["bytes"] == len(b"fake docx")
    assert any("pending" in warning for warning in exported["warnings"])

    wrong = run(registry.execute("doc_export", {"path": "plan.md", "format": "pdf", "output": "plan.docx"}))
    assert wrong["code"] == "invalid_output"
    outside = run(registry.execute("doc_export", {"path": "plan.md", "output": str(tmp_path / "elsewhere.docx")}))
    assert "ToolApprovalRequired" in outside["error"]
    bad_format = run(registry.execute("doc_export", {"path": "plan.md", "format": "odt"}))
    assert bad_format["error"]


@needs_docx
def test_pdf_copy_pins_an_installed_cjk_font_on_macos(tmp_path, monkeypatch):
    from docx import Document
    from docx.enum.style import WD_STYLE_TYPE

    font_file = tmp_path / "cjk.ttc"
    font_file.write_bytes(b"font")
    monkeypatch.setattr(documents_export.sys, "platform", "darwin")
    monkeypatch.setattr(documents_export, "_MAC_CJK_FONTS", (("Test CJK", str(font_file)),))
    chinese, english = tmp_path / "zh.docx", tmp_path / "en.docx"
    for path, text in ((chinese, "中文段落"), (english, "English only")):
        document = Document()
        document.styles.add_style("Code Text", WD_STYLE_TYPE.CHARACTER).font.name = "Consolas"
        document.add_paragraph(text)
        document.save(str(path))
    # A template may leave the document defaults without fonts.
    with zipfile.ZipFile(chinese) as archive:
        entries = [(info, archive.read(info.filename)) for info in archive.infolist()]
    with zipfile.ZipFile(chinese, "w") as archive:
        for info, data in entries:
            if info.filename == "word/styles.xml":
                data = re.sub(r"(<w:rPrDefault>\s*<w:rPr>)\s*<w:rFonts[^>]*/>", r"\1", data.decode("utf-8")).encode("utf-8")
            archive.writestr(info, data)
    documents_export._prefer_cjk_font(chinese)
    documents_export._prefer_cjk_font(english)

    def fonts(element):
        found = element.find(f"{W}rPr/{W}rFonts")
        return {key.removeprefix(W): value for key, value in found.attrib.items()}

    root = ET.fromstring(zipfile.ZipFile(chinese).read("word/styles.xml"))
    styles = {item.get(f"{W}styleId"): item for item in root.iter(f"{W}style")}
    defaults = fonts(root.find(f"{W}docDefaults/{W}rPrDefault"))
    heading = fonts(styles["Heading1"])
    code = fonts(styles["CodeText"])
    assert defaults == {"ascii": "Test CJK", "hAnsi": "Test CJK", "eastAsia": "Test CJK"}
    assert heading["ascii"] == heading["hAnsi"] == heading["eastAsia"] == "Test CJK"
    assert not {"asciiTheme", "hAnsiTheme", "eastAsiaTheme"} & heading.keys()
    assert code["ascii"] == "Consolas" and code["eastAsia"] == "Test CJK"
    assert "eastAsiaTheme" in zipfile.ZipFile(english).read("word/styles.xml").decode("utf-8")
    assert Document(str(chinese)).paragraphs[0].text == "中文段落"


@pytest.mark.skipif(os.name == "nt", reason="symlinks need extra privileges on Windows")
def test_system_fonts_are_linked_into_the_libreoffice_profile_on_macos(tmp_path, monkeypatch):
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    monkeypatch.setattr(documents_export, "_MAC_FONT_DIRS", (str(fonts), str(tmp_path / "missing")))
    monkeypatch.setattr(documents_export.sys, "platform", "linux")
    documents_export._link_system_fonts(tmp_path / "linux-profile")
    assert not (tmp_path / "linux-profile").exists()
    monkeypatch.setattr(documents_export.sys, "platform", "darwin")
    documents_export._link_system_fonts(tmp_path / "profile")
    linked = list((tmp_path / "profile" / "user" / "fonts").iterdir())
    assert [item.resolve() for item in linked] == [fonts.resolve()]


def test_office_fonts_the_mac_lacks_get_stand_ins_in_the_libreoffice_profile(tmp_path, monkeypatch):
    fonts = tmp_path / "fonts"
    fonts.mkdir()
    (fonts / "consola.ttf").write_bytes(b"font")
    monkeypatch.setattr(documents_export, "_MAC_FONT_DIRS", (str(fonts), str(tmp_path / "missing")))
    monkeypatch.setattr(documents_export.sys, "platform", "linux")
    documents_export._replace_missing_fonts(tmp_path / "linux-profile")
    assert not (tmp_path / "linux-profile").exists()
    monkeypatch.setattr(documents_export.sys, "platform", "darwin")
    documents_export._replace_missing_fonts(tmp_path / "profile")
    name = "{http://openoffice.org/2001/registry}name"
    root = ET.parse(tmp_path / "profile" / "user" / "registrymodifications.xcu").getroot()
    switch = root.find("item/prop")
    assert (switch.get(name), switch.findtext("value")) == ("Replacement", "true")
    pairs = {}
    for node in root.iter("node"):
        values = {prop.get(name): prop.findtext("value") for prop in node.iter("prop")}
        assert (values["Always"], values["OnScreenOnly"]) == ("true", "false")
        pairs[values["ReplaceFont"]] = values["SubstituteFont"]
    # Consolas is installed here, so it keeps its own font.
    assert pairs == {"Aptos": "Helvetica Neue", "Aptos Display": "Helvetica Neue"}


@needs_docx
@pytest.mark.skipif(sys.platform != "darwin" or documents_export.find_soffice() is None, reason="macOS LibreOffice check")
def test_chinese_pdf_uses_one_cjk_font_and_a_monospace_code_font(tmp_path, monkeypatch):
    pypdf = pytest.importorskip("pypdf")
    monkeypatch.setattr(documents_export, "find_pandoc", lambda: None)
    output = tmp_path / "zh.pdf"
    export_document(
        "# 手势识别评测\n\n侧对时规则下降 *12* 个点，见 `eval.py`。\n",
        base_dir=tmp_path, output=output, fmt="pdf", resolve_image=inside(tmp_path),
    )
    runs: list[tuple[str, str]] = []

    def visit(text, matrix, text_matrix, font, size):
        if text.strip() and font is not None:
            runs.append((str(font.get("/BaseFont")), text.strip()))

    for page in pypdf.PdfReader(str(output)).pages:
        page.extract_text(visitor_text=visit)
    code = [font for font, text in runs if "eval" in text]
    assert code and all("Menlo" in font or "Consolas" in font for font in code), runs
    cjk = ("Hiragino", "STHeiti", "Songti", "ArialUnicode")
    assert all(any(name in font for name in cjk) for font, text in runs if "eval" not in text), runs
