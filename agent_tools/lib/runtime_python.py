"""Use the workspace-installed Python for command entry points."""
from __future__ import annotations

import os
from pathlib import Path
import sys


_RUNTIME_ENV = "AGENT_TOOLS_RUNTIME_PYTHON"
_REEXEC_ENV = "AGENT_TOOLS_RUNTIME_REEXEC"


def record_workspace_venv(venv: Path, package_root: Path) -> None:
    """Remember an installer-selected environment for bare CLI invocations."""
    venv = venv.resolve()
    package_root = package_root.resolve()
    marker = package_root / ".cache/runtime-venv"
    marker.parent.mkdir(parents=True, exist_ok=True)
    selected = venv.relative_to(package_root) if venv.is_relative_to(package_root) else venv
    marker.write_text(str(selected) + "\n", encoding="utf-8")


def use_workspace_python(module: str) -> None:
    """Keep hooks and CLI tools on the installed Agent Workspace runtime.

    An explicitly activated environment remains authoritative. Source-only
    installations without a workspace environment keep the current interpreter.
    """
    reexecuted = os.environ.pop(_REEXEC_ENV, None)
    if sys.prefix != sys.base_prefix:
        return
    if reexecuted:
        raise RuntimeError("Workspace Python failed to initialize its virtual environment")

    package_root = Path(__file__).resolve().parents[1]
    marker = package_root / ".cache/runtime-venv"
    configured_python = os.environ.get(_RUNTIME_ENV)
    if configured_python:
        python = Path(configured_python)
        venv = python.parent.parent
    else:
        venv = package_root / marker.read_text(encoding="utf-8").strip() if marker.is_file() else package_root / ".venv"
        python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python3")
    if not (venv / "pyvenv.cfg").is_file() or not python.is_file():
        if configured_python or marker.is_file():
            raise RuntimeError(f"Configured Agent Workspace Python is unavailable: {python}")
        return
    if os.path.normcase(os.path.abspath(sys.executable)) == os.path.normcase(os.path.abspath(python)):
        raise RuntimeError("Workspace Python failed to initialize its virtual environment")
    env = {**os.environ, _REEXEC_ENV: "1"}
    os.execve(str(python), [str(python), "-m", module, *sys.argv[1:]], env)


def use_workspace_python_for_entrypoint(*modules: str) -> None:
    """Select the runtime before Python imports dependencies of a -m package."""
    if not sys.argv or sys.argv[0] != "-m":
        return
    arguments = sys.orig_argv
    if "-m" not in arguments:
        return
    module_index = arguments.index("-m") + 1
    if module_index < len(arguments) and arguments[module_index] in modules:
        use_workspace_python(arguments[module_index])
