import json
import time
from typing import Any

import google.auth
import pytest
from google.auth.credentials import AnonymousCredentials
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from assistant.creator import DRIVE_FILE_SCOPE, Creator, HeadersNotSaved, SignInNeeded
from assistant.drive import (
    DriveFile,
    Folder,
    NotInFolder,
    calendar_service,
    call_google,
    services_for,
)
from tests.fakes import FakeDrive, FakeRequest, http_error

ROOT = "root"
TOKEN = json.dumps({"refresh_token": "r", "client_id": "c", "client_secret": "s"})


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def drive() -> FakeDrive:
    fake = FakeDrive()
    fake.add("plants", "Plants", ROOT)
    return fake


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def folder(drive, clock) -> Folder:
    return Folder(drive, ROOT, 15, clock)


async def ids(folder: Folder) -> list[str]:
    return [f.id for f in await folder.files()]


# Listing


async def test_nested_files_are_listed_with_paths(drive, folder):
    drive.add_folder("home", "Home", ROOT)
    drive.add_folder("garden", "Garden", "home")
    drive.add("seeds", "Seeds", "garden")
    assert {f.id: f.path for f in await folder.files()} == {
        "plants": "Plants",
        "seeds": "Home/Garden/Seeds",
    }
    assert (await folder.files())[0] == DriveFile(
        id="plants",
        name="Plants",
        path="Plants",
        mime_type="application/vnd.google-apps.spreadsheet",
        modified="2026-12-25T09:00:00.000Z",
    )


async def test_every_page_is_read(drive, folder):
    drive.page_size = 2
    for n in range(4):
        drive.add(f"f{n}", f"File {n}", ROOT)
    assert await ids(folder) == ["plants", "f0", "f1", "f2", "f3"]


async def test_trashed_files_are_excluded(drive, folder):
    drive.add("old", "Old", ROOT, trashed=True)
    assert await ids(folder) == ["plants"]


async def test_folder_loop_ends(drive, folder):
    drive.add_folder("a", "A", ROOT)
    drive.add_folder("b", "B", "a")
    drive.add_folder("a", "A", "b")
    drive.add_folder(ROOT, "Root", "b")
    drive.add("deep", "Deep", "b")
    assert await ids(folder) == ["plants", "deep"]


async def test_listing_is_reused_for_60_seconds(drive, folder, clock):
    await folder.files()
    drive.add("new", "New", ROOT)
    clock.now = 59
    assert await ids(folder) == ["plants"]
    assert drive.list_calls == 1
    clock.now = 60
    assert await ids(folder) == ["plants", "new"]


async def test_changing_the_result_does_not_change_the_cache(folder):
    (await folder.files()).clear()
    assert await ids(folder) == ["plants"]


async def test_failed_listing_is_reported_and_not_cached(drive, folder):
    drive.error = http_error(500)
    with pytest.raises(HttpError):
        await folder.files()
    drive.error = None
    assert await ids(folder) == ["plants"]


async def test_require_returns_a_file_in_the_folder(folder):
    assert (await folder.require("plants")).name == "Plants"


async def test_require_rejects_a_shared_file_outside_the_folder(drive, folder):
    drive.add("other", "Other", "someone-elses-folder")
    with pytest.raises(NotInFolder):
        await folder.require("other")


async def test_slow_call_times_out():
    with pytest.raises(TimeoutError):
        await call_google(FakeRequest(lambda: time.sleep(0.2)), 0.01)


def test_each_call_gets_its_own_connection_with_a_timeout():
    drive, sheets = services_for(object(), 15)
    first, second = drive.files().list(), drive.files().list()
    assert first.http.http is not second.http.http
    assert first.http.http.timeout == 15
    assert sheets.spreadsheets().get(spreadsheetId="x").http.http.timeout == 15


# Creating


