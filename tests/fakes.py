"""Stand-ins for the Google services, shared by the tests. They never use the network."""

import itertools
import json
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from typing import Any
from zoneinfo import ZoneInfo

import httplib2
from googleapiclient.errors import HttpError
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, StreamObject

from assistant.config import Owner

SHEET_TYPE = "application/vnd.google-apps.spreadsheet"
FOLDER_TYPE = "application/vnd.google-apps.folder"
DAY_ZERO = date(1899, 12, 30)  # Sheets stores a date as the days since then.


class FakeRequest:
    """Like the real client, nothing happens until execute() is called."""

    def __init__(self, action: Callable[[], Any]) -> None:
        self._action = action

    def execute(self) -> Any:
        return self._action()


def http_error(status: int, reason: str = "") -> HttpError:
    content = {"error": {"errors": [{"reason": reason}]}} if reason else {}
    return HttpError(httplib2.Response({"status": str(status)}), json.dumps(content).encode())


# --- Drive ---


class FakeDrive:
    """Files are Drive API dicts, plus `parents` and `trashed`. Set `error` to fail every call."""

    def __init__(self, page_size: int = 100) -> None:
        self.items: list[dict] = []
        self.page_size = page_size
        self.list_calls = 0
        self.contents: dict[str, bytes] = {}
        self.downloads: list[str] = []
        self.exports: list[tuple[str, str]] = []
        self.error: Exception | None = None

    def add(
        self, id: str, name: str, parent: str, mime_type: str = SHEET_TYPE, trashed: bool = False
    ) -> None:
        self.items.append(
            {
                "id": id,
                "name": name,
                "mimeType": mime_type,
                "modifiedTime": "2026-12-25T09:00:00.000Z",
                "parents": [parent],
                "trashed": trashed,
            }
        )

    def add_pdf(self, id: str, name: str, parent: str, content: bytes) -> None:
        self.add(id, name, parent, "application/pdf")
        self.items[-1]["size"] = str(len(content))  # Google sends it as text
        self.contents[id] = content

    def add_folder(self, id: str, name: str, parent: str) -> None:
        self.add(id, name, parent, FOLDER_TYPE)

    def files(self) -> FakeDrive:
        return self

    def list(self, *, q: str = "", fields: str = "", pageToken: str | None = None, **_: Any):
        return FakeRequest(lambda: self._list(q, fields, pageToken))

    def get_media(self, *, fileId: str, **_: Any):
        self.downloads.append(fileId)
        return FakeRequest(lambda: self.contents[fileId])

    def export_media(self, *, fileId: str, mimeType: str):
        self.exports.append((fileId, mimeType))
        return FakeRequest(lambda: self.contents[fileId])

    def create(self, *, body: dict, **_: Any):
        return FakeRequest(lambda: self._create(body))

    def _list(self, q: str, fields: str, page_token: str | None) -> dict:
        self.list_calls += 1
        if self.error:
            raise self.error
        # The real service account sees nothing unless the query names a parent.
        parent = re.search(r"'([^']+)' in parents", q)
        found = [i for i in self.items if parent and parent[1] in i["parents"]]
        if "trashed=false" in q:
            found = [i for i in found if not i["trashed"]]
        start = int(page_token or 0)
        end = start + self.page_size
        page: dict = {"files": [dict(i) for i in found[start:end]]}
        # Like the real API, the token is only returned when asked for.
        if end < len(found) and "nextPageToken" in fields:
            page["nextPageToken"] = str(end)
        return page

    def _create(self, body: dict) -> dict:
        if self.error:
            raise self.error
        self.add(f"new-{len(self.items)}", body["name"], body["parents"][0], body["mimeType"])
        return dict(self.items[-1])


# --- Sheets ---


