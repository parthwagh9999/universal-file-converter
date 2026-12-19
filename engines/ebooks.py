"""Ebook and comic book inspection & conversion engine.

Pure-Python offline support for:
EPUB (EPUB2/EPUB3), FB2, FB3, CBZ, CBT, CBC,
plus CBR extraction via 7z/Calibre and MOBI, AZW, AZW3, CHM via Calibre `ebook-convert`.
Uses `security.archive_safe` and `security.dangerous_files` for safe parsing.
"""

from __future__ import annotations

import base64
import html
import io
import os
import re
import tarfile
import threading
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from xml.etree import ElementTree as ET

import ebooklib
import pymupdf
from bs4 import BeautifulSoup
from ebooklib import epub
from PIL import Image

from core.models import (
    ConversionOptions,
    DangerousContentFlag,
    FileInspection,
    FormatCategory,
)
from engines.documents import (
    DocBlock,
    DocRun,
    DocumentModel,
    read_docx,
    read_html,
    read_md,
    read_odt,
    read_txt,
    write_docx,
    write_md,
    write_odt,
    write_rtf,
    write_txt,
)
from engines.pdf_ops import html_to_pdf
from security.archive_safe import inspect_archive, safe_extract_archive
from security.dangerous_files import inspect_dangerous_file, parse_xml_safely
from security.subprocess_safe import run_safe
from security.validation import sanitize_filename, validate_input_file, validate_output_path

ProgressCallback = Callable[[float, str], None]

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}


class EbookEngineError(RuntimeError):
    """Raised when ebook or comic conversion fails."""


@dataclass
class EbookChapter:
    title: str
    html_body: str
    blocks: list[DocBlock] = field(default_factory=list)


@dataclass
class EbookImage:
    item_id: str
    filename: str
    media_type: str
    data: bytes


@dataclass
class EbookModel:
    title: str = ""
    author: str = ""
    language: str = "en"
    subject: str = ""
    description: str = ""
    identifier: str = ""
    chapters: list[EbookChapter] = field(default_factory=list)
    images: list[EbookImage] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _nat_sort_key(name: str) -> list[Any]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", name)]


def inspect_ebook_file(
    path: Path,
    base_inspection: FileInspection | None = None,
) -> FileInspection:
    """Inspect ebook/comic file metadata, chapters/pages, and archive safety."""
    validated = validate_input_file(path, allow_symlinks=False)
    ext = validated.suffix.lower().lstrip(".")
    danger_report = inspect_dangerous_file(validated, raise_on_dangerous=False)

    info = base_inspection or FileInspection(
        path=validated,
        filename=validated.name,
        declared_extension=ext,
        detected_extension=ext,
        detected_format_name=ext.upper(),
        category=FormatCategory.EBOOK,
        file_size_bytes=validated.stat().st_size,
    )
    info.dangerous_flags = [
        DangerousContentFlag(
            category=f.category,
            severity=f.severity.value,
            description=f.description,
            details={"title": f.title, "location": f.location},
        )
        for f in danger_report.findings
    ]

    try:
        if ext in {"epub", "epub3"}:
            inspect_archive(validated, raise_on_violation=True)
            book = epub.read_epub(str(validated))
            titles = book.get_metadata("DC", "title")
            creators = book.get_metadata("DC", "creator")
            langs = book.get_metadata("DC", "language")
            if titles:
                info.metadata["title"] = titles[0][0]
            if creators:
                info.metadata["author"] = creators[0][0]
            if langs:
                info.metadata["language"] = langs[0][0]
            docs = list(book.get_items_of_type(ebooklib.ITEM_DOCUMENT))
            info.page_count = len(docs)
        elif ext == "fb2":
            root = parse_xml_safely(validated.read_bytes())
            for el in root.iter():
                lt = _local_tag(el.tag)
                if lt == "book-title" and el.text:
                    info.metadata["title"] = el.text.strip()
                elif lt == "first-name" and el.text and "author" not in info.metadata:
                    info.metadata["author"] = el.text.strip()
                elif lt == "lang" and el.text:
                    info.metadata["language"] = el.text.strip()
            info.page_count = sum(1 for el in root.iter() if _local_tag(el.tag) == "section")
        elif ext == "fb3":
            arep = inspect_archive(validated, raise_on_violation=True)
            info.archive_entries = arep.entry_count
            with zipfile.ZipFile(validated, "r") as zf:
                for n in zf.namelist():
                    if n.lower().endswith("description.xml"):
                        droot = parse_xml_safely(zf.read(n))
                        for el in droot.iter():
                            if _local_tag(el.tag) == "main" and el.text:
                                info.metadata["title"] = el.text.strip()
        elif ext in {"cbz", "cbt", "cbc"}:
            arep = inspect_archive(validated, raise_on_violation=True)
            info.archive_entries = arep.entry_count
            if ext == "cbz":
                with zipfile.ZipFile(validated, "r") as zf:
                    info.page_count = sum(1 for n in zf.namelist() if Path(n).suffix.lower() in _IMAGE_EXTS)
            elif ext == "cbt":
                with tarfile.open(validated, "r:*") as tf:
                    info.page_count = sum(
                        1 for m in tf.getmembers() if m.isfile() and Path(m.name).suffix.lower() in _IMAGE_EXTS
                    )
    except Exception as exc:
        info.warnings.append(f"Partial ebook inspection: {exc}")

    return info


