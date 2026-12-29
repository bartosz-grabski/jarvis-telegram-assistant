"""Turns a file into what Claude can read: a PDF, a picture or text. The type is found from the
content, because names and declared types can be wrong."""

import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, time
from io import BytesIO
from typing import Any, Literal
from xml.etree.ElementTree import Element

from defusedxml import ElementTree
from openpyxl import load_workbook
from PIL import Image, ImageOps, UnidentifiedImageError
from pypdf import PdfReader, PdfWriter

# Claude shrinks anything longer than this itself.
LONGEST_SIDE = 2576
# Opening a picture takes memory for every pixel, and the service has 512 MB. An ordinary JPEG,
# such as a phone photo, needs less because it can be opened at half its size.
MAX_MEGAPIXELS, MAX_JPEG_MEGAPIXELS = 16, 50
MAX_TEXT = 200_000  # characters
MAX_UNPACKED = 60 * 1024 * 1024  # a small Office file can unpack to far more than it seems
MAX_XML = 8 * 1024 * 1024  # for one part of it, which takes many times its size in memory

CHARACTERS = {"tab": "\t", "br": "\n", "cr": "\n", "noBreakHyphen": "-"}
# Settings, which can also contain a "tab", and a second copy of a text box for older programs.
NOT_TEXT = {"pPr", "rPr", "Fallback"}

UNREADABLE = "This file can't be read. It may be damaged or protected with a password."
UNKNOWN = (
    "This type of file can't be read. PDFs, pictures (JPEG, PNG, WebP, GIF), text files, and "
    "Word, Excel and PowerPoint files (docx, xlsx, pptx) can be."
)


class ReadError(Exception):
    """The file can't be used. The message is written for Claude."""


@dataclass(frozen=True)
class Content:
    kind: Literal["pdf", "picture", "text"]
    data: bytes  # UTF-8 for text
    pages: int | None = None  # only for a PDF
    truncated: bool = False  # only the start of a long text is kept


def open_file(data: bytes) -> Content:
    """Raises ReadError if Claude can't use the file."""
    try:
        if b"%PDF-" in data[:1024]:
            return _pdf(data)
        if data.startswith(b"PK\x03\x04"):
            return _text(_office(data))
        try:
            return Content("picture", _jpeg(data))
        except UnidentifiedImageError:
            return _text(_decode(data))
    except ReadError:
        raise
    except Exception as error:
        raise ReadError(UNREADABLE) from error


def _text(text: str) -> Content:
    if not text.strip():
        raise ReadError("There is no text in this file.")
    return Content("text", text[:MAX_TEXT].encode(), truncated=len(text) > MAX_TEXT)


def _pdf(data: bytes) -> Content:
    """Without encryption, which Claude doesn't accept.

    Many invoices and statements are encrypted but open without a password.
    """
    reader = PdfReader(BytesIO(data))
    pages = len(reader.pages)
    if reader.is_encrypted:
        plain = BytesIO()
        PdfWriter(clone_from=reader).write(plain)
        data = plain.getvalue()
    return Content("pdf", data, pages)


def _jpeg(data: bytes) -> bytes:
    """The picture upright, no bigger than Claude uses, and without data such as its location."""
    with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP", "GIF"]) as image:
        is_jpeg = image.format in ("JPEG", "MPO")  # MPO is how some phones save a JPEG
        light = is_jpeg and not image.info.get("progressive")
        limit = MAX_JPEG_MEGAPIXELS if light else MAX_MEGAPIXELS
        if image.width * image.height > limit * 1_000_000:
            raise ReadError(f"This picture is too large. The limit is {limit} megapixels.")
        image.draft(None, (LONGEST_SIDE, LONGEST_SIDE))  # does nothing if it isn't a JPEG
        if image.mode.startswith("I"):  # 16 bits per pixel, as in some scans
            image = image.convert("I").point(lambda value: value * (1 / 256)).convert("L")
        elif image.mode not in ("RGB", "RGBA", "L", "CMYK") or "transparency" in image.info:
            image = image.convert("RGBA")
        image.thumbnail((LONGEST_SIDE, LONGEST_SIDE))
        image = ImageOps.exif_transpose(image)
        if image.mode == "RGBA":
            image = Image.alpha_composite(Image.new("RGBA", image.size, "white"), image)
        jpeg = BytesIO()
        image.convert("RGB").save(jpeg, "JPEG", quality=90, exif=b"")
        return jpeg.getvalue()


