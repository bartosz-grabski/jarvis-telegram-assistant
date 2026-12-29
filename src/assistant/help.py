"""What Jarvis knows about itself. Claude reads it with read_help, only when it is needed."""

from dataclasses import asdict
from pathlib import Path
from string import Template

from assistant.agent import MODEL
from assistant.config import Limits, Owner

HELP = Path(__file__).with_name("help.md").read_text(encoding="utf-8")


def help_text(limits: Limits, owner: Owner) -> str:
    """With the settings in force, so that it is never out of date."""
    return Template(HELP).substitute(asdict(limits), model=MODEL, time_zone=owner.time_zone)
