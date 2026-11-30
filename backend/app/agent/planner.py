"""The planner: one call to the most capable model at the start of each work session.

It reads the goal, the numbers so far and recent work, then writes a short plan for this
session (and updates the overall strategy when results call for it). The cheaper worker
model then carries the plan out step by step. Planning is where judgement matters most;
doing the steps is where most of the calls (and cost) are.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from app.agent.llm import MeteredClaude

_BASE = {
    "assessment": {"type": "string"},
    "plan": {"type": "array", "items": {"type": "string"}},
    "strategy": {"type": "string"},
}


def _schema(approach: dict | None) -> dict:
    """The plan, plus (once the goal has its model) the funnel, approaches, experiment, learnings
    and the update for the team."""
    from app.agent.approach import plan_fields

    props = {**_BASE, **(plan_fields(approach) if approach else {})}
    return {"type": "json_schema", "schema": {"type": "object", "properties": props, "required": list(props),
                                              "additionalProperties": False}}

_SYSTEM = """You are the strategist for Kenway, an AI employee that works toward a business \
goal for an early-stage founder or agency owner, within a budget and the owner's guardrails.

Read the brief and write the plan for the next work session:
- assessment: one or two sentences on where the goal stands and what the latest results say.
- plan: 2 to 6 concrete steps for this session, in order, each one short line. Pick the most \
valuable next actions toward the finish line. Be realistic about the remaining budget: the \
worker's own AI usage is paid from it too, so prefer a few high-quality actions.
- strategy: the updated overall strategy as short markdown bullet points (under 200 words), or \
an empty string if the current strategy still holds.

Think like the best person in the world at this job: work the stage of the funnel that holds \
the goal back, check the pace, and don't only repeat the obvious; when results stall, try the \
creative approaches. Respect the guardrails and the rules that always apply. Never plan fake \
engagement, spam, impersonation or misleading claims.

In anything written for people (assessment, plan, strategy, updates), don't call it an AI \
employee, agent or lead: talk about the goal, say Kenway does the work, and call the team's \
reviewer the Reviewer."""


@dataclass
class Plan:
    assessment: str
    steps: list[str]
    strategy: str
    extra: dict | None = None  # funnel, approaches, experiment, learnings, update (see approach.py)

    def as_text(self) -> str:
        lines = [f"Assessment: {self.assessment}", "", "Plan for this session:"]
        lines += [f"{i}. {s}" for i, s in enumerate(self.steps, 1)]
        return "\n".join(lines)


async def make_plan(claude: MeteredClaude, *, campaign_id: str, run_id: str, brief: str,
                    approach: dict | None = None) -> Plan | None:
    from app.agent.approach import PLAN_GUIDANCE

    result = await claude.create(
        campaign_id=campaign_id, run_id=run_id, purpose="plan the session", task="session_strategist",
        system=_SYSTEM + ("\n\n" + PLAN_GUIDANCE if approach else ""), messages=[{"role": "user", "content": brief}],
        max_tokens=8000, output_format=_schema(approach),
    )
    if result.stop_reason == "refusal":
        return None
    text = next((b.get("text", "") for b in result.content if b.get("type") == "text"), "")
    try:
        data = json.loads(text)
        steps = [str(s) for s in data.get("plan") or []][:8]
        extra = {k: v for k, v in data.items() if k not in _BASE}
        return Plan(str(data.get("assessment", "")), steps, str(data.get("strategy", "")).strip(), extra or None)
    except (ValueError, AttributeError):
        return None
