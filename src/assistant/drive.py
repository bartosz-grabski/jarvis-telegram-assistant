"""Finds files in the one shared Drive folder. Nothing outside it can be used."""

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import google.auth
import httplib2
from google.auth.exceptions import GoogleAuthError, TransportError
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import HttpRequest
from httplib2 import HttpLib2Error

SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
]
# Asked for apart from SCOPES, so that neither sign-in can do what the other does.
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"
FOLDER_TYPE = "application/vnd.google-apps.folder"
FILE_FIELDS = "id,name,mimeType,modifiedTime,size"
CACHE_SECONDS = 60


class NotInFolder(Exception):
    """The file is not in the shared folder."""


@dataclass(frozen=True)
class DriveFile:
    """`path` starts inside the shared folder and ends with the file's name."""

    id: str
    name: str
    path: str
    mime_type: str
    modified: str
    size: int = 0  # in bytes; for Google's own file types, not what a download would have

    @classmethod
    def from_api(cls, item: dict, parent_path: str = "") -> DriveFile:
        path = parent_path + item["name"]
        size = int(item.get("size", 0))
        return cls(item["id"], item["name"], path, item["mimeType"], item["modifiedTime"], size)


def google_services(google_call_seconds: float = 15) -> tuple[Any, Any]:
    """The Drive and Sheets services, signed in as the bot's service account."""
    credentials, _ = google.auth.default(scopes=SCOPES)
    return services_for(credentials, google_call_seconds)


def calendar_service(google_call_seconds: float = 15) -> Any:
    """The Calendar service, signed in as the bot's service account."""
    credentials, _ = google.auth.default(scopes=[CALENDAR_SCOPE])
    return _service("calendar", "v3", credentials, google_call_seconds)


def services_for(credentials: Any, google_call_seconds: float) -> tuple[Any, Any]:
    drive = _service("drive", "v3", credentials, google_call_seconds)
    return drive, _service("sheets", "v4", credentials, google_call_seconds)


def _service(name: str, version: str, credentials: Any, google_call_seconds: float) -> Any:
    def http() -> AuthorizedHttp:
        return AuthorizedHttp(credentials, http=httplib2.Http(timeout=google_call_seconds))

    # httplib2 is not thread-safe, so every request gets its own connection.
    def request(_shared_http: Any, *args: Any, **kwargs: Any) -> HttpRequest:
        return HttpRequest(http(), *args, **kwargs)

    return build(name, version, http=http(), requestBuilder=request, cache_discovery=False)


async def call_google(request: Any, seconds: float) -> Any:
    """Run a request in a thread. After a TimeoutError, a write may still have gone through."""
    return await asyncio.wait_for(asyncio.to_thread(request.execute), seconds)


def is_temporary(error: Exception) -> bool:
    if isinstance(error, HttpError):
        return error.status_code == 429 or error.status_code >= 500
    if isinstance(error, GoogleAuthError):
        return isinstance(error, TransportError) or error.retryable
    return isinstance(error, OSError | HttpLib2Error)  # OSError includes TimeoutError.


class Folder:
    def __init__(
        self,
        service: Any,
        folder_id: str,
        google_call_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._service = service
        self._folder_id = folder_id
        self._seconds = google_call_seconds
        self._clock = clock
        self._lock = asyncio.Lock()
        self._cached: list[DriveFile] | None = None
        self._cached_at = 0.0

    async def files(self) -> list[DriveFile]:
        """Every file in the folder and its subfolders, without the subfolders themselves."""
        async with self._lock:
            if self._cached is None or self._clock() - self._cached_at >= CACHE_SECONDS:
                self._cached = await self._walk()
                self._cached_at = self._clock()
            return list(self._cached)

    async def require(self, file_id: str) -> DriveFile:
        for file in await self.files():
            if file.id == file_id:
                return file
        raise NotInFolder("That file is not in the shared folder.")

    async def refresh(self) -> None:
        """Make the next files() call read Drive again."""
        async with self._lock:
            self._cached = None

    async def _walk(self) -> list[DriveFile]:
        # The service account finds files only when the query names their parent.
        found: list[DriveFile] = []
        seen = {self._folder_id}
        level = [(self._folder_id, "")]
        while level:
            contents = await asyncio.gather(*(self._children(id) for id, _ in level))
            next_level = []
            for (_, path), items in zip(level, contents, strict=True):
                for item in items:
                    if item["mimeType"] != FOLDER_TYPE:
                        found.append(DriveFile.from_api(item, path))
                    elif item["id"] not in seen:
                        seen.add(item["id"])
                        next_level.append((item["id"], f"{path}{item['name']}/"))
            level = next_level
        return found

    async def _children(self, parent_id: str) -> list[dict]:
        items: list[dict] = []
        token = None
        while True:
            request = self._service.files().list(
                q=f"'{parent_id}' in parents and trashed=false",
                fields=f"nextPageToken,files({FILE_FIELDS})",
                pageSize=1000,
                pageToken=token,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            page = await call_google(request, self._seconds)
            items += page.get("files", [])
            token = page.get("nextPageToken")
            if not token:
                return items
