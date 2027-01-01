import asyncio
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace

import httpx
import pytest
from google.api_core.exceptions import AlreadyExists, ServiceUnavailable
from google.auth.exceptions import TransportError

from assistant.app import create_app
from assistant.calendars import Calendars
from assistant.config import Limits, Settings
from assistant.creator import HeadersNotSaved, SignInNeeded
from assistant.drive import DriveFile, Folder
from assistant.events import version
from assistant.models import (
    CellChange,
    EventLink,
    PendingEvent,
    PendingFile,
    Prompt,
    Schedule,
    SheetCheck,
)
from assistant.queue import Queue, decode
from assistant.schedules import Schedules
from assistant.sheets import Sheets
from assistant.store import MemoryStore
from assistant.telegram import Attachment, TelegramError
from tests.fakes import (
    ADA,
    PLANTS,
    WARSAW,
    FakeCalendar,
    FakeDrive,
    FakeTelegram,
    http_error,
    plant_sheets,
)

OWNER, STRANGER = 42, 666
URL = "https://bot.example"
INVOKER = "invoker@example.iam.gserviceaccount.com"
NOW = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
SETTINGS = Settings(
    owner_id=OWNER,
    folder_id="root",
    project_id="project",
    region="europe-central2",
    queue="runs",
    service_url=URL,
    invoker_email=INVOKER,
    telegram_token="token",
    webhook_secret="hook-secret",
    anthropic_api_key="key",
    owner=ADA,
)
EXPIRED = "That button has expired"
BUSY = "I'm still working on your first tap."


class Clock:
    now = NOW

    def __call__(self) -> datetime:
        self.now += timedelta(milliseconds=1)  # So that later edits are later.
        return self.now


class FakeTasks:
    """Cloud Tasks: refuses a name it has seen."""

    def __init__(self) -> None:
        self.tasks: dict = {}
        self.error: Exception | None = None

    async def create_task(self, *, parent, task, timeout) -> None:
        if self.error:
            raise self.error
        if task.name in self.tasks:
            raise AlreadyExists("task")
        assert task.name.startswith(f"{parent}/tasks/")
        self.tasks[task.name] = task

    @property
    def requests(self):
        return [decode(t.http_request.body) for t in self.tasks.values()]


class FakeRunner:
    def __init__(self) -> None:
        self.handled: list = []
        self.error: Exception | None = None

    async def handle(self, request) -> None:
        if self.error:
            raise self.error
        self.handled.append(request)


class FakeCreator:
    def __init__(self) -> None:
        self.created: list = []
        self.error: Exception | None = None

    async def create_sheet(self, name, headers) -> DriveFile:
        self.created.append((name, headers))
        if self.error:
            raise self.error
        return DriveFile("new-id", name, name, "sheet", "")


def verify(token: str, audience: str) -> dict:
    """Tokens here are JSON. The real check of the signature is Google's library."""
    if token == "offline":
        raise TransportError("no network")
    claims = json.loads(token)
    if claims["aud"] != audience:
        raise ValueError("Wrong audience")
    return claims


def token(**changes) -> dict:
    claims = {"aud": URL, "email": INVOKER, "email_verified": True} | changes
    return {"Authorization": f"Bearer {json.dumps(claims)}"}


class World:
    def __init__(self, settings: Settings = SETTINGS) -> None:
        self.clock = Clock()
        self.telegram, self.tasks, self.runner = FakeTelegram(), FakeTasks(), FakeRunner()
        self.creator, self.store, self.fake = FakeCreator(), MemoryStore(), plant_sheets()
        drive = FakeDrive()
        drive.add(PLANTS, "Plants", "root")
        folder = Folder(drive, "root", 15)
        self.sheets = Sheets(self.fake, folder, self.store, Limits(), self.clock)
        self.google = FakeCalendar()

        async def no_wait(seconds: float) -> None:
            pass

        self.calendars = Calendars(
            self.google, ["c1"], "bot@example.com", 15, WARSAW, sleep=no_wait
        )
        self.schedules = Schedules(
            self.store, self.sheets, self.telegram, self.clock, zone=WARSAW,
            calendars=self.calendars,
        )  # fmt: skip
        self.updates = count(1)
        app = create_app(
            settings,
            self.telegram,
            Queue(self.tasks, settings),
            self.runner,
            self.store,
            self.sheets,
            verify,
            schedules=self.schedules,
            creator=self.creator,
            calendars=self.calendars,
            clock=self.clock,
        )
        transport = httpx.ASGITransport(app, raise_app_exceptions=False)
        self.http = httpx.AsyncClient(transport=transport, base_url=URL)

    async def post(self, update: dict, secret: str = "hook-secret") -> int:
        headers = {"X-Telegram-Bot-Api-Secret-Token": secret}
        return (await self.http.post("/telegram", json=update, headers=headers)).status_code

    def message(self, text: str = "watered it", user: int = OWNER, **changes) -> dict:
        message = {
            "message_id": 5,
            "date": int(NOW.timestamp()),
            "from": {"id": user},
            "chat": {"id": user, "type": "private"},
            "text": text,
        } | changes
        return {"update_id": next(self.updates), "message": message}

    async def tap(self, data: str, user: int = OWNER, id: str = "tap") -> int:
        chat = {"id": user, "type": "private"}
        query = {
            "id": id,
            "from": {"id": user},
            "data": data,
            "message": {"message_id": 7, "date": 0, "chat": chat},
        }
        return await self.post({"update_id": next(self.updates), "callback_query": query})

    async def pending_change(self) -> str:
        """An edit of a formula cell that waits for approval."""
        change = CellChange("E5", "2026-12-30", "2027-01-05")
        return (await self.sheets.change("r1", PLANTS, "Sheet1", [change])).pending_id