@dataclass
class FakeCell:
    """`raw` is a number, text, true/false or a formula. `value` is a formula's result."""

    raw: Any
    value: Any = None
    is_date: bool = False

    def render(self, option: str, date_format: str) -> Any:
        if option == "FORMULA":
            return self.raw
        value = self.raw if self.value is None else self.value
        if option == "UNFORMATTED_VALUE" or isinstance(value, str):
            return value
        if self.is_date:
            return (DAY_ZERO + timedelta(days=value)).strftime(date_format)
        if isinstance(value, bool):
            return str(value).upper()
        return str(value).replace(".", ",")  # The real sheet's locale is Polish.


@dataclass
class FakeTab:
    title: str
    id: int = 0
    rows: int = 1000
    columns: int = 26
    cells: dict[tuple[int, int], FakeCell] = field(default_factory=dict)
    merges: list[dict] = field(default_factory=list)
    chart: bool = False  # a tab that holds only a chart has no cells


class FakeSheets:
    """Spreadsheets by file ID. Text is read the way a Polish sheet reads typed text.

    `writes` lists every (cell, value) sent. `error` fails every call and `write_error` every
    cell or tab write. `before_write` and `after_write` run in the writing thread. Dates are shown
    in `date_format`.
    """

    def __init__(self) -> None:
        self.files: dict[str, dict[str, FakeTab]] = {}
        self.writes: list[tuple[str, Any]] = []
        self.error: Exception | None = None
        self.write_error: Exception | None = None
        self.before_write: Callable[[], None] = lambda: None
        self.after_write: Callable[[], None] = lambda: None
        self.date_format = "%Y-%m-%d"

    # For tests

    def add_tab(self, file_id: str, title: str, **options: Any) -> FakeTab:
        tabs = self.files.setdefault(file_id, {})
        tabs[title] = FakeTab(title, id=len(tabs), **options)
        return tabs[title]

    def put(self, file_id: str, tab: str, cell: str, value: Any, result: Any = None) -> None:
        """Set a cell as if typed. For a formula, `result` is its value; use a date for a date."""
        typed = _typed(value)
        if isinstance(result, date):
            typed = FakeCell(value, (result - DAY_ZERO).days, is_date=True)
        elif result is not None:
            typed = FakeCell(value, result)
        self.files[file_id][tab].cells[_position(cell)] = typed

    def shown(self, file_id: str, tab: str, cell: str) -> str:
        found = self.files[file_id][tab].cells.get(_position(cell))
        return found.render("FORMATTED_VALUE", self.date_format) if found else ""

    def raw(self, file_id: str, tab: str, cell: str) -> Any:
        found = self.files[file_id][tab].cells.get(_position(cell))
        return found.raw if found else ""

    # The API

    def spreadsheets(self) -> FakeSheets:
        return self

    def values(self) -> _FakeValues:
        return _FakeValues(self)

    def get(self, *, spreadsheetId: str, fields: str) -> FakeRequest:
        return FakeRequest(lambda: self._get(spreadsheetId))

    def batchUpdate(self, *, spreadsheetId: str, body: dict) -> FakeRequest:
        return FakeRequest(lambda: self._batch_update(spreadsheetId, body["requests"]))

    def _get(self, file_id: str) -> dict:
        self._check()
        sheets = []
        for tab in self.files[file_id].values():
            grid = {"rowCount": tab.rows, "columnCount": tab.columns}
            sheet = {"properties": {"title": tab.title, "sheetId": tab.id, "gridProperties": grid}}
            if tab.chart:
                del sheet["properties"]["gridProperties"]
            sheets.append(sheet | ({"merges": tab.merges} if tab.merges else {}))
        return {"sheets": sheets}

    def _check(self) -> None:
        if self.error:
            raise self.error

    def _start_write(self) -> None:
        self.before_write()
        self._check()
        if self.write_error:
            raise self.write_error

    def _batch_update(self, file_id: str, requests: list[dict]) -> dict:
        self._start_write()
        tabs = self.files[file_id]
        for request in requests:
            [(kind, detail)] = request.items()
            if kind == "addSheet":
                properties = detail["properties"]
                if properties["title"] in tabs:
                    raise http_error(400)
                grid = properties["gridProperties"]
                size = grid["rowCount"], grid["columnCount"]
                tabs[properties["title"]] = FakeTab(
                    properties["title"], properties["sheetId"], *size
                )
                continue
            sheet_id = detail["start"]["sheetId"] if kind == "updateCells" else detail["sheetId"]
            [tab] = [t for t in tabs.values() if t.id == sheet_id]
            if kind == "updateCells":
                for column, cell in enumerate(detail["rows"][0]["values"], 1):
                    tab.cells[1, column] = FakeCell(cell["userEnteredValue"]["stringValue"])
            elif detail["dimension"] == "ROWS":
                tab.rows += detail["length"]
            else:
                tab.columns += detail["length"]
        self.after_write()
        return {"replies": [{} for _ in requests]}

    def _find(self, file_id: str, address: str) -> tuple[FakeTab, tuple[int, int], tuple[int, int]]:
        match = re.fullmatch(r"'(.+)'!([A-Z]+[0-9]+)(?::([A-Z]+[0-9]+))?", address)
        tab = self.files[file_id].get(match[1].replace("''", "'")) if match else None
        if not tab or tab.chart:
            raise http_error(400)
        first, last = _position(match[2]), _position(match[3] or match[2])
        if last[0] > tab.rows or last[1] > tab.columns:
            raise http_error(400)
        return tab, first, last


