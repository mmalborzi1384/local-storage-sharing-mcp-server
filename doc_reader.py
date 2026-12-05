from __future__ import annotations

import codecs
import html
import posixpath
import re
import shutil
import subprocess
import tempfile
import threading
import xml.etree.ElementTree as ET
import zipfile
from collections import OrderedDict
from html.parser import HTMLParser
from pathlib import Path

FAST_DOCUMENT_EXTS = {
    ".pdf",
    ".docx",
    ".xlsx",
    ".pptx",
    ".odt",
    ".ods",
    ".odp",
    ".rtf",
    ".epub",
}
LEGACY_OFFICE_EXTS = {".doc", ".xls", ".ppt"}
EXTRACTABLE_DOCUMENT_EXTS = FAST_DOCUMENT_EXTS | LEGACY_OFFICE_EXTS

IMAGE_EXTS = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
OFFICE_PAGE_RENDER_EXTS = {".docx", ".pptx", ".odt", ".odp", ".doc", ".ppt", ".rtf"}
EMBEDDED_IMAGE_ARCHIVE_EXTS = {".docx", ".pptx", ".xlsx", ".odt", ".odp", ".ods", ".epub"}

MAX_DIRECT_IMAGE_BYTES = 4 * 1024 * 1024
MAX_VIEW_PAGES_PER_CALL = 5
MAX_VIEW_TOTAL_BYTES = 3_500_000
_MAX_PDF_CACHE_ENTRIES = 4
_MAX_PDF_CACHE_BYTES = 15 * 1024 * 1024

DOCUMENT_FORMAT_LABELS = {
    ".pdf": "PDF",
    ".docx": "Word (.docx)",
    ".doc": "Word 97-2003 (.doc)",
    ".xlsx": "Excel (.xlsx)",
    ".xls": "Excel 97-2003 (.xls)",
    ".pptx": "PowerPoint (.pptx)",
    ".ppt": "PowerPoint 97-2003 (.ppt)",
    ".odt": "OpenDocument Text (.odt)",
    ".ods": "OpenDocument Spreadsheet (.ods)",
    ".odp": "OpenDocument Presentation (.odp)",
    ".rtf": "Rich Text Format (.rtf)",
    ".epub": "EPUB eBook (.epub)",
}

MAX_DOCUMENT_BYTES = 50 * 1024 * 1024
MAX_XML_MEMBER_BYTES = 30 * 1024 * 1024
MAX_SHEET_ROWS = 5000
MAX_SHEET_COLS = 100
_MAX_CACHE_ENTRIES = 16
_MAX_CACHE_CHARS = 2_000_000

_cache_lock = threading.Lock()
_text_cache: OrderedDict[tuple[str, int, int], str] = OrderedDict()
_pdf_bytes_cache: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()

# XML namespaces
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_X_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_OD_TEXT_NS = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
_OD_TABLE_NS = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
_OD_DRAW_NS = "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
_OD_OFFICE_NS = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
_OPF_NS = "http://www.idpf.org/2007/opf"
_CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"


def is_extractable_document(path: Path) -> bool:
    return path.suffix.lower() in EXTRACTABLE_DOCUMENT_EXTS


def is_fast_extractable_document(path: Path) -> bool:
    return path.suffix.lower() in FAST_DOCUMENT_EXTS


def is_image_file(path: Path) -> bool:
    return path.suffix.lower() in IMAGE_EXTS


def is_visually_viewable(path: Path) -> bool:
    return is_image_file(path) or is_extractable_document(path)


def get_document_format(path: Path) -> str | None:
    return DOCUMENT_FORMAT_LABELS.get(path.suffix.lower())


def supported_document_formats_str() -> str:
    return ", ".join(sorted(EXTRACTABLE_DOCUMENT_EXTS))


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _read_zip_member(zf: zipfile.ZipFile, name: str, max_bytes: int = MAX_XML_MEMBER_BYTES) -> bytes:
    info = zf.getinfo(name)
    if info.file_size > max_bytes:
        raise ValueError(f"Archive member '{name}' exceeds safety limit ({max_bytes} bytes).")
    with zf.open(info, "r") as f:
        data = f.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"Archive member '{name}' exceeds safety limit ({max_bytes} bytes).")
    return data


def _parse_zip_xml(zf: zipfile.ZipFile, name: str) -> ET.Element:
    raw = _read_zip_member(zf, name)
    return ET.fromstring(raw)


def _format_table_rows(rows: list[list[str]]) -> str:
    """Format 2D cell rows cleanly as TSV-like pipe-separated or tab-aligned lines."""
    if not rows:
        return ""
    cleaned_rows: list[list[str]] = []
    for row in rows:
        trimmed = [re.sub(r"\s+", " ", (cell or "").strip()) for cell in row]
        while trimmed and trimmed[-1] == "":
            trimmed.pop()
        if any(trimmed):
            cleaned_rows.append(trimmed)
    if not cleaned_rows:
        return ""
    return "\n".join(" | ".join(r) for r in cleaned_rows)


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        if "A" <= ch <= "Z":
            idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return max(0, idx - 1)


def _cell_ref_to_col_index(ref: str) -> int | None:
    m = re.match(r"^([A-Za-z]+)\d+$", (ref or "").strip())
    if not m:
        return None
    return _col_letters_to_index(m.group(1))


# ---------------------------------------------------------------------------
# PDF extraction
# ---------------------------------------------------------------------------