@pytest.fixture
def world():
    return World()


# Who may call


@pytest.mark.parametrize("secret", ["", "wrong", "zażółć".encode().decode("latin-1")])
async def test_wrong_secret_is_rejected(world, secret):
    assert await world.post(world.message(), secret.encode("latin-1")) == 403
    assert (await world.http.post("/telegram", json=world.message())).status_code == 403
    assert world.tasks.tasks == {} and world.telegram.sent == []


async def test_stranger_is_ignored(world):
    assert await world.post(world.message(user=STRANGER)) == 200
    assert await world.post(world.message("/new", user=STRANGER)) == 200
    assert world.tasks.tasks == {} and world.telegram.sent == []


async def test_group_chat_is_ignored(world):
    update = world.message(chat={"id": -1, "type": "group"})
    assert await world.post(update) == 200
    assert world.tasks.tasks == {} and world.telegram.sent == []


async def test_run_and_tick_need_google_token(world, caplog):
    body = b'{"run_id":"tg-1","text":"hi","sent_at":"2026-12-25T09:00:00Z","trigger":"chat"}'
    refused = [
        {},
        {"Authorization": "Bearer "},
        {"Authorization": "Bearer nonsense"},
        {"Authorization": token()["Authorization"].replace("Bearer", "Basic")},
        token(aud="https://other.example"),
        token(email="someone@example.com"),
        token(email_verified=False),
    ]
    for path in ("/run", "/tick"):
        for headers in refused:
            response = await world.http.post(path, content=body, headers=headers)
            assert response.status_code == 403, headers
    assert world.runner.handled == []

    assert (await world.http.post("/run", content=body, headers=token())).status_code == 200
    assert (await world.http.post("/tick", headers=token())).status_code == 200
    assert [r.run_id for r in world.runner.handled] == ["tg-1"]


async def test_no_token_is_accepted_without_an_address():
    world = World(Settings(**{**vars(SETTINGS), "service_url": ""}))
    assert (await world.http.post("/tick", headers=token(aud=""))).status_code == 403


async def test_unreachable_google_keys_are_a_server_error(world):
    """So that the alert for failing requests fires, and the task is tried again."""
    headers = {"Authorization": "Bearer offline"}
    assert (await world.http.post("/tick", headers=headers)).status_code == 503


async def test_health(world):
    assert (await world.http.get("/health")).status_code == 200
    assert (await world.http.get("/openapi.json")).status_code == 404


async def test_public_pages(world):
    for path in ("/", "/privacy"):
        response = await world.http.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert "Jarvis" in response.text and "one person" in response.text
        assert "<script" not in response.text and "@" not in response.text
        assert SETTINGS.owner.name not in response.text
    home, privacy = [(await world.http.get(p)).text for p in ("/", "/privacy")]
    assert 'href="/privacy"' in home
    for words in (
        "edit the files it created",
        "Anthropic's Claude",
        "Google Cloud",
        "Telegram",
        "Nothing is sold, or shared for advertising",
        'href="https://myaccount.google.com/permissions"',
    ):
        assert words in privacy
    assert "Google Calendar" in home
    for words in (
        "events in the calendars that its user shares",
        "title, place and times",
        "descriptions and guests of events",
        "whole new series",
        "Google emails the guests",
        "aren't deleted automatically",
        "stop sharing",
    ):
        assert words in " ".join(privacy.split())


# Messages


async def test_text_is_queued_once(world):
    update = world.message("podlałem kalateę")
    assert [await world.post(update), await world.post(update)] == [200, 200]
    [task] = world.tasks.tasks.values()
    assert task.name == "projects/project/locations/europe-central2/queues/runs/tasks/tg-1"
    assert task.http_request.url == f"{URL}/run"
    assert task.http_request.oidc_token.audience == URL
    assert task.http_request.oidc_token.service_account_email == INVOKER
    assert task.dispatch_deadline.seconds == 360
    [request] = world.tasks.requests
    assert (request.run_id, request.text, request.trigger) == ("tg-1", "podlałem kalateę", "chat")
    assert request.sent_at == NOW
    assert world.telegram.sent == []


async def test_queue_failure_returns_500(world):
    world.tasks.error = ServiceUnavailable("down")
    update = world.message()
    assert await world.post(update) == 500
    world.tasks.error = None
    assert await world.post(update) == 200
    assert len(world.tasks.tasks) == 1


async def test_voice_note_gets_a_reply_about_what_can_be_read(world):
    voice = world.message(voice={"file_id": "x"})
    del voice["message"]["text"]
    edited = world.message("watered it again")
    edited["edited_message"] = edited.pop("message")
    for update in (voice, edited):
        assert await world.post(update) == 200
    assert len(world.telegram.texts) == 2
    assert all("I can read text, photos and files" in t for t in world.telegram.texts)
    assert world.tasks.tasks == {}


