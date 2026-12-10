"""Analysis and planning agent: identity and on-switch.

Start it with:  uv run --env-file .env python -m agents.analysis_planning_agent
"""

from a2a.types import AgentSkill
from common.a2a_server import make_card, serve
from . import logic

PORT = 9101

CARD = make_card(
    name="Analysis and Planning Agent",
    description="Analyzes a GitHub repository and issue, understands the existing codebase, and creates an implementation plan.",
    port=PORT,
    skill=AgentSkill(
        id="analysis-planning",
        name="Repository Analysis and Planning",
        description="Examines repository structure, identifies relevant code, understands the issue, and produces a structured implementation plan.",
        input_modes=["text/plain", "application/json"],
        output_modes=["application/json"],
        tags=["repository-analysis", "issue-analysis", "implementation-planning"],
        examples=[
            "Analyze this repository and create an implementation plan for issue #123.",
            "Identify the files and components that need changes to implement a new authentication feature.",
        ],
    ),
)

if __name__ == "__main__":
    serve(CARD, logic.run, port=PORT, stage="planning")
