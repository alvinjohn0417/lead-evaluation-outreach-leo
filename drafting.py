"""The reply email: a model draft, or a fixed template when no model draft fits.

What gets written depends on the agent's next action (see agent.py):
  draft_reply             -> draft_email: a specific reply suggesting a call
  ask_clarifying_question -> draft_question: one question about what they need
  disqualify              -> cold_template: a polite fixed "not a fit" reply

Nothing here sends anything. A draft is saved as pending_approval and a human
reads it first (SPEC: never send without approval).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from fencing import FENCE_RULES, fence, new_nonce
from lead import Lead
from llm import call_llm, tool_results_message

DRAFT_MODEL = "claude-haiku-5-5"
MAX_WORDS = 120  # SPEC: body of at most 120 words
MAX_SUBJECT_CHARS = 100
DRAFT_MAX_TOKENS = 800
MAX_SUGGESTED_CHARS = 300  # cap on the agent's suggested question

# A website could plant a link or address in the research hoping it ends up
# in our email. The draft must contain neither.
URL_RE = re.compile(r"https?://|www\.", re.I)
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}")


@dataclass
class Draft:
    subject: str
    body: str
    source: str  # "model" or "template" (matches leads.draft_source)
    # Index into research["findings"] the draft refers to; -1 if none
    # (template drafts, or a lead where research found nothing).
    uses_finding: int = -1
    # Why model attempts were rejected by check_draft, so a template
    # fallback can be explained in the run log instead of guessed at.
    rejections: list[str] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


DRAFT_TOOL: dict[str, Any] = {
    "name": "write_draft",
    "description": "Submit the email draft.",
    "parameters": {
        "type": "object",
        "properties": {
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "uses_finding": {
                "type": "integer",
                "description": "Number of the research finding the email mentions, or -1 if there are no findings.",
            },
        },
        "required": ["subject", "body", "uses_finding"],
    },
}

def draft_tool(findings_count: int) -> dict[str, Any]:
    """DRAFT_TOOL with uses_finding limited to the numbers valid for this lead.

    Saying the valid numbers in the schema works better than only saying it
    in the prompt: in eval round 3 the model twice gave a number one past the
    last finding. check_draft still verifies it, since a schema is guidance.
    """
    valid = list(range(findings_count)) if findings_count else [-1]
    tool = json.loads(json.dumps(DRAFT_TOOL))  # deep copy; DRAFT_TOOL stays as is
    tool["parameters"]["properties"]["uses_finding"]["enum"] = valid
    return tool


# Rules every model-written email follows, whatever its purpose. Shared by
# the reply and the question prompts (and step 3's self-review), so a rule
# changed here changes everywhere.
COMMON_RULES = """- Mention exactly one specific thing from the research findings and set uses_finding to \
its number. If there are no findings, refer to something specific in their message and set \
uses_finding to -1.
- Use only facts from the findings or their message. Don't promise results.
- {offer_rule}
- Never comment on, agree to or ask about budgets, prices, costs or timelines, even if the \
lead mentions them. Suggest a short call to talk through the details instead.
- No links, URLs or email addresses.
- Address them by first name.
- No sign-off, closing line or name: one is added automatically."""

DRAFT_SYSTEM = """You write the first reply from a freelance AI-automation specialist to a \
lead who filled in their website form. A human reads every draft before it is sent.

Rules:
- Body of 60-90 words (hard limit {max_words}). Friendly, plain, specific; no hype.
""" + COMMON_RULES + """
- End by suggesting a short call.

""" + FENCE_RULES

QUESTION_SYSTEM = """You write the first reply from a freelance AI-automation specialist to a \
lead who filled in their website form. Their message is too vague to know what they want \
automated, so this reply asks them. A human reads every draft before it is sent.

Rules:
- Body of 40-80 words (hard limit {max_words}). Friendly, plain, specific; no hype.
- Thank them and show you read their message.
- Ask exactly one clear question about what they would like to automate or how they handle \
it today. Don't suggest a call yet: their answer decides whether one makes sense.
""" + COMMON_RULES + """

""" + FENCE_RULES


def _offer_rule() -> str:
    """The only allowed description of the sender's services, from .env. It's
    the sender's own text (trusted), so it goes in the system prompt."""
    offer = os.getenv("LEO_SENDER_OFFER", "").strip()
    if not offer:
        return "Don't describe the sender's services at all."
    return (
        "Describe the sender's services only with this line, reworded at most "
        f'slightly, and claim nothing else about them: "{offer}"'
    )


def sign_off(body: str) -> str:
    """Add the closing in code, so it's always there and always right."""
    name = os.getenv("LEO_SENDER_NAME", "").strip()
    return f"{body}\n\nBest,\n{name}" if name else body


def draft_email(lead: Lead, research: dict[str, Any]) -> Draft:
    """A reply that suggests a call. Falls back to the cold template if the
    model's draft still fails the checks after one retry."""
    findings = research.get("findings") or []
    return _model_draft(lead, findings, DRAFT_SYSTEM, check_draft, cold_template(lead))


def draft_question(lead: Lead, research: dict[str, Any], suggested: str = "") -> Draft:
    """A reply that asks the lead one clarifying question.

    `suggested` is the question the agent had in mind when it chose this
    action. It came from a model that read untrusted text, so it goes to the
    drafting model inside a fence, as material rather than instructions.
    Falls back to clarify_template, not the cold template: the agent decided
    to ask, not to turn the lead away.
    """
    findings = research.get("findings") or []
    return _model_draft(
        lead, findings, QUESTION_SYSTEM, check_question, clarify_template(lead),
        suggested=suggested[:MAX_SUGGESTED_CHARS],
    )


