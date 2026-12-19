from pathlib import Path
from unittest.mock import patch

import pytest

from agent_tools.lib import runtime_python


def _bare_python(monkeypatch, tmp_path):
    monkeypatch.setattr("sys.prefix", "/system")
    monkeypatch.setattr("sys.base_prefix", "/system")
    monkeypatch.setattr("sys.executable", "/system/python")
    monkeypatch.setattr("sys.argv", ["tool", "--task", "sample"])
    monkeypatch.delenv(runtime_python._RUNTIME_ENV, raising=False)
    monkeypatch.delenv(runtime_python._REEXEC_ENV, raising=False)
    package = tmp_path / "agent_tools"
    monkeypatch.setattr(runtime_python, "__file__", str(package / "lib/runtime_python.py"))
    return package


def _make_venv(path):
    python = path / ("Scripts/python.exe" if runtime_python.os.name == "nt" else "bin/python3")
    python.parent.mkdir(parents=True)
    python.touch()
    (path / "pyvenv.cfg").touch()
    return python


def test_system_interpreter_uses_installed_workspace_python(monkeypatch, tmp_path):
    package = _bare_python(monkeypatch, tmp_path)
    python = _make_venv(package / ".venv")
    with patch("os.execve") as execute:
        runtime_python.use_workspace_python("agent_tools.tools.task_context")
    executable, args, env = execute.call_args.args
    assert executable == str(python)
    assert args == [executable, "-m", "agent_tools.tools.task_context", "--task", "sample"]
    assert env[runtime_python._REEXEC_ENV] == "1"


def test_explicit_environment_is_preserved(monkeypatch):
    monkeypatch.setattr("sys.prefix", "/explicit-venv")
    monkeypatch.setattr("sys.base_prefix", "/system")
    with patch("os.execve") as execute:
        runtime_python.use_workspace_python("agent_tools.tools.task_context")
    execute.assert_not_called()


def test_custom_installer_venv_is_used(monkeypatch, tmp_path):
    package = _bare_python(monkeypatch, tmp_path)
    custom = tmp_path / "custom"
    python = _make_venv(custom)
    runtime_python.record_workspace_venv(custom, package)
    with patch("os.execve") as execute:
        runtime_python.use_workspace_python("agent_tools.tools.task_context")
    assert execute.call_args.args[0] == str(python)


def test_source_only_and_damaged_default_do_not_reexec(monkeypatch, tmp_path):
    package = _bare_python(monkeypatch, tmp_path)
    with patch("os.execve") as execute:
        runtime_python.use_workspace_python("agent_tools.tools.task_context")
        _make_venv(package / ".venv")
        (package / ".venv/pyvenv.cfg").unlink()
        runtime_python.use_workspace_python("agent_tools.tools.task_context")
    execute.assert_not_called()


def test_failed_reexec_does_not_loop(monkeypatch, tmp_path):
    _bare_python(monkeypatch, tmp_path)
    monkeypatch.setenv(runtime_python._REEXEC_ENV, "1")
    with patch("os.execve") as execute, pytest.raises(RuntimeError, match="failed to initialize"):
        runtime_python.use_workspace_python("agent_tools.tools.task_context")
    execute.assert_not_called()


def test_spawned_agent_uses_its_parent_runtime(monkeypatch, tmp_path):
    _bare_python(monkeypatch, tmp_path)
    python = _make_venv(tmp_path / "parent-runtime")
    monkeypatch.setenv(runtime_python._RUNTIME_ENV, str(python))
    with patch("os.execve") as execute:
        runtime_python.use_workspace_python("agent_tools.tools.task_context")
    assert execute.call_args.args[0] == str(python)


def test_module_entrypoint_bootstraps_only_requested_package(monkeypatch):
    monkeypatch.setattr("sys.argv", ["-m", "--task", "sample"])
    monkeypatch.setattr("sys.orig_argv", ["python3", "-m", "agent_tools.paf_workspace.task_check", "--task", "sample"])
    with patch.object(runtime_python, "use_workspace_python") as execute:
        runtime_python.use_workspace_python_for_entrypoint("agent_tools.tools.repo_guard")
        execute.assert_not_called()
        runtime_python.use_workspace_python_for_entrypoint("agent_tools.paf_workspace.task_check")
        execute.assert_called_once_with("agent_tools.paf_workspace.task_check")
