# PR #260 modular harness integration review

Reviewed the [harness rebuild](https://github.com/TrueSelph/jvagent/pull/260) at
`1605c009` and its [eight-commit follow-up](https://github.com/TrueSelph/jvagent/pull/262)
at `21f15f38` against the [transition plan](../plans/2026-11-04-pydantic-harness-transition.md)
and [execution gates](../plans/2026-11-04-harness-rebuild-execution.md#work-packages-and-deliverables).
Keep #260 in draft until the remaining migration and release gates below pass.

## Findings repaired during integration

| Finding | Change and verification point |
| --- | --- |
| The web formatting default triggered a compose call on ordinary replies. Sixteen regressions appeared across three #262 CI lanes. | Apply the default when a reply already needs composition. Preserve configured channel overrides and literal SDK output. See `jvagent/action/reply/reply_action.py:200`, `tests/action/reply/test_reply_action.py` and [ADR-0057](../adr/0057-native-declared-egress.md). |
| An Action supplying an official toolset or sandbox could lose its other native contributions. | Collect skill bases, sandbox, toolsets and explicitly native tools independently. Keep legacy fallback tools out of an explicitly owned toolset or sandbox. See `jvagent/action/native_harness/native_harness_action.py:318` and `tests/harness/native/test_native_action.py`. |
| The new credentialed MCP servers had no usable native transport and caller admission path. | Use the official MCP toolset and FastMCP transport for exact reviewed read names. Require a named host grant for credentialed HTTP at discovery and invocation. Use the client family required by the pinned SDK and create a fresh client on reconnect. See `jvagent/action/mcp/mcp_action.py:986`, `jvagent/harness/mcp.py:42` and `tests/harness/native/test_mcp.py:261`. |
| Integral OAuth initiation allowed an unauthenticated user to start an agent-wide binding. Concurrent sign-ins shared mutable registration metadata. | Require an administrator to start a flow. Bind the callback to the original Action, registration, resource and token endpoint, and enforce credential origin rules on refresh. See `jvagent/action/mcp_oauth/endpoints.py:592`, `:1008`, `jvagent/action/mcp/integral_oauth_auth.py:181` and `tests/action/mcp_oauth/test_integral_provider.py`. |
| Drive sync could accept a still-fresh credential whose recorded grant contained no Drive scope. | Check known API scopes for fresh tokens as well as expired ones. Cover both with the Google Action suite at `tests/action/google/test_google_sheets_mcp_oauth.py:500` and preserve compatibility with older unscoped records at `jvagent/action/google/google_action.py:282`. |
| Lead capture could interpret private keys or template-like input as control data, and an unsuccessful write could suppress a retry. | Reject private keys, interpolate values once, scope deduplication to the operation and preserve an explicitly empty required-field declaration. See `jvagent/action/leadgen/native_capture.py:36`, `jvagent/action/leadgen/sync.py:67` and `tests/action/leadgen/test_capture.py`. |
| Concurrent card retries could be sent twice or collide with a separate batch. | Claim the card before awaiting delivery, expire claims and allow explicit stable batch IDs. The card claim lives on the ResponseBus instance. A distributed delivery guarantee remains outside this result. See `jvagent/action/response/response_bus.py:730`, `:1050` and `tests/action/response/test_atomic_final_emission.py`. |
| The history migration missed a new boolean setting. The #260 Python 3.11 timeout control sometimes expired before the tested write began. jvchat could render a FastAPI validation array as a React child on login failure. | Add typed migration handling, give the write-body scenario time to reach its boundary, and render a text validation message. See `jvagent/cli/harness_migrate.py:126`, `tests/harness/native/test_tool_deadlines.py` and `jvchat/src/hooks/useAuth.ts:15`. |

## Specification coverage and remaining acceptance work

| Gate | Evidence and next acceptance condition |
| --- | --- |
| W0 dependencies and inventory | The native build pins Pydantic AI 2.66.0, Harness 0.66.0, FastMCP client 4.1.6 and jvspatial 0.2.4 (`pyproject.toml:32`, `:47`, `:53`). A fresh Python 3.11 environment passed dependency checking. The [asset inventory](../runbooks/harness-asset-coverage.md) tracks source coverage. Requalify affected deployment profiles when versions change. |
| W1 native execution | The public SDK Agent owns execution (`jvagent/harness/native.py:665`). A live GPT-4.1 turn below used a single request for literal publication. Test configured egress separately for each external channel before cutover. |
| W2 modular Actions and skills | Composed Action contributions and credentialed read-only MCP now have regression coverage. The signed-in browser test exercised the skill and named caller policy together. Qualify each additional extension class against its declared capabilities before enabling it. See the [skill contract](../runbooks/native-skill-catalog.md). |
| W3 effects and recovery | The deadline tests exercise uncertainty after a write starts. Local card deduplication has concurrency coverage. Distributed ownership remains refused (`jvagent/core/execution_owner.py:106`). Qualify fencing, crash recovery and durable channel delivery across workers before widening that guard. See [shared-host results](../plans/2026-11-05-shared-host-results.md). |
| W4 compatibility | Both credential types completed SDK requests over loopback. A live model exercised the service-key read through jvchat. The [Integral issuer rehearsal](#integral-core-issuer-and-native-caller-qualification) covers account binding, real token rotation and a named read. Production tenant authorization, real downstream channels and remaining visitor-bound profiles require deployment evidence. For each, run an allowed operation, a denied one and a recovery case with delivery and usage readback. See the [qualification matrix](../plans/2026-11-04-harness-qualification-matrix.md). |
| W5 migration and legacy deletion | The [reference cutover rehearsal](../plans/2026-12-10-reference-harness-cutover.md) closed the Orchestrator script and model-service declaration blockers and verified retained text and snapshot rollback. The second LeadGen agent, post-cutover write reconciliation and legacy removal remain open. See the [migration runbook](../runbooks/native-harness-migration.md) and [PageIndex service boundary](../plans/2026-11-07-native-model-service-boundary.md). |
| W6 release comparison | Run the predeclared 20 scenarios three times per implementation and record quality, latency and token usage. Thresholds include at least 95% scenario success, p95 latency within 1.2× baseline and median tokens within 1.1× baseline. The [48 measured browser turns](../plans/2026-12-10-workload-browser-sample.md) cover eight scenarios. Twelve scenarios and independent review remain open. See the [acceptance thresholds](../plans/2026-11-04-harness-rebuild-progress.md#compatibility-inventory-and-pre-measurement-acceptance). |

## Live browser evidence

An isolated scaffold ran the built jvchat client, the native server with a JSON
graph, and actual GPT-4.1. The MCP server and records were local fixtures. The
graph recorded each interaction below as delivered, closed and emitted.

| Interaction | Browser and server result | Model requests | Input / output tokens |
| --- | --- | ---: | ---: |
| `n.Interaction.5e896405f781461389692700` | Ordinary reply rendered as `CEDAR 42`. | 1 | 292 / 6 |
| `n.Interaction.0468de9662994a5a89131816` | Authenticated read returned QA-262, room Amber Kestrel, 17:25. The MCP server observed one invocation. Reloading and selecting the conversation restored the reply. | 2 | 701 / 45 |
| `n.Interaction.d5daa2045d824e1a8fe6c861` | The first denial setup used merge-mode config, which retained the stored grant. This produced a second authorized read. | 2 | 703 / 43 |
| `n.Interaction.728bc0eef9a640a09891175d` | After setting and reading back the denial in the disposable graph, the same caller received `NO LOOKUP`. The remote invocation count stayed at two. The reply survived reload and conversation selection. | 1 | 300 / 5 |

The SDK integration test runs the two credential modes against a real loopback
MCP server with disposable credentials (`tests/harness/native/test_mcp.py:261`).
The OAuth tests use controlled registration and token responses. The live
browser used a shared service credential with a separate JV caller grant.

## Integral Core issuer and native caller qualification

A disposable Integral Core deployment at revision `8f83827d` used its real OAuth issuer and MCP resource on loopback, with jvspatial 0.2.10, an isolated graph and a synthetic account. The JV deployment ran separately with jvspatial 0.2.4. The operator signed into the rebuilt jvchat, opened the MCPs panel and selected Connect. The browser reached Core and completed the JV callback. Core's authenticated consent API supplied the approval redirect. The exercise covered the JV panel and callback, with consent submitted through Core's API. A hosted Core frontend and deployment TLS remain open.

The exercise uncovered two integration failures. Jvchat sent account setup in query parameters and the JV endpoint required a JSON body, returning HTTP 422. Core's HTML-consent path issued a working grant, then returned `invalid_scope` when the client repeated the original requested scope on refresh. Core accepted renewal with the scope omitted and rotated the refresh token. The client now submits JSON and renews the stored grant by default. Explicit scope reduction is preserved, and requesting additional scopes requires reconnection. Issuer failure bodies stay out of client errors. See `jvchat/src/config/api.ts:1099`, `jvagent/action/mcp/integral_oauth_auth.py:193` and `jvagent/action/mcp_oauth/integral_provider.py:535`.

Credential storage, status and refresh now use the owning agent as well as server and account. A fresh bootstrap discovered the correct sibling MCP Action. Reconnecting an older unowned account created a separate owned record and preserved the old one. The regression uses two separate agents with the same account alias in a disposable graph. See `jvagent/action/mcp_oauth/mcp_oauth_action.py:597`, `jvagent/action/mcp_oauth/mcp_oauth_node.py:20` and `jvagent/action/mcp/integral_oauth_auth.py:53`.

| Provider-backed browser turn | Result | Model requests / tokens |
| --- | --- | ---: |
| `n.Interaction.0b3967e4ad6b4a03886cf142` | After server restart with the stored expiry set in the past, JV refreshed and persisted a rotated token, retained `integral:read`, completed one `integral_list_tracks` read and returned `EMPTY WORKSPACE`. | 2 / 1,438 |
| `n.Interaction.8485ee1242994605b462f013` | After explicit denial for the same caller, the graph recorded zero tool effects and the browser returned `NO ACCESS`. | 1 / 284 |
| `n.Interaction.2ac1b77d31ba43b487ca43b7` | An earlier denied turn also recorded zero tool effects. Its reply incorrectly claimed that the list was available. Retained as a quality failure. | 1 / 295 |

The clipboard response matched the persisted reply on all three turns. Additional protocol checks observed anonymous start and unauthenticated MCP read refused with HTTP 401, denied consent without a code, successful PKCE exchange, and a read before and after rotation. The issuer fixture used a local console email provider. Live downstream channel delivery and production tenant qualification remain open.

Manual graph composition now refuses the legacy Suggestions and TaskCreation model callers on a native-owned agent before dispatch. The second reference agent still requires qualified native suggestion generation, LeadGen hook semantics and destination writes. See `jvagent/core/execution_owner.py:85`, `jvagent/action/suggestions/suggestions_interact_action.py:247` and `jvagent/action/task_creation_interact_action/task_creation_interact_action.py:139`.
