from __future__ import annotations

import asyncio
import contextvars
import hashlib
import time
import weakref
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol

from astrbot import logger
from astrbot.core.deadline import TurnDeadlineBudget, TurnDeadlineExceeded
from astrbot.core.execution import (
    CoreCommandOrigin,
    CoreFollowUpControl,
    CoreFollowUpTicket,
    get_core_execution_head,
)
from astrbot.core.persona_context import (
    PersonaContextSeed,
    build_persona_context_seed,
)
from astrbot.core.persona_error_reply import (
    resolve_conversation_persona_id,
    resolve_event_conversation_persona_id,
)
from astrbot.core.persona_resolution import (
    PersonaResolution,
    resolve_event_persona,
    resolve_persona_selection,
)
from astrbot.core.platform.astr_message_event import (
    INTERACTION_OUTPUT_CONTROLLER_EXTRA_KEY,
)
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import supports_personal_runtime
from astrbot.core.plugin_admission import resolve_event_plugins_name
from astrbot.core.provider.entities import ProviderRequest

from .body_reaction_queue import (
    DEFAULT_BODY_REACTION_MAX_AGE_SECONDS,
    BodyReactionHandler,
    BodyReactionQueue,
)
from .config import load_interaction_agent_config
from .group_reply import is_group_reply_candidate
from .lifecycle import dispatch_interaction_lifecycle
from .observation import RuntimeObservation, RuntimeObservationTarget
from .observation_inbox import (
    ObservationAdmissionResult,
    ObservationBatch,
    ObservationInbox,
    ObservationMaterial,
)
from .persona_domain import (
    PersonaDefinition,
    adapt_persona_context_seed,
    build_persona_scope_key,
)
from .personal_action import (
    PersonalActionCoordinator,
    PersonalActionIntent,
)
from .personal_expression_guard import fingerprint_personal_expression
from .personal_gate import (
    DeterministicObservationGate,
    ObservationFeatureBuilder,
    ObservationGateDisposition,
    ObservationGateReason,
    ObservationGateResult,
    ObservationGateSettings,
)
from .personal_policy import (
    BodyReactionPolicyInput,
    PersonalPolicyAction,
    PersonalPolicyAgent,
    PersonalPolicyEvaluation,
)
from .personal_state import (
    CompletionFeedback,
    PersonalDeliveryStatus,
    PersonalPersistentState,
    PersonalState,
    PersonalStateSnapshot,
)
from .personal_state_repository import PersonalStateRepository
from .plugin_execution_runtime import get_active_plugin_branch_event
from .proactive_schedule import output_target_busy
from .reply_ready import BodyReactionRequest
from .runtime_event import RuntimeObservationEvent
from .turn_context import (
    PersonalTurnContext,
    PlatformTurnContextFactory,
    resolve_privacy_scope,
)
from .turn_state import (
    InteractionFinalOutputStatus,
    InteractionLifecycleStage,
    InteractionTurnStatus,
    close_interaction_turn_output,
    mark_interaction_turn_cancelled,
    mark_interaction_turn_failed,
    record_interaction_turn_failure,
    set_interaction_turn_persona_id,
)
from .types import InteractionAgentConfig

if TYPE_CHECKING:
    from astrbot.core.astrbot_config_mgr import ConfigurationSelection

_ACTIVE_PERSONAL_TURN: contextvars.ContextVar[PersonalTurnContext | None] = (
    contextvars.ContextVar("active_personal_turn", default=None)
)

DEFAULT_IDLE_RUNTIME_TTL_SECONDS = 24 * 60 * 60
DEFAULT_MAX_IDLE_RUNTIMES = 1024
DEFAULT_MAX_PENDING_OBSERVATIONS = 64
MAX_QUEUED_PLATFORM_TURNS = 32
DEFAULT_OBSERVATION_DEBOUNCE_SECONDS = 1.5
MAX_COALESCED_MATERIAL_FINGERPRINTS = 512
OBSERVATION_RECOVERY_RETRY_SECONDS = 30.0


class _ObservationWorkCancelled(Exception):
    """The source withdrew an observation before its work completed."""


class PendingTurnState(str, Enum):
    RESERVED = "reserved"
    BOUND = "bound"
    QUEUED = "queued"
    ACTIVE = "active"
    SETTLED = "settled"


@dataclass(frozen=True, slots=True)
class PersonalRuntimeKey:
    config_id: str
    persona_id: str
    audience_key: str
    privacy_scope: str


@dataclass(frozen=True, slots=True)
class _ResolvedPersonalRuntimeKey:
    key: PersonalRuntimeKey
    persona_resolution: PersonaResolution


@dataclass(frozen=True, slots=True)
class _GroupConversationOwnerKey:
    config_id: str
    audience_key: str
    privacy_scope: str


@dataclass(slots=True)
class _GroupConversationOwnerState:
    active_turn_id: str | None = None
    active_actor_id: str | None = None
    active_runtime_key: PersonalRuntimeKey | None = None
    delivered_actor_id: str | None = None
    reply_completed_at: float | None = None


class ObservationWakeScheduler(Protocol):
    """Lifecycle-owned deadline scheduler used by Personal Session Runtimes."""

    def schedule(self, key: PersonalRuntimeKey, due_at: float) -> None: ...

    def cancel(self, key: PersonalRuntimeKey) -> None: ...