class HeaderSheets:
    """Accepts values.update only."""

    def __init__(self) -> None:
        self.updates: list[dict] = []
        self.error: Exception | None = None

    def spreadsheets(self) -> HeaderSheets:
        return self

    def values(self) -> HeaderSheets:
        return self

    def update(self, **kwargs: Any) -> FakeRequest:
        return FakeRequest(lambda: self._update(kwargs))

    def _update(self, kwargs: dict) -> None:
        if self.error:
            raise self.error
        self.updates.append(kwargs)


@pytest.fixture
def sheets() -> HeaderSheets:
    return HeaderSheets()


@pytest.fixture
def creator(drive, sheets, folder) -> Creator:
    return Creator(lambda: TOKEN, ROOT, folder, connect=lambda *_: (drive, sheets))


async def test_created_sheet_has_headers_and_is_listed_at_once(creator, sheets, folder):
    assert await ids(folder) == ["plants"]
    file = await creator.create_sheet("Books", ["title", "=author"])
    assert (file.name, file.path) == ("Books", "Books")
    assert sheets.updates == [
        {
            "spreadsheetId": file.id,
            "range": "A1",
            "valueInputOption": "RAW",
            "body": {"values": [["title", "=author"]]},
        }
    ]
    assert file in await folder.files()


async def test_sign_in_uses_only_the_narrow_scope(drive, sheets, folder):
    seen = []

    def connect(credentials, seconds):
        seen.append((credentials.scopes, credentials.refresh_token))
        return drive, sheets

    await Creator(lambda: TOKEN, ROOT, folder, connect=connect).create_sheet("Books", ["title"])
    assert seen == [([DRIVE_FILE_SCOPE], "r")]


@pytest.mark.parametrize("error", [RefreshError("invalid_grant"), http_error(401)])
async def test_refused_token_needs_sign_in(creator, drive, folder, error):
    drive.error = error
    with pytest.raises(SignInNeeded):
        await creator.create_sheet("Books", ["title"])
    drive.error = None
    assert await ids(folder) == ["plants"]


@pytest.mark.parametrize(
    ("token", "advice"),
    [
        (None, "infra/README.md"),
        ("", "infra/README.md"),
        ("not json", "authorize_drive.py"),
        ("[]", "authorize_drive.py"),
        ("{}", "authorize_drive.py"),
    ],
)
async def test_missing_or_broken_token_needs_sign_in(drive, sheets, folder, token, advice):
    creator = Creator(lambda: token, ROOT, folder, connect=lambda *_: (drive, sheets))
    with pytest.raises(SignInNeeded) as caught:
        await creator.create_sheet("Books", ["title"])
    # Signing in again doesn't help if the bot was never given the sign-in.
    named = [a for a in ("infra/README.md", "authorize_drive.py") if a in str(caught.value)]
    assert named == [advice]
    assert await ids(folder) == ["plants"]


@pytest.mark.parametrize("error", [RefreshError("busy", retryable=True), http_error(500)])
async def test_other_failures_do_not_ask_for_a_new_sign_in(creator, drive, error):
    drive.error = error
    with pytest.raises(type(error)):
        await creator.create_sheet("Books", ["title"])


async def test_failed_headers_name_the_file_that_was_created(creator, sheets, folder):
    await folder.files()
    sheets.error = http_error(500)
    with pytest.raises(HeadersNotSaved) as caught:
        await creator.create_sheet("Books", ["title"])
    assert caught.value.file in await folder.files()


# Calendar


@pytest.fixture
def asked(monkeypatch) -> list:
    """The scopes of each sign-in."""
    scopes: list = []

    def default(**options):
        scopes.append(options.get("scopes"))
        return AnonymousCredentials(), "another-project"

    monkeypatch.setattr(google.auth, "default", default)
    return scopes


def test_the_calendar_uses_only_its_own_scope(asked):
    calendar_service()
    assert asked == [["https://www.googleapis.com/auth/calendar.events"]]


def test_each_calendar_request_has_its_own_connection(asked):
    events = calendar_service(7).events()
    first, second = events.list(calendarId="a"), events.list(calendarId="a")
    assert "/calendar/v3/" in first.uri
    assert first.http.http is not second.http.http
    assert first.http.http.timeout == 7