def _extract_pdf_pdftotext(path: Path) -> str | None:
    pdftotext_bin = shutil.which("pdftotext")
    if not pdftotext_bin:
        return None
    try:
        res = subprocess.run(
            [pdftotext_bin, "-enc", "UTF-8", str(path), "-"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None

    if res.returncode != 0:
        err = (res.stderr or "").lower()
        if "password" in err or "encrypted" in err:
            raise ValueError("PDF is password-protected / encrypted and cannot be read.")
        return None

    raw = res.stdout or ""
    pages = raw.split("\x0c")
    if pages and pages[-1] == "":
        pages = pages[:-1]
    if not pages:
        return ""

    out_parts: list[str] = []
    for idx, page_text in enumerate(pages, 1):
        cleaned = page_text.strip()
        if cleaned:
            out_parts.append(f"--- Page {idx} ---\n{cleaned}")
    return "\n\n".join(out_parts)


def _extract_pdf_pypdf(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ValueError("Neither 'pdftotext' nor 'pypdf' is available to read PDF files.") from exc

    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            decrypt_res = reader.decrypt("")
        except Exception as exc:
            raise ValueError("PDF is password-protected / encrypted and cannot be read.") from exc
        if not decrypt_res:
            raise ValueError("PDF is password-protected / encrypted and cannot be read.")

    out_parts: list[str] = []
    for idx, page in enumerate(reader.pages, 1):
        try:
            txt = (page.extract_text() or "").strip()
        except Exception:
            txt = ""
        if txt:
            out_parts.append(f"--- Page {idx} ---\n{txt}")
    return "\n\n".join(out_parts)


def _extract_pdf(path: Path) -> str:
    text = _extract_pdf_pdftotext(path)
    if text is None:
        text = _extract_pdf_pypdf(path)
    if not text.strip():
        return (
            "(PDF contains no extractable text — it may be a scanned/image-only PDF. "
            "Call view_file(path=..., start_page=1, end_page=3) to inspect its pages visually.)"
        )
    return text


# ---------------------------------------------------------------------------
# DOCX extraction
# ---------------------------------------------------------------------------


def _docx_paragraph_text(p_elem: ET.Element) -> str:
    parts: list[str] = []
    for elem in p_elem.iter():
        ln = _local_name(elem.tag)
        if ln == "t" and elem.text:
            parts.append(elem.text)
        elif ln == "tab":
            parts.append("\t")
        elif ln in ("br", "cr"):
            parts.append("\n")
    raw = "".join(parts).strip()
    if not raw:
        return ""

    # Check heading style
    ppr = p_elem.find(f"{{{_W_NS}}}pPr")
    if ppr is not None:
        pstyle = ppr.find(f"{{{_W_NS}}}pStyle")
        if pstyle is not None:
            val = pstyle.attrib.get(f"{{{_W_NS}}}val", "") or pstyle.attrib.get("val", "")
            m = re.match(r"^(?:Heading|heading|Title)(\d?)$", val.strip())
            if m:
                level = int(m.group(1)) if m.group(1) else 1
                level = max(1, min(level, 6))
                return f"{'#' * level} {raw}"
    return raw


def _docx_table_text(tbl_elem: ET.Element) -> str:
    rows: list[list[str]] = []
    for tr in tbl_elem.findall(f"{{{_W_NS}}}tr"):
        row_cells: list[str] = []
        for tc in tr.findall(f"{{{_W_NS}}}tc"):
            cell_paras = []
            for p in tc.findall(f"{{{_W_NS}}}p"):
                ptxt = _docx_paragraph_text(p)
                if ptxt:
                    cell_paras.append(ptxt)
            row_cells.append(" ".join(cell_paras))
        rows.append(row_cells)
    return _format_table_rows(rows)


def _extract_docx(path: Path) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("Invalid .docx archive: missing word/document.xml.")
        doc_root = _parse_zip_xml(zf, "word/document.xml")
        body = doc_root.find(f"{{{_W_NS}}}body")
        blocks: list[str] = []

        container = body if body is not None else doc_root
        for child in container:
            ln = _local_name(child.tag)
            if ln == "p":
                txt = _docx_paragraph_text(child)
                if txt:
                    blocks.append(txt)
            elif ln == "tbl":
                ttxt = _docx_table_text(child)
                if ttxt:
                    blocks.append(ttxt)

        if "word/footnotes.xml" in zf.namelist():
            fn_root = _parse_zip_xml(zf, "word/footnotes.xml")
            fn_lines: list[str] = []
            for fn in fn_root.findall(f"{{{_W_NS}}}footnote"):
                fn_type = fn.attrib.get(f"{{{_W_NS}}}type", "")
                if fn_type in ("separator", "continuationSeparator"):
                    continue
                paras = [_docx_paragraph_text(p) for p in fn.findall(f"{{{_W_NS}}}p")]
                joined = " ".join(p for p in paras if p)
                if joined:
                    fn_lines.append(f"- {joined}")
            if fn_lines:
                blocks.append("--- Footnotes ---\n" + "\n".join(fn_lines))

    return "\n\n".join(blocks) if blocks else "(Empty Word document)"


# ---------------------------------------------------------------------------
# XLSX extraction
# ---------------------------------------------------------------------------


def _extract_xlsx(path: Path) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        if "xl/workbook.xml" not in names:
            raise ValueError("Invalid .xlsx archive: missing xl/workbook.xml.")

        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in names:
            ss_root = _parse_zip_xml(zf, "xl/sharedStrings.xml")
            for si in ss_root.findall(f"{{{_X_NS}}}si"):
                t_parts = [t.text for t in si.iter() if _local_name(t.tag) == "t" and t.text]
                shared_strings.append("".join(t_parts))

        rels_map: dict[str, str] = {}
        if "xl/_rels/workbook.xml.rels" in names:
            rels_root = _parse_zip_xml(zf, "xl/_rels/workbook.xml.rels")
            for rel in rels_root:
                if _local_name(rel.tag) == "Relationship":
                    rid = rel.attrib.get("Id", "")
                    target = rel.attrib.get("Target", "").lstrip("/")
                    if target and not target.startswith("xl/"):
                        target = posixpath.normpath(posixpath.join("xl", target))
                    if rid and target:
                        rels_map[rid] = target

        wb_root = _parse_zip_xml(zf, "xl/workbook.xml")
        sheets_info: list[tuple[str, str]] = []
        sheets_elem = wb_root.find(f"{{{_X_NS}}}sheets")
        if sheets_elem is not None:
            for idx, sheet in enumerate(sheets_elem.findall(f"{{{_X_NS}}}sheet"), 1):
                sname = sheet.attrib.get("name") or f"Sheet{idx}"
                rid = sheet.attrib.get(f"{{{_R_NS}}}id", "")
                target = rels_map.get(rid)
                if not target:
                    candidate = f"xl/worksheets/sheet{idx}.xml"
                    if candidate in names:
                        target = candidate
                if target and target in names:
                    sheets_info.append((sname, target))

        if not sheets_info:
            for candidate in sorted(n for n in names if re.match(r"^xl/worksheets/sheet\d+\.xml$", n)):
                sheets_info.append((Path(candidate).stem, candidate))

        sections: list[str] = []
        for sname, spath in sheets_info:
            sroot = _parse_zip_xml(zf, spath)
            sheet_data = sroot.find(f"{{{_X_NS}}}sheetData")
            if sheet_data is None:
                continue

            rows_out: list[list[str]] = []
            truncated_rows = False
            for r_idx, row_elem in enumerate(sheet_data.findall(f"{{{_X_NS}}}row")):
                if r_idx >= MAX_SHEET_ROWS:
                    truncated_rows = True
                    break
                row_cells: list[str] = []
                next_col = 0
                for c_elem in row_elem.findall(f"{{{_X_NS}}}c"):
                    ref = c_elem.attrib.get("r", "")
                    col_idx = _cell_ref_to_col_index(ref)
                    if col_idx is None:
                        col_idx = next_col
                    if col_idx >= MAX_SHEET_COLS:
                        continue
                    while len(row_cells) <= col_idx:
                        row_cells.append("")
                    next_col = col_idx + 1

                    ctype = c_elem.attrib.get("t", "")
                    val_str = ""
                    if ctype == "inlineStr":
                        is_elem = c_elem.find(f"{{{_X_NS}}}is")
                        if is_elem is not None:
                            val_str = "".join(t.text for t in is_elem.iter() if _local_name(t.tag) == "t" and t.text)
                    else:
                        v_elem = c_elem.find(f"{{{_X_NS}}}v")
                        raw_v = v_elem.text if (v_elem is not None and v_elem.text is not None) else ""
                        if ctype == "s" and raw_v.isdigit():
                            sidx = int(raw_v)
                            if 0 <= sidx < len(shared_strings):
                                val_str = shared_strings[sidx]
                        elif ctype == "b":
                            val_str = "TRUE" if raw_v == "1" else ("FALSE" if raw_v == "0" else raw_v)
                        else:
                            val_str = raw_v
                    row_cells[col_idx] = val_str
                rows_out.append(row_cells)

            formatted = _format_table_rows(rows_out)
            if truncated_rows:
                formatted += f"\n... (truncated at {MAX_SHEET_ROWS} rows)"
            sections.append(f"=== Sheet: {sname} ===\n{formatted or '(empty sheet)'}")

    return "\n\n".join(sections) if sections else "(Empty Excel workbook)"


# ---------------------------------------------------------------------------
# PPTX extraction
# ---------------------------------------------------------------------------


def _pptx_extract_text_blocks(root: ET.Element) -> list[str]:
    blocks: list[str] = []

    def walk(node: ET.Element) -> None:
        ln = _local_name(node.tag)
        if ln == "tbl":
            rows: list[list[str]] = []
            for tr in node.findall(f"{{{_A_NS}}}tr"):
                row_cells: list[str] = []
                for tc in tr.findall(f"{{{_A_NS}}}tc"):
                    cell_txt = " ".join(
                        "".join(t.text for t in p.iter() if _local_name(t.tag) == "t" and t.text).strip()
                        for p in tc.iter()
                        if _local_name(p.tag) == "p"
                    ).strip()
                    row_cells.append(cell_txt)
                rows.append(row_cells)
            tbl_txt = _format_table_rows(rows)
            if tbl_txt:
                blocks.append(tbl_txt)
            return
        if ln == "p":
            ptxt = "".join(t.text for t in node.iter() if _local_name(t.tag) == "t" and t.text).strip()
            if ptxt:
                blocks.append(ptxt)
            return
        for child in node:
            walk(child)

    walk(root)
    return blocks


def _extract_pptx(path: Path) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        slide_files: list[tuple[int, str]] = []
        for n in names:
            m = re.match(r"^ppt/slides/slide(\d+)\.xml$", n)
            if m:
                slide_files.append((int(m.group(1)), n))
        slide_files.sort(key=lambda item: item[0])

        if not slide_files:
            raise ValueError("Invalid .pptx archive: no slides found.")

        sections: list[str] = []
        for slide_no, sfile in slide_files:
            sroot = _parse_zip_xml(zf, sfile)
            blocks = _pptx_extract_text_blocks(sroot)

            # Find speaker notes via rels or direct notesSlide{N}.xml
            notes_path: str | None = None
            rels_file = f"ppt/slides/_rels/slide{slide_no}.xml.rels"
            if rels_file in names:
                rels_root = _parse_zip_xml(zf, rels_file)
                for rel in rels_root:
                    if _local_name(rel.tag) == "Relationship" and "notesSlide" in rel.attrib.get("Type", ""):
                        target = rel.attrib.get("Target", "")
                        resolved = posixpath.normpath(posixpath.join("ppt/slides", target))
                        if resolved in names:
                            notes_path = resolved
                            break
            if not notes_path:
                direct_notes = f"ppt/notesSlides/notesSlide{slide_no}.xml"
                if direct_notes in names:
                    notes_path = direct_notes

            notes_blocks: list[str] = []
            if notes_path:
                nroot = _parse_zip_xml(zf, notes_path)
                notes_blocks = [b for b in _pptx_extract_text_blocks(nroot) if not b.isdigit()]

            slide_body = "\n".join(blocks) if blocks else "(no text)"
            if notes_blocks:
                slide_body += "\n\n[Speaker Notes]\n" + "\n".join(notes_blocks)
            sections.append(f"--- Slide {slide_no} ---\n{slide_body}")

    return "\n\n".join(sections)


# ---------------------------------------------------------------------------
# ODF (.odt / .ods / .odp) extraction
# ---------------------------------------------------------------------------


def _odf_elem_text(elem: ET.Element) -> str:
    parts: list[str] = []
    if elem.text:
        parts.append(elem.text)
    for child in elem:
        ln = _local_name(child.tag)
        if ln == "s":
            count = int(child.attrib.get(f"{{{_OD_TEXT_NS}}}c", "1") or "1")
            parts.append(" " * min(count, 20))
        elif ln == "tab":
            parts.append("\t")
        elif ln == "line-break":
            parts.append("\n")
        else:
            parts.append(_odf_elem_text(child))
        if child.tail:
            parts.append(child.tail)
    return "".join(parts)


def _odf_table_rows(tbl_elem: ET.Element, *, cap_rows: bool = False) -> tuple[list[list[str]], bool]:
    rows: list[list[str]] = []
    truncated = False
    for r_elem in tbl_elem.findall(f"{{{_OD_TABLE_NS}}}table-row"):
        if cap_rows and len(rows) >= MAX_SHEET_ROWS:
            truncated = True
            break
        rep_rows = int(r_elem.attrib.get(f"{{{_OD_TABLE_NS}}}number-rows-repeated", "1") or "1")
        row_cells: list[str] = []
        for c_elem in r_elem:
            ln = _local_name(c_elem.tag)
            if ln not in ("table-cell", "covered-table-cell"):
                continue
            rep_cols = int(c_elem.attrib.get(f"{{{_OD_TABLE_NS}}}number-columns-repeated", "1") or "1")
            cell_txt = " ".join(
                _odf_elem_text(p).strip()
                for p in c_elem
                if _local_name(p.tag) in ("p", "h")
            ).strip()
            if not cell_txt and not c_elem.attrib.get(f"{{{_OD_OFFICE_NS}}}value-type"):
                # Empty cell; cap huge trailing repeats (e.g. 1024 empty columns)
                rep_cols = min(rep_cols, MAX_SHEET_COLS - len(row_cells))
            else:
                rep_cols = min(rep_cols, MAX_SHEET_COLS - len(row_cells))
            if rep_cols > 0:
                row_cells.extend([cell_txt] * rep_cols)
            if len(row_cells) >= MAX_SHEET_COLS:
                break

        has_data = any(cell.strip() for cell in row_cells)
        if not has_data:
            # Skip huge empty row repeats (e.g. 65536 empty rows in Calc)
            continue
        for _ in range(min(rep_rows, 100)):
            if cap_rows and len(rows) >= MAX_SHEET_ROWS:
                truncated = True
                break
            rows.append(list(row_cells))
    return rows, truncated


def _extract_odf(path: Path) -> str:
    ext = path.suffix.lower()
    with zipfile.ZipFile(path, "r") as zf:
        if "content.xml" not in zf.namelist():
            raise ValueError(f"Invalid {ext} archive: missing content.xml.")
        root = _parse_zip_xml(zf, "content.xml")

    if ext == ".ods":
        sections: list[str] = []
        for idx, tbl in enumerate(root.iter(f"{{{_OD_TABLE_NS}}}table"), 1):
            sname = tbl.attrib.get(f"{{{_OD_TABLE_NS}}}name") or f"Sheet{idx}"
            rows, trunc = _odf_table_rows(tbl, cap_rows=True)
            formatted = _format_table_rows(rows)
            if trunc:
                formatted += f"\n... (truncated at {MAX_SHEET_ROWS} rows)"
            sections.append(f"=== Sheet: {sname} ===\n{formatted or '(empty sheet)'}")
        return "\n\n".join(sections) if sections else "(Empty OpenDocument spreadsheet)"

    if ext == ".odp":
        sections = []
        for idx, page in enumerate(root.iter(f"{{{_OD_DRAW_NS}}}page"), 1):
            pname = page.attrib.get(f"{{{_OD_DRAW_NS}}}name")
            lines: list[str] = []
            for elem in page.iter():
                ln = _local_name(elem.tag)
                if ln in ("p", "h"):
                    txt = _odf_elem_text(elem).strip()
                    if txt:
                        lines.append(txt)
            label = f"--- Slide {idx}" + (f" ({pname})" if pname else "") + " ---"
            sections.append(f"{label}\n" + ("\n".join(lines) if lines else "(no text)"))
        return "\n\n".join(sections) if sections else "(Empty OpenDocument presentation)"

    # .odt
    blocks: list[str] = []
    body = root.find(f".//{{{_OD_OFFICE_NS}}}text")
    container = body if body is not None else root
    for child in container:
        ln = _local_name(child.tag)
        if ln == "h":
            txt = _odf_elem_text(child).strip()
            if txt:
                level = int(child.attrib.get(f"{{{_OD_TEXT_NS}}}outline-level", "1") or "1")
                level = max(1, min(level, 6))
                blocks.append(f"{'#' * level} {txt}")
        elif ln == "p":
            txt = _odf_elem_text(child).strip()
            if txt:
                blocks.append(txt)
        elif ln == "list":
            for p in child.iter():
                if _local_name(p.tag) in ("p", "h"):
                    txt = _odf_elem_text(p).strip()
                    if txt:
                        blocks.append(f"- {txt}")
        elif ln == "table":
            rows, _ = _odf_table_rows(child, cap_rows=False)
            ttxt = _format_table_rows(rows)
            if ttxt:
                blocks.append(ttxt)
    return "\n\n".join(blocks) if blocks else "(Empty OpenDocument text file)"


# ---------------------------------------------------------------------------
# EPUB extraction
# ---------------------------------------------------------------------------


class _HTMLTextExtractor(HTMLParser):
    _BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "blockquote", "section"}
    _SKIP_TAGS = {"script", "style", "head"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs):
        tl = tag.lower()
        if tl in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tl == "br":
            self._chunks.append("\n")
        elif tl == "li":
            self._chunks.append("\n- ")
        elif tl in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str):
        tl = tag.lower()
        if tl in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if tl in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str):
        if not self._skip_depth and data:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = html.unescape("".join(self._chunks))
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in raw.splitlines()]
        cleaned: list[str] = []
        prev_blank = True
        for ln in lines:
            if not ln:
                if not prev_blank:
                    cleaned.append("")
                prev_blank = True
            else:
                cleaned.append(ln)
                prev_blank = False
        return "\n".join(cleaned).strip()