class _FakeValues:
    def __init__(self, sheets: FakeSheets) -> None:
        self._sheets = sheets

    def batchGet(
        self,
        *,
        spreadsheetId: str,
        ranges: list[str],
        valueRenderOption: str,
        dateTimeRenderOption: str,
    ) -> FakeRequest:
        assert dateTimeRenderOption == "SERIAL_NUMBER"

        def get() -> dict:
            self._sheets._check()
            return {
                "valueRanges": [self._part(spreadsheetId, r, valueRenderOption) for r in ranges]
            }

        return FakeRequest(get)

    def batchUpdate(self, *, spreadsheetId: str, body: dict) -> FakeRequest:
        assert body["valueInputOption"] == "USER_ENTERED"
        return FakeRequest(lambda: self._update(spreadsheetId, body))

    def _part(self, file_id: str, address: str, option: str) -> dict:
        tab, first, last = self._sheets._find(file_id, address)
        shown = self._sheets.date_format
        rows = []
        for r in range(first[0], last[0] + 1):
            found = [tab.cells.get((r, c)) for c in range(first[1], last[1] + 1)]
            row = [cell.render(option, shown) if cell else "" for cell in found]
            rows.append(_without_blank_end(row, ""))
        # Like the real API, blank rows and cells at the end are left out.
        rows = _without_blank_end(rows, [])
        return {"range": address} | ({"values": rows} if rows else {})

    def _update(self, file_id: str, body: dict) -> dict:
        self._sheets._start_write()
        found = [(self._sheets._find(file_id, d["range"]), d) for d in body["data"]]
        for (tab, position, _), item in found:
            [[value]] = item["values"]
            self._sheets.writes.append((item["range"].rpartition("!")[2], value))
            old = tab.cells.pop(position, None)
            if value != "":
                tab.cells[position] = _typed(value)
                # A plain number keeps the cell's date format.
                if old and old.is_date and not isinstance(value, str):
                    tab.cells[position].is_date = True
        self._sheets.after_write()
        option = body["responseValueRenderOption"]
        parts = [self._part(file_id, d["range"], option) for d in body["data"]]
        return {"responses": [{"updatedData": part} for part in parts]}


def _position(cell: str) -> tuple[int, int]:
    letters = cell.rstrip("0123456789")
    column = 0
    for letter in letters:
        column = column * 26 + ord(letter) - 64
    return int(cell[len(letters) :]), column


def _without_blank_end(items: list, blank: Any) -> list:
    while items and items[-1] == blank:
        items = items[:-1]
    return items


