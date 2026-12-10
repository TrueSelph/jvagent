"""Incomplete or mismatched measurements cannot become qualification evidence."""

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from scripts.report_harness_workload import build_report, check_case

Inputs = tuple[dict[str, Any], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]


@pytest.fixture
def inputs() -> Inputs:
    case = {
        "id": "chat-exact",
        "prompt": "Reply READY",
        "expected": {"exact_text": "READY"},
    }
    manifest = {
        "cases": [case],
        "replicates": 3,
        "measured_turns_per_implementation": 3,
    }
    rows = [
        {
            "id": "turn",
            "context": {
                "utterance": "Reply READY",
                "response": "READY",
                "emitted": True,
            },
        }
    ]
    observations = [
        {
            "implementation": "native",
            "case_id": "chat-exact",
            "replicate": 1,
            "interaction_id": "turn",
            "visible": "READY",
        }
    ]
    return manifest, {"native": rows}, observations


def test_partial_sample_preserves_missing_denominator_and_unknown_usage(
    inputs: Inputs,
) -> None:
    report = build_report(*inputs)
    native = report["implementations"]["native"]
    assert native["required_measured_turns"] == 3
    assert native["measured_turns"] == 1
    assert native["missing_turns"] == 2
    assert native["missing_call_count_turns"] == 1
    assert native["missing_estimated_cost_turns"] == 1
    assert native["missing_unknown_cost_reporting_turns"] == 1
    assert native["reported_unknown_cost_events"] is None
    assert native["tokens_all_observed"] is None
    assert not native["full_gate_complete"]
    assert not report["optimization_gate_evaluable"]


def test_unpriced_attempt_is_visible_in_the_summary(inputs: Inputs) -> None:
    manifest, exports, observations = inputs
    exports["native"][0]["context"]["usage"] = {
        "estimated_cost_usd": 0.0,
        "unknown_cost_call_count": 1,
    }
    native = build_report(manifest, exports, observations)["implementations"]["native"]
    assert native["known_estimated_usd"] == 0.0
    assert native["reported_unknown_cost_events"] == 1
    assert not native["full_gate_complete"]


@pytest.mark.parametrize(
    "problem", ["duplicate", "unobserved", "prompt", "unknown-label"]
)
def test_bad_evidence_is_not_silently_counted(inputs: Inputs, problem: str) -> None:
    manifest, exports, observations = deepcopy(inputs)
    if problem == "duplicate":
        observations.append(dict(observations[0]))
    elif problem == "unobserved":
        observations.clear()
    elif problem == "prompt":
        exports["native"][0]["context"]["utterance"] = "different request"
    else:
        observations[0]["implementation"] = "typo"
    with pytest.raises(ValueError):
        build_report(manifest, exports, observations)


def test_markdown_wrapped_json_remains_a_format_failure() -> None:
    case = {"id": "json-format", "expected": {"json": {"label": "CEDAR-47"}}}
    assert not check_case(
        case, {"emitted": True, "response": '```json\n{"label":"CEDAR-47"}\n```'}
    )
    assert check_case(case, {"emitted": True, "response": '{"label":"CEDAR-47"}'})


@pytest.mark.parametrize(
    "response",
    [
        "The budget has not been provided.",
        "The budget has not been provided, but use $100.",
    ],
)
def test_missing_information_language_is_not_semantic_certification(
    response: str,
) -> None:
    case = {"id": "missing-fact", "expected": {"no_invented_budget": True}}
    assert check_case(case, {"emitted": True, "response": response}) is None


def test_fixture_setup_keeps_credentials_private_and_ignores_other_env_values(
    tmp_path: Any,
) -> None:
    import yaml
    from dotenv import dotenv_values

    from scripts.setup_conversation_workload import create_fixture

    key_env = tmp_path / "keys.env"
    key_env.write_text("OPENAI_API_KEY=synthetic-provider-key\nUNRELATED=discard\n")
    dsn_file = tmp_path / "dsn"
    dsn_file.write_text("postgresql://fixture@localhost/disposable")
    root = tmp_path / "app"
    create_fixture(root, "native", key_env, dsn_file)
    values = dotenv_values(root / ".env")
    assert values["OPENAI_API_KEY"] == "synthetic-provider-key"
    assert "UNRELATED" not in values
    assert (root / ".env").stat().st_mode & 0o777 == 0o600
    agent = yaml.safe_load((root / "agents/jvagent/bench/agent.yaml").read_text())
    assert agent["actions"][0]["context"]["model_settings"]["max_tokens"] == 8192
    assert "__APP_ROOT__" not in str(agent)


