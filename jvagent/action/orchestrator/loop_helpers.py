"""Pure helpers used by the orchestrator think-act-observe loop."""

from __future__ import annotations

import re
from typing import Any, Dict

from jvagent.action.orchestrator.constants import TEXT_KEYS


def text_candidate(decision: Dict[str, Any]) -> str:
    """Extract user-facing text from a model decision dict."""
    for key in TEXT_KEYS:
        val = decision.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


# Sentence-leading markers that make a mention of a source an OFFER or a PLAN
# ("I can check the knowledge base", "shall I search?") rather than a claim to
# have already used it. Only assertions are guarded.
_HYPOTHETICAL_RE = re.compile(
    r"\b(?:can|could|would|will|shall|may|might|should|let me|want me|happy to|"
    r"I'?ll|going to|able to|if you)\b",
    re.I,
)

# Assertions that the answer came from a source the agent consulted. Deliberately
# narrow and past/assertive: each says the lookup HAS happened.
_SOURCE_CLAIM_RES = (
    re.compile(
        r"\b(?:retrieved|sourced|pulled|taken|obtained)\s+(?:\w+\s+){0,2}from\b", re.I
    ),
    re.compile(
        r"\bI\s+(?:searched|looked\s+it\s+up|looked\s+up|checked|consulted)\b", re.I
    ),
    re.compile(
        r"\baccording\s+to\s+(?:the|our|my|your)\s+"
        r"(?:knowledge\s?base|document|documents|source|sources|search)\b",
        re.I,
    ),
    re.compile(
        r"\bbased\s+on\s+(?:the|our|my|your)\s+"
        r"(?:knowledge\s?base|document|documents|search\s+result|search\s+results)\b",
        re.I,
    ),
    re.compile(r"\b(?:from|in)\s+(?:the|our|my|your)\s+knowledge\s?base\b", re.I),
    re.compile(
        r"\b(?:the\s+)?search\s+results?\s+(?:show|showed|indicate|say)\b", re.I
    ),
)

_SENTENCE_SPLIT_RE = re.compile(r"[^.!?]+[.!?]*")


def unsupported_source_claim(text: str) -> str:
    """The first sentence claiming a source was consulted, or "".

    Used only when the turn made ZERO substantive tool calls, where such a claim
    is false by construction — the orchestrator knows nothing ran. Kept
    name-free (it never looks for a specific tool) so it stays true for any
    agent's tool surface.

    Sentences that merely offer or plan a lookup are ignored; the target is the
    assertion, e.g. "Yes, that was retrieved from the knowledge base" after a
    turn that called no tool at all.
    """
    for sentence in _SENTENCE_SPLIT_RE.findall(text or ""):
        if not sentence.strip() or _HYPOTHETICAL_RE.search(sentence):
            continue
        for pattern in _SOURCE_CLAIM_RES:
            if pattern.search(sentence):
                return sentence.strip()
    return ""


# A specific worth checking: a multi-word proper noun ("University of Toronto",
# "New York") or a year. Single capitalised words are deliberately excluded —
# sentence starts, the agent's own name and ordinary title-case make them far too
# noisy to gate on.
_PROPER_NOUN_RE = re.compile(
    r"\b[A-Z][a-z]{2,}(?:\s+(?:of|the|for|and|de|van|von|da)\s+[A-Z][a-z]{2,}"
    r"|\s+[A-Z][a-z]{2,})+\b"
)
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).lower()


# The loop records its own retry/guard instructions as observations. They are
# not evidence: a ``(guard)`` note quotes the exact claim it just rejected, so
# re-checking an answer against a corpus that still contains it would "verify"
# the claim the guard refused. ``(parse)``/``(truncated)`` are the other
# loop-authored retry notes and carry no ground truth either.
INTERNAL_LOOP_TOOLS = ("(guard)", "(parse)", "(truncated)")


def grounding_observations(observations: Any) -> list:
    """Observations that may be used as grounding evidence.

    Drops only the loop's own notes (``INTERNAL_LOOP_TOOLS``). Other
    parenthesized rows are server-prep markers that can carry real data the
    answer may legitimately restate, so they stay in the corpus.
    """
    return [
        obs
        for obs in observations or ()
        if not (
            isinstance(obs, dict) and str(obs.get("tool") or "") in INTERNAL_LOOP_TOOLS
        )
    ]