def _typed(value: Any) -> FakeCell:
    if not isinstance(value, str):
        return FakeCell(value)
    if value.startswith("'"):
        return FakeCell(value[1:])
    if value.startswith("+"):
        return FakeCell("=" + value, value="")
    if value.startswith("="):
        return FakeCell(value, value="")
    if re.fullmatch(r"\d{4}-\d\d-\d\d", value):
        return FakeCell((date.fromisoformat(value) - DAY_ZERO).days, is_date=True)
    if re.fullmatch(r"([1-9]|[12]\d)\.([1-9]|1[0-2])", value):  # "7.5" is read as 7 May.
        day, month = map(int, value.split("."))
        return FakeCell((date(2026, month, day) - DAY_ZERO).days, is_date=True)
    if re.fullmatch(r"-?\d+(,\d+)?", value):
        return FakeCell(float(value.replace(",", ".")) if "," in value else int(value))
    return FakeCell(value)


WARSAW = ZoneInfo("Europe/Warsaw")
ADA = Owner("Ada", WARSAW)
PLANTS = "plants"
# Name, last watering, days between, last fertilising, days between.
PLANT_ROWS = [
    ("Monstera deliciosa", "2026-12-18", 7, "2026-11-20", 30),
    ("Zamioculcas", "2026-11-30", 30, "2026-10-01", 90),
    ("epipremnum aureum", "2026-12-20", 7, "2026-12-01", 30),
    ("epipremnum pinnatum", "2026-12-20", 7, "2026-12-01", 30),
    ("Philodendron ", "2026-12-19", 7, "2026-12-01", 30),
    ("Sansevieria", "2026-12-05", 21, "2026-10-15", 90),
    ("Calathea", "2026-12-22", 4, "2026-12-10", 30),
    ("Ficus lyrata", "2026-12-17", 10, "2026-11-25", 30),
    ("Aloes", "2026-12-10", 21, "2026-10-20", 90),
]


def plant_sheets() -> FakeSheets:
    """The plant sheet's layout: merged title, headers in row 3, plants in rows 4-12.

    A name, B watering status, C fertilising status, D last watering, E next watering,
    F last fertilising, G empty, H next fertilising. B, C, E and H are formulas with fixed
    results. The statuses are as of 2026-12-25.
    """
    fake = FakeSheets()
    merge = {"startRowIndex": 0, "endRowIndex": 1, "startColumnIndex": 0, "endColumnIndex": 8}
    fake.add_tab(PLANTS, "Sheet1", rows=12, columns=8, merges=[merge])
    fake.put(PLANTS, "Sheet1", "A1", " ")
    headers = {
        "A": "roślina",
        "B": "status podlewania",
        "C": "status nawożenia",
        "D": "ostatnie podlewanie",
        "E": "następne podlewanie",
        "F": "ostatnie nawożenie",
        "H": "następne nawożenie",
    }
    for column, header in headers.items():
        fake.put(PLANTS, "Sheet1", f"{column}3", header)
    today = date(2026, 12, 25)
    for row, (name, watered, water_days, fed, feed_days) in enumerate(PLANT_ROWS, 4):
        fake.put(PLANTS, "Sheet1", f"A{row}", name)
        for last, following, status, day, days in (
            ("D", "E", "B", watered, water_days),
            ("F", "H", "C", fed, feed_days),
        ):
            due = date.fromisoformat(day) + timedelta(days=days)
            fake.put(PLANTS, "Sheet1", f"{last}{row}", day)
            formula = f'=IF({last}{row}="";"";{last}{row}+IF(MONTH(TODAY())>9;{days};{days}))'
            fake.put(PLANTS, "Sheet1", f"{following}{row}", formula, due)
            formula = f'=IF({following}{row}<=TODAY();"teraz";"ok")'
            fake.put(PLANTS, "Sheet1", f"{status}{row}", formula, "teraz" if due <= today else "ok")
    return fake


# --- Calendar ---


class FakeCalendarRequest:
    def __init__(self, action: Callable[[dict], Any]) -> None:
        self.headers: dict[str, str] = {}
        self._action = action

    def execute(self) -> Any:
        return self._action(self.headers)


