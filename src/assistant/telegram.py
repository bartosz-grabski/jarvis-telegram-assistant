"""Telegram client and update parsing. Messages only ever go to the owner's chat."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

import httpx

MAX_MESSAGE = 4096
MAX_BUTTON_DATA_BYTES = 64
MAX_BUTTON_ANSWER = 200

# httpx logs every URL at INFO, and Telegram URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)


class TelegramError(Exception):
    """A failed call. `status` is None when Telegram gave no answer."""

    def __init__(self, method: str, reason: str, status: int | None = None):
        super().__init__(f"Telegram {method} failed: {reason}")
        self.status = status


@dataclass(frozen=True)
class Button:
    label: str
    data: str

    def __post_init__(self) -> None:
        if not 1 <= len(self.data.encode()) <= MAX_BUTTON_DATA_BYTES:
            raise ValueError(f"Button data must be 1 to {MAX_BUTTON_DATA_BYTES} bytes")


@dataclass(frozen=True)
class Attachment:
    """A photo or file in a Telegram message. The ID works only for this bot."""

    id: str
    name: str  # empty for a photo
    type: str
    album: str = ""  # the same for photos sent together, which arrive as separate messages


@dataclass(frozen=True)
class Incoming:
    update_id: int
    user_id: int
    chat_type: str
    kind: Literal["text", "button", "unsupported"]
    text: str  # the button's data when kind is "button"
    sent_at: datetime  # when the message was sent, or the button tapped
    callback_id: str | None
    message_id: int
    attachment: Attachment | None = None  # if set, `text` is its caption and can be empty


def parse_update(body: dict[str, Any]) -> Incoming | None:
    """None when there is no sender, or the update is not a message or a button tap."""
    attachment = None
    query = body.get("callback_query")
    edited = body.get("edited_message")
    source = query or edited or body.get("message")
    if not source or "from" not in source:
        return None

    if query:
        # Telegram leaves out the message when it is too old.
        message = query.get("message") or {}
        kind, text = "button", query.get("data", "")
        # Telegram doesn't say when a button was tapped; message.date is when it was sent.
        sent_at = datetime.now(UTC)
    else:
        message = source
        text = message.get("text", "")
        if not edited and (attachment := _attachment(message)):
            text = message.get("caption", "")
        kind = "text" if (text or attachment) and not edited else "unsupported"
        sent_at = datetime.fromtimestamp(message["date"], UTC)

    return Incoming(
        update_id=body["update_id"],
        user_id=source["from"]["id"],
        chat_type=message.get("chat", {}).get("type", ""),
        kind=kind,
        text=text,
        sent_at=sent_at,
        callback_id=query["id"] if query else None,
        message_id=message.get("message_id", 0),
        attachment=attachment,
    )


def _attachment(message: dict[str, Any]) -> Attachment | None:
    album = message.get("media_group_id", "")
    if sizes := message.get("photo"):
        largest = max(sizes, key=lambda s: s["width"] * s["height"])
        return Attachment(largest["file_id"], "", "image/jpeg", album)
    document = message.get("document") or {}
    # A GIF is sent as a video, with a document next to it for older apps.
    if not document or "animation" in message:
        return None
    name, type = document.get("file_name", ""), document.get("mime_type", "")
    return Attachment(document["file_id"], name, type, album)


def split_text(text: str, limit: int = MAX_MESSAGE) -> list[str]:
    """Split at line ends where possible. The newline at each such split is dropped."""
    parts = []
    while (fits := _fitting(text, limit)) < len(text):
        newline = text.rfind("\n", 0, fits + 1)
        if newline > 0:
            parts.append(text[:newline])
            text = text[newline + 1 :]
        else:
            parts.append(text[:fits])
            text = text[fits:]
    return [*parts, text]


def _fitting(text: str, limit: int) -> int:
    """How many characters fit, counting in UTF-16 as Telegram does: most emoji count as two."""
    return len(text[:limit].encode("utf-16-le")[: limit * 2].decode("utf-16-le", "ignore"))


def _parts(text: str) -> list[str]:
    """Without blank ones, which Telegram refuses."""
    return [part for part in split_text(text) if part.strip()]


class Telegram:
    def __init__(self, token: str, chat_id: int, http: httpx.AsyncClient):
        self._base_url = f"https://api.telegram.org/bot{token}"
        self._files_url = f"https://api.telegram.org/file/bot{token}"
        self._chat_id = chat_id
        self._http = http

    async def send(self, text: str, buttons: list[list[Button]] | None = None) -> int:
        """Send plain text, split if long. Returns the last message's ID, which has the buttons."""
        # To build a preview, Telegram opens links by itself, which could leak what is in them.
        shared = {"chat_id": self._chat_id, "link_preview_options": {"is_disabled": True}}
        parts = _parts(text) or [text]
        for part in parts[:-1]:
            await self._call("sendMessage", shared | {"text": part})

        last: dict[str, Any] = shared | {"text": parts[-1]}
        if buttons:
            last["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": b.label, "callback_data": b.data} for b in row] for row in buttons
                ]
            }
        return (await self._call("sendMessage", last))["message_id"]

    async def answer_button(self, callback_id: str, text: str = "") -> None:
        """Stop the button's spinner. Telegram shows at most 200 characters, so text is cut."""
        await self._call(
            "answerCallbackQuery",
            {"callback_query_id": callback_id, "text": text[:MAX_BUTTON_ANSWER]},
        )

    async def clear_buttons(self, message_id: int) -> None:
        await self._call(
            "editMessageReplyMarkup",
            {
                "chat_id": self._chat_id,
                "message_id": message_id,
                "reply_markup": {"inline_keyboard": []},
            },
        )

    async def download(self, file_id: str, max_bytes: int) -> bytes | None:
        """The content of a file sent to the bot, or None if it is bigger than `max_bytes`."""
        file = await self._call("getFile", {"file_id": file_id})
        if file.get("file_size", 0) > max_bytes:
            return None
        if not (path := file.get("file_path")):
            raise TelegramError("download", "no file path")
        data = bytearray()
        try:
            async with self._http.stream("GET", f"{self._files_url}/{path}") as response:
                if response.status_code != 200:
                    status = response.status_code
                    raise TelegramError("download", f"status {status}", status)
                async for chunk in response.aiter_bytes():
                    data += chunk
                    if len(data) > max_bytes:
                        return None
        except httpx.HTTPError as error:
            raise TelegramError("download", type(error).__name__) from None
        return bytes(data)

    async def _call(self, method: str, body: dict[str, Any]) -> Any:
        """Errors never include the URL, which contains the token, or Telegram's own text."""
        try:
            response = await self._http.post(f"{self._base_url}/{method}", json=body)
        except httpx.HTTPError as error:
            raise TelegramError(method, type(error).__name__) from None
        if response.status_code != 200:
            raise TelegramError(method, f"status {response.status_code}", response.status_code)
        return response.json()["result"]


async def send_parts(telegram: Telegram, text: str) -> tuple[str, TelegramError | None]:
    """Send a text and return what is left to send, and why. Both are empty if all of it went."""
    parts = _parts(text)
    for number, part in enumerate(parts):
        try:
            await telegram.send(part)
        except TelegramError as error:
            return "\n".join(parts[number:]), error
    return "", None
