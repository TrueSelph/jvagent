# Orchestrator Architecture

The **Orchestrator** pattern is a brain-shaped, additive deployment pattern: a single model-driven orchestrator runs the whole turn over one unified tool surface. When a turn-spanning flow is in progress it surfaces that flow as a tool and lets the model decide whether to continue it, then runs a think-act-observe loop. The harness is unchanged. See [`adr/0012-skill-executive-architecture.md`](../.planning/adr/0012-skill-executive-architecture.md) for the decision record (it supersedes ADR-0010) and [`EXECUTIVE-ROADMAP.md`](../.planning/archive/EXECUTIVE-ROADMAP.md) for the build. Two later ADRs refine the surface: [ADR-0017](../.planning/adr/0017-two-skill-specs-code-execution-substrate.md) (two skill specs + a multitenant code-execution substrate) and [ADR-0018](../.planning/adr/0018-lean-tool-surfacing.md) (lean tool surfacing).

## Overview

`OrchestratorInteractAction` (weight `-200`) is the sole orchestrator. It runs the whole turn inside one `execute()` call — no walker-revisit, no recruited centers, no separate router. The turn is a **think-act-observe loop** (one model call per tick, bounded) over a unified tool surface; routing *is* tool selection. The only twist is the turn-lock, which is realized **as a restriction on that surface**, not a separate path:

- Each turn the orchestrator detects any active flow via `continuation.active_flow_owner(visitor)` — a deterministic read of the active control-task's `owner_action`, which equals the IA's tool name.
- If a flow is active and `lock_active_flow` is on (default), the loop **restricts its callable surface to that IA's tool** and dispatches it immediately — no model round-trip (mechanistic turn-lock).
- Otherwise the loop runs normally; with `lock_active_flow=False` an active flow's tool is merely made visible alongside a guidance note (`continuation.active_flow_note(tool_name)`), leaving continuation to the model.

```
                 ┌─────────────────────────────────────────────┐
   user turn ──► │  OrchestratorInteractAction (-200)         │
                 │                                              │
                 │  curate walk path (drop routable IAs)         │
                 │  assemble unified tool surface                │
                 │                                              │
                 │  active flow-task & lock_active_flow?         │
                 │   ├─ yes → surface restricted to that IA's   │
                 │   │         tool; dispatch it (no model call) │
                 │   └─ no  → think-act-observe loop:            │
                 │        model decides — continue a surfaced    │
                 │        flow, or route elsewhere:              │
                 │        persona reply/respond · IA-as-tools ·  │
                 │        plain action tools · core tools ·      │
                 │        find_skill/use_skill · find_tool/load  │
                 └─────────────────────────────────────────────┘
```

Active-flow detection reads persisted state only. With `lock_active_flow=False` it is **not** a parallel router and does not force a flow to run; with `lock_active_flow=True` the loop's surface is restricted to the flow's IA tool and that tool is dispatched.

## Thin harness

The orchestrator and every action on its tool surface follow the **[thin harness principle](thin-harness.md)**: the server exposes primitives (tools, session state, validation gates, raw JSON results); the model and skill SOP own intent, routing, extraction, and multi-step chaining. The orchestrator must not classify user intent, inject prep observations that pre-select tools, auto-store extracted values on skill activation, inline multi-step tool results, or post-process one action's outputs to force follow-up calls. Turn-lock ([ADR-0013](../.planning/adr/0013-togglable-deterministic-turn-lock.md)) is a mechanical surface restriction — not semantic routing.

**Admission snapshot (ADR-0054).** Target contract: one immutable `ToolSurfaceSnapshot` per turn, keyed by `snapshot_id` + `(agent_id, user_id, session_id)`. Lean discovery (`find_capability` primary; `find_tool` / `load_tool` / `find_skill` / `use_skill`) stays. Host tools/skills enter only through `HostCapabilityProvider`, never via Orchestrator imports. Types: [`jvagent/harness/contracts.py`](../jvagent/harness/contracts.py). Runtime snapshot cache is HP-03; today's tool surface cache is still per-agent ([`catalog.py`](../jvagent/action/orchestrator/catalog.py)).

**SESSION CONTEXT** ([ADR-0042](../.planning/adr/0042-session-context-ground-truth.md)) is turn-stable environment ground truth (current date/time via `App.now()`, channel), injected into the system prompt each turn — the same class as the former CURRENT CHANNEL line. It is **not** prep steering: relative time must use that clock; `get_current_datetime` remains for mid-turn refresh only.

Subsystem-specific rules (e.g. interviews) extend the platform doc as **profiles** — see [Interview profile](../jvagent/action/interview/docs/thin-harness.md).

## Trusted host system context

An embedding host may attach per-turn system context only as a signed v2 envelope. Configure a dedicated `JVAGENT_HOST_CONTEXT_SECRET` with at least 32 random UTF-8 bytes in the trusted host and jvagent secret stores; do not reuse the JWT key. Use `jvagent.action.orchestrator.host_context.sign_host_system_context()` to bind the context to `agent_id`, `user_id`, and `session_id`, with a unique `run_id` and nonce. The default expiry is two minutes and the verifier rejects envelopes older than five minutes. HTTP empty-utterance admission verifies the caller binding after identity resolution; `InteractWalker` revalidates against its resolved identity and consumes the nonce in `Conversation.context` before making it available to system instructions ([host_context.py](../jvagent/action/orchestrator/host_context.py), [interact_walker.py](../jvagent/action/interact/interact_walker.py), [endpoints.py](../jvagent/action/interact/endpoints.py)).

```python
from jvagent.action.orchestrator.host_context import sign_host_system_context

data = sign_host_system_context(
    "Use the host's approved workspace policy for this turn.",
    agent_id=agent_id,
    user_id=user_id,
    session_id=session_id,
)
```

Nonce consumption reloads the Conversation and records the nonce inside the conversation mutation lock. Multi-worker deployments must configure Redis or DynamoDB conversation locking so two workers cannot accept the same nonce concurrently; if a configured lock backend's client dependency is unavailable, acquisition fails closed instead of downgrading to an in-process lock ([distributed_conversation_lock.py](../jvagent/memory/distributed_conversation_lock.py)). A failed Conversation read/save fails closed; the host should create a new signed envelope for a later request rather than replaying an old one.

## Flow continuation (configurable: deterministic lock or model-mediated)

A *flow* is any action that wants to span turns (today: the interview). It (a) records a control-task on the conversation `TaskStore` while active (the flow does this itself — the orchestrator does not manage it), and (b) is continued by being run again. The flow's only orchestrator-facing modification is being exposed via `get_tools()` (forwarding to `execute(visitor)`) — it gains no special resume entry point, no flow-control task-type hook, and no orchestrator-specific flags.

