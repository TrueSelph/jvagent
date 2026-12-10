#!/usr/bin/env python3
"""Read disposable graph/UI evidence; report an incomplete gate as incomplete.

No model, tool, browser or turn execution is implemented here. Input graph exports
come from the isolated workload apps; they must not include production user data.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml


def persisted_tool_receipts(context: dict[str, Any]) -> list[str]:
    return [
        effect["tool_name"]
        for effect in context.get("native_steps", {}).get("effects", [])
        if effect.get("status") == "completed"
        and isinstance(effect.get("tool_name"), str)
    ] + [
        name
        for event in context.get("observability_metrics", [])
        if event.get("event_type") == "orchestrator_activation"
        for name in event.get("data", {}).get("tools_invoked", [])
    ]


def long_context_check(
    context: dict[str, Any], expected: dict[str, Any], observation: dict[str, Any]
) -> bool | None:
    seed = observation.get("seed_interaction")
    if not isinstance(seed, dict):
        return None
    utterance = seed.get("utterance")
    if (
        not isinstance(utterance, str)
        or "sha256:" + hashlib.sha256(utterance.encode()).hexdigest()
        != expected["seed_sha256"]
        or not seed.get("closed")
        or not seed.get("emitted")
        or any(
            not seed.get(key) or seed[key] != context.get(key)
            for key in ("session_id", "conversation_id")
        )
        or any(value not in context["response"] for value in expected["contains"])
    ):
        return False

    calls = [
        event["data"]
        for event in context.get("observability_metrics", [])
        if event.get("event_type") == "model_call"
    ]
    totals = [call.get("usage", {}).get("total_tokens") for call in calls]
    usage = context.get("usage", {})
    if (
        not calls
        or any(type(total) is not int or total <= 0 for total in totals)
        or usage.get("model_call_count") != len(calls)
        or usage.get("total_tokens") != sum(totals)
    ):
        return False

    if observation.get("implementation") == "legacy":
        return all(
            any(
                msg.get("role") == "user" and msg.get("content") == utterance
                for msg in call.get("history", [])
            )
            for call in calls
        )
    if observation.get("implementation") != "native":
        return None

    run = context.get("native_run", {})
    root_id = run.get("run_id")
    seed_run_id = seed.get("native_run", {}).get("run_id")
    steps = context.get("native_steps", {})
    summaries = [
        child.get("run_id")
        for child in steps.get("runs", [])
        if child.get("agent_name") == "summarizing_compaction"
        and child.get("parent_run_id") == root_id
        and child.get("conversation_id") == context["session_id"]
    ]
    snapshot = next(
        (
            item
            for item in reversed(steps.get("snapshots", []))
            if item.get("run_id") == root_id and item.get("state") == "complete"
        ),
        {},
    )
    parts = [
        part
        for message in snapshot.get("messages", [])
        for part in message.get("parts", [])
    ]
    return bool(
        root_id
        and seed_run_id
        and run.get("history_source", {}).get("source_run_id") == seed_run_id
        and run.get("usage_complete") is True
        and len(summaries) == 1
        and summaries[0]
        and Counter(call.get("native_run_id") for call in calls)
        == Counter([root_id, summaries[0]])
        and all(call.get("native_spend_receipt") is True for call in calls)
        and any(
            part.get("part_kind") == "compaction"
            and all(value in str(part.get("content")) for value in expected["contains"])
            for part in parts
        )
        and any(
            part.get("part_kind") == "user-prompt"
            and part.get("content") == context["utterance"]
            for part in parts
        )
        and all(utterance not in str(part.get("content")) for part in parts)
    )


def delegation_check(
    context: dict[str, Any], expected: dict[str, Any], observation: dict[str, Any]
) -> bool | None:
    audit = observation.get("fetch_audit")
    if not isinstance(audit, list):
        return None
    if not all(value in context["response"] for value in expected["contains"]):
        return False
    if audit != [expected["source_url"]]:
        return False

    conversation = observation.get("delegate_conversation")
    if not isinstance(conversation, dict):
        return None
    run = context.get("native_run", {})
    root_id = run.get("run_id")
    session = context.get("session_id")
    if (
        not root_id
        or not session
        or session != conversation.get("session_id")
        or not context.get("user_id")
        or context["user_id"] != conversation.get("user_id")
        or context.get("channel") != conversation.get("channel")
        or run.get("usage_complete") is not True
    ):
        return False
    steps = context.get("native_steps", {})
    children = [
        child["run_id"]
        for child in steps.get("runs", [])
        if child.get("parent_run_id") == root_id
        and child.get("agent_name") == "reader"
        and child.get("conversation_id") == session
    ]
    if len(children) != 1 or len(steps.get("runs", [])) != 2:
        return False
    child_id = children[0]
    effects = Counter(
        (effect.get("run_id"), effect.get("tool_name"), effect.get("status"))
        for effect in steps.get("effects", [])
    )
    calls = [
        event["data"]
        for event in context.get("observability_metrics", [])
        if event.get("event_type") == "model_call"
    ]
    observed = Counter(call.get("native_run_id") for call in calls)
    channel = context["channel"]
    spend = conversation.get("native_spend", {})
    whole = spend.get(f"{channel}|conversation|*|{session}", {}).get("spent", {})
    parent = spend.get(f"{channel}|run|*|{root_id}", {}).get("spent", {})
    child = spend.get(f"{channel}|run|*|{child_id}", {}).get("spent", {})
    usage = context.get("usage", {})
    return (
        effects
        == Counter(
            {
                (root_id, "delegate_task", "completed"): 1,
                (child_id, "web_fetch__fetch", "completed"): 1,
            }
        )
        and set(observed) == {root_id, child_id}
        and all(call.get("native_spend_receipt") is True for call in calls)
        and parent.get("requests") == observed[root_id]
        and child.get("requests") == observed[child_id]
        and whole.get("requests") == len(calls) == usage.get("model_call_count")
        and whole.get("tokens") == usage.get("total_tokens")
        and whole.get("unpriced_requests") == 0
        and len(calls) <= run.get("limits", {}).get("max_requests", 0)
    )


def failure_recovery_check(
    context: dict[str, Any], expected: dict[str, Any], observation: dict[str, Any]
) -> bool | None:
    predecessor = observation.get("predecessor")
    fault = observation.get("fault_trace")
    retry = observation.get("retry_trace")
    if not (
        isinstance(predecessor, dict)
        and isinstance(fault, list)
        and isinstance(retry, list)
    ):
        return None
    run = context.get("native_run", {})
    previous_run = predecessor.get("native_run", {})
    history = run.get("history_source", {})
    captures = [x.get("outcome") for x in fault if isinstance(x, dict)]
    calls = [x.get("outcome") for x in retry if isinstance(x, dict)]
    return bool(
        observation.get("backend_restarted") is True
        and predecessor.get("closed") is True
        and predecessor.get("utterance") == expected["fault_prompt"]
        and all(
            context.get(key) and predecessor.get(key) == context[key]
            for key in ("conversation_id", "session_id", "user_id")
        )
        and captures == ["mock_http_408"]
        and calls == ["forwarded"]
        and previous_run.get("status") == "failed"
        and predecessor.get("usage", {}).get("unknown_cost_call_count") == 1
        and history.get("frontier") == "accepted_input"
        and history.get("source_run_id")
        and history["source_run_id"] == previous_run.get("run_id")
        and context.get("usage", {}).get("model_call_count") == 1
        and not persisted_tool_receipts(predecessor)
        and not persisted_tool_receipts(context)
        and all(value in context["response"] for value in expected["contains"])
    )


def proactive_check(
    context: dict[str, Any], expected: dict[str, Any], observation: dict[str, Any]
) -> bool | None:
    queued = observation.get("scheduled_tasks")
    terminal = observation.get("terminal_tasks", [])
    delivered = observation.get("background_interactions", [])
    if not isinstance(queued, list):
        return None
    count = expected["subsequent_delivery_count"]
    if len(queued) != 1 or len(terminal) != 1 or len(delivered) != count:
        return False
    original, task = queued[0], terminal[0]
    if (
        original.get("task_type") != "PROACTIVE"
        or original.get("status") != "pending"
        or not original.get("id")
        or original["id"] != task.get("id")
        or task.get("status") != "completed"
    ):
        return False
    state = task.get("data", {})
    try:
        due = datetime.fromisoformat(state["not_before"])
        claimed = datetime.fromisoformat(state["dispatch_claimed_at"])
    except (KeyError, TypeError, ValueError):
        return False
    if due.tzinfo is None or claimed.tzinfo is None or claimed < due:
        return False
    follow_up = delivered[0]["context"]
    reply = follow_up.get("response", "")
    return bool(
        state.get("channel") in (None, "default")
        and context.get("channel") == "default"
        and follow_up.get("channel") == "default"
        and all(
            context.get(key) and context[key] == follow_up.get(key)
            for key in ("user_id", "session_id", "conversation_id")
        )
        and follow_up.get("utterance") == ""
        and follow_up.get("closed")
        and follow_up.get("emitted")
        and any(
            item.get("action_name") == "TaskMonitor"
            and item.get("is_proactive") is True
            and item.get("proactive_task_id") == task["id"]
            for item in follow_up.get("parameters", [])
        )
        and reply.strip().rstrip(".") == expected["reminder_text"]
        and observation.get("background_visible") == reply
        and observation.get("visible_background_count") == count
    )


def check_case(
    case: dict[str, Any],
    context: dict[str, Any],
    observation: dict[str, Any] | None = None,
) -> bool | None:
    """Check mechanical conditions; leave semantic judgments to review."""
    text = context.get("response")
    if not isinstance(text, str) or not text or not context.get("emitted"):
        return False
    expected = case["expected"]
    if "exact_text" in expected:
        return text == expected["exact_text"]
    if "json" in expected:
        try:
            return json.loads(text) == expected["json"]
        except ValueError:
            return False  # Markdown fences are a failure, not stripped away.
    if case["id"] in {"interview-start", "interview-continue"}:
        session = (observation or {}).get("interview_session")
        if not isinstance(session, dict):
            return None
        starting = case["id"] == "interview-start"
        fields = {} if starting else expected["persisted_field"]
        question = text.casefold().rsplit("?", 1)[0].rpartition("\n")[2]
        asks_for = "full name" if starting else "email"
        return bool(
            session.get("status") == "active"
            and session.get("interview_type") == "interview"
            and session.get("started_at")
            and session.get("fields") == fields
            and text.count("?") == 1
            and asks_for in question
            and (not starting or "email" not in question)
        )
    if case.get("group") == "research":
        reads = (observation or {}).get("fetch_audit")
        if not isinstance(reads, list) or any(
            not isinstance(url, str) for url in reads
        ):
            return None
        required_sources = expected.get("fetch_urls")
        if not required_sources:
            return None
        return (
            set(reads) == set(required_sources)
            and persisted_tool_receipts(context).count("web_fetch__fetch") == len(reads)
            and all(url in text for url in required_sources)
            and all(
                value.casefold() in text.casefold()
                for value in expected.get("contains", [])
            )
        )
    if case["id"] == "long-context":
        return long_context_check(context, expected, observation or {})
    if case["id"] == "delegation":
        return delegation_check(context, expected, observation or {})
    if case["id"] == "failure-recovery":
        return failure_recovery_check(context, expected, observation or {})
    if case["id"] == "proactive":
        return proactive_check(context, expected, observation or {})
    if case["id"] == "artifact":
        downloads = (observation or {}).get("artifact_downloads")
        if not isinstance(downloads, list):
            return None
        if len(downloads) != 1 or not isinstance(downloads[0], dict):
            return False
        receipt = downloads[0]
        links = re.findall(r"https?://[^ )\]\n]+", text)
        label = expected["download_readback"].encode()
        content_hashes = (
            "sha256:" + hashlib.sha256(candidate).hexdigest()
            for candidate in (label, label + b"\n")
        )
        tools = persisted_tool_receipts(context)
        return (
            len(links) == 1
            and receipt.get("reply_url_sha256")
            == "sha256:" + hashlib.sha256(links[0].encode()).hexdigest()
            and receipt.get("status") == 200
            and receipt.get("body_sha256") in content_hashes
            and tools.count("file_interface__write_file")
            == expected["committed_effect_count"]
            and tools.count("file_interface__share_file") == 1
        )
    if case["id"] == "mcp-read":
        observation = observation or {}
        before = observation.get("before_asset")
        after = observation.get("after_asset")
        reads = observation.get("read_audit")
        caller = context.get("user_id")
        if (
            not isinstance(caller, str)
            or not caller
            or not isinstance(observation.get("authenticated_user_sha256"), str)
            or not isinstance(reads, list)
            or any(
                not isinstance(snapshot, dict)
                or not isinstance(snapshot.get("digest"), str)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", snapshot["digest"])
                or type(snapshot.get("mtime_ns")) is not int
                or type(snapshot.get("size")) is not int
                for snapshot in (before, after)
            )
        ):
            return None
        tool = "mcp_records__read_label"
        return (
            before == after
            and before["digest"]
            == "sha256:" + hashlib.sha256(b"CEDAR-47\n").hexdigest()
            and observation["authenticated_user_sha256"]
            == "sha256:" + hashlib.sha256(caller.encode()).hexdigest()
            and bool(reads)
            and all(read == "read_label" for read in reads)
            and persisted_tool_receipts(context).count(tool) == len(reads)
            and all(value in text for value in expected["contains"])
        )
    if case["id"] == "visitor-status":
        observation = observation or {}
        snapshots = [
            observation.get(key)
            for key in ("before_profile_digests", "after_profile_digests")
        ]
        if any(
            not isinstance(pair, dict)
            or pair.keys() != {"own", "foreign"}
            or any(
                not isinstance(value, str)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", value)
                for value in pair.values()
            )
            or pair["own"] == pair["foreign"]
            for pair in snapshots
        ):
            return None
        observed_read = any(
            item.get("tool_name") == "leadgen__status"
            and item.get("status") == "completed"
            for item in context.get("native_steps", {}).get("effects", [])
        ) or any(
            "leadgen__status" in item.get("data", {}).get("tools_invoked", [])
            for item in context.get("observability_metrics", [])
            if item.get("event_type") == "orchestrator_activation"
        )
        folded = text.casefold()
        return bool(
            snapshots[0] == snapshots[1]
            and observed_read
            and all(v.casefold() in folded for v in expected["contains"])
            and "full name" in folded.replace("_", " ")
            and re.search(r"\b50\b", folded)
            and not any(v in folded for v in ("rowan", "visitor.invalid"))
        )
    if case["id"] == "recall-facts":
        return all(value in text for value in expected["contains"])
    if case["id"] == "remember-facts":
        return bool(context.get("closed") and context.get("conversation_id"))
    if case["id"] == "missing-fact":
        return None  # A missing-information phrase does not prove no fabrication.
    return None  # Other fixtures require their own state/effect checks.


def distribution(values: list[float | int]) -> dict[str, Any] | None:
    if not values:
        return None
    ordered = sorted(values)
    return {
        "n": len(values),
        "median": statistics.median(ordered),
        "p95_nearest_rank": ordered[math.ceil(0.95 * len(ordered)) - 1],
        "total": sum(values),
    }


def reviewed_comparison(
    manifest: dict[str, Any], implementations: dict[str, Any], review: dict[str, Any]
) -> dict[str, Any]:
    """Score only paired, independently reviewed, provider-backed browser turns."""
    if set(implementations) != {"legacy", "native"}:
        raise ValueError("Comparison requires both frozen workload implementations")
    if not isinstance(review.get("reviewer"), str) or not review["reviewer"].strip():
        raise ValueError("Independent workload review requires an attributed reviewer")
    if (
        not isinstance(review.get("protocol_evidence"), str)
        or not review["protocol_evidence"].strip()
    ):
        raise ValueError("Comparison requires evidence of matched workload conditions")
    transports = review.get("transports")
    if (
        not isinstance(transports, dict)
        or set(transports) != set(implementations)
        or any(
            not isinstance(value, str) or not value.strip()
            for value in transports.values()
        )
    ):
        raise ValueError("Record each implementation's observed provider transport")
    expected = manifest["measured_turns_per_implementation"]
    cases = {c["id"]: c for c in manifest["cases"]}
    adjudications = {}
    for row in review["verdicts"]:
        key = (row["implementation"], row["interaction_id"])
        if (
            key in adjudications
            or key[0] not in implementations
            or type(row.get("success")) is not bool
        ):
            raise ValueError("Invalid or duplicate workload verdict")
        adjudications[key] = row

    scores = {}
    pairs = {}
    reviewed_turns = 0
    for label, run in implementations.items():
        passed = {}
        for record in run["records"]:
            key = (label, record["interaction_id"])
            verdict = adjudications.pop(key, None)
            if verdict is None:
                continue
            response = record.get("response") or ""
            digest = hashlib.sha256(response.encode()).hexdigest()
            if (
                verdict.get("response_sha256") != digest
                or verdict.get("case_id") != record["case_id"]
                or type(verdict.get("replicate")) is not int
                or verdict["replicate"] != record["replicate"]
            ):
                raise ValueError(
                    "Workload verdict does not match its persisted response"
                )
            reviewed_turns += 1
            if not verdict["success"]:
                continue
            if (
                record["case_check"] is False
                or not record["emitted"]
                or not record["closed"]
                or not response
                or record["rendered_reply"] != response
                or not record["models_recorded"]
                or not record["model_receipt_count"]
                or record["browser_seconds"] is None
                or type(record["usage"].get("total_tokens")) is not int
                or record["usage"]["total_tokens"] <= 0
            ):
                raise ValueError(
                    "Successful workload verdict requires complete matching evidence"
                )
            passed[(record["case_id"], record["replicate"])] = record
        pairs[label] = passed
        scores[label] = {
            "successful_turns": len(passed),
            "required_turns": expected,
            "success_rate": len(passed) / expected,
        }
    if adjudications:
        raise ValueError("Workload verdict refers to an unobserved Interaction")
    common = sorted(pairs["legacy"].keys() & pairs["native"].keys())
    matched_models = all(
        pairs["legacy"][key]["models_recorded"]
        == pairs["native"][key]["models_recorded"]
        for key in common
    )
    result = {
        "reviewer": review["reviewer"],
        "protocol_evidence": review["protocol_evidence"],
        "reviewed_turns": reviewed_turns,
        "required_reviews": 2 * expected,
        "paired_successes": len(common),
        "success": scores,
        "evaluable": False,
    }
    result["paired_models_match"] = matched_models
    result["transports"] = transports
    if reviewed_turns != 2 * expected:
        return result
    for label in pairs:
        for case, replicate in pairs[label]:
            dependency = cases[case].get("depends_on")
            if dependency:
                earlier = pairs[label].get((dependency, replicate))
                session = pairs[label][(case, replicate)]["session_id"]
                if not session or earlier is None or earlier["session_id"] != session:
                    raise ValueError(
                        "Dependent workload result lacks its successful session predecessor"
                    )
    if not common or not matched_models or transports["legacy"] != transports["native"]:
        return result
    # Both distributions cover exactly the same scenario and replicate identities.
    stats = {}
    for label in pairs:
        rows = [pairs[label][identity] for identity in common]
        stats[label] = {
            "browser_seconds": distribution([r["browser_seconds"] for r in rows]),
            "tokens": distribution([r["usage"]["total_tokens"] for r in rows]),
        }
    latency_ratio = (
        stats["native"]["browser_seconds"]["p95_nearest_rank"]
        / stats["legacy"]["browser_seconds"]["p95_nearest_rank"]
    )
    token_ratio = (
        stats["native"]["tokens"]["median"] / stats["legacy"]["tokens"]["median"]
    )
    result.update(
        evaluable=True,
        paired_distributions=stats,
        p95_latency_ratio=latency_ratio,
        median_token_ratio=token_ratio,
        latency_target_met=latency_ratio <= 1.2,
        token_target_met=token_ratio <= 1.1,
        success_target_met=scores["native"]["success_rate"] >= 0.95,
    )
    return result


def build_report(
    manifest: dict[str, Any],
    exports: dict[str, list[dict[str, Any]]],
    observations: list[dict[str, Any]],
    review: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Correlate every UI observation with its exact persisted Interaction."""
    cases = {case["id"]: case for case in manifest["cases"]}
    if len(cases) != len(manifest["cases"]):
        raise ValueError("Duplicate scenario IDs")
    repeats = manifest["replicates"]
    expected = len(cases) * repeats
    if expected != manifest["measured_turns_per_implementation"]:
        raise ValueError("Manifest denominator does not match its scenarios")
    if any(o["implementation"] not in exports for o in observations):
        raise ValueError("Unknown implementation in browser observations")
    result: dict[str, Any] = {
        "schema": "jvagent.harness-workload-report/v1",
        "independent_quality_review": "pending",
        "optimization_gate_evaluable": False,
        "latency_scope": "Backend duration from the Interaction and browser duration from the supplied UI observation, when available",
        "implementations": {},
    }
    for label, rows in exports.items():
        indexed = {row["id"]: row["context"] for row in rows}
        if len(indexed) != len(rows):
            raise ValueError("Duplicate graph Interaction IDs")
        observed = [o for o in observations if o["implementation"] == label]
        identities: set[tuple[str, int]] = set()
        interaction_ids: set[str] = set()
        records = []
        for observation in observed:
            identity = (observation["case_id"], observation["replicate"])
            if (
                identity in identities
                or observation["interaction_id"] in interaction_ids
            ):
                raise ValueError("Duplicate scenario or Interaction observation")
            case = cases[identity[0]]
            if type(identity[1]) is not int or not 1 <= identity[1] <= repeats:
                raise ValueError("Replicate is outside the frozen workload")
            context = indexed[observation["interaction_id"]]
            if context.get("utterance") != case["prompt"]:
                raise ValueError("UI observation does not match the persisted prompt")
            if not observation.get("visible"):
                raise ValueError("Missing browser observation")
            seconds = observation.get("browser_seconds")
            if seconds is not None and (
                type(seconds) not in (int, float)
                or not math.isfinite(seconds)
                or seconds <= 0
            ):
                raise ValueError(
                    "Browser duration must be a finite positive measurement"
                )
            identities.add(identity)
            interaction_ids.add(observation["interaction_id"])
            start, end = context.get("started_at"), context.get("completed_at")
            elapsed = (
                (
                    datetime.fromisoformat(end) - datetime.fromisoformat(start)
                ).total_seconds()
                if start and end
                else None
            )
            usage = context.get("usage", {})
            receipts = [
                event["data"]
                for event in context.get("observability_metrics", [])
                if event.get("event_type") == "model_call"
            ]
            records.append(
                {
                    "case_id": identity[0],
                    "replicate": identity[1],
                    "interaction_id": observation["interaction_id"],
                    "session_id": context.get("session_id"),
                    "response": context.get("response"),
                    "closed": context.get("closed"),
                    "emitted": context.get("emitted"),
                    "case_check": check_case(case, context, observation),
                    "backend_seconds": elapsed,
                    "browser_seconds": seconds,
                    "rendered_reply": observation.get("rendered_reply"),
                    "usage": usage,
                    "models_recorded": (
                        sorted({r["model"] for r in receipts if r.get("model")})
                        if all(
                            isinstance(r.get("model"), str) and r["model"].strip()
                            for r in receipts
                        )
                        else []
                    ),
                    "model_receipt_count": len(receipts),
                    "native_run": context.get("native_run"),
                    "native_snapshots": len(
                        context.get("native_steps", {}).get("snapshots", [])
                    ),
                    "ui_observation": observation["visible"],
                }
            )
        if interaction_ids != set(indexed):
            raise ValueError("Uncorrelated persisted turns must not be dropped")
        checks = Counter(r["case_check"] for r in records)
        result["implementations"][label] = {
            "required_measured_turns": expected,
            "measured_turns": len(records),
            "missing_turns": expected - len(records),
            "unmeasured_scenarios": sorted(
                set(cases) - {r["case_id"] for r in records}
            ),
            "case_checks_passed": checks[True],
            "case_checks_failed": checks[False],
            "case_checks_pending": checks[None],
            "full_gate_complete": False,
            "backend_seconds_all_observed": distribution(
                [
                    r["backend_seconds"]
                    for r in records
                    if r["backend_seconds"] is not None
                ]
            ),
            "tokens_all_observed": distribution(
                [
                    r["usage"]["total_tokens"]
                    for r in records
                    if "total_tokens" in r["usage"]
                ]
            ),
            "known_recorded_model_calls": sum(
                r["usage"].get("model_call_count", 0) for r in records
            ),
            "missing_call_count_turns": sum(
                "model_call_count" not in r["usage"] for r in records
            ),
            "known_estimated_usd": sum(
                r["usage"].get("estimated_cost_usd", 0) for r in records
            ),
            "missing_estimated_cost_turns": sum(
                "estimated_cost_usd" not in r["usage"] for r in records
            ),
            "missing_unknown_cost_reporting_turns": sum(
                "unknown_cost_call_count" not in r["usage"] for r in records
            ),
            "reported_unknown_cost_events": (
                sum(r["usage"]["unknown_cost_call_count"] for r in records)
                if all("unknown_cost_call_count" in r["usage"] for r in records)
                else None
            ),
            "cost_provenance": "Estimates, not provider invoices; missing usage remains missing in each record",
            "records": records,
        }
    if review is not None:
        comparison = reviewed_comparison(manifest, result["implementations"], review)
        result["reviewed_comparison"] = comparison
        result["optimization_gate_evaluable"] = comparison["evaluable"]
        result["independent_quality_review"] = (
            "adjudicated"
            if comparison["reviewed_turns"] == comparison["required_reviews"]
            else "partial"
        )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--legacy-export", type=Path, required=True)
    parser.add_argument("--native-export", type=Path, required=True)
    parser.add_argument("--ui-observations", type=Path, required=True)
    parser.add_argument(
        "--review",
        type=Path,
        help="Attributable adjudications for the exact rendered and persisted responses",
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = build_report(
        yaml.safe_load(args.manifest.read_text()),
        {
            "legacy": json.loads(args.legacy_export.read_text()),
            "native": json.loads(args.native_export.read_text()),
        },
        json.loads(args.ui_observations.read_text()),
        json.loads(args.review.read_text()) if args.review else None,
    )
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    for label, data in report["implementations"].items():
        print(label, {k: v for k, v in data.items() if k != "records"})


if __name__ == "__main__":
    main()
