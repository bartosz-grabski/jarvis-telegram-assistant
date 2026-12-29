import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from assistant.telegram import (
    Attachment,
    Button,
    Telegram,
    TelegramError,
    parse_update,
    send_parts,
    split_text,
)

TOKEN = "123456:made-up-token"
CHAT_ID = 42

SENDER = {"id": 42, "is_bot": False, "first_name": "Test"}
CHAT = {"id": 42, "type": "private"}
SENT = datetime(2026, 12, 25, 22, 59, tzinfo=UTC)
MESSAGE = {"message_id": 7, "from": SENDER, "chat": CHAT, "date": int(SENT.timestamp())}

TEXT_UPDATE = {"update_id": 1, "message": {**MESSAGE, "text": "watered the plants"}}
PHOTO_UPDATE = {
    "update_id": 2,
    "message": {
        **MESSAGE,
        "photo": [{"file_id": "a", "width": 9, "height": 9}],
        "caption": "a plant",
    },
}
VOICE_UPDATE = {"update_id": 3, "message": {**MESSAGE, "voice": {"file_id": "b"}}}
EDITED_UPDATE = {"update_id": 4, "edited_message": {**MESSAGE, "text": "watered one plant"}}
BUTTON_UPDATE = {
    "update_id": 5,
    "callback_query": {"id": "cb1", "from": SENDER, "message": MESSAGE, "data": "approve:e1"},
}


class FakeApi:
    """Records each request and answers like Telegram, with message IDs 100, 101, ..."""

    def __init__(self, respond: Callable[[httpx.Request], httpx.Response] | None = None):
        self.requests: list[httpx.Request] = []
        self.respond = respond
        http = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))
        self.telegram = Telegram(TOKEN, CHAT_ID, http)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.respond:
            return self.respond(request)
        message_id = 99 + len(self.requests)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": message_id}})

    @property
    def methods(self) -> list[str]:
        return [r.url.path.rsplit("/", 1)[-1] for r in self.requests]

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests]


# Splitting


def test_split_keeps_everything():
    text = "\n".join(f"line {i}" for i in range(2000))
    parts = split_text(text)
    assert len(parts) > 1
    assert all(len(p) <= 4096 for p in parts)
    assert "\n".join(parts) == text


def test_split_handles_one_long_line():
    parts = split_text("x" * 9000)
    assert all(len(p) <= 4096 for p in parts)
    assert "".join(parts) == "x" * 9000


def test_split_leaves_short_text_alone():
    assert split_text("hello\n") == ["hello\n"]
    assert split_text("x" * 4096) == ["x" * 4096]


def test_split_at_a_newline_just_past_the_limit():
    assert split_text("abcd\nef", limit=4) == ["abcd", "ef"]


def test_split_with_only_a_leading_newline_loses_nothing():
    assert "".join(split_text("\n" + "x" * 10, limit=4)) == "\n" + "x" * 10


