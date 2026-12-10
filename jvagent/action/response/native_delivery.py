"""Durable publication receipts for native responses served by browser readback."""

from hashlib import sha256
from typing import Any

from jvagent.action.response.message import ResponseMessage
from jvagent.action.response.policy import is_bound_native_run


def _web_intent(interaction: Any) -> dict[str, Any] | None:
    if getattr(interaction, "channel", None) != "default" or not is_bound_native_run(
        interaction
    ):
        return None
    run = interaction.native_run
    delivery = run.get("delivery")
    if (
        run.get("usage_complete") is not True
        or run.get("status")
        not in ("pending_delivery", "delivery_unknown", "delivered")
        or not isinstance(run.get("output"), str)
        or not isinstance(delivery, dict)
        or type(delivery.get("version")) is not int
        or delivery.get("version") != 1
        or delivery.get("channel") != "default"
        or delivery.get("message_id") != f"o.ResponseMessage.{run['run_id']}"
    ):
        return None
    return delivery


def record_web_delivery(
    interaction: Any, message: ResponseMessage, *, original_content: str
) -> bool:
    """Bind the filtered message to the pending output before saving both."""
    delivery = _web_intent(interaction)
    if (
        delivery is None
        or interaction.native_run.get("status") != "pending_delivery"
        or "web_commit_sha256" in delivery
        or bool(interaction.response)
        or interaction.native_run.get("output") != original_content
        or not message.content
        or message.channel != "default"
        or message.id != delivery["message_id"]
        or message.interaction_id != interaction.id
        or message.user_id != interaction.user_id
        or message.session_id != interaction.session_id
    ):
        return False
    interaction.native_run = {
        **interaction.native_run,
        "delivery": {
            **delivery,
            "web_commit_sha256": sha256(message.content.encode("utf-8")).hexdigest(),
        },
    }
    return True


def has_durable_web_delivery(interaction: Any) -> bool:
    """Verify the graph-published bytes before allowing interrupted readback."""
    delivery = _web_intent(interaction)
    response = getattr(interaction, "response", None)
    return bool(
        delivery is not None
        and isinstance(response, str)
        and response
        and interaction.has_emitted()
        and delivery.get("web_commit_sha256")
        == sha256(response.encode("utf-8")).hexdigest()
    )
