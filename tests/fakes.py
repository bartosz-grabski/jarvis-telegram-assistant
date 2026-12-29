"""Stand-ins for the Google services, shared by the tests. They never use the network."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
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


def http_error(status: int) -> HttpError:
    return HttpError(httplib2.Response({"status": str(status)}), b"{}")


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
