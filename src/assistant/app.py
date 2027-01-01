"""The HTTP service: messages and buttons from Telegram, queued runs, and the every-minute tick."""

import asyncio
import hmac
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from google.auth.exceptions import TransportError
from googleapiclient.errors import HttpError

from assistant.calendars import Calendars, TryAgain, unconfirmed
from assistant.config import Settings
from assistant.creator import Creator, HeadersNotSaved, SignInNeeded
from assistant.models import Notice, PendingEvent, PendingFile, Prompt, Run
from assistant.queue import Queue, decode
from assistant.runner import Runner, RunRequest
from assistant.schedules import HANDLED, NotSaved, Schedules
from assistant.sheets import ALREADY_HANDLED, Sheets
from assistant.store import Claimed, Store
from assistant.telegram import Incoming, Telegram, TelegramError, parse_update

NEW_CHAT = {"/new", "new chat"}
TEXT_ONLY = (
    "I can read text, photos and files. I don't see voice notes, videos, stickers or changes to "
    "earlier messages."
)
FILE_ONLY = "(a photo or file without a message)"
EXPIRED = "That button has expired or was already used."
BUSY = "I'm still working on your first tap."

# Google asks for both pages before the sign-in for creating files can be published.
PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
</head>
<body>
{body}
</body>
</html>
"""
HOME = PAGE.format(
    title="Jarvis",
    body="""\
<h1>Jarvis</h1>
<p>Jarvis is a private assistant for one person. In a Telegram chat, it keeps that person's Google
Sheets up to date, creates new sheets when asked, reads and changes events in Google Calendar, and
sends reminders. It is not open to other users.</p>
<p>It asks for a Google sign-in only to create sheets in its user's Google Drive. With that
sign-in, it can only create files, and edit the files it created.</p>
<p><a href="/privacy">Privacy policy</a></p>""",
)
PRIVACY = PAGE.format(
    title="Jarvis: privacy policy",
    body="""\
