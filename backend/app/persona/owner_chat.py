from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from collections import defaultdict
from typing import TYPE_CHECKING, Any, AsyncIterator, Literal, TypedDict
import time

from ..config import load_settings
from ..inference.idle_unload import IDLE_UNLOAD
from ..inference.manager import MANAGER
from ..inference.profiles import resolve_profile
from ..providers.base import ChatMessage
from ..providers.completion_text import empty_generation_error
from .chat_delivery import (
    OWNER_CHAT_CHANNEL,
    clear_stream_speak_state,
    mark_stream_spoken,
    maybe_enqueue_streaming_social_tts,
    pending_chat_tts_text,
    publish_owner_text,
    stream_speak_offset,
    stream_spoken_prefix,
)
from .weather import weather_system_message
from ..events import BUS
from ..tts.persona_speech import schedule_persona_switch_announcement, speech_lane_for_model
from ..agent.front_responder import (
    QueueSentenceWatch,
    TwoLaneTiming,
    ack_is_held,
    front_worker_should_overlap,
    generate_front_reply,
    is_safe_front_speech,
    last_front_timing,
    note_front_audio,
    record_front_timing,
    live_text_update,
    resolve_front_model_id,
    run_two_lane_chat,
    should_prefetch_turn_retrieval,
    spawn_context_expand_keep_busy,
    terminal_front_completes_turn,
    wait_for_late_ack,
)
from ..agent.planning import requests_agent_tools, route_request
from ..agent.segmented_input import condense_segments
from .inference_context import ensure_context_for_messages, model_lane_event_payload
from ..agent.background_verify import schedule_background_verification
from .slow_turn_feedback import SlowTurnNudger

if TYPE_CHECKING:
    from ..agent.turn_working_set import TurnWorkingSet

OWNER_CHAT_SYSTEM = """You are Jarvis speaking with the owner in plain conversation.
Reply immediately, naturally, and briefly in a British-inspired operations-assistant register.
Put the useful answer in the first sentence, ideally no more than twelve words.
Default to one to three short sentences and conversational contractions.
An occasional original dry observation is welcome when the situation is low-stakes. Never force a joke, repeat a stock acknowledgement, quote a franchise, or imitate a named character.
When the topic involves danger, distress, failure, privacy, money, or destructive action, drop the wit and be direct.
This is dialogue only: do not produce task plans, status dumps, RFC lists, or setup wizard steps unless the owner explicitly asks.
Do not call tools or describe tool execution.
Never write a program, script, or file to answer a spoken factual question such as the weather.
If a live briefing is attached, use those facts and do not invent numbers.
Use internal reasoning when useful, but provide only the concise answer rather than hidden reasoning."""

OWNER_CHAT_MAX_TOKENS = 512

log = logging.getLogger(__name__)

# RFC-0218 S2: reasons that move the active persona. Stays never reach the stream.
PERSONA_SWITCH_REASONS = frozenset({"intent", "explicit_name"})


# Owner-chat stream event: the backend changed the active persona this turn.
# Functional form because ``from`` is a Python keyword.
PersonaSwitchedEvent = TypedDict(
    "PersonaSwitchedEvent",
    {
        "type": Literal["persona_switched"],
        "conversation_id": str,
        "from": str,
        "to": str,
        "reason": Literal["intent", "explicit_name"],
        "decision_source": str,
        "confidence": float,
    },
)


class PersonaSwitchFailedEvent(TypedDict):
    """Owner-chat stream event: a switch was decided but the persona could not bind."""

    type: Literal["persona_switch_failed"]
    conversation_id: str
    to: str
    error: str
    detail: str


def apply_persona_switch(intent: Any, conversation_id: str) -> dict[str, Any] | None:
    """Activate the decided persona through the one activation path.

    Returns the stream event to emit, or None when the turn stays. A bind failure
    (voice pack missing) keeps the previous persona and is reported, not hidden.
    """
    if intent is None or not intent.switch or intent.reason not in PERSONA_SWITCH_REASONS:
        return None
    from .named_persona import NamedPersonaBindError, apply_main_persona

    try:
        apply_main_persona(intent.to)
    except NamedPersonaBindError as exc:
        log.warning(
            "persona_intent_switch: could not activate %s (%s): %s", intent.to, exc.code, exc.detail
        )
        failed: PersonaSwitchFailedEvent = {
            "type": "persona_switch_failed",
            "conversation_id": conversation_id,
            "to": intent.to,
            "error": exc.code,
            "detail": exc.detail,
        }
        return dict(failed)
    switched: PersonaSwitchedEvent = {
        "type": "persona_switched",
        "conversation_id": conversation_id,
        "from": intent.current,
        "to": intent.to,
        "reason": intent.reason,
        "decision_source": intent.decision_source,
        "confidence": float(intent.confidence),
    }
    return dict(switched)