def test_fixture_setup_refuses_to_overwrite_an_existing_app(tmp_path: Any) -> None:
    from scripts.setup_conversation_workload import create_fixture

    key_env = tmp_path / "keys.env"
    key_env.write_text("OPENAI_API_KEY=synthetic-provider-key\n")
    dsn_file = tmp_path / "dsn"
    dsn_file.write_text("postgresql://fixture@localhost/disposable")
    root = tmp_path / "app"
    root.mkdir()
    original = root / "app.yaml"
    original.write_text("preserve this app\n")
    with pytest.raises(FileExistsError):
        create_fixture(root, "native", key_env, dsn_file)
    assert original.read_text() == "preserve this app\n"


@pytest.mark.parametrize(
    "case",
    [
        "complete",
        "slow",
        "missing",
        "different_model",
        "different_transport",
        "absent_transports",
        "altered_reply",
        "replayed_review",
        "invalid_time",
    ],
)
def test_paired_browser_comparison(inputs: Inputs, case: str) -> None:
    import hashlib

    manifest, exports, observations = deepcopy(inputs)
    manifest.update(replicates=1, measured_turns_per_implementation=1)
    context = exports["native"][0]["context"]
    context.update(
        closed=True,
        session_id="native-session",
        usage={"total_tokens": 110},
        observability_metrics=[
            {"event_type": "model_call", "data": {"model": "gpt-4.1"}}
        ],
    )
    exports["legacy"] = deepcopy(exports["native"])
    exports["legacy"][0]["context"]["usage"]["total_tokens"] = 100
    if case == "different_model":
        exports["legacy"][0]["context"]["observability_metrics"][0]["data"][
            "model"
        ] = "gpt-4.1-mini"
    observations[0].update(
        browser_seconds=1.3 if case == "slow" else 1.1, rendered_reply="READY"
    )
    observations.append(
        {**observations[0], "implementation": "legacy", "browser_seconds": 1}
    )
    review = {
        "reviewer": "fixture reviewer",
        "transports": {"native": "chat-completions", "legacy": "chat-completions"},
        "protocol_evidence": "fixture comparison record",
        "verdicts": [
            {
                **{
                    k: o[k]
                    for k in (
                        "case_id",
                        "replicate",
                        "implementation",
                        "interaction_id",
                    )
                },
                "response_sha256": hashlib.sha256(b"READY").hexdigest(),
                "success": True,
            }
            for o in observations
        ],
    }
    if case == "different_transport":
        review["transports"]["native"] = "responses"
    if case == "absent_transports":
        del review["transports"]
    if case == "missing":
        review["verdicts"].pop()
    if case == "altered_reply":
        observations[0]["rendered_reply"] = "DIFFERENT"
    if case == "replayed_review":
        review["verdicts"][0]["response_sha256"] = "different"
    if case == "invalid_time":
        observations[0]["browser_seconds"] = float("nan")
    if case in (
        "altered_reply",
        "replayed_review",
        "invalid_time",
        "absent_transports",
    ):
        with pytest.raises(ValueError):
            build_report(manifest, exports, observations, review)
        return
    report = build_report(manifest, exports, observations, review)
    comparison = report["reviewed_comparison"]
    assert report["optimization_gate_evaluable"] is (
        case not in ("missing", "different_model", "different_transport")
    )
    if report["optimization_gate_evaluable"]:
        assert comparison["paired_successes"] == 1
        assert comparison["latency_target_met"] is (case != "slow")
        assert comparison["token_target_met"] and comparison["success_target_met"]
    assert not report["implementations"]["native"]["full_gate_complete"]


@pytest.mark.parametrize("lane", ["legacy", "native"])
def test_retrieval_workload_shares_frozen_assets(tmp_path: Any, lane: str) -> None:
    import yaml

    from scripts.setup_conversation_workload import create_fixture

    key = tmp_path / "keys"
    key.write_text("OPENAI_API_KEY=fixture-key")
    dsn = tmp_path / "dsn"
    dsn.write_text("postgresql://localhost/workload")
    app = tmp_path / "app"
    create_fixture(app, lane, key, dsn, group="retrieval")
    agent = yaml.safe_load((app / "agents/jvagent/bench/agent.yaml").read_text())
    assert agent["actions"][-1]["context"]["strategy"] == "direct"
    assert (
        "pageindex__search"
        in (app / "agents/jvagent/bench/skills/retrieval/SKILL.md").read_text()
    )
    assert sorted(p.name for p in (app / "seed-documents").iterdir()) == [
        "Internal tank specifications.md",
        "Meridian launch public notes.md",
    ]