<h1>Privacy policy</h1>
<p>Jarvis is a private assistant for one person, who is its only user.</p>
<h2>Google data</h2>
<p>With the Google sign-in, Jarvis can only create files, and edit the files it created that way.
The sign-in gives no access to anything else in Google Drive. Jarvis can also read and edit the
files in a folder, and the events in the calendars that its user shares with its own Google
account.</p>
<h2>How data is used</h2>
<p>Messages, file contents and events are used only to answer the user, update files and calendars,
and send reminders. They are processed by:</p>
<ul>
<li>Anthropic's Claude, which works out what to do and writes the answers. It gets the
messages, and the parts of files and the events that are read to answer them;</li>
<li>Google Cloud, which runs Jarvis and stores its chats, reminders, notes, log of edits, and the
changes that it asks about with buttons. The chats include what was read to answer, such as parts
of files, and the descriptions and guests of events. For a reminder about an event, it stores the
IDs of the event and its calendar, and the title, place and times. For a change to an event, it
stores those IDs, the title and the new values, or the whole new series if a series is split;</li>
<li>Telegram, which carries the messages, also reminders and questions about events.</li>
</ul>
<p>Chats, sent reminders and the changes it asked about aren't deleted automatically.</p>
<p>If the user confirms a change to an event with guests, or its deletion, Google emails the guests.
</p>
<p>Nothing is sold, or shared for advertising.</p>
<h2>Ending access</h2>
<p>The sign-in can be revoked at any time at
<a href="https://myaccount.google.com/permissions">https://myaccount.google.com/permissions</a>. In
Google Drive and Google Calendar, the user can stop sharing the folder and the calendars.</p>
<p><a href="/">About Jarvis</a></p>""",
)

type VerifyToken = Callable[[str, str], Mapping[str, Any]]

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Answer:
    """What a button tap leads to. A popup disappears; a message stays, and Claude is told."""

    message: str = ""
    popup: str = ""
    keep_buttons: bool = False
    details: str = ""  # for Claude instead of the message
    label: str = ""  # the button's text, if it isn't the action's name


class Chat:
    """Handles what the owner sends. Claude is used only for messages, through the queue."""

    def __init__(
        self,
        telegram: Telegram,
        queue: Queue,
        store: Store,
        sheets: Sheets,
        schedules: Schedules,
        creator: Creator,
        clock: Callable[[], datetime],
        zone: ZoneInfo,
        calendars: Calendars,
    ) -> None:
        self._telegram = telegram
        self._queue = queue
        self._store = store
        self._sheets = sheets
        self._schedules = schedules
        self._creator = creator
        self._clock = clock
        self._zone = zone
        self._calendars = calendars
        self._last_album = ""
        self._actions: dict[str, Callable[[str, Incoming], Awaitable[Answer]]] = {
            "approve": self._approve,
            "cancel": self._cancel,
            "create": self._create,
            "change": self._change,
            "confirm": self._carry_out,
            "delete": self._carry_out,
            "keep": self._keep,
            "choice": self._choice,
            "done": self._done,
            "snooze": self._snooze,
            "tomorrow": self._snooze,
            "stop": self._stop,
        }

    async def receive(self, incoming: Incoming) -> None:
        """Raises only if nothing was done, so that Telegram sends it again."""
        if incoming.kind == "button":
            await self._tapped(incoming)
        elif incoming.kind == "unsupported":
            await self._quietly(self._telegram.send(TEXT_ONLY))
        elif incoming.text.strip().casefold() in NEW_CHAT:
            await self._store.end_conversation()
            await self._store.take_note()  # It belongs to the old chat, and can quote files.
            await self._quietly(self._telegram.send("Started a new chat."))
        else:
            run_id = f"tg-{incoming.update_id}"
            text = incoming.text or FILE_ONLY
            await self._enqueue(
                RunRequest(run_id, text, incoming.sent_at, "chat", incoming.attachment)
            )

    async def _enqueue(self, request: RunRequest) -> bool:
        """False if it was already queued."""
        # Looked up first, because the new run can start as soon as it is queued.
        running = await self._running()
        added = await self._queue.add(request)
        # Photos sent together arrive one by one. One notice, or none, is enough for all of them.
        album = request.attachment.album if request.attachment else ""
        same_album = bool(album) and album == self._last_album
        self._last_album = album
        if added and not same_album and running and running.id != request.run_id:
            since = f"{running.started_at.astimezone(self._zone):%H:%M}"
            step = f" (now at: {running.step.replace('_', ' ')})" if running.step else ""
            name = f'"{running.request}", sent to me' if running.request else "your request"
            text = f"I'm still working on {name} at {since}{step}. Yours is in the queue."
            await self._quietly(self._telegram.send(text))
        return added

    async def _running(self) -> Run | None:
        try:
            return await self._store.active_run(self._clock())
        except Exception as error:
            log.warning("Running requests were not checked: %s", type(error).__name__)
            return None

    async def _quietly(self, call: Awaitable[Any], level: int = logging.WARNING) -> None:
        """For Telegram calls after the work is done: a failure must not repeat the work."""
        try:
            await call
        except TelegramError as error:
            log.log(level, "%s", error)

    # Buttons

    async def _tapped(self, incoming: Incoming) -> None:
        name, _, id = incoming.text.partition(":")
        action = self._actions.get(name)
        answer = await action(id, incoming) if action and id else Answer(popup=EXPIRED)
        await self._quietly(self._telegram.answer_button(incoming.callback_id or "", answer.popup))
        if answer.message:
            await self._quietly(self._telegram.send(answer.message), logging.ERROR)
            said = answer.details or answer.message
            label = answer.label or name.capitalize()
            await self._tell_claude(f'They tapped {label}. The app said: "{said}"')
        if not answer.keep_buttons:
            await self._quietly(self._telegram.clear_buttons(incoming.message_id))

    async def _tell_claude(self, text: str) -> None:
        try:
            await self._store.add_note(text)
        except Exception as error:
            log.warning("Note about a button was not saved: %s", type(error).__name__)

    async def _approve(self, id: str, _: Incoming) -> Answer:
        run_id = f"approve:{id}"
        try:
            result = await self._sheets.approve(run_id, id)
        except Exception as error:
            log.warning("Approve %s failed: %s", id, type(error).__name__)
            outcome = await self._sheets.outcome(run_id)
            return Answer(f"Something went wrong. {outcome} If it's still needed, ask me again.")
        if result.detail == ALREADY_HANDLED:
            return Answer(popup=EXPIRED)
        # The message with the buttons already shows the exact change.
        return Answer(result.brief or result.detail, details=result.detail)

    async def _cancel(self, id: str, _: Incoming) -> Answer:
        if not await self._sheets.cancel(id):
            return Answer(popup=EXPIRED)
        return Answer("Cancelled. Nothing was changed.")

    async def _create(self, id: str, incoming: Incoming) -> Answer:
        tap = incoming.callback_id or ""
        request = await self._store.claim_file_request(id, "approved", self._clock(), tap)
        if request is None:
            return self._not_claimed(await self._store.get_file_request(id), tap)
        # If this never ends, /tick finds the unfinished claim and tells the user.
        answer = await self._create_file(request, tap)
        await self._finish(request)
        return answer

    async def _finish(self, claimed: Claimed) -> None:
        """The work is over even if this fails. Then /tick reports it once more."""
        try:
            await self._store.finish_claim(claimed)
        except Exception as error:
            log.warning("Button %s was not closed: %s", claimed.id, type(error).__name__)

    async def _create_file(self, request: PendingFile, tap: str) -> Answer:
        try:
            file = await self._creator.create_sheet(request.name, request.headers)
        except SignInNeeded as error:
            return await self._not_created(request, tap, str(error))
        except HeadersNotSaved as error:
            log.warning("Headers of a new sheet were not saved")
            return Answer(f"{error} {_link(error.file.id)}")
        except Exception as error:
            log.warning("Create %s failed: %s", request.id, type(error).__name__)
            if isinstance(error, HttpError) and error.status_code < 500:
                reason = "Google refused to create the sheet."
                return await self._not_created(request, tap, reason)
            return Answer(
                f"I couldn't confirm whether {request.name} was created. "
                "Please check the folder before asking again."
            )
        return Answer(f"Created {file.name}. {_link(file.id)}")

    async def _not_created(self, request: PendingFile, tap: str, reason: str) -> Answer:
        """Nothing exists yet, so the button can work again."""
        save = self._store.save_file_request(_put_back(request, tap))
        return await self._try_again(save, request.id, f"{reason} Nothing was created.", "Create")

    async def _change(self, id: str, incoming: Incoming) -> Answer:
        request = await self._store.claim_file_request(id, "cancelled", self._clock())
        if request is None:
            known = await self._store.get_file_request(id)
            return self._not_claimed(known, incoming.callback_id or "")
        # Named here because Claude may see only this message, in a new chat.
        columns = ", ".join(request.headers)
        return Answer(f"What should I change in the new sheet {request.name} ({columns})?")

    async def _carry_out(self, id: str, incoming: Incoming) -> Answer:
        """Confirm and Delete."""
        tap = incoming.callback_id or ""
        request = await self._store.claim_event_request(id, "approved", self._clock(), tap)
        if request is None:
            return self._not_claimed(await self._store.get_event_request(id), tap)
        # If this never ends, /tick finds the unfinished claim and tells the user.
        try:
            answer = Answer(await self._calendars.carry_out(request))
        except TryAgain as error:
            answer = await self._not_carried_out(request, tap, str(error))
        except Exception as error:
            log.warning("Button %s failed: %s", id, type(error).__name__)
            answer = Answer(unconfirmed(request))
        await self._finish(request)
        return answer

    def _not_claimed(self, known: PendingEvent | PendingFile | Notice | None, tap: str) -> Answer:
        """For a tap that does nothing. The buttons stay as long as they may work again."""
        if known is None:
            return Answer(popup=EXPIRED)
        # After a failed tap that Telegram delivers again, the buttons must still work.
        if tap in known.failed_taps:
            return Answer(popup=EXPIRED, keep_buttons=True)
        # If the first tap fails, its message says to tap again. Perhaps it just did.
        waiting = not known.used if isinstance(known, Notice) else known.status == "waiting"
        working = not waiting and known.claimed_at is not None
        put_back = waiting and known.expires_at > self._clock()
        if working or put_back:
            return Answer(popup=BUSY, keep_buttons=True)
        return Answer(popup=EXPIRED)

    async def _not_carried_out(self, request: PendingEvent, tap: str, reason: str) -> Answer:
        """Nothing was sent, so the button can work again, until the same time as before."""
        save = self._store.save_event_request(_put_back(request, tap))
        return await self._try_again(save, request.id, reason, request.labels[0])

    async def _try_again(self, save: Awaitable[None], id: str, reason: str, label: str) -> Answer:
        """`save` puts the request back. Without that, the button can't work again."""
        try:
            await save
        except Exception as error:
            log.warning("Button %s was not put back: %s", id, type(error).__name__)
            return Answer(f"{reason} Ask me again if you still want it.")
        return Answer(f"{reason} You can tap {label} again.", keep_buttons=True)

    async def _keep(self, id: str, incoming: Incoming) -> Answer:
        """Keep for a deletion, and Cancel for a change."""
        request = await self._store.claim_event_request(id, "cancelled", self._clock())
        if request is None:
            known = await self._store.get_event_request(id)
            return self._not_claimed(known, incoming.callback_id or "")
        # Not "Cancelled", which could be read as the event being cancelled.
        done = "deleted" if request.action == "delete" else "changed"
        text = f"{request.title} stays as it is. Nothing was {done}."
        return Answer(text, label=request.labels[1])

    async def _choice(self, id: str, _: Incoming) -> Answer:
        prompt_id, _, number = id.partition(":")
        prompt, now = await self._store.get_prompt(prompt_id), self._clock()
        if prompt is None or prompt.used or prompt.expires_at <= now:
            return Answer(popup=EXPIRED)
        option = prompt.options[int(number)]
        # Queued before the buttons are marked as used, so a failure can't lose the answer. The
        # run is named after the question, so a tap that is sent again or repeated can't add one.
        run_id = f"choice-{prompt.id}"
        added = await self._enqueue(RunRequest(run_id, _answer(prompt, option), now, "choice"))
        try:
            await self._store.save_prompt(replace(prompt, used=True))
        except Exception as error:
            log.warning("Choice %s was not closed: %s", prompt.id, type(error).__name__)
        return Answer(popup=option if added else EXPIRED)

    async def _done(self, id: str, incoming: Incoming) -> Answer:
        tap = incoming.callback_id or ""
        return await self._scheduled(self._schedules.done(id, self._clock(), tap), id, tap)

    async def _snooze(self, id: str, incoming: Incoming) -> Answer:
        return await self._scheduled(self._schedules.snooze(id), id, incoming.callback_id or "")

    async def _scheduled(self, call: Awaitable[str], id: str, tap: str) -> Answer:
        try:
            text = await call
        except NotSaved as error:
            return Answer(str(error), keep_buttons=True)
        if text == HANDLED:
            return self._not_claimed(await self._store.get_notice(id), tap)
        return Answer(text)

    async def _stop(self, id: str, _: Incoming) -> Answer:
        run = await self._store.get_run(id)
        if run is None or run.status != "running":
            return Answer(popup="That request has already ended.")
        await self._store.request_stop(id)
        return Answer(popup="Stopping.")


