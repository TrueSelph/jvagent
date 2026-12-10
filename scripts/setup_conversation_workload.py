#!/usr/bin/env python3
"""Create a fresh disposable workload app; never start models or modify a graph."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from pathlib import Path

import yaml
from dotenv import dotenv_values


def create_fixture(
    directory: Path,
    implementation: str,
    key_env: Path,
    dsn_file: Path,
    *,
    group: str = "conversation",
    match_chat_transport: bool = False,
    reserve_first_request_timeout: bool = False,
) -> None:
    """Write the frozen declarations and private credentials into a new directory."""
    fixtures = Path(__file__).resolve().parents[1] / ".planning" / "fixtures"
    declarations = yaml.safe_load((fixtures / "conversation-apps.yaml").read_text())
    selected = declarations[implementation]
    if group not in {
        "conversation",
        "retrieval",
        "visitor",
        "mcp",
        "interview",
        "research",
        "artifact",
        "long-context",
        "delegation",
        "failure-recovery",
        "proactive",
    }:
        raise ValueError("Unsupported workload fixture group")
    if reserve_first_request_timeout and (implementation, group) != (
        "native",
        "failure-recovery",
    ):
        raise ValueError("The timeout reserve applies to the native recovery fixture")
    key = dotenv_values(key_env).get("OPENAI_API_KEY")
    dsn = dsn_file.read_text().strip()
    if not key or not dsn.startswith(("postgres://", "postgresql://")):
        raise ValueError(
            "Supply an OpenAI key environment file and disposable PostgreSQL DSN file"
        )
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    agent_dir = directory / "agents" / "jvagent" / "bench"
    skill_name = {
        "long-context": "conversation",
        "failure-recovery": "conversation",
        "proactive": "conversation",
        "delegation": "delegate",
    }.get(group, group)
    skill_dir = agent_dir / "skills" / skill_name
    skill_dir.mkdir(parents=True)
    if group == "delegation":
        skill_text = (
            (fixtures.parents[1] / "jvagent" / "skills" / "delegate" / "SKILL.md")
            .read_text()
            .replace("requires-tools:\n  - delegate_task\n", "")
        )
    elif group == "proactive":
        reminder_tool = (
            "queue_task"
            if implementation == "legacy"
            else "task_monitor__schedule_reminder"
        )
        skill_text = (
            (fixtures / "proactive-SKILL.md")
            .read_text()
            .replace("__SCHEDULER_TOOL__", reminder_tool)
        )
    else:
        skill_text = (fixtures / f"{skill_name}-SKILL.md").read_text()
    (skill_dir / "SKILL.md").write_text(skill_text)
    if match_chat_transport and implementation == "native":
        selected["agent"]["actions"][0]["context"]["model"] = "openai-chat:gpt-4.1"
    if group != "conversation":
        actions = selected["agent"]["actions"]
        owner = actions[0]["context"]
        if implementation == "legacy":
            owner.update(
                skills=[skill_name], auto_start_skills_on_new_user=[skill_name]
            )
        else:
            owner.update(skill_directory=str(skill_dir), model="openai-chat:gpt-4.1")
    if group == "mcp":
        fixture = directory / "mcp-fixture"
        fixture.mkdir()
        (fixture / "rehearsal.txt").write_text("CEDAR-47\n")
        (fixture / "reads.log").touch()
        server = fixture / "server.py"
        server.write_bytes((fixtures / "workload_mcp_server.py").read_bytes())
        config: dict[str, object] = {
            "enabled": True,
            "sandbox_mode": False,
            "servers": [
                {
                    "name": "records",
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": [str(server)],
                    "tools": ["read_label"],
                }
            ],
        }
        if implementation == "native":
            config["native_read_tools"] = ["mcp_records__read_label"]
        actions.append({"action": "jvagent/mcp", "context": config})
    if group in {"research", "delegation"}:
        plugin = agent_dir / "actions" / "contrib" / "research_fixture"
        plugin.mkdir(parents=True)
        (plugin / "info.yaml").write_text(
            yaml.safe_dump(
                {
                    "package": {
                        "name": "contrib/research_fixture",
                        "author": "local QA",
                        "archetype": "ResearchFixtureAction",
                        "version": "1.0.0",
                        "meta": {
                            "title": "Research fixture",
                            "description": "Provides fixed rehearsal sources",
                            "group": "contrib",
                            "type": "action",
                        },
                    }
                }
            )
        )
        (plugin / "__init__.py").write_text(
            "from .research_fixture_action import ResearchFixtureAction\n"
        )
        (plugin / "research_fixture_action.py").write_bytes(
            (fixtures / "workload_research_action.py").read_bytes()
        )
        workload = yaml.safe_load((fixtures / "harness-workload-v1.yaml").read_text())
        data = workload["fixtures"]
        sources = {
            "service/interval": ("Equipment service note", data["fixed-service-note"]),
            "archive/bridge-a": ("Municipal archive", data["fixed-bridge-archives"][0]),
            "archive/bridge-b": (
                "Engineering summary",
                data["fixed-bridge-archives"][1],
            ),
            "minutes/committee": ("Committee minutes", data["fixed-committee-minutes"]),
        }
        if group == "delegation":
            sources = {
                "meridian/public-notes": (
                    "Meridian launch public notes",
                    data["meridian-public-note"],
                )
            }
        (plugin / "sources.json").write_text(
            json.dumps(
                {
                    f"https://fixtures.example.test/{path}": {
                        "title": title,
                        "excerpt": excerpt,
                    }
                    for path, (title, excerpt) in sources.items()
                }
            )
        )
        (directory / "fetch-audit.log").touch()
        actions.append(
            {"action": "contrib/research_fixture", "context": {"enabled": True}}
        )
    if group == "delegation":
        reader = agent_dir / "skills" / "reader"
        reader.mkdir()
        (reader / "SKILL.md").write_bytes(
            (fixtures / "delegation-reader-SKILL.md").read_bytes()
        )
        if implementation == "legacy":
            owner["activation_budget"] = 5
        else:
            owner.update(
                max_requests=5,
                delegates=[
                    {
                        "name": "reader",
                        "description": (
                            "Read the authorized Meridian launch public notes. "
                            "Use the hosted read-only source."
                        ),
                        "skill_directory": str(reader),
                        "max_calls": 1,
                    }
                ],
            )
        actions.append(
            {
                "action": "jvagent/access_control_action",
                "context": {
                    "enabled": True,
                    "permissions": {
                        "default": {
                            "tools": {
                                name: {"allow": [{"group": "all"}]}
                                for name in ("delegate_task", "web_fetch__fetch")
                            }
                        }
                    },
                },
            }
        )
    if group == "proactive":
        delivery = agent_dir / "skills" / "reminder-delivery"
        delivery.mkdir()
        (delivery / "SKILL.md").write_bytes(
            (fixtures / "proactive-delivery-SKILL.md").read_bytes()
        )
        monitor: dict[str, object] = {"enabled": True}
        if implementation == "legacy":
            owner.update(
                skills=["conversation", "reminder-delivery"],
                proactive_tasks_enabled=True,
            )
        else:
            monitor["native_web_reminder_skill"] = "reminder-delivery"
        actions.extend(
            [
                {"action": "jvagent/task_monitor", "context": monitor},
                {
                    "action": "jvagent/access_control_action",
                    "context": {
                        "enabled": True,
                        "permissions": {
                            "default": {
                                "tools": {reminder_tool: {"allow": [{"group": "all"}]}}
                            }
                        },
                    },
                },
            ]
        )
    if group == "artifact":
        actions.extend(
            [
                {"action": "jvagent/file_interface", "context": {"enabled": True}},
                {
                    "action": "jvagent/access_control_action",
                    "context": {
                        "enabled": True,
                        "permissions": {
                            "default": {
                                "tools": {
                                    f"file_interface__{tool}": {
                                        "allow": [{"group": "all"}]
                                    }
                                    for tool in ("write_file", "share_file")
                                }
                            }
                        },
                    },
                },
            ]
        )
    if group == "long-context":
        workload = yaml.safe_load((fixtures / "harness-workload-v1.yaml").read_text())
        seed = workload["fixtures"]["long-context"]
        seed_text = seed["prefix"] + "\n" + (seed["filler"] + " ") * seed["repeat"]
        (directory / "seed.txt").write_text(seed_text.rstrip())
        selected["app"]["config"] = {"interact": {"max_utterance_length": 12000}}
        if implementation == "legacy":
            owner["history_statement_max_chars"] = 0
        else:
            owner.update(context_max_tokens=1700, context_keep_tokens=12)
    if group == "failure-recovery":
        workload = yaml.safe_load((fixtures / "harness-workload-v1.yaml").read_text())
        case = next(c for c in workload["cases"] if c["id"] == "failure-recovery")
        (directory / "fault-prompt.txt").write_text(case["expected"]["fault_prompt"])
        (directory / "relay.py").write_bytes(
            (fixtures / "workload_timeout_relay.py").read_bytes()
        )
        if implementation == "legacy":
            selected["agent"]["actions"][1]["context"][
                "api_endpoint"
            ] = "http://127.0.0.1:9132/v1"
        elif reserve_first_request_timeout:
            owner["reserve_first_request_timeout"] = True
    if group == "interview":
        actions.append({"action": "jvagent/interview", "context": {"enabled": True}})
    if group == "visitor":
        actions.append(
            {
                "action": "jvagent/leadgen",
                "context": {
                    "enabled": True,
                    "default_fields": {
                        "full_name": {"required": True},
                        "email": {"required": True},
                    },
                },
            }
        )
    if group == "retrieval":
        if implementation == "legacy":
            actions.append(
                {
                    "action": "jvagent/pageindex_action",
                    "context": {"enabled": True, "strategy": "direct"},
                }
            )
        else:
            actions.append(
                {
                    "action": "jvagent/pageindex_read",
                    "context": {
                        "enabled": True,
                        "strategy": "direct",
                        "native_markdown_ingestion": True,
                    },
                }
            )
        workload = yaml.safe_load((fixtures / "harness-workload-v1.yaml").read_text())
        documents = directory / "seed-documents"
        documents.mkdir()
        for case_id, title in (
            ("meridian-public-note", "Meridian launch public notes"),
            ("tank-specifications", "Internal tank specifications"),
        ):
            (documents / f"{title}.md").write_text(
                f"# {title}\n\n{workload['fixtures'][case_id]}\n"
            )
    (directory / "app.yaml").write_text(
        yaml.safe_dump(selected["app"], sort_keys=False)
    )
    agent_text = yaml.safe_dump(selected["agent"], sort_keys=False)
    (agent_dir / "agent.yaml").write_text(
        agent_text.replace("__APP_ROOT__", str(directory))
    )
    api, ui = (8132, 3132) if implementation == "legacy" else (8133, 3133)
    environment = {
        "OPENAI_API_KEY": key,
        "JVAGENT_ADMIN_USERNAME": "harness-bench",
        "JVAGENT_ADMIN_EMAIL": "bench@example.com",
        "JVAGENT_ADMIN_PASSWORD": secrets.token_urlsafe(24),
        "JVSPATIAL_JWT_SECRET_KEY": secrets.token_hex(32),
        "JVSPATIAL_DB_TYPE": "postgres",
        "JVSPATIAL_POSTGRES_DSN": dsn,
        "JVSPATIAL_POSTGRES_COMMAND_TIMEOUT": "10",
        "JVSPATIAL_POSTGRES_MIN_POOL_SIZE": "1",
        "JVSPATIAL_POSTGRES_MAX_POOL_SIZE": "5",
        "JVSPATIAL_LOG_DB_TYPE": "json",
        "JVAGENT_HOST": "127.0.0.1",
        "JVAGENT_PORT": str(api),
        "JVSPATIAL_CORS_ORIGINS": f"http://127.0.0.1:{ui}",
        "PYDANTIC_AI_NO_BANNER": "1",
    }
    if group == "proactive":
        environment["JVSPATIAL_SCHEDULER_ENABLED"] = "true"
    if group == "failure-recovery" and implementation == "native":
        environment["OPENAI_BASE_URL"] = "http://127.0.0.1:9133/v1"
    if group == "artifact":
        environment.update(
            JVAGENT_PUBLIC_BASE_URL=f"http://127.0.0.1:{api}",
            JVSPATIAL_FILE_STORAGE_PROVIDER="local",
            JVSPATIAL_FILES_ROOT_PATH=str(directory / "files"),
        )
    path = directory / ".env"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        # JSON quoting preserves whitespace/newlines without shell expansion.
        for name, value in environment.items():
            stream.write(f"{name}={json.dumps(value, ensure_ascii=False)}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("implementation", choices=["legacy", "native"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--key-env", type=Path, required=True)
    parser.add_argument("--dsn-file", type=Path, required=True)
    parser.add_argument(
        "--group",
        choices=(
            "conversation",
            "retrieval",
            "visitor",
            "mcp",
            "interview",
            "research",
            "artifact",
            "long-context",
            "delegation",
            "failure-recovery",
            "proactive",
        ),
        default="conversation",
    )
    parser.add_argument(
        "--match-chat-transport",
        action="store_true",
        help="Use OpenAI Chat Completions on both conversation fixtures",
    )
    parser.add_argument(
        "--reserve-first-request-timeout",
        action="store_true",
        help="Enable the native timeout reserve for a new recovery qualification",
    )
    args = parser.parse_args()
    create_fixture(
        args.directory,
        args.implementation,
        args.key_env,
        args.dsn_file,
        group=args.group,
        match_chat_transport=args.match_chat_transport,
        reserve_first_request_timeout=args.reserve_first_request_timeout,
    )
    print(
        f"Created {args.implementation} fixture at {args.directory}; credentials are in its private .env"
    )


if __name__ == "__main__":
    main()
