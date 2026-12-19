---
sync: always
---

# Task workflow

These rules apply to every task directory under the workspace root.

1. Start each task by identifying the task directory under `tasks/<task-name>/`.
   If the task directory does not exist and the user is asking for
   implementation, validation, or review work, create the standard layout from
   `AGENTS.md`.
2. Do not run a task-local front-door bell during normal task work. Workspace
   policy is enforced by harness hooks. Legacy `front_door_bell.py` scripts are
   manual fallback only; do not create or require them for new tasks.
3. Prefer Agent Workspace MCP tools over Bash/CLI wrappers when an equivalent
   `mcp__agent_tools_workspace` tool is available. Discover MCP tools
   deliberately:

   - Use `tool_search` before falling back to a CLI wrapper for workspace
     utility workflows such as task context, repo guard repositories, diff reports, code
     maps, YAML maps, rules sync, commit-message formatting, task checks,
     plugin/app operations, and connected document/site control.
   - Search by capability, not only by guessed tool name. Try a short
     workflow query first, such as `task context query`, `diff report render`,
     `repo guard repos add`, `cpp code map symbol`, or `rules sync check`.
     If that misses, try one broader family query, such as `task_context`,
     `diff_report`, `repo_guard`, `repo_registry`, `cpp_code_map`, `yaml_map`, or
     `rules_sync`.
   - Treat one empty or irrelevant `tool_search` result as inconclusive when a
     rule or skill names an MCP family. Refine once before declaring it
     unavailable.
   - Do not use MCP discovery for ordinary repository text/file search. Use
     `rg` or `rg --files` for source files, report artifacts, logs, and local
     documentation.
   - Do not call generic MCP resource discovery as a substitute for tool
     discovery. When looking for callable workspace/app capabilities, use
     `tool_search` first.

   Fall back to Bash/CLI only when the MCP tool is unavailable, no wrapper
   exists, or the task is intentionally running a shell/build/PAF/git command.
   Do not call the Agent Workspace `limited_bash` wrapper directly.
4. Before working inside an existing task directory, query current task context
   slots from `TASK_CONTEXT.sqlite3` after the directory is selected when task
   state is needed. Prefer MCP `task_context_query` when available. Otherwise
   use
   `python3 -m agent_tools.tools.task_context query --task <task-dir>
   --format agent` for agent work, or `--format markdown` when rendering for a
   human. Filter with `--category <slot>` or `--cats env,validation` when only
   specific slots are needed. If the database is missing, the tool creates it
   and imports legacy `TASK_DESCRIPTION.md`/`TASK_CONTEXT.md` content into the
   `legacy` slot.
5. Do not scan neighboring task context databases during normal task discovery.
6. Identify the task topics before deep work. Read
   `agent_tools/knowledge/README.md` and every matching topic file under
   `agent_tools/knowledge/topics/`, for example Xen/QEMU work reads
  `topics/xen.md`, workspace tool work reads `topics/agent_tools.md`, and
  Moulin product work reads `topics/moulin.md`. Record the topic files read in
  the relevant task context slot when they affect current task state.
7. Maintain task context through singleton SQLite slots:

   - `TASK_CONTEXT.sqlite3` is the only task context source.
   - Normally append durable facts to `working-memory` through
     `task_context_edit_slot`. No prior read is needed. Distinguish hypotheses
     from confirmed facts. Newer confirmed facts in working-memory override
     operational-memory, thematic slots and linked documents in that order.
   - On `consolidation_required`, read all slots including legacy. Reconcile
     contradictions, remove obsolete information, and edit consolidated slots
     with `expected_memory_revision` from query or the previous successful edit.
     Call `task_context_finish_consolidation` with that revision, then retry
     rejected appends. `task_context_begin_consolidation` permits early review.
     CLI fallback: `task_context slot`, `memory-status`, `begin-consolidation`,
     `finish-consolidation` with `--task`.
   - Respect per-slot raw-token budgets. Condense overflowing destinations
     toward 50% (operational-memory) or 70% (thematic slots). Save durable
     details in topic-specific `context/*.md` files before removing them from
     slots; keep summaries and relative links. Only successful finish clears L1.
   - `goal` and `operational-memory` are required; `env` and `validation`
     recommended. Other thematic slots: `decisions`, `findings`, `blocker-risk`,
     `user-preference`, `repo-registry`. Clear `legacy` during consolidation.
   - Keep `repo-registry` as an explicit whitelist of repositories used by the
     task. Leave it empty until the repository path is known from inspected
     files, commands, or user input; do not guess or invent repository paths.
     Use YAML with `repositories` entries and workspace-relative or absolute
     `path` values. Every listed path must be a git repository root; do not
     rely on recursive discovery through large `dev/` trees.
     When an agent identifies a git repository root from inspected files,
     `git rev-parse --show-toplevel`, or user input, the agent updates this
     registry itself. Use the MCP or CLI surface owned by `repo_guard`:

     ```sh
     python3 -m agent_tools.tools.repo_guard repos add \
       --task-dir <task-dir> --workspace <workspace> --repo <repo-root> \
       --role task-dev
     python3 -m agent_tools.tools.repo_guard repos remove \
       --task-dir <task-dir> --workspace <workspace> --repo <repo-root>
     ```
     Use `remove` to delete stale entries for repositories that are no longer
     used by the task or whose paths disappeared.
   - Durable slot content must use terse factual engineering prose. Prefer
     commands, facts, paths, statuses, risks, and next actions. Avoid praise,
     motivational phrasing, narrative recap, hedging, and decorative adjectives.
   - When an agent identifies stable domain terminology that should keep one
     identity across sessions, add it through MCP `task_context_dictionary`
     when available, or through
     `python3 -m agent_tools.tools.task_context dictionary --task <task-dir>
     --add <term>`. Do not encode terms by hand in slot text; use dictionary
     aliases returned by `--format agent`.

