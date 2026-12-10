"""Durable native browser publication and qualified adapter receipts."""

from hashlib import sha256
from typing import Any

from jvagent.action.response.message import ResponseMessage
from jvagent.action.response.policy import is_bound_native_run


def _delivery_intent(interaction: Any, channel: str) -> dict[str, Any] | None:
    if getattr(interaction, "channel", None) != channel or not is_bound_native_run(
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
        or delivery.get("channel") != channel
        or delivery.get("message_id") != f"o.ResponseMessage.{run['run_id']}"
    ):
        return None
    return delivery


def _store_receipt(
    interaction: Any,
    message: ResponseMessage,
    *,
    original_content: str,
    field: str,
    provider_details: dict[str, Any] | None = None,
) -> bool:
    delivery = _delivery_intent(interaction, message.channel)
    if (
        delivery is None
        or interaction.native_run.get("status") != "pending_delivery"
        or field in delivery
        or bool(interaction.response)
        or interaction.native_run.get("output") != original_content
        or not message.content
        or message.id != delivery["message_id"]
        or message.interaction_id != interaction.id
        or message.user_id != interaction.user_id
        or message.session_id != interaction.session_id
    ):
        return False
    digest = sha256(message.content.encode("utf-8")).hexdigest()
    value = (
        digest
        if provider_details is None
        else {**provider_details, "content_sha256": digest}
    )
    interaction.native_run = {
        **interaction.native_run,
        "delivery": {
            **delivery,
            field: value,
        },
    }
    return True


def record_web_delivery(
    interaction: Any, message: ResponseMessage, *, original_content: str
) -> bool:
    """Bind the filtered message to the pending output before saving both."""
    return message.channel == "default" and _store_receipt(
        interaction,
        message,
        original_content=original_content,
        field="web_commit_sha256",
    )


def _complete_whatsapp_acceptance(
    content: Any, message_ids: Any, chunk_size: Any
) -> bool:
    return (
        isinstance(content, str)
        and bool(content)
        and type(chunk_size) is int
        and chunk_size > 0
        and isinstance(message_ids, (tuple, list))
        and bool(message_ids)
        and len(message_ids) == (len(content) + chunk_size - 1) // chunk_size
        and all(
            isinstance(value, str)
            and 1 <= len(value) <= 512
            and all(33 <= ord(char) <= 126 for char in value)
            for value in message_ids
        )
        and len(set(message_ids)) == len(message_ids)
    )


def record_transport_delivery(
    interaction: Any, message: ResponseMessage, *, original_content: str
) -> bool:
    """Bind the complete provider acknowledgement to this pending reply."""
    receipt = message.transport_acceptance
    if (
        message.channel != "whatsapp"
        or receipt is None
        or receipt.provider != "meta"
        or not _complete_whatsapp_acceptance(
            message.content, receipt.message_ids, receipt.chunk_size
        )
    ):
        return False
    return _store_receipt(
        interaction,
        message,
        original_content=original_content,
        field="transport_acceptance",
        provider_details={
            "provider": receipt.provider,
            "message_ids": list(receipt.message_ids),
            "chunk_size": receipt.chunk_size,
        },
    )


def _matches_published_response(interaction: Any, digest: Any) -> bool:
    response = getattr(interaction, "response", None)
    return bool(
        isinstance(response, str)
        and response
        and interaction.has_emitted()
        and digest == sha256(response.encode("utf-8")).hexdigest()
    )


def has_durable_web_delivery(interaction: Any) -> bool:
    """Verify the graph-published bytes before allowing interrupted readback."""
    delivery = _delivery_intent(interaction, "default")
    return delivery is not None and _matches_published_response(
        interaction, delivery.get("web_commit_sha256")
    )


def has_durable_transport_delivery(interaction: Any) -> bool:
    """Verify Meta accepted every part of the published WhatsApp reply."""
    delivery = _delivery_intent(interaction, "whatsapp")
    receipt = delivery.get("transport_acceptance") if delivery is not None else None
    return (
        isinstance(receipt, dict)
        and receipt.get("provider") == "meta"
        and _complete_whatsapp_acceptance(
            getattr(interaction, "response", None),
            receipt.get("message_ids"),
            receipt.get("chunk_size"),
        )
        and _matches_published_response(interaction, receipt.get("content_sha256"))
    )
