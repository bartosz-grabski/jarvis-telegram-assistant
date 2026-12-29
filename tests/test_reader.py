import base64
import logging
from io import BytesIO

import httpx2
import pytest
from anthropic import BadRequestError
from googleapiclient.errors import HttpError
from httplib2 import Response
from pypdf import PdfReader

from assistant import contents
from assistant import reader as module
from assistant.config import Limits
from assistant.drive import Folder, NotInFolder
from assistant.reader import READER_PROMPT, Reader, ReadError
from assistant.telegram import TelegramError
from assistant.tools import build_registry
from tests.fakes import FakeDrive, make_pdf, make_picture
from tests.test_agent import REQUEST, FakeClient, reply, text

BILL = make_pdf("Electricity bill", "Total: 214,37")


def http_error(status):
    return HttpError(Response({"status": status}), b"")


class FakeTelegram:
    def __init__(self, content):
        self.content = content

    async def download(self, file_id, max_bytes):
        assert file_id == "tg-file"
        if isinstance(self.content, Exception):
            raise self.content
        return self.content if len(self.content) <= max_bytes else None


def make(*replies, content=BILL, **limits):
    drive = FakeDrive()
    drive.add_pdf("bill", "bill.pdf", "root", content if isinstance(content, bytes) else b"")
    drive.add("sheet", "Plants", "root")
    client = FakeClient(*replies)
    folder = Folder(drive, "root", 15)
    return Reader(drive, folder, FakeTelegram(content), client, Limits(**limits)), client, drive


def sent_pdf(client) -> bytes:
    [message] = client.requests[0]["messages"]
    document, _ = message["content"]
    assert document["source"]["media_type"] == "application/pdf"
    return base64.b64decode(document["source"]["data"])


async def test_question_about_a_file():
    reader, client, _ = make(reply(text("214,37 on page 2.")))
    found = await reader.ask_file("r1", "bill", "What is the total?")
    assert (found.pages, found.answer) == (2, "214,37 on page 2.")
    assert sent_pdf(client) == BILL
    [request] = client.requests
    assert request["messages"][0]["content"][1] == text("What is the total?")
    assert request["system"] == READER_PROMPT
    assert "tools" not in request  # Text in a PDF must not be able to cause a change.


async def test_question_about_an_attachment():
    reader, client, _ = make(reply(text("214,37")))
    assert (await reader.ask_attachment("r1", "tg-file", "Total?")).answer == "214,37"
    assert sent_pdf(client) == BILL


async def test_only_files_in_the_folder_are_read():
    reader, client, drive = make()
    with pytest.raises(NotInFolder):
        await reader.ask_file("r1", "elsewhere", "Total?")
    with pytest.raises(ReadError, match="Plants is a Google Sheet. Use read_sheet"):
        await reader.ask_file("r1", "sheet", "Total?")
    assert drive.downloads == client.requests == []


async def test_big_file_is_refused_before_the_download():
    reader, client, drive = make(content=b"x" * (1024 * 1024 + 1), file_mb=1)
    with pytest.raises(ReadError, match="limit is 1 MB"):
        await reader.ask_file("r1", "bill", "Total?")
    with pytest.raises(ReadError, match="limit is 1 MB"):
        await reader.ask_attachment("r1", "tg-file", "Total?")
    assert drive.downloads == client.requests == []


async def test_long_pdf_is_refused():
    reader, client, _ = make(pdf_pages=1)
    with pytest.raises(ReadError, match="has 2 pages. The limit is 1"):
        await reader.ask_file("r1", "bill", "Total?")
    assert client.requests == []


@pytest.mark.parametrize(
    "content", [b"%PDF-1.7 broken", b"PK\x03\x04 broken", make_pdf("secret", password="pass")]
)
async def test_unreadable_file_is_refused(content):
    reader, client, _ = make(content=content)
    with pytest.raises(ReadError, match="damaged or protected"):
        await reader.ask_file("r1", "bill", "Total?")
    assert client.requests == []


async def test_encrypted_pdf_that_needs_no_password_is_sent_decrypted():
    content = make_pdf("Total: 99", password="owner", opens_without=True)
    assert PdfReader(BytesIO(content)).is_encrypted
    reader, client, _ = make(reply(text("99")), content=content)
    await reader.ask_file("r1", "bill", "Total?")
    plain = PdfReader(BytesIO(sent_pdf(client)))
    assert not plain.is_encrypted and "Total: 99" in plain.pages[0].extract_text()