def _html_fragment_to_blocks(fragment: str) -> list[DocBlock]:
    cleaned = re.sub(r"^\s*<\?xml[^>]*\?>\s*", "", fragment, flags=re.IGNORECASE)
    soup = BeautifulSoup(cleaned, "lxml")
    body = soup.body or soup
    blocks: list[DocBlock] = []
    for el in body.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "pre"], recursive=True):
        txt = el.get_text(" ", strip=True)
        if not txt:
            continue
        tag = (el.name or "").lower()
        if tag.startswith("h"):
            blocks.append(DocBlock(kind="heading", level=int(tag[1]), runs=[DocRun(text=txt)]))
        elif tag == "li":
            blocks.append(DocBlock(kind="list_item", runs=[DocRun(text=txt)]))
        elif tag == "pre":
            blocks.append(DocBlock(kind="code", runs=[DocRun(text=el.get_text(), code=True)]))
        else:
            blocks.append(DocBlock(kind="paragraph", runs=[DocRun(text=txt)]))
    return blocks


def read_epub(source_path: Path) -> EbookModel:
    inspect_archive(source_path, raise_on_violation=True)
    book = epub.read_epub(str(source_path))
    model = EbookModel(
        title=(book.get_metadata("DC", "title") or [[source_path.stem]])[0][0],
        author=(book.get_metadata("DC", "creator") or [[""]])[0][0],
        language=(book.get_metadata("DC", "language") or [["en"]])[0][0],
        description=(book.get_metadata("DC", "description") or [[""]])[0][0],
        identifier=(book.get_metadata("DC", "identifier") or [[str(uuid.uuid4())]])[0][0],
    )

    for idx, item in enumerate(book.get_items_of_type(ebooklib.ITEM_DOCUMENT), start=1):
        raw_html = item.get_content().decode("utf-8", errors="replace")
        cleaned_html = re.sub(r"^\s*<\?xml[^>]*\?>\s*", "", raw_html, flags=re.IGNORECASE)
        soup = BeautifulSoup(cleaned_html, "lxml")
        body = soup.body or soup
        inner_html = "".join(str(ch) for ch in body.children)
        h1 = body.find(["h1", "h2", "title"])
        ch_title = h1.get_text(" ", strip=True) if h1 else f"Chapter {idx}"
        blocks = _html_fragment_to_blocks(inner_html)
        if blocks or inner_html.strip():
            model.chapters.append(EbookChapter(title=ch_title, html_body=inner_html, blocks=blocks))

    for img in book.get_items_of_type(ebooklib.ITEM_IMAGE):
        model.images.append(
            EbookImage(
                item_id=img.get_id() or f"img_{len(model.images) + 1}",
                filename=Path(img.get_name()).name,
                media_type=img.media_type or "image/png",
                data=img.get_content(),
            )
        )
    return model


