# Configuration Keys

> Master index of all environment variables, `app.yaml` keys, and `agent.yaml` knobs. Cross-link: existing user-facing [`docs/configuration.md`](../../docs/configuration.md), [`docs/environment-keys-reference.md`](../../docs/environment-keys-reference.md), [`docs/integrations-environment.md`](../../docs/integrations-environment.md). This doc is the agent-targeted index — the user-facing references stay canonical for prose; here we surface the "what's the precedence + what affects what" answer.

---

## 1. Precedence (highest first)

1. **CLI flag** (`--update`, `--source`, `--merge`, `--debug`, `--serverless`, `--purge`)
2. **Environment variable** (resolved via `jvspatial.env.env`)
3. **`app.yaml`** at the app root
4. **`agent.yaml`** under `agents/{namespace}/{agent_name}/`
5. **Action `attribute(default=...)`** in Python

Code: [`jvagent/core/config.py:60-150`](../../jvagent/core/config.py) — `ConfigKey` / `ConfigSchema`. Env placeholders in YAML are expanded by [`jvagent/core/env_resolver.py`](../../jvagent/core/env_resolver.py).

### Native execution scheduling

NativeHarnessAction's `tool_execution_mode` defaults to `parallel` and uses the
public Pydantic AI mode type. `sequential` preserves a migrated legacy one-tool
ceiling without recreating legacy ticks. See [native scheduling settings](../runbooks/native-tool-execution.md).
Native `channel_limits` defaults to `{}` and admits only exact-channel tightening
of run resource ceilings. It grants no channel/tool authority and does not
migrate legacy prompt overrides. See [native run limits](../runbooks/native-run-limits.md)
and `jvagent/harness/run_limits.py:47`.

Sources: `jvagent/action/native_harness/native_harness_action.py:121`,
`jvagent/harness/native.py:635`.

---

### Native attachment input

`NativeHarnessAction.input_media_types` is an explicit MIME allowlist, default
`[]`. Client data cannot widen it. See [native attachment settings and bounds](../runbooks/native-attachments.md)
for supported envelopes, provider scope, refusals and remaining limitations.
Sources: `jvagent/action/native_harness/native_harness_action.py:114`,
`jvagent/harness/inputs.py:37`.

## 2. Core environment variables

| Var | Default | Effect |
|---|---|---|
| `JVAGENT_ADMIN_PASSWORD` | (required for fresh installs) | Initial admin user password |
| `JVAGENT_BASE_PATH` | `.` | Base path for action package resolution ([`action/base.py:1024`](../../jvagent/action/base.py)) |
| `JVAGENT_MAX_INTERACTIONS_PRUNED_PER_CALL` | `100` | Cap on per-call pruning ([`memory/conversation.py:514`](../../jvagent/memory/conversation.py)) |
| `JVAGENT_INTERACT_PUBLIC_AUTH` | `off` | Public `interact` endpoint auth (ADR-0020): `off` (legacy, no guard), `log` (mint + verify but never reject — observe denials), `required` (enforce 401). Unknown → `off`. ([`action/interact/session_token.py`](../../jvagent/action/interact/session_token.py)) |
| `JVAGENT_INTERACT_MAX_DATA_JSON_BYTES` | `262144` (256 KB) | Max serialized size of the **control** portion of the interact `data` payload — media keys (`image_urls`/`whatsapp_media`/`files`/`attachments`/`documents`) are validated separately. `none` disables. ([`action/interact/rate_limiter.py`](../../jvagent/action/interact/rate_limiter.py)) |
| `JVAGENT_INTERACT_MAX_MEDIA_BYTES` | `20971520` (20 MB) | Max serialized size of the **media** portion of `data` (inline base64 uploads, total across media keys). Raise for larger uploads; `none` disables. ([`action/interact/rate_limiter.py`](../../jvagent/action/interact/rate_limiter.py)) |
| `JVAGENT_INTERACT_REDACT_DEBUG` | unset / `false` | When truthy, the public (`auth=False`) interact endpoint redacts the debug/observability payload (`interaction` detail + `report`) **outside** production too — for non-prod internet deploys. Off by default so local dev keeps full detail (the jvchat Debug view); production always redacts regardless. ([`action/interact/response_builder.py`](../../jvagent/action/interact/response_builder.py)) |
| `JVAGENT_INTERACT_TOKEN_TTL_SECONDS` | `604800` (7d) | Lifetime of a minted Mode B session capability token ([`action/interact/session_token.py`](../../jvagent/action/interact/session_token.py)). Requires `JVSPATIAL_JWT_SECRET_KEY`. |
| `JVAGENT_INTERACT_TOKEN_REFRESH_GRACE_SECONDS` | `604800` (7d) | Post-expiry window in which an expired Mode B token may still be exchanged at `POST /agents/{id}/interact/session/refresh` (ADR-0032). `0` disables the grace window. Expired tokens are never accepted on `interact` itself. ([`action/interact/session_token.py`](../../jvagent/action/interact/session_token.py)) |
| `JVAGENT_DISABLE_RUNTIME_PIP_INSTALL` | unset / `false` | If `true`, do not pip-install action dependencies at load time |
| `JVAGENT_ENVIRONMENT` | — | informational (`development` / `staging` / `production`) |
| `SERVERLESS_MODE` | unset | Set to `true` by `--serverless` ([`cli/main.py:145`](../../jvagent/cli/main.py)) |
| `AWS_LAMBDA_FUNCTION_NAME` | unset | Set by `--serverless` to a placeholder |

