"""Sign in to Google in the browser and store the file-creation sign-in in Secret Manager.

Needs `gcloud auth application-default login` and a Desktop OAuth client file.
Prints only success or failure, never the token.

    uv run python scripts/authorize_drive.py
"""

import argparse
import sys
from pathlib import Path

from google.cloud import secretmanager
from google_auth_oauthlib.flow import InstalledAppFlow
from push_secrets import ScriptError, setting

from assistant.creator import DRIVE_FILE_SCOPE

SIGN_IN_SECONDS = 300
DEFAULT_CLIENT_FILE = Path(__file__).parent.parent / "credentials-oauth.json"


def main() -> int:
    parser = argparse.ArgumentParser(description="Store the sign-in used to create files.")
    parser.add_argument("--client-file", type=Path, default=DEFAULT_CLIENT_FILE)
    parser.add_argument("--project", help="default is project_id in terraform.tfvars")
    parser.add_argument("--secret", default="drive-user-token")
    args = parser.parse_args()
    try:
        project = args.project or setting("project_id")
    except ScriptError as error:
        sys.exit(str(error))
    try:
        store_sign_in(args.client_file, f"projects/{project}/secrets/{args.secret}")
    except Exception as error:
        # Only the type: the message could contain part of the sign-in.
        print(f"Failed: {type(error).__name__}", file=sys.stderr)
        return 1
    print("Success: the sign-in is stored. Restart the bot if it is running.")
    return 0


def store_sign_in(client_file: Path, secret: str) -> None:
    client = secretmanager.SecretManagerServiceClient()
    # Checked first, so a missing secret doesn't waste a sign-in.
    client.get_secret(name=secret)
    flow = InstalledAppFlow.from_client_secrets_file(str(client_file), [DRIVE_FILE_SCOPE])
    credentials = flow.run_local_server(
        port=0,
        authorization_prompt_message=None,
        timeout_seconds=SIGN_IN_SECONDS,
        access_type="offline",
        prompt="consent",
    )
    if not credentials.refresh_token:
        raise RuntimeError("Google returned no refresh token")
    # The access token lasts an hour, so only the lasting part is kept.
    token = credentials.to_json(strip=["token", "expiry"])
    client.add_secret_version(parent=secret, payload={"data": token.encode()})


if __name__ == "__main__":
    sys.exit(main())