def read_fb2(source_path: Path) -> EbookModel:
    root = parse_xml_safely(source_path.read_bytes())
    model = EbookModel(title=source_path.stem)

    for el in root.iter():
        lt = _local_tag(el.tag)
        if lt == "book-title" and el.text:
            model.title = el.text.strip()
        elif lt == "author":
            parts = [
                (ch.text or "").strip()
                for ch in el
                if _local_tag(ch.tag) in {"first-name", "middle-name", "last-name"} and ch.text
            ]
            if parts and not model.author:
                model.author = " ".join(parts)
        elif lt == "lang" and el.text:
            model.language = el.text.strip()
        elif lt == "annotation":
            model.description = "".join(el.itertext()).strip()
        elif lt == "binary":
            bid = el.attrib.get("id", f"img_{len(model.images) + 1}")
            ctype = el.attrib.get("content-type", "image/png")
            if el.text:
                try:
                    raw = base64.b64decode(el.text.strip())
                    model.images.append(EbookImage(item_id=bid, filename=bid, media_type=ctype, data=raw))
                except Exception:
                    pass

    for body in root:
        if _local_tag(body.tag) != "body":
            continue
        sections = [ch for ch in body if _local_tag(ch.tag) == "section"]
        if not sections:
            sections = [body]
        for idx, sec in enumerate(sections, start=1):
            ch_title = f"Section {idx}"
            blocks: list[DocBlock] = []
            html_parts: list[str] = []
            for ch in sec.iter():
                lt = _local_tag(ch.tag)
                if lt == "title":
                    t = "".join(ch.itertext()).strip()
                    if t:
                        ch_title = t
                        blocks.append(DocBlock(kind="heading", level=1, runs=[DocRun(text=t)]))
                        html_parts.append(f"<h1>{html.escape(t)}</h1>")
                elif lt == "subtitle":
                    t = "".join(ch.itertext()).strip()
                    if t:
                        blocks.append(DocBlock(kind="heading", level=2, runs=[DocRun(text=t)]))
                        html_parts.append(f"<h2>{html.escape(t)}</h2>")
                elif lt == "p":
                    t = "".join(ch.itertext()).strip()
                    if t:
                        blocks.append(DocBlock(kind="paragraph", runs=[DocRun(text=t)]))
                        html_parts.append(f"<p>{html.escape(t)}</p>")
            if blocks:
                model.chapters.append(
                    EbookChapter(title=ch_title, html_body="\n".join(html_parts), blocks=blocks)
                )
    return model


def read_fb3(source_path: Path) -> EbookModel:
    inspect_archive(source_path, raise_on_violation=True)
    model = EbookModel(title=source_path.stem)
    with zipfile.ZipFile(source_path, "r") as zf:
        names = {n.lower(): n for n in zf.namelist()}
        desc_name = next((orig for low, orig in names.items() if low.endswith("description.xml")), None)
        if desc_name:
            droot = parse_xml_safely(zf.read(desc_name))
            for el in droot.iter():
                lt = _local_tag(el.tag)
                if lt == "main" and el.text and not model.title:
                    model.title = el.text.strip()
                elif lt == "lang" and el.text:
                    model.language = el.text.strip()
        body_name = next((orig for low, orig in names.items() if low.endswith("body.xml")), None)
        if body_name:
            broot = parse_xml_safely(zf.read(body_name))
            sections = [el for el in broot.iter() if _local_tag(el.tag) == "section"]
            if not sections:
                sections = [broot]
            for idx, sec in enumerate(sections, start=1):
                ch_title = f"Chapter {idx}"
                blocks: list[DocBlock] = []
                html_parts: list[str] = []
                for ch in sec:
                    lt = _local_tag(ch.tag)
                    txt = "".join(ch.itertext()).strip()
                    if not txt:
                        continue
                    if lt == "title":
                        ch_title = txt
                        blocks.append(DocBlock(kind="heading", level=1, runs=[DocRun(text=txt)]))
                        html_parts.append(f"<h1>{html.escape(txt)}</h1>")
                    elif lt == "p":
                        blocks.append(DocBlock(kind="paragraph", runs=[DocRun(text=txt)]))
                        html_parts.append(f"<p>{html.escape(txt)}</p>")
                if blocks:
                    model.chapters.append(
                        EbookChapter(title=ch_title, html_body="\n".join(html_parts), blocks=blocks)
                    )
    return model


