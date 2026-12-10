"""LeadRecord persistence — flat YAML on anchor node + narrative section children."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, ClassVar, Dict, List, Optional

from jvspatial.core import Node
from jvspatial.core.annotations import attribute, compound_index

from jvagent.memory.lock_manager import get_user_lock_manager

if TYPE_CHECKING:
    from jvagent.memory.user import User

logger = logging.getLogger(__name__)

#: No default field vocabulary: the skill spec is the only source of field
#: names. A record created without an explicit list carries no required fields.
DEFAULT_REQUIRED_FIELDS: List[str] = []
_NATIVE_RECEIPT_KEY = "_leadgen_native_capture_receipt"
_SYNC_RECEIPTS_KEY = "_leadgen_destination_receipts"
_PRIVATE_FRONTMATTER = (_NATIVE_RECEIPT_KEY, _SYNC_RECEIPTS_KEY)


async def lead_profile_lock(user: User) -> asyncio.Lock:
    return await get_user_lock_manager().acquire(
        f"lead-profile:{getattr(user, 'id', user.user_id)}"
    )


@compound_index(
    [("user_node_id", 1), ("category", 1)],
    name="user_node_category",
    unique=True,
    partial_filter_expression={
        "context.user_node_id": {"$gt": ""},
        "context.category": {"$gt": ""},
    },
)
class LeadRecordNode(Node):
    """Narrative section (conversation summaries, notes, etc.)."""

    __entity_name__: ClassVar[Optional[str]] = "LeadProfileNode"

    # Not ``indexed=True``: a single-field index on ``context.user_node_id``
    # would take the same auto-generated name as LeadRecord's *unique* index on
    # the same field, and the two entities would fight over one physical index
    # (the section node's save then REPLACEs the anchor row). The compound
    # ``user_node_category`` index below leads with ``user_node_id``, so
    # section lookups stay indexed without the collision.
    user_node_id: str = attribute(default="")
    user_id: str = attribute(indexed=True, default="")
    category: str = attribute(indexed=True, default="")
    title: str = attribute(default="")
    content: str = attribute(default="")
    updated_at: Optional[datetime] = attribute(default=None)
    created_at: datetime = attribute(default_factory=lambda: datetime.now(timezone.utc))

    def is_empty(self) -> bool:
        return not self.content or not self.content.strip()

    async def update_content(self, new_content: str) -> bool:
        new_content = new_content.strip()
        if new_content == (self.content or "").strip():
            return False
        self.content = new_content
        self.updated_at = datetime.now(timezone.utc)
        await self.save()
        return True


class LeadRecord(Node):
    """Lead anchor: structured fields in yaml_frontmatter, narrative in child nodes."""

    __entity_name__: ClassVar[Optional[str]] = "LeadProfile"

    # Unique per user, but the partial filter MUST scope to this entity.
    # ``LeadRecordNode`` (entity ``LeadProfileNode``) also stores
    # ``context.user_node_id``; without ``entity == "LeadProfile"`` the two
    # share one physical unique index and the section node's save REPLACEs the
    # anchor row via ``INSERT OR REPLACE``, wiping ``yaml_frontmatter`` to ``{}``.
    # (Same shape as ConversationHealthState's ``conversation_health_state_agent``.)
    user_node_id: str = attribute(
        indexed=True,
        index_unique=True,
        index_partial_filter_expression={
            "entity": "LeadProfile",
            "context.user_node_id": {"$gt": ""},
        },
        default="",
    )
    user_id: str = attribute(indexed=True, default="")
    status: str = attribute(default="active")
    enrichment_status: str = attribute(default="none")
    native_capture_receipt: str = attribute(default="")
    yaml_frontmatter: str = attribute(default="{}")
    required_fields: str = attribute(default="")
    missing_fields: str = attribute(default="")
    score: Optional[int] = attribute(default=None)
    last_updated: Optional[datetime] = attribute(default=None)
    created_at: datetime = attribute(default_factory=lambda: datetime.now(timezone.utc))

    def _load_frontmatter(self) -> Dict[str, Any]:
        try:
            data = json.loads(self.yaml_frontmatter or "{}")
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    def get_yaml(self) -> Dict[str, Any]:
        data = self._load_frontmatter()
        for key in _PRIVATE_FRONTMATTER:
            data.pop(key, None)
        return data

    def get_sync_receipts(self) -> Any:
        return self._load_frontmatter().get(_SYNC_RECEIPTS_KEY, {})

    async def set_sync_receipts(self, receipts: dict[str, dict[str, str]]) -> None:
        data = self._load_frontmatter()
        data[_SYNC_RECEIPTS_KEY] = receipts
        self.yaml_frontmatter = json.dumps(data, indent=2, default=str)
        await self.save()

    def get_native_capture_receipt(self) -> Optional[str]:
        data = self._load_frontmatter()
        receipt = data.get(_NATIVE_RECEIPT_KEY, self.native_capture_receipt)
        if not isinstance(receipt, str) or not re.fullmatch(r"[0-9a-f]{64}", receipt):
            return None
        if self.native_capture_receipt and self.native_capture_receipt != receipt:
            return None
        return receipt

    async def set_yaml(self, data: Dict[str, Any]) -> None:
        data = {
            key: value for key, value in data.items() if key not in _PRIVATE_FRONTMATTER
        }
        current = self._load_frontmatter()
        for key in _PRIVATE_FRONTMATTER:
            if key in current:
                data[key] = current[key]
        self.yaml_frontmatter = json.dumps(data, indent=2, default=str)
        self.last_updated = datetime.now(timezone.utc)
        await self.save()

    def _get_list_field(self, attr_name: str) -> List[str]:
        raw = getattr(self, attr_name, "") or ""
        if not raw:
            return []
        return [s.strip() for s in raw.split(",") if s.strip()]

    def get_required_fields(self) -> List[str]:
        fields = self._get_list_field("required_fields")
        return fields or list(DEFAULT_REQUIRED_FIELDS)

    def get_missing_fields(self) -> List[str]:
        required = self.get_required_fields()
        data = self.get_yaml()
        missing: List[str] = []
        for field in required:
            if field not in data:
                missing.append(field)
                continue
            val = data.get(field)
            if val is None or (isinstance(val, str) and not str(val).strip()):
                missing.append(field)
        return missing

    async def update_state(self, updates: Dict[str, Any]) -> bool:
        """Merge underscore-only state keys without marking the lead changed.

        ``update_yaml`` sets ``changed=True`` for every underscore key, which
        would drive an auto-sync and a "Set:" summary line on a turn that saved
        no lead field. State bookkeeping must not do that.
        """
        current = self.get_yaml()
        merged = dict(current)
        for key, value in updates.items():
            if str(key).startswith("_"):
                merged[key] = value
        if merged == current:
            return False
        await self.set_yaml(merged)
        return False

    async def update_yaml(
        self, updates: Dict[str, Any], *, native_capture_receipt: Optional[str] = None
    ) -> bool:
        current = self._load_frontmatter()
        changed = False
        for key, value in updates.items():
            if key in _PRIVATE_FRONTMATTER:
                continue
            if key.startswith("_"):
                current[key] = value
                changed = True
                continue
            if current.get(key) != value:
                current[key] = value
                changed = True
        if native_capture_receipt is not None:
            self.native_capture_receipt = native_capture_receipt
            # Older LeadRecord serializers preserve frontmatter during capture.
            current[_NATIVE_RECEIPT_KEY] = native_capture_receipt
        if changed or native_capture_receipt is not None:
            self.yaml_frontmatter = json.dumps(current, indent=2, default=str)
        if changed:
            self.last_updated = datetime.now(timezone.utc)
            missing = self.get_missing_fields()
            self.missing_fields = ", ".join(missing)
            total = len(self.get_required_fields())
            self.score = int(((total - len(missing)) / total) * 100) if total else 0
            if not missing:
                self.enrichment_status = "complete"
            elif len(missing) < total:
                self.enrichment_status = "partial"
            else:
                self.enrichment_status = "none"
        if changed or native_capture_receipt is not None:
            await self.save()
        return changed

    async def get_section(self, category: str) -> Optional[LeadRecordNode]:
        if self.user_node_id:
            return await LeadRecordNode.find_one(
                user_node_id=self.user_node_id, category=category
            )
        return await LeadRecordNode.find_one(user_id=self.user_id, category=category)

    async def get_or_create_section(
        self, category: str, title: Optional[str] = None
    ) -> LeadRecordNode:
        if not self.user_node_id:
            from jvagent.memory.user import User as UserNode

            owner = await self.node(direction="in", node=UserNode)
            if owner:
                self.user_node_id = owner.id
                await self.save()

        existing = await self.get_section(category)
        if existing:
            return existing

        resolved_title = title or category.replace("_", " ").title()
        node = await LeadRecordNode.create(
            user_node_id=self.user_node_id or "",
            user_id=self.user_id,
            category=category,
            title=resolved_title,
            content="",
            created_at=datetime.now(timezone.utc),
        )
        await self.connect(node)
        return node

    async def append_to_section(self, category: str, text: str) -> bool:
        node = await self.get_or_create_section(category)
        existing = node.content or ""
        separator = "\n\n" if existing else ""
        return await node.update_content(existing + separator + text.strip())

    async def log_conversation(self, entry: str) -> bool:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
        return await self.append_to_section(
            "conversation_log", f"[{now}] {entry.strip()}"
        )

    @classmethod
    async def get_for_user(cls, user: "User") -> Optional["LeadRecord"]:
        """Return the user's LeadRecord.

        Resolves by the indexed ``user_node_id`` first: that column is the
        authoritative key and keeps working even when the ``User -> LeadRecord``
        edge set has drifted (dangling edges from replaced rows, duplicate
        connections), which the graph traversal alone cannot see. Falls back to
        traversal only for legacy rows written before ``user_node_id`` was
        backfilled.
        """
        user_node_id = getattr(user, "id", None)
        if user_node_id:
            record = await cls.find_one(user_node_id=user_node_id)
            if record:
                return record
        legacy = await user.node(node=LeadRecord, direction="out")
        if legacy is not None and (
            (legacy.user_node_id and legacy.user_node_id != user.id)
            or (
                not legacy.user_node_id
                and legacy.user_id
                and legacy.user_id != user.user_id
            )
        ):
            raise ValueError("Lead profile ownership conflicts with its user edge")
        return legacy

    @classmethod
    async def get_or_create_for_user(
        cls, user: "User", required_fields: Optional[List[str]] = None
    ) -> "LeadRecord":
        field_list = (
            list(required_fields)
            if required_fields is not None
            else list(DEFAULT_REQUIRED_FIELDS)
        )
        fields_csv = ", ".join(field_list)

        existing = await cls.get_for_user(user)

        if existing:
            if not existing.user_node_id:
                existing.user_node_id = user.id
                await existing.save()
            current = existing._get_list_field("required_fields")
            if required_fields is not None and current != field_list:
                existing.required_fields = fields_csv
                missing = existing.get_missing_fields()
                existing.missing_fields = ", ".join(missing)
                total = len(field_list)
                existing.score = (
                    int(((total - len(missing)) / total) * 100) if total else 0
                )
                await existing.save()
            return existing

        # No match by key or edge. Re-check by the indexed key before creating:
        # a second create for the same ``user_node_id`` would REPLACE the live
        # row (unique index) and orphan its edges, losing captured fields.
        race = await cls.find_one(user_node_id=user.id)
        if race:
            return race

        record = await cls.create(
            user_node_id=user.id,
            user_id=user.user_id,
            required_fields=fields_csv,
            missing_fields=fields_csv,
            created_at=datetime.now(timezone.utc),
        )
        try:
            await user.connect(record)
        except Exception as exc:
            logger.warning("LeadRecord connect race for %s: %s", user.user_id, exc)
            found = await cls.find_one(user_node_id=user.id)
            if found:
                return found
        return record


# Backward-compatible aliases for existing graph rows
LeadProfile = LeadRecord
LeadProfileNode = LeadRecordNode
