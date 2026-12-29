"""Tell Telegram to send messages to the deployed bot, or check that it does.

Reads the token and webhook secret from Secret Manager and never prints them.

    uv run scripts/set_webhook.py          set the webhook
    uv run scripts/set_webhook.py --info   show waiting updates and the last error
"""

import argparse
import subprocess
import sys

import httpx
from push_secrets import ROOT, TELEGRAM_TOKEN, WEBHOOK_SECRET, ScriptError, read_secret

ALLOWED_UPDATES = ["message", "edited_message", "callback_query"]


def stored(name: str) -> str:
    value = read_secret(name)
    if not value:
        raise ScriptError(f"{name} has no value. Run scripts/push_secrets.py first.")
    return value


def service_url() -> str:
    result = subprocess.run(
        ["terraform", f"-chdir={ROOT / 'infra' / 'main'}", "output", "-raw", "service_url"],
        capture_output=True,
        text=True,
        check=False,
    )
    url = result.stdout.strip()
    if result.returncode != 0 or not url.startswith("https://"):
        raise ScriptError("Could not read service_url from Terraform. Is infra/main applied?")
    return url


def call(http: httpx.Client, token: str, method: str, **params: object) -> dict | bool:
    """Call Telegram. The token is part of the address, so httpx errors are never shown."""
    try:
        body = http.post(f"https://api.telegram.org/bot{token}/{method}", json=params).json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
        raise ScriptError(f"{method} failed: {type(error).__name__}") from None
    if not body.get("ok"):
        reason = str(body.get("description", "no reason given")).replace(token, "[token]")
        raise ScriptError(f"{method} failed: {reason}")
    return body["result"]


def set_webhook(http: httpx.Client, token: str, secret: str, url: str) -> None:
    call(
        http,
        token,
        "setWebhook",
        url=f"{url}/telegram",
        secret_token=secret,
        allowed_updates=ALLOWED_UPDATES,
    )
    print("Webhook set")


def show_info(http: httpx.Client, token: str) -> None:
    info = call(http, token, "getWebhookInfo")
    last_error = info.get("last_error_message", "none").replace(token, "[token]")
    print(f"Pending updates: {info.get('pending_update_count', 0)}")
    print(f"Last error: {last_error}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--info", action="store_true", help="show the status, change nothing")
    args = parser.parse_args()

    token = stored(TELEGRAM_TOKEN)
    with httpx.Client(timeout=15) as http:
        if args.info:
            show_info(http, token)
        else:
            set_webhook(http, token, stored(WEBHOOK_SECRET), service_url())


if __name__ == "__main__":
    try:
        main()
    except ScriptError as error:
        sys.exit(str(error))