Full list, including per-integration: [`docs/environment-keys-reference.md`](../../docs/environment-keys-reference.md).

---

## 3. jvspatial environment variables (inherited)

| Var | Default | Effect |
|---|---|---|
| `JVSPATIAL_DB_TYPE` | `json` | `json` / `sqlite` / `mongodb` / `dynamodb` |
| `JVSPATIAL_JSONDB_PATH` | `./jvdb/dev` | JSON backend root |
| `JVSPATIAL_MONGODB_URI` | — | required if `DB_TYPE=mongodb` |
| `JVSPATIAL_MONGODB_DB_NAME` | — | required if `DB_TYPE=mongodb` |
| `JVSPATIAL_CACHE_BACKEND` | `memory` | `memory` / `redis` / `layered` |
| `JVSPATIAL_CACHE_SIZE` | `1000` | max cached entities (`0` disables) |
| `JVSPATIAL_FILE_STORAGE_PROVIDER` | `local` | `local` / `s3` |
| `JVSPATIAL_S3_BUCKET_NAME` | — | required for S3 |
| `JVSPATIAL_S3_REGION` | `us-east-1` | |
| `JVSPATIAL_S3_ACCESS_KEY` / `JVSPATIAL_S3_SECRET_KEY` | — | required for S3 unless IAM role |
| `JVSPATIAL_S3_ENDPOINT_URL` | — | for S3-compatible providers (MinIO, etc.) |
| `JVSPATIAL_LOG_LEVEL` | `INFO` | root log level |
| `JVSPATIAL_JWT_SECRET_KEY` | — | **required**; change from default in prod |
| `JVSPATIAL_ENVIRONMENT` | — | `development` / `production` (gates `--purge`) |

Full list: jvspatial's own docs + [`docs/environment-keys-reference.md`](../../docs/environment-keys-reference.md).

---

## 4. `app.yaml` keys

Top-level structure:

```yaml
app:                         # REQUIRED
  app_id: my_app             # stable identifier
  name: "My App"
  version: "0.1.0"
  description: "..."
  timezone: America/New_York # optional IANA TZ; affects App.now()

file_storage:                # optional
  provider: local            # or s3
  root_dir: ./.files         # local only
  enabled: true

logging:                     # optional
  enabled: true
  retention_days: 60

database:                    # optional — overrides JVSPATIAL_* env if set
  type: json                 # json | sqlite | mongodb | dynamodb
  json:
    path: ./jvdb
  mongodb:
    uri: ${MONGO_URI}
    db_name: my_app

server:                      # optional
  host: 127.0.0.1
  port: 8000
  scheduler_enabled: true    # auto-enabled when jvagent/task_monitor is installed
  scheduler_interval: 1      # scheduler thread poll interval (seconds)
  cors:
    enabled: true
    allowed_origins: ["*"]
  auth:
    enabled: true
```

Detail: [`docs/configuration.md`](../../docs/configuration.md). Validator: [`jvagent/core/app_yaml_validator.py`](../../jvagent/core/app_yaml_validator.py).

---

## 5. `agent.yaml` keys

Top-level structure:

```yaml
agent:
  namespace: my_org
  name: support_bot
  alias: "Support Bot"                 # display name (identity, ADR-0014)
  role: "a friendly support assistant" # agent's role/purpose (identity, ADR-0014)
  description: "..."
  enabled: true
  interaction_limit: 100              # rolling-window cap (0 = disabled)
  max_statement_length: 2000          # truncation cap for history

actions:                               # ordered list
  - action: jvagent/reply              # namespace/action_name
    context:
      # override any `attribute(...)` on ReplyAction
      system_prompt: "You are a support agent."
      max_iterations: 25
  - action: jvagent/orchestrator
    context:
      model: gpt-4o-mini
      activation_budget: 16
      lock_active_flow: true
  - action: jvagent/model/language/anthropic
    context:
      api_key: ${ANTHROPIC_API_KEY}
      default_model: claude-sonnet-4-20250514
      max_retries: 4
```

Validator: [`jvagent/core/agent_yaml_validator.py`](../../jvagent/core/agent_yaml_validator.py).

### Universal `context:` keys (apply to any action)

| Key | Default | Effect |
|---|---|---|
| `enabled` | `true` | Set `false` to register but disable |
| `weight` (InteractAction only) | per-class default | Top-tier execution order |
| `run_in_background` (InteractAction) | `false` | Defer to post-response |
| `always_execute` (InteractAction) | `false` | Bypass routing exclusion |
| `description` | per-class | Overrides default description |

### LanguageModelAction retry keys

| Key | Default | Effect |
|---|---|---|
| `max_retries` | provider default | Total retry count for transient failures |
| `retry_initial_delay` | provider default | First retry wait (seconds) |
| `retry_max_delay` | provider default | Cap on retry wait |
| `retry_backoff_multiplier` | provider default | Exponential backoff base |
| `retry_jitter` | provider default | Randomization window |
| `retry_on_status_codes` | provider default | HTTP codes that count as transient |

Detail: [`docs/language-models.md`](../../docs/language-models.md).

