"""ResponseBus - Centralized response bus service (agent-scoped).

This is the single choke point for user-facing text. Every byte the user sees
leaves through ``publish``, so the response rules are applied *here* rather than
by each caller. Previously ``ReplyAction`` and ``InteractAction.publish`` each
scrubbed and the streaming path did not, which meant governance depended on the
transport: the same reply was clean over REST and unscrubbed over the messenger.
See ``jvagent/action/egress_gate.py`` for the invariant and its proof.
"""

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from jvagent.action.egress_gate import EgressGate, scrub_text
from jvagent.action.response.message import ResponseMessage
from jvagent.action.response.native_delivery import (
    record_transport_delivery,
    record_web_delivery,
)
from jvagent.action.response.policy import egress_parameters as _egress_parameters
from jvagent.action.response.thought_formatting import (
    normalize_thought_text_for_publish,
)
from jvagent.core.app import App

logger = logging.getLogger(__name__)


class ChannelDeliveryError(RuntimeError):
    """A required channel adapter did not confirm message delivery."""


@dataclass
class AdhocAccumulator:
    """Accumulates streaming adhoc chunks per interaction until streaming_complete."""

    chunks: List[str] = field(default_factory=list)
    channel: str = "default"
    user_id: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    message_id: str = ""
    session_id: str = ""
    interaction_id: str = ""
    category: str = "user"
    thought_type: Optional[str] = None
    segment_id: Optional[str] = None
    relay_to_adapters: bool = False
    started_at: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)
    # The egress gate for this message. Streaming chunks are released through
    # it so a streamed reply is governed exactly like a non-streamed one.
    gate: Optional[Any] = None


def _governed(category: str, transient: bool) -> bool:
    """Whether this message is user-facing text subject to the response rules.

    Thoughts and transient status lines are not shown as the agent's speech, so
    the voice/identity rules do not apply to them.
    """
    return category == "user" and not transient


# Process-level bus registry — survives Agent cache rematerialize (TTL churn).
_agent_bus_registry: Dict[str, "ResponseBus"] = {}


@dataclass
class InteractionEgressRecord:
    """Process-wide single-egress claim for one interaction.

    ``Interaction.emitted`` is per-Python-object and ``_message_buffers`` is
    per-ResponseBus. A rematerialized Interaction or a second bus instance
    cannot see those latches, so Hello can still emit twice. This table is
    the shared record every bus consults.
    """

    interaction_id: str
    message_id: str = ""
    session_id: str = ""
    delivered: bool = False
    finalized: bool = False


_interaction_egress: Dict[str, InteractionEgressRecord] = {}


def _interaction_egress_lock() -> asyncio.Lock:
    from jvagent.core.async_locks import get_loop_lock

    return get_loop_lock("interaction_egress")


def clear_interaction_egress(interaction_id: Optional[str] = None) -> None:
    """Test helper: drop one or all process-wide egress claims."""
    if interaction_id is None:
        _interaction_egress.clear()
        return
    _interaction_egress.pop(str(interaction_id), None)


async def try_claim_user_egress(
    interaction_id: str,
    *,
    message_id: str,
    session_id: str = "",
    continue_stream: bool = False,
) -> Tuple[bool, str]:
    """Atomically claim the first user delivery for ``interaction_id``.

    Returns ``(allowed, canonical_message_id)``. Stream continuation of the
    already-claimed identity is allowed; any other user delivery is not.
    """
    key = str(interaction_id or "").strip()
    if not key:
        return True, message_id
    async with _interaction_egress_lock():
        rec = _interaction_egress.get(key)
        if rec is None:
            _interaction_egress[key] = InteractionEgressRecord(
                interaction_id=key,
                message_id=message_id,
                session_id=session_id,
                delivered=True,
            )
            return True, message_id
        if continue_stream and rec.message_id and rec.message_id == message_id:
            rec.delivered = True
            return True, rec.message_id
        if rec.delivered:
            return False, rec.message_id or message_id
        rec.delivered = True
        rec.message_id = rec.message_id or message_id
        rec.session_id = rec.session_id or session_id
        return True, rec.message_id


async def try_claim_final(
    interaction_id: str,
    *,
    message_id: Optional[str] = None,
    session_id: str = "",
) -> Tuple[bool, str]:
    """Atomically claim the single ``message_type=final`` for ``interaction_id``."""
    key = str(interaction_id or "").strip()
    fallback = message_id or f"o.ResponseMessage.{uuid.uuid4().hex[:24]}"
    if not key:
        return True, fallback
    async with _interaction_egress_lock():
        rec = _interaction_egress.get(key)
        if rec is None:
            rec = InteractionEgressRecord(
                interaction_id=key,
                message_id=fallback,
                session_id=session_id,
            )
            _interaction_egress[key] = rec
        if rec.finalized:
            return False, rec.message_id or fallback
        rec.finalized = True
        rec.delivered = True
        rec.session_id = rec.session_id or session_id
        if not rec.message_id:
            rec.message_id = fallback
        return True, rec.message_id


def _agent_bus_lock() -> asyncio.Lock:
    from jvagent.core.async_locks import get_loop_lock

    return get_loop_lock("response_bus")


async def get_agent_response_bus(agent_id: str) -> "ResponseBus":
    """Return the process-scoped ResponseBus for ``agent_id`` (create once)."""
    key = str(agent_id or "").strip()
    if not key:
        return ResponseBus()
    async with _agent_bus_lock():
        bus = _agent_bus_registry.get(key)
        if bus is None:
            bus = ResponseBus()
            _agent_bus_registry[key] = bus
        return bus


def clear_agent_response_bus(agent_id: Optional[str] = None) -> None:
    """Test helper: drop one or all registry entries."""
    if agent_id is None:
        _agent_bus_registry.clear()
        clear_interaction_egress()
        return
    _agent_bus_registry.pop(str(agent_id), None)


# Forward declaration for type hints
if TYPE_CHECKING:
    from jvagent.action.response.channel_adapter import ChannelAdapter
    from jvagent.action.response.channel_filter import ChannelFilter