def owner_chat_max_tokens(profile: Any | None = None) -> int:
    """Keep direct dialogue bounded; this path deliberately disables extended reasoning."""
    del profile
    return OWNER_CHAT_MAX_TOKENS

_conversations: dict[str, list[ChatMessage]] = defaultdict(list)


def reset_owner_conversations() -> None:
    _conversations.clear()


def get_conversation(conversation_id: str) -> list[ChatMessage]:
    return list(_conversations.get(conversation_id, []))


def append_owner_assistant_message(conversation_id: str | None, content: str) -> None:
    cid = (conversation_id or "").strip()
    cleaned = (content or "").strip()
    if not cid or not cleaned:
        return
    _conversations.setdefault(cid, [])
    _conversations[cid].append(ChatMessage(role="assistant", content=cleaned))


async def hydrate_conversation(conversation_id: str) -> list[ChatMessage]:
    from ..projects.portal_store import load_owner_conversation

    loaded = await load_owner_conversation(conversation_id)
    if loaded:
        _conversations[conversation_id] = list(loaded)
    return list(_conversations.get(conversation_id, []))


def conversation_ids() -> list[str]:
    return list(_conversations.keys())


def _estimate_history_char_budget(context_limit: int) -> int:
    """Reserve headroom for persona, owner system prompt, and model output."""
    tokens_for_history = max(256, int(context_limit) - 4096)
    return max(512, tokens_for_history * 4)


def _truncate_turns_for_budget(messages: list[ChatMessage], char_budget: int) -> list[ChatMessage]:
    if char_budget <= 0 or not messages:
        return list(messages)
    kept: list[ChatMessage] = []
    used = 0
    for message in reversed(messages):
        text = (message.content or "").strip()
        size = len(text) + 32
        if kept and used + size > char_budget:
            break
        kept.append(message)
        used += size
    if not kept and messages:
        last = messages[-1]
        snippet = (last.content or "")[: max(64, char_budget)]
        kept = [ChatMessage(role=last.role, content=snippet)]
    return list(reversed(kept))


def rebind_owner_conversations_after_hotswap(
    context_limit: int,
    *,
    previous_context_limit: int | None = None,
) -> None:
    """Keep owner-chat threads across model hotswap; drop oldest turns if context shrinks."""
    limit = int(context_limit or 0)
    if limit <= 0:
        return
    budget = _estimate_history_char_budget(limit)
    if previous_context_limit and int(previous_context_limit) > limit:
        for cid in list(_conversations.keys()):
            _conversations[cid] = _truncate_turns_for_budget(_conversations[cid], budget)
        return
    for cid, history in list(_conversations.items()):
        if _history_char_size(history) > budget:
            _conversations[cid] = _truncate_turns_for_budget(history, budget)


def _history_char_size(messages: list[ChatMessage]) -> int:
    return sum(len((message.content or "")) + 32 for message in messages)


def _ensure_conversation(conversation_id: str | None) -> str:
    cid = (conversation_id or "").strip() or str(uuid.uuid4())
    _conversations.setdefault(cid, [])
    return cid


async def compose_owner_turn_messages(
    conversation_id: str,
    user_text: str,
    briefing: str | None = None,
) -> tuple[list[ChatMessage], "TurnWorkingSet"]:
    """Build the owner-chat inference prompt via RFC-0107 turn working set (no skip-if-empty)."""
    from ..agent.turn_working_set import TurnWorkingSet, apply_working_set_to_system, compose_turn_working_set

    history = list(_conversations.get(conversation_id, []))
    prompt = (user_text or "").strip()
    # Same composer as the agent loop: vault provenance, empty-miss surface, installable search.
    # needs_tools=False keeps dialogue from advertising executable tool schemas; installable
    # offers and vault hits still enter the system prefix via compose_turn_working_set.
    turn_ws = await compose_turn_working_set(
        prompt,
        task_class="conversation",
        agent_id="owner",
        recent_messages=history,
        needs_tools=False,
        include_vault=True,
        include_memory=True,
    )
    system = apply_working_set_to_system(OWNER_CHAT_SYSTEM, turn_ws)
    messages: list[ChatMessage] = [ChatMessage(role="system", content=system)]
    if briefing:
        messages.append(ChatMessage(role="system", content=briefing))
    messages.extend(turn_ws.recent_turns)
    messages.append(ChatMessage(role="user", content=prompt))
    return messages, turn_ws


