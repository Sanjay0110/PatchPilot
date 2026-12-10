"""Code review agent: identity and on-switch.

Start it with:  uv run --env-file .env python -m agents.code_review_agent
"""

from a2a.types import AgentSkill
from common.a2a_server import make_card, serve
from . import logic

PORT = 9103

CARD = make_card(
    name="Code Review Agent",
    description="Reviews software code to identify bugs, quality issues, maintainability problems, and potential improvements.",
    port=PORT,
    skill=AgentSkill(
        id="code-review",
        name="Code Quality Review",
        description="Reviews code changes or existing repositories for logical errors, potential bugs, maintainability, readability, and adherence to software engineering practices.",
        input_modes=["text/plain", "application/json"],
        output_modes=["application/json"],
        tags=["code-review", "quality-analysis", "bug-detection", "maintainability"],
        examples=[
            "Review the changes in this pull request and identify potential issues.",
            "Analyze this repository for code quality and maintainability problems.",
        ],
    ),
)

if __name__ == "__main__":
    serve(CARD, logic.run, port=PORT, stage="review")