def _extract_epub(path: Path) -> str:
    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        spine_files: list[str] = []

        if "META-INF/container.xml" in names:
            croot = _parse_zip_xml(zf, "META-INF/container.xml")
            rootfile = croot.find(f".//{{{_CONTAINER_NS}}}rootfile")
            opf_path = rootfile.attrib.get("full-path") if rootfile is not None else None
            if opf_path and opf_path in names:
                opf_root = _parse_zip_xml(zf, opf_path)
                opf_dir = posixpath.dirname(opf_path)
                id_to_href: dict[str, str] = {}
                for item in opf_root.findall(f".//{{{_OPF_NS}}}manifest/{{{_OPF_NS}}}item"):
                    iid = item.attrib.get("id", "")
                    href = item.attrib.get("href", "")
                    if iid and href:
                        resolved = posixpath.normpath(posixpath.join(opf_dir, href)) if opf_dir else href
                        id_to_href[iid] = resolved
                for itemref in opf_root.findall(f".//{{{_OPF_NS}}}spine/{{{_OPF_NS}}}itemref"):
                    idref = itemref.attrib.get("idref", "")
                    if idref in id_to_href and id_to_href[idref] in names:
                        spine_files.append(id_to_href[idref])

        if not spine_files:
            spine_files = sorted(
                n for n in names if n.lower().endswith((".xhtml", ".html", ".htm"))
            )

        if not spine_files:
            raise ValueError("Invalid .epub archive: no readable HTML/XHTML chapters found.")

        chapters: list[str] = []
        for idx, cpath in enumerate(spine_files, 1):
            raw = _read_zip_member(zf, cpath)
            parser = _HTMLTextExtractor()
            parser.feed(raw.decode("utf-8", errors="replace"))
            parser.close()
            txt = parser.get_text()
            if txt:
                chapters.append(f"--- Section {idx} ({Path(cpath).name}) ---\n{txt}")

    return "\n\n".join(chapters) if chapters else "(Empty EPUB)"