class FakeCalendar:
    """Google Calendar, with series that repeat every day, week, month or year.

    As seen on the real service, a moved series gives its occurrences new IDs, and an old ID reads
    as cancelled. Occurrences changed or cancelled by hand then go back to the series, and those
    after its new end are gone. Assumed: a cancelled one also comes back, an ID after the new end
    reads as cancelled too, and a series that keeps its start keeps what was changed by hand.
    `lists_old` also lists old IDs as cancelled when cancelled ones are asked for.

    `zone` is the calendars' own. Events given at the start belong to every calendar.
    `calendar_error` holds a status that every call for that calendar gets, and `errors` are raised
    by the next calls, one each. `calls` lists every call by name and calendar.
    `before` and `after` hold what happens at the next calls of a name, one each: an error to raise
    or a function to run. After the call, an error means that the work was done but the answer lost.
    `names` holds the calendars' names. Without one it is the ID, as for a person's own calendar.
    """

    def __init__(
        self,
        events: list[dict] | None = None,
        refuse: int = 0,
        fail_on: str = "",
        error: Exception | None = None,
        ignores_etags: bool = False,
        role: str = "writer",
        cancelled: dict | None = None,
    ) -> None:
        self.events_by_id = {e["id"]: {"etag": "0", **e} for e in events or []}
        self.moved: dict[str, dict] = {}  # occurrences changed by hand
        self.writes: list[tuple[str, str]] = []  # what was done, and who was to be told
        self._refuse, self._fail_on, self._error = refuse, fail_on, error
        self._ignores_etags = ignores_etags
        self._version = 0
        self._role = role
        self._cancelled = cancelled  # listed with every series, as Google may do
        self.zone = WARSAW
        self.page_size = 250
        self.calls: list[tuple[str, str]] = []
        self.names: dict[str, str] = {}
        self.calendar_error: dict[str, int] = {}
        self.errors: list[Exception] = []
        self.before: dict[str, list[Exception | Callable[[], Any]]] = {}
        self.after: dict[str, list[Exception | Callable[[], Any]]] = {}
        self._calendar_of: dict[str, str] = {}
        self.old: dict[str, dict] = {}  # occurrences that their series no longer has
        self.lists_old = False

    # For tests

    def add(self, calendar: str, id: str, start: str, end: str, **fields: Any) -> dict:
        """Dates are all day, with Google's end: the day after. Times need an offset."""
        event = {"id": id, "etag": "0", "status": "confirmed", "summary": id}
        event |= {"start": _google_time(start), "end": _google_time(end)} | fields
        self.events_by_id[id] = event
        self._calendar_of[id] = calendar
        return event

    def cancel(self, occurrence_id: str) -> None:
        """Google promises only these fields for a cancelled occurrence."""
        self.moved[occurrence_id] = _cancelled(self._find(occurrence_id))

    # The API

    def events(self) -> FakeCalendar:
        return self

    def list(self, *, calendarId: str, **options: Any) -> FakeCalendarRequest:
        return self._request("list", calendarId, lambda _: self._listed(calendarId, **options))

    def _listed(
        self,
        calendar: str,
        singleEvents: bool = False,
        orderBy: str = "",
        showDeleted: bool = False,
        fields: str = "",  # ignored: everything is given
        **page: Any,
    ) -> dict:
        found = [e for id, e in self.events_by_id.items() if self._belongs(id, calendar)]
        if singleEvents:
            found = [o for e in found for o in self._occurrences(e["id"]) or [e]]
            # Without singleEvents, Google can list cancelled events that weren't asked for.
            found = [e for e in found if showDeleted or e["status"] != "cancelled"]
        if orderBy:
            if orderBy != "startTime" or not singleEvents:
                raise http_error(400)
            found.sort(key=lambda e: self._time(e["start"]))
        about = {"accessRole": self._role, "summary": self.names.get(calendar, calendar)}
        return about | self._page(found, **page)

    def _page(
        self,
        events: list[dict],
        timeMin: str = "",
        timeMax: str = "",
        maxResults: int = 250,
        pageToken: str | None = None,
    ) -> dict:
        if timeMin:
            after = datetime.fromisoformat(timeMin)
            events = [e for e in events if self._time(e.get("end") or _planned(e)) > after]
        if timeMax:
            before = datetime.fromisoformat(timeMax)
            events = [e for e in events if self._time(e.get("start") or _planned(e)) < before]
        start = int(pageToken or 0)
        end = start + min(self.page_size, maxResults)
        more = {"nextPageToken": str(end)} if end < len(events) else {}
        return {"items": [dict(e) for e in events[start:end]]} | more

    def _time(self, value: dict) -> datetime:
        if "date" in value:
            return datetime.fromisoformat(value["date"]).replace(tzinfo=self.zone)
        return datetime.fromisoformat(value["dateTime"])

    def get(self, *, calendarId: str, eventId: str) -> FakeCalendarRequest:
        return self._request("get", calendarId, lambda _: dict(self._in(calendarId, eventId)))

    def insert(self, *, calendarId: str, body: dict, sendUpdates: str) -> FakeCalendarRequest:
        def insert(_: dict) -> dict:
            if body["id"] in self.events_by_id:
                raise http_error(409)
            self.events_by_id[body["id"]] = {"status": "confirmed", **body}
            self._calendar_of[body["id"]] = calendarId
            return self._saved("insert", sendUpdates, self.events_by_id[body["id"]])

        return self._request("insert", calendarId, insert)

    def patch(
        self, *, calendarId: str, eventId: str, body: dict, sendUpdates: str
    ) -> FakeCalendarRequest:
        def patch(headers: dict) -> dict:
            event = self._in(calendarId, eventId)
            self._check_etag(headers, event)
            event = _merged(event, body)
            for key in ("start", "end"):
                if {"date", "dateTime"} <= event.get(key, {}).keys():
                    raise http_error(400)
            if eventId in self.events_by_id:
                self._change_series(eventId, event)
            else:
                self.moved[eventId] = event
            return self._saved("patch", sendUpdates, event)

        return self._request("patch", calendarId, patch)

    def _change_series(self, id: str, event: dict) -> None:
        before = {occurrence["id"]: occurrence for occurrence in self._occurrences(id)}
        moves = event.get("start") != self.events_by_id[id].get("start")
        self.events_by_id[id] = event
        if moves:
            self.moved = {k: v for k, v in self.moved.items() if v["recurringEventId"] != id}
        now = {occurrence["id"] for occurrence in self._occurrences(id)}
        self.old |= {k: _cancelled(v) for k, v in before.items() if k not in now}

    def delete(self, *, calendarId: str, eventId: str, sendUpdates: str) -> FakeCalendarRequest:
        def delete(headers: dict) -> str:
            self._check_etag(headers, self._in(calendarId, eventId))
            if eventId in self.events_by_id:
                del self.events_by_id[eventId]
            else:
                self.cancel(eventId)
            self.writes.append(("delete", sendUpdates))
            return ""

        return self._request("delete", calendarId, delete)

    def instances(self, *, calendarId: str, eventId: str, **options: Any) -> FakeCalendarRequest:
        return self._request(
            "instances", calendarId, lambda _: self._instances(calendarId, eventId, **options)
        )

    def _instances(
        self,
        calendar: str,
        id: str,
        showDeleted: bool = False,
        originalStart: str = "",
        **page: Any,
    ) -> dict:
        if "recurrence" not in self._in(calendar, id):
            raise http_error(400)
        found = [e for e in self._occurrences(id) if showDeleted or e["status"] != "cancelled"]
        if showDeleted and self.lists_old:
            found += [e for e in self.old.values() if e["recurringEventId"] == id]
        found = self._with_cancelled(found)
        if originalStart:
            at = self._time(_google_time(originalStart))
            found = [e for e in found if self._time(_planned(e)) == at]
        return self._page(found, **page)

    def _with_cancelled(self, occurrences: list[dict]) -> list[dict]:
        extra = []
        if self._cancelled is not None:
            # Google promises only these fields for a cancelled occurrence.
            for occurrence in self.moved.values():
                kept = {k: occurrence[k] for k in ("id", "recurringEventId", "originalStartTime")}
                extra.append(kept | {"status": "cancelled"} | self._cancelled)
        listed = {event["id"] for event in extra}
        return [e for e in occurrences if e["id"] not in listed] + extra

    def _request(
        self, name: str, calendar: str, action: Callable[[dict], Any]
    ) -> FakeCalendarRequest:
        def run(headers: dict) -> Any:
            self.calls.append((name, calendar))
            if self.errors:
                raise self.errors.pop(0)
            if calendar in self.calendar_error:
                raise http_error(self.calendar_error[calendar])
            if self._refuse:
                raise http_error(self._refuse)
            if name == self._fail_on:
                raise self._error or http_error(500)
            _next(self.before, name)
            answer = action(headers)
            _next(self.after, name)
            return answer

        return FakeCalendarRequest(run)

    def _check_etag(self, headers: dict, event: dict) -> None:
        if not self._ignores_etags and headers.get("If-Match", event["etag"]) != event["etag"]:
            raise http_error(412)

    def _saved(self, name: str, told: str, event: dict) -> dict:
        self._version += 1
        event["etag"] = str(self._version)
        self.writes.append((name, told))
        return dict(event)

    def _belongs(self, id: str, calendar: str) -> bool:
        return self._calendar_of.get(id) in (None, calendar)

    def _in(self, calendar: str, id: str) -> dict:
        event = self._find(id)
        if not self._belongs(event.get("recurringEventId", id), calendar):
            raise http_error(404)
        return event

    def _find(self, id: str) -> dict:
        if id in self.events_by_id:
            return self.events_by_id[id]
        for occurrence in self._occurrences(id.partition("_")[0]):
            if occurrence["id"] == id:
                return occurrence
        if id in self.old:
            return self.old[id]
        raise http_error(404)

    def _occurrences(self, id: str) -> list[dict]:
        series = self.events_by_id.get(id, {})
        if "recurrence" not in series:
            return []
        rule = dict(p.split("=") for p in series["recurrence"][0].removeprefix("RRULE:").split(";"))
        zone = series["start"].get("timeZone", "UTC")
        first, last = (_clock(series[key], zone) for key in ("start", "end"))
        found = []
        for day in _days(first, rule):
            start = datetime.combine(day, first.time(), first.tzinfo)
            at = _on_the_clock(start, series["start"], zone)
            end = _on_the_clock(start + (last - first), series["start"], zone)
            stamp = f"{start:%Y%m%d}"
            if "dateTime" in at:
                stamp = f"{start.astimezone(UTC):%Y%m%dT%H%M%SZ}"
            if stamp > rule.get("UNTIL", "9") or len(found) == int(rule.get("COUNT", 52)):
                break
            occurrence = {k: v for k, v in series.items() if k != "recurrence"}
            occurrence |= {"id": f"{id}_{stamp}", "status": "confirmed", "etag": "0"}
            occurrence |= {"start": at, "end": end, "recurringEventId": id, "originalStartTime": at}
            found.append(self.moved.get(occurrence["id"], occurrence))
        return found


