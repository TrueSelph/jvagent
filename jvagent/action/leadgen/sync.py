"""MCP sync engine for LeadGenAction."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timezone, tzinfo
from functools import partial
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from jvspatial import flush_deferred_entities

if TYPE_CHECKING:
    from .store import LeadRecord

logger = logging.getLogger(__name__)

DIGEST_KEY = "_leadgen_sync_digest"
LEGACY_DIGEST_KEY = "_lead_sync_mcp_DIGEST"
ACKNOWLEDGED = "previously acknowledged"
RECONCILE = "unconfirmed: destination requires reconciliation"
MarkWrite = Callable[[str, Dict[str, Any]], Awaitable[None]]


def _now_in_timezone(tz_name: str = "UTC") -> str:
    tz: tzinfo
    try:
        tz = ZoneInfo(str(tz_name or "UTC").strip() or "UTC")
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        tz = timezone.utc
    return datetime.now(tz).strftime("%Y-%m-%d %H:%M")


def compute_digest(data: Dict[str, Any]) -> str:
    """Digest of the lead's real fields.

    Internal, underscore-prefixed keys (notably the stored sync digest itself)
    are excluded — otherwise the digest changes the moment it is written back
    onto the profile, so the unchanged-data check never matches and every
    capture re-syncs (duplicate rows on append-style destinations).
    """
    fields = {k: v for k, v in data.items() if not k.startswith("_")}
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def get_stored_digest(profile_data: Dict[str, Any]) -> Optional[str]:
    return profile_data.get(DIGEST_KEY) or profile_data.get(LEGACY_DIGEST_KEY)


def substitute(
    val: Any,
    profile_data: Dict[str, Any],
    user_id: str,
    *,
    timezone_name: str = "UTC",
) -> Any:
    # Exclude internal, underscore-prefixed keys (e.g. the stored sync digest)
    # from every template — they are bookkeeping, not lead data, and must not
    # leak into a synced destination. Matches profile_keys/profile_row.
    public = {k: v for k, v in profile_data.items() if not k.startswith("_")}
    keys = sorted(public)
    values = {
        **public,
        "user_id": user_id,
        "last_updated": _now_in_timezone(timezone_name),
        "profile_json": public,
        "profile_keys": keys,
        "profile_row": [str(public[k]) for k in keys],
    }
    placeholder = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

    def render(template: Any) -> Any:
        if isinstance(template, list):
            return [render(item) for item in template]
        if isinstance(template, dict):
            return {key: render(item) for key, item in template.items()}
        if not isinstance(template, str):
            return template
        # Parse authored JSON containers before inserting data so field values
        # stay literal, even when they contain braces or JSON strings.
        if template.lstrip().startswith(("[", "{")):
            try:
                parsed = json.loads(template)
            except ValueError:
                pass
            else:
                if isinstance(parsed, (dict, list)):
                    return render(parsed)

        def replacement(match: re.Match) -> str:
            value = values.get(match[1])
            if isinstance(value, (dict, list)):
                return json.dumps(value, default=str)
            return "" if value is None else str(value)

        if template in ("{profile_json}", "{profile_keys}", "{profile_row}"):
            return values[template[1:-1]]
        return placeholder.sub(replacement, template)

    return render(val)


def sync_threshold_met(
    profile_data: Dict[str, Any],
    min_fields: List[str],
    require_any: List[str],
) -> bool:
    for field in min_fields:
        val = profile_data.get(field)
        if val is None or (isinstance(val, str) and not str(val).strip()):
            return False
    if require_any:
        for field in require_any:
            val = profile_data.get(field)
            if val is not None and str(val).strip():
                return True
        return False
    return True


async def sync_to_destinations(
    action: Any,
    destinations: List[Dict[str, Any]],
    profile_data: Dict[str, Any],
    user_id: str,
    *,
    timezone_name: str = "UTC",
    record: LeadRecord | None = None,
) -> Tuple[Dict[str, str], bool]:
    if not destinations:
        return {}, False

    digest = compute_digest(profile_data)
    stored = record.get_sync_receipts() if record is not None else {}
    if stored == {} and digest == get_stored_digest(profile_data):
        # Old stamps may mean some destination acknowledged. Preserve replay
        # suppression without treating them as per-destination evidence.
        return {"_digest": "unchanged"}, False
    if not _valid_receipts(stored):
        return {"_receipt": RECONCILE}, False
    receipts: dict[str, dict[str, str]] = dict(stored or {})

    async def save_receipts() -> None:
        if record is None:
            return
        await record.set_sync_receipts(receipts)
        await flush_deferred_entities(record, strict=True)

    async def mark_started(
        key: str, connector: str, tool: str, arguments: dict[str, Any]
    ) -> None:
        if record is None:
            return
        request = json.dumps(
            [tool, arguments], sort_keys=True, separators=(",", ":"), default=str
        )
        receipts[key] = {
            "connector": connector,
            "profile": digest,
            "request": hashlib.sha256(request.encode("utf-8")).hexdigest(),
            "status": "pending",
        }
        await save_receipts()

    # Resolve the MCP gateway once. A missing/disabled MCPAction, or a
    # destination that names an unregistered server, degrades to a graceful
    # skip rather than an error — leadgen never blocks the conversation on an
    # unconfigured connector.
    try:
        mcp_action = await action.get_action("MCPAction")
    except Exception as exc:
        logger.debug("leadgen sync: MCPAction lookup failed: %s", exc)
        mcp_action = None
    if mcp_action is not None and hasattr(mcp_action, "ensure_servers"):
        try:
            await mcp_action.ensure_servers()
        except Exception as exc:  # noqa: BLE001
            logger.debug("leadgen sync: ensure_servers failed: %s", exc)
    configured = set(mcp_action.get_server_names()) if mcp_action else set()
    from jvagent.action.mcp.mcp_action import MCPAction

    results: Dict[str, str] = {}
    any_success = False

    for index, entry in enumerate(destinations, start=1):
        server_name = (entry.get("server") or "").strip()
        label = server_name or f"destination {index}"
        while label in results:
            label += f" ({index})"
        if not server_name:
            results[label] = "skipped: connector name missing"
            continue
        mode = (entry.get("mode") or "mcp").strip().lower()
        if mode != "mcp":
            results[label] = "skipped: unsupported destination mode"
            continue
        gateway_binding = (
            mcp_action.get_destination_binding(server_name)
            if isinstance(mcp_action, MCPAction)
            else server_name if server_name in configured else None
        )
        binding = json.dumps(
            [gateway_binding, entry, timezone_name],
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        key = hashlib.sha256(binding.encode("utf-8")).hexdigest()
        receipt = receipts.get(key)
        if (
            receipt
            and receipt["status"] == "acknowledged"
            and receipt["profile"] == digest
        ):
            results[label] = ACKNOWLEDGED
            continue
        if _pending(receipts, server_name):
            results[label] = RECONCILE
            continue
        if gateway_binding is None:
            logger.debug(
                "leadgen sync: server=%s not configured (configured=%s); skipping",
                server_name,
                sorted(configured),
            )
            results[label] = "skipped: connector not configured"
            continue

        ok, msg = await _sync_mcp(
            mcp_action,
            entry,
            profile_data,
            user_id,
            timezone_name=timezone_name,
            mark_started=partial(mark_started, key, server_name),
        )
        if ok:
            if record is not None:
                receipts[key] = {**receipts[key], "status": "acknowledged"}
                await save_receipts()
            results[label] = "ok"
            any_success = True
        else:
            results[label] = (
                RECONCILE if receipts.get(key, {}).get("status") == "pending" else msg
            )
            logger.warning(
                "leadgen sync: destination=%s failed user=%s: %s",
                server_name,
                user_id,
                msg,
            )

    return results, any_success


def has_unconfirmed_destination(receipts: Any, connector: str) -> bool:
    return not _valid_receipts(receipts) or _pending(receipts, connector)


def _pending(receipts: dict[str, dict[str, str]], connector: str) -> bool:
    return any(
        item["status"] == "pending" and item["connector"] == connector
        for item in receipts.values()
    )


def _valid_receipts(value: Any) -> bool:
    return isinstance(value, dict) and all(
        isinstance(key, str)
        and bool(re.fullmatch(r"[0-9a-f]{64}", key))
        and isinstance(receipt, dict)
        and isinstance(receipt.get("connector"), str)
        and bool(receipt["connector"])
        and isinstance(receipt.get("profile"), str)
        and bool(re.fullmatch(r"[0-9a-f]{64}", receipt["profile"]))
        and isinstance(receipt.get("request"), str)
        and bool(re.fullmatch(r"[0-9a-f]{64}", receipt["request"]))
        and receipt.get("status") in ("pending", "acknowledged")
        for key, receipt in value.items()
    )


async def _no_receipt(tool: str, arguments: Dict[str, Any]) -> None:
    pass


def _write_acknowledged(result: Any) -> bool:
    if isinstance(result, dict):
        return result.get("isError", result.get("is_error")) is False and isinstance(
            result.get("content"), list
        )
    return getattr(
        result, "isError", getattr(result, "is_error", None)
    ) is False and isinstance(getattr(result, "content", None), list)


async def _sync_mcp(
    mcp_action: Any,
    entry: Dict[str, Any],
    profile_data: Dict[str, Any],
    uid: str,
    *,
    timezone_name: str = "UTC",
    mark_started: MarkWrite = _no_receipt,
) -> Tuple[bool, str]:
    server_name = (entry.get("server") or "").strip()
    tool_name = (entry.get("tool") or "").strip()
    raw_args = entry.get("arguments") or {}
    upsert_key = (entry.get("upsert_key") or "").strip()
    read_tool = (entry.get("read_tool") or "").strip()
    write_tool = (entry.get("write_tool") or "").strip()

    if not tool_name:
        return False, f"Missing 'tool' for MCP entry '{server_name}'."

    resolved_args = substitute(raw_args, profile_data, uid, timezone_name=timezone_name)

    if hasattr(mcp_action, "ensure_servers"):
        try:
            await mcp_action.ensure_servers()
        except Exception as exc:  # noqa: BLE001
            logger.debug("leadgen sync_mcp: ensure_servers failed: %s", exc)

    if not uid or not uid.strip():
        return False, "Lead sync requires a caller identity"
    try:
        client = await mcp_action.get_client_for_user(server_name, uid)
    except Exception:
        return False, f"Cannot resolve caller's MCP client for '{server_name}'"

    # Upsert path: read sheet, find existing row by key, overwrite or append.
    if upsert_key:
        if not read_tool or not write_tool:
            return (
                False,
                f"upsert_key requires read_tool and write_tool for '{server_name}'.",
            )
        ok, msg = await _sync_mcp_upsert(
            client,
            tool_name,
            read_tool,
            write_tool,
            resolved_args,
            raw_args,
            upsert_key,
            profile_data,
            uid,
            mark_started=mark_started,
        )
        return ok, msg

    from jvagent.action.mcp.mcp_action import MCPAction, normalize_call_result

    expected = None
    if (
        isinstance(mcp_action, MCPAction)
        and tool_name == "write_file"
        and mcp_action.uses_caller_scoped_jvfs(server_name)
    ):
        content = resolved_args.get("content")
        if not isinstance(content, str):
            return False, "Bundled filesystem lead writes require text content"
        expected = "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
        resolved_args = {**resolved_args, "verify": True}
    await mark_started(tool_name, resolved_args)
    try:
        call_result = await client.call_tool(tool_name, resolved_args)

        norm = normalize_call_result(call_result, tool_name)
        if expected is not None and (norm.is_error or norm.text != expected):
            return False, "Stored lead file could not be verified"
        if not _write_acknowledged(call_result):
            return False, "MCP write was not acknowledged"
        return True, "ok"
    except Exception:
        import traceback

        logger.error(
            "sync_mcp %s.%s failed:\n%s", server_name, tool_name, traceback.format_exc()
        )
        return False, "MCP write did not return a receipt"


async def _sync_mcp_upsert(
    client: Any,
    append_tool: str,
    read_tool: str,
    write_tool: str,
    resolved_args: Dict[str, Any],
    raw_args: Dict[str, Any],
    upsert_key: str,
    profile_data: Dict[str, Any],
    uid: str,
    *,
    mark_started: MarkWrite,
) -> Tuple[bool, str]:
    """Append-or-update any MCP destination keyed by upsert_key (e.g. user_id).

    Generic strategy:
      1. Read the destination via read_tool.
      2. Search the response text for the upsert_key value.
      3. If found → call write_tool with resolved_args (augmented with
         match context like row index or old text block).
      4. If not found → call append_tool with resolved_args.
    """
    from jvagent.action.mcp.mcp_action import normalize_call_result

    key_value = str(profile_data.get(upsert_key, uid))
    if not key_value:
        return False, "upsert: upsert key value is empty"

    # Build read args from the resolved args — pass through everything
    # the destination needs (account, spreadsheetId, documentId, etc.).
    read_args = dict(resolved_args)
    # Remove append/write-specific keys that don't belong in a read call.
    for drop in (
        "values",
        "textToAppend",
        "valueInputOption",
        "addNewlineIfNeeded",
        "oldText",
        "newText",
    ):
        read_args.pop(drop, None)
    # Expand single-cell ranges (e.g. "Leads!A1") to full-column reads
    # so the upsert can find existing rows.
    if "range" in read_args:
        r = read_args["range"]
        if "!" in r:
            sheet, cell = r.split("!", 1)
            if re.match(r"^[A-Z]+\d+$", cell):
                read_args["range"] = f"{sheet}!A:Z"

    try:
        read_result = await client.call_tool(read_tool, read_args)
        norm = normalize_call_result(read_result, read_tool)
        if norm.is_error:
            return False, f"upsert read error: {norm.text}"
        response_text = norm.text
    except Exception as exc:
        import traceback

        logger.error("upsert read failed:\n%s", traceback.format_exc())
        return False, f"upsert read exception: {exc}"

    # Auto-create header row if the sheet is empty.
    rows = _parse_read_response(response_text)
    if not rows or (len(rows) == 1 and all(not cell for cell in rows[0])):
        header = _extract_header(raw_args)
        if header:
            if not await _write_header(
                client, write_tool, resolved_args, header, mark_started
            ):
                return False, "MCP header write was not acknowledged"
            # Re-read after writing header so match_ctx has the right row count.
            try:
                read_result = await client.call_tool(read_tool, read_args)
                norm = normalize_call_result(read_result, read_tool)
                if norm.is_error:
                    return False, "MCP read after the header write failed"
                response_text = norm.text
            except Exception:
                return False, "MCP read after the header write failed"

    match_ctx = _search_for_key(response_text, upsert_key, key_value)
    if match_ctx is None:
        await mark_started(append_tool, resolved_args)
        try:
            call_result = await client.call_tool(append_tool, resolved_args)
            if not _write_acknowledged(call_result):
                return False, "MCP append was not acknowledged"
            return True, "ok"
        except Exception:
            import traceback

            logger.error("upsert append failed:\n%s", traceback.format_exc())
            return False, "MCP append did not return a receipt"

    write_args = dict(resolved_args)
    write_args.update(match_ctx)
    # Remove append-only keys that don't belong in a write call.
    for drop in ("addNewlineIfNeeded", "textToAppend"):
        write_args.pop(drop, None)
    # If match_ctx provided oldText (doc edit), set newText from the template.
    if "oldText" in match_ctx and "newText" not in match_ctx:
        write_args["newText"] = resolved_args.get("textToAppend", "").strip()

    await mark_started(write_tool, write_args)
    try:
        write_result = await client.call_tool(write_tool, write_args)
        if not _write_acknowledged(write_result):
            return False, "MCP update was not acknowledged"
        return True, "updated"
    except Exception:
        import traceback

        logger.error("upsert write failed:\n%s", traceback.format_exc())
        return False, "MCP update did not return a receipt"


def _search_for_key(text: str, key: str, value: str) -> Optional[Dict[str, Any]]:
    """Search response text for a key=value match. Returns match context or None.

    Tries multiple strategies in order:
      1. JSON with 'values' array (spreadsheet rows) → returns {"range": "Sheet!A5:Z5"}
      2. Markdown Row N: [...] lines → returns {"range": "Sheet!A5:Z5"}
      3. ---delimited text blocks → returns {"oldText": "<block>"}
      4. Plain text substring match → returns {} (key exists, write tool handles the rest)
    """
    if not text or not value:
        return None

    # Strip <untrusted-content> wrappers that some MCP servers (e.g.
    # google-workspace-mcp) wrap around all responses.
    # Extract sheet name from the full text before stripping — the range
    # info lives outside the <untrusted-content> block.
    sheet = "Sheet1"
    range_match = re.search(
        r"(?:Spreadsheet\s+)?[Rr]ange:\s*\*?\*?\s*([A-Za-z0-9_]+)!", text
    )
    if range_match:
        sheet = range_match.group(1)
    text = _strip_untrusted_wrapper(text)

    # Strategy 1 & 2: row-based (spreadsheets)
    rows = _parse_read_response(text)
    if rows:
        for i, row in enumerate(rows):
            if row and str(row[0]) == value:
                row_num = i + 1
                num_cols = max(len(row), 1)
                end_col = _column_letter(num_cols)
                return {
                    "range": f"{sheet}!A{row_num}:{end_col}{row_num}",
                }
        # Rows were parsed but no match — key not found.
        return None

    # Strategy 3: ---delimited text blocks
    blocks = re.split(r"\n---\n", text)
    for block in blocks:
        block_stripped = block.strip()
        if not block_stripped:
            continue
        escaped_key = re.escape(key)
        escaped_val = re.escape(value)
        if re.search(
            rf"{escaped_key}[:\s]+{escaped_val}", block_stripped, re.IGNORECASE
        ):
            return {"oldText": block_stripped}

    # Strategy 4: plain text substring match
    if value in text:
        return {}

    return None


def _strip_untrusted_wrapper(text: str) -> str:
    """Strip <untrusted-content> wrappers that some MCP servers wrap around responses."""
    if not text:
        return ""
    match = re.search(
        r"<untrusted-content>\s*(.*?)\s*</untrusted-content>", text, re.DOTALL
    )
    if match:
        return match.group(1).strip()
    return text.strip()


def _parse_read_response(text: str) -> List[List[str]]:
    """Extract rows from an MCP spreadsheet read response.

    Some MCP servers (e.g. google-workspace-mcp) return a markdown-wrapped
    block containing rows like:

        Row 1: ["a", "b"]
        Row 2: ["c", "d"]

    Others return plain JSON with a "values" array. Try JSON first, then
    fall back to parsing the markdown row lines.
    """
    if not text or not text.strip():
        return []
    stripped = text.strip()
    # Try plain JSON first.
    try:
        data = json.loads(stripped)
        values = data.get("values") if isinstance(data, dict) else None
        if isinstance(values, list):
            return values
    except (json.JSONDecodeError, ValueError):
        pass

    # Fallback: extract Row N: [...] arrays from markdown text.
    rows: List[List[Any]] = []
    # Match lines like: Row 1: ["a", "b"] or Row 10: []
    row_re = re.compile(r"^Row\s+(\d+):\s*(\[.*\])\s*$", re.MULTILINE)
    for match in row_re.finditer(stripped):
        row_text = match.group(2)
        try:
            row = json.loads(row_text)
            if isinstance(row, list):
                rows.append(row)
        except (json.JSONDecodeError, ValueError):
            continue
    return rows


def _column_letter(n: int) -> str:
    """Convert 1-based column index to Excel letter(s)."""
    out = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        out = chr(ord("A") + r) + out
    return out or "A"


def _extract_header(resolved_args: Dict[str, Any]) -> Optional[List[str]]:
    """Derive column headers from the template values.

    If the values contain {placeholder} tokens, use the placeholder names
    as headers. Otherwise return None (no auto-header needed).
    """
    values = resolved_args.get("values")
    if not values or not isinstance(values, list):
        return None
    row = values[0] if isinstance(values[0], list) else values
    headers = []
    for cell in row:
        cell_str = str(cell) if cell is not None else ""
        match = re.match(r"^\{([A-Za-z_][A-Za-z0-9_]*)\}$", cell_str)
        if match:
            headers.append(match.group(1).replace("_", " ").title())
        else:
            return None
    return headers if headers else None


async def _write_header(
    client: Any,
    write_tool: str,
    resolved_args: Dict[str, Any],
    header: List[str],
    mark_started: MarkWrite,
) -> bool:
    """Write a header row to the sheet."""

    sheet_range = resolved_args.get("range", "Sheet1!A1")
    sheet = sheet_range.split("!")[0] if "!" in sheet_range else "Sheet1"
    end_col = _column_letter(len(header))
    header_range = f"{sheet}!A1:{end_col}1"
    header_args = {
        "account": resolved_args.get("account"),
        "spreadsheetId": resolved_args.get("spreadsheetId"),
        "range": header_range,
        "values": [header],
        "valueInputOption": resolved_args.get("valueInputOption", "RAW"),
    }
    await mark_started(write_tool, header_args)
    try:
        return _write_acknowledged(await client.call_tool(write_tool, header_args))
    except Exception:
        logger.warning("upsert: failed to write header row", exc_info=True)
        return False