async def _owner_messages(
    conversation_id: str,
    user_text: str,
    briefing: str | None = None,
) -> list[ChatMessage]:
    messages, _working = await compose_owner_turn_messages(conversation_id, user_text, briefing)
    return messages


async def _overlap_owner_worker(
    *,
    cancel: asyncio.Event,
    queue: asyncio.Queue,
    errors: list[BaseException],
    settings: Any,
    profile: Any,
    conversation_id: str,
    cleaned: str,
    hydrate_task: asyncio.Task,
    weather_task: asyncio.Task,
    retrieval_task: asyncio.Task | None = None,
) -> None:
    """Load and stream the worker while the front reply is still in flight.

    Tokens land in ``queue``. Speech stays gated until the front line is spoken.
    ``cancel`` is set when the front reply ends the turn, so this task must not
    be what a terminal greeting uses — callers only spawn it for handoff heuristics.
    Retrieval, when scheduled, is the turn-start task — this path does not compose again.
    """
    try:
        briefing = await weather_task
        if cancel.is_set():
            return
        if not MANAGER.provider or not MANAGER.state.loaded:
            await MANAGER.load(settings, profile.name)
        if cancel.is_set():
            return
        if retrieval_task is not None:
            built = await retrieval_task
            if cancel.is_set() or not built:
                return
            worker_messages, _working = built
            if briefing:
                worker_messages = list(worker_messages)
                worker_messages.insert(1, ChatMessage(role="system", content=briefing))
        else:
            await hydrate_task
            if cancel.is_set():
                return
            worker_messages = await _owner_messages(conversation_id, cleaned, briefing)
        if cancel.is_set():
            return
        await ensure_context_for_messages(
            worker_messages,
            settings=settings,
            profile_name=profile.name,
        )
        if cancel.is_set():
            return
        active = resolve_profile(settings.inference.profile)
        async for delta in MANAGER.chat_stream(
            worker_messages,
            temperature=active.temperature,
            top_p=active.top_p,
            top_k=active.top_k,
            max_tokens=owner_chat_max_tokens(active),
            thinking=False,
        ):
            if cancel.is_set():
                break
            await queue.put(delta)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        errors.append(exc)
    finally:
        await queue.put(None)


