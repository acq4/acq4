#!/usr/bin/env python3
"""Interactive installer wizard for ACQ4."""
from __future__ import annotations

import argparse
import datetime
import os
import queue
import re
import shutil
import shlex
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Callable, Dict, Iterable, List, Optional, Tuple, cast
from urllib.error import URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import urlopen

from PyQt6 import QtCore, QtGui, QtWidgets

try:
    import tomllib  # type: ignore[attr-defined]
except ModuleNotFoundError:  # pragma: no cover - fallback for Python < 3.11
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:  # pragma: no cover - last resort
        tomllib = None  # type: ignore[assignment]


ARG_INSTALL_PATH = "--install-path"
ARG_BRANCH = "--branch"
ARG_REPO_URL = "--repo-url"
ARG_OPTIONAL_DEP = "--optional-dep"
ARG_OPTIONAL_GROUPS = "--optional-groups"
ARG_EDITABLE_CLONE = "--editable-clone"
ARG_CONFIG_REPO = "--config-repo"
ARG_CONFIG_BRANCH = "--config-branch"
ARG_CONFIG_PATH = "--config-path"
ARG_CONFIG_FILE = "--config-file"
ARG_GITHUB_TOKEN = "--github-token"
ARG_STARTUP_MODULES = "--startup-modules"
ARG_EXIT_ON_ERROR = "--exit-on-error"
ARG_CREATE_SHORTCUT = "--create-shortcut"

RAW_GITHUB_BASE = "https://raw.githubusercontent.com/acq4/acq4/main/"
ACQ4_REPO_URL = "https://github.com/acq4/acq4"
DEFAULT_BRANCH = "main"
DEFAULT_INSTALL_DIR_NAME = "acq4"
WINDOWS_SHORTCUT_NAME = "ACQ4.lnk"
CONDA_ENV_DIRNAME = "conda_env"
DEPENDENCIES_DIRNAME = "dependencies"
CONFIG_DIRNAME = "config"
ACQ4_SOURCE_DIRNAME = "acq4"
DEFAULT_PYTHON_VERSION = "python=3.12"
# git must live inside the target env: pip resolves "package @ git+https://..." specs by invoking
# git from the env it runs in, and acq4 shells out to git at import time for version detection.
DEFAULT_CONDA_PACKAGES = ["pip", "git"]
LINUX_BOOTSTRAP_URL = RAW_GITHUB_BASE + "tools/installer/install_linux.sh"
WINDOWS_BOOTSTRAP_URL = RAW_GITHUB_BASE + "tools/installer/install_windows.bat"

# Ignore the user's .condarc channels (private mirrors, defaults-channel terms-of-service prompts).
# A full URL, because a bare "conda-forge" still resolves through channel_alias/custom_channels.
# Keep in sync with CONDA_CHANNEL_ARGS in install_windows.bat.
CONDA_CHANNEL_ARGS = ["--override-channels", "-c", "https://conda.anaconda.org/conda-forge"]

# Exit codes: the bootstrap scripts delete the installer environment only on EXIT_INSTALL_COMPLETE,
# so anything short of a finished installation (failure, cancellation, wizard closed early) must
# report EXIT_INSTALL_INCOMPLETE to keep that environment available for another attempt.
EXIT_INSTALL_COMPLETE = 0
EXIT_INSTALL_INCOMPLETE = 1

START_BAT_TEMPLATE = r"""@echo off
REM ACQ4 Launcher
REM This script starts ACQ4

cd "{acq4_path}"
"{python_exe}" -m acq4 -c "{config_file_path}"{extra_args}
pause
"""

# Flat dependency group metadata
# Each entry corresponds to a group in pyproject.toml [project.optional-dependencies]
# Package lists come from pyproject.toml; this provides UI metadata only
DEPENDENCY_METADATA: Dict[str, Dict[str, Any]] = {
    "nidaq": {
        "title": "National Instruments DAQmx Devices",
        "description": "Dependencies for National Instruments data acquisition hardware.",
        "display_path": "Hardware support for data acquisition",
        "default": True,
    },
    "micromanager": {
        "title": "Micro-Manager Devices",
        "description": "Dependencies for Micro-Manager device integration.",
        "display_path": "Hardware support for data acquisition",
        "default": True,
    },
    "sensapex": {
        "title": "Sensapex Devices",
        "description": "Dependencies for Sensapex manipulators, stages, and pressure control.",
        "display_path": "Hardware support for data acquisition",
        "default": True,
    },
    "scientifica": {
        "title": "Scientifica Devices",
        "description": "Dependencies for Scientifica micromanipulators and stages.",
        "display_path": "Hardware support for data acquisition",
        "default": True,
    },
    "multiclamp": {
        "title": "Molecular Devices Multiclamp 700A/B",
        "description": "Dependencies for Multiclamp 700A/B amplifiers.",
        "display_path": "Hardware support for data acquisition",
        "default": True,
    },
    "falconoptics": {
        "title": "Falcon Optics Motor Turret",
        "description": "Dependencies for Falcon Optics motorized filter turrets.",
        "display_path": "Hardware support for data acquisition",
        "default": False,
    },
    "thorlabs": {
        "title": "Thorlabs Devices",
        "description": "Dependencies for Thorlabs DC4100, FW102, and MFC1.",
        "display_path": "Hardware support for data acquisition",
        "default": False,
    },
    "dovermotion": {
        "title": "Dover Motion Stages",
        "description": "Dependencies for Dover Motion motorized stages.",
        "display_path": "Hardware support for data acquisition",
        "default": False,
    },
    "vimbax": {
        "title": "VimbaX Cameras",
        "description": "Dependencies for Allied Vision VimbaX cameras.",
        "display_path": "Hardware support for data acquisition",
        "default": False,
    },
    "webcam": {
        "title": "Webcams / USB Cameras",
        "description": "Dependencies for generic webcams and USB video devices.",
        "display_path": "Hardware support for data acquisition",
        "default": False,
    },
    "analysis": {
        "title": "Data Analysis",
        "description": "Packages for data analysis and visualization.",
        "display_path": "",
        "default": False,
    },
    "ml-models": {
        "title": "Machine Learning Framework and Models (warning: large downloads)",
        "description": "Packages for machine learning-based analysis.",
        "display_path": "",
        "default": True,
    },
    "dev": {
        "title": "Development",
        "description": "Packages useful for ACQ4 development.",
        "display_path": "",
        "default": True,
    },
    "docs": {
        "title": "Documentation",
        "description": "Packages required to build ACQ4 documentation.",
        "display_path": "",
        "default": False,
    },
}

# Package-specific metadata for individual packages
PACKAGE_METADATA: Dict[str, Dict[str, Any]] = {
    "cupy": {
            "display_name": "CuPy",
            "pypi_package": "cupy",
            "description": "GPU acceleration for imaging workloads.",
            "post_install_doc": "Requires NVIDIA CUDA Toolkit. Download from <a href='https://developer.nvidia.com/cuda-downloads'>https://developer.nvidia.com/cuda-downloads</a>",
        },
        "pydaqmx": {
            "display_name": "PyDAQmx",
            "pypi_package": "PyDAQmx",
            "description": "National Instruments DAQ interface.",
            "post_install_doc": "Requires NI-DAQmx drivers. Download from <a href='https://www.ni.com/en-us/support/downloads/drivers/download.ni-daqmx.html'>National Instruments website</a>",
        },
        "pymmcore": {
            "display_name": "PyMMCore",
            "pypi_package": "pymmcore",
            "description": "Micro-Manager device bridge.",
            "post_install_doc": "Requires Micro-Manager installation. Download from <a href='https://micro-manager.org/Micro-Manager_Nightly_Builds'>Micro-Manager Nightly Builds</a>",
        },
        "sensapex-py": {
            "display_name": "sensapex-py",
            "pypi_package": "sensapex",
            "git_url": "https://github.com/acq4/sensapex-py.git",
            "description": "Sensapex manipulator control.",
        },
        "pytic": {
            "display_name": "pytic",
            "pypi_package": "pytic",
            "git_url": "https://github.com/AllenInstitute/pytic.git",
            "description": "TIC motor control",
        },
        "falconoptics": {
            "display_name": "falconoptics",
            "pypi_package": "falconoptics",
            "git_url": "https://github.com/AllenInstitute/falconoptics.git",
            "description": "Falcon optics motor turret.",
        },
        "torch": {
            "display_name": "PyTorch",
            "pypi_package": "torch",
            "description": "Deep learning framework with automatic CUDA detection.",
            "setup_handler": "handle_torch_install",
        },
        "torchvision": {
            "display_name": "torchvision",
            "pypi_package": "torchvision",
            "description": "Computer vision models and utilities for PyTorch.",
            "setup_handler": "handle_torch_install",
        },
        "cellpose": {
            "display_name": "cellpose (ACQ4 fork)",
            "pypi_package": "cellpose",
            "git_url": "https://github.com/outofculture/cellpose.git",
            "description": "Cell segmentation and analysis utilities.",
        },
        "coorx": {
            "display_name": "coorx",
            "pypi_package": "coorx",
            "git_url": "https://github.com/campagnola/coorx.git",
            "description": "Coordinate transformation helpers.",
        },
        "neuroanalysis": {
            "display_name": "neuroanalysis",
            "pypi_package": "neuroanalysis",
            "git_url": "https://github.com/AllenInstitute/neuroanalysis.git",
            "description": "Neurophysiology analysis tools.",
        },
        "pyqtgraph": {
            "display_name": "pyqtgraph (ACQ4)",
            "pypi_package": "pyqtgraph",
            "git_url": "https://github.com/acq4/pyqtgraph.git",
            "description": "ACQ4-maintained pyqtgraph fork.",
        },
        "teleprox": {
            "display_name": "teleprox",
            "pypi_package": "teleprox",
            "git_url": "https://github.com/campagnola/teleprox.git",
            "description": "Remote procedure call utilities.",
        },
        "numpydoc>=1.1.0": {
            "display_name": "numpydoc",
            "pypi_package": "numpydoc",
            "description": "Sphinx extension for NumPy-style docs.",
        },
        "Sphinx>=4.1.2": {
            "display_name": "Sphinx",
            "pypi_package": "Sphinx",
            "description": "Documentation builder.",
        },
        "sphinx-rtd-theme>=0.5.2": {
            "display_name": "sphinx-rtd-theme",
            "pypi_package": "sphinx-rtd-theme",
            "description": "Read the Docs theme for Sphinx.",
        },
        "acq4_automation": {
            "display_name": "acq4_automation",
            "git_url": "https://github.com/AllenInstitute/acq4-automation.git",
            "description": "Allen Institute automation helpers for patch clamp.",
        },
        "pycsf": {
            "display_name": "pycsf",
            "git_url": "https://github.com/campagnola/pycsf.git",
            "description": "Tool for creating and managing solution recipes.",
        },
    "ccfviewer": {
        "display_name": "ccfviewer",
        "git_url": "https://github.com/campagnola/ccfviewer.git",
        "description": "Tool for visualizing the Common Coordinate Framework.",
    },
}


class DependencyMetadata:
    """Central source of truth for dependency metadata.

    Combines DEPENDENCY_METADATA (UI metadata) with pyproject.toml (package lists).
    Validates that both sources are synchronized.
    """

    def __init__(self, repo_url: str, branch: str):
        """Initialize by loading and validating pyproject.toml against DEPENDENCY_METADATA.

        Parameters
        ----------
        repo_url : str
            Repository URL or local path containing pyproject.toml
        branch : str
            Branch to fetch from (ignored for local paths)
        """
        self._groups: Dict[str, List[str]] = {}  # group_key -> [package_specs]
        self._core_deps: List[str] = []

        # Load and parse pyproject.toml
        pyproject_data = self._load_pyproject(repo_url, branch)

        # Extract dependencies (no defensive coding - fail fast if structure is wrong)
        project = pyproject_data["project"]
        self._core_deps = list(project["dependencies"])
        optional_deps = project["optional-dependencies"]

        # Validate groups match between pyproject.toml and DEPENDENCY_METADATA
        metadata_groups = set(DEPENDENCY_METADATA.keys())
        pyproject_groups = set(optional_deps.keys())

        missing_in_metadata = pyproject_groups - metadata_groups
        missing_in_pyproject = metadata_groups - pyproject_groups

        if missing_in_metadata or missing_in_pyproject:
            errors = []
            if missing_in_metadata:
                errors.append(f"Groups in pyproject.toml but missing from DEPENDENCY_METADATA: {sorted(missing_in_metadata)}")
            if missing_in_pyproject:
                errors.append(f"Groups in DEPENDENCY_METADATA but missing from pyproject.toml: {sorted(missing_in_pyproject)}")
            raise InstallerError(
                "Mismatch between pyproject.toml and DEPENDENCY_METADATA:\n" + "\n".join(errors)
            )

        # Store package lists
        for group_key, packages in optional_deps.items():
            self._groups[group_key] = list(packages)

    def _load_pyproject(self, repo_url: str, branch: str) -> Dict[str, Any]:
        """Load pyproject.toml from local path or download it."""
        if tomllib is None:
            raise InstallerError("TOML parser not available (install tomli for Python < 3.11)")

        # Try repo_url as a local path first
        try:
            local_path = Path(repo_url).expanduser().resolve()
            pyproject_path = local_path / "pyproject.toml"
            if pyproject_path.exists():
                return tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        except Exception:
            pass  # Not a local path, try as URL

        # Download from GitHub
        parts = urlsplit(repo_url)
        if parts.netloc not in {"github.com", "www.github.com"}:
            raise InstallerError(f"Only GitHub URLs or local paths are supported, got: {repo_url}")

        path_parts = parts.path.strip("/").split("/")
        if len(path_parts) < 2:
            raise InstallerError(f"Invalid GitHub URL format: {repo_url}")

        owner, repo = path_parts[0], path_parts[1]
        if repo.endswith(".git"):
            repo = repo[:-4]

        raw_url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/pyproject.toml"
        with urlopen(raw_url, timeout=30) as response:
            return tomllib.loads(response.read().decode("utf-8"))

    def all_groups(self) -> List[str]:
        """Return list of all group keys."""
        return list(self._groups.keys())

    def group_packages(self, group_key: str) -> List[str]:
        """Return package specs for a group."""
        return self._groups.get(group_key, [])

    def group_metadata(self, group_key: str) -> Dict[str, Any]:
        """Return metadata dict for a group (title, description, display_path, default)."""
        return DEPENDENCY_METADATA.get(group_key, {})

    def group_title(self, group_key: str) -> str:
        """Return display title for a group."""
        meta = self.group_metadata(group_key)
        return meta.get("title", group_key.replace("-", " ").replace("_", " ").title())

    def group_description(self, group_key: str) -> str:
        """Return description for a group."""
        return self.group_metadata(group_key).get("description", "")

    def group_display_path(self, group_key: str) -> str:
        """Return display path (parent category) for a group."""
        return self.group_metadata(group_key).get("display_path", "")

    def group_default(self, group_key: str) -> bool:
        """Return whether a group should be installed by default."""
        return self.group_metadata(group_key).get("default", False)

    def core_dependencies(self) -> List[str]:
        """Return core (non-optional) dependencies."""
        return self._core_deps

    def package_metadata(self, spec: str) -> Dict[str, Any]:
        """Return metadata for a specific package spec."""
        if spec in PACKAGE_METADATA:
            return PACKAGE_METADATA[spec]
        # Try normalized lookup
        normalized = normalize_spec_name(spec)
        for candidate_pkg_name, meta in PACKAGE_METADATA.items():
            if normalize_spec_name(candidate_pkg_name) == normalized:
                return meta
        return {}

    def editable_packages(self) -> Dict[str, Dict[str, Any]]:
        """Return dict of packages that can be installed as editable (have git_url)."""
        result = {}
        for spec, meta in PACKAGE_METADATA.items():
            if "git_url" in meta:
                result[spec] = meta
        return result


def _package_meta(spec: str) -> Dict[str, str]:
    packages = PACKAGE_METADATA
    if spec in packages:
        return packages[spec]
    normalized = normalize_spec_name(spec)
    for candidate_pkg_name, meta in packages.items():
        if normalize_spec_name(candidate_pkg_name) == normalized:
            return meta
    return {}


def _format_with_description(title: str, description: str) -> str:
    return f"{title} — {description}" if description else title


def github_url_with_token(url: str, token: Optional[str]) -> str:
    """Return a GitHub HTTPS URL with the provided token injected as userinfo."""
    if not token:
        return url
    token = token.strip()
    if not token:
        return url
    try:
        parsed = urlsplit(url)
    except ValueError:
        return url
    hostname = parsed.hostname or ""
    if "github.com" not in hostname.lower():
        return url
    scheme = parsed.scheme or "https"
    if scheme.lower() not in {"http", "https"}:
        return url
    if parsed.username:
        # Assume caller already embedded credentials.
        return url
    host = hostname
    if parsed.port:
        host = f"{host}:{parsed.port}"
    netloc = f"{token}@{host}"
    return urlunsplit((scheme, netloc, parsed.path or "", parsed.query, parsed.fragment))


TRISTATE_FLAG = (
    getattr(QtCore.Qt.ItemFlag, "ItemIsTristate", None)
    or getattr(QtCore.Qt.ItemFlag, "ItemIsTriState", None)
    or getattr(QtCore.Qt.ItemFlag, "ItemIsAutoTristate", None)
)


def qt_key(name: str) -> int:
    """Return a Qt key value compatible with both Qt5 and Qt6 enums."""
    key_enum = getattr(QtCore.Qt, "Key", None)
    if key_enum is not None and hasattr(key_enum, name):
        return getattr(key_enum, name)
    try:
        return getattr(QtCore.Qt, name)
    except AttributeError as exc:  # pragma: no cover - depends on Qt bindings
        raise AttributeError(f"Qt key {name} not available") from exc


class InstallerError(RuntimeError):
    """Raised when installation fails."""


class InstallerCancelled(InstallerError):
    """Raised when the user cancels installation."""


def repo_root() -> Path:
    """Return the repository root directory when running from a cloned repo.

    Returns
    -------
    Path
        Path to the repository root (two directories up from this script).
    """
    return Path(__file__).resolve().parents[2]


@dataclass
class InstallerState:
    install_path: Path
    branch: str
    repo_url: str
    github_token: Optional[str] = None
    core_dependencies: List[str] = field(default_factory=list)
    optional_dependencies: List[str] = field(default_factory=list)
    selected_optional: List[str] = field(default_factory=list)
    editable_selection: List[str] = field(default_factory=list)
    config_mode: str = "new"
    config_repo_url: Optional[str] = None
    config_repo_branch: Optional[str] = None
    config_copy_path: Optional[Path] = None
    config_file: Optional[str] = None
    startup_modules: List[str] = field(default_factory=list)
    exit_on_error: bool = True
    create_desktop_shortcut: bool = True
    install_notes: List[str] = field(default_factory=list)