def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    if b"\0" in data:
        raise ReadError(UNKNOWN)
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Polish text from older Windows programs, such as a CSV saved by Excel.
        return data.decode("cp1250", "replace")


# Office files


def _office(data: bytes) -> str:
    with zipfile.ZipFile(BytesIO(data)) as archive:
        if sum(part.file_size for part in archive.infolist()) > MAX_UNPACKED:
            raise ReadError("This file is too big once it is unpacked.")
        names = set(archive.namelist())
        if "word/document.xml" in names:
            return _word(archive, names)
        if "ppt/presentation.xml" in names:
            return _slides(archive, names)
    if "xl/workbook.xml" in names:
        return _workbook(data)
    raise ReadError(UNKNOWN)


def _word(archive: zipfile.ZipFile, names: set[str]) -> str:
    texts = [_xml_text(archive, "word/document.xml")]
    for name in sorted(names):
        kind = re.fullmatch(r"word/(header|footer|footnotes|endnotes)\d*\.xml", name)
        # A file often has the same header several times, for example for the first page.
        if kind and (text := _xml_text(archive, name)) and f"[{kind[1]}]\n{text}" not in texts:
            texts.append(f"[{kind[1]}]\n{text}")
    return "\n".join(texts)


def _slides(archive: zipfile.ZipFile, names: set[str]) -> str:
    found = [m for n in names if (m := re.fullmatch(r"ppt/slides/slide(\d+)\.xml", n))]
    # In the order they were made, which is nearly always the order they are shown in.
    found.sort(key=lambda m: int(m[1]))
    texts = [(m[1], _xml_text(archive, m[0])) for m in found]
    if not any(text for _, text in texts):
        return ""
    return "\n".join(f"Slide {number}\n{text}" for number, text in texts)


def _xml_text(archive: zipfile.ZipFile, name: str) -> str:
    """The text of one part of a Word or PowerPoint file, without empty lines."""
    if archive.getinfo(name).file_size > MAX_XML:
        raise ReadError("This file has too much content to read. Saving it as a PDF may help.")
    text = _node_text(ElementTree.fromstring(archive.read(name)))
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def _node_text(node: Element) -> str:
    # Word and PowerPoint use the same names here, in different namespaces.
    kind = node.tag.rpartition("}")[2]
    if kind == "t":
        return node.text or ""
    if kind in CHARACTERS:
        return CHARACTERS[kind]
    if kind in NOT_TEXT:
        return ""
    if kind == "tr":
        cells = [" ".join(_node_text(cell).split()) for cell in _cells(node)]
        return " | ".join(cells) + "\n"
    text = "".join(_node_text(child) for child in node)
    if kind == "p":
        return f"{text}\n"
    return f"\n{text}\n" if kind == "txbxContent" else text  # a text box inside a paragraph


def _cells(row: Element) -> Iterator[Element]:
    """Also those inside a content control, for example a filled-in form field."""
    for child in row:
        if child.tag.endswith("}tc"):
            yield child
        else:
            yield from _cells(child)


def _workbook(data: bytes) -> str:
    # Values and formulas can't be read together. A formula has no value if the file was never
    # opened in a spreadsheet program.
    values = load_workbook(BytesIO(data), read_only=True, data_only=True)
    formulas = load_workbook(BytesIO(data), read_only=True)
    lines, size = [], 0
    for sheet, same in zip(values.worksheets, formulas.worksheets, strict=True):
        lines.append(f"Tab: {sheet.title}")
        for tab in (sheet, same):
            tab.reset_dimensions()  # Some programs save a wrong size, which would hide cells.
        for row in zip(sheet.iter_rows(), same.iter_rows(), strict=True):
            cells = [
                f"{typed.coordinate}: {_shown(cell.value, typed.value)}"
                for cell, typed in zip(*row, strict=True)
                if typed.value is not None
            ]
            if cells:
                lines.append(" | ".join(cells))
                size += len(lines[-1])
            if size > MAX_TEXT:
                return "\n".join(lines)
    return "\n".join(lines) if size else ""


def _shown(value: Any, typed: Any) -> str:
    if value is None:
        return f"{getattr(typed, 'text', typed)} (formula, not calculated)"
    if isinstance(value, datetime) and value.time() == time():
        value = value.date()
    return value.isoformat() if isinstance(value, date | time) else str(value)
