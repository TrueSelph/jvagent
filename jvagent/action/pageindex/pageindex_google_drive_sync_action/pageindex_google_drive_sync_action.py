import asyncio
import copy
import hashlib
import inspect
import json
import logging
import os
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, ClassVar, Dict, List, Optional, Set

from googleapiclient.errors import HttpError
from jvspatial.api.auth.api_key_service import APIKeyService
from jvspatial.core.annotations import attribute
from jvspatial.core.context import GraphContext
from jvspatial.db import get_prime_database
from jvspatial.exceptions import DatabaseError, ValidationError

from jvagent.action.google.google_action import GoogleAction, GoogleAuthRequiredError
from jvagent.action.pageindex.adapter import strip_redundant_md_suffix
from jvagent.action.pageindex.config import (
    get_pageindex_node_summary,
    initialize_pageindex_database,
)
from jvagent.action.pageindex.documents import (
    PAGEINDEX_TEXT_LIKE_EXTENSIONS,
    PAGEINDEX_UPLOAD_EXTENSIONS,
    _get_app_id_from_node,
    assimilate_document,
    delete_document,
    get_document_root,
    get_document_roots,
    list_documents,
)
from jvagent.action.pageindex.jvforge_assimilate import (
    assimilate_via_jvforge,
    assimilate_via_jvforge_async,
)
from jvagent.action.pageindex.pageindex_action import (
    ensure_ingestion_config_for_agent,
)
from jvagent.core.execution_owner import (
    native_harness_action,
    native_worker_metadata,
    require_dead_native_owner,
    require_native_local_ownership,
)
from jvagent.core.public_url import get_public_base_url
from jvagent.env import get_jvagent_jvforge_base_url

from ..jvforge_routing import resolve_effective_jvforge_base
from .drive_ingest_filter import (
    effective_drive_ingest_mime,
    file_ids_under_excluded_folders,
    filter_drive_doc_queues_for_ingestible,
    guess_pageindex_extension,
    is_drive_file_pageindex_ingestible,
    mark_drive_video_files_disabled,
    prune_excluded_sub_folders,
)
from .google_drive_documents import GoogleDriveDocuments
from .webhook_auth import get_or_create_system_user

logger = logging.getLogger(__name__)

_FOLDER_MIME = "application/vnd.google-apps.folder"


def _drive_resolve_docling_ocr(
    docling_ocr_engine: Optional[str],
    ocr: bool,
) -> tuple[bool, Optional[str]]:
    """Match PageIndex multipart semantics for Drive ingest."""
    raw = (docling_ocr_engine or "").strip()
    if raw:
        de = raw.lower()
        if de in ("none", "off", "no", "false", "0"):
            return False, None
        return True, "rapidocr"
    return bool(ocr), None


def _merge_disable_ingestion_from_old(
    old_files: List[Dict], new_files: List[Dict]
) -> None:
    """Copy ``disable_ingestion`` from the previous tree onto the fresh Drive listing (same file ids)."""
    old_by_id: Dict[str, Dict[str, Any]] = {}

    def collect_old(items: List[Dict[str, Any]]) -> None:
        for it in items:
            old_by_id[it["id"]] = it
            nested = it.get("files")
            if nested:
                collect_old(nested)

    def apply_new(items: List[Dict[str, Any]]) -> None:
        for it in items:
            prev = old_by_id.get(it["id"])
            if prev and prev.get("disable_ingestion"):
                it["disable_ingestion"] = True
            else:
                it.setdefault("disable_ingestion", False)
            nested = it.get("files")
            if nested:
                apply_new(nested)

    collect_old(old_files)
    apply_new(new_files)


def _disabled_file_ids(files: List[Dict[str, Any]]) -> Set[str]:
    """Drive file ids marked ``disable_ingestion`` (folders excluded)."""
    out: Set[str] = set()

    def walk(items: List[Dict[str, Any]]) -> None:
        for it in items:
            if it.get("mimeType") != _FOLDER_MIME and it.get("disable_ingestion"):
                fid = it.get("id")
                if fid:
                    out.add(str(fid))
            nested = it.get("files")
            if nested:
                walk(nested)

    walk(files)
    return out


def _merge_configured_exclude_sub_folders(
    requested: List[dict], configured: List[dict]
) -> List[dict]:
    """Copy yaml ``exclude_sub_folders`` onto request folders that omit it.

    Request values win when they already list exclusions. Matching is by
    ``folder_id`` (string).
    """
    cfg_by_id: Dict[str, dict] = {}
    for c in configured or []:
        if not isinstance(c, dict):
            continue
        fid = c.get("folder_id")
        if fid:
            cfg_by_id[str(fid)] = c
    out: List[dict] = []
    for f in requested or []:
        if not isinstance(f, dict):
            continue
        merged = dict(f)
        if not (merged.get("exclude_sub_folders") or []):
            cfg = cfg_by_id.get(str(merged.get("folder_id") or ""))
            if cfg:
                excl = cfg.get("exclude_sub_folders") or []
                if excl:
                    merged["exclude_sub_folders"] = list(excl)
        out.append(merged)
    return out


def _queue_item_file_id(item: Any, queue_key: str) -> str:
    if not isinstance(item, dict):
        return ""
    if queue_key == "added" or queue_key == "removed":
        return str(item.get("id", ""))
    # modified: compare_files uses {"id", "old", "new"}; failures may store a plain file dict
    if "new" in item and isinstance(item.get("new"), dict):
        return str(item.get("new", {}).get("id", item.get("id", "")))
    return str(item.get("id", ""))


def _refresh_native_queued_additions(
    node: Any, changes: Dict[str, List[Dict[str, Any]]]
) -> None:
    """Keep the latest listing in the original added bucket, including failed work."""
    latest = {item["id"]: item["new"] for item in changes["modified"]}
    refreshed: set[str] = set()
    for queues in (node.ingesting_documents, node.failed_documents):
        for index, item in enumerate(queues["added"]):
            file_id = _queue_item_file_id(item, "added")
            if file_id in latest:
                queues["added"][index] = latest[file_id]
                refreshed.add(file_id)
    changes["modified"] = [
        item for item in changes["modified"] if item["id"] not in refreshed
    ]


def _find_file_dict_in_tree(
    items: List[Dict[str, Any]], file_id: str
) -> Optional[Dict[str, Any]]:
    """Return the file dict for ``file_id`` (non-folder) in a nested Drive ``files`` tree."""
    fid = str(file_id)
    for it in items:
        if str(it.get("id")) == fid:
            if it.get("mimeType") == _FOLDER_MIME:
                nested = it.get("files")
                if nested:
                    found = _find_file_dict_in_tree(nested, fid)
                    if found is not None:
                        return found
                continue
            return it
        nested = it.get("files")
        if nested:
            found = _find_file_dict_in_tree(nested, fid)
            if found is not None:
                return found
    return None


def _extract_and_prepend_queue_item(doc_queues: Dict[str, Any], file_id: str) -> bool:
    """Move the first queue entry matching ``file_id`` to the front of its bucket."""
    fid = str(file_id)
    for key in ("added", "modified", "removed"):
        lst = list(doc_queues.get(key) or [])
        for i, item in enumerate(lst):
            if _queue_item_file_id(item, key) == fid:
                found = lst.pop(i)
                doc_queues[key] = [found] + lst
                return True
    return False


def _strip_file_id_from_doc_queues(doc_queues: Dict[str, Any], file_id: str) -> None:
    """Remove every queue entry whose file id matches ``file_id``."""
    fid = str(file_id)
    for key in ("added", "modified", "removed"):
        doc_queues[key] = [
            x for x in (doc_queues.get(key) or []) if _queue_item_file_id(x, key) != fid
        ]


def _filter_queue_for_disabled(
    items: List[Any], disabled: Set[str], queue_key: str
) -> List[Any]:
    return [x for x in items if _queue_item_file_id(x, queue_key) not in disabled]


def _filter_doc_queues_for_disabled(docs: Dict[str, Any], disabled: Set[str]) -> None:
    for key in ("added", "modified", "removed"):
        docs[key] = _filter_queue_for_disabled(list(docs.get(key) or []), disabled, key)


def _sync_drive_node_status_from_queues(node: Any) -> None:
    """Set folder sync status from ingesting vs failed queue depth (not during active_document)."""
    if getattr(node, "active_document", None):
        return
    ing = node.ingesting_documents
    fd = node.failed_documents
    pending_ingest = bool(ing.get("added") or ing.get("modified") or ing.get("removed"))
    pending_fail = bool(fd.get("added") or fd.get("modified") or fd.get("removed"))
    if not pending_ingest and not pending_fail:
        node.status = "completed"
    elif pending_ingest:
        node.status = "pending"
    elif pending_fail:
        node.status = "failed"


_GOOGLE_DRIVE_DOCUMENTS_STATUS_ALLOW = frozenset(
    {"pending", "processing", "completed", "failed"}
)


def _validate_doc_queues_payload(
    data: Dict[str, Any], *, label: str
) -> Dict[str, List[Any]]:
    """Ensure dict has added/modified/removed list keys."""
    for key in ("added", "modified", "removed"):
        if key not in data or not isinstance(data[key], list):
            raise ValidationError(
                message=f"{label} must be an object with list keys "
                f"added, modified, removed",
                details={"label": label, "missing_or_invalid": key},
            )
    return {
        "added": copy.deepcopy(data["added"]),
        "modified": copy.deepcopy(data["modified"]),
        "removed": copy.deepcopy(data["removed"]),
    }


async def _if_add_node_summary_for_jvforge(
    agent_id: str,
    node_summary: Optional[Any],
) -> bool:
    """Match PageIndex REST ingest: resolve bool for jvforge if_add_node_summary."""
    if node_summary is None:
        await ensure_ingestion_config_for_agent(agent_id)
        return get_pageindex_node_summary()
    if isinstance(node_summary, bool):
        return node_summary
    if isinstance(node_summary, str):
        sl = node_summary.strip().lower()
        if sl in ("yes", "true", "1"):
            return True
        if sl in ("no", "false", "0"):
            return False
    return bool(node_summary)