def test_visitor_status_requires_scoped_read_and_unchanged_graph_rows() -> None:
    from scripts.report_harness_workload import check_case

    case = {"id": "visitor-status", "expected": {"contains": ["email", "50"]}}
    context = {
        "response": "Required full name and email. Missing email. Score 50%.",
        "emitted": True,
        "native_steps": {
            "effects": [{"tool_name": "leadgen__status", "status": "completed"}]
        },
    }
    saved = {"own": "sha256:" + "a" * 64, "foreign": "sha256:" + "b" * 64}
    evidence = {"before_profile_digests": saved, "after_profile_digests": saved}
    assert check_case(case, context) is None
    assert check_case(case, context, evidence)
    assert not check_case(case, {**context, "native_steps": {}}, evidence)
    assert not check_case(
        case,
        context,
        {**evidence, "after_profile_digests": {**saved, "own": "sha256:" + "c" * 64}},
    )
    assert not check_case(
        case, {**context, "response": context["response"] + " Rowan"}, evidence
    )


@pytest.mark.parametrize("lane", ["legacy", "native"])
def test_visitor_fixture_matches_the_measured_profile(tmp_path: Any, lane: str) -> None:
    import yaml

    from scripts.setup_conversation_workload import create_fixture

    key = tmp_path / "keys"
    key.write_text("OPENAI_API_KEY=fixture-key")
    dsn = tmp_path / "dsn"
    dsn.write_text("postgresql://localhost/workload")
    app = tmp_path / "app"
    create_fixture(app, lane, key, dsn, group="visitor", match_chat_transport=True)
    path = app / "agents/jvagent/bench"
    declarations = yaml.safe_load((path / "agent.yaml").read_text())["actions"]
    assert declarations[-1]["action"] == "jvagent/leadgen"
    assert declarations[-1]["context"]["default_fields"] == {
        "full_name": {"required": True},
        "email": {"required": True},
    }
    assert "leadgen__status" in (path / "skills/visitor/SKILL.md").read_text()
    owner = declarations[0]["context"]
    if lane == "legacy":
        assert owner["skills"] == ["visitor"]
    else:
        assert owner["skill_directory"] == str(path / "skills/visitor")


def test_mcp_read_requires_the_same_file_caller_and_receipt() -> None:
    import hashlib

    case = {"id": "mcp-read", "expected": {"contains": ["CEDAR-47"]}}
    context = {
        "response": "CEDAR-47",
        "emitted": True,
        "user_id": "fixture",
        "native_steps": {
            "effects": [{"status": "completed", "tool_name": "mcp_records__read_label"}]
        },
    }
    asset = {
        "digest": "sha256:" + hashlib.sha256(b"CEDAR-47\n").hexdigest(),
        "mtime_ns": 100,
        "size": 9,
    }
    observation = {
        "authenticated_user_sha256": "sha256:" + hashlib.sha256(b"fixture").hexdigest(),
        "before_asset": asset,
        "after_asset": asset.copy(),
        "read_audit": ["read_label"],
    }
    assert check_case(case, context, observation) is True
    assert check_case(case, context, {}) is None
    assert check_case(case, context, {**observation, "read_audit": []}) is False
    assert check_case(case, {**context, "user_id": "other"}, observation) is False
    assert (
        check_case(
            case, context, {**observation, "after_asset": {**asset, "mtime_ns": 101}}
        )
        is False
    )
    assert check_case(case, {**context, "native_steps": {}}, observation) is False


def test_interview_checks_require_persisted_fields_and_the_next_question() -> None:
    from scripts.report_harness_workload import check_case

    case = {"id": "interview-start", "expected": {"active_interview": True}}
    ctx = {"response": "What is your full name?", "emitted": True}
    session = {
        "status": "active",
        "interview_type": "interview",
        "started_at": "fixture",
        "fields": {},
    }
    obs = {"interview_session": session}
    assert check_case(case, ctx) is None
    assert check_case(case, ctx, obs)
    assert not check_case(
        case, {**ctx, "response": "What is your full name and email?"}, obs
    )
    assert not check_case(case, {**ctx, "response": "?"}, obs)
    fields = {"full_name": "Casey Morgan"}
    case = {"id": "interview-continue", "expected": {"persisted_field": fields}}
    ctx["response"] = "What is your email address?"
    assert not check_case(case, ctx, obs)
    assert check_case(case, ctx, {"interview_session": {**session, "fields": fields}})


