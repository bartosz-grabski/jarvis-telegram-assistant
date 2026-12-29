"""Ask the deployed bot one question that only reads, and check that no sheet changed.

The answer arrives in Telegram. The secret and the owner's ID are never printed.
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

import httpx
from drive_access_test import CALL_SECONDS, bot_services
from google.cloud import firestore
from push_secrets import WEBHOOK_SECRET, ScriptError, setting
from set_webhook import service_url, stored

from assistant.drive import Folder
from assistant.sheets import SHEET_TYPE, _quoted, _span

QUESTION = "Which files can you see? Just list them, don't change anything."
WAIT_SECONDS = 300  # a run may take 180 s, and can wait in the queue first
PAUSE = 3


def ask(
    http: httpx.Client,
    url: str,
    secret: str,
    owner: int,
    snapshot: Callable[[], dict],
    status_of: Callable[[str], str | None],
    question: str = QUESTION,
) -> None:
    before = _read(snapshot)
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
    if _read(snapshot) != before:
        raise ScriptError("A sheet changed while the bot answered. Look at it before going on.")
    if ended is None:
        raise ScriptError(f"The run has not ended after {WAIT_SECONDS} s. Look at the logs.")
    if ended != "done":
        raise ScriptError(f"The run ended as {ended}. Look at the logs.")
    print("The run is done, and every sheet is unchanged.")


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


def _read(snapshot: Callable[[], dict]) -> dict:
    try:
        return snapshot()
    except Exception as error:  # Google's own text can quote the address with its IDs
        raise ScriptError(f"Could not read the sheets: {type(error).__name__}") from None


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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--question", default=QUESTION, help="never ask it to change anything")
    question = parser.parse_args().question
    project = setting("project_id")
    folder, owner = setting("folder_id"), int(setting("owner_id"))
    drive, sheets = bot_services(f"assistant@{project}.iam.gserviceaccount.com")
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
        )


if __name__ == "__main__":
    try:
        main()
    except ScriptError as error:
        sys.exit(str(error))
