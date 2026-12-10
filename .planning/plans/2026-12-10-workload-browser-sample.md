# Reference workload browser measurements

The [turn records](2026-12-10-workload-browser-sample.json) cover eight of the twenty scenarios in the [frozen manifest](../fixtures/harness-workload-v1.yaml), with three replicates on each implementation. All 48 browser copies matched the persisted response. Twelve scenarios still need fixtures and measurements. Independent quality review and release comparison remain open.

| Observed on all 24 turns per implementation | Base wheel | Native wheel |
| --- | ---: | ---: |
| Mechanical checks passed / failed / pending | 9 / 3 / 12 | 12 / 0 / 12 |
| Browser p95 in seconds, nearest rank | 7.245 | 4.020 |
| Median tokens per turn | 4,291 | 466.5 |
| Total reported tokens | 153,690 | 14,274 |
| Recorded model calls | 59 | 30 |
| Estimated model cost, USD | 0.239838 | 0.032256 |
| Invocations of PageIndex search | 20 | 6 |

The base wheel returned an extra period on each exact READY case. The table includes these failures. Both implementations reported GPT-4.1 and used OpenAI Chat Completions. The base ledger recorded the model alias and the native ledger recorded snapshot gpt-4.1-2025-04-14. Exact resolved model parity still needs provider evidence. All 24 base turns lack an unknown-cost event count. The native ledger recorded zero unknown-cost events.

## Rehearsal and measurement

- Separate installed [base and native wheels](2026-12-10-reference-harness-cutover.md#installed-wheel-upgrade) served four disposable PostgreSQL graphs, one per implementation and scenario group. The same jvchat build, admin role, skill body, temperature 0 and output ceiling of 8,192 applied within each group. The JSON records the frontend entry asset digest.
- The first conversation rehearsal used warm servers for restart-recall and was excluded in full. Its 36 turns consumed an additional 67,882 base and 7,472 native tokens, with USD 0.140012 and 0.016642 in respective estimated costs. Seed document intake and direct search also ran separately. The comparison covers measured turns only.
- Each group used a new browser context and conversation per implementation and replicate. The order was base/native, native/base, base/native. In the measured conversation cohort, each backend process stopped and a new process became ready immediately before restart-recall. All six restarts retained the original conversation. Session hashes in the turn records link each recall to its seed.
- An authenticated admin ingested the same two generated Markdown documents on each retrieval app. Both legacy intake receipts reported zero chunks. Authenticated direct search read the stored documents on both implementations. The six native retrieval turns recorded six completed search effects. Legacy activation receipts recorded twenty search invocations.
- Browser duration runs from submit keydown to the first observed DOM state matching the final assistant message and its visible metadata. The jvchat Copy action supplied the exact response text. Each observation was joined to the persisted Interaction ID and original prompt. See the correlation and review contract in `scripts/report_harness_workload.py:200`.

## Reproduction and review

Create each fixture with `scripts/setup_conversation_workload.py`, supplying a fresh directory, implementation, group, private key file and disposable PostgreSQL DSN file. Use `--match-chat-transport` for conversation. Retrieval selects Chat Completions by default and creates two files under `seed-documents/`. Ingest both through the app's authenticated PageIndex endpoint before opening the chat. See `scripts/setup_conversation_workload.py:16`.

Run `scripts/report_harness_workload.py` with the manifest, both graph exports and UI observations. An independent reviewer can supply a JSON file with `--review`. Include `reviewer`, `protocol_evidence`, a `transports` object keyed by implementation, and a `verdicts` array. Each verdict binds a boolean success to the implementation, case ID, replicate, Interaction ID and SHA-256 of the persisted response. The reporter requires both implementations' complete adjudications for an optimization comparison and matches successful pairs before comparing latency and tokens. See `scripts/report_harness_workload.py:56`.

Distributed host checks also passed against disposable Redis and PostgreSQL. These cover lease renewal, cancellation on ownership loss and single-use nonces across processes. Native distributed execution remains guarded while effect fencing and recovery are open. See `tests/memory/test_redis_lock_multiprocess.py:89`, `tests/action/orchestrator/test_host_context_distributed.py:81` and `jvagent/core/execution_owner.py:106`.
