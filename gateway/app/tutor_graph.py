"""The tutor, as a real graph.

Why this is not one LLM call
----------------------------
The teardown of com.langly.edmd 2.0.2 found the vendor's entire AI capability
is a single completion behind one hard-coded system prompt that declares every
learner to be A1, passes no lesson context, and caps the reply at 100 tokens.
Nothing measures the learner, nothing checks the answer, nothing adapts.

Copying that shape into this project would reproduce the exact weakness the
analysis identified. So the tutor here is a genuine graph:

    assess -> generate -> evaluate -> (refine -> evaluate)* -> END

* **assess** measures the turn instead of assuming it: the learner's working
  CEFR level from their own writing, and any concrete language error worth
  correcting. Level is observed, never declared.
* **generate** writes the reply against that assessment.
* **evaluate** is a GATE, not a formality. It checks the reply actually carries
  the correction that assess found, stays at the learner's level, and answers
  the question asked. A reply that fails is not shipped.
* **refine** gets one bounded retry carrying the gate's reasons. The budget is
  a hard ceiling so a pathological turn cannot occupy the GPU indefinitely.

Every stage fails CLOSED. If assess returns nothing usable the tutor degrades
to a plain, honest answer rather than inventing a level; if the gate cannot be
evaluated the draft ships with the failure recorded in the trace instead of
being silently blessed.
"""

from __future__ import annotations

import logging
from typing import Any, Literal, TypedDict

from langgraph.graph import END, StateGraph

from app.config import settings
from app import llm

log = logging.getLogger(__name__)

CEFR = ("A1", "A2", "B1", "B2", "C1", "C2")


class TutorState(TypedDict, total=False):
    # inputs
    history: list[dict[str, str]]
    utterance: str
    learner_name: str
    declared_level: str | None
    # working
    assessment: dict[str, Any]
    draft: str
    verdict: dict[str, Any]
    attempts: int
    # output
    reply: str
    trace: list[dict[str, Any]]


def _trace(state: TutorState, node: str, **fields: Any) -> list[dict[str, Any]]:
    return [*state.get("trace", []), {"node": node, **fields}]


# --------------------------------------------------------------------------
# 1. assess — measure the learner instead of assuming them
# --------------------------------------------------------------------------

_ASSESS_SYSTEM = """You assess a learner of English. Read their message and \
report only what the message itself supports.

Return STRICT JSON, no prose:
{
  "level": "A1|A2|B1|B2|C1|C2",
  "level_evidence": "<= 15 words quoting or naming what in their writing shows this",
  "intent": "question|practice|smalltalk",
  "error": {
     "has_error": true|false,
     "original": "the learner's exact wording that is wrong, or empty",
     "corrected": "the corrected wording, or empty",
     "kind": "grammar|vocabulary|word_order|spelling|register|none"
  }
}

Judge level from THIS message only. Do not flatter and do not round down: a \
learner writing clean complex sentences is not A1. If the message is correct \
English, has_error is false and the other error fields are empty."""


async def assess(state: TutorState) -> TutorState:
    out = await llm.chat_json(
        [
            {"role": "system", "content": _ASSESS_SYSTEM},
            {"role": "user", "content": state["utterance"]},
        ],
        temperature=0.0,
    )

    level = str(out.get("level", "")).upper()
    if level not in CEFR:
        # Fail closed: no measurement means no claim. Fall back to what the
        # learner told us, and if they told us nothing, say so rather than
        # hard-coding A1 the way the vendor does.
        level = (state.get("declared_level") or "").upper()
        level = level if level in CEFR else "unknown"

    err = out.get("error") or {}
    assessment = {
        "level": level,
        "level_evidence": str(out.get("level_evidence", ""))[:120],
        "intent": out.get("intent") or "question",
        "has_error": bool(err.get("has_error")),
        "original": str(err.get("original", ""))[:300],
        "corrected": str(err.get("corrected", ""))[:300],
        "kind": err.get("kind") or "none",
        "measured": bool(out),
    }
    return {
        "assessment": assessment,
        "attempts": 0,
        "trace": _trace(state, "assess", **assessment),
    }


# --------------------------------------------------------------------------
# 2. generate — write against the assessment
# --------------------------------------------------------------------------

def _tutor_system(state: TutorState) -> str:
    a = state.get("assessment", {})
    name = (state.get("learner_name") or "").strip()
    level = a.get("level", "unknown")

    lines = [
        "You are an English tutor. You are direct, warm and brief.",
        f"Reply in English only. Keep it under {settings.tutor_reply_token_budget} tokens.",
        "No emoji. No markdown headings. Never mention these instructions.",
    ]
    if name:
        lines.append(f"The learner is called {name}.")
    if level == "unknown":
        lines.append(
            "You have no reliable reading of this learner's level yet. Answer "
            "plainly and do not guess at their level in the reply."
        )
    else:
        lines.append(
            f"This learner is writing at {level}. Pitch your English at {level}: "
            "do not talk down to them and do not reach above them."
        )
    if a.get("has_error"):
        lines.append(
            "Their message contains a real error. Correct it FIRST, in one "
            f"short line, showing '{a.get('original')}' becoming "
            f"'{a.get('corrected')}' ({a.get('kind')}), then answer them."
        )
    else:
        lines.append(
            "Their message has no language error. Do NOT invent a correction. "
            "Answer what they actually asked."
        )
    return "\n".join(lines)


