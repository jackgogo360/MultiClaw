"""Rich document parsers for knowledge base ingestion (Markdown, HTML, CSV, JSON, DOCX, PDF)."""

from __future__ import annotations

import csv
import io
import json
import re
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree as ET

MAX_UPLOAD_BYTES = 4 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 8 * 1024 * 1024

TEXT_EXTENSIONS = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".toml",
        ".yaml",
        ".yml",
        ".sql",
        ".sh",
        ".css",
    }
)
SUPPORTED_UPLOAD_EXTENSIONS = TEXT_EXTENSIONS | frozenset(
    {".html", ".htm", ".xhtml", ".csv", ".tsv", ".json", ".docx", ".pdf"}
)

_PDF_STREAM_RE = re.compile(rb"stream\r?\n(.*?)\r?\n?endstream", re.DOTALL)
_PDF_STRING_RE = re.compile(rb"\((?:\\.|[^\\)])*\)")
_PDF_OCTAL_RE = re.compile(rb"\\([0-7]{1,3})")


class DocumentParseError(ValueError):
    """Raised when an uploaded document cannot be safely parsed."""


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    title: str
    content: str
    source_format: str


def _parse_html(raw_bytes: bytes) -> str:
    html_text = raw_bytes.decode("utf-8", errors="replace")
    try:
        import html2text

        converter = html2text.HTML2Text()
        converter.ignore_links = False
        converter.body_width = 0
        md = converter.handle(html_text).strip()
        if md:
            return md
    except Exception:
        pass
    try:
        import trafilatura

        extracted = trafilatura.extract(html_text, output_format="markdown")
        if extracted and extracted.strip():
            return extracted.strip()
    except Exception:
        pass
    # Last resort HTML tag strip
    return re.sub(r"<[^>]+>", " ", html_text).strip()