async def test_pdf_is_queued_with_its_caption(world):
    document = {"file_id": "f1", "file_name": "bill.pdf", "mime_type": "application/pdf"}
    update = world.message(document=document, caption="how much?")
    del update["message"]["text"]
    assert await world.post(update) == 200
    [request] = world.tasks.requests
    sent = Attachment("f1", "bill.pdf", "application/pdf")
    assert (request.text, request.attachment) == ("how much?", sent)


async def test_photo_without_words_is_queued(world):
    update = world.message(photo=[{"file_id": "x", "width": 9, "height": 9}])
    del update["message"]["text"]
    assert await world.post(update) == 200
    [request] = world.tasks.requests
    assert request.text == "(a photo or file without a message)"
    assert request.attachment == Attachment("x", "", "image/jpeg")


async def test_busy_reply(world):
    await world.store.claim_run("tg-0", "chat", world.clock(), "watered the ficus")
    await world.store.set_step("tg-0", "read_sheet")
    assert await world.post(world.message()) == 200
    assert len(world.tasks.tasks) == 1
    [text] = world.telegram.texts
    assert "10:00" in text and "read sheet" in text
    assert '"watered the ficus"' in text
    assert "in the queue" in text and "next" not in text  # Others may be waiting too.


async def test_photos_sent_together_get_one_busy_reply(world):
    await world.store.claim_run("tg-0", "chat", world.clock(), "watered the ficus")
    photo = [{"file_id": "x", "width": 9, "height": 9}]
    for album in ("a1", "a1", "a1", "a2"):
        assert await world.post(world.message("", photo=photo, media_group_id=album)) == 200
    assert len(world.tasks.tasks) == 4
    assert len(world.telegram.texts) == 2


async def test_busy_check_failure_does_not_lose_the_message(world, monkeypatch):
    async def fail(*_):
        raise ConnectionError

    monkeypatch.setattr(world.store, "active_run", fail)
    assert await world.post(world.message()) == 200
    assert len(world.tasks.tasks) == 1


@pytest.mark.parametrize("text", ["/new", "New chat", " new chat "])
async def test_new_chat_ends_conversation(world, text):
    before = await world.store.current_conversation("v1", NOW, 4)
    assert await world.post(world.message(text)) == 200
    assert (await world.store.current_conversation("v1", NOW, 4)).id != before.id
    assert world.tasks.tasks == {} and world.telegram.texts == ["Started a new chat."]


async def test_new_chat_drops_the_waiting_note(world):
    await world.store.add_note("They tapped Done. The app said: something from a file")
    await world.post(world.message("/new"))
    assert await world.store.take_note() is None


async def test_unreadable_run_is_refused(world):
    response = await world.http.post("/run", content=b"{}", headers=token())
    assert response.status_code == 400


async def test_run_that_did_not_start_is_tried_again(world):
    world.runner.error = ConnectionError()
    body = b'{"run_id":"tg-1","text":"hi","sent_at":"2026-12-25T09:00:00Z","trigger":"chat"}'
    assert (await world.http.post("/run", content=body, headers=token())).status_code == 500


# Buttons


async def test_approve_tapped_twice(world):
    id = await world.pending_change()
    statuses = await asyncio.gather(world.tap(f"approve:{id}"), world.tap(f"approve:{id}"))
    assert statuses == [200, 200]
    assert world.fake.writes == [("E5", "2027-01-05")]
    assert len(world.telegram.answered) == 2 and world.telegram.cleared == [7, 7]
    [text] = world.telegram.texts
    assert text.startswith("Saved in Plants: ") and "->" not in text and "E5" not in text
    assert any(a.startswith(EXPIRED) for a in world.telegram.answered)
    # Claude may never have seen this change, so its note keeps the details.
    note = await world.store.take_note()
    assert "They tapped Approve" in note and "E5" in note and "->" in note


async def test_approve_error_says_what_was_saved(world, monkeypatch):
    id = await world.pending_change()
    world.fake.error = http_error(503)
    assert await world.tap(f"approve:{id}") == 200
    [text] = world.telegram.texts
    assert "No files were changed." in text and "ask me again" in text
    # /tick must not report it a second time.
    assert await world.store.unfinished_claims(world.clock(), 0) == []


async def test_cancel(world):
    id = await world.pending_change()
    await world.tap(f"cancel:{id}")
    await world.tap(f"approve:{id}")
    assert world.fake.writes == []
    assert world.telegram.texts == ["Cancelled. Nothing was changed."]


async def test_buttons_from_stranger_do_nothing(world):
    id = await world.pending_change()
    assert await world.tap(f"approve:{id}", user=STRANGER) == 200
    assert world.fake.writes == [] and world.telegram.answered == []


async def test_telegram_failure_after_a_tap_is_not_an_error(world, caplog):
    """Telegram would send the tap again, and the edit is already saved."""
    id = await world.pending_change()
    world.telegram.error = TelegramError("sendMessage", "status 400", 400)
    assert await world.tap(f"approve:{id}") == 200
    assert world.fake.writes == [("E5", "2027-01-05")]
    assert [r for r in caplog.records if r.levelno == logging.ERROR]


