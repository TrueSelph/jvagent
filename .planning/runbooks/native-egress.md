# Native response policy

SDK-owned replies use their declared interaction response rules. They do not
implicitly inherit the old framework's identity/tool-name and style scrubs.
The central selector is shared by ReplyAction's direct path and ResponseBus,
including streaming. Sources: `jvagent/action/response/policy.py:48`,
`jvagent/action/reply/reply_action.py:38`,
`jvagent/action/response/response_bus.py:20`.

Native ownership requires one persisted registration for the current run, a
registration identity, an agent binding, matching SDK conversation/session and
matching host interaction, conversation, user and session metadata. A bare
`native_run` marker or request/message metadata does not select this policy.
Missing, duplicate or foreign registration bindings retain the transitional
legacy policy. Source: `jvagent/action/response/policy.py:8`.

An explicit interaction scrub rule still applies through the existing egress
gate. Malformed native policy containers refuse publication. Authenticated tool
access, host context, budgets, research output contracts and delivery
acknowledgements retain their own enforcement boundaries; this selector only
chooses response rules. Broader Action/skill prompt/guard parameter projection
into native execution still needs qualification. Do not infer that every legacy
parameter contract has migrated from the tested explicit scrub case.

The legacy fallback and ownership distinction are temporary compatibility code.
Remove them after retained-state migration and old execution removal, leaving
one SDK-owned execution path and declared JV response policy. Existing historical
responses are not rewritten. See the [browser qualification](../plans/2026-11-06-native-controls.md)
for the original failed deflection, the corrected reply and preserved records.

## Browser recovery after process loss

For a native final reply on the default channel without a channel adapter,
ResponseBus stores a SHA-256 of the governed reply with the exact response text
and emitted flag before notifying subscribers. The receipt requires the
pending SDK output, a stable message ID and the matching interaction, caller
and session. See `jvagent/action/response/native_delivery.py:32` and
`jvagent/action/response/response_bus.py:605`.

If the worker exits before finalization, the authorized subscription can serve
the stored reply using that ID. The next admitted turn can continue from its
settled SDK checkpoint. A changed response, incomplete SDK run or unresolved
tool effect still requires reconciliation. The original run retains its
recorded status. External channel adapters retain their own acknowledgement
and recovery rules. See `jvagent/action/response/native_replay.py:81`,
`jvagent/harness/recovery.py:268` and
[the process-replacement rehearsal](../reviews/2026-12-10-pr260-harness-integration.md#durable-browser-publication-after-process-loss).

## External channel acknowledgements

A checkpointed external reply requires an available adapter and transport
acknowledgement before ResponseBus stores the response or queues it for
subscribers. Web replies can use their session queues directly. See
`jvagent/action/reply/reply_action.py:360` and
`jvagent/action/response/response_bus.py:532`.

For native Meta WhatsApp text, each chunk needs a distinct provider message
ID. The adapter uses the configured chunk size up to Meta's text limit and
preserves every character. After all acknowledgements arrive, the graph save
records the chunk size, ordered provider IDs and governed response digest.
Provider IDs stay in the interaction receipt. A replacement worker can continue
from the completed SDK checkpoint after verifying the receipt. An incomplete
batch remains pending for reconciliation. Recipient delivery and read status
require separate provider evidence. See
`jvagent/action/whatsapp/whatsapp_adapter.py:329`,
`jvagent/action/response/native_delivery.py:103`,
`jvagent/harness/recovery.py:268` and
[the signed-webhook rehearsals](../reviews/2026-12-10-pr260-harness-integration.md#native-meta-whatsapp-reply-acknowledgements).
