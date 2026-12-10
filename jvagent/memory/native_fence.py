"""PostgreSQL ownership for graph writes made by an admitted native turn."""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from jvspatial import graph_transaction
from jvspatial.core.context import get_default_context

_COLLECTION = "native_turn_fences"
logger = logging.getLogger(__name__)


class NativeFenceUnavailable(RuntimeError):
    """Storage or ownership cannot be proved for the native turn."""


def native_pg_fencing_enabled() -> bool:
    """Return whether the operator enabled the PostgreSQL graph-write fence."""
    return os.getenv("JVAGENT_NATIVE_PG_FENCING", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def native_fence_database(database: Any = None) -> Any:
    """Resolve the pinned atomic PostgreSQL backend through graph wrappers."""
    from jvspatial.db.postgres import PostgresDB

    if database is None:
        database = get_default_context().database
    seen: set[int] = set()
    while database is not None and id(database) not in seen:
        if isinstance(database, PostgresDB):
            return database
        seen.add(id(database))
        database = getattr(database, "inner", None)
    raise NativeFenceUnavailable("Native graph fencing requires PostgreSQL")


@dataclass(frozen=True)
class NativeTurnFence:
    """A server-owned conversation generation and its unshared claim token."""

    database: Any
    conversation_id: str
    generation: int
    claim_id: str

    def selector(self) -> dict[str, Any]:
        """Return the exact predicates used by writes and release."""
        return {
            "id": self.conversation_id,
            "generation": self.generation,
            "owner.claim_id": self.claim_id,
        }

    async def assert_owned(self, database: Any) -> None:
        """Confirm ownership and hold its row lock on the caller's transaction."""
        row = await database.find_one_and_update(
            _COLLECTION, self.selector(), {"$set": {"generation": self.generation}}
        )
        if row is None:
            raise NativeFenceUnavailable("Native turn has lost graph ownership")

    async def save(self, entity: Any) -> Any:
        """Flush one graph write before returning to the SDK or host."""
        async with graph_transaction(self.database) as context:
            await self.assert_owned(context.database)
            await context.save(entity)
        return entity


_active: ContextVar[NativeTurnFence | None] = ContextVar(
    "native_pg_turn_fence", default=None
)


def current_native_fence() -> NativeTurnFence | None:
    """Return the ownership permit inherited by this turn's SDK tasks."""
    return _active.get()


def require_native_turn_fence(conversation_id: str) -> NativeTurnFence | None:
    """Require a host-issued permit before an opted-in foreground SDK run."""
    fence = current_native_fence()
    if native_pg_fencing_enabled() and (
        fence is None or fence.conversation_id != conversation_id
    ):
        raise NativeFenceUnavailable(
            "Native foreground execution requires graph ownership"
        )
    return fence


async def _claim(database: Any, conversation_id: str) -> NativeTurnFence:
    from jvagent.core.execution_owner import (
        native_worker_metadata,
        require_dead_native_owner,
    )

    await database.insert_if_absent(
        _COLLECTION,
        {"id": conversation_id, "generation": 0, "owner": None},
    )
    # Use a transaction read so that storage wrappers cannot supply cached claims.
    async with graph_transaction(database) as context:
        row = await context.database.get(_COLLECTION, conversation_id)
        if (
            row is None
            or type(row.get("generation")) is not int
            or row["generation"] < 0
        ):
            raise NativeFenceUnavailable("Native ownership record is invalid")
        prior = row.get("owner")
        selector: dict[str, Any] = {
            "id": conversation_id,
            "generation": row["generation"],
        }
        if prior is None:
            selector["owner"] = None
        else:
            if not isinstance(prior, dict) or not prior.get("claim_id"):
                raise NativeFenceUnavailable("Native ownership record is invalid")
            try:
                require_dead_native_owner(prior)
            except ValueError as error:
                raise NativeFenceUnavailable(
                    "The previous native worker still owns this conversation or its exit could not be verified"
                ) from error
            selector["owner.claim_id"] = prior["claim_id"]
        claim_id = uuid.uuid4().hex
        updated = await context.database.find_one_and_update(
            _COLLECTION,
            selector,
            {
                "$inc": {"generation": 1},
                "$set": {"owner": {**native_worker_metadata(), "claim_id": claim_id}},
            },
        )
        if updated is None:
            raise NativeFenceUnavailable(
                "Conversation ownership changed during admission"
            )
        return NativeTurnFence(
            database, conversation_id, updated["generation"], claim_id
        )


@asynccontextmanager
async def native_turn_fence(
    conversation_id: str,
) -> AsyncIterator[NativeTurnFence | None]:
    """Admit the request or fail before registering another SDK run."""
    if not native_pg_fencing_enabled():
        yield None
        return
    current = _active.get()
    if current is not None:
        if current.conversation_id != conversation_id:
            raise NativeFenceUnavailable("Native graph ownership cannot change scope")
        yield current
        return
    database = native_fence_database()
    fence = await _claim(database, conversation_id)
    token = _active.set(fence)
    try:
        yield fence
    finally:
        _active.reset(token)
        try:
            await database.find_one_and_update(
                _COLLECTION, fence.selector(), {"$set": {"owner": None}}
            )
        except Exception as error:
            # Keep the previous owner recorded if release could not be proven.
            logger.error(
                "native_graph_fence_release_unconfirmed: %s", type(error).__name__
            )


class NativeFencedSaveMixin:
    """Run immediate and deferred foreground graph saves through active ownership."""

    async def save(self: Any) -> Any:
        """Fence Conversation and Interaction receipts in a qualified request."""
        fence = _active.get()
        if fence is None:
            if self._native_fenced:
                raise NativeFenceUnavailable(
                    "Native graph write requires its turn scope"
                )
            return await super().save()  # type: ignore[misc]
        conversation_id = getattr(self, "conversation_id", self.id)
        if conversation_id != fence.conversation_id:
            raise NativeFenceUnavailable(
                "Native graph write crossed conversation scope"
            )
        result = await fence.save(self)
        self._native_fenced = True
        return result