def _clock(value: dict, zone: str) -> datetime:
    if "date" in value:
        return datetime.fromisoformat(value["date"])
    return datetime.fromisoformat(value["dateTime"]).astimezone(ZoneInfo(zone))


def _on_the_clock(moment: datetime, like: dict, zone: str) -> dict:
    if "date" in like:
        return {"date": f"{moment:%Y-%m-%d}"}
    return {"dateTime": moment.isoformat(), "timeZone": zone}


def _days(first: datetime, rule: dict[str, str]) -> Iterator[date]:
    """The days that a rule gives, without an end."""
    every, start = int(rule.get("INTERVAL", 1)), first.date()
    names = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
    weekdays = [names.index(name) for name in rule["BYDAY"].split(",")] if "BYDAY" in rule else []
    monday = start - timedelta(days=start.weekday())
    for number in itertools.count():
        day = start + timedelta(days=number)
        match rule["FREQ"]:
            case "DAILY":
                fits = number % every == 0 and (not weekdays or day.weekday() in weekdays)
            case "WEEKLY":
                on = day.weekday() in (weekdays or [start.weekday()])
                fits = on and (day - monday).days // 7 % every == 0
            case "MONTHLY":
                months = (day.year - start.year) * 12 + day.month - start.month
                fits = day.day == int(rule.get("BYMONTHDAY", start.day)) and months % every == 0
            case "YEARLY":
                month = int(rule.get("BYMONTH", start.month))
                on = (day.month, day.day) == (month, int(rule.get("BYMONTHDAY", start.day)))
                fits = on and (day.year - start.year) % every == 0
            case _:
                raise ValueError(rule["FREQ"])
        if fits:
            yield day