def write_epub(model: EbookModel, target_path: Path, options: ConversionOptions) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    book = epub.EpubBook()
    book.set_identifier(model.identifier or str(uuid.uuid4()))
    book.set_title(model.title or target_path.stem)
    book.set_language(model.language or "en")
    if options.preserve_metadata and model.author:
        book.add_author(model.author)
    if options.preserve_metadata and model.description:
        book.add_metadata("DC", "description", model.description)

    css = epub.EpubItem(
        uid="style_default",
        file_name="style/default.css",
        media_type="text/css",
        content=b"body{font-family:Georgia,serif;line-height:1.5;margin:1em;}h1,h2{font-family:sans-serif;}img{max-width:100%;height:auto;}",
    )
    book.add_item(css)

    for img in model.images:
        eimg = epub.EpubImage(
            uid=img.item_id,
            file_name=f"images/{sanitize_filename(img.filename)}",
            media_type=img.media_type,
            content=img.data,
        )
        book.add_item(eimg)

    epub_chapters: list[epub.EpubHtml] = []
    chapters = model.chapters or [EbookChapter(title=model.title or "Content", html_body="<p>(Empty)</p>")]
    for idx, ch in enumerate(chapters, start=1):
        c = epub.EpubHtml(title=ch.title or f"Chapter {idx}", file_name=f"chap_{idx:03d}.xhtml", lang=model.language or "en")
        c.content = (
            f"<html><head><title>{html.escape(ch.title)}</title></head>"
            f"<body>{ch.html_body}</body></html>"
        ).encode("utf-8")
        c.add_item(css)
        book.add_item(c)
        epub_chapters.append(c)

    book.toc = tuple(epub_chapters)
    book.add_item(epub.EpubNcx())
    book.add_item(epub.EpubNav())
    book.spine = ["nav", *epub_chapters]
    epub.write_epub(str(target_path), book, {})


def write_fb2(model: EbookModel, target_path: Path, options: ConversionOptions) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    ns = "http://www.gribuser.ru/xml/fictionbook/2.0"
    xlink = "http://www.w3.org/1999/xlink"
    ET.register_namespace("", ns)
    ET.register_namespace("l", xlink)

    root = ET.Element(f"{{{ns}}}FictionBook")
    desc = ET.SubElement(root, f"{{{ns}}}description")
    tinfo = ET.SubElement(desc, f"{{{ns}}}title-info")
    auth = ET.SubElement(tinfo, f"{{{ns}}}author")
    name_parts = (model.author or "Unknown").split()
    fn = ET.SubElement(auth, f"{{{ns}}}first-name")
    fn.text = name_parts[0]
    if len(name_parts) > 1:
        ln = ET.SubElement(auth, f"{{{ns}}}last-name")
        ln.text = " ".join(name_parts[1:])
    bt = ET.SubElement(tinfo, f"{{{ns}}}book-title")
    bt.text = model.title or target_path.stem
    lg = ET.SubElement(tinfo, f"{{{ns}}}lang")
    lg.text = model.language or "en"

    body = ET.SubElement(root, f"{{{ns}}}body")
    for ch in model.chapters or [EbookChapter(title=model.title or "Chapter 1", html_body="")]:
        sec = ET.SubElement(body, f"{{{ns}}}section")
        tel = ET.SubElement(sec, f"{{{ns}}}title")
        tp = ET.SubElement(tel, f"{{{ns}}}p")
        tp.text = ch.title
        for blk in ch.blocks:
            if blk.kind == "heading":
                sub = ET.SubElement(sec, f"{{{ns}}}subtitle")
                sub.text = "".join(r.text for r in blk.runs)
            else:
                txt = "".join(r.text for r in blk.runs).strip()
                if txt:
                    p = ET.SubElement(sec, f"{{{ns}}}p")
                    p.text = txt

    for img in model.images:
        b = ET.SubElement(
            root,
            f"{{{ns}}}binary",
            attrib={"id": sanitize_filename(img.filename), "content-type": img.media_type},
        )
        b.text = base64.b64encode(img.data).decode("ascii")

    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    tree.write(str(target_path), encoding="utf-8", xml_declaration=True)


