"""Isolated document parsers preserving page numbers, heading hierarchy, and precise source locations."""
import csv
from dataclasses import dataclass, field
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any, Optional
import xml.etree.ElementTree as ET
import zipfile

from bs4 import BeautifulSoup
from docx import Document as DocxDocument
import openpyxl
from pptx import Presentation
from pypdf import PdfReader
from striprtf.striprtf import rtf_to_text
import xlrd

from app.modules.knowledge.ingestion.validator import DocumentValidationError


@dataclass
class ParsedSegment:
    text: str
    page_number: Optional[int] = None
    section_title: Optional[str] = None
    section_path: Optional[str] = None
    source_location: Optional[str] = None
    heading_level: Optional[int] = None
    parent_section: Optional[str] = None
    table_columns: list[str] = field(default_factory=list)


def normalize_text(text: str) -> str:
    """Normalize line endings and excessive blank lines while preserving Unicode."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _decode_text_bytes(content: bytes, filename: str) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return content.decode(enc)
        except UnicodeDecodeError:
            continue
    raise DocumentValidationError(f"Unable to decode text content in '{filename}'.")


def _is_ocr_enabled() -> bool:
    return os.getenv("OCR_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}


def _get_tesseract_cmd() -> Optional[str]:
    return os.getenv("TESSERACT_CMD", "").strip() or shutil.which("tesseract") or None


def _ocr_pdf_page_from_doc(doc: Any, page_index: int) -> str:
    """Render a single PyMuPDF page and extract text via Tesseract OCR with timeout and cleanup."""
    tesseract_cmd = _get_tesseract_cmd()
    if not tesseract_cmd:
        return ""
    from PIL import Image
    import pytesseract

    pytesseract.pytesseract.tesseract_cmd = tesseract_cmd
    lang = os.getenv("OCR_LANGUAGE", "eng").strip() or "eng"
    dpi = int(os.getenv("OCR_DPI", "200"))
    timeout_s = int(os.getenv("OCR_TIMEOUT_SECONDS", "30"))

    page = doc[page_index]
    pix = page.get_pixmap(dpi=dpi)
    img = Image.open(io.BytesIO(pix.tobytes("png")))
    try:
        return pytesseract.image_to_string(img, lang=lang, timeout=timeout_s) or ""
    except pytesseract.TesseractError as exc:
        raise DocumentValidationError(
            f"Tesseract OCR failed for language '{lang}': {exc}"
        ) from exc
    except RuntimeError as exc:
        if "timeout" in str(exc).lower():
            raise DocumentValidationError(
                f"Tesseract OCR timed out on page {page_index + 1} after {timeout_s}s."
            ) from exc
        raise DocumentValidationError(f"Tesseract OCR failed on page {page_index + 1}: {exc}") from exc
    finally:
        img.close()
        pix = None


def _ocr_pdf_page(pdf_bytes: bytes, page_index: int) -> str:
    """Convenience wrapper to OCR a single PDF page from raw bytes."""
    if not _is_ocr_enabled() or not _get_tesseract_cmd():
        return ""
    import pymupdf

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    try:
        return _ocr_pdf_page_from_doc(doc, page_index)
    finally:
        doc.close()


def parse_pdf(content: bytes, filename: str) -> list[ParsedSegment]:
    try:
        reader = PdfReader(io.BytesIO(content))
    except Exception as exc:
        raise DocumentValidationError(f"Corrupted or unreadable PDF '{filename}': {exc}") from exc

    if reader.is_encrypted:
        raise DocumentValidationError(f"PDF '{filename}' is encrypted and cannot be read.")

    min_native_chars = int(os.getenv("OCR_MIN_NATIVE_CHARS", "25"))
    max_ocr_pages = int(os.getenv("OCR_MAX_PAGES", "50"))
    ocr_enabled = _is_ocr_enabled()
    ocr_available = ocr_enabled and bool(_get_tesseract_cmd())

    segments: list[ParsedSegment] = []
    pymupdf_doc: Any = None
    ocr_pages_processed = 0

    try:
        for idx, page in enumerate(reader.pages):
            try:
                raw_text = page.extract_text() or ""
            except Exception as exc:
                raise DocumentValidationError(
                    f"Failed to extract text from page {idx + 1} of '{filename}': {exc}"
                ) from exc

            norm = normalize_text(raw_text)
            used_ocr = False

            if len(norm) < min_native_chars and ocr_available and ocr_pages_processed < max_ocr_pages:
                if pymupdf_doc is None:
                    import pymupdf

                    pymupdf_doc = pymupdf.open(stream=content, filetype="pdf")
                ocr_text = normalize_text(_ocr_pdf_page_from_doc(pymupdf_doc, idx))
                ocr_pages_processed += 1
                if len(ocr_text) > len(norm):
                    norm = ocr_text
                    used_ocr = True

            if norm:
                first_line = norm.split("\n", 1)[0].strip()
                heading = first_line[:120] if 3 <= len(first_line) <= 100 else None
                page_num = idx + 1
                suffix = " (OCR)" if used_ocr else ""
                loc = f"Page {page_num}{suffix}, {heading}" if heading else f"Page {page_num}{suffix}"
                segments.append(
                    ParsedSegment(
                        text=norm,
                        page_number=page_num,
                        section_title=heading,
                        section_path=heading,
                        source_location=loc,
                    )
                )
    finally:
        if pymupdf_doc is not None:
            pymupdf_doc.close()

    if not segments:
        if not ocr_enabled:
            hint = "OCR is disabled (OCR_ENABLED=false)"
        elif ocr_available:
            hint = "Tesseract OCR found no readable text"
        else:
            hint = "Tesseract OCR is not available in this environment"
        raise DocumentValidationError(
            f"PDF '{filename}' contains no extractable text (it may be scanned or image-only; {hint})."
        )
    return segments


def parse_docx(content: bytes, filename: str) -> list[ParsedSegment]:
    try:
        doc = DocxDocument(io.BytesIO(content))
    except Exception as exc:
        raise DocumentValidationError(f"Corrupted or unreadable DOCX '{filename}': {exc}") from exc

    segments: list[ParsedSegment] = []
    heading_stack: list[tuple[int, str]] = []
    current_section: Optional[str] = None
    current_level: int = 1
    parent_section: Optional[str] = None
    buffer: list[str] = []
    para_start = 1
    para_count = 0

    def _section_path() -> Optional[str]:
        return " > ".join(t for _, t in heading_stack) if heading_stack else current_section

    def flush(end_para: int) -> None:
        nonlocal buffer
        joined = normalize_text("\n".join(buffer))
        if joined:
            sp = _section_path()
            loc_prefix = sp or "Document body"
            loc = f"{loc_prefix}, paragraphs {para_start}-{end_para}" if end_para > para_start else f"{loc_prefix}, paragraph {para_start}"
            segments.append(
                ParsedSegment(
                    text=joined,
                    page_number=None,
                    section_title=current_section,
                    section_path=sp,
                    source_location=loc,
                    heading_level=current_level,
                    parent_section=parent_section,
                )
            )
        buffer = []

    for para in doc.paragraphs:
        txt = para.text.strip()
        if not txt:
            continue
        para_count += 1
        style_name = (para.style.name if para.style else "") or ""
        if style_name.lower().startswith("heading"):
            flush(para_count - 1)
            para_start = para_count
            m = re.search(r"(\d+)", style_name)
            lvl = int(m.group(1)) if m else 1
            while heading_stack and heading_stack[-1][0] >= lvl:
                heading_stack.pop()
            parent_section = heading_stack[-1][1] if heading_stack else None
            current_section = txt[:150]
            current_level = lvl
            heading_stack.append((lvl, current_section))
            buffer.append(txt)
        else:
            buffer.append(txt)
    flush(para_count)

    for t_idx, table in enumerate(doc.tables, start=1):
        rows_text: list[str] = []
        headers: list[str] = []
        for r_idx, row in enumerate(table.rows):
            cells = [c.text.strip().replace("\n", " ") for c in row.cells]
            if r_idx == 0:
                headers = cells
            elif any(cells):
                if headers and len(headers) == len(cells):
                    pairs = [f"{h or f'Col{i+1}'}: {v}" for i, (h, v) in enumerate(zip(headers, cells)) if v]
                    rows_text.append(f"Row {r_idx}: " + " | ".join(pairs))
                else:
                    rows_text.append(f"Row {r_idx}: " + " | ".join(cells))
        if rows_text:
            sp = _section_path() or f"Table {t_idx}"
            segments.append(
                ParsedSegment(
                    text=normalize_text("\n".join(rows_text)),
                    page_number=None,
                    section_title=current_section or f"Table {t_idx}",
                    section_path=sp,
                    source_location=f"{sp}, table {t_idx} (rows 1-{len(rows_text)})",
                    table_columns=[h for h in headers if h],
                )
            )

    if not segments:
        raise DocumentValidationError(f"DOCX '{filename}' contains no extractable text.")
    return segments


def parse_text_or_markdown(content: bytes, filename: str) -> list[ParsedSegment]:
    raw = _decode_text_bytes(content, filename)
    norm = normalize_text(raw)
    if not norm:
        raise DocumentValidationError(f"Document '{filename}' contains no readable text.")

    heading_re = re.compile(r"^(#{1,6})\s+(.+)$")
    segments: list[ParsedSegment] = []
    heading_stack: list[tuple[int, str]] = []
    current_section: Optional[str] = None
    current_level: int = 1
    parent_section: Optional[str] = None
    buffer: list[str] = []
    start_line = 1

    def _section_path() -> Optional[str]:
        return " > ".join(t for _, t in heading_stack) if heading_stack else current_section

    def flush(end_line: int) -> None:
        nonlocal buffer
        joined = normalize_text("\n".join(buffer))
        if joined:
            sp = _section_path()
            loc_prefix = sp or filename
            loc = f"{loc_prefix} (lines {start_line}-{end_line})"
            segments.append(
                ParsedSegment(
                    text=joined,
                    page_number=None,
                    section_title=current_section,
                    section_path=sp,
                    source_location=loc,
                    heading_level=current_level,
                    parent_section=parent_section,
                )
            )
        buffer = []

    lines = norm.split("\n")
    for line_no, line in enumerate(lines, start=1):
        m = heading_re.match(line.strip())
        if m:
            flush(line_no - 1)
            start_line = line_no
            lvl = len(m.group(1))
            title = m.group(2).strip()[:150]
            while heading_stack and heading_stack[-1][0] >= lvl:
                heading_stack.pop()
            parent_section = heading_stack[-1][1] if heading_stack else None
            current_section = title
            current_level = lvl
            heading_stack.append((lvl, title))
            buffer.append(line.strip())
        else:
            buffer.append(line)
    flush(len(lines))
    return segments


def parse_csv(content: bytes, filename: str) -> list[ParsedSegment]:
    raw = _decode_text_bytes(content, filename)
    reader = csv.reader(io.StringIO(raw))
    rows = [row for row in reader if any(cell.strip() for cell in row)]
    if not rows:
        raise DocumentValidationError(f"CSV '{filename}' is empty.")

    headers = [h.strip() or f"column_{i+1}" for i, h in enumerate(rows[0])]
    if len(rows) == 1:
        return [
            ParsedSegment(
                text=f"CSV Headers: {', '.join(headers)}",
                page_number=None,
                section_title="CSV Headers",
                section_path="CSV Headers",
                source_location=f"Row 1, columns: {', '.join(headers)}",
                table_columns=headers,
            )
        ]

    lines: list[str] = [f"Columns: {', '.join(headers)}"]
    for idx, row in enumerate(rows[1:], start=1):
        pairs = [
            f"{headers[i] if i < len(headers) else f'column_{i+1}'}: {val.strip()}"
            for i, val in enumerate(row)
            if val.strip()
        ]
        if pairs:
            lines.append(f"Row {idx}: " + " | ".join(pairs))

    return [
        ParsedSegment(
            text=normalize_text("\n".join(lines)),
            page_number=None,
            section_title="CSV Data",
            section_path="CSV Data",
            source_location=f"Rows 1-{len(rows) - 1}, columns: {', '.join(headers)}",
            table_columns=headers,
        )
    ]


def _flatten_json(obj: Any, prefix: str = "$") -> list[str]:
    lines: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_path = f"{prefix}.{k}"
            if isinstance(v, (dict, list)):
                lines.extend(_flatten_json(v, key_path))
            else:
                lines.append(f"{key_path}: {v}")
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            item_path = f"{prefix}[{i}]"
            if isinstance(item, (dict, list)):
                lines.extend(_flatten_json(item, item_path))
            else:
                lines.append(f"{item_path}: {item}")
    else:
        lines.append(f"{prefix}: {obj}")
    return lines


def parse_json_doc(content: bytes, filename: str) -> list[ParsedSegment]:
    raw = _decode_text_bytes(content, filename)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DocumentValidationError(f"Invalid JSON in '{filename}': {exc}") from exc

    if parsed is None or parsed == {} or parsed == []:
        raise DocumentValidationError(f"JSON document '{filename}' is empty.")

    if isinstance(parsed, dict):
        segments: list[ParsedSegment] = []
        for top_key, val in parsed.items():
            json_path = f"$.{top_key}"
            flat = _flatten_json(val, json_path)
            text = normalize_text("\n".join(flat))
            if text:
                segments.append(
                    ParsedSegment(
                        text=text,
                        page_number=None,
                        section_title=str(top_key)[:150],
                        section_path=json_path,
                        source_location=json_path,
                    )
                )
        if segments:
            return segments

    flat = _flatten_json(parsed, "$")
    text = normalize_text("\n".join(flat))
    if not text:
        raise DocumentValidationError(f"JSON document '{filename}' contains no readable values.")
    return [
        ParsedSegment(
            text=text,
            page_number=None,
            section_title="JSON Document",
            section_path="$",
            source_location="$",
        )
    ]


def parse_xlsx(content: bytes, filename: str) -> list[ParsedSegment]:
    try:
        wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    except Exception as exc:
        raise DocumentValidationError(f"Corrupted or unreadable XLSX '{filename}': {exc}") from exc

    segments: list[ParsedSegment] = []
    for sheet_name in wb.sheetnames:
        ws = wb[sheet_name]
        rows = [
            [str(cell).strip() if cell is not None else "" for cell in row]
            for row in ws.iter_rows(values_only=True)
        ]
        non_empty = [r for r in rows if any(r)]
        if not non_empty:
            continue
        headers = [h or f"col_{i+1}" for i, h in enumerate(non_empty[0])]
        lines = [f"Worksheet: {sheet_name}", f"Columns: {', '.join(headers)}"]
        for r_idx, row in enumerate(non_empty[1:], start=2):
            pairs = [
                f"{headers[i] if i < len(headers) else f'col_{i+1}'}: {val}"
                for i, val in enumerate(row)
                if val
            ]
            if pairs:
                lines.append(f"Row {r_idx}: " + " | ".join(pairs))
        segments.append(
            ParsedSegment(
                text=normalize_text("\n".join(lines)),
                page_number=None,
                section_title=sheet_name,
                section_path=f"Worksheet: {sheet_name}",
                source_location=f"Worksheet '{sheet_name}', rows 1-{len(non_empty)}",
                table_columns=headers,
            )
        )
    wb.close()
    if not segments:
        raise DocumentValidationError(f"XLSX '{filename}' contains no readable worksheet data.")
    return segments


def parse_xls(content: bytes, filename: str) -> list[ParsedSegment]:
    try:
        wb = xlrd.open_workbook(file_contents=content)
    except Exception as exc:
        raise DocumentValidationError(f"Corrupted or unreadable XLS '{filename}': {exc}") from exc

    segments: list[ParsedSegment] = []
    for sheet in wb.sheets():
        non_empty: list[list[str]] = []
        for r_idx in range(sheet.nrows):
            vals = [str(sheet.cell_value(r_idx, c_idx)).strip() for c_idx in range(sheet.ncols)]
            if any(vals):
                non_empty.append(vals)
        if not non_empty:
            continue
        headers = [h or f"col_{i+1}" for i, h in enumerate(non_empty[0])]
        lines = [f"Worksheet: {sheet.name}", f"Columns: {', '.join(headers)}"]
        for r_idx, row in enumerate(non_empty[1:], start=2):
            pairs = [
                f"{headers[i] if i < len(headers) else f'col_{i+1}'}: {val}"
                for i, val in enumerate(row)
                if val
            ]
            if pairs:
                lines.append(f"Row {r_idx}: " + " | ".join(pairs))
        segments.append(
            ParsedSegment(
                text=normalize_text("\n".join(lines)),
                page_number=None,
                section_title=sheet.name,
                section_path=f"Worksheet: {sheet.name}",
                source_location=f"Worksheet '{sheet.name}', rows 1-{len(non_empty)}",
                table_columns=headers,
            )
        )
    if not segments:
        raise DocumentValidationError(f"XLS '{filename}' contains no readable worksheet data.")
    return segments


def parse_pptx(content: bytes, filename: str) -> list[ParsedSegment]:
    try:
        prs = Presentation(io.BytesIO(content))
    except Exception as exc:
        raise DocumentValidationError(f"Corrupted or unreadable PPTX '{filename}': {exc}") from exc

    segments: list[ParsedSegment] = []
    for s_idx, slide in enumerate(prs.slides, start=1):
        title = ""
        if slide.shapes.title and slide.shapes.title.text:
            title = slide.shapes.title.text.strip()
        texts: list[str] = []
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                t = normalize_text(shape.text_frame.text)
                if t and t != title:
                    texts.append(t)
            if getattr(shape, "has_table", False):
                tbl = shape.table
                headers = [c.text.strip() for c in tbl.rows[0].cells] if len(tbl.rows) > 0 else []
                for r_idx, row in enumerate(tbl.rows):
                    if r_idx == 0:
                        continue
                    cells = [c.text.strip() for c in row.cells]
                    if any(cells):
                        texts.append(f"Table Row {r_idx}: " + " | ".join(cells))
        combined = normalize_text((f"{title}\n" if title else "") + "\n".join(texts))
        if combined:
            label = f"Slide {s_idx}: {title}" if title else f"Slide {s_idx}"
            segments.append(
                ParsedSegment(
                    text=combined,
                    page_number=s_idx,
                    section_title=label,
                    section_path=label,
                    source_location=label,
                )
            )
    if not segments:
        raise DocumentValidationError(f"PPTX '{filename}' contains no extractable slide text.")
    return segments


def parse_html(content: bytes, filename: str) -> list[ParsedSegment]:
    raw = _decode_text_bytes(content, filename)
    soup = BeautifulSoup(raw, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()

    segments: list[ParsedSegment] = []
    current_heading: Optional[str] = None
    buffer: list[str] = []

    def flush() -> None:
        nonlocal buffer
        joined = normalize_text("\n".join(buffer))
        if joined:
            segments.append(
                ParsedSegment(
                    text=joined,
                    page_number=None,
                    section_title=current_heading,
                    section_path=current_heading,
                    source_location=current_heading or filename,
                )
            )
        buffer = []

    for el in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "tr"]):
        txt = el.get_text(" ", strip=True)
        if not txt:
            continue
        if el.name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            flush()
            current_heading = txt[:150]
            buffer.append(txt)
        elif el.name == "li":
            buffer.append(f"- {txt}")
        else:
            buffer.append(txt)
    flush()

    if not segments:
        fallback = normalize_text(soup.get_text("\n", strip=True))
        if not fallback:
            raise DocumentValidationError(f"HTML '{filename}' contains no readable text.")
        return [ParsedSegment(text=fallback, section_title=filename, source_location=filename)]
    return segments


def parse_rtf(content: bytes, filename: str) -> list[ParsedSegment]:
    raw = _decode_text_bytes(content, filename)
    try:
        extracted = rtf_to_text(raw)
    except Exception as exc:
        raise DocumentValidationError(f"Corrupted or unreadable RTF '{filename}': {exc}") from exc
    norm = normalize_text(extracted)
    if not norm:
        raise DocumentValidationError(f"RTF '{filename}' contains no readable text.")
    return [ParsedSegment(text=norm, section_title=filename, source_location=filename)]


def parse_odt(content: bytes, filename: str) -> list[ParsedSegment]:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            xml_bytes = zf.read("content.xml")
        root = ET.fromstring(xml_bytes)
    except Exception as exc:
        raise DocumentValidationError(f"Corrupted or unreadable ODT '{filename}': {exc}") from exc

    segments: list[ParsedSegment] = []
    current_heading: Optional[str] = None
    buffer: list[str] = []

    def flush() -> None:
        nonlocal buffer
        joined = normalize_text("\n".join(buffer))
        if joined:
            segments.append(
                ParsedSegment(
                    text=joined,
                    page_number=None,
                    section_title=current_heading,
                    section_path=current_heading,
                    source_location=current_heading or filename,
                )
            )
        buffer = []

    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        if tag in {"h", "p"}:
            txt = "".join(elem.itertext()).strip()
            if not txt:
                continue
            if tag == "h":
                flush()
                current_heading = txt[:150]
                buffer.append(txt)
            else:
                buffer.append(txt)
    flush()
    if not segments:
        raise DocumentValidationError(f"ODT '{filename}' contains no readable text.")
    return segments


def _parse_legacy_office(content: bytes, filename: str, target_ext: str) -> list[ParsedSegment]:
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise DocumentValidationError(
            f"Legacy '{Path(filename).suffix}' conversion requires LibreOffice (soffice), "
            f"which is not installed in this environment. Please upload '{target_ext}' instead."
        )
    with tempfile.TemporaryDirectory() as tmp_dir:
        src_path = Path(tmp_dir) / Path(filename).name
        src_path.write_bytes(content)
        proc = subprocess.run(
            [soffice, "--headless", "--convert-to", target_ext.lstrip("."), "--outdir", tmp_dir, str(src_path)],
            capture_output=True,
            timeout=30,
        )
        out_path = src_path.with_suffix(target_ext)
        if proc.returncode != 0 or not out_path.exists():
            raise DocumentValidationError(f"Failed to convert legacy '{filename}' via LibreOffice.")
        converted = out_path.read_bytes()
        return parse_docx(converted, filename) if target_ext == ".docx" else parse_pptx(converted, filename)


def parse_document(extension: str, content: bytes, filename: str) -> list[ParsedSegment]:
    """Dispatch to the isolated parser for the validated file extension."""
    ext = extension.lower()
    if ext == ".pdf":
        return parse_pdf(content, filename)
    if ext == ".docx":
        return parse_docx(content, filename)
    if ext == ".doc":
        return _parse_legacy_office(content, filename, ".docx")
    if ext in {".txt", ".md", ".markdown"}:
        return parse_text_or_markdown(content, filename)
    if ext == ".csv":
        return parse_csv(content, filename)
    if ext == ".json":
        return parse_json_doc(content, filename)
    if ext == ".xlsx":
        return parse_xlsx(content, filename)
    if ext == ".xls":
        return parse_xls(content, filename)
    if ext == ".pptx":
        return parse_pptx(content, filename)
    if ext == ".ppt":
        return _parse_legacy_office(content, filename, ".pptx")
    if ext in {".html", ".htm"}:
        return parse_html(content, filename)
    if ext == ".rtf":
        return parse_rtf(content, filename)
    if ext == ".odt":
        return parse_odt(content, filename)
    raise DocumentValidationError(f"No parser implemented for extension '{ext}'.")
