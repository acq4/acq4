"""Tests conda selection and environment isolation in the Linux installer bootstrap script."""
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "tools" / "installer" / "install_linux.sh"


def _fake_conda(path: Path, version: str) -> None:
    path.parent.mkdir(parents=True)
    path.write_text(f"#!/bin/sh\necho conda {version}\n")
    path.chmod(0o755)


def _run(home: Path, snippet: str, extra_env=None) -> subprocess.CompletedProcess:
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", "-c", f'source "{SCRIPT}"; {snippet}'],
        env=env, capture_output=True, text=True,
    )


def test_find_conda_skips_too_old_conda(tmp_path):
    _fake_conda(tmp_path / "miniconda3" / "bin" / "conda", "4.10.0")
    result = _run(tmp_path, "find_conda")
    assert result.returncode == 1
    assert result.stdout == ""
    assert "older than the required" in result.stderr


def test_find_conda_uses_dedicated_miniconda_next_to_old_conda(tmp_path):
    _fake_conda(tmp_path / "miniconda3" / "bin" / "conda", "4.10.0")
    dedicated = tmp_path / "acq4-miniconda3" / "bin" / "conda"
    _fake_conda(dedicated, "24.11.3")
    result = _run(tmp_path, "find_conda")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(dedicated)


def test_miniconda_prefix_is_not_the_default_miniconda_folder(tmp_path):
    result = _run(tmp_path, 'echo "${MINICONDA_PREFIX}"')
    assert result.stdout.strip() == str(tmp_path / "acq4-miniconda3")


def _logging_conda(path: Path) -> None:
    """A conda stand-in that records its arguments and makes a real-looking prefix on create."""
    path.parent.mkdir(parents=True)
    path.write_text(
        "#!/bin/sh\n"
        'echo "$*" >> "$CONDA_LOG"\n'
        'if [ "$1" = create ]; then\n'
        '  while [ $# -gt 0 ]; do\n'
        '    if [ "$1" = -p ]; then mkdir -p "$2/conda-meta" && touch "$2/conda-meta/history"; fi\n'
        "    shift\n"
        "  done\n"
        "fi\n"
    )
    path.chmod(0o755)


def _ensure_env(tmp_path: Path):
    conda = tmp_path / "fake" / "conda"
    if not conda.exists():
        _logging_conda(conda)
    log = tmp_path / "conda.log"
    result = _run(tmp_path, f'ensure_installer_env "{conda}"', {"CONDA_LOG": str(log)})
    return result, log.read_text().splitlines() if log.exists() else []


def test_installer_env_lives_in_owned_prefix_not_shared_envs_dir(tmp_path):
    result = _run(tmp_path, 'echo "${INSTALLER_ENV_PREFIX}"')
    assert result.stdout.strip() == str(tmp_path / ".cache" / "acq4-installer-env")


def test_ensure_env_replaces_leftover_prefix_that_is_not_an_env(tmp_path):
    prefix = tmp_path / ".cache" / "acq4-installer-env"
    prefix.mkdir(parents=True)
    (prefix / "stale-file").write_text("left by a failed run")
    result, calls = _ensure_env(tmp_path)
    assert result.returncode == 0, result.stderr
    assert not (prefix / "stale-file").exists()
    create = next(c for c in calls if c.startswith("create"))
    assert f"-p {prefix}" in create
    assert all(" -n " not in f" {c} " for c in calls)


def test_ensure_env_reuses_existing_env(tmp_path):
    _ensure_env(tmp_path)
    (tmp_path / "conda.log").unlink()
    result, calls = _ensure_env(tmp_path)
    assert result.returncode == 0, result.stderr
    assert not any(c.startswith("create") for c in calls)
    assert any(c.startswith("run -p") for c in calls)


def test_sourcing_isolates_python_environment(tmp_path):
    result = _run(
        tmp_path,
        'echo "${PYTHONHOME-unset} ${PYTHONPATH-unset} ${PIP_REQUIRE_VIRTUALENV-unset} '
        '${PYTHONNOUSERSITE} ${PYTHONUTF8} ${CONDA_CHANNEL_ARGS[*]}"',
        {"PYTHONHOME": "/other", "PYTHONPATH": "/other/site", "PIP_REQUIRE_VIRTUALENV": "1"},
    )
    assert result.stdout.split() == [
        "unset", "unset", "unset", "1", "1",
        "--override-channels", "-c", "https://conda.anaconda.org/conda-forge",
    ]