def _runtime_key_hash(key: PersonalRuntimeKey) -> str:
    raw = "\x00".join(
        (
            key.config_id,
            key.persona_id,
            key.audience_key,
            key.privacy_scope,
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _build_body_reaction_expression_material(
    reply_context,
    reply_intent: str,
) -> str:
    lines = [
        "这是刚完成的一轮跨平台对话。请以来源会话的人格和上下文，"
        "为桌面呈现生成一句简短、自然的补充表达。",
        f"用户刚才说：{reply_context.user_text}",
        f"你在来源会话已经回复：{reply_context.assistant_text}",
    ]
    recent_context = []
    for item in reply_context.recent_context:
        if (
            item.role == "user"
            and item.content == reply_context.user_text
            or item.role == "assistant"
            and item.content == reply_context.assistant_text
        ):
            continue
        recent_context.append(f"{item.role}：{item.content}")
    if recent_context:
        lines.append("近期对话：\n" + "\n".join(recent_context))
    lines.extend(
        (
            f"桌面表达意图：{reply_intent}",
            "这条表达只在桌面播放，不要复述来源回复，不要添加没有依据的事实。",
        )
    )
    return "\n".join(line for line in lines if line.strip())


def _build_runtime_persona_context_seed(
    key: PersonalRuntimeKey,
    resolution: PersonaResolution,
) -> PersonaContextSeed | None:
    return build_persona_context_seed(
        resolution,
        scope_key=build_persona_scope_key(
            config_id=key.config_id,
            persona_id=key.persona_id,
            audience_key=key.audience_key,
            privacy_scope=key.privacy_scope,
        ),
    )


def _build_runtime_persona_definition(
    seed: PersonaContextSeed | None,
) -> PersonaDefinition | None:
    if seed is None:
        return None
    return adapt_persona_context_seed(seed)


def _stable_observation_payload_fingerprint(payload: Mapping[str, Any]) -> str:
    """Fingerprint immutable Sensor payloads without retaining their contents."""

    def normalize(value: Any) -> object:
        if isinstance(value, Mapping):
            return (
                "mapping",
                tuple(
                    (str(key), normalize(item))
                    for key, item in sorted(
                        value.items(), key=lambda item: str(item[0])
                    )
                ),
            )
        if isinstance(value, list | tuple):
            return ("sequence", tuple(normalize(item) for item in value))
        if isinstance(value, set | frozenset):
            return (
                "set",
                tuple(sorted((normalize(item) for item in value), key=repr)),
            )
        if isinstance(value, bytes):
            return ("bytes", value.hex())
        return (type(value).__qualname__, repr(value))

    return hashlib.blake2b(
        repr(normalize(payload)).encode("utf-8"),
        digest_size=16,
    ).hexdigest()


@dataclass(frozen=True, slots=True)
class PersonalSessionRuntimeSnapshot:
    key: PersonalRuntimeKey
    active_turn_id: str | None
    bound_turn_count: int
    created_at: float
    last_access_at: float
    idle_since: float | None
    state: PersonalStateSnapshot
    last_completion_feedback: CompletionFeedback | None
    observation_evaluation_active: bool
    observation_overflow_drop_count: int
    observation_expired_drop_count: int
    next_observation_wake_at: float | None
    last_observation_batch: ObservationBatch | None
    last_observation_gate_result: ObservationGateResult | None
    last_personal_policy_evaluation: PersonalPolicyEvaluation | None


@dataclass(frozen=True, slots=True)
class PersonalRuntimeManagerSnapshot:
    accepting: bool
    session_count: int
    non_idle_session_count: int
    idle_session_count: int
    eviction_count: int
    sessions: tuple[PersonalSessionRuntimeSnapshot, ...]


def _build_completion_feedback(turn: PersonalTurnContext) -> CompletionFeedback:
    turn_state = turn.state
    completion = turn_state.completion_state
    delivered_utterances = [
        utterance
        for utterance in turn_state.utterances
        if utterance.visible and utterance.delivered_message_ids
    ]
    delivered = bool(delivered_utterances) or any(
        isinstance(output, dict) and output.get("delivered_message_ids")
        for output in turn_state.visible_outputs
    )
    delivered_at = (
        max(utterance.created_at for utterance in delivered_utterances)
        if delivered_utterances
        else None
    )
    latest_delivered_utterance = (
        max(delivered_utterances, key=lambda utterance: utterance.created_at)
        if delivered_utterances
        else None
    )
    visible_reply_fingerprint = fingerprint_personal_expression(
        latest_delivered_utterance.text
        if latest_delivered_utterance is not None
        else ""
    )
    if visible_reply_fingerprint is None:
        for output in reversed(turn_state.visible_outputs):
            if not isinstance(output, dict) or not output.get("delivered_message_ids"):
                continue
            visible_reply_fingerprint = fingerprint_personal_expression(
                output.get("text")
            )
            if visible_reply_fingerprint is not None:
                break

    failure_code = completion.failure_reason
    if failure_code is None and turn_state.failures:
        failure = turn_state.failures[-1]
        failure_code = f"{failure.stage}:{failure.reason}"

    if delivered:
        delivery_status = PersonalDeliveryStatus.DELIVERED
    elif completion.status is InteractionTurnStatus.CANCELLED:
        delivery_status = PersonalDeliveryStatus.CANCELLED
        failure_code = failure_code or "turn_cancelled"
    elif turn_state.final_output_status is InteractionFinalOutputStatus.SUPPRESSED:
        delivery_status = PersonalDeliveryStatus.SUPPRESSED
    elif (
        completion.status is InteractionTurnStatus.FAILED
        or turn_state.final_output_status is InteractionFinalOutputStatus.FAILED
        or failure_code is not None
    ):
        delivery_status = PersonalDeliveryStatus.FAILED
        failure_code = failure_code or "output_failed"
    else:
        delivery_status = PersonalDeliveryStatus.NOT_ATTEMPTED

    return CompletionFeedback(
        action_id=_resolve_personal_action_id(turn),
        turn_id=turn.turn_id,
        delivery_status=delivery_status,
        # A visible utterance may be created well before streaming/playback ends.
        output_completed_at=completion.terminal_at or delivered_at,
        failure_code=failure_code,
        visible_reply_fingerprint=visible_reply_fingerprint,
    )


def _resolve_personal_action_id(turn: PersonalTurnContext) -> str | None:
    action_id = str(turn.event.get_extra("_personal_action_id", "") or "").strip()
    return action_id or None


@dataclass(slots=True)
class PendingTurnReservation:
    turn: PersonalTurnContext
    state: PendingTurnState = PendingTurnState.RESERVED
    runtime_key: PersonalRuntimeKey | None = None

    def transition(self, state: PendingTurnState) -> None:
        if self.state is PendingTurnState.SETTLED:
            return
        self.state = state
        self.turn.state.runtime_reservation_state = state.value


@dataclass(slots=True)
class _FollowUpCapture:
    control: CoreFollowUpControl
    ticket: CoreFollowUpTicket
    order_seq: int
    monitor_task: asyncio.Task[None]


class _FollowUpCoordinator:
    def __init__(self) -> None:
        self.active_control: CoreFollowUpControl | None = None
        self.condition = asyncio.Condition()
        self.statuses: dict[int, str] = {}
        self.next_order = 0
        self.next_turn = 0

    def register(self, control: CoreFollowUpControl) -> None:
        self.active_control = control

    def unregister(self, control: CoreFollowUpControl) -> None:
        if self.active_control is control:
            self.active_control = None

    def _active_control_for_actor(self, actor_id: str) -> CoreFollowUpControl | None:
        normalized_actor_id = str(actor_id or "").strip()
        control = self.active_control
        if not normalized_actor_id or control is None:
            return None
        return control if control.accepts_actor(normalized_actor_id) else None

    def has_active_executor_for_actor(self, actor_id: str) -> bool:
        return self._active_control_for_actor(actor_id) is not None

    def try_capture(self, event: Any) -> _FollowUpCapture | None:
        sender_id = event.get_sender_id()
        control = self._active_control_for_actor(sender_id)
        if control is None:
            return None

        message_text = (event.get_message_str() or "").strip()
        if not message_text:
            message_text = event.get_message_outline().strip()
        ticket = control.provide_input(message_text)
        if ticket is None:
            return None

        order_seq = self.next_order
        self.next_order += 1
        self.statuses[order_seq] = "pending"
        monitor_task = asyncio.create_task(
            self._monitor_ticket(ticket, order_seq),
            name=f"personal_runtime_follow_up_{order_seq}",
        )
        return _FollowUpCapture(
            control=control,
            ticket=ticket,
            order_seq=order_seq,
            monitor_task=monitor_task,
        )

    async def prepare(self, capture: _FollowUpCapture) -> tuple[bool, bool]:
        await capture.ticket.resolved.wait()
        if capture.ticket.consumed:
            await self._mark_consumed(capture.order_seq)
            return True, False
        await self._activate_in_order(capture.order_seq)
        return False, True

    async def finalize(
        self,
        capture: _FollowUpCapture,
        *,
        activated: bool,
        consumed_marked: bool,
    ) -> None:
        if not activated and not consumed_marked:
            try:
                capture.control.cancel_input(capture.ticket)
            except Exception:
                logger.warning(
                    "Failed to withdraw unresolved Personal Runtime follow-up: "
                    "order_seq=%s",
                    capture.order_seq,
                    exc_info=True,
                )
        if not capture.monitor_task.done():
            capture.monitor_task.cancel()
            try:
                await capture.monitor_task
            except asyncio.CancelledError:
                pass
        if activated:
            await self._finish(capture.order_seq)
        elif not consumed_marked:
            await self._mark_consumed(capture.order_seq)

    def is_idle(self) -> bool:
        return self.active_control is None and not self.statuses

    async def _monitor_ticket(self, ticket: Any, order_seq: int) -> None:
        await ticket.resolved.wait()
        if ticket.consumed:
            await self._mark_consumed(order_seq)

    def _advance(self) -> None:
        while self.statuses.get(self.next_turn) in {"consumed", "finished"}:
            self.statuses.pop(self.next_turn, None)
            self.next_turn += 1

    async def _mark_consumed(self, order_seq: int) -> None:
        async with self.condition:
            if order_seq in self.statuses and self.statuses[order_seq] != "finished":
                self.statuses[order_seq] = "consumed"
            self._advance()
            self.condition.notify_all()

    async def _activate_in_order(self, order_seq: int) -> None:
        async with self.condition:
            if order_seq in self.statuses:
                self.statuses[order_seq] = "active"
            while self.next_turn != order_seq:
                await self.condition.wait()

    async def _finish(self, order_seq: int) -> None:
        async with self.condition:
            if order_seq in self.statuses:
                self.statuses[order_seq] = "finished"
            self._advance()
            self.condition.notify_all()


@dataclass(slots=True)
class TurnAdmission:
    turn: PersonalTurnContext
    consumed_as_follow_up: bool
    lease: PersonalTurnLease | None = None
    skipped_busy: bool = False
    cleanup_pending: bool = False


class PlatformEventSubmission:
    """Manager-owned lifecycle boundary for one official platform event."""

    def __init__(
        self,
        manager: PersonalRuntimeManager,
        reservation: PendingTurnReservation,
    ) -> None:
        self._manager = manager
        self._reservation = reservation
        self._admitted = False

    @property
    def turn(self) -> PersonalTurnContext:
        return self._reservation.turn

    def set_provider_request(self, request: ProviderRequest) -> None:
        self._reservation.turn.provider_request = request

    async def evaluate_reading_policy(
        self, observation: RuntimeObservation
    ) -> tuple[ObservationGateReason, PersonalPolicyEvaluation | None]:
        runtime = await self._manager._bind_pending_submission(self._reservation)
        return await runtime.evaluate_reading_policy(observation)

    async def admit(
        self,
        *,
        allow_follow_up: bool,
        wait_if_busy: bool = True,
    ) -> TurnAdmission:
        if self._admitted:
            raise RuntimeError("Platform event has already been admitted.")
        self._admitted = True
        return await self._manager._bind_and_admit(
            self._reservation,
            allow_follow_up=allow_follow_up,
            wait_if_busy=wait_if_busy,
        )


class RuntimeObservationEventSubmission(PlatformEventSubmission):
    """Manager-owned lifecycle boundary for one runtime observation event."""

    async def admit(self, *, wait_if_busy: bool = True) -> TurnAdmission:
        return await super().admit(
            allow_follow_up=False,
            wait_if_busy=wait_if_busy,
        )


class _TurnAdmissionGate:
    """Give normal platform turns priority over delayed background turns."""

    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._active = False
        self._normal_waiters = 0

    async def acquire(
        self,
        *,
        delayed: bool = False,
        max_normal_waiters: int | None = None,
    ) -> None:
        async with self._condition:
            if delayed:
                await self._condition.wait_for(
                    lambda: not self._active and self._normal_waiters == 0
                )
                self._active = True
                return

            if (
                max_normal_waiters is not None
                and self._normal_waiters >= max_normal_waiters
            ):
                raise asyncio.QueueFull
            self._normal_waiters += 1
            try:
                await self._condition.wait_for(lambda: not self._active)
                self._active = True
            finally:
                self._normal_waiters -= 1
                self._condition.notify_all()

    async def try_acquire(self) -> bool:
        """Acquire immediately without overtaking an active or queued turn."""
        async with self._condition:
            if self._active or self._normal_waiters:
                return False
            self._active = True
            return True

    async def release(self) -> None:
        async with self._condition:
            if not self._active:
                raise RuntimeError("Personal Runtime turn admission is not active")
            self._active = False
            self._condition.notify_all()

    def locked(self) -> bool:
        return self._active


class PersonalTurnLease:
    def __init__(
        self,
        manager: PersonalRuntimeManager,
        runtime: PersonalSessionRuntime,
        reservation: PendingTurnReservation,
        follow_up_capture: _FollowUpCapture | None,
        follow_up_activated: bool,
    ) -> None:
        self.manager = manager
        self.runtime = runtime
        self.reservation = reservation
        self.follow_up_capture = follow_up_capture
        self.follow_up_activated = follow_up_activated
        self.released = False

    async def release(self) -> None:
        if self.released:
            return
        self.released = True
        feedback: CompletionFeedback | None = None
        try:
            if self.follow_up_capture is not None:
                await self.runtime.follow_ups.finalize(
                    self.follow_up_capture,
                    activated=self.follow_up_activated,
                    consumed_marked=False,
                )
        finally:
            try:
                close_interaction_turn_output(
                    self.reservation.turn.event, reason="turn_cleanup"
                )
                scope = self.reservation.turn.state.execution_scope
                try:
                    await scope.close()
                finally:
                    pending = scope.unfinished_tasks()
                    self.runtime.track_cleanup_tasks(pending)
                    if pending:
                        logger.warning(
                            "Personal Runtime turn cleanup pending: turn_id=%s session_id=%s tasks=%s",
                            self.reservation.turn.turn_id,
                            self.runtime.key.audience_key,
                            [task.get_name() for task in pending],
                        )
                    if scope.resource_cleanup_unknown:
                        self.runtime._resource_cleanup_unknown = True
            finally:
                deadline = self.reservation.turn.state.deadline
                try:
                    if deadline is not None and deadline.expired():
                        logger.debug(
                            "Skipping Personal Runtime completion feedback after "
                            "turn deadline: turn_id=%s",
                            self.reservation.turn.turn_id,
                        )
                    else:
                        feedback_context = (
                            deadline.enforce("completion_feedback")
                            if deadline is not None
                            else nullcontext(None)
                        )
                        async with feedback_context:
                            feedback = _build_completion_feedback(self.reservation.turn)
                            await self.runtime.apply_completion_feedback(
                                feedback,
                                turn=self.reservation.turn,
                            )
                except TurnDeadlineExceeded:
                    logger.warning(
                        "Personal Runtime completion feedback reached turn deadline: "
                        "turn_id=%s",
                        self.reservation.turn.turn_id,
                    )
                except Exception:
                    logger.exception(
                        "Personal Runtime completion feedback failed: turn_id=%s",
                        self.reservation.turn.turn_id,
                    )
                finally:
                    self.manager._complete_group_conversation_turn(
                        self.runtime,
                        self.reservation.turn,
                        feedback=feedback,
                    )
                    if self.runtime._active_turn_context is self.reservation.turn:
                        self.runtime.active_turn_id = None
                        self.runtime._active_turn_context = None
                        self.runtime._active_turn_task = None
                    self.runtime.touch()
                    self.reservation.transition(PendingTurnState.SETTLED)
                    await self.runtime.turn_lock.release()


class PersonalSessionRuntime:
    def __init__(
        self,
        key: PersonalRuntimeKey,
        *,
        max_pending_observations: int = DEFAULT_MAX_PENDING_OBSERVATIONS,
        observation_debounce_seconds: float = DEFAULT_OBSERVATION_DEBOUNCE_SECONDS,
        observation_gate_settings: ObservationGateSettings | None = None,
        state_repository: PersonalStateRepository | None = None,
        persistent_state: PersonalPersistentState | None = None,
        state_restore_pending: bool = False,
        persona_resolution: PersonaResolution | None = None,
        persona_context_seed: PersonaContextSeed | None = None,
        persona_definition: PersonaDefinition | None = None,
    ) -> None:
        now = time.time()
        self.key = key
        self.persona_resolution = persona_resolution
        self.persona_context_seed = persona_context_seed
        self.persona_definition = persona_definition
        self.turn_lock = _TurnAdmissionGate()
        self.active_turn_id: str | None = None
        self._active_turn_context: PersonalTurnContext | None = None
        self._active_turn_task: asyncio.Task[Any] | None = None
        self._pending_cleanup_tasks: set[asyncio.Task[Any]] = set()
        self._resource_cleanup_unknown = False
        self._abort_task: asyncio.Task[Any] | None = None
        self._platform_abort_unknown = False
        self.bound_turn_count = 0
        self.follow_ups = _FollowUpCoordinator()
        self.state = PersonalState()
        if persistent_state is not None:
            self.state.restore_persistent(persistent_state)
            self.state.mark_idle(now=now)
        self._state_repository = state_repository
        self._state_restore_pending = state_restore_pending
        self._state_persistence_lock = asyncio.Lock()
        self._persistent_state_dirty = False
        self.last_completion_feedback: CompletionFeedback | None = None
        self.observation_inbox = ObservationInbox(max_pending=max_pending_observations)
        self._coalesced_material_fingerprints: OrderedDict[
            tuple[str, str, str], tuple[str, asyncio.Event | None]
        ] = OrderedDict()
        self.observation_debounce_seconds = observation_debounce_seconds
        self.observation_gate_settings = (
            observation_gate_settings or ObservationGateSettings()
        )
        if state_restore_pending:
            self.observation_gate_settings = replace(
                self.observation_gate_settings, state_available=False
            )
        self.observation_evaluation_task: asyncio.Task[None] | None = None
        self.last_observation_batch: ObservationBatch | None = None
        self._active_observation_batch: ObservationBatch | None = None
        self.last_observation_gate_result: ObservationGateResult | None = None
        self.last_personal_policy_evaluation: PersonalPolicyEvaluation | None = None
        self._personal_policy_agent: PersonalPolicyAgent | None = None
        self._personal_action_handler: (
            Callable[
                [PersonalSessionRuntime, PersonalActionIntent],
                Awaitable[Any],
            ]
            | None
        ) = None
        self._plugin_context: Any | None = None
        self._runtime_config: Mapping[str, Any] = {}
        self._interaction_config = InteractionAgentConfig()
        self._observation_batch_due_at: float | None = None
        self._observation_reschedule_requested = False
        self.next_observation_wake_at: float | None = None
        self._observation_wake_scheduler: ObservationWakeScheduler | None = None
        self._closing = False
        self.created_at = now
        self.last_access_at = now
        self.idle_since: float | None = now

    @property
    def cleanup_blocked(self) -> bool:
        return bool(
            self._pending_cleanup_tasks
            or self._abort_task
            or self._platform_abort_unknown
            or self._resource_cleanup_unknown
        )

    def track_cleanup_tasks(self, tasks: tuple[asyncio.Task[Any], ...]) -> None:
        for task in tasks:
            self._pending_cleanup_tasks.add(task)

            def settled(done: asyncio.Task[Any]) -> None:
                self._pending_cleanup_tasks.discard(done)
                if not done.cancelled() and done.exception() is None:
                    return
                if done.get_name().startswith("executor-cleanup:"):
                    self._resource_cleanup_unknown = True

            task.add_done_callback(settled)

    def touch(self, *, now: float | None = None) -> None:
        self.last_access_at = time.time() if now is None else now

    def bind_turn(self, *, now: float, user_input: bool = False) -> None:
        self.bound_turn_count += 1
        self.idle_since = None
        self.touch(now=now)
        if user_input:
            self._withdraw_observations_on_user_input()

    def _withdraw_observations_on_user_input(self) -> None:
        pending = self.observation_inbox.pending_observations
        active = (
            self._active_observation_batch.observations
            if self._active_observation_batch is not None
            else ()
        )
        observations = (*pending, *active)
        withdrawn = tuple(
            observation
            for observation in observations
            if observation.cancel_on_user_input
        )
        if not withdrawn:
            return

        for observation in withdrawn:
            if observation.cancel_event is not None:
                observation.cancel_event.set()

        pending_ids = tuple(
            observation.observation_id
            for observation in pending
            if observation.cancel_on_user_input
        )
        self.observation_inbox.discard(pending_ids)
        self._settle_discarded_observation_material()
        self.state.set_pending_observation_count(self.observation_inbox.pending_count)
        if self.observation_inbox.pending_count == 0:
            self._clear_observation_wake()
            task = self.observation_evaluation_task
            if (
                self._active_observation_batch is None
                and task is not None
                and not task.done()
                and task is not asyncio.current_task()
            ):
                task.cancel()
        logger.debug(
            "Personal Runtime observations withdrawn on user input: "
            "runtime_key_hash=%s count=%s pending_count=%s",
            _runtime_key_hash(self.key),
            len(withdrawn),
            self.observation_inbox.pending_count,
        )

    def settle_turn(self, *, now: float) -> None:
        self.bound_turn_count = max(0, self.bound_turn_count - 1)
        self.touch(now=now)
        if (
            not self.has_active_conversational_work()
            and self.observation_inbox.pending_count > 0
        ):
            self._clear_observation_wake()
            self._ensure_observation_evaluation_task()
        if self.is_idle():
            self.idle_since = now
            self.state.mark_idle(now=now)

    async def apply_completion_feedback(
        self,
        feedback: CompletionFeedback,
        *,
        turn: PersonalTurnContext,
    ) -> None:
        completed_at = feedback.output_completed_at or time.time()
        usage_day = (
            self.observation_gate_settings.local_datetime(completed_at)
            .date()
            .isoformat()
            if feedback.action_id
            else None
        )
        persistent_state_changed = self.state.apply_completion_feedback(
            feedback,
            reply_cooldown_seconds=(
                self._interaction_config.personal_runtime_reply_cooldown_seconds
            ),
            usage_day=usage_day,
            scene=str(turn.event.get_extra("_proactive_scene", "daily")),
        )
        self.last_completion_feedback = feedback
        if feedback.action_id and feedback.delivery_status in {
            PersonalDeliveryStatus.FAILED,
            PersonalDeliveryStatus.CANCELLED,
        }:
            self.state.defer_actions_until(time.time() + 30)
            persistent_state_changed = True
        if persistent_state_changed or self._persistent_state_dirty:
            self._persistent_state_dirty = True
            await self._persist_state()

    def configure_personal_policy(
        self,
        *,
        agent: PersonalPolicyAgent,
        plugin_context: Any,
        runtime_config: Mapping[str, Any],
        interaction_config: InteractionAgentConfig,
        gate_settings: ObservationGateSettings,
        action_handler: Callable[
            [PersonalSessionRuntime, PersonalActionIntent],
            Awaitable[Any],
        ]
        | None,
    ) -> None:
        self._personal_policy_agent = agent
        self._personal_action_handler = action_handler
        self._plugin_context = plugin_context
        self._runtime_config = dict(runtime_config)
        self._interaction_config = interaction_config
        self.observation_gate_settings = gate_settings

    def bind_observation_wake_scheduler(
        self,
        scheduler: ObservationWakeScheduler | None,
    ) -> None:
        if scheduler is self._observation_wake_scheduler:
            return
        self._observation_wake_scheduler = scheduler
        if self.next_observation_wake_at is not None and scheduler is not None:
            scheduler.schedule(self.key, self.next_observation_wake_at)

    def submit_observation(
        self,
        observation: RuntimeObservation,
        *,
        now: float,
    ) -> ObservationAdmissionResult:
        material_revision = self._material_revision_for_observation(
            observation,
            now=now,
        )
        result = self.observation_inbox.admit(
            observation,
            runtime_key=self.key,
            now=now,
            material_revision=material_revision,
        )
        self._settle_discarded_observation_material()
        self.state.set_pending_observation_count(self.observation_inbox.pending_count)
        if not result.admitted:
            return result

        logger.debug(
            "Personal Runtime observation admitted: runtime_key_hash=%s "
            "observation_id=%s kind=%s status=%s pending_count=%s reasons=%s",
            _runtime_key_hash(self.key),
            result.observation_id,
            observation.kind,
            result.status.value,
            result.pending_count,
            ",".join(result.reason_codes),
        )
        self._remember_observation_material(observation)
        self.idle_since = None
        self.touch(now=now)
        self.state.record_observation(
            occurred_at=observation.occurred_at,
            pending_count=self.observation_inbox.pending_count,
        )
        self._clear_observation_wake()
        task_created = self._ensure_observation_evaluation_task(
            observation.observation_id
        )
        return replace(result, evaluation_task_created=task_created)

    def _material_revision_for_observation(
        self,
        observation: RuntimeObservation,
        *,
        now: float,
    ) -> int | None:
        if not observation.is_current(now):
            return None
        identity = observation.coalesce_identity
        if identity is None:
            return self.state.record_material_change()
        fingerprint = _stable_observation_payload_fingerprint(observation.payload)
        if self._coalesced_material_fingerprints.get(identity) == (
            fingerprint,
            observation.cancel_event,
        ):
            return None
        return self.state.record_material_change()

    def _remember_observation_material(
        self,
        observation: RuntimeObservation,
    ) -> None:
        identity = observation.coalesce_identity
        if identity is None:
            return
        self._coalesced_material_fingerprints[identity] = (
            _stable_observation_payload_fingerprint(observation.payload),
            observation.cancel_event,
        )
        self._coalesced_material_fingerprints.move_to_end(identity)
        while (
            len(self._coalesced_material_fingerprints)
            > MAX_COALESCED_MATERIAL_FINGERPRINTS
        ):
            self._coalesced_material_fingerprints.popitem(last=False)

    def _settle_discarded_observation_material(self) -> None:
        revisions = self.observation_inbox.take_discarded_material_revisions()
        if revisions:
            self.state.settle_material_revisions(revisions)

    def _settle_observation_batch(self, batch: ObservationBatch) -> int:
        return self.state.settle_material_revisions(
            material.revision for material in batch.material_by_observation_id.values()
        )

    def _ensure_observation_evaluation_task(
        self,
        observation_id: str | None = None,
        *,
        delay_seconds: float | None = None,
    ) -> bool:
        if self._closing:
            return False
        task = self.observation_evaluation_task
        if task is not None and not task.done():
            self._observation_reschedule_requested = True
            return False
        self._observation_reschedule_requested = False
        self._observation_batch_due_at = asyncio.get_running_loop().time() + (
            self.observation_debounce_seconds
            if delay_seconds is None
            else max(0.0, delay_seconds)
        )
        self.observation_evaluation_task = asyncio.create_task(
            self._evaluate_observations(),
            name=(
                "personal_runtime_observation"
                if observation_id is None
                else f"personal_runtime_observation_{observation_id[:12]}"
            ),
        )
        return True

    def wake_observations(self) -> bool:
        """Re-evaluate retained facts after a lifecycle-owned wake deadline."""
        self.next_observation_wake_at = None
        if self._closing or self.observation_inbox.pending_count == 0:
            return False
        return self._ensure_observation_evaluation_task(delay_seconds=0.0)

    def _schedule_observation_wake_at(self, due_at: float | None) -> None:
        if due_at is None or self._closing:
            return
        normalized_due_at = max(time.time(), float(due_at))
        current_due_at = self.next_observation_wake_at
        if current_due_at is not None and current_due_at <= normalized_due_at:
            return
        self.next_observation_wake_at = normalized_due_at
        if self._observation_wake_scheduler is not None:
            self._observation_wake_scheduler.schedule(self.key, normalized_due_at)

    def _clear_observation_wake(self) -> None:
        if self.next_observation_wake_at is None:
            return
        self.next_observation_wake_at = None
        if self._observation_wake_scheduler is not None:
            self._observation_wake_scheduler.cancel(self.key)

    async def _evaluate_observations(self) -> None:
        current_task = asyncio.current_task()
        gate_result: ObservationGateResult | None = None
        wake_at: float | None = None
        batch: ObservationBatch | None = None
        try:
            loop = asyncio.get_running_loop()
            due_at = self._observation_batch_due_at
            if due_at is None:
                return
            await asyncio.sleep(max(0.0, due_at - loop.time()))
            closed_at = time.time()
            batch = self.observation_inbox.drain(
                runtime_key=self.key,
                closed_at=closed_at,
            )
            self._active_observation_batch = batch
            self._settle_discarded_observation_material()
            self.state.set_pending_observation_count(
                self.observation_inbox.pending_count
            )
            if batch is not None:
                self.last_observation_batch = batch
                logger.debug(
                    "Personal Runtime observation batch closed: "
                    "runtime_key_hash=%s batch_id=%s material_revision=%s "
                    "observation_count=%s material_count=%s",
                    _runtime_key_hash(self.key),
                    batch.batch_id,
                    batch.material_revision,
                    len(batch.observations),
                    batch.material_count,
                )
                state_snapshot = self.state.snapshot()
                binding = self._plugin_context.get_proactive_schedule(
                    self.key.audience_key
                )
                scene = binding.mode if binding is not None else "daily"
                state_snapshot = replace(
                    state_snapshot,
                    daily_proactive_outputs=self.state.proactive_outputs_by_scene.get(
                        scene, 0
                    ),
                )
                if binding is not None and scene == "live":
                    state_snapshot = replace(
                        state_snapshot,
                        reply_cooldown_until=(
                            state_snapshot.last_expression_at
                            + binding.reply_cooldown_seconds
                            if state_snapshot.last_expression_at is not None
                            else None
                        ),
                    )
                features = ObservationFeatureBuilder.build(
                    batch,
                    state=state_snapshot,
                    runtime_busy=(
                        self.has_active_conversational_work()
                        or output_target_busy(
                            self._plugin_context, self.key.audience_key
                        )
                    ),
                    settings=self.observation_gate_settings,
                    evaluated_at=closed_at,
                )
                gate_result = DeterministicObservationGate.evaluate(
                    batch,
                    state=state_snapshot,
                    features=features,
                    settings=self.observation_gate_settings,
                    evaluated_at=closed_at,
                )
                self.last_observation_gate_result = gate_result
                self.state.record_gate_result(gate_result.reason_code.value)
                logger.debug(
                    "Personal Runtime observation gate resolved: "
                    "runtime_key_hash=%s batch_id=%s disposition=%s reason=%s "
                    "material_revision=%s",
                    _runtime_key_hash(self.key),
                    batch.batch_id,
                    gate_result.disposition.value,
                    gate_result.reason_code.value,
                    batch.material_revision,
                )
                if gate_result.disposition is ObservationGateDisposition.HOLD:
                    self.observation_inbox.restore(
                        batch,
                        hold_reason=gate_result.reason_code.value,
                    )
                    self._settle_discarded_observation_material()
                    self.state.set_pending_observation_count(
                        self.observation_inbox.pending_count
                    )
                    wake_at = self._hold_wake_at(
                        gate_result,
                        state_snapshot=state_snapshot,
                    )
                elif gate_result.disposition is ObservationGateDisposition.EVALUATE:
                    wake_at = await self._evaluate_personal_policy(
                        batch,
                        gate_result=gate_result,
                        state_snapshot=state_snapshot,
                    )
                else:
                    self._settle_observation_batch(batch)
            self.touch(now=closed_at)
        finally:
            if self._active_observation_batch is batch:
                self._active_observation_batch = None
            reschedule_requested = self._observation_reschedule_requested
            self._observation_reschedule_requested = False
            if self.observation_evaluation_task is current_task:
                self.observation_evaluation_task = None
            self._observation_batch_due_at = None
            should_reschedule = (
                not self._closing
                and reschedule_requested
                and self.observation_inbox.pending_count > 0
                and (
                    gate_result is None
                    or gate_result.disposition is not ObservationGateDisposition.HOLD
                    or (
                        gate_result.reason_code is ObservationGateReason.RUNTIME_BUSY
                        and not self.has_active_conversational_work()
                    )
                )
            )
            if wake_at is not None and self.observation_inbox.pending_count > 0:
                self._schedule_observation_wake_at(wake_at)
            elif should_reschedule:
                self._ensure_observation_evaluation_task()
            now = time.time()
            if self.is_idle():
                self.idle_since = now
                self.state.mark_idle(now=now)

    async def _await_observation_work(
        self,
        batch: ObservationBatch,
        work: Callable[[], Awaitable[Any]],
        *,
        owns_turn: bool = False,
    ) -> Any:
        guarded = batch.observations
        if not all(o.is_current(time.time()) for o in guarded):
            raise _ObservationWorkCancelled
        for observation in guarded:
            if observation.source.startswith(
                "plugin_sensor:"
            ) and not await self._plugin_context.is_runtime_observation_source_admitted(
                observation
            ):
                raise _ObservationWorkCancelled
        task = asyncio.create_task(work(), name=f"observation-work:{batch.batch_id}")
        waiters = [
            asyncio.create_task(event.wait())
            for event in {o.cancel_event for o in guarded if o.cancel_event is not None}
        ]
        expires = [o.expires_at for o in guarded if o.expires_at is not None]
        timeout = max(0.0, min(expires) - time.time()) if expires else None
        try:
            await asyncio.wait(
                [task, *waiters], timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if task.done() and all(o.is_current(time.time()) for o in guarded):
                return await task
            active = self._active_turn_context
            output = getattr(active.event, "_runtime_output", None) if active else None
            if owns_turn and output is not None and output.started:
                # A scene change discards pending opportunities, but does not
                # interrupt speech already handed to the frontend. User input
                # still preempts through the ordinary active-turn cancellation.
                return await task
            raise _ObservationWorkCancelled
        finally:
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)
            if not task.done():
                task.cancel()
                _, pending = await asyncio.wait({task}, timeout=1.0)
                if pending:
                    if owns_turn:
                        self.track_cleanup_tasks((task,))
                    else:
                        # Policy owns no visible turn or output lease. A provider
                        # slow to cancel must not block new user dialogue.
                        task.add_done_callback(
                            lambda done: None if done.cancelled() else done.exception()
                        )
            # Retrieve any exception even when invalidation won the race.
            if task.done() and not task.cancelled():
                task.exception()

    async def evaluate_reading_policy(
        self, observation: RuntimeObservation
    ) -> tuple[ObservationGateReason, PersonalPolicyEvaluation | None]:
        """Evaluate a displayed passage without acquiring the output turn lease."""
        if (
            self.cleanup_blocked
            or self.turn_lock.locked()
            or self.bound_turn_count > 1
            or (
                self.observation_evaluation_task is not None
                and not self.observation_evaluation_task.done()
            )
        ):
            return ObservationGateReason.RUNTIME_BUSY, None
        evaluated_at = time.time()
        state = self.state.snapshot()
        batch = ObservationBatch.create(
            runtime_key=self.key,
            opened_at=observation.occurred_at,
            closed_at=evaluated_at,
            observations=(observation,),
            material_by_observation_id={
                observation.observation_id: ObservationMaterial(
                    revision=state.last_settled_material_revision + 1,
                    occurred_at=observation.occurred_at,
                ),
            },
        )
        settings = self.observation_gate_settings
        features = ObservationFeatureBuilder.build(
            batch,
            state=state,
            runtime_busy=False,
            settings=settings,
            evaluated_at=evaluated_at,
        )
        gate = DeterministicObservationGate.evaluate(
            batch,
            state=state,
            features=features,
            settings=settings,
            evaluated_at=evaluated_at,
        )
        if gate.disposition is not ObservationGateDisposition.EVALUATE:
            return gate.reason_code, None
        evaluation = await self._call_personal_policy(
            batch,
            gate_result=gate,
            state_snapshot=state,
        )
        if evaluation is not None:
            self._record_personal_policy_evaluation(evaluation)
        return gate.reason_code, evaluation

    async def _call_personal_policy(
        self,
        batch: ObservationBatch,
        *,
        gate_result: ObservationGateResult,
        state_snapshot: PersonalStateSnapshot,
    ) -> PersonalPolicyEvaluation | None:
        agent = self._personal_policy_agent
        plugin_context = self._plugin_context
        if agent is None or plugin_context is None:
            return None

        async def record_provider_call() -> None:
            usage_day = (
                self.observation_gate_settings.local_datetime(time.time())
                .date()
                .isoformat()
            )
            self.state.record_policy_call(usage_day=usage_day)
            self._persistent_state_dirty = True
            await self._persist_state()

        return await agent.evaluate(
            runtime_key=self.key,
            batch=batch,
            gate_result=gate_result,
            state=state_snapshot,
            persona_resolution=self.persona_resolution,
            persona_context_seed=self.persona_context_seed,
            persona_definition=self.persona_definition,
            gate_settings=self.observation_gate_settings,
            plugin_context=plugin_context,
            runtime_config=self._runtime_config,
            interaction_config=self._interaction_config,
            on_provider_call_started=record_provider_call,
        )

    def _record_personal_policy_evaluation(
        self,
        evaluation: PersonalPolicyEvaluation,
    ) -> None:
        self.last_personal_policy_evaluation = evaluation
        self.state.record_policy_action(evaluation.decision.action.value)
        logger.info(
            "Personal Policy evaluation: config_id=%s persona_id=%s "
            "batch_id=%s status=%s action=%s reason=%s failure=%s "
            "provider_call_started=%s selected_slots=%s",
            self.key.config_id,
            self.key.persona_id,
            evaluation.batch_id,
            evaluation.status.value,
            evaluation.decision.action.value,
            evaluation.decision.reason_code.value,
            evaluation.failure_code or "",
            evaluation.provider_call_started,
            ",".join(evaluation.selected_slot_names),
        )

    async def _evaluate_personal_policy(
        self,
        batch: ObservationBatch,
        *,
        gate_result: ObservationGateResult,
        state_snapshot: PersonalStateSnapshot,
    ) -> float | None:

        try:
            evaluation = await self._await_observation_work(
                batch,
                lambda: self._call_personal_policy(
                    batch,
                    gate_result=gate_result,
                    state_snapshot=state_snapshot,
                ),
            )
        except _ObservationWorkCancelled:
            # Keep unrelated facts, but never restore the withdrawn source's fact.
            self.observation_inbox.restore(batch, hold_reason="source_cancelled")
            self._settle_discarded_observation_material()
            self.state.set_pending_observation_count(
                self.observation_inbox.pending_count
            )
            logger.debug(
                "Personal Policy observation withdrawn: batch_id=%s", batch.batch_id
            )
            return time.time() if self.observation_inbox.pending_count else None
        except asyncio.CancelledError:
            raise
        except Exception:
            self._settle_observation_batch(batch)
            logger.exception(
                "Personal Policy evaluation failed: config_id=%s persona_id=%s "
                "batch_id=%s",
                self.key.config_id,
                self.key.persona_id,
                batch.batch_id,
            )
            return None
        if evaluation is None:
            self._settle_observation_batch(batch)
            return None
        self._record_personal_policy_evaluation(evaluation)
        plan = PersonalActionCoordinator.plan(
            decision=evaluation.decision,
            batch=batch,
            evaluated_at=evaluation.evaluated_at,
            minimum_defer_seconds=(
                self._interaction_config.personal_runtime_no_action_cooldown_seconds
            ),
        )
        if plan.defer_until is not None:
            self.observation_inbox.restore(batch, hold_reason="defer")
            self._settle_discarded_observation_material()
            self.state.set_pending_observation_count(
                self.observation_inbox.pending_count
            )
            if self.state.defer_actions_until(plan.defer_until):
                self._persistent_state_dirty = True
                try:
                    await self._persist_state()
                except Exception:
                    logger.exception(
                        "Personal Policy defer persistence failed: "
                        "config_id=%s persona_id=%s batch_id=%s",
                        self.key.config_id,
                        self.key.persona_id,
                        batch.batch_id,
                    )
            logger.info(
                "Personal Policy deferred action: config_id=%s persona_id=%s "
                "batch_id=%s not_before=%s",
                self.key.config_id,
                self.key.persona_id,
                batch.batch_id,
                plan.defer_until,
            )
            return plan.defer_until
        intent = plan.intent
        if intent is None:
            self._settle_observation_batch(batch)
            return None
        if (
            self.has_active_conversational_work()
            or self.state.last_user_activity_at != state_snapshot.last_user_activity_at
            or self.state.last_expression_at != state_snapshot.last_expression_at
        ):
            self._settle_observation_batch(batch)
            logger.debug(
                "Personal action suppressed: reason=context_changed batch_id=%s",
                batch.batch_id,
            )
            return None
        settled_revision = self._settle_observation_batch(batch)
        logger.info(
            "Personal Policy expression dispatch: config_id=%s persona_id=%s "
            "batch_id=%s action_id=%s settled_material_revision=%s",
            self.key.config_id,
            self.key.persona_id,
            batch.batch_id,
            intent.action_id,
            settled_revision,
        )
        handler = self._personal_action_handler
        if handler is None:
            logger.warning(
                "Personal Policy action skipped; no action handler is bound: "
                "config_id=%s persona_id=%s batch_id=%s",
                self.key.config_id,
                self.key.persona_id,
                batch.batch_id,
            )
            return None
        try:
            await self._await_observation_work(
                batch, lambda: handler(self, intent), owns_turn=True
            )
        except _ObservationWorkCancelled:
            logger.debug(
                "Personal Policy expression withdrawn: batch_id=%s", batch.batch_id
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Personal Policy action failed: config_id=%s persona_id=%s "
                "batch_id=%s action_id=%s",
                self.key.config_id,
                self.key.persona_id,
                batch.batch_id,
                intent.action_id,
            )
        return None

    def _hold_wake_at(
        self,
        gate_result: ObservationGateResult,
        *,
        state_snapshot: PersonalStateSnapshot,
    ) -> float | None:
        reason = gate_result.reason_code
        if reason is ObservationGateReason.STATE_RESTORE_PENDING:
            return gate_result.evaluated_at + OBSERVATION_RECOVERY_RETRY_SECONDS
        if reason is ObservationGateReason.RUNTIME_BUSY:
            return gate_result.evaluated_at + 5
        if reason is ObservationGateReason.QUIET_HOURS:
            return self.observation_gate_settings.quiet_hours_end_at(
                gate_result.evaluated_at
            )
        if reason is ObservationGateReason.REPLY_COOLDOWN:
            return state_snapshot.reply_cooldown_until
        if reason is ObservationGateReason.NO_ACTION_COOLDOWN:
            return state_snapshot.no_action_cooldown_until
        return None

    async def close(self) -> None:
        self._closing = True
        task = self.observation_evaluation_task
        if task is not None and not task.done():
            task.cancel()
            _, pending = await asyncio.wait({task}, timeout=1.0)
            if pending:
                self.track_cleanup_tasks((task,))
                logger.warning(
                    "Personal Runtime observation did not stop during shutdown: audience=%s",
                    self.key.audience_key,
                )
        self.observation_evaluation_task = None
        self._observation_batch_due_at = None
        self._observation_reschedule_requested = False
        self._clear_observation_wake()
        self.observation_inbox.clear()
        self.state.set_pending_observation_count(0)
        try:
            await self._persist_state()
        except Exception:
            logger.exception(
                "Personal Runtime final state persistence failed: config_id=%s "
                "persona_id=%s audience=%s",
                self.key.config_id,
                self.key.persona_id,
                self.key.audience_key,
            )

    async def ensure_state_restored(self) -> None:
        if not self._state_restore_pending:
            return
        async with self._state_persistence_lock:
            if not self._state_restore_pending:
                return
            if self._state_repository is None:
                raise RuntimeError("Personal Runtime state repository is unavailable")
            stored = await self._state_repository.load(self.key)
            if stored is not None:
                self.state.restore_persistent(stored)
            self._state_restore_pending = False
            self.observation_gate_settings = replace(
                self.observation_gate_settings, state_available=True
            )

    async def _persist_state(self) -> None:
        if self._state_repository is None:
            self._persistent_state_dirty = False
            return
        # Never replace an unread persisted state with an empty local snapshot.
        await self.ensure_state_restored()
        async with self._state_persistence_lock:
            while self._persistent_state_dirty:
                snapshot = self.state.persistent_snapshot()
                self._persistent_state_dirty = False
                try:
                    await self._state_repository.save(self.key, snapshot)
                except Exception:
                    self._persistent_state_dirty = True
                    raise

    def snapshot(self) -> PersonalSessionRuntimeSnapshot:
        return PersonalSessionRuntimeSnapshot(
            key=self.key,
            active_turn_id=self.active_turn_id,
            bound_turn_count=self.bound_turn_count,
            created_at=self.created_at,
            last_access_at=self.last_access_at,
            idle_since=self.idle_since,
            state=self.state.snapshot(),
            last_completion_feedback=self.last_completion_feedback,
            observation_evaluation_active=(
                self.observation_evaluation_task is not None
                and not self.observation_evaluation_task.done()
            ),
            observation_overflow_drop_count=(
                self.observation_inbox.overflow_drop_count
            ),
            observation_expired_drop_count=self.observation_inbox.expired_drop_count,
            next_observation_wake_at=self.next_observation_wake_at,
            last_observation_batch=self.last_observation_batch,
            last_observation_gate_result=self.last_observation_gate_result,
            last_personal_policy_evaluation=self.last_personal_policy_evaluation,
        )

    async def admit(
        self,
        manager: PersonalRuntimeManager,
        reservation: PendingTurnReservation,
        *,
        allow_follow_up: bool,
        wait_if_busy: bool,
    ) -> TurnAdmission:
        turn = reservation.turn
        event = turn.event
        if self.cleanup_blocked or manager.has_blocked_output_target(self.key):
            reservation.transition(PendingTurnState.SETTLED)
            return TurnAdmission(
                turn=turn, consumed_as_follow_up=False, cleanup_pending=True
            )
        delayed_admission = bool(
            event.get_extra("_personal_runtime_delayed_admission", False)
        )
        queue_follow_ups = (
            self._interaction_config.personal_runtime_follow_up_mode == "queue"
        )
        interrupted_core = (
            wait_if_busy
            and not queue_follow_ups
            and not isinstance(event, RuntimeObservationEvent)
            and await self._interrupt_active_core_turn_for_new_input(
                turn.state.deadline
            )
        )
        # A message that supersedes Core starts a fresh turn. Do not feed it
        # into the old executor's supplemental-input channel first.
        capture = (
            self.follow_ups.try_capture(event)
            if allow_follow_up and not interrupted_core and not queue_follow_ups
            else None
        )
        deadline = turn.state.deadline
        queue_context = (
            deadline.enforce("session_queue")
            if deadline is not None
            else nullcontext(None)
        )
        follow_up_activated = False
        lock_acquired = False
        group_owner_activated = False

        async def finalize_capture(*, consumed_marked: bool) -> None:
            nonlocal capture
            current_capture = capture
            capture = None
            if current_capture is not None:
                await self.follow_ups.finalize(
                    current_capture,
                    activated=follow_up_activated,
                    consumed_marked=consumed_marked,
                )

        try:
            async with queue_context:
                if capture is not None:
                    consumed, follow_up_activated = await self.follow_ups.prepare(
                        capture
                    )
                    if consumed:
                        await finalize_capture(consumed_marked=True)
                        reservation.transition(PendingTurnState.SETTLED)
                        return TurnAdmission(
                            turn=turn,
                            consumed_as_follow_up=True,
                        )

                reservation.transition(PendingTurnState.QUEUED)
                if wait_if_busy:
                    await self.turn_lock.acquire(
                        delayed=delayed_admission,
                        max_normal_waiters=(
                            MAX_QUEUED_PLATFORM_TURNS
                            if queue_follow_ups and not delayed_admission
                            else None
                        ),
                    )
                    lock_acquired = True
                else:
                    lock_acquired = await self.turn_lock.try_acquire()
                    if not lock_acquired:
                        await finalize_capture(consumed_marked=False)
                        return TurnAdmission(
                            turn=turn,
                            consumed_as_follow_up=False,
                            skipped_busy=True,
                        )

                if self.cleanup_blocked or manager.has_blocked_output_target(self.key):
                    await finalize_capture(consumed_marked=False)
                    reservation.transition(PendingTurnState.SETTLED)
                    await self.turn_lock.release()
                    lock_acquired = False
                    return TurnAdmission(
                        turn=turn, consumed_as_follow_up=False, cleanup_pending=True
                    )

            reservation.transition(PendingTurnState.ACTIVE)
            if turn.state.deadline is None:
                turn.state.deadline = TurnDeadlineBudget.start(
                    self._interaction_config.turn_timeout
                )
            turn.previous_expression_fingerprint = (
                self.state.last_expression_fingerprint
            )
            self.active_turn_id = turn.turn_id
            self._active_turn_context = turn
            self._active_turn_task = asyncio.current_task()
            manager._activate_group_conversation_turn(self, turn)
            group_owner_activated = True
            user_activity_at = (
                None
                if is_group_reply_candidate(event)
                else self._turn_user_activity_at(turn)
            )
            self.touch()
            if self.state.mark_turn_active(user_activity_at=user_activity_at):
                self._persistent_state_dirty = True
            admission = TurnAdmission(
                turn=turn,
                consumed_as_follow_up=False,
                lease=PersonalTurnLease(
                    manager,
                    self,
                    reservation,
                    capture,
                    follow_up_activated,
                ),
            )
            capture = None
            lock_acquired = False
            return admission
        except BaseException:
            if lock_acquired:
                if group_owner_activated:
                    manager._complete_group_conversation_turn(
                        self,
                        turn,
                        feedback=None,
                    )
                self.active_turn_id = None
                self._active_turn_context = None
                self._active_turn_task = None
                await self.turn_lock.release()
            await finalize_capture(consumed_marked=False)
            raise

    async def _interrupt_active_core_turn_for_new_input(
        self, deadline: TurnDeadlineBudget | None
    ) -> bool:
        """Stop an active Core turn before a new platform message queues.

        Personal remains the session's single admission owner, but a new user
        message must be able to supersede a long-running Core task.  Internal
        runtime observations deliberately do not use this path: proactive
        output work must retain the existing serialized policy.
        """

        active_turn = self._active_turn_context
        if active_turn is None or active_turn.state.execution_scope.closed:
            return False
        active_event = active_turn.event
        head = get_core_execution_head(active_event)
        if head is None or head.terminal_event is not None:
            return False
        executor_id = head.executor_id or "native"
        active_task = self._active_turn_task
        if deadline is None:
            raise RuntimeError(
                "Platform input must have a deadline before Core interruption"
            )
        remaining = deadline.timeout_seconds("platform_abort")
        try:
            # Block late output before notifying a protocol adapter. The adapter
            # may await its client-side interrupt/turn-finished acknowledgement.
            active_event.set_extra("agent_stop_requested", True)
            head.cancel(
                executor_id=executor_id,
                metadata={"reason": "superseded_by_new_user_input"},
                origin=CoreCommandOrigin.PERSONAL,
            )
            self._platform_abort_unknown = True
            active_event.stop_event()
            mark_interaction_turn_cancelled(active_event)
            current_task = asyncio.current_task()
            if (
                active_task is not None
                and active_task is not current_task
                and not active_task.done()
            ):
                active_task.cancel()
            abort_task = asyncio.create_task(
                active_event.abort_visible_turn(reason="superseded_by_new_user_input")
            )
            self._abort_task = abort_task

            def settle_abort(done: asyncio.Task[Any]) -> None:
                if self._abort_task is done:
                    self._abort_task = None
                try:
                    done.result()
                except BaseException:
                    logger.warning(
                        "Personal Runtime platform abort not confirmed: session_id=%s old_turn_id=%s",
                        self.key.audience_key,
                        active_turn.turn_id,
                        exc_info=True,
                    )
                else:
                    self._platform_abort_unknown = False

            abort_task.add_done_callback(settle_abort)
            try:
                _, pending = await asyncio.wait(
                    {abort_task}, timeout=min(2.0, remaining)
                )
                if pending:
                    abort_task.cancel()
                elif abort_task.cancelled() or abort_task.exception() is not None:
                    logger.warning(
                        "Personal Runtime platform abort failed: session_id=%s old_turn_id=%s",
                        self.key.audience_key,
                        active_turn.turn_id,
                    )
            except asyncio.CancelledError:
                abort_task.cancel()
                raise
            logger.info(
                "Personal Runtime interrupted active Core turn for new input: "
                "session_id=%s old_turn_id=%s executor_id=%s",
                self.key.audience_key,
                active_turn.turn_id,
                executor_id,
            )
            return True
        except Exception:
            logger.exception(
                "Personal Runtime failed to interrupt active Core turn: "
                "session_id=%s old_turn_id=%s",
                self.key.audience_key,
                active_turn.turn_id,
            )
            return False

    @staticmethod
    def _turn_user_activity_at(turn: PersonalTurnContext) -> float | None:
        if (
            turn.input is None
            or turn.actor is None
            or not (
                turn.input.text.strip()
                or turn.input.outline.strip()
                or turn.input.components
            )
        ):
            return None
        self_id = str(turn.event.get_self_id() or "").strip()
        if self_id and turn.actor.actor_id == self_id:
            return None
        return turn.input.created_at

    def is_idle(self) -> bool:
        return (
            not self.cleanup_blocked
            and not self.has_active_conversational_work()
            and self.observation_inbox.pending_count == 0
            and not self._persistent_state_dirty
            and (
                self.observation_evaluation_task is None
                or self.observation_evaluation_task.done()
            )
        )

    def has_active_conversational_work(self) -> bool:
        return (
            self.turn_lock.locked()
            or self.active_turn_id is not None
            or self.bound_turn_count > 0
            or not self.follow_ups.is_idle()
        )


class PersonalRuntimeManager:
    def has_blocked_output_target(self, key: PersonalRuntimeKey) -> bool:
        return any(
            runtime.cleanup_blocked
            and runtime.key.audience_key == key.audience_key
            and runtime.key.privacy_scope == key.privacy_scope
            for runtime in self._sessions.values()
        )

    def __init__(
        self,
        *,
        idle_runtime_ttl_seconds: float = DEFAULT_IDLE_RUNTIME_TTL_SECONDS,
        max_idle_runtimes: int = DEFAULT_MAX_IDLE_RUNTIMES,
        max_pending_observations: int = DEFAULT_MAX_PENDING_OBSERVATIONS,
        observation_debounce_seconds: float = DEFAULT_OBSERVATION_DEBOUNCE_SECONDS,
        observation_gate_settings: ObservationGateSettings | None = None,
        state_repository: PersonalStateRepository | None = None,
    ) -> None:
        if idle_runtime_ttl_seconds < 0:
            raise ValueError("idle_runtime_ttl_seconds must be non-negative")
        if max_idle_runtimes < 0:
            raise ValueError("max_idle_runtimes must be non-negative")
        if max_pending_observations <= 0:
            raise ValueError("max_pending_observations must be positive")
        if observation_debounce_seconds < 0:
            raise ValueError("observation_debounce_seconds must be non-negative")
        self._idle_runtime_ttl_seconds = float(idle_runtime_ttl_seconds)
        self._max_idle_runtimes = int(max_idle_runtimes)
        self._max_pending_observations = int(max_pending_observations)
        self._observation_debounce_seconds = float(observation_debounce_seconds)
        self._observation_gate_settings = (
            observation_gate_settings or ObservationGateSettings()
        )
        self._sessions: dict[PersonalRuntimeKey, PersonalSessionRuntime] = {}
        self._event_sessions: weakref.WeakKeyDictionary[Any, PersonalSessionRuntime] = (
            weakref.WeakKeyDictionary()
        )
        self._plugin_context: Any | None = None
        self._personal_policy_agent = PersonalPolicyAgent()
        self._personal_expression_handler: (
            Callable[[RuntimeObservationEvent, PersonalTurnContext], Awaitable[Any]]
            | None
        ) = None
        self._observation_wake_scheduler: ObservationWakeScheduler | None = None
        self._body_reaction_queue = BodyReactionQueue()
        self._body_reaction_delivery_locks: dict[str, asyncio.Lock] = {}
        self._state_repository = state_repository
        self._configuration_resolver: Callable[[str], ConfigurationSelection] | None = (
            None
        )
        self._runtime_creation_lock = asyncio.Lock()
        self._group_conversation_owners: dict[
            _GroupConversationOwnerKey, _GroupConversationOwnerState
        ] = {}
        self._accepting = True
        self._eviction_count = 0

    def bind_plugin_context(self, plugin_context: Any) -> None:
        self._plugin_context = plugin_context

    def bind_configuration_resolver(
        self, resolver: Callable[[str], ConfigurationSelection]
    ) -> None:
        self._configuration_resolver = resolver

    def bind_personal_expression_handler(
        self,
        handler: Callable[
            [RuntimeObservationEvent, PersonalTurnContext], Awaitable[Any]
        ]
        | None,
    ) -> None:
        self._personal_expression_handler = handler

    def bind_observation_wake_scheduler(
        self,
        scheduler: ObservationWakeScheduler | None,
    ) -> None:
        self._observation_wake_scheduler = scheduler
        for runtime in self._sessions.values():
            runtime.bind_observation_wake_scheduler(scheduler)

    def bind_body_reaction_handler(self, handler: BodyReactionHandler) -> None:
        self._body_reaction_queue.bind_handler(handler)

    async def handle_body_reaction(self, request: BodyReactionRequest) -> None:
        if not isinstance(request, BodyReactionRequest):
            return
        plugin_context = self._plugin_context
        expression_handler = self._personal_expression_handler
        if (
            plugin_context is None
            or expression_handler is None
            or self._configuration_resolver is None
        ):
            return

        target = request.delivery_target
        target_session = MessageSession(
            target.platform_id,
            MessageType.FRIEND_MESSAGE,
            target.session_id,
        )
        target_umo = str(target_session)
        delivery_lock = self._body_reaction_delivery_locks.setdefault(
            target_umo,
            asyncio.Lock(),
        )
        if delivery_lock.locked():
            logger.debug(
                "Personal body reaction skipped: reason=delivery_target_busy "
                "source=%s turn_id=%s target=%s",
                request.reply_context.source_umo,
                request.reply_context.source_turn_id,
                target_umo,
            )
            return

        async with delivery_lock:
            await self._process_body_reaction(
                request,
                target_session=target_session,
                plugin_context=plugin_context,
                expression_handler=expression_handler,
            )

    async def _process_body_reaction(
        self,
        request: BodyReactionRequest,
        *,
        target_session: Any,
        plugin_context: Any,
        expression_handler: Callable[
            [RuntimeObservationEvent, PersonalTurnContext], Awaitable[Any]
        ],
    ) -> None:
        reply_context = request.reply_context
        if output_target_busy(plugin_context, str(target_session)):
            logger.debug(
                "Personal body reaction skipped: reason=delivery_target_busy "
                "source=%s turn_id=%s target=%s",
                reply_context.source_umo,
                reply_context.source_turn_id,
                target_session,
            )
            return

        now = time.time()
        source_session = MessageSession.from_str(reply_context.source_umo)
        source_platform = plugin_context.get_platform_inst(source_session.platform_id)
        source_platform_name = (
            source_platform.meta().name
            if source_platform is not None
            else source_session.platform_id
        )
        source_target = RuntimeObservationTarget(
            platform_id=source_session.platform_id,
            platform_name=source_platform_name,
            message_type=source_session.message_type,
            session_id=source_session.session_id,
            support_proactive_message=bool(
                source_platform
                and source_platform.meta().support_proactive_message
            ),
            support_personal_runtime=bool(
                source_platform
                and supports_personal_runtime(source_platform.meta())
            ),
            group_id=(
                source_session.session_id
                if source_session.message_type is MessageType.GROUP_MESSAGE
                else None
            ),
        )
        selection = self._configuration_resolver(source_session)
        resolved_runtime = await self._resolve_observation_target_runtime_key(
            source_target,
            config_id=selection.config_id,
            plugin_context=plugin_context,
            runtime_config=selection.runtime_config,
        )
        self._evict_idle_sessions(now=now)
        runtime = await self._get_or_create_runtime(
            resolved_runtime.key,
            plugin_context=plugin_context,
            runtime_config=selection.runtime_config,
            persona_resolution=resolved_runtime.persona_resolution,
        )
        try:
            await runtime.ensure_state_restored()
        except Exception:
            logger.exception(
                "Personal body reaction skipped: reason=state_restore_failed "
                "source=%s turn_id=%s",
                reply_context.source_umo,
                reply_context.source_turn_id,
            )
            return

        interaction_config = runtime._interaction_config
        gate_settings = runtime.observation_gate_settings
        state = runtime.state.snapshot()
        usage_day = gate_settings.local_datetime(now).date().isoformat()
        policy_calls = (
            state.daily_policy_calls if state.usage_day == usage_day else 0
        )
        proactive_outputs = (
            state.daily_proactive_outputs if state.usage_day == usage_day else 0
        )
        if (
            not interaction_config.enabled
            or not interaction_config.personal_policy_enabled
            or not gate_settings.state_available
            or gate_settings.muted
            or state.mute_until is not None
            and state.mute_until > now
            or gate_settings.is_quiet_hours(now)
            or (
                gate_settings.daily_policy_call_limit is not None
                and policy_calls >= gate_settings.daily_policy_call_limit
            )
            or (
                gate_settings.daily_proactive_output_limit is not None
                and proactive_outputs
                >= gate_settings.daily_proactive_output_limit
            )
        ):
            logger.debug(
                "Personal body reaction skipped: reason=policy_gate "
                "source=%s turn_id=%s",
                reply_context.source_umo,
                reply_context.source_turn_id,
            )
            return

        if output_target_busy(plugin_context, str(target_session)):
            logger.debug(
                "Personal body reaction skipped: reason=delivery_target_busy "
                "source=%s turn_id=%s target=%s",
                reply_context.source_umo,
                reply_context.source_turn_id,
                target_session,
            )
            return

        async def record_provider_call() -> None:
            runtime.state.record_policy_call(usage_day=usage_day)
            runtime._persistent_state_dirty = True
            await runtime._persist_state()

        evaluation = await self._personal_policy_agent.evaluate_body_reaction(
            runtime_key=runtime.key,
            policy_input=BodyReactionPolicyInput(source_context=reply_context),
            state=state,
            gate_settings=gate_settings,
            plugin_context=plugin_context,
            runtime_config=selection.runtime_config,
            interaction_config=interaction_config,
            on_provider_call_started=record_provider_call,
            persona_resolution=runtime.persona_resolution,
            persona_context_seed=runtime.persona_context_seed,
            persona_definition=runtime.persona_definition,
        )
        if evaluation is None:
            return
        runtime.state.record_policy_action(evaluation.decision.action.value)
        logger.info(
            "Personal body reaction policy: config_id=%s persona_id=%s "
            "source_turn_id=%s status=%s action=%s reason=%s failure=%s "
            "provider_call_started=%s",
            runtime.key.config_id,
            runtime.key.persona_id,
            reply_context.source_turn_id,
            evaluation.status.value,
            evaluation.decision.action.value,
            evaluation.decision.reason_code.value,
            evaluation.failure_code or "",
            evaluation.provider_call_started,
        )
        if (
            evaluation.decision.action is not PersonalPolicyAction.EXPRESS
            or time.time() - reply_context.reply_ready_at
            >= DEFAULT_BODY_REACTION_MAX_AGE_SECONDS
            or (
                runtime.state.last_user_activity_at is not None
                and runtime.state.last_user_activity_at
                > reply_context.reply_ready_at
            )
            or output_target_busy(plugin_context, str(target_session))
        ):
            return

        target_platform = plugin_context.get_platform_inst(target_session.platform_id)
        if target_platform is None:
            return
        target_metadata = target_platform.meta()
        if not target_metadata.support_proactive_message:
            return
        desktop_target = RuntimeObservationTarget(
            platform_id=target_session.platform_id,
            platform_name=target_metadata.name,
            message_type=target_session.message_type,
            session_id=target_session.session_id,
            support_proactive_message=True,
            support_personal_runtime=supports_personal_runtime(target_metadata),
        )
        occurred_at = time.time()
        expression_material = _build_body_reaction_expression_material(
            reply_context,
            evaluation.decision.reply_intent,
        )
        observation = RuntimeObservation(
            kind="persona_body_reaction",
            source="personal_runtime.body_reaction",
            occurred_at=occurred_at,
            target_session=desktop_target,
            correlation_id=reply_context.source_turn_id,
            expires_at=reply_context.reply_ready_at
            + DEFAULT_BODY_REACTION_MAX_AGE_SECONDS,
            payload={"visible_reply_material": expression_material},
        )
        event = RuntimeObservationEvent(
            context=plugin_context,
            observation=observation,
        )
        event.set_extra("interaction.context_target", reply_context.source_umo)
        event.set_extra("_personal_runtime_source_context", True)
        event.set_extra(
            "_personal_runtime_submission_kind",
            "personal_body_reaction",
        )
        event.set_extra(
            "_personal_action_id",
            f"body_reaction:{reply_context.source_turn_id}",
        )
        event.set_extra("_proactive_scene", "body_reaction")

        def is_body_reaction_current() -> bool:
            checked_at = time.time()
            current_state = runtime.state.snapshot()
            current_usage_day = (
                gate_settings.local_datetime(checked_at).date().isoformat()
            )
            current_outputs = (
                current_state.daily_proactive_outputs
                if current_state.usage_day == current_usage_day
                else 0
            )
            return (
                observation.is_current(checked_at)
                and checked_at - reply_context.reply_ready_at
                < DEFAULT_BODY_REACTION_MAX_AGE_SECONDS
                and (
                    current_state.last_user_activity_at is None
                    or current_state.last_user_activity_at
                    <= reply_context.reply_ready_at
                )
                and (
                    gate_settings.daily_proactive_output_limit is None
                    or current_outputs
                    < gate_settings.daily_proactive_output_limit
                )
                and not output_target_busy(plugin_context, str(target_session))
            )

        event.set_extra(
            "_runtime_observation_pre_output_guard",
            is_body_reaction_current,
        )
        delivered = await self.submit_runtime_observation_event(
            event,
            selection.config_id,
            plugin_context,
            dict(selection.runtime_config),
            expression_handler,
            wait_if_busy=False,
        )
        if delivered:
            runtime.state.apply_completion_feedback(
                CompletionFeedback(
                    action_id=f"body_reaction:{reply_context.source_turn_id}",
                    turn_id=reply_context.source_turn_id,
                    delivery_status=PersonalDeliveryStatus.DELIVERED,
                    output_completed_at=time.time(),
                ),
                reply_cooldown_seconds=0,
                usage_day=usage_day,
                scene="body_reaction",
            )
            runtime._persistent_state_dirty = True
            await runtime._persist_state()

    def enqueue_body_reaction(self, request: BodyReactionRequest) -> bool:
        if not self._accepting:
            return False
        return self._body_reaction_queue.enqueue(request)

    @staticmethod
    def _group_conversation_owner_key(
        turn_or_event: PersonalTurnContext | Any,
        *,
        config_id: str | None = None,
    ) -> _GroupConversationOwnerKey | None:
        if isinstance(turn_or_event, PersonalTurnContext):
            session = turn_or_event.session
            return _GroupConversationOwnerKey(
                config_id=session.config_id,
                audience_key=session.unified_msg_origin,
                privacy_scope=session.privacy_scope,
            )
        if turn_or_event.get_message_type() is not MessageType.GROUP_MESSAGE:
            return None
        return _GroupConversationOwnerKey(
            config_id=str(config_id or "default"),
            audience_key=turn_or_event.unified_msg_origin,
            privacy_scope="group",
        )

    def _activate_group_conversation_turn(
        self,
        runtime: PersonalSessionRuntime,
        turn: PersonalTurnContext,
    ) -> None:
        if not turn.group_continuation_owner_eligible or turn.actor is None:
            return
        key = self._group_conversation_owner_key(turn)
        if key is None:
            return
        state = self._group_conversation_owners.setdefault(
            key,
            _GroupConversationOwnerState(),
        )
        state.active_turn_id = turn.turn_id
        state.active_actor_id = str(turn.actor.actor_id or "").strip() or None
        state.active_runtime_key = runtime.key

    def _complete_group_conversation_turn(
        self,
        runtime: PersonalSessionRuntime,
        turn: PersonalTurnContext,
        *,
        feedback: CompletionFeedback | None,
    ) -> None:
        if not turn.group_continuation_owner_eligible or turn.actor is None:
            return
        key = self._group_conversation_owner_key(turn)
        if key is None:
            return
        state = self._group_conversation_owners.get(key)
        if state is None or state.active_turn_id != turn.turn_id:
            return

        state.active_turn_id = None
        state.active_actor_id = None
        state.active_runtime_key = None
        if (
            feedback is not None
            and feedback.delivery_status is PersonalDeliveryStatus.DELIVERED
        ):
            state.delivered_actor_id = str(turn.actor.actor_id or "").strip() or None
            state.reply_completed_at = feedback.output_completed_at or time.time()
        if state.active_turn_id is None and state.delivered_actor_id is None:
            self._group_conversation_owners.pop(key, None)

    def _clear_group_conversation_runtime_owner(self, key: PersonalRuntimeKey) -> None:
        owner_key = _GroupConversationOwnerKey(
            config_id=key.config_id,
            audience_key=key.audience_key,
            privacy_scope=key.privacy_scope,
        )
        state = self._group_conversation_owners.get(owner_key)
        if state is None or state.active_runtime_key != key:
            return
        state.active_turn_id = None
        state.active_actor_id = None
        state.active_runtime_key = None

    def classify_group_conversation_continuation(
        self,
        event: Any,
        *,
        config_id: str,
        runtime_config: Mapping[str, Any],
    ) -> str | None:
        interaction_config = load_interaction_agent_config(runtime_config)
        if (
            not self._accepting
            or not interaction_config.enabled
            or interaction_config.personal_runtime_conversation_continuation_seconds
            <= 0
            or event.get_message_type() is not MessageType.GROUP_MESSAGE
            or event.get_extra("action_type") == "live"
        ):
            return None
        actor_id = str(event.get_sender_id() or "").strip()
        self_id = str(event.get_self_id() or "").strip()
        if not actor_id or actor_id == self_id:
            return None
        if not event.get_message_str().strip() and not event.get_messages():
            return None

        owner_key = self._group_conversation_owner_key(
            event,
            config_id=config_id,
        )
        if owner_key is None:
            return None
        state = self._group_conversation_owners.get(owner_key)
        if state is None:
            return None
        now = time.time()

        if state.active_turn_id is not None:
            runtime = self._sessions.get(state.active_runtime_key)
            if runtime is None or runtime.active_turn_id != state.active_turn_id:
                state.active_turn_id = None
                state.active_actor_id = None
                state.active_runtime_key = None
            elif state.active_actor_id == actor_id:
                return (
                    "active"
                    if runtime.follow_ups.has_active_executor_for_actor(actor_id)
                    else "direct"
                )
            else:
                return None

        if state.delivered_actor_id != actor_id:
            return None
        completed_at = state.reply_completed_at
        if completed_at is None or now >= (
            completed_at
            + interaction_config.personal_runtime_conversation_continuation_seconds
        ):
            self._group_conversation_owners.pop(owner_key, None)
            return None
        if now < (
            completed_at
            + interaction_config.personal_runtime_direct_continuation_seconds
        ):
            return "direct"
        return "model"

    async def wake_observations(self, key: PersonalRuntimeKey) -> None:
        if not self._accepting:
            return
        runtime = self._sessions.get(key)
        if runtime is None:
            return
        runtime._clear_observation_wake()
        observations = runtime.observation_inbox.pending_observations
        if not observations:
            return
        context = self._plugin_context or runtime._plugin_context
        try:
            if context is None or self._configuration_resolver is None:
                raise RuntimeError("Runtime wake configuration resolver is unavailable")
            selection = self._configuration_resolver(key.audience_key)
            settings = load_interaction_agent_config(selection.runtime_config)
            target = observations[-1].target_session
            platform = context.get_platform_inst(target.platform_id)
            metadata = platform.meta() if platform is not None else None
            resolved_runtime = await self._resolve_observation_target_runtime_key(
                target,
                config_id=selection.config_id,
                plugin_context=context,
                runtime_config=selection.runtime_config,
            )
            if (
                resolved_runtime.key != key
                or not settings.enabled
                or not settings.personal_policy_enabled
                or metadata is None
                or not metadata.support_proactive_message
                or not supports_personal_runtime(metadata)
            ):
                runtime.observation_inbox.discard(
                    tuple(o.observation_id for o in observations)
                )
                runtime._settle_discarded_observation_material()
                runtime.state.set_pending_observation_count(0)
                runtime.state.record_gate_result("wake_admission_revoked")
                return
            denied = []
            for observation in observations:
                source_denied = observation.source.startswith(
                    "plugin_sensor:"
                ) and not await context.is_runtime_observation_source_admitted(
                    observation
                )
                if source_denied:
                    denied.append(observation.observation_id)
            runtime.observation_inbox.discard(denied)
            runtime._settle_discarded_observation_material()
            runtime.state.set_pending_observation_count(
                runtime.observation_inbox.pending_count
            )
            await self._get_or_create_runtime(
                key,
                plugin_context=context,
                runtime_config=selection.runtime_config,
                persona_resolution=resolved_runtime.persona_resolution,
            )
        except Exception:
            logger.exception(
                "Personal Runtime wake admission failed: config_id=%s audience=%s",
                key.config_id,
                key.audience_key,
            )
            runtime._schedule_observation_wake_at(
                time.time() + OBSERVATION_RECOVERY_RETRY_SECONDS
            )
            return
        runtime.wake_observations()

    async def submit_observation(
        self,
        observation: RuntimeObservation,
        *,
        config_id: str,
        plugin_context: Any,
        runtime_config: Mapping[str, Any],
    ) -> ObservationAdmissionResult:
        """Admit a system fact without creating a platform or user event."""
        self._ensure_accepting()
        if not isinstance(observation, RuntimeObservation):
            raise TypeError("observation must be a RuntimeObservation")
        resolved_runtime = await self._resolve_observation_runtime_key(
            observation,
            config_id=config_id,
            plugin_context=plugin_context,
            runtime_config=runtime_config,
        )
        now = time.time()
        self._evict_idle_sessions(now=now)
        runtime = await self._get_or_create_runtime(
            resolved_runtime.key,
            plugin_context=plugin_context,
            runtime_config=runtime_config,
            persona_resolution=resolved_runtime.persona_resolution,
        )
        return runtime.submit_observation(observation, now=now)

    @asynccontextmanager
    async def submit_platform_event(
        self,
        event: Any,
        config_id: str,
        plugin_context: Any,
        runtime_config: dict,
    ) -> AsyncIterator[PlatformEventSubmission]:
        self._ensure_accepting()
        reservation = self._reserve(
            event,
            config_id,
            runtime_config=runtime_config,
            plugin_context=plugin_context,
        )
        submission = PlatformEventSubmission(
            self,
            reservation,
        )
        try:
            yield submission
        finally:
            self._settle(reservation)

    async def submit_runtime_observation_event(
        self,
        event: RuntimeObservationEvent,
        config_id: str,
        plugin_context: Any,
        runtime_config: dict,
        handler: Callable[
            [RuntimeObservationEvent, PersonalTurnContext], Awaitable[Any]
        ],
        *,
        bound_runtime: PersonalSessionRuntime | None = None,
        wait_if_busy: bool = True,
    ) -> Any:
        """Submit an internal observation to the regular per-session runtime."""
        self._ensure_accepting()
        if not isinstance(event, RuntimeObservationEvent):
            raise TypeError("event must be a RuntimeObservationEvent")
        if not event.platform_meta.support_proactive_message:
            raise RuntimeError(
                "Runtime observation target does not support proactive messages"
            )
        submission_kind = event.get_extra("_personal_runtime_submission_kind")
        if submission_kind == "personal_expression":
            get_platform = getattr(plugin_context, "get_platform_inst", None)
            platform = (
                get_platform(event.get_platform_id())
                if callable(get_platform)
                else None
            )
            if (
                not event.platform_meta.support_personal_runtime
                or platform is None
                or not supports_personal_runtime(platform.meta())
            ):
                raise RuntimeError(
                    "Runtime observation target does not explicitly support Personal "
                    "Runtime output"
                )
        event.set_extra("_astrbot_config_id", config_id)
        # Internally constructed events (proactive output, observations, personal
        # actions) do not pass through the waking-check stage, so their plugin
        # whitelist must be derived here. Without this they would carry
        # ``plugins_name = None`` and silently ignore ``plugin_set``.
        event.plugins_name = resolve_event_plugins_name(runtime_config)
        reservation = self._reserve(
            event,
            config_id,
            runtime_config=runtime_config,
            plugin_context=plugin_context,
        )
        submission = RuntimeObservationEventSubmission(self, reservation)
        if event.get_extra("_personal_runtime_submission_kind") is None:
            event.set_extra("_personal_runtime_submission_kind", "observation")
        try:
            try:
                if bound_runtime is None:
                    admission = await submission.admit(
                        wait_if_busy=wait_if_busy,
                    )
                else:
                    if self._sessions.get(bound_runtime.key) is not bound_runtime:
                        raise RuntimeError("Bound runtime is no longer active")
                    self._bind_to_runtime(reservation, bound_runtime)
                    admission = await self._admit(
                        reservation,
                        allow_follow_up=False,
                        wait_if_busy=wait_if_busy,
                    )
            except TurnDeadlineExceeded as exc:
                record_interaction_turn_failure(
                    event,
                    stage=exc.stage,
                    reason=exc.reason,
                    exception=exc,
                    user_visible_action="none",
                )
                mark_interaction_turn_failed(event)
                await dispatch_interaction_lifecycle(
                    event,
                    plugin_context,
                    InteractionLifecycleStage.FAILED,
                    metadata={
                        "source": "runtime_observation_admission",
                        "reason": exc.reason,
                    },
                )
                raise
            if admission.skipped_busy:
                return False
            if admission.cleanup_pending:
                raise RuntimeError(
                    "Personal Runtime output target is awaiting prior turn cleanup"
                )
            if admission.consumed_as_follow_up or admission.lease is None:
                raise RuntimeError(
                    "Runtime observation admission did not acquire a lease"
                )
            try:
                deadline = admission.turn.state.deadline
                event.prepare_runtime_output()
                if deadline is None:
                    with self.activate_turn(admission.turn):
                        return await handler(event, admission.turn)
                async with deadline.enforce("turn_execution"):
                    with self.activate_turn(admission.turn):
                        return await handler(event, admission.turn)
            finally:
                try:
                    if (
                        event._runtime_output is not None
                        and not event._runtime_output.closed
                    ):
                        await event.abort_visible_turn(reason="runtime_output_ended")
                finally:
                    await admission.lease.release()
        finally:
            self._settle(reservation)

    async def submit_delayed_plugin_event(
        self,
        event: RuntimeObservationEvent,
        config_id: str,
        plugin_context: Any,
        runtime_config: dict,
        handler: Callable[
            [RuntimeObservationEvent, PersonalTurnContext], Awaitable[bool]
        ],
        *,
        profile: str,
    ) -> bool:
        """Submit a low-priority T2 whose deadline starts after admission.

        Delayed plugin delivery has one observable outcome: whether its logical
        output reached the Personal surface. Keep that contract strict here so
        callers cannot mistake an intermediate expression object for delivery.
        """
        if profile not in {
            "delayed_plugin_expression",
            "delayed_plugin_direct",
        }:
            raise ValueError(f"Unsupported delayed plugin profile: {profile}")
        event.set_extra("_personal_runtime_submission_kind", profile)
        event.set_extra("_personal_runtime_delayed_admission", True)
        event.set_extra("_personal_runtime_deadline_after_admission", True)
        delivered = await self.submit_runtime_observation_event(
            event,
            config_id,
            plugin_context,
            runtime_config,
            handler,
        )
        if not isinstance(delivered, bool):
            raise TypeError("Delayed plugin delivery handler must return bool")
        return delivered

    async def dispatch_proactive_message(
        self,
        *,
        context: Any,
        middleware: Any,
        config_id: str,
        runtime_config: dict,
        session: Any,
        message: Any,
        finalize: bool = True,
    ) -> bool:
        plugin_branch_event = get_active_plugin_branch_event()
        if (
            plugin_branch_event is not None
            and plugin_branch_event.unified_msg_origin == str(session)
        ):
            controller = plugin_branch_event.get_extra(
                INTERACTION_OUTPUT_CONTROLLER_EXTRA_KEY
            )
            capture_plugin_output = getattr(controller, "capture_plugin_output", None)
            if callable(capture_plugin_output):
                return bool(
                    await capture_plugin_output(
                        message,
                        plugin_branch_event,
                        mode="direct",
                        finalize=finalize,
                    )
                )

        active_turn = _ACTIVE_PERSONAL_TURN.get()
        if (
            active_turn is not None
            and not active_turn.state.execution_scope.closed
            and active_turn.session.unified_msg_origin == str(session)
        ):
            return await middleware.handle_active_turn_output(
                active_turn,
                message,
                finalize=finalize,
            )

        platform = next(
            (
                item
                for item in context.platform_manager.platform_insts
                if item.meta().id == session.platform_id
            ),
            None,
        )
        if platform is None:
            logger.warning("Cannot find proactive output platform: %s", session)
            return False

        metadata = platform.meta()
        if not metadata.support_proactive_message:
            logger.warning(
                "Cannot send proactive output to unsupported platform: %s",
                session,
            )
            return False
        observation = RuntimeObservation(
            kind="proactive_output",
            source="plugin.context.send_message",
            occurred_at=time.time(),
            target_session=RuntimeObservationTarget(
                platform_id=session.platform_id,
                platform_name=metadata.name,
                message_type=session.message_type,
                session_id=session.session_id,
                support_proactive_message=metadata.support_proactive_message,
                support_personal_runtime=supports_personal_runtime(metadata),
            ),
            payload={"visible_reply_material": message.get_plain_text()},
        )
        event = RuntimeObservationEvent(context=context, observation=observation)
        event.set_extra(
            "_personal_runtime_submission_kind", "explicit_proactive_output"
        )

        async def _deliver(runtime_event, turn):
            return await middleware.handle_runtime_output(runtime_event, turn, message)

        return bool(
            await self.submit_runtime_observation_event(
                event,
                config_id,
                context,
                runtime_config,
                _deliver,
            )
        )

    async def _dispatch_personal_action(
        self,
        runtime: PersonalSessionRuntime,
        intent: PersonalActionIntent,
    ) -> bool:
        handler = self._personal_expression_handler
        if handler is None:
            raise RuntimeError("Personal action handler is not bound")
        if self._sessions.get(runtime.key) is not runtime:
            raise RuntimeError("Personal action runtime is no longer active")
        plugin_context = runtime._plugin_context
        if plugin_context is None:
            raise RuntimeError("Personal action plugin context is unavailable")
        target = intent.target_observation.target_session.unified_msg_origin
        if output_target_busy(plugin_context, target):
            logger.debug(
                "Personal action suppressed: target=%s reason=output_busy", target
            )
            return False
        source_observation = intent.target_observation
        if source_observation.source.startswith(
            "plugin_sensor:"
        ) and not await plugin_context.is_runtime_observation_source_admitted(
            source_observation
        ):
            return False
        event = RuntimeObservationEvent(
            context=plugin_context,
            observation=intent.to_observation(),
        )
        event.set_extra("_personal_action_intent", intent)
        binding = plugin_context.get_proactive_schedule(target)
        event.set_extra("_proactive_scene", binding.mode if binding else "daily")
        event.set_extra("_personal_action_id", intent.action_id)
        event.set_extra("_personal_action_batch_id", intent.batch_id)
        event.set_extra("_personal_runtime_submission_kind", "personal_expression")
        return bool(
            await self.submit_runtime_observation_event(
                event,
                runtime.key.config_id,
                plugin_context,
                dict(runtime._runtime_config),
                handler,
                bound_runtime=runtime,
            )
        )

    @staticmethod
    @contextmanager
    def activate_turn(turn: PersonalTurnContext):
        token = _ACTIVE_PERSONAL_TURN.set(turn)
        try:
            yield
        finally:
            _ACTIVE_PERSONAL_TURN.reset(token)

    @contextmanager
    def activate_event_turn(self, event: Any):
        runtime = self._event_sessions.get(event)
        turn = runtime._active_turn_context if runtime is not None else None
        if turn is None or turn.state.execution_scope.closed:
            yield
            return
        with self.activate_turn(turn):
            yield

    def _reserve(
        self,
        event: Any,
        config_id: str,
        *,
        runtime_config: dict,
        plugin_context: Any,
    ) -> PendingTurnReservation:
        self._ensure_accepting()
        turn = PlatformTurnContextFactory.create(
            event,
            config_id=config_id,
            runtime_config=runtime_config,
            plugin_context=plugin_context,
        )
        reservation = PendingTurnReservation(
            turn=turn,
        )
        turn.state.runtime_config_id = turn.session.config_id
        turn.state.runtime_audience_key = turn.session.unified_msg_origin
        turn.state.runtime_privacy_scope = turn.session.privacy_scope
        turn.state.runtime_reservation_state = PendingTurnState.RESERVED.value
        return reservation

    async def _bind(
        self,
        reservation: PendingTurnReservation,
    ) -> PersonalSessionRuntime:
        turn = reservation.turn
        persona_id = await self._resolve_persona_id(
            reservation,
        )
        key = PersonalRuntimeKey(
            config_id=turn.session.config_id,
            persona_id=persona_id,
            audience_key=turn.session.unified_msg_origin,
            privacy_scope=turn.session.privacy_scope,
        )
        self._evict_idle_sessions(now=time.time())
        runtime = await self._get_or_create_runtime(
            key,
            plugin_context=turn.plugin_context,
            runtime_config=turn.runtime_config,
            persona_resolution=turn.state.personal_runtime_persona_resolution,
        )
        self._bind_to_runtime(reservation, runtime)
        return runtime

    def _bind_to_runtime(
        self,
        reservation: PendingTurnReservation,
        runtime: PersonalSessionRuntime,
    ) -> None:
        turn = reservation.turn
        event = turn.event
        if (
            turn.session.config_id != runtime.key.config_id
            or turn.session.unified_msg_origin != runtime.key.audience_key
            or turn.session.privacy_scope != runtime.key.privacy_scope
        ):
            raise ValueError("Personal action turn does not match its runtime identity")
        runtime.bind_turn(
            now=time.time(),
            user_input=(
                not is_group_reply_candidate(event)
                and runtime._turn_user_activity_at(turn) is not None
            ),
        )
        reservation.runtime_key = runtime.key
        reservation.transition(PendingTurnState.BOUND)
        self._event_sessions[event] = runtime
        turn.state.personal_runtime_key = runtime.key
        if runtime.persona_resolution is not None:
            turn.state.personal_runtime_persona_resolution = runtime.persona_resolution
        turn.state.personal_runtime_persona_context_seed = runtime.persona_context_seed
        turn.state.personal_runtime_persona_definition = runtime.persona_definition
        turn.state.personal_runtime_state_snapshot = runtime.state.snapshot()
        set_interaction_turn_persona_id(event, runtime.key.persona_id)

    async def _admit(
        self,
        reservation: PendingTurnReservation,
        *,
        allow_follow_up: bool,
        wait_if_busy: bool = True,
    ) -> TurnAdmission:
        event = reservation.turn.event
        runtime = self._event_sessions.get(event)
        if runtime is None:
            raise RuntimeError("Pending turn must be bound before admission.")
        return await runtime.admit(
            self,
            reservation,
            allow_follow_up=allow_follow_up,
            wait_if_busy=wait_if_busy,
        )

    async def _bind_and_admit(
        self,
        reservation: PendingTurnReservation,
        *,
        allow_follow_up: bool,
        wait_if_busy: bool = True,
    ) -> TurnAdmission:
        await self._bind_pending_submission(reservation)
        return await self._admit(
            reservation,
            allow_follow_up=allow_follow_up,
            wait_if_busy=wait_if_busy,
        )

    async def _bind_pending_submission(
        self, reservation: PendingTurnReservation
    ) -> PersonalSessionRuntime:
        bound = self._event_sessions.get(reservation.turn.event)
        if bound is not None:
            return bound
        deadline = reservation.turn.state.deadline
        if deadline is None:
            return await self._bind(reservation)
        async with deadline.enforce("runtime_binding"):
            return await self._bind(reservation)

    def register_active_input_control(
        self,
        event: Any,
        control: CoreFollowUpControl,
    ) -> bool:
        runtime = self._event_sessions.get(event)
        if runtime is None:
            logger.warning(
                "Cannot register active input control without Personal Runtime binding: session_id=%s",
                event.unified_msg_origin,
            )
            return False
        runtime.follow_ups.register(control)
        return True

    def unregister_active_input_control(
        self,
        event: Any,
        control: CoreFollowUpControl,
    ) -> None:
        runtime = self._event_sessions.get(event)
        if runtime is not None:
            runtime.follow_ups.unregister(control)

    @staticmethod
    def _record_deadline_diagnostics(reservation: PendingTurnReservation) -> None:
        turn = reservation.turn
        deadline = turn.state.deadline
        if deadline is None:
            return
        snapshot = deadline.snapshot()
        try:
            turn.event.trace.record("interaction_deadline", **snapshot)
        except Exception:
            logger.debug(
                "Failed to record interaction deadline trace: turn_id=%s",
                turn.turn_id,
                exc_info=True,
            )

        stage_elapsed: dict[str, float] = {}
        for stage in snapshot.get("stages", []):
            if not isinstance(stage, dict):
                continue
            name = str(stage.get("name", "unknown"))
            stage_elapsed[name] = stage_elapsed.get(name, 0.0) + float(
                stage.get("elapsed_seconds", 0.0)
            )

        turn_state = getattr(turn.event, "_interaction_turn_state", None)
        route = getattr(turn_state, "route_decision", None)
        route_mode = getattr(getattr(route, "route_mode", None), "value", "none")
        completion = getattr(turn_state, "completion_state", None)
        turn_status = getattr(getattr(completion, "status", None), "value", "unknown")
        emitted_at = getattr(turn_state, "personal_emitted_monotonic", None)
        personal_elapsed_ms = (
            f"{max(0.0, emitted_at - deadline.started_at) * 1000:.0f}"
            if isinstance(emitted_at, int | float)
            else "none"
        )
        failures = getattr(turn_state, "failures", []) or []
        failure_stages = (
            ",".join(dict.fromkeys(str(item.stage) for item in failures if item.stage))
            or "none"
        )
        receipts = getattr(turn_state, "output_delivery_receipts", []) or []
        personal_receipts = [
            item
            for item in receipts
            if str(item.get("message_kind", "")).startswith("immediate_reply")
        ]
        delivery = (
            ",".join(str(item.get("status", "unknown")) for item in personal_receipts)
            or "none"
        )
        elapsed_seconds = float(snapshot.get("elapsed_seconds", 0.0))
        remaining_seconds = snapshot.get("remaining_seconds")
        remaining_ms = (
            f"{float(remaining_seconds) * 1000:.0f}"
            if isinstance(remaining_seconds, int | float)
            else "none"
        )
        logger.debug(
            "DIAG interaction.turn: phase=settling turn_id=%s session_id=%s "
            "umo=%s status=%s route=%s "
            "personal_first_output_ms=%s turn_total_ms=%.0f persona_ms=%.0f provider_ms=%.0f "
            "plugin_enrichment_ms=%.0f core_executor_ms=%.0f "
            "deadline_remaining_ms=%s deadline_expired=%s delivery=%s failures=%s "
            "timing_covered_ms=%.0f timing_unattributed_ms=%.0f timing_gaps_ms=%s "
            "audio_drain_ms=%.0f motion_drain_ms=%.0f timing_basis=interval_union",
            turn.turn_id,
            turn.session.session_id,
            getattr(turn.event, "unified_msg_origin", "none"),
            turn_status,
            route_mode,
            personal_elapsed_ms,
            elapsed_seconds * 1000,
            stage_elapsed.get("persona_expression", 0.0) * 1000,
            stage_elapsed.get("provider_request", 0.0) * 1000,
            stage_elapsed.get("plugin_enrichment", 0.0) * 1000,
            stage_elapsed.get("core_executor_run", 0.0) * 1000
            + stage_elapsed.get("proactive_core_execution", 0.0) * 1000,
            remaining_ms,
            snapshot.get("expired", "none"),
            delivery,
            failure_stages,
            float(snapshot.get("instrumented_wall_seconds", 0.0)) * 1000,
            float(snapshot.get("unattributed_wall_seconds", 0.0)) * 1000,
            [
                (
                    round(item["started_seconds"] * 1000),
                    round(item["ended_seconds"] * 1000),
                )
                for item in snapshot.get("unattributed_intervals", [])[:8]
            ],
            stage_elapsed.get("audio_drain", 0.0) * 1000,
            stage_elapsed.get("motion_drain", 0.0) * 1000,
        )

    def _settle(self, reservation: PendingTurnReservation) -> None:
        event = reservation.turn.event
        self._record_deadline_diagnostics(reservation)
        reservation.transition(PendingTurnState.SETTLED)
        runtime = self._event_sessions.pop(event, None)
        if runtime is None:
            return
        now = time.time()
        runtime.settle_turn(now=now)
        self._evict_idle_sessions(now=now)

    def snapshot_diagnostics(self) -> PersonalRuntimeManagerSnapshot:
        sessions = tuple(
            runtime.snapshot()
            for runtime in sorted(
                self._sessions.values(),
                key=lambda item: (
                    item.key.config_id,
                    item.key.persona_id,
                    item.key.audience_key,
                    item.key.privacy_scope,
                ),
            )
        )
        idle_count = sum(runtime.is_idle() for runtime in self._sessions.values())
        return PersonalRuntimeManagerSnapshot(
            accepting=self._accepting,
            session_count=len(sessions),
            non_idle_session_count=len(sessions) - idle_count,
            idle_session_count=idle_count,
            eviction_count=self._eviction_count,
            sessions=sessions,
        )

    def diagnostics_view(self) -> dict[str, Any]:
        """Return a read-only operational view without Observation payloads."""
        snapshot = self.snapshot_diagnostics()
        return {
            "accepting": snapshot.accepting,
            "session_count": snapshot.session_count,
            "non_idle_session_count": snapshot.non_idle_session_count,
            "idle_session_count": snapshot.idle_session_count,
            "eviction_count": snapshot.eviction_count,
            "sessions": [
                {
                    "runtime_key": {
                        "config_id": item.key.config_id,
                        "persona_id": item.key.persona_id,
                        "audience_key": item.key.audience_key,
                        "privacy_scope": item.key.privacy_scope,
                    },
                    "active_turn_id": item.active_turn_id,
                    "bound_turn_count": item.bound_turn_count,
                    "created_at": item.created_at,
                    "last_access_at": item.last_access_at,
                    "idle_since": item.idle_since,
                    "next_observation_wake_at": item.next_observation_wake_at,
                    "state": {
                        "attention_state": item.state.attention_state.value,
                        "availability_state": item.state.availability_state.value,
                        "last_observation_at": item.state.last_observation_at,
                        "last_user_activity_at": item.state.last_user_activity_at,
                        "last_expression_at": item.state.last_expression_at,
                        "reply_cooldown_until": item.state.reply_cooldown_until,
                        "no_action_cooldown_until": item.state.no_action_cooldown_until,
                        "mute_until": item.state.mute_until,
                        "pending_observation_count": item.state.pending_observation_count,
                        "material_revision": item.state.material_revision,
                        "last_settled_material_revision": (
                            item.state.last_settled_material_revision
                        ),
                        "usage_day": item.state.usage_day,
                        "daily_policy_calls": item.state.daily_policy_calls,
                        "daily_proactive_outputs": item.state.daily_proactive_outputs,
                        "last_gate_reason": item.state.last_gate_reason,
                        "last_policy_action": item.state.last_policy_action,
                    },
                    "observation": {
                        "evaluation_active": item.observation_evaluation_active,
                        "overflow_drop_count": item.observation_overflow_drop_count,
                        "expired_drop_count": item.observation_expired_drop_count,
                        "last_batch": (
                            {
                                "batch_id": item.last_observation_batch.batch_id,
                                "opened_at": item.last_observation_batch.opened_at,
                                "closed_at": item.last_observation_batch.closed_at,
                                "observation_count": len(
                                    item.last_observation_batch.observations
                                ),
                                "material_count": (
                                    item.last_observation_batch.material_count
                                ),
                                "material_revision": (
                                    item.last_observation_batch.material_revision
                                ),
                                "latest_material_occurred_at": (
                                    item.last_observation_batch.latest_material_occurred_at
                                ),
                                "held_duration_seconds": (
                                    item.last_observation_batch.held_duration_seconds
                                ),
                                "release_reason": (
                                    item.last_observation_batch.release_reason
                                ),
                                "source_counts": dict(
                                    item.last_observation_batch.source_counts
                                ),
                            }
                            if item.last_observation_batch is not None
                            else None
                        ),
                        "last_gate": (
                            {
                                "batch_id": item.last_observation_gate_result.batch_id,
                                "disposition": (
                                    item.last_observation_gate_result.disposition.value
                                ),
                                "reason_code": (
                                    item.last_observation_gate_result.reason_code.value
                                ),
                                "evaluated_at": (
                                    item.last_observation_gate_result.evaluated_at
                                ),
                            }
                            if item.last_observation_gate_result is not None
                            else None
                        ),
                    },
                    "policy": (
                        {
                            "batch_id": item.last_personal_policy_evaluation.batch_id,
                            "status": (
                                item.last_personal_policy_evaluation.status.value
                            ),
                            "action": (
                                item.last_personal_policy_evaluation.decision.action.value
                            ),
                            "reason_code": (
                                item.last_personal_policy_evaluation.decision.reason_code.value
                            ),
                            "evaluated_at": (
                                item.last_personal_policy_evaluation.evaluated_at
                            ),
                            "provider_id": (
                                item.last_personal_policy_evaluation.provider_id
                            ),
                            "provider_call_started": (
                                item.last_personal_policy_evaluation.provider_call_started
                            ),
                            "failure_code": (
                                item.last_personal_policy_evaluation.failure_code
                            ),
                        }
                        if item.last_personal_policy_evaluation is not None
                        else None
                    ),
                    "completion": (
                        {
                            "action_id": item.last_completion_feedback.action_id,
                            "turn_id": item.last_completion_feedback.turn_id,
                            "delivery_status": (
                                item.last_completion_feedback.delivery_status.value
                            ),
                            "output_completed_at": (
                                item.last_completion_feedback.output_completed_at
                            ),
                            "failure_code": item.last_completion_feedback.failure_code,
                        }
                        if item.last_completion_feedback is not None
                        else None
                    ),
                }
                for item in snapshot.sessions
            ],
        }

    async def shutdown(self) -> None:
        if not self._accepting:
            return
        self._accepting = False
        await self._body_reaction_queue.shutdown()
        active_count = sum(not runtime.is_idle() for runtime in self._sessions.values())
        if active_count:
            logger.warning(
                "Personal Runtime shutdown with active sessions: count=%s",
                active_count,
            )
        await asyncio.gather(
            *(runtime.close() for runtime in tuple(self._sessions.values())),
            return_exceptions=False,
        )
        self._event_sessions.clear()
        self._sessions.clear()
        self._group_conversation_owners.clear()

    async def _get_or_create_runtime(
        self,
        key: PersonalRuntimeKey,
        *,
        plugin_context: Any,
        runtime_config: Mapping[str, Any],
        persona_resolution: PersonaResolution | None = None,
    ) -> PersonalSessionRuntime:
        async with self._runtime_creation_lock:
            runtime = self._sessions.get(key)
            if runtime is None:
                persistent_state = None
                restore_pending = False
                if self._state_repository is not None:
                    try:
                        persistent_state = await self._state_repository.load(key)
                    except Exception:
                        restore_pending = True
                        logger.exception(
                            "Personal Runtime state restore failed; autonomous work is held: "
                            "config_id=%s persona_id=%s audience=%s",
                            key.config_id,
                            key.persona_id,
                            key.audience_key,
                        )
                persona_context_seed = (
                    _build_runtime_persona_context_seed(key, persona_resolution)
                    if persona_resolution is not None
                    else None
                )
                persona_definition = _build_runtime_persona_definition(
                    persona_context_seed
                )
                runtime = PersonalSessionRuntime(
                    key,
                    max_pending_observations=self._max_pending_observations,
                    observation_debounce_seconds=self._observation_debounce_seconds,
                    observation_gate_settings=self._observation_gate_settings,
                    state_repository=self._state_repository,
                    persistent_state=persistent_state,
                    state_restore_pending=restore_pending,
                    persona_resolution=persona_resolution,
                    persona_context_seed=persona_context_seed,
                    persona_definition=persona_definition,
                )
                self._sessions[key] = runtime
            elif runtime._state_restore_pending:
                try:
                    await runtime.ensure_state_restored()
                except Exception:
                    logger.exception(
                        "Personal Runtime state restore retry failed: config_id=%s audience=%s",
                        key.config_id,
                        key.audience_key,
                    )
            if (
                persona_resolution is not None
                and runtime.persona_resolution != persona_resolution
            ):
                runtime.persona_resolution = persona_resolution
                runtime.persona_context_seed = _build_runtime_persona_context_seed(
                    key,
                    persona_resolution,
                )
                runtime.persona_definition = _build_runtime_persona_definition(
                    runtime.persona_context_seed
                )
        interaction_config = load_interaction_agent_config(runtime_config)
        binding = plugin_context.get_proactive_schedule(key.audience_key)
        if binding is not None and binding.mode == "live":
            interaction_config = replace(
                interaction_config,
                personal_runtime_reply_cooldown_seconds=binding.reply_cooldown_seconds,
                personal_runtime_no_action_cooldown_seconds=binding.no_action_cooldown_seconds,
                personal_runtime_daily_proactive_output_limit=binding.daily_output_limit,
            )
        runtime.configure_personal_policy(
            agent=self._personal_policy_agent,
            plugin_context=self._plugin_context or plugin_context,
            runtime_config=runtime_config,
            interaction_config=interaction_config,
            gate_settings=replace(
                self._observation_gate_settings,
                state_available=not runtime._state_restore_pending,
                enabled=(
                    self._observation_gate_settings.enabled
                    and interaction_config.enabled
                ),
                muted=interaction_config.personal_runtime_muted,
                quiet_hours_start_minute=(
                    interaction_config.personal_runtime_quiet_hours_start * 60
                    if interaction_config.personal_runtime_quiet_hours_enabled
                    else None
                ),
                quiet_hours_end_minute=(
                    interaction_config.personal_runtime_quiet_hours_end * 60
                    if interaction_config.personal_runtime_quiet_hours_enabled
                    else None
                ),
                timezone_name=interaction_config.personal_runtime_timezone,
                daily_policy_call_limit=(
                    interaction_config.personal_policy_daily_call_limit
                ),
                daily_proactive_output_limit=(
                    interaction_config.personal_runtime_daily_proactive_output_limit
                ),
            ),
            action_handler=self._dispatch_personal_action,
        )
        runtime.bind_observation_wake_scheduler(self._observation_wake_scheduler)
        return runtime

    def _ensure_accepting(self) -> None:
        if not self._accepting:
            raise RuntimeError("Personal Runtime Manager is shutting down")

    def _evict_idle_sessions(self, *, now: float) -> None:
        expired_keys = [
            key
            for key, runtime in self._sessions.items()
            if runtime.is_idle()
            and now - runtime.last_access_at >= self._idle_runtime_ttl_seconds
        ]
        for key in expired_keys:
            self._evict_runtime(key, reason="idle_ttl")

        idle_runtimes = sorted(
            (runtime for runtime in self._sessions.values() if runtime.is_idle()),
            key=lambda runtime: runtime.last_access_at,
        )
        overflow = len(idle_runtimes) - self._max_idle_runtimes
        for runtime in idle_runtimes[: max(0, overflow)]:
            self._evict_runtime(runtime.key, reason="idle_lru")

    def _evict_runtime(self, key: PersonalRuntimeKey, *, reason: str) -> None:
        runtime = self._sessions.get(key)
        if runtime is None or not runtime.is_idle():
            return
        self._sessions.pop(key, None)
        self._clear_group_conversation_runtime_owner(key)
        if self._observation_wake_scheduler is not None:
            self._observation_wake_scheduler.cancel(key)
        self._eviction_count += 1
        logger.debug(
            "Personal Runtime evicted: reason=%s config_id=%s persona_id=%s audience=%s privacy_scope=%s",
            reason,
            key.config_id,
            key.persona_id,
            key.audience_key,
            key.privacy_scope,
        )

    async def _resolve_persona_id(
        self,
        reservation: PendingTurnReservation,
    ) -> str:
        turn = reservation.turn
        event = turn.event
        try:
            request = turn.provider_request
            conversation_persona_id = None
            if (
                isinstance(request, ProviderRequest)
                and request.conversation is not None
                and turn.session.unified_msg_origin == event.unified_msg_origin
            ):
                conversation_persona_id = request.conversation.persona_id
            if conversation_persona_id is None:
                conversation_persona_id = await resolve_event_conversation_persona_id(
                    event,
                    turn.plugin_context.conversation_manager,
                )
            resolution = await resolve_event_persona(
                event=event,
                persona_manager=turn.plugin_context.persona_manager,
                conversation_persona_id=conversation_persona_id,
                provider_settings=turn.runtime_config.get("provider_settings", {}),
            )
            turn.state.personal_runtime_persona_resolution = resolution
            return str(resolution.persona_id or "default")
        except Exception as exc:
            turn.state.personal_runtime_persona_resolution = None
            logger.warning(
                "Personal Runtime persona resolution failed; isolating turn: session_id=%s error=%s",
                event.unified_msg_origin,
                exc,
            )
            return f"unresolved:{turn.turn_id}"

    async def _resolve_observation_runtime_key(
        self,
        observation: RuntimeObservation,
        *,
        config_id: str,
        plugin_context: Any,
        runtime_config: Mapping[str, Any],
    ) -> _ResolvedPersonalRuntimeKey:
        return await self._resolve_observation_target_runtime_key(
            observation.target_session,
            config_id=config_id,
            plugin_context=plugin_context,
            runtime_config=runtime_config,
        )

    async def _resolve_observation_target_runtime_key(
        self,
        target: RuntimeObservationTarget,
        *,
        config_id: str,
        plugin_context: Any,
        runtime_config: Mapping[str, Any],
    ) -> _ResolvedPersonalRuntimeKey:
        conversation_persona_id = await resolve_conversation_persona_id(
            target.unified_msg_origin,
            plugin_context.conversation_manager,
        )
        persona_resolution = await resolve_persona_selection(
            unified_msg_origin=target.unified_msg_origin,
            platform_name=target.platform_name,
            conversation_persona_id=conversation_persona_id,
            persona_manager=plugin_context.persona_manager,
            provider_settings=runtime_config.get("provider_settings", {}),
        )
        return _ResolvedPersonalRuntimeKey(
            key=PersonalRuntimeKey(
                config_id=str(config_id or "default"),
                persona_id=str(persona_resolution.persona_id or "default"),
                audience_key=target.unified_msg_origin,
                privacy_scope=resolve_privacy_scope(target.message_type),
            ),
            persona_resolution=persona_resolution,
        )


__all__ = [
    "PendingTurnReservation",
    "PendingTurnState",
    "PlatformEventSubmission",
    "RuntimeObservationEventSubmission",
    "PersonalRuntimeKey",
    "PersonalRuntimeManagerSnapshot",
    "PersonalRuntimeManager",
    "PersonalSessionRuntime",
    "PersonalSessionRuntimeSnapshot",
    "PersonalTurnLease",
    "TurnAdmission",
]