async def test_choice_becomes_a_message_once(world):
    await world.store.save_prompt(Prompt("p", ["All", "Choose"], NOW + timedelta(hours=24)))
    assert [await world.tap("choice:p:1"), await world.tap("choice:p:1")] == [200, 200]
    [request] = world.tasks.requests
    assert (request.text, request.trigger) == ("Choose", "choice")
    assert world.telegram.answered[0] == "Choose"
    assert world.telegram.answered[1].startswith(EXPIRED)


async def test_choice_still_counts_after_a_queue_failure(world):
    await world.store.save_prompt(Prompt("p", ["All", "Choose"], NOW + timedelta(hours=24)))
    world.tasks.error = ServiceUnavailable("down")
    assert await world.tap("choice:p:0") == 500
    world.tasks.error = None
    assert await world.tap("choice:p:0") == 200
    assert [r.text for r in world.tasks.requests] == ["All"]


def question(id: str, question: str, request: str) -> Prompt:
    expires_at = NOW + timedelta(hours=24)
    return Prompt(id, ["All", "Choose"], expires_at, question=question, request=request)


async def test_choice_names_its_own_question(world):
    """Also hours later, when the conversation with the question has ended."""
    await world.store.save_prompt(question("p1", "Which did you water?", "watered the plants"))
    await world.store.save_prompt(question("p2", "Which did you feed?", "fed the plants"))
    world.clock.now = NOW + timedelta(hours=5)
    await world.tap("choice:p1:0")
    [request] = world.tasks.requests
    assert request.text == (
        'Answer to "Which did you water?" (about their message "watered the plants"): All'
    )
    assert world.telegram.answered == ["All"]


async def test_choice_that_was_queued_but_not_marked_is_not_repeated(world, monkeypatch):
    """The service died, or the store failed, between the two."""
    await world.store.save_prompt(question("p", "Which?", "watered the plants"))

    async def fail(*_):
        raise ConnectionError

    with monkeypatch.context() as patch:
        patch.setattr(world.store, "save_prompt", fail)
        assert await world.tap("choice:p:0") == 200
    assert await world.tap("choice:p:1") == 200
    assert len(world.tasks.tasks) == 1
    assert world.telegram.answered[1].startswith(EXPIRED)
    assert (await world.store.get_prompt("p")).used
    assert await world.store.unfinished_claims(world.clock(), 0) == []


async def test_two_choices_at_once_give_one_answer(world):
    await world.store.save_prompt(question("p", "Which?", "watered the plants"))
    await asyncio.gather(world.tap("choice:p:0"), world.tap("choice:p:1"))
    assert len(world.tasks.tasks) == 1
    assert len([a for a in world.telegram.answered if a.startswith(EXPIRED)]) == 1


async def test_old_button_does_nothing(world):
    id = await world.pending_change()
    await world.store.save_prompt(Prompt("p", ["All", "Choose"], NOW + timedelta(hours=24)))
    request = PendingFile("f", "Books", ["title"], NOW + timedelta(hours=24))
    await world.store.save_file_request(request)
    world.clock.now = NOW + timedelta(hours=24, minutes=1)
    old = [f"approve:{id}", f"cancel:{id}", "choice:p:0", "create:f", "change:f", "done:x"]
    for data in [*old, "nonsense", "approve:"]:
        assert await world.tap(data) == 200
    assert len(world.telegram.answered) == 8
    assert all(a.startswith(EXPIRED) for a in world.telegram.answered)
    assert world.fake.writes == [] and world.tasks.tasks == {} and world.creator.created == []
    assert world.telegram.sent == []


async def file_request(world) -> None:
    request = PendingFile("f", "Books", ["title", "author"], NOW + timedelta(hours=24))
    await world.store.save_file_request(request)


async def test_create_tapped_twice_makes_one_file(world):
    await file_request(world)
    await asyncio.gather(world.tap("create:f"), world.tap("create:f"))
    assert world.creator.created == [("Books", ["title", "author"])]
    [text] = world.telegram.texts
    assert "Created Books" in text and "new-id" in text
    # The first was finished before the second one looked.
    assert world.telegram.answered[-1].startswith(EXPIRED) and world.telegram.cleared == [7, 7]


@pytest.mark.parametrize("error", [SignInNeeded(), http_error(403)])
async def test_create_can_be_tapped_again_if_nothing_was_made(world, error):
    await file_request(world)
    world.creator.error = error
    await world.tap("create:f")
    assert "Nothing was created" in world.telegram.texts[-1]
    assert world.telegram.cleared == []

    world.creator.error = None
    # Telegram can deliver the failed tap again, after the owner read that nothing was created.
    await world.tap("create:f")
    assert len(world.creator.created) == 1 and world.telegram.cleared == []
    await world.tap("create:f", id="second")
    assert "Created Books" in world.telegram.texts[-1]
    assert len(world.creator.created) == 2 and world.telegram.cleared == [7]