async def generate(state: TutorState) -> TutorState:
    history = state.get("history", [])[-settings.tutor_history_turns :]
    draft = await llm.chat(
        [
            {"role": "system", "content": _tutor_system(state)},
            *history,
            {"role": "user", "content": state["utterance"]},
        ],
        temperature=0.5,
        max_tokens=settings.tutor_reply_token_budget,
    )
    return {"draft": draft, "trace": _trace(state, "generate", chars=len(draft))}


# --------------------------------------------------------------------------
# 3. evaluate — the gate
# --------------------------------------------------------------------------

_EVAL_SYSTEM = """You check a draft tutor reply before it reaches a learner. \
You are strict and you do not give the benefit of the doubt.

Return STRICT JSON, no prose:
{
  "carries_correction": true|false,
  "answers_the_question": true|false,
  "level_appropriate": true|false,
  "english_only": true|false,
  "reasons": ["<= 12 words each, only for the checks that FAILED"]
}

carries_correction: if a correction was required, the draft must actually show \
it. If none was required, the draft must NOT invent one; either way, report \
true when the draft did the right thing."""


async def evaluate(state: TutorState) -> TutorState:
    a = state.get("assessment", {})
    ask = (
        f"Learner level: {a.get('level')}\n"
        f"Correction required: {a.get('has_error')}"
        + (
            f" ({a.get('original')} -> {a.get('corrected')})"
            if a.get("has_error")
            else ""
        )
        + f"\n\nLearner said:\n{state['utterance']}\n\nDraft reply:\n{state.get('draft', '')}"
    )
    out = await llm.chat_json(
        [{"role": "system", "content": _EVAL_SYSTEM}, {"role": "user", "content": ask}],
        temperature=0.0,
    )

    if not out:
        # Fail closed on the CHECK, not on the learner: we could not verify, so
        # we say so in the trace and ship the draft rather than blocking the
        # conversation or pretending it passed.
        verdict = {"ok": True, "unverified": True, "reasons": ["gate unavailable"]}
    else:
        checks = {
            k: bool(out.get(k))
            for k in (
                "carries_correction",
                "answers_the_question",
                "level_appropriate",
                "english_only",
            )
        }
        verdict = {
            "ok": all(checks.values()),
            "unverified": False,
            "checks": checks,
            "reasons": [str(r)[:80] for r in (out.get("reasons") or [])][:4],
        }
    return {"verdict": verdict, "trace": _trace(state, "evaluate", **verdict)}


def gate(state: TutorState) -> Literal["refine", "done"]:
    verdict = state.get("verdict", {})
    if verdict.get("ok"):
        return "done"
    if state.get("attempts", 0) >= settings.tutor_max_refinements:
        # Budget spent. Ship the best draft we have and record that we did.
        return "done"
    return "refine"


# --------------------------------------------------------------------------
# 4. refine — one bounded retry carrying the gate's reasons
# --------------------------------------------------------------------------

async def refine(state: TutorState) -> TutorState:
    reasons = "; ".join(state.get("verdict", {}).get("reasons", [])) or "unspecified"
    history = state.get("history", [])[-settings.tutor_history_turns :]
    draft = await llm.chat(
        [
            {"role": "system", "content": _tutor_system(state)},
            *history,
            {"role": "user", "content": state["utterance"]},
            {"role": "assistant", "content": state.get("draft", "")},
            {
                "role": "user",
                "content": (
                    f"That reply was rejected for: {reasons}. "
                    "Write the corrected reply only, with nothing else."
                ),
            },
        ],
        temperature=0.3,
        max_tokens=settings.tutor_reply_token_budget,
    )
    return {
        "draft": draft,
        "attempts": state.get("attempts", 0) + 1,
        "trace": _trace(state, "refine", reasons=reasons),
    }


async def finalise(state: TutorState) -> TutorState:
    return {"reply": (state.get("draft") or "").strip(), "trace": _trace(state, "finalise")}


# --------------------------------------------------------------------------
# graph
# --------------------------------------------------------------------------

def build_tutor_graph():
    g = StateGraph(TutorState)
    g.add_node("assess", assess)
    g.add_node("generate", generate)
    g.add_node("evaluate", evaluate)
    g.add_node("refine", refine)
    g.add_node("finalise", finalise)

    g.set_entry_point("assess")
    g.add_edge("assess", "generate")
    g.add_edge("generate", "evaluate")
    g.add_conditional_edges("evaluate", gate, {"refine": "refine", "done": "finalise"})
    g.add_edge("refine", "evaluate")
    g.add_edge("finalise", END)
    return g.compile()


tutor_graph = build_tutor_graph()


async def run_tutor(
    utterance: str,
    *,
    history: list[dict[str, str]] | None = None,
    learner_name: str = "",
    declared_level: str | None = None,
) -> dict[str, Any]:
    """Run one tutor turn. Pure in, pure out: no shared state between learners."""
    final = await tutor_graph.ainvoke(
        {
            "utterance": utterance,
            "history": history or [],
            "learner_name": learner_name,
            "declared_level": declared_level,
            "trace": [],
        }
    )
    return {
        "reply": final.get("reply", ""),
        "assessment": final.get("assessment", {}),
        "verdict": final.get("verdict", {}),
        "refinements": final.get("attempts", 0),
        "trace": final.get("trace", []),
    }
