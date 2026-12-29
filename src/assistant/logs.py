"""Logs as JSON, so that Google Cloud can tell how serious each entry is."""

import json
import logging
import re
import sys
import traceback
from pathlib import Path

# What differs each time the same thing goes wrong: IDs and seconds.
VARYING = re.compile(r"\btg-\d+|\b[0-9a-f]{32}\b|(?<=\belapsed=)\d+")


def describe_error(error: BaseException) -> str:
    """Its type and where it happened, in our own code if possible. Never its text."""
    frames = traceback.extract_tb(error.__traceback__)
    ours = [f for f in frames if Path(f.filename).parent.name == "assistant"]
    if not frames:
        return type(error).__name__
    at = (ours or frames)[-1]
    return f"{type(error).__name__} at {Path(at.filename).name}:{at.lineno} in {at.name}"


class JsonFormatter(logging.Formatter):
    """One JSON object per line, with the severity Google Cloud expects.

    Of an exception, only the type and the code locations: its text could quote a file or message.
    The alert email shows the summary: the reason in one line, and the same each time, because
    Google groups by it. Only the first line, because asyncio quotes the exception below it.
    """

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        entry = {
            "severity": record.levelname,
            "message": message,
            "summary": VARYING.sub("…", message.strip().partition("\n")[0]),
            "logger": record.name,
        }
        if record.exc_info and record.exc_info[1]:
            kind, error, trace = record.exc_info
            entry["summary"] += f": {describe_error(error)}"
            entry["error"] = kind.__name__
            entry["trace"] = [
                f"{f.filename}:{f.lineno} {f.name}" for f in traceback.extract_tb(trace)
            ]
        return json.dumps(entry, ensure_ascii=False)


def set_up_logging() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # uvicorn has its own handlers, which would write plain text without a severity.
    for name in ("uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
