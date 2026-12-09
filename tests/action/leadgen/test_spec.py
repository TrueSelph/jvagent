"""Tests for leadgen spec parsing."""

from pathlib import Path

from jvagent.action.leadgen.spec import (
    load_leadgen_spec_from_skill,
    parse_leadgen_spec,
)

EXAMPLE_SKILL = (
    Path(__file__).resolve().parents[3]
    / "jvagent"
    / "action"
    / "leadgen"
    / "examples"
    / "example_leadgen"
)


def test_parse_leadgen_spec_fields():
    spec = parse_leadgen_spec(
        {
            "title": "Test",
            "fields": [
                {"key": "name", "required": True, "validator": "person_name"},
                {"key": "email", "decline_value": "N/A"},
            ],
            "sync": {"mode": "manual", "min_fields": ["name"]},
        },
        source_dir="/tmp",
        default_name="test_leads",
    )
    assert spec.get_required_fields() == ["name"]
    assert spec.sync.mode == "manual"
    assert spec.get_field("email").decline_value == "N/A"


def test_load_example_leadgen_skill():
    spec = load_leadgen_spec_from_skill(EXAMPLE_SKILL)
    assert spec is not None
    assert spec.name == "example_leadgen"
    assert "name" in spec.field_keys()
    assert spec.sync.mode == "on_capture"


def test_field_question_label_is_optional_and_distinct_from_tool_key():
    from jvagent.action.leadgen.engine import next_ask_label
    from jvagent.action.leadgen.spec import fields_reference

    spec = parse_leadgen_spec(
        {
            "fields": [
                {"key": "contact_role", "label": "job title or role"},
                {"key": "project_location"},
            ]
        },
        source_dir="/tmp",
        default_name="labelled",
    )
    assert spec.get_field("contact_role").label == "job title or role"
    assert next_ask_label(spec, "contact_role") == "job title or role"
    assert next_ask_label(spec, "project_location") == "project location"
    assert next_ask_label(spec, None) is None
    assert fields_reference(spec)[0]["key"] == "contact_role"
    assert fields_reference(spec)[0]["label"] == "job title or role"
    assert "label" not in fields_reference(spec)[1]