@dataclass
class InstallerLogEvent:
    kind: str
    data: Dict[str, Any] = field(default_factory=dict)


class StructuredLogger:
    def __init__(self, text_fn: Optional[Callable[[str], None]] = None,
                 event_handler: Optional[Callable[[InstallerLogEvent], None]] = None,
                 log_file: Optional[Path] = None) -> None:
        self.text_fn = text_fn
        self.event_handler = event_handler
        self.log_file = log_file
        self._log_file_handle: Optional[Any] = None
        self._task_counter = 0
        self._command_counter = 0
        self._progress_total = 0
        self._progress_value = 0

        # Open log file if provided
        if self.log_file is not None:
            try:
                self.log_file.parent.mkdir(parents=True, exist_ok=True)
                self._log_file_handle = open(self.log_file, "w", encoding="utf-8", buffering=1)  # Line buffered
            except Exception as exc:
                # If we can't open the log file, just continue without it
                self._log_file_handle = None
                if self.text_fn is not None:
                    self.text_fn(f"Warning: Could not open log file {self.log_file}: {exc}")

    def close(self) -> None:
        """Close the log file if it's open."""
        if self._log_file_handle is not None:
            try:
                self._log_file_handle.close()
            except Exception:
                pass
            self._log_file_handle = None

    def move_log_file(self, new_path: Path) -> None:
        """Move the log file to a new location.

        This is used to move from a temp location to the final install directory.

        Parameters
        ----------
        new_path : Path
            New location for the log file.
        """
        if self.log_file is None or self._log_file_handle is None:
            return

        try:
            # Close the current file
            self._log_file_handle.close()
            self._log_file_handle = None

            # Move the file to new location
            import shutil
            new_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(self.log_file), str(new_path))

            # Update path and reopen at new location
            self.log_file = new_path
            self._log_file_handle = open(self.log_file, "a", encoding="utf-8", buffering=1)
        except Exception as exc:
            # If move fails, just continue logging to the old location or stop logging
            self._log_file_handle = None
            if self.text_fn is not None:
                self.text_fn(f"Warning: Could not move log file to {new_path}: {exc}")

    def _write_to_log_file(self, text: str) -> None:
        """Write text to the log file if it's open."""
        if self._log_file_handle is not None:
            try:
                self._log_file_handle.write(text)
                if not text.endswith("\n"):
                    self._log_file_handle.write("\n")
                self._log_file_handle.flush()
            except Exception:
                pass  # Silent failure - don't let log file issues break the installation

    def _emit(self, kind: str, **data: Any) -> None:
        if self.event_handler is None:
            return
        self.event_handler(InstallerLogEvent(kind=kind, data=data))

    def set_task_total(self, total: int) -> None:
        self._progress_total = max(0, total)
        self._progress_value = 0
        self._emit("progress", total=self._progress_total, value=self._progress_value)

    def message(self, text: str, task_id: Optional[int] = None, *, broadcast: bool = True) -> None:
        if self.text_fn is not None:
            self.text_fn(text)
        self._write_to_log_file(text)
        if broadcast:
            self._emit("message", text=text, task_id=task_id)

    def start_task(self, title: str) -> int:
        self._task_counter += 1
        task_id = self._task_counter
        text = f"\n=== {title} ==="
        if self.text_fn is not None:
            self.text_fn(text)
        self._write_to_log_file(text)
        self._emit("task-start", task_id=task_id, title=title)
        return task_id

    def finish_task(self, task_id: int, success: bool = True) -> None:
        status = "✓ Completed" if success else "✗ Failed"
        text = f"{status}\n"
        if self.text_fn is not None:
            self.text_fn(text)
        self._write_to_log_file(text)
        self._emit("task-complete", task_id=task_id, success=success)
        self._progress_value = min(self._progress_value + 1, self._progress_total)
        self._emit("progress", total=self._progress_total, value=self._progress_value)

    def start_command(self, task_id: Optional[int], display_cmd: str) -> int:
        self._command_counter += 1
        command_id = self._command_counter
        text = f"$ {display_cmd}"
        if self.text_fn is not None:
            self.text_fn(text)
        self._write_to_log_file(text)
        self._emit("command-start", command_id=command_id, task_id=task_id, text=display_cmd)
        return command_id

    def command_output(self, command_id: Optional[int], text: str) -> None:
        if self.text_fn is not None:
            self.text_fn(text)
        self._write_to_log_file(text)
        if command_id is None:
            return
        self._emit("command-output", command_id=command_id, text=text)

    def finish_command(self, command_id: Optional[int], success: bool) -> None:
        if command_id is None:
            return
        if not success:
            text = "Command failed"
            if self.text_fn is not None:
                self.text_fn(text)
            self._write_to_log_file(text)
        self._emit("command-complete", command_id=command_id, success=success)

def normalize_spec_name(spec: str) -> str:
    """Normalize a dependency specifier to a simple, comparable name.

    Parameters
    ----------
    spec : str
        Original dependency specification, possibly including extras,
        version constraints, or VCS URLs.

    Returns
    -------
    str
        Lower-case identifier that can be used for deduping selections.
    """
    value = spec.strip()
    # Handle PEP 508 direct references (e.g., "package @ git+https://...")
    if " @ " in value:
        value = value.split(" @ ")[0]
    elif "#egg=" in value:
        value = value.split("#egg=")[-1]
    elif value.startswith("git+"):
        tail = value.split("/")[-1]
        tail = tail.split("@")[0]
        if tail.endswith(".git"):
            tail = tail[:-4]
        value = tail
    if any(sep in value for sep in ("==", ">=", "<=", "!=", "~~")):
        for sep in ("==", ">=", "<=", "!=", "~~"):
            if sep in value:
                value = value.split(sep)[0]
                break
    if "[" in value:
        value = value.split("[")[0]
    return value.strip().lower()


def _parse_cli_list(raw_value: Optional[str]) -> List[str]:
    if raw_value is None:
        return []
    parts = [part.strip() for part in raw_value.split(",")]
    return [part for part in parts if part]


def resolve_optional_selection_from_args(args: argparse.Namespace,
                                         dep_metadata: DependencyMetadata) -> List[str]:
    """Determine which optional dependencies should be installed.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed CLI arguments containing optional selection flags.
    dep_metadata : DependencyMetadata
        Dependency metadata instance.

    Returns
    -------
    list of str
        The dependency specs to install.
    """
    raw_optional_arg = args.optional_dep
    raw_group_arg = args.optional_groups
    requested_specs = _parse_cli_list(raw_optional_arg)
    requested_groups = _parse_cli_list(raw_group_arg)
    provided_optional_arg = (raw_optional_arg is not None) or (raw_group_arg is not None)

    # If no optional args provided, install defaults
    if not provided_optional_arg:
        result = []
        for group_key in dep_metadata.all_groups():
            if dep_metadata.group_default(group_key):
                result.extend(dep_metadata.group_packages(group_key))
        return result

    # If empty list provided, install none
    if not requested_specs and not requested_groups:
        return []

    # Resolve requested specs and groups
    resolved: List[str] = []

    # Add individual specs
    for spec_name in requested_specs:
        found = False
        for group_key in dep_metadata.all_groups():
            for spec in dep_metadata.group_packages(group_key):
                if normalize_spec_name(spec) == normalize_spec_name(spec_name):
                    if spec not in resolved:
                        resolved.append(spec)
                    found = True
                    break
            if found:
                break
        if not found:
            raise InstallerError(f"Unknown optional dependency: {spec_name}")

    # Add groups
    for group_name in requested_groups:
        found = False
        for group_key in dep_metadata.all_groups():
            if normalize_spec_name(group_key) == normalize_spec_name(group_name):
                for spec in dep_metadata.group_packages(group_key):
                    if spec not in resolved:
                        resolved.append(spec)
                found = True
                break
        if not found:
            raise InstallerError(f"Unknown optional group: {group_name}")

    return resolved


def resolve_editable_selection_from_args(args: argparse.Namespace,
                                         dep_metadata: DependencyMetadata) -> List[str]:
    """Return editable dependency specs selected via CLI arguments."""
    raw_value = args.editable_clone
    names = _parse_cli_list(raw_value)
    if not names:
        return []

    editable_packages = dep_metadata.editable_packages()
    resolved: List[str] = []

    for name in names:
        normalized = normalize_spec_name(name)
        found = False
        for spec in editable_packages.keys():
            if normalize_spec_name(spec) == normalized:
                if spec not in resolved:
                    resolved.append(spec)
                found = True
                break
        if not found:
            raise InstallerError(f"Unknown editable dependency: {name}")

    return resolved


def quote_windows_arguments(args: List[str]) -> str:
    """Quote a sequence of CLI arguments for Windows ``cmd.exe`` usage."""
    if not args:
        return ""
    return subprocess.list2cmdline(args)


def create_start_bat(base_dir: Path, conda_exe: str, env_path: Path, config_file_path: Path,
                     startup_modules: Optional[List[str]] = None, exit_on_error: bool = True) -> Path:
    """Create a start_acq4.bat file in the base install directory.

    Parameters
    ----------
    base_dir : Path
        The base installation directory.
    conda_exe : str
        Path to the conda executable.
    env_path : Path
        Path to the conda environment.
    config_file_path : Path
        Path to the ACQ4 configuration file.
    startup_modules : List[str], optional
        List of module names to start with -m flags.
    exit_on_error : bool
        Whether to use the -x (exit on error) flag.

    Returns
    -------
    Path
        Path to the created bat file.
    """
    # Derive python.exe path from conda environment path
    python_exe = env_path / "python.exe"

    # Build module arguments
    extra_args = []
    if startup_modules:
        extra_args.extend([f'-m "{module}"' for module in startup_modules])

    # Build exit flag
    if exit_on_error:
        extra_args.append("-x")

    extra_args = (" " + " ".join(extra_args)) if extra_args else ""

    bat_content = START_BAT_TEMPLATE.format(
        python_exe=str(python_exe),
        config_file_path=str(config_file_path),
        acq4_path=str(base_dir / ACQ4_SOURCE_DIRNAME),
        extra_args=extra_args,
    )
    bat_path = base_dir / "start_acq4.bat"
    bat_path.write_text(bat_content, encoding="utf-8")
    return bat_path


def create_desktop_shortcut_windows(bat_path: Path, base_dir: Path, env_dir: Path) -> None:
    """Create a Windows desktop shortcut pointing to the start bat file.

    Parameters
    ----------
    bat_path : Path
        Path to the start_acq4.bat file.
    base_dir : Path
        The base installation directory (to find the icon).
    env_dir : Path
        Path to the conda environment (to find python.exe).
    """
    desktop = Path(os.path.expanduser("~")) / "Desktop"
    desktop.mkdir(parents=True, exist_ok=True)
    shortcut_name = f"ACQ4 ({base_dir.name}).lnk"
    shortcut_path = desktop / shortcut_name

    # Try to find the ACQ4 icon
    icon_path = base_dir / ACQ4_SOURCE_DIRNAME / "acq4" / "icons" / "acq4.ico"

    # Use create_lnk.py script to create shortcut with custom console settings
    create_lnk_script = base_dir / ACQ4_SOURCE_DIRNAME / "tools" / "create_lnk.py"
    python_exe = env_dir / "python.exe"

    cmd = [
        str(python_exe),
        str(create_lnk_script),
        str(shortcut_path),
        str(bat_path),
        "--working-dir", str(base_dir),
        "--quickedit", "off",
        "--window", "160x60",
        "--buffer", "160x9999"
    ]

    if icon_path.exists():
        cmd.extend(["--icon", str(icon_path)])

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"Command failed with exit code {result.returncode}\nStdout: {result.stdout}\nStderr: {result.stderr}")


def build_unattended_script_content(cli_args: List[str], *, is_windows: bool) -> str:
    """Create a self-contained script that replays the installer selections.

    Parameters
    ----------
    cli_args : list of str
        Arguments that reproduce the wizard selections.
    is_windows : bool
        Whether to emit a Windows ``.bat`` script instead of a POSIX shell script.

    Returns
    -------
    str
        Script contents ready to be written to disk.
    """
    if is_windows:
        bootstrap_call = quote_windows_arguments(["%BOOTSTRAP%", *cli_args])
        return (
            "@echo off\n"
            "setlocal enabledelayedexpansion\n"
            "set \"BOOTSTRAP=%TEMP%\\acq4-bootstrap-%RANDOM%.bat\"\n"
            "echo Downloading ACQ4 bootstrap script...\n"
            f"curl -L -o \"%BOOTSTRAP%\" \"{WINDOWS_BOOTSTRAP_URL}\" || "
            "goto :fail\n"
            f"{bootstrap_call}\n"
            "set \"RESULT=%ERRORLEVEL%\"\n"
            "del \"%BOOTSTRAP%\" >nul 2>&1\n"
            "exit /b %RESULT%\n"
            ":fail\n"
            "echo Failed to download ACQ4 bootstrap script.\n"
            "exit /b 1\n"
        )
    args_line = shlex.join(cli_args) if cli_args else ""
    command_line = '"${SCRIPT_PATH}"'
    if args_line:
        command_line = f'{command_line} {args_line}'
    return (
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "SCRIPT_PATH=\"$(mktemp -t acq4-bootstrap-XXXXXX.sh)\"\n"
        "echo \"Downloading ACQ4 bootstrap script...\"\n"
        f"curl -fsSL \"{LINUX_BOOTSTRAP_URL}\" -o \"${{SCRIPT_PATH}}\"\n"
        "chmod +x \"${SCRIPT_PATH}\"\n"
        f"{command_line}\n"
        "RESULT=$?\n"
        "rm -f \"${SCRIPT_PATH}\"\n"
        "exit ${RESULT}\n"
    )


def register_location_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Add CLI options that control the installation location."""
    parser.add_argument(
        ARG_INSTALL_PATH,
        dest="install_path",
        help="Target directory for the ACQ4 installation.",
    )
    parser.add_argument(
        ARG_REPO_URL,
        dest="repo_url",
        help=f"Git repository URL that will be cloned (default: {ACQ4_REPO_URL}).",
        default=None,
    )
    parser.add_argument(
        ARG_BRANCH,
        dest="branch",
        help="Git tag or branch to install (default: %(default)s).",
        default=None,
    )
    parser.add_argument(
        ARG_GITHUB_TOKEN,
        dest="github_token",
        help="GitHub token to embed in HTTPS clone URLs (use with private repositories).",
        default=None,
    )


def register_dependency_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Add CLI options for optional dependency selection."""
    parser.add_argument(
        ARG_OPTIONAL_DEP,
        dest="optional_dep",
        help=(
            "Comma-separated list of optional package names to include (matches display/pip names, not specs). "
            "If not provided, all optional dependencies will be installed. Pass an empty string to select none."
        ),
        default=None,
    )
    parser.add_argument(
        ARG_OPTIONAL_GROUPS,
        dest="optional_groups",
        help="Comma-separated list of optional dependency group names/keys to enable.",
        default=None,
    )
    parser.add_argument(
        ARG_EDITABLE_CLONE,
        dest="editable_clone",
        help="Comma-separated list of package names to clone for editable installation.",
        default=None,
    )