---

## 6. OrchestratorInteractAction config (most-tuned action)

See [`docs/ORCHESTRATOR.md`](../../docs/ORCHESTRATOR.md) for the full pattern. Highlights:

| Key | Default | Effect |
|---|---|---|
| `model` | `gpt-4o-mini` | main/heavy orchestrator model (the reasoning tier when gearing is on) |
| `model_action_type` | `OpenAILanguageModelAction` | LM action binding for `model` |
| `tool_protocol` | `auto` | how decisions are exchanged with the model (ADR-0044/0045). `auto`: `native` unless the model's resolved capabilities say it cannot call tools, then `json`. `native`: JSON-Schema'd tool definitions go to the provider, its `tool_calls` are the step, plain text is the reply, and the turn's steps replay as assistant `tool_calls` + `tool` messages. `json`: the original one-JSON-object-per-step text contract (tools listed as prose) — for providers/models without reliable function calling An inferred `supports_tools=False` (LiteLLM provider code, model not in its table) counts as unknown; a provider that refuses native tools demotes the (action, model) pair to `json` for the process (ADR-0051); `protocol_reason` in the activation event says which rule applied |
| `skill_runtime` | `legacy` | experimental driver selector: `legacy` uses the normal Orchestrator loop; `capability_pilot` selects one Pydantic AI run for the existing `research` skill and its `web_search__search` / `web_fetch__fetch` read operations. Requires `jvagent[pydantic-pilot]`. Unsupported skill semantics, shaping, missing dependencies, or mismatched Action owners fail closed. See [Orchestrator pilot](../../docs/ORCHESTRATOR.md#experimental-capability-pilot) |
| `pilot_max_model_requests` | `32` | Maximum model requests in one capability-pilot run (1–32) |
| `pilot_max_tool_calls` | `48` | Maximum tool calls in one capability-pilot run (1–64) |
| `pilot_max_total_tokens` | `100000` | Maximum combined model tokens in one capability-pilot run |
| `pilot_max_output_tokens` | `20000` | Maximum generated tokens across one capability-pilot run |
| `pilot_max_runtime_seconds` | `300` | Wall-clock limit for one capability-pilot run (1–600 seconds) |
| `transport` (on the LM action) | `httpx` | `httpx` = the action's own wire client; `litellm` = delegate the call to the LiteLLM adapter with this action's model/credentials/endpoint (ADR-0047). `JVAGENT_MODEL_TRANSPORT` env overrides for the whole process. Needs the `litellm` extra |
| `telemetry_tool_definitions` (on the LM action) | `false` | store the full tool/function definitions sent with each call on the `model_call` observability event, for exact request replay in a debug UI. Off by default: the schemas are identical on every tick of a turn, so an agentic loop persists the same kilobytes once per tick per interaction. Tool **names** (`tool_names`) are recorded either way |
| `model_capabilities` (on the LM action) | `{}` | operator override of the model's resolved capabilities (ADR-0045): `supports_tools`, `supports_parallel_tools`, `supports_json_mode`, `supports_structured_output`, `supports_vision`, `supports_thinking`, `context_window`, `max_output_tokens`. Wins over LiteLLM metadata and the bundled table |
| `model_fallbacks` | `[]` | ordered fallbacks for the heavy model, tried within the same tick when the primary call fails after the model layer's retries: `{model, model_action_type?}` entries (action defaults to the primary's) or bare model ids; open circuits skipped (ADR-0046) |
| `light_model_fallbacks` | `[]` | same, for the light gear |
| `circuit_breaker_failures` | `3` | consecutive failures of one (action, model) before its circuit opens; `0` disables |
| `circuit_breaker_cooldown_seconds` | `60` | how long an open circuit is skipped before one probe attempt is allowed |
| `max_turn_cost_usd` | `0` | per-turn cost ceiling. The capability pilot makes a pessimistic pre-request reservation from serialized request size, the bounded output-token setting, known provider/model pricing, and a safety margin; it blocks when that reservation would cross the ceiling and fails closed when pricing is unknown. Other drivers enforce from observed usage. This is an application estimate, not a provider billing cap. See [`_preflight_pilot_model_cost`](../../jvagent/action/orchestrator/orchestrator_interact_action.py:1322) and [`request_cost_reservation_usd`](../../jvagent/action/model/cost_estimator.py:268). `0` disables |
| `max_conversation_cost_usd` | `0` | conversation cost ceiling; spend accumulates on `conversation.context._cost_usd_total`. The capability pilot includes prior conversation spend and current-turn usage in each pre-request reservation; other drivers retain their existing observed-usage admission behavior. The estimate is not a provider billing cap. `0` disables |
| `budget_exhausted_text` | (built-in) | reply when the conversation ceiling is reached |
| `structured_decisions` | `true` | JSON protocol: send the decision schema (`response_format: json_schema`, or a forced decision tool on Anthropic) when the model supports structured output; else JSON mode |
| `enforce_json_mode` | `true` | JSON protocol only: request `response_format=json_object`. Ignored under `native` and by providers without a JSON mode (Anthropic) |
| `model_unavailable_text` | (built-in) | reply when the loop's model call fails on two consecutive attempts — the user is told the service is unavailable, never asked to rephrase (`clarify_text` is for silent turns) |
| `activation_budget` | 24 | max think-act-observe iterations per turn |
| `grounding_max_deflections` | `2` | how many times a turn may be deflected for an unsupported source claim or an invented specific before the reply passes, including the hard-stop partial-compose re-check; `0` disables. The corpus a reply is checked against is the user message, history, this turn's tool results and the SESSION CONTEXT block, so a year or date read from the clock is grounded |
| `repeat_guard_window` | `8` | how many recent tool calls the repeat guard remembers; a call repeating one in the window (same tool + args) is nudged once and ends the turn on the second repeat; a repeat after an error/timeout gets one retry |
| `history_limit` | `4` | prior turns fed into the loop prompt (working context). The rolling memory window is the agent-level `interaction_limit`. Loop history omits `[EVENT]` lines unless `with_event` is on (ADR-0041, amended by ADR-0053) |
| `with_event` | `false` | include `[EVENT]` lines from PRIOR interactions in loop history — log annotations about what the agent did out of band ("Report form was sent to the user"). Off = today's prompt, byte for byte. The current interaction is always excluded from its own history (ADR-0053). When on, `hide_correlation` (default true) omits harness correlation events |
| `hide_correlation` | `true` | when `with_event` is on, omit harness correlation `[EVENT]` lines (`action_name=harness` / `corr-*`). Default keeps product side-effect events while omitting turn correlation noise. Set `false` to include correlation. Ignored when `with_event` is false |
| `history_statement_max_chars` | `4000` | per-statement cap on each replayed prior utterance/response, and on each `[EVENT]` line when `with_event` is on (history is resent every tick). `0` disables |
| `lock_active_flow` | `true` | deterministic turn-lock to an active flow's IA; `false` = model-mediated continuation (ADR-0013) |
| `planning` | `false` | surface the `update_plan` tool so the model records a multi-step plan that persists across turns (`AGENTIC_LOOP` task on the `TaskStore`) and resumes an interrupted turn; off = zero cost (ADR-0019) |
| `planning_heavy_first_tick` | `false` | with planning on, run the first tick of every turn on the heavy model (pre-ADR-0050 behaviour). Default: a fresh turn starts light and escalates on the first substantive tool call or when a prior plan is open |
| `proactive_tasks_enabled` | `true` | surface the `queue_task` tool for enqueueing `PROACTIVE` tasks (ADR-0022) |
| `default_max_attempts` | `3` | default retry ceiling for `queue_task` when `max_attempts` is omitted |
| `planning_prompt` | (built-in) | override the gated nudge appended when `planning` is on |
| `clarify_text` | (fallback prompt) | reply when a turn ends with nothing emitted |
| `skills_source` | `both` | skill discovery source: `app` (adjacent `skills/`), `library` (`jvagent/skills`), or `both`. Unknown values default to `both` (0.1.1 removed `registry`/`local`/`builtin` aliases) |
| `skills` | `-all` | which skills to load: `-all`, or a finite list of names/fnmatch patterns (e.g. `[research, web_lookup]`) |
| `denied_skills` | `[]` | skill names/patterns to exclude (subtracts from `skills`) |

