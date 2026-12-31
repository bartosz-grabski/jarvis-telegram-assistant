"""How main.py connects the real clients, and what they ask Google for."""

import asyncio
import importlib
import logging
import re
import sys
from dataclasses import fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import google.auth
import pytest
import uvicorn
from google.api_core.client_options import ClientOptions
from google.api_core.exceptions import GoogleAPICallError, RetryError
from google.auth.credentials import AnonymousCredentials
from google.oauth2 import id_token

from assistant import queue as queue_module
from assistant.config import Limits
from assistant.drive import Folder
from assistant.event_links import Followers
from assistant.runner import RunRequest
from assistant.sheets import CellChange, Sheets
from assistant.store import MemoryStore
from tests.fakes import PLANTS, FakeDrive, FakeRequest, FakeSheets, plant_sheets
from tests.test_end_to_end import Clock

VARIABLES = Path(__file__).parent.parent / "infra" / "main" / "variables.tf"
# Every value differs, so that two swapped settings are noticed.
ENV = {
    "OWNER_ID": "42",
    "FOLDER_ID": "the-folder",
    "PROJECT_ID": "the-project",
    "REGION": "the-region",
    "QUEUE": "the-queue",
    "SERVICE_URL": "https://bot.example",
    "INVOKER_EMAIL": "invoker@example.iam.gserviceaccount.com",
    "TELEGRAM_TOKEN": "the-telegram-token",
    "WEBHOOK_SECRET": "the-webhook-secret",
    "ANTHROPIC_API_KEY": "the-anthropic-key",
    "DRIVE_USER_TOKEN": "the-sign-in",
    "OWNER_NAME": "Ada",
    "TIME_ZONE": "Asia/Kolkata",
    "LIMIT_GOOGLE_CALL": "7",
    "CALENDAR_IDS": '["home", "work"]',
    "ASSISTANT_EMAIL": "bot@example.com",
}


@pytest.fixture
def scopes() -> list:
    return []


@pytest.fixture
def main(monkeypatch, scopes):
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)

    def default(**options):
        scopes.append(set(options.get("scopes") or []))
        return AnonymousCredentials(), "another-project"

    monkeypatch.setattr(google.auth, "default", default)
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    sys.modules.pop("assistant.main", None)
    try:
        yield importlib.import_module("assistant.main")
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
        sys.modules.pop("assistant.main", None)


def test_google_token_is_checked_for_this_service(main, monkeypatch):
    seen = []

    def verify(token, request, audience):
        seen.append((token, callable(request), audience))
        return {"email": "someone"}

    monkeypatch.setattr(id_token, "verify_oauth2_token", verify)
    assert main.verify_token("a-token", "https://bot.example") == {"email": "someone"}
    assert seen == [("a-token", True, "https://bot.example")]


async def test_bot_signs_in_with_full_drive_and_sheets_access(main, scopes):
    main.build(ENV)
    # The Firestore and Cloud Tasks clients ask for scopes of their own.
    assert {
        "https://www.googleapis.com/auth/drive",
        "https://www.googleapis.com/auth/spreadsheets",
    } in scopes
    # On its own, so that neither sign-in can do what the other does.
    assert {"https://www.googleapis.com/auth/calendar.events"} in scopes


async def test_each_client_gets_its_own_setting(main, monkeypatch):
    made: dict[str, tuple[tuple, dict]] = {}

    def record(name: str) -> None:
        real = getattr(main, name)

        def make(*args: Any, **options: Any) -> Any:
            made[name] = args, options
            return real(*args, **options)

        monkeypatch.setattr(main, name, make)

    names = ["AsyncClient", "Telegram", "Folder", "Creator", "AsyncAnthropic", "Queue"]
    for name in [*names, "calendar_service", "Calendars", "Schedules", "create_app"]:
        record(name)
    make_agent = main.ClaudeAgent
    contexts = []

    def agent(claude: Any, registry: Any, context: Any, *rest: Any) -> Any:
        contexts.append(context("r1"))
        return make_agent(claude, registry, context, *rest)

    monkeypatch.setattr(main, "ClaudeAgent", agent)
    main.build(ENV)

    assert made["calendar_service"][0] == (7,)
    ids, address, seconds, zone, limits = made["Calendars"][0][1:]
    assert (ids, address, seconds) == (("home", "work"), "bot@example.com", 7)
    assert (zone.key, limits.google_call) == ("Asia/Kolkata", 7)
    assert isinstance(made["Calendars"][1]["follow"], Followers)
    [context] = contexts
    assert made["Schedules"][1]["calendars"] is context.calendars
    assert context.calendars.ids == ("home", "work")
    assert made["AsyncClient"][1] == {"project": "the-project"}
    assert made["Telegram"][0][:2] == ("the-telegram-token", 42)
    assert made["Folder"][0][1:] == ("the-folder", 7)
    token_source, *creator = made["Creator"][0]
    assert token_source() == "the-sign-in"
    assert creator[0] == "the-folder" and creator[2] == 7
    assert made["AsyncAnthropic"][1]["api_key"] == "the-anthropic-key"
    settings = made["create_app"][0][0]
    assert made["Queue"][0][1] is settings
    assert (settings.webhook_secret, settings.service_url) == (
        "the-webhook-secret",
        "https://bot.example",
    )
    assert main.verify_token in made["create_app"][0]


