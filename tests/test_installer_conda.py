"""Tests that the installer's conda commands ignore user conda config and foreign Python settings."""
import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("PyQt6")

_spec = importlib.util.spec_from_file_location(
    "acq4_installer", Path(__file__).parents[1] / "tools" / "installer" / "installer.py"
)
installer = importlib.util.module_from_spec(_spec)
sys.modules["acq4_installer"] = installer
_spec.loader.exec_module(installer)


def test_create_cmd_overrides_user_channels():
    cmd = installer.build_conda_create_cmd("conda", Path("/env"), "python=3.12")
    assert cmd[:3] == ["conda", "create", "-y"]
    assert "--override-channels" in cmd
    assert cmd[cmd.index("-c") + 1] == "https://conda.anaconda.org/conda-forge"
    assert cmd[cmd.index("-p") + 1] == str(Path("/env"))
    assert cmd[-2:] == ["python=3.12", "pip"]


def test_install_cmd_overrides_user_channels():
    cmd = installer.build_conda_install_cmd("conda", Path("/env"), ["git"])
    assert "--override-channels" in cmd
    assert cmd[cmd.index("-c") + 1] == "https://conda.anaconda.org/conda-forge"
    assert cmd[-1] == "git"


def test_subprocess_env_drops_foreign_python_settings(monkeypatch):
    monkeypatch.setenv("PYTHONHOME", "C:\\other\\conda")
    monkeypatch.setenv("PYTHONPATH", "C:\\other\\site")
    env = installer.conda_subprocess_env()
    assert "PYTHONHOME" not in env
    assert "PYTHONPATH" not in env
    assert env["PYTHONNOUSERSITE"] == "1"
    assert env["PYTHONUTF8"] == "1"
