"""The A2A pieces: the agent's web app (common/a2a_server.py) and the orchestrator's client
(orchestrator/client.py), talking to each other in this process through httpx.ASGITransport.
No ports are opened and no model is called: each agent's logic is a small async function.
"""

import asyncio
import logging
import os
import unittest
from unittest import mock

import httpx
from a2a.helpers import new_text_part
from a2a.types import AgentSkill, Artifact, Task
from a2a.utils.constants import AGENT_CARD_WELL_KNOWN_PATH

from common import a2a_server, trace
from common.github import GitHubError
from common.llm import LLMError
from orchestrator import client
from orchestrator.client import AgentError
from schemas.code_review import CodeReviewReport
from schemas.common import MAX_AGENT_INPUT_CHARS, TRACE_ARTIFACT
from schemas.security import SecurityAssessment

TOKEN = "a2a-test-" + "t" * 40
URL = "http://127.0.0.1:9103"
SKILL = AgentSkill(id="review", name="review", description="reviews code", tags=["review"])


def setUpModule():
    logging.disable(logging.CRITICAL)  # failing agents log their errors on purpose


def tearDownModule():
    logging.disable(logging.NOTSET)


def a_review() -> CodeReviewReport:
    return CodeReviewReport(status="COMPLETED", review_scope="app.py", summary="s", decision="APPROVED")


class Logic:
    """An agent's logic: records what it received, then answers or raises."""

    def __init__(self, answer=None, error: BaseException | None = None) -> None:
        self.answer, self.error = answer or a_review(), error
        self.received: list[str] = []
        self.run_ids: list[str] = []

    async def __call__(self, text: str):
        self.received.append(text)
        self.run_ids.append(trace.run_id())
        trace.progress("reading app.py")
        trace.record("files_read", chars={"app.py": 10})
        if self.error is not None:
            raise self.error
        return self.answer


class A2ATest(unittest.TestCase):
    def setUp(self) -> None:
        env = mock.patch.dict(os.environ, {"A2A_SERVICE_TOKEN": TOKEN}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def card(self, public_url: str | None = None):
        env = {"PUBLIC_URL": public_url} if public_url else {}
        with mock.patch.dict(os.environ, env):
            return a2a_server.make_card("code review", "reviews code", SKILL, 9103)

    def ask(self, logic, text: str = "Review app.py", token: str = TOKEN, schema=CodeReviewReport, card=None):
        """ask_agent() against the agent's app; returns (result, steps, progress lines)."""
        card = card or self.card()

        async def go():
            app = a2a_server.build_app(card, logic)
            headers = {"Authorization": f"Bearer {token}"}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), headers=headers) as http:
                lines: list[str] = []
                result, steps = await client.ask_agent(http, card, text, schema, "run42", on_progress=lines.append)
                return result, steps, lines

        return asyncio.run(go())

    def refused(self, logic, **kwargs) -> AgentError:
        with self.assertRaises(AgentError) as caught:
            self.ask(logic, **kwargs)
        return caught.exception


# ---------- The token check ----------

class Plain:
    """A few plain HTTP requests to an ASGI app, without a server."""

    def __init__(self, app) -> None:
        self.app = app

    def request(self, method: str, path: str, **kwargs) -> httpx.Response:
        async def go():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=URL) as http:
                return await http.request(method, path, **kwargs)

        return asyncio.run(go())

    def get(self, path: str, **kwargs) -> httpx.Response:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs) -> httpx.Response:
        return self.request("POST", path, **kwargs)


