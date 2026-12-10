# Harness deployment by execution owner

## NativeHarnessAction

The Pydantic AI Harness deployment currently requires one declared worker. Startup and execution check native ownership. A configured Redis or DynamoDB conversation lock, a requirement for distributed locking, or a multi-worker declaration refuses native admission. Cross-worker effect fencing and crash recovery remain open. See `jvagent/core/execution_owner.py:115`, `jvagent/action/native_harness/native_harness_action.py:215` and the [shared-host qualification](../.planning/plans/2026-11-05-shared-host-results.md).

The reference rollback restored a stopped pre-cutover snapshot with the original artifact, configuration and graph. Post-cutover writes still require reconciliation. See the [reference cutover and rollback](../.planning/plans/2026-12-10-reference-harness-cutover.md).

## Transitional HarnessRuntime (HP-12)

Contract version: `jvagent.harness.contracts.CONTRACT_VERSION` (`1.0.0`).

Native identity, snapshot, provider, and event-envelope versions share that tag.
See `jvagent.harness.release.release_record()`.

### Guarantees

Process-local caches, buses, and in-process leases are **not** distributed
guarantees. JSON and SQLite remain single-writer. Active-active requires a
shared `HarnessStore` (tests) or Redis/Dynamo session leases (HP-07).

Same-session policy is **lease** (`SAME_SESSION_POLICY`). A second worker that
does not hold the lease is refused (`SessionBusy`). Drain stops admissions and
keeps outbox replay.

Lease backends: in-process (default), `FileLeaseBackend` (JSON + `os.replace`),
optional Redis `SET NX EX` and Dynamo `put_item` adapters. Missing Redis/Dynamo
clients raise; they do not silently fall back.

Durable store dump: `jvagent.harness.persist.dump_store` / `load_store` writes
identities, snapshots, journals, ledger, outbox, traces, skills, and leases to
JSON. Callables (host runners, compensators) are not restored.

Retention: `HarnessRuntime.prune_retention()` clips outbox and traces to
`MAX_EVENTS_PER_SESSION` / `max_trace_spans`. Journal and event reads paginate
(`journal_entries`, `replay_from(..., limit=)`).

### Matrix

Cells are `guaranteed` / `degraded` / `unsupported`. Never blank.

| Backend | local | single-worker | active-active |
|---|---|---|---|
| json | guaranteed | guaranteed | unsupported |
| sqlite | guaranteed | guaranteed | unsupported |
| mongodb | guaranteed | guaranteed | degraded |
| dynamodb | guaranteed | guaranteed | guaranteed |
| postgres | guaranteed | guaranteed | degraded |

`degraded` means identity upsert and outbox work in-process / via the harness
store, but cluster leases are not the Dynamo/Redis backends unless configured.

### Migration from v1 process-local assumptions

- Tool/skill caches are keyed by `snapshot_id` + NativeCaller, not `agent_id` alone.
- ResponseBus remains fan-out; durable order lives on the outbox (`HarnessStore.outbox`).
- `register_host_skill_provider` is a shim. Hosts should put session tools/skills on the runtime and serve them through `HostCapabilityProvider`.
- Embed `_interact_tasks` is still a cancel handle. Turn truth is the TurnRun journal.

### Rollback

Revert to process-local caches/bus; disable drain and shared store. See
`release_record()["rollback"]`.