### Prompt surface (overridable)

Every sub-prompt is a config key defaulting to the matching constant in
[`prompts.py`](../../jvagent/action/orchestrator/prompts.py); override any
from `agent.yaml`. These are `str.format` templates — preserve the placeholders
listed and double any literal `{`/`}` (write `{{` / `}}`). A malformed override
(unknown placeholder, unbalanced brace) falls back to the built-in for that
piece and logs a warning, so a bad string never breaks a turn.

| Key | Placeholders | Effect |
|---|---|---|
| `system_prompt` | `{identity_section}` `{session_context_section}` `{protocol_section}` `{capabilities_section}` `{tools_section}` `{skills_section}` `{loop_protocol_extra}` `{parameters_section}` `{extra_section}` | the main system-prompt body (identity → SESSION CONTEXT → protocol → extras → capabilities → tools → skills → OPERATING RULES). `{session_context_section}` is ADR-0042 clock/channel ground truth; `{protocol_section}` is the decision-protocol paragraph for `tool_protocol` (ADR-0044). A persisted value equal to the pre-0044 built-in is treated as the default |
| `system_prompt_extra` | — | extra text appended after the base body (safe additive; no placeholders needed) |
| `user_prompt` | `{utterance}` `{observations_section}` (`{history_section}` accepted but rendered empty — history rides the structured-message channel) | the per-tick user prompt; the `SAFEGUARDS_REMINDER` (peak-attention OPERATING-RULES reminder) is appended to it each step. Under `tool_protocol: native` the steps replay as messages and `{observations_section}` renders empty; the JSON-era default is swapped for the native template automatically |
| `parameters` | — | scoped behavioural rules `{scope, condition?, response, enforcement?, detector?, placement?, key?, tier?}` (the **common parameter subsystem**, on the `Action` base). `scope: orchestration` rules render in the LOOP PROTOCOL; `scope: response` (default when unspecified) render in the reply compose; the executive natively owns the orchestration core, the ReplyAction the response core, and every action's params are pooled onto the interaction each turn |
| `flow_in_progress_prompt` | `{flow_note}` | appended while a flow is active |
| `finalize_prompt` | — | appended on the partial-compose finalize tick |
| `no_skills_text` | — | shown in the AVAILABLE SKILLS slot when none load |