@pytest.mark.parametrize("other", ["create", "change"])
@pytest.mark.parametrize("error", [None, SignInNeeded()])
async def test_a_tap_during_a_create_keeps_the_buttons_if_it_fails(
    world, monkeypatch, other, error
):
    await file_request(world)
    create = world.creator.create_sheet

    async def tapped_again(name, headers) -> DriveFile:
        monkeypatch.setattr(world.creator, "create_sheet", create)
        await world.tap(f"{other}:f", id="during")
        return await create(name, headers)

    monkeypatch.setattr(world.creator, "create_sheet", tapped_again)
    world.creator.error = error
    await world.tap("create:f", id="first")
    assert world.telegram.answered == [BUSY, ""] and len(world.creator.created) == 1
    [text] = world.telegram.texts
    assert ("tap Create again" in text) == bool(error)
    assert world.telegram.cleared == ([] if error else [7])
    # Once it is created, both buttons are finished.
    world.creator.error = None
    for name in ("create", "create", "change"):
        await world.tap(f"{name}:f", id="later")
    assert world.telegram.cleared[-2:] == [7, 7]
    assert world.telegram.answered[-1].startswith(EXPIRED)
    assert len([text for text in world.telegram.texts if "Created Books" in text]) == 1


async def test_old_buttons_of_a_new_sheet_go(world):
    await file_request(world)
    world.clock.now = NOW + timedelta(hours=24, minutes=1)
    for name in ("create", "change"):
        await world.tap(f"{name}:f")
    assert all(a.startswith(EXPIRED) for a in world.telegram.answered)
    assert world.telegram.cleared == [7, 7] and world.creator.created == []


async def test_a_create_button_that_cannot_be_put_back_is_not_offered_again(world, monkeypatch):
    await file_request(world)
    world.creator.error = SignInNeeded()

    async def fail(*_):
        raise ConnectionError

    monkeypatch.setattr(world.store, "save_file_request", fail)
    assert await world.tap("create:f") == 200
    [text] = world.telegram.texts
    assert "Nothing was created" in text and "Ask me again" in text and "tap" not in text
    assert world.telegram.cleared == [7]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (HeadersNotSaved(DriveFile("id-1", "Books", "Books", "sheet", "")), "id-1"),
        (TimeoutError(), "check the folder"),
        (http_error(503), "check the folder"),
    ],
)
async def test_create_is_not_repeated_if_the_file_may_exist(world, error, expected):
    await file_request(world)
    world.creator.error = error
    await world.tap("create:f")
    await world.tap("create:f")
    assert len(world.creator.created) == 1
    [text] = world.telegram.texts
    assert expected in text


@pytest.mark.parametrize("error", [None, SignInNeeded(), http_error(403), TimeoutError()])
async def test_create_is_unfinished_only_while_it_runs(world, error, monkeypatch):
    """If the service dies in between, /tick finds the claim and tells the user."""
    await file_request(world)
    during = []

    async def create(name, headers) -> DriveFile:
        during.extend(await world.store.unfinished_claims(world.clock(), 0))
        if error:
            raise error
        return DriveFile("new-id", name, name, "sheet", "")

    monkeypatch.setattr(world.creator, "create_sheet", create)
    await world.tap("create:f")
    assert [c.id for c in during] == ["f"]
    assert await world.store.unfinished_claims(world.clock(), 0) == []


async def test_create_is_reported_even_if_the_claim_stays_open(world, monkeypatch):
    async def fail(*_):
        raise ConnectionError

    monkeypatch.setattr(world.store, "finish_claim", fail)
    await file_request(world)
    assert await world.tap("create:f") == 200
    assert "Created Books" in world.telegram.texts[-1]


async def test_change_asks_what_to_change(world):
    await file_request(world)
    await world.tap("change:f")
    await world.tap("create:f")
    assert world.creator.created == []
    question = "What should I change in the new sheet Books (title, author)?"
    assert world.telegram.texts == [question]
    assert question in await world.store.take_note()


# Buttons about an event


async def event_request(world, action: str = "delete", guests: bool = False) -> None:
    """A request `e` about the event Review, which is already in the calendar."""
    attendees = [{"email": "bob@example.com"}] if guests else []
    world.google.add("c1", "e", "2027-01-04", "2027-01-05", summary="Review", attendees=attendees)
    event, series = await world.calendars.find_with_series("c1", "e")
    body = {"summary": "Retro"} if action == "change" else {}
    expires_at = NOW + timedelta(hours=24)
    request = PendingEvent(
        "e", action, "this", "c1", "e", version(event, series), "Review", body, guests, expires_at
    )
    await world.store.save_event_request(request)


async def test_delete_tapped_twice_deletes_once(world):
    await event_request(world)
    await asyncio.gather(world.tap("delete:e"), world.tap("delete:e"))
    assert world.google.writes == [("delete", "none")]
    assert world.telegram.texts == ["Deleted Review, 2027-01-04, all day."]
    assert sorted(world.telegram.answered) == ["", BUSY]
    assert 'They tapped Delete. The app said: "Deleted Review' in await world.store.take_note()
    assert await world.store.unfinished_claims(world.clock(), 0) == []


async def test_confirm_changes_the_event_and_emails_the_guests_once(world):
    await event_request(world, "change", guests=True)
    await world.tap("confirm:e")
    await world.tap("confirm:e")
    assert world.google.writes == [("patch", "all")]
    [text] = world.telegram.texts
    assert text.startswith("Changed Retro") and "email the guests" in text
    assert world.telegram.answered[-1].startswith(EXPIRED)
    assert "They tapped Confirm" in await world.store.take_note()


