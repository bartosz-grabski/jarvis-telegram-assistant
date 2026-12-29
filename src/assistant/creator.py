"""Creates sheets with the owner's drive.file sign-in, since the bot's account can't own files."""

import json
from collections.abc import Callable
from typing import Any

from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials
from googleapiclient.errors import HttpError

from assistant.drive import FILE_FIELDS, DriveFile, Folder, call_google, services_for

DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"
SHEET_TYPE = "application/vnd.google-apps.spreadsheet"


RENEW = (
    "I can't create files until the Google sign-in is renewed: "
    "run scripts/authorize_drive.py, then restart the bot."
)
# Signing in again would not help: Terraform must also give the bot the secret.
NOT_SET_UP = (
    'Creating files isn\'t set up yet. See "Letting the bot create sheets" in infra/README.md.'
)


class SignInNeeded(Exception):
    """The sign-in is missing, revoked or expired. Only file creation is affected."""

    def __init__(self, advice: str = RENEW) -> None:
        super().__init__(advice)


class HeadersNotSaved(Exception):
    """The sheet exists, but its headers may be missing. Creating it again would duplicate it."""

    def __init__(self, file: DriveFile) -> None:
        super().__init__("The sheet was created, but its headers could not be saved.")
        self.file = file


class Creator:
    def __init__(
        self,
        token_source: Callable[[], str | None],
        folder_id: str,
        folder: Folder,
        google_call_seconds: float = 15,
        connect: Callable[[Any, float], tuple[Any, Any]] = services_for,
    ) -> None:
        """`token_source` returns the sign-in as JSON, or None if there isn't one."""
        self._token_source = token_source
        self._folder_id = folder_id
        self._folder = folder
        self._seconds = google_call_seconds
        self._connect = connect

    async def create_sheet(self, name: str, headers: list[str]) -> DriveFile:
        drive, sheets = self._connect(self._credentials(), self._seconds)
        create = drive.files().create(
            body={"name": name, "mimeType": SHEET_TYPE, "parents": [self._folder_id]},
            fields=FILE_FIELDS,
            supportsAllDrives=True,
        )
        try:
            file = DriveFile.from_api(await call_google(create, self._seconds))
        except (RefreshError, HttpError) as error:
            if _refused(error):
                raise SignInNeeded from error
            raise
        finally:
            # Also after a failure: a timed-out request may still have created the file.
            await self._folder.refresh()

        # RAW keeps a header such as "=total" as text.
        write_headers = (
            sheets.spreadsheets()
            .values()
            .update(
                spreadsheetId=file.id,
                range="A1",
                valueInputOption="RAW",
                body={"values": [headers]},
            )
        )
        try:
            await call_google(write_headers, self._seconds)
        except Exception as error:
            raise HeadersNotSaved(file) from error
        return file

    def _credentials(self) -> Credentials:
        token = self._token_source()
        if not token:
            raise SignInNeeded(NOT_SET_UP)
        try:
            info = json.loads(token)
            return Credentials.from_authorized_user_info(info, [DRIVE_FILE_SCOPE])
        except ValueError, AttributeError:
            # Without the cause, which could quote the token.
            raise SignInNeeded from None


def _refused(error: RefreshError | HttpError) -> bool:
    if isinstance(error, RefreshError):
        return not error.retryable
    return error.status_code == 401