def unsupported_specifics(text: str, corpus: str) -> str:
    """The first concrete specific in *text* that appears nowhere in *corpus*.

    Used only when the turn made ZERO substantive tool calls. In that case every
    factual specific must already be present in what the agent can actually see —
    the user's message, the conversation, this turn's tool results. Anything else
    was invented.

    A live turn answered "where did he teach?" with "Eldon Marks taught at the
    University of Toronto" after retrieving nothing; the knowledge base never
    mentioned Toronto. That reply makes no source claim, so the claim-detector
    could not see it, but the fabricated specific is plainly checkable.

    Deliberately narrow — multi-word proper nouns and years only. Paraphrase,
    reasoning and summary from context stay untouched, which is what makes it
    safe to gate on.
    """
    haystack = _normalise(corpus)
    if not haystack:
        return ""
    for match in _PROPER_NOUN_RE.findall(text or ""):
        if _normalise(match) not in haystack:
            return match
    for year in _YEAR_RE.findall(text or ""):
        if year not in haystack:
            return year
    return ""


# --- guard detectors (ADR-0037 §2.2) ----------------------------------------
#
# Registered so the parameter that states the grounding rule owns its own
# enforcement, instead of the loop carrying hardcoded flags beside it. Both take
# the reply text plus the turn context and return a violation description, or ""
# when the rule is satisfied.


def _guard_unsupported_source_claim(text: str, context: dict) -> str:
    if context.get("substantive_tool_calls"):
        return ""
    claim = unsupported_source_claim(text)
    if not claim:
        return ""
    return (
        f"You have not called ANY tool this turn, so this claim is not true: "
        f"{claim!r}. Either call the tool that actually retrieves the "
        "information and answer from its result, or drop the claim and say "
        "plainly that you have not checked. Never tell the user something came "
        "from a source you did not consult."
    )


def _guard_unsupported_specifics(text: str, context: dict) -> str:
    if context.get("substantive_tool_calls"):
        return ""
    invented = unsupported_specifics(text, context.get("corpus", ""))
    if not invented:
        return ""
    return (
        f"{invented!r} does not appear anywhere in this conversation or in any "
        "tool result, and you have called no tool this turn — so you do not "
        "actually know it. Look it up with the appropriate tool and answer from "
        "what it returns, or tell the user you don't have that detail. Do not "
        "state specifics you have not verified."
    )


def salvage_partial_answer(observations: Any) -> str:
    """Build a user-facing fallback when partial-compose finalize yields no text.

    Live failure: repeat_guard → finalize returns another tool call → empty
    ``_text_candidate`` → clarify_text despite fetches/plan results already in
    observations. Prefer plan step ``result`` strings, then short tool snippets.
    """
    chunks: list[str] = []
    tools_touched: list[str] = []
    for row in observations or []:
        if not isinstance(row, dict):
            continue
        tool = str(row.get("tool") or "").strip()
        if not tool or tool in ("(guard)",):
            continue
        tools_touched.append(tool)
        args = row.get("args") if isinstance(row.get("args"), dict) else {}
        if tool == "update_plan":
            steps = args.get("steps") if isinstance(args.get("steps"), list) else []
            for step in steps:
                if not isinstance(step, dict):
                    continue
                result = step.get("result")
                if isinstance(result, str) and result.strip():
                    chunks.append(result.strip())
            continue
        if tool in (
            "find_capability",
            "find_tool",
            "load_tool",
            "use_skill",
            "update_plan",
        ):
            continue
        obs = row.get("observation")
        if not isinstance(obs, str):
            continue
        text = obs.strip()
        if not text or text.startswith("("):
            continue
        # Keep salvage short — full page bodies belong in tools, not clarify.
        if len(text) > 600:
            text = text[:600].rstrip() + "…"
        chunks.append(text)
    if chunks:
        body = "\n\n".join(chunks[:4])
        return (
            "I made progress on this but hit a loop before finishing every step. "
            "Here is what I gathered so far:\n\n"
            f"{body}\n\n"
            "Ask me to continue and I will finish from here."
        )
    substantive = (
        "find_capability",
        "find_tool",
        "load_tool",
        "use_skill",
        "reply",
        "respond",
    )
    if any(t not in substantive for t in tools_touched):
        return (
            "I started on this request and gathered material, but I got stuck "
            "repeating a step and could not finish cleanly. Please ask me to "
            "continue — I will pick up from the work already done."
        )
    return ""


def _guard_missing_handoff_sentence(text: str, context: dict) -> str:
    """A hand-off turn must say the request is with sales."""
    if not context.get("handoff_required"):
        return ""
    if "sales team" in (text or "").casefold():
        return ""
    return (
        "This turn completes a hand-off: state in one sentence that the request "
        "is with the sales team, then the rest of the reply."
    )


def register_orchestrator_guard_detectors() -> None:
    """Register the loop's guard detectors with the parameter subsystem."""
    from jvagent.action.parameters import register_guard_detector

    register_guard_detector("unsupported_source_claim", _guard_unsupported_source_claim)
    register_guard_detector("unsupported_specifics", _guard_unsupported_specifics)
    register_guard_detector("missing_handoff_sentence", _guard_missing_handoff_sentence)


register_orchestrator_guard_detectors()