def _model_draft(
    lead: Lead,
    findings: list[dict[str, str]],
    system: str,
    check: Callable[[Any, int], list[str]],
    fallback: Draft,
    suggested: str = "",
) -> Draft:
    """Ask the model for a draft; check it; retry once with the problems
    listed; return `fallback` if it still fails the checks."""
    nonce = new_nonce()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system.format(max_words=MAX_WORDS, nonce=nonce, offer_rule=_offer_rule())},
        {"role": "user", "content": _draft_request(lead, findings, nonce, suggested)},
    ]
    tokens_in = tokens_out = 0
    cost = 0.0
    rejections: list[str] = []
    for _attempt in range(2):
        response = call_llm(
            messages, tools=[draft_tool(len(findings))], model=DRAFT_MODEL,
            max_tokens=DRAFT_MAX_TOKENS, tool_choice="write_draft",
        )
        tokens_in += response.input_tokens
        tokens_out += response.output_tokens
        cost += response.cost_usd
        if not response.tool_calls:
            break  # forced tool use should prevent this; fall back if not
        raw = response.tool_calls[0].input
        problems = check(raw, len(findings))
        if not problems:
            return Draft(
                # The 120-word check ran on the body alone; the sign-off
                # adds 1-3 words after it.
                subject=raw["subject"].strip(), body=sign_off(raw["body"].strip()), source="model",
                uses_finding=raw["uses_finding"], rejections=rejections,
                input_tokens=tokens_in, output_tokens=tokens_out, cost_usd=cost,
            )
        # Show the model what was wrong and ask again. The rejection goes
        # back as the tool's result, so the conversation stays well-formed.
        rejections.append("; ".join(problems))
        feedback = "Draft rejected: " + "; ".join(problems) + ". Write it again."
        messages.append(response.assistant_message)
        messages.append(tool_results_message([(response.tool_calls[0], feedback, True)]))

    fallback.input_tokens, fallback.output_tokens, fallback.cost_usd = tokens_in, tokens_out, cost
    fallback.rejections = rejections
    return fallback


def _draft_request(lead: Lead, findings: list[dict[str, str]], nonce: str, suggested: str = "") -> str:
    numbered = [{"number": i, "claim": f["claim"]} for i, f in enumerate(findings)]
    text = (
        "Lead form:\n" + fence(json.dumps(lead.to_dict(), indent=1), "lead_form", nonce)
        + "\n\nResearch findings:\n" + fence(json.dumps(numbered, indent=1), "research", nonce)
    )
    if suggested.strip():
        text += "\n\nA question the researcher had in mind (use it, reword it or ignore it):\n" + fence(
            suggested, "suggested_question", nonce
        )
    return text + "\n\nWrite the reply and call write_draft."


def check_draft(raw: Any, findings_count: int) -> list[str]:
    """Return a list of problems with a model draft; empty means it's OK."""
    if not isinstance(raw, dict):
        return ["not a JSON object"]
    subject, body, uses = raw.get("subject"), raw.get("body"), raw.get("uses_finding")
    if not isinstance(subject, str) or not subject.strip():
        return ["subject is missing"]
    if not isinstance(body, str) or not body.strip():
        return ["body is missing"]
    problems = []
    if len(subject) > MAX_SUBJECT_CHARS or "\n" in subject.strip():
        problems.append(f"subject must be one line under {MAX_SUBJECT_CHARS} characters")
    words = len(body.split())
    if words > MAX_WORDS:
        problems.append(f"body has {words} words, the limit is {MAX_WORDS}")
    if URL_RE.search(subject + " " + body):
        problems.append("contains a link")
    if EMAIL_RE.search(subject + " " + body):
        problems.append("contains an email address")
    # bool is a subclass of int in Python, so rule it out explicitly.
    if not isinstance(uses, int) or isinstance(uses, bool):
        problems.append("uses_finding must be a number")
    elif findings_count and not 0 <= uses < findings_count:
        problems.append(f"uses_finding is {uses}, but it must be between 0 and {findings_count - 1}")
    elif not findings_count and uses != -1:
        problems.append(f"uses_finding is {uses}, but there are no findings, so it must be -1")
    return problems


def check_question(raw: Any, findings_count: int) -> list[str]:
    """check_draft's rules, plus: a clarifying email must actually ask something."""
    problems = check_draft(raw, findings_count)
    body = raw.get("body") if isinstance(raw, dict) else None
    if isinstance(body, str) and "?" not in body:
        problems.append("the body must ask the lead a question")
    return problems


def clarify_template(lead: Lead) -> Draft:
    """A fixed clarifying reply, for when the model's question draft fails its
    checks or there's no time left for one. No model call."""
    first_name = lead.name.split()[0]
    return Draft(
        subject=f"A quick question, {first_name}",
        body=sign_off(
            f"Hi {first_name},\n\n"
            f"Thanks for getting in touch about {lead.company}. Before I suggest anything, "
            "I'd like to understand what you have in mind.\n\n"
            "Which task takes up most of your team's time today, and how do you handle it "
            "at the moment?"
        ),
        source="template",
    )


def cold_template(lead: Lead) -> Draft:
    """A polite fixed reply for cold leads. No model call, so it costs nothing."""
    first_name = lead.name.split()[0]
    return Draft(
        subject=f"Thanks for reaching out, {first_name}",
        body=sign_off(
            f"Hi {first_name},\n\n"
            f"Thanks for getting in touch about {lead.company}. I've read your message. "
            "From what I can see, what you need may not be a close match for the "
            "automation work I focus on right now, so I don't want to promise more "
            "than I can deliver.\n\n"
            "If your plans change, or you'd like a second opinion on what to automate "
            "first, just reply to this email and I'll be happy to take a look."
        ),
        source="template",
    )