class BearerAuth(A2ATest):
    def setUp(self) -> None:
        super().setUp()
        self.http = Plain(a2a_server.build_app(self.card(), Logic()))

    def test_the_agent_card_stays_public(self):
        response = self.http.get(AGENT_CARD_WELL_KNOWN_PATH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["name"], "code review")

    def test_a_missing_or_wrong_token_is_refused(self):
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Bearer {TOKEN}x"},
                        {"Authorization": f"Bearer {TOKEN[:-1]}"}, {"Authorization": TOKEN},
                        {"Authorization": f"bearer {TOKEN}"}, {"Authorization": f"Basic {TOKEN}"},
                        {"Authorization": "Bearer "}):
            with self.subTest(headers=headers):
                response = self.http.post("/", json={"jsonrpc": "2.0", "id": 1, "method": "x"}, headers=headers)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json(), {"error": "unauthorized"})

    def test_every_other_path_needs_the_token(self):
        for path in ("/", "/anything", AGENT_CARD_WELL_KNOWN_PATH + "/", "/.well-known/agent.json"):
            with self.subTest(path=path):
                self.assertEqual(self.http.get(path).status_code, 401)

    def test_the_right_token_passes(self):
        response = self.http.post("/", json={"jsonrpc": "2.0", "id": 1, "method": "x"},
                                  headers={"Authorization": f"Bearer {TOKEN}"})
        self.assertNotEqual(response.status_code, 401)

    def test_a_refused_request_never_reaches_the_app(self):
        calls = []

        async def inner(scope, receive, send):
            calls.append(scope["path"])
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"card"})

        guard = Plain(a2a_server.BearerAuth(inner, token=TOKEN))
        self.assertEqual(guard.get("/secret").status_code, 401)
        self.assertEqual(guard.get(AGENT_CARD_WELL_KNOWN_PATH).status_code, 200)  # the card path is let through
        self.assertEqual(calls, [AGENT_CARD_WELL_KNOWN_PATH])

    def test_the_app_needs_a_token_to_start(self):
        with mock.patch.dict(os.environ, {"A2A_SERVICE_TOKEN": " "}):
            with self.assertRaises(RuntimeError):
                a2a_server.build_app(self.card(), Logic())


# ---------- The adapter: message in, result out ----------

class Executor(A2ATest):
    def test_the_result_and_the_steps_travel_back(self):
        logic = Logic()
        result, steps, lines = self.ask(logic)
        self.assertEqual(result, a_review())
        self.assertEqual(logic.received, ["Review app.py"])
        self.assertEqual([s["kind"] for s in steps], ["progress", "files_read"])
        self.assertEqual(steps[1]["chars"], {"app.py": 10})
        self.assertEqual(lines, ["reading app.py"])
        self.assertEqual(logic.run_ids, ["run42"])  # the caller's run id groups the agent's steps

    def test_a_non_streaming_card_works_too(self):
        card = self.card()
        card.capabilities.streaming = False
        result, steps, lines = self.ask(Logic(), card=card)
        self.assertEqual(result, a_review())
        self.assertEqual(lines, [])
        self.assertEqual(len(steps), 2)

    def test_empty_or_too_long_input_is_rejected_before_the_logic_runs(self):
        for text in ("   ", "x" * (MAX_AGENT_INPUT_CHARS + 1)):
            with self.subTest(chars=len(text)):
                logic = Logic()
                self.assertEqual(str(self.refused(logic, text=text)), "agent rejected the input")
                self.assertEqual(logic.received, [])

    def test_our_own_error_messages_are_passed_on(self):
        for error in (LLMError("the model did not answer in time"), GitHubError("file is too large to write: a.py")):
            with self.subTest(error=type(error).__name__):
                err = self.refused(Logic(error=error))
                self.assertEqual(str(err), str(error))
                self.assertEqual(err.steps[-1], {**err.steps[-1], "kind": "error", "message": str(error)})
                self.assertEqual(err.steps[0]["kind"], "progress")  # steps before the failure are kept

    def test_unexpected_errors_are_hidden_behind_a_generic_message(self):
        err = self.refused(Logic(error=KeyError("/srv/app/secret-path password=hunter2")))
        self.assertEqual(str(err), "The agent could not complete the task.")
        self.assertNotIn("hunter2", repr(err.steps))
        self.assertEqual(err.steps[-1]["message"], "unexpected error; details are in this agent's log")

    def test_a_result_in_the_wrong_shape_is_refused(self):
        other = SecurityAssessment(status="COMPLETED", assessment_scope="a", summary="s", overall_risk="low")
        err = self.refused(Logic(answer=other))
        self.assertEqual(str(err), "agent returned output in the wrong shape")
        self.assertEqual(len(err.steps), 2)

    def test_a_wrong_token_is_reported_as_refused(self):
        logic = Logic()
        self.assertEqual(str(self.refused(logic, token="wrong")), "agent refused the service token")
        self.assertEqual(logic.received, [])

    def test_cancel_is_not_supported(self):
        executor = a2a_server.LogicExecutor(Logic())
        with self.assertRaises(NotImplementedError):
            asyncio.run(executor.cancel(None, None))


