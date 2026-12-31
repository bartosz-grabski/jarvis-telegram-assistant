"""Settings read from environment variables, and the time and usage limits."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from zoneinfo import ZoneInfo, available_timezones

NAME_LETTERS = 60
# Cloud Run allows 32 KB in one variable.
INSTRUCTION_LETTERS = 20_000


@dataclass(frozen=True)
class Owner:
    """The one person the assistant works for."""

    name: str
    time_zone: ZoneInfo
    decimal_separator: str = "."
    # Added to the end of the system prompt.
    instructions: str = field(default="", repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Owner:
        name = _required(env, "OWNER_NAME")
        if len(name) > NAME_LETTERS or len(name.splitlines()) > 1:
            raise ValueError(f"OWNER_NAME must be one line of at most {NAME_LETTERS} characters")
        separator = _value(env, "DECIMAL_SEPARATOR") or "."
        if separator not in (".", ","):
            raise ValueError("DECIMAL_SEPARATOR must be . or ,")
        instructions = _value(env, "INSTRUCTIONS")
        if len(instructions) > INSTRUCTION_LETTERS:
            raise ValueError(f"INSTRUCTIONS must have at most {INSTRUCTION_LETTERS} characters")
        return cls(name, _time_zone(env, "TIME_ZONE"), separator, instructions)


@dataclass(frozen=True)
class Limits:
    """Times are in seconds unless the name says otherwise."""

    notice: int = 15
    warn: int = 60
    wrap_up: int = 135
    stop: int = 180
    google_call: int = 15
    max_rounds: int = 15
    daily_runs: int = 100
    approval_hours: int = 24
    idle_hours: int = 4
    file_mb: int = 10
    pdf_pages: int = 50
    calendar_days: int = 62
    calendar_events: int = 200

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Limits:
        """Each limit can be overridden with LIMIT_<NAME>, for example LIMIT_NOTICE."""
        names = {f.name: f"LIMIT_{f.name.upper()}" for f in fields(cls)}
        limits = cls(**{n: _integer(env, key) for n, key in names.items() if _value(env, key)})
        for name, key in names.items():
            if getattr(limits, name) <= 0:
                raise ValueError(f"{key} must be greater than zero")
        return limits


@dataclass(frozen=True)
class Settings:
    owner_id: int
    folder_id: str
    project_id: str
    region: str
    queue: str
    # Empty until Cloud Run has an address. Code that needs it must then refuse to act.
    service_url: str
    invoker_email: str
    telegram_token: str = field(repr=False)
    webhook_secret: str = field(repr=False)
    anthropic_api_key: str = field(repr=False)
    owner: Owner
    # JSON of the drive.file sign-in. None means file creation is not set up.
    drive_user_token: str | None = field(default=None, repr=False)
    limits: Limits = field(default_factory=Limits)
    # New events go in the first. None means the calendar is not set up.
    # Hidden like the secrets, because an ID is often an email address.
    calendar_ids: tuple[str, ...] = field(default=(), repr=False)
    # The bot's own address, which the calendars are shared with.
    assistant_email: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        return cls(
            owner_id=_integer(env, "OWNER_ID"),
            folder_id=_required(env, "FOLDER_ID"),
            project_id=_required(env, "PROJECT_ID"),
            region=_required(env, "REGION"),
            queue=_required(env, "QUEUE"),
            service_url=_value(env, "SERVICE_URL"),
            invoker_email=_required(env, "INVOKER_EMAIL"),
            telegram_token=_required(env, "TELEGRAM_TOKEN"),
            webhook_secret=_required(env, "WEBHOOK_SECRET"),
            anthropic_api_key=_required(env, "ANTHROPIC_API_KEY"),
            owner=Owner.from_env(env),
            drive_user_token=_value(env, "DRIVE_USER_TOKEN") or None,
            limits=Limits.from_env(env),
            calendar_ids=_calendar_ids(env, "CALENDAR_IDS"),
            assistant_email=_value(env, "ASSISTANT_EMAIL"),
        )


def _value(env: Mapping[str, str], key: str) -> str:
    """Secrets are often stored with a trailing newline, which would break HTTP headers."""
    return env.get(key, "").strip()


def _required(env: Mapping[str, str], key: str) -> str:
    value = _value(env, key)
    if not value:
        raise ValueError(f"Missing setting: {key}")
    return value


def _time_zone(env: Mapping[str, str], key: str) -> ZoneInfo:
    value = _required(env, key)
    # Not left to ZoneInfo, which accepts wrong capitals on a Mac but not in Cloud Run.
    if value not in available_timezones():
        raise ValueError(f"{key} must be a time zone such as Europe/Warsaw")
    return ZoneInfo(value)


def _calendar_ids(env: Mapping[str, str], key: str) -> tuple[str, ...]:
    """A JSON list. An error must not quote it, because calendar IDs are kept out of logs."""
    value = _value(env, key)
    if not value:
        return ()
    try:
        ids = json.loads(value)
    except ValueError:
        ids = None
    if not isinstance(ids, list) or not all(isinstance(i, str) and i.strip() for i in ids):
        raise ValueError(f"{key} must be a JSON list of calendar IDs")
    return tuple(dict.fromkeys(i.strip() for i in ids))


def _integer(env: Mapping[str, str], key: str) -> int:
    value = _required(env, key)
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"{key} must be a whole number") from None
