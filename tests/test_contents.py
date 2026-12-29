"""Opening files: what Claude gets for each type."""

import zipfile
from datetime import date
from io import BytesIO

import pytest
from openpyxl import Workbook
from PIL import Image

from assistant import contents
from assistant.contents import ReadError, open_file
from tests.fakes import make_picture

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'


def office(**parts: str) -> bytes:
    data = BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name.replace("__", "/") + ".xml", content)
    return data.getvalue()


def picture(data: bytes) -> Image.Image:
    content = open_file(data)
    assert (content.kind, content.pages) == ("picture", None)
    image = Image.open(BytesIO(content.data))
    assert image.format == "JPEG"
    return image


@pytest.mark.parametrize("format", ["JPEG", "PNG", "WEBP", "GIF"])
def test_picture_formats(format):
    assert picture(make_picture(60, 40, format=format)).size == (60, 40)


def test_big_picture_is_shrunk():
    assert picture(make_picture(4000, 2000)).size == (2576, 1288)


def test_phone_photo_is_turned_upright_and_loses_its_metadata():
    image = picture(make_picture(60, 40, exif={0x0112: 6, 0x010F: "Phone"}))
    assert image.size == (40, 60)
    assert not image.getexif()


def test_transparent_picture_gets_a_white_background():
    data = BytesIO()
    Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(data, "PNG")
    assert picture(data.getvalue()).getpixel((5, 5)) == (255, 255, 255)


@pytest.mark.parametrize("mode", ["L", "RGB"])
def test_one_transparent_colour_becomes_white(mode):
    data, black = BytesIO(), 0 if mode == "L" else (0, 0, 0)
    Image.new(mode, (10, 10), black).save(data, "PNG", transparency=black)
    assert picture(data.getvalue()).getpixel((5, 5)) == (255, 255, 255)


def test_16_bit_scan_keeps_its_greys():
    data = BytesIO()
    Image.new("I;16", (10, 10), 30000).save(data, "PNG")
    assert abs(picture(data.getvalue()).getpixel((5, 5))[0] - 30000 // 256) <= 1


def test_picture_with_too_many_pixels_is_refused(monkeypatch):
    monkeypatch.setattr(contents, "MAX_MEGAPIXELS", 0)
    with pytest.raises(ReadError, match="too large"):
        open_file(make_picture(10, 10, format="PNG"))


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "cp1250"])
def test_text_in_polish_encodings(encoding):
    content = open_file("data;zażółć gęślą jaźń".encode(encoding))
    assert (content.kind, content.data.decode()) == ("text", "data;zażółć gęślą jaźń")


def test_word():
    document = f"""<w:document {W}><w:body>
      <w:p><w:r><w:t>Umowa</w:t><w:tab/><w:t>nr 7</w:t></w:r></w:p>
      <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Czynsz</w:t></w:r></w:p></w:tc>
      <w:tc><w:p><w:r><w:t>2500</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
      <w:sdt><w:sdtContent><w:p><w:r><w:t>Podpis</w:t></w:r></w:p></w:sdtContent></w:sdt>
    </w:body></w:document>"""
    data = open_file(office(word__document=document)).data.decode()
    assert data == "Umowa\tnr 7\nCzynsz | 2500\nPodpis"


def test_slides_in_number_order():
    def slide(words):
        return f"<s {A}><a:p><a:r><a:t>{words}</a:t></a:r></a:p></s>"

    data = office(
        ppt__presentation="<p/>",
        ppt__slides__slide10=slide("last"),
        ppt__slides__slide2=slide("first"),
    )
    assert open_file(data).data.decode() == "Slide 2\nfirst\nSlide 10\nlast"


def test_word_breaks_text_boxes_and_form_fields():
    box = "<w:txbxContent><w:p><w:r><w:t>2500</w:t></w:r></w:p></w:txbxContent>"
    document = f"""<w:document {W} xmlns:mc="mc"><w:body>
      <w:p><w:pPr><w:tabs><w:tab w:val="left"/></w:tabs></w:pPr>
        <w:r><w:t>KR</w:t><w:noBreakHyphen/><w:t>4471</w:t><w:cr/><w:t>12</w:t></w:r></w:p>
      <w:p><w:r><w:t>Kwota</w:t></w:r><mc:AlternateContent><mc:Choice>{box}</mc:Choice>
        <mc:Fallback>{box}</mc:Fallback></mc:AlternateContent></w:p>
      <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Czynsz</w:t></w:r></w:p></w:tc>
        <w:sdt><w:sdtContent><w:tc><w:p><w:r><w:t>2600</w:t></w:r></w:p>
          <w:tbl><w:tr><w:tc><w:p><w:r><w:t>brutto</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
        </w:tc></w:sdtContent></w:sdt></w:tr></w:tbl>
    </w:body></w:document>"""
    data = open_file(office(word__document=document)).data.decode()
    assert data == "KR-4471\n12\nKwota\n2500\nCzynsz | 2600 brutto"