def write_fb3(model: EbookModel, target_path: Path) -> None:
    """Write FictionBook 3.0 (.fb3) OPC ZIP container."""
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)

    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        '  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        '  <Default Extension="xml" ContentType="application/xml"/>\n'
        '  <Override PartName="/fb3/description.xml" ContentType="application/fb3-description+xml"/>\n'
        '  <Override PartName="/fb3/body.xml" ContentType="application/fb3-body+xml"/>\n'
        "</Types>\n"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        '  <Relationship Id="rId1" Type="http://www.fictionbook.org/index.php/fb3/description" Target="fb3/description.xml"/>\n'
        '  <Relationship Id="rId2" Type="http://www.fictionbook.org/index.php/fb3/body" Target="fb3/body.xml"/>\n'
        "</Relationships>\n"
    )
    desc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<fb3-description xmlns="http://www.fictionbook.org/schemas/fb3/description">\n'
        f"  <title><main>{html.escape(model.title or target_path.stem)}</main></title>\n"
        f"  <lang>{html.escape(model.language or 'en')}</lang>\n"
        "</fb3-description>\n"
    )
    body_root = ET.Element("fb3-body", attrib={"xmlns": "http://www.fictionbook.org/schemas/fb3/body"})
    for ch in model.chapters or [EbookChapter(title=model.title or "Chapter 1", html_body="")]:
        sec = ET.SubElement(body_root, "section")
        t = ET.SubElement(sec, "title")
        tp = ET.SubElement(t, "p")
        tp.text = ch.title
        for blk in ch.blocks:
            txt = "".join(r.text for r in blk.runs).strip()
            if txt and blk.kind != "heading":
                p = ET.SubElement(sec, "p")
                p.text = txt
    body_bytes = ET.tostring(body_root, encoding="utf-8", xml_declaration=True)

    with zipfile.ZipFile(target_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct_xml)
        zf.writestr("_rels/.rels", rels_xml)
        zf.writestr("fb3/description.xml", desc_xml)
        zf.writestr("fb3/body.xml", body_bytes)


def _document_model_to_ebook(doc: DocumentModel, fallback_title: str) -> EbookModel:
    eb = EbookModel(
        title=doc.title or fallback_title,
        author=doc.author,
        subject=doc.subject,
        warnings=list(doc.source_warnings),
    )

    cur_title = eb.title or "Chapter 1"
    cur_blocks: list[DocBlock] = []

    def _flush() -> None:
        if cur_blocks:
            parts: list[str] = []
            for blk in cur_blocks:
                txt = html.escape("".join(r.text for r in blk.runs))
                if blk.kind == "heading":
                    parts.append(f"<h{blk.level}>{txt}</h{blk.level}>")
                elif blk.kind == "code":
                    parts.append(f"<pre><code>{txt}</code></pre>")
                elif blk.kind == "list_item":
                    parts.append(f"<p>• {txt}</p>")
                elif blk.kind == "table" and blk.rows:
                    rows_h = "".join(
                        "<tr>" + "".join(f"<td>{html.escape(c)}</td>" for c in row) + "</tr>"
                        for row in blk.rows
                    )
                    parts.append(f"<table>{rows_h}</table>")
                elif txt.strip():
                    parts.append(f"<p>{txt}</p>")
            eb.chapters.append(
                EbookChapter(title=cur_title, html_body="\n".join(parts), blocks=list(cur_blocks))
            )
            cur_blocks.clear()

    for blk in doc.blocks:
        if blk.kind == "heading" and blk.level == 1 and cur_blocks:
            _flush()
            cur_title = "".join(r.text for r in blk.runs).strip() or f"Chapter {len(eb.chapters) + 1}"
        cur_blocks.append(blk)
    _flush()
    return eb


def _ebook_to_document_model(eb: EbookModel) -> DocumentModel:
    doc = DocumentModel(
        title=eb.title,
        author=eb.author,
        subject=eb.subject,
        source_warnings=list(eb.warnings),
    )
    for ch in eb.chapters:
        if ch.blocks:
            if ch.blocks[0].kind != "heading":
                doc.blocks.append(DocBlock(kind="heading", level=1, runs=[DocRun(text=ch.title)]))
            doc.blocks.extend(ch.blocks)
        elif ch.html_body:
            doc.blocks.append(DocBlock(kind="heading", level=1, runs=[DocRun(text=ch.title)]))
            doc.blocks.extend(_html_fragment_to_blocks(ch.html_body))
    return doc