**Removed in ADR-0037** (breaking): `memory_prompt`, `tool_use_policy_prompt`,
`length_limit_prompt`, `enforce_grounded_claims`, `enforce_grounded_specifics`.
Each rule is now a parameter, overridden by `key` from `agent.yaml` rather than
by setting an attribute:

| Was | Now override the parameter | Rendered |
|---|---|---|
| `memory_prompt` | `memory.search_first` | LOOP PROTOCOL (`placement: inline`) |
| `tool_use_policy_prompt` | `tools.selection` | LOOP PROTOCOL when `block_raw_tool_invocation` is on |
| `length_limit_prompt` | `voice.length` (keeps `{max_chars}`) | appended when `max_statement_length` is set |
| `enforce_grounded_*` | `grounding.verified_claims` (`enforcement: guard`) | OPERATING RULES + a bounded loop deflection |

To change one, add a parameter with the same `key` and `tier: agent`. Deleting
the rule removes its prompt text, its scrub and its guard together. Text and
prompt position are unchanged from the attribute era.

(The agent's identity comes from the Agent's `alias` + `role` (ADR-0014), not
from these keys.)

### Model gearing (ADR-0016 / ADR-0041)

Set `light_model` to engage gearing; empty = single-model (current `model*` used everywhere). Escalation policy is **fixed in core** (ADR-0041, amended by ADR-0050): skill active, `planning: true` with an open plan from a prior turn (or `planning_heavy_first_tick: true`), or ≥1 substantive tool → heavy; finalize keeps `last_gear`. No escalate_* / sticky_* attributes.

| Key | Default | Effect |
|---|---|---|
| `light_model` | `""` | light/completion model id; empty disables gearing. Set with no main `model` → the light model becomes the **sole** model (fallback) |
| `light_model_action_type` | `""` | LM action for the light model; empty = heavy `model_action_type` |
| `light_model_temperature` | `0.2` | light gear temperature |
| `light_model_max_tokens` | `1024` | light gear max tokens |

The heavy gear uses the existing `model*` + `reasoning_*`; reasoning applies only on heavy. Escalation is sticky.

### Reasoning, stream, budgets, tooling (ADR-0015)

Only bites with a reasoning-capable model; the `gpt-4o-mini` default ignores reasoning keys.

| Key | Default | Effect |
|---|---|---|
| `reasoning_enabled` | `None` | tri-state: `None` defers to the model action; `true`/`false` force on/off for the loop call |
| `reasoning_effort` | `None` | `low` \| `medium` \| `high` reasoning hint |
| `reasoning_budget_tokens` | `0` | explicit thinking-token budget (e.g. Anthropic); `0` maps from effort |
| `reasoning_extra` | `None` | provider-specific reasoning params, passed verbatim |
| `stream_internal_progress` | `false` | emit each loop tick as a transient `thought` bubble (needs a live bus). Fires only on **heavy**-gear ticks |
| `stream_reasoning_trace` | `false` | surface the model's thinking trace (`result.thinking_content`) as a thought. **Heavy**-gear only (the light model has no trace) |
| `max_duration_seconds` | `0` | wall-clock cap on the whole turn (alongside `activation_budget`); `0` disables |
| `max_statement_length` | `None` | soft reply-length cap (chars), injected as a prompt instruction |
| `tool_tier` | `standard` | core-tool tier: `minimal` \| `standard` \| `full` |
| `tool_call_timeout` | `120` | per-tool-call timeout (s) — a tool that exceeds it returns a timeout observation instead of hanging the turn; `0` disables. Channel-overridable |
| `block_raw_tool_invocation` | `false` | only surfaced (visible) tools are callable; hidden ones need `find_tool`/a skill |
| `lean_tool_threshold` | `15` | lean tool surfacing (ADR-0018): when the count of hideable capability tools (action + MCP) exceeds this, the long tail is kept off the prompt and reached via `find_tool`. `0` disables (always list every tool). Egress/meta/core/active-flow tools are always visible |
| `lean_presurface_k` | `6` | in lean mode, how many capability tools to pre-surface each turn by relevance to the user's message (token overlap, no model call), so common single-intent turns need no `find_tool` round-trip. **`0` = essentials-only** (see recipe below) |
| `pinned_tools` | `[]` | tool-name globs (e.g. `["filing__*", "case__create"]`) kept **visible every turn even under lean** — for capabilities that must be callable turn-1 regardless of phrasing, without disabling lean for the rest. Skill-native equivalent: a `SKILL.md` with `always-active: true` pins its `allowed-tools` |
| `denied_tools` | `[]` | tool-name globs (e.g. `["file_interface__*", "code_execution__bash"]`) **hard-removed** from the Orchestrator surface — not listed, not `find_tool`-reachable, not dispatchable. Mirrors `denied_skills` for action/MCP tools that ride in via enabled actions. Egress/meta (`reply`/`respond`/`find_*`/`load_tool`/`use_skill`) cannot be denied. Channel-overridable via `channel_overrides.denied_tools` (replaces the action-level list). Prefer this over disabling a whole action when only some of its tools should be unavailable |
| `skill_only_tools` | `[]` | tool-name globs (e.g. `["payments__*"]`) callable **only while a skill that declares them in its `allowed-tools` is active** (activated via `use_skill`, holding the turn-lock, or `always-active: true`). While **closed**: kept off the prompt and out of the lean pre-surface pool, shown by `find_tool` annotated `(via skill: …)`, and a direct call is refused with a steer to `use_skill` instead of running. Once **open** (an owner is active) the tool is listed and unannotated like any other. Fail-closed: a gated tool no available skill declares is uncallable (warned at assembly), and a glob matching no tool is warned. `denied_tools` wins over this; a `pinned_tools` match cannot un-gate. Egress/meta cannot be gated. Channel-overridable via `channel_overrides.skill_only_tools` (replaces the action-level list — an explicit `[]` means "gate nothing here", not "fall back"). **The override key must match `visitor.channel` exactly** — a `whatsapp` block does NOT cover a `whatsapp_call` (voice) turn, and a mis-keyed override silently no-ops. ADR-0043 |
| `max_observations_in_prompt` | `12` | how many of this turn's tool results replay into the loop prompt (most recent first). Raise for long agentic turns whose later steps depend on early findings; `0` replays all (size caps still apply) |
| `observation_max_chars` | `4000` | max characters of a **recent** tool result replayed into the loop prompt (middle-out elided, and marked). `0` disables |
| `stale_observation_max_chars` | `600` | max characters of an **older** result (beyond `observation_full_recent`). Older results matter as "what happened", not as payload. `0` disables |
| `thought_replay_max_chars` | `600` | max characters of the model's own reasoning replayed beside each step (the JSON contract's `thought`, or an excerpt of provider reasoning when the model wrote no prose); keeps a thinking model's thread between ticks (ADR-0052). `0` disables |
| `observation_full_recent` | `3` | how many of the most recent results get `observation_max_chars` rather than the stale cap |
| `observation_args_max_chars` | `400` | max characters of a tool call's **arguments** in the replay — a write-file call carries its whole payload there. `0` disables |