def register_config_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Add CLI options controlling configuration handling.

    Configuration mode is determined automatically:
    - Clone mode: if --config-repo and --config-branch are specified
    - Copy mode: if --config-path is specified
    - New mode: if neither are specified (creates default config)
    """
    parser.add_argument(
        ARG_CONFIG_REPO,
        dest="config_repo",
        help="URL of configuration repository to clone. Requires --config-branch.",
    )
    parser.add_argument(
        ARG_CONFIG_BRANCH,
        dest="config_branch",
        help="Branch to use when cloning configuration repository. Requires --config-repo.",
    )
    parser.add_argument(
        ARG_CONFIG_PATH,
        dest="config_path",
        help="Path to an existing configuration directory to copy. Cannot be used with --config-repo.",
    )
    parser.add_argument(
        ARG_CONFIG_FILE,
        dest="config_file",
        help="Configuration file to use from the cloned/copied config directory.",
    )


def register_startup_cli_arguments(parser: argparse.ArgumentParser) -> None:
    """Add CLI options controlling startup script behavior."""
    parser.add_argument(
        ARG_STARTUP_MODULES,
        dest="startup_modules",
        help="Comma-separated list of module names to start automatically (e.g., 'Camera,Data Manager').",
        default=None,
    )
    parser.add_argument(
        ARG_EXIT_ON_ERROR,
        dest="exit_on_error",
        help="Use the -x (exit on error) flag when starting ACQ4 (default: true).",
        default=None,
        choices=["true", "false"],
    )
    parser.add_argument(
        ARG_CREATE_SHORTCUT,
        dest="create_shortcut",
        help="Create a desktop shortcut (Windows only, default: true).",
        default=None,
        choices=["true", "false"],
    )


def is_git_available() -> bool:
    """Return True if git executable is available on PATH."""
    return shutil.which("git") is not None


class GitPage(QtWidgets.QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Git Is Required")
        layout = QtWidgets.QVBoxLayout(self)
        info = (
            "ACQ4 needs Git to download repositories and manage optional dependencies.\n"
            "You can:\n"
            "  1. Install Git inside the current conda environment (recommended; affects only this installer env).\n"
            "  2. Download and run the official Git installer from git-scm.com.\n"
            "  3. Install Git manually via your system package manager and restart this installer."
        )
        self.message_label = QtWidgets.QLabel(info)
        self.message_label.setWordWrap(True)
        layout.addWidget(self.message_label)
        self.status_label = QtWidgets.QLabel()
        layout.addWidget(self.status_label)
        btn_box = QtWidgets.QHBoxLayout()
        self.install_conda_btn = QtWidgets.QPushButton("Install git in conda env (recommended)")
        self.install_conda_btn.clicked.connect(self._install_git_conda)
        btn_box.addWidget(self.install_conda_btn)
        self.download_installer_btn = QtWidgets.QPushButton("Download installer from git-scm.org")
        self.download_installer_btn.clicked.connect(self._open_download_page)
        btn_box.addWidget(self.download_installer_btn)
        btn_box.addStretch(1)
        layout.addLayout(btn_box)
        self.refresh_button = QtWidgets.QPushButton("Re-check for git")
        self.refresh_button.clicked.connect(self._update_status)
        layout.addWidget(self.refresh_button)
        self.log_view = QtWidgets.QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setVisible(False)
        layout.addWidget(self.log_view)
        self._update_status()

    def _open_download_page(self) -> None:
        QtGui.QDesktopServices.openUrl(QtCore.QUrl("https://git-scm.com/downloads"))

    def _install_git_conda(self) -> None:
        conda_exe = os.environ.get("CONDA_EXE")
        conda_prefix = os.environ.get("CONDA_PREFIX")
        if not conda_exe or not Path(conda_exe).exists():
            QtWidgets.QMessageBox.warning(
                self, "Conda required",
                "Could not locate CONDA_EXE. Please ensure you launched the installer via the bootstrap script.")
            return
        self.install_conda_btn.setEnabled(False)
        self.log_view.setVisible(True)
        self.log_view.appendPlainText("Installing git via conda...\n")

        def install_git():
            process = subprocess.Popen(
                build_conda_install_cmd(conda_exe, Path(conda_prefix), ["git"]) if conda_prefix
                else [conda_exe, "install", "-y", *CONDA_CHANNEL_ARGS, "git"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=conda_subprocess_env(),
                cwd=conda_prefix or None,
            )
            assert process.stdout is not None
            for line in process.stdout:
                QtCore.QMetaObject.invokeMethod(
                    self,
                    "_append_log_line",
                    QtCore.Qt.ConnectionType.QueuedConnection,
                    QtCore.Q_ARG(str, line.rstrip())
                )
            process.wait()
            QtCore.QMetaObject.invokeMethod(
                self,
                "_git_install_finished",
                QtCore.Qt.ConnectionType.QueuedConnection,
                QtCore.Q_ARG(int, process.returncode)
            )

        install_thread = threading.Thread(target=install_git, daemon=True)
        install_thread.start()

    @QtCore.pyqtSlot(str)
    def _append_log_line(self, line: str) -> None:
        self.log_view.appendPlainText(line)
        self.log_view.ensureCursorVisible()

    @QtCore.pyqtSlot(int)
    def _git_install_finished(self, returncode: int) -> None:
        if returncode == 0:
            self.log_view.appendPlainText("git installation finished.\n")
        else:
            self.log_view.appendPlainText(f"git installation failed (exit {returncode}).\n")
        self.install_conda_btn.setEnabled(True)
        self._update_status()

    def _update_status(self) -> None:
        available = is_git_available()
        if available:
            self.status_label.setText("Git detected on PATH.")
        else:
            self.status_label.setText("Git not found. Install using one of the options above, then re-check.")
        self.completeChanged.emit()

    def isComplete(self) -> bool:  # noqa: N802
        return is_git_available()


class GitRepoWidget(QtWidgets.QWidget):
    """Reusable widget combining a git repository URL input and branch/tag dropdown.

    Fetches branches only when the user presses Enter or focuses off the repo text field,
    avoiding excessive git ls-remote calls while typing.
    """

    repoChanged = QtCore.pyqtSignal(str)
    branchChanged = QtCore.pyqtSignal(str)

    def __init__(self, default_repo: str = "", default_branch: str = DEFAULT_BRANCH,
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._github_token: Optional[str] = None
        self._blocked_on_git = False
        self.branch_fetch_thread: Optional[threading.Thread] = None
        self.branch_fetch_cancel = threading.Event()

        layout = QtWidgets.QFormLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.repo_edit = QtWidgets.QLineEdit(default_repo)
        layout.addRow("Repository URL", self.repo_edit)

        self.branch_combo = QtWidgets.QComboBox()
        self.branch_combo.setEditable(True)
        self.branch_combo.setInsertPolicy(QtWidgets.QComboBox.InsertPolicy.NoInsert)
        self.branch_combo.setSizeAdjustPolicy(QtWidgets.QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.branch_combo.setMinimumContentsLength(20)
        self.branch_combo.setEditText(default_branch)
        layout.addRow("Tag or branch", self.branch_combo)

        self.status_label = QtWidgets.QLabel()
        self.status_label.setWordWrap(True)
        layout.addRow(self.status_label)

        # Clear branches immediately when user starts editing the URL
        self.repo_edit.textChanged.connect(self._clear_branch_choices)
        # Only fetch branches when user presses Enter or focuses off the field
        self.repo_edit.editingFinished.connect(self._load_branch_choices)
        self.branch_combo.currentTextChanged.connect(lambda text: self.branchChanged.emit(text))

        self._set_status("Ready to fetch branches")

        # If initialized with a repo URL, fetch branches immediately
        if default_repo:
            self._load_branch_choices()

    def retry_if_blocked_on_git(self) -> None:
        """Re-fetch branches if the last attempt was skipped because git was missing.

        Git may be installed (e.g. by GitPage) after this widget was constructed.
        """
        if self._blocked_on_git:
            self._load_branch_choices()

    def set_github_token(self, token: Optional[str]) -> None:
        """Update the GitHub token and refresh branches if needed."""
        if self._github_token == token:
            return
        self._github_token = token
        # Only reload branches if we have a repo URL
        if self.repo_edit.text().strip():
            self._load_branch_choices()

    def repo_url(self) -> str:
        """Return the current repository URL."""
        return self.repo_edit.text().strip()

    def branch(self) -> str:
        """Return the current branch/tag."""
        return self.branch_combo.currentText().strip()

    def set_repo_url(self, url: str) -> None:
        """Set the repository URL and trigger branch loading."""
        self.repo_edit.setText(url)
        # Programmatically setting the URL should also load branches,
        # just like when a user enters a URL and presses Enter
        if url.strip():
            self._load_branch_choices()

    def set_branch(self, branch: str) -> None:
        """Set the branch/tag."""
        self.branch_combo.setEditText(branch)

    def _set_status(self, message: str, *, error: bool = False) -> None:
        if error:
            self.status_label.setStyleSheet("color: #a94442;")
        else:
            self.status_label.setStyleSheet("")
        self.status_label.setText(message)

    def _cancel_branch_process(self) -> None:
        if self.branch_fetch_thread and self.branch_fetch_thread.is_alive():
            self.branch_fetch_cancel.set()
            self.branch_fetch_thread.join(timeout=1.0)

    def _clear_branch_choices(self) -> None:
        """Clear branch choices when repository URL changes."""
        self._cancel_branch_process()
        self.branch_combo.clear()
        self._set_status("Ready to fetch branches")

    def _load_branch_choices(self) -> None:
        repo_value = self.repo_edit.text().strip()
        if not repo_value:
            self._set_status("Enter a repository URL", error=True)
            return

        remote_for_command = github_url_with_token(repo_value, self._github_token)
        self._blocked_on_git = not is_git_available()
        if self._blocked_on_git:
            self._set_status("Git is not available; enter a branch/tag manually.", error=True)
            return

        self._cancel_branch_process()
        self.branch_fetch_cancel.clear()
        self.branch_combo.setEnabled(False)
        self._set_status("Loading branch/tag list…")

        def fetch_branches():
            try:
                env = make_git_env()
                result = subprocess.run(
                    ["git", "ls-remote", "--heads", "--tags", remote_for_command],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    env=env
                )
                if not self.branch_fetch_cancel.is_set():
                    QtCore.QMetaObject.invokeMethod(
                        self,
                        "_handle_branch_fetch_finished",
                        QtCore.Qt.ConnectionType.QueuedConnection,
                        QtCore.Q_ARG(str, repo_value),
                        QtCore.Q_ARG(int, result.returncode),
                        QtCore.Q_ARG(str, result.stdout),
                        QtCore.Q_ARG(str, result.stderr)
                    )
            except Exception as exc:
                if not self.branch_fetch_cancel.is_set():
                    QtCore.QMetaObject.invokeMethod(
                        self,
                        "_handle_branch_fetch_error",
                        QtCore.Qt.ConnectionType.QueuedConnection,
                        QtCore.Q_ARG(str, repo_value),
                        QtCore.Q_ARG(str, str(exc))
                    )

        self.branch_fetch_thread = threading.Thread(target=fetch_branches, daemon=True)
        self.branch_fetch_thread.start()

    @QtCore.pyqtSlot(str, int, str, str)
    def _handle_branch_fetch_finished(
            self,
            repo_value: str,
            exit_code: int,
            stdout: str,
            stderr: str) -> None:
        self.branch_fetch_thread = None
        self.branch_combo.setEnabled(True)
        if exit_code != 0:
            detail = stderr.strip() or "git ls-remote failed."
            self._set_status(f"Unable to list branches for {repo_value}: {detail}", error=True)
            return
        names = self._parse_ref_names(stdout)
        if DEFAULT_BRANCH in names:
            names = [DEFAULT_BRANCH] + [name for name in names if name != DEFAULT_BRANCH]
        self._populate_branch_combo(names)
        if names:
            self._set_status(f"Loaded {len(names)} branches/tags.")
        else:
            self._set_status("No branches/tags reported; enter a reference manually.", error=True)
        self.repoChanged.emit(repo_value)

    @QtCore.pyqtSlot(str, str)
    def _handle_branch_fetch_error(
            self,
            repo_value: str,
            error: str) -> None:
        self.branch_fetch_thread = None
        self.branch_combo.setEnabled(True)
        self._set_status(f"Unable to run git ls-remote for {repo_value}: {error}", error=True)

    def _parse_ref_names(self, stdout: str) -> List[str]:
        seen: set[str] = set()
        names: List[str] = []
        for line in stdout.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            ref = parts[1].strip()
            if ref.endswith("^{}"):
                ref = ref[:-3]
            if ref.startswith("refs/heads/"):
                name = ref.split("refs/heads/", 1)[1]
            elif ref.startswith("refs/tags/"):
                name = ref.split("refs/tags/", 1)[1]
            else:
                continue
            if name and name not in seen:
                seen.add(name)
                names.append(name)
        return names

    def _populate_branch_combo(self, names: List[str]) -> None:
        current_text = self.branch_combo.currentText().strip()
        self.branch_combo.blockSignals(True)
        self.branch_combo.clear()
        for name in names:
            self.branch_combo.addItem(name)
        if current_text:
            index = self.branch_combo.findText(current_text)
            if index >= 0:
                self.branch_combo.setCurrentIndex(index)
            else:
                self.branch_combo.setEditText(current_text)
        self.branch_combo.blockSignals(False)


class LocationPage(QtWidgets.QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Installation Target")
        outer_layout = QtWidgets.QVBoxLayout(self)

        # Target location section (top of vertical split)
        target_group = QtWidgets.QGroupBox("Target Location")
        target_form = QtWidgets.QFormLayout(target_group)
        target_help = QtWidgets.QLabel(
            "Pick an empty folder where ACQ4 and its conda environment will be created. "
            "This is required for every installation; the installer will create the directory for you."
        )
        target_help.setWordWrap(True)
        target_form.addRow(target_help)
        default_path = Path.home() / DEFAULT_INSTALL_DIR_NAME
        self.path_edit = QtWidgets.QLineEdit(str(default_path))
        self.registerField("install_path*", self.path_edit)
        browse_btn = QtWidgets.QPushButton("Browse…")
        browse_btn.clicked.connect(self._select_path)
        path_row = QtWidgets.QHBoxLayout()
        path_row.addWidget(self.path_edit)
        path_row.addWidget(browse_btn)
        target_form.addRow("Install location", path_row)
        self.path_status_label = QtWidgets.QLabel()
        self.path_status_label.setWordWrap(True)
        target_form.addRow(self.path_status_label)

        # Version section (bottom of vertical split)
        version_group = QtWidgets.QGroupBox("ACQ4 Version")
        version_layout = QtWidgets.QVBoxLayout(version_group)
        version_help = QtWidgets.QLabel(
            "These values determine which version of ACQ4 will be installed from the Git repository."
            " Use the default values unless you know you need a specific branch or tag."
        )
        version_help.setWordWrap(True)
        version_layout.addWidget(version_help)

        self.git_repo_widget = GitRepoWidget(default_repo=ACQ4_REPO_URL, default_branch=DEFAULT_BRANCH)
        self.registerField("repo_url*", self.git_repo_widget.repo_edit)
        self.registerField("branch", self.git_repo_widget.branch_combo, "currentText",
                          self.git_repo_widget.branch_combo.currentTextChanged)
        self.git_repo_widget.repoChanged.connect(lambda _: self.completeChanged.emit())
        version_layout.addWidget(self.git_repo_widget)

        token_form = QtWidgets.QFormLayout()
        self.github_token_edit = QtWidgets.QLineEdit()
        self.github_token_edit.setPlaceholderText("Optional")
        self.registerField("github_token", self.github_token_edit)
        token_form.addRow("GitHub token", self.github_token_edit)
        token_help = QtWidgets.QLabel(
            "Optional: provide a GitHub personal access token that will be used whenever code is cloned from GitHub. "
            " (This can be used to facilitate pushing code/config changes from your install back to GitHub). "
        )
        token_help.setWordWrap(True)
        token_form.addRow(token_help)
        version_layout.addLayout(token_form)

        outer_layout.addWidget(target_group)
        outer_layout.addWidget(version_group)
        outer_layout.addStretch(1)
        self.path_edit.textChanged.connect(self._validate_path)
        self.github_token_edit.editingFinished.connect(self._handle_token_change)
        self._validate_path()

    def initializePage(self) -> None:  # noqa: N802
        super().initializePage()
        self.git_repo_widget.retry_if_blocked_on_git()

    def _select_path(self) -> None:
        directory = QtWidgets.QFileDialog.getExistingDirectory(self, "Select install directory", str(Path.home()))
        if directory:
            self.path_edit.setText(directory)

    def _validate_path(self) -> None:
        text = self.path_edit.text().strip()
        try:
            path = Path(text).expanduser()
        except Exception:
            self._set_path_status("Invalid path. Please choose another location.", error=True)
            self.completeChanged.emit()
            return
        if not text:
            self._set_path_status("", error=False)
        elif path.exists() and not path.is_dir():
            self._set_path_status("Selected path exists but is not a directory. Choose a new location.", error=True)
        elif path.exists():
            self._set_path_status("Selected path already exists and cannot be used.", error=True)
        else:
            self._set_path_status("Directory will be created automatically.", error=False)
        self.completeChanged.emit()

    def isComplete(self) -> bool:  # noqa: N802
        text = self.path_edit.text().strip()
        if not text:
            return False
        if not self.git_repo_widget.repo_url():
            return False
        try:
            path = Path(text).expanduser()
        except Exception:
            return False
        return not path.exists()

    def apply_cli_args(self, args: argparse.Namespace) -> None:
        if args.install_path:
            raw_path = Path(str(args.install_path)).expanduser()
            resolved = raw_path.resolve()
            self.path_edit.setText(str(resolved))
        if args.repo_url:
            self.git_repo_widget.set_repo_url(str(args.repo_url))
        if args.branch:
            self.git_repo_widget.set_branch(str(args.branch))
        if args.github_token:
            self.github_token_edit.setText(str(args.github_token))

    def cli_arguments(self) -> List[str]:
        path_value = self.path_edit.text().strip()
        repo_value = self.git_repo_widget.repo_url() or ACQ4_REPO_URL
        branch_value = self.git_repo_widget.branch() or DEFAULT_BRANCH
        token_value = self._current_token()
        args = [
            ARG_INSTALL_PATH,
            path_value,
            ARG_REPO_URL,
            repo_value,
            ARG_BRANCH,
            branch_value,
        ]
        if token_value:
            args.extend([ARG_GITHUB_TOKEN, token_value])
        return args

    def _set_path_status(self, message: str, *, error: bool) -> None:
        if error:
            self.path_status_label.setStyleSheet("color: #a94442;")
        else:
            self.path_status_label.setStyleSheet("")
        self.path_status_label.setText(message)

    def _handle_token_change(self) -> None:
        self.git_repo_widget.set_github_token(self._current_token())

    def _current_token(self) -> Optional[str]:
        token = self.github_token_edit.text().strip()
        return token or None


class DependenciesPage(QtWidgets.QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Dependencies")
        self.dep_metadata: Optional[DependencyMetadata] = None
        self._initialized = False
        self._pending_cli_args: Optional[argparse.Namespace] = None
        layout = QtWidgets.QVBoxLayout(self)
        description = QtWidgets.QLabel(
            "Optional packages enable specific hardware drivers, lab workflows, documentation builds, and other extras. "
            "Everything required for ACQ4 to run is already included; uncheck anything you do not need to reduce download size."
        )
        description.setWordWrap(True)
        layout.addWidget(description)
        self.option_items: Dict[str, QtWidgets.QTreeWidgetItem] = {}
        self.tree = QtWidgets.QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setRootIsDecorated(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        layout.addWidget(self.tree, stretch=1)  # Give tree widget stretch factor of 1
        self.status_label = QtWidgets.QLabel("")
        layout.addWidget(self.status_label)
        clone_label = QtWidgets.QLabel(
            "Editable clones fetch the full source for select packages so you can make changes and track them in-place. "
            "Only enable these if you plan to develop those libraries locally; each clone adds a separate git checkout."
        )
        clone_label.setWordWrap(True)
        layout.addWidget(clone_label)
        self.clone_tree = QtWidgets.QTreeWidget()
        self.clone_tree.setHeaderHidden(True)
        self.clone_tree.setRootIsDecorated(False)
        self.clone_tree.setUniformRowHeights(True)
        self.clone_tree.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.NoSelection)
        layout.addWidget(self.clone_tree, stretch=0)  # Clone tree doesn't stretch
        self.clone_items: Dict[str, QtWidgets.QTreeWidgetItem] = {}

    def initializePage(self) -> None:
        """Fetch pyproject.toml from GitHub and populate the dependency tree."""
        if self._initialized:
            return

        wizard = cast(InstallWizard, self.wizard())
        repo_url = wizard.repo_url()
        branch = wizard.branch()

        self.status_label.setText(f"Fetching dependencies from {repo_url} ({branch})...")
        QtWidgets.QApplication.processEvents()

        try:
            self.dep_metadata = DependencyMetadata(repo_url, branch)
            self._populate_tree()
            self._populate_clone_tree()
            self.status_label.setText("")
            self._initialized = True

            # Apply CLI args if they were provided before initialization
            if self._pending_cli_args is not None:
                self._apply_cli_args_internal(self._pending_cli_args)
                self._pending_cli_args = None
        except InstallerError as exc:
            self.status_label.setStyleSheet("color: #a94442;")
            self.status_label.setText(f"Error loading dependencies: {exc}")

    def _populate_tree(self) -> None:
        assert self.tree is not None
        assert self.dep_metadata is not None
        self.tree.clear()
        self.option_items = {}

        # Build parent nodes from unique display_path values
        parent_nodes: Dict[str, QtWidgets.QTreeWidgetItem] = {}

        for group_key in self.dep_metadata.all_groups():
            display_path = self.dep_metadata.group_display_path(group_key)

            # Get or create parent node if needed
            if display_path:
                if display_path not in parent_nodes:
                    parent_item = QtWidgets.QTreeWidgetItem([display_path])
                    parent_item.setFlags(parent_item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable | TRISTATE_FLAG)
                    parent_item.setExpanded(True)
                    self.tree.addTopLevelItem(parent_item)
                    parent_nodes[display_path] = parent_item
                parent = parent_nodes[display_path]
            else:
                parent = self.tree.invisibleRootItem()

            # Create group item
            title = self.dep_metadata.group_title(group_key)
            description = self.dep_metadata.group_description(group_key)
            label = _format_with_description(title, description)
            default_checked = self.dep_metadata.group_default(group_key)
            check_state = QtCore.Qt.CheckState.Checked if default_checked else QtCore.Qt.CheckState.Unchecked

            group_item = QtWidgets.QTreeWidgetItem(parent, [label])
            group_item.setFlags(group_item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable | TRISTATE_FLAG)
            group_item.setCheckState(0, check_state)
            group_item.setExpanded(False)
            parent_item.setExpanded(True)

            # Add package items
            for spec in self.dep_metadata.group_packages(group_key):
                pkg_meta = self.dep_metadata.package_metadata(spec)
                pkg_title = pkg_meta.get("display_name", spec)
                pkg_desc = pkg_meta.get("description", "")
                pkg_label = _format_with_description(pkg_title, pkg_desc)

                package_item = QtWidgets.QTreeWidgetItem(group_item, [pkg_label])
                package_item.setFlags(package_item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
                package_item.setCheckState(0, check_state)
                package_item.setData(0, QtCore.Qt.ItemDataRole.UserRole, spec)
                self.option_items[spec] = package_item

    def _populate_clone_tree(self) -> None:
        assert self.dep_metadata is not None
        self.clone_tree.clear()
        self.clone_items = {}

        for spec, meta in self.dep_metadata.editable_packages().items():
            title = meta.get("display_name", spec)
            desc = meta.get("description", "")
            label = _format_with_description(title, desc)
            item = QtWidgets.QTreeWidgetItem([label])
            item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(0, QtCore.Qt.CheckState.Unchecked)
            item.setData(0, QtCore.Qt.ItemDataRole.UserRole, spec)
            self.clone_tree.addTopLevelItem(item)
            self.clone_items[spec] = item

    def selected_specs(self) -> List[str]:
        """Collect all selected package specs from the tree, deduplicating."""
        enabled_set: set[str] = set()

        # Walk the entire tree to find all checked package items
        def walk_item(item: QtWidgets.QTreeWidgetItem) -> None:
            # Check if this item has a spec (package items store spec in UserRole)
            spec = item.data(0, QtCore.Qt.ItemDataRole.UserRole)
            if spec and item.checkState(0) == QtCore.Qt.CheckState.Checked:
                enabled_set.add(spec)
            # Recurse to children
            for i in range(item.childCount()):
                walk_item(item.child(i))

        # Walk all top-level items
        for i in range(self.tree.topLevelItemCount()):
            walk_item(self.tree.topLevelItem(i))

        return list(enabled_set)

    def selected_clone_keys(self) -> List[str]:
        selected: List[str] = []
        for key, item in self.clone_items.items():
            if item.checkState(0) == QtCore.Qt.CheckState.Checked:
                selected.append(key)
        return selected

    def apply_cli_args(self, args: argparse.Namespace) -> None:
        """Apply CLI arguments to this page.

        If the page hasn't been initialized yet, store the args for later application.
        """
        if not self._initialized:
            self._pending_cli_args = args
        else:
            self._apply_cli_args_internal(args)

    def _apply_cli_args_internal(self, args: argparse.Namespace) -> None:
        """Apply CLI arguments to the dependency selections."""
        assert self.dep_metadata is not None
        try:
            selected_specs = resolve_optional_selection_from_args(args, self.dep_metadata)
        except InstallerError:
            # On error, select defaults
            selected_specs = []
            for group_key in self.dep_metadata.all_groups():
                if self.dep_metadata.group_default(group_key):
                    selected_specs.extend(self.dep_metadata.group_packages(group_key))

        selected_set = set(selected_specs)

        # Walk tree to set check state for all package items (including duplicates)
        def apply_to_item(item: QtWidgets.QTreeWidgetItem) -> None:
            spec = item.data(0, QtCore.Qt.ItemDataRole.UserRole)
            if spec:  # This is a package item
                state = QtCore.Qt.CheckState.Checked if spec in selected_set else QtCore.Qt.CheckState.Unchecked
                item.setCheckState(0, state)
            for i in range(item.childCount()):
                apply_to_item(item.child(i))

        for i in range(self.tree.topLevelItemCount()):
            apply_to_item(self.tree.topLevelItem(i))
        try:
            clone_specs = resolve_editable_selection_from_args(args, self.dep_metadata)
        except InstallerError:
            clone_specs = []
        clone_set = set(clone_specs)
        for spec, item in self.clone_items.items():
            state = QtCore.Qt.CheckState.Checked if spec in clone_set else QtCore.Qt.CheckState.Unchecked
            item.setCheckState(0, state)

    def cli_arguments(self) -> List[str]:
        assert self.dep_metadata is not None
        specs = self.selected_specs()
        args: List[str] = []

        # Count total available specs
        total_specs = sum(len(self.dep_metadata.group_packages(g)) for g in self.dep_metadata.all_groups())

        # If all dependencies selected, omit the flag (default behavior is "all")
        if len(specs) == total_specs:
            pass  # Default is to install all
        elif not specs:
            # Empty string means install none
            args.extend([ARG_OPTIONAL_DEP, ""])
        else:
            # Specific list of dependencies
            args.extend([ARG_OPTIONAL_DEP, ",".join(normalize_spec_name(s) for s in specs)])

        clones = self.selected_clone_keys()
        if clones:
            args.extend([ARG_EDITABLE_CLONE, ",".join(normalize_spec_name(s) for s in clones)])
        return args


class ConfigPage(QtWidgets.QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Configuration Source")
        layout = QtWidgets.QVBoxLayout(self)
        intro_label = QtWidgets.QLabel(
            "Every ACQ4 installation needs a configuration directory that captures hardware mappings and experiment defaults. "
            "Choose how you want to create or reuse that configuration before first launch."
        )
        intro_label.setWordWrap(True)
        layout.addWidget(intro_label)
        self.new_radio = QtWidgets.QRadioButton("Create a new configuration from acq4/config/example")
        self.clone_radio = QtWidgets.QRadioButton("Clone configuration from repository")
        self.copy_radio = QtWidgets.QRadioButton("Copy configuration from an existing directory")
        self.new_radio.setChecked(True)
        layout.addWidget(self.new_radio)
        new_help = QtWidgets.QLabel(
            "Recommended for first-time setups. The installer copies a clean template that you can customize later."
        )
        new_help.setWordWrap(True)
        new_help.setIndent(24)
        layout.addWidget(new_help)

        clone_block = QtWidgets.QVBoxLayout()
        clone_block.addWidget(self.clone_radio)
        clone_help = QtWidgets.QLabel(
            "Select this when your lab already maintains a shared config repository. "
            "Provide a git URL with read access (use a token if the repo is private)."
        )
        clone_help.setWordWrap(True)
        clone_help.setIndent(24)
        clone_block.addWidget(clone_help)
        self.clone_widget_container = QtWidgets.QWidget()
        self.clone_widget_container.setContentsMargins(32, 0, 0, 0)
        clone_widget_layout = QtWidgets.QVBoxLayout(self.clone_widget_container)
        clone_widget_layout.setContentsMargins(0, 0, 0, 0)
        self.git_repo_widget = GitRepoWidget(default_repo="", default_branch="main")
        self.git_repo_widget.repo_edit.setPlaceholderText("https://github.com/your/config-repo.git")
        clone_widget_layout.addWidget(self.git_repo_widget)

        # Config file selection for clone mode
        clone_config_file_layout = QtWidgets.QFormLayout()
        self.clone_config_file_combo = QtWidgets.QComboBox()
        self.clone_config_file_combo.setEditable(True)
        self.clone_config_file_combo.setPlaceholderText("default.cfg")
        clone_config_file_layout.addRow("Config file:", self.clone_config_file_combo)
        self.clone_config_file_status_label = QtWidgets.QLabel()
        self.clone_config_file_status_label.setWordWrap(True)
        clone_config_file_layout.addRow(self.clone_config_file_status_label)
        clone_widget_layout.addLayout(clone_config_file_layout)

        clone_block.addWidget(self.clone_widget_container)
        layout.addLayout(clone_block)

        copy_block = QtWidgets.QVBoxLayout()
        copy_block.addWidget(self.copy_radio)
        copy_help = QtWidgets.QLabel(
            "Use this if you already have a working ACQ4 config folder on disk (for example from another machine) "
            "and simply want to copy it into the new installation."
        )
        copy_help.setWordWrap(True)
        copy_help.setIndent(24)
        copy_block.addWidget(copy_help)

        self.copy_widget_container = QtWidgets.QWidget()
        self.copy_widget_container.setContentsMargins(32, 0, 0, 0)
        copy_widget_layout = QtWidgets.QVBoxLayout(self.copy_widget_container)
        copy_widget_layout.setContentsMargins(0, 0, 0, 0)

        self.copy_path_edit = QtWidgets.QLineEdit()
        self.copy_path_edit.setPlaceholderText("Path to existing ACQ4 config directory")
        self.copy_browse_button = QtWidgets.QPushButton("Browse…")
        self.copy_browse_button.clicked.connect(self._browse_copy_path)
        copy_row = QtWidgets.QHBoxLayout()
        copy_row.addWidget(self.copy_path_edit)
        copy_row.addWidget(self.copy_browse_button)
        copy_widget_layout.addLayout(copy_row)

        # Config file selection for copy mode
        copy_config_file_layout = QtWidgets.QFormLayout()
        self.copy_config_file_combo = QtWidgets.QComboBox()
        self.copy_config_file_combo.setEditable(True)
        self.copy_config_file_combo.setPlaceholderText("default.cfg")
        copy_config_file_layout.addRow("Config file:", self.copy_config_file_combo)
        self.copy_config_file_status_label = QtWidgets.QLabel()
        self.copy_config_file_status_label.setWordWrap(True)
        copy_config_file_layout.addRow(self.copy_config_file_status_label)
        copy_widget_layout.addLayout(copy_config_file_layout)

        copy_block.addWidget(self.copy_widget_container)
        layout.addLayout(copy_block)

        self.clone_radio.toggled.connect(self._update_mode_widgets)
        self.copy_radio.toggled.connect(self._update_mode_widgets)
        self.new_radio.toggled.connect(self._update_mode_widgets)
        self.git_repo_widget.repoChanged.connect(self._on_clone_repo_changed)
        self.git_repo_widget.branchChanged.connect(self._on_clone_branch_changed)
        self.copy_path_edit.textChanged.connect(self._on_copy_path_changed)
        self._update_mode_widgets()

    def isComplete(self) -> bool:  # noqa: N802
        if self.clone_radio.isChecked():
            return bool(self.git_repo_widget.repo_url())
        if self.copy_radio.isChecked():
            return bool(self.copy_path_edit.text().strip())
        return True

    def apply_cli_args(self, args: argparse.Namespace) -> None:
        # Infer mode from which arguments are present
        if args.config_repo:
            self.clone_radio.setChecked(True)
            self.git_repo_widget.set_repo_url(str(args.config_repo))
            if args.config_branch:
                self.git_repo_widget.set_branch(str(args.config_branch))
        elif args.config_path:
            self.copy_radio.setChecked(True)
            self.copy_path_edit.setText(str(args.config_path))
        else:
            self.new_radio.setChecked(True)

        if args.config_file:
            if self.clone_radio.isChecked():
                self.clone_config_file_combo.setEditText(args.config_file)
            elif self.copy_radio.isChecked():
                self.copy_config_file_combo.setEditText(args.config_file)
        self._update_mode_widgets()

    def cli_arguments(self) -> List[str]:
        args: List[str] = []

        if self.clone_radio.isChecked():
            repo = self.git_repo_widget.repo_url()
            if repo:
                args.extend([ARG_CONFIG_REPO, repo])
            branch = self.git_repo_widget.branch()
            if branch:
                args.extend([ARG_CONFIG_BRANCH, branch])
            config_file = self.clone_config_file_combo.currentText().strip()
            if config_file:
                args.extend([ARG_CONFIG_FILE, config_file])
        elif self.copy_radio.isChecked():
            path = self.copy_path_edit.text().strip()
            if path:
                args.extend([ARG_CONFIG_PATH, path])
            config_file = self.copy_config_file_combo.currentText().strip()
            if config_file:
                args.extend([ARG_CONFIG_FILE, config_file])
        # else: new mode - no args needed

        return args

    def _update_mode_widgets(self) -> None:
        clone_enabled = self.clone_radio.isChecked()
        copy_enabled = self.copy_radio.isChecked()
        self.clone_widget_container.setVisible(clone_enabled)
        self.copy_widget_container.setVisible(copy_enabled)
        self.completeChanged.emit()

    def _browse_copy_path(self) -> None:
        start_dir = self.copy_path_edit.text().strip() or str(Path.home())
        directory = QtWidgets.QFileDialog.getExistingDirectory(
            self,
            "Select existing ACQ4 config directory",
            start_dir
        )
        if directory:
            self.copy_path_edit.setText(directory)

    def _on_copy_path_changed(self, path_text: str) -> None:
        """Update config file list when copy path changes."""
        self.completeChanged.emit()
        if not self.copy_radio.isChecked():
            return
        path_text = path_text.strip()
        if not path_text:
            self.copy_config_file_combo.clear()
            self.copy_config_file_status_label.setText("")
            return
        config_path = Path(path_text).expanduser().resolve()
        if not config_path.exists() or not config_path.is_dir():
            self.copy_config_file_combo.clear()
            self.copy_config_file_status_label.setText("Invalid directory path")
            return
        # List files in the directory
        try:
            files = [f.name for f in config_path.iterdir() if f.is_file() and not f.name.startswith(".")]
            self._populate_config_file_combo(files, "copy")
        except (OSError, PermissionError) as e:
            self.copy_config_file_combo.clear()
            self.copy_config_file_status_label.setText(f"Error reading directory: {e}")

    def _on_clone_repo_changed(self, repo_url: str) -> None:
        """Update config file list when clone repo changes."""
        self.completeChanged.emit()
        if not self.clone_radio.isChecked():
            return
        self._refresh_clone_file_list()

    def _on_clone_branch_changed(self, branch: str) -> None:
        """Update config file list when clone branch changes."""
        if not self.clone_radio.isChecked():
            return
        self._refresh_clone_file_list()

    def _refresh_clone_file_list(self) -> None:
        """Refresh the config file list from the git repository."""
        repo_url = self.git_repo_widget.repo_url()
        if not repo_url:
            self.clone_config_file_combo.clear()
            self.clone_config_file_status_label.setText("")
            return
        # Fetch files from git repo in a background thread
        self.clone_config_file_status_label.setText("Loading file list from repository...")
        self.clone_config_file_combo.setEnabled(False)

        def fetch_files():
            try:
                wizard = self.wizard()
                token = wizard.github_token() if wizard else None
                branch = self.git_repo_widget.branch() or "main"
                repo_with_token = github_url_with_token(repo_url, token)
                files = list_git_repo_files(repo_with_token, branch)
                QtCore.QMetaObject.invokeMethod(
                    self,
                    "_handle_git_files_loaded",
                    QtCore.Qt.ConnectionType.QueuedConnection,
                    QtCore.Q_ARG(list, files)
                )
            except Exception as exc:
                QtCore.QMetaObject.invokeMethod(
                    self,
                    "_handle_git_files_error",
                    QtCore.Qt.ConnectionType.QueuedConnection,
                    QtCore.Q_ARG(str, str(exc))
                )

        thread = threading.Thread(target=fetch_files, daemon=True)
        thread.start()

    @QtCore.pyqtSlot(list)
    def _handle_git_files_loaded(self, files: List[str]) -> None:
        """Handle successful loading of files from git repo."""
        self.clone_config_file_combo.setEnabled(True)
        self._populate_config_file_combo(files, "clone")
        if files:
            self.clone_config_file_status_label.setText(f"Found {len(files)} files")
        else:
            self.clone_config_file_status_label.setText("No files found in repository root")

    @QtCore.pyqtSlot(str)
    def _handle_git_files_error(self, error: str) -> None:
        """Handle error loading files from git repo."""
        self.clone_config_file_combo.setEnabled(True)
        self.clone_config_file_combo.clear()
        self.clone_config_file_status_label.setText(f"Error loading files: {error}")

    def _populate_config_file_combo(self, files: List[str], mode: str) -> None:
        """Populate the config file combo box with the given files.

        Args:
            files: List of file names to populate
            mode: Either "clone" or "copy" to determine which combo box to use
        """
        if mode == "clone":
            combo = self.clone_config_file_combo
            status_label = self.clone_config_file_status_label
        elif mode == "copy":
            combo = self.copy_config_file_combo
            status_label = self.copy_config_file_status_label
        else:
            raise ValueError(f"Invalid mode: {mode}")

        current_text = combo.currentText().strip()
        combo.blockSignals(True)
        combo.clear()

        # Sort files, prioritizing default.cfg
        sorted_files = sorted(files)
        if "default.cfg" in sorted_files:
            sorted_files.remove("default.cfg")
            sorted_files.insert(0, "default.cfg")

        for filename in sorted_files:
            combo.addItem(filename)

        # Restore previous selection or default to default.cfg
        if current_text and current_text in files:
            index = combo.findText(current_text)
            if index >= 0:
                combo.setCurrentIndex(index)
        elif "default.cfg" in files:
            combo.setCurrentText("default.cfg")
        elif sorted_files:
            combo.setCurrentIndex(0)

        combo.blockSignals(False)
        status_label.setText("")


class StartupPage(QtWidgets.QWizardPage):
    """Wizard page for configuring ACQ4 startup behavior."""

    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Startup Configuration")
        layout = QtWidgets.QVBoxLayout(self)

        intro_label = QtWidgets.QLabel(
            "Configure how ACQ4 will start when launched from the startup script or desktop shortcut."
        )
        intro_label.setWordWrap(True)
        layout.addWidget(intro_label)

        # Startup modules section
        modules_group = QtWidgets.QGroupBox("Auto-start Modules")
        modules_layout = QtWidgets.QVBoxLayout(modules_group)

        modules_help = QtWidgets.QLabel(
            "Specify which modules should start automatically when ACQ4 launches. "
            "Enter module names separated by commas (e.g., Camera, MultiPatch, Data Manager, Task Runner)."
        )
        modules_help.setWordWrap(True)
        modules_layout.addWidget(modules_help)

        self.modules_edit = QtWidgets.QLineEdit()
        self.modules_edit.setPlaceholderText("e.g., Camera, MultiPatch, Data Manager, Task Runner")
        self.modules_edit.textChanged.connect(self._update_command_preview)
        modules_layout.addWidget(self.modules_edit)

        layout.addWidget(modules_group)

        # Exit on error option
        error_group = QtWidgets.QGroupBox("Error Handling")
        error_layout = QtWidgets.QVBoxLayout(error_group)

        self.exit_on_error_checkbox = QtWidgets.QCheckBox("Exit on error (use -x flag)")
        self.exit_on_error_checkbox.setChecked(True)
        self.exit_on_error_checkbox.toggled.connect(self._update_command_preview)
        error_layout.addWidget(self.exit_on_error_checkbox)

        error_help = QtWidgets.QLabel(
            "When enabled, ACQ4 will exit immediately if an error occurs during startup. "
            "This is recommended to catch configuration issues early."
        )
        error_help.setWordWrap(True)
        error_help.setStyleSheet("color: gray; font-size: 9pt;")
        error_layout.addWidget(error_help)

        layout.addWidget(error_group)

        # Desktop shortcut (Windows only)
        self.create_shortcut_checkbox = QtWidgets.QCheckBox("Create desktop shortcut to start ACQ4")
        self.create_shortcut_checkbox.setChecked(True)
        if sys.platform != "win32":
            self.create_shortcut_checkbox.setVisible(False)
        layout.addWidget(self.create_shortcut_checkbox)

        # Command preview
        preview_group = QtWidgets.QGroupBox("Startup Command Preview")
        preview_layout = QtWidgets.QVBoxLayout(preview_group)

        self.command_label = QtWidgets.QLabel()
        self.command_label.setWordWrap(True)
        self.command_label.setStyleSheet("font-family: monospace; background-color: #f0f0f0; padding: 8px;")
        preview_layout.addWidget(self.command_label)

        layout.addWidget(preview_group)

        # Initialize command preview
        self._update_command_preview()

        layout.addStretch()

    def _update_command_preview(self) -> None:
        """Update the command preview label based on current selections."""
        # Parse modules
        modules_text = self.modules_edit.text().strip()
        modules = [m.strip() for m in modules_text.split(",") if m.strip()]

        # Build command
        parts = ["python -m acq4"]

        if self.exit_on_error_checkbox.isChecked():
            parts.append("-x")

        parts.append("-c <config_file>")

        for module in modules:
            parts.append(f'-m "{module}"')

        command = " ".join(parts)
        self.command_label.setText(command)

    def apply_cli_args(self, args: argparse.Namespace) -> None:
        """Apply CLI arguments to this page's widgets."""
        if args.startup_modules is not None:
            self.modules_edit.setText(args.startup_modules)

        if args.exit_on_error is not None:
            self.exit_on_error_checkbox.setChecked(args.exit_on_error == "true")

        if args.create_shortcut is not None:
            self.create_shortcut_checkbox.setChecked(args.create_shortcut == "true")

    def cli_arguments(self) -> List[str]:
        """Generate CLI arguments representing this page's selections."""
        args = []

        modules_text = self.modules_edit.text().strip()
        if modules_text:
            args.extend([ARG_STARTUP_MODULES, modules_text])

        args.extend([ARG_EXIT_ON_ERROR, "true" if self.exit_on_error_checkbox.isChecked() else "false"])

        if sys.platform == "win32":
            args.extend([ARG_CREATE_SHORTCUT, "true" if self.create_shortcut_checkbox.isChecked() else "false"])

        return args

    def startup_modules(self) -> List[str]:
        """Return the list of startup modules."""
        modules_text = self.modules_edit.text().strip()
        if not modules_text:
            return []
        return [m.strip() for m in modules_text.split(",") if m.strip()]

    def exit_on_error(self) -> bool:
        """Return whether exit-on-error is enabled."""
        return self.exit_on_error_checkbox.isChecked()


