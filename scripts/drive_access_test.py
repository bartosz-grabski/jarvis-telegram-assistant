"""Check that a sheet created with the owner's sign-in can be read and edited by the bot.

Needs `gcloud auth application-default login` and a sign-in stored by authorize_drive.py.
Leaves one test sheet in the folder; delete it by hand.

    uv run python scripts/drive_access_test.py --folder FOLDER_ID
    uv run python scripts/drive_access_test.py --create-folder "Jarvis test"

The second form is for when Google refuses to create a file in a folder made by hand.
It creates a folder with the owner's sign-in and shares it with the bot as Editor.
"""

import argparse
import asyncio
import json
import sys
from collections.abc import Awaitable
from datetime import UTC, datetime
from typing import Any

import google.auth
from google.auth import impersonated_credentials
from google.cloud import secretmanager
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError
from push_secrets import ScriptError, setting

from assistant.creator import DRIVE_FILE_SCOPE, Creator
from assistant.drive import FOLDER_TYPE, SCOPES, Folder, call_google, services_for

CALL_SECONDS = 15
HEADERS = ["first", "second"]
ROW = ["written", "by the bot"]


class StepFailed(Exception):
    pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Test file creation and access.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--folder", help="ID of a folder shared with the bot as Editor")
    target.add_argument("--create-folder", metavar="NAME", help="create and share a folder first")
    parser.add_argument("--project", help="default is project_id in terraform.tfvars")
    parser.add_argument("--secret", default="drive-user-token")
    parser.add_argument("--assistant", help="the bot's address; default is assistant@<project>")
    args = parser.parse_args()
    try:
        args.project = args.project or setting("project_id")
    except ScriptError as error:
        sys.exit(str(error))
    assistant = args.assistant or f"assistant@{args.project}.iam.gserviceaccount.com"
    try:
        asyncio.run(check(args, assistant))
    except StepFailed:
        return 1
    print("All steps worked.")
    return 0


async def check(args: argparse.Namespace, assistant: str) -> None:
    name = f"projects/{args.project}/secrets/{args.secret}/versions/latest"
    token = await step("Read the sign-in", asyncio.to_thread(read_secret, name))
    drive, sheets = await step("Act as the bot", asyncio.to_thread(bot_services, assistant))

    folder_id = args.folder
    if args.create_folder:
        folder_id = await step(
            "Create and share a folder", create_folder(token, args.create_folder, assistant)
        )
        print(f"Folder ID: {folder_id}")

    folder = Folder(drive, folder_id, CALL_SECONDS)
    creator = Creator(lambda: token, folder_id, folder, CALL_SECONDS)
    title = f"Access test {datetime.now(UTC):%Y-%m-%d %H:%M} UTC"
    file = await step("Create a sheet as the owner", creator.create_sheet(title, HEADERS))
    await step("Find it in the folder as the bot", folder.require(file.id))
    await step("Read it as the bot", expect_row(sheets, file.id, "A1:B1", HEADERS))
    await step("Edit it as the bot", write_row(sheets, file.id, "A2:B2", ROW))
    print(f"Delete the test sheet when you're done: {title}")


async def step[T](name: str, work: Awaitable[T]) -> T:
    try:
        result = await work
    except Exception as error:
        status = f" {error.status_code}" if isinstance(error, HttpError) else ""
        print(f"FAILED  {name}: {type(error).__name__}{status}", file=sys.stderr)
        raise StepFailed from None
    print(f"ok      {name}")
    return result


def read_secret(name: str) -> str:
    client = secretmanager.SecretManagerServiceClient()
    return client.access_secret_version(name=name).payload.data.decode()


def bot_services(assistant: str) -> tuple[Any, Any]:
    owner, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    bot = impersonated_credentials.Credentials(owner, assistant, SCOPES)
    return services_for(bot, CALL_SECONDS)


async def create_folder(token: str, name: str, assistant: str) -> str:
    owner = Credentials.from_authorized_user_info(json.loads(token), [DRIVE_FILE_SCOPE])
    drive, _ = services_for(owner, CALL_SECONDS)
    body = {"name": name, "mimeType": FOLDER_TYPE}
    folder = await call_google(drive.files().create(body=body, fields="id"), CALL_SECONDS)
    share = drive.permissions().create(
        fileId=folder["id"],
        body={"type": "user", "role": "writer", "emailAddress": assistant},
        sendNotificationEmail=False,
    )
    await call_google(share, CALL_SECONDS)
    return folder["id"]


async def expect_row(sheets: Any, file_id: str, cells: str, expected: list[str]) -> None:
    request = sheets.spreadsheets().values().get(spreadsheetId=file_id, range=cells)
    found = await call_google(request, CALL_SECONDS)
    if found.get("values") != [expected]:
        raise ValueError("The cells don't hold the expected values")


async def write_row(sheets: Any, file_id: str, cells: str, row: list[str]) -> None:
    request = (
        sheets.spreadsheets()
        .values()
        .update(spreadsheetId=file_id, range=cells, valueInputOption="RAW", body={"values": [row]})
    )
    await call_google(request, CALL_SECONDS)
    await expect_row(sheets, file_id, cells, row)


if __name__ == "__main__":
    sys.exit(main())