# ---------------------------------------------------------------------------
# RTF extraction
# ---------------------------------------------------------------------------

_RTF_SKIP_DESTINATIONS = {
    "fonttbl",
    "colortbl",
    "stylesheet",
    "info",
    "pict",
    "object",
    "datafield",
    "fldinst",
    "header",
    "footer",
    "headerl",
    "headerr",
    "headerf",
    "footerl",
    "footerr",
    "footerf",
    "footnote",
    "listtable",
    "listoverridetable",
    "revtbl",
    "rsidtbl",
    "generator",
    "xmlnstbl",
    "themedata",
    "colorschememapping",
    "latentstyles",
    "datastore",
    "mmathPr",
}


def _parse_rtf_text(raw_bytes: bytes) -> str:
    text = raw_bytes.decode("latin1")
    out: list[str] = []
    # Stack entries: (uc_count, skip_group)
    stack: list[list] = [[1, False]]
    encoding = "cp1252"
    i = 0
    n = len(text)
    skip_chars = 0

    while i < n:
        ch = text[i]
        if ch == "{":
            parent_uc, parent_skip = stack[-1]
            stack.append([parent_uc, parent_skip])
            i += 1
            continue
        if ch == "}":
            if len(stack) > 1:
                stack.pop()
            skip_chars = 0
            i += 1
            continue
        if ch in ("\r", "\n"):
            i += 1
            continue

        cur_uc, cur_skip = stack[-1]
        if ch == "\\":
            i += 1
            if i >= n:
                break
            nxt = text[i]
            if nxt in ("\\", "{", "}"):
                i += 1
                if skip_chars > 0:
                    skip_chars -= 1
                elif not cur_skip:
                    out.append(nxt)
                continue
            if nxt == "*":
                stack[-1][1] = True
                i += 1
                continue
            if nxt == "~":
                i += 1
                if not cur_skip:
                    out.append(" ")
                continue
            if nxt == "-":
                i += 1
                continue
            if nxt == "_":
                i += 1
                if not cur_skip:
                    out.append("-")
                continue
            if nxt == "'":
                hex_part = text[i + 1 : i + 3]
                if len(hex_part) == 2 and all(c in "0123456789abcdefABCDEF" for c in hex_part):
                    i += 3
                    if skip_chars > 0:
                        skip_chars -= 1
                    elif not cur_skip:
                        try:
                            out.append(bytes([int(hex_part, 16)]).decode(encoding, errors="replace"))
                        except LookupError:
                            out.append(bytes([int(hex_part, 16)]).decode("cp1252", errors="replace"))
                else:
                    i += 1
                continue

            # Control word: [a-zA-Z]+ (-?\d+)? space?
            m = re.match(r"([a-zA-Z]+)(-?\d+)? ?", text[i:])
            if m:
                word = m.group(1)
                param_str = m.group(2)
                i += len(m.group(0))

                if word in _RTF_SKIP_DESTINATIONS:
                    stack[-1][1] = True
                    continue
                if word == "ansicpg" and param_str:
                    cp_name = f"cp{param_str}"
                    try:
                        codecs.lookup(cp_name)
                        encoding = cp_name
                    except LookupError:
                        pass
                    continue
                if word == "uc" and param_str is not None:
                    stack[-1][0] = max(0, int(param_str))
                    continue
                if word == "u" and param_str is not None:
                    codepoint = int(param_str)
                    if codepoint < 0:
                        codepoint += 65536
                    if not cur_skip:
                        out.append(chr(codepoint))
                    skip_chars = cur_uc
                    continue
                if not cur_skip:
                    if word in ("par", "line"):
                        out.append("\n")
                    elif word == "tab":
                        out.append("\t")
                    elif word == "emdash":
                        out.append("—")
                    elif word == "endash":
                        out.append("–")
                continue

            i += 1
            continue

        # Regular character
        i += 1
        if skip_chars > 0:
            skip_chars -= 1
            continue
        if not cur_skip:
            out.append(ch)

    cleaned_lines = [ln.rstrip() for ln in "".join(out).splitlines()]
    return "\n".join(cleaned_lines).strip()