**Lean tool surfacing — recipes.** Capability tools = action `get_tools()` tools
+ MCP tools. The hideable long tail is what's gated; egress (`reply`/`respond`),
the meta-tools (`find_tool`/`load_tool`/`find_skill`/`use_skill`), core tools, and
an active-flow tool are **always** visible, and **skills stay fully listed**
regardless (few in number; the "prefer a whole SOP" signal). Skills are not
gated by these knobs.

| Goal | Config |
|------|--------|
| **Default (recommended)** — small agents list everything; large agents auto-slim and pre-surface the relevant few | `lean_tool_threshold: 15`, `lean_presurface_k: 6` (defaults) |
| **Always list every tool** (back-compat / tiny surfaces) | `lean_tool_threshold: 0` |
| **Essentials-only on large surfaces** — show just egress/meta/core + skills; the model reaches every capability via `find_tool`. Smaller prompt, but costs a discovery round-trip on most turns and leans harder on weaker models — best for very large surfaces or strong models where prompt cost dominates | `lean_presurface_k: 0` (optionally `lean_tool_threshold: 1` to force it on for any surface) |
| **More/less aggressive pre-surface** | raise/lower `lean_presurface_k` (e.g. `10` surfaces more, fewer discovery ticks, bigger prompt) |
| **Keep lean, but a few tools must fire turn-1** — a capability that must be callable on the first turn regardless of phrasing (the relevance pre-surface can miss it) | `pinned_tools: ["filing__*"]` (or a `SKILL.md` with `always-active: true` to pin its `allowed-tools`) — far better than `lean_tool_threshold: 0`, which un-leans the whole surface |
| **Hard-exclude named tools** — action/MCP tools present because the owning action is enabled, but this agent must not call them | `denied_tools: ["file_interface__*"]` — removes from the surface entirely (not lean-hide). MCP servers also have their own per-server `denied_tools` |
| **A capability must only ever run inside its SOP** — a payment charge, a destructive write; hard deny would also break the skill that legitimately needs it | `skill_only_tools: ["payments__*"]` — the owning skill is whichever `SKILL.md` lists the tool in `allowed-tools` |
| `enable_transient_ack` | `false` | emit transient ack line(s) if the turn is slow. Armed only once the turn is **complex** — a skill is active, or ≥2 substantive tool calls — so simple/reply-only turns never surface it |
| `first_emit_timeout_ms` | `1200` | delay before the first transient ack fires (from when the turn arms) |
| `ack_interval_ms` | `12000` | delay between subsequent acks |
| `ack_statements` | `["One moment…", "Still working on it…"]` | ordered ack bodies emitted while a slow turn runs |
| `tool_servers` | `-all` | MCP gateways to pull tools from: `-all` for every enabled `jvagent/mcp` action, or a list of action names. Tools surface as `mcp_<server>__<tool>` |
| `max_concurrent_tools` | `1` | how many tool calls one tick may dispatch concurrently (ADR-0048). `1` (or the legacy `0`) = one call per tick: parallel calls disabled at the provider, extras drained one per tick. Above 1, the native protocol lets the provider return several calls and the guarded siblings run together; reply/respond, `use_skill`, meta and terminal tools always take their own tick |

### `jvagent/reply` (ReplyAction — Orchestrator egress, ADR-0014)

Voices the agent's output; identity comes from the Agent (`alias` + `role`), not from this action.

