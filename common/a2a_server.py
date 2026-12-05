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
from typing import Awaitable, Callable

import uvicorn
from a2a.helpers import get_message_text, new_task_from_user_message, new_text_message, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH
from pydantic import BaseModel
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse

from common import trace
from common.config import require_env
from schemas.common import MAX_AGENT_INPUT_CHARS, RESULT_ARTIFACT, TRACE_ARTIFACT
from common.github import GitHubError
from common.llm import LLMError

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
        capabilities=AgentCapabilities(streaming=False),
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
            try:
                async with self._slots:
                    result = await self._run(text)
            except (GitHubError, LLMError) as err:
                # These messages are written by our own code and are safe to pass on.
                log.warning("agent run failed: %s", err)
                trace.record("error", message=str(err))
                await _add_json(updater, TRACE_ARTIFACT, steps)
                await updater.failed(new_text_message(str(err)))
                return
            except Exception:
                log.exception("agent run failed")  # full details stay in this agent's log
                trace.record("error", message="unexpected error; details are in this agent's log")
                await _add_json(updater, TRACE_ARTIFACT, steps)
                await updater.failed(new_text_message("The agent could not complete the task."))
                return

            # The result travels back as an artifact attached to the task, with the steps beside it.
            await _add_json(updater, RESULT_ARTIFACT, result.model_dump(mode="json"))
            await _add_json(updater, TRACE_ARTIFACT, steps)
            await updater.complete()  # task state: completed

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("Cancel is not supported.")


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

def build_app(card: AgentCard, run: RunFn) -> Starlette:
    """Wire the card and the logic into a web app with two routes and a token check."""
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
        middleware=[Middleware(BearerAuth, token=require_env("A2A_SERVICE_TOKEN"))],
    )


# ---------- 4. Server ----------

def serve(card: AgentCard, run: RunFn, port: int) -> None:
    """Start one agent as a web server. This call blocks until you stop it.

    It listens on this machine only, unless HOST says otherwise. A container sets
    HOST=0.0.0.0 so that other containers on its network can reach it.
    """
    trace.setup_logging()
    uvicorn.run(build_app(card, run), host=os.environ.get("HOST", "127.0.0.1"), port=port)
