"""RFC-0206: one Reflex decide() for every owner turn (route + reply shape)."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any, Callable
from uuid import uuid4

from ..agent.planning import (
    CONVERSATION_CLASS,
    DIRECT_LOOKUP,
    DIRECT_REPLY,
    MANAGED_TASK,
    RequestRoute,
    classify_task,
    is_weather_query,
    lta_protected_folder_path,
    requests_agent_tools,
    route_request,
    simple_app_control,
    simple_file_control,
)
from .reflex import decide
from .surfaces import (
    PersonaIntentDecision,
    persona_intent_from_result,
    persona_intent_precheck,
    persona_intent_stay,
    privacy_for_tier,
)
from .types import Answer, DecisionResult, LatencyBreakdown, Question

log = logging.getLogger("jarvis.decision.owner_turn")

OWNER_TURN_DEADLINE_MS = 50.0
OWNER_TURN_DEADLINE_S = 0.05
ROUTE_CONFIDENCE_FLOOR = 0.75

REPLY_SHAPES = ("literal", "self_status", "social", "ack", "clarify", "handoff", "basic_qa")
REQUEST_ROUTES = (DIRECT_REPLY, DIRECT_LOOKUP, MANAGED_TASK)

OWNER_TURN_QUESTIONS: list[Question] = [
    Question(
        id="request_route",
        type="choice",
        prompt="Which parser should handle this user request?",
        choices=REQUEST_ROUTES,
        descriptions=(
            "Conversation: answer a greeting or knowledge question without tools",
            "Weather lookup: retrieve current weather or forecast",
            "Action: open an app, inspect or change files, browse, code, or execute a task",
        ),
    ),
    Question(
        id="reply_shape",
        type="choice",
        prompt="What shape should the front reply take?",
        choices=REPLY_SHAPES,
        descriptions=(
            "Owner asked for an exact word or quoted span; output that text only",
            "Owner asked about ANZU itself; answer from the live self snapshot",
            "Greeting or casual chat that the front lane can finish",
            "Acknowledge and continue; the worker lane must run",
            "Ask one short clarifying question; do not start the worker",
            "Hand off to the worker for a real task",
            "Answer a short general-knowledge question without current facts, personal data or tools",
        ),
    ),
]

# Closed literal patterns. Longer forms first so "say only the word X" wins.
_LITERAL_WORD = re.compile(
    r"(?i)^\s*(?:say only the word|say only|reply with only|just say)\s+([A-Za-z0-9-]{1,80})\s*[.!?]*$"
)
_LITERAL_QUOTED = re.compile(
    r'(?i)^\s*(?:respond|reply) with exactly\s+"([^"]{1,80})"\s*[.!?]*$'
)
_LITERAL_PHRASE = re.compile(r"(?i)^\s*just say\s+([A-Za-z0-9 -]{1,80})\s*$")
_VAGUE_PROMPT = re.compile(
    r"(?i)^(do it|fix it|handle it|you know|the thing|this|that|please|go|ok then)\s*[.!?]*$"
)
_TRIVIAL_CHAT = re.compile(
    r"(?i)\b("
    r"hi|hello|hey|yo|thanks|thank you|cheers|bye|goodbye|"
    r"good\s+(?:morning|afternoon|evening|night)|"
    r"how are you|how(?:'s| is) it going|what'?s up|"
    r"tell me a (?:quick )?hello"
    r")\b"
)
_NEEDS_STRONGER = re.compile(
    r"(?i)\b("
    r"refactor|security|hexstrike|vulnerability|cve-|forensic|"
    r"architecture|codebase|implement|deploy|migrate|pytest|"
    r"debug this|source code|pull request"
    r")\b"
)
_LIVE_FACT_HINT = re.compile(
    r"(?i)\b(weather|forecast|news|score|price|stock|latest|right now|currently|cve-)\b"
)
# Second-person / ANZU-referential only. Bare "model" / "context" / "what are you doing"
# must never fire — those are domain questions, not live self-status.
_SELF_STATUS = re.compile(
    r"(?i)(?:"
    r"\bwho are you\b|"
    r"\bwhat are you(?:(?:[^\S\r\n]*[?.!])?$| (?:called|named|running|using|loaded)\b)|"
    r"\b(?:what|which) profile(?: is loaded)?\b|"
    r"\bloaded profile\b|"
    r"\b(?:what|which) model(?: is loaded| are you(?: running| using)?| is running| alias)\b|"
    r"\bmodel alias\b|"
    r"\bwhat(?:'s| is) loaded\b|"
    r"\byour (?:name|persona|setup|settings|config|model)\b|"
    r"\byour context (?:size|window|length)\b|"
    r"\b(?:what(?:'s| is)|how (?:big|large) is) (?:your )?context (?:size|window)\b|"
    r"\bactive persona\b|"
    r"\bdecision tier\b|"
    r"\bfront lane\b|"
    r"\bvoice profile\b|"
    r"\bis (?:laya|jev) (?:installed|warm|enabled|connected|ready)\b|"
    r"\blaya (?:installed|warm|enabled)\b|"
    r"\bis (?:the )?(?:knowledge )?vault bound\b|"
    r"\bis your vault bound\b|"
    r"\babout (?:yourself|anzu)\b|"
    r"\banzu superassistant\b|"
    r"\bwhat(?:'s| is) your (?:shell|verbosity|personality)\b"
    r")"
)

# Narrow domain veto from the first review — not an allow-list. A confident
# provider self_status stands unless the utterance is one of these misroutes.
_SELF_STATUS_VETO = re.compile(
    r"(?i)("
    r"what model of car|"
    r"which model is best|"
    r"what are you doing|"
    r"is the vault locked|"
    r"your context on"
    r")"
)


@dataclass(frozen=True)
class OwnerTurnDecision:
    """Typed owner-turn routing + front-lane shape (RFC-0206)."""

    route: RequestRoute
    reply_shape: str
    front_action: str
    literal_text: str = ""
    reflex: DecisionResult | None = None
    snapshot_covers: bool = False
    meta: dict[str, Any] = field(default_factory=dict)
    # RFC-0218 S1: persona_intent_switch result for this turn (stay or switch).
    persona_intent: PersonaIntentDecision | None = None


def extract_literal_candidate(user_message: str) -> str:
    """Closed patterns on the raw utterance — run before compact_state."""
    text = (user_message or "").strip()
    quoted = _LITERAL_QUOTED.search(text)
    if quoted:
        return quoted.group(1)
    word = _LITERAL_WORD.search(text)
    if word:
        return word.group(1)
    phrase = _LITERAL_PHRASE.fullmatch(text)
    if phrase and not re.search(r"(?i)\b(?:then|and)\b", phrase.group(1)):
        return phrase.group(1).strip()
    return ""


def is_explicit_action(user_message: str) -> bool:
    return bool(
        requests_agent_tools(user_message)
        or simple_app_control(user_message)
        or simple_file_control(user_message)
        or lta_protected_folder_path(user_message)
    )


def is_quick_knowledge_question(text: str, *, route_kind: str) -> bool:
    """Small stable explanations can finish on the front; other requests retain the worker."""
    if route_kind != DIRECT_REPLY or len(text) > 320:
        return False
    if _LIVE_FACT_HINT.search(text) or _NEEDS_STRONGER.search(text) or is_explicit_action(text):
        return False
    if re.search(r"\b(my|our|your|i|me|you|we|told|earlier|remember|previous|today|recent|recommend|best|buy|should|medical|medicine|dose|"
                 r"symptom|treatment|diagnos\w*|pain|injur\w*|pregnan\w*|allerg\w*|drug|"
                 r"legal|law|tax|invest\w*|financial|emergency|poison|safe|detailed|"
                 r"step.by.step|comprehensive)\b", text, re.I):
        return False
    return bool(re.match(r"(what (?:is|are)|what's|why (?:is|are|does)|how (?:does|do|is)|"
                         r"wat (?:is|zijn)|hoe werkt|waarom)\b", text.lstrip(), re.I))


def infer_rules_reply_shape(
    user_message: str,
    *,
    baseline_route: str = "",
    literal_candidate: str = "",
) -> str:
    """Deterministic reply_shape used by the rules adapter and as the floor fallback."""
    text = (user_message or "").strip()
    if not text:
        return "ack"
    literal = (literal_candidate or "").strip() or extract_literal_candidate(text)
    if literal:
        return "literal"
    lowered = text.lower().strip()
    if is_explicit_action(text):
        return "handoff"
    if _VAGUE_PROMPT.match(lowered):
        return "clarify"
    if is_weather_query(text) or _LIVE_FACT_HINT.search(lowered):
        return "ack"
    if is_self_status_question(text) and not is_self_status_domain_misroute(text):
        return "self_status"
    kind = (baseline_route or "").strip() or route_request(text).kind
    if kind == MANAGED_TASK:
        return "handoff" if _NEEDS_STRONGER.search(lowered) else "ack"
    if kind == DIRECT_LOOKUP:
        return "ack"
    if _TRIVIAL_CHAT.search(lowered):
        return "social"
    if is_quick_knowledge_question(text, route_kind=kind):
        return "basic_qa"
    return "ack"


def is_self_status_question(user_message: str) -> bool:
    """Rules-adapter hint for ANZU-referential phrasing. Not a provider floor."""
    text = (user_message or "").strip()
    if not text:
        return False
    return bool(_SELF_STATUS.search(text))


def is_self_status_domain_misroute(user_message: str) -> bool:
    """True for the domain phrasings that must never become snapshot-only answers."""
    text = (user_message or "").strip()
    if not text:
        return False
    return bool(_SELF_STATUS_VETO.search(text))


def front_action_for_shape(
    reply_shape: str,
    *,
    snapshot_covers: bool = False,
) -> str:
    """Map reply_shape onto the existing FRONT_ACTIONS set. No sixth action."""
    if reply_shape == "literal":
        return "final_basic"
    if reply_shape == "self_status":
        return "final_basic" if snapshot_covers else "ack_continue"
    if reply_shape in {"social", "basic_qa"}:
        return "final_basic"
    if reply_shape == "clarify":
        return "ask_clarification"
    if reply_shape == "handoff":
        return "handoff_notice"
    if reply_shape == "ack":
        return "ack_continue"
    return "ack_continue"


def _resolved_tier(decision_tier: str, settings: Any | None) -> str:
    raw = str(decision_tier or "").strip().lower()
    if not raw and settings is not None:
        raw = str(getattr(getattr(settings, "decision", None), "tier", "") or "").strip().lower()
    if raw not in {"local", "jev_optional", "jev_plus"}:
        return "local"
    return raw


def _answer_choice(result: DecisionResult, question_id: str) -> Answer | None:
    answer = result.answers.get(question_id)
    if answer is None or answer.type != "choice":
        return None
    return answer


def _snapshot_covers(user_message: str) -> bool:
    """Coverage from the snapshot schema only — no load_settings / secret / lease I/O."""
    try:
        from ..agent.self_knowledge import snapshot_covers_question

        return snapshot_covers_question(user_message)
    except Exception:
        return False


def _apply_floors(
    *,
    user_message: str,
    baseline: RequestRoute,
    literal: str,
    result: DecisionResult,
) -> OwnerTurnDecision:
    route_answer = _answer_choice(result, "request_route")
    shape_answer = _answer_choice(result, "reply_shape")
    rules_shape = infer_rules_reply_shape(
        user_message,
        baseline_route=baseline.kind,
        literal_candidate=literal,
    )

    if (
        result.fallback_used
        or route_answer is None
        or (route_answer.confidence or 0) < ROUTE_CONFIDENCE_FLOOR
        or route_answer.value not in REQUEST_ROUTES
    ):
        route_kind = baseline.kind
    else:
        route_kind = str(route_answer.value)

    if (
        result.fallback_used
        or shape_answer is None
        or shape_answer.value not in REPLY_SHAPES
        or (shape_answer.confidence or 0) < ROUTE_CONFIDENCE_FLOOR
    ):
        reply_shape = rules_shape
    else:
        reply_shape = str(shape_answer.value)

    if is_explicit_action(user_message) and not literal:
        route_kind = MANAGED_TASK
        reply_shape = "handoff"
    if is_weather_query(user_message):
        route_kind = DIRECT_LOOKUP
        if reply_shape in {"social", "literal", "self_status", "basic_qa"}:
            reply_shape = "ack"
    if literal:
        reply_shape = "literal"
    if reply_shape == "self_status" and is_self_status_domain_misroute(user_message):
        reply_shape = rules_shape if rules_shape != "self_status" else "ack"
    if reply_shape == "basic_qa" and not is_quick_knowledge_question(user_message, route_kind=route_kind):
        reply_shape = "ack"

    if route_kind == DIRECT_LOOKUP:
        task_class = CONVERSATION_CLASS
    elif route_kind == DIRECT_REPLY:
        task_class = CONVERSATION_CLASS if baseline.kind != MANAGED_TASK else baseline.task_class
        if baseline.kind == MANAGED_TASK and not is_explicit_action(user_message):
            # Confidence-accepted direct_reply may stand; the action floor already ran.
            task_class = CONVERSATION_CLASS
    else:
        route_kind = MANAGED_TASK
        task_class = classify_task(user_message) if baseline.kind != MANAGED_TASK else baseline.task_class
        if not task_class:
            task_class = classify_task(user_message)

    covers = False
    if reply_shape == "self_status":
        covers = _snapshot_covers(user_message)
    action = front_action_for_shape(reply_shape, snapshot_covers=covers)
    return OwnerTurnDecision(
        route=RequestRoute(route_kind, task_class),
        reply_shape=reply_shape,
        front_action=action,
        literal_text=literal,
        reflex=result,
        snapshot_covers=covers,
        meta={"rules_shape": rules_shape},
    )


def _deadline_rules_result(
    *,
    user_message: str,
    baseline: RequestRoute,
    literal: str,
    decision_tier: str,
    reason: str,
    spent_ms: float,
    request_id: str,
) -> DecisionResult:
    from .adapters import rules

    state = {
        "user_message": user_message,
        "baseline_route": baseline.kind,
        "literal_candidate": literal,
        "decision_tier": decision_tier,
    }
    base = rules.decide(
        state=state,
        questions=OWNER_TURN_QUESTIONS,
        decision_class="request_routing",
        deadline_ms=OWNER_TURN_DEADLINE_MS,
    )
    result = DecisionResult(
        answers=base.answers,
        source="deadline_fallback",
        decision_class="request_routing",
        provider="rules",
        provider_version=base.provider_version,
        model=base.model,
        fallback_used=True,
        fallback_reason=reason,
        fallback_source="rules",
        latency=LatencyBreakdown(total_ms=spent_ms, inference_ms=base.latency.inference_ms),
        hard_rule=base.hard_rule,
        request_id=request_id,
        meta={"deadline_fallback": True, "owner_turn": True},
    )
    from . import audit, metrics

    metrics.record(result)
    audit.record_event("reflex_deadline_fallback", result.as_dict())
    return result


def _decide_sync(
    user_message: str,
    baseline: RequestRoute,
    decision_tier: str,
    settings: Any | None,
    inference_state: Any | None,
    request_id: str,
    persona: "PersonaTurnContext",
    clock: Callable[[], float] = time.perf_counter,
) -> OwnerTurnDecision:
    """One ``decide()`` per turn. ``persona`` is already resolved by
    :func:`resolve_persona_context`; nothing here reads config or disk."""
    literal = extract_literal_candidate(user_message)
    tier = _resolved_tier(decision_tier, settings)
    state = {
        "_owner_turn_request_id": request_id,
        "user_message": user_message,
        "baseline_route": baseline.kind,
        "literal_candidate": literal,
        "decision_tier": tier,
    }
    questions = list(OWNER_TURN_QUESTIONS)
    precheck = None
    if persona.unavailable_reason:
        intent: PersonaIntentDecision | None = PersonaIntentDecision(
            "", "", persona.unavailable_reason, "rules", 1.0
        )
    else:
        intent = None
        precheck = persona_intent_precheck(user_message, current_persona=persona.current or "", locked=bool(persona.locked))
        if precheck.question is not None:
            questions.append(precheck.question)
            state["current_persona"] = precheck.current
            state["pinned"] = bool(persona.pinned)
    from ..engine_mode import engine_mode_scope
    with engine_mode_scope(settings):
        result = decide(
            state,
            questions,
            "request_routing",
            OWNER_TURN_DEADLINE_MS,
            privacy_for_tier(tier),
            clock=clock,
        )
    turn = _apply_floors(
        user_message=user_message,
        baseline=baseline,
        literal=literal,
        result=result,
    )
    if intent is None:
        intent = persona_intent_from_result(precheck, result, floor=persona.floor)
    return replace(turn, persona_intent=intent)


SETTINGS_UNAVAILABLE = "settings_unavailable"


@dataclass(frozen=True)
class PersonaTurnContext:
    """Persona state for RFC-0218. Caller may preset ``current``/``locked``;
    :func:`resolve_persona_context` fills the rest before the deadline window."""

    current: str | None = None
    locked: bool | None = None
    pinned: bool = False
    floor: float | None = None
    unavailable_reason: str = ""


def resolve_persona_context(
    persona: PersonaTurnContext | None,
    settings: Any | None,
) -> PersonaTurnContext:
    """Resolve persona state from the caller's settings *before* the 50 ms window.

    The decision lane never calls ``load_settings()``: every owner-turn caller
    already holds its settings object. Without one the persona cannot be
    resolved; that is logged as a warning and surfaces on the turn as
    ``persona_intent.reason == "settings_unavailable"`` — never a silent default.
    """
    ctx = persona or PersonaTurnContext()
    if settings is None:
        log.warning("persona context: no settings supplied; persona_intent_switch not evaluated")
        return replace(ctx, unavailable_reason=SETTINGS_UNAVAILABLE)
    store = settings.named_personas
    return replace(
        ctx,
        current=(ctx.current if ctx.current is not None else store.active_id or "").strip().lower(),
        locked=bool(ctx.locked if ctx.locked is not None else store.auto_switch_locked),
        floor=float(settings.decision.persona_intent_confidence_floor),
    )


def _with_deadline_persona(turn: OwnerTurnDecision, persona: PersonaTurnContext) -> OwnerTurnDecision:
    if persona.unavailable_reason:
        intent = PersonaIntentDecision("", "", persona.unavailable_reason, "rules", 1.0)
    else:
        intent = persona_intent_stay(
            persona.current or "", reason="deadline_fallback", source="deadline_fallback", confidence=0.0
        )
    return replace(turn, persona_intent=intent)


def rules_front_action(user_message: str, *, baseline: RequestRoute | None = None) -> str:
    """Rules-only front action for callers that do not yet hold an OwnerTurnDecision."""
    text = (user_message or "").strip()
    if not text:
        return "silent_skip"
    resolved = baseline or route_request(text)
    literal = extract_literal_candidate(text)
    shape = infer_rules_reply_shape(
        text,
        baseline_route=resolved.kind,
        literal_candidate=literal,
    )
    covers = False
    return front_action_for_shape(shape, snapshot_covers=covers)


async def decide_owner_turn(
    user_message: str,
    *,
    baseline: RequestRoute | None = None,
    decision_tier: str = "",
    settings: Any | None = None,
    inference_state: Any | None = None,
    persona: PersonaTurnContext | None = None,
    clock: Callable[[], float] | None = None,
) -> OwnerTurnDecision:
    """Mandatory System-One entry for owner chat and agent-loop intake.

    Always calls ``decide()`` with a 50 ms wall-clock cap. A timeout becomes an
    audited ``deadline_fallback`` to the rules classifier — never a skipped call.

    RFC-0218 S1: the same single ``decide()`` answers ``persona_intent_switch`` on
    ``OwnerTurnDecision.persona_intent`` (deadline fallback = stay); S2 consumes it.

    ``clock`` injects the time source the 50 ms budget is measured on. Default
    (``None``) is the wall clock with a hard ``wait_for`` cancel. With an injected
    clock the same 50 ms budget is enforced on that clock instead (inside Reflex
    and after the worker), which makes deadline behaviour deterministic in tests.
    """
    text = user_message or ""
    resolved_baseline = baseline or route_request(text)
    # Persona state resolves here, outside the deadline window (#637 review).
    persona_ctx = resolve_persona_context(persona, settings)
    now = clock or time.perf_counter
    started = now()
    request_id = uuid4().hex
    try:
        worker = asyncio.to_thread(
            _decide_sync,
            text,
            resolved_baseline,
            decision_tier,
            settings,
            inference_state,
            request_id,
            persona_ctx,
            now,
        )
        if clock is None:
            return await asyncio.wait_for(worker, timeout=OWNER_TURN_DEADLINE_S)
        turn = await worker
        if (now() - started) * 1000.0 > OWNER_TURN_DEADLINE_MS:
            raise TimeoutError
        return turn
    except TimeoutError:
        spent = (now() - started) * 1000.0
        log.info("Owner-turn reflex exceeded 50 ms; using rules deadline fallback")
        literal = extract_literal_candidate(text)
        tier = _resolved_tier(decision_tier, settings)
        result = _deadline_rules_result(
            user_message=text,
            baseline=resolved_baseline,
            literal=literal,
            decision_tier=tier,
            reason="outer wait_for exceeded 50 ms",
            spent_ms=spent,
            request_id=request_id,
        )
        return _with_deadline_persona(
            _apply_floors(
                user_message=text,
                baseline=resolved_baseline,
                literal=literal,
                result=result,
            ),
            persona_ctx,
        )
    except Exception:
        spent = (now() - started) * 1000.0
        log.warning("Owner-turn reflex unavailable; using rules deadline fallback", exc_info=True)
        literal = extract_literal_candidate(text)
        tier = _resolved_tier(decision_tier, settings)
        result = _deadline_rules_result(
            user_message=text,
            baseline=resolved_baseline,
            literal=literal,
            decision_tier=tier,
            reason="owner-turn provider error",
            spent_ms=spent,
            request_id=request_id,
        )
        return _with_deadline_persona(
            _apply_floors(
                user_message=text,
                baseline=resolved_baseline,
                literal=literal,
                result=result,
            ),
            persona_ctx,
        )
