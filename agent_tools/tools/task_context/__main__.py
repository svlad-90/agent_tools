"""Command line entry point for task context slots."""

from . import main


if __name__ == "__main__":
    from agent_tools.lib.runtime_python import use_workspace_python

    use_workspace_python("agent_tools.tools.task_context")
    raise SystemExit(main())