def test_real_queue_client_works_in_the_server_loop(main, monkeypatch):
    """Not async, because a client made before the server's loop starts fails on its first call."""
    queues, errors = [], []
    real = main.Queue

    def queue(*args):
        queues.append(real(*args))
        return queues[-1]

    async def use_queue(server) -> None:
        # Refused connection: it must fail for that reason, not because of the loop.
        client = queues[0]._client
        assert client.transport.grpc_channel._loop is asyncio.get_running_loop()
        try:
            await queues[0].add(RunRequest("tg-1", "hi", datetime.now(UTC), "chat"))
        except Exception as error:
            errors.append(error)

    options = ClientOptions(api_endpoint="127.0.0.1:1")
    make = main.CloudTasksAsyncClient
    monkeypatch.setattr(main, "CloudTasksAsyncClient", lambda: make(client_options=options))
    monkeypatch.setattr(main, "Queue", queue)
    monkeypatch.setattr(queue_module, "CALL_SECONDS", 0.5)
    monkeypatch.setattr(uvicorn.Server, "serve", use_queue)
    asyncio.run(main.serve(ENV))
    [error] = errors
    assert isinstance(error, GoogleAPICallError | RetryError), repr(error)


def test_terraform_offers_every_limit():
    block = re.search(r'variable "limits" \{.*?\n\}', VARIABLES.read_text(), re.DOTALL)
    assert block
    listed = re.search(r"setsubtract\(keys\(var\.limits\), \[(.*?)\]\)", block[0], re.DOTALL)
    assert set(re.findall(r'"(\w+)"', listed[1])) == {f.name for f in fields(Limits)}


def test_terraform_passes_the_owner_settings():
    service = (VARIABLES.parent / "service.tf").read_text()
    for name in ("OWNER_NAME", "TIME_ZONE", "DECIMAL_SEPARATOR", "INSTRUCTIONS"):
        assert re.search(rf"^\s*{name}\s*=", service, re.MULTILINE), name


def test_terraform_passes_the_calendar_settings():
    service = (VARIABLES.parent / "service.tf").read_text()
    for name, value in (
        ("CALENDAR_IDS", "jsonencode(var.calendar_ids)"),
        ("ASSISTANT_EMAIL", "data.google_service_account.assistant.email"),
    ):
        assert re.search(rf"^\s*{name}\s*=\s*{re.escape(value)}$", service, re.MULTILINE), name


# Google returns only the fields that were asked for


def only(fields_asked: str, data: Any) -> Any:
    """Apply a field mask such as "nextPageToken,files(id,name)"."""
    if isinstance(data, list):
        return [only(fields_asked, item) for item in data]
    found = {}
    for name, inner in _split(fields_asked):
        if name in data:
            found[name] = only(inner, data[name]) if inner else data[name]
    return found


def _split(mask: str) -> list[tuple[str, str]]:
    parts, depth, start = [], 0, 0
    for i, letter in enumerate(mask + ","):
        depth += (letter == "(") - (letter == ")")
        if letter == "," and depth == 0:
            name, _, inner = mask[start:i].partition("(")
            parts.append((name, inner.removesuffix(")")))
            start = i + 1
    return parts


class StrictDrive(FakeDrive):
    def list(self, *, fields: str, **options: Any) -> FakeRequest:
        request = super().list(fields=fields, **options)
        return FakeRequest(lambda: only(fields, request.execute()))


class StrictSheets(FakeSheets):
    def get(self, *, spreadsheetId: str, fields: str) -> FakeRequest:
        request = super().get(spreadsheetId=spreadsheetId, fields=fields)
        return FakeRequest(lambda: only(fields, request.execute()))


async def test_fields_asked_of_google_are_enough():
    drive, google_sheets = StrictDrive(page_size=1), StrictSheets()
    drive.add_folder("garden", "Garden", "root")
    drive.add(PLANTS, "Plants", "garden")
    drive.add("other", "Other", "root")
    google_sheets.files = plant_sheets().files
    folder = Folder(drive, "root", 15)
    assert {f.path for f in await folder.files()} == {"Garden/Plants", "Other"}

    sheets = Sheets(google_sheets, folder, MemoryStore(), Limits(), Clock())
    assert (await sheets.read(PLANTS))["tab"] == "Sheet1"
    # C1 is inside the merged title, where Google would drop the value.
    result = await sheets.change("tg-1", PLANTS, "Sheet1", [CellChange("C1", "", "x")])
    assert (result.status, google_sheets.writes) == ("conflict", [])