| Key | Default | Effect |
|---|---|---|
| `model` | `gpt-4o-mini` | model used to voice `respond` (identity-voiced single call) |
| `model_action_type` | `OpenAILanguageModelAction` | LM action binding |
| `model_temperature` | `0.4` | voicing temperature |

### `jvagent/web_fetch` (WebFetchAction)

SSRF-guarded page fetch → markdown; surfaces the `web_fetch__fetch` tool.

| Key | Default | Effect |
|---|---|---|
| `max_chars` | `8000` | truncation cap on extracted page text |
| `allow_private_hosts` | `false` | when `false`, loopback/private/link-local hosts are refused (validated before connect and on every redirect hop) |
| `max_redirects` | `5` | redirect hops before the fetch aborts |

### `jvagent/mcp` (MCPAction — tool servers)

Surfaces MCP server tools as `mcp_<server>__<tool>`; consumed by the Orchestrator via its `tool_servers` key (above).

| Key | Default | Effect |
|---|---|---|
| `sandbox_mode` | `false` | run servers in a sandbox |
| `sandbox_user_scoped` | `false` | scope the sandbox per agent + per user |
| `servers` | `[]` | list of server defs: `name`, `enabled`, `transport` (e.g. `stdio`), `command`, `args`, `mcp_connect_timeout`, `mcp_call_timeout`, `tools` (`-all` or list), `denied_tools` |

### `jvagent/code_execution` (CodeExecutionAction — Claude-skill substrate, ADR-0017)

The multitenant sandbox `spec: claude` skills run their bundled scripts in. Surfaces `code_execution__bash`, whose cwd is the caller's own `<agent>/<user>` slice. **Off by default.** The subprocess executor is a pragmatic default, **not a hard jail** — supply an isolating backend for untrusted skills. Requires local file storage in this version.

| Key | Default | Effect |
|---|---|---|
| `enabled` | `false` | master switch; no `bash` tool surfaced when off |
| `timeout` | `60` | wall-clock seconds per command |
| `memory_mb` | `2048` | `RLIMIT_AS` cap (MB); `0` = no limit (some toolchains, e.g. xelatex, mmap large) |
| `cpu_seconds` | `30` | `RLIMIT_CPU` cap |
| `max_procs` | `0` | `RLIMIT_NPROC`; **per-UID**, off by default (a small cap breaks on busy shared-UID servers) |
| `max_file_mb` | `256` | max single file size written (`RLIMIT_FSIZE`) |
| `max_output_bytes` | `64000` | cap on captured stdout+stderr |
| `network` | `false` | advisory; only an isolating executor backend actually enforces it |
| `sandbox_root` | `""` | override the filesystem root (else env/jvspatial default) |

### `jvagent/file_interface` (FileInterfaceAction) & `jvagent/skill_hub` (SkillHubAction)

`file_interface` retains its existing file-I/O tools for transitional callers.
Native execution exposes `file_interface__read_file` and the reviewed local text
write `file_interface__write_file` through host-bound adapters
(`jvagent/action/file_interface/file_interface_action.py:47`).
Set `native_read_max_bytes` on this Action to a positive integer (default 262144).
Full/tail reads above the limit fail explicitly; head may finish earlier. Storage
consumption is bounded by that allowance plus one chunk of at most 8192 bytes to
detect overflow. Model arguments cannot change the budget. The native read does
not provision directories. Local storage is re-scoped to the caller's directory
before using the public provider (`jvagent/action/file_interface/_core.py:162`).
See [qualification and limitations](../plans/2026-11-06-native-file-read.md).

`native_write_max_bytes` defaults to 262144 and must be positive. The native text
write additionally requires an enabled/enforcing AccessControlAction with an
explicit granting entry at `permissions.<channel>.tools.file_interface__write_file`;
an absent or unnamed policy denies, even when the general Action rule permits.
The skill must also allow the tool. See [AccessControl rules](../../jvagent/action/access_control/README.md).
The SDK records the mutation before I/O; local readback must match the submitted
UTF-8 text before acknowledgement (`file_interface_action.py:89`, `_core.py:256`).
This is not an exactly-once remote write guarantee. Interrupted/failed writes
require operator reconciliation; binary writes and other providers are not
admitted by this adapter. See [write qualification](../plans/2026-11-06-native-file-write.md).

`native_share_max_bytes` defaults to 8388608, with an enforced maximum of 8 MiB.
The named `file_interface__share_file` grant permits a bounded snapshot and an
expiring bearer download link. It requires the configured public base URL and
qualified local storage with generic storage HTTP routes disabled. See the
[artifact download profile](../runbooks/native-artifact-downloads.md) for the
contract and limitations. Source: `jvagent/action/file_interface/file_interface_action.py:108`.

`skill_hub` exposes skill-registry management tools (`skill_hub__search_registry`/
`install_skill`/`list_installed`/`remove_skill`) for transitional callers and needs
`enabled: true`. Its native execution remains subject to compatibility qualification.

### Proactive task pipeline (`jvagent/task_monitor`, ADR-0022)

Install on agents that need scheduled or event-triggered follow-ups:

