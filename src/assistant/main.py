"""Builds the service from environment variables and runs it: `python -m assistant.main`."""

import asyncio
import os
from collections.abc import Mapping
from datetime import UTC, datetime
from functools import partial
from typing import Any

import httpx
import uvicorn
from anthropic import AsyncAnthropic
from fastapi import FastAPI
from google.auth.transport.requests import Request
from google.cloud.firestore import AsyncClient
from google.cloud.tasks_v2 import CloudTasksAsyncClient
from google.oauth2 import id_token

from assistant.app import create_app
from assistant.calendars import Calendars
from assistant.config import Settings
from assistant.creator import Creator
from assistant.drive import Folder, calendar_service, google_services
from assistant.event_links import Followers
from assistant.logs import set_up_logging
from assistant.prompt import system_prompt
from assistant.queue import Queue
from assistant.reader import Reader
from assistant.runner import ClaudeAgent, Runner
from assistant.schedules import Schedules
from assistant.sheets import Sheets
from assistant.store_firestore import FirestoreStore
from assistant.telegram import Telegram
from assistant.tools import ToolContext, build_registry

HTTP_SECONDS = 10


def verify_token(token: str, audience: str) -> Mapping[str, Any]:
    fetch = partial(Request(), timeout=HTTP_SECONDS)
    return id_token.verify_oauth2_token(token, fetch, audience)


def build(env: Mapping[str, str]) -> FastAPI:
    settings = Settings.from_env(env)
    limits, owner = settings.limits, settings.owner

    def clock() -> datetime:
        return datetime.now(UTC)

    drive_service, sheets_service = google_services(limits.google_call)
    store = FirestoreStore(AsyncClient(project=settings.project_id))
    http = httpx.AsyncClient(timeout=HTTP_SECONDS)
    telegram = Telegram(settings.telegram_token, settings.owner_id, http)
    folder = Folder(drive_service, settings.folder_id, limits.google_call)
    sheets = Sheets(sheets_service, folder, store, limits, clock)
    calendars = Calendars(
        calendar_service(limits.google_call),
        settings.calendar_ids,
        settings.assistant_email,
        limits.google_call,
        owner.time_zone,
        limits,
        follow=Followers(store, owner.time_zone, clock),
    )
    creator = Creator(
        lambda: settings.drive_user_token, settings.folder_id, folder, limits.google_call
    )

    claude = AsyncAnthropic(api_key=settings.anthropic_api_key)
    reader = Reader(drive_service, folder, telegram, claude, limits)

    def context(run_id: str) -> ToolContext:
        return ToolContext(
            run_id,
            sheets,
            folder,
            store,
            telegram,
            creator,
            clock,
            limits,
            reader=reader,
            owner=owner,
            calendars=calendars,
        )

    agent = ClaudeAgent(claude, build_registry(), context, limits, system_prompt(owner))
    return create_app(
        settings,
        telegram,
        Queue(CloudTasksAsyncClient(), settings),
        Runner(store, telegram, agent, sheets, limits, clock, zone=owner.time_zone),
        store,
        sheets,
        verify_token,
        schedules=Schedules(
            store, sheets, telegram, clock, limits, zone=owner.time_zone, calendars=calendars
        ),
        creator=creator,
        calendars=calendars,
        clock=clock,
    )


async def serve(env: Mapping[str, str]) -> None:
    # Google's async clients belong to the event loop they are made in, so they are made in this
    # one. Uvicorn would import an app before its loop starts.
    app = build(env)
    port = int(env.get("PORT", "8080"))
    host = "0.0.0.0"  # noqa: S104, Cloud Run reaches the container from outside
    # Cloud Run already logs each request.
    config = uvicorn.Config(app, host=host, port=port, log_config=None, access_log=False)
    await uvicorn.Server(config).serve()


if __name__ == "__main__":
    set_up_logging()
    asyncio.run(serve(os.environ))
