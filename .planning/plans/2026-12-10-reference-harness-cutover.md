# Reference Orchestrator cutover and rollback rehearsal

The December 10 rehearsal used a disposable copy of the two-agent reference app, an authenticated local jvchat client, a JSON graph, and real OpenAI requests. The Orchestrator agent kept its graph identity while its owner changed to the official Pydantic AI/Harness profile. The LeadGen agent retained its legacy owner.

## Reproduce the candidate

Build a local image with the dependencies of both selected document skills. Record the resulting image ID for the deployment. The base image digests and dependency installations are declared in `examples/native_docx/Dockerfile:2` and `examples/native_pdf/Dockerfile:2`.

```sh
docker build -t jvagent-docx-local examples/native_docx
docker build --build-arg BASE_IMAGE=jvagent-docx-local -t jvagent-reference-scripts examples/native_pdf
image=$(docker image inspect --format '{{.Id}}' jvagent-reference-scripts)
jvagent examples/jvagent_app harness-migrate --agent jvagent/orchestrator_agent \
  --pageindex-model openai:gpt-4.1-mini --operator-managed-skills \
  --retire-unused-model-service jvagent/openai_lm \
  --retire-unused-model-service jvagent/ollama_lm \
  --script-image "$image" --output /tmp/orchestrator-candidate.yaml
```

Review the candidate and follow the [operator migration procedure](../runbooks/native-harness-migration.md) on a quiesced copy. The example source remains available as the migration input. Its compiled candidate declares ten skills and GPT-4.1 chat with an 8,192-token output ceiling. PageIndex tree ranking, ingestion and callbacks declare GPT-4.1 Mini, temperature 0.2, 4,096 output tokens and a 60-second request timeout. Each administrative operation still needs its own admission. Parent limits apply to child requests. See `jvagent/cli/harness_migrate.py:537`, `jvagent/harness/model_settings.py:50` and `tests/cli/test_harness_migrate.py:1540`.

The script opt-in selects a digest-pinned SDK Docker workspace with networking disabled, a 512 MiB container memory cap, one CPU, 128 processes, a 60-second per-process CPU limit and a 90-second command timeout. The 64,000-byte legacy return allowance becomes a conservative 16,000 SDK characters, accounting for four-byte UTF-8. The host still needs a bounded per-user file store that the Docker daemon can mount. An HFS volume mounted beneath a temporary directory passed the host quota check but failed Docker Desktop bind mounting. A 48 MiB volume mounted under `/Volumes` passed the real container test. See `jvagent/harness/script_sandbox.py:35`, `jvagent/cli/harness_migrate.py:635` and `tests/harness/native/test_script_sandbox.py:370`.

## Observed results

| Exercise | Persisted observation |
| --- | --- |
| Legacy baseline | Initial Nano call returned provider HTTP 404. After selecting Mini, one arithmetic control gave 2631 for 2021 + 606. The independent marker control returned MANGO-RIVER. Original marker Interaction `n.Interaction.bc2471346bfd4164b4b3d5cc`. |
| Fresh native chat | CEDAR-TRAIL rendered and survived browser reload. Interaction `n.Interaction.d901de153b1243559bd80625`, delivered, one request and 1,346 tokens. |
| Retained conversation | Without a matching historical import, the operator inspection refused the marker turn. After qualifying its single successful attempt and billed call, the administrator imported the published text with 4,515 tokens, one request and USD 0.002 estimated against USD 0.0018252 recorded by LiteLLM. A fresh browser was given only the local conversation index entry. It read the original reply from the server and answered a follow-up using RIVER in reverse. Interaction `n.Interaction.978e8afe351744d087a53bc6`, delivered, one request and 1,391 tokens. Reload restored the answer. |
| Rollback | A separate instance restored the stopped pre-cutover graph and legacy agent YAML. All three original Interaction records stayed byte-identical. An authenticated browser received ASPEN-LAKE from the restored agent and recovered it after reload. Interaction `n.Interaction.d89c04fb5d9e45ab8169bd23`. This exercise restores the baseline snapshot. It does not transfer post-cutover writes back to the legacy graph. |
| Script permission | With no named shell grant, the native host refused the write (`n.Interaction.f2f2d260390c4b6a903a995f`). With a named grant limited to the authenticated rehearsal user, the SDK ran the triage script and returned 60-Outage, reporting its CPU limit and the highest-ranked item. Interaction `n.Interaction.bd2626e55f824f20a5877c67`, delivered, three requests and 5,322 tokens. |
| PageIndex model service | With temporary operator admission for Markdown ingestion, the admin upload created two chunks. Tree search retrieved LARK-738 from the document. The service recorded one call each for ingestion (137 tokens, `n.Interaction.3de2ba1cf34343818825615b`) and retrieval (248 tokens, `n.Interaction.86f54f9c76dd47a5884aa42f`). |