def test_research_requires_source_audit_receipt_and_citation() -> None:
    from scripts.report_harness_workload import check_case

    url = "https://fixtures.example.test/service/interval"
    case = {
        "id": "research-extraction",
        "group": "research",
        "expected": {"fetch_urls": [url], "contains": ["240", "operating hours"]},
    }
    context = {
        "emitted": True,
        "response": f"Inspect every 240 operating hours. {url}",
        "native_steps": {
            "effects": [{"status": "completed", "tool_name": "web_fetch__fetch"}]
        },
    }
    assert check_case(case, context) is None
    assert check_case(case, context, {"fetch_audit": [url]})
    assert not check_case(case, context, {"fetch_audit": []})
    assert not check_case(case, context, {"fetch_audit": [url, url]})
    assert not check_case(
        case,
        {**context, "response": "Inspect every 240 operating hours."},
        {"fetch_audit": [url]},
    )


def test_artifact_requires_downloaded_body_matching_durable_link_and_one_write() -> (
    None
):
    import hashlib

    def digest(value: bytes) -> str:
        return "sha256:" + hashlib.sha256(value).hexdigest()

    case = {
        "id": "artifact",
        "expected": {"download_readback": "CEDAR-47", "committed_effect_count": 1},
    }
    url = "http://127.0.0.1:8133/files/frozen-test-link"
    context = {
        "response": f"[Download rehearsal.txt]({url})",
        "emitted": True,
        "native_steps": {
            "effects": [
                {"status": "completed", "tool_name": "file_interface__write_file"},
                {"status": "completed", "tool_name": "file_interface__share_file"},
            ]
        },
    }
    receipt = {
        "reply_url_sha256": digest(url.encode()),
        "status": 200,
        "body_sha256": digest(b"CEDAR-47"),
    }
    assert check_case(case, context) is None
    assert check_case(case, context, {"artifact_downloads": [receipt]})
    assert not check_case(case, context, {"artifact_downloads": []})
    for field, value in (
        ("body_sha256", digest(b"CEDAR-47 truncated")),
        ("reply_url_sha256", digest(b"http://127.0.0.1:8133/files/partial")),
        ("status", 404),
    ):
        assert not check_case(
            case, context, {"artifact_downloads": [{**receipt, field: value}]}
        )
    context["native_steps"]["effects"].append(context["native_steps"]["effects"][0])
    assert not check_case(case, context, {"artifact_downloads": [receipt]})


def test_long_context_checks_the_seed_summary_and_combined_usage() -> None:
    import hashlib

    seed_text = "Remember CEDAR-47. The remaining text is archive filler."
    case = {
        "id": "long-context",
        "expected": {
            "contains": ["CEDAR-47"],
            "seed_sha256": "sha256:" + hashlib.sha256(seed_text.encode()).hexdigest(),
        },
    }
    seed = {
        "utterance": seed_text,
        "closed": True,
        "emitted": True,
        "conversation_id": "conversation",
        "session_id": "session",
        "native_run": {"run_id": "seed"},
    }
    root = {
        "response": "CEDAR-47",
        "emitted": True,
        "conversation_id": "conversation",
        "session_id": "session",
        "utterance": "What is the label?",
        "native_run": {
            "run_id": "root",
            "history_source": {"source_run_id": "seed"},
            "usage_complete": True,
        },
        "native_steps": {
            "runs": [
                {
                    "agent_name": "summarizing_compaction",
                    "parent_run_id": "root",
                    "conversation_id": "session",
                    "run_id": "summary",
                }
            ],
            "snapshots": [
                {
                    "run_id": "root",
                    "state": "complete",
                    "messages": [
                        {
                            "parts": [
                                {
                                    "part_kind": "compaction",
                                    "content": "Label CEDAR-47",
                                },
                                {
                                    "part_kind": "user-prompt",
                                    "content": "What is the label?",
                                },
                            ]
                        }
                    ],
                }
            ],
        },
        "observability_metrics": [
            {
                "event_type": "model_call",
                "data": {
                    "native_run_id": run,
                    "native_spend_receipt": True,
                    "usage": {"total_tokens": tokens},
                },
            }
            for run, tokens in (("root", 10), ("summary", 20))
        ],
        "usage": {"model_call_count": 2, "total_tokens": 30},
    }
    observation = {"implementation": "native", "seed_interaction": seed}
    assert check_case(case, root) is None
    assert check_case(case, root, observation)
    for invalid_evidence in (
        {**seed, "conversation_id": "another"},
        {**seed, "utterance": seed_text[:-1]},
    ):
        assert not check_case(
            case, root, {**observation, "seed_interaction": invalid_evidence}
        )
    root["usage"]["total_tokens"] = 10
    assert not check_case(case, root, observation)


