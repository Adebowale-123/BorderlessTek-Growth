"""
Optional: Claude reads a post the keyword filter let through, decides whether it is really a parent looking for
digital-skills learning for a child aged 6–16, and writes the reply. Without ANTHROPIC_API_KEY (or if a call fails)
the keyword score and template reply are used instead, so the finder never stops working.
"""

import json
import logging

from django.conf import settings

log = logging.getLogger("apps.finder")

SYSTEM = """You help {company}, which runs small live online classes in coding, animation and design for children \
aged 6–16 (families join from the UK, Europe, North America and Australia). A team member will read your work, edit \
it, and post it themselves.

You get one public post from a parenting forum. Decide whether it is a parent (or carer, or teacher) asking for, \
or open to, ways for a child aged 6–16 to learn coding, game design, animation, digital design, robotics, AI or \
similar digital skills.

Not relevant: adults learning for themselves, children posting about themselves, gift or shopping lists, ads, \
self-promotion, job posts, college admissions, and posts that only mention technology in passing.

Score 0–100: 80+ means they are clearly asking for classes, courses or a learning path right now; 50–79 means \
interested but not actively looking; under 50 means not a good fit.

If relevant, write a reply for the team member to post:
- Plain text, British English, warm and specific to what they wrote, under 160 words. No headings or bullet lists.
- Genuinely useful first: a concrete next step for the child's age and interest, and one or two free resources \
(for example scratch.mit.edu, code.org, Blender, the micro:bit site).
- End with an honest disclosure, in brackets, that the writer works with {company}. {link_line}
- Never invent facts about {company} (no prices, results, or class details beyond what is stated above).
- Never ask for or mention a child's name.
{sign_line}
If not relevant, leave the reply empty."""

SCHEMA = {
    "type": "object",
    "properties": {
        "relevant": {"type": "boolean"},
        "score": {"type": "integer"},
        "reason": {"type": "string", "description": "One short sentence for the team: why this score."},
        "child_age": {"type": ["integer", "null"]},
        "skill": {"type": "string", "description": "Main topic, e.g. coding, Scratch, Python, animation, design."},
        "reply": {"type": "string"},
    },
    "required": ["relevant", "score", "reason", "child_age", "skill", "reply"],
    "additionalProperties": False,
}

_client = None


def enabled():
    return bool(settings.ANTHROPIC_API_KEY)


def client():
    global _client
    if _client is None:
        import anthropic

        _client = anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY, timeout=90.0, max_retries=2)
    return _client


def review(title, body, *, company="BorderlessTek", name="", link=""):
    """Returns {relevant, score, reason, child_age, skill, reply}, or None if AI is off or the call failed."""
    if not enabled():
        return None
    import anthropic

    link_line = (f"Then invite them to book a free onboarding chat with the team at exactly this link: {link}"
                 if link else "Then offer to share more if it's useful (there is no booking link to include).")
    sign_line = f"- Sign off with the name {name}." if name else ""
    try:
        response = client().beta.messages.create(
            model=settings.AI_MODEL,
            max_tokens=4000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # if the model declines, the API retries on a fallback model in the same call
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
            system=SYSTEM.format(company=company, link_line=link_line, sign_line=sign_line),
            messages=[{"role": "user", "content": f"Title: {title}\n\n{body[:4000]}"}],
        )
    except anthropic.RateLimitError:
        log.warning("AI review skipped: rate limited")
        return None
    except anthropic.APIStatusError as exc:
        log.warning("AI review failed: %s %s", exc.status_code, exc.message)
        return None
    except anthropic.APIConnectionError:
        log.warning("AI review failed: could not reach the API")
        return None
    if response.stop_reason != "end_turn":
        log.warning("AI review stopped early: %s", response.stop_reason)
        return None
    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        result = json.loads(text)
    except ValueError:
        log.warning("AI review returned unreadable JSON")
        return None
    result["score"] = max(0, min(100, int(result.get("score") or 0)))
    if not result.get("relevant"):
        result["score"] = min(result["score"], 30)
        result["reply"] = ""
    if link and result.get("reply") and link not in result["reply"]:
        result["reply"] += f"\n\n(You can book a free chat with our team here: {link})"
    return result