def _parse_csv(raw_bytes: bytes, *, delimiter: str = ",") -> str:
    text = raw_bytes.decode("utf-8", errors="replace")
    reader = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    rows = [row for row in reader if any(cell.strip() for cell in row)]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    normalized_rows = [r + [""] * (width - len(r)) for r in rows]
    header = normalized_rows[0]
    lines = [
        "| " + " | ".join(cell.replace("\n", " ").strip() for cell in header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    for row in normalized_rows[1:]:
        lines.append("| " + " | ".join(cell.replace("\n", " ").strip() for cell in row) + " |")
    return "\n".join(lines)


def _parse_docx(raw_bytes: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            total_size = sum(info.file_size for info in zf.infolist())
            if total_size > MAX_DECOMPRESSED_BYTES:
                raise DocumentParseError("DOCX archive exceeds safe decompressed limit")
            if "word/document.xml" not in zf.namelist():
                raise DocumentParseError("Invalid DOCX: missing word/document.xml")
            xml_bytes = zf.read("word/document.xml")
    except zipfile.BadZipFile as exc:
        raise DocumentParseError("Invalid DOCX archive") from exc

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise DocumentParseError("Malformed DOCX XML content") from exc

    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    paragraphs: list[str] = []
    for para in root.findall(".//w:p", ns):
        runs = [node.text for node in para.findall(".//w:t", ns) if node.text]
        text = "".join(runs).strip()
        if not text:
            continue
        style_el = para.find("./w:pPr/w:pStyle", ns)
        style_val = style_el.attrib.get(f"{{{ns['w']}}}val", "") if style_el is not None else ""
        if style_val.lower().startswith("heading"):
            paragraphs.append(f"## {text}")
        else:
            paragraphs.append(text)
    return "\n\n".join(paragraphs).strip()


def _decode_pdf_literal(token: bytes) -> str:
    inner = token[1:-1]
    inner = (
        inner.replace(rb"\n", b"\n")
        .replace(rb"\r", b"\r")
        .replace(rb"\t", b"\t")
        .replace(rb"\(", b"(")
        .replace(rb"\)", b")")
        .replace(rb"\\", b"\\")
    )
    inner = _PDF_OCTAL_RE.sub(lambda m: bytes([int(m.group(1), 8)]), inner)
    if inner.startswith(b"\xfe\xff"):
        return inner[2:].decode("utf-16-be", errors="replace")
    return inner.decode("utf-8", errors="replace")


def _extract_pdf_text_fallback(raw_bytes: bytes) -> str:
    if not raw_bytes.lstrip().startswith(b"%PDF"):
        raise DocumentParseError("Invalid PDF header")
    if b"/Encrypt" in raw_bytes:
        raise DocumentParseError("Encrypted PDF documents are not supported")

    chunks: list[str] = []
    decompressed_total = 0

    def _collect_from_stream(stream_bytes: bytes) -> None:
        text_blocks = _PDF_STRING_RE.findall(stream_bytes)
        if not text_blocks:
            return
        joined = "".join(_decode_pdf_literal(tok) for tok in text_blocks)
        cleaned = " ".join(joined.split())
        if cleaned:
            chunks.append(cleaned)

    streams = _PDF_STREAM_RE.findall(raw_bytes)
    if not streams:
        _collect_from_stream(raw_bytes)
    else:
        for raw_stream in streams:
            candidate = raw_stream
            try:
                decompressed = zlib.decompress(raw_stream)
                decompressed_total += len(decompressed)
                if decompressed_total > MAX_DECOMPRESSED_BYTES:
                    raise DocumentParseError("PDF decompressed stream exceeds safe limit")
                candidate = decompressed
            except zlib.error:
                pass
            _collect_from_stream(candidate)

    return "\n\n".join(chunks).strip()


def _parse_pdf(raw_bytes: bytes) -> str:
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]

        reader = PdfReader(io.BytesIO(raw_bytes))
        if getattr(reader, "is_encrypted", False):
            raise DocumentParseError("Encrypted PDF documents are not supported")
        pages = [page.extract_text() or "" for page in reader.pages]
        joined = "\n\n".join(p.strip() for p in pages if p.strip()).strip()
        if joined:
            return joined
    except ImportError:
        pass
    except DocumentParseError:
        raise
    except Exception as exc:
        raise DocumentParseError(f"Failed to parse PDF: {exc}") from exc

    extracted = _extract_pdf_text_fallback(raw_bytes)
    if not extracted:
        raise DocumentParseError("PDF contains no extractable text")
    return extracted


def parse_document_bytes(
    filename: str,
    raw_bytes: bytes,
    *,
    title_override: str | None = None,
) -> ParsedDocument:
    """Parse uploaded document bytes into normalized Markdown/text."""
    if not raw_bytes:
        raise DocumentParseError("Uploaded file is empty")
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise DocumentParseError(f"Uploaded file exceeds {MAX_UPLOAD_BYTES} bytes limit")

    clean_name = Path(filename or "document.txt").name
    ext = Path(clean_name).suffix.lower() or ".txt"
    if ext not in SUPPORTED_UPLOAD_EXTENSIONS:
        raise DocumentParseError(f"Unsupported document extension: {ext}")

    title = (title_override or "").strip() or clean_name

    if ext in TEXT_EXTENSIONS:
        if b"\x00" in raw_bytes:
            raise DocumentParseError("Binary content is not allowed in text files")
        try:
            content = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DocumentParseError("Text file must be valid UTF-8") from exc
        fmt = "markdown" if ext in {".md", ".markdown"} else ext.lstrip(".")
    elif ext == ".json":
        try:
            parsed_json = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise DocumentParseError("Invalid UTF-8 JSON file") from exc
        content = json.dumps(parsed_json, indent=2, ensure_ascii=False)
        fmt = "json"
    elif ext in {".csv", ".tsv"}:
        content = _parse_csv(raw_bytes, delimiter="\t" if ext == ".tsv" else ",")
        fmt = ext.lstrip(".")
    elif ext in {".html", ".htm", ".xhtml"}:
        content = _parse_html(raw_bytes)
        fmt = "html"
    elif ext == ".docx":
        content = _parse_docx(raw_bytes)
        fmt = "docx"
    elif ext == ".pdf":
        content = _parse_pdf(raw_bytes)
        fmt = "pdf"
    else:
        raise DocumentParseError(f"Unsupported document extension: {ext}")

    normalized = content.replace("\r\n", "\n").replace("\x00", "").strip()
    if not normalized:
        raise DocumentParseError("Document produced no indexable text")
    return ParsedDocument(title=title[:256], content=normalized, source_format=fmt)