def _extract_comic_images(
    source_path: Path,
    src_ext: str,
    work_dir: Path,
    *,
    seven_zip_exe: Path | None = None,
    cancel_event: threading.Event | None = None,
) -> list[Path]:
    """Safely extract ordered page images from CBZ, CBT, CBC, or CBR inside work_dir."""
    extract_dir = work_dir / f"comic_{source_path.stem}"
    extract_dir.mkdir(parents=True, exist_ok=True)

    if src_ext in {"cbz", "cbt"}:
        safe_extract_archive(source_path, extract_dir)
    elif src_ext == "cbc":
        safe_extract_archive(source_path, extract_dir)
        # Extract any nested CBZ/CBT files inside CBC
        nested_archives = sorted(
            [p for p in extract_dir.rglob("*") if p.is_file() and p.suffix.lower() in {".cbz", ".cbt"}],
            key=lambda p: _nat_sort_key(p.name),
        )
        for idx, na in enumerate(nested_archives):
            sub_dir = extract_dir / f"_vol_{idx:03d}"
            safe_extract_archive(na, sub_dir)
    elif src_ext == "cbr":
        if seven_zip_exe is None:
            raise EbookEngineError("Extracting .cbr (RAR) requires 7-Zip (`7z`) or Calibre.")
        args = [str(seven_zip_exe), "x", "-y", f"-o{extract_dir}", str(source_path)]
        run_safe(args, cwd=work_dir, timeout_seconds=180, cancel_event=cancel_event, check=True)
    else:
        raise EbookEngineError(f"Unsupported comic archive format: .{src_ext}")

    images = sorted(
        [p for p in extract_dir.rglob("*") if p.is_file() and p.suffix.lower() in _IMAGE_EXTS],
        key=lambda p: _nat_sort_key(str(p.relative_to(extract_dir))),
    )
    if not images:
        raise EbookEngineError(f"No valid page images found in comic archive '{source_path.name}'.")
    return images