def _put_back[T: (PendingEvent, PendingFile)](request: T, tap: str) -> T:
    """Waiting again after a tap that did nothing, until the same time as before."""
    failed = [*request.failed_taps, tap]
    return replace(request, status="waiting", claimed_at=None, failed_taps=failed)


def _answer(prompt: Prompt, option: str) -> str:
    """The option with its question, since another question may have been asked since."""
    if not prompt.question:
        return option
    question, request = (
        json.dumps(t, ensure_ascii=False) for t in (prompt.question, prompt.request)
    )
    about = f" (about their message {request})" if prompt.request else ""
    return f"Answer to {question}{about}: {option}"


def _link(file_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{file_id}"


def create_app(
    settings: Settings,
    telegram: Telegram,
    queue: Queue,
    runner: Runner,
    store: Store,
    sheets: Sheets,
    verify_token: VerifyToken,
    *,
    schedules: Schedules,
    creator: Creator,
    calendars: Calendars,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> FastAPI:
    """`verify_token(token, audience)` returns a Google token's claims, or raises."""
    zone = settings.owner.time_zone
    chat = Chat(telegram, queue, store, sheets, schedules, creator, clock, zone, calendars)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    async def from_google(request: Request) -> None:
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        # Without an address there is no audience to check, so nothing is accepted.
        if not settings.service_url or scheme.lower() != "bearer" or not token:
            raise HTTPException(403)
        try:
            claims = await asyncio.to_thread(verify_token, token, settings.service_url)
        except TransportError:
            log.warning("Google's keys could not be fetched")
            raise HTTPException(503) from None
        except Exception as error:
            log.warning("A Google token was refused: %s", type(error).__name__)
            raise HTTPException(403) from None
        if claims.get("email") != settings.invoker_email or not claims.get("email_verified"):
            log.warning("A Google token belongs to another account")
            raise HTTPException(403)

    @app.get("/", response_class=HTMLResponse)
    async def home() -> str:
        return HOME

    @app.get("/privacy", response_class=HTMLResponse)
    async def privacy() -> str:
        return PRIVACY

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.post("/telegram")
    async def receive(request: Request) -> dict:
        secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(secret.encode(), settings.webhook_secret.encode()):
            raise HTTPException(403)
        incoming = parse_update(await request.json())
        # Everyone else is ignored without a reply.
        if incoming and incoming.user_id == settings.owner_id and incoming.chat_type == "private":
            await chat.receive(incoming)
        return {}

    @app.post("/run", dependencies=[Depends(from_google)])
    async def run(request: Request) -> dict:
        try:
            wanted = decode(await request.body())
        except ValueError:
            log.error("A queued request could not be read")
            raise HTTPException(400) from None
        await runner.handle(wanted)
        return {}

    @app.post("/tick", dependencies=[Depends(from_google)])
    async def tick() -> dict:
        await schedules.tick()
        return {}

    return app