def _cancelled(occurrence: dict) -> dict:
    kept = {k: occurrence[k] for k in ("id", "recurringEventId", "originalStartTime")}
    return kept | {"status": "cancelled", "etag": "1"}


def _next(planned: dict[str, list[Exception | Callable[[], Any]]], name: str) -> None:
    if not planned.get(name):
        return
    step = planned[name].pop(0)
    if isinstance(step, Exception):
        raise step
    step()


def _merged(old: dict, new: dict) -> dict:
    """As Google patches: objects field by field, and null removes a field."""
    merged = dict(old)
    for key, value in new.items():
        if isinstance(value, dict):
            value = _merged(old.get(key, {}), value)
        merged[key] = value
    return {key: value for key, value in merged.items() if value is not None}


def _google_time(text: str) -> dict:
    return {"dateTime": text} if "T" in text else {"date": text}


def _planned(occurrence: dict) -> dict:
    """The only time that Google promises for a cancelled occurrence."""
    return occurrence["originalStartTime"]


# --- Telegram ---


class FakeTelegram:
    """Keeps what was sent, answered and cleared. Set `error` to fail every call."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, list[tuple[str, str]]]] = []  # text, (label, data) buttons
        self.answered: list[str] = []
        self.cleared: list[int] = []
        self.files: dict[str, bytes] = {}  # sent to the bot, by ID
        self.error: Exception | None = None

    @property
    def texts(self) -> list[str]:
        return [text for text, _ in self.sent]

    def button(self, label: str) -> str:
        """The data of the newest button with this label."""
        found = [d for _, buttons in self.sent for name, d in buttons if name == label]
        return found[-1]

    def _check(self) -> None:
        if self.error:
            raise self.error

    async def send(self, text: str, buttons: Any = None) -> int:
        self._check()
        self.sent.append((text, [(b.label, b.data) for row in buttons or [] for b in row]))
        return len(self.sent)

    async def download(self, file_id: str, max_bytes: int) -> bytes | None:
        self._check()
        content = self.files[file_id]
        return content if len(content) <= max_bytes else None

    async def answer_button(self, callback_id: str, text: str = "") -> None:
        self._check()
        self.answered.append(text)

    async def clear_buttons(self, message_id: int) -> None:
        self._check()
        self.cleared.append(message_id)


def make_pdf(*pages: str, password: str | None = None, opens_without: bool = False) -> bytes:
    """A PDF with one text line per line of each page. Only plain ASCII text."""
    writer = PdfWriter()
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    for text in pages:
        page = writer.add_blank_page(595, 842)
        fonts = DictionaryObject({NameObject("/F1"): font})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): fonts})
        lines = " ".join(f"({line}) Tj T*" for line in text.splitlines())
        content = StreamObject()
        content.set_data(f"BT /F1 12 Tf 16 TL 50 780 Td {lines} ET".encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(content)
    if password:
        user = "" if opens_without else password
        writer.encrypt(user, owner_password=password, algorithm="AES-256")
    file = BytesIO()
    writer.write(file)
    return file.getvalue()


def make_picture(width: int, height: int, format: str = "JPEG", exif: dict | None = None) -> bytes:
    tags = Image.Exif()
    for tag, value in (exif or {}).items():
        tags[tag] = value
    data = BytesIO()
    Image.effect_noise((width, height), 50).convert("RGB").save(data, format, exif=tags)
    return data.getvalue()