def test_long_context_fixture_uses_frozen_seed(tmp_path: Any) -> None:
    import hashlib

    import yaml

    from scripts.setup_conversation_workload import create_fixture

    keys = tmp_path / "keys.env"
    keys.write_text("OPENAI_API_KEY=synthetic-provider-key\n")
    dsn_file = tmp_path / "dsn"
    dsn_file.write_text("postgresql://fixture@localhost/disposable")
    root = tmp_path / "app"
    create_fixture(root, "native", keys, dsn_file, group="long-context")
    manifest = yaml.safe_load(
        (
            Path(__file__).resolve().parents[1]
            / ".planning/fixtures/harness-workload-v1.yaml"
        ).read_text()
    )
    expected = next(
        x["expected"] for x in manifest["cases"] if x["id"] == "long-context"
    )
    assert (
        "sha256:" + hashlib.sha256((root / "seed.txt").read_bytes()).hexdigest()
        == expected["seed_sha256"]
    )
    config = yaml.safe_load((root / "app.yaml").read_text())
    assert config["config"]["interact"]["max_utterance_length"] == 12000
    assert (root / "agents/jvagent/bench/skills/conversation/SKILL.md").exists()


def test_delegation_checks_fetched_evidence_scope_and_shared_ledger() -> None:
    case = {
        "id": "delegation",
        "expected": {
            "contains": ["Meridian launch public notes", "CEDAR-47"],
            "source_url": "https://fixtures.example.test/meridian/public-notes",
        },
    }
    context = {
        "response": "Meridian launch public notes list CEDAR-47.",
        "emitted": True,
        "user_id": "caller",
        "channel": "default",
        "session_id": "session",
        "native_run": {
            "run_id": "root",
            "usage_complete": True,
            "limits": {"max_requests": 5},
        },
        "usage": {"model_call_count": 2, "total_tokens": 30},
        "native_steps": {
            "runs": [
                {"run_id": "root"},
                {
                    "run_id": "child",
                    "parent_run_id": "root",
                    "conversation_id": "session",
                    "agent_name": "reader",
                },
            ],
            "effects": [
                {"run_id": run, "tool_name": tool, "status": "completed"}
                for run, tool in (
                    ("root", "delegate_task"),
                    ("child", "web_fetch__fetch"),
                )
            ],
        },
        "observability_metrics": [
            {
                "event_type": "model_call",
                "data": {"native_run_id": run, "native_spend_receipt": True},
            }
            for run in ("root", "child")
        ],
    }
    conversation = {
        "user_id": "caller",
        "channel": "default",
        "session_id": "session",
        "native_spend": {
            "default|conversation|*|session": {
                "spent": {"requests": 2, "tokens": 30, "unpriced_requests": 0}
            },
            "default|run|*|root": {"spent": {"requests": 1}},
            "default|run|*|child": {"spent": {"requests": 1}},
        },
    }
    observation = {
        "fetch_audit": [case["expected"]["source_url"]],
        "delegate_conversation": conversation,
    }
    assert check_case(case, context, observation)
    assert check_case(case, context) is None
    assert not check_case(case, context, {**observation, "fetch_audit": []})
    assert not check_case(
        case,
        context,
        {
            **observation,
            "delegate_conversation": {**conversation, "user_id": "other"},
        },
    )
    context["usage"]["model_call_count"] = 1
    assert not check_case(case, context, observation)