async def test_slow_check_is_given_up(monkeypatch):
    monkeypatch.setattr(module, "OPEN_SECONDS", 0)
    reader, client, _ = make()
    with pytest.raises(ReadError):
        await reader.ask_file("r1", "bill", "Total?")
    assert client.requests == []


async def test_picture():
    reader, client, _ = make(reply(text("A calathea.")), content=make_picture(60, 40))
    found = await reader.ask_attachment("r1", "tg-file", "Which plant?")
    assert (found.answer, found.pages, found.truncated) == ("A calathea.", None, False)
    [message] = client.requests[0]["messages"]
    block, question = message["content"]
    assert (block["type"], block["source"]["media_type"]) == ("image", "image/jpeg")
    assert question == text("Which plant?")


async def test_long_text_is_cut_and_claude_is_told(monkeypatch):
    monkeypatch.setattr(contents, "MAX_TEXT", 5)
    reader, client, _ = make(reply(text("Notes.")), content="zażółć gęślą".encode())
    assert (await reader.ask_file("r1", "bill", "What is it?")).truncated
    [message] = client.requests[0]["messages"]
    block, question = message["content"]
    source = {"type": "text", "media_type": "text/plain", "data": "zażół"}
    assert (block["type"], block["source"]) == ("document", source)
    assert "only its start" in question["text"]


async def test_google_doc_is_read_as_a_pdf():
    reader, client, drive = make(reply(text("A list.")))
    drive.add("doc", "Notes", "root", "application/vnd.google-apps.document")
    drive.contents["doc"] = BILL
    assert (await reader.ask_file("r1", "doc", "What is it?")).pages == 2
    assert drive.exports == [("doc", "application/pdf")]
    assert sent_pdf(client) == BILL


async def test_size_of_a_google_file_is_not_checked_before_the_export():
    reader, _, drive = make(reply(text("A list.")), file_mb=1)
    drive.add("doc", "Notes", "root", "application/vnd.google-apps.document")
    drive.items[-1]["size"] = str(5 * 1024 * 1024)
    drive.contents["doc"] = BILL
    assert (await reader.ask_file("r1", "doc", "What is it?")).pages == 2


@pytest.mark.parametrize(
    ("file_id", "error", "words"),
    [
        ("doc", http_error(403), "too big for Google to export"),
        ("doc", TimeoutError(), "took too long"),
        ("bill", http_error(500), "didn't send bill.pdf"),
    ],
)
async def test_download_that_fails(monkeypatch, file_id, error, words):
    async def fail(request, seconds):
        raise error

    reader, client, drive = make()
    drive.add("doc", "Notes", "root", "application/vnd.google-apps.document")
    monkeypatch.setattr(module, "call_google", fail)
    with pytest.raises(ReadError, match=words):
        await reader.ask_file("r1", file_id, "What is it?")
    assert client.requests == []


async def test_google_form_is_refused():
    reader, client, drive = make()
    drive.add("form", "Survey", "root", "application/vnd.google-apps.form")
    with pytest.raises(ReadError, match="Survey is a type of Google file"):
        await reader.ask_file("r1", "form", "What is it?")
    assert drive.downloads == drive.exports == client.requests == []


@pytest.mark.parametrize("stop", ["refusal", "max_tokens"])
async def test_unfinished_answer_is_not_used(stop):
    reader, _, _ = make(reply(text("The total is"), stop=stop))
    with pytest.raises(ReadError):
        await reader.ask_file("r1", "bill", "Total?")


async def test_pdf_that_claude_refuses_to_open(caplog):
    answer = httpx2.Response(400, request=REQUEST)
    reader, _, _ = make(BadRequestError("secret text", response=answer, body=None))
    with pytest.raises(ReadError, match="damaged or protected"):
        await reader.ask_file("r1", "bill", "Total?")
    assert "secret text" not in caplog.text


async def test_attachment_that_telegram_does_not_give():
    reader, _, _ = make(content=TelegramError("getFile", "status 400", 400))
    with pytest.raises(ReadError, match="send it again"):
        await reader.ask_attachment("r1", "tg-file", "Total?")


async def test_log_has_no_content(caplog):
    caplog.set_level(logging.INFO)
    reader, _, _ = make(reply(text("214,37")))
    await reader.ask_file("r1", "bill", "private question")
    assert "pages=2" in caplog.text
    assert "214,37" not in caplog.text and "private question" not in caplog.text


@pytest.mark.parametrize("ids", [{}, {"file_id": "a", "attachment_id": "b"}])
async def test_tool_needs_exactly_one_source(ids):
    outcome = await build_registry().call("read_file", {"question": "Total?"} | ids, None)
    assert outcome.is_error and "either file_id or attachment_id" in outcome.content
