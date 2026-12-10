"""Source review for the app-local reference Storefront Action."""

import hashlib
from pathlib import Path
from typing import Any, Sequence

import yaml

from jvagent.action.loader.info_yaml import extract_action_name

_STOREFRONT = "contrib/storefront"
_STOREFRONT_FILES = {
    "__init__.py": "sha256:a1a5f173cd2d1d525cf65015ced79eae17b3a79b5b840db84fe585eb46f25e94",
    "info.yaml": "sha256:6c5985a0ebbc16b650f173bf2a5601af0d41e3b4850c3cbe2803a5bbdc1d3543",
    "storefront_action.py": "sha256:8cc74d05f0a19ef98262f104c0a256e35579bec9cadec63e7cf95386602a9f51",
}
_MAX_SOURCE_BYTES = 65_536


def _read_source(path: Path) -> bytes:
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("Review requires a regular app-local source file")
    with path.open("rb") as stream:
        data = stream.read(_MAX_SOURCE_BYTES + 1)
    if len(data) > _MAX_SOURCE_BYTES:
        raise ValueError("App-local source exceeds the review bound")
    return data


def review_reference_consumers(
    root: Path, agent_dir: Path, actions: Sequence[dict[str, Any]]
) -> set[str]:
    """Recognize only the reviewed Storefront sources and a unique package name.

    The Action performs in-memory catalog reads. It calls neither VisionAction
    nor any model service. Metadata and code are checked without importing a plugin.
    """
    configured = [action for action in actions if action["action"] == _STOREFRONT]
    if len(configured) != 1 or set(configured[0]) - {"action", "context"}:
        return set()
    context = configured[0].get("context", {})
    if (
        not isinstance(context, dict)
        or set(context) - {"enabled"}
        or type(context.get("enabled", True)) is not bool
    ):
        return set()

    directory = agent_dir / "actions" / _STOREFRONT
    try:
        if any(
            "sha256:" + hashlib.sha256(_read_source(directory / name)).hexdigest()
            != digest
            for name, digest in _STOREFRONT_FILES.items()
        ):
            return set()
        # Dependency resolution searches contrib descriptors across the app.
        # A second descriptor claiming this package could change the caller.
        for index, path in enumerate(
            (root / "agents").glob("*/*/actions/contrib/*/info.yaml"), 1
        ):
            if index > 128:
                return set()
            if path == directory / "info.yaml":
                continue
            metadata = yaml.safe_load(_read_source(path))
            package = metadata.get("package", {}) if isinstance(metadata, dict) else {}
            if (
                isinstance(package, dict)
                and extract_action_name(package, path.parent) == "storefront"
            ):
                return set()
    except (
        OSError,
        TypeError,
        ValueError,
        UnicodeError,
        yaml.YAMLError,
        RecursionError,
        RuntimeError,
    ):
        return set()
    return {_STOREFRONT}