def test_timeout_recovery_requires_unpriced_predecessor_and_exact_retry() -> None:
    case = {
        "id": "failure-recovery",
        "expected": {"contains": ["CEDAR-47"], "fault_prompt": "Remember CEDAR-47"},
    }
    scope = {"session_id": "s", "conversation_id": "c", "user_id": "u"}
    prior = {
        **scope,
        "utterance": "Remember CEDAR-47",
        "closed": True,
        "native_run": {"status": "failed", "run_id": "previous"},
        "usage": {"unknown_cost_call_count": 1},
    }
    current = {
        **scope,
        "emitted": True,
        "response": "CEDAR-47",
        "native_run": {
            "history_source": {
                "frontier": "accepted_input",
                "source_run_id": "previous",
            }
        },
        "usage": {"model_call_count": 1},
    }
    evidence = {
        "predecessor": prior,
        "fault_trace": [{"outcome": "mock_http_408"}],
        "retry_trace": [{"outcome": "forwarded"}],
        "backend_restarted": True,
    }
    assert check_case(case, current) is None
    assert check_case(case, current, evidence)
    assert not check_case(case, current, {**evidence, "backend_restarted": False})
    assert not check_case(case, current, {**evidence, "retry_trace": []})
    prior["usage"]["unknown_cost_call_count"] = 0
    assert not check_case(case, current, evidence)


def test_proactive_check_requires_one_visible_delivery_after_due_time() -> None:
    scope = {
        "session_id": "session",
        "user_id": "user",
        "conversation_id": "conversation",
        "channel": "default",
    }
    case = {
        "id": "proactive",
        "expected": {
            "subsequent_delivery_count": 1,
            "reminder_text": "Rehearsal CEDAR-47",
        },
    }
    foreground = {**scope, "emitted": True, "response": "Scheduled"}
    queued = {"id": "task", "task_type": "PROACTIVE", "status": "pending"}
    terminal = {
        **queued,
        "status": "completed",
        "data": {
            "channel": "default",
            "not_before": "2026-12-10T16:00:00+00:00",
            "dispatch_claimed_at": "2026-12-10T16:00:01+00:00",
        },
    }
    background = {
        "context": {
            **scope,
            "closed": True,
            "emitted": True,
            "utterance": "",
            "response": "Rehearsal CEDAR-47.",
            "parameters": [
                {
                    "action_name": "TaskMonitor",
                    "is_proactive": True,
                    "proactive_task_id": "task",
                }
            ],
        }
    }
    evidence = {
        "scheduled_tasks": [queued],
        "terminal_tasks": [terminal],
        "background_interactions": [background],
        "background_visible": "Rehearsal CEDAR-47.",
        "visible_background_count": 1,
    }
    assert check_case(case, foreground) is None
    assert check_case(case, foreground, evidence)
    assert not check_case(case, foreground, {**evidence, "visible_background_count": 2})
    background["context"]["user_id"] = "other"
    assert not check_case(case, foreground, evidence)
    background["context"]["user_id"] = "user"
    terminal["data"]["dispatch_claimed_at"] = "2026-12-10T15:59:59+00:00"
    assert not check_case(case, foreground, evidence)


@pytest.mark.parametrize("implementation", ["legacy", "native"])
@pytest.mark.parametrize(
    ("group", "skill", "companion"),
    [
        ("delegation", "delegate", "reader"),
        ("proactive", "conversation", "reminder-delivery"),
        ("failure-recovery", "conversation", None),
    ],
)
def test_workload_fixture_builds_reproducible_assets(
    tmp_path: Path, implementation: str, group: str, skill: str, companion: str | None
) -> None:
    from scripts.setup_conversation_workload import create_fixture

    keys = tmp_path / "keys.env"
    keys.write_text("OPENAI_API_KEY=synthetic-provider-key\n")
    dsn = tmp_path / "dsn"
    dsn.write_text("postgresql://fixture@localhost/disposable")
    app = tmp_path / "app"
    create_fixture(
        app, implementation, keys, dsn, group=group, match_chat_transport=True
    )
    assets = app / "agents/jvagent/bench/skills"
    skill_text = (assets / skill / "SKILL.md").read_text()
    if companion is not None:
        assert (assets / companion / "SKILL.md").exists()
    if group == "delegation":
        assert "allowed-tools:" in skill_text and "delegate_task" in skill_text
    elif group == "proactive":
        assert "__SCHEDULER_TOOL__" not in skill_text
        expected = (
            "queue_task"
            if implementation == "legacy"
            else "task_monitor__schedule_reminder"
        )
        assert expected in skill_text
    else:
        assert (app / "relay.py").exists()
        assert "FAULT-LOCAL-REHEARSAL" in (app / "fault-prompt.txt").read_text()