@dataclass
class DriveIngestConfig:
    """Shared ingest settings for one Drive document (from PageIndex + flags)."""

    collection_name: str
    metadata: Dict[str, Any]
    model: Optional[str]
    model_action: Optional[Any]
    node_summary: Optional[bool]
    agent_id: str
    page_index_action: Any
    convert_to_markdown: bool = False
    ocr: bool = False
    docling_ocr_engine: Optional[str] = None
    normalize_bold_headings: bool = False
    skip_existing_documents: bool = True
    use_jvforge: Optional[bool] = None
    chunking_strategy: Optional[str] = None
    doc_description: Optional[str] = None
    add_doc_description: Optional[bool] = None
    enable_all_chunks: bool = False
    native_action: Any = None


# Per-folder locks to prevent duplicate GoogleDriveDocuments on concurrent requests
_sync_locks: Dict[str, asyncio.Lock] = {}
_sync_locks_guard = asyncio.Lock()

# Per-agent locks to serialize ingestion (one document per webhook, no concurrent runs)
_ingestion_locks: Dict[str, asyncio.Lock] = {}
_ingestion_locks_guard = asyncio.Lock()


async def _get_ingestion_lock(agent_id: str) -> asyncio.Lock:
    """Get an async lock for the given agent to serialize ingestion."""
    async with _ingestion_locks_guard:
        if agent_id not in _ingestion_locks:
            _ingestion_locks[agent_id] = asyncio.Lock()
        return _ingestion_locks[agent_id]


async def _get_folder_lock(action_id: str, folder_id: str) -> asyncio.Lock:
    """Get an async lock for the given action+folder to serialize get-or-create."""
    key = f"{action_id}:{folder_id}"
    async with _sync_locks_guard:
        if key not in _sync_locks:
            _sync_locks[key] = asyncio.Lock()
        return _sync_locks[key]


async def _pop_disabled_head_queues(node: Any, queues: Dict[str, Any]) -> bool:
    """Drop disabled file ids from the front of added/modified queues; save if mutated."""
    disabled = _disabled_file_ids(node.files)
    changed = False
    for key in ("added", "modified"):
        lst = queues[key]
        while lst:
            fid = _queue_item_file_id(lst[0], key)
            if fid and fid in disabled:
                lst.pop(0)
                changed = True
            else:
                break
    if changed:
        _sync_drive_node_status_from_queues(node)
        await node.save()
    return changed


async def _pop_skip_head(
    node: Any,
    *,
    source: str,
    doc_type: str,
    doc_name: str,
    ingestion_message: str,
) -> Dict[str, Any]:
    """Remove head item from ingest queue without marking failed (unsupported or duplicate)."""
    docs = getattr(node, source)
    if doc_type == "added":
        if docs["added"]:
            docs["added"].pop(0)
    elif doc_type == "modified":
        if docs["modified"]:
            docs["modified"].pop(0)
    node.active_document = ""
    node.active_worker = {}
    _sync_drive_node_status_from_queues(node)
    await node.save()
    return {
        "success": True,
        "skipped": True,
        "doc_name": doc_name,
        "ingestion_message": ingestion_message,
    }


def _drive_name_first_segment(name: str) -> str:
    """Characters before the first ``.`` in a filename (e.g. ``a.b.c`` → ``a``)."""
    return (name or "").strip().split(".", 1)[0]


def _build_skip_existing_indexes(
    docs: List[Dict[str, Any]],
) -> tuple[Set[str], Set[str]]:
    """Full indexed names plus first-segment keys for skip-existing matching."""
    indexed_full: Set[str] = set()
    indexed_first: Set[str] = set()
    for d in docs:
        raw = str(d.get("doc_name") or "").strip()
        if not raw:
            continue
        indexed_full.add(raw)
        for variant in (raw, strip_redundant_md_suffix(raw)):
            if not variant:
                continue
            seg = _drive_name_first_segment(variant)
            if seg:
                indexed_first.add(seg)
    return indexed_full, indexed_first


def _drive_fname_matches_indexed(
    fname: Optional[str],
    indexed_full: Set[str],
    indexed_first: Set[str],
) -> bool:
    """True if Drive ``fname`` is duplicate of an indexed doc (full, md-strip, or first segment)."""
    fn = (fname or "").strip()
    if not fn:
        return False
    if fn in indexed_full:
        return True
    norm = strip_redundant_md_suffix(fn)
    if norm and norm in indexed_full:
        return True
    seg = _drive_name_first_segment(fn)
    if seg and seg in indexed_first:
        return True
    if norm:
        seg2 = _drive_name_first_segment(norm)
        if seg2 and seg2 in indexed_first:
            return True
    return False


async def _drive_added_fname_matches_indexed(fname: str, collection_name: str) -> bool:
    """True if ``fname`` should be skipped as already present in PageIndex (same rules as prune)."""
    if not (fname or "").strip():
        return False
    docs = await list_documents(collection_name=collection_name, complete_only=True)
    full, first = _build_skip_existing_indexes(docs)
    return _drive_fname_matches_indexed(fname, full, first)


async def _prune_added_queue_skip_existing(
    node: Any,
    collection_name: str,
    *,
    skip_existing_documents: bool,
) -> None:
    """Remove every ``added`` item already represented in PageIndex.

    Matches exact ``doc_name``, ``strip_redundant_md_suffix``, or same leading segment
    before the first dot (e.g. ``ChargeReportForm.doc.md`` vs indexed ``ChargeReportForm.doc``).
    """
    if not skip_existing_documents:
        return
    added = list(node.ingesting_documents.get("added") or [])
    if not added:
        return
    docs = await list_documents(collection_name=collection_name, complete_only=True)
    indexed_full, indexed_first = _build_skip_existing_indexes(docs)

    kept = [
        item
        for item in added
        if not isinstance(item, dict)
        or not _drive_fname_matches_indexed(
            item.get("name"), indexed_full, indexed_first
        )
    ]
    if len(kept) == len(added):
        return
    node.ingesting_documents["added"] = kept
    _sync_drive_node_status_from_queues(node)
    await node.save()