class SummaryPage(QtWidgets.QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Ready to Install")
        layout = QtWidgets.QVBoxLayout(self)
        self.summary_label = QtWidgets.QLabel()
        self.summary_label.setTextFormat(QtCore.Qt.TextFormat.RichText)
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)
        layout.addSpacing(12)
        self.export_help = QtWidgets.QLabel(
            'Use the Export button to "bake" this configuration into a reusable unattended script. '
            "That script installs ACQ4 with the exact settings shown above on other machines."
        )
        self.export_help.setWordWrap(True)
        layout.addWidget(self.export_help)

        export_row = QtWidgets.QHBoxLayout()
        self.export_button = QtWidgets.QPushButton("Export installation script…")
        size_policy = QtWidgets.QSizePolicy(QtWidgets.QSizePolicy.Policy.Maximum,
                                            QtWidgets.QSizePolicy.Policy.Fixed)
        self.export_button.setSizePolicy(size_policy)
        self.export_button.clicked.connect(self._export_script)
        export_row.addWidget(self.export_button)

        self.unattended_checkbox = QtWidgets.QCheckBox("Unattended install")
        self.unattended_checkbox.setChecked(False)
        self.unattended_checkbox.setToolTip(
            "When checked, the exported script will run without user interaction. "
            "Uncheck to create an interactive installer script."
        )
        export_row.addWidget(self.unattended_checkbox)
        export_row.addStretch(1)

        layout.addLayout(export_row)
        self._previous_next_text: Optional[str] = None

    def initializePage(self) -> None:  # noqa: N802
        wizard: InstallWizard = self.wizard()  # type: ignore[assignment]
        path = wizard.install_path()
        branch = wizard.branch()
        repo_url = wizard.repo_url()
        optional_count = len(wizard.selected_optional_specs())
        mode = wizard.config_mode()
        if mode == "clone":
            repo = wizard.config_repo()
            config_source = f"clone ({repo})" if repo else "clone"
        elif mode == "copy":
            copy_path = wizard.config_copy_path()
            config_source = f"copy ({copy_path})" if copy_path else "copy"
        else:
            config_source = "new"
        editable_display = ", ".join(wizard.selected_editable_keys()) or "None"
        summary_items = [
            ("Install directory", path),
            ("Repository", repo_url),
            ("Branch/tag", branch),
            ("Optional dependencies selected", optional_count),
            ("Editable clones", editable_display),
            ("Config source", config_source),
        ]
        if mode in ("clone", "copy"):
            config_file = wizard.config_file()
            if config_file:
                summary_items.append(("Config file", config_file))
        summary_html = "<ul>" + "".join(
            f"<li><b>{title}:</b> {value}</li>" for title, value in summary_items
        ) + "</ul>"
        self.summary_label.setText(summary_html)
        if wizard is not None:
            if self._previous_next_text is None:
                self._previous_next_text = wizard.buttonText(QtWidgets.QWizard.WizardButton.NextButton)
            wizard.setButtonText(QtWidgets.QWizard.WizardButton.NextButton, "Install")

    def cleanupPage(self) -> None:  # noqa: N802
        wizard = self.wizard()
        if wizard is not None and self._previous_next_text is not None:
            wizard.setButtonText(QtWidgets.QWizard.WizardButton.NextButton, self._previous_next_text)
        super().cleanupPage()

    def _export_script(self) -> None:
        wizard: Optional[InstallWizard] = self.wizard()  # type: ignore[assignment]
        if wizard is None:
            return
        unattended = self.unattended_checkbox.isChecked()
        cli_args = wizard.cli_arguments(unattended=unattended)
        is_windows = os.name == "nt"
        default_suffix = ".bat" if is_windows else ".sh"
        default_name = f"acq4_install{default_suffix}"
        dialog_fn = QtWidgets.QFileDialog.getSaveFileName
        filters = "Script files (*.sh *.bat);;Shell scripts (*.sh);;Batch scripts (*.bat)"
        default_path = Path.cwd() / default_name
        file_path, _ = dialog_fn(
            self,
            "Save unattended installer script",
            str(default_path),
            filters,
        )
        if not file_path:
            return
        target_path = Path(file_path)
        if target_path.suffix.lower() not in {".sh", ".bat"}:
            target_path = target_path.with_suffix(default_suffix)
        try:
            script_text = build_unattended_script_content(cli_args, is_windows=is_windows)
            target_path.write_text(script_text, encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            QtWidgets.QMessageBox.critical(self, "Export Failed", str(exc))
        else:
            QtWidgets.QMessageBox.information(self, "Export Complete",
                                              f"Script saved to {target_path}. Run it to repeat this installation.")


class HtmlLogTreeWidget(QtWidgets.QTreeWidget):
    """A tree widget that supports displaying HTML content using QLabel widgets.

    This widget extends QTreeWidget to allow certain items to display HTML content
    by embedding QLabel widgets. It also provides built-in support for:
    - Copying selected items to clipboard (Ctrl+C)
    - Selecting all items (Ctrl+A)
    - Context menu with copy and select all options
    """

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._setup_ui()

    def _setup_ui(self) -> None:
        """Configure the tree widget appearance and behavior."""
        self.setHeaderHidden(True)
        self.setUniformRowHeights(True)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setTextElideMode(QtCore.Qt.TextElideMode.ElideNone)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setContextMenuPolicy(QtCore.Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)
        self.setToolTip("Right-click or use Ctrl+C to copy selected log lines")

        header = self.header()
        header.setStretchLastSection(True)
        header.setSectionResizeMode(QtWidgets.QHeaderView.ResizeMode.Stretch)

    def add_item(self, text: str, parent: Optional[QtWidgets.QTreeWidgetItem] = None,
                 is_html: bool = False, italic: bool = False,
                 color: Optional[str] = None, font_family: Optional[str] = None,
                 icon: Optional[QtGui.QIcon] = None, expanded: bool = False) -> QtWidgets.QTreeWidgetItem:
        """Add a new item to the tree.

        Parameters
        ----------
        text : str
            Text or HTML content to display.
        parent : QTreeWidgetItem, optional
            Parent item. If None, adds as top-level item.
        is_html : bool, optional
            If True, renders text as HTML using a QLabel widget.
        italic : bool, optional
            If True, makes the text italic.
        color : str, optional
            Text color (e.g., "#555555").
        font_family : str, optional
            Font family (e.g., "Monospace").
        icon : QIcon, optional
            Icon to display next to the item.
        expanded : bool, optional
            If True, expands the item.

        Returns
        -------
        QTreeWidgetItem
            The created item.
        """
        # Auto-detect HTML if not explicitly specified
        if not is_html and text:
            is_html = "<" in text and ">" in text and any(
                tag in text for tag in ["", "<b>", "<code>", "<pre>", "<br>", "<a "]
            )

        # Create item with empty text if HTML will be used
        item = QtWidgets.QTreeWidgetItem(["" if is_html else text])

        # Apply font styling
        if italic or font_family:
            font = item.font(0)
            if italic:
                font.setItalic(True)
            if font_family:
                font.setFamily(font_family)
            item.setFont(0, font)

        # Apply color
        if color:
            brush = QtGui.QBrush(QtGui.QColor(color))
            item.setForeground(0, brush)

        # Apply icon
        if icon:
            item.setIcon(0, icon)

        # Set expanded state
        item.setExpanded(expanded)

        # Add to tree
        if parent is None:
            self.addTopLevelItem(item)
        else:
            parent.addChild(item)

        # Handle HTML content
        if is_html:
            label = QtWidgets.QLabel()
            label.setTextFormat(QtCore.Qt.TextFormat.RichText)
            label.setText(text)
            label.setWordWrap(True)
            label.setOpenExternalLinks(True)
            label.setStyleSheet("QLabel { background-color: transparent; }")
            label.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding,
                              QtWidgets.QSizePolicy.Policy.Minimum)
            # Enable text interaction to allow clicking links without selecting the item
            label.setTextInteractionFlags(
                QtCore.Qt.TextInteractionFlag.TextBrowserInteraction |
                QtCore.Qt.TextInteractionFlag.LinksAccessibleByMouse
            )
            self.setItemWidget(item, 0, label)

            # Update size hints
            if parent is None:
                label.setFixedHeight(self.rowHeight(self.indexFromItem(item).row()))
            else:
                label.adjustSize()
                item.setSizeHint(0, QtCore.QSize(label.sizeHint().width(), label.sizeHint().height()))

        # Scroll to new item
        self.scroll_to_item(item)

        return item

    def scroll_to_item(self, item: QtWidgets.QTreeWidgetItem) -> None:
        """Scroll the tree to ensure the given item is visible at the bottom."""
        index = self.indexFromItem(item)
        self.scrollTo(index, QtWidgets.QAbstractItemView.ScrollHint.PositionAtBottom)

    def _show_context_menu(self, position: QtCore.QPoint) -> None:
        """Show context menu with copy and select all options."""
        menu = QtWidgets.QMenu(self)

        # Copy action
        copy_action = menu.addAction("Copy Selected Lines")
        copy_action.setShortcut(QtGui.QKeySequence.StandardKey.Copy)
        copy_action.triggered.connect(self.copy_selected_lines)

        # Select All action
        select_all_action = menu.addAction("Select All")
        select_all_action.setShortcut(QtGui.QKeySequence.StandardKey.SelectAll)
        select_all_action.triggered.connect(self.selectAll)

        # Only enable copy if there's a selection
        selected_items = self.selectedItems()
        copy_action.setEnabled(len(selected_items) > 0)

        menu.exec(self.viewport().mapToGlobal(position))

    def copy_selected_lines(self) -> None:
        """Copy selected items to clipboard, preserving tree hierarchy."""
        selected_items = self.selectedItems()
        if not selected_items:
            return

        # Collect text from selected items, preserving tree hierarchy
        lines: List[str] = []
        for item in selected_items:
            # Get the indentation level
            level = 0
            parent = item.parent()
            while parent is not None:
                level += 1
                parent = parent.parent()

            # Add indentation
            indent = "  " * level
            text = item.text(0)
            lines.append(f"{indent}{text}")

        # Copy to clipboard
        clipboard = QtWidgets.QApplication.clipboard()
        if clipboard:
            clipboard.setText("\n".join(lines))

    def keyPressEvent(self, event: QtGui.QKeyEvent) -> None:  # noqa: N802
        """Handle keyboard shortcuts."""
        # Ctrl+C to copy selected lines
        if event.matches(QtGui.QKeySequence.StandardKey.Copy):
            self.copy_selected_lines()
            event.accept()
            return
        # Ctrl+A to select all
        if event.matches(QtGui.QKeySequence.StandardKey.SelectAll):
            self.selectAll()
            event.accept()
            return
        super().keyPressEvent(event)