@pytest.mark.parametrize(
    ("action", "tap", "label"), [("delete", "delete", "Keep"), ("change", "confirm", "Cancel")]
)
async def test_keep_leaves_the_event_alone(world, action, tap, label):
    await event_request(world, action, guests=True)
    await world.tap("keep:e")
    await world.tap(f"{tap}:e")
    [text] = world.telegram.texts
    assert "Review" in text and "Nothing was" in text
    assert world.google.writes == [] and world.telegram.answered[-1].startswith(EXPIRED)
    # The button says Cancel for a change, although both are the same action.
    assert f"They tapped {label}." in await world.store.take_note()


async def test_an_event_changed_since_the_question_is_left_alone(world):
    await event_request(world, guests=True)
    world.google.events_by_id["e"]["etag"] = "newer"
    await world.tap("delete:e")
    await world.tap("delete:e")
    [text] = world.telegram.texts
    assert "changed since" in text and "Nothing was deleted" in text
    assert world.google.writes == [] and world.telegram.cleared == [7, 7]


async def test_old_event_buttons_do_nothing(world):
    await event_request(world)
    world.clock.now = NOW + timedelta(hours=24, minutes=1)
    for name in ("delete", "confirm", "keep"):
        await world.tap(f"{name}:e")
    assert len(world.telegram.answered) == 3
    assert all(a.startswith(EXPIRED) for a in world.telegram.answered)
    assert world.google.writes == [] and world.telegram.sent == []


@pytest.mark.parametrize(("action", "label"), [("delete", "Delete"), ("change", "Confirm")])
@pytest.mark.parametrize("failure", ["read", "limit"])
async def test_an_event_button_works_again_after_a_temporary_failure(world, action, label, failure):
    await event_request(world, action, guests=True)
    if failure == "read":
        world.google.errors = [TimeoutError("c1")]
    else:
        name = "delete" if action == "delete" else "patch"
        world.google.before[name] = [http_error(429) for _ in range(3)]
    await world.tap(f"{label.lower()}:e")
    [text] = world.telegram.texts
    assert "Nothing was" in text and f"tap {label} again" in text
    assert world.telegram.cleared == [] and world.google.writes == []
    assert await world.store.unfinished_claims(world.clock(), 0) == []

    await world.tap(f"{label.lower()}:e", id="second")
    assert len(world.google.writes) == 1 and world.telegram.cleared == [7]


@pytest.mark.parametrize(("action", "name"), [("delete", "delete"), ("change", "confirm")])
async def test_a_failed_tap_that_is_delivered_again_does_nothing(world, action, name):
    """The owner has read that nothing was done, and that the button still works."""
    await event_request(world, action, guests=True)
    for id in ("first", "second"):
        world.google.errors = [TimeoutError()]
        await world.tap(f"{name}:e", id=id)
    before = len(world.telegram.texts)
    for id in ("first", "second"):
        await world.tap(f"{name}:e", id=id)
        assert world.telegram.answered[-1].startswith(EXPIRED)
    assert world.google.writes == [] and world.telegram.cleared == []
    assert len(world.telegram.texts) == before

    await world.tap(f"{name}:e", id="third")
    assert len(world.google.writes) == 1 and world.telegram.cleared == [7]


async def test_a_temporary_failure_does_not_make_the_button_last_longer(world):
    await event_request(world)
    world.google.errors = [TimeoutError()]
    await world.tap("delete:e")
    world.clock.now = NOW + timedelta(hours=24, minutes=1)
    await world.tap("delete:e", id="second")
    assert world.google.writes == [] and world.telegram.answered[-1].startswith(EXPIRED)


async def test_a_button_that_cannot_be_put_back_is_not_offered_again(world, monkeypatch):
    await event_request(world)
    world.google.errors = [TimeoutError()]

    async def fail(*_):
        raise ConnectionError

    monkeypatch.setattr(world.store, "save_event_request", fail)
    assert await world.tap("delete:e") == 200
    [text] = world.telegram.texts
    assert "Nothing was deleted" in text and "Ask me again" in text and "tap" not in text
    assert world.telegram.cleared == [7]


@pytest.mark.parametrize("unexpected", [False, True])
async def test_an_unknown_result_is_reported_and_not_repeated(world, monkeypatch, unexpected):
    await event_request(world, guests=True)
    if unexpected:

        async def fail(*_):
            raise KeyError("c1")

        monkeypatch.setattr(world.calendars, "carry_out", fail)
    else:
        world.google.before["delete"] = [http_error(503) for _ in range(3)]
    await world.tap("delete:e")
    await world.tap("delete:e")
    [text] = world.telegram.texts
    assert "couldn't confirm" in text and "may have been emailed" in text and "c1" not in text
    assert world.telegram.cleared == [7, 7]
    assert await world.store.unfinished_claims(world.clock(), 0) == []


def tap_during_the_work(world, monkeypatch, data: str) -> None:
    """The next tap on Delete or Confirm is followed by another one before it is done."""
    carry_out = world.calendars.carry_out

    async def tapped_again(request) -> str:
        monkeypatch.setattr(world.calendars, "carry_out", carry_out)
        await world.tap(data, id="during")
        return await carry_out(request)

    monkeypatch.setattr(world.calendars, "carry_out", tapped_again)