class PageIndexGoogleDriveSyncAction(GoogleAction):
    """Sync Google Drive folders into PageIndex using OAuth2 (inherits GoogleAction)."""

    # AUDIT-actions XC-4: Google Drive push-notification webhook.
    additional_endpoint_path_templates: ClassVar[List[str]] = [
        "/page_index_google_drive_sync/interact/webhook/{agent_id}",
    ]

    google_drive_folders: List[dict] = attribute(
        default_factory=list,
        description="List of Google Drive folder configurations to monitor and ingest. Each folder config should include 'folder_id':str, optional 'exclude_sub_folders':list (sub folder ids, or exact names — a name matches every folder called that at any depth, so prefer the id) whose files are not ingested, and optional 'metadata':dict to attach to ingested documents. ",
    )

    page_index_action: str = attribute(
        default="PageIndexAction",
        description="The action to use for ingesting documents.",
    )

    webhook_url: Optional[str] = attribute(
        default=None,
        description="Webhook URL (auto-generated if not provided)",
    )

    webhook_api_key_id: Optional[str] = attribute(
        default=None, description="ID of the API key used for webhook authentication"
    )

    base_url: Optional[str] = attribute(
        default=None,
        description="Application base URL for webhook generation (JVAGENT_PUBLIC_BASE_URL env var, e.g., https://myapp.example.com)",
    )

    document_timeout: Optional[int] = attribute(
        default=600,
        description="Document timeout",
    )

    async def _mark_drive_ingest_failed(
        self,
        google_drive_documents_node: Any,
        *,
        source: str,
        doc_type: str,
    ) -> None:
        queue = getattr(google_drive_documents_node, source)[doc_type]
        failed_item = queue.pop(0)
        google_drive_documents_node.failed_documents[doc_type].append(failed_item)
        google_drive_documents_node.active_document = ""
        google_drive_documents_node.active_worker = {}
        _sync_drive_node_status_from_queues(google_drive_documents_node)
        await google_drive_documents_node.save()

    async def _execute_drive_document_ingest(
        self,
        *,
        google_drive_action: Any,
        doc_name: str,
        file_id: str,
        doc_url: str,
        cfg: DriveIngestConfig,
        cancel_event: threading.Event,
        mime_type: str = "",
        queued_version: Any = None,
        old_file: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        async def verify_version() -> None:
            if (
                not isinstance(queued_version, str)
                or not queued_version.isascii()
                or not queued_version.isdecimal()
            ):
                raise ValidationError(
                    "Native Drive ingestion requires a queued file version"
                )
            current = await google_drive_action.get_file_metadata(
                file_id, fields="id,version,mimeType,trashed"
            )
            if current.get("mimeType") == "application/vnd.google-apps.shortcut":
                raise ValidationError(
                    "Native Drive ingestion requires a versioned shortcut target"
                )
            if (
                current.get("id") != file_id
                or current.get("version") != queued_version
                or current.get("trashed") is True
            ):
                raise ValidationError("Drive file changed since it was queued")

        if cfg.native_action is not None:
            await verify_version()
        try:
            file_bytes = await google_drive_action.get_media(file_id=file_id)
        except ValueError as exc:
            logger.warning("Skipping non-exportable Drive file %s: %s", doc_name, exc)
            raise ValidationError(str(exc)) from exc
        if cfg.native_action is not None:
            await verify_version()
        forge_base = (get_jvagent_jvforge_base_url() or "").strip()
        effective_forge = resolve_effective_jvforge_base(
            forge_base, use_jvforge=cfg.use_jvforge
        )
        # jvforge validates the upload filename extension. Native Google Workspace
        # docs are exported as PDF bytes with an extensionless Drive name
        # (e.g. "Instructions to Zara"). Binary uploads often omit the suffix
        # too ("Q2 Report" + application/pdf) — guess from mime in that case.
        is_google_apps = (mime_type or "").startswith("application/vnd.google-apps.")
        forge_filename = doc_name
        existing_ext = Path(doc_name).suffix.lower()
        if existing_ext not in PAGEINDEX_UPLOAD_EXTENSIONS:
            if is_google_apps:
                forge_filename = f"{doc_name}.pdf"
            else:
                guessed = guess_pageindex_extension(doc_name, mime_type)
                if guessed:
                    forge_filename = f"{doc_name}{guessed}"
        if cfg.native_action is not None:
            return await self._ingest_native_drive_document(
                file_bytes,
                Path(forge_filename).suffix.lower(),
                doc_name=doc_name,
                doc_url=doc_url,
                file_id=file_id,
                version=queued_version,
                old_file=old_file,
                cfg=cfg,
            )
        strategy = (cfg.chunking_strategy or "").strip().lower() or None
        if strategy == "flash" and not effective_forge:
            raise ValidationError(
                "chunking_strategy=flash requires jvforge "
                "(set use_jvforge=true and JVAGENT_JVFORGE_BASE_URL)."
            )
        if strategy == "flash":
            ext = Path(forge_filename).suffix.lower()
            if ext != ".pdf":
                logger.warning(
                    "flash strategy requires PDF; got %s for %s — falling back to heading",
                    ext or "(none)",
                    doc_name,
                )
                strategy = "heading"
        if cfg.normalize_bold_headings and not effective_forge:
            raise ValidationError(
                "normalize_bold_headings requires JVAGENT_JVFORGE_BASE_URL "
                "(bold-line normalization runs on jvforge only)."
            )
        if effective_forge:
            summary_for_forge = await _if_add_node_summary_for_jvforge(
                cfg.agent_id, cfg.node_summary
            )
            llm_wh_url = await cfg.page_index_action.get_webhook_url()
            async_mode = (
                os.environ.get("JVAGENT_JVFORGE_ASYNC", "false").lower() == "true"
            )
            if async_mode:
                q = await assimilate_via_jvforge_async(
                    base_url=effective_forge,
                    agent_id=cfg.agent_id,
                    filename=forge_filename,
                    content=file_bytes,
                    doc_name=doc_name,
                    model=cfg.model,
                    if_add_node_summary=summary_for_forge,
                    if_add_doc_description=cfg.add_doc_description,
                    collection_name=cfg.collection_name,
                    metadata=cfg.metadata or None,
                    doc_description=cfg.doc_description,
                    doc_url=doc_url or None,
                    convert_to_markdown=cfg.convert_to_markdown,
                    ocr=cfg.ocr,
                    docling_ocr_engine=cfg.docling_ocr_engine,
                    normalize_bold_headings=cfg.normalize_bold_headings,
                    llm_webhook_url=llm_wh_url,
                    # Same interact webhook imports via process_document_url.
                    notification_url=llm_wh_url,
                    notify_delay_seconds=0,
                    emergency=False,
                    chunking_strategy=strategy,
                    enable_all_chunks=cfg.enable_all_chunks,
                )
                return {
                    "doc_name": doc_name,
                    "jvforge_job_id": q.get("job_id"),
                    "jvforge_queue_status": q.get("status"),
                }
            await assimilate_via_jvforge(
                base_url=effective_forge,
                agent_id=cfg.agent_id,
                filename=forge_filename,
                content=file_bytes,
                doc_name=doc_name,
                model=cfg.model,
                if_add_node_summary=summary_for_forge,
                if_add_doc_description=cfg.add_doc_description,
                collection_name=cfg.collection_name,
                metadata=cfg.metadata or None,
                doc_description=cfg.doc_description,
                doc_url=doc_url or None,
                convert_to_markdown=cfg.convert_to_markdown,
                ocr=cfg.ocr,
                docling_ocr_engine=cfg.docling_ocr_engine,
                normalize_bold_headings=cfg.normalize_bold_headings,
                llm_webhook_url=llm_wh_url,
                chunking_strategy=strategy,
                enable_all_chunks=cfg.enable_all_chunks,
            )
            return {"doc_name": doc_name}
        # assimilate_document expects threading.Event (worker-thread cancel); not asyncio.Event.
        await assimilate_document(
            file_bytes,
            doc_name=doc_name,
            model=cfg.model,
            model_action=cfg.model_action,
            if_add_node_summary=cfg.node_summary,
            if_add_doc_description=cfg.add_doc_description,
            persist=True,
            collection_name=cfg.collection_name,
            doc_url=doc_url,
            metadata=cfg.metadata,
            cancel_event=cancel_event,
            convert_to_markdown=cfg.convert_to_markdown,
            ocr=cfg.ocr,
            docling_ocr_engine=cfg.docling_ocr_engine,
        )
        return {"doc_name": doc_name}

    async def _ingest_native_drive_document(
        self,
        content: bytes,
        ext: str,
        *,
        doc_name: str,
        doc_url: str,
        file_id: str,
        version: str,
        cfg: DriveIngestConfig,
        old_file: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Index a new Drive document with the host's admitted completion service."""
        from jvagent.harness.completion_tool import CompleteText
        from jvagent.memory.interaction import Interaction

        from ..endpoints import _do_assimilate
        from ..native_ingest import (
            CHANNEL,
            PDF_CHANNEL,
            run_native_markdown_ingest,
            run_native_pdf_ingest,
            settle_interrupted_publication,
        )
        from ..native_search import Complete

        if not file_id:
            raise ValidationError("Native Drive ingestion requires a source file ID")
        source_facts = [self.id, file_id, hashlib.sha256(content).hexdigest()]
        source_key = hashlib.sha256(json.dumps(source_facts).encode()).hexdigest()
        revision_key = hashlib.sha256(
            json.dumps([self.id, file_id, version]).encode()
        ).hexdigest()
        name = strip_redundant_md_suffix(doc_name)
        prior = None
        if old_file is None:
            root = await get_document_root(name, cfg.collection_name)
        else:
            old_version = old_file.get("version")
            old_name = strip_redundant_md_suffix(str(old_file.get("name") or ""))
            if (
                old_file.get("id") != file_id
                or not old_name
                or not isinstance(old_version, str)
                or not old_version.isascii()
                or not old_version.isdecimal()
                or int(old_version) >= int(version)
            ):
                raise ValidationError(
                    "Native Drive replacement requires revision ownership"
                )
            old_key = hashlib.sha256(
                json.dumps([self.id, file_id, old_version]).encode()
            ).hexdigest()
            roots = await get_document_roots(
                cfg.collection_name, doc_names={old_name, name}
            )
            root = None
            for candidate in roots:
                if (
                    candidate.doc_name == old_name
                    and candidate.drive_revision_key == old_key
                    and prior is None
                ):
                    if (
                        candidate.chunks or 0
                    ) <= 0 or candidate.metadata != cfg.metadata:
                        raise ValidationError(
                            "Native Drive prior root requires reconciliation"
                        )
                    prior = candidate
                elif (
                    candidate.doc_name == name
                    and candidate.drive_revision_key == revision_key
                    and root is None
                ):
                    root = candidate
                else:
                    raise ValidationError(
                        "Native Drive replacement has an ambiguous document root"
                    )
            if prior is not None:
                prior_receipt = (
                    await Interaction.get(prior.drive_operation_id)
                    if prior.drive_operation_id
                    else None
                )
                if (
                    prior_receipt is None
                    or prior_receipt.user_id != self.id
                    or prior_receipt.channel not in {CHANNEL, PDF_CHANNEL}
                    or not prior_receipt.closed
                    or prior_receipt.native_run.get("status") != "completed"
                    or prior_receipt.native_run.get("usage_complete") is not True
                    or prior_receipt.usage.get("unknown_cost_call_count", 0)
                    or (json.loads(prior_receipt.response or "null") or {}).get(
                        "_root_id"
                    )
                    != prior.id
                ):
                    raise ValidationError(
                        "Native Drive prior root requires reconciliation"
                    )
            if prior is None and root is None:
                raise ValidationError(
                    "Native Drive replacement requires a bound prior root"
                )

        async def finish(result: dict[str, Any]) -> dict[str, Any]:
            if prior is not None:
                if not result.get("_root_id") or result["_root_id"] == prior.id:
                    raise ValidationError(
                        "Native Drive replacement did not publish a successor"
                    )
                if not await delete_document(
                    prior.doc_name, cfg.collection_name, root_id=prior.id
                ):
                    raise ValidationError(
                        "Native Drive prior root could not be retired"
                    )
            return result

        if root is not None:
            receipt = (
                await Interaction.get(root.drive_operation_id)
                if root.drive_operation_id and root.drive_source_key == source_key
                else None
            )
            if (
                receipt is not None
                and receipt.user_id == self.id
                and receipt.channel in {CHANNEL, PDF_CHANNEL}
                and root.drive_revision_key in {None, revision_key}
                and root.metadata == cfg.metadata
                and root.doc_url == doc_url
                and (root.chunks or 0) > 0
            ):
                if not receipt.closed and receipt.native_run.get("status") == "running":
                    try:
                        await settle_interrupted_publication(
                            receipt,
                            agent_id=cfg.agent_id,
                            model=cfg.native_action.model,
                            publication={
                                "doc_name": root.doc_name,
                                "_root_id": root.id,
                            },
                        )
                    except ValueError as exc:
                        raise ValidationError(
                            f"Native Drive publication requires reconciliation: {exc}"
                        ) from exc
                if (
                    not receipt.closed
                    or receipt.native_run.get("status") != "completed"
                    or receipt.native_run.get("usage_complete") is not True
                    or receipt.usage.get("unknown_cost_call_count", 0)
                ):
                    raise ValidationError(
                        "Native Drive publication conflicts with an existing root"
                    )
                publication = json.loads(receipt.response or "null")
                if (
                    isinstance(publication, dict)
                    and publication.get("_root_id") == root.id
                ):
                    return await finish(
                        {
                            "doc_name": doc_name,
                            "_root_id": root.id,
                            "reconciled": True,
                        }
                    )
            raise ValidationError(
                "Native Drive publication conflicts with an existing root"
            )

        options: dict[str, Any] = {
            "drive_source_key": source_key,
            "drive_revision_key": revision_key,
            "doc_name": doc_name,
            "doc_url": doc_url,
            "collection_name": cfg.collection_name,
            "metadata": cfg.metadata,
            "if_add_node_summary": cfg.node_summary,
            "if_add_doc_description": cfg.add_doc_description,
            "doc_description": cfg.doc_description,
        }

        def bind_operation(interaction_id: str) -> None:
            options["drive_operation_id"] = interaction_id

        operation: dict[str, Any] = {
            "on_started": bind_operation,
            "agent_id": cfg.agent_id,
            "actor": self.id,
            "doc_name": doc_name,
            "requested_model": cfg.model,
            "configured_model": cfg.page_index_action.native_ingestion_model,
            "configured_settings": cfg.page_index_action.native_model_settings,
        }
        if ext == ".pdf" and cfg.page_index_action.native_pdf_ingestion is True:
            if Path(doc_name).suffix.lower() not in {"", ".pdf"}:
                raise ValidationError("Native Drive PDF requires a PDF filename")

            async def pdf(complete: Complete) -> dict[str, Any]:
                return await _do_assimilate(
                    content, ext, pdf_complete=complete, **options
                )

            return await finish(
                await run_native_pdf_ingest(
                    cfg.native_action, assimilate=pdf, **operation
                )
            )
        if (
            ext in PAGEINDEX_TEXT_LIKE_EXTENSIONS
            and cfg.page_index_action.native_markdown_ingestion is True
        ):

            async def markdown(complete: CompleteText) -> dict[str, Any]:
                return await _do_assimilate(content, ext, complete=complete, **options)

            return await finish(
                await run_native_markdown_ingest(
                    cfg.native_action, assimilate=markdown, **operation
                )
            )
        raise ValidationError(
            "This document format is not enabled for native Drive ingestion"
        )

    async def _process_single_document(
        self,
        google_drive_documents_node: Any,
        google_drive_action: Any,
        file_info: Dict[str, Any],
        doc_type: str,
        cfg: DriveIngestConfig,
        old_file: Optional[Dict[str, Any]] = None,
        source: str = "ingesting_documents",
    ) -> Dict[str, Any]:
        """Process one document (added or modified). Sets active_document, ingests, clears on completion.

        source: 'ingesting_documents' or 'failed_documents' (for retries).
        Returns dict with success (bool), doc_name (str), and ingestion_message (str).
        Always clears active_document on exit (success or exception).
        """
        doc_name = file_info.get("name", "")
        file_id = file_info.get("id", "")
        doc_url = file_info.get("url", "")
        mime_type = str(file_info.get("mimeType") or "")
        shortcut_details = file_info.get("shortcutDetails")
        if not isinstance(shortcut_details, dict):
            shortcut_details = None
        ingest_mime = (
            effective_drive_ingest_mime(mime_type, shortcut_details) or mime_type
        )

        google_drive_documents_node.active_document = doc_name
        google_drive_documents_node.active_worker = (
            native_worker_metadata() if cfg.native_action is not None else {}
        )
        google_drive_documents_node.status = "processing"
        await google_drive_documents_node.save()

        timeout_seconds = self.document_timeout or 60

        try:
            cancel_event = threading.Event()

            if not is_drive_file_pageindex_ingestible(
                doc_name, mime_type, shortcut_details
            ):
                logger.info(
                    "Skipping unsupported Google Drive file for PageIndex: %s",
                    doc_name,
                )
                return await _pop_skip_head(
                    google_drive_documents_node,
                    source=source,
                    doc_type=doc_type,
                    doc_name=doc_name,
                    ingestion_message=f"Skipped unsupported file type: {doc_name}",
                )

            if (
                cfg.skip_existing_documents
                and doc_type == "added"
                and doc_name
                and await _drive_added_fname_matches_indexed(
                    doc_name, cfg.collection_name
                )
            ):
                return await _pop_skip_head(
                    google_drive_documents_node,
                    source=source,
                    doc_type=doc_type,
                    doc_name=doc_name,
                    ingestion_message=f"Skipped (already in index): {doc_name}",
                )

            try:
                if cfg.native_action is not None:
                    if doc_type != "added" and not (
                        old_file
                        and old_file.get("version")
                        and old_file.get("id") == file_id
                    ):
                        raise ValidationError(
                            "Native Drive replacement requires revision ownership"
                        )
                result = await asyncio.wait_for(
                    self._execute_drive_document_ingest(
                        google_drive_action=google_drive_action,
                        doc_name=doc_name,
                        file_id=file_id,
                        doc_url=doc_url,
                        mime_type=ingest_mime,
                        queued_version=file_info.get("version"),
                        old_file=old_file if doc_type == "modified" else None,
                        cfg=cfg,
                        cancel_event=cancel_event,
                    ),
                    timeout=timeout_seconds,
                )
            except asyncio.TimeoutError:
                cancel_event.set()
                await self._mark_drive_ingest_failed(
                    google_drive_documents_node,
                    source=source,
                    doc_type=doc_type,
                )
                logger.warning(
                    "Document %s timed out after %ss", doc_name, timeout_seconds
                )
                return {
                    "success": False,
                    "skipped": False,
                    "doc_name": doc_name,
                    "ingestion_message": f"Timed out ingesting {doc_name}",
                }
            except ValidationError as ve:
                msg = str(ve.message) if hasattr(ve, "message") else str(ve)
                if "cannot be exported" in msg or "non-exportable" in msg.lower():
                    logger.info(
                        "Skipping non-exportable Drive file for PageIndex: %s (%s)",
                        doc_name,
                        msg,
                    )
                    return await _pop_skip_head(
                        google_drive_documents_node,
                        source=source,
                        doc_type=doc_type,
                        doc_name=doc_name,
                        ingestion_message=f"Skipped non-exportable file: {doc_name}",
                    )
                await self._mark_drive_ingest_failed(
                    google_drive_documents_node,
                    source=source,
                    doc_type=doc_type,
                )
                logger.exception("ValidationError ingesting document %s", doc_name)
                return {
                    "success": False,
                    "skipped": False,
                    "doc_name": doc_name,
                    "ingestion_message": f"Failed to ingest {doc_name}: {msg}",
                }
            except Exception:
                await self._mark_drive_ingest_failed(
                    google_drive_documents_node,
                    source=source,
                    doc_type=doc_type,
                )
                logger.exception("Error ingesting document %s", doc_name)
                return {
                    "success": False,
                    "skipped": False,
                    "doc_name": doc_name,
                    "ingestion_message": (
                        f"Failed to ingest {doc_name}"
                        if doc_type == "added"
                        else f"Failed to update {doc_name}"
                    ),
                }

            if not result.get("doc_name") or (
                cfg.native_action is not None and not result.get("_root_id")
            ):
                await self._mark_drive_ingest_failed(
                    google_drive_documents_node,
                    source=source,
                    doc_type=doc_type,
                )
                logger.error(
                    "Ingestion returned no publication result for %s", doc_name
                )
                return {
                    "success": False,
                    "skipped": False,
                    "doc_name": doc_name,
                    "ingestion_message": (
                        f"Failed to ingest {doc_name}"
                        if doc_type == "added"
                        else f"Failed to update {doc_name}"
                    ),
                }

            try:
                docs = getattr(google_drive_documents_node, source)
                if doc_type == "added":
                    docs["added"].pop(0)
                else:
                    docs["modified"].pop(0)
                    if old_file and cfg.native_action is None:
                        await delete_document(
                            old_file.get("name", ""),
                            collection_name=cfg.collection_name,
                        )
                google_drive_documents_node.active_document = ""
                google_drive_documents_node.active_worker = {}
                _sync_drive_node_status_from_queues(google_drive_documents_node)
                await google_drive_documents_node.save()
            except Exception:
                logger.exception(
                    "post-ingest sync state failed for %s (document may be indexed)",
                    doc_name,
                )
                msg = (
                    f"Added {doc_name}"
                    if doc_type == "added"
                    else f"Updated {doc_name}"
                )
                jid = result.get("jvforge_job_id")
                if jid:
                    msg = f"{msg} (jvforge job {jid})"
                msg = f"{msg} (warning: sync state not updated)"
                return {
                    "success": True,
                    "skipped": False,
                    "doc_name": doc_name,
                    "ingestion_message": msg,
                }

            msg = f"Added {doc_name}" if doc_type == "added" else f"Updated {doc_name}"
            if result.get("reconciled"):
                msg = f"Recovered publication for {doc_name}"
            jid = result.get("jvforge_job_id")
            if jid:
                msg = f"{msg} (jvforge job {jid})"

            return {
                "success": True,
                "skipped": False,
                "doc_name": doc_name,
                "ingestion_message": msg,
            }
        finally:
            # Ensure active_document is always cleared
            if google_drive_documents_node.active_document:
                google_drive_documents_node.active_document = ""
                google_drive_documents_node.active_worker = {}
                await google_drive_documents_node.save()

    async def ingest_documents_from_google_drive(
        self,
        google_drive_folders: Optional[List[dict]] = None,
        remove_deleted_documents: bool = False,
        retry_failed_documents: bool = False,
        convert_to_markdown: bool = False,
        ocr: bool = False,
        docling_ocr_engine: Optional[str] = None,
        normalize_bold_headings: bool = False,
        skip_existing_documents: bool = True,
        use_jvforge: Optional[bool] = None,
        chunking_strategy: Optional[str] = None,
        doc_description: Optional[str] = None,
        add_doc_description: Optional[bool] = None,
        enable_all_chunks: bool = False,
    ) -> dict:
        """Recursively extract and ingest PDF documents from Google Drive folders.

        Processes one document per invocation. If active_document is set, returns immediately.
        Uses agent-level lock to prevent concurrent ingestion from multiple webhook calls.

        Args:
            google_drive_folders: List of folder configs, e.g.
                [{"folder_id": "<folder_id>", "metadata": {"key": "value"}}]

        Returns:
            Dict with status and ``documents_ingested``:
            ``added``, ``updated``, ``removed`` (deleted from index when
            ``remove_deleted_documents``), ``to_be_removed`` (names cleared from
            queue when auto-delete is off).
        """
        empty_result: Dict[str, Any] = {
            "status": "error",
            "message": "",
            "documents_ingested": {
                "added": [],
                "updated": [],
                "removed": [],
                "to_be_removed": [],
            },
        }
        google_drive_action: Optional[Any] = await self.get_action("GoogleDriveAction")
        page_index_action: Optional[Any] = await self.get_action(self.page_index_action)
        if not google_drive_action:
            logger.warning(
                "No GoogleDriveAction found! Unable to retrieve documents from Google Drive"
            )
            empty_result["message"] = "No GoogleDriveAction found"
            return empty_result
        if not page_index_action:
            logger.warning(
                "No %s found! Unable to ingest documents from Google Drive",
                self.page_index_action,
            )
            empty_result["message"] = f"No {self.page_index_action} found"
            return empty_result

        # Fail here, before any folder listing or queue work, when the Drive
        # credential cannot be used. ``inspect`` guards test doubles that are
        # not real Actions and therefore have no coroutine preflight.
        preflight = getattr(google_drive_action, "assert_authorized", None)
        if inspect.iscoroutinefunction(preflight):
            await preflight()

        if not google_drive_folders:
            google_drive_folders = self.google_drive_folders
        if not google_drive_folders:
            empty_result["message"] = "No folders to ingest"
            return empty_result
        google_drive_folders = _merge_configured_exclude_sub_folders(
            google_drive_folders, self.google_drive_folders
        )

        agent = await self.get_agent()
        agent_id = str(agent.id)
        ingestion_lock = await _get_ingestion_lock(agent_id)
        async with ingestion_lock:
            return await self._ingest_documents_from_google_drive_inner(
                agent_id=agent_id,
                google_drive_folders=google_drive_folders,
                remove_deleted_documents=remove_deleted_documents,
                retry_failed_documents=retry_failed_documents,
                google_drive_action=google_drive_action,
                page_index_action=page_index_action,
                convert_to_markdown=convert_to_markdown,
                ocr=ocr,
                docling_ocr_engine=docling_ocr_engine,
                normalize_bold_headings=normalize_bold_headings,
                skip_existing_documents=skip_existing_documents,
                use_jvforge=use_jvforge,
                chunking_strategy=chunking_strategy,
                doc_description=doc_description,
                add_doc_description=add_doc_description,
                enable_all_chunks=enable_all_chunks,
            )

    async def _phase_sync_google_drive_folders(
        self,
        google_drive_folders: list,
        google_drive_action: Any,
        collection_name: str,
        skip_existing_documents: bool,
        remove_deleted_documents: bool = False,
        *,
        include_version: bool = False,
    ) -> None:
        """Phase A: list Drive trees, merge queues, persist ``GoogleDriveDocuments`` nodes.

        ``remove_deleted_documents`` is needed here, not just during ingest,
        because pruning an excluded subtree makes its files look deleted to
        ``compare_files`` — see the exclusion block below.
        """
        for google_drive_folder in google_drive_folders:
            google_drive_folder_id = google_drive_folder.get("folder_id")
            drive_id = google_drive_folder.get("drive_id")
            looks_like_shared_drive_root = bool(
                google_drive_folder_id
                and (
                    google_drive_folder_id.startswith("0A")
                    or (drive_id and google_drive_folder_id == drive_id)
                )
            )

            def _invalidate_drive_service() -> None:
                # Drop cached httplib2 client after connection errors so
                # list_files does not reuse a broken socket.
                if hasattr(google_drive_action, "_built_service"):
                    google_drive_action._built_service = None

            # Prefer files().get (supportsAllDrives) — shared drive ID is also
            # the top-level folder ID. Only fall back to drives().get on 404.
            folder_name = ""
            try:
                root_meta = await google_drive_action.get_file_metadata(
                    google_drive_folder_id, fields="id, name, driveId"
                )
                folder_name = str(root_meta.get("name") or "")
                if not drive_id:
                    drive_id = root_meta.get("driveId")
            except HttpError as e:
                status = getattr(e.resp, "status", None)
                if status in (404, "404") and looks_like_shared_drive_root:
                    try:
                        drive_meta = (
                            await google_drive_action.get_shared_drive_metadata(
                                google_drive_folder_id
                            )
                        )
                        folder_name = str(drive_meta.get("name") or "")
                        drive_id = google_drive_folder_id
                    except GoogleAuthRequiredError:
                        raise
                    except Exception:
                        logger.warning(
                            "Could not fetch Drive folder/drive name for "
                            "folder_id=%s",
                            google_drive_folder_id,
                            exc_info=True,
                        )
                        _invalidate_drive_service()
                        drive_id = drive_id or google_drive_folder_id
                else:
                    logger.warning(
                        "Could not fetch Drive folder/drive name for " "folder_id=%s",
                        google_drive_folder_id,
                        exc_info=True,
                    )
                    _invalidate_drive_service()
            except GoogleAuthRequiredError:
                # A credential problem ends the run; continuing would only
                # re-raise on the listing below with a less useful stack.
                raise
            except Exception:
                logger.warning(
                    "Could not fetch Drive folder/drive name for folder_id=%s",
                    google_drive_folder_id,
                    exc_info=True,
                )
                _invalidate_drive_service()

            if not drive_id and looks_like_shared_drive_root:
                drive_id = google_drive_folder_id

            files = await google_drive_action.list_files(
                with_link=True,
                folder_id=google_drive_folder_id,
                drive_id=drive_id,
                **({"include_version": True} if include_version else {}),
            )
            metadata = google_drive_folder.get("metadata", {})

            excluded = google_drive_folder.get("exclude_sub_folders") or []
            pruned_folder_ids = prune_excluded_sub_folders(files, excluded)
            if pruned_folder_ids:
                logger.info(
                    "Excluding %d sub folder(s) from folder_id=%s: %s",
                    len(pruned_folder_ids),
                    google_drive_folder_id,
                    ", ".join(pruned_folder_ids),
                )

            lock = await _get_folder_lock(str(self.id), google_drive_folder_id)
            async with lock:
                google_drive_documents_node = await self.node(
                    node="GoogleDriveDocuments", folder_id=google_drive_folder_id
                )

                if google_drive_documents_node:
                    old_files = google_drive_documents_node.files
                    _merge_disable_ingestion_from_old(old_files, files)
                    mark_drive_video_files_disabled(files)
                    excluded_stale_ids: Set[str] = set()
                    if pruned_folder_ids:
                        # Exclusion list may have grown since the last sync:
                        # drop queued entries for files inside now-excluded
                        # subtrees using the previous listing. Only those
                        # subtrees — not every file in the tree.
                        excluded_stale_ids = set(
                            file_ids_under_excluded_folders(
                                old_files, list(pruned_folder_ids)
                            )
                        )
                        _filter_doc_queues_for_disabled(
                            google_drive_documents_node.ingesting_documents,
                            excluded_stale_ids,
                        )
                        _filter_doc_queues_for_disabled(
                            google_drive_documents_node.failed_documents,
                            excluded_stale_ids,
                        )
                    ingesting_documents = google_drive_action.compare_files(
                        old_files=old_files, new_files=files
                    )
                    filter_drive_doc_queues_for_ingestible(ingesting_documents)
                    if excluded_stale_ids and not remove_deleted_documents:
                        # ``files`` is already pruned, so every file in a
                        # newly excluded subtree is absent from the new tree
                        # and compare_files reports it as a deletion. Merging
                        # those rows would undo the purge above in the same
                        # pass, and ``removed`` only ever drains under
                        # ``remove_deleted_documents`` — leaving the folder
                        # stuck at status "pending" forever. Excluding is not
                        # deleting: drop them unless the caller did ask for
                        # vanished documents to leave the index, in which case
                        # the removals run and the queue drains normally.
                        _filter_doc_queues_for_disabled(
                            ingesting_documents, excluded_stale_ids
                        )
                    if include_version:
                        _refresh_native_queued_additions(
                            google_drive_documents_node, ingesting_documents
                        )
                    google_drive_documents_node.files = files
                    google_drive_documents_node.folder_name = folder_name
                    google_drive_documents_node.metadata = metadata

                    for key in google_drive_documents_node.ingesting_documents:
                        if key in ingesting_documents:
                            queue = google_drive_documents_node.ingesting_documents[key]
                            existing_items: Dict[str, int] = {
                                _queue_item_file_id(item, key): idx
                                for idx, item in enumerate(queue)
                                if _queue_item_file_id(item, key)
                            }
                            for item in ingesting_documents[key]:
                                fid = _queue_item_file_id(item, key)
                                if not fid:
                                    queue.append(item)
                                elif fid in existing_items:
                                    # Replace in place; existing index stays valid.
                                    queue[existing_items[fid]] = item
                                else:
                                    # Append AND track index so subsequent items
                                    # in the same batch with the same file_id
                                    # update rather than duplicate.
                                    existing_items[fid] = len(queue)
                                    queue.append(item)

                    filter_drive_doc_queues_for_ingestible(
                        google_drive_documents_node.ingesting_documents
                    )
                    filter_drive_doc_queues_for_ingestible(
                        google_drive_documents_node.failed_documents
                    )

                    disabled = _disabled_file_ids(google_drive_documents_node.files)
                    _filter_doc_queues_for_disabled(
                        google_drive_documents_node.ingesting_documents, disabled
                    )
                    _filter_doc_queues_for_disabled(
                        google_drive_documents_node.failed_documents, disabled
                    )
                    await _prune_added_queue_skip_existing(
                        google_drive_documents_node,
                        collection_name,
                        skip_existing_documents=skip_existing_documents,
                    )
                    _sync_drive_node_status_from_queues(google_drive_documents_node)
                    await google_drive_documents_node.save()
                else:
                    _merge_disable_ingestion_from_old([], files)
                    mark_drive_video_files_disabled(files)
                    ingesting_documents = google_drive_action.compare_files(
                        old_files=[], new_files=files
                    )
                    filter_drive_doc_queues_for_ingestible(ingesting_documents)
                    disabled = _disabled_file_ids(files)
                    _filter_doc_queues_for_disabled(ingesting_documents, disabled)
                    google_drive_documents_node = await GoogleDriveDocuments.create(
                        folder_id=google_drive_folder_id,
                        folder_name=folder_name,
                        files=files,
                        metadata=metadata,
                        ingesting_documents=ingesting_documents,
                    )
                    await _prune_added_queue_skip_existing(
                        google_drive_documents_node,
                        collection_name,
                        skip_existing_documents=skip_existing_documents,
                    )
                    await self.connect(google_drive_documents_node)

    async def _check_active_google_drive_document(
        self,
        google_drive_folders: list,
        document_ingested: Dict[str, List[str]],
        *,
        native: bool = False,
    ) -> Optional[dict]:
        """Resume native queue admission only after proving the former worker is dead."""
        for google_drive_folder in google_drive_folders:
            google_drive_folder_id = google_drive_folder.get("folder_id")
            google_drive_documents_node = await self.node(
                node="GoogleDriveDocuments", folder_id=google_drive_folder_id
            )
            if (
                google_drive_documents_node
                and google_drive_documents_node.active_document
            ):
                if native:
                    try:
                        require_dead_native_owner(
                            google_drive_documents_node.active_worker
                        )
                    except ValueError:
                        pass
                    else:
                        google_drive_documents_node.active_document = ""
                        google_drive_documents_node.active_worker = {}
                        _sync_drive_node_status_from_queues(google_drive_documents_node)
                        await google_drive_documents_node.save()
                        continue
                return {
                    "status": "completed",
                    "message": (
                        f"Document {google_drive_documents_node.active_document} "
                        "is currently being processed. Please try again later."
                    ),
                    "documents_ingested": document_ingested,
                }
        return None

    async def _phase_pick_and_process_google_drive_document(
        self,
        google_drive_folders: list,
        remove_deleted_documents: bool,
        retry_failed_documents: bool,
        google_drive_action: Any,
        cfg_template: DriveIngestConfig,
        document_ingested: Dict[str, List[str]],
    ) -> dict:
        """Phase C: pick one queued document (or removals batch) and process."""
        collection_name = cfg_template.collection_name
        for google_drive_folder in google_drive_folders:
            google_drive_folder_id = google_drive_folder.get("folder_id")
            google_drive_documents_node = await self.node(
                node="GoogleDriveDocuments", folder_id=google_drive_folder_id
            )

            if not google_drive_documents_node:
                continue

            ing = google_drive_documents_node.ingesting_documents
            fd = google_drive_documents_node.failed_documents
            has_ingest = bool(ing["added"] or ing["modified"] or ing["removed"])
            has_failed = bool(fd["added"] or fd["modified"] or fd["removed"])
            if retry_failed_documents and has_failed:
                ingesting_documents = fd
                ingest_source = "failed_documents"
            elif has_ingest:
                ingesting_documents = ing
                ingest_source = "ingesting_documents"
            else:
                continue

            await _pop_disabled_head_queues(
                google_drive_documents_node, ingesting_documents
            )

            metadata = google_drive_folder.get("metadata", {})
            cfg = replace(cfg_template, metadata=dict(metadata or {}))

            # When auto-delete is enabled, process removals FIRST so that a
            # deleted file (e.g. "xxx.pdf") is removed from the PageIndex
            # before any newly added file with the same name is ingested.
            # Otherwise the skip-existing check would skip the new file
            # because the old one is still in the index. Per-invocation
            # one-unit semantics still hold: the removals batch returns
            # here, and the added file is ingested on the next sync run.
            if remove_deleted_documents and ingesting_documents["removed"]:
                remove_docs_names = []
                for removed_doc in list(ingesting_documents["removed"]):
                    try:
                        await delete_document(
                            removed_doc.get("name", ""),
                            collection_name=collection_name,
                        )
                        document_ingested["removed"].append(removed_doc.get("name", ""))
                        remove_docs_names.append(removed_doc.get("name", ""))
                        ingesting_documents["removed"].remove(removed_doc)
                    except Exception as e:
                        google_drive_documents_node.failed_documents["removed"].append(
                            removed_doc
                        )
                        ingesting_documents["removed"].remove(removed_doc)
                        _sync_drive_node_status_from_queues(google_drive_documents_node)
                        await google_drive_documents_node.save()
                        logger.error("Error deleting document: %s", e, exc_info=True)
                        failed_name = removed_doc.get("name", "")
                        return {
                            "status": "completed",
                            "message": f"Failed to delete {failed_name}",
                            "documents_ingested": document_ingested,
                        }
                if ingest_source == "ingesting_documents":
                    google_drive_documents_node.ingesting_documents = (
                        ingesting_documents
                    )
                _sync_drive_node_status_from_queues(google_drive_documents_node)
                await google_drive_documents_node.save()
                ingestion_message = (
                    f"Deleted {', '.join(remove_docs_names)}"
                    if remove_docs_names
                    else "Removed documents processed"
                )
                return {
                    "status": "completed",
                    "message": ingestion_message,
                    "documents_ingested": document_ingested,
                }

            if ingesting_documents["added"]:
                new_file = ingesting_documents["added"][0]
                result = await self._process_single_document(
                    google_drive_documents_node=google_drive_documents_node,
                    google_drive_action=google_drive_action,
                    file_info=new_file,
                    doc_type="added",
                    cfg=cfg,
                    source=ingest_source,
                )
                if result["success"] and not result.get("skipped"):
                    document_ingested["added"].append(result["doc_name"])
                return {
                    "status": "completed",
                    "message": result["ingestion_message"],
                    "documents_ingested": document_ingested,
                }

            if ingesting_documents["modified"]:
                modified_result = ingesting_documents["modified"][0]
                if isinstance(modified_result, dict) and "new" in modified_result:
                    new_file = modified_result["new"]
                    old_file = modified_result["old"]
                else:
                    new_file = modified_result
                    old_file = None
                result = await self._process_single_document(
                    google_drive_documents_node=google_drive_documents_node,
                    google_drive_action=google_drive_action,
                    file_info=new_file,
                    doc_type="modified",
                    cfg=cfg,
                    old_file=old_file,
                    source=ingest_source,
                )
                if result["success"] and not result.get("skipped"):
                    document_ingested["updated"].append(result["doc_name"])
                return {
                    "status": "completed",
                    "message": result["ingestion_message"],
                    "documents_ingested": document_ingested,
                }

            if ingesting_documents["removed"]:
                if remove_deleted_documents:
                    remove_docs_names = []
                    for removed_doc in list(ingesting_documents["removed"]):
                        try:
                            await delete_document(
                                removed_doc.get("name", ""),
                                collection_name=collection_name,
                            )
                            document_ingested["removed"].append(
                                removed_doc.get("name", "")
                            )
                            remove_docs_names.append(removed_doc.get("name", ""))
                            ingesting_documents["removed"].remove(removed_doc)
                        except Exception as e:
                            google_drive_documents_node.failed_documents[
                                "removed"
                            ].append(removed_doc)
                            ingesting_documents["removed"].remove(removed_doc)
                            _sync_drive_node_status_from_queues(
                                google_drive_documents_node
                            )
                            await google_drive_documents_node.save()
                            logger.error(
                                "Error deleting document: %s", e, exc_info=True
                            )
                            return {
                                "status": "completed",
                                "message": f"Failed to delete {removed_doc.get('name', '')}",
                                "documents_ingested": document_ingested,
                            }
                else:
                    document_ingested["to_be_removed"].extend(
                        [r.get("name", "") for r in ingesting_documents["removed"]]
                    )
                    ingesting_documents["removed"] = []
                    remove_docs_names = []

                if ingest_source == "ingesting_documents":
                    google_drive_documents_node.ingesting_documents = (
                        ingesting_documents
                    )
                _sync_drive_node_status_from_queues(google_drive_documents_node)
                await google_drive_documents_node.save()
                ingestion_message = (
                    f"Deleted {', '.join(remove_docs_names)}"
                    if remove_docs_names
                    else "Removed documents processed"
                )
                return {
                    "status": "completed",
                    "message": ingestion_message,
                    "documents_ingested": document_ingested,
                }

            if (
                not ingesting_documents["added"]
                and not ingesting_documents["modified"]
                and not ingesting_documents["removed"]
            ):
                _sync_drive_node_status_from_queues(google_drive_documents_node)
                await google_drive_documents_node.save()
                break

        logger.warning("No pending documents to ingest")
        return {
            "status": "completed",
            "message": "No pending documents to ingest",
            "documents_ingested": document_ingested,
        }

    async def _ingest_documents_from_google_drive_inner(
        self,
        agent_id: str,
        google_drive_folders: list,
        remove_deleted_documents: bool,
        retry_failed_documents: bool,
        google_drive_action: Any,
        page_index_action: Any,
        convert_to_markdown: bool = False,
        ocr: bool = False,
        docling_ocr_engine: Optional[str] = None,
        normalize_bold_headings: bool = False,
        skip_existing_documents: bool = True,
        use_jvforge: Optional[bool] = None,
        chunking_strategy: Optional[str] = None,
        doc_description: Optional[str] = None,
        add_doc_description: Optional[bool] = None,
        enable_all_chunks: bool = False,
    ) -> dict:
        """Inner ingestion logic (called with ingestion lock held)."""
        ocr_eff, docling_eff = _drive_resolve_docling_ocr(docling_ocr_engine, ocr)
        initialize_pageindex_database(app_id=await _get_app_id_from_node())
        logger.info(
            "PageIndex Google Drive Sync: starting ingestion for %d folder(s) "
            "(retry_failed=%s use_jvforge=%s convert_to_markdown=%s ocr=%s "
            "docling_ocr_engine=%s normalize_bold_headings=%s "
            "skip_existing=%s remove_deleted=%s)",
            len(google_drive_folders),
            retry_failed_documents,
            use_jvforge,
            convert_to_markdown,
            ocr_eff,
            docling_eff,
            normalize_bold_headings,
            skip_existing_documents,
            remove_deleted_documents,
        )
        document_ingested: Dict[str, List[str]] = {
            "added": [],
            "updated": [],
            "removed": [],
            "to_be_removed": [],
        }

        collection_name = page_index_action.resolve_collection()
        native = await native_harness_action(await self.get_agent())
        if native is not None:
            require_native_local_ownership()
            if not page_index_action.enabled or collection_name != agent_id:
                raise ValidationError(
                    "Native Drive ingestion requires this agent's PageIndex collection"
                )
            if (
                convert_to_markdown
                or remove_deleted_documents
                or normalize_bold_headings
                or chunking_strategy
                or resolve_effective_jvforge_base(
                    (get_jvagent_jvforge_base_url() or "").strip(),
                    use_jvforge=use_jvforge,
                )
            ):
                raise ValidationError(
                    "Native Drive ingestion requires local indexing of new documents"
                )
            skip_existing_documents = False
        model_action = (
            None if native is not None else await page_index_action.get_model_action()
        )
        node_summary = page_index_action.config.get("node_summary")
        model = page_index_action.config.get("model")

        cfg_template = DriveIngestConfig(
            collection_name=collection_name,
            metadata={},
            model=model,
            model_action=model_action,
            node_summary=node_summary,
            agent_id=agent_id,
            page_index_action=page_index_action,
            convert_to_markdown=convert_to_markdown,
            ocr=ocr_eff,
            docling_ocr_engine=docling_eff,
            normalize_bold_headings=normalize_bold_headings,
            skip_existing_documents=skip_existing_documents,
            use_jvforge=use_jvforge,
            chunking_strategy=chunking_strategy,
            doc_description=doc_description,
            add_doc_description=add_doc_description,
            enable_all_chunks=enable_all_chunks,
            native_action=native,
        )

        if native is not None:
            busy = await self._check_active_google_drive_document(
                google_drive_folders, document_ingested, native=True
            )
            if busy is not None:
                return busy

        await self._phase_sync_google_drive_folders(
            google_drive_folders,
            google_drive_action,
            collection_name,
            skip_existing_documents,
            remove_deleted_documents=remove_deleted_documents,
            **({"include_version": True} if native is not None else {}),
        )

        if native is None:
            busy = await self._check_active_google_drive_document(
                google_drive_folders, document_ingested
            )
            if busy is not None:
                return busy

        return await self._phase_pick_and_process_google_drive_document(
            google_drive_folders=google_drive_folders,
            remove_deleted_documents=remove_deleted_documents,
            retry_failed_documents=retry_failed_documents,
            google_drive_action=google_drive_action,
            cfg_template=cfg_template,
            document_ingested=document_ingested,
        )

    async def update_google_drive_documents(
        self,
        folder_id: str,
        *,
        folder_name: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        status: Optional[str] = None,
        ingesting_documents: Optional[Dict[str, Any]] = None,
        failed_documents: Optional[Dict[str, Any]] = None,
        active_document: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update a connected ``GoogleDriveDocuments`` node (lookup by Drive ``folder_id``)."""
        node = await self.node(node="GoogleDriveDocuments", folder_id=folder_id)
        if not node:
            raise ValidationError(
                message=f"No GoogleDriveDocuments node for folder_id={folder_id}",
                details={"folder_id": folder_id},
            )

        if folder_name is not None:
            node.folder_name = folder_name
        if metadata is not None:
            base = dict(node.metadata) if node.metadata else {}
            base.update(metadata)
            node.metadata = base

        queues_touched = False
        if ingesting_documents is not None:
            node.ingesting_documents = _validate_doc_queues_payload(
                ingesting_documents, label="ingesting_documents"
            )
            queues_touched = True
        if failed_documents is not None:
            node.failed_documents = _validate_doc_queues_payload(
                failed_documents, label="failed_documents"
            )
            queues_touched = True
        if active_document is not None:
            node.active_document = active_document
            node.active_worker = {}

        if status is not None:
            s = str(status).strip()
            if s not in _GOOGLE_DRIVE_DOCUMENTS_STATUS_ALLOW:
                raise ValidationError(
                    message="Invalid status for GoogleDriveDocuments node",
                    details={
                        "status": s,
                        "allowed": sorted(_GOOGLE_DRIVE_DOCUMENTS_STATUS_ALLOW),
                    },
                )
            node.status = s
        elif queues_touched:
            _sync_drive_node_status_from_queues(node)

        await node.save()

        ing = node.ingesting_documents
        fd = node.failed_documents
        return {
            "folder_id": node.folder_id,
            "folder_name": node.folder_name or "",
            "metadata": dict(node.metadata) if node.metadata else {},
            "status": node.status,
            "active_document": node.active_document or "",
            "ingesting_documents": {
                "added": list(ing.get("added") or []),
                "modified": list(ing.get("modified") or []),
                "removed": list(ing.get("removed") or []),
            },
            "failed_documents": {
                "added": list(fd.get("added") or []),
                "modified": list(fd.get("modified") or []),
                "removed": list(fd.get("removed") or []),
            },
        }

    async def delete_google_drive_documents(
        self, document_id: Optional[str] = None
    ) -> List[str]:
        """Delete Google Drive folder sync nodes.

        When ``document_id`` is set, it is the **Google Drive folder id**
        (``GoogleDriveDocuments.folder_id``), not the graph node id.
        When omitted, all folder nodes for this action are deleted.
        """
        deleted: List[str] = []
        google_drive_documents_nodes = await self.nodes(node=GoogleDriveDocuments)
        for node in google_drive_documents_nodes:
            if document_id:
                if str(node.folder_id) == str(document_id):
                    await node.delete()
                    deleted.append(str(node.id))
            else:
                await node.delete()
                deleted.append(str(node.id))
        return deleted

    async def prioritize_google_drive_file_for_ingest(
        self, folder_id: str, file_id: str
    ) -> Dict[str, Any]:
        """Move a file to the front of its ingest or failed bucket, or enqueue it for re-ingest."""
        google_drive_documents_node = await self.node(
            node="GoogleDriveDocuments", folder_id=folder_id
        )
        if not google_drive_documents_node:
            raise ValidationError(
                message=f"No GoogleDriveDocuments node for folder_id={folder_id}",
                details={"folder_id": folder_id},
            )

        tree_files = list(google_drive_documents_node.files or [])
        tree_file = _find_file_dict_in_tree(tree_files, file_id)
        if tree_file and tree_file.get("disable_ingestion"):
            raise ValidationError(
                message="Cannot prioritize a file with Skip ingest enabled",
                details={"folder_id": folder_id, "file_id": file_id},
            )

        cfg_excl: List[str] = []
        for cfg in self.google_drive_folders or []:
            if isinstance(cfg, dict) and str(cfg.get("folder_id") or "") == str(
                folder_id
            ):
                cfg_excl = list(cfg.get("exclude_sub_folders") or [])
                break
        if tree_file and str(file_id) in set(
            file_ids_under_excluded_folders(tree_files, cfg_excl)
        ):
            raise ValidationError(
                message="Cannot prioritize a file in an excluded sub folder",
                details={
                    "folder_id": folder_id,
                    "file_id": file_id,
                    "name": str(tree_file.get("name") or ""),
                    "mimeType": str(tree_file.get("mimeType") or ""),
                },
            )

        prioritized_in: Optional[str] = None
        if _extract_and_prepend_queue_item(
            google_drive_documents_node.ingesting_documents, file_id
        ):
            prioritized_in = "ingesting"
        elif _extract_and_prepend_queue_item(
            google_drive_documents_node.failed_documents, file_id
        ):
            prioritized_in = "failed"
        else:
            if not tree_file:
                raise ValidationError(
                    message=f"File id not found under folder: {file_id}",
                    details={"folder_id": folder_id, "file_id": file_id},
                )
            name = str(tree_file.get("name") or "")
            mime = str(tree_file.get("mimeType") or "")
            shortcut_details = tree_file.get("shortcutDetails")
            if not isinstance(shortcut_details, dict):
                shortcut_details = None
            if not is_drive_file_pageindex_ingestible(name, mime, shortcut_details):
                google_drive_action = await self.get_action("GoogleDriveAction")
                if google_drive_action:
                    try:
                        meta = await google_drive_action.get_file_metadata(
                            str(file_id),
                            fields="name, mimeType, shortcutDetails",
                        )
                    except Exception:
                        meta = None
                    if isinstance(meta, dict):
                        if meta.get("name"):
                            tree_file["name"] = meta["name"]
                            name = str(meta["name"])
                        if meta.get("mimeType"):
                            tree_file["mimeType"] = meta["mimeType"]
                            mime = str(meta["mimeType"])
                        if meta.get("shortcutDetails"):
                            tree_file["shortcutDetails"] = meta["shortcutDetails"]
                            shortcut_details = (
                                meta["shortcutDetails"]
                                if isinstance(meta["shortcutDetails"], dict)
                                else shortcut_details
                            )
            if not is_drive_file_pageindex_ingestible(name, mime, shortcut_details):
                raise ValidationError(
                    message="File type is not supported for PageIndex ingestion",
                    details={
                        "folder_id": folder_id,
                        "file_id": file_id,
                        "name": name,
                        "mimeType": mime,
                        "targetMimeType": effective_drive_ingest_mime(
                            mime, shortcut_details
                        ),
                    },
                )
            mod = list(
                google_drive_documents_node.ingesting_documents.get("modified") or []
            )
            google_drive_documents_node.ingesting_documents["modified"] = [
                {"new": copy.deepcopy(tree_file), "old": None},
            ] + mod
            prioritized_in = "enqueued"

        filter_drive_doc_queues_for_ingestible(
            google_drive_documents_node.ingesting_documents
        )
        filter_drive_doc_queues_for_ingestible(
            google_drive_documents_node.failed_documents
        )
        disabled = _disabled_file_ids(google_drive_documents_node.files)
        _filter_doc_queues_for_disabled(
            google_drive_documents_node.ingesting_documents, disabled
        )
        _filter_doc_queues_for_disabled(
            google_drive_documents_node.failed_documents, disabled
        )
        _sync_drive_node_status_from_queues(google_drive_documents_node)
        await google_drive_documents_node.save()
        return {
            "folder_id": folder_id,
            "file_id": str(file_id),
            "prioritized_in": prioritized_in,
        }

    async def clear_google_drive_file_from_queues(
        self, folder_id: str, file_id: str
    ) -> Dict[str, Any]:
        """Remove a file from ingesting and failed queues (does not change PageIndex index)."""
        google_drive_documents_node = await self.node(
            node="GoogleDriveDocuments", folder_id=folder_id
        )
        if not google_drive_documents_node:
            raise ValidationError(
                message=f"No GoogleDriveDocuments node for folder_id={folder_id}",
                details={"folder_id": folder_id},
            )

        _strip_file_id_from_doc_queues(
            google_drive_documents_node.ingesting_documents, file_id
        )
        _strip_file_id_from_doc_queues(
            google_drive_documents_node.failed_documents, file_id
        )
        _sync_drive_node_status_from_queues(google_drive_documents_node)
        await google_drive_documents_node.save()
        return {
            "folder_id": folder_id,
            "file_id": str(file_id),
            "cleared": True,
        }

    async def set_google_drive_file_ingestion(
        self,
        folder_id: str,
        file_id: str,
        disable_ingestion: bool,
    ) -> Dict[str, Any]:
        """Set ``disable_ingestion`` on a file in ``files`` and drop it from queues when disabling."""
        google_drive_documents_node = await self.node(
            node="GoogleDriveDocuments", folder_id=folder_id
        )
        if not google_drive_documents_node:
            raise ValidationError(
                message=f"No GoogleDriveDocuments node for folder_id={folder_id}",
                details={"folder_id": folder_id},
            )

        found = False

        def walk(items: List[Dict[str, Any]]) -> None:
            nonlocal found
            for it in items:
                if str(it.get("id")) == str(file_id):
                    it["disable_ingestion"] = bool(disable_ingestion)
                    found = True
                nested = it.get("files")
                if nested:
                    walk(nested)

        walk(google_drive_documents_node.files)
        if not found:
            raise ValidationError(
                message=f"File id not found under folder: {file_id}",
                details={"folder_id": folder_id, "file_id": file_id},
            )

        if disable_ingestion:
            for q in (
                google_drive_documents_node.ingesting_documents,
                google_drive_documents_node.failed_documents,
            ):
                for key in ("added", "modified", "removed"):
                    q[key] = [
                        x
                        for x in (q.get(key) or [])
                        if _queue_item_file_id(x, key) != str(file_id)
                    ]

        _sync_drive_node_status_from_queues(google_drive_documents_node)
        await google_drive_documents_node.save()
        return {
            "folder_id": folder_id,
            "file_id": file_id,
            "disable_ingestion": bool(disable_ingestion),
        }

    async def get_google_drive_documents(self) -> List[Dict[str, Any]]:
        """Return all connected ``GoogleDriveDocuments`` folder sync nodes for this action."""
        google_drive_documents_nodes = await self.nodes(node=GoogleDriveDocuments)
        google_drive_documents = []
        for google_drive_documents_node in google_drive_documents_nodes:
            fid = google_drive_documents_node.folder_id
            google_drive_documents.append(
                {
                    "node_id": str(google_drive_documents_node.id),
                    "document_id": fid,
                    "folder_id": fid,
                    "folder_name": google_drive_documents_node.folder_name or "",
                    "ingesting_documents": google_drive_documents_node.ingesting_documents,
                    "status": google_drive_documents_node.status,
                    "active_document": google_drive_documents_node.active_document,
                    "metadata": google_drive_documents_node.metadata,
                    "files": google_drive_documents_node.files,
                    "failed_documents": google_drive_documents_node.failed_documents,
                }
            )
        return google_drive_documents

    # action configuration

    async def _apply_env_defaults(self) -> None:
        """Apply environment variable defaults for missing configuration.

        Sets the following from environment variables if not already configured:
        - base_url from JVAGENT_PUBLIC_BASE_URL

        This allows users to set these values once in their .env file
        instead of configuring them per-action in agent.yaml.
        """
        # Application Base URL
        if not self.base_url or not self.base_url.strip():
            env_base_url = get_public_base_url()
            if env_base_url:
                self.base_url = env_base_url
                await self.save()

    def is_configured(self) -> bool:
        """Return True if this action has a valid ``base_url`` for webhook generation."""
        # Check for required fields - must be non-empty strings
        if not self.base_url:
            return False

        # Validate URL formats
        if not self.base_url.startswith(("http://", "https://")):
            return False

        return True

    async def get_webhook_url(
        self, allowed_ip: Optional[str] = None, regenerate: bool = False
    ) -> str:
        """Generate or retrieve secure webhook URL with API key authentication."""
        if not self.base_url or not self.base_url.strip():
            raise ValidationError(
                "base_url (JVAGENT_PUBLIC_BASE_URL) is required for webhook URL generation"
            )
        if not self.base_url.startswith(("http://", "https://")):
            raise ValidationError(
                f"base_url must be a valid HTTP/HTTPS URL, got: {self.base_url}"
            )

        try:
            agent = await self.get_agent()
            agent_id = str(agent.id)
            expected_url_base = f"{self.base_url}/api/page_index_google_drive_sync/interact/webhook/{agent_id}"

            prime_ctx = GraphContext(database=get_prime_database())
            api_key_service = APIKeyService(context=prime_ctx)

            if (
                not regenerate
                and self.webhook_url
                and "?api_key=" in self.webhook_url
                and self.webhook_url.startswith(expected_url_base)
            ):
                # When allowed_ip is specified, verify existing key's IPs match
                if allowed_ip is not None and self.webhook_api_key_id:
                    try:
                        existing_key = await api_key_service.get_key(
                            self.webhook_api_key_id
                        )
                        if existing_key and existing_key.is_active:
                            requested_ips = [allowed_ip] if allowed_ip else []
                            existing_ips = (
                                getattr(existing_key, "allowed_ips", None) or []
                            )
                            if requested_ips == existing_ips:
                                return self.webhook_url
                        # IP mismatch or key invalid - fall through to regenerate
                    except Exception:
                        pass  # Fall through to regenerate on error
                else:
                    return self.webhook_url

            system_user_id = await get_or_create_system_user()

            if regenerate and self.webhook_api_key_id:
                try:
                    await api_key_service.revoke_key(
                        self.webhook_api_key_id, system_user_id
                    )
                except Exception:
                    pass

            plaintext_key, api_key = await api_key_service.generate_key(
                user_id=system_user_id,
                name=f"PageIndex Google Drive Sync Webhook - {agent.name}",
                permissions=["webhook:pageindex_google_drive_sync_action"],
                expires_in_days=None,
                allowed_ips=[allowed_ip] if allowed_ip else [],
                allowed_endpoints=[
                    "/api/page_index_google_drive_sync/interact/webhook/*"
                ],
                key_prefix="jv_",
            )

            self.webhook_api_key_id = api_key.id
            self.webhook_url = f"{expected_url_base}?api_key={plaintext_key}"
            await self.save()
            return self.webhook_url

        except DatabaseError:
            raise
        except Exception as e:
            raise ValidationError("Webhook URL generation failed: %s" % (e,))

    async def _ensure_webhook_url_if_configured(
        self, *, require_enabled: bool, skip_log_context: Optional[str]
    ) -> None:
        await self._apply_env_defaults()
        if not self.is_configured():
            if skip_log_context:
                logger.debug(
                    "Page Index Google Drive Sync action not configured, skipping %s",
                    skip_log_context,
                )
            return
        if require_enabled and not self.enabled:
            return
        try:
            if not self.webhook_url:
                await self.get_webhook_url()
        except Exception as e:
            logger.error(
                "Error ensuring Page Index Google Drive Sync webhook URL: %s",
                e,
                exc_info=True,
            )

    async def on_register(self) -> None:
        """Called when action is registered. Validates configuration."""
        await self._apply_env_defaults()
        if not self.is_configured():
            logger.debug("Page Index Google Drive Sync action not configured")
            return
        logger.debug("Page Index Google Drive Sync action registered")

    async def on_reload(self) -> None:
        """Called when action is reloaded. Re-registers session with current webhook URL."""
        await self._ensure_webhook_url_if_configured(
            require_enabled=False, skip_log_context="reload"
        )

    async def on_startup(self) -> None:
        """Initialize webhook URL when the action is enabled at app startup."""
        await self._ensure_webhook_url_if_configured(
            require_enabled=True, skip_log_context=None
        )

    async def on_deregister(self) -> None:
        await super().on_deregister()
        aid = str(self.id)
        prefix = f"{aid}:"
        async with _sync_locks_guard:
            for k in list(_sync_locks.keys()):
                if k.startswith(prefix):
                    del _sync_locks[k]
        agid = self.agent_id
        if agid:
            async with _ingestion_locks_guard:
                _ingestion_locks.pop(agid, None)


from . import endpoints  # noqa: F401  # register HTTP routes when action module loads
