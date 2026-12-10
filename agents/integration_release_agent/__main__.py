"""Integration and release agent: identity and on-switch.

Start it with:  uv run --env-file .env python -m agents.integration_release_agent
"""

from a2a.types import AgentSkill
from common.a2a_server import make_card, serve
from . import logic

PORT = 9105

CARD = make_card(
    name="Integration and Release Agent",
    description="Validates implementation changes, integrates them with GitHub, creates pull requests, and checks release readiness.",
    port=PORT,
    skill=AgentSkill(
        id="integration-release",
        name="GitHub Integration and Release Readiness",
        description="Validates code changes and Git operations, creates GitHub pull requests, checks CI results, and evaluates whether an implementation is ready for review and integration.",
        input_modes=["text/plain", "application/json"],
        output_modes=["application/json"],
        tags=["github-integration", "git-operations", "pull-request", "release-readiness"],
        examples=[
            "Create a pull request for the validated implementation changes.",
            "Check CI results and evaluate whether this pull request is ready for integration.",
        ],
    ),
)

if __name__ == "__main__":
    serve(CARD, logic.run, port=PORT, stage="release")