class ResponseBus:
    """Centralized response bus service (agent-scoped).

    The ResponseBus manages message queues per session and handles subscriptions
    from channel adapters. It provides a publishing interface for InteractActions
    to send adhoc messages and stream chunks.

    The bus is agent-scoped: each agent owns one ResponseBus instance. Channel
    adapters and filters from that agent's actions register with their agent's bus.
    Ephemeral message queues are cleared after delivery. Isolation is provided
    via session_id and interaction_id tagging.

    Attributes:
        _session_queues: Ephemeral message queues per session
        _subscribers: Channel adapters subscribed to sessions
        _subscriber_preferences: Subscription preferences per callback (receive_chunks)
        _message_buffers: Unified buffer for all ResponseMessage objects per interaction_id (in-order)
        _adhoc_accumulation: Streaming adhoc chunks per interaction_id until streaming_complete (AdhocAccumulator)
    """

    # Cleanup configuration
    CLEANUP_INTERVAL_SECONDS = 60  # Max once per 60s for lazy cleanup
    BUFFER_TTL_SECONDS = 3600  # 1 hour TTL for message/observability buffers
    # Idle timeout (no chunks) — long streams stay alive while active.
    ACCUMULATOR_IDLE_SECONDS = 120
    SESSION_QUEUE_IDLE_SECONDS = 3600  # Evict idle session queues with no subscribers

    def __init__(self):
        """Initialize ResponseBus (agent-scoped instance).

        Prefer :func:`get_agent_response_bus` so the bus survives Agent cache TTL.
        """
        self.native_execution: bool = False
        self._session_queues: Dict[str, List[ResponseMessage]] = {}
        self._session_queue_activity: Dict[str, float] = {}
        self._subscribers: Dict[str, List[Callable[[ResponseMessage], Any]]] = {}
        # O(1) subscriber lookup set: {session_id: {id(callback), ...}}
        # Used for fast duplicate checking during subscribe()
        self._subscriber_ids: Dict[str, set] = {}
        self._subscriber_preferences: Dict[
            Callable[[ResponseMessage], Any], Dict[str, Any]
        ] = {}
        # interaction_id -> in-order ResponseMessage objects published for that interaction
        self._message_buffers: Dict[str, List[ResponseMessage]] = {}
        self._buffer_timestamps: Dict[str, float] = (
            {}
        )  # interaction_id -> creation time for TTL cleanup

        # Channel adapter registry: maps channel name -> single adapter instance
        self._channel_adapters: Dict[str, "ChannelAdapter"] = (
            {}
        )  # channel -> single ChannelAdapter instance

        # Channel filter registry: list of filters sorted by priority (lower priority executes first)
        self._channel_filters: List["ChannelFilter"] = []

        # Streaming user accumulation: interaction_id -> AdhocAccumulator (chunks until streaming_complete)
        self._adhoc_accumulation: Dict[str, AdhocAccumulator] = {}
        # Streaming thought accumulation: (interaction_id, segment_id) -> AdhocAccumulator
        self._thought_accumulation: Dict[Tuple[str, str], AdhocAccumulator] = {}
        # Card (multi-egress) idempotency: interaction_id -> delivered message ids
        self._card_claims: Dict[Tuple[str, str, str], float] = {}

        # Configuration
        self._max_session_queue_size = 1000  # Bounded storage per session
        self._buffer_ttl_seconds = (
            3600  # 1 hour TTL for accumulation/observability buffers
        )

        # Cleanup state
        self._last_cleanup_time: float = 0.0

    async def _get_now(self) -> datetime:
        """UTC wire time, localized consistently with the application clock."""
        from jvagent.core.app import app_now_aware_utc

        app = await App.get()
        return await app_now_aware_utc(app)

    def _maybe_cleanup(self) -> None:
        """Lazy cleanup - evict expired entries only. Runs at most once per CLEANUP_INTERVAL_SECONDS.

        IMPORTANT: Only evicts by TTL/timeout, never by count. Size-based eviction is unsafe
        for concurrent users - it could evict an active user's accumulator mid-stream.
        """
        now = time.time()
        if now - self._last_cleanup_time < self.CLEANUP_INTERVAL_SECONDS:
            return
        self._last_cleanup_time = now

        self._card_claims = {
            key: stamp
            for key, stamp in self._card_claims.items()
            if now - stamp <= self.BUFFER_TTL_SECONDS
        }

        # Evict idle accumulators (no chunk activity — not wall-clock from start)
        expired_acc = [
            k
            for k, v in self._adhoc_accumulation.items()
            if now - getattr(v, "last_activity", v.started_at)
            > self.ACCUMULATOR_IDLE_SECONDS
        ]
        for k in expired_acc:
            logger.debug(f"Evicting idle accumulator for interaction {k}")
            self._adhoc_accumulation.pop(k, None)
        expired_thought_acc = [
            k
            for k, v in self._thought_accumulation.items()
            if now - getattr(v, "last_activity", v.started_at)
            > self.ACCUMULATOR_IDLE_SECONDS
        ]
        for k in expired_thought_acc:
            logger.debug("Evicting idle thought accumulator for interaction %s", k)
            self._thought_accumulation.pop(k, None)

        # Evict expired buffers (interactions never finalized within TTL)
        expired_buf = [
            k
            for k, ts in self._buffer_timestamps.items()
            if now - ts > self.BUFFER_TTL_SECONDS
        ]
        for k in expired_buf:
            logger.debug(f"Evicting expired buffers for interaction {k}")
            self._message_buffers.pop(k, None)
            self._buffer_timestamps.pop(k, None)

        # Evict idle session queues with no live subscribers
        idle_sessions = [
            sid
            for sid, ts in self._session_queue_activity.items()
            if now - ts > self.SESSION_QUEUE_IDLE_SECONDS
            and not self._subscribers.get(sid)
        ]
        for sid in idle_sessions:
            self._session_queues.pop(sid, None)
            self._session_queue_activity.pop(sid, None)
            self._subscriber_ids.pop(sid, None)
            # Also drop the (empty) subscribers entry. Leaving it behind desynced
            # the two maps — a later resume saw the session in ``_subscribers``,
            # skipped init, then KeyError'd on ``_subscriber_ids[session_id]``.
            self._subscribers.pop(sid, None)

    def _get_or_create_accumulator(
        self,
        interaction_id: str,
        session_id: str,
        channel: str,
        user_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        *,
        category: str = "user",
        thought_type: Optional[str] = None,
        segment_id: Optional[str] = None,
        relay_to_adapters: bool = False,
    ) -> AdhocAccumulator:
        """Get or create AdhocAccumulator for user/thought streaming sequences."""
        if category == "thought":
            seg_id = segment_id or "default"
            key = (interaction_id, seg_id)
            if key not in self._thought_accumulation:
                message_id = f"o.ResponseMessage.{uuid.uuid4().hex[:24]}"
                self._thought_accumulation[key] = AdhocAccumulator(
                    chunks=[],
                    channel=channel,
                    user_id=user_id,
                    metadata=metadata or {},
                    message_id=message_id,
                    session_id=session_id,
                    interaction_id=interaction_id,
                    category=category,
                    thought_type=thought_type,
                    segment_id=seg_id,
                    relay_to_adapters=relay_to_adapters,
                )
            return self._thought_accumulation[key]

        if interaction_id not in self._adhoc_accumulation:
            message_id = f"o.ResponseMessage.{uuid.uuid4().hex[:24]}"
            self._adhoc_accumulation[interaction_id] = AdhocAccumulator(
                chunks=[],
                channel=channel,
                user_id=user_id,
                metadata=metadata or {},
                message_id=message_id,
                session_id=session_id,
                interaction_id=interaction_id,
                category=category,
                thought_type=thought_type,
                segment_id=segment_id,
                relay_to_adapters=relay_to_adapters,
            )
        return self._adhoc_accumulation[interaction_id]

    async def _enqueue_and_notify(
        self, message: ResponseMessage, session_id: str
    ) -> None:
        """Add message to session queue, enforce bound, notify subscribers.
        Awaits async callbacks so SSE consumer receives messages before walk_task.done() check.
        Transitional agents append their legacy outbox before fan-out. Native
        execution persists through SDK graph stores; this bus owns transport only.
        """
        if not self.native_execution:
            try:
                from jvagent.action.orchestrator.turn_cache import get_turn_cache
                from jvagent.harness.runtime import get_runtime

                turn = get_turn_cache() or {}
                snap = turn.get("snapshot")
                get_runtime().append_event(
                    session_id=session_id,
                    kind=getattr(message, "message_type", "") or "message",
                    message_id=str(
                        getattr(message, "id", None)
                        or getattr(message, "message_id", None)
                        or ""
                    ),
                    correlation_id=str(turn.get("correlation_id") or ""),
                    snapshot_id=str(getattr(snap, "snapshot_id", "") or ""),
                    payload=message.to_dict(),
                )
            except Exception:
                pass
        if session_id not in self._session_queues:
            self._session_queues[session_id] = []
        queue = self._session_queues[session_id]
        queue.append(message)
        self._session_queue_activity[session_id] = time.time()
        if len(queue) > self._max_session_queue_size:
            queue.pop(0)
        if session_id in self._subscribers:
            for callback in self._subscribers[session_id]:
                prefs = self._subscriber_preferences.get(callback, {})
                receive_chunks = prefs.get("receive_chunks", False)
                if message.message_type == "stream_chunk" and not receive_chunks:
                    continue
                try:
                    if callable(callback):
                        result = callback(message)
                        if asyncio.iscoroutine(result):
                            await result
                except Exception as e:
                    logger.error(
                        f"Error notifying subscriber for session {session_id}: {e}",
                        exc_info=True,
                    )

    def _append_to_message_buffers(
        self, interaction_id: str, message: ResponseMessage
    ) -> None:
        """Append message to interaction message buffer and update TTL timestamp."""
        if interaction_id not in self._message_buffers:
            self._message_buffers[interaction_id] = []
        self._message_buffers[interaction_id].append(message)
        self._buffer_timestamps[interaction_id] = time.time()

    def _is_thought_message(self, message: ResponseMessage) -> bool:
        """Return True when message belongs to the thought category."""
        return (message.category or "user") == "thought"

    def _can_apply_filter(
        self, filter_instance: "ChannelFilter", message: ResponseMessage
    ) -> bool:
        """Check if a channel filter should run for this message category."""
        if not self._is_thought_message(message):
            return True
        return bool(getattr(filter_instance, "applies_to_thoughts", False))

    def _can_send_to_adapter(
        self,
        adapter: "ChannelAdapter",
        message: ResponseMessage,
        relay_to_adapters: bool,
    ) -> bool:
        """Check if a message can be delivered to the adapter."""
        if (getattr(message, "metadata", None) or {}).get("native_local_only") is True:
            return False
        if not self._is_thought_message(message):
            return True
        return relay_to_adapters and bool(getattr(adapter, "deliver_thoughts", False))

    async def publish(
        self,
        session_id: str,
        content: str,
        channel: str,
        stream: bool = False,
        interaction_id: Optional[str] = None,
        interaction: Optional[Any] = None,
        user_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        streaming_complete: bool = True,
        transient: bool = False,
        category: str = "user",
        thought_type: Optional[str] = None,
        segment_id: Optional[str] = None,
        relay_to_adapters: bool = False,
        message_id: Optional[str] = None,
        require_adapter_ack: bool = False,
        allow_multiple: bool = False,
        delivery: str = "final",
    ) -> ResponseMessage:
        """Publish content, optionally requiring a channel adapter's confirmation.

        Checkpointed external output requires an available adapter and provider
        acknowledgement before the response is stored or exposed to subscribers.
        Web channels can publish directly to their session queues.
        """
        from jvagent.action.interact.session_token import is_web_channel
        from jvagent.core.host_context import public_turn_metadata

        metadata = public_turn_metadata(metadata)
        if message_id is not None and (
            not isinstance(message_id, str)
            or not message_id.startswith("o.ResponseMessage.")
            or len(message_id) > 256
        ):
            raise ValueError("message_id must be a bounded ResponseMessage identifier")
        # Delivery role: "final" is the single answer (may stream, ends the turn);
        # "card" is an additional discrete message (persisted, never streamed, and
        # does not end the turn). ``allow_multiple`` is a deprecated alias for "card".
        delivery_role = "card" if (delivery == "card" or allow_multiple) else "final"
        is_card = delivery_role == "card"
        if is_card:
            stream = False  # cards are discrete messages; images cannot stream
        external_ack = require_adapter_ack and not is_web_channel(channel)
        if external_ack and channel not in self._channel_adapters:
            raise ChannelDeliveryError("required channel adapter is unavailable")
        if (
            require_adapter_ack
            and stream
            and (external_ack or channel in self._channel_adapters)
        ):
            raise ChannelDeliveryError(
                "adapter acknowledgement requires a complete response"
            )
        card_id = ""
        card_scope = str(interaction_id or getattr(interaction, "id", "") or "")
        if is_card:
            card_id = message_id or f"o.ResponseMessage.{uuid.uuid4().hex[:24]}"
        # Throttled TTL-based cleanup
        self._maybe_cleanup()

        now = await self._get_now()
        message_category = category or "user"
        message_segment_id = segment_id
        if message_category == "thought" and not message_segment_id:
            message_segment_id = f"thought-{uuid.uuid4().hex[:10]}"
        prefiltered_nonstream = False
        original_content = content

        # Evaluate non-streaming filters before claiming the interaction's only
        # user egress. A fail-fast rejection must not latch delivery, persist the
        # text, or leak it through the subscriber queue after adapter delivery is
        # skipped below.
        if not stream:
            candidate = ResponseMessage(
                session_id=session_id,
                user_id=user_id or "",
                interaction_id=interaction_id or "",
                content=content,
                channel=channel,
                metadata=metadata or {},
                timestamp=now,
                category=message_category,
                thought_type=thought_type,
                segment_id=message_segment_id,
            )
            if candidate.category == "thought":
                candidate.content = normalize_thought_text_for_publish(
                    candidate.content
                )
            if not await self._apply_channel_filters(candidate, channel):
                candidate.content = ""
                return candidate
            content = candidate.content
            metadata = candidate.metadata
            prefiltered_nonstream = True

        async def _deliver_flush(
            flush_message: ResponseMessage,
            full_content: str,
            deliver_transient: bool,
            relay_override: Optional[bool] = None,
        ) -> None:
            if flush_message.category == "thought":
                full_content = normalize_thought_text_for_publish(full_content)
                flush_message.content = full_content
            filter_ok = prefiltered_nonstream or await self._apply_channel_filters(
                flush_message, flush_message.channel
            )
            if not filter_ok:
                return
            adapter = self._channel_adapters.get(flush_message.channel)
            effective_relay = (
                relay_to_adapters if relay_override is None else relay_override
            )
            accepted = False
            if adapter is not None and self._can_send_to_adapter(
                adapter, flush_message, effective_relay
            ):
                accepted = await self._send_to_adapter(adapter, flush_message)
                if require_adapter_ack and not accepted:
                    raise ChannelDeliveryError(
                        "required channel adapter did not confirm delivery"
                    )
            elif require_adapter_ack and (adapter is not None or external_ack):
                raise ChannelDeliveryError(
                    "required channel adapter is unavailable for this reply"
                )

            if (
                flush_message.category == "user"
                and interaction is not None
                and full_content
                and not deliver_transient
            ):
                durable_receipt = False
                if not stream and not is_card and full_content == flush_message.content:
                    if adapter is None:
                        durable_receipt = record_web_delivery(
                            interaction,
                            flush_message,
                            original_content=original_content,
                        )
                    elif accepted:
                        durable_receipt = record_transport_delivery(
                            interaction,
                            flush_message,
                            original_content=original_content,
                        )
                if not is_card and hasattr(interaction, "mark_emitted"):
                    interaction.mark_emitted()
                await self._append_to_interaction_response_impl(
                    interaction=interaction,
                    message_type="adhoc",
                    content=full_content,
                )
                if durable_receipt:
                    from jvspatial import flush_deferred_entities

                    # Persist the governed text and receipt before notifying local subscribers.
                    await flush_deferred_entities(interaction, strict=True)
            elif (
                flush_message.category == "thought"
                and interaction is not None
                and full_content
            ):
                await self._append_to_interaction_agent_trace_impl(
                    interaction=interaction,
                    thought_type=flush_message.thought_type or "reasoning",
                    segment_id=flush_message.segment_id or "",
                    content=full_content,
                    action_name=(flush_message.metadata or {}).get("action_name"),
                    message_id=flush_message.id,
                )

        if _governed(message_category, transient):
            # One gate, every transport. For the non-streaming and
            # whole-content-streaming shapes the whole text is already known, so
            # this is a straight scrub; the incremental shape below feeds the
            # same gate chunk by chunk and gets the same answer.
            if not (stream and not streaming_complete):
                content = scrub_text(content, _egress_parameters(interaction))

        # ``Interaction.emitted`` is the framework's single-egress latch
        # (ADR-0025). A live user stream may continue after its first chunk set
        # the latch, but every separate non-transient user publish is rejected
        # here at the delivery choke point. A non-stream publish while the
        # accumulator is already open mints a new Object id; some adapters split
        # bubbles on that id, so it is suppressed even if the first chunk has
        # not latched yet (gate-held / empty).
        #
        # The process-wide InteractionEgressRecord is the latch that survives
        # a rematerialized Interaction OR a second ResponseBus instance for
        # the same agent (fresh-session Hello duplicates).
        open_user_stream = bool(
            interaction_id and interaction_id in self._adhoc_accumulation
        )
        active_user_stream = bool(stream and open_user_stream)
        has_emitted = getattr(interaction, "has_emitted", None)
        already_emitted = False
        if callable(has_emitted):
            try:
                already_emitted = has_emitted() is True
            except Exception:
                already_emitted = False
        suppress_second = False
        claimed_user_id = ""
        if is_card and message_category == "user" and not transient:
            # Intentional multi-egress (e.g. catalog cards): deliver every
            # message, do not claim the interaction's single egress, and do not
            # latch ``emitted`` (see ``_deliver_flush``), so the turn continues.
            terminal = _interaction_egress.get(card_scope)
            suppress_second = (
                already_emitted
                or open_user_stream
                or bool(terminal and (terminal.delivered or terminal.finalized))
            )
        elif (
            message_category == "user"
            and not transient
            and interaction is not None
            and (not stream and open_user_stream)
        ):
            suppress_second = True
        elif (
            message_category == "user" and not transient and content and interaction_id
        ):
            if already_emitted and not active_user_stream:
                suppress_second = True
            else:
                acc_id = ""
                if active_user_stream:
                    acc_id = self._adhoc_accumulation[interaction_id].message_id
                allowed, claimed_user_id = await try_claim_user_egress(
                    interaction_id,
                    message_id=acc_id
                    or message_id
                    or f"o.ResponseMessage.{uuid.uuid4().hex[:24]}",
                    session_id=session_id,
                    continue_stream=active_user_stream,
                )
                if not allowed:
                    suppress_second = True
                    if hasattr(interaction, "mark_emitted"):
                        interaction.mark_emitted()
        if suppress_second:
            logger.debug(
                "response bus: suppressed second user egress for interaction %s",
                interaction_id or getattr(interaction, "id", ""),
            )
            return ResponseMessage(
                session_id=session_id,
                user_id=user_id or "",
                interaction_id=interaction_id or "",
                content="",
                channel=channel,
                message_type="adhoc",
                metadata=metadata or {},
                timestamp=now,
                category=message_category,
                thought_type=thought_type,
                segment_id=message_segment_id,
            )

        if not stream:
            # Non-streaming: immediate filters, adapter, accumulation, one adhoc message
            message_kwargs: Dict[str, Any] = {
                "session_id": session_id,
                "user_id": user_id or "",
                "interaction_id": interaction_id or "",
                "content": content,
                "channel": channel,
                "message_type": "adhoc",
                "metadata": metadata or {},
                "timestamp": now,
                "category": message_category,
                "thought_type": thought_type,
                "segment_id": message_segment_id,
            }
            if claimed_user_id:
                message_kwargs["id"] = claimed_user_id
            elif is_card and card_id:
                message_kwargs["id"] = card_id
            if is_card:
                claim = (session_id, card_scope, card_id)
                if claim in self._card_claims:
                    return ResponseMessage(
                        **{
                            **message_kwargs,
                            "content": "",
                            "metadata": {**(metadata or {}), "duplicate": True},
                        }
                    )
                # Claim before the first delivery await. An exception after an
                # adapter accepted the card cannot safely authorize a second send.
                self._card_claims[claim] = time.time()
            message = ResponseMessage(**message_kwargs)
            await _deliver_flush(message, content, transient)
            await self._enqueue_and_notify(message, session_id)
            if interaction_id:
                self._append_to_message_buffers(interaction_id, message)
            return message

        # Streaming path
        if not interaction_id:
            # No interaction: treat as single adhoc (no accumulation)
            message = ResponseMessage(
                session_id=session_id,
                user_id=user_id or "",
                interaction_id=interaction_id or "",
                content=content,
                channel=channel,
                message_type="adhoc",
                metadata=metadata or {},
                timestamp=now,
                category=message_category,
                thought_type=thought_type,
                segment_id=message_segment_id,
            )
            await _deliver_flush(message, content, transient)
            await self._enqueue_and_notify(message, session_id)
            return message

        # Auto-detect whole content in stream mode: one call with stream=True, streaming_complete=True, non-empty content
        if stream and streaming_complete and content:
            from jvagent.action.response.chunking import chunk_text_by_lm_tokens

            acc = self._get_or_create_accumulator(
                interaction_id=interaction_id,
                session_id=session_id,
                channel=channel,
                user_id=user_id,
                metadata=metadata,
                category=message_category,
                thought_type=thought_type,
                segment_id=message_segment_id,
                relay_to_adapters=relay_to_adapters,
            )
            if claimed_user_id and message_category == "user":
                acc.message_id = claimed_user_id
            for chunk in chunk_text_by_lm_tokens(content):
                acc.chunks.append(chunk)
                acc.last_activity = time.time()
                if (
                    message_category == "user"
                    and not transient
                    and interaction is not None
                    and not is_card
                    and chunk
                    and hasattr(interaction, "mark_emitted")
                ):
                    interaction.mark_emitted()
                chunk_message = ResponseMessage(
                    id=acc.message_id,
                    session_id=session_id,
                    user_id=user_id or "",
                    interaction_id=interaction_id,
                    content=chunk,
                    channel=channel,
                    message_type="stream_chunk",
                    metadata=metadata or {},
                    timestamp=now,
                    category=message_category,
                    thought_type=thought_type,
                    segment_id=message_segment_id,
                )
                await self._enqueue_and_notify(chunk_message, session_id)
                self._append_to_message_buffers(interaction_id, chunk_message)

            full_content = "".join(acc.chunks)
            flush_message = ResponseMessage(
                id=acc.message_id,
                session_id=session_id,
                user_id=acc.user_id or "",
                interaction_id=interaction_id,
                content=full_content,
                channel=acc.channel,
                message_type="adhoc",
                metadata=acc.metadata or {},
                timestamp=now,
                category=message_category,
                thought_type=acc.thought_type,
                segment_id=acc.segment_id,
            )
            await _deliver_flush(
                flush_message,
                full_content,
                transient,
                relay_override=acc.relay_to_adapters,
            )
            self._append_to_message_buffers(interaction_id, flush_message)
            final_message = ResponseMessage(
                id=acc.message_id,
                session_id=session_id,
                user_id=acc.user_id or "",
                interaction_id=interaction_id,
                content="",
                channel=acc.channel,
                message_type="final",
                metadata=acc.metadata or {},
                timestamp=now,
                category=message_category,
                thought_type=acc.thought_type,
                segment_id=acc.segment_id,
            )
            await self._enqueue_claimed_final(
                interaction_id=interaction_id,
                session_id=session_id,
                final_message=final_message,
                category=message_category,
            )
            if message_category == "thought":
                self._thought_accumulation.pop(
                    (interaction_id, acc.segment_id or "default"), None
                )
            else:
                self._adhoc_accumulation.pop(interaction_id, None)
            return final_message

        try:  # incremental streaming path
            acc = self._get_or_create_accumulator(
                interaction_id=interaction_id,
                session_id=session_id,
                channel=channel,
                user_id=user_id,
                metadata=metadata,
                category=message_category,
                thought_type=thought_type,
                segment_id=message_segment_id,
                relay_to_adapters=relay_to_adapters,
            )
            if claimed_user_id and message_category == "user" and not acc.chunks:
                acc.message_id = claimed_user_id
            # Incremental chunks are released through the accumulator's gate: it
            # withholds anything a later chunk could still change (a trailing
            # closer, an unfinished sentence) and returns only settled text.
            # ``acc.chunks`` therefore records what the user actually received,
            # not what the model produced.
            governed = _governed(message_category, transient)
            if governed:
                if acc.gate is None:
                    acc.gate = EgressGate(_egress_parameters(interaction))
                content = (
                    acc.gate.close() if streaming_complete else acc.gate.feed(content)
                )
            acc.chunks.append(content)
            acc.last_activity = time.time()

            chunk_meta = dict(metadata or {})
            chunk_meta["sequence"] = len(acc.chunks) - 1

            now = await self._get_now()
            if not streaming_complete:
                if not content:
                    # The gate is holding this chunk back; nothing to send yet.
                    return ResponseMessage(
                        id=acc.message_id,
                        session_id=session_id,
                        user_id=user_id or "",
                        interaction_id=interaction_id,
                        content="",
                        channel=channel,
                        message_type="stream_chunk",
                        metadata=chunk_meta,
                        timestamp=now,
                        category=message_category,
                        thought_type=thought_type,
                        segment_id=message_segment_id,
                    )
                # The first byte delivered owns this turn's user egress.
                if (
                    message_category == "user"
                    and not transient
                    and interaction is not None
                    and not is_card
                    and hasattr(interaction, "mark_emitted")
                ):
                    interaction.mark_emitted()
                # Emit chunk to subscribers only
                chunk_message = ResponseMessage(
                    id=acc.message_id,
                    session_id=session_id,
                    user_id=user_id or "",
                    interaction_id=interaction_id,
                    content=content,
                    channel=channel,
                    message_type="stream_chunk",
                    metadata=chunk_meta,
                    timestamp=now,
                    category=message_category,
                    thought_type=thought_type,
                    segment_id=message_segment_id,
                )
                await self._enqueue_and_notify(chunk_message, session_id)
                self._append_to_message_buffers(interaction_id, chunk_message)
                return chunk_message

            # streaming_complete=True: flush accumulator.
            # The gate holds text back until it is settled, so at end-of-stream
            # there is usually a tail that no chunk has carried yet. Send it as
            # a real chunk — a client that renders progressively from chunks
            # would otherwise never show the last sentence.
            if governed and content:
                if (
                    message_category == "user"
                    and not transient
                    and interaction is not None
                    and not is_card
                    and hasattr(interaction, "mark_emitted")
                ):
                    interaction.mark_emitted()
                tail_meta = dict(metadata or {})
                tail_meta["sequence"] = len(acc.chunks)
                tail_message = ResponseMessage(
                    id=acc.message_id,
                    session_id=session_id,
                    user_id=user_id or "",
                    interaction_id=interaction_id,
                    content=content,
                    channel=channel,
                    message_type="stream_chunk",
                    metadata=tail_meta,
                    timestamp=now,
                    category=message_category,
                    thought_type=thought_type,
                    segment_id=message_segment_id,
                )
                await self._enqueue_and_notify(tail_message, session_id)
                self._append_to_message_buffers(interaction_id, tail_message)

            full_content = "".join(acc.chunks)
            flush_message = ResponseMessage(
                id=acc.message_id,
                session_id=session_id,
                user_id=acc.user_id or "",
                interaction_id=interaction_id,
                content=full_content,
                channel=acc.channel,
                message_type="adhoc",
                metadata=acc.metadata or {},
                timestamp=now,
                category=message_category,
                thought_type=acc.thought_type,
                segment_id=acc.segment_id,
            )
            await _deliver_flush(
                flush_message,
                full_content,
                transient,
                relay_override=acc.relay_to_adapters,
            )
            # Final signal (empty content) for end-of-stream
            final_message = ResponseMessage(
                id=acc.message_id,
                session_id=session_id,
                user_id=acc.user_id or "",
                interaction_id=interaction_id,
                content="",
                channel=acc.channel,
                message_type="final",
                metadata=acc.metadata or {},
                timestamp=now,
                category=message_category,
                thought_type=acc.thought_type,
                segment_id=acc.segment_id,
            )
            await self._enqueue_claimed_final(
                interaction_id=interaction_id,
                session_id=session_id,
                final_message=final_message,
                category=message_category,
            )
            if message_category == "thought":
                self._thought_accumulation.pop(
                    (interaction_id, acc.segment_id or "default"), None
                )
            else:
                self._adhoc_accumulation.pop(interaction_id, None)
            return final_message
        except Exception:
            # Clean up orphaned accumulator on error
            if interaction_id:
                if message_category == "thought":
                    self._thought_accumulation.pop(
                        (interaction_id, message_segment_id or "default"), None
                    )
                else:
                    self._adhoc_accumulation.pop(interaction_id, None)
            raise

    async def publish_many(
        self,
        interaction: Any,
        messages: List[Dict[str, Any]],
        *,
        session_id: Optional[str] = None,
        channel: Optional[str] = None,
        interaction_id: Optional[str] = None,
        user_id: Optional[str] = None,
        transient: bool = False,
        finalize: bool = True,
        batch_id: Optional[str] = None,
    ) -> List[ResponseMessage]:
        """Publish several user-facing messages in one interaction.

        Cards are delivered and appended to ``interaction.response`` (history);
        they never stream and do not end the turn. When ``finalize`` is true (the
        default), the **last** message is a ``final`` and latches ``emitted`` so the
        turn ends and a follow-up ``reply``/``_egress`` is suppressed. When
        ``finalize`` is false, every message is a ``card`` — call
        ``complete_turn(interaction)`` afterwards if the cards are the whole
        answer.

        ``messages`` is a list of mappings with at least ``content`` and optional
        ``metadata`` (e.g. ``{"content": caption, "metadata": {"media_url": url,
        "media_type": "image"}}`` for a WhatsApp image+caption).

        This is additive: ``publish`` keeps its exact signature and single-egress
        default, so existing callers are unaffected.
        """
        session_id = session_id or getattr(interaction, "session_id", None)
        interaction_id = interaction_id or getattr(interaction, "id", None)
        channel = channel or getattr(interaction, "channel", None) or "default"
        user_id = user_id or getattr(interaction, "user_id", None)
        if not session_id:
            raise ValueError(
                "publish_many requires session_id or interaction.session_id"
            )
        # A caller retrying the same batch can supply its stable batch_id.
        batch_id = batch_id or uuid.uuid4().hex
        total = len(messages)
        published: List[ResponseMessage] = []
        for index, spec in enumerate(messages):
            is_last = index == total - 1
            role = "final" if (finalize and is_last) else "card"
            card_message_id = None
            if role == "card" and interaction_id:
                deterministic = uuid.uuid5(
                    uuid.NAMESPACE_URL, f"{interaction_id}:{batch_id}:card:{index}"
                ).hex
                card_message_id = f"o.ResponseMessage.card{deterministic}"
            published.append(
                await self.publish(
                    session_id=session_id,
                    content=str(spec.get("content", "") or ""),
                    channel=channel,
                    stream=False,
                    interaction_id=interaction_id,
                    interaction=interaction,
                    user_id=user_id,
                    metadata=spec.get("metadata") or {},
                    streaming_complete=True,
                    transient=transient,
                    delivery=role,
                    message_id=card_message_id,
                )
            )
        return published

    def complete_turn(self, interaction: Any) -> bool:
        """Latch the turn so the loop ends and ``reply``/``_egress`` no-op.

        Use for a cards-only answer (all messages published as ``card``): after
        the cards, calling this marks the turn delivered without adding a reply.
        """
        if interaction is not None and hasattr(interaction, "mark_emitted"):
            try:
                return bool(interaction.mark_emitted())
            except Exception:
                return False
        return False

    async def commit_pending_adhoc(
        self,
        interaction_id: str,
        interaction: Any,
    ) -> None:
        """Commit any pending streaming adhoc content for this interaction.

        Ensures all accumulated content is finalized (filters/adapters triggered),
        written to interaction.response, and saved. Called by walker between action transitions.
        """
        if interaction_id not in self._adhoc_accumulation:
            return
        acc = self._adhoc_accumulation[interaction_id]
        # Close the gate before reading the accumulator. The gate holds back
        # text that was not yet settled, so without this the tail of the reply
        # is silently dropped — this path is a second exit from the same
        # accumulator and must end the message the same way publish() does.
        if acc.gate is not None:
            tail = acc.gate.close()
            if tail:
                acc.chunks.append(tail)
                now = await self._get_now()
                await self._enqueue_and_notify(
                    ResponseMessage(
                        id=acc.message_id,
                        session_id=acc.session_id,
                        user_id=acc.user_id or "",
                        interaction_id=interaction_id,
                        content=tail,
                        channel=acc.channel,
                        message_type="stream_chunk",
                        metadata=acc.metadata or {},
                        timestamp=now,
                        category=acc.category,
                        thought_type=acc.thought_type,
                        segment_id=acc.segment_id,
                    ),
                    acc.session_id,
                )
        if not any(acc.chunks):
            self._adhoc_accumulation.pop(interaction_id, None)
            return
        full_content = "".join(acc.chunks)
        # Streaming publish() already flushed this turn to subscribers and
        # interaction.response; commit_pending is a safety net for abandoned
        # accumulators. Re-appending or re-emitting the same settled text
        # duplicates bubbles downstream (some adapters split message boundaries on a
        # second adhoc id carrying the same prose).
        current = (getattr(interaction, "response", "") or "") if interaction else ""
        if full_content and current.strip() and full_content.strip() in current:
            if interaction and hasattr(interaction, "mark_emitted"):
                interaction.mark_emitted()
            self._adhoc_accumulation.pop(interaction_id, None)
            return
        now = await self._get_now()
        message = ResponseMessage(
            id=acc.message_id,
            session_id=acc.session_id,
            user_id=acc.user_id or "",
            interaction_id=interaction_id,
            content=full_content,
            channel=acc.channel,
            message_type="adhoc",
            metadata=acc.metadata or {},
            timestamp=now,
            category="user",
        )
        filter_ok = await self._apply_channel_filters(message, acc.channel)
        if filter_ok:
            if acc.channel in self._channel_adapters:
                adapter = self._channel_adapters[acc.channel]
                if self._can_send_to_adapter(adapter, message, relay_to_adapters=False):
                    await self._send_to_adapter(adapter, message)
            if full_content and interaction:
                if hasattr(interaction, "mark_emitted"):
                    interaction.mark_emitted()
                await self._append_to_interaction_response_impl(
                    interaction=interaction,
                    message_type="adhoc",
                    content=full_content,
                )
        self._adhoc_accumulation.pop(interaction_id, None)

    async def commit_pending_thoughts(
        self,
        interaction_id: str,
        interaction: Any,
    ) -> None:
        """Commit any pending thought streams for an interaction."""
        keys = [k for k in self._thought_accumulation if k[0] == interaction_id]
        if not keys:
            return

        now = await self._get_now()
        for key in keys:
            acc = self._thought_accumulation.get(key)
            if not acc:
                continue
            if not acc.chunks:
                self._thought_accumulation.pop(key, None)
                continue

            full_content = normalize_thought_text_for_publish("".join(acc.chunks))
            message = ResponseMessage(
                id=acc.message_id,
                session_id=acc.session_id,
                user_id=acc.user_id or "",
                interaction_id=interaction_id,
                content=full_content,
                channel=acc.channel,
                message_type="adhoc",
                metadata=acc.metadata or {},
                timestamp=now,
                category="thought",
                thought_type=acc.thought_type,
                segment_id=acc.segment_id,
            )
            filter_ok = await self._apply_channel_filters(message, acc.channel)
            if filter_ok:
                if acc.channel in self._channel_adapters:
                    adapter = self._channel_adapters[acc.channel]
                    if self._can_send_to_adapter(
                        adapter, message, relay_to_adapters=acc.relay_to_adapters
                    ):
                        await self._send_to_adapter(adapter, message)
                if interaction and full_content:
                    await self._append_to_interaction_agent_trace_impl(
                        interaction=interaction,
                        thought_type=acc.thought_type or "reasoning",
                        segment_id=acc.segment_id or "",
                        content=full_content,
                        action_name=(acc.metadata or {}).get("action_name"),
                    )
            self._thought_accumulation.pop(key, None)

    async def _enqueue_claimed_final(
        self,
        *,
        interaction_id: str,
        session_id: str,
        final_message: ResponseMessage,
        category: str,
    ) -> bool:
        """Enqueue a stream-complete final if this interaction has not already finalized."""
        if category == "user":
            allowed, canon = await try_claim_final(
                interaction_id,
                message_id=final_message.id,
                session_id=session_id,
            )
            if not allowed:
                return False
            if canon and canon != getattr(final_message, "id", ""):
                final_message = ResponseMessage(
                    id=canon,
                    session_id=final_message.session_id,
                    user_id=final_message.user_id,
                    interaction_id=final_message.interaction_id,
                    content=final_message.content,
                    channel=final_message.channel,
                    message_type=final_message.message_type,
                    metadata=final_message.metadata or {},
                    timestamp=final_message.timestamp,
                    category=final_message.category,
                    thought_type=final_message.thought_type,
                    segment_id=final_message.segment_id,
                )
        await self._enqueue_and_notify(final_message, session_id)
        self._append_to_message_buffers(interaction_id, final_message)
        return True

    async def _emit_final_signal(
        self,
        session_id: str,
        channel: str,
        interaction_id: str,
        user_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        message_id: Optional[str] = None,
    ) -> None:
        """Internal: enqueue a final ResponseMessage and notify subscribers (no filters/adapters)."""
        allowed, canon = await try_claim_final(
            interaction_id, message_id=message_id, session_id=session_id
        )
        if not allowed:
            return
        now = await self._get_now()
        final_message = ResponseMessage(
            id=canon,
            session_id=session_id,
            user_id=user_id or "",
            interaction_id=interaction_id,
            content="",
            channel=channel,
            message_type="final",
            metadata=metadata or {},
            timestamp=now,
        )
        await self._enqueue_and_notify(final_message, session_id)

    async def _safe_awaitable(self, awaitable: Any) -> None:
        """Safely await a coroutine/awaitable with error handling."""
        try:
            await awaitable
        except Exception as e:
            logger.error(
                f"Error in subscriber callback: {e}",
                exc_info=True,
            )

    async def _append_to_interaction_response_impl(
        self,
        interaction: Any,
        message_type: str,
        content: str,
    ) -> None:
        """Append published content to an interaction instance (no DB lookup).

        Args:
            interaction: Interaction instance to update
            message_type: "adhoc" or "stream_chunk"
            content: Content to append (already filtered)
        """
        current_response = interaction.response or ""
        if message_type == "adhoc":
            if current_response:
                new_response = f"{current_response}\n\n{content}"
            else:
                new_response = content
        elif message_type == "stream_chunk":
            new_response = f"{current_response}{content}"
        else:
            return

        if interaction.set_response(new_response):
            if (
                not hasattr(interaction, "_graph_context")
                or interaction._graph_context is None
            ):
                try:
                    from jvspatial.core.context import get_default_context

                    interaction._graph_context = get_default_context()
                except Exception:
                    logger.debug(
                        "response bus: could not attach a graph context to the interaction before saving",
                        exc_info=True,
                    )
            await interaction.save()

    async def _append_to_interaction_agent_trace_impl(
        self,
        interaction: Any,
        thought_type: str,
        segment_id: str,
        content: str,
        action_name: Optional[str] = None,
        message_id: Optional[str] = None,
    ) -> None:
        """Append a thought trace entry to interaction.agent_trace and persist."""
        entry = {
            "action_name": action_name or "",
            "thought_type": thought_type,
            "segment_id": segment_id,
            "content": content,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "completed_at": datetime.now(timezone.utc).isoformat(),
        }
        if message_id:
            entry["message_id"] = message_id

        append_fn = getattr(interaction, "append_agent_trace", None)
        changed = False
        if callable(append_fn):
            changed = bool(append_fn(entry))
        else:
            trace = list(getattr(interaction, "agent_trace", []) or [])
            trace.append(entry)
            interaction.agent_trace = trace
            changed = True

        if changed:
            if (
                not hasattr(interaction, "_graph_context")
                or interaction._graph_context is None
            ):
                try:
                    from jvspatial.core.context import get_default_context

                    interaction._graph_context = get_default_context()
                except Exception:
                    logger.debug(
                        "response bus: could not attach a graph context to the interaction before saving",
                        exc_info=True,
                    )
            await interaction.save()

    async def _send_to_adapter(
        self, adapter: "ChannelAdapter", message: ResponseMessage
    ) -> bool:
        """Send once, retrying an uncertain exception only for idempotent adapters.

        Returns:
            True if sent successfully; False when rejected, uncertain, or exhausted.
        """
        delivered_before = bool(getattr(message, "delivered", False))
        supports_idempotent_replay = bool(
            getattr(adapter, "supports_idempotent_replay", False)
        )
        for attempt in range(2):
            try:
                if await adapter.send(message):
                    return True
                if delivered_before or bool(getattr(message, "delivered", False)):
                    return False
                return False  # Permanent failure (e.g., invalid recipient)
            except Exception as e:
                if delivered_before or bool(getattr(message, "delivered", False)):
                    logger.warning(
                        f"Adapter partial delivery for {adapter.channel}; skip retry: {e}"
                    )
                    return False
                if not supports_idempotent_replay:
                    logger.warning(
                        "Adapter delivery outcome is uncertain for %s; skip retry "
                        "because idempotent replay is not declared: %s",
                        adapter.channel,
                        e,
                    )
                    return False
                if attempt == 0:
                    await asyncio.sleep(0.5)
                    logger.warning(f"Adapter retry for {adapter.channel}: {e}")
                else:
                    logger.error(
                        f"Adapter failed for {adapter.channel}: {e}", exc_info=True
                    )
        return False

    async def subscribe(
        self,
        session_id: str,
        callback: Callable[[ResponseMessage], Any],
        receive_chunks: bool = False,
        *,
        replay_interaction_id: Optional[str] = None,
    ) -> None:
        """Subscribe to messages for a session.

        Args:
            session_id: Session identifier
            callback: Callback function to call when messages are published
            receive_chunks: If True, receive stream_chunk messages. If False, only receive
                          final and adhoc messages. Default: False
            replay_interaction_id: Replay the bounded session queue for this Interaction.
                Used by SSE admission, whose walker can publish before subscription.
        """
        # Initialize each map independently. Guarding only on ``_subscribers``
        # membership left the two maps able to desync (e.g. a cleanup path that
        # dropped ``_subscriber_ids[session_id]`` but not ``_subscribers``),
        # which then raised ``KeyError`` on the ``_subscriber_ids[session_id]``
        # read below when a session was resumed. ``setdefault`` keeps them in
        # lockstep regardless of prior state.
        self._subscribers.setdefault(session_id, [])
        self._subscriber_ids.setdefault(session_id, set())

        # Use O(1) set lookup for duplicate check instead of O(n) list search
        cb_id = id(callback)
        newly_subscribed = cb_id not in self._subscriber_ids[session_id]
        if cb_id not in self._subscriber_ids[session_id]:
            self._subscribers[session_id].append(callback)
            self._subscriber_ids[session_id].add(cb_id)

        self._subscriber_preferences[callback] = {"receive_chunks": receive_chunks}
        if newly_subscribed and replay_interaction_id:
            for message in list(self._session_queues.get(session_id, [])):
                if message.interaction_id != replay_interaction_id or (
                    message.message_type == "stream_chunk" and not receive_chunks
                ):
                    continue
                result = callback(message)
                if asyncio.iscoroutine(result):
                    await result

    async def unsubscribe(
        self, session_id: str, callback: Callable[[ResponseMessage], Any]
    ) -> None:
        """Unsubscribe from messages for a session.

        Args:
            session_id: Session identifier
            callback: Callback function to remove
        """
        if session_id in self._subscribers:
            try:
                self._subscribers[session_id].remove(callback)
                # Also remove from the O(1) lookup set
                cb_id = id(callback)
                if session_id in self._subscriber_ids:
                    self._subscriber_ids[session_id].discard(cb_id)
            except ValueError:
                pass  # Callback not in list

        # Clean up preferences
        if callback in self._subscriber_preferences:
            del self._subscriber_preferences[callback]

    async def finalize_interaction(
        self,
        interaction_id: str,
        interaction: Any,
        session_id: str,
        channel: str = "default",
    ) -> None:
        """Finalize an interaction. Commits pending streaming content, emits end-of-cycle signal, cleans buffers.

        Args:
            interaction_id: Interaction ID to finalize
            interaction: Interaction node instance to update
            session_id: Session ID for publishing final message
            channel: Channel for final message
        """
        # Commit any pending streaming content
        await self.commit_pending_adhoc(interaction_id, interaction)
        await self.commit_pending_thoughts(interaction_id, interaction)

        # Token spend is computed in the endpoint after flush, when all model_call
        # events are present in observability_metrics.

        # Streaming publish() already enqueued message_type=final under
        # acc.message_id. A second final with a new Object id is a distinct
        # assistant identity on the wire (some adapters split bubbles on that).
        # try_claim_final is process-wide so a second ResponseBus cannot
        # emit another one just because this instance's buffers are empty.
        user_id = getattr(interaction, "user_id", None) if interaction else None
        last_user_id = None
        for buffered in self._message_buffers.get(interaction_id) or []:
            if (getattr(buffered, "category", "user") or "user") != "user":
                continue
            if buffered.id:
                last_user_id = buffered.id
        rec = _interaction_egress.get(interaction_id)
        if rec is not None and rec.message_id:
            last_user_id = rec.message_id
        await self._emit_final_signal(
            session_id=session_id,
            channel=channel,
            interaction_id=interaction_id,
            user_id=user_id,
            metadata={},
            message_id=last_user_id,
        )

        # Clean up request-scoped resources (adhoc, message buffers)
        self._adhoc_accumulation.pop(interaction_id, None)
        thought_keys = [k for k in self._thought_accumulation if k[0] == interaction_id]
        for key in thought_keys:
            self._thought_accumulation.pop(key, None)
        self._message_buffers.pop(interaction_id, None)

        # Clean old session messages
        await self._cleanup_old_session_messages(session_id)

        # Trigger lazy cleanup (throttled)
        self._maybe_cleanup()

    async def get_messages(self, session_id: str) -> List[ResponseMessage]:
        """Get messages for a session.

        Args:
            session_id: Session identifier

        Returns:
            List of ResponseMessage objects for the session
        """
        return self._session_queues.get(session_id, [])

    async def clear_session(self, session_id: str) -> None:
        """Clear ephemeral messages after delivery.

        Args:
            session_id: Session identifier
        """
        if session_id in self._session_queues:
            del self._session_queues[session_id]
        if session_id in self._subscribers:
            # Remove preferences for callbacks subscribed to this session
            for cb in self._subscribers[session_id]:
                self._subscriber_preferences.pop(cb, None)
            del self._subscribers[session_id]
        # Clean up subscriber ID set
        if session_id in self._subscriber_ids:
            del self._subscriber_ids[session_id]

    async def get_all_sessions(self) -> List[str]:
        """Get all active session IDs.

        Returns:
            List of session IDs with active queues
        """
        return list(self._session_queues.keys())

    async def _cleanup_old_session_messages(self, session_id: str) -> None:
        """Drop old messages from the session queue.

        Args:
            session_id: Session ID to clean up
        """
        if session_id not in self._session_queues:
            return

        queue = self._session_queues[session_id]
        now = await self._get_now()
        cutoff_dt = now - timedelta(minutes=5)

        # ResponseMessage.timestamp is timezone-aware datetime; keep any messages newer than cutoff.
        filtered_queue = [
            msg for msg in queue if msg.timestamp and msg.timestamp > cutoff_dt
        ]

        if len(filtered_queue) < len(queue):
            self._session_queues[session_id] = filtered_queue
            logger.debug(
                f"Cleaned up {len(queue) - len(filtered_queue)} old messages from session {session_id}"
            )

    async def cleanup_expired_buffers(self) -> None:
        """Clean up expired accumulation and observability buffers (TTL cleanup).

        This should be called periodically to prevent memory leaks from interactions
        that never finalize (e.g., due to crashes or cancellations).
        """
        current_time = time.time()
        expired_interaction_ids = [
            interaction_id
            for interaction_id, timestamp in self._buffer_timestamps.items()
            if current_time - timestamp > self.BUFFER_TTL_SECONDS
        ]

        for interaction_id in expired_interaction_ids:
            logger.debug(
                f"Cleaning up expired buffers for interaction {interaction_id}"
            )
            self._message_buffers.pop(interaction_id, None)
            self._adhoc_accumulation.pop(interaction_id, None)
            thought_keys = [
                k for k in self._thought_accumulation if k[0] == interaction_id
            ]
            for key in thought_keys:
                self._thought_accumulation.pop(key, None)
            self._buffer_timestamps.pop(interaction_id, None)

    async def register_channel_adapter(self, adapter: "ChannelAdapter") -> None:
        """Register a channel adapter with the response bus.

        Ensures only ONE adapter per channel. If an adapter already exists for the channel,
        it is replaced by the new adapter. This prevents duplicate message delivery.

        Args:
            adapter: ChannelAdapter instance to register
        """
        if not hasattr(adapter, "channel"):
            logger.warning(
                f"Adapter {adapter} does not have a channel attribute, skipping registration"
            )
            return

        channel = adapter.channel
        old_adapter = self._channel_adapters.get(channel)

        # Replace any existing adapter for this channel (ensures only one adapter per channel)
        self._channel_adapters[channel] = adapter

        if old_adapter and old_adapter is not adapter:
            logger.info(f"Replaced existing channel adapter for channel '{channel}'")
        else:
            logger.debug(f"Registered channel adapter for channel '{channel}'")

    async def register_channel_filter(self, filter: "ChannelFilter") -> None:
        """Register a channel filter with the response bus.

        Filters are stored in priority order (lower priority executes first).
        Multiple *distinct* filters can be registered for the same channel,
        but re-registering an equivalent filter (same class, same channels,
        same priority) replaces the previous instance instead of stacking a
        duplicate — mirroring register_channel_adapter's dedup-by-channel
        behavior above. Actions' on_startup() can run more than once for the
        same logical filter over a process's lifetime — TaskMonitor.tick()
        calls App.initialize_actions() (which fans out to every action's
        on_startup) whenever it has eligible conversations, and actions like
        WhatsAppAction construct FRESH filter instances on each on_startup
        call, so their per-instance _initialized guard cannot help. Without
        this dedup a new filter object piled up on every such pass — an
        unbounded leak of duplicate filters for the life of the process,
        each one re-running its transform on every single outgoing message.

        Args:
            filter: ChannelFilter instance to register
        """
        if not hasattr(filter, "channels") or not hasattr(filter, "priority"):
            logger.warning(
                f"Filter {filter} does not have required attributes (channels, priority), skipping registration"
            )
            return

        filter_channels = set(filter.channels)
        duplicates = [
            f
            for f in self._channel_filters
            if type(f) is type(filter)
            and set(f.channels) == filter_channels
            and f.priority == filter.priority
        ]
        for dup in duplicates:
            self._channel_filters.remove(dup)

        # Add filter to list
        self._channel_filters.append(filter)

        # Sort filters by priority (lower priority executes first)
        self._channel_filters.sort(key=lambda f: f.priority)

        channel_list = ", ".join(filter.channels)
        if duplicates:
            logger.info(
                f"Replaced {len(duplicates)} existing channel filter(s) for channels "
                f"[{channel_list}] (class: {type(filter).__name__}, priority: {filter.priority}, "
                f"total filters: {len(self._channel_filters)})"
            )
        else:
            logger.debug(
                f"Registered channel filter for channels [{channel_list}] "
                f"(priority: {filter.priority}, total filters: {len(self._channel_filters)})"
            )

    async def _apply_channel_filters(
        self, message: ResponseMessage, channel: str
    ) -> bool:
        """Apply all registered filters for a channel to the message.

        Filters execute in priority order (lower priority first).
        Each filter transforms the message in-place.

        Args:
            message: ResponseMessage to transform
            channel: Channel name to filter for

        Returns:
            False if a fail_fast filter fails, True otherwise
        """
        # Get all filters that apply to this channel, sorted by priority
        applicable_filters = [
            f for f in self._channel_filters if f.applies_to_channel(channel)
        ]

        if not applicable_filters:
            return True

        # Apply each filter in priority order
        for filter_instance in applicable_filters:
            if not self._can_apply_filter(filter_instance, message):
                continue
            try:
                await filter_instance.filter(message)
            except Exception as e:
                logger.error(
                    f"Error applying channel filter {filter_instance.__class__.__name__} "
                    f"for channel '{channel}': {e}",
                    exc_info=True,
                )
                if getattr(filter_instance, "fail_fast", False):
                    return False

        return True