@pytest.mark.parametrize(
    ("action", "name", "other"),
    [
        ("delete", "delete", "delete"),
        ("delete", "delete", "keep"),
        ("change", "confirm", "confirm"),
        ("change", "confirm", "keep"),
    ],
)
async def test_a_tap_during_one_that_fails_keeps_the_buttons(
    world, monkeypatch, action, name, other
):
    await event_request(world, action, guests=True)
    tap_during_the_work(world, monkeypatch, f"{other}:e")
    world.google.errors = [TimeoutError()]
    await world.tap(f"{name}:e", id="first")
    [text] = world.telegram.texts
    assert f"tap {name.capitalize()} again" in text and world.telegram.answered == [BUSY, ""]
    assert world.telegram.cleared == [] and world.google.writes == []
    # The button that the message names is there, works once, and then goes.
    await world.tap(f"{name}:e", id="later")
    await world.tap(f"{name}:e", id="last")
    assert len(world.google.writes) == 1 and world.telegram.cleared == [7, 7]
    assert world.telegram.answered[-1].startswith(EXPIRED)


@pytest.mark.parametrize("other", ["delete", "keep"])
async def test_a_tap_during_one_that_succeeds_leaves_no_buttons(world, monkeypatch, other):
    await event_request(world)
    tap_during_the_work(world, monkeypatch, f"{other}:e")
    await world.tap("delete:e", id="first")
    assert world.google.writes == [("delete", "none")] and world.telegram.cleared == [7]
    assert world.telegram.texts == ["Deleted Review, 2027-01-04, all day."]
    assert world.telegram.answered == [BUSY, ""]


async def test_a_tap_just_before_the_first_one_fails_keeps_the_buttons(world, monkeypatch):
    """It was refused during the work, and looks why only when the button works again."""
    await event_request(world)
    request = await world.store.get_event_request("e")

    async def refused(*_):
        return None

    monkeypatch.setattr(world.store, "claim_event_request", refused)
    await world.store.save_event_request(replace(request, failed_taps=["first"]))
    await world.tap("delete:e", id="second")
    assert world.telegram.answered == [BUSY] and world.telegram.cleared == []


async def test_an_event_button_is_unfinished_only_while_it_runs(world, monkeypatch):
    """If the service dies in between, /tick finds the claim and tells the user."""
    await event_request(world)
    during, carry_out = [], world.calendars.carry_out

    async def watched(request) -> str:
        during.extend(await world.store.unfinished_claims(world.clock(), 0))
        return await carry_out(request)

    monkeypatch.setattr(world.calendars, "carry_out", watched)
    await world.tap("delete:e")
    assert [c.id for c in during] == ["e"]
    assert await world.store.unfinished_claims(world.clock(), 0) == []


async def test_snooze_of_an_event_that_telegram_delivers_twice(world):
    world.google.add("c1", "e", "2026-12-25T12:00:00Z", "2026-12-25T13:00:00Z", summary="Dentist")
    link = EventLink("c1", "e", minutes_before=180)
    schedule = Schedule("r", "Dentist", "event_reminder", NOW, event=link)
    await world.store.save_schedule(schedule)
    assert (await world.http.post("/tick", headers=token())).status_code == 200
    data = world.telegram.button("Snooze")
    world.google.errors = [TimeoutError("c1")]  # The known start will do.
    await asyncio.gather(world.tap(data), world.tap(data))
    await world.tap(data)
    assert world.telegram.texts == [
        "Reminder: Dentist at 13:00",
        "I'll remind you on 2026-12-25 11:00.",
    ]
    assert world.telegram.answered.count("") == 1
    assert len(await world.store.schedules()) == 2


async def test_snooze_of_a_started_event_can_be_tried_again_if_it_was_not_read(world):
    world.google.add("c1", "e", "2026-12-25T10:00:00Z", "2026-12-25T13:00:00Z", summary="Dentist")
    link = EventLink("c1", "e", minutes_before=60)
    await world.store.save_schedule(Schedule("r", "Dentist", "event_reminder", NOW, event=link))
    await world.schedules.tick()
    data = world.telegram.button("Snooze")
    world.clock.now = NOW + timedelta(minutes=61)
    world.google.errors = [TimeoutError("c1")]
    await world.tap(data)
    assert "Tap the button to try again" in world.telegram.texts[-1]
    assert world.telegram.cleared == []
    await world.tap(data)
    assert "has already started" in world.telegram.texts[-1]


async def test_stop_sets_flag(world):
    await world.store.claim_run("tg-0", "chat", NOW)
    await world.tap("stop:tg-0")
    assert (await world.store.get_run("tg-0")).stop_requested
    await world.store.finish_run("tg-0", "stopped")
    await world.tap("stop:tg-0")
    assert world.telegram.answered == ["Stopping.", "That request has already ended."]


