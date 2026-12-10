"""Dependency installer for action pip dependencies.

This module provides functionality to install pip dependencies specified in
action info.yaml files before actions are loaded.

Pip dependencies are specified in the info.yaml file under:
  package:
    dependencies:
      pip:
        - package1>=1.0.0
        - package2==2.3.0
        - package3

Dependencies are automatically installed during action discovery, ensuring
they are available before the action module is imported.
"""

import logging
import subprocess
import sys
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

_PIP_INSTALL_TIMEOUT_SEC = 120


def _is_allowed_pip_spec(dep: str) -> bool:
    """Reject VCS/URL specs — runtime install is PyPI-only."""
    lowered = dep.strip().lower()
    if lowered.startswith(("git+", "http://", "https://", "file:", "ssh://")):
        return False
    if "@" in dep and "://" in dep.split("@", 1)[-1]:
        return False
    return True


def install_pip_dependencies(
    dependencies: List[str],
    action_name: str,
    upgrade: bool = False,
    skip_if_installed: bool = True,
) -> bool:
    """Install pip dependencies for an action.

    Args:
        dependencies: List of pip package specifications (e.g., ["requests>=2.25.0", "numpy"])
        action_name: Name of the action (for logging)
        upgrade: If True, upgrade packages if already installed
        skip_if_installed: If True, check if packages are already installed before attempting install

    Returns:
        True if installation succeeded, False otherwise
    """
    if not dependencies:
        return True

    if not isinstance(dependencies, list):
        logger.warning(
            f"Action {action_name}: dependencies.pip must be a list, got {type(dependencies)}"
        )
        return False

    # Filter out empty strings; reject pip option injection (specs starting with -).
    raw_deps = [dep.strip() for dep in dependencies if dep and dep.strip()]
    dependencies = []
    for dep in raw_deps:
        if dep.startswith("-"):
            logger.error(
                "Action %s: rejecting pip dependency that looks like an option: %r",
                action_name,
                dep,
            )
            return False
        try:
            from packaging.requirements import Requirement

            dependencies.append(str(Requirement(dep)))
        except Exception:
            # Allow simple PyPI names only — reject VCS/URL specs.
            if not _is_allowed_pip_spec(dep):
                logger.error(
                    "Action %s: rejecting non-PyPI pip dependency: %r",
                    action_name,
                    dep,
                )
                return False
            if any(c.isspace() for c in dep):
                logger.error(
                    "Action %s: rejecting invalid pip dependency: %r",
                    action_name,
                    dep,
                )
                return False
            dependencies.append(dep)

    if not dependencies:
        return True

    # If skip_if_installed is True and not upgrading, check which packages need installation
    if skip_if_installed and not upgrade:
        packages_to_install = []
        for dep in dependencies:
            if not check_pip_dependency_installed(dep):
                packages_to_install.append(dep)

        if not packages_to_install:
            return True

        dependencies = packages_to_install

    logger.info(
        f"Installing pip dependencies for action {action_name}: {', '.join(dependencies)}"
    )

    try:
        # Build pip install command
        cmd = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--quiet",
            "--no-warn-script-location",
        ]

        if upgrade:
            cmd.append("--upgrade")

        # Add dependencies
        cmd.extend(dependencies)

        # Run pip install
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,  # Don't raise exception, handle manually
            timeout=_PIP_INSTALL_TIMEOUT_SEC,
        )

        if result.returncode == 0:
            logger.debug(
                f"Successfully installed dependencies for action {action_name}"
            )
            return True
        else:
            logger.error(
                f"Failed to install dependencies for action {action_name}: "
                f"{result.stderr or result.stdout}"
            )
            return False

    except subprocess.TimeoutExpired:
        logger.error(
            "Timed out installing dependencies for action %s after %ss",
            action_name,
            _PIP_INSTALL_TIMEOUT_SEC,
        )
        return False
    except Exception as e:
        logger.error(
            f"Error installing dependencies for action {action_name}: {e}",
            exc_info=True,
        )
        return False


def install_action_dependencies(metadata: Dict[str, Any], action_name: str) -> bool:
    """Install dependencies for an action from its metadata.

    Extracts pip dependencies from the dependencies.pip field in the action's
    info.yaml metadata and installs them.

    When ``JVAGENT_DISABLE_RUNTIME_PIP_INSTALL=true``, runtime installs are skipped.
    If the action still declares ``dependencies.pip``, logs an error and returns
    False so operators pre-install wheels in the image or requirements file.

    Args:
        metadata: Action metadata dictionary (from info.yaml)
        action_name: Name of the action (for logging)

    Returns:
        True if installation succeeded or no dependencies, False otherwise
    """
    # Extract dependencies from package.dependencies
    package = metadata.get("package", {})
    if not isinstance(package, dict):
        return True

    dependencies = package.get("dependencies", {})
    if not isinstance(dependencies, dict):
        return True

    # Extract pip dependencies
    pip_deps = dependencies.get("pip", [])
    if not pip_deps:
        return True

    from jvspatial.env import env

    disable_runtime_pip = env("JVAGENT_DISABLE_RUNTIME_PIP_INSTALL", default="").lower()
    if disable_runtime_pip in ("true", "1", "yes", "on"):
        missing = [dep for dep in pip_deps if not check_pip_dependency_installed(dep)]
        if not missing:
            return True
        logger.error(
            "Action %s declares package.dependencies.pip but "
            "JVAGENT_DISABLE_RUNTIME_PIP_INSTALL is set; add these packages to your "
            "deployment image or requirements.txt: %s",
            action_name,
            missing,
        )
        return False

    # Install pip dependencies
    return install_pip_dependencies(pip_deps, action_name)


def check_pip_dependency_installed(package_spec: str) -> bool:
    """Check if a pip package is installed and satisfies the version spec.

    Uses ``importlib.metadata`` — no import of the probed package (imports
    have side effects and are slow) and no ``pip list`` subprocess per
    package at boot. Version specifiers are honored; a spec that cannot be
    parsed falls back to a name-presence check.

    Args:
        package_spec: Package specification (e.g., "requests>=2.25.0" or "numpy")

    Returns:
        True if package is installed and meets requirements, False otherwise
    """
    from importlib import metadata

    try:
        from packaging.requirements import Requirement

        req: Any = Requirement(package_spec.strip())
        name = req.name
        specifier = req.specifier
    except Exception:
        # Unparseable spec — fall back to a bare distribution-name probe.
        name = (
            package_spec.split(">=")[0]
            .split("==")[0]
            .split("!=")[0]
            .split("<=")[0]
            .split(">")[0]
            .split("<")[0]
            .split("[")[0]
            .strip()
        )
        specifier = None

    try:
        installed_version = metadata.version(name)
    except metadata.PackageNotFoundError:
        return False
    if specifier is None or not str(specifier):
        return True
    try:
        return installed_version in specifier
    except Exception:
        return True