def _extract_rtf(path: Path) -> str:
    raw = path.read_bytes()
    txt = _parse_rtf_text(raw)
    if txt:
        return txt
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice:
        converted = _convert_with_soffice_text(soffice, path)
        if converted:
            return converted
    return "(Empty RTF document)"


# ---------------------------------------------------------------------------
# Legacy Office (.doc / .xls / .ppt) extraction via LibreOffice / fallbacks
# ---------------------------------------------------------------------------


def _convert_with_soffice_text(soffice_bin: str, path: Path) -> str:
    with tempfile.TemporaryDirectory(prefix="lss_lo_") as tmpdir:
        tmp = Path(tmpdir)
        profile = tmp / "lo_profile"
        out_dir = tmp / "out"
        out_dir.mkdir()
        res = subprocess.run(
            [
                soffice_bin,
                "--headless",
                f"-env:UserInstallation=file://{profile}",
                "--convert-to",
                "txt:Text (encoded):UTF8",
                "--outdir",
                str(out_dir),
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res.returncode != 0:
            return ""
        txt_files = list(out_dir.glob("*.txt"))
        if txt_files:
            return txt_files[0].read_text(encoding="utf-8", errors="replace").strip()
    return ""


def _extract_legacy_office(path: Path) -> str:
    ext = path.suffix.lower()
    with path.open("rb") as f:
        magic = f.read(16)

    # Some .doc/.xls files are actually RTF or OOXML renamed
    if magic.lstrip().startswith(b"{\\rtf"):
        return _extract_rtf(path)
    if magic.startswith(b"PK\x03\x04"):
        if ext == ".doc":
            return _extract_docx(path)
        if ext == ".xls":
            return _extract_xlsx(path)
        if ext == ".ppt":
            return _extract_pptx(path)

    target_fmt = {".doc": "docx", ".xls": "xlsx", ".ppt": "pptx"}[ext]
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice:
        with tempfile.TemporaryDirectory(prefix="lss_lo_") as tmpdir:
            tmp = Path(tmpdir)
            profile = tmp / "lo_profile"
            out_dir = tmp / "out"
            out_dir.mkdir()
            try:
                res = subprocess.run(
                    [
                        soffice,
                        "--headless",
                        f"-env:UserInstallation=file://{profile}",
                        "--convert-to",
                        target_fmt,
                        "--outdir",
                        str(out_dir),
                        str(path),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except subprocess.TimeoutExpired as exc:
                raise ValueError(f"LibreOffice timed out converting '{path.name}'.") from exc
            if res.returncode == 0:
                converted_files = list(out_dir.glob(f"*.{target_fmt}"))
                if converted_files:
                    cpath = converted_files[0]
                    if target_fmt == "docx":
                        return _extract_docx(cpath)
                    if target_fmt == "xlsx":
                        return _extract_xlsx(cpath)
                    return _extract_pptx(cpath)
            err = (res.stderr or res.stdout or "").strip()
            raise ValueError(f"LibreOffice failed to convert '{path.name}': {err or 'unknown error'}")

    if ext == ".doc":
        for cli_tool in ("antiword", "catdoc"):
            tool_bin = shutil.which(cli_tool)
            if tool_bin:
                res = subprocess.run([tool_bin, str(path)], capture_output=True, text=True, timeout=20)
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.strip()

    raise ValueError(
        f"Cannot read legacy '{ext}' file '{path.name}': LibreOffice ('soffice') is not installed."
    )


# ---------------------------------------------------------------------------
# Public API & caching
# ---------------------------------------------------------------------------


def extract_document_text(target: Path) -> str:
    """Extract readable UTF-8 text from a supported document, with bounded LRU caching."""
    resolved = target.expanduser().resolve()
    st = resolved.stat()
    if st.st_size > MAX_DOCUMENT_BYTES:
        raise ValueError(
            f"Document '{resolved.name}' is too large ({st.st_size} bytes; max {MAX_DOCUMENT_BYTES} bytes)."
        )

    cache_key = (str(resolved), st.st_mtime_ns, st.st_size)
    with _cache_lock:
        cached = _text_cache.get(cache_key)
        if cached is not None:
            _text_cache.move_to_end(cache_key)
            return cached

    ext = resolved.suffix.lower()
    if ext == ".pdf":
        text = _extract_pdf(resolved)
    elif ext == ".docx":
        text = _extract_docx(resolved)
    elif ext == ".xlsx":
        text = _extract_xlsx(resolved)
    elif ext == ".pptx":
        text = _extract_pptx(resolved)
    elif ext in (".odt", ".ods", ".odp"):
        text = _extract_odf(resolved)
    elif ext == ".rtf":
        text = _extract_rtf(resolved)
    elif ext == ".epub":
        text = _extract_epub(resolved)
    elif ext in LEGACY_OFFICE_EXTS:
        text = _extract_legacy_office(resolved)
    else:
        raise ValueError(f"Unsupported document format: '{ext}'.")

    if len(text) <= _MAX_CACHE_CHARS:
        with _cache_lock:
            _text_cache[cache_key] = text
            _text_cache.move_to_end(cache_key)
            while len(_text_cache) > _MAX_CACHE_ENTRIES:
                _text_cache.popitem(last=False)

    return text


def slice_text_lines(
    text: str,
    start_line: int | None = None,
    end_line: int | None = None,
    max_chars: int = 200_000,
) -> tuple[str, dict]:
    """Slice extracted text by 1-based line range and max_chars."""
    if start_line is not None and int(start_line) < 1:
        start_line = 1
    s = int(start_line) if start_line is not None else 1
    e = int(end_line) if end_line is not None else None
    if e is not None and e < s:
        return f"Error: Invalid line range {s}-{e}.", {"error": True}

    lines = text.splitlines(keepends=True)
    total_lines = len(lines)
    if total_lines == 0:
        return "", {"total_lines": 0, "truncated": False}
    if s > total_lines:
        return f"Error: Line range {s}-{e or total_lines} is out of bounds (document has {total_lines} lines).", {
            "error": True,
            "total_lines": total_lines,
        }

    selected = lines[s - 1 : e]
    collected: list[str] = []
    char_count = 0
    truncated = False
    for line in selected:
        remaining = max_chars - char_count
        if remaining <= 0:
            truncated = True
            break
        if len(line) > remaining:
            collected.append(line[:remaining])
            char_count += remaining
            truncated = True
            break
        collected.append(line)
        char_count += len(line)

    out = "".join(collected)
    if truncated:
        out += (
            f"\n\n... [truncated at {max_chars} chars; total lines: {total_lines}. "
            "Use start_line and end_line to read further.]"
        )
    return out, {"total_lines": total_lines, "truncated": truncated}


def read_document(
    target: Path,
    start_line: int | None = None,
    end_line: int | None = None,
    max_chars: int = 200_000,
) -> tuple[str, dict]:
    text = extract_document_text(target)
    sliced, meta = slice_text_lines(text, start_line=start_line, end_line=end_line, max_chars=max_chars)
    meta["is_document"] = True
    meta["document_format"] = get_document_format(target)
    return sliced, meta


# ---------------------------------------------------------------------------
# Visual rendering & embedded image extraction (ImageContent for Vision AI)
# ---------------------------------------------------------------------------


def get_pdf_page_count(path: Path) -> int | None:
    """Return total page count of a PDF via pdfinfo or pypdf, or None if unavailable."""
    pdfinfo_bin = shutil.which("pdfinfo")
    if pdfinfo_bin:
        try:
            res = subprocess.run(
                [pdfinfo_bin, str(path)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if res.returncode == 0:
                m = re.search(r"^Pages:\s+(\d+)", res.stdout or "", re.MULTILINE)
                if m:
                    return int(m.group(1))
        except (subprocess.TimeoutExpired, OSError, ValueError):
            pass

    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        if reader.is_encrypted:
            try:
                if not reader.decrypt(""):
                    return None
            except Exception:
                return None
        return len(reader.pages)
    except Exception:
        return None


def _render_pdf_pages(
    pdf_path: Path,
    *,
    start_page: int = 1,
    end_page: int | None = None,
    dpi: int = 140,
) -> tuple[list[tuple[str, bytes, str]], dict]:
    pdftoppm_bin = shutil.which("pdftoppm")
    if not pdftoppm_bin:
        raise ValueError("Cannot render PDF pages: 'pdftoppm' (poppler-utils) is not installed.")

    s_page = max(1, int(start_page))
    e_page = int(end_page) if end_page is not None else (s_page + 2)
    if e_page < s_page:
        raise ValueError(f"Invalid page range {s_page}-{e_page}.")
    if (e_page - s_page + 1) > MAX_VIEW_PAGES_PER_CALL:
        e_page = s_page + MAX_VIEW_PAGES_PER_CALL - 1

    eff_dpi = max(72, min(int(dpi), 220))
    total_pages = get_pdf_page_count(pdf_path)
    if total_pages is not None:
        if total_pages == 0:
            raise ValueError("PDF has 0 pages.")
        if s_page > total_pages:
            raise ValueError(f"start_page={s_page} is out of bounds (PDF has {total_pages} pages).")
        e_page = min(e_page, total_pages)

    with tempfile.TemporaryDirectory(prefix="lss_pdfview_") as tmpdir:
        prefix = Path(tmpdir) / "page"
        try:
            res = subprocess.run(
                [
                    pdftoppm_bin,
                    "-jpeg",
                    "-jpegopt",
                    "quality=82",
                    "-r",
                    str(eff_dpi),
                    "-f",
                    str(s_page),
                    "-l",
                    str(e_page),
                    "-forcenum",
                    str(pdf_path),
                    str(prefix),
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError("Timed out rendering PDF pages.") from exc

        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            if "password" in err.lower() or "incorrect password" in err.lower():
                raise ValueError("PDF is password-protected / encrypted and cannot be rendered.")
            raise ValueError(f"pdftoppm failed to render PDF: {err or 'unknown error'}")

        def _page_sort_key(p: Path) -> int:
            m = re.search(r"-(\d+)\.jpg$", p.name)
            return int(m.group(1)) if m else 0

        rendered_files = sorted(Path(tmpdir).glob("page-*.jpg"), key=_page_sort_key)
        if not rendered_files:
            raise ValueError("No page images were produced from the PDF.")

        images: list[tuple[str, bytes, str]] = []
        total_bytes = 0
        truncated_by_size = False
        for idx, img_path in enumerate(rendered_files):
            raw = img_path.read_bytes()
            if images and (total_bytes + len(raw)) > MAX_VIEW_TOTAL_BYTES:
                truncated_by_size = True
                break
            page_num = _page_sort_key(img_path) or (s_page + idx)
            images.append((f"Page {page_num}", raw, "image/jpeg"))
            total_bytes += len(raw)

    return images, {
        "start_page": s_page,
        "end_page": s_page + len(images) - 1,
        "total_pages": total_pages,
        "dpi": eff_dpi,
        "total_bytes": total_bytes,
        "truncated_by_size": truncated_by_size,
    }


def _office_to_pdf_bytes(path: Path) -> bytes:
    resolved = path.expanduser().resolve()
    st = resolved.stat()
    cache_key = (str(resolved), st.st_mtime_ns, st.st_size)
    with _cache_lock:
        cached = _pdf_bytes_cache.get(cache_key)
        if cached is not None:
            _pdf_bytes_cache.move_to_end(cache_key)
            return cached

    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice:
        raise ValueError(f"LibreOffice ('soffice') is not installed to render '{resolved.name}' pages.")

    with tempfile.TemporaryDirectory(prefix="lss_lo_pdf_") as tmpdir:
        tmp = Path(tmpdir)
        profile = tmp / "lo_profile"
        out_dir = tmp / "out"
        out_dir.mkdir()
        try:
            res = subprocess.run(
                [
                    soffice,
                    "--headless",
                    f"-env:UserInstallation=file://{profile}",
                    "--convert-to",
                    "pdf",
                    "--outdir",
                    str(out_dir),
                    str(resolved),
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValueError(f"LibreOffice timed out converting '{resolved.name}' to PDF.") from exc

        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            raise ValueError(f"LibreOffice failed to convert '{resolved.name}' to PDF: {err or 'unknown error'}")

        pdfs = list(out_dir.glob("*.pdf"))
        if not pdfs:
            raise ValueError(f"LibreOffice did not produce a PDF for '{resolved.name}'.")
        pdf_bytes = pdfs[0].read_bytes()

    if len(pdf_bytes) <= _MAX_PDF_CACHE_BYTES:
        with _cache_lock:
            _pdf_bytes_cache[cache_key] = pdf_bytes
            _pdf_bytes_cache.move_to_end(cache_key)
            while len(_pdf_bytes_cache) > _MAX_PDF_CACHE_ENTRIES:
                _pdf_bytes_cache.popitem(last=False)

    return pdf_bytes


def _extract_embedded_images(
    path: Path,
    *,
    start_index: int = 1,
    end_index: int | None = None,
) -> tuple[list[tuple[str, bytes, str]], dict]:
    ext = path.suffix.lower()
    s_idx = max(1, int(start_index))
    e_idx = int(end_index) if end_index is not None else (s_idx + 2)
    if e_idx < s_idx:
        raise ValueError(f"Invalid image index range {s_idx}-{e_idx}.")
    if (e_idx - s_idx + 1) > MAX_VIEW_PAGES_PER_CALL:
        e_idx = s_idx + MAX_VIEW_PAGES_PER_CALL - 1

    images: list[tuple[str, bytes, str]] = []
    total_bytes = 0
    truncated_by_size = False

    if ext in EMBEDDED_IMAGE_ARCHIVE_EXTS:
        with zipfile.ZipFile(path, "r") as zf:
            members = sorted(
                n for n in zf.namelist()
                if not n.endswith("/") and Path(n).suffix.lower() in IMAGE_EXTS
            )
            total_images = len(members)
            if total_images == 0:
                return [], {"total_images": 0, "start_index": s_idx, "end_index": s_idx - 1, "total_bytes": 0}
            if s_idx > total_images:
                raise ValueError(f"start_page={s_idx} is out of bounds (document has {total_images} embedded images).")
            selected = members[s_idx - 1 : e_idx]
            for name in selected:
                mime = IMAGE_EXTS[Path(name).suffix.lower()]
                raw = _read_zip_member(zf, name, max_bytes=MAX_DIRECT_IMAGE_BYTES)
                if images and (total_bytes + len(raw)) > MAX_VIEW_TOTAL_BYTES:
                    truncated_by_size = True
                    break
                images.append((Path(name).name, raw, mime))
                total_bytes += len(raw)

        return images, {
            "total_images": total_images,
            "start_index": s_idx,
            "end_index": s_idx + len(images) - 1,
            "total_bytes": total_bytes,
            "truncated_by_size": truncated_by_size,
        }

    if ext == ".pdf":
        pdfimages_bin = shutil.which("pdfimages")
        if not pdfimages_bin:
            raise ValueError("'pdfimages' is not installed to extract embedded PDF images.")
        with tempfile.TemporaryDirectory(prefix="lss_pdfimgs_") as tmpdir:
            prefix = Path(tmpdir) / "img"
            res = subprocess.run(
                [pdfimages_bin, "-png", str(path), str(prefix)],
                capture_output=True,
                text=True,
                timeout=25,
            )
            if res.returncode != 0:
                err = (res.stderr or res.stdout or "").strip()
                raise ValueError(f"pdfimages failed: {err or 'unknown error'}")
            files = sorted(Path(tmpdir).glob("img-*.png"))
            total_images = len(files)
            if total_images == 0:
                return [], {"total_images": 0, "start_index": s_idx, "end_index": s_idx - 1, "total_bytes": 0}
            if s_idx > total_images:
                raise ValueError(f"start_page={s_idx} is out of bounds (PDF has {total_images} embedded images).")
            for fp in files[s_idx - 1 : e_idx]:
                raw = fp.read_bytes()
                if len(raw) > MAX_DIRECT_IMAGE_BYTES:
                    continue
                if images and (total_bytes + len(raw)) > MAX_VIEW_TOTAL_BYTES:
                    truncated_by_size = True
                    break
                images.append((fp.name, raw, "image/png"))
                total_bytes += len(raw)

        return images, {
            "total_images": total_images,
            "start_index": s_idx,
            "end_index": s_idx + len(images) - 1,
            "total_bytes": total_bytes,
            "truncated_by_size": truncated_by_size,
        }

    raise ValueError(f"Embedded image extraction is not supported for '{ext}'.")


def view_file_visually(
    target: Path,
    *,
    start_page: int = 1,
    end_page: int | None = None,
    dpi: int = 140,
    mode: str = "auto",
) -> tuple[str, list[tuple[str, bytes, str]]]:
    """Return a summary string and list of (label, image_bytes, mime_type) for Vision AI."""
    resolved = target.expanduser().resolve()
    st = resolved.stat()
    ext = resolved.suffix.lower()
    norm_mode = (mode or "auto").strip().lower()
    if norm_mode not in ("auto", "pages", "embedded"):
        raise ValueError("Invalid mode. Allowed: 'auto', 'pages', 'embedded'.")

    if ext in IMAGE_EXTS:
        if st.st_size > MAX_DIRECT_IMAGE_BYTES:
            raise ValueError(
                f"Image '{resolved.name}' is too large ({st.st_size} bytes; max {MAX_DIRECT_IMAGE_BYTES} bytes)."
            )
        raw = resolved.read_bytes()
        mime = IMAGE_EXTS[ext]
        summary = f"Image '{resolved.name}' ({mime}, {st.st_size} bytes)."
        return summary, [(resolved.name, raw, mime)]

    if not is_extractable_document(resolved):
        raise ValueError(
            f"Visual viewing is not supported for '{ext or resolved.name}'. "
            f"Supported: {', '.join(sorted(IMAGE_EXTS))} and {supported_document_formats_str()}."
        )

    if st.st_size > MAX_DOCUMENT_BYTES:
        raise ValueError(
            f"Document '{resolved.name}' is too large ({st.st_size} bytes; max {MAX_DOCUMENT_BYTES} bytes)."
        )

    if ext == ".pdf":
        if norm_mode == "embedded":
            imgs, meta = _extract_embedded_images(resolved, start_index=start_page, end_index=end_page)
            if not imgs:
                return f"PDF '{resolved.name}' contains no extractable embedded images. Use mode='pages' to render pages.", []
            summary = (
                f"PDF '{resolved.name}' embedded images {meta['start_index']}-{meta['end_index']} "
                f"of {meta['total_images']} ({meta['total_bytes']} bytes)."
            )
            return summary, imgs

        imgs, meta = _render_pdf_pages(resolved, start_page=start_page, end_page=end_page, dpi=dpi)
        total_p = meta["total_pages"]
        total_note = f" of {total_p}" if total_p else ""
        next_hint = ""
        if total_p and meta["end_page"] < total_p:
            next_hint = f" Call view_file(..., start_page={meta['end_page'] + 1}) for next pages."
        summary = (
            f"PDF '{resolved.name}': rendered pages {meta['start_page']}-{meta['end_page']}{total_note} "
            f"at {meta['dpi']} DPI ({len(imgs)} image(s), {meta['total_bytes']} bytes).{next_hint}"
        )
        return summary, imgs

    # Office / ODF / EPUB
    if norm_mode == "embedded" or (norm_mode == "auto" and ext in {".xlsx", ".ods", ".epub"}):
        imgs, meta = _extract_embedded_images(resolved, start_index=start_page, end_index=end_page)
        if not imgs:
            return f"Document '{resolved.name}' contains no embedded images.", []
        summary = (
            f"Document '{resolved.name}' embedded images {meta['start_index']}-{meta['end_index']} "
            f"of {meta['total_images']} ({meta['total_bytes']} bytes)."
        )
        return summary, imgs

    if ext in OFFICE_PAGE_RENDER_EXTS:
        soffice = shutil.which("soffice") or shutil.which("libreoffice")
        pdftoppm_bin = shutil.which("pdftoppm")
        if soffice and pdftoppm_bin:
            pdf_bytes = _office_to_pdf_bytes(resolved)
            with tempfile.TemporaryDirectory(prefix="lss_render_doc_") as tmpdir:
                tmp_pdf = Path(tmpdir) / f"{resolved.stem}.pdf"
                tmp_pdf.write_bytes(pdf_bytes)
                imgs, meta = _render_pdf_pages(tmp_pdf, start_page=start_page, end_page=end_page, dpi=dpi)
            total_p = meta["total_pages"]
            total_note = f" of {total_p}" if total_p else ""
            next_hint = ""
            if total_p and meta["end_page"] < total_p:
                next_hint = f" Call view_file(..., start_page={meta['end_page'] + 1}) for next pages."
            summary = (
                f"Document '{resolved.name}': rendered pages {meta['start_page']}-{meta['end_page']}{total_note} "
                f"at {meta['dpi']} DPI ({len(imgs)} image(s), {meta['total_bytes']} bytes).{next_hint}"
            )
            return summary, imgs

        if ext in EMBEDDED_IMAGE_ARCHIVE_EXTS:
            imgs, meta = _extract_embedded_images(resolved, start_index=start_page, end_index=end_page)
            if not imgs:
                return f"Document '{resolved.name}' has no embedded images (and LibreOffice/pdftoppm is unavailable for page rendering).", []
            summary = (
                f"Document '{resolved.name}' embedded images {meta['start_index']}-{meta['end_index']} "
                f"of {meta['total_images']} ({meta['total_bytes']} bytes)."
            )
            return summary, imgs

    raise ValueError(f"Page rendering is not available for '{ext}'.")