The history importer recognizes one successful LiteLLM transport attempt followed by one complete same-provider usage and cost receipt. The import counts the pair once, enforces the recorded cost floor, checks the existing effect and delivery rules and requires operator approval. Retries, incomplete receipts and unqualified effects still require reconciliation. See `jvagent/harness/history_import.py:70` and `tests/harness/native/test_history_import.py`.

## Installed-wheel upgrade

Independent Python 3.11 environments installed wheels built from the PR base `43cbc885` and the staged native implementation. Each environment passed dependency checking after installing the applicable Action manifest dependencies. Both wheels reported version `0.1.8rc20`. Their SHA-256 digests were `391d7609cef2afb96f3d27d1eed5b94fd8139ea083f99780615aa0fc595be136` (base) and `f93f2a516a414e7f0f09357130748853f1b189f19e0f684968519ee20cbf7377` (native). Neither artifact was published.

1. The base wheel and its pinned jvspatial 0.1.1 created a fresh graph. With the retired Nano model replaced by Mini, the first legacy turn introduced the agent and returned HERON-BAY. Its two model calls consumed 4,307 tokens. The server stopped before the graph, configuration and skill tree were copied.
2. The native wheel correctly rejected seven selected skill declarations in the original template. On the working copy only, the operator staged this PR's reviewed reference agent directory, including renamed skills, the reviewed interview hook and removal of the regression-only smoke skill from selection. This step applies to the stock example. An operator with customized assets must review their changes individually. The resulting migration selected ten skills with zero blockers.
3. The native wheel and jvspatial 0.2.4 applied the configuration to that graph. The initial operator import rejected the recorded IntroInteractAction. The repair admits that parameter-only Action on the first retained turn of a marked new-user conversation. The import retained only the published user and assistant text. The administrator approved two calls, 4,307 tokens and USD 0.01 against USD 0.001764 estimated by the old artifact. Via the authenticated browser and its seeded session index, the native agent recalled BAY and returned YAB (`n.Interaction.d9716e4112604927b25b6d49`, 1,399 tokens). Reload restored the reply.
4. In a separate instance the base wheel reopened the saved graph with its original configuration and assets. It delivered MAPLE-COVE (`n.Interaction.8b6b8b0cbf8540fa8f80bbf1`) and restored the reply on browser reload. The original HERON-BAY Interaction was preserved.

The legacy LiteLLM and native harness extras require different OpenAI SDK majors. The remaining legacy LeadGen agent needs its own compatible deployment until migrated. The native app reported the missing LiteLLM dependency at bootstrap. This mixed reference app has qualified Orchestrator turns only. See `pyproject.toml:152` and `jvagent/core/dependency_installer.py:201`.

## Outstanding release evidence

The second reference agent has two extended LeadGen skills with post-capture hooks and a writable, user-bound MCP destination. Its independent suggestions model caller now has [provider-backed native qualification](../reviews/2026-12-10-pr260-harness-integration.md#native-suggestions-on-the-reference-storefront-profile). The [full LeadGen rehearsal](../reviews/2026-12-10-pr260-harness-integration.md#full-stock-leadgen-configuration) later passed the stock configuration and local state cutover, including a same-wheel rollback after a committed write. The remaining multi-worker recovery, live channel and OAuth tenant, complete provider workload comparison, and legacy removal gates are tracked in the [qualification matrix](2026-11-04-harness-qualification-matrix.md) and [PR integration review](../reviews/2026-12-10-pr260-harness-integration.md). The rehearsal used local single-worker deployments, fixture identities and a pre-cutover snapshot. Cold client session discovery and historical write reconciliation remain open. The [cross-version control](../reviews/2026-12-10-pr260-harness-integration.md#cross-version-leadgen-rollback) passed readback and exposed receipt loss and a stale file after a new write on the downgraded graph.