| Action | Weight | Role |
|---|---|---|
| `jvagent/task_trigger_interact_action` | `-250` | Claims event-eligible `PROACTIVE` tasks on user turns |
| `jvagent/orchestrator` | `-200` | Runs dispatched tasks; exposes `queue_task` when `proactive_tasks_enabled` |
| `jvagent/task_creation_interact_action` | `200` | Post-turn LLM scheduler → `enqueue_proactive` |
| `jvagent/task_monitor` | (Action) | Periodic tick; dispatches schedule-only tasks via full Orchestrator |

**`TaskMonitor` context keys:**

| Key | Default | Effect |
|---|---|---|
| `enabled` | `true` | Master switch |
| `tick_interval` | `"every 2 minutes"` | `@on_schedule` expression |
| `max_parallel_conversations` | `5` | Concurrent dispatches per tick |
| `default_max_attempts` | `3` | Retry ceiling when spec omits `max_attempts` |
| `terminal_ttl_days` | `30` | Prune terminal `PROACTIVE` rows older than N days on each tick; `0` disables |

**Scheduler:** jvagent bootstraps jvspatial `SchedulerService` in `pre_startup_bootstrap` when `server.scheduler_enabled` is true or any agent installs `task_monitor`. Env: `JVSPATIAL_SCHEDULER_ENABLED`, `JVSPATIAL_SCHEDULER_INTERVAL`. Serverless: use `GET /api/proactive/tick/{agent_id}` (external cron). Detail: [`docs/task-tracking.md`](../../docs/task-tracking.md).

**Task lifecycle webhooks:** `JVAGENT_TASK_CREATED_WEBHOOK_URL`, `JVAGENT_TASK_UPDATED_WEBHOOK_URL`, `JVAGENT_TASK_COMPLETED_WEBHOOK_URL`, `JVAGENT_TASK_FAILED_WEBHOOK_URL`, `JVAGENT_TASK_CANCELLED_WEBHOOK_URL`.

---

## 7. Update modes

| Mode | Source | Effect |
|---|---|---|
| `run` | default `App.update_mode` | Skip YAML re-sync on start |
| `merge` | `--update --merge` or `--update` (default) | Non-destructive merge from YAML |
| `source` | `--update --source` | Destructive; YAML wins |

After a successful bootstrap, `App.update_mode` is reset to `run`. Source: [`adr/0005-app-yaml-agent-yaml-split.md`](../adr/0005-app-yaml-agent-yaml-split.md).

---

## 8. Where the validator screams

- Unknown `app.yaml` key → `app_yaml_validator.py` raises with the offending key.
- Unknown `agent.yaml` action key → `agent_yaml_validator.py` raises.
- Unknown `context:` key on an action → Pydantic on `attribute(...)` fields rejects (uses `extra="forbid"` per Action subclass policy).
- Env placeholder `${ENV_VAR}` for a missing var → expanded to empty string (NOT an error); confirm with `jvagent /path validate`.

Run validation explicitly:

```bash
jvagent /path/to/app validate
```

Exit code 0 = clean. Non-zero = drift.

---

## 9. Webhook authentication

Channel-adapter and PageIndex webhooks use ``webhook_auth="api_key"``.
The API key can travel in **either** the query string (``?api_key=…``)
or an HTTP header (``X-API-Key`` by default; configurable per
deployment via ``auth.api_key_header`` in `app.yaml` or
``JVAGENT_API_KEY_HEADER`` env). **Prefer the header form** —
query-string credentials leak via:

- HTTP access logs (nginx, ALB, CloudFront).
- `Referer:` headers when a webhook URL is rendered in HTML.
- Browser history / address bar.

For self-generated webhook URLs (`Action.get_webhook_url()`), include
the key only when the caller cannot set headers (e.g. a third-party
provider that only supports static URLs). Otherwise return the bare
URL and provision the key out-of-band. AUDIT-actions XC-15.

## 10. Trusting proxy headers

`extract_client_ip` (`jvagent/action/interact/rate_limiter.py:264`)
consults `X-Forwarded-For` / `X-Real-IP` / `CF-Connecting-IP` before
falling back to `request.client.host`. Behind a trusted reverse proxy
this is correct; on a direct-internet listener it lets a client spoof
their IP and side-step per-IP rate limits.

Default is ``JVAGENT_TRUST_PROXY_HEADERS=false`` — proxy headers are
ignored and ``request.client.host`` is always used. This is the
fail-safe default. Set ``JVAGENT_TRUST_PROXY_HEADERS=true`` ONLY when
jvagent runs behind a trusted reverse proxy that overwrites these
headers. AUDIT-interact HIGH (was MED-12).

## 11. Reading list

| For depth on... | Read |
|---|---|
| Configuration mechanics | [`docs/configuration.md`](../../docs/configuration.md) |
| Every env var jvagent + jvspatial reads | [`docs/environment-keys-reference.md`](../../docs/environment-keys-reference.md) |
| Proactive queue + TaskMonitor | [`docs/task-tracking.md`](../../docs/task-tracking.md), [ADR-0022](../adr/0022-proactive-task-monitor.md) |
| Integration-specific env keys (Google, Microsoft, Anthropic, etc.) | [`docs/integrations-environment.md`](../../docs/integrations-environment.md) |
| Scaffolding new app/profile/agent | [`docs/scaffolding.md`](../../docs/scaffolding.md) |
| Security review of secrets in config | [`docs/security-review.md`](../../docs/security-review.md) |
