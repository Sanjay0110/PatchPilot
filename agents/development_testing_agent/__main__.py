"""Development and testing agent: identity and on-switch.

Start it with:  uv run --env-file .env python -m agents.development_testing_agent
"""

from a2a.types import AgentSkill
from common.a2a_server import make_card, serve
from . import logic

PORT = 9102

CARD = make_card(
    name="Development and Testing Agent",
    description="Implements software changes based on an implementation plan and validates them through automated tests.",
    port=PORT,
    skill=AgentSkill(
        id="development-testing",
        name="Code Development and Testing",
        description="Modifies source code, creates or updates tests, executes test suites, analyzes failures, and fixes implementation-related issues.",
        input_modes=["text/plain", "application/json"],
        output_modes=["application/json"],
        tags=["code-development", "code-modification", "test-creation", "test-execution"],
        examples=[
            "Implement the authentication changes described in this implementation plan.",
            "Fix the failing tests and validate the updated implementation.",
        ],
    ),
)

if __name__ == "__main__":
    serve(CARD, logic.run, port=PORT, stage="development")