async def test_reminder_buttons(world):
    for id in ("a", "b"):
        await world.store.save_schedule(Schedule(id, "Call", "reminder", NOW, text="Call"))
    await world.http.post("/tick", headers=token())
    done, snooze = world.telegram.sent[0][1][0][1], world.telegram.sent[1][1][1][1]
    await world.tap(done)
    await world.tap(snooze)
    assert world.telegram.texts[2:] == ["Done.", "I'll remind you on 2026-12-25 11:00."]
    await world.tap(done)
    assert world.telegram.answered[-1].startswith(EXPIRED)


async def test_failed_snooze_keeps_the_buttons(world, monkeypatch):
    await world.store.save_schedule(Schedule("a", "Call", "reminder", NOW, text="Call"))
    await world.http.post("/tick", headers=token())

    async def fail(*_):
        raise ConnectionError

    monkeypatch.setattr(world.store, "claim_notice", fail)
    assert await world.tap(world.telegram.button("Snooze")) == 200
    assert "try again" in world.telegram.texts[-1] and world.telegram.cleared == []


async def sent_check(world) -> tuple[str, str]:
    """A sheet check with four due rows, as the data of its buttons Done and Tomorrow."""
    world.clock.now = NOW + timedelta(days=1)
    check = SheetCheck(PLANTS, "Sheet1", 3, "A", "E", "D", "Needs water")
    due = Schedule("water", "Plant check", "sheet_check", world.clock.now, check=check)
    await world.store.save_schedule(due)
    await world.schedules.tick()
    buttons = world.telegram.button("Done"), world.telegram.button("Tomorrow")
    world.telegram.sent.clear()
    return buttons


def tap_during_done(world, monkeypatch, data: str) -> None:
    """The next Done on a sheet check is followed by another tap before it reads the sheet."""
    cells = world.sheets.cells

    async def tapped_again(*args):
        monkeypatch.setattr(world.sheets, "cells", cells)
        await world.tap(data, id="during")
        return await cells(*args)

    monkeypatch.setattr(world.sheets, "cells", tapped_again)


@pytest.mark.parametrize("other", [0, 1], ids=["Done", "Tomorrow"])
@pytest.mark.parametrize("when", ["error", "write_error"])
async def test_a_tap_during_a_done_that_fails_keeps_the_buttons(world, monkeypatch, other, when):
    buttons = await sent_check(world)
    done, other = buttons[0], buttons[other]
    tap_during_done(world, monkeypatch, other)
    setattr(world.fake, when, http_error(503))
    await world.tap(done, id="first")
    [text] = world.telegram.texts
    assert "Tap Done to try again" in text and world.telegram.answered == [BUSY, ""]
    assert world.telegram.cleared == []
    # Telegram can deliver the failed tap again. It must not count as the owner's next one.
    setattr(world.fake, when, None)
    world.fake.writes.clear()
    await world.tap(done, id="first")
    assert world.fake.writes == [] and world.telegram.cleared == []
    # The button that the message names is there, works once, and then goes.
    await world.tap(done, id="later")
    assert len(world.fake.writes) == 4 and world.telegram.cleared == [7]
    await world.tap(done, id="first")
    assert len(world.fake.writes) == 4
    for data in (done, other):
        await world.tap(data, id="last")
        assert world.telegram.answered[-1].startswith(EXPIRED)
    assert len(world.fake.writes) == 4 and world.telegram.cleared == [7, 7, 7]


@pytest.mark.parametrize("other", [0, 1], ids=["Done", "Tomorrow"])
async def test_a_tap_during_a_done_that_succeeds_leaves_no_buttons(world, monkeypatch, other):
    buttons = await sent_check(world)
    tap_during_done(world, monkeypatch, buttons[other])
    await world.tap(buttons[0], id="first")
    assert len(world.fake.writes) == 4 and world.telegram.cleared == [7]
    assert len(world.telegram.texts) == 1 and world.telegram.answered == [BUSY, ""]


async def test_a_tap_just_before_done_fails_keeps_the_buttons(world, monkeypatch):
    """It was refused during the work, and looks why only when the button works again."""
    done, _ = await sent_check(world)

    async def refused(*_, **__):
        return None

    monkeypatch.setattr(world.store, "claim_notice", refused)
    await world.tap(done, id="second")
    assert world.telegram.answered == [BUSY] and world.telegram.cleared == []


async def test_tomorrow_works_after_a_done_that_failed(world):
    done, tomorrow = await sent_check(world)
    world.fake.error = http_error(503)
    await world.tap(done, id="first")
    world.fake.error = None
    await world.tap(tomorrow, id="second")
    assert "2026-12-27" in world.telegram.texts[-1] and world.telegram.cleared == [7]
    await world.tap(done, id="first")
    assert len(world.telegram.texts) == 2 and world.fake.writes == []


async def test_old_buttons_of_a_sheet_check_go(world):
    buttons = await sent_check(world)
    world.clock.now += timedelta(hours=24, minutes=1)
    for data in buttons:
        await world.tap(data)
    assert all(a.startswith(EXPIRED) for a in world.telegram.answered)
    assert world.telegram.cleared == [7, 7] and world.fake.writes == []


# Queue


async def test_queue_needs_an_address():
    settings = Settings(**{**vars(SETTINGS), "service_url": ""})
    with pytest.raises(RuntimeError, match="SERVICE_URL"):
        await Queue(FakeTasks(), settings).add(SimpleNamespace(run_id="tg-1"))
