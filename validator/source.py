import csv
import re
from codecs import BOM_UTF16_BE, BOM_UTF16_LE
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO, StringIO
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from defusedxml.common import DefusedXmlException
from docx import Document as WordDocument
from docx.opc.exceptions import OpcError
from docx.table import Table
from docx.text.paragraph import Paragraph
from lxml.etree import LxmlError
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from pypdf import PdfReader
from pypdf.errors import PyPdfError

TEXT_FORMATS = {".md", ".markdown", ".txt"}
TABLE_FORMATS = {".csv", ".tsv"}
OFFICE_FORMATS = {".docx", ".xlsx"}
FORMATS = TEXT_FORMATS | TABLE_FORMATS | OFFICE_FORMATS | {".pdf"}
FORMAT_LABEL = "PDF с текстом, Word (DOCX), Excel (XLSX), Markdown, TXT, CSV и TSV"


@dataclass(frozen=True)
class Line:
    coordinate: str
    text: str


@dataclass(frozen=True)
class Document:
    title: str
    filename: str
    digest: str
    lines: list[Line]
    blank_pages: list[int]

    def numbered(self, start: int = 1, end: int = 0) -> str:
        return "\n".join(
            f"{number}: {line.text}"
            for number, line in enumerate(self.lines[start - 1:end or None], start)
        )

    def quote(self, start: int, end: int) -> tuple[str, str]:
        if not 1 <= start <= end <= len(self.lines):
            raise ValueError(f"Строки {start}–{end} вне документа")
        lines = self.lines[start - 1:end]
        quote = "\n".join(line.text for line in lines).strip()
        if not quote:
            raise ValueError("Ссылка ведёт на пустой фрагмент")
        location = lines[0].coordinate
        if start != end:
            location += f" — {lines[-1].coordinate}"
        return location, quote


def decode_text(data: bytes) -> str:
    encoding = "utf-16" if data.startswith((BOM_UTF16_LE, BOM_UTF16_BE)) else "utf-8-sig"
    try:
        text = data.decode(encoding)
    except UnicodeDecodeError as exc:
        raise ValueError("Сохраните текстовый файл в UTF-8 или UTF-16 с BOM") from exc
    if "\x00" in text:
        raise ValueError("Файл должен содержать текст. Проверьте формат и кодировку")
    return text


def table_row(values) -> str:
    cells = [
        " ".join(str(value).splitlines()).strip() if value is not None else "" for value in values
    ]
    while cells and not cells[-1]:
        cells.pop()
    return " | ".join(cells)


def delimited_lines(content: str, suffix: str) -> list[Line]:
    delimiter = "\t" if suffix == ".tsv" else ","
    if suffix == ".csv":
        try:
            delimiter = csv.Sniffer().sniff(content[:8192], delimiters=",;").delimiter
        except csv.Error:
            pass
    reader = csv.reader(StringIO(content, newline=""), delimiter=delimiter, strict=True)
    lines = []
    previous = 0
    try:
        for row in reader:
            start = previous + 1
            end = reader.line_num
            coordinate = f"строка {start}" if start == end else f"строки {start}–{end}"
            lines.append(Line(coordinate, table_row(row)))
            previous = end
    except csv.Error as exc:
        raise ValueError(f"Не удалось прочитать таблицу, строка {reader.line_num}") from exc
    return lines


def word_rows(table: Table):
    seen = set()
    for row in table.rows:
        values = []
        for cell in row.cells:
            if cell._tc in seen:
                values.append("")
                continue
            seen.add(cell._tc)
            values.append(" / ".join(filter(None, (
                block.text.strip() if isinstance(block, Paragraph) else
                " / ".join(filter(None, word_rows(block)))
                for block in cell.iter_inner_content()
            ))))
        yield table_row(values)


def word_lines(data: bytes) -> tuple[str, list[Line]]:
    document = WordDocument(BytesIO(data))
    lines = []
    paragraph = table = 0
    for block in document.iter_inner_content():
        if isinstance(block, Paragraph):
            paragraph += 1
            for i, text in enumerate(block.text.split("\n"), 1):
                lines.append(Line(f"абзац {paragraph}, строка {i}", text))
        else:
            table += 1
            lines.extend(
                Line(f"таблица {table}, строка {number}", text)
                for number, text in enumerate(word_rows(block), 1)
            )
    return document.core_properties.title, lines


def excel_lines(data: bytes) -> tuple[str, list[Line]]:
    workbook = load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
    try:
        lines = []
        for sheet in workbook.worksheets:
            sheet.reset_dimensions()
            for number, row in enumerate(sheet.values, 1):
                text = table_row(row)
                if text:
                    lines.append(Line(f"лист «{sheet.title}», строка {number}", text))
        return workbook.properties.title, lines
    finally:
        workbook.close()


def office_lines(data: bytes, suffix: str) -> tuple[str, list[Line]]:
    try:
        with ZipFile(BytesIO(data)) as archive:
            files = archive.infolist()
            if len(files) > 4096 or sum(item.file_size for item in files) > 64 * 1024 * 1024:
                raise ValueError("Распакованный документ слишком большой для проверки.")
            if any(item.flag_bits & 1 for item in files):
                raise ValueError("Передайте документ без пароля.")
        return word_lines(data) if suffix == ".docx" else excel_lines(data)
    except (
        BadZipFile, OpcError, InvalidFileException, LxmlError, ParseError,
        DefusedXmlException, KeyError, IndexError, TypeError, OSError,
    ) as exc:
        kind = suffix[1:].upper()
        raise ValueError(
            f"Не удалось прочитать {kind}. Проверьте, что файл открывается и не защищён паролем."
        ) from exc


def read_document(path: Path) -> Document:
    suffix = path.suffix.lower()
    if suffix not in FORMATS:
        raise ValueError(f"Выберите один из поддерживаемых форматов — {FORMAT_LABEL}.")
    data = path.read_bytes()
    title = path.stem
    blank_pages = []
    if suffix in TEXT_FORMATS:
        raw_lines = decode_text(data).splitlines()
        lines = [Line(f"строка {i}", text) for i, text in enumerate(raw_lines, 1)]
        title = next(
            (match[1] for line in raw_lines if (match := re.match(r"^#\s+(.+)", line))),
            path.stem,
        )
    elif suffix in TABLE_FORMATS:
        lines = delimited_lines(decode_text(data), suffix)
    elif suffix in OFFICE_FORMATS:
        title, lines = office_lines(data, suffix)
    else:
        lines = []
        try:
            reader = PdfReader(BytesIO(data))
            if reader.is_encrypted and not reader.decrypt(""):
                raise ValueError("Передайте PDF без пароля")
            for page_number, page in enumerate(reader.pages, 1):
                raw_lines = (page.extract_text(extraction_mode="layout") or "").splitlines()
                if not any(line.strip() for line in raw_lines):
                    blank_pages.append(page_number)
                lines.extend(
                    Line(f"стр. {page_number}, строка текста {i}", text)
                    for i, text in enumerate(raw_lines, 1)
                )
            if lines:
                title = (reader.metadata.title if reader.metadata else None) or path.stem
        except PyPdfError as exc:
            raise ValueError(f"Не удалось прочитать PDF: {exc}") from exc
    if not any(line.text.strip() for line in lines):
        detail = " Для PDF-скана сначала распознайте текст." if suffix == ".pdf" else ""
        raise ValueError("В документе нет извлекаемого текста." + detail)
    title = (title or "").strip() or path.stem
    return Document(title, path.name, sha256(data).hexdigest(), lines, blank_pages)
