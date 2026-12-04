"""Think-act-observe loop for OrchestratorInteractAction."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from typing import TYPE_CHECKING, Any, Deque, Dict, List, Optional, Set, Tuple

from jvagent.action.orchestrator import continuation
from jvagent.action.orchestrator.constants import (
    _NON_SUBSTANTIVE_TOOLS,
    BUDGET_EXHAUSTED,
    DECISION_META_KEYS,
    MODEL_ERROR_ACTION,
    MODEL_TRUNCATED_ACTION,
    TOOL_PROTOCOL_NATIVE,
    is_untrusted_directive_source,
)
from jvagent.action.orchestrator.loop_helpers import (
    grounding_observations as _grounding_observations,
)
from jvagent.action.orchestrator.loop_helpers import (
    salvage_partial_answer as _salvage_partial_answer,
)
from jvagent.action.orchestrator.loop_helpers import text_candidate as _text_candidate
from jvagent.action.orchestrator.prompts import (
    render_capabilities_section,
    render_skills_section,
)
from jvagent.action.orchestrator.tools import elide_middle
from jvagent.action.orchestrator.turn_cache import (
    get_prompt_cache,
    set_prompt_cache,
    update_prompt_cache,
)
from jvagent.action.orchestrator.turn_state import RecentCall, TickOutcome, TurnState
from jvagent.action.parameters import (
    accumulate_skill_parameters,
    orchestration_parameters,
    render_parameters,
    reply_core_parameters,
)

if TYPE_CHECKING:
    from jvagent.action.interact.interact_walker import InteractWalker

logger = logging.getLogger(__name__)


def _orch():
    """Late-bound orchestrator module so tests can monkeypatch re-exported helpers."""
    from jvagent.action.orchestrator import orchestrator_interact_action

    return orchestrator_interact_action


def _stamp_observations(
    observations: List[Dict[str, Any]], since: int, meta: Dict[str, Any]
) -> None:
    """Tie the first observation a decision produced back to that decision.

    Native protocol (ADR-0044): the provider's tool-call id (``call_id`` /
    ``group_id``), the tool it named and the arguments it sent (``call_tool`` /
    ``call_args``), and any prose it emitted (``assistant_text``) are attached
    to the first non-server-prep observation appended after the decision — the
    dispatched result, or the guard note that stood in for it. Server-prep notes
    (skill-session bootstraps, re-grounding) are never model results and stay
    plain harness notes. No-op for decisions without metadata (JSON protocol,
    canned test decisions).
    """
    if not meta:
        return
    for obs in observations[since:]:
        if not isinstance(obs, dict) or obs.get("kind") == "server_prep":
            continue
        if obs.get("call_id") or obs.get("assistant_text"):
            return  # already stamped
        for key, value in meta.items():
            if value not in (None, ""):
                obs.setdefault(key, value)
        return


class OrchestratorLoopMixin:
    def _no_decision_nudge(self) -> str:
        """The observation appended when the model returned nothing usable."""
        protocol = getattr(self, "_protocol", None)
        if callable(protocol) and protocol() == TOOL_PROTOCOL_NATIVE:
            return (
                "(Your previous response contained neither a tool call nor a "
                "reply. Take exactly one step now: call one tool, or reply to "
                "the user in plain text.)"
            )
        return (
            "(Your previous response was not a single valid JSON object. Reply "
            "with exactly ONE JSON object for your next step — a tool call or a "
            "final answer. Keep it short.)"
        )

    def _parameter_pool(self, visitor: Any) -> List[Any]:
        """The turn's parameter pool — the single read path for every rule.

        Prefers the interaction pool (core + action-contributed + skill-declared
        + queued, already unioned upstream). Without one, falls back to this
        action's own params PLUS the response core: the orchestrator's native
        set is orchestration-scoped only, so its list alone would never contain
        a response-scoped rule such as grounding, which it nonetheless enforces.
        """
        interaction = getattr(visitor, "interaction", None) if visitor else None
        pool = getattr(interaction, "parameters", None) if interaction else None
        try:
            base = list(pool) if pool else []
        except TypeError:  # not iterable — treat as absent rather than crashing
            base = []
        if not base:
            base = list(self.parameters or [])
        # The interaction pool is orchestration-scoped by construction, so a
        # response-scoped rule (grounding, voice, length) would be invisible to
        # a lookup by key. Union the response core in unconditionally; an
        # operator override already in the pool still wins, because
        # resolve_parameters() ranks agent tier above the core default.
        return base + reply_core_parameters()

    @staticmethod
    def _grounding_corpus(
        utterance: str,
        history: List[Dict[str, str]],
        observations: List[Dict[str, Any]],
        session_context: str = "",
        identity_section: str = "",
    ) -> str:
        """Everything the agent can legitimately answer from this turn: the user's
        message, the conversation so far, this turn's tool results, the agent's
        configured identity, and the SESSION CONTEXT block (ADR-0042), which the
        harness itself declares authoritative. The identity must be included:
        otherwise a correct first-person answer using the configured agent name
        is treated as an unsupported claim. Without the session context, a
        correct "it is 2026" read straight from the clock was deflected as an
        invented year, twice per time question, live.
        """
        parts: List[str] = [
            identity_section or "",
            session_context or "",
            utterance or "",
        ]
        for message in history or []:
            parts.append(str(message.get("content", "")))
        for obs in observations or []:
            parts.append(str(obs.get("observation", "")))
            parts.append(str(obs.get("args", "")))
        return "\n".join(parts)

    @staticmethod
    def _handoff_in_observations(observations) -> bool:
        """True only on the first hand-off statement this turn.

        ``Hand-off already stated`` must not arm the sales-sentence guard —
        follow-up optional captures acknowledge the new detail without
        restating that the request is with the team. The engine now marks those
        directives explicitly, so a sync observation earlier in the same turn
        cannot re-arm the guard against the capture that just ran.
        """
        from jvagent.action.leadgen.engine import HANDOFF_ALREADY_STATED_MARKER

        texts = []
        for obs in observations or ():
            text = str(obs.get("observation", "") if isinstance(obs, dict) else obs)
            texts.append(text)
        # Marker may appear alone on observation ``directive`` (no trailing space).
        if any(HANDOFF_ALREADY_STATED_MARKER in text for text in texts):
            return False
        return any("Hand-off is complete" in text for text in texts)

    def _grounding_deflection(
        self,
        text: str,
        substantive_tool_calls: int,
        corpus: str = "",
        visitor=None,
        handoff_required: bool = False,
        guard_keys: Optional[Tuple[str, ...]] = None,
    ):
        """Guard observation from any ``enforcement: guard`` parameter in force.

        The rule and its enforcement now live together (ADR-0037 §2.2): the
        parameter that says "don't state facts you haven't verified" is the same
        object that names the detectors proving it. Previously the loop carried
        hardcoded flags beside the rule, so editing the parameter changed the
        prompt and nothing else.

        *guard_keys* limits the check to those parameter keys. The normal final
        and reply egress call this with no filter and a deflection budget. The
        post-hard-stop partial-compose calls it ground-only, because that path
        has no retry: a rule the turn never had a chance to satisfy must not
        turn an otherwise usable answer into a generic stop.
        """
        from jvagent.action.parameters import (
            ENFORCEMENT_GUARD,
            detectors_for,
            parameters_with_enforcement,
        )

        pool = self._parameter_pool(visitor)
        context = {
            "substantive_tool_calls": substantive_tool_calls,
            "corpus": corpus,
            "handoff_required": bool(handoff_required),
        }
        for param in parameters_with_enforcement(pool, ENFORCEMENT_GUARD):
            if guard_keys is not None and str(param.get("key") or "") not in guard_keys:
                continue
            for detector in detectors_for(param, ENFORCEMENT_GUARD):
                try:
                    violation = detector(text, context)
                except Exception as exc:  # pragma: no cover - defensive
                    logger.warning(
                        "orchestrator: guard detector for %r failed: %s",
                        param.get("key"),
                        exc,
                    )
                    continue
                if violation:
                    return {
                        "tool": "(guard)",
                        "guard": str(param.get("key") or "grounding"),
                        "args": {},
                        "observation": f"({violation})",
                    }
        return None

    async def _absorb_skill_parameters(self, visitor, docs) -> str:
        """Pool an in-force skill's parameters and re-render the loop section.

        Response-scoped rules reach the reply compose on their own, because that
        reads the interaction pool at compose time. Orchestration-scoped ones
        would not: the loop's parameters_section is rendered once at turn start,
        so a skill activating mid-turn would have its rules ignored for the rest
        of that turn. Re-rendering keeps both scopes honest.
        """
        interaction = getattr(visitor, "interaction", None)
        if interaction is None or not docs:
            return ""
        try:
            changed = await accumulate_skill_parameters(interaction, docs)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("orchestrator: skill parameter accumulation failed: %s", exc)
            return ""
        if not changed:
            return ""
        try:
            await interaction.save()
        except Exception:
            logger.debug(
                "orchestrator: interaction save failed while absorbing skill parameters; they apply this turn but are not persisted",
                exc_info=True,
            )
        pool = self._parameter_pool(visitor)
        section = render_parameters(
            orchestration_parameters(pool) + reply_core_parameters()
        )
        cache = get_prompt_cache()
        if cache:
            update_prompt_cache("parameters", section)
        return section

    async def _next_decision(
        self,
        visitor: "InteractWalker",
        *,
        utterance: str,
        history: List[Dict[str, str]],
        visible_tools: List[Any],
        observations: List[Dict[str, Any]],
        flow_note: str,
        skills_section: str,
        gear: str,
        lean_surface: bool,
        plan_note: str,
        capabilities_section: str,
        parameters_section: str,
        nd_streak: int,
        model_failures: int,
    ):
        """Obtain this tick's decision and classify it.

        Returns ``(decision, outcome, nd_streak, model_failures)``. ``outcome``
        is ``"ok"`` (a decision to normalise), ``"retry"`` (a transient model
        fault or unusable output was noted — take another tick), or a terminal
        ``"model_error"`` / ``"no_decision"`` the caller ends the loop with.

        A provider that returned several tool calls at once (despite parallel
        calls being disabled) had the extras queued by ``_run_model``; those are
        drained before the model is asked again so every call it made gets a
        result in the transcript.
        """
        pending = list(get_prompt_cache().get("pending_decisions") or [])
        if pending:
            decision = pending.pop(0)
            update_prompt_cache("pending_decisions", pending)
        elif self._turn_budget_exhausted(visitor):
            # ADR-0046 budget guard: this turn's model calls have met the
            # per-turn cost ceiling — no further tick; the caller ends the loop
            # and the partial-compose delivers what was gathered.
            return None, BUDGET_EXHAUSTED, nd_streak, model_failures
        else:
            decision = await self._run_model(
                visitor,
                utterance,
                history,
                visible_tools,
                observations,
                flow_note,
                skills_section,
                gear=gear,
                lean=lean_surface,
                plan_note=plan_note,
                capabilities_section=capabilities_section,
                parameters_section=parameters_section,
            )
        fault = decision.get("action") if isinstance(decision, dict) else None
        if fault == MODEL_ERROR_ACTION:
            # The provider failed (after the model layer's own retries). One
            # more attempt covers a transient blip; a second failure ends the
            # turn honestly — the user is told the model is unavailable, never
            # asked to rephrase.
            model_failures += 1
            if model_failures >= 2:
                return None, "model_error", nd_streak, model_failures
            return None, "retry", nd_streak, model_failures
        model_failures = 0
        if fault == MODEL_TRUNCATED_ACTION or decision is None:
            # Nothing usable came back: the output hit the completion ceiling
            # (say so — a generic "invalid JSON" nudge sends the model chasing
            # the wrong fix) or was garbled (common when a verbose thinking model
            # overruns the token cap). One transient miss → nudge and retry with
            # the tool surface intact; only a persistent streak falls through to
            # the partial-compose (work-done-but-can't-emit).
            nd_streak += 1
            if nd_streak >= 3:
                return None, "no_decision", nd_streak, model_failures
            if fault == MODEL_TRUNCATED_ACTION:
                note = (
                    "(Your previous response was cut off by the output length "
                    "limit before it was complete. Respond again more concisely — "
                    "a shorter reply, or a single tool call carrying only the "
                    "arguments it needs.)"
                )
                tag = "(truncated)"
            else:
                note = self._no_decision_nudge()
                tag = "(parse)"
            observations.append({"tool": tag, "args": {}, "observation": note})
            return None, "retry", nd_streak, model_failures
        return decision, "ok", 0, model_failures

    async def _companion_gate(
        self,
        visitor: "InteractWalker",
        active_skill_doc: Any,
        tool_name: str,
        args: Dict[str, Any],
        locked_companion_skill_names: Set[str],
        loop_actions: List[Any],
        observations: List[Dict[str, Any]],
        soft_abandon_evaluated: bool,
        soft_abandon_streak: int,
        soft_abandon_title: str,
    ):
        """The companion gate for ``use_skill`` under a task-lock.

        Returns ``None`` when the gate does not apply (no lock, not
        ``use_skill``, or the requested skill is the locked one / a declared
        companion). Otherwise ``(outcome, evaluated, streak, title)`` where
        ``outcome`` is ``"bounce"`` (an observation was appended; the caller
        takes another tick) or ``"unlock"`` (ADR-0034 L5 soft-abandon applied;
        the caller drops the lock and re-runs the same utterance on the free
        surface).

        Two-strike soft-abandon: a non-companion ``use_skill`` under a task-lock
        skill is a strike (the model chose to switch rather than continue).
        Counted once per turn and escalated deterministically — streak 1
        bounces, streak 2 also asks the one-turn switch question, and a streak
        past the ask is the user's "yes": the bound action's abandon policy
        applies and the lock releases.
        """
        requested = (args or {}).get("name")
        if (
            active_skill_doc is None
            or tool_name != "use_skill"
            or not requested
            or requested == active_skill_doc.name
            or requested in locked_companion_skill_names
        ):
            return None
        if not soft_abandon_evaluated:
            soft_abandon_evaluated = True
            from jvagent.action.orchestrator.skill_tasks import action_for_skill

            locked_bound = action_for_skill(active_skill_doc, loop_actions)
            collected = await continuation.task_lock_progress_count(
                locked_bound, active_skill_doc.name, visitor
            )
            soft_abandon_streak = await continuation.note_soft_abandon_strike(
                visitor, active_skill_doc.name, collected_count=collected
            )
            soft_abandon_title = await continuation.task_lock_title(
                locked_bound, active_skill_doc
            )
            if (
                soft_abandon_streak > continuation.SOFT_ABANDON_ASK_STRIKE
                and await continuation.apply_soft_abandon(
                    visitor, locked_bound, active_skill_doc.name
                )
            ):
                return (
                    "unlock",
                    soft_abandon_evaluated,
                    soft_abandon_streak,
                    soft_abandon_title,
                )
        if soft_abandon_streak == continuation.SOFT_ABANDON_ASK_STRIKE:
            note = (
                f"({requested} cannot be started while "
                f"{active_skill_doc.name} is in progress. "
                'Before switching, ask the user: "Want me '
                f"to set aside the {soft_abandon_title} for "
                'now and help with that instead?" and wait '
                "for their answer.)"
            )
        else:
            allowed = ", ".join(sorted(locked_companion_skill_names)) or "none"
            note = (
                f"({requested} cannot be started "
                f"while {active_skill_doc.name} is in progress. "
                f"Permitted companions: {allowed}. Finish or "
                "cancel the active task first, then switch.)"
            )
        observations.append({"tool": tool_name, "args": args, "observation": note})
        return "bounce", soft_abandon_evaluated, soft_abandon_streak, soft_abandon_title

    async def _prepare_turn(self, visitor: "InteractWalker") -> Optional[TurnState]:
        """Everything the turn needs before the first tick.

        Split out of ``_run_loop`` so the boundary between deciding *what this
        turn is* and *stepping it* is explicit and typed rather than implied by
        390 lines of shared scope. Returns ``None`` when the turn is already
        finished here — a locked flow that ran, or a drained task that replied.
        """
        loop_t0 = time.perf_counter()
        tool_timings: List[Dict[str, Any]] = []
        activated: List[str] = []
        visible: Set[str] = set()
        skill_docs: List[Any] = []
        utterance = getattr(visitor, "utterance", "") or ""

        # Accumulate every action's scoped params onto the interaction so they
        # flow through the subsystem of record (observable + deduped) and each
        # injection site renders its scope.
        interaction = getattr(visitor, "interaction", None)
        await self._accumulate_parameters(interaction, visitor)

        # Conversation cost ceiling (ADR-0046): a turn that starts over it makes
        # no model call at all — the user is told plainly, and the activation
        # event records why.
        if self._conversation_budget_exhausted(visitor):
            await self._send_reply(visitor, self.budget_exhausted_text)
            await self._record_orchestrator_activation(
                visitor,
                continuation_mode="none",
                flow_owner=None,
                tools_invoked=[],
                tick_count=0,
                ended_via="conversation_budget",
                activated=activated,
                loop_duration_ms=int((time.perf_counter() - loop_t0) * 1000),
                tool_timings=tool_timings,
            )
            return None

        # Resolve the active flow first so the surface gates its tool into the
        # prompt only when relevant (active flow, or anchor-relevant utterance).
        flow_tool_names = await self._routable_flow_tool_names()
        flow_owner = _orch().active_flow_owner(visitor, flow_tool_names=flow_tool_names)
        surface_meta: Dict[str, Any] = {}
        tools = await self._assemble_tools(
            visitor, activated, visible, flow_owner, utterance, skill_docs, surface_meta
        )
        lean_surface = bool(surface_meta.get("lean"))
        skill_names = {getattr(d, "name", "") for d in skill_docs}
        blocked_skill_notes = surface_meta.get("blocked_skill_notes") or []
        skills_section = render_skills_section(skill_docs, blocked_skill_notes)
        # SESSION CONTEXT (ADR-0042): turn-stable clock + channel ground truth.
        # Replaces the former CURRENT CHANNEL prepend on skills_section.
        try:
            app = await self.get_app()
        except Exception:
            app = None
        from jvagent.action.orchestrator.session_context import render_session_context

        session_context_section = await render_session_context(visitor, app=app)
        # Advertised abilities: each enabled action's get_capabilities() merged
        # with the skill descriptions. Sourced from the actions/skills directly
        # (not the lean-surfaced tool list), so it stays complete even when most
        # callable tools are hidden behind find_tool — the model then never
        # under-claims an ability ("I can't sign you up…" while holding the
        # signup flow). Stable for the turn.
        capabilities_section = render_capabilities_section(
            await self._collect_capabilities(skill_docs)
        )
        # Orchestration-scoped rules from the accumulated pool, rendered into the
        # system prompt — they govern how the executive reasons. Response-scoped
        # rules belong to the reply compose, not here. Falls back to this action's
        # own orchestration core when the interaction has no pool yet.
        # The orchestration rules govern how the executive reasons; the core
        # response params are applied here too as safeguards, because the
        # executive can author a user-facing reply directly (the fast ``reply``
        # path applies no compose-time shaping). The reply compose renders the
        # response set as well — whichever path produces user text is hardened.
        _pool = self._parameter_pool(visitor)
        parameters_section = render_parameters(
            orchestration_parameters(_pool) + reply_core_parameters()
        )
        set_prompt_cache(
            {
                "identity": await self._render_identity(),
                "session_context": session_context_section,
                "capabilities": capabilities_section,
                "parameters": parameters_section,
                "skills_section": skills_section,
            }
        )

        # Hard turn-lock (lock_active_flow): when a control-task points to an IA
        # that furnished a tool, restrict the callable surface to that one tool
        # and dispatch it — the loop can only continue the flow, never route
        # elsewhere. The IA's tool is visitor-bound, AC-gated, and terminal
        # (so it owns the turn's output). The IA receives all input including
        # off-topic; interruption/cancel is the IA's own concern.
        if self.lock_active_flow and flow_owner and flow_owner in tools:
            tool_t0 = time.perf_counter()
            locked_timeout = float(
                self._channel_cfg(visitor, "tool_call_timeout", self.tool_call_timeout)
                or 0.0
            )
            try:
                if locked_timeout > 0:
                    locked_result = (
                        await asyncio.wait_for(
                            tools[flow_owner].run({}),
                            timeout=locked_timeout,
                        )
                    ) or ""
                else:
                    locked_result = (await tools[flow_owner].run({})) or ""
            except asyncio.TimeoutError:
                locked_result = (
                    f"(tool error: locked flow {flow_owner} timed out after "
                    f"{locked_timeout}s)"
                )
            tool_timings.append(
                {
                    "name": flow_owner,
                    "duration_ms": int((time.perf_counter() - tool_t0) * 1000),
                }
            )
            interaction = getattr(visitor, "interaction", None)
            # The locked IA "emits" either by setting a response OR by queuing a
            # directive (the directive-based publishing pattern — `_egress`
            # renders it after the loop). Checking only `interaction.response`
            # missed the directive path, so the orchestrator mistook a publishing
            # IA for a silent one and echoed the IA-as-tool status sentinel
            # ("(ran X)") as a spurious reply/directive (ADR-0013 follow-up).
            emitted = self._ia_emitted(interaction)
            ended = "locked"
            if not emitted:
                # The IA ran but produced nothing user-facing. NEVER echo its
                # internal status sentinel ("(ran X)" / "(no visitor available)"
                # / "(flow error: …)") — those are loop-internal. Surface a clean
                # message instead.
                #
                # EVERY non-emitting locked turn — access-denied, a thrown
                # error, or a silently-non-emitting IA — must count toward the
                # escape streak. Otherwise a flow that denies access (AC revoked
                # mid-flow) or runs without ever emitting/completing traps the
                # user behind the turn-lock forever: the same dead-end reply on
                # every subsequent turn, with no way to route elsewhere. After
                # LOCKED_FLOW_ERROR_LIMIT consecutive dead-ends the owning
                # control-task is abandoned so the next turn runs the loop.
                # AUDIT-orchestrator HIGH.
                res = locked_result.strip()
                if "access denied" in res.lower():
                    ended = "locked_denied"
                    reply = (
                        "You don't currently have access to continue this. Let "
                        "me know if there's something else I can help with."
                    )
                elif res.startswith("(flow error") or res.startswith("(tool error"):
                    ended = "locked_error"
                    reply = self.clarify_text
                else:
                    ended = "locked_silent"
                    reply = self.clarify_text
                if await _orch().note_locked_flow_error(visitor, flow_owner):
                    ended = f"{ended}_escape"
                await self._emit_reply(visitor, reply)
            else:
                # A working flow resets the failure streak.
                await _orch().clear_locked_flow_error(visitor, flow_owner)
            await self._record_orchestrator_activation(
                visitor,
                continuation_mode="locked",
                flow_owner=flow_owner,
                tools_invoked=[flow_owner],
                tick_count=0,
                ended_via=ended,
                activated=activated,
                loop_duration_ms=int((time.perf_counter() - loop_t0) * 1000),
                tool_timings=tool_timings,
            )
            await self._finalize_plan(visitor)
            return None

        if flow_owner and flow_owner not in tools:
            # Locked-in skill tasks use the skill name as owner_action — they
            # are not routable IA tools, so exempt them from the orphan sweep.
            # Skip the sweep entirely when action enumeration failed — an empty
            # or partial tool map must not cancel a healthy in-progress flow.
            if getattr(self, "_actions_enum_failed", False):
                logger.warning(
                    "orchestrator: skipping orphan flow sweep — action "
                    "enumeration failed (owner=%s)",
                    flow_owner,
                )
            else:
                _locked_skill_names: Set[str] = {
                    d.name
                    for d in skill_docs
                    if getattr(d, "task_lock", False) and getattr(d, "name", None)
                }
                await _orch().cancel_orphan_flow_tasks(
                    visitor,
                    routable_tool_names=set(tools.keys()),
                    locked_skill_names=_locked_skill_names,
                )
                flow_owner = _orch().active_flow_owner(
                    visitor, flow_tool_names=flow_tool_names
                )

        flow_note = _orch().active_flow_note(flow_owner) if flow_owner else ""

        # Resumable-plan note (ADR-0019): a multi-step plan recorded on a prior
        # turn that still has pending steps is re-surfaced so the model resumes
        # it instead of re-planning. Resolved once at turn start (a plan the
        # model creates *this* turn doesn't need a resume note). Soft, like the
        # flow note — never a hard lock.
        plan_note = (
            _orch().plan_resume_note(
                _orch().active_plan(visitor, owner=self.get_class_name())
            )
            if self.planning
            else ""
        )

        agent = await self._safe_agent()
        loop_actions = await self._enabled_actions(agent) if agent else [self]

        observations: List[Dict[str, Any]] = []
        # Pre-loop upload ingestion (ADR-0021 S4): persist EVERY uploaded file in
        # visitor.data to per-user storage as ONE consolidated source="upload"
        # artifact each — images enriched in place with a per-image
        # interpretation (file + understanding in a single artifact). Returns the
        # image interpretation(s) to seed the loop. Best-effort; never blocks.
        try:
            vision_seed = await self._ingest_uploads(visitor)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("orchestrator: upload ingestion failed: %s", exc)
            vision_seed = ""
        # Fallback to the standalone vision reflex only when ingestion produced
        # no image interpretation (e.g. ingest_uploads disabled) — preserves
        # vision for that config without double-interpreting images.
        if not vision_seed:
            vision_seed = await self._vision_reflex(visitor)
        if vision_seed:
            observations.append(
                {
                    "tool": "interpret_images",
                    "args": {},
                    "observation": f"Interpretation of attached image(s): {vision_seed}",
                }
            )
        else:
            # No new image, but the user may be referring back to one shown
            # earlier — deterministically recall its stored interpretation so a
            # weak model doesn't claim it can't remember (ADR-0021 S3).
            recall_seed = await self._artifact_recall_seed(visitor)
            if recall_seed:
                observations.append(
                    {
                        "tool": "get_artifact",
                        "args": {},
                        "observation": (
                            "Recalled interpretation of image(s) the user shared "
                            f"earlier in this conversation:\n{recall_seed}"
                        ),
                    }
                )

        await self._seed_proactive_dispatch(visitor, skill_docs, tools, observations)

        active_skill_doc = await self._find_active_task_lock_skill_doc(
            visitor, skill_docs, loop_actions
        )

        if active_skill_doc is None and self._should_auto_start_skills(
            visitor,
            skill_docs,
            active_skill_doc=active_skill_doc,
            flow_owner=flow_owner,
        ):
            first_locked = await self._seed_auto_start_skills(
                visitor, skill_docs, tools, observations
            )
            if first_locked is not None:
                active_skill_doc = first_locked
            elif activated:
                for doc in skill_docs:
                    if getattr(doc, "task_lock", False) and doc.name in activated:
                        active_skill_doc = doc
                        break

        in_force = [d for d in skill_docs if getattr(d, "always_active", False)]
        if active_skill_doc is not None and active_skill_doc not in in_force:
            in_force.append(active_skill_doc)

        refreshed = await self._absorb_skill_parameters(visitor, in_force)
        if refreshed:
            parameters_section = refreshed

        if active_skill_doc is not None:
            prep_obs_before = len(observations)
            tools, visible, skills_section = await self._apply_active_task_lock_skill(
                active_skill_doc,
                loop_actions,
                visitor,
                utterance,
                tools,
                visible,
                activated,
                observations,
                skill_docs=skill_docs,
            )
            await self._emit_server_prep_tool_thoughts(
                visitor, observations, since_index=prep_obs_before
            )

        from jvagent.action.orchestrator.skill_tasks import (
            prune_task_lock_tools_for_actions,
        )

        await prune_task_lock_tools_for_actions(loop_actions, visitor, tools, visible)

        # Companion capabilities the active lock permits. Skill names gate
        # use_skill (a side-skill like FAQ is allowed; switching to an unrelated
        # skill is not). Tool names mark a companion detour so the parent task can
        # be re-grounded the moment the side request is handled.
        locked_companion_skill_names: Set[str] = set()
        locked_companion_tools: Set[str] = set()
        if active_skill_doc is not None:
            from jvagent.action.orchestrator.skill_tasks import (
                _companion_surface,
                resolve_lock_companions,
            )

            _companion_skills, _companion_globs = resolve_lock_companions(
                active_skill_doc, skill_docs
            )
            locked_companion_skill_names = {
                d.name for d in _companion_skills if getattr(d, "name", None)
            }
            _allowed, _ = _companion_surface(_companion_skills, _companion_globs, tools)
            # Tool names only — use_skill is handled by the skill-name branch.
            locked_companion_tools = {t for t in _allowed if t != "use_skill"}

        budget = max(
            1,
            int(
                self._channel_cfg(visitor, "activation_budget", self.activation_budget)
            ),
        )
        history = await self._history(visitor)
        ticks = 0
        ended_via = "budget"
        recent_calls: Deque[RecentCall] = deque(
            maxlen=max(2, int(self.repeat_guard_window or 8))
        )
        # Directive contract: a tool result carries the authoritative next step.
        # ``pending_chain`` holds a tool the model MUST call before it can finalize
        # (so it can't fabricate "you're all set" without running it); a terminal
        # "Tell the user or ask the user:" directive with no chain is the turn's reply and is
        # delivered directly in the loop body (so the model can't re-decide and
        # re-run the same tool). Both are enforced below — generically, no tool
        # is named in code.
        pending_chain: Optional[str] = None
        chain_deflections = 0
        # Plan-completion guard (thin, plan-gated): when an active multi-step plan
        # still has open steps, a bare "I'll do X next" narration (coerced to a
        # reply) or a premature ``final`` is deflected once so the loop keeps
        # going instead of ending the turn mid-task. Bounded so a deliberate
        # reply/finish is never blocked for long.
        plan_deflections = 0
        # Grounding guard: a reply claiming it consulted a source while the
        # turn ran NO substantive tool is false by construction. Bounded so a
        # genuine reply is never blocked for long.
        grounding_deflections = 0
        # Named-tool steering guard (block_raw_tool_invocation): tools the user
        # named literally this turn, deflected once each so the model re-plans
        # from intent rather than obeying the named tool.
        user_named_tools = (
            self._user_named_tools(utterance, set(tools.keys()))
            if self.block_raw_tool_invocation
            else frozenset()
        )
        deflected_named: Set[str] = set()
        # ADR-0034 L5 two-strike soft-abandon: evaluate the strike once per turn
        # at the companion gate, then reuse the decision on any repeat gate hit
        # within the same turn.
        soft_abandon_evaluated = False
        soft_abandon_streak = 0
        soft_abandon_title = ""
        nd_streak = 0  # consecutive unparseable model decisions
        # Model gearing (ADR-0016 / ADR-0041): light until multi-step.
        substantive_tool_calls = 0
        ticks_light = 0
        ticks_heavy = 0
        started = time.time()
        max_duration_seconds = float(
            self._channel_cfg(
                visitor, "max_duration_seconds", self.max_duration_seconds
            )
            or 0.0
        )
        deadline = started + max_duration_seconds if max_duration_seconds > 0 else 0.0

        # The transient ack only applies once the heavy model is engaged (it is
        # the slow gear) — scheduled on the first heavy tick below, not up front.
        ack_task: Optional["asyncio.Task"] = None
        ack_started = False

        # Standing store drain (ADR-0026 §3/§2.4): the orchestrator watches the work
        # graph every turn, independent of any skill turn-lock. Dispatch non-skill
        # runnable tasks via their registered runners first; a task that blocks on
        # external input owns the turn's egress. Inert until a consumer registers a
        # runner — SKILL tasks fall through to the skill path/loop below.
        drain_directive = await self._drain_runnable_tasks(visitor, observations)
        if drain_directive:
            await self._send_reply(visitor, drain_directive, compose=True)
            ended_via = "drain_reply"
            return None

        return TurnState(
            ack_started=ack_started,
            ack_task=ack_task,
            activated=activated,
            active_skill_doc=active_skill_doc,
            budget=budget,
            capabilities_section=capabilities_section,
            chain_deflections=chain_deflections,
            deadline=deadline,
            deflected_named=deflected_named,
            ended_via=ended_via,
            flow_note=flow_note,
            flow_owner=flow_owner,
            grounding_deflections=grounding_deflections,
            history=history,
            interaction=interaction,
            recent_calls=recent_calls,
            lean_surface=lean_surface,
            locked_companion_skill_names=locked_companion_skill_names,
            locked_companion_tools=locked_companion_tools,
            loop_actions=loop_actions,
            loop_t0=loop_t0,
            nd_streak=nd_streak,
            observations=observations,
            parameters_section=parameters_section,
            pending_chain=pending_chain,
            plan_deflections=plan_deflections,
            plan_note=plan_note,
            refreshed=refreshed,
            skill_docs=skill_docs,
            skill_names=skill_names,
            skills_section=skills_section,
            soft_abandon_evaluated=soft_abandon_evaluated,
            soft_abandon_streak=soft_abandon_streak,
            soft_abandon_title=soft_abandon_title,
            substantive_tool_calls=substantive_tool_calls,
            ticks=ticks,
            ticks_heavy=ticks_heavy,
            ticks_light=ticks_light,
            tool_timings=tool_timings,
            tools=tools,
            user_named_tools=user_named_tools,
            utterance=utterance,
            visible=visible,
        )

    async def _run_loop(self, visitor: "InteractWalker") -> None:
        """Prepare the turn, step it tick by tick, then close it.

        ``_prepare_turn`` decides what the turn *is*; :meth:`_tick` steps it once
        per model decision and reports how the loop should proceed
        (:class:`TickOutcome`); :meth:`_after_loop` turns an exhausted loop into
        an answer; :meth:`_close_turn` always runs (ack, plan lifecycle,
        telemetry). Every method reads and writes the same :class:`TurnState`,
        so the loop's working set is one typed object rather than a scope.
        """
        state = await self._prepare_turn(visitor)
        if state is None:
            return  # the turn was completed during preparation
        state.last_obs_len = len(state.observations)
        try:
            while state.budget > 0:
                outcome = await self._tick(visitor, state)
                if outcome.ended_via is not None:
                    state.ended_via = outcome.ended_via
                if outcome.kind == TickOutcome.RETURN:
                    return
                if outcome.kind == TickOutcome.BREAK:
                    break
            await self._after_loop(visitor, state)
        finally:
            await self._close_turn(visitor, state)

    # ------------------------------------------------------------------
    # One tick
    # ------------------------------------------------------------------

    async def _tick(self, visitor: "InteractWalker", state: TurnState) -> TickOutcome:
        """One think-act-observe step: obtain a decision, then act on it.

        Returns how the loop proceeds. ``continue`` = take another tick;
        ``break`` = the loop is over and :meth:`_after_loop` decides the
        egress; ``return`` = the turn's output has been delivered.
        """
        if state.deadline and time.time() > state.deadline:
            return TickOutcome.stop("duration")
        state.budget -= 1
        state.ticks += 1
        _stamp_observations(state.observations, state.last_obs_len, state.last_dec_meta)
        # Gear selection (sticky, ADR-0041): heavy once a skill is active,
        # planning is on, or after the first substantive tool. Single-model
        # agents always run heavy.
        gear = self._select_gear(
            state.substantive_tool_calls,
            bool(state.activated) or state.active_skill_doc is not None,
            plan_open=bool(state.plan_note),
        )
        if gear == "light":
            state.ticks_light += 1
        else:
            state.ticks_heavy += 1
        state.last_gear = gear
        # Arm the transient ack only once the turn proves COMPLEX — a skill is
        # active, or it has made multiple substantive tool calls. Simple
        # single-tool / reply-only turns never surface a "working on it" line
        # (and so it can't trail after a fast reply).
        if not state.ack_started and (
            bool(state.activated) or state.substantive_tool_calls >= 2
        ):
            state.ack_started = True
            state.ack_task = self._schedule_first_emit_ack(visitor)
        visible_tools = [state.tools[n] for n in state.visible if n in state.tools]
        decision, outcome, state.nd_streak, state.model_failures = (
            await self._next_decision(
                visitor,
                utterance=state.utterance,
                history=state.history,
                visible_tools=visible_tools,
                observations=state.observations,
                flow_note=state.flow_note,
                skills_section=state.skills_section,
                gear=gear,
                lean_surface=state.lean_surface,
                plan_note=state.plan_note,
                capabilities_section=state.capabilities_section,
                parameters_section=state.parameters_section,
                nd_streak=state.nd_streak,
                model_failures=state.model_failures,
            )
        )
        if outcome in ("model_error", "no_decision", BUDGET_EXHAUSTED):
            return TickOutcome.stop(outcome)
        if outcome == "retry" or decision is None:
            return TickOutcome.CONTINUE_
        # Strip the native-protocol bookkeeping before normalising so it can
        # never be folded into tool arguments; it is re-attached to the
        # observation this decision produces (see _stamp_observations).
        state.last_dec_meta = {
            k[1:]: decision.pop(k)
            for k in list(decision.keys())
            if k in DECISION_META_KEYS
        }
        state.last_obs_len = len(state.observations)
        action, tool_name, args = self._normalize(
            decision, state.tools, state.skill_names
        )
        if state.last_dec_meta.get("call_id"):
            state.last_dec_meta["call_tool"] = tool_name
            state.last_dec_meta["call_args"] = dict(args or {})
        if (
            action == "tool"
            and tool_name in state.skill_names
            and tool_name not in state.tools
            and state.active_skill_doc is not None
            and tool_name == getattr(state.active_skill_doc, "name", None)
        ):
            state.observations.append(
                {
                    "tool": tool_name,
                    "args": args,
                    "observation": (
                        f"({tool_name} is the active locked skill, not a "
                        "callable tool. Follow the ACTIVE SKILL procedure "
                        "and use its listed tools, or reply/respond to the "
                        "user. Do not invoke the skill name as a tool.)"
                    ),
                }
            )
            return TickOutcome.CONTINUE_
        # Progress/reasoning line for the UI's REASONING disclosure. Fires on
        # both gears so single-step (light) turns still show their reasoning,
        # not just multi-step heavy ones.
        if self.stream_internal_progress:
            await self._emit_thought(
                visitor, self._progress_line(action, tool_name, args, decision)
            )
        if action == "final":
            return await self._tick_final(visitor, state, decision)
        if action == "tool":
            return await self._tick_tool(visitor, state, tool_name, args)
        # Unknown action — stop rather than loop, but still let the
        # partial-compose deliver whatever the turn gathered.
        return TickOutcome.stop("unknown")

    async def _tick_final(
        self, visitor: "InteractWalker", state: TurnState, decision: Dict[str, Any]
    ) -> TickOutcome:
        """The model wants to finish: guards, then deliver its closing text."""
        if state.pending_chain and state.chain_deflections < 2:
            # A tool result told the model to call ``pending_chain`` next. Don't
            # let it finalize (or claim completion) until that step has run.
            state.chain_deflections += 1
            state.observations.append(
                {
                    "tool": "(guard)",
                    "guard": "chain",
                    "args": {},
                    "observation": (
                        f"(The task is not finished — call "
                        f"{state.pending_chain} now to continue. Do NOT give a "
                        "final answer or claim the process is "
                        "complete until it has run.)"
                    ),
                }
            )
            return TickOutcome.CONTINUE_
        if state.plan_deflections < int(self.plan_completion_max_deflections):
            open_steps = self._open_plan_step(visitor)
            if open_steps:
                # An active multi-step plan still has open steps — don't
                # finalize mid-task. Nudge the model to run the next step (or
                # close the plan if it's really done).
                state.plan_deflections += 1
                state.observations.append(self._plan_drain_nudge(open_steps))
                return TickOutcome.CONTINUE_
        answer = _text_candidate(decision)
        if answer and state.grounding_deflections < int(self.grounding_max_deflections):
            nudge = self._grounding_deflection(
                answer,
                state.substantive_tool_calls,
                self._grounding_corpus(
                    state.utterance,
                    state.history,
                    state.observations,
                    str(get_prompt_cache().get("session_context") or ""),
                    str(get_prompt_cache().get("identity") or ""),
                ),
                visitor,
                handoff_required=self._handoff_in_observations(state.observations),
            )
            if nudge is not None:
                state.grounding_deflections += 1
                state.observations.append(nudge)
                return TickOutcome.CONTINUE_
        if answer:
            await self._maybe_emit_final(visitor, answer)
            return TickOutcome.done("final")
        return await self._finish_empty_final(visitor, state)

    async def _finish_empty_final(
        self, visitor: "InteractWalker", state: TurnState
    ) -> TickOutcome:
        """An empty final is never delivered: nudge once, then clarify.

        The model can stall on contradicting instructions (a directive that
        forbids the sales sentence while turn context requires it). Deflect once
        so it composes from the tools' directives; if it stalls again, send the
        clarify line rather than ending the customer's turn with nothing.
        """
        if state.empty_final_deflections < 1:
            state.empty_final_deflections += 1
            state.observations.append(self._empty_final_nudge())
            return TickOutcome.CONTINUE_
        await self._maybe_emit_final(visitor, self.clarify_text)
        return TickOutcome.done("final")

    @staticmethod
    def _empty_final_nudge() -> Dict[str, Any]:
        """Observation telling the model its empty final is not deliverable."""
        return {
            "tool": "(guard)",
            "guard": "empty_final",
            "args": {},
            "observation": (
                "(Your last message was empty and nothing was sent to the "
                "customer. Compose the reply now from the directive still in "
                "context: one sentence carrying substance, never an empty "
                "message.)"
            ),
        }

    async def _tick_tool(
        self,
        visitor: "InteractWalker",
        state: TurnState,
        tool_name: str,
        args: Dict[str, Any],
    ) -> TickOutcome:
        """The model wants a tool: guards → dispatch → the result's consequences.

        With ``max_concurrent_tools`` > 1 (ADR-0048) the sibling calls the
        provider returned in the same response — queued as pending decisions —
        that pass the same guards are dispatched together in this tick, and
        each result is then weighed in decision order.
        """
        guard = await self._guard_tool_call(visitor, state, tool_name, args)
        if guard is not None:
            return guard
        siblings = await self._guarded_siblings(visitor, state, tool_name)
        if not siblings:
            tool, obs = await self._dispatch_tool(visitor, state, tool_name, args)
            return await self._after_dispatch(
                visitor, state, tool_name, args, tool, obs
            )
        lead = (tool_name, args, dict(state.last_dec_meta))
        return await self._dispatch_batch(visitor, state, [lead] + siblings)

    def _parallel_eligible(self, name: str, tool: Any) -> bool:
        """Only substantive, non-terminal tools share a tick: egress and
        terminal tools end the turn, ``use_skill`` reshapes the surface, and
        the meta tools (find/load) are cheap and order-sensitive."""
        return (
            tool is not None
            and not getattr(tool, "terminal", False)
            and name not in ("reply", "respond", "use_skill")
            and name not in _NON_SUBSTANTIVE_TOOLS
        )

    async def _guarded_siblings(
        self, visitor: "InteractWalker", state: TurnState, lead_name: str
    ) -> List[Tuple[str, Dict[str, Any], Dict[str, Any]]]:
        """The lead call's same-response siblings that may run alongside it.

        Takes up to ``max_concurrent_tools - 1`` pending decisions from the
        lead's ``group_id``, normalises each, runs the pre-dispatch guards on
        it in order (so a duplicate sibling is nudged, never dispatched) and
        returns ``(tool_name, args, meta)`` for those that passed. Decisions
        that are not eligible stay queued for their own tick; a sibling the
        guards refused gets a harness note carrying its call id so the
        transcript still answers every call the model made.
        """
        width = self._max_concurrent_tools()
        group = (state.last_dec_meta or {}).get("group_id")
        if width <= 1 or not group or state.pending_chain:
            return []
        if not self._parallel_eligible(lead_name, state.tools.get(lead_name)):
            return []
        pending = list(get_prompt_cache().get("pending_decisions") or [])
        taken: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = []
        kept: List[Dict[str, Any]] = []
        for decision in pending:
            if len(taken) >= width - 1 or decision.get("_group_id") != group:
                kept.append(decision)
                continue
            meta = {
                k[1:]: decision.pop(k)
                for k in list(decision.keys())
                if k in DECISION_META_KEYS
            }
            action, name, args = self._normalize(
                decision, state.tools, state.skill_names
            )
            if action != "tool" or not self._parallel_eligible(
                name, state.tools.get(name)
            ):
                decision.update({f"_{k}": v for k, v in meta.items()})
                kept.append(decision)
                continue
            meta["call_tool"] = name
            meta["call_args"] = dict(args or {})
            before = len(state.observations)
            guard = await self._guard_tool_call(visitor, state, name, args)
            if guard is None:
                taken.append((name, args, meta))
                continue
            if len(state.observations) == before:
                state.observations.append(
                    {
                        "tool": "(guard)",
                        "guard": "chain",
                        "args": {},
                        "observation": (
                            f"({name} was not run: it repeats a call already "
                            "made this turn.)"
                        ),
                    }
                )
            _stamp_observations(state.observations, before, meta)
        update_prompt_cache("pending_decisions", kept)
        return taken

    async def _dispatch_batch(
        self,
        visitor: "InteractWalker",
        state: TurnState,
        batch: List[Tuple[str, Dict[str, Any], Dict[str, Any]]],
    ) -> TickOutcome:
        """Run a guarded batch concurrently, then weigh each result in order.

        Results land in completion order; they are put back in decision order
        and each is stamped with its own call id so the transcript replays one
        result per call. The repeat guard's error flags are recomputed per
        call (``_dispatch_tool`` marks the most recent entry, which is only
        right for a single dispatch).
        """
        state.parallel_batches += 1
        first = len(state.observations)
        results = await asyncio.gather(
            *(
                self._dispatch_tool(visitor, state, name, args)
                for name, args, _ in batch
            )
        )
        produced = state.observations[first:]
        del state.observations[first:]
        for (name, args, meta), (_tool, obs) in zip(batch, results):
            entry = next(
                (
                    o
                    for o in produced
                    if o.get("tool") == name and str(o.get("args")) == str(args)
                ),
                None,
            )
            if entry is None:  # pragma: no cover - defensive
                entry = {"tool": name, "args": args, "observation": obs}
            else:
                produced.remove(entry)
            for key, value in meta.items():
                if value not in (None, ""):
                    entry.setdefault(key, value)
            state.observations.append(entry)
            text = obs if isinstance(obs, str) else str(obs)
            errored = text.startswith("(tool error:") or " timed out after " in text
            for call in state.recent_calls:
                if call.sig == (name, str(args)):
                    call.errored = errored
        state.observations.extend(produced)
        for (name, args, _meta), (tool, obs) in zip(batch, results):
            outcome = await self._after_dispatch(visitor, state, name, args, tool, obs)
            if outcome.kind != TickOutcome.CONTINUE:
                return outcome
        return TickOutcome.CONTINUE_

    @staticmethod
    def _earlier_result_excerpt(state: TurnState, tool_name: str, args: Any) -> str:
        """Up to 300 chars of what the same call returned earlier this turn.

        Carried inline by the repeat nudge: a model that lost its thread
        (reasoning discarded between ticks, #203) gets the fact it needs in the
        same message rather than a pointer to "above".
        """
        prior = next(
            (
                str(o.get("observation") or "")
                for o in reversed(state.observations)
                if o.get("tool") == tool_name and str(o.get("args")) == str(args)
            ),
            "",
        )
        return elide_middle(prior, 300) if prior else ""

    async def _guard_tool_call(
        self,
        visitor: "InteractWalker",
        state: TurnState,
        tool_name: str,
        args: Dict[str, Any],
    ) -> Optional[TickOutcome]:
        """Pre-dispatch guards, in order. ``None`` means the call may run.

        Each guard either deflects the call (appends an observation and asks for
        another tick) or ends the loop; none of them dispatches anything.
        """
        # Steering guard: the user named this exact tool — deflect it once so
        # tool selection stays the agent's call, driven by the goal rather than
        # the named tool.
        if (
            tool_name in state.user_named_tools
            and tool_name not in state.deflected_named
        ):
            state.deflected_named.add(tool_name)
            state.observations.append(
                {
                    "tool": tool_name,
                    "args": args,
                    "observation": (
                        f"(You may not call {tool_name} just because "
                        "the user named it. Tool selection is your "
                        "responsibility — work out the user's "
                        "underlying goal and choose the right "
                        "tool(s) yourself, or answer directly.)"
                    ),
                }
            )
            return TickOutcome.CONTINUE_
        if (
            state.pending_chain
            and tool_name in ("reply", "respond")
            and state.chain_deflections < 2
        ):
            # A chained step is pending — don't let the model reply (e.g.
            # announce completion) before it runs.
            state.chain_deflections += 1
            state.observations.append(
                {
                    "tool": "(guard)",
                    "guard": "repeat",
                    "args": {},
                    "observation": (
                        f"(The task is not finished — call "
                        f"{state.pending_chain} now, not reply/respond. Do NOT "
                        "tell the user the process is complete until it has run.)"
                    ),
                }
            )
            return TickOutcome.CONTINUE_
        if tool_name in ("reply", "respond") and state.grounding_deflections < int(
            self.grounding_max_deflections
        ):
            nudge = self._grounding_deflection(
                str((args or {}).get("text") or _text_candidate(args or {})),
                state.substantive_tool_calls,
                self._grounding_corpus(
                    state.utterance,
                    state.history,
                    state.observations,
                    str(get_prompt_cache().get("session_context") or ""),
                    str(get_prompt_cache().get("identity") or ""),
                ),
                visitor,
                handoff_required=self._handoff_in_observations(state.observations),
            )
            if nudge is not None:
                state.grounding_deflections += 1
                state.observations.append(nudge)
                return TickOutcome.CONTINUE_
        if tool_name in ("reply", "respond") and state.plan_deflections < int(
            self.plan_completion_max_deflections
        ):
            # Plan-drain: the orchestrator must not COMPLETE the turn
            # (reply/respond is terminal egress) while its active plan still has
            # unfinished steps — whether the reply is bare narration coerced to
            # a reply or a deliberate reply. After the cap the reply passes, so
            # a genuine mid-plan question to the user is never blocked forever.
            open_steps = self._open_plan_step(visitor)
            if open_steps:
                state.plan_deflections += 1
                state.observations.append(self._plan_drain_nudge(open_steps))
                return TickOutcome.CONTINUE_
        # Companion gate: while a skill holds the turn-lock, use_skill may only
        # (re)activate the locked skill itself or a declared companion
        # (ADR-0034 L5 two-strike soft-abandon lives inside).
        gate = await self._companion_gate(
            visitor,
            state.active_skill_doc,
            tool_name,
            args,
            state.locked_companion_skill_names,
            state.loop_actions,
            state.observations,
            state.soft_abandon_evaluated,
            state.soft_abandon_streak,
            state.soft_abandon_title,
        )
        if gate is not None:
            (
                gate_outcome,
                state.soft_abandon_evaluated,
                state.soft_abandon_streak,
                state.soft_abandon_title,
            ) = gate
            if gate_outcome == "unlock":
                state.active_skill_doc = None
                state.locked_companion_skill_names = set()
                state.locked_companion_tools = set()
            return TickOutcome.CONTINUE_
        # Repeat guard (pre-dispatch, audit M7): a model that re-issues a call
        # already made this turn (same tool + args) makes no progress, and
        # re-running a side-effecting tool (queue a task, POST to an API) would
        # duplicate its effects — so the duplicate is never dispatched. The guard
        # remembers the last ``repeat_guard_window`` calls, so an A/B/A/B
        # oscillation is caught as well as a back-to-back repeat. One re-dispatch
        # is allowed when the earlier attempt errored/timed out (transient
        # failures deserve a retry); a third occurrence ends the turn.
        sig = (tool_name, str(args))
        earlier = [c for c in state.recent_calls if c.sig == sig]
        if len(earlier) >= 2:
            # Stop, don't return: the post-loop partial-compose is what turns
            # gathered work into an answer. A bare return skipped it, so a turn
            # that had already activated a skill, planned and fetched a page
            # ended on "Sorry, I didn't quite catch that" and threw all of it
            # away. Observed live on a research → report → assimilate request.
            return TickOutcome.stop("repeat_guard")
        if len(earlier) == 1 and not earlier[-1].errored:
            state.recent_calls.append(RecentCall(sig))
            excerpt = self._earlier_result_excerpt(state, tool_name, args)
            state.observations.append(
                {
                    "tool": "(guard)",
                    "guard": "repeat",
                    "args": {},
                    "observation": (
                        f"(You have already called {tool_name} "
                        "with this exact input"
                        + (
                            f"; it returned: {excerpt}"
                            if excerpt
                            else "; its result is above"
                        )
                        + ". Do NOT repeat the call — use a "
                        "different tool, change the arguments, "
                        'or finish with action "final".)'
                    ),
                }
            )
            return TickOutcome.CONTINUE_
        state.recent_calls.append(RecentCall(sig))
        return None

    async def _dispatch_tool(
        self,
        visitor: "InteractWalker",
        state: TurnState,
        tool_name: str,
        args: Dict[str, Any],
    ) -> Tuple[Optional[Any], Any]:
        """Run the tool (bounded by ``tool_call_timeout``) and record the result.

        Returns ``(tool, obs)``; ``tool`` is ``None`` for an unknown name, in
        which case ``obs`` is the discovery steer. The observation is appended
        here; the repeat guard's record of the call is marked errored when the
        result was a tool error or timeout (so one retry is allowed).
        """
        tool = state.tools.get(tool_name)
        if tool is None:
            # Genuinely unknown name (often a hallucinated tool) — this is where
            # find_tool earns its keep: point the model at discovery instead of
            # letting it guess again.
            obs: Any = (
                f"(no such tool: {tool_name}. Call "
                "find_capability(query) to find the right skill "
                "or tool — e.g. find_capability('add to knowledge "
                "base'), find_capability('fetch url') — then "
                "exact name it returns. Pass gathered text in "
                "tool args; do not invent a write-file detour.)"
            )
        else:
            if self.block_raw_tool_invocation and tool_name not in state.visible:
                # The model named a REAL tool that lean surfacing had hidden.
                # Naming it IS effective intent (not a hallucination), so promote
                # it and run it — an implicit load_tool — rather than dead-ending
                # on a find_tool demand. Dispatch already resolves the full
                # surface; hiding a tool from the prompt never made it
                # uncallable. (The user-named-tool steer guard still blocks tools
                # the *user* dictated.)
                state.visible.add(tool_name)
            # Structured tool thought for the UI's TOOL CALLS panel: tool_call
            # before, tool_result after (shared segment_id so they fold into one
            # element). Substantive tools only.
            tool_seg = (
                f"toolcall-{uuid.uuid4().hex[:10]}"
                if tool_name not in _NON_SUBSTANTIVE_TOOLS
                else None
            )
            if tool_seg:
                await self._emit_tool_thought(
                    visitor, "tool_call", tool_name, tool_seg, args=args
                )
            # Voice-friendly ack: arm the transient ack before the FIRST
            # substantive tool runs, so a slow tool is covered by a
            # spoken/visible "One moment…" instead of dead air. Still gated by
            # first_emit_timeout_ms — fast tools surface nothing.
            if (
                not state.ack_started
                and self.ack_on_first_tool_call
                and tool_name not in _NON_SUBSTANTIVE_TOOLS
            ):
                state.ack_started = True
                state.ack_task = self._schedule_first_emit_ack(visitor)
            tool_call_timeout = float(
                self._channel_cfg(visitor, "tool_call_timeout", self.tool_call_timeout)
                or 0.0
            )
            tool_t0 = time.perf_counter()
            try:
                cached = continuation.completed_tool_observation(tool_name, args)
                if cached is not None:
                    obs = cached
                elif tool_call_timeout > 0:
                    obs = await asyncio.wait_for(
                        tool.run(args), timeout=tool_call_timeout
                    )
                else:
                    obs = await tool.run(args)
            except asyncio.TimeoutError:
                obs = f"(tool {tool_name} timed out after {tool_call_timeout}s)"
            except Exception as exc:
                logger.warning("orchestrator: tool %r raised: %s", tool_name, exc)
                obs = f"(tool error: {exc})"
            state.tool_timings.append(
                {
                    "name": tool_name,
                    "duration_ms": int((time.perf_counter() - tool_t0) * 1000),
                }
            )
            # After (fires on success, timeout, or error — obs is always a
            # string by here).
            if tool_seg:
                await self._emit_tool_thought(
                    visitor, "tool_result", tool_name, tool_seg, obs=obs
                )
        state.observations.append({"tool": tool_name, "args": args, "observation": obs})
        if state.recent_calls:
            text = obs if isinstance(obs, str) else str(obs)
            state.recent_calls[-1].errored = text.startswith("(tool error:") or (
                " timed out after " in text
            )
        return tool, obs

    async def _after_dispatch(
        self,
        visitor: "InteractWalker",
        state: TurnState,
        tool_name: str,
        args: Dict[str, Any],
        tool: Optional[Any],
        obs: Any,
    ) -> TickOutcome:
        """What a tool result means for the turn: skill activation and lock,
        companion re-grounding, the directive contract, gearing, and whether
        the user has now been addressed."""
        # Whether ``obs`` is server-generated framing (always trusted for the
        # directive contract) rather than a raw tool result. Set True wherever
        # this method constructs obs itself (the prerequisite detour).
        obs_server_generated = False
        if tool_name == "use_skill":
            skill_name = ((args or {}).get("name") or "").strip()
            prep_obs_before = len(state.observations)
            (
                locked_doc,
                state.tools,
                state.visible,
                new_section,
                detour_directive,
            ) = await self._apply_task_lock_after_use_skill(
                skill_name=skill_name,
                activation_obs=obs if isinstance(obs, str) else "",
                skill_docs=state.skill_docs,
                loop_actions=state.loop_actions,
                visitor=visitor,
                utterance=state.utterance,
                tools=state.tools,
                visible=state.visible,
                activated=state.activated,
                observations=state.observations,
            )
            if locked_doc is not None:
                state.active_skill_doc = locked_doc
                state.refreshed = await self._absorb_skill_parameters(
                    visitor, [locked_doc]
                )
                if state.refreshed:
                    state.parameters_section = state.refreshed
                if new_section:
                    state.skills_section = new_section
                await self._emit_server_prep_tool_thoughts(
                    visitor, state.observations, since_index=prep_obs_before
                )
                # A prerequisite was pushed: deliver its first question as the
                # turn's terminal reply so the model cannot fabricate the answer
                # and skip the gate. The directive contract below reads a JSON
                # tool-result, so frame it as one (no next_tool ⇒ it is treated
                # as the terminal reply).
                if detour_directive:
                    obs = json.dumps({"response_directive": detour_directive})
                    obs_server_generated = True
            elif (
                skill_name
                and isinstance(obs, str)
                and obs.startswith("Activated skill")
            ):
                # Non-task-lock: PROCEDURE lives in skills_section so Steps
                # taken this turn stays TOOL-only.
                from jvagent.action.orchestrator.skill_tasks import (
                    activated_skill_section_text,
                )

                doc = next(
                    (
                        d
                        for d in state.skill_docs
                        if getattr(d, "name", None) == skill_name
                    ),
                    None,
                )
                if doc is not None:
                    state.skills_section = activated_skill_section_text(doc)
        # Companion detour: a companion capability (tool or skill) was used
        # while a parent skill holds the turn-lock. Re-ground the parent in
        # place so the model returns to it as soon as the side request is
        # handled — same turn, not next.
        if state.active_skill_doc is not None and (
            tool_name in state.locked_companion_tools
            or (
                tool_name == "use_skill"
                and ((args or {}).get("name") or "").strip()
                in state.locked_companion_skill_names
            )
        ):
            rg_before = len(state.observations)
            await self._reground_parent_lock(
                state.active_skill_doc, state.loop_actions, visitor, state.observations
            )
            if len(state.observations) > rg_before:
                await self._emit_server_prep_tool_thoughts(
                    visitor, state.observations, since_index=rg_before
                )
        # Directive contract: a tool result may carry the authoritative next
        # step. A pending ``next_tool`` is a chain the model MUST take before it
        # can finalize; a bare "Tell the user or ask the user:" directive with
        # no chain is the turn's reply, delivered directly so the model cannot
        # re-decide (e.g. re-call the same tool). Generic — no tool is named.
        if isinstance(obs, str):
            # Trust boundary (AUDIT-orchestrator HIGH): only honor the directive
            # contract from server-generated framing or a first-party tool. A
            # raw MCP/third-party result is external content — parsing
            # next_tool/response_directive from it would let a compromised
            # server hijack the turn's reply or force tool-chaining.
            if obs_server_generated or not is_untrusted_directive_source(tool_name):
                nt, rd = self._result_next(obs)
            else:
                nt, rd = None, ""
            # Completion detection is safe to read regardless of the directive
            # trust boundary: it consults only the completion flags (not the
            # hijackable next_tool/response_directive), and the resume it
            # triggers self-guards on real task state — a spoofed completion
            # cannot choose which task resumes.
            obs_is_completion = self._result_is_completion(obs)
            says_reply = rd.strip().lower().startswith("tell the user")
            if nt:
                # The result chains to another tool the model MUST call.
                state.pending_chain = nt
                state.chain_deflections = 0
            elif says_reply or obs_is_completion:
                # Drain (ADR-0026): when a task-lock skill completes — whether it
                # emits a terminal reply or a silent completion — re-resolve the
                # task lock. If a parent task is now the top runnable, resume it
                # in THIS turn instead of leaving the resume to a model tick that
                # may narrate past a first field the activation would
                # auto-resolve. _maybe_resume self-guards.
                resumed = await self._maybe_resume_after_completion(
                    obs,
                    state.active_skill_doc,
                    state.skill_docs,
                    state.loop_actions,
                    visitor,
                    state.utterance,
                    state.tools,
                    state.visible,
                    state.activated,
                    state.observations,
                )
                if resumed is not None:
                    (
                        state.active_skill_doc,
                        state.tools,
                        state.visible,
                        state.skills_section,
                        resume_terminal,
                    ) = resumed
                    if resume_terminal:
                        # The resumed skill voices its own next question: deliver
                        # it and end the turn (server-driven resume — the model
                        # cannot fabricate the answer).
                        await self._send_reply(visitor, resume_terminal, compose=True)
                        return TickOutcome.done("resume_reply")
                    # The parent's surface (and its server-side activation) is
                    # now applied; continue so the model finalizes on it.
                    return TickOutcome.CONTINUE_
                if says_reply:
                    # Terminal reply directive with no chain — deliver it and end
                    # so the model cannot re-decide. Compose (not literal relay):
                    # the directive may carry model-facing guidance that must be
                    # rendered into the agent's voice, not leaked verbatim.
                    await self._send_reply(visitor, rd, compose=True)
                    return TickOutcome.done("directive_reply")
            elif state.pending_chain and tool_name == state.pending_chain:
                # The pending chain just ran and produced no further chain —
                # it's satisfied; let the model finalize.
                state.pending_chain = None
                state.chain_deflections = 0
        # Gearing: count substantive (non-meta, non-egress) tool calls toward
        # escalation to the heavy model.
        if tool is not None and tool_name not in _NON_SUBSTANTIVE_TOOLS:
            state.substantive_tool_calls += 1
        # End the turn once the user has been addressed: a persona reply (by
        # name), a terminal tool that owns its own output, or any tool that
        # already delivered a user-facing message this turn
        # (interaction.emitted). This also stops a model that keeps choosing
        # the same tool from looping until the budget is exhausted.
        already_emitted = False
        if state.interaction is not None:
            has_emitted = getattr(state.interaction, "has_emitted", None)
            if callable(has_emitted):
                try:
                    already_emitted = bool(has_emitted())
                except Exception:
                    already_emitted = False
        if (
            tool_name in ("reply", "respond")
            or (tool is not None and tool.terminal)
            or (already_emitted)
        ):
            return TickOutcome.done(
                tool_name
                if tool_name in ("reply", "respond")
                else ("ia_tool" if (tool is not None and tool.terminal) else "emitted")
            )
        return TickOutcome.CONTINUE_

    # ------------------------------------------------------------------
    # After the loop
    # ------------------------------------------------------------------

    async def _after_loop(self, visitor: "InteractWalker", state: TurnState) -> None:
        """The loop stopped without delivering: drain runnable work, or turn the
        gathered observations into an answer (one partial-compose), or report an
        unreachable model honestly."""
        # Invariant 7 (ADR-0026): the loop ended, but the orchestrator must not
        # finalize idle while runnable work remains. Drain non-skill runnable
        # tasks now; if one blocks on input it owns the egress. Inert until a
        # runner is registered, so skill-only turns are unaffected.
        interaction = getattr(visitor, "interaction", None)
        emitted = self._turn_delivered(interaction)
        _stamp_observations(state.observations, state.last_obs_len, state.last_dec_meta)
        if state.ended_via == "model_error":
            # The model is unreachable: no finalize call (it would fail the same
            # way) and no clarify fallback (the user was not unclear). Deliver
            # what the turn gathered, if anything, under an honest status line.
            if not emitted:
                salvage = (
                    _salvage_partial_answer(state.observations)
                    if state.observations
                    else ""
                )
                text = str(self.model_unavailable_text or "").strip()
                if salvage:
                    text = f"{text}\n\n{salvage}".strip()
                if text:
                    await self._send_reply(visitor, text)
            return
        if not emitted:
            drain_directive = await self._drain_runnable_tasks(
                visitor, state.observations
            )
            if drain_directive:
                await self._send_reply(visitor, drain_directive, compose=True)
                state.ended_via = f"{state.ended_via}_drained"
                return
            emitted = self._turn_delivered(interaction)

        # A hard stop before gathering anything cannot be repaired by another
        # model call. Tell the user the turn stopped instead of falling through
        # to clarify_text, which incorrectly frames a timeout/guard as confusion.
        if (
            not emitted
            and not state.observations
            and state.ended_via
            in (
                "budget",
                "duration",
                "no_decision",
                "repeat_guard",
                "unknown",
                BUDGET_EXHAUSTED,
            )
        ):
            await self._notify_unanswered_stop(visitor, state)
            return

        # Budget/time ran out mid-task. Rather than dropping to the generic
        # clarify fallback (which discards the work and misreports the cause),
        # force ONE compose so the user gets the agent's best answer from what
        # it gathered. Only when there's actual work to summarize.
        if (
            not emitted
            and state.ended_via
            in (
                "budget",
                "duration",
                "no_decision",
                "repeat_guard",
                "unknown",
                BUDGET_EXHAUSTED,
            )
            and state.observations
        ):
            await self._finalize_partial_observations(visitor, state)

    async def _finalize_partial_observations(
        self, visitor: "InteractWalker", state: TurnState
    ) -> None:
        """Compose one answer from work gathered before the turn's hard stop.

        The composed answer is grounded again before it is delivered. The tick
        that stalled was already guarded, and its ``(guard)`` observation (which
        quotes the rejected claim) is now in the corpus — a naive re-check would
        treat that claim as verified. Only the loop's own retry notes are
        excluded from the corpus, so the check still sees what a real tool
        result or the conversation can support while server-prep rows that carry
        data stay in.

        This path has no deflection budget, so the re-check is scoped to the
        grounding rule (``grounding.verified_claims``). A rule the turn never
        had a chance to satisfy — a missing hand-off sentence, say — must not
        replace a usable answer with the generic stop.

        When ``grounding_max_deflections`` is ``0`` (the documented disable
        switch), this re-check is skipped and the composed answer is delivered
        as before.
        """
        decision = await self._run_model(
            visitor,
            state.utterance,
            state.history,
            [],
            state.observations,
            skills_section=state.skills_section,
            finalize=True,
            gear=state.last_gear,
            capabilities_section=state.capabilities_section,
            parameters_section=state.parameters_section,
        )
        answer = _text_candidate(decision) if decision else ""
        # Finalize must be text-only. Models often ignore STEP LIMIT and emit
        # another tool call. Never fall through to clarify_text when we
        # already gathered work.
        if not answer:
            answer = _salvage_partial_answer(state.observations)
        if not answer:
            await self._notify_unanswered_stop(visitor, state)
            return
        if int(self.grounding_max_deflections) > 0:
            nudge = self._grounding_deflection(
                answer,
                state.substantive_tool_calls,
                self._grounding_corpus(
                    state.utterance,
                    state.history,
                    _grounding_observations(state.observations),
                    str(get_prompt_cache().get("session_context") or ""),
                    str(get_prompt_cache().get("identity") or ""),
                ),
                visitor,
                guard_keys=("grounding.verified_claims",),
            )
            if nudge is not None:
                # The hard stop left nothing a grounding guard accepts. Deliver
                # the honest stop instead of re-shipping the rejected claim.
                state.observations.append(nudge)
                await self._notify_unanswered_stop(visitor, state)
                return
        await self._maybe_emit_final(visitor, answer)
        state.ended_via = f"{state.ended_via}_finalized"

    async def _notify_unanswered_stop(
        self, visitor: "InteractWalker", state: TurnState
    ) -> None:
        """Tell the user when a guarded turn has no answer to deliver."""
        interaction = getattr(visitor, "interaction", None)
        await self._send_reply(
            visitor,
            "I couldn't complete that request within this turn. "
            "Please try a shorter or more specific request.",
        )
        if self._turn_delivered(interaction):
            state.ended_via = f"{state.ended_via}_notice"

    async def _close_turn(self, visitor: "InteractWalker", state: TurnState) -> None:
        """Always runs: cancel the ack, settle the plan, record the activation."""
        if state.ack_task is not None and not state.ack_task.done():
            state.ack_task.cancel()
        # Plan lifecycle (ADR-0019): close a fully-done plan, leave a plan with
        # pending steps ACTIVE so the next turn resumes it. No-op when planning
        # is off.
        await self._finalize_plan(visitor)
        rec_continuation_mode = (
            "locked"
            if state.active_skill_doc
            else ("model_mediated" if state.flow_owner else "none")
        )
        rec_flow_owner = (
            state.active_skill_doc.name if state.active_skill_doc else state.flow_owner
        )
        await self._record_orchestrator_activation(
            visitor,
            continuation_mode=rec_continuation_mode,
            flow_owner=rec_flow_owner,
            tools_invoked=[o.get("tool") for o in state.observations],
            guards=[
                str(o.get("guard") or "unknown")
                for o in state.observations
                if o.get("tool") == "(guard)"
            ],
            tick_count=state.ticks,
            ended_via=state.ended_via,
            activated=state.activated,
            ticks_light=state.ticks_light,
            ticks_heavy=state.ticks_heavy,
            parallel_batches=state.parallel_batches,
            loop_duration_ms=int((time.perf_counter() - state.loop_t0) * 1000),
            tool_timings=state.tool_timings,
        )