def test_split_counts_emoji_as_two_and_never_cuts_one():
    parts = split_text("a" + "🌱" * 5000)
    assert all(len(p.encode("utf-16-le")) // 2 <= 4096 for p in parts)
    assert "".join(parts) == "a" + "🌱" * 5000


# Parsing


def test_text_message():
    incoming = parse_update(TEXT_UPDATE)
    assert incoming.kind == "text"
    assert incoming.text == "watered the plants"
    assert (incoming.update_id, incoming.user_id, incoming.message_id) == (1, 42, 7)
    assert incoming.chat_type == "private"
    assert incoming.sent_at == SENT
    assert incoming.sent_at.tzinfo is not None
    assert incoming.callback_id is None


def test_voice_note_and_edited_message_are_unsupported():
    assert parse_update(VOICE_UPDATE).kind == "unsupported"
    assert parse_update(EDITED_UPDATE).kind == "unsupported"


def test_button_uses_the_time_of_the_tap():
    incoming = parse_update(BUTTON_UPDATE)
    assert incoming.kind == "button"
    assert incoming.text == "approve:e1"
    assert incoming.callback_id == "cb1"
    assert (incoming.user_id, incoming.chat_type, incoming.message_id) == (42, "private", 7)
    assert abs(datetime.now(UTC) - incoming.sent_at) < timedelta(minutes=1)


def test_button_without_its_message_has_no_chat():
    query = {"id": "cb1", "from": SENDER, "data": "x"}
    incoming = parse_update({"update_id": 6, "callback_query": query})
    assert (incoming.chat_type, incoming.message_id) == ("", 0)


def test_group_chat_type_is_kept():
    message = {**MESSAGE, "chat": {"id": -5, "type": "group"}, "text": "hi"}
    assert parse_update({"update_id": 7, "message": message}).chat_type == "group"


def test_no_sender_or_no_message_gives_none():
    no_sender = {k: v for k, v in MESSAGE.items() if k != "from"}
    assert parse_update({"update_id": 8, "message": {**no_sender, "text": "hi"}}) is None
    assert parse_update({"update_id": 9, "channel_post": no_sender}) is None
    assert parse_update({"update_id": 10, "my_chat_member": {"from": SENDER, "chat": CHAT}}) is None
    assert parse_update({"update_id": 11}) is None


# Buttons


def test_button_data_is_limited_to_64_bytes():
    assert Button("ok", "x" * 64).data == "x" * 64
    with pytest.raises(ValueError, match="64 bytes"):
        Button("too long", "x" * 65)
    with pytest.raises(ValueError, match="64 bytes"):
        Button("too long in bytes", "ż" * 33)
    with pytest.raises(ValueError, match="64 bytes"):
        Button("empty", "")


# Client


async def test_send_is_plain_text_to_the_owner():
    api = FakeApi()
    assert await api.telegram.send("a *b* <c>") == 100
    assert str(api.requests[0].url) == f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    [body] = api.bodies
    assert body.pop("link_preview_options")
    assert body == {"chat_id": CHAT_ID, "text": "a *b* <c>"}


@pytest.mark.parametrize("buttons", [None, [[Button("Approve", "approve:e1")]]])
async def test_no_part_has_a_link_preview(buttons):
    """Telegram opens a link to preview it, which would send whatever the address contains."""
    api = FakeApi()
    await api.telegram.send("https://example.com/?d=secret\n" * 300, buttons)
    assert len(api.bodies) > 1
    assert all(b["link_preview_options"] == {"is_disabled": True} for b in api.bodies)


async def test_send_parts_returns_what_is_left():
    def fail_second(request: httpx.Request) -> httpx.Response:
        if len(api.requests) == 2:
            return httpx.Response(502)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    api = FakeApi(fail_second)
    text = "a" * 4096 + "b" * 4096 + "c" * 10
    rest, error = await send_parts(api.telegram, text)
    assert error.status == 502
    assert await send_parts(api.telegram, rest) == ("", None)
    assert [b["text"][0] for b in api.bodies] == ["a", "b", "b", "c"]
    assert "".join(b["text"] for b in api.bodies[:1] + api.bodies[2:]) == text


async def test_buttons_go_on_last_part_only():
    api = FakeApi()
    buttons = [[Button("Approve", "approve:e1"), Button("Cancel", "cancel:e1")]]
    message_id = await api.telegram.send("x" * 5000, buttons)

    first, last = api.bodies
    assert first["text"] + last["text"] == "x" * 5000
    assert "reply_markup" not in first
    assert last["reply_markup"] == {
        "inline_keyboard": [
            [
                {"text": "Approve", "callback_data": "approve:e1"},
                {"text": "Cancel", "callback_data": "cancel:e1"},
            ]
        ]
    }
    assert message_id == 101  # the part with the buttons


async def test_blank_parts_are_not_sent():
    """Telegram refuses blank messages, which would lose the buttons too."""
    api = FakeApi()
    await api.telegram.send("x" * 4096 + "\n" * 3, [[Button("Done", "done:n1")]])
    assert [b["text"] for b in api.bodies] == ["x" * 4096]
    assert "reply_markup" in api.bodies[0]


async def test_answer_button():
    api = FakeApi()
    await api.telegram.answer_button("cb1")
    await api.telegram.answer_button("cb1", "y" * 300)
    assert api.methods == ["answerCallbackQuery"] * 2
    assert api.bodies[0] == {"callback_query_id": "cb1", "text": ""}
    assert api.bodies[1]["text"] == "y" * 200


async def test_clear_buttons():
    api = FakeApi()
    await api.telegram.clear_buttons(7)
    assert api.methods == ["editMessageReplyMarkup"]
    assert api.bodies == [
        {"chat_id": CHAT_ID, "message_id": 7, "reply_markup": {"inline_keyboard": []}}
    ]


async def test_error_does_not_leak_token():
    api = FakeApi(lambda request: httpx.Response(500, text=f"failed: {request.url}"))
    with pytest.raises(TelegramError) as caught:
        await api.telegram.send("private words")
    assert "500" in str(caught.value)
    assert caught.value.status == 500
    assert TOKEN not in str(caught.value)
    assert "private words" not in str(caught.value)


async def test_connection_error_does_not_leak_token():
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout(f"timed out: {request.url}", request=request)

    with pytest.raises(TelegramError) as caught:
        await FakeApi(fail).telegram.send("hi")
    assert "ConnectTimeout" in str(caught.value)
    assert caught.value.status is None
    assert TOKEN not in str(caught.value)
    assert caught.value.__suppress_context__


async def test_requests_are_not_logged(caplog):
    caplog.set_level(logging.DEBUG)
    await FakeApi().telegram.send("private words")
    assert TOKEN not in caplog.text
    assert "private words" not in caplog.text


# Photos and files

PDF = {"file_id": "f1", "file_name": "bill.pdf", "mime_type": "application/pdf"}


@pytest.mark.parametrize("caption", ["how much is it?", ""])
def test_pdf_with_and_without_a_caption(caption):
    message = {**MESSAGE, "document": PDF} | ({"caption": caption} if caption else {})
    incoming = parse_update({"update_id": 12, "message": message})
    assert (incoming.kind, incoming.text) == ("text", caption)
    assert incoming.attachment == Attachment("f1", "bill.pdf", "application/pdf")


def test_largest_size_of_a_photo_and_its_album():
    sizes = [{"file_id": id, "width": w, "height": 3} for id, w in (("s", 1), ("l", 9), ("m", 5))]
    message = {**MESSAGE, "photo": sizes, "caption": "which one?", "media_group_id": "a1"}
    incoming = parse_update({"update_id": 15, "message": message})
    assert (incoming.kind, incoming.text) == ("text", "which one?")
    assert incoming.attachment == Attachment("l", "", "image/jpeg", "a1")


def test_file_without_a_name_or_type():
    incoming = parse_update({"update_id": 16, "message": {**MESSAGE, "document": {"file_id": "f"}}})
    assert incoming.attachment == Attachment("f", "", "")


@pytest.mark.parametrize("kind", ["animation", "voice", "video", "sticker"])
def test_what_claude_cannot_see_is_unsupported(kind):
    message = {**MESSAGE, kind: {"file_id": "f1"}, "caption": "x"}
    message |= {"document": {"file_id": "f1"}} if kind == "animation" else {}
    assert parse_update({"update_id": 13, "message": message}).kind == "unsupported"


def test_edited_file_is_unsupported():
    edited = parse_update({"update_id": 14, "edited_message": {**MESSAGE, "document": PDF}})
    assert (edited.kind, edited.attachment) == ("unsupported", None)


def file_api(size: int | None, content: bytes = b"%PDF", status: int = 200) -> FakeApi:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getFile"):
            result = {"file_path": "documents/1.pdf"} | ({"file_size": size} if size else {})
            return httpx.Response(200, json={"ok": True, "result": result})
        assert request.url.path == f"/file/bot{TOKEN}/documents/1.pdf"
        return httpx.Response(status, content=content)

    return FakeApi(respond)


async def test_download():
    assert await file_api(4).telegram.download("f1", 10) == b"%PDF"


async def test_big_download_is_refused():
    api = file_api(11)
    assert await api.telegram.download("f1", 10) is None
    assert api.methods == ["getFile"]
    # Telegram may leave out the size.
    assert await file_api(None, b"x" * 11).telegram.download("f1", 10) is None


async def test_failed_download_does_not_show_the_token():
    with pytest.raises(TelegramError) as caught:
        await file_api(4, status=404).telegram.download("f1", 10)
    assert caught.value.status == 404 and TOKEN not in str(caught.value)
