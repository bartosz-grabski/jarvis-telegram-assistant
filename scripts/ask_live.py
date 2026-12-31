"""Ask the deployed bot one question that only reads, and check that no sheet or event changed.

The answer arrives in Telegram. Secrets, IDs, and the names of files and events are never printed.
The events are those of the calendars in `calendar_ids`, and are only read.
Needs `gcloud auth application-default login`.

    uv run python scripts/ask_live.py [--question TEXT]

Only ever ask for something that changes nothing.
"""

import argparse
import asyncio
import secrets
import sys
import time
from collections.abc import Callable
from typing import Any

import google.auth
import httpx
from drive_access_test import CALL_SECONDS, bot_services
from google.auth import impersonated_credentials
from google.cloud import firestore
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from push_secrets import WEBHOOK_SECRET, ScriptError, list_setting, setting
from set_webhook import service_url, stored

from assistant.drive import Folder
from assistant.sheets import SHEET_TYPE, _quoted, _span

QUESTION = "Which files can you see? Just list them, don't change anything."
WAIT_SECONDS = 300  # a run may take 180 s, and can wait in the queue first
PAUSE = 3
READ_ONLY = "https://www.googleapis.com/auth/calendar.events.readonly"
CLOUD = "https://www.googleapis.com/auth/cloud-platform"


def ask(
    http: httpx.Client,
    url: str,
    secret: str,
    owner: int,
    snapshot: Callable[[], dict],
    status_of: Callable[[str], str | None],
    question: str = QUESTION,
    events: Callable[[], dict] = dict,
) -> None:
    """`events` gives nothing if no calendar is set up."""
    before, events_before = _read(snapshot, "sheets"), _read(events, "calendar")
    if not before:
        raise ScriptError("Found no sheet in the folder, so nothing can be checked.")
    number = 900_000_000 + secrets.randbelow(100_000_000)
    person = {"id": owner, "is_bot": False, "first_name": "Test"}
    message = {
        "message_id": number % 100_000,
        "date": int(time.time()),
        "from": person,
        "chat": {"id": owner, "type": "private"},
        "text": question,
    }
    headers = {"X-Telegram-Bot-Api-Secret-Token": secret}
    try:
        body = {"update_id": number, "message": message}
        status = http.post(f"{url}/telegram", json=body, headers=headers).status_code
    except httpx.HTTPError as error:
        raise ScriptError(f"The bot could not be reached: {type(error).__name__}") from None
    if status != 200:
        raise ScriptError(f"The bot refused the question: {status}")
    run = f"tg-{number}"
    print(f"Asked as run {run}. The answer arrives in Telegram.", flush=True)
    ended = _wait(run, status_of)
    problems = _changes(snapshot, before, "sheets", "A sheet")
    problems += _changes(events, events_before, "calendar", "An event")
    if problems:
        raise ScriptError(" ".join(problems))
    if ended is None:
        raise ScriptError(f"The run has not ended after {WAIT_SECONDS} s. Look at the logs.")
    if ended != "done":
        raise ScriptError(f"The run ended as {ended}. Look at the logs.")
    what = "every sheet and calendar event" if events_before else "every sheet"
    print(f"The run is done, and {what} is unchanged.")


def _changes(snapshot: Callable[[], dict], before: dict, where: str, what: str) -> list[str]:
    """What is wrong now, if anything. A failure here must not hide what else is known."""
    try:
        same = _read(snapshot, where) == before
    except ScriptError as error:
        return [str(error)]
    return [] if same else [f"{what} changed while the bot answered. Look at it before going on."]


def _wait(run: str, status_of: Callable[[str], str | None]) -> str | None:
    """How the run ended, or None if it hasn't."""
    until = time.monotonic() + WAIT_SECONDS
    while True:
        try:
            status = status_of(run)
        except Exception as error:
            raise ScriptError(f"Could not read the run: {type(error).__name__}") from None
        if status not in (None, "running"):
            return status
        if time.monotonic() >= until:
            return None
        time.sleep(PAUSE)


def _read(snapshot: Callable[[], dict], where: str) -> dict:
    try:
        return snapshot()
    except Exception as error:  # Google's own text can quote the address with its IDs
        status = f" {error.status_code}" if isinstance(error, HttpError) else ""
        raise ScriptError(f"Could not read the {where}: {type(error).__name__}{status}") from None


def read_sheets(drive: Any, sheets: Any, folder: str) -> dict:
    """Every cell of every sheet the bot can reach, with formulas and not their results."""
    files = asyncio.run(Folder(drive, folder, CALL_SECONDS).files())
    found = {}
    for id in [file.id for file in files if file.mime_type == SHEET_TYPE]:
        book = sheets.spreadsheets()
        info = book.get(spreadsheetId=id, fields="sheets.properties(title,gridProperties)")
        ranges = []
        for tab in info.execute()["sheets"]:
            # Tabs that hold only a chart have no grid.
            if grid := tab["properties"].get("gridProperties"):
                cells = _span((1, 1), (grid["rowCount"], grid["columnCount"]))
                ranges.append(_quoted(tab["properties"]["title"], cells))
        request = book.values().batchGet(
            spreadsheetId=id,
            ranges=ranges,
            valueRenderOption="FORMULA",
            dateTimeRenderOption="SERIAL_NUMBER",
        )
        parts = request.execute()["valueRanges"] if ranges else []
        found[id] = [(name, part.get("values")) for name, part in zip(ranges, parts, strict=True)]
    return found


def calendar_as_bot(assistant: str) -> Any:
    owner, _ = google.auth.default(scopes=[CLOUD])
    bot = impersonated_credentials.Credentials(owner, assistant, [READ_ONLY])
    return build("calendar", "v3", credentials=bot, cache_discovery=False)


def read_events(service: Any, ids: list[str]) -> dict:
    """The version of every event in these calendars, old ones too. Google renews it with each edit.

    A series counts as one, and each of its events that was changed or cancelled alone as another.
    """
    found = {}
    for id in ids:
        versions, token = {}, None
        while True:
            request = service.events().list(
                calendarId=id,
                maxResults=2500,
                pageToken=token,
                fields="nextPageToken,items(id,etag)",
            )
            page = request.execute()
            versions |= {event["id"]: event["etag"] for event in page.get("items", [])}
            token = page.get("nextPageToken")
            if not token:
                break
        found[id] = versions
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--question", default=QUESTION, help="never ask it to change anything")
    question = parser.parse_args().question
    project = setting("project_id")
    folder, owner = setting("folder_id"), int(setting("owner_id"))
    assistant = f"assistant@{project}.iam.gserviceaccount.com"
    calendars = list_setting("calendar_ids")
    drive, sheets = bot_services(assistant)
    calendar = calendar_as_bot(assistant) if calendars else None
    runs = firestore.Client(project=project).collection("runs")
    with httpx.Client(timeout=30) as http:
        ask(
            http,
            service_url(),
            stored(WEBHOOK_SECRET),
            owner,
            lambda: read_sheets(drive, sheets, folder),
            lambda run: runs.document(run).get().get("status"),
            question,
            lambda: read_events(calendar, calendars),
        )


if __name__ == "__main__":
    try:
        main()
    except ScriptError as error:
        sys.exit(str(error))