# ---------- The client ----------

class FetchCard(A2ATest):
    def fetch(self, card, url: str = URL):
        async def go():
            app = a2a_server.build_app(card, Logic())
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as http:
                return await client.fetch_card(http, "code_review", url)

        return asyncio.run(go())

    def test_a_card_from_the_agents_own_host_is_accepted(self):
        self.assertEqual(self.fetch(self.card()).name, "code review")

    def test_a_card_that_points_to_another_host_is_refused(self):
        for public_url in ("http://evil.example:9103", "https://127.0.0.1:9103", "http://127.0.0.1:9999"):
            with self.subTest(public_url=public_url):
                self.assertIsNone(self.fetch(self.card(public_url)))

    def test_an_agent_that_is_down_is_none(self):
        def down(request):
            raise httpx.ConnectError("connection refused")

        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(down)) as http:
                return await client.fetch_card(http, "code_review", URL)

        self.assertIsNone(asyncio.run(go()))


def task_with_trace(text: str | None) -> Task:
    artifacts = [] if text is None else [
        Artifact(name=TRACE_ARTIFACT, parts=[new_text_part(text, media_type="application/json")])]
    return Task(id="t1", artifacts=artifacts)


class Client(A2ATest):
    def test_steps_from_the_agent_are_checked(self):
        self.assertEqual(client._steps(task_with_trace(None)), [])
        self.assertEqual(client._steps(task_with_trace('[{"kind": "llm", "seconds": 1}]')),
                         [{"kind": "llm", "seconds": 1}])
        unreadable = [{"kind": "trace", "note": "the agent's step record could not be read"}]
        for bad in ("{not json", '{"kind": "llm"}', "[1, 2]", '["text"]', ""):
            with self.subTest(bad=bad):
                self.assertEqual(client._steps(task_with_trace(bad)), unreadable)

    def test_a_step_record_that_is_too_large_is_left_out(self):
        with mock.patch.object(client, "MAX_TRACE_CHARS", 20):
            self.assertEqual(client._steps(task_with_trace('[{"kind": "llm", "note": "long enough"}]')),
                             [{"kind": "trace", "note": "the agent's step record was too large and was left out"}])

    def test_an_agent_that_takes_too_long_times_out(self):
        async def slow(*args, **kwargs):
            await asyncio.sleep(10)

        with mock.patch.object(client, "_send", slow), mock.patch.object(client, "AGENT_TIMEOUT_S", 0.01):
            with self.assertRaises(AgentError) as caught:
                asyncio.run(client.ask_agent(None, self.card(), "x", CodeReviewReport))
        self.assertEqual(str(caught.exception), "agent timed out")
        self.assertEqual(caught.exception.steps, [])

    def test_an_agent_that_cannot_be_reached(self):
        def down(request):
            raise httpx.ConnectError("connection refused to 10.0.0.5")

        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(down)) as http:
                return await client.ask_agent(http, self.card(), "x", CodeReviewReport)

        with self.assertRaises(AgentError) as caught:
            asyncio.run(go())
        self.assertEqual(str(caught.exception), "agent could not be reached")

    def test_a_403_is_reported_as_a_refused_token(self):
        def forbidden(request):
            return httpx.Response(403, json={"error": "forbidden"})

        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(forbidden)) as http:
                return await client.ask_agent(http, self.card(), "x", CodeReviewReport)

        with self.assertRaises(AgentError) as caught:
            asyncio.run(go())
        self.assertEqual(str(caught.exception), "agent refused the service token")

    def test_open_http_sends_the_token_and_does_not_follow_redirects(self):
        async def go():
            async with client.open_http() as http:
                return http.headers["Authorization"], http.follow_redirects

        self.assertEqual(asyncio.run(go()), (f"Bearer {TOKEN}", False))
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                client.open_http()


if __name__ == "__main__":
    unittest.main()