def _write_comic_from_images(
    images: list[Path],
    target_path: Path,
    dst_ext: str,
    title: str,
    work_dir: Path,
    options: ConversionOptions,
) -> None:
    validate_output_path(target_path, allow_symlinks=False)
    target_path.parent.mkdir(parents=True, exist_ok=True)

    if dst_ext == "cbz":
        with zipfile.ZipFile(target_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for idx, img in enumerate(images, start=1):
                zf.write(img, arcname=f"page_{idx:04d}{img.suffix.lower()}")
    elif dst_ext == "cbt":
        with tarfile.open(target_path, "w") as tf:
            for idx, img in enumerate(images, start=1):
                tf.add(img, arcname=f"page_{idx:04d}{img.suffix.lower()}")
    elif dst_ext == "cbc":
        inner_cbz = work_dir / f"{sanitize_filename(title or 'volume')}.cbz"
        with zipfile.ZipFile(inner_cbz, "w", zipfile.ZIP_DEFLATED) as zf:
            for idx, img in enumerate(images, start=1):
                zf.write(img, arcname=f"page_{idx:04d}{img.suffix.lower()}")
        with zipfile.ZipFile(target_path, "w", zipfile.ZIP_DEFLATED) as cbc_zf:
            cbc_zf.write(inner_cbz, arcname=inner_cbz.name)
            cbc_zf.writestr("comics.txt", f"{inner_cbz.name}\n")
    elif dst_ext == "pdf":
        doc = pymupdf.open()
        for img_path in images:
            with Image.open(img_path) as im:
                w, h = im.size
            page = doc.new_page(width=float(w), height=float(h))
            page.insert_image(pymupdf.Rect(0, 0, float(w), float(h)), filename=str(img_path))
        if options.preserve_metadata and title:
            doc.set_metadata({"title": title})
        doc.save(str(target_path), garbage=2, deflate=True)
        doc.close()
    elif dst_ext in {"epub", "epub3"}:
        eb_imgs: list[EbookImage] = []
        chapters: list[EbookChapter] = []
        for idx, img_path in enumerate(images, start=1):
            fname = f"page_{idx:04d}{img_path.suffix.lower()}"
            ext_clean = img_path.suffix.lower().lstrip(".").replace("jpg", "jpeg")
            eb_imgs.append(
                EbookImage(
                    item_id=f"img_{idx}",
                    filename=fname,
                    media_type=f"image/{ext_clean}",
                    data=img_path.read_bytes(),
                )
            )
            chapters.append(
                EbookChapter(
                    title=f"Page {idx}",
                    html_body=f'<div><img src="images/{fname}" alt="Page {idx}" /></div>',
                )
            )
        eb = EbookModel(title=title or target_path.stem, chapters=chapters, images=eb_imgs)
        write_epub(eb, target_path, options)
    elif dst_ext in {"html", "htm"}:
        imgs_html: list[str] = []
        for idx, img_path in enumerate(images, start=1):
            ext_clean = img_path.suffix.lower().lstrip(".").replace("jpg", "jpeg")
            b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
            imgs_html.append(f'<figure><img src="data:image/{ext_clean};base64,{b64}" alt="Page {idx}" /></figure>')
        html_str = (
            f"<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>{html.escape(title or 'Comic')}</title>"
            "<style>body{background:#111;margin:0;padding:16px;text-align:center;}img{max-width:100%;margin-bottom:16px;}</style>"
            f"</head><body>{''.join(imgs_html)}</body></html>\n"
        )
        target_path.write_text(html_str, encoding="utf-8")
    else:
        raise EbookEngineError(f"Unsupported comic target format: .{dst_ext}")


def convert_ebook_or_comic(
    source_path: Path,
    target_path: Path,
    source_ext: str,
    target_ext: str,
    options: ConversionOptions,
    work_dir: Path,
    *,
    calibre_exe: Path | None = None,
    seven_zip_exe: Path | None = None,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Convert ebooks (EPUB/FB2/FB3/MOBI/AZW/AZW3/CHM) and comics (CBZ/CBR/CBT/CBC)."""
    validate_input_file(source_path, allow_symlinks=False)
    validate_output_path(target_path, allow_symlinks=False)
    src = source_ext.lower().lstrip(".")
    dst = target_ext.lower().lstrip(".")

    if progress_cb:
        progress_cb(15.0, f"Reading .{src}")

    # Calibre-required proprietary formats
    if src in {"mobi", "azw", "azw3", "chm"} or dst in {"mobi", "azw3"}:
        if calibre_exe is None:
            raise EbookEngineError(f"Converting .{src} -> .{dst} requires Calibre (`ebook-convert`).")
        target_path.parent.mkdir(parents=True, exist_ok=True)
        run_safe(
            [str(calibre_exe), str(source_path), str(target_path)],
            cwd=work_dir,
            timeout_seconds=options.timeout_seconds,
            cancel_event=cancel_event,
            check=True,
        )
        if progress_cb:
            progress_cb(100.0, "Calibre conversion complete")
        return [], {"engine": "calibre"}

    # Comic archive routes
    if src in {"cbz", "cbr", "cbt", "cbc"}:
        images = _extract_comic_images(
            source_path, src, work_dir, seven_zip_exe=seven_zip_exe, cancel_event=cancel_event
        )
        if progress_cb:
            progress_cb(65.0, f"Packaging {len(images)} comic pages to .{dst}")
        _write_comic_from_images(images, target_path, dst, source_path.stem, work_dir, options)
        if progress_cb:
            progress_cb(100.0, "Comic conversion complete")
        return [], {"engine": "pillow/pymupdf/archive_safe", "pages": len(images)}

    # PDF -> CBZ / CBT / CBC
    if src == "pdf" and dst in {"cbz", "cbt", "cbc"}:
        dpi = options.dpi or 150
        img_dir = work_dir / "pdf_pages"
        img_dir.mkdir(parents=True, exist_ok=True)
        img_paths: list[Path] = []
        with pymupdf.open(str(source_path)) as doc:
            for idx, page in enumerate(doc, start=1):
                if cancel_event and cancel_event.is_set():
                    raise EbookEngineError("Conversion cancelled.")
                pix = page.get_pixmap(dpi=dpi)
                out_img = img_dir / f"page_{idx:04d}.png"
                pix.save(str(out_img))
                img_paths.append(out_img)
        _write_comic_from_images(img_paths, target_path, dst, source_path.stem, work_dir, options)
        if progress_cb:
            progress_cb(100.0, "PDF to comic archive complete")
        return ["PDF pages rasterized into comic archive images."], {"engine": "pymupdf", "pages": len(img_paths)}

    # Ebook & Document <-> Ebook conversions
    if src in {"epub", "epub3"}:
        eb = read_epub(source_path)
    elif src == "fb2":
        eb = read_fb2(source_path)
    elif src == "fb3":
        eb = read_fb3(source_path)
    elif src in {"html", "htm", "xhtml"}:
        doc = read_html(source_path, options)
        eb = _document_model_to_ebook(doc, source_path.stem)
    elif src in {"md", "markdown"}:
        doc = read_md(source_path, options)
        eb = _document_model_to_ebook(doc, source_path.stem)
    elif src == "txt":
        doc = read_txt(source_path, options)
        eb = _document_model_to_ebook(doc, source_path.stem)
    elif src in {"docx", "docm", "dotx", "dotm"}:
        doc = read_docx(source_path, work_dir, options)
        eb = _document_model_to_ebook(doc, source_path.stem)
    elif src in {"odt", "ott"}:
        doc = read_odt(source_path, work_dir, options)
        eb = _document_model_to_ebook(doc, source_path.stem)
    elif src == "pdf":
        chapters: list[EbookChapter] = []
        with pymupdf.open(str(source_path)) as pdoc:
            meta = pdoc.metadata or {}
            for idx, page in enumerate(pdoc, start=1):
                txt = page.get_text("text").strip()
                paras = [f"<p>{html.escape(line)}</p>" for line in txt.splitlines() if line.strip()]
                blocks = [DocBlock(kind="paragraph", runs=[DocRun(text=line)]) for line in txt.splitlines() if line.strip()]
                chapters.append(EbookChapter(title=f"Page {idx}", html_body="\n".join(paras), blocks=blocks))
            eb = EbookModel(
                title=meta.get("title") or source_path.stem,
                author=meta.get("author") or "",
                chapters=chapters,
            )
    else:
        raise EbookEngineError(f"Unsupported ebook source format: .{src}")

    if cancel_event and cancel_event.is_set():
        raise EbookEngineError("Conversion cancelled.")

    if progress_cb:
        progress_cb(60.0, f"Writing .{dst} ebook")

    if dst in {"epub", "epub3"}:
        write_epub(eb, target_path, options)
    elif dst == "fb2":
        write_fb2(eb, target_path, options)
    elif dst == "fb3":
        write_fb3(eb, target_path)
    elif dst == "pdf":
        # Render styled HTML chapters to PDF via PyMuPDF Story
        body_parts = [f"<section><h1>{html.escape(c.title)}</h1>{c.html_body}</section>" for c in eb.chapters]
        full_html = (
            "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
            f"<title>{html.escape(eb.title)}</title>"
            "<style>body{font-family:Georgia,serif;line-height:1.5;}h1{page-break-before:auto;}</style>"
            f"</head><body>{''.join(body_parts)}</body></html>"
        )
        toc = [[1, c.title, 1] for c in eb.chapters if c.title]
        meta = {"title": eb.title, "author": eb.author, "subject": eb.subject} if options.preserve_metadata else None
        html_to_pdf(full_html, target_path, metadata=meta, toc=toc or None)
    elif dst in {"html", "htm", "xhtml"}:
        body_parts = [f"<section><h2>{html.escape(c.title)}</h2>{c.html_body}</section>" for c in eb.chapters]
        target_path.parent.mkdir(parents=True, exist_ok=True)
        out = (
            f"<!DOCTYPE html><html><head><meta charset=\"utf-8\"><title>{html.escape(eb.title)}</title></head>"
            f"<body><h1>{html.escape(eb.title)}</h1>{''.join(body_parts)}</body></html>\n"
        )
        target_path.write_text(out, encoding=options.encoding or "utf-8")
    elif dst in {"md", "markdown"}:
        write_md(_ebook_to_document_model(eb), target_path, options)
    elif dst == "txt":
        write_txt(_ebook_to_document_model(eb), target_path, options)
    elif dst == "docx":
        write_docx(_ebook_to_document_model(eb), target_path, work_dir, options)
    elif dst == "odt":
        write_odt(_ebook_to_document_model(eb), target_path, work_dir, options)
    elif dst == "rtf":
        write_rtf(_ebook_to_document_model(eb), target_path, options)
    else:
        raise EbookEngineError(f"Unsupported ebook target format: .{dst}")

    if progress_cb:
        progress_cb(100.0, "Ebook conversion complete")
    return list(eb.warnings), {"engine": "ebooklib/pymupdf", "chapters": len(eb.chapters)}
