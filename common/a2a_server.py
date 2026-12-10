"""Everything needed to turn a plain async function into a running A2A agent.

An agent is built in four steps, each one a function or class in this file:
  1. make_card()     - the agent's identity: who it is and where it lives
  2. LogicExecutor   - the adapter: A2A message in -> your function -> A2A result out
  3. build_app()     - the web app: card route + message route + token check
  4. serve()         - start the web server
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
from typing import Awaitable, Callable

import uvicorn
from a2a.helpers import get_message_text, new_task_from_user_message, new_text_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentExtension, AgentInterface, AgentSkill, TaskState
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse

from common import trace
from common.config import require_env
from schemas.common import (
    MAX_AGENT_INPUT_CHARS, MODEL_EXTENSION, RESULT_ARTIFACT, SETUP_EXTENSION, SETUP_HINT, TRACE_ARTIFACT,
)
from common import llm
from common.github import GitHubError
from common.llm import LLMError
from providers.base import SetupError

log = logging.getLogger(__name__)

MAX_CONCURRENT_TASKS = 4  # caps how many LLM calls one agent runs at the same time

# The shape of an agent's logic: text in, a validated result object out.
RunFn = Callable[[str], Awaitable[BaseModel]]


# ---------- 1. Identity ----------

def make_card(name: str, description: str, skill: AgentSkill, port: int) -> AgentCard:
    """Build the Agent Card: the public description other agents read to discover this one."""
    url = os.environ.get("PUBLIC_URL", f"http://127.0.0.1:{port}")
    return AgentCard(
        name=name,
        description=description,
        version="1.0.0",
        default_input_modes=["text/plain"],
        default_output_modes=["application/json"],
        capabilities=AgentCapabilities(streaming=True),  # progress lines travel as status updates
        supported_interfaces=[
            AgentInterface(protocol_binding="JSONRPC", url=url, protocol_version="1.0")
        ],
        skills=[skill],
    )


# ---------- 2. Adapter ----------

class LogicExecutor(AgentExecutor):
    """Receives an A2A message, runs the agent's logic on it, sends back the result."""

    def __init__(self, run: RunFn) -> None:
        self._run = run
        self._slots = asyncio.Semaphore(MAX_CONCURRENT_TASKS)

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        if context.message is None:
            return
        # Every request becomes a Task. Create it if this is the first message.
        task = context.current_task
        if task is None:
            task = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(task)
        updater = TaskUpdater(event_queue=event_queue, task_id=task.id, context_id=task.context_id)

        text = get_message_text(context.message).strip()
        if not text or len(text) > MAX_AGENT_INPUT_CHARS:
            await updater.reject(new_text_message("Input is empty or too long."))
            return

        # The caller's context id is its run id: it groups this task's log lines and steps.
        with trace.collect(task.context_id) as steps:
            await updater.start_work()  # task state: working
            # Progress lines (common/trace.py) go to the caller as status updates, in order.
            lines: asyncio.Queue[str | None] = asyncio.Queue()
            sender = asyncio.create_task(_send_progress(updater, lines))
            try:
                with trace.listen(lines.put_nowait):
                    async with self._slots:
                        result = await self._run(text)
            except (GitHubError, LLMError) as err:
                # These messages are written by our own code and are safe to pass on.
                log.warning("agent run failed: %s", err)
                trace.record("error", message=str(err))
                await _add_json(updater, TRACE_ARTIFACT, steps)
                await _finish_progress(lines, sender)
                await updater.failed(new_text_message(str(err)))
                return
            except Exception:
                log.exception("agent run failed")  # full details stay in this agent's log
                trace.record("error", message="unexpected error; details are in this agent's log")
                await _add_json(updater, TRACE_ARTIFACT, steps)
                await _finish_progress(lines, sender)
                await updater.failed(new_text_message("The agent could not complete the task."))
                return

            await _finish_progress(lines, sender)
            # The result travels back as an artifact attached to the task, with the steps beside it.
            await _add_json(updater, RESULT_ARTIFACT, result.model_dump(mode="json"))
            await _add_json(updater, TRACE_ARTIFACT, steps)
            await updater.complete()  # task state: completed

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("Cancel is not supported.")


