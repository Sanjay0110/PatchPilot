"""The A2A client side: how the orchestrator talks to one agent.

  open_http()   - one HTTP client that carries the service token
  fetch_card()  - read an agent's card (discovery)
  ask_agent()   - send text to an agent and get back a validated result object,
                  plus the steps the agent recorded (for the run report)

ask_agent() asks once. Retries happen inside the agent, around its LLM call.
"""

import asyncio
import logging
from collections.abc import Callable
from typing import TypeVar
from urllib.parse import urlsplit

import httpx
from a2a.client import A2ACardResolver, ClientConfig, create_client
from a2a.helpers import get_artifact_text, get_message_text, new_text_message
from a2a.types import AgentCard, GetTaskRequest, Role, SendMessageRequest, TaskState
from pydantic import BaseModel, TypeAdapter, ValidationError

from common import llm
from common.config import require_env
from schemas.common import RESULT_ARTIFACT, TRACE_ARTIFACT

log = logging.getLogger(__name__)

_STEPS = TypeAdapter(list[dict])

CARD_TIMEOUT_S = 10  # reading a card is quick; do not wait long for it
# An agent makes up to two LLM calls (choose files, then do the work), and each call may
# be retried. Wait long enough for the worst case, plus time for its GitHub calls.
AGENT_TIMEOUT_S = 2 * (llm.MAX_RETRIES + 1) * llm.TIMEOUT_S + 120

T = TypeVar("T", bound=BaseModel)


MAX_TRACE_CHARS = 5_000_000  # an agent's step record larger than this is dropped


class AgentError(Exception):
    """The call to an agent failed. The message is safe to show to the user.

    `steps` holds what the agent recorded before it failed, when it sent that back.
    """

    def __init__(self, message: str, steps: list[dict] | None = None) -> None:
        super().__init__(message)
        self.steps = steps or []


def open_http() -> httpx.AsyncClient:
    """HTTP client used for every agent call. It sends the shared service token."""
    headers = {"Authorization": f"Bearer {require_env('A2A_SERVICE_TOKEN')}"}
    return httpx.AsyncClient(headers=headers, timeout=AGENT_TIMEOUT_S, follow_redirects=False)


def _origin(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.scheme, parts.netloc


async def fetch_card(http: httpx.AsyncClient, name: str, url: str) -> AgentCard | None:
    """Read one agent's card. An agent that is down or misconfigured becomes None."""
    try:
        card = await asyncio.wait_for(
            A2ACardResolver(httpx_client=http, base_url=url).get_agent_card(),
            timeout=CARD_TIMEOUT_S,
        )
        # The card tells us where to send messages. Refuse a card that points at another
        # host, otherwise our service token would be sent there.
        if any(_origin(i.url) != _origin(url) for i in card.supported_interfaces):
            raise RuntimeError("agent card points to a different host")
        return card
    except Exception:
        log.info("agent %s is not available", name)  # the caller says so (discover, --check)
        return None


def _artifact(task, name: str) -> str | None:
    """The text of the task's artifact with this name, if there is one."""
    for artifact in task.artifacts:
        if artifact.name == name:
            return get_artifact_text(artifact)
    return None


def _steps(task) -> list[dict]:
    """The steps the agent recorded. They come from another process: check their shape."""
    text = _artifact(task, TRACE_ARTIFACT)
    if text is None:
        return []
    if len(text) > MAX_TRACE_CHARS:
        return [{"kind": "trace", "note": "the agent's step record was too large and was left out"}]
    try:
        return _STEPS.validate_json(text)
    except ValidationError:
        return [{"kind": "trace", "note": "the agent's step record could not be read"}]


MAX_PROGRESS_LINES = 500  # progress lines shown for one stage; the rest are skipped


async def _send(
    http: httpx.AsyncClient,
    card: AgentCard,
    text: str,
    schema: type[T],
    run_id: str | None,
    on_progress: Callable[[str], None] | None,
) -> tuple[T, list[dict]]:
    # An agent that streams sends its progress lines as "working" status updates while it
    # works; the finished task, with its result, is then read once at the end.
    streaming = bool(card.capabilities.streaming)
    client = await create_client(
        agent=card, client_config=ClientConfig(streaming=streaming, httpx_client=http)
    )
    try:
        message = new_text_message(text, role=Role.ROLE_USER, context_id=run_id)
        task, task_id, shown = None, None, 0
        async for chunk in client.send_message(SendMessageRequest(message=message)):
            if chunk.HasField("task"):
                task, task_id = chunk.task, chunk.task.id
            elif chunk.HasField("status_update"):
                update = chunk.status_update
                task_id = update.task_id or task_id
                if (on_progress and update.status.state == TaskState.TASK_STATE_WORKING
                        and update.status.HasField("message") and shown < MAX_PROGRESS_LINES):
                    shown += 1
                    on_progress(get_message_text(update.status.message))
            elif chunk.HasField("artifact_update"):
                task_id = chunk.artifact_update.task_id or task_id
        if streaming and task_id:
            task = await client.get_task(GetTaskRequest(id=task_id))
    finally:
        await client.close()

    if task is None:
        raise AgentError("agent returned no task")
    steps = _steps(task)
    if task.status.state == TaskState.TASK_STATE_REJECTED:
        raise AgentError("agent rejected the input", steps)
    result_text = _artifact(task, RESULT_ARTIFACT)
    if task.status.state != TaskState.TASK_STATE_COMPLETED or result_text is None:
        # The agent may say why. That text comes from another process: show it, cut short.
        reason = get_message_text(task.status.message).strip() if task.status.HasField("message") else ""
        raise AgentError(reason[:300] or "agent could not complete the task", steps)
    try:
        # Another agent's output is untrusted: validate it against that agent's schema.
        return schema.model_validate_json(result_text), steps
    except ValidationError:
        log.exception("agent output did not match %s", schema.__name__)
        raise AgentError("agent returned output in the wrong shape", steps) from None


def _http_status(err: BaseException) -> int | None:
    """The HTTP status behind an SDK error, if there is one."""
    cause = err.__cause__
    return cause.response.status_code if isinstance(cause, httpx.HTTPStatusError) else None


async def ask_agent(
    http: httpx.AsyncClient,
    card: AgentCard,
    text: str,
    schema: type[T],
    run_id: str | None = None,
    on_progress: Callable[[str], None] | None = None,
) -> tuple[T, list[dict]]:
    """Ask one agent once. Returns a validated `schema` object and the steps the agent recorded.

    Raises AgentError on failure. `run_id` travels as the A2A context id. `on_progress`
    receives the agent's progress lines as they arrive (untrusted text from another process).
    """
    try:
        return await asyncio.wait_for(
            _send(http, card, text, schema, run_id, on_progress), timeout=AGENT_TIMEOUT_S
        )
    except AgentError:
        raise
    except asyncio.TimeoutError:
        raise AgentError("agent timed out") from None
    except Exception as err:
        log.exception("agent call failed")  # full details stay in the orchestrator's log
        if _http_status(err) in (401, 403):
            raise AgentError("agent refused the service token") from None
        raise AgentError("agent could not be reached") from None