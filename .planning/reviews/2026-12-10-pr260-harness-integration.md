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
| W1 native execution | The public SDK Agent owns execution (`jvagent/harness/native.py:598`). A live GPT-4.1 turn below used a single request for literal publication. Test configured egress separately for each external channel before cutover. |
| W2 modular Actions and skills | Composed Action contributions and credentialed read-only MCP now have regression coverage. The signed-in browser test exercised the skill and named caller policy together. Qualify each additional extension class against its declared capabilities before enabling it. See the [skill contract](../runbooks/native-skill-catalog.md). |
| W3 effects and recovery | The deadline tests exercise uncertainty after a write starts. Local card deduplication has concurrency coverage. Opt-in PostgreSQL saves check the generation for foreground turns, [scheduled queue maintenance and dispatch](#scheduled-dispatch), and native recovery and migration approvals. Committed browser replies and acknowledged Meta WhatsApp replies survive same-host worker replacement in local rehearsals. Distributed ownership remains refused (`jvagent/core/execution_owner.py:142`). Qualify other background writers, general graph mutations and deployed external effects and delivery before widening that guard. See [browser recovery](#durable-browser-publication-after-process-loss) and [Meta WhatsApp recovery](#native-meta-whatsapp-reply-acknowledgements). |
| W4 compatibility | Both credential types completed SDK requests over loopback. A live model exercised the service-key read through jvchat. The [Integral issuer rehearsal](#integral-core-issuer-and-native-caller-qualification) covers account binding, real token rotation and a named read. Production tenant authorization, real downstream channels and remaining visitor-bound profiles require deployment evidence. For each, run an allowed operation, a denied one and a recovery case with delivery and usage readback. See the [qualification matrix](../plans/2026-11-04-harness-qualification-matrix.md). |
| W5 migration and legacy deletion | The [reference cutover rehearsal](../plans/2026-12-10-reference-harness-cutover.md) closed the Orchestrator script and model-service declaration blockers and verified retained text and snapshot rollback. The [LeadGen reference rehearsal](#full-stock-leadgen-configuration) verified local cutover and same-wheel rollback after a committed write. The [cross-version rehearsal](#cross-version-leadgen-rollback) verified a later write in the bundled local storage profile. Broader rollback, historical usage and approval reconciliation, and legacy removal remain open. See the [migration runbook](../runbooks/native-harness-migration.md) and [PageIndex service boundary](../plans/2026-11-07-native-model-service-boundary.md). |
| W6 release comparison | Run the predeclared 20 scenarios three times per implementation and record quality, latency and token usage. Thresholds include at least 95% scenario success, p95 latency within 1.2× baseline and median tokens within 1.1× baseline. The [120 measured browser turns](../plans/2026-12-10-workload-browser-sample.md) cover all twenty scenarios. Unassisted timeout recovery and independent review remain open. See the [acceptance thresholds](../plans/2026-11-04-harness-rebuild-progress.md#compatibility-inventory-and-pre-measurement-acceptance). |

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

## LeadGen destination and model caller checks

The reference destination is the bundled filesystem MCP server. Both stock LeadGen skills ran their existing post-capture hooks on separate synthetic WhatsApp interactions. Each hook filled name and phone from its own graph user. The capture Action persisted each profile and dispatched its configured write. A fresh MCP gateway and fresh stdio processes read the two distinct `lead.json` files back from the configured local store. Only the two fixture users' files existed there. The test exercised the Action and MCP transport directly. Native skill execution, hosted channels, S3 and outbound messaging remain separate gates. See `tests/action/mcp/test_filesystem_protocol.py:40`.

The bundled MCP subprocess now receives the selected storage configuration, including the resolved local root. A LeadGen sync that cannot resolve its caller client returns a failure before dispatch. See `jvagent/action/mcp/fs_server_factory.py:68` and `jvagent/action/leadgen/sync.py:214`.

Offline migration now reports enabled legacy Suggestions and TaskCreation callers even when the YAML declares no model service or already names a native owner. Model retirement and tool compatibility use the same inherited skill metadata the SDK will load. A child cannot lose its parent's required provider during migration. See `jvagent/cli/harness_migrate.py:781` and `jvagent/cli/harness_migration_skills.py:186`.

Two authenticated jvchat turns then exercised the stock LeadGen declaration with GPT-4.1 and GPT-4o Mini, a fresh JSON graph and an empty local file store. The legacy and native dependency profiles used separate installations. The capture turn persisted the synthetic name and email in the signed-in user's lead.json and the copied reply matched the delivered Interaction. Its reply promised sales-team follow-up beyond the local file acknowledgement. The storefront turn returned a product answer and three quick replies on the browser stream. Both turns used the legacy execution owner.

| Interaction | Measured result | Model calls | Tokens |
| --- | --- | ---: | ---: |
| `n.Interaction.095b725e848b4f58b0d9dfa9` | Capture, file readback and browser copy | 5 | 18,379 |
| `n.Interaction.3403374237f840e4bbc29d90` | Storefront response and three quick replies | 4 | 12,733 |

Jvchat displayed the content-free suggestions event as an extra assistant row, leaving the last Copy control disabled. Replaying the exact captured provider stream against the rebuilt client yielded one assistant action bar and copied the original stored reply. The replay made zero model calls. The tested ChatInterface bundle SHA-256 was `55f2182e5b3bfdfe1baf4dabb85fca28aeeca7d8bd8a7332a4b2ebf06e96aef8`. The legacy ledger also recorded nine unknown-cost calls across the two turns. See `jvchat/src/lib/threadMessages.ts:154` and `jvchat/src/lib/threadMessages.test.ts:128`.

The reference now declares storage-only acknowledgement on both the Action destination and the skill-owned destination. A successful write returns `stored` and supplies a save acknowledgement without marking a hand-off. Existing hand-off destinations retain their declared workflow. See `jvagent/action/leadgen/engine.py:243`, `examples/jvagent_app/agents/jvagent/leadgen_agent/agent.yaml:69` and `examples/jvagent_app/agents/jvagent/leadgen_agent/skills/example_leadgen/SKILL.md:52`.

A fresh authenticated browser repeated the original capture request after the change. Interaction `n.Interaction.97c4623fe3c14efca7fdf4a3` confirmed that the name and email were saved. The scoped file contained precisely those two fields, and the clipboard matched the stored reply. The five model calls used 18,253 tokens. The legacy ledger marked all five calls unknown-cost. This turn used the legacy LeadGen owner.

The packaged migration also exposed process-dependent YAML key ordering. The planner now copies direct settings in a fixed order (`jvagent/cli/harness_migrate.py:64`). In a clean Python 3.12.15 installation, three CLI processes with different hash seeds produced an Orchestrator candidate byte-identical to the wheel cutover rehearsal. The LeadGen command reported six blockers and wrote no candidate. The unpublished wheel passed its dependency check and served the same ChatInterface bytes used in the browser. Its SHA-256 was `d6bb7225a6c960fbe819b429f1e44fa50dc3e1fcb3d63823d9375ebbaede7189`.

The same installed wheel ran an isolated native profile containing the reference app's unchanged Storefront Action and its two stock product skills. GPT-4.1 loaded both skills through the SDK, called both storefront reads and reported Customer Insights at $249/month with a 14-day trial. After restart with both named reads denied for the same graph caller, the model reported that it could not check the catalog or FAQ. Both denied reads recorded failed receipts. Browser copies matched both persisted replies. Access policy and the app-local Action came through the ordinary bootstrap path. These two turns qualify the stock read workflows separately from the complete LeadGen agent.

| Native storefront interaction | Model requests | Tokens | Unknown-cost calls |
| --- | ---: | ---: | ---: |
| Allowed `n.Interaction.e7c781ed24844196870f91a7` | 3 | 3,380 | 0 |
| Denied `n.Interaction.70c60b9e9cd242e987a8b0c6` | 3 | 3,118 | 0 |

## Native suggestions on the reference Storefront profile

The stock Suggestions Action now requests quick replies from GPT-4o mini through a separate tool-free Pydantic AI run after confirmed delivery. The SDK registration links the service to the parent and shares its remaining requests, tokens, spend and deadline. A failed service leaves the answer available. Uncertain billing blocks the next model request until the existing operator reserve is applied. The caller and recovery checks are in `jvagent/harness/suggestions.py:32` and `jvagent/harness/suggestions.py:128`. The migration planner qualifies the foreground, explicitly bound OpenAI configuration at `jvagent/cli/harness_migrate.py:719`.

| Authenticated browser turn | Verified outcome | Calls | Tokens |
| --- | --- | ---: | ---: |
| `n.Interaction.0b5d86d20fd7430395a107d5` | GPT-4.1 used the reference catalog and FAQ. GPT-4o mini returned three quick replies in one metadata-only event. Copy matched the persisted answer. | 5 | 5,176 |
| `n.Interaction.9248cc8667e8433ab6b42954` | After a server restart into a clean Python 3.12.15 wheel installation, the same caller reopened the conversation. GPT-4.1 recalled the product and $249 price from the delivered checkpoint. The service returned an empty list. The browser emitted zero quick replies and Copy matched the persisted answer. | 2 | 2,374 |
| `n.Interaction.9e3a13a5d2764c549a71b8cc` | A second restart into the rehearsal wheel reopened the same conversation. The browser displayed the product comparison, Copy matched the graph, and one metadata event contained the three reviewed quick replies. | 3 | 5,219 |
| `n.Interaction.88748bd8baf24af1bee5e745` | A fresh installation of the wheel built from `dd2e48c4` passed dependency checks and returned three suggestions. Copy matched the persisted answer. | 4 | 3,885 |

All four turns retained their child registration and recorded zero unknown-cost requests. The wheel built from `dd2e48c4` had SHA-256 `7f0d5e1d9b26a4c6c1656a691037934fd3a4f056e6a974e7a38be8bfcce677ff`. The cold rehearsal wheel had SHA-256 `dca20aaed472da2c4ac7e8c1a861446bc94734be246626edfd1d87456b8d5bba` and passed its dependency check. The installed planner applied the reference agent’s four declared skills and reported five remaining blockers. These cover the MCP read declaration, independent Vision migration, the bases of both LeadGen skills and the remaining model-service consumers. The complete LeadGen graph and the W6 release comparison remain open.

## Reference messenger page context

The reference PageContext Action executes under the walker's normal Action admission and contributes visitor-reported facts as SDK user input. The public message role and generated media parts are covered by `tests/harness/native/test_native_action.py:75` and `tests/harness/native/test_inputs.py`. The migration preserves the stock foreground Action and flags declarations that require separate ordering or execution review. See `jvagent/cli/harness_migrate.py:500`.

A wheel built from the staged implementation (SHA-256 `0ff486f2baac3d3b84c89c6ccff50ca344ff7f8b538ab3b970a022357a612cf4`) served the bundled messenger and backend. An isolated host page loaded the actual launcher and iframe. The browser supplied a signed-in fixture credential on API requests. The launcher supplied its own page metadata. The page URL included a synthetic query and fragment. Neither appeared in the submitted path or SDK messages.

| Profile and Action | Delivered browser reply | Interaction | GPT-4.1 calls / tokens |
| --- | --- | --- | ---: |
| Storefront, enabled | Marigold Atlas 73 | `n.Interaction.76bfcb02c1284d58a9c2ca9b` | 1 / 389 |
| Storefront, disabled | UNAVAILABLE | `n.Interaction.679177f82f09491f8c5cc44e` | 1 / 359 |
| CLI-generated reference PageContext declaration, enabled | Mango Almanac 36 | `n.Interaction.09b97752dcec43948767000a` | 1 / 278 |
| CLI-generated reference PageContext declaration, disabled | UNAVAILABLE | `n.Interaction.b964d7c0f6684735815929d8` | 1 / 248 |

Both focused legacy declarations produced native YAML with zero blockers and booted on a fresh graph. All four browser turns matched the delivered graph response and recorded zero unknown-cost calls. Both disabled pages still sent their real titles to the backend. Their fresh conversations contained no page facts in the SDK checkpoints. The complete four-skill LeadGen candidate still has five blockers. Its remaining model-service review names Storefront, LeadGen, UI and Vision. These four verification turns are outside the frozen 120-turn comparison.

## LeadGen capture recovery and reference file receipts

An operator can now reconcile an interrupted native local capture when the caller's graph row still holds the receipt for that SDK tool call. The profile save records a digest bound to the owning Action and field policy, SDK run and call, graph user and interaction, requested fields and resulting values. Verification reads the row and returns only the verified field names. Historical writes without receipts and superseded receipts require separate reconciliation. See `jvagent/action/leadgen/native_capture.py:60` and `jvagent/action/leadgen/store.py:147`.

A graph-backed SDK test interrupts a merge immediately after persistence and reloads the Action for operator inspection. It observes a single write, confirms the merged field and rejects a changed value, a different receipt and a changed Action policy. The test uses a deterministic model and simulates the interruption in-process. See `tests/harness/native/test_leadgen_status.py:157`.

Both reference skill declarations use a caller-scoped bundled MCP text destination. LeadGen now requests readback on that write. The subprocess compares the stored bytes with the supplied UTF-8 bytes and returns their SHA-256. The sender checks the receipt before reporting success. Two fixture users exercised the stock hooks and separate files over real stdio subprocesses. Tests also rejected a generic write acknowledgement and a byte mismatch. Native execution of the two stock hooks and their combined graph-and-file effects remains open. See `jvagent/action/mcp/jvspatial_fs_server.py:97`, `jvagent/action/leadgen/sync.py:248` and `tests/action/mcp/test_filesystem_protocol.py:40`.

A separate installed-wheel rehearsal at `aa37bacc` used GPT-4.1 to merge a synthetic interest into a graph profile. The writer process exited immediately after the durable save. A new process loaded the same graph, checked the dead worker identity, verified the receipt and approved recovery. A second approval returned the same result. The original SDK steps were identical before and after both approvals. The wheel had SHA-256 `60efe05ebd830492d52e60b1c6ed180725bdc1f53c997be22df3fb7764fe8f40`. The approval covered the single graph write. See `jvagent/harness/effect_recovery.py:233`.

## Vision service selection before cutover

The reference Vision Action now resolves an explicitly selected provider on its owning agent. An unavailable turn-level provider or named deployment service skips interpretation. A wheel rehearsal sent a synthetic red image to the configured GPT-4o service and received “red”. With that same OpenAI service still enabled, selecting an unavailable Ollama service in either configuration produced an empty interpretation. Independent Vision retirement on the full LeadGen graph remains a separate migration gate. See `jvagent/action/vision/vision_action.py:46`, `jvagent/action/vision/vision_action.py:95` and `tests/action/test_vision_action.py:107`.

## Native reference LeadGen capture

The migration planner now admits the Action base and local storage policy for both reference LeadGen skills. The official SDK uses `product-inquiry-leads` and `example-leadgen` as catalog identifiers while the authored directories retain their legacy names. The projected catalog exposes the reviewed instructions. A matching host permission is still required to capture a lead. See `jvagent/harness/skill_assets.py:204` and `jvagent/cli/harness_migration_skills.py:97`.

The native capture adapter binds the selected skill, graph caller and configured local destination before writing. The bundled reference hook sources are checked against the reviewed versions. Native enrichment fills name and phone from authenticated WhatsApp ingress. The regression fixture also supplies a WhatsApp channel label without verified ingress and observes only the fields explicitly submitted. See `jvagent/action/leadgen/native_capture.py:267` and `tests/harness/native/test_leadgen_status.py`.

The SDK mutation writes the graph receipt, then verifies the exact caller-scoped file bytes when the storage threshold is met. Interrupted captures qualify for operator readback only while the recorded profile and, when applicable, its file agree. A changed file vetoes recovery in the test for each stock skill. See `jvagent/action/leadgen/native_capture.py:214` and `jvagent/action/leadgen/native_storage.py:180`.

The full reference candidate still requires review of its general filesystem MCP surface, independent Vision migration and retiring model services. The focused migration can retain a bundled destination already configured with `show_tools: false`. The planner reports a blocker if a general model-facing MCP surface remains unqualified. See `jvagent/cli/harness_migrate.py:179`.

## Streamed artifact download links

The frozen jvchat build briefly rendered incomplete capability URLs as clickable Markdown links. The three initial native browser downloads returned 404 during that interval. Fetching the full URLs recorded by the SDK returned the expected bytes. The baseline wheel exposed a local file write and did not issue a download URL. The renderer now displays links as text during streaming and renders the completed message without queued character animation. See `jvchat/src/components/assistant-ui/markdown-text.tsx:37` and `jvchat/src/components/assistant-ui/markdown-text.tsx:95`.

Three GPT-4.1 browser turns on the corrected UI produced one file write and one share effect each. During each turn the DOM observer saw only the complete link. Every anonymous download returned the exact eight bytes of `CEDAR-47`. Browser Copy matched the persisted reply in all three turns. These checks used disposable PostgreSQL graphs and a loopback download service, outside the frozen comparison. See `jvchat/src/components/assistant-ui/markdown-text.test.tsx:32`.

A paired run on the frozen UI now measures three turns per implementation. The runner waited for the exact persisted URL to appear before fetching the artifact anonymously. The native path produced three exact downloads after completion. The baseline produced none. The frozen UI timing records retain the 55 transient partial links per native turn. The corrected renderer remains the independent test for link safety during streaming. See the [workload record](../plans/2026-12-10-workload-browser-sample.md).

## Full stock LeadGen configuration

The shipped four-skill reference now produces a zero-blocker native candidate. The reference declaration pins the 4,096-token ceiling, grants named caller capture and retrieval, and uses the bundled filesystem destination as a storage connector. Existing deployments with model-facing MCP filesystem tools still require explicit review. The planner recognizes the exact reviewed app-local Storefront sources without importing the plugin. Changed files and ambiguous package declarations return to model-service review. The primary SDK run accepts image input after the independent Vision Action retires. See `examples/jvagent_app/agents/jvagent/leadgen_agent/agent.yaml:21`, `jvagent/cli/harness_migration_consumers.py:30` and `jvagent/cli/harness_migration_vision.py:41`.

An installed wheel generated and booted the candidate from the shipped reference configuration in a fresh disposable graph. Three signed-in jvchat turns produced matching browser and graph responses. The compound turn used Storefront search and FAQ, captured the submitted lead and emitted Suggestions. A second turn used the other stock LeadGen skill and verified its project description in the caller's file. A third attached a browser-generated PNG. GPT-4.1 returned the correct yellow background and LIME-82 text. The SDK snapshot decoded to the exact submitted PNG. All three turns recorded zero unknown-cost calls. The tests covered the default browser channel and local storage. The optional [messenger presentation profile](#native-messenger-cards-and-choices) was exercised separately. Live channels remain separate acceptance checks.

A second disposable graph first ran the legacy declaration and captured a lead through the browser. The planner-generated declaration then replaced the execution owner on a copy using source sync, with a separate database and file snapshot retained. Merge sync had preserved the old capture and Suggestions Action settings. Source sync preserved the existing lead row and file. The administrator's history inspection refused the older write-bearing interaction with HTTP 422, so a fresh conversation exercised the durable lead profile independently of transcript import. See `jvagent/action/actions.py:255` and [published-text import](../runbooks/native-harness-migration.md#administrator-approved-published-text-import).

The native browser read returned the existing name in `n.Interaction.02f9e77965d2431da3e5be77`. The next native turn stored a new project description. On a copy of the post-write state, source sync restored the legacy owner using the same wheel. The legacy browser reply in `n.Interaction.a7bce85dbee84644925dcf5b` read the new description and matched the persisted reply. The graph profile row and caller's file were byte-for-byte identical before and after that rollback and read. This verifies local LeadGen state preservation across execution-owner switches. Historical usage reconciliation, cross-version rollback and deployed storage and channel profiles remain open.


## Native web reminders

The opt-in TaskMonitor tool requires a named caller grant and an installed delivery skill with no declared Action tools. It queues into the existing conversation task store and checks the persisted task against the SDK effect identity before acknowledging it. A concurrent duplicate in the same run returns the existing task. TaskMonitor claims the task after the due time and sends the result through the ordinary native Action and response subscription. See `jvagent/action/task_monitor/native_reminder.py`, `jvagent/core/task_dispatch.py` and `jvchat/src/hooks/useStreaming.ts:270`.

All three measured native turns scheduled and delivered one reminder in the same signed-in jvchat session. The frozen baseline queued three tasks and its scheduler failed before dispatch. An additional unpublished wheel with the final delivery-skill validation scheduled `n.Interaction.8d77281b329248dcbbeb5999` and published the background reply `n.Interaction.25513379e2f142a6b4b7a32f` over authenticated SSE. The two turns used three requests and 1,563 tokens. The installed wheel SHA-256 is `1df027355a81e6c267734f45ae93f23e58797a1406061773e27cca11432bcaf1`. The fixtures used the local web channel. See the [measured workload](../plans/2026-12-10-workload-browser-sample.md).

## Cross-version LeadGen rollback

The pinned `43cbc885` wheel source-synced a disposable copy of the post-native-write graph with the baseline agent and skill sources. The test reset the copied admin credential through the baseline authentication service. The legacy owner replaced the native owner. An authenticated jvchat read returned the saved project description in `n.Interaction.6a4469a76bc547419b3ce6c8`. Browser Copy matched the graph, Suggestions arrived, and both the lead profile row and caller file were byte-for-byte identical to the pre-downgrade copy.

A separate browser write exposed two problems. The older serializer dropped the top-level receipt, and the older bundled stdio server wrote under `.files` while the app still read `files`. The file in the app's original root kept the previous description. Setting the two root environment variables on the old parent was insufficient to change the stdio server's root. See the [rollback runbook](../runbooks/native-harness-migration.md#leadgen-local-storage-rollback).

The new wheel duplicated the receipt inside the LeadGen payload during a signed-in jvchat write (`n.Interaction.f3e8a61e4fdf4ce6809bd7c5`). The graph and caller file contained the same public profile. The internal receipt stayed out of the file. After stopping the native writer, a fresh copy used the old wheel (`43cbc885`, MCP 1.30.0) with the restored legacy owner and the copied caller files at `.files`. A legacy browser write (`n.Interaction.bf0091ca5da74517ae657b82`) updated the graph and that same caller file. The old serializer removed the top-level field and preserved the identical nested receipt. Browser Copy matched the persisted response for both turns. The candidate wheel SHA-256 is `4de5eb966f5088f1ebc0dcfaa519952d6fb86d8f87b15fc0872a738455ac127c`.

Re-upgrading the aligned copy to the native owner returned the legacy-written description (`n.Interaction.06294dcfb4eb4ed5885b9928`). Browser Copy matched, and the profile row and caller file were byte-identical before and after the read. The recovery regression verifies a matching nested-only receipt, rejects conflicting copies, and rejects verification after the underlying value changes. This qualifies the stock local profile with shared storage and newly mirrored receipts. Preexisting top-level-only receipts, deployed storage, multiple workers and outstanding effects require separate reconciliation. See `jvagent/action/leadgen/store.py:109`, `jvagent/action/leadgen/native_capture.py:215` and `tests/harness/native/test_leadgen_status.py:247`.


## Native messenger cards and choices

An explicitly installed `render-ui` skill, enabled UiAction and named caller
permission prepared the existing messenger component payload in the official SDK
tool return. The completing SDK run published it with the normal reply and
stable response ID. The card and choices used the default-channel embedded
messenger and signed-in test fixture. The final plain-text summary was preserved.
See `jvagent/action/ui/ui_action.py` and
`jvagent/action/native_harness/native_harness_action.py:686`.

Two displayed choice buttons matched the saved delivery metadata
(`n.Interaction.bfc040ee98834b29ad60306a`). Clicking White Oak submitted its exact
configured value and created one follow-up in the same conversation
(`n.Interaction.871b20a61aa944a7980c3b4b`). A separate turn rendered the Cedar Desk
card and stored the Price field (`n.Interaction.d0f31fe08a9a4f849693fcd0`). Both
turns used GPT-4.1, the frozen messenger bundle and wheel SHA-256
`c6c36d4e40f76dbb42faaa9ae0fb4d2c1aebaf5eda4dfb3c0c25c394dd2a92b6`. Retained-reply tests verify
the completed native metadata projection and exclude it on other channels.
Invalid or policy-rejected cards are withheld. See
`jvagent/action/response/components.py`,
`tests/action/ui/test_native_presentation.py` and
`tests/harness/native/test_reply_replay.py`.

## LeadGen destination acknowledgements

The two-destination compatibility control previously returned `sync-complete`
after one connector acknowledged and the other was unavailable. The Action now
persists a caller-scoped intent before each write and an acknowledgement after
the connector confirms it. The aggregate digest and `on_sync` hook wait for
every configured destination. A retry can reach a previously unavailable
connector without resending to one that already acknowledged the same profile
and route. See `jvagent/action/leadgen/sync.py:124`,
`jvagent/action/leadgen/store.py:124` and `jvagent/action/leadgen/engine.py:232`.

The graph-backed integration test ran two bundled filesystem MCP subprocesses.
It verified partial delivery with one connector enabled, completion after a
gateway replacement registered the second connector, and exact caller-file
readback. The original file retained its bytes and modification time. Rebinding
the same connector names to a new local storage root required fresh receipts.
Timeout, cancellation and malformed-response regressions preserved the pending
intent and prevented a resend. The stock native file tool also refused to write
over a pending compatibility receipt. See
`tests/action/leadgen/test_sync_receipts.py:211` and
`tests/harness/native/test_leadgen_status.py:279`.

The qualified receipt covers MCP acknowledgement. The bundled filesystem scope
also verifies file bytes. Hosted destination delivery, operator resolution of
an unknown outcome and native cross-worker effect fencing remain release gates.


## Cold-browser conversation discovery

Signed-in jvchat clients can load paged session metadata for active web
conversations owned by the verified caller on the selected Native Harness agent.
The API applies the current `interact` entitlement and reads the caller's
agent-scoped memory. Selecting a session opens the existing authorized reply
subscription. jvchat preserves existing local previews and discards responses
that arrive after an account switch. See
`jvagent/core/endpoints/conversation.py:20`,
`jvchat/src/hooks/useConversations.ts:96` and
`jvagent/action/response/native_replay.py:9`.

A fresh Chromium context signed into the disposable reference Orchestrator
cutover clone without a local conversation index. It discovered the approved
migrated session, selected it in the sidebar, and restored both the approved
legacy reply and the retained native continuation. The anonymous index request
returned HTTP 401. The conversation and both original Interaction records
matched the source clone after readback, and the rehearsal issued no model
request. A separate cold browser restored a retained native card turn from the
signed reference fixture. Tests cover keyset paging, cross-agent and cross-user
exclusion, access denial, preservation of local previews and response
cancellation on account change. See `tests/core/test_conversation_discovery.py:56`
and `jvchat/src/hooks/useConversations.test.tsx:24`.

The qualification covers the loopback reference jvchat and the existing bounded
reply window. Hosted channels, older transcript pages and historical tool/cost
backfill remain open.


## First-request timeout recovery

An opted-in Native Harness Action can reserve the original turn's run cost
ceiling when its first SDK model request ends with an HTTP 408 before streaming.
The host checks the terminal SDK event sequence, the delivered failure notice,
and the Action, model, and channel policy. It applies the reserve through the
existing spend store before the next user turn can use the accepted input.
See `jvagent/harness/reconciliation.py:19` and
`jvagent/harness/recovery.py:339`.

Three fresh jvchat sessions on a disposable PostgreSQL graph received one
HTTP 408 apiece from a loopback OpenAI-compatible fixture. A new backend process
resumed each conversation on the next user message. Each continuation passed the
retained input to the fixture in one request, and browser Copy matched the
saved reply. The original unknown-use count and SDK records were unchanged, and
each predecessor recorded one applied reserve equal to its declared USD 2
run ceiling. A separate regression loses the spend acknowledgement after
writing it and verifies the retry completes the existing reserve without a
second debit. See `tests/harness/native/test_reconciliation.py:54`.

These controls qualify the local failure and restart path. The frozen W6
comparison retains its results. Provider-backed remeasurement and independent
review remain open.

## Historical import cost floor

The published-text import now checks the summed explicit USD amounts from the
retained model calls alongside the conversation ledger. A model cost recorded
in the receipt and its mirrors counts once. Conflicting values stop inspection.
The same validation runs before a prepared approval can resume. See
`jvagent/harness/history_import.py:136` and `:552`.

Three controls passed on JSON and a fresh PostgreSQL backend. A retained
USD 0.34 model call set the floor above the USD 0.20 conversation ledger, and a
USD 0.21 approval was rejected. The other controls excluded inconsistent cost
mirrors and preserved a previously prepared USD 0.21 approval for manual
reconciliation. These cover published text and explicit retained model costs.
Historical mutations and incomplete provider usage require separate approval.
See `tests/harness/native/test_history_import.py:594`.


## Historical LeadGen write reconciliation

The existing administrator import supports an opt-in reconciliation for one
completed stock LeadGen capture to its reviewed local caller destination.
It binds the original invocation, profile revision, destination and exact
file digest to the approval. The normal source, scope and spend checks still
apply. Historical provider observations must pair with their retained request,
usage and cost receipts. See
`jvagent/action/leadgen/history_migration.py:74` and
`jvagent/harness/history_import.py:170`.

A disposable copy of the original reference cutover graph inspected and applied
the retained capture with five model requests, 18,115 recorded tokens and a USD
0.024802 estimated baseline. An anonymous inspection returned HTTP 401.
Inspection without the opt-in and application after a same-size destination
change each returned HTTP 422. Restoring the exact file bytes permitted approval.
Repeating the approval returned the same receipt. A fresh signed-in jvchat browser
discovered the approved conversation and restored its reply. The next user
message continued the same session through the official SDK and a loopback
provider fixture. The fixture saw the original user/assistant text and the new
message in one model request. The original Interaction, profile row and caller
file retained their bytes throughout.

The qualification is scoped to the reviewed local capture declaration. Hosted
destinations, multiple historical captures, unresolved effects and unsupported
legacy provider receipts still require reconciliation.

## PostgreSQL foreground graph fencing

With fencing enabled, an admitted native turn checks and locks its ownership
row inside each `Conversation` or `Interaction` save transaction. The SDK
records the generation in its immutable run metadata. The walker reloads the
conversation after claiming ownership. It closes the
interaction and saves usage before releasing ownership. See
`jvagent/memory/native_fence.py:67`, `jvagent/harness/step_store.py:32` and
`jvagent/action/interact/interact_walker.py:679`.

A signed-in jvchat browser sent two turns to one fresh PostgreSQL conversation
through the OpenAI streaming protocol fixture. Both Copy actions matched the
stored replies. The SDK registered generations one and two and the database
recorded one request per run, two conversation requests and an empty claim
after each turn. The browser rehearsal also caught finalization writes outside
the owner's scope. The walker now persists close, usage and conversation
health while it owns the turn. A consolidated API turn continued the same
session through generation three, with one model request and a released claim.

PostgreSQL regressions cover a stale SDK task, immediate and deferred entity
saves, an independent backend connection and a killed worker. The replacement
process recovered generation two and observed the unresolved SDK tool intent.
Normal history recovery required reconciliation. See
`tests/harness/native/test_postgres_store.py:559` and `:698`.

This option retains the existing single-worker startup rule. Background
Actions, task maintenance, general graph mutations, external effects and
delivery still need cross-worker qualification. See
[the native migration runbook](../runbooks/native-harness-migration.md#postgresql-foreground-graph-fencing).

### Scheduled dispatch

The native TaskMonitor now holds the same claim while it refreshes the
conversation task, marks it active, invokes the SDK and saves the task outcome.
PostgreSQL tests exercised completion, provider failure and cancellation with
immediate and deferred saves and both skill catalog declarations. Each case
registered its generation, released the claim and avoided a duplicate model
invocation. The controls kept the original outcomes with fencing disabled.
See `jvagent/action/task_monitor/task_monitor.py:531`,
`jvagent/memory/task_store.py:1103` and
`tests/harness/native/test_postgres_store.py:357`.

The actual periodic tick acquires the claim before reloading the conversation,
rechecking its agent scope and applying task maintenance. On disposable
PostgreSQL, a competing claim prevented expiration, pruning and dispatch.
After release, one new generation covered expiration, pruning and dispatch
admission with immediate or deferred saves. Dry run reported the eligible task
without acquiring a claim, writing the queue, purging logs or initializing
Actions. See `jvagent/action/task_monitor/task_monitor.py:352` and `:416`,
`tests/action/task_monitor/test_dry_run_no_complete.py:59` and
`tests/harness/native/test_postgres_store.py:785`.

### Operator recovery and migration

Usage reserve, effect approval, history import and history rollback now share
the conversation ownership check. The administrator route resolves the active
Native Harness Action and reloads the target under the claim before applying
the existing digest and reconciliation rules. See
`jvagent/action/native_harness/endpoints.py:31` and `:70`.

A disposable PostgreSQL app returned HTTP 401 for anonymous history inspection
and HTTP 409 for approval while a second process held the conversation claim.
After release, authenticated approval and retry returned one receipt. Rollback
cleared the imported spend, retained its audit record and preserved the source
interaction. The database released generation four at the end. PostgreSQL
regressions also verified that a detached Action could not authorize recovery,
an identical usage reserve debited each SDK budget once, and effect approval
retained the original SDK steps and caller file without another write. See
`tests/harness/native/test_postgres_store.py:780`.

## Durable browser publication after process loss

ResponseBus saves the governed reply and its receipt together before
notifying the default-channel browser. Readback and continuation verify the
exact response digest, owned SDK registration and terminal event. They also
check the root run for unresolved tool effects. The browser receipt applies
when the channel has no delivery adapter.
See `jvagent/action/response/native_delivery.py:32`,
`jvagent/action/response/response_bus.py:605` and `jvagent/harness/recovery.py:265`.

In a fresh PostgreSQL rehearsal the API process exited after the reply commit
and before subscriber notification. The replacement process served the same
message ID over authenticated SSE. A signed-in jvchat browser with an empty
session index discovered the conversation and copied the stored reply. Readback
made zero model requests. The next explicit user turn continued the same
conversation through one loopback model request that carried the original
user message and reply. The original Interaction retained every stored byte,
including `pending_delivery`, and the replacement released generation two.
The model endpoint was a local protocol fixture.

Regression tests cover immediate and deferred graph saves, a failed publication
write, a changed response, an unsettled SDK effect and a configured adapter.
See `tests/harness/native/test_reply_replay.py:116`.

## Native Meta WhatsApp reply acknowledgements

Checkpointed external replies fail before publication when the adapter is
missing. The Meta WhatsApp adapter requires a distinct provider ID for each
native text chunk. The bus saves the complete receipt with the governed reply.
See `jvagent/action/response/response_bus.py:532`,
`jvagent/action/whatsapp/whatsapp_adapter.py:329` and
`jvagent/action/response/native_delivery.py:103`.

In a PostgreSQL rehearsal, a signed webhook triggered two accepted chunks. The
first worker stopped after the graph save and before finalization. A replacement
worker processed the next signed webhook in the same conversation with one new
model request and two new outbound chunks. The original row stayed byte-for-byte
identical and retained its pending-delivery status. The transport audit showed
one send per original chunk.

In a second rehearsal the loopback gateway omitted the second provider ID. The
incomplete turn retained its pending status and had no completion receipt. After
another worker restart, the next signed webhook sent only the recovery notice
and made zero model requests. Both rehearsals used synthetic sender identities,
a loopback jvconnect gateway and a loopback model fixture. Hosted provider
delivery evidence remains open. See
`tests/harness/native/test_whatsapp_egress.py:156`.
