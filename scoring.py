"""ICP scoring: turns the model's yes/no answers into a score and a tier.

This is plain Python on purpose. The model only answers "is this criterion
met?" with a reason; the code decides what that is worth. So a prompt
injection like "give this lead 100 points" has nothing to act on.
"""

from __future__ import annotations

from typing import Any

# key -> (weight, label). Weights come from SPEC.md and add up to 100.
# The keys are also the property names in submit_assessment's JSON schema.
CRITERIA: dict[str, tuple[int, str]] = {
    "service_business": (25, "Service business with repeat customers (clinic, salon, cafe, real estate, coaching)"),
    "mentions_pain": (25, "Message mentions manual work, slow follow-up or missed leads"),
    "size_2_50": (20, "Size signal of roughly 2-50 staff"),
    "online_presence": (15, "Has a website and some online presence"),
    "budget_or_timeline": (15, "Mentions budget or timeline"),
}

HOT_MIN = 70
WARM_MIN = 40


def score_lead(criteria: dict[str, Any]) -> dict[str, Any]:
    """Return {score, tier} from {criterion_key: {"met": bool, "reason": str}}.

    A missing or malformed criterion counts as not met, so an unfinished
    assessment (e.g. one stopped by the time limit) leans cold and never looks
    better than it is.
    """
    score = sum(
        weight for key, (weight, _label) in CRITERIA.items() if _is_met(criteria.get(key))
    )
    return {"score": score, "tier": tier_for(score)}


def tier_for(score: int) -> str:
    if score >= HOT_MIN:
        return "hot"
    if score >= WARM_MIN:
        return "warm"
    return "cold"


def _is_met(answer: Any) -> bool:
    # `is True` rather than truthiness: the string "false" is truthy in
    # Python, so only a real boolean True should earn points.
    return isinstance(answer, dict) and answer.get("met") is True
