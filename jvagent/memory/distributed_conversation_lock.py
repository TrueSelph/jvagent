"""Cross-process locks for conversation-scoped graph mutations.

``MemoryLockManager`` only serializes coroutines within a single Python process.
For AWS Lambda and other multi-worker deployments, set one of:

- ``JVAGENT_CONVERSATION_LOCK_REDIS_URL`` — Redis ``SET NX`` lease (recommended).
- ``JVAGENT_CONVERSATION_LOCK_DYNAMODB_TABLE`` — DynamoDB conditional Put/Delete
  (requires ``boto3``, table with string partition key ``lock_key``).

If neither is configured, falls back to :class:`~jvagent.memory.lock_manager.MemoryLockManager`.
If either backend is configured but its client dependency is missing, lock
acquisition fails closed instead of silently downgrading to a process-local lock.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Awaitable, Callable, Optional, Tuple

logger = logging.getLogger(__name__)

# Holder = (conversation_id, holding-task-identity). The task identity MUST be
# part of the guard: ``jvspatial.create_task`` copies the current contextvar
# context into the child task, so a background task spawned while the turn holds
# the lock would otherwise inherit ``_lock_holder`` and the reentrancy check
# would report the lock as held — letting that background task (e.g. a
# run_in_background=True action, or Agent.send_proactive_message) mutate the
# interaction chain with NO lock, concurrently with the live turn. Binding the
# holder to the task that acquired it means an inheriting child task (different
# task) does not satisfy the guard and acquires the lock properly, while genuine
# same-task reentrancy still short-circuits. AUDIT-memory HIGH (C8).
_lock_holder: contextvars.ContextVar[Optional[Tuple[str, int]]] = (
    contextvars.ContextVar("conversation_mutation_lock_holder", default=None)
)


def _current_task_id() -> Optional[int]:
    """id() of the running asyncio Task, or None outside a task context."""
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return None
    return id(task) if task is not None else None


def holds_conversation_mutation_lock(conversation_id: str) -> bool:
    """Return True when the CURRENT task already holds *conversation_id*'s turn lock.

    Task-aware: a holder inherited by a child task via context copy does not
    count — only the task that actually acquired the lock does.
    """
    held = _lock_holder.get()
    if held is None:
        return False
    cid, task_id = held
    return cid == conversation_id and task_id == _current_task_id()


_REDIS_URL_ENV = "JVAGENT_CONVERSATION_LOCK_REDIS_URL"
_REDIS_TTL_ENV = "JVAGENT_CONVERSATION_LOCK_TTL_SECONDS"
_DYNAMO_TABLE_ENV = "JVAGENT_CONVERSATION_LOCK_DYNAMODB_TABLE"
_DYNAMO_TTL_ENV = "JVAGENT_CONVERSATION_LOCK_DYNAMODB_TTL_SECONDS"
_LOCK_PREFIX = "jvagent:conversation:"


def _redis_url() -> Optional[str]:
    url = os.environ.get(_REDIS_URL_ENV, "").strip()
    return url or None


def _dynamo_table() -> Optional[str]:
    name = os.environ.get(_DYNAMO_TABLE_ENV, "").strip()
    return name or None


def _lock_ttl_seconds() -> int:
    try:
        return max(5, int(os.environ.get(_REDIS_TTL_ENV, "45")))
    except ValueError:
        return 45


def _dynamo_ttl_seconds() -> int:
    try:
        return max(5, int(os.environ.get(_DYNAMO_TTL_ENV, "45")))
    except ValueError:
        return 45


def _lease_renew_interval(ttl: int) -> float:
    """Heartbeat interval that renews the lease well before it expires.

    A whole orchestrator turn runs inside the lease, and multi-step turns
    routinely exceed the 45s TTL — without renewal the lease lapses mid-turn and
    a second worker acquires it, running concurrently and forking the interaction
    chain. Renewing at ~ttl/3 gives two renewals per TTL window before expiry.
    AUDIT-memory HIGH (C7).
    """
    return max(1.0, ttl / 3.0)


async def _run_lease_heartbeat(
    renew: Callable[[], Awaitable[Optional[bool]]],
    interval: float,
    conversation_id: str,
    *,
    ttl: Optional[float] = None,
    owner_task: Optional["asyncio.Task[Any]"] = None,
) -> None:
    """Renew a lease and cancel its owner before ownership can become uncertain.

    ``renew`` may return ``False`` when the backend proves this token no longer
    owns the lease. ``None`` remains a successful result for backends whose
    renewal API has no return value. Transient failures are retried, but only
    until the last confirmed lease renewal approaches expiry.
    """
    last_success = asyncio.get_running_loop().time()
    while True:
        await asyncio.sleep(interval)
        try:
            remaining = None
            if ttl is not None:
                remaining = (
                    ttl - interval - (asyncio.get_running_loop().time() - last_success)
                )
                if remaining <= 0:
                    raise TimeoutError("lease renewal safety deadline reached")
            if remaining is None:
                renewed = await renew()
            else:
                # Keep renewal in this task: wait_for can lose cancellation
                # racing a completed child result on supported Python 3.11.
                async with asyncio.timeout(remaining):
                    renewed = await renew()
            if renewed is False:
                logger.error("distributed lease lost for %s", conversation_id)
                if owner_task is not None and not owner_task.done():
                    owner_task.cancel("conversation lock lease lost")
                return
            last_success = asyncio.get_running_loop().time()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug(
                "distributed lease renew failed for %s (%s)",
                conversation_id,
                type(exc).__name__,
            )
            if ttl is not None and asyncio.get_running_loop().time() - last_success >= (
                ttl - interval
            ):
                logger.error(
                    "distributed lease renewal deadline exceeded for %s",
                    conversation_id,
                )
                if owner_task is not None and not owner_task.done():
                    owner_task.cancel(
                        "conversation lock lease renewal deadline exceeded"
                    )
                return


_REQUIRE_DISTRIBUTED_LOCK_ENV = "JVAGENT_REQUIRE_DISTRIBUTED_CONVERSATION_LOCK"


def distributed_conversation_lock_required() -> bool:
    return os.environ.get(_REQUIRE_DISTRIBUTED_LOCK_ENV, "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def warn_missing_distributed_conversation_lock() -> None:
    """Warn when serverless mode runs without a cross-process conversation lock."""
    try:
        from jvspatial import is_serverless_mode
    except ImportError:
        return
    if not is_serverless_mode():
        return
    if _redis_url() or _dynamo_table():
        return
    logger.warning(
        "PRODUCTION SAFETY: serverless mode without %s or %s — concurrent "
        "invocations do not share conversation locks and may fork interaction "
        "chains. Configure Redis or DynamoDB for multi-worker deployments, or "
        "set %s=true to fail fast at startup.",
        _REDIS_URL_ENV,
        _DYNAMO_TABLE_ENV,
        _REQUIRE_DISTRIBUTED_LOCK_ENV,
    )


def enforce_distributed_conversation_lock_if_required() -> None:
    """Fail startup when serverless requires a cross-process conversation lock."""
    if not distributed_conversation_lock_required():
        warn_missing_distributed_conversation_lock()
        return
    try:
        from jvspatial import is_serverless_mode
    except ImportError:
        return
    if not is_serverless_mode():
        return
    if _redis_url() or _dynamo_table():
        return
    raise RuntimeError(
        f"{_REQUIRE_DISTRIBUTED_LOCK_ENV} is set but neither "
        f"{_REDIS_URL_ENV} nor {_DYNAMO_TABLE_ENV} is configured — "
        "multi-worker serverless deployments must use Redis or DynamoDB "
        "conversation locks."
    )


@asynccontextmanager
async def conversation_mutation_lock(conversation_id: str) -> AsyncIterator[None]:
    """Serialize ``add_interaction`` / chain updates for *conversation_id* cluster-wide."""
    if holds_conversation_mutation_lock(conversation_id):
        yield
        return

    token = _lock_holder.set((conversation_id, _current_task_id()))
    try:
        redis_url = _redis_url()
        if redis_url:
            async with _redis_conversation_lock(conversation_id, redis_url):
                yield
            return

        dynamo_table = _dynamo_table()
        if dynamo_table:
            async with _dynamo_conversation_lock(conversation_id, dynamo_table):
                yield
            return

        from jvagent.memory.lock_manager import get_conversation_lock_manager

        lock_mgr = get_conversation_lock_manager()
        lock = await lock_mgr.acquire(conversation_id)
        async with lock:
            yield
    finally:
        _lock_holder.reset(token)


@asynccontextmanager
async def _redis_conversation_lock(
    conversation_id: str, redis_url: str
) -> AsyncIterator[None]:
    try:
        import redis.asyncio as redis  # type: ignore[import-untyped]
    except ImportError:
        raise RuntimeError(
            f"{_REDIS_URL_ENV} is configured but redis>=5 is unavailable; "
            "install the Redis client or remove the distributed-lock setting"
        )

    ttl = _lock_ttl_seconds()
    key = f"{_LOCK_PREFIX}{conversation_id}"
    token = str(uuid.uuid4())
    client = redis.from_url(redis_url, decode_responses=True)
    unlock_script = """
    if redis.call("get", KEYS[1]) == ARGV[1] then
        return redis.call("del", KEYS[1])
    else
        return 0
    end
    """
    # Renew (extend the TTL) only while we still hold it — compare-and-expire.
    renew_script = """
    if redis.call("get", KEYS[1]) == ARGV[1] then
        return redis.call("expire", KEYS[1], ARGV[2])
    else
        return 0
    end
    """

    # AUDIT-memory HIGH-05: bounded wait + exponential backoff + heartbeat
    # logs. Unbounded polling lets a poisoned holder block every other
    # request until its TTL expires.
    max_wait = max(ttl + 5, 60)
    start = asyncio.get_event_loop().time()
    delay = 0.05
    attempt = 0
    heartbeat: Optional["asyncio.Task[None]"] = None
    try:
        while True:
            acquired = await client.set(name=key, value=token, nx=True, ex=ttl)
            if acquired:
                break
            elapsed = asyncio.get_event_loop().time() - start
            if elapsed >= max_wait:
                raise TimeoutError(
                    f"Redis conversation lock for {conversation_id} not "
                    f"acquired within {max_wait}s"
                )
            attempt += 1
            if attempt % 20 == 0:
                logger.warning(
                    "Still waiting on redis conversation lock for %s "
                    "(elapsed=%.1fs of %.1fs)",
                    conversation_id,
                    elapsed,
                    max_wait,
                )
            await asyncio.sleep(delay)
            delay = min(delay * 1.5, 0.5)

        async def _renew() -> bool:
            return bool(await client.eval(renew_script, 1, key, token, str(ttl)))

        heartbeat = asyncio.create_task(
            _run_lease_heartbeat(
                _renew,
                _lease_renew_interval(ttl),
                conversation_id,
                ttl=ttl,
                owner_task=asyncio.current_task(),
            )
        )
        yield
    finally:
        if heartbeat is not None:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
        try:
            await client.eval(unlock_script, 1, key, token)
        except Exception as exc:
            # Redis client exception ``repr`` can echo the connection URL
            # (with credentials) when configured that way. Log only the
            # exception type to keep credentials out of the operator log.
            logger.debug(
                "Redis lock release failed for %s (%s)",
                conversation_id,
                type(exc).__name__,
            )
        try:
            await client.close()
        except Exception:
            pass


@asynccontextmanager
async def _dynamo_conversation_lock(
    conversation_id: str, table_name: str
) -> AsyncIterator[None]:
    try:
        import boto3  # type: ignore[import-untyped]
        from botocore.exceptions import ClientError  # type: ignore[import-untyped]
    except ImportError:
        raise RuntimeError(
            f"{_DYNAMO_TABLE_ENV} is configured but boto3 is unavailable; "
            "install boto3 or remove the distributed-lock setting"
        )

    ttl_sec = _dynamo_ttl_seconds()
    lock_key = f"conversation:{conversation_id}"
    token = str(uuid.uuid4())
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    # One client per acquisition — creating a boto3 client on every poll
    # iteration (and again on release) pays full session/endpoint setup
    # dozens of times under contention. boto3 clients are thread-safe, so
    # sharing it across the to_thread hops below is fine.
    client = boto3.client("dynamodb", region_name=region or None)

    def try_acquire() -> bool:
        now = int(time.time())
        expires = now + ttl_sec
        try:
            client.put_item(
                TableName=table_name,
                Item={
                    "lock_key": {"S": lock_key},
                    "holder": {"S": token},
                    "expires_at": {"N": str(expires)},
                },
                ConditionExpression=(
                    "attribute_not_exists(lock_key) OR expires_at < :now"
                ),
                ExpressionAttributeValues={":now": {"N": str(now)}},
            )
            return True
        except ClientError as e:
            if (
                e.response.get("Error", {}).get("Code")
                != "ConditionalCheckFailedException"
            ):
                raise
            return False

    def release() -> None:
        try:
            client.delete_item(
                TableName=table_name,
                Key={"lock_key": {"S": lock_key}},
                ConditionExpression="holder = :t",
                ExpressionAttributeValues={":t": {"S": token}},
            )
        except ClientError as e:
            if (
                e.response.get("Error", {}).get("Code")
                != "ConditionalCheckFailedException"
            ):
                # AWS error responses may echo request IDs / partial creds.
                # Log only the error code to keep them out of operator logs.
                code = e.response.get("Error", {}).get("Code", "Unknown")
                logger.debug(
                    "DynamoDB lock release failed for %s (%s)",
                    conversation_id,
                    code,
                )

    def renew() -> bool:
        # Extend expires_at only while we still hold it (holder == token).
        now = int(time.time())
        try:
            client.update_item(
                TableName=table_name,
                Key={"lock_key": {"S": lock_key}},
                UpdateExpression="SET expires_at = :e",
                ConditionExpression="holder = :t",
                ExpressionAttributeValues={
                    ":e": {"N": str(now + ttl_sec)},
                    ":t": {"S": token},
                },
            )
        except ClientError as exc:
            if (
                exc.response.get("Error", {}).get("Code")
                == "ConditionalCheckFailedException"
            ):
                return False
            raise
        return True

    # AUDIT-memory HIGH-05: same bounded wait + backoff as the Redis path.
    dyn_max_wait = max(ttl_sec + 5, 60)
    dyn_start = asyncio.get_event_loop().time()
    dyn_delay = 0.05
    dyn_attempt = 0
    heartbeat: Optional["asyncio.Task[None]"] = None
    try:
        while True:
            ok = await asyncio.to_thread(try_acquire)
            if ok:
                break
            elapsed = asyncio.get_event_loop().time() - dyn_start
            if elapsed >= dyn_max_wait:
                raise TimeoutError(
                    f"DynamoDB conversation lock for {conversation_id} not "
                    f"acquired within {dyn_max_wait}s"
                )
            dyn_attempt += 1
            if dyn_attempt % 20 == 0:
                logger.warning(
                    "Still waiting on DynamoDB conversation lock for %s "
                    "(elapsed=%.1fs of %.1fs)",
                    conversation_id,
                    elapsed,
                    dyn_max_wait,
                )
            await asyncio.sleep(dyn_delay)
            dyn_delay = min(dyn_delay * 1.5, 0.5)

        async def _renew() -> bool:
            return await asyncio.to_thread(renew)

        heartbeat = asyncio.create_task(
            _run_lease_heartbeat(
                _renew,
                _lease_renew_interval(ttl_sec),
                conversation_id,
                ttl=ttl_sec,
                owner_task=asyncio.current_task(),
            )
        )
        yield
    finally:
        if heartbeat is not None:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
        await asyncio.to_thread(release)