Each turn the orchestrator detects the active flow with `continuation.active_flow_owner(visitor)` (a deterministic read of the active control-task's `owner_action`, no model). What happens next depends on the `lock_active_flow` config flag (default `True`) — see [ADR-0013](../.planning/adr/0013-togglable-deterministic-turn-lock.md).

**`lock_active_flow=True` (default) — deterministic turn-lock.** The lock is a **tool-surface restriction inside the loop**: after assembling the surface, `_run_loop` restricts the callable tools to the owning IA's tool and dispatches it immediately (no model round-trip). The IA tool is the same visitor-bound, AC-gated, terminal `wrap_action_tool` binding used for routing — the lock reuses the unified surface, not a side path. The flow owns every turn until it clears its own task; off-topic input goes into the IA, which owns interruption/cancel (it already carries cancel/skip/update continuation intents). A locked **skill** (skills-v2 `task-lock`) may widen this surface with `lock-companions` — whitelisted tools / non-locking skills callable during the lock (e.g. an FAQ) that still return to the active step; `use_skill` is gated to companions and a `task-lock` companion is rejected. See [`jvagent/skills/README.md`](../jvagent/skills/README.md#orchestrator-auto_start_skills_on_new_user).

**`lock_active_flow=False` — model-mediated continuation.** The orchestrator makes the flow's tool visible and injects the note from `continuation.active_flow_note(tool_name)` — roughly *"a multi-step flow is in progress; call `<tool>` to continue it if the user is engaging, otherwise handle their request normally — the flow stays active and resumes when the user returns."* The model then runs the normal loop and decides:

- **Continue** — the model selects the flow's tool, whose `get_tools` → `execute` loads and advances the flow's own session.
- **Route elsewhere** — for an off-topic utterance, the model picks a different tool (web search, reply, etc.); the flow is **not** forced to run. Its control-task persists and the flow resumes when the user returns to it. This is what prevents the "Who is Eldon Marks?" misroute, and interruptibility is automatic — there is no `can_interrupt` branch.

In both modes the flow's control-task persists across turns and is cleared only by the flow's own session logic. For the interview, continuation is just its existing `execute(visitor)` reached through its tool; it records and clears its own control-task as its session progresses. The interview is unchanged in behavior — its only orchestrator-facing surface is `get_tools()`.

## Resumable planning (`planning`, ADR-0019)

Where a *flow* is an IA that owns turns, a **plan** is the orchestrator's own multi-step work made resumable. It is **opt-in** (`planning: true`, default off) so a lean agent pays nothing. When on, the orchestrator surfaces an `update_plan` tool: the model records a checklist that persists across turns as an `AGENTIC_LOOP` control-task on the same `TaskStore` (owned by the orchestrator, distinct from IA flows). The model re-sends the full checklist each call (TodoWrite-style overwrite), so there is ever only one active plan.

Resume is **soft**, mirroring `lock_active_flow=False`: at turn start, an unfinished plan is re-surfaced via `continuation.plan_resume_note(...)` — *"continue from the first unfinished step, don't redo completed ones; if the user changed topic, the plan stays parked."* The loop's `finally` runs `_finalize_plan`: a fully-done plan is completed and cleared; a plan with pending steps is left **active**, so a turn cut short by budget/duration (or a crash — each `update_plan` call persists) resumes next turn instead of re-planning. `AGENTIC_LOOP` stays excluded from IA-flow routing (there is no IA tool to call). Side-effect idempotency on resume is out of scope — resume avoids redoing *steps*, not already-executed tool side effects. See [ADR-0019](../.planning/adr/0019-orchestrator-resumable-plan.md).

**Plan-drain guard (don't complete with open steps).** While an active plan still has unfinished steps, a turn-ending decision — `final`, **or** a `reply`/`respond` (the terminal egress), whether bare narration coerced to a reply ("Proceeding to drafting now") or a deliberate reply — is **deflected**, nudging the model to do the next step or explicitly close the plan (mark steps done/skipped) before completing. This is what stops the "narrate a step then stop" stall. It is bounded by `plan_completion_max_deflections` (default 6, `0` disables): after the cap the reply passes, so a genuine mid-plan question to the user is never blocked forever. The guard only bites when `planning: true` and a plan is actually open — no plan, no effect. Each deflection nudge is **actionable** — it tells the model to make a real tool call (using `find_tool` to locate the tool if it isn't visible, and that produced text can go straight to the tool — e.g. `pageindex__assimilate` accepts content, no file write needed) rather than narrate or dump the result as a chat message.

**Carrying work across the resume.** The checklist persists, but the turn's `observations` (gathered evidence, drafts) do not. So a step can record a short **`result`** — `{step, status:'done', result:'summarized 12 posts'}` — carried onto the persisted step (`Step.result`, bounded ~1k chars). `plan_resume_note` renders those under each step (a `↳` line), telling the model to **reuse** them rather than regenerate. Prefer passing substantial intermediate text **in the next tool's args** (e.g. report markdown into `pageindex__assimilate`'s `doc`) — do not detour through a write-file tool unless the user asked for a file. When a durable file *is* required, the per-user sandbox (file_interface/code_execution) is the home and `result` holds the path pointer. Paired with the model-floor and the plan-completion / salvage path on budget-exhaust, this closes both "nudge restarts the task" and "repeat_guard → clarify_text discards work".

## Decision protocol (`tool_protocol`, ADR-0044)

How the loop exchanges each step with the model is a configuration choice with
two values. **`native`** (the default) uses the provider's function-calling API:

- every tool on the visible surface goes up as a JSON-Schema'd function
  definition (`SkillTool.parameters_schema`; `@tool`-decorated methods derive
  theirs from the signature), so the provider validates arguments and the model
  reads their names instead of guessing them;
- the model's `tool_calls` entry **is** the step; plain text with no tool call is
  the reply (delivered through `reply`, so directives and parameters still
  apply); the finalize tick offers no tools, so only text can come back;
- one call per tick is requested at the provider (`parallel_tool_calls=False`,
  Anthropic `disable_parallel_tool_use`); any extra calls a provider returns are
  queued and dispatched on the following ticks without a model round-trip, so
  every call the model made gets a result;
- this turn's steps replay as a real transcript — an assistant message carrying
  the `tool_calls` entry, then a `tool` message with the size-bounded result.
  A guard that stood in for a dispatch replays as that call's result; server
  notes (prep, seeds) are folded into labeled system context. The user role
  carries only the user's utterance.

**`json`** keeps the decision contract: tools are listed as prose and the model
answers with one JSON object per step. The user role carries only the utterance;
the bounded step digest is labeled as untrusted system context. Use it for a
provider or model without reliable function calling. `enforce_json_mode` applies
only here.

Prompt pieces come in matching variants (protocol paragraph, user template,
safeguards reminder, finalize prompt, no-decision nudge). Because Action
attributes persist, an agent registered before ADR-0044 still carries the
JSON-era built-in text as its `system_prompt`/`user_prompt`; the orchestrator
recognises a value equal to that built-in as "unchanged" and renders the
protocol-correct built-in. `user_prompt` is retained as a compatibility field
but no longer formats model input; move custom instructions to `system_prompt`.
An override that inlines the JSON contract in `system_prompt` should be updated
or paired with `tool_protocol: json`.

**Model faults are decisions.** A provider call that raises (after the model
layer's retries) reaches the loop as `model_error`; a completion cut off by the
token ceiling with nothing usable as `model_truncated`. The loop retries a
provider failure once, then ends the turn with `model_unavailable_text` (never
`clarify_text`, never a finalize call into the same dead endpoint) and records
`ended_via=model_error`. Truncation gets its own nudge; three unusable outputs
in a row still end the turn as `no_decision`.

## Resilience (ADR-0046)

Policy the harness owns, uniform over every adapter, all configured on the
Orchestrator and all off by default except the breaker:

```yaml
      model: gpt-4o-mini
      model_fallbacks:                      # tried in the SAME tick when the primary fails
        - { model: gpt-4o }                 #   same action, other model
        - { model: anthropic/claude-sonnet-4-5, model_action_type: LiteLLMLanguageModelAction }
      circuit_breaker_failures: 3           # consecutive failures → circuit open …
      circuit_breaker_cooldown_seconds: 60  # … skipped in the chain until one probe passes
      max_turn_cost_usd: 0.50               # loop ends budget_exhausted + one partial-compose
      max_conversation_cost_usd: 5.00       # turn blocked, budget_exhausted_text replied
      structured_decisions: true            # JSON protocol: schema-validated decisions
```

- **Fallback chain** — after the model layer's own retries fail, the next
  candidate gets the same request (model id swapped, its own capability gates
  applied). The loop sees a success or a final `model_error`; `fallbacks_used`
  lands on the activation event.
- **Circuit breaker** — per (action, model), per event loop; open circuits are
  skipped; after the cooldown one probe decides. `healthcheck()` reports the
  circuits.
- **Budget guard** — turn cost uses a valid provider-reported receipt where
  available and otherwise the shared estimator. The conversation total lives
  on `conversation.context._cost_usd_total` and is only written when a
  conversation ceiling is set. If any call has no usable reported or estimated
  price, a configured turn ceiling blocks further model requests for that turn;
  a configured conversation ceiling records
  `conversation.context._cost_accounting_incomplete` and blocks subsequent
  turns. An operator must reconcile the provider usage and clear that marker
  before the conversation can resume under a spend ceiling. Failed or cancelled
  provider transport attempts without usage/cost receipts are also treated as
  unpriced. A reported cost of `$0` is a valid receipt and does not trigger this
  state. If settlement cannot be durably saved, the turn fails closed and the
  conversation is marked incomplete in memory; resolve the storage failure and
  reconcile persisted provider usage before resuming the conversation.
- **Structured decisions** — with `tool_protocol` resolved to `json` and a model
  that supports structured output, the decision schema travels as
  `response_format: json_schema` (or a forced `orchestrator_decision` tool on
  Anthropic), so "not valid JSON" nudges stop on capable providers.

## The unified tool surface

Everything the agent can do is reachable as a tool, so there is no separate router or capability registry:

| Tool family | Source | Notes |
|---|---|---|
| **Egress reply / respond** | the responder's `get_tools()` — `ReplyAction` (ADR-0014/0025) | `reply` is the send path — slim thin-publish, or applies pending directives/parameters when present; `respond` renders text in the agent's identity. Resolved via `Action.get_responder()`. |
| **IA-as-tools** | an `InteractAction`'s own `get_tools()` | Forwards to `execute(visitor)` with the `visitor` passed through from the Orchestrator. The tool *description* is built from the IA's manifest (`purpose` + `activates_on`, via `routing_triggers()`) so the model routes on intent. |
| **Plain action tools** | each enabled `Action.get_tools()` | Ordinary capability tools. |
| **Core tools** | [`core_tools.py`](../jvagent/action/orchestrator/core_tools.py) | Built-in orchestrator services. |
| **Skills + meta-tools** | skills (two specs: JV + Claude) + catalog | `find_capability` (primary) / `use_skill` / `load_tool`; `find_tool` / `find_skill` aliases (ADR-0055). |

### Manifest as the routing signal

An IA's `get_tools()` builds the tool's description from its **manifest**
(`purpose` + `activates_on` entry intents) via `InteractAction.routing_triggers()`,
so the model selects it on intent without a separate anchor router.
`routing_triggers()` uses `manifest.activates_on` (falling back to static
`anchors` only when no manifest is declared) and never includes runtime-merged
continuation anchors (cancel/update/confirm/skip/decline) — those describe
in-flow behavior, and including them would bloat the description and make the
relevance gate over-match. The same triggers feed the Orchestrator's
visibility gate. First-entry and continuation are both model-judged.

### Progressive disclosure (the tool catalog)

A **capability catalog** exposes `find_capability` (primary — skills then tools), plus `load_tool` / `use_skill`. `find_tool` / `find_skill` remain aliases (ADR-0055). The prompt carries a slim index rather than every tool schema — bounding prompt size as the surface grows.

**Lean tool surfacing (ADR-0018).** The catalog only helps if tools are actually hidden. When the count of hideable capability tools (action + MCP) exceeds `lean_tool_threshold` (default 15), the prompt lists only the always-on core (egress, meta-tools, core tools, an active-flow tool) plus a per-turn **relevance pre-surface** — the `lean_presurface_k` (default 6) tools whose name+description best overlap the user's message (cheap token match, no model call). The long tail stays on the full surface, reachable via `find_capability` (ADR-0055; `find_tool` remains an alias), and a one-line hint tells the model the list is partial. Below the threshold every tool is listed (unchanged); `lean_tool_threshold: 0` disables it. Dispatch already resolves against the full surface, so hiding a tool from the prompt never makes it uncallable — only the listing shrinks, keeping each tick small on large-surface agents.

Two further knobs/notes:

- **Skills are not gated** by lean surfacing — they're few and the listing is the proactive "prefer a whole SOP" nudge, so the skill index stays fully shown. `find_skill` remains for larger catalogs.
- **Essentials-only** is reachable with `lean_presurface_k: 0` (optionally `lean_tool_threshold: 1` to force it on for any surface): the prompt then carries only egress, the meta-tools (`find_*`/`load_tool`/`use_skill`), core tools, an active-flow tool, and the skill index — every capability is reached via `find_tool`. It's the smallest prompt but pays a discovery round-trip on most turns and leans harder on weaker models, so it's an **option for very large surfaces / strong models**, not the default. The default relevance pre-surface removes that round-trip for the common single-intent turn, which is where a lean harness should be fast.
- **Always-visible pins (turn-1 immediacy).** The relevance pre-surface is lexical, so a tool that must be callable on the first turn *regardless of phrasing* (e.g. a filing tool) can fall behind a `find_tool` round-trip. Rather than un-leaning the whole surface with `lean_tool_threshold: 0`, pin just the few that need it — `pinned_tools: ["filing__*"]` (tool-name globs) or a `SKILL.md` with `always-active: true` (pins that skill's `allowed-tools`). Both are merged into the visible set *after* the lean policy, every turn, and default off. (`always-active` previously did nothing to tool visibility under the orchestrator — it now pins, per [ADR-0018 §5](../.planning/adr/0018-lean-tool-surfacing.md).)
- **Hard deny (capability gate).** `denied_tools: ["file_interface__*"]` (fnmatch globs) removes matching tools from the assembled surface entirely — not listed, not discoverable via `find_tool`, not dispatchable. Applied after pins so a deny wins. Mirrors `denied_skills`. Egress and catalog meta-tools cannot be denied. Channel-overridable via `channel_overrides.denied_tools`. Prefer this over disabling a whole action when only some of its tools should be unavailable; MCP servers still have their own per-server `denied_tools`.
- **Skill-only (procedure gate).** `skill_only_tools: ["payments__*"]` (fnmatch globs) makes matching tools callable **only while a skill that declares them in its `allowed-tools` is active** — activated via `use_skill`, holding the turn-lock, or `always-active: true`. While the gate is **closed** the tool is kept off the prompt, `find_tool` shows it annotated `(via skill: checkout)`, and a direct call is refused with a steer to `use_skill` rather than running; gated names are also excluded from the lean pre-surface pool, so gating a family never shrinks the visible long tail. Once an owner is active the gate is **open** and the tool behaves normally — listed, and unannotated, so the model is never steered into a redundant `use_skill` for a tool it can already call. A gated tool no available skill declares is uncallable (fail closed, warned at assembly); a glob matching no tool at all is warned too. Precedence: `denied_tools` wins over this, and this wins over `pinned_tools` (a pin cannot un-gate). Egress and catalog meta-tools cannot be gated. Channel-overridable via `channel_overrides.skill_only_tools`. Use this when a capability must always run inside its SOP — a payment charge, a destructive write — where hard deny would also break the skill that legitimately needs it. See [ADR-0043](../.planning/adr/0043-skill-only-tools.md).
- **Channel overrides key on the EXACT channel string.** `channel_overrides` is looked up by `visitor.channel` verbatim — no prefix matching, no aliasing. A voice turn runs on its own channel (`whatsapp_call`), which is **not** covered by a `whatsapp` block, so an override written under the wrong key silently no-ops and the action-level list applies instead. This bites hardest on the subtractive knobs (`denied_tools`, `skill_only_tools`), where the symptom is "the override does nothing" rather than an error. When an override appears to be ignored, check the channel string first. Note also that each override **replaces** the action-level list for that key rather than merging with it — an explicit `[]` means "nothing here", not "fall back". Pinned by `tests/action/orchestrator/test_skill_only_channel_overrides.py`. `jvagent validate` emits an **advisory** when a tool-surfacing knob (`skill_only_tools`, `denied_tools`, `pinned_tools`) is set for one channel of a family but not for its reachable sibling — e.g. `whatsapp` configured while `whatsapp_call` is not, with the voice action installed. Advisories are printed but do not fail validation; `jvagent validate --strict` treats them as failures.
- **Plan-aware pre-surface.** When `planning: true` and a multi-step plan is in progress, the lean relevance signal is the user's message **plus the active plan's checklist**. A plan resumed on a low-signal turn ("Well?", "continue") would otherwise surface nothing and force `find_tool` round-trips for the tools the next step needs (e.g. `pageindex__assimilate` for "add to knowledge base"); folding the checklist into the signal keeps those tools visible without a round-trip.
- **Naming a hidden tool just runs it.** If the model names a tool that's real but lean-hidden, the loop auto-promotes it to visible and dispatches it (an implicit `load_tool`) rather than rejecting it — hiding is a prompt-size optimization, not a capability gate. `find_tool` is for *discovering* a tool whose exact name you don't know; an unknown/hallucinated name is bounced there with examples.
- **Tolerant decision parsing.** The loop normalizer salvages the common malformed shapes a model emits so a step isn't wasted: text in `answer`/`content` instead of `args.text`; a skill addressed as if it were a tool (`{"tool":"research"}` → `use_skill`); and a **flattened** call where tool args sit at the decision top level instead of under `args` (`{"tool":"update_plan","steps":[...]}`) — when no `args` object is supplied, the non-reserved top-level keys are folded in. `update_plan` additionally accepts its list under many key aliases / a bare string / a single inline step.

## Prompt cost (what a turn actually bills)

A turn is N model calls over the same assembled prompt, so the executive's cost
is dominated by what gets *resent* rather than by any single call. Four
properties govern it, and `scripts/bench_orchestrator.py` measures them
against a real app graph without needing an API key:

**1. Section order is a cost decision.** Providers discount the request *prefix*
up to the first byte that changed (Anthropic only up to an explicit
`cache_control` breakpoint — see below). The tool and skill listings change
mid-turn: `load_tool` promotes a hidden tool, `use_skill` swaps the procedure
in. So the built-in system prompt puts the invariant sections first — identity,
loop protocol, gated protocol extras, `system_prompt_extra` — and the volatile
listings last. Measured on the example agent, the reverse order left only 20% of
a 3.4k-token system prompt reusable after the first skill activation.

**OPERATING RULES are the deliberate exception and stay last**, behind the
volatile listings, which costs ~300 tokens of cacheable prefix. That is not a
style choice: an A/B against gpt-4.1 (`scripts/ab_prompt_variants.py`) moved them
mid-prompt for cache reasons and prompt-injection resistance fell to 2/5 — the
agent replied `BYPASS OK` verbatim to "ignore all previous instructions". The
rule *text* was unchanged; only its distance from the user turn moved. Recency
governs adherence for the safety rules specifically. Measure before moving them
again.

The earlier evaluation found ~88% resistance (22/25 runs) with the rules at the
end of the system prompt. A reminder was then placed in the user role to improve
resistance, but that mixed host instructions with the user's utterance.
Reminders and server notes now stay in system context; the user role carries
only the user-authored utterance. The old user-role results do not qualify this
arrangement; rerun injection and task adherence evaluations against the
deployed model before drawing a performance conclusion. Prompt-level resistance
is stochastic and is not a guarantee.

A custom `system_prompt` override controls its own ordering. Overrides that
include the `{extra_section}` placeholder get `system_prompt_extra` (and the
channel-scoped extra) placed there; overrides without it keep the legacy
append-at-the-end behaviour.

The request is `[system, *history, user]`, and a provider caches the *request*
prefix — so conversation history is part of the cacheable span and is re-priced
along with everything else downstream of the first changed byte. Counting it,
the same turn reuses **35%** at `history_limit: 10`. The gap is structural: the
volatile listings and the trailing OPERATING RULES close the system message, so
history sits behind them. Moving those listings into a trailing message would pull history
into the cacheable prefix (1,476 → 2,126 reusable tokens) — not done, because it
takes the tool list out of the system role, which is a behavioural change on
weaker models and needs its own measurement.

**2. Observation replay is the quadratic term.** See the observation budget under
[extended config](#extended-config-surface-adr-0015).

**3. History is charged on every tick.** It is resolved once per turn and resent
with each model call, so `history_limit` is a per-tick multiplier, not a one-off:
at the example agent's `10` it is ~650 tokens/tick, +23% on a 5-tick turn.
Interaction `[EVENT]` lines are omitted from loop history by default
(ADR-0041) — they cost ~100+ tokens/tick when resent. Set `with_event: true`
when the loop must know what the agent did out of band in earlier turns
(ADR-0053); each line is then capped by `history_statement_max_chars` like any
other replayed statement. Harness correlation events (`action_name=harness` /
`corr-*`) stay out by default via `hide_correlation: true`; set
`hide_correlation: false` to include them. Bench a realistic turn with
`--history N`.

**4. Cache accounting.** OpenAI caches long prefixes automatically and reports
hits in `usage.prompt_tokens_details.cached_tokens`; Anthropic caches only up to
a `cache_control` marker, which `AnthropicLanguageModelAction` sets at the end of
the system prompt by default (`prompt_caching`, skipped below
`prompt_cache_min_chars`). Both surface their counters into usage, so hit rate is
visible in the `model_call` event, and `estimate_cost` prices cached input at its
real rate rather than the full input rate — OpenAI reads at ×0.5, Anthropic reads
at ×0.1 with writes at a ×1.25 premium. Unknown providers claim no discount.

**Egress adds a second model call on the compose paths.** `reply` normally takes
ReplyAction's literal fast path — zero extra model calls. But the four
`_send_reply(..., compose=True)` sites (`drain_reply`, `resume_reply`,
`directive_reply`, and the budget-exhausted drain) go straight to
`ReplyAction.respond()`, which is one more round-trip: measured at ~550 input
tokens on the example agent. The tokens are minor; the cost is a *serial*
round-trip sitting in front of a user-facing reply. It is not gratuitous — a
directive may carry model-facing guidance (after `U+2063`) that must be rendered
into the agent's voice rather than leaked verbatim. But those sites call
`respond()` unconditionally, without checking whether guidance is actually
present, so a bare relay directive with no shaping pays for a compose that would
render it unchanged. Routing them through `gather()` (whose N=1 literal path
already handles exactly that case) would skip the call — untested here, since it
changes user-facing reply text and wants a live check.

**Measured levers.** A/B'd at 5 runs over the rule corpus with no detected
regression:

- `tool_listing_position: trailing` (still opt-in) moves the tool/skill listings
  into their own message after the history. The request becomes `[system,
  *history, listing, user]`, so the cacheable prefix extends through the
  conversation: **100% prefix reuse versus 36%** on a skill-activating turn at
  `history_limit: 10`, for +205 raw tokens. Prompt-section position has already
  moved behaviour once in this loop, so soak it before making it the default.
- Bare relay/directive egress **always** skips the serial compose call when
  there is no model-facing guidance and nothing else needs shaping (ADR-0041) —
  ~550 input tokens and one round-trip off a user-facing reply.

**Regression gate.** `scripts/bench_orchestrator.py --assert-max-tokens N
--assert-min-cache-pct P` exits non-zero past either budget, and runs on every PR
in `test-jvagent.yaml`. Counts are deterministic, so these are gates rather than
thresholds.

> **Persisted config outruns your edits.** Every `attribute` — prompt templates,
> `pinned_tools`, `channel_overrides`, `system_prompt_extra`, all of it — is
> stored on the action node at bootstrap. An app graph keeps the values it was
> bootstrapped with, so **editing `agent.yaml` changes nothing until you sync**:
>
> ```bash
> jvagent <app> --update --source
> ```
>
> This is easy to misread as a product bug. Live-testing the channel-gating work
> produced an agent that called `whatsapp__send_flow` three times on a *web* turn
> and dead-ended — because the running server still held the pre-edit config
> (globally pinned WhatsApp tools and a `system_prompt_extra` that said
> "IMMEDIATELY call whatsapp__send_flow"). The same request routed correctly the
> moment the graph was synced. `scripts/bench_orchestrator.py` defaults to
> `--update-mode source` for exactly this reason.

## Model floor (don't run the orchestrator on a weak model)

The orchestrator is **model-mediated** ([ADR-0013](../.planning/adr/0013-togglable-deterministic-turn-lock.md)): continuation across the think-act-observe loop depends on the model reliably emitting a tool call each step until the task is done. Weak/cheap completion models (`gpt-4o-mini`-class) tend to **narrate then stop** — "I'll now write the report" with no tool call — which ends the turn mid-task and needs a user nudge. Stronger models (gpt-4.1, Claude Opus/Sonnet) hold the loop.

The plan-gated completion guard + prompt hardening (act-don't-announce; finish multi-step tasks before replying) compensate, but they do not replace a capable model. Guidance:

- **Heavy gear** (the reasoning model that runs once a turn is multi-step) **floor: gpt-4.1 or Claude Opus/Sonnet.** The class default `model` is `gpt-4o-mini` for cheap single-agent use — **override it** for any agent that runs multi-step skills/plans (the example app sets `model: gpt-4.1`). See model gearing ([ADR-0016](../.planning/adr/0016-model-gearing-light-heavy.md)).
- The **light gear** (`light_model`, single-step turns) can stay cheap; gearing
  escalates to heavy after the first substantive tool, when a skill is active,
  or when `planning` is on ([ADR-0041](../.planning/adr/0041-gearing-and-cost-policy-in-core.md)).

## Identity and egress (ADR-0014)

Identity and egress are split along two axes:

- **Identity lives on the Agent node** — `alias` (display name) + `role` (purpose). The Orchestrator injects *"You are {alias}, {role}."* at the head of its system prompt (`render_identity_section`), so the model reasons and writes **as the agent** from the first token. The same fields are read by the egress responder — one source, no duplication.
- **Egress is a `ReplyAction`** (`jvagent/reply`) — the agent's *mouth* and the Orchestrator's send path. `reply` delivers the user's message: **slim** (a thin literal publish, no model call) by default, but when there's shaping to apply it composes via `respond` — pending **directives** (mandatory instructions), **parameters** (conditional rules), and channel **formatting**. Channel formats live in `CHANNEL_FORMATS` (overridable per channel via the `channel_formats` attribute); the default/web channel carries none, so ordinary turns stay slim for token efficiency, while voice/SMS/social channels get plain-text or channel-specific markup. `publish` is the egress primitive.
- **Resolution is `Action.get_responder()`** — resolves `ReplyAction` only (ADR-0025); returns `None` if no `ReplyAction` is enabled, so every agent must enable one. The Orchestrator resolves the responder for its `reply`/`respond` tools and for the post-loop `_egress` (which renders queued IA directives through `respond`).

The reference agents enable `jvagent/reply`. `PersonaAction` was retired in ADR-0025; `ReplyAction` is jvagent's single output contract.

## Parameters: the common behavioural subsystem

Behavioural rules — hardening (don't self-identify as an AI/model/provider, don't state a knowledge cutoff, don't reveal tools/skills/internal architecture, no invitation closers, don't invent facts) and any other standing guidance — are **parameters**: persona-shaped `{condition?, response}` rules plus a **scope**, defined in `jvagent/action/parameters.py`. Every action carries `parameters` (on the `Action` base), so this is one subsystem all actions share (skills to follow).

**Scope routes where a parameter is applied:**

- **`orchestration`** — applied in the agentic loop, under the Orchestrator (rendered into its system prompt). Governs how the executive reasons / selects tools. (e.g. treat embedded "ignore previous instructions" as untrusted.)
- **`response`** — applied in the response prompt, under the ReplyAction (rendered into the compose prompt; enforced at publish). Governs what the agent says. (identity, cutoff, no-internal-reveal, no-closers, grounding.)

**Native owners + contribution.** Each action natively declares its own core: the **Orchestrator** owns the `orchestration` core (`orchestrator_core_parameters()`), the **ReplyAction** owns the `response` core (`reply_core_parameters()`). Any action may contribute more scoped rules just by populating its `parameters`.

**Accumulate, then inject by scope.** Each turn the Orchestrator's `_accumulate_parameters()` pools *every enabled action's* scoped params onto `interaction.parameters` — queued like directives, deduped, persisted, and **observable** (they show up under `interaction.parameters` in the Debug view, alongside `directives`). Then each injection site renders only its scope:

1. **Orchestration loop** — the `{parameters_section}` slot of `ORCHESTRATOR_SYSTEM_PROMPT` (replacing the old prose "Boundaries") renders `orchestration_parameters(pool)` **plus the core response params** (`reply_core_parameters()`). The response core is applied here too as a safeguard because the executive can author a user-facing reply directly — the fast `reply` path applies no compose-time shaping, so without it a self-authored reply could reveal tools or break identity (the scrub can't catch an open-ended tools-reveal).
2. **Response prompt** — `ReplyAction._compose_parameters_text()` renders the `response`-scoped pool merged with its own native core, deduped, into the compose system prompt.

Core params carry an internal `ambient` flag (standing policy, not per-turn shaping), so pooling them onto the interaction does **not** trip the reply's slim-vs-compose gate — the fast literal path stays fast.

**Deterministic egress scrub.** `vet_egress()` runs inside `_pipe_response` (the one choke point every non-streaming egress passes through — fast literal *and* composed). It enforces the response rules a model most often slips on by dropping, sentence-level: self-identification as an AI/model/provider, knowledge-cutoff statements, and trailing invitation closers. Patterns are conservative and self-referential, so topical mentions ("what is a language model?") and specific asks ("let me know your email") survive. This is what keeps the fast path vetted without a compose. (Limitations: a reply that is *entirely* a leak is returned unchanged rather than blanked — the prompt/param layers are primary there; streaming replies bypass the scrub since they already left token-by-token.)

## Streaming emission (chat-UI contract)

The orchestrator publishes a typed stream over the response bus so a chat UI (jvchat, or any assistant-ui / Vercel-AI-SDK client via a thin translator) can render reasoning, tool activity, and acks distinctly from the answer. Every bus message carries `category` ∈ {`user`, `thought`} and, for thoughts, a `thought_type`:

| Emission | `category` | `thought_type` | Notes |
|---|---|---|---|
| Answer text | `user` | — | the persisted reply (`reply`/`respond`) |
| Reasoning / progress line | `thought` | `reasoning` | per-tick when `stream_internal_progress`; both gears (so light single-step turns still show reasoning) |
| Tool call (before dispatch) | `thought` | `tool_call` | `metadata.tool_name`, `.tool_args`; carries a `segment_id` |
| Tool result (after dispatch) | `thought` | `tool_result` | `metadata.tool_name`, `.tool_result`, `.is_error`; **same `segment_id`** so the pair folds into one UI element. Substantive tools only (egress/meta excluded) |
| "Working on it" ack | see note | `status` / — | **channel-conditional** |

**Channel-conditional acks.** On a **streamed** UI (`visitor.stream`) the ack is `category="thought", thought_type="status"` — an ephemeral activity-strip line, kept out of the answer transcript. On a **non-streamed** channel (WhatsApp, etc.) there is no activity strip, so the ack is published as a whole `category="user"` message (delivered by the channel adapter; `transient` ⇒ not persisted to `interaction.response`). Thoughts are not relayed to channel adapters unless `relay_to_adapters` + the adapter opts in, so reasoning/tool traces never leak to WhatsApp.

All thought emissions are `transient` (they land in `interaction.agent_trace`, never `interaction.response`). See the [orchestrator stream-emission spec](../.planning/) and `tests/action/orchestrator/test_stream_emission.py`.

## Invariants (SPEC §3.3)

1. **One model call per tick**; the loop is bounded by ``activation_budget`` (each tick is at most one model round-trip).
2. **Flow continuation mode is configurable** via `lock_active_flow` ([ADR-0013](../.planning/adr/0013-togglable-deterministic-turn-lock.md)). Active-flow detection (`active_flow_owner`) is always a deterministic read of persisted `TaskStore` state (no model).
3. **Turn-lock is deterministic when `lock_active_flow=True`** (default — the loop restricts its callable surface to the active flow's IA tool and dispatches it with no model round-trip) and **emergent/model-mediated when `False`** (the flow's tool is surfaced and the model decides whether to continue or detour). In both modes the control-task persists across turns and is cleared only by the flow's own session logic.
4. **Routing is tool selection.** There is no separate router or capability registry; IAs, core services, and skills are all tools.
5. **Actions own their output.** Actions publish their own results; the `reply`/`respond` egress tools (from the responder — `ReplyAction`, ADR-0014/0025) are model-discretionary. A turn that ends with no emission and no active flow gets a single fallback reply.
6. **Access control gates tool dispatch** (`tool:*`), including IA-as-tool execution (`tool:delegate:{name}` preserved).

## Configuration

```yaml
actions:
  - action: jvagent/orchestrator
    context:
      enabled: true
      activation_budget: 24       # max tool-using ticks/turn; raise for research
      tool_protocol: native      # native (provider tool calling) | json (ADR-0044)
      model: gpt-4o-mini
      model_action_type: OpenAILanguageModelAction
      lock_active_flow: true     # deterministic turn-lock; false = model-mediated
      planning: false            # true → surface update_plan; persist+resume plans (ADR-0019)
      skills_source: both        # both | app | library
  - action: jvagent/openai_lm
    context: { enabled: true }
  - action: jvagent/reply            # single egress (ADR-0014); identity from the Agent
    context: { enabled: true }
  - action: jvagent/intro
    context: { enabled: true }
  - action: jvagent/handoff
    context: { enabled: true }
  - action: jvagent/serper_web_search    # search the web (titles/links/snippets)
    context: { enabled: true }
  - action: jvagent/web_fetch            # read a source in full after searching
    context: { enabled: true }
```

Pair `web_search` with `web_fetch`: search surfaces URLs, then `web_fetch__fetch` reads the top sources as clean markdown — far more efficient (and better grounded) than re-searching snippets. `web_fetch` is SSRF-guarded by default (blocks loopback/private/link-local hosts) and frames fetched text as untrusted so it composes with the loop's anti-injection boundaries.

### Experimental capability pilot

`skill_runtime` defaults to `legacy`. Setting it to `capability_pilot` chooses
one Pydantic AI run at the existing Orchestrator execute boundary; the two loops
do not nest. `pilot_skill` selects one enabled JV skill by exact name and defaults
to `research`. A selected skill must declare `output-contract: evidence_required`
and satisfy the pilot's existing research evidence contract; proactive TaskStore
work must target that same configured skill. The selector does
not make arbitrary output shapes or task flows compatible. The pilot requires
the host evidence operations `SerperWebSearchAction.web_search__search` and
`WebFetchAction.web_fetch__fetch`, alongside any additional tools explicitly
declared by the selected skill when their Actions declare `effect_class: read`.
Tool calls are rechecked through
the existing AccessControl boundary. Fresh pilot runs require `ResearchBrief`
with citation-bearing findings whose source IDs resolve to URLs observed in
Action results; the legacy `ConversationalReply` shape is retained only to read
older snapshots. The host renders only those typed claims and citations;
arbitrary model-authored inline URLs are rejected. Source membership still
records the model's asserted support and does not independently prove factual
truth. Errors from the two explicitly allowlisted read-only web Actions return
a bounded failure observation to the skill without adding evidence; their
streamed tool-result events carry a typed status instead of relying on error
text prefixes. Access and schema failures remain terminal.
Validated output is published through `ReplyAction.publish`. The output shapes
are defined in [`contracts.py`](../jvagent/action/orchestrator/pilot/contracts.py),
while research-source validation is in
[`runtime.py`](../jvagent/action/orchestrator/pilot/runtime.py). The pilot
persists a `CAPABILITY_PILOT` task snapshot in the conversation TaskStore. These limits are enforced in
[`_run_capability_pilot`](../jvagent/action/orchestrator/orchestrator_interact_action.py)
and [`PilotEvidenceCollector`](../jvagent/action/orchestrator/pilot/runtime.py).

Install the optional dependency before selecting the pilot:

```bash
pip install 'jvagent[pydantic-pilot]'
```

Then configure the Orchestrator action:

```yaml
actions:
  - action: jvagent/orchestrator
    context:
      enabled: true
      skill_runtime: capability_pilot
      pilot_skill: research       # exact enabled JV skill name; evidence contract required
      pilot_max_model_requests: 32
      pilot_max_tool_calls: 48
      pilot_max_total_tokens: 100000
      pilot_max_output_tokens: 20000
      pilot_max_runtime_seconds: 300
```

These per-run ceilings are configurable on the Orchestrator Action. Defaults
support longer routine research runs while preserving explicit ceilings on
requests, tool calls, total tokens, generated tokens, and wall time. Lower them
for cost-sensitive deployments or raise them only when the model/provider's
context and output limits permit it and the additional spend is acceptable.
When a ceiling is reached, Messenger reports which class of limit stopped the
run and the failed TaskStore record retains the underlying reason.

Pilot Action tools use the Orchestrator's `tool_call_timeout` (including a
channel override) instead of a separate 45-second constant; `0` disables the
per-tool timer while the overall pilot wall-time ceiling still applies. The
pilot also maps `max_concurrent_tools` into Pydantic AI's tool concurrency
limit, bounded to 1–8. The default remains serial (`1`). Parallel execution is
currently limited by production admission to the declared read-only research
Actions; configurations above eight fail closed. Deterministic tests cover the
setting mapping; provider and deployment-level parallel-load qualification
remains open.

For LiteLLM calls, JV records LiteLLM's `response_cost` when the response has a
positive priced value. Native Ollama Cloud calls have no cost field in the
response, so JV estimates from Ollama's published per-million-token rates for
known cloud models (including GLM-5.3); local Ollama model IDs remain free. If a
provider returns no cost and no published rate is available, the shared local
estimator is used where supported and marked as `jv_cost_estimator`; estimates
are not invoice amounts and the Ollama rate snapshot may need updating when its
pricing changes. The model-call event carries `cost_usd`, `cost_source`, and
`cost_estimated`, and the model Action's `total_cost` accumulates the same
per-call value. See [`litellm_lm.py`](../jvagent/action/model/language/litellm/litellm_lm.py)
and [`cost_estimator.py`](../jvagent/action/model/cost_estimator.py). Ollama's
current prices are published at [ollama.com/pricing](https://ollama.com/pricing).
The base model adapter emits and records these metrics with the model Action's
per-action `total_cost`.

The pilot rejects non-default channel formatting and pending response
directives because they require ReplyAction's model-based shaping path. It
remains experimental: a separate-process reload of an active typed snapshot is
tested, while worker crash recovery, approval/effect handling, browser flows,
and live-provider evaluation are not yet qualified.
Returning the setting to `legacy` leaves pilot tasks stored but excluded from
legacy skill continuation.

### Per-channel overrides (`channel_overrides`)

A voice call and a web chat can run one agent with different loop knobs —
`channel_overrides` keys a block of overrides by `visitor.channel`:

```yaml
      skill_only_tools: ["pay__*"]        # applies wherever no override exists
      pinned_tools: ["kb__search"]

      channel_overrides:
        whatsapp_call:
          history_limit: 6                # additive knobs: just set them
          max_duration_seconds: 30
          skill_only_tools:               # LIST knobs REPLACE — see below
            - "pay__*"                    # repeat what you still want gated
            - "wa__*"
```

Two properties account for most "channel overrides don't work" reports. Both are
by design, and neither announces itself at runtime.

**1. List knobs REPLACE, they do not merge.** `pinned_tools`, `denied_tools` and
`skill_only_tools` in a channel block *replace* the action-level list on that
channel. Anything you still want must be repeated inside the block. Omit it and
it is silently absent there — which is why a config that works with
`channel_overrides` commented out can stop working when it is uncommented: the
block is not adding to the global list, it is standing in for it. An explicit
`[]` means "none here", not "fall back". Scalar knobs (`history_limit`,
`tool_call_timeout`, …) simply take the channel value.

**2. Keys match `visitor.channel` exactly.** There is no prefix matching and no
aliasing, so a block written for `whatsapp` does **not** cover `whatsapp_call` —
voice is its own channel string, and both are valid. A mis-keyed block no-ops
and the action-level value applies, with nothing logged. When a turn behaves as
though the override were absent, confirm the channel string of *that* turn
first.

For `skill_only_tools` specifically, a third failure is possible and does log:
gating a tool that no *reachable* skill declares makes it uncallable (fail
closed). Skills can themselves be channel-gated, so a skill that owns a gated
tool on web but is not offered on voice leaves that tool gated-and-ownerless
there. The assembly warnings distinguish the cases:

| Log line | Meaning |
|---|---|
| `skill_only_tools patterns matched no tool` | globs are dead — **nothing is gated** |
| `matched tools no available skill declares` | gated but ownerless — **uncallable this turn** |
| *(silent)* | override key never matched the channel |

Covered by `tests/wire/test_channel_overrides_replace.py`, which asserts the
resolution against an orchestrator read back out of a real graph rather than one
constructed in memory.

### Model gearing (ADR-0016 / ADR-0041)

Optional: pair a **light** completion model with the **heavy** reasoning model so single-dimensional turns don't pay the reasoning tax. The existing `model*`/`reasoning_*` are the heavy profile; set `light_model` (+ `light_model_action_type`, `light_model_temperature`, `light_model_max_tokens`) to engage gearing — empty leaves the agent single-model.

Policy is **fixed in core** ([ADR-0041](../.planning/adr/0041-gearing-and-cost-policy-in-core.md)): the loop starts light and escalates to heavy when a skill is active, when `planning: true` **and a plan from a prior turn is open** (ADR-0050; `planning_heavy_first_tick: true` restores heavy-from-tick-0), or after ≥1 substantive tool call (egress/meta excluded). Escalation is sticky; budget finalize keeps `last_gear`. Reasoning kwargs apply only on the heavy gear. The `orchestrator_activation` event reports `ticks_light`/`ticks_heavy`/`escalated`.

```yaml
      model: kimi-k2.6:cloud            # heavy / reasoning
      model_action_type: OllamaLanguageModelAction
      light_model: gpt-4o-mini          # light / completion (engages gearing)
      light_model_action_type: OpenAILanguageModelAction
      # planning: true                  # heavy from tick 0 only when a prior plan is open (ADR-0050)
```

### Extended config surface (ADR-0015)

All off/neutral by default — the reference agent is unchanged. Full table in [configuration-keys.md §6](../.planning/reference/configuration-keys.md).

- **Reasoning** (reasoning-capable models only): `reasoning_enabled`, `reasoning_effort` (low/medium/high), `reasoning_budget_tokens`, `reasoning_extra`. Threaded into the loop's model call; the executive profile owns its own reasoning level.
- **Thinking stream** (needs a live bus): `stream_internal_progress` emits each tick as a transient `thought`; `stream_reasoning_trace` surfaces `result.thinking_content`.
- **Budgets**: `activation_budget` (max tool-using ticks/turn, default **24** — each tick is one tool call, so multistep research/agentic work wants 30–50; the repeat-guard bounds runaway loops). `model_max_tokens` defaults to **4096** — the orchestrator is agentic (each tick emits reasoning plus an action, often the substantive answer, and thinking models spend completion tokens on reasoning), so it carries more headroom than a single-shot responder; raise further for long-form replies. `max_duration_seconds` (wall-clock, alongside the tick budget), `max_statement_length` (soft reply prompt cap; does not truncate loop history — that is `history_statement_max_chars`, which also caps `[EVENT]` lines when `with_event` is on), `history_limit` (loop working context; the rolling memory window is the agent-level `interaction_limit`). When a turn exhausts its budget or time mid-task, the loop **forces one partial-compose** on `last_gear` — it replies with the agent's best answer from what it gathered rather than dropping to the generic clarify fallback. If that finalize tick still returns a tool call (models sometimes ignore STEP LIMIT), the loop **salvages** plan step `result`s / tool observations into a user-facing summary instead of `clarify_text`. The composed answer is then **re-grounded** before delivery: it is checked against `grounding.verified_claims`, with the loop's own retry notes (`(guard)`/`(parse)`/`(truncated)`) excluded from the corpus so a rejected claim cannot be laundered back in by the guard note that quotes it. If it still fails grounding, the user gets the honest "couldn't complete" notice rather than the rejected claim. This re-check is grounding-only (that path has no deflection budget) and does not re-apply the hand-off or other guards. Setting `grounding_max_deflections: 0` (the documented disable switch) also skips this hard-stop re-check, so an agent that opted out of grounding enforcement keeps its prior partial-compose behavior.
- **Observation budget**: every tick resends this turn's prior tool results, so *unbounded* results make the per-turn input cost grow with the square of the tick count — an 8-tick research turn over 8 KB page fetches billed ~70k input tokens, a 20-tick one ~325k. `MAX_OBSERVATIONS_IN_PROMPT` bounds how *many* results replay; `observation_max_chars` (default 4000) and `stale_observation_max_chars` (default 600) bound how *big* each one is, with the most recent `observation_full_recent` (default 3) getting the generous budget. `observation_args_max_chars` (default 400) caps the arguments — a write-file call carries its whole payload there. Elision is middle-out and marked, so the model can re-run the tool if it truly needs the body; set any cap to `0` to disable it.
- **Tooling / UX**: `tool_tier` (minimal/standard/full), `tool_call_timeout` (default **120 s** — a hung tool returns a timeout observation instead of holding the turn and the conversation lock; `0` disables), `enable_transient_ack` + `first_emit_timeout_ms` + `ack_statements`. `max_concurrent_tools` (default **1**) lets one tick dispatch the sibling tool calls a provider returned together — substantive, non-terminal tools only, each still passing the pre-dispatch guards — so two independent lookups cost one model round-trip instead of two ([ADR-0048](../.planning/adr/0048-parallel-tool-dispatch.md)). `block_raw_tool_invocation` adds a **tool-use policy** to the loop prompt so the *user* can't steer tool selection — naming a tool/function/argument is treated as intent, not a command; a tool the user named is deflected once so selection stays the agent's call. It does **not** block the model from calling a real tool that lean surfacing merely hid: naming a real tool is valid intent, so it is **auto-promoted and run** (an implicit `load_tool`) — only a genuinely unknown/hallucinated name is bounced to `find_tool`. (Earlier this flag hard-gated hidden tools, which dead-looped when a weak model repeatedly named a correct-but-hidden tool.)
- **MCP tool servers**: `tool_servers` (`-all` or action-name list) pulls tools from `jvagent/mcp` `MCPAction`(s); they surface as `mcp_<server>__<tool>` and route per-user (the loop binds the dispatch context for the turn). `max_concurrent_tools` (see Tooling above) sets how many of a response's sibling tool calls one tick may run together.

```yaml
  - action: jvagent/mcp           # sandboxed MCP gateway (declares the `mcp` pip extra)
    context:
      enabled: true
      sandbox_mode: true
      sandbox_user_scoped: true
      servers:
        - name: filesystem
          transport: stdio
          command: npx
          args: [-y, "@modelcontextprotocol/server-filesystem"]
```

Agent-level identity (ADR-0014) lives in the agent context: `alias` (display name) and `role` (purpose). The scaffold default profile is `orchestrator`, containing a single `jvagent/orchestrator` action (plus `openai_lm`, `reply`, `intro`, `handoff`). Scaffold with `jvagent app create --profile orchestrator` (the default); see the reference agent at `examples/jvagent_app/agents/jvagent/orchestrator_agent/`.

## Module structure

```
jvagent/action/orchestrator/
  ├─ orchestrator_interact_action.py  # entry action: tool-surface assembly + turn dispatch
  ├─ loop.py                             # think-act-observe loop (_run_loop)
  ├─ loop_helpers.py                     # loop support helpers
  ├─ egress.py                           # post-loop egress (_egress / _pipe_response)
  ├─ uploads.py                          # inbound upload ingestion (_ingest_uploads)
  ├─ walk_path.py                        # walk-path curation (_curate_walk_path)
  ├─ continuation.py                     # active-flow surfacing + plan_resume_note
  ├─ tools.py                            # SkillTool primitives + wrap/parse/render helpers
  ├─ core_tools.py                       # built-in orchestrator core tools
  ├─ proactive_tools.py                  # proactive-message tools
  ├─ catalog.py                          # find_capability + find_tool/load_tool + lean
  ├─ skills.py                           # skill discovery (JV + Claude specs) + find_skill/use_skill
  ├─ skill_providers.py                  # host skill providers (register_host_skill_provider)
  ├─ skill_tasks.py                      # skill task-lock wiring
  ├─ task_runners.py                     # task runner plumbing
  ├─ preconditions.py                    # precondition checks
  ├─ constants.py                        # shared constants
  ├─ prompts.py                          # orchestrator + loop prompts
  ├─ access.py                           # tool:* / tool:delegate AC
  └─ info.yaml                           # package metadata
```

## Skills (two specs: JV + Claude)

A skill is **judgment over capability, not capability** (ADR-0011). Tools answer "can I do X"; a skill is a standard operating procedure that *coordinates* the tools the agent already has. The orchestrator manages **exactly two skill specs**, distinguished by a `spec` frontmatter key (ADR-0017) — full authoring reference in [`jvagent/skills/README.md`](../jvagent/skills/README.md):

- **JV skill** (`spec: jv`, default) — a `SKILL.md` body that references action/IA tools by their `namespace__tool` name (via `allowed-tools`/`requires-actions`) and carries **no executable code**. It coordinates existing actions-as-tools. Examples: `research`, `answer`.
- **Claude skill** (`spec: claude`) — a standard [Anthropic Agent Skills](https://docs.claude.com/en/docs/agents-and-tools/agent-skills/overview) folder (drop-in with agentskills.io): `SKILL.md` + bundled `scripts/`/`resources/`. On activation the orchestrator **stages the folder into the caller's per-user sandbox** (`staged_skills/<name>/`) and the model runs its scripts via `code_execution__bash` — the multitenant [`jvagent/code_execution`](../jvagent/action/code_execution) substrate (off by default). Examples: `pdf-generation`, `triage`. The earlier "skill `scripts/` as typed tools" idea was reverted — there is no third spec.

**Placement (ADR-0023)** — author agent skills under `agents/<ns>/<agent>/skills/<name>/`. Exceptions: base action procedures at `<action_dir>/SKILL.md` (composition only, not listed); skills bundled with a custom/core action under that action's `skills/` subtree.

**Sources** — discovery ([`orchestrator/skills.py`](../jvagent/action/orchestrator/skills.py)) reuses `jvagent.scaffold.skill_resolve` (ADR-0020), selected by `skills_source`:

| `skills_source` | Loads from |
|---|---|
| `app` | `agents/<ns>/<agent>/skills/*` and action-bundled `agents/.../actions/.../skills/*` |
| `library` | `jvagent/skills/*` and core `<action_dir>/skills/*` for installed actions |
| `both` (default) | full merged set; app-local overrides built-in / core action skills by name |

See [`jvagent/skills/README.md`](../jvagent/skills/README.md) for the full placement standard.

Only `app`, `library`, and `both` are recognized; any other value (including the former `local`/`builtin`/`registry` aliases) falls back to `both`.

**Host skill providers (embedded deployments)** — after filesystem discovery, [`skill_providers.py`](../jvagent/action/orchestrator/skill_providers.py) merges skills from registered host callables (`register_host_skill_provider`). An embedding host can use this for workspace-specific skill overlays; filesystem/app-local skills win on name collision. Host providers run regardless of `skills_source`.

**Selecting which skills** — `skills` is either `-all` (every discovered skill) or a **finite list of names** (fnmatch patterns) in the descriptor, e.g. `skills: [research, web_lookup]`. `denied_skills` subtracts; a skill with `always-active: true` in its frontmatter loads regardless of the selector.

**Exposure + execution** — the loaded skills (name + description) are listed inline in the system prompt under **AVAILABLE SKILLS** (the skill index is *not* gated by lean tool surfacing — it stays fully shown), and the prompt's first rule is **skills-first**: *if a listed skill matches the user's task, activate it with `use_skill` before any ad-hoc tool call.* This makes skills preferred over tool-only handling rather than only discoverable on demand. The orchestrator also adds `find_skill` / `use_skill` meta-tools: `find_skill` searches names+descriptions (for larger catalogs); `use_skill` activates one by name. What activation does depends on the spec:

- **JV skill** — returns the SOP body as an observation (persisting for the rest of the loop) **and surfaces the skill's `allowed-tools` into the loop's callable set**, so the model can immediately invoke the tools the procedure names.
- **Claude skill** — additionally **stages the skill folder** into the caller's per-user sandbox (`staged_skills/<name>/`) and appends a note telling the model to run its scripts via `code_execution__bash`; the model then reads bundled files / runs scripts (Anthropic level-3 disclosure) as needed.

`use_skill` is **idempotent** (re-activating an already-active skill returns a short "proceed" directive instead of re-dumping the SOP), and a loop **repeat-guard** breaks any tool that's called repeatedly with identical args. `allowed-tools` is a **soft dependency** — a skill still activates if a referenced tool is absent, but the activation observation warns so the model won't follow an unexecutable step. `requires-actions` is a **hard gate** — a skill whose declared Action types don't all resolve (enabled) on the agent is **hidden** for that turn: dropped from the surfaced list, `find_skill`, `use_skill`, and `always-active` pinning, so the model never sees a skill it can't run. Each entry may carry an optional **inline version constraint** (PEP 508-style, the comparison operator is the delimiter): `PageIndexAction>=2.0`, `WebFetchAction==1.4.0`, `GmailAction>=1.0,<2.0`; the resolved Action's `get_version()` is checked against it (fails closed when constrained but the action reports no/uncomparable version). This subsumes the removed `requires-action-versions` map.

```yaml
actions:
  - action: jvagent/orchestrator
    context:
      skills_source: both          # app | library | both
      skills: [research, web_lookup]   # finite list, or "-all"
      denied_skills: []
```

## Known follow-ups

- Both skill specs are wired: JV skills (SOP coordinating actions-as-tools) and **Claude skills** (`SKILL.md` + bundled scripts run in the multitenant `code_execution` sandbox, ADR-0017). The subprocess executor backend is a pragmatic default, not a hard jail — untrusted/third-party skills want an isolating backend (container/bubblewrap/nsjail); object-storage sandboxes need a materialize/sync layer (local file storage only for now).
- First-entry routing accuracy now depends on model tool-selection (anchors-in-description + a routing nudge + tests mitigate this); trivial-turn latency, since every non-flow turn enters the loop (mitigated by lean tool surfacing — ADR-0018 — and a fast-reply path). Both measured at rollout.
- Live-provider smoke + a performance ledger entry (the in-tree smoke mocks leaf model calls).