def test_word_headers_and_footnotes():
    def part(words):
        return f"<w:x {W}><w:p><w:r><w:t>{words}</w:t></w:r></w:p></w:x>"

    data = office(
        word__document=part("Umowa"),
        word__header1=part("KR-4471"),
        word__header2=part("KR-4471"),
        word__footnotes=part("bez VAT"),
        word__styles=part("not text"),
    )
    assert open_file(data).data.decode() == "Umowa\n[footnotes]\nbez VAT\n[header]\nKR-4471"


def test_line_break_on_a_slide():
    slide = f"<s {A}><a:p><a:r><a:t>12</a:t></a:r><a:br/><a:r><a:t>50</a:t></a:r></a:p></s>"
    data = office(ppt__presentation="<p/>", ppt__slides__slide1=slide)
    assert open_file(data).data.decode() == "Slide 1\n12\n50"


def test_slides_with_only_pictures():
    with pytest.raises(ReadError, match="no text"):
        open_file(office(ppt__presentation="<p/>", ppt__slides__slide1="<s/>"))


def test_too_much_xml_is_refused(monkeypatch):
    monkeypatch.setattr(contents, "MAX_XML", 100)
    with pytest.raises(ReadError, match="too much content"):
        open_file(office(word__document="x" * 200))


def test_excel_formula_that_was_never_calculated():
    book, data = Workbook(), BytesIO()
    book.active.append([2, 3])
    book.active["B2"] = "=SUM(A1:B1)"
    book.save(data)
    assert "B2: =SUM(A1:B1) (formula, not calculated)" in open_file(data.getvalue()).data.decode()


def test_excel_with_a_wrong_size():
    book, data, changed = Workbook(), BytesIO(), BytesIO()
    for number in range(3):
        book.active.append([number, "x"])
    book.save(data)
    with zipfile.ZipFile(data) as old, zipfile.ZipFile(changed, "w") as new:
        for name in old.namelist():
            assert name != "xl/worksheets/sheet1.xml" or b'ref="A1:B3"' in old.read(name)
            new.writestr(name, old.read(name).replace(b'ref="A1:B3"', b'ref="A1"'))
    assert "A3: 2 | B3: x" in open_file(changed.getvalue()).data.decode()


def test_excel():
    book, data = Workbook(), BytesIO()
    book.active.title = "Wydatki"
    book.active.append(["Data", "Kwota"])
    book.active.append([date(2026, 12, 25), 12.5])
    book.save(data)
    assert open_file(data.getvalue()).data.decode() == (
        "Tab: Wydatki\nA1: Data | B1: Kwota\nA2: 2026-12-25 | B2: 12.5"
    )


def test_file_that_unpacks_to_too_much_is_refused(monkeypatch):
    monkeypatch.setattr(contents, "MAX_UNPACKED", 1000)
    with pytest.raises(ReadError, match="too big once it is unpacked"):
        open_file(office(word__document="x" * 2000))


@pytest.mark.parametrize("data", [b"\0\1\2 a video", office(other="<x/>")])
def test_unknown_type_is_named_as_such(data):
    with pytest.raises(ReadError, match="type of file can't be read"):
        open_file(data)


@pytest.mark.parametrize("data", [b"", b" \n "])
def test_empty_file(data):
    with pytest.raises(ReadError, match="no text"):
        open_file(data)


def test_damaged_picture():
    with pytest.raises(ReadError, match="damaged"):
        open_file(make_picture(300, 300)[:600])


@pytest.mark.parametrize(
    "entities",
    [
        '<!ENTITY a "hidden">',
        '<!ENTITY b "ha"><!ENTITY a "&b;&b;&b;&b;">',
        '<!ENTITY a SYSTEM "file:///etc/hosts">',
    ],
    ids=["entity", "nested", "file"],
)
def test_harmful_xml_is_refused(entities):
    document = (
        f"<!DOCTYPE w:document [{entities}]><w:document {W}><w:body><w:p><w:r>"
        "<w:t>Rent &a;</w:t></w:r></w:p></w:body></w:document>"
    )
    with pytest.raises(ReadError):
        open_file(office(word__document=document))
