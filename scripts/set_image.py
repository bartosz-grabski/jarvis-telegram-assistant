"""Set the image to deploy in infra/main/terraform.tfvars, and keep the old one as a comment.

Prints only the two image names, because the file also holds private IDs.

    uv run python scripts/set_image.py NAME@sha256:DIGEST
"""

import re
import sys
from pathlib import Path

from push_secrets import TFVARS, ScriptError

ACTIVE = re.compile(r'^[ \t]*image\s*=\s*"([^"\n]*)".*$', re.MULTILINE)


def set_image(path: Path, image: str) -> None:
    if not re.fullmatch(r"[\w./-]+@sha256:[0-9a-f]{64}", image):
        raise ScriptError("The image must be a name followed by @sha256: and the full digest.")
    text = path.read_text() if path.exists() else ""
    lines = list(ACTIVE.finditer(text))
    if len(lines) > 1:
        raise ScriptError(f"{path.name} must have only one active image line.")
    if not lines:
        separator = "" if not text or text.endswith("\n") else "\n"
        path.write_text(f'{text}{separator}image = "{image}"\n')
        print(f"Now: {image}")
        return
    [line] = lines
    if line[1] == image:
        print(f"Already set: {image}")
        return
    new = f'# previous: {line[0]}\nimage = "{image}"'
    path.write_text(text[: line.start()] + new + text[line.end() :])
    print(f"Was: {line[1]}\nNow: {image}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    try:
        set_image(TFVARS, sys.argv[1])
    except ScriptError as error:
        sys.exit(str(error))