class InstallPage(QtWidgets.QWizardPage):
    def __init__(self) -> None:
        super().__init__()
        self.setTitle("Install")
        self.setFinalPage(True)
        layout = QtWidgets.QVBoxLayout(self)
        description = QtWidgets.QLabel("ACQ4 will now be installed. You can review progress and logs below.")
        description.setWordWrap(True)
        layout.addWidget(description)
        self.log_tree = HtmlLogTreeWidget()
        layout.addWidget(self.log_tree)
        self.progress_bar = QtWidgets.QProgressBar()
        self.progress_bar.setRange(0, 0)
        layout.addWidget(self.progress_bar)
        self._worker: Optional[InstallerWorker] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._state: Optional[InstallerState] = None
        self._task_items: Dict[int, QtWidgets.QTreeWidgetItem] = {}
        self._command_items: Dict[int, QtWidgets.QTreeWidgetItem] = {}
        self._completed = False
        self._running = False
        self._success_icon = self.style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_DialogApplyButton)
        self._error_icon = self.style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_MessageBoxCritical)
        self._back_button: Optional[QtWidgets.QAbstractButton] = None
        self._cancel_button: Optional[QtWidgets.QAbstractButton] = None
        self._pending_navigation: Optional[str] = None
        self._cancel_requested = False

    def eventFilter(self, obj: QtCore.QObject, event: QtCore.QEvent) -> bool:
        if obj in {self._back_button, self._cancel_button} and event.type() in {
            QtCore.QEvent.Type.MouseButtonPress,
            QtCore.QEvent.Type.KeyPress,
        }:
            if event.type() == QtCore.QEvent.Type.KeyPress:
                key_event = cast(QtGui.QKeyEvent, event)
                allowed = {
                    qt_key("Key_Return"),
                    qt_key("Key_Enter"),
                    qt_key("Key_Space"),
                }
                if obj is self._cancel_button:
                    allowed.add(qt_key("Key_Escape"))
                if key_event.key() not in allowed:
                    return False
            if obj is self._back_button:
                return self._handle_back_event(event)
            if obj is self._cancel_button:
                return self._handle_cancel_event(event)
        return super().eventFilter(obj, event)

    def isComplete(self) -> bool:  # noqa: N802
        return self._completed

    def installation_succeeded(self) -> bool:
        """Return True if the installation ran all the way through without error."""
        return self._completed

    def initializePage(self) -> None:  # noqa: N802
        super().initializePage()
        self._completed = False
        self._cancel_requested = False
        self._pending_navigation = None
        self._reset_ui()
        self._setup_navigation_hooks()
        self._start_installation()

    def cleanupPage(self) -> None:  # noqa: N802
        super().cleanupPage()
        self._remove_navigation_hooks()
        self._disconnect_worker()

    def _reset_ui(self) -> None:
        self.log_tree.clear()
        self._task_items.clear()
        self._command_items.clear()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setValue(0)

    def _start_installation(self) -> None:
        wizard: Optional[InstallWizard] = self.wizard()  # type: ignore[assignment]
        if wizard is None:
            return
        self._state = collect_state(wizard)
        cli_args = wizard.cli_arguments(unattended=True)
        self._running = True
        self._update_navigation(running=True, success=False)
        self._worker = InstallerWorker(self._state, cli_args=cli_args)
        self._worker.log_event.connect(self._handle_log_event)
        self._worker.finished.connect(self._handle_finished)
        self._worker_thread = threading.Thread(target=self._worker.run, daemon=True)
        self._worker_thread.start()

    def _disconnect_worker(self) -> None:
        if self._worker:
            try:
                self._worker.log_event.disconnect(self._handle_log_event)
            except TypeError:
                pass
            try:
                self._worker.finished.disconnect(self._handle_finished)
            except TypeError:
                pass
        self._worker = None
        self._worker_thread = None

    def _setup_navigation_hooks(self) -> None:
        wizard = self.wizard()
        if not wizard:
            return
        self._back_button = wizard.button(QtWidgets.QWizard.WizardButton.BackButton)
        self._cancel_button = wizard.button(QtWidgets.QWizard.WizardButton.CancelButton)
        for button in (self._back_button, self._cancel_button):
            if button is not None:
                button.installEventFilter(self)

    def _remove_navigation_hooks(self) -> None:
        for button in (self._back_button, self._cancel_button):
            if button is not None:
                button.removeEventFilter(self)
        self._back_button = None
        self._cancel_button = None

    def _handle_back_event(self, event: QtCore.QEvent) -> bool:
        if not self._running:
            return False
        if not self._confirm_back_navigation():
            return True
        self._request_cancel("back")
        return True

    def _handle_cancel_event(self, event: QtCore.QEvent) -> bool:
        if not self._running:
            return False
        self._request_cancel("cancel")
        return True

    def _confirm_back_navigation(self) -> bool:
        response = QtWidgets.QMessageBox.question(
            self,
            "Cancel installation?",
            "Going back will cancel the current installation. Continue?",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        return response == QtWidgets.QMessageBox.StandardButton.Yes

    def _request_cancel(self, action: str) -> None:
        self._pending_navigation = action
        if self._cancel_requested:
            return
        self._cancel_requested = True
        if self._worker:
            self._worker.request_cancel()
        self._append_message("Cancellation requested...", None)

    def _perform_pending_navigation(self) -> None:
        if not self._pending_navigation:
            return
        wizard = self.wizard()
        action = self._pending_navigation
        self._pending_navigation = None
        if not wizard:
            return
        if action == "back":
            wizard.back()
        elif action == "cancel":
            wizard.reject()

    def _handle_log_event(self, event: InstallerLogEvent) -> None:
        kind = event.kind
        data = event.data
        if kind == "task-start":
            title = data["title"]
            task_id = data["task_id"]
            item = self.log_tree.add_item(title, expanded=True)
            self._task_items[task_id] = item
        elif kind == "task-complete":
            task_id = data["task_id"]
            success = data["success"]
            item = self._task_items.get(task_id)
            if item is None:
                raise InstallerError(f"Task {task_id} not found in task items")
            item.setIcon(0, self._success_icon if success else self._error_icon)
            # Expand failed tasks, or the Installation Summary task (which should always be shown)
            is_summary = item.text(0) == "Installation Summary"
            item.setExpanded(not success or is_summary)
        elif kind == "command-start":
            command_id = data["command_id"]
            task_id = data["task_id"]
            text = data["text"]
            parent = self._task_items.get(task_id)
            if parent is None:
                raise InstallerError(f"Parent task {task_id} not found for command {command_id}")
            item = self.log_tree.add_item(text, parent=parent, expanded=True)
            self._command_items[command_id] = item
        elif kind == "command-output":
            command_id = data["command_id"]
            text = data["text"]
            parent = self._command_items.get(command_id)
            if parent is None:
                raise InstallerError(f"Command {command_id} not found in command items")
            self.log_tree.add_item(text, parent=parent, font_family="Monospace")
        elif kind == "command-complete":
            command_id = data["command_id"]
            success = data["success"]
            item = self._command_items.get(command_id)
            if item is None:
                raise InstallerError(f"Command {command_id} not found in command items")
            item.setIcon(0, self._success_icon if success else self._error_icon)
            item.setExpanded(not success)
        elif kind == "message":
            text = data["text"]
            task_id = data.get("task_id")  # task_id can legitimately be None for top-level messages
            self._append_message(text, task_id)
        elif kind == "progress":
            total = data["total"]
            value = data["value"]
            if total <= 0:
                self.progress_bar.setRange(0, 0)
            else:
                self.progress_bar.setRange(0, total)
                self.progress_bar.setValue(value)

    def _append_message(self, text: str, task_id: Optional[int]) -> None:
        if not text:
            return
        parent = self._task_items.get(task_id) if task_id is not None else None

        # Split multi-line messages into separate items
        # Handle both plain text newlines and HTML <br> tags
        if "<br>" in text or "<br/>" in text or "<br />" in text:
            # HTML with line breaks - split on <br> tags
            lines = re.split(r'<br\s*/?>', text, flags=re.IGNORECASE)
        elif "\n" in text:
            # Plain text with newlines
            lines = text.split("\n")
        else:
            # Single line message
            lines = [text]

        # Add each line as a separate item
        for line in lines:
            line = line.strip()
            if line:  # Skip empty lines
                self.log_tree.add_item(line, parent=parent, italic=True, color="#555555")

    def _handle_finished(self, success: bool, detail: str) -> None:
        self._running = False
        self._update_navigation(running=False, success=success)
        self._disconnect_worker()
        cancelled = detail == "Installation cancelled"
        if success:
            self._completed = True
            self.completeChanged.emit()

            # Summary is now logged automatically by InstallerExecutor
            pass
        else:
            if cancelled:
                QtWidgets.QMessageBox.information(self, "Installer", "Installation cancelled.")
            else:
                QtWidgets.QMessageBox.critical(self, "Installer", detail)
            self._prompt_cleanup()
        self._perform_pending_navigation()

    def _update_navigation(self, running: bool, success: bool) -> None:
        wizard = self.wizard()
        if not wizard:
            return
        back_button = wizard.button(QtWidgets.QWizard.WizardButton.BackButton)
        if back_button is not None:
            back_button.setEnabled(True)
        cancel_button = wizard.button(QtWidgets.QWizard.WizardButton.CancelButton)
        if cancel_button is not None:
            cancel_button.setEnabled(True)
            cancel_button.setVisible(not success)
        finish_button = wizard.button(QtWidgets.QWizard.WizardButton.FinishButton)
        if finish_button is not None:
            finish_button.setEnabled(success)

    def _prompt_cleanup(self) -> None:
        if not self._state:
            return
        install_path = self._state.install_path
        if not install_path.exists():
            return
        response = QtWidgets.QMessageBox.question(
            self,
            "Delete Incomplete Installation?",
            f"Installation failed. Delete {install_path}?",
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        if response != QtWidgets.QMessageBox.StandardButton.Yes:
            return
        try:
            shutil.rmtree(install_path)
        except Exception as exc:  # noqa: BLE001
            QtWidgets.QMessageBox.warning(self, "Unable to Delete", f"Could not remove {install_path}: {exc}")

def ensure_directory_empty(target: Path) -> None:
    """Ensure that the installation directory is newly created for this run.

    Parameters
    ----------
    target : Path
        Directory that will hold the new installation.
    """
    if target.exists():
        raise InstallerError(f"{target} already exists. Choose a new directory.")
    target.mkdir(parents=True, exist_ok=False)


def conda_subprocess_env() -> Dict[str, str]:
    """Return os.environ minus Python settings from other installs that would leak into the new env."""
    env = os.environ.copy()
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONUTF8"] = "1"
    return env


def build_conda_create_cmd(conda_exe: str, env_dir: Path, python_pkg: str) -> List[str]:
    return [conda_exe, "create", "-y", *CONDA_CHANNEL_ARGS, "-p", str(env_dir), python_pkg, "pip"]


def build_conda_install_cmd(conda_exe: str, env_dir: Path, packages: List[str]) -> List[str]:
    return [conda_exe, "install", "-y", *CONDA_CHANNEL_ARGS, "-p", str(env_dir), *packages]


def find_conda_executable() -> str:
    """Locate the conda executable, preferring the environment used by bootstrap scripts."""
    candidates = [os.environ.get("CONDA_EXE"), shutil.which("conda")]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    raise InstallerError("Conda executable not found. Please run the installer via the bootstrap script.")


def run_command(cmd: Iterable[str], logger: StructuredLogger, cwd: Optional[Path] = None,
                env: Optional[Dict[str, str]] = None, task_id: Optional[int] = None,
                cancel_event: Optional[threading.Event] = None,
                conda_env: Optional[Path] = None, conda_exe: Optional[str] = None,
                mask_values: Optional[Iterable[str]] = None) -> None:
    """Execute a subprocess while streaming stdout to the provided logger.

    Parameters
    ----------
    cmd : iterable of str
        Command and arguments to execute.
    logger : StructuredLogger
        Structured logger used for emitting task/command events and plain text output.
    cwd : Path, optional
        Directory to run the command from.
    env : dict, optional
        Environment overrides for the process.
    task_id : int, optional
        Currently active task identifier for associating events.
    cancel_event : threading.Event, optional
        When set, terminates the subprocess and raises ``InstallerCancelled``.
    conda_env : Path, optional
        When provided, run the command inside this conda environment via ``conda run -p``.
    conda_exe : str, optional
        Path to the conda executable; required if ``conda_env`` is set.
    mask_values : iterable of str, optional
        Secrets to redact from log output and raised error messages.
    """
    cmd_list = [str(part) for part in cmd]
    if conda_env is not None:
        if not conda_exe:
            raise InstallerError("conda_exe is required when conda_env is specified")
        cmd_list = [
            str(conda_exe),
            "run",
            "--no-capture-output",
            "-p",
            str(conda_env),
            *cmd_list,
        ]
    mask_list = [str(value) for value in (mask_values or []) if value]

    def _mask(text: str) -> str:
        result = text
        for secret in mask_list:
            result = result.replace(secret, "********")
        return result

    display_cmd = shlex.join(cmd_list)
    if cwd:
        display_cmd = f"(cd {cwd}) {display_cmd}"
    masked_display = _mask(display_cmd)
    command_id = logger.start_command(task_id, masked_display)
    process = subprocess.Popen(
        cmd_list,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    output_queue: "queue.Queue[Tuple[str, Optional[str]]]" = queue.Queue()
    pumps = [
        _StreamPump(process.stdout, "stdout", output_queue),
        _StreamPump(process.stderr, "stderr", output_queue),
    ]
    remaining = len(pumps)
    cancelled = False
    while remaining > 0:
        try:
            source, line = output_queue.get(timeout=0.1)
        except queue.Empty:
            if cancel_event and cancel_event.is_set() and process.poll() is None:
                cancelled = True
                process.kill()
            continue
        if line is None:
            remaining -= 1
            continue
        logger.command_output(command_id, line)
        if cancel_event and cancel_event.is_set() and process.poll() is None:
            cancelled = True
            process.kill()
    process.wait()
    for pump in pumps:
        pump.join()
    if process.stdout:
        process.stdout.close()
    if process.stderr:
        process.stderr.close()
    if cancel_event and cancel_event.is_set():
        cancelled = True
    if cancelled:
        if process.poll() is None:
            process.kill()
            process.wait()
        logger.finish_command(command_id, success=False)
        raise InstallerCancelled("Installation cancelled")
    if process.returncode != 0:
        logger.finish_command(command_id, success=False)
        masked_error_cmd = _mask(" ".join(cmd_list))
        raise InstallerError(f"Command failed: {masked_error_cmd}")
    logger.finish_command(command_id, success=True)


def make_git_env() -> Dict[str, str]:
    """Create an environment dict for running git commands without interactive prompts.

    Returns
    -------
    dict
        Environment variables with GIT_TERMINAL_PROMPT=0 to prevent credential prompts.
    """
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def run_git_command(cmd: Iterable[str], logger: StructuredLogger, cwd: Optional[Path] = None,
                    task_id: Optional[int] = None, cancel_event: Optional[threading.Event] = None,
                    mask_values: Optional[Iterable[str]] = None) -> None:
    """Execute a git command with GIT_TERMINAL_PROMPT disabled to prevent credential prompts.

    Parameters
    ----------
    cmd : iterable of str
        Git command and arguments to execute.
    log_fn : Callable[[str], None]
        Function used to record each line of combined stdout/stderr.
    cwd : Path, optional
        Directory to run the command from.
    """
    env = make_git_env()
    run_command(cmd, logger, cwd=cwd, env=env, task_id=task_id, cancel_event=cancel_event, mask_values=mask_values)


def list_git_repo_files(repo_url: str, branch: str) -> List[str]:
    """List files at the root of a git repository.

    Parameters
    ----------
    repo_url : str
        Git repository URL (should already have token embedded if needed)
    branch : str
        Branch or tag to list files from

    Returns
    -------
    list of str
        List of filenames at the root of the repository
    """
    import tempfile
    temp_dir = Path(tempfile.mkdtemp(prefix="acq4_config_"))
    try:
        env = make_git_env()

        # Bare clone with depth 1
        result = subprocess.run(
            ["git", "clone", "--bare", "--depth", "1", "--single-branch", "--branch", branch, repo_url, str(temp_dir)],
            capture_output=True,
            text=True,
            env=env,
            timeout=60
        )

        if result.returncode != 0:
            raise InstallerError(f"Failed to clone repository: {result.stderr}")

        # List files at the root using git ls-tree
        result = subprocess.run(
            ["git", "--git-dir", str(temp_dir), "ls-tree", "HEAD"],
            capture_output=True,
            text=True,
            env=env,
            timeout=10
        )

        if result.returncode != 0:
            raise InstallerError(f"Failed to list repository files: {result.stderr}")

        # Parse output - format is: <mode> <type> <object> <file>
        # Only return blobs (files), not trees (directories)
        files = []
        for line in result.stdout.splitlines():
            parts = line.split(None, 3)
            if len(parts) >= 4:
                obj_type = parts[1]
                filename = parts[3]
                if obj_type == "blob" and not filename.startswith("."):
                    files.append(filename)
        return sorted(files)
    finally:
        if temp_dir.exists():
            shutil.rmtree(temp_dir, ignore_errors=True)


class InstallWizard(QtWidgets.QWizard):
    def __init__(self, cli_args: argparse.Namespace, test_flags: Optional[set[str]] = None) -> None:
        super().__init__()
        self.setWindowTitle("ACQ4 Installer")
        self.cli_args = cli_args
        self.test_flags = test_flags or set()
        self.setOption(QtWidgets.QWizard.WizardOption.NoBackButtonOnStartPage, True)
        git_missing = "no-git" in self.test_flags or not is_git_available()
        self.git_page = GitPage() if git_missing else None
        self.location_page = LocationPage()
        self.dependencies_page = DependenciesPage()
        self.config_page = ConfigPage()
        self.startup_page = StartupPage()
        self.summary_page = SummaryPage()
        self.install_page = InstallPage()
        if self.git_page is not None:
            self.addPage(self.git_page)
        self.addPage(self.location_page)
        self.addPage(self.dependencies_page)
        self.addPage(self.config_page)
        self.addPage(self.startup_page)
        self.addPage(self.summary_page)
        self.addPage(self.install_page)

        # Connect github token from LocationPage to ConfigPage's git_repo_widget
        self.location_page.github_token_edit.editingFinished.connect(
            lambda: self.config_page.git_repo_widget.set_github_token(
                self.location_page.github_token_edit.text().strip() or None
            )
        )

        self.apply_cli_arguments(cli_args)
        self._apply_default_size()

    def installation_succeeded(self) -> bool:
        """Return True if the install page ran the installation through to completion."""
        return self.install_page.installation_succeeded()

    def install_path(self) -> Path:
        raw_value = self.field("install_path")
        return Path(str(raw_value)).expanduser().resolve()

    def branch(self) -> str:
        raw_value = self.field("branch")
        value = str(raw_value).strip()
        return value or DEFAULT_BRANCH

    def repo_url(self) -> str:
        raw_value = self.field("repo_url")
        value = str(raw_value).strip()
        return value or ACQ4_REPO_URL

    def github_token(self) -> Optional[str]:
        raw_value = self.field("github_token")
        value = str(raw_value).strip()
        return value or None

    def selected_optional_specs(self) -> List[str]:
        return self.dependencies_page.selected_specs()

    def selected_editable_keys(self) -> List[str]:
        return self.dependencies_page.selected_clone_keys()

    def config_mode(self) -> str:
        if self.config_page.copy_radio.isChecked():
            return "copy"
        if self.config_page.clone_radio.isChecked():
            return "clone"
        return "new"

    def config_repo(self) -> Optional[str]:
        text = self.config_page.git_repo_widget.repo_url()
        return text or None

    def config_repo_branch(self) -> Optional[str]:
        text = self.config_page.git_repo_widget.branch()
        return text or None

    def config_copy_path(self) -> Optional[Path]:
        text = self.config_page.copy_path_edit.text().strip()
        if not text:
            return None
        return Path(text).expanduser().resolve()

    def config_file(self) -> Optional[str]:
        if self.config_page.clone_radio.isChecked():
            text = self.config_page.clone_config_file_combo.currentText().strip()
        elif self.config_page.copy_radio.isChecked():
            text = self.config_page.copy_config_file_combo.currentText().strip()
        else:
            text = ""
        return text or None

    def apply_cli_arguments(self, args: argparse.Namespace) -> None:
        self.location_page.apply_cli_args(args)
        self.dependencies_page.apply_cli_args(args)
        self.config_page.apply_cli_args(args)
        self.startup_page.apply_cli_args(args)

    def cli_arguments(self, unattended: bool = False) -> List[str]:
        args: List[str] = []
        args.extend(self.location_page.cli_arguments())
        args.extend(self.dependencies_page.cli_arguments())
        args.extend(self.config_page.cli_arguments())
        args.extend(self.startup_page.cli_arguments())
        if unattended:
            args.insert(0, "--unattended")
        return args

    def _apply_default_size(self) -> None:
        hint = self.sizeHint()
        width = hint.width() if hint.width() > 0 else 800
        height = hint.height() if hint.height() > 0 else 600
        self.resize(int(width * 1.5), int(height * 1.5) + 200)


@dataclass
class SetupHandlerResult:
    """Result of a dependency setup handler."""
    handled_specs: List[str]
    summary: str


def detect_cuda_version() -> Optional[str]:
    """Detect CUDA version using nvidia-smi.

    Returns
    -------
    str or None
        CUDA version string (e.g., "12.2") if detected, None otherwise.
    """
    try:
        result = subprocess.run(
            ["nvidia-smi"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode != 0:
            return None

        # Parse "CUDA Version: X.Y" from nvidia-smi output
        match = re.search(r"CUDA Version:\s*(\d+\.\d+)", result.stdout)
        if match:
            return match.group(1)
    except (FileNotFoundError, subprocess.TimeoutExpired, Exception):
        pass
    return None


def validate_pytorch_index_url(url: str) -> bool:
    """Check if a PyTorch index URL is valid by making a HEAD request.

    Parameters
    ----------
    url : str
        The index URL to validate.

    Returns
    -------
    bool
        True if the URL is accessible, False otherwise.
    """
    try:
        with urlopen(url, timeout=5) as response:
            return response.status == 200
    except (URLError, Exception):
        return False


def map_cuda_to_pytorch_version(cuda_version: str) -> Optional[str]:
    """Map CUDA version to PyTorch CUDA version identifier.

    Parameters
    ----------
    cuda_version : str
        CUDA version string (e.g., "12.4").

    Returns
    -------
    str or None
        PyTorch CUDA identifier (e.g., "cu124") or None if parse fails.
    """
    try:
        major, minor = cuda_version.split(".")[:2]
        return f"cu{major}{minor}"
    except (ValueError, IndexError):
        print(f"Unable to parse CUDA version: {cuda_version}")
        return None


def handle_torch_install(
    specs: List[str],
    logger: StructuredLogger,
    task_id: Optional[int],
    install_callback: Callable[[List[str], Optional[str]], None],
) -> SetupHandlerResult:
    """Handle PyTorch installation with CUDA-aware package selection.

    Parameters
    ----------
    specs : list of str
        List of package specs to install (should include torch/torchvision).
    logger : StructuredLogger
        Logger for recording installation messages.
    task_id : int, optional
        Task ID for logging.
    install_callback : callable
        Callback function to install packages: install_callback(specs, index_url).

    Returns
    -------
    SetupHandlerResult
        Result containing handled specs and summary message.
    """
    # Filter out torch and torchvision from specs
    torch_specs = []
    for spec in specs:
        normalized = normalize_spec_name(spec)
        if normalized in ("torch", "torchvision"):
            torch_specs.append(spec)

    if not torch_specs:
        return SetupHandlerResult(
            handled_specs=[],
            summary="",
        )

    logger.message("Detecting CUDA version for PyTorch installation...", task_id=task_id)
    cuda_version = detect_cuda_version()

    index_url = None
    if cuda_version:
        logger.message(f"Detected CUDA version: {cuda_version}", task_id=task_id)
        pytorch_cuda = map_cuda_to_pytorch_version(cuda_version)

        if pytorch_cuda:
            index_url = f"https://download.pytorch.org/whl/{pytorch_cuda}"
            logger.message(f"Validating PyTorch index URL: {index_url}", task_id=task_id)

            if validate_pytorch_index_url(index_url):
                logger.message(f"Using PyTorch with CUDA support ({pytorch_cuda})", task_id=task_id)
                summary = f"PyTorch installed with CUDA {pytorch_cuda} support"
                install_callback(torch_specs, index_url)
                return SetupHandlerResult(
                    handled_specs=torch_specs,
                    summary=summary,
                )
            else:
                logger.message(
                    f"PyTorch index URL not available for CUDA {cuda_version}, falling back to CPU-only",
                    task_id=task_id,
                )
        else:
            logger.message(
                f"CUDA {cuda_version} not supported by PyTorch, falling back to CPU-only",
                task_id=task_id,
            )
    else:
        logger.message("No CUDA detected, installing CPU-only PyTorch", task_id=task_id)

    # Fall back to CPU-only installation (default PyPI)
    summary = "PyTorch installed with CPU-only support"
    install_callback(torch_specs, None)
    return SetupHandlerResult(
        handled_specs=torch_specs,
        summary=summary,
    )


class InstallerExecutor:
    """Shared implementation that performs all installer side effects."""

    def __init__(self, state: InstallerState, logger: StructuredLogger,
                 cancel_event: Optional[threading.Event] = None,
                 cli_args: Optional[List[str]] = None) -> None:
        self.state = state
        self.logger = logger
        self.cancel_event = cancel_event
        self.cli_args = cli_args or []
        self._active_task_id: Optional[int] = None
        self._git_secrets: List[str] = [self.state.github_token] if self.state.github_token else []

    def _generate_config_summary_text(self) -> str:
        """Generate a plain text summary of configuration options."""
        lines = []
        lines.append("Configuration Summary:")
        lines.append("=" * 60)
        lines.append(f"Install directory: {self.state.install_path}")
        lines.append(f"Repository: {self.state.repo_url}")
        lines.append(f"Branch/tag: {self.state.branch}")

        # Optional dependencies
        optional_count = len(self.state.selected_optional)
        lines.append(f"Optional dependencies selected: {optional_count}")
        if self.state.selected_optional:
            lines.append(f"  Selected specs: {', '.join(sorted(self.state.selected_optional))}")

        # Editable clones
        if self.state.editable_selection:
            lines.append(f"Editable clones: {', '.join(sorted(self.state.editable_selection))}")
        else:
            lines.append("Editable clones: None")

        # Config source
        if self.state.config_mode == "clone":
            config_source = f"clone from {self.state.config_repo_url} ({self.state.config_repo_branch})"
        elif self.state.config_mode == "copy":
            config_source = f"copy from {self.state.config_copy_path}"
        else:
            config_source = "new (default)"
        lines.append(f"Config source: {config_source}")

        if self.state.config_file:
            lines.append(f"Config file: {self.state.config_file}")

        if self.state.startup_modules:
            lines.append(f"Startup modules: {', '.join(self.state.startup_modules)}")

        if self.state.create_desktop_shortcut and os.name == "nt":
            lines.append("Create desktop shortcut: Yes")

        return "\n".join(lines)

    def _write_log_header(self) -> None:
        """Write header information to the log file."""
        if self.logger._log_file_handle is None:
            return

        header_lines = []
        header_lines.append("=" * 80)
        header_lines.append("ACQ4 Installation Log")
        header_lines.append("=" * 80)
        header_lines.append(f"Date: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        header_lines.append("")

        # Configuration summary
        header_lines.append(self._generate_config_summary_text())
        header_lines.append("")

        # Reinstallation script (only include if cli_args are available)
        if self.cli_args:
            header_lines.append("=" * 60)
            header_lines.append("Reinstallation Script (Unattended Mode):")
            header_lines.append("=" * 60)
            header_lines.append("To repeat this installation in unattended mode, save and run")
            header_lines.append("the following script:")
            header_lines.append("")

            is_windows = os.name == "nt"
            script_content = build_unattended_script_content(self.cli_args, is_windows=is_windows)
            header_lines.append(script_content)
            header_lines.append("")

        header_lines.append("=" * 80)
        header_lines.append("")

        # Write to log file
        header_text = "\n".join(header_lines)
        try:
            self.logger._log_file_handle.write(header_text + "\n")
            self.logger._log_file_handle.flush()
        except Exception:
            pass  # Silent failure - don't let log file issues break the installation

    def run(self) -> None:
        # Write log header with configuration summary and reinstallation script
        self._write_log_header()

        base_dir = self.state.install_path
        clone_skip = normalized_clone_names(self.state.editable_selection)
        selected_optional_specs = resolve_selected_optional_specs(
            self.state.optional_dependencies,
            self.state.selected_optional,
            clone_skip,
        )
        conda_exe = find_conda_executable()
        env_dir = base_dir / CONDA_ENV_DIRNAME
        python_pkg = DEFAULT_PYTHON_VERSION
        tasks: List[tuple[str, Callable[[], None]]] = [
            ("Prepare install directory", lambda: self._prepare_install_dir(base_dir)),
            ("Clone ACQ4 repository", lambda: self._clone_acq4_repo(base_dir, self.state.repo_url, self.state.branch)),
            ("Create conda environment", lambda: self._create_conda_env(conda_exe, env_dir, python_pkg)),
            ("Install base conda packages", lambda: self._install_conda_packages(conda_exe, env_dir, DEFAULT_CONDA_PACKAGES, python_pkg)),
        ]
        if self.state.editable_selection:
            tasks.append(("Clone editable dependencies", lambda: self._handle_editable_dependencies(conda_exe, env_dir, base_dir)))
        tasks.extend([
            ("Install ACQ4 runtime dependencies", lambda: self._install_project_dependencies(conda_exe, env_dir, clone_skip)),
            ("Install ACQ4 package", lambda: self._install_acq4_package(conda_exe, env_dir, base_dir / ACQ4_SOURCE_DIRNAME)),
        ])
        if selected_optional_specs:
            tasks.append(("Install optional dependencies", lambda: self._install_optional_dependencies(conda_exe, env_dir, selected_optional_specs)))
        tasks.append(("Prepare configuration", lambda: self._prepare_config(base_dir)))
        if os.name == "nt" and self.state.create_desktop_shortcut:
            tasks.append(("Create desktop shortcut", lambda: self._create_shortcut_if_needed(base_dir, env_dir, conda_exe)))
        tasks.append(("Generate environment report", lambda: self._write_environment_report(base_dir, env_dir, conda_exe)))
        tasks.append(("Installation Summary", lambda: self._log_installation_summary(base_dir, env_dir)))
        self.logger.set_task_total(len(tasks))
        for title, fn in tasks:
            self._run_task(title, fn)

    def _run_task(self, title: str, func: Callable[[], None]) -> None:
        self._ensure_not_cancelled()
        task_id = self.logger.start_task(title)
        previous = self._active_task_id
        self._active_task_id = task_id
        try:
            func()
        except Exception:  # noqa: BLE001
            self.logger.finish_task(task_id, success=False)
            raise
        else:
            self.logger.finish_task(task_id, success=True)
        finally:
            self._active_task_id = previous

    def _ensure_not_cancelled(self) -> None:
        if self.cancel_event and self.cancel_event.is_set():
            raise InstallerCancelled("Installation cancelled")

    def _prepare_install_dir(self, base_dir: Path) -> None:
        self.logger.message(f"Preparing install directory at {base_dir}", task_id=self._active_task_id)
        ensure_directory_empty(base_dir)
        # Move log file from temp location to install directory
        final_log_path = base_dir / "install-log.txt"
        self.logger.move_log_file(final_log_path)

    def _clone_acq4_repo(self, base_dir: Path, repo_url: str, branch: str) -> None:
        dest = base_dir / ACQ4_SOURCE_DIRNAME
        self.logger.message(f"Cloning {repo_url} ({branch}) to {dest}", task_id=self._active_task_id)
        remote = github_url_with_token(repo_url, self.state.github_token)
        cmd = ["git", "clone", "--branch", branch, "--single-branch", remote, str(dest)]
        run_git_command(
            cmd,
            self.logger,
            task_id=self._active_task_id,
            cancel_event=self.cancel_event,
            mask_values=self._git_mask_values(),
        )

    def _create_conda_env(self, conda_exe: str, env_dir: Path, python_pkg: str) -> None:
        if env_dir.exists():
            raise InstallerError(f"Conda environment already exists at {env_dir}")
        self.logger.message("Creating base conda environment...", task_id=self._active_task_id)
        cmd = build_conda_create_cmd(conda_exe, env_dir, python_pkg)
        run_command(cmd, self.logger, env=conda_subprocess_env(), task_id=self._active_task_id, cancel_event=self.cancel_event)

    def _install_conda_packages(self, conda_exe: str, env_dir: Path, packages: List[str], python_pkg: str) -> None:
        remaining = [pkg for pkg in packages if pkg not in ("pip", python_pkg)]
        if not remaining:
            self.logger.message("No additional conda packages requested", task_id=self._active_task_id)
            return
        self.logger.message("Installing required conda packages...", task_id=self._active_task_id)
        cmd = build_conda_install_cmd(conda_exe, env_dir, remaining)
        run_command(cmd, self.logger, env=conda_subprocess_env(), task_id=self._active_task_id, cancel_event=self.cancel_event)

    def _install_project_dependencies(self, conda_exe: str, env_dir: Path,
                                      skip_names: Iterable[str]) -> None:
        # Use core dependencies from state (already validated at startup)
        deps = self.state.core_dependencies
        skip_set = {name.lower() for name in skip_names}
        install_specs: List[str] = []
        for spec in deps:
            norm = normalize_spec_name(spec)
            if norm in skip_set:
                self.logger.message(f"Skipping dependency {spec} (editable clone selected)", task_id=self._active_task_id)
                continue
            install_specs.append(spec)
        if not install_specs:
            self.logger.message("No runtime dependencies to install", task_id=self._active_task_id)
            return
        self.logger.message("Installing ACQ4 runtime dependencies...", task_id=self._active_task_id)
        env = self._pip_env()
        cmd = [
            "python",
            "-u",
            "-m",
            "pip",
            "install",
            "--index-url=https://pypi.org/simple/",
            *install_specs,
        ]
        run_command(
            cmd,
            self.logger,
            env=env,
            task_id=self._active_task_id,
            cancel_event=self.cancel_event,
            conda_env=env_dir,
            conda_exe=conda_exe,
        )

    def _install_acq4_package(self, conda_exe: str, env_dir: Path, source_dir: Path) -> None:
        self.logger.message("Installing ACQ4 package in editable mode...", task_id=self._active_task_id)
        cmd = [
            "python",
            "-u",
            "-m",
            "pip",
            "install",
            "--index-url=https://pypi.org/simple/",
            "--no-deps",
            "-e",
            str(source_dir),
        ]
        env = self._pip_env()
        run_command(
            cmd,
            self.logger,
            env=env,
            task_id=self._active_task_id,
            cancel_event=self.cancel_event,
            conda_env=env_dir,
            conda_exe=conda_exe,
        )

    def _pip_install_specs(self, specs: List[str], conda_exe: str, env_dir: Path,
                           index_url: Optional[str] = None) -> None:
        """Install a list of package specs via pip.

        Parameters
        ----------
        specs : list of str
            Package specifications to install.
        conda_exe : str
            Path to conda executable.
        env_dir : Path
            Path to conda environment.
        index_url : str, optional
            PyPI index URL to use. Defaults to https://pypi.org/simple/
        """
        if not specs:
            return

        cmd = [
            "python",
            "-u",
            "-m",
            "pip",
            "install",
        ]
        if index_url:
            cmd.append(f"--index-url={index_url}")
        else:
            cmd.append("--index-url=https://pypi.org/simple/")
        cmd.extend(specs)

        env = self._pip_env()
        run_command(
            cmd,
            self.logger,
            env=env,
            task_id=self._active_task_id,
            cancel_event=self.cancel_event,
            conda_env=env_dir,
            conda_exe=conda_exe,
        )

    def _install_optional_dependencies(self, conda_exe: str, env_dir: Path, specs: List[str]) -> None:
        if not specs:
            self.logger.message("No optional dependencies selected", task_id=self._active_task_id)
            return

        # Group specs by handler
        handlers_map: Dict[str, List[str]] = {}
        no_handler_specs: List[str] = []

        for spec in specs:
            pkg_meta = _package_meta(spec)
            handler_name = pkg_meta.get("setup_handler")
            if handler_name:
                if handler_name not in handlers_map:
                    handlers_map[handler_name] = []
                handlers_map[handler_name].append(spec)
            else:
                no_handler_specs.append(spec)

        # Process each handler
        for handler_name, handler_specs in handlers_map.items():
            handler_fn = globals().get(handler_name)
            if not handler_fn:
                raise InstallerError(f"Setup handler '{handler_name}' not found")

            # Create install callback for this handler
            def install_callback(specs_to_install: List[str], index_url: Optional[str]) -> None:
                self._pip_install_specs(specs_to_install, conda_exe, env_dir, index_url)

            # Call handler - it will install via callback
            result = handler_fn(handler_specs, self.logger, self._active_task_id, install_callback)

            # Store summary
            if result.summary:
                self.state.install_notes.append(result.summary)

        # Install specs without handlers
        if no_handler_specs:
            self.logger.message("Installing optional dependencies via pip...", task_id=self._active_task_id)
            self._pip_install_specs(no_handler_specs, conda_exe, env_dir)

    def _handle_editable_dependencies(self, conda_exe: str, env_dir: Path, base_dir: Path) -> None:
        if not self.state.editable_selection:
            self.logger.message("No editable dependencies selected", task_id=self._active_task_id)
            return
        dep_dir = base_dir / DEPENDENCIES_DIRNAME
        dep_dir.mkdir(parents=True, exist_ok=True)

        for spec in self.state.editable_selection:
            meta = PACKAGE_METADATA.get(spec, {})
            repo_url = meta.get("git_url")
            if not repo_url:
                self.logger.message(f"Skipping clone for {spec}: repo URL not configured.", task_id=self._active_task_id)
                continue
            display_name = meta.get("display_name", spec)
            # Use normalized spec name for directory
            target = dep_dir / normalize_spec_name(spec)
            self.logger.message(f"Cloning {display_name} to {target}", task_id=self._active_task_id)
            remote = github_url_with_token(repo_url, self.state.github_token)
            cmd = ["git", "clone", remote, str(target)]
            run_git_command(
                cmd,
                self.logger,
                task_id=self._active_task_id,
                cancel_event=self.cancel_event,
                mask_values=self._git_mask_values(),
            )
            self.logger.message(f"Installing {display_name} in editable mode", task_id=self._active_task_id)
            cmd = [
                "python",
                "-u",
                "-m",
                "pip",
                "install",
                "--index-url=https://pypi.org/simple/",
                "-e",
                str(target),
            ]
            env = self._pip_env()
            run_command(
                cmd,
                self.logger,
                env=env,
                task_id=self._active_task_id,
                cancel_event=self.cancel_event,
                conda_env=env_dir,
                conda_exe=conda_exe,
            )

    def _prepare_config(self, base_dir: Path) -> None:
        config_dir = base_dir / CONFIG_DIRNAME
        if config_dir.exists():
            raise InstallerError(f"Config directory already exists at {config_dir}")
        if self.state.config_mode == "clone" and self.state.config_repo_url:
            if not self.state.config_repo_branch:
                raise InstallerError("Config repository branch must be specified when cloning.")
            self.logger.message(
                f"Cloning configuration from {self.state.config_repo_url} ({self.state.config_repo_branch})",
                task_id=self._active_task_id
            )
            repo_with_token = github_url_with_token(self.state.config_repo_url, self.state.github_token)
            run_git_command(
                ["git", "clone", "--branch", self.state.config_repo_branch, repo_with_token, str(config_dir)],
                self.logger,
                task_id=self._active_task_id,
                cancel_event=self.cancel_event,
                mask_values=self._git_mask_values(),
            )
        elif self.state.config_mode == "copy" and self.state.config_copy_path:
            source = self.state.config_copy_path
            if not source.exists() or not source.is_dir():
                raise InstallerError(f"Config path {source} does not exist or is not a directory.")
            self.logger.message(f"Copying configuration from {source} to {config_dir}", task_id=self._active_task_id)
            shutil.copytree(source, config_dir)
            self.logger.message(f"Configuration copied successfully", task_id=self._active_task_id)
        else:
            self.logger.message(f"Copying default configuration to {config_dir}", task_id=self._active_task_id)
            source = base_dir / ACQ4_SOURCE_DIRNAME / "config" / "example"
            shutil.copytree(source, config_dir)
            self.logger.message(f"Default configuration copied successfully", task_id=self._active_task_id)

    def _write_environment_report(self, base_dir: Path, env_dir: Path, conda_exe: str) -> None:
        """Write final environment report to the log file with package versions and git commits."""
        if self.logger._log_file_handle is None:
            return

        self.logger.message("Generating environment report...", task_id=self._active_task_id)

        report_lines = []
        report_lines.append("")
        report_lines.append("=" * 80)
        report_lines.append("ENVIRONMENT REPORT")
        report_lines.append("=" * 80)
        report_lines.append(f"Generated: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        report_lines.append("")

        # Get installed packages
        report_lines.append("-" * 80)
        report_lines.append("INSTALLED PACKAGES")
        report_lines.append("-" * 80)
        result = subprocess.run(
            [conda_exe, "list", "-p", str(env_dir)],
            capture_output=True,
            text=True,
        )
        report_lines.append(result.stdout if result.returncode == 0 else f"Error: {result.stderr}")
        report_lines.append("")

        # Get git commit hashes for cloned repositories
        report_lines.append("-" * 80)
        report_lines.append("GIT REPOSITORY COMMITS")
        report_lines.append("-" * 80)

        def get_git_info(repo_path: Path, name: str) -> None:
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=repo_path,
                capture_output=True,
                text=True,
            )
            if result.returncode == 0:
                commit_hash = result.stdout.strip()
                report_lines.append(f"{name}: {commit_hash}")
                report_lines.append(f"  Location: {repo_path}")
            else:
                report_lines.append(f"{name}: Could not get commit hash")

        # ACQ4 repository
        get_git_info(base_dir / ACQ4_SOURCE_DIRNAME, "ACQ4")

        # Editable dependencies
        if self.state.editable_selection:
            dep_dir = base_dir / DEPENDENCIES_DIRNAME
            for dep_key in sorted(self.state.editable_selection):
                dep_path = dep_dir / dep_key
                if dep_path.exists():
                    get_git_info(dep_path, dep_key)

        # Config repository (if cloned)
        if self.state.config_mode == "clone":
            config_dir = base_dir / CONFIG_DIRNAME
            if config_dir.exists():
                get_git_info(config_dir, "Config")

        report_lines.append("")
        report_lines.append("=" * 80)
        report_lines.append("")

        # Write to log file
        report_text = "\n".join(report_lines)
        self.logger._log_file_handle.write(report_text)
        self.logger._log_file_handle.flush()

    def _log_installation_summary(self, base_dir: Path, env_dir: Path) -> None:
        """Log the installation summary as regular messages."""
        config_dir = base_dir / CONFIG_DIRNAME

        # Installation paths
        self.logger.message(f"<b>Installation directory:</b> <code>{base_dir}</code>", task_id=self._active_task_id)
        self.logger.message(f"<b>ACQ4 source:</b> <code>{base_dir / ACQ4_SOURCE_DIRNAME}</code>", task_id=self._active_task_id)
        self.logger.message(f"<b>Conda environment:</b> <code>{env_dir}</code>", task_id=self._active_task_id)

        # Configuration
        if self.state.config_mode == "clone":
            config_source = f"Cloned from {self.state.config_repo_url} ({self.state.config_repo_branch})"
        elif self.state.config_mode == "copy":
            config_source = f"Copied from {self.state.config_copy_path}"
        else:
            config_source = "Default configuration"

        self.logger.message(
            f"<b>Configuration:</b> <code>{config_dir}</code><br>"
            f"<b>Source:</b> {config_source}",
            task_id=self._active_task_id
        )

        # Editable dependencies
        if self.state.editable_selection:
            dep_dir = base_dir / DEPENDENCIES_DIRNAME
            dep_list = ", ".join(self.state.editable_selection)
            self.logger.message(
                f"<b>Editable dependencies:</b> <code>{dep_dir}</code><br>"
                f"<b>Packages:</b> {dep_list}",
                task_id=self._active_task_id
            )

        # Startup script (Windows only)
        if os.name == "nt":
            startup_script = base_dir / "start_acq4.bat"
            self.logger.message(
                f"<b>Startup script:</b> <code>{startup_script}</code>",
                task_id=self._active_task_id
            )

        # Installation notes (e.g., PyTorch CUDA version)
        if self.state.install_notes:
            notes_html = "<br>".join(self.state.install_notes)
            self.logger.message(
                f"<b>Installation notes:</b><br>{notes_html}",
                task_id=self._active_task_id
            )

        # How to start ACQ4
        self.logger.message("<b>How to start ACQ4:</b>", task_id=self._active_task_id)
        if os.name == "nt":
            if self.state.create_desktop_shortcut:
                shortcut_name = f"ACQ4 ({base_dir.name})"
                self.logger.message(
                    f"A desktop shortcut named <b>\"{shortcut_name}\"</b> has been created. "
                    f"Double-click it to launch ACQ4.",
                    task_id=self._active_task_id
                )
            else:
                startup_script = base_dir / "start_acq4.bat"
                self.logger.message(
                    f"Run the startup script: <code>{startup_script}</code>",
                    task_id=self._active_task_id
                )
        else:
            # Non-Windows platforms need manual activation
            if self.state.config_file is None:
                raise InstallerError("Config file is required but was not set")
            config_path = base_dir / CONFIG_DIRNAME / self.state.config_file
            acq4_path = base_dir / ACQ4_SOURCE_DIRNAME
            self.logger.message(
                "Activate the conda environment and run ACQ4:"
                f"<pre>conda activate {env_dir}\n"
                f"python -m acq4 -c {config_path}</pre>",
                task_id=self._active_task_id
            )
            self.logger.message(
                f"Or run directly from the source directory:"
                f"<pre>conda activate {env_dir}\n"
                f"cd {acq4_path}\n"
                f"python -m acq4 -c {config_path}</pre>",
                task_id=self._active_task_id
            )

        # Post-install documentation for packages
        packages_with_docs: List[Tuple[str, str]] = []
        for spec in self.state.selected_optional:
            pkg_meta = PACKAGE_METADATA.get(spec, {})
            post_install_doc = pkg_meta.get("post_install_doc")
            if post_install_doc:
                display_name = pkg_meta.get("display_name", spec)
                packages_with_docs.append((display_name, post_install_doc))

        if packages_with_docs:
            self.logger.message("<b>Next Steps:</b>", task_id=self._active_task_id)
            self.logger.message(
                "The following packages require additional 3rd-party software to be installed:",
                task_id=self._active_task_id
            )
            for pkg_name, url in packages_with_docs:
                self.logger.message(
                    f"<b>{pkg_name}:</b> <a href=\"{url}\">{url}</a>",
                    task_id=self._active_task_id
                )

    def _create_shortcut_if_needed(self, base_dir: Path, env_dir: Path, conda_exe: str) -> None:
        if os.name != "nt":
            self.logger.message("Skipping shortcut creation on non-Windows platforms", task_id=self._active_task_id)
            return
        python_exe = env_dir / "python.exe"
        if not python_exe.exists():
            self.logger.message("python.exe not found in the environment; skipping shortcut creation",
                                task_id=self._active_task_id)
            return

        config_file_path = base_dir / CONFIG_DIRNAME / self.state.config_file

        self.logger.message("Creating start_acq4.bat launcher script", task_id=self._active_task_id)
        try:
            bat_path = create_start_bat(
                base_dir, conda_exe, env_dir, config_file_path,
                startup_modules=self.state.startup_modules,
                exit_on_error=self.state.exit_on_error
            )
        except Exception as e:
            self.logger.message(f"Failed to create bat file: {e}", task_id=self._active_task_id)
            return

        self.logger.message("Creating Windows desktop shortcut", task_id=self._active_task_id)
        try:
            create_desktop_shortcut_windows(bat_path, base_dir, env_dir)
            self.logger.message("Desktop shortcut created successfully", task_id=self._active_task_id)
        except Exception as e:
            self.logger.message(f"Failed to create desktop shortcut: {e}", task_id=self._active_task_id)
            return

    def _pip_env(self) -> Dict[str, str]:
        env = conda_subprocess_env()
        env.setdefault("PYTHONUNBUFFERED", "1")
        return env

    def _git_mask_values(self) -> List[str]:
        return self._git_secrets


class _StreamPump:
    def __init__(self, stream: Optional[IO[str]], name: str,
                 output_queue: "queue.Queue[Tuple[str, Optional[str]]]") -> None:
        self.stream = stream
        self.name = name
        self.queue = output_queue
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        if self.stream is None:
            self.queue.put((self.name, None))
            return
        try:
            for line in self.stream:
                self.queue.put((self.name, line.rstrip("\n")))
        finally:
            self.queue.put((self.name, None))

    def join(self) -> None:
        self.thread.join()


class InstallerWorker(QtCore.QObject):
    log_event = QtCore.pyqtSignal(object)
    finished = QtCore.pyqtSignal(bool, str)

    def __init__(self, state: InstallerState, cli_args: Optional[List[str]] = None) -> None:
        super().__init__()
        self.state = state
        self.cli_args = cli_args
        self._cancel_event = threading.Event()

    def _queue_event(self, event: InstallerLogEvent) -> None:
        QtCore.QMetaObject.invokeMethod(
            self,
            "_emit_event",
            QtCore.Qt.ConnectionType.QueuedConnection,
            QtCore.Q_ARG(object, event)
        )

    @QtCore.pyqtSlot(object)
    def _emit_event(self, event: InstallerLogEvent) -> None:
        self.log_event.emit(event)

    def run(self) -> None:  # pragma: no cover - run in thread
        try:
            self._run_internal()
        except InstallerCancelled:
            QtCore.QMetaObject.invokeMethod(
                self,
                "_emit_finished",
                QtCore.Qt.ConnectionType.QueuedConnection,
                QtCore.Q_ARG(bool, False),
                QtCore.Q_ARG(str, "Installation cancelled"),
            )
        except Exception as exc:  # noqa: BLE001
            # Print full traceback to stderr for debugging
            import traceback
            print("\n=== INSTALLER ERROR ===", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            print("======================\n", file=sys.stderr)

            QtCore.QMetaObject.invokeMethod(
                self,
                "_emit_finished",
                QtCore.Qt.ConnectionType.QueuedConnection,
                QtCore.Q_ARG(bool, False),
                QtCore.Q_ARG(str, str(exc))
            )
        else:
            QtCore.QMetaObject.invokeMethod(
                self,
                "_emit_finished",
                QtCore.Qt.ConnectionType.QueuedConnection,
                QtCore.Q_ARG(bool, True),
                QtCore.Q_ARG(str, "Installation complete")
            )

    @QtCore.pyqtSlot(bool, str)
    def _emit_finished(self, success: bool, detail: str) -> None:
        self.finished.emit(success, detail)

    def _run_internal(self) -> None:
        # Use temp file initially - will be moved to install dir after it's created
        import tempfile
        temp_log = Path(tempfile.gettempdir()) / f"acq4-install-{os.getpid()}.log"
        logger = StructuredLogger(text_fn=None, event_handler=self._queue_event, log_file=temp_log)
        executor = InstallerExecutor(self.state, logger, cancel_event=self._cancel_event, cli_args=self.cli_args)
        try:
            executor.run()
        finally:
            logger.close()
            # Clean up temp file if it still exists (log should have been moved to install dir)
            if temp_log.exists():
                try:
                    temp_log.unlink()
                except Exception:
                    pass

    def request_cancel(self) -> None:
        self._cancel_event.set()


def build_cli_parser() -> argparse.ArgumentParser:
    """Construct the CLI parser shared between GUI and unattended modes.

    Returns
    -------
    argparse.ArgumentParser
        Configured parser with all supported command-line switches.
    """
    parser = argparse.ArgumentParser(
        description="ACQ4 interactive installer",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    register_location_cli_arguments(parser)
    register_dependency_cli_arguments(parser)
    register_config_cli_arguments(parser)
    register_startup_cli_arguments(parser)
    parser.add_argument(
        "--unattended",
        action="store_true",
        help="Run installer without showing the GUI (requires all options via CLI).",
    )
    parser.add_argument(
        "--test",
        dest="test_flags",
        help="Internal testing flag: comma-separated list of behaviors to simulate (e.g., no-git).",
    )
    return parser


def state_from_cli_args(args: argparse.Namespace) -> InstallerState:
    """Build an InstallerState instance from parsed CLI arguments.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed CLI namespace.

    Returns
    -------
    InstallerState
        Fully-populated installer state ready for execution.
    """
    install_path_value = args.install_path or str((Path.home() / DEFAULT_INSTALL_DIR_NAME))
    install_path = Path(str(install_path_value)).expanduser().resolve()
    branch_value = (args.branch or DEFAULT_BRANCH).strip() or DEFAULT_BRANCH
    repo_value = (args.repo_url or ACQ4_REPO_URL).strip() or ACQ4_REPO_URL
    github_token = (args.github_token or "").strip() or None

    # Load dependency metadata
    dep_metadata = DependencyMetadata(repo_value, branch_value)

    selected_optional = resolve_optional_selection_from_args(args, dep_metadata)
    editable_selection = resolve_editable_selection_from_args(args, dep_metadata)
    # Parse config arguments
    config_repo = args.config_repo
    config_repo_branch = args.config_branch
    config_path_value = args.config_path
    config_copy_path = Path(str(config_path_value)).expanduser().resolve() if config_path_value else None
    config_file = args.config_file

    # Sanity check: can't specify both clone and copy options
    if config_repo and config_copy_path:
        raise InstallerError("Cannot specify both --config-repo and --config-path. Choose one configuration source.")

    # Infer mode and validate
    if config_repo:
        config_mode = "clone"
        if not config_repo_branch:
            raise InstallerError("--config-branch is required when using --config-repo.")
    elif config_copy_path:
        config_mode = "copy"
        if not config_copy_path.exists() or not config_copy_path.is_dir():
            raise InstallerError(f"Config path {config_copy_path} does not exist or is not a directory.")
    else:
        config_mode = "new"
        # For "new" mode, default to default.cfg since that's what's in the example config
        if not config_file:
            config_file = "default.cfg"

    # Sanity check: --config-branch only makes sense with --config-repo
    if config_repo_branch and not config_repo:
        raise InstallerError("--config-branch requires --config-repo.")

    # Parse startup parameters
    startup_modules = []
    if args.startup_modules:
        startup_modules = [m.strip() for m in args.startup_modules.split(",") if m.strip()]

    exit_on_error = True
    if args.exit_on_error is not None:
        exit_on_error = args.exit_on_error == "true"

    create_shortcut = True
    if args.create_shortcut is not None:
        create_shortcut = args.create_shortcut == "true"

    # Collect all optional dependencies and core dependencies
    all_optional_deps = []
    for group_key in dep_metadata.all_groups():
        all_optional_deps.extend(dep_metadata.group_packages(group_key))
    core_deps = dep_metadata.core_dependencies()

    return InstallerState(
        install_path=install_path,
        branch=branch_value,
        repo_url=repo_value,
        github_token=github_token,
        core_dependencies=core_deps,
        optional_dependencies=all_optional_deps,
        selected_optional=selected_optional,
        editable_selection=editable_selection,
        config_mode=config_mode,
        config_repo_url=config_repo,
        config_repo_branch=config_repo_branch,
        config_copy_path=config_copy_path,
        config_file=config_file,
        startup_modules=startup_modules,
        exit_on_error=exit_on_error,
        create_desktop_shortcut=create_shortcut,
    )


def run_unattended_install(state: InstallerState, cli_args: Optional[List[str]] = None) -> None:
    """Run the installer in unattended mode using stdout logging.

    Parameters
    ----------
    state : InstallerState
        Fully-resolved configuration describing what to install.
    cli_args : List[str], optional
        CLI arguments that can reproduce this installation.
    """
    def log_text(message: str) -> None:
        print(message, flush=True)

    # Use temp file initially - will be moved to install dir after it's created
    import tempfile
    temp_log = Path(tempfile.gettempdir()) / f"acq4-install-{os.getpid()}.log"
    logger = StructuredLogger(text_fn=log_text, log_file=temp_log)
    executor = InstallerExecutor(state, logger, cli_args=cli_args)
    try:
        executor.run()
    except Exception as exc:  # noqa: BLE001
        logger.close()
        # Clean up temp file if it still exists
        if temp_log.exists():
            try:
                temp_log.unlink()
            except Exception:
                pass
        print(f"Installation failed: {exc}", file=sys.stderr)
        sys.exit(EXIT_INSTALL_INCOMPLETE)
    else:
        logger.close()
        # Clean up temp file if it still exists (log should have been moved to install dir)
        if temp_log.exists():
            try:
                temp_log.unlink()
            except Exception:
                pass
        print("Installation complete", flush=True)

        # Display post-install documentation
        packages_with_docs: List[Tuple[str, str]] = []
        for spec in state.selected_optional:
            pkg_meta = PACKAGE_METADATA.get(spec, {})
            post_install_doc = pkg_meta.get("post_install_doc")
            if post_install_doc:
                display_name = pkg_meta.get("display_name", spec)
                # Strip HTML tags for plain text output
                plain_doc = re.sub(r'<a href=[\'"]([^\'"]+)[\'"]>([^<]+)</a>', r'\2 (\1)', post_install_doc)
                plain_doc = re.sub(r'<[^>]+>', '', plain_doc)
                packages_with_docs.append((display_name, plain_doc))

        if packages_with_docs:
            print("\nThe following packages require additional 3rd-party software to be installed:")
            for name, doc in packages_with_docs:
                print(f"  - {name}: {doc}")

        # Display installation notes
        if state.install_notes:
            print("\nInstallation notes:")
            for note in state.install_notes:
                print(f"  - {note}")


def normalized_clone_names(selection: Iterable[str]) -> set[str]:
    """Return a lowercase set of dependency identifiers chosen for cloning."""
    return {item.strip().lower() for item in selection}


def resolve_selected_optional_specs(all_specs: Iterable[str], selected_specs: Iterable[str],
                                    skip_names: Iterable[str]) -> List[str]:
    """Filter selected optional specs to drop ones handled via editable clones."""
    selected_set = set(selected_specs)
    skip = {name.lower() for name in skip_names}
    result: List[str] = []
    for spec in all_specs:
        if spec in selected_set:
            normalized = normalize_spec_name(spec)
            if normalized not in skip:
                result.append(spec)
    return result


def collect_state(wizard: InstallWizard) -> InstallerState:
    """Capture the installer wizard selections into a serializable state."""
    config_mode = wizard.config_mode()
    config_file = wizard.config_file()
    # For "new" mode, default to default.cfg since that's what's in the example config
    if config_mode == "new" and not config_file:
        config_file = "default.cfg"

    # Collect all optional dependencies and core dependencies from dep_metadata
    dep_metadata = wizard.dependencies_page.dep_metadata
    all_optional_deps = []
    core_deps = []
    if dep_metadata:
        for group_key in dep_metadata.all_groups():
            all_optional_deps.extend(dep_metadata.group_packages(group_key))
        core_deps = dep_metadata.core_dependencies()

    return InstallerState(
        install_path=wizard.install_path(),
        branch=wizard.branch(),
        repo_url=wizard.repo_url(),
        github_token=wizard.github_token(),
        core_dependencies=core_deps,
        optional_dependencies=all_optional_deps,
        selected_optional=wizard.selected_optional_specs(),
        editable_selection=wizard.selected_editable_keys(),
        config_mode=config_mode,
        config_repo_url=wizard.config_repo(),
        config_repo_branch=wizard.config_repo_branch(),
        config_copy_path=wizard.config_copy_path(),
        config_file=config_file,
        startup_modules=wizard.startup_page.startup_modules(),
        exit_on_error=wizard.startup_page.exit_on_error(),
        create_desktop_shortcut=wizard.startup_page.create_shortcut_checkbox.isChecked(),
    )


def parse_test_flags(raw_flags: Optional[str]) -> set[str]:
    return {flag.strip().lower() for flag in (raw_flags or "").split(",") if flag.strip()}


def main() -> None:
    """Entry point for the ACQ4 installer."""
    parser = build_cli_parser()
    args = parser.parse_args()
    test_flags = parse_test_flags(args.test_flags)
    if args.unattended:
        try:
            state = state_from_cli_args(args)
        except InstallerError as exc:
            print(f"Invalid unattended configuration: {exc}", file=sys.stderr)
            sys.exit(EXIT_INSTALL_INCOMPLETE)
        run_unattended_install(state, cli_args=sys.argv[1:])
        return
    app = QtWidgets.QApplication(sys.argv)
    wizard = InstallWizard(args, test_flags)

    if sys.flags.interactive == 0:
        wizard.exec()
        sys.exit(EXIT_INSTALL_COMPLETE if wizard.installation_succeeded() else EXIT_INSTALL_INCOMPLETE)
    

if __name__ == "__main__":
    main()