async def _send_progress(updater: TaskUpdater, lines: "asyncio.Queue[str | None]") -> None:
    """Send each progress line as a "working" status update, until None arrives."""
    while (text := await lines.get()) is not None:
        try:
            await updater.update_status(TaskState.TASK_STATE_WORKING, message=new_text_message(text))
        except Exception:  # the live view is a convenience: it must never break the work
            log.debug("could not send a progress line", exc_info=True)


async def _finish_progress(lines: "asyncio.Queue[str | None]", sender: "asyncio.Task") -> None:
    """Let every queued progress line go out before the final answer."""
    lines.put_nowait(None)
    await sender


async def _add_json(updater: TaskUpdater, name: str, data) -> None:
    """Attach one JSON artifact to the task."""
    await updater.add_artifact(
        parts=[new_text_part(json.dumps(data), media_type="application/json")], name=name
    )


class BearerAuth:
    """Rejects any request that does not carry the shared service token.

    The agent card stays public so callers can discover the agent.
    """

    def __init__(self, app, token: str) -> None:
        self.app = app
        self._expected = hashlib.sha256(token.encode()).digest()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["path"] != AGENT_CARD_WELL_KNOWN_PATH:
            header = dict(scope["headers"]).get(b"authorization", b"")
            presented = header[7:] if header.startswith(b"Bearer ") else b""
            if not hmac.compare_digest(hashlib.sha256(presented).digest(), self._expected):
                response = JSONResponse({"error": "unauthorized"}, status_code=401)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


# ---------- 3. Web app ----------

def build_app(card: AgentCard, run: RunFn, token: str | None = None) -> Starlette:
    """Wire the card and the logic into a web app with two routes and a token check.
    `token` defaults to A2A_SERVICE_TOKEN."""
    handler = DefaultRequestHandler(
        agent_executor=LogicExecutor(run),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )
    routes = [
        *create_agent_card_routes(card),       # GET  /.well-known/agent-card.json
        *create_jsonrpc_routes(handler, "/"),  # POST /  (A2A messages)
    ]
    return Starlette(
        routes=routes,
        middleware=[Middleware(BearerAuth, token=token or require_env("A2A_SERVICE_TOKEN"))],
    )


# ---------- 4. Server ----------

def serve(card: AgentCard, run: RunFn, port: int, stage: str) -> None:
    """Start one agent as a web server. This call blocks until you stop it.

    `stage` names the stage this agent serves; its model comes from MODEL_<STAGE> or MODEL
    (see providers/registry.py). The settings are checked before the server starts. An agent
    that is not set up (no model chosen, a key or the shared secret missing) still starts, so it
    does not restart over and over: it logs the problem once, says so on its card (where
    --check and every run read it), and refuses every task with the same message.

    It listens on this machine only, unless HOST says otherwise. A container sets
    HOST=0.0.0.0 so that other containers on its network can reach it.
    """
    trace.setup_logging()
    llm.use_stage(stage)
    problems: list[str] = []
    try:
        chosen = llm.provider()
    except SetupError as err:
        problems += err.problems
    token = os.environ.get("A2A_SERVICE_TOKEN", "").strip()
    if not token:
        problems.append("A2A_SERVICE_TOKEN (the agents' shared secret) is empty")
    if problems:
        problem = "; ".join(problems)
        log.error("the %s agent is not set up: %s. To fix it: %s", stage, problem, SETUP_HINT)
        card.capabilities.extensions.append(AgentExtension(
            uri=SETUP_EXTENSION, description="this agent is not set up", params={"problem": problem[:2000]},
        ))
        run = _not_set_up(stage, problem)
        token = token or secrets.token_urlsafe(32)  # without the real secret, nobody can call it anyway
    else:
        log.info("the %s stage uses %s", stage, llm.label(chosen))
        card.capabilities.extensions.append(AgentExtension(
            uri=MODEL_EXTENSION, description="the model this agent runs with", params={"model": llm.label(chosen)},
        ))
    uvicorn.run(build_app(card, run, token), host=os.environ.get("HOST", "127.0.0.1"), port=port)


def _not_set_up(stage: str, problem: str) -> RunFn:
    """The logic of an agent that is not set up: every task gets the same clear refusal."""
    async def refuse(text: str) -> BaseModel:
        raise LLMError(f"the {stage} agent is not set up: {problem}. To fix it: {SETUP_HINT}")
    return refuse
