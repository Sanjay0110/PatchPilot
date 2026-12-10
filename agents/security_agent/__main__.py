"""Security agent: identity and on-switch.

Start it with:  uv run --env-file .env python -m agents.security_agent
"""

from a2a.types import AgentSkill
from common.a2a_server import make_card, serve
from . import logic


PORT = 9104

CARD = make_card(
    name="Security Agent",
    description="Analyzes software repositories and code changes to identify security vulnerabilities and potential risks.",
    port=PORT,
    skill=AgentSkill(
        id="security-analysis",
        name="Security Analysis",
        description="Examines source code, dependencies, configurations, and implementation changes to identify security vulnerabilities, unsafe practices, and potential attack surfaces.",
        input_modes=["text/plain", "application/json"],
        output_modes=["application/json"],
        tags=["security", "vulnerability-detection", "dependency-analysis", "security-audit"],
        examples=[
            "Perform a security audit of this repository and report identified vulnerabilities.",
            "Analyze these code changes for security vulnerabilities before merging the pull request.",
        ],
    ),
)

if __name__ == "__main__":
    serve(CARD, logic.run, port=PORT, stage="security")


