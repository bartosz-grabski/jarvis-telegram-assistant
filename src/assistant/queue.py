"""Hands requests to Cloud Tasks, which calls /run with one at a time."""

from google.api_core.exceptions import AlreadyExists
from google.cloud import tasks_v2
from google.protobuf import duration_pb2
from pydantic import TypeAdapter

from assistant.config import Settings
from assistant.runner import RunRequest

# Longer than Cloud Run's own 330 s timeout. The default of 10 minutes would hide a lost call.
DEADLINE_SECONDS = 360
CALL_SECONDS = 10

_request_json = TypeAdapter(RunRequest)


def decode(body: bytes) -> RunRequest:
    """Raises ValueError if the body isn't a request."""
    return _request_json.validate_json(body)


class Queue:
    def __init__(self, client: tasks_v2.CloudTasksAsyncClient, settings: Settings) -> None:
        self._client = client
        self._settings = settings

    async def add(self, request: RunRequest) -> bool:
        """False if it is already queued. The task is named after the run, so it can't repeat."""
        settings = self._settings
        if not settings.service_url:
            raise RuntimeError("SERVICE_URL is not set")
        parent = f"projects/{settings.project_id}/locations/{settings.region}"
        parent += f"/queues/{settings.queue}"
        task = tasks_v2.Task(
            name=f"{parent}/tasks/{request.run_id}",
            http_request=tasks_v2.HttpRequest(
                url=f"{settings.service_url}/run",
                http_method=tasks_v2.HttpMethod.POST,
                headers={"Content-Type": "application/json"},
                body=_request_json.dump_json(request),
                oidc_token=tasks_v2.OidcToken(
                    service_account_email=settings.invoker_email, audience=settings.service_url
                ),
            ),
            dispatch_deadline=duration_pb2.Duration(seconds=DEADLINE_SECONDS),
        )
        try:
            await self._client.create_task(parent=parent, task=task, timeout=CALL_SECONDS)
        except AlreadyExists:
            return False
        return True