8. Record the task bootstrap through the task context slots before deep work:

   ```text
   goal, active repositories and branches, selected environment, build or
   product path, compile databases, runtime harness, validation path, blockers
   ```

   Use this command for a quick check of the task layout and workflow metadata:

   ```sh
   python -m agent_tools.paf_workspace.task_check <task-dir>
   ```

   Before authoritative build, runtime validation, report regeneration, or a
   push-ready handoff, run `task_check` with `--strict-warnings` and bring the
   result to 0 warnings and 0 errors. If `task_check` is broken or blocked,
   record the exact command, failure, and follow-up before continuing.
   Agent Workspace runs the compact check once immediately before starting a
   new AI session and includes any failures in the initial agent message.
   The repository pre-commit hook runs the strict task check at the commit
   boundary. Do not run it after every individual action.

   Use `--init-layout` to create a missing task layout. Use
   `--init-runtime-product` for Xen/QEMU/Moulin runtime tasks that need a
   starter artifact manifest and harness scenario.
   Before a long environment build or runtime run, use `--env-check-command`
   to print the reusable environment preflight command.
   Use `--run-env-check` only when the task should actually execute the
   environment domain's safe PAF check-only scenario.

9. For tasks that need a reusable environment, choose the environment before
   building or validating. Record the selected
   `agent_tools/paf_workspace/domains/environments/...` profile/scenario,
   reason for choosing it, PAF scenario/task entry point, and validation
   command in the env or validation task context slot.
   Prefer running the task through its PAF scenario/build-run entry point when
   one exists. If a direct helper command fails or is tempting as a shortcut,
   first check whether the PAF scenario should be run or extended instead.
   For Xen/Zephyr, QEMU, Yocto, Moulin, and other runtime-product tasks,
   expand the task-local PAF scenario or reusable domain tasks so the build and
   validation remain reproducible; use direct helper scripts only as a focused
   diagnostic and record that exception in the relevant task context slot.
10. Track validation by level instead of using one ambiguous "validated" note:

   ```text
   static: code maps, parse checks, linters, schema checks
   build: authoritative compile or package build
   runtime: emulator, hypervisor, integration, or hardware run
   review: generated diff report or reviewer artifact
   ```

   Mark each level as `not run`, `pass`, `fail`, or `blocked`, with the exact
   command or artifact path that supports the status.
11. When a workspace tool or environment command fails, do not silently bypass
   it. Record the command, short failure summary, whether it blocks exact
   source analysis or only fast feedback, and the next fix in the relevant task
   context slot.
12. Keep source, generated build output, product output, runtime logs, and
   review/report artifacts separate. Fix the source, product definition, or
   reusable environment that reproduces generated output; do not hand-edit
   generated output unless the task explicitly asks for generated artifact
   patching.
13. For runtime products that combine multiple target artifacts, maintain a
    task-owned artifact manifest based on
    `agent_tools/paf_workspace/templates/product-artifacts.yaml`. Keep it under
    the task's `dev/` tree and update it when artifact paths, domain roles, or
    compile databases change.
14. Task-local GUI actions expose repeated task commands in `agent-workspace`.
    Declare them in `TASK_ACTIONS.json` only when useful for a human to run
    directly: long builds, component builds, hardware flashing/copying, board
    access, smoke tests, report generation, or likely repeated cleanup. Do not
    add GUI actions for agent-only preprocessing, tiny wrappers, exploratory
    commands, or one-off experiments.

    ```json
    {
      "actions": [
        {
          "id": "unit-tests",
          "label": "Unit tests",
          "command": ["scripts/run-unit-tests.sh"],
          "cwd": ".",
          "env": {"EXAMPLE": "value"}
        }
      ]
    }
    ```

    `id`, `label`, and `command` are required. `command` may be a string shell
    command or an argv list. `cwd` defaults to `.` and must stay inside the task
    directory. `env` is an optional string map. Prefer commands under
    `scripts/` for repeatable task routines.
15. Keep commit-ready source/tooling changes separate from review/report
    artifacts unless the user asks to include both. Review tasks place reports
    under `report/`; source tasks should not accumulate report output as a side
    effect.
16. Task directories are local workspace state, not part of the public
    `agent_tools` repository payload. Do not merge or push `tasks/<task-name>/`
    contents into `agent_tools`; keep only the `tasks/` placeholder files
    needed to preserve the local directory layout in a fresh checkout. If a
    task directory was accidentally tracked, remove it from Git with
    `git rm --cached -r tasks/<task-name>` so the local files stay available.