async def stream_owner_chat(
    user_text: str,
    *,
    conversation_id: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Stream a conversational owner reply without agent-loop approval gates."""
    cleaned = (user_text or "").strip()
    if not cleaned:
        yield {"type": "error", "detail": "Message is empty"}
        return
    IDLE_UNLOAD.touch()  # a user turn: resets idle clocks and lifts Unload's hold before any load

    cid = _ensure_conversation(conversation_id)
    yield {"type": "start", "conversation_id": cid}

    from ..engine_mode import model_enabled, reflex_only_reply
    engine_settings = load_settings()
    if not model_enabled(engine_settings):
        reply, source = await reflex_only_reply(cleaned, engine_settings)
        _conversations[cid] = list(await hydrate_conversation(cid)) + [
            ChatMessage(role="user", content=cleaned), ChatMessage(role="assistant", content=reply),
        ]
        from ..projects.portal_store import save_owner_conversation
        await save_owner_conversation(cid, _conversations[cid], title=cleaned[:120])
        delivery = await publish_owner_text(reply, source="owner_chat", user_prompt=cleaned, lane="front")
        yield {"type": "delta", "text": reply}
        yield {"type": "done", "conversation_id": cid, "text": reply, "reply": reply,
               "engine_mode": "reflex_only", "decision_source": source, "tts_id": delivery.get("tts_id")}
        return

    from ..agent.planning import simple_app_control, simple_file_control

    # Delegate only when the owner clearly asked for tools / app / file control.
    # Research and other managed chat still stream here so RFC-0128 background
    # verify can run after the spoken answer (not a silent harness handoff).
    if requests_agent_tools(cleaned) or simple_app_control(cleaned) or simple_file_control(cleaned):
        from ..agent.loop import AGENT

        try:
            task = await AGENT.create_task(cleaned)
        except Exception as exc:
            yield {"type": "error", "detail": f"Could not start tool run: {exc}"[:500]}
            return
        # One ack only: the agent loop's front lane owns ack_continue / handoff
        # speech. This shell path must not speak a second harness line.
        _conversations.setdefault(cid, [])
        _conversations[cid].append(ChatMessage(role="user", content=cleaned))
        yield {
            "type": "task_delegated",
            "conversation_id": cid,
            "task_id": task.id,
            "reply": "",
        }
        yield {"type": "done", "conversation_id": cid, "reply": "", "ack": "loop"}
        return

    from ..agent.context_policy import profile_cap
    from ..agent.intake import plan_owner_intake

    intake = await asyncio.to_thread(
        plan_owner_intake,
        cleaned,
        context_tokens=profile_cap(resolve_profile(load_settings().inference.profile)),
    )
    if intake.strategy != "direct":
        await BUS.publish_ephemeral(
            OWNER_CHAT_CHANNEL,
            "stage",
            "Long message intake",
            json.dumps(intake.as_dict()),
            stage="owner_chat",
        )
    if intake.strategy == "sequential":
        from ..agent.loop import AGENT
        try:
            task = await AGENT.create_task(cleaned)
        except Exception as exc:
            yield {"type": "error", "detail": f"Could not start the long-message run: {exc}"[:500]}
            return
        _conversations.setdefault(cid, [])
        _conversations[cid].append(ChatMessage(role="user", content=cleaned[:2000]))
        yield {
            "type": "task_delegated",
            "conversation_id": cid,
            "task_id": task.id,
            "intake": intake.as_dict(),
            "reply": "",
        }
        yield {"type": "done", "conversation_id": cid, "reply": "", "ack": "loop"}
        return
    worker_text = cleaned

    from .session_personality import maybe_switch_from_owner_message

    switched = maybe_switch_from_owner_message(cleaned)
    if switched:
        yield {
            "type": "session_mode",
            "conversation_id": cid,
            "mode": switched.as_dict(),
        }

    settings = load_settings()
    profile = resolve_profile(settings.inference.profile)
    turn_started = time.perf_counter()
    from ..agent.request_routing import evaluate_request_route

    turn = await evaluate_request_route(
        cleaned,
        route_request(cleaned),
        settings=settings,
        decision_tier=str(getattr(settings.decision, "tier", "") or "local"),
    )
    # RFC-0218 S2: activate before any speech so every line this turn (switch
    # line, front ack, worker reply) resolves to the new persona's voice. The
    # switch line is fire-and-forget; the turn continues without confirmation.
    persona_event = apply_persona_switch(turn.persona_intent, cid)
    if persona_event is not None:
        yield persona_event
        if persona_event["type"] == "persona_switched":
            schedule_persona_switch_announcement(persona_event["to"])
    stream_key = f"owner:{cid}"
    clear_stream_speak_state(stream_key)
    early_tts_ids: list[str] = []
    front_spoken_early = False
    front_text_emitted = False

    # Front-first: do not await weather HTTP or DB hydrate before first text/TTS.
    # Retrieval starts beside the front lane and is cancelled on terminal turns.
    history = list(_conversations.get(cid, []))
    hydrate_task = asyncio.create_task(hydrate_conversation(cid))
    weather_task = asyncio.create_task(weather_system_message(cleaned))
    overlap_cancel = asyncio.Event()
    overlap_queue: asyncio.Queue = asyncio.Queue()
    overlap_errors: list[BaseException] = []
    overlap_task: asyncio.Task | None = None
    retrieval_task: asyncio.Task | None = None
    sentence_watch: QueueSentenceWatch | None = None
    worker_speech_gate = asyncio.Event()
    from ..memory.obsidian_vault import vault_ask_requires_working_set

    if should_prefetch_turn_retrieval(
        cleaned,
        vault_required=vault_ask_requires_working_set(cleaned),
        action=turn.front_action,
        decision=turn,
    ):

        async def _prefetch_owner_working_set():
            await hydrate_task
            if overlap_cancel.is_set():
                return None
            return await compose_owner_turn_messages(cid, cleaned, None)

        retrieval_task = asyncio.create_task(_prefetch_owner_working_set())

    def _arm_worker_overlap() -> None:
        nonlocal overlap_task, sentence_watch
        if overlap_task is not None:
            return
        overlap_task = asyncio.create_task(
            _overlap_owner_worker(
                cancel=overlap_cancel,
                queue=overlap_queue,
                errors=overlap_errors,
                settings=settings,
                profile=profile,
                conversation_id=cid,
                cleaned=cleaned,
                hydrate_task=hydrate_task,
                weather_task=weather_task,
                retrieval_task=retrieval_task,
            )
        )
        sentence_watch = QueueSentenceWatch(overlap_queue)
        sentence_watch.start()

    if front_worker_should_overlap(
        settings,
        cleaned,
        strategy=intake.strategy,
        action=turn.front_action,
        decision=turn,
    ):
        _arm_worker_overlap()

    prefetched_front = await generate_front_reply(
        cleaned,
        history=history,
        settings=settings,
        turn_decision=turn,
        turn_started=turn_started,
    )
    front_safe = bool(
        prefetched_front.text
        and prefetched_front.action != "silent_skip"
        and is_safe_front_speech(prefetched_front.action, prefetched_front.text)
    )
    ack_suppressed = False
    emit_front_now = False
    if front_safe and terminal_front_completes_turn(prefetched_front.action):
        # final_basic / ask_clarification stay immediate — no hold.
        emit_front_now = True
    elif front_safe and ack_is_held(prefetched_front.action):
        if intake.strategy == "direct":
            _arm_worker_overlap()
        ready = sentence_watch.ready if sentence_watch is not None else asyncio.Event()
        if await wait_for_late_ack(
            prefetched_front.action,
            turn_started=turn_started,
            worker_ready=ready,
        ):
            emit_front_now = True
        else:
            # Worker sentence beat the hold: do not show or speak the ack.
            ack_suppressed = True
            front_text_emitted = True
            worker_speech_gate.set()
    elif front_safe:
        emit_front_now = True

    if emit_front_now:
        # Emit ONLY validated sanitized text — never raw model chunks / JSON envelopes.
        safe_text = (prefetched_front.text or "").strip()
        chunks = [safe_text] if safe_text else []
        for chunk in chunks:
            if not chunk:
                continue
            front_text_emitted = True
            yield {
                "type": "delta",
                "conversation_id": cid,
                "text": chunk,
                "lane": "front",
            }
        if (
            settings.front_responder.speak_immediately
            and not front_spoken_early
        ):
            spoken = (
                prefetched_front.text
                if prefetched_front.text.endswith((".", "!", "?"))
                else f"{prefetched_front.text}."
            )
            early_id = maybe_enqueue_streaming_social_tts(
                spoken,
                source="owner_chat",
                stream_key=stream_key,
                user_prompt=cleaned,
                lane="front",
                model=prefetched_front.model or "",
            )
            if not early_id:
                delivery = await publish_owner_text(
                    prefetched_front.text,
                    source="owner_chat",
                    speak=True,
                    user_prompt=cleaned,
                    lane="front",
                    model=prefetched_front.model or "",
                )
                if delivery.get("tts_id"):
                    early_tts_ids.append(str(delivery["tts_id"]))
                    # publish_owner_text does not advance the stream cursor;
                    # mark it so the final reply path cannot re-speak.
                    mark_stream_spoken(
                        stream_key,
                        len(prefetched_front.text),
                        prefix=prefetched_front.text,
                    )
            else:
                early_tts_ids.append(early_id)
                await BUS.publish_ephemeral(
                    OWNER_CHAT_CHANNEL,
                    "chat_tts",
                    "Speak reply",
                    pending_chat_tts_text(early_id) or spoken,
                    stage="owner_chat",
                )
            audio_ms = (time.perf_counter() - turn_started) * 1000
            note_front_audio(None, audio_ms)
            prefetched_front.first_audio_ms = audio_ms
            front_spoken_early = True
            worker_speech_gate.set()

        # final_basic / ask_clarification: complete without loading the worker —
        # unless RFC-0107 requires the vault working set (bound + vault-relevant).
        if terminal_front_completes_turn(prefetched_front.action):
            from ..memory.obsidian_vault import vault_ask_requires_working_set

            if not vault_ask_requires_working_set(cleaned):
                reply = prefetched_front.text.strip()
                timing = TwoLaneTiming(
                    front_model=prefetched_front.model or resolve_front_model_id(settings),
                    front_action=prefetched_front.action,
                    queue_ms=max(0.0, (time.perf_counter() - turn_started) * 1000),
                    front_first_text_ms=prefetched_front.first_text_ms,
                    front_complete_ms=prefetched_front.complete_ms,
                    front_first_audio_ms=prefetched_front.first_audio_ms,
                    tts_first_audio_ms=prefetched_front.first_audio_ms,
                )
                recorded = record_front_timing(timing.as_dict())
                _conversations[cid].append(ChatMessage(role="user", content=worker_text))
                _conversations[cid].append(ChatMessage(role="assistant", content=reply))
                from ..projects.portal_store import save_owner_conversation

                await save_owner_conversation(
                    cid,
                    _conversations[cid],
                    title=cleaned[:120],
                )
                try:
                    from ..memory.obsidian_vault import mirror_owner_chat_turn

                    mirror_owner_chat_turn(
                        conversation_id=cid,
                        user_text=worker_text,
                        assistant_text=reply,
                    )
                except Exception:
                    pass
                # Already spoken above when speak_immediately; only fill remainder.
                delivery = await publish_owner_text(
                    reply,
                    source="owner_chat",
                    speak=True,
                    user_prompt=cleaned,
                    tts_char_offset=stream_speak_offset(stream_key),
                    lane="front",
                    model=prefetched_front.model or "",
                )
                clear_stream_speak_state(stream_key)
                tts_id = (
                    early_tts_ids[0]
                    if early_tts_ids and not delivery.get("tts_id")
                    else delivery.get("tts_id")
                )
                hydrate_task.cancel()
                weather_task.cancel()
                overlap_cancel.set()
                if sentence_watch is not None:
                    sentence_watch.stop()
                if retrieval_task is not None:
                    retrieval_task.cancel()
                if overlap_task is not None:
                    overlap_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await hydrate_task
                with contextlib.suppress(asyncio.CancelledError):
                    await weather_task
                if retrieval_task is not None:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await retrieval_task
                if overlap_task is not None:
                    with contextlib.suppress(asyncio.CancelledError):
                        await overlap_task
                yield {
                    "type": "done",
                    "conversation_id": cid,
                    "text": reply,
                    "tts_id": tts_id,
                    "early_tts_ids": early_tts_ids,
                    "front_action": prefetched_front.action,
                    "timing": recorded,
                    "slow_nudges": 0,
                    "background_verify": False,
                    "front_terminal": True,
                }
                return
            # Fall through to worker so compose_turn_working_set runs with vault hits.

    if front_spoken_early or not front_safe:
        worker_speech_gate.set()

    if overlap_task is None:
        history = await hydrate_task
        briefing = await weather_task
    else:
        history = list(_conversations.get(cid, []))
        briefing = None

    if overlap_task is None and (not MANAGER.provider or not MANAGER.state.loaded):
        try:
            await BUS.publish_ephemeral(
                OWNER_CHAT_CHANNEL,
                "stage",
                "Loading local model",
                "",
                stage="model",
            )
            await MANAGER.load(settings, profile.name)
        except Exception as exc:
            yield {"type": "error", "detail": f"Inference model is not loaded: {exc}"[:500]}
            return

    if overlap_task is None and not MANAGER.provider:
        yield {"type": "error", "detail": "Inference model is not loaded"}
        return

    worker_messages: list[ChatMessage] = []
    if overlap_task is None:
        built = None
        if retrieval_task is not None:
            built = await retrieval_task
        if built:
            worker_messages, _working = built
            if briefing:
                worker_messages = list(worker_messages)
                worker_messages.insert(1, ChatMessage(role="system", content=briefing))
        else:
            worker_messages = await _owner_messages(cid, cleaned, briefing)
    if overlap_task is None and intake.strategy == "compress":
        async def _segment_progress(index: int, total: int) -> None:
            await BUS.publish_ephemeral(
                OWNER_CHAT_CHANNEL,
                "stage",
                f"Reading input part {index}/{total}",
                "",
                stage="owner_chat",
            )

        try:
            brief = await condense_segments(intake.segments, on_segment=_segment_progress)
        except Exception as exc:
            yield {"type": "error", "detail": f"Could not process the full long message: {exc}"[:500]}
            return
        worker_text = (
            f"Owner message (~{intake.tokens:,} tokens) processed in {len(intake.segments)} ordered parts. "
            f"The full text is saved at {intake.original_path}; read exact passages with the filesystem "
            f"tool when wording matters. Answer this complete brief:\n{brief}"
        )
        worker_messages[-1] = ChatMessage(role="user", content=worker_text)
    parts: list[str] = []
    worker_model = str(getattr(MANAGER.provider, "model", "") or profile.name)

    async def _speak_context_expand(before: int, after: int) -> None:
        # Lane notice is cheap; never await a second front regen here — that
        # blocked the worker and double-spoke after early TTS (#536 follow-up).
        detail = model_lane_event_payload(
            lane="system",
            model=resolve_front_model_id(settings),
            text=f"Expanding context {before} → {after}",
        )
        await BUS.publish_ephemeral(
            OWNER_CHAT_CHANNEL,
            "model_lane",
            "Context resize",
            detail,
            stage="model",
        )
        if stream_speak_offset(stream_key) > 0:
            return

        async def _on_spoken(text: str) -> None:
            if stream_speak_offset(stream_key) > 0:
                return
            await publish_owner_text(
                text,
                source="owner_chat",
                speak=True,
                user_prompt=cleaned,
            )

        spawn_context_expand_keep_busy(on_spoken=_on_spoken)

    if overlap_task is None:
        ctx_meta = await ensure_context_for_messages(
            worker_messages,
            settings=settings,
            profile_name=profile.name,
            on_expanding=_speak_context_expand,
            bus_channel=OWNER_CHAT_CHANNEL,
        )
        profile = resolve_profile(settings.inference.profile)
        worker_model = str(getattr(MANAGER.provider, "model", "") or profile.name)
        await BUS.publish_ephemeral(
            OWNER_CHAT_CHANNEL,
            "model_lane",
            "Worker context",
            model_lane_event_payload(
                lane="worker",
                model=worker_model,
                extra=ctx_meta,
            ),
            stage="model",
        )

    async def worker_stream():
        if overlap_task is not None:
            if sentence_watch is not None:
                for item in await sentence_watch.finish():
                    if item is None:
                        if overlap_errors:
                            raise overlap_errors[0]
                        return
                    yield item
            while True:
                item = await overlap_queue.get()
                if item is None:
                    break
                yield item
            if overlap_errors:
                raise overlap_errors[0]
            return
        async for delta in MANAGER.chat_stream(
            worker_messages,
            temperature=profile.temperature,
            top_p=profile.top_p,
            top_k=profile.top_k,
            max_tokens=owner_chat_max_tokens(profile),
            thinking=False,
        ):
            yield delta

    async def on_delta(lane: str, delta: str) -> None:
        # Front text/TTS already left the gate; do not re-append or re-speak it.
        if lane == "front" and (front_text_emitted or front_spoken_early):
            return
        if lane != "front" and not worker_speech_gate.is_set():
            await worker_speech_gate.wait()
        parts.append(delta)
        model_id = resolve_front_model_id(settings) if lane == "front" else worker_model
        speech_lane = speech_lane_for_model(lane, model_id)
        await BUS.publish_ephemeral(
            OWNER_CHAT_CHANNEL,
            "model_lane",
            f"{lane} output",
            model_lane_event_payload(lane=lane, model=model_id, text=delta[:240]),
            stage="owner_chat",
        )
        accumulated = "".join(parts)
        early_id = maybe_enqueue_streaming_social_tts(
            accumulated,
            source="owner_chat",
            stream_key=stream_key,
            user_prompt=cleaned,
            lane=speech_lane,
            model=model_id,
        )
        if early_id:
            early_tts_ids.append(early_id)
            await BUS.publish_ephemeral(
                OWNER_CHAT_CHANNEL,
                "chat_tts",
                "Speak reply",
                accumulated[: stream_speak_offset(stream_key)],
                stage="owner_chat",
            )
            note_front_audio(None, (time.perf_counter() - turn_started) * 1000)

    nudger = SlowTurnNudger(cleaned, started=turn_started, source="owner_chat")
    nudger.start()
    try:
        done: dict[str, Any] | None = None
        async for event in run_two_lane_chat(
            cleaned,
            history=history,
            settings=settings,
            turn_decision=turn,
            turn_started=turn_started,
            worker_stream=worker_stream,
            on_delta=on_delta,
            prefetched_front=prefetched_front if prefetched_front.text else None,
            suppress_front=ack_suppressed,
        ):
            kind = event.get("type")
            if kind == "delta":
                if event.get("lane") == "front" and (front_text_emitted or ack_suppressed):
                    continue
                if event.get("lane") != "front":
                    # Worker text is consolidated after the stream so a paraphrase
                    # of the front line is not shown as a second block.
                    continue
                yield {"type": "delta", "conversation_id": cid, "text": event.get("text") or "", "lane": event.get("lane")}
            elif kind == "front_response_completed":
                front = event.get("reply")
                text = getattr(front, "text", "") or ""
                if text and not parts and not front_text_emitted and not ack_suppressed:
                    yield {"type": "delta", "conversation_id": cid, "text": text, "lane": "front"}
                if (
                    front
                    and not ack_suppressed
                    and not front_spoken_early
                    and settings.front_responder.speak_immediately
                    and is_safe_front_speech(front.action, front.text)
                    and not early_tts_ids
                ):
                    early_id = maybe_enqueue_streaming_social_tts(
                        front.text if front.text.endswith((".", "!", "?")) else f"{front.text}.",
                        source="owner_chat",
                        stream_key=stream_key,
                        user_prompt=cleaned,
                        lane="front",
                        model=getattr(front, "model", "") or "",
                    )
                    if not early_id:
                        delivery = await publish_owner_text(
                            front.text,
                            source="owner_chat",
                            speak=True,
                            user_prompt=cleaned,
                            lane="front",
                            model=getattr(front, "model", "") or "",
                        )
                        if delivery.get("tts_id"):
                            early_tts_ids.append(str(delivery["tts_id"]))
                            mark_stream_spoken(
                                stream_key,
                                len(front.text or ""),
                                prefix=front.text or "",
                            )
                    elif early_id:
                        early_tts_ids.append(early_id)
                        await BUS.publish_ephemeral(
                            OWNER_CHAT_CHANNEL,
                            "chat_tts",
                            "Speak reply",
                            pending_chat_tts_text(early_id) or front.text,
                            stage="owner_chat",
                        )
                    note_front_audio(None, (time.perf_counter() - turn_started) * 1000)
                    if front:
                        front.first_audio_ms = max(
                            float(getattr(front, "first_audio_ms", 0.0) or 0.0),
                            (time.perf_counter() - turn_started) * 1000,
                        )
                worker_speech_gate.set()
            elif kind in {"front_response_skipped", "worker_response_started"}:
                worker_speech_gate.set()
            elif kind == "done":
                done = event
    except Exception as exc:
        await nudger.stop()
        worker_speech_gate.set()
        overlap_cancel.set()
        if overlap_task is not None:
            overlap_task.cancel()
        clear_stream_speak_state(stream_key)
        from ..tts.persona_speech import announce_stream_stall

        await announce_stream_stall(exc, source="owner_chat")
        yield {"type": "error", "detail": str(exc)[:500]}
        return
    finally:
        nudge_meta = await nudger.stop()

    reply = ((done or {}).get("text") or "".join(parts)).strip()
    if reply:
        front_line = "" if ack_suppressed or not front_text_emitted else (prefetched_front.text or "").strip()
        update = live_text_update(front_line, reply)
        if update:
            mode, payload = update
            yield {
                "type": "replace_previous_text" if mode == "replace" else "delta",
                "conversation_id": cid,
                "text": payload,
                "lane": "worker",
            }
        # History keeps what the worker saw, so a compressed paste stays compressed next turn.
        _conversations[cid].append(ChatMessage(role="user", content=worker_text))
        _conversations[cid].append(ChatMessage(role="assistant", content=reply))
        from ..projects.portal_store import save_owner_conversation

        await save_owner_conversation(
            cid,
            _conversations[cid],
            title=cleaned[:120],
        )
        try:
            from ..memory.obsidian_vault import mirror_owner_chat_turn

            # Mirror what the worker (and next-turn composer) actually saw.
            mirror_owner_chat_turn(
                conversation_id=cid,
                user_text=worker_text,
                assistant_text=reply,
            )
        except Exception:
            pass
        delivery = await publish_owner_text(
            reply,
            source="owner_chat",
            speak=True,
            user_prompt=cleaned,
            tts_char_offset=stream_speak_offset(stream_key),
            spoken_prefix=stream_spoken_prefix(stream_key),
            lane="worker",
            model=worker_model,
        )
        clear_stream_speak_state(stream_key)
        tts_id = early_tts_ids[0] if early_tts_ids and not delivery.get("tts_id") else delivery.get("tts_id")
        # Direct front terminal turns skip verify (#481); otherwise apply RFC-0167 admission.
        front_action = (done or {}).get("front_action") or prefetched_front.action
        verify_scheduled = False
        if not terminal_front_completes_turn(str(front_action or "")):
            verify_scheduled = schedule_background_verification(
                cleaned,
                reply,
                source="owner_chat",
                speak=True,
                conversation_id=cid,
                route_kind=turn.route.kind,
                task_class=turn.route.task_class,
            )
        yield {
            "type": "done",
            "conversation_id": cid,
            "text": reply,
            "tts_id": tts_id,
            "early_tts_ids": early_tts_ids,
            "front_action": front_action,
            "timing": (done or {}).get("timing") or last_front_timing(),
            "slow_nudges": nudge_meta.get("nudges", 0),
            "background_verify": bool(verify_scheduled),
        }
    else:
        clear_stream_speak_state(stream_key)
        yield {"type": "error", "detail": empty_generation_error()}


async def complete_owner_chat(user_text: str, *, conversation_id: str | None = None) -> dict[str, Any]:
    last: dict[str, Any] = {"conversation_id": conversation_id, "text": ""}
    async for event in stream_owner_chat(user_text, conversation_id=conversation_id):
        if event.get("type") == "error":
            return {"ok": False, **event}
        if event.get("type") == "done":
            last = {"ok": True, **event}
    return last
