# diff_report

Generate a GitHub-style HTML diff report with optional file-level and inline
review comments.

The same renderer can also produce a generic non-diff HTML report from a
`report-json` document. This mode is intended for task dashboards, status
reports, and evidence hubs that should reuse the diff report visual system,
diagram viewer, log viewer, story navigation, theme controls, and summary
blocks without requiring a source diff.

## Usage

```sh
python -m agent_tools.tools.diff_report \
  --repo path/to/repo \
  --range HEAD^..HEAD \
  --comments comments.json \
  --output review.html
```

You can also render an already prepared unified git diff:

```sh
python -m agent_tools.tools.diff_report \
  --diff-file change.patch \
  --comments comments.json \
  --output review.html
```

To render a non-diff task dashboard:

```sh
python -m agent_tools.tools.diff_report \
  --report-json task/report/dashboard/dashboard.json \
  --output task/report/dashboard/index.html
```

To keep the same report queryable without a server and distributable as one
offline HTML file, add a compact SQLite store and an embedded SQL.js runtime:

```sh
python -m agent_tools.tools.diff_report \
  --report-json task/report/dashboard/dashboard.json \
  --output task/report/dashboard/index.html \
  --sqlite-output task/report/dashboard/report.sqlite3 \
  --single-html-output task/report/dashboard/index.single.html
```

`--sqlite-output` writes the normalized report model. `--single-html-output`
embeds that read-only database and the SQL.js runtime into the rendered HTML;
it requires both `--output` and `--sqlite-output`. See [SQLITE.md](SQLITE.md)
and [GRAPH_MODEL.md](GRAPH_MODEL.md) for the storage and graph contracts.

`--report-json` includes the full relationship-graph renderer: hierarchical
parents, projection filters, graph arrows, and the same offline runtime when
the SQLite options above are supplied. It is part of the main `diff_report`
package rather than a separate report implementation.

For reports where comment anchors should be refreshed while regenerating the
HTML, enable target refresh:

```sh
python -m agent_tools.tools.diff_report \
  --diff-file change.patch \
  --comments comments.json \
  --output review.html \
  --refresh-targets
```

In this mode the tool validates the comments JSON, updates a JSON file with
the same basename as the report, and records generated `target` anchors in
that JSON. The generated HTML is still self-contained: comments are rendered
statically into the page, and the browser does not load JSON at runtime.

Use the same-basename JSON as the editable source for the next regeneration.
For example, `review.html` should be paired with `review.json`.

## Diagram format choice

Use PlantUML as the default for AI-authored report diagrams. PlantUML owns the
layout and SVG rendering, so generated diagrams stay repeatable and avoid
manual geometry work. Keep PlantUML sources under the task's `report/puml/`
tree and reference the rendered adjacent SVG from the report JSON.

When an agent should describe the diagram semantically instead of authoring raw
PlantUML, use `agent_diagram`. It is a small structured subset that compiles to
PlantUML and then renders through the local `plantuml` executable. The first
supported profiles are:

- `component_graph`: nodes, groups/packages, typed nodes, labeled edges, and
  notes. It defaults to a top-to-bottom layout to keep edge labels away from
  group headers; set `"direction": "right"` for a horizontal graph.
- `sequence_flow`: participants, messages, notes, activation, and core
  combined fragments: `alt`/`else`, `opt`, `loop`, `par`, and `group`.
- `class_model`: classes, interfaces, enums, fields, methods, and common
  relationships such as inheritance, implementation, dependency, association,
  aggregation, and composition.

`agent_diagram` is intended for generated report diagrams and semantic
highlighting workflows. Raw PlantUML remains a render-only escape hatch when a
diagram needs PlantUML features outside this subset.
Use `focus` inside `agent_diagram` when the diagram itself should call out a
specific node, participant, class, or relationship. The compiler emits
PlantUML-native styling, so the resulting SVG keeps the same visual language as
the rest of the diagram. `diagram_focus` remains a viewer navigation aid for
scrolling to text in already-rendered artifacts; prefer DSL-level `focus` for
visible emphasis in generated PlantUML diagrams.
Generated diagrams can also attach code navigation directly to structured
elements with a `code` object. The report compiler converts those objects to the
same interactive code-link buttons used by hand-authored `code_links`, so the
navigation remains a viewer overlay while the diagram styling stays native to
PlantUML.

When one comment or story step needs a different callout on the same structured
diagram, add another diagram entry with `variant_of`. The variant inherits the
base `agent_diagram`, can replace `focus`, can append `notes`, and renders a
separate PlantUML SVG. Point the comment or story step at the variant id.

```json
{
  "diagrams": {
    "task-create": {
      "title": "Task creation",
      "source": "../puml/task-create.puml",
      "svg": "../puml/task-create.svg",
      "agent_diagram": {
        "type": "sequence_flow",
        "participants": [
          {"id": "ui", "label": "GTK UI", "kind": "boundary"},
          {
            "id": "svc",
            "label": "Workspace service",
            "kind": "control",
            "code": {
              "file": "agent_tools/tools/diff_report/comments.py",
              "line": 344,
              "title": "Open diagram loader"
            }
          },
          {"id": "ctx", "label": "Task context", "kind": "database"}
        ],
        "focus": [
          "svc",
          {"from": "svc", "to": "ctx", "message": "init slots"}
        ],
        "steps": [
          {"from": "ui", "to": "svc", "message": "create_task()"},
          {
            "alt": [
              {
                "condition": "valid request",
                "steps": [{"from": "svc", "to": "ctx", "message": "init slots"}]
              },
              {
                "condition": "validation failed",
                "steps": [{"from": "svc", "to": "ui", "message": "show error"}]
              }
            ]
          }
        ]
      }
    },
    "task-create-comment-1": {
      "variant_of": "task-create",
      "title": "Task creation - context write",
      "source": "../puml/task-create-comment-1.puml",
      "svg": "../puml/task-create-comment-1.svg",
      "focus": [
        "ctx",
        {"from": "svc", "to": "ctx", "message": "init slots"}
      ],
      "notes": [
        {
          "of": "ctx",
          "position": "right",
          "text": "This variant is rendered for one review comment."
        }
      ]
    }
  }
}
```

Task-local `agent_diagram` entries can be edited from the generated HTML report
when the local Agent Workspace diff report feedback server is running. The
viewer exposes an `Edit JSON` button for `agent_diagram` and `variant_of`
entries declared in the task's `report/diff/*.json` comments file. Saving
patches that diagram entry in the comments JSON, recompiles the structured JSON
to PlantUML, writes the generated `.puml` and `.svg` artifacts under
`report/puml/`, and updates the opened SVG preview. Raw PlantUML remains
render-only; edit the structured JSON when the diagram is managed by the
report generator.

Use draw.io only when the user explicitly wants to edit or polish the diagram
manually from the HTML report or in diagrams.net. In that case, keep the
editable `.drawio` source and rendered `.svg` preview together under the task's
`report/drawio/` tree.

## Draw.io editing

Diff reports can embed draw.io diagrams when a diagram entry has
`"renderer": "drawio"`, a `source` `.drawio` file, and an `svg` file under the
same task's `report/drawio/` tree. Browser-side editing support is included by
default:

```sh
python -m agent_tools.tools.diff_report \
  --diff-file change.patch \
  --comments comments.json \
  --output review.html
```

The generated report still works as a static HTML file. The page lightly probes
the local Agent Workspace diff report feedback server and shows the Edit button
only when that server is available and the opened diagram has writable draw.io
source/SVG artifact paths. Saving from the embedded diagrams.net editor writes
both the `.drawio` source and `.svg` preview back through that local feedback
server. Use `--disable-feedback-runtime` for public/static artifacts that should
not include local feedback-server probing. When the report belongs to a task
with an Agent Workspace-managed Codex session, the runtime shows pending
command, file-change, and additional-permission requests while that session
is processing a comment in the report. Decisions are scoped
to the report's task and use the exact Codex JSON-RPC request; the terminal and
report race safely, and only the first answer is accepted.

Click a review thread's header to show or hide its conversation. Open threads
start expanded and resolved threads start collapsed. The feedback server
processes comments and follow-up replies in arrival order per report. The next
request can be sent after the active request's threads receive replies or are
resolved.
While a report is open or has later requests waiting in the queue, the feedback
server can release an unanswered request when the agent session ends or after
15 minutes with no observed agent activity. Pending Codex approvals pause the
timeout. Reopening the report checks the queue without resending the request.
The feedback server also preserves delivered requests when it restarts. If it
cannot tell whether the agent received a request, the report shows
`Delivery unconfirmed` and waits for an answer or the inactivity timeout.
Use Retry on the affected message to send it again with its original request
ID. In a batch, only open threads without an answer are sent again.

Reports may also declare a generated draw.io-style graph with `drawio_graph`
when a draw.io editing workflow is specifically needed. This is a structured
intermediate format for simple layered diagrams, not the default for generated
report diagrams. The renderer computes node positions from `rank` and optional
`lane` values, then emits both the editable draw.io source and an SVG preview
from the same geometry. If a `drawio`, `diagrams.net`, or `diagramsnet`
executable is available on `PATH`, the report generator asks that local
diagrams.net CLI to lay out the generated `.drawio` source and export the
preview SVG from the same laid-out source. Otherwise the report generator falls
back to its built-in SVG renderer:

```sh
python -m agent_tools.tools.diff_report --check-drawio
```

Install diagrams.net/draw.io desktop CLI locally when exact editable-source and
preview parity matters. On Linux, `sudo snap install drawio` is the simplest
path when Snap is available; otherwise install the official `.deb` from the
`jgraph/drawio-desktop` releases. This dependency is optional: reports still
render without it, but generated draw.io graph previews use the fallback
renderer and may be less polished.

```json
{
  "diagrams": {
    "pipeline": {
      "title": "Pipeline",
      "drawio_graph": {
        "layout_engine": "graphviz",
        "nodes": [
          {"id": "input", "label": "Input", "rank": 0, "lane": 0},
          {"id": "parser", "label": "Parser", "rank": 1, "lane": 0},
          {"id": "writer", "label": "Writer", "rank": 2, "lane": 0}
        ],
        "edges": [
          {"from": "input", "to": "parser", "label": "reads"},
          {"from": "parser", "to": "writer", "label": "emits"}
        ]
      }
    }
  }
}
```

`rank` controls vertical order and `lane` controls left-to-right order within a
rank. Node `width` and `height`, plus graph-level `rank_gap`, `lane_gap`,
`margin_x`, and `margin_y`, may be supplied when the default spacing is too
tight. Set `"layout_engine": "graphviz"` for more complex graphs when the
`dot` executable is available; Graphviz is used only to compute coordinates and
edge waypoints. Prefer PlantUML for generated diagrams unless the review
artifact needs draw.io/manual-edit round-tripping; add explicit `source` and
`svg` artifacts under `report/drawio/` when the diagram must be manually edited
in diagrams.net from the report.

To reduce manual anchor lookup before writing review notes, initialize a starter
comments JSON from the diff:

```sh
python -m agent_tools.tools.diff_report \
  --diff-file change.patch \
  --init-comments comments.json
```

The generated JSON keeps renderable `files` and `inline` comments empty and
adds `_template.files` plus `_template.added_lines` as a non-rendered target
catalog. Copy useful entries from `_template.added_lines` into `inline`, fill
`title` and `body`, then render or refresh the report normally.

For a lower-friction path, write draft findings and let the tool compose the
canonical comments JSON with target anchors:

```json
{
  "summary": "Short review summary.",
  "files": {
    "path/to/file.py": "File-level note."
  },
  "inline": [
    {
      "file": "path/to/file.py",
      "contains": "new_code_call(",
      "kind": "add",
      "title": "Review comment",
      "body": "Line-specific note."
    }
  ]
}
```

```sh
python -m agent_tools.tools.diff_report \
  --diff-file change.patch \
  --findings findings.json \
  --output-comments comments.json
```

Inline findings may use `line`, exact `content`, or substring `contains`.
Content-based matches must resolve to exactly one rendered new-file line in the
selected file. The generated `comments.json` can then be passed to normal
rendering or `--refresh-targets`.

To compose and render in one command, add `--output`:

```sh
python -m agent_tools.tools.diff_report \
  --diff-file change.patch \
  --findings findings.json \
  --output-comments comments.json \
  --output review.html
```

When writing findings by `content` or `contains`, add `--compose-report` to get
a JSON diagnostics file for entries that did not resolve cleanly. If diagnostics
are present, the tool still writes the resolved subset to `comments.json` but
does not render HTML.

Target refresh records a status for each inline comment:

- `found`: the existing `file` and `line` still point at a rendered diff line.
- `moved`: the old line no longer matched, but the old `target.content` was
  found exactly once in the same file; the tool updates `line` automatically.
- `ambiguous`: the old content exists more than once, so a human must choose.
- `not_found`: the old content was not found in the refreshed diff.

Comments with `found` and `moved` are sorted first in the JSON. Comments with
`ambiguous` or `not_found` are sorted after them, and the CLI prints their
JSON line ranges so they can be inspected without rereading the whole file.

## Comments JSON

```json
{
  "summary": "Optional plain-text summary shown above the diff.",
  "summary_blocks": [
    {
      "type": "text",
      "body": "Optional evidence-led summary paragraph."
    },
    {
      "type": "diagram",
      "diagram": "optional-diagram-id",
      "diagram_focus": ["SVG text to highlight from this summary preview"]
    },
    {
      "type": "text",
      "body": "Optional paragraph explaining the runtime proof."
    },
    {
      "type": "log",
      "log": "optional-log-id",
      "log_focus": ["Log line text to highlight from this summary preview"]
    }
  ],
  "files": {
    "path/to/file.py": "File-level review note shown under the file header."
  },
  "inline": [
    {
      "file": "path/to/file.py",
      "line": 42,
      "range": {
        "start": 42,
        "end": 45
      },
      "title": "Review comment",
      "body": "Inline review note shown under the target new-file line.",
      "diagram": "optional-diagram-id",
      "diagram_focus": ["SVG text to highlight only from this link"],
      "diagram_notes": [
        {
          "target": "SVG arrow label text",
          "text": "Callout text shown inside the opened diagram"
        }
      ],
      "log": "optional-log-id",
      "log_focus": ["Log line text to highlight only from this link"],
      "target": {
        "file": "path/to/file.py",
        "line": 42,
        "old_line": 40,
        "new_line": 42,
        "kind": "context",
        "content": "    existing_code();",
        "diff_line": "     existing_code();",
        "found": true,
        "status": "found"
      }
    }
  ],
  "diagrams": {
    "optional-diagram-id": {
      "title": "Diagram title",
      "svg": "../puml/diagram.svg",
      "code_links": [
        {
          "target": "SVG arrow label text",
          "file": "path/to/file.py",
          "line": 42,
          "title": "Open implementation",
          "range": {"start": 42, "end": 45}
        }
      ]
    }
  },
  "logs": {
    "optional-log-id": {
      "title": "Runtime log",
      "path": "../runtime/test.log"
    }
  },
  "story": [
    {
      "title": "Start with the changed entry point",
      "body": "This step explains why the first review comment matters.",
      "comment": {
        "file": "path/to/file.py",
        "line": 42
      }
    },
    {
      "title": "Then inspect the flow diagram",
      "body": "The same diagram opens with only the relevant arrow highlighted.",
      "diagram": "optional-diagram-id",
      "diagram_focus": ["SVG arrow label text"]
    },
    {
      "title": "Finish with the validation signal",
      "body": "The log opens around the line that proves the behavior.",
      "log": "optional-log-id",
      "log_focus": ["expected log line"]
    }
  ]
}
```

## Report JSON

`status_cards` accepts either a plain card list or an object with `title`,
`note`, and `cards`, so a report can name the section after what the cards
actually track.

`metric_tables` renders top-down metric grids whose cells can open the
relationship graph in a specific view. A column may carry a `sublabel`, drawn
as a second header line, which keeps a long composite header from stretching
the column; metric-table headers wrap while the value cells stay on one line. Each cell may carry `graph_view` with:

- `focus`: required node id the graph focuses on;
- `types`: entity types to keep enabled, so intermediate layers collapse into
  `through_filtered` links;
- `target_type`: entity type the Focus dropdown prefers first; it does not
  hide other object groups when the search box is empty;
- `filters`: `{entity_type: {field: [allowed values]}}` subfilter overrides,
  usually a status split such as passed versus failed. A `status` key is routed
  into the graph's single global status filter rather than a per-type one;
- `label`: tooltip text for the cell control.

A cell may also hold `parts`: a list of cell objects rendered inline in one
cell, each with its own status colour and `graph_view`. Use it to keep related
counts together, for example passed, failed, no-verdict, and not-executed in a
single column instead of four. Prefer buckets that are mutually exclusive and
exhaustive, so the parts add up to the row total and the reader never has to
guess about a hidden remainder.

Relationship graph layouts use the configured traversal `type_ranks` when they
exist: lower ranks render above higher ranks, and dense rank layers fill
square-ish grids from top to bottom, then left to right, instead of stretching
into one unreadable horizontal line. In neighborhood pagination, the selected
focus node and its ancestor context nodes stay pinned; the page window applies
to the first visible descendant set.

`--report-json` accepts the same shared artifact fields as comments JSON:
`summary`, `summary_blocks`, `diagrams`, `logs`, `story`, and `vocabulary`.
It also supports dashboard-oriented widgets:

```json
{
  "title": "Task Dashboard",
  "summary_blocks": [
    {"type": "text", "body": "Current state and what changed recently."}
  ],
  "metrics": [
    {"label": "VSR rows", "value": 115, "status": "covered_candidate"},
    {"label": "Risks", "value": 4, "status": "risk", "note": "Security first pass"}
  ],
  "status_cards": {
    "title": "Processing progress",
    "note": "AI processing status of the analysis pipeline, not product compliance.",
    "cards": [
    {
      "title": "security",
      "status": "risk",
      "body": "SELinux and KeyMint need production evidence.",
      "metrics": [{"label": "rows", "value": 10}],
      "links": [{"label": "Security pass", "href": "../domains/security/VSR_SECURITY_PASS.md"}]
    }
    ]
  },
  "heatmaps": [
    {
      "title": "Domain Heatmap",
      "rows": [
        {"domain": "security", "status": "risk", "total": 10},
        {"domain": "storage_update", "status": "covered_candidate", "total": 4}
      ]
    }
  ],
  "metric_tables": [
    {
      "title": "Metrics",
      "note": "Passed and failed counts per requirement or test entity type.",
      "columns": [
        {"key": "name", "label": "Name"},
        {"key": "passed", "label": "Passed items"},
        {"key": "failed", "label": "Failed items", "sublabel": "share of total"}
      ],
      "rows": [
        {
          "cells": {
            "name": {
              "text": "CDD",
              "graph_view": {
                "focus": "product:gen5-aaos-xen",
                "types": ["product", "cdd"],
                "target_type": "cdd",
                "label": "Product to CDD requirements"
              }
            },
            "passed": {
              "text": "12 · 0.6%",
              "status": "pass",
              "graph_view": {
                "focus": "product:gen5-aaos-xen",
                "types": ["product", "cdd"],
                "target_type": "cdd",
                "filters": {"cdd": {"status": ["covered", "covered_candidate"]}}
              }
            },
            "failed": {"text": "50 · 2.3%", "status": "fail"}
          }
        }
      ]
    }
  ],
  "tables": [
    {
      "title": "Requirement Queue",
      "columns": ["id", "domain", "status", "next"],
      "rows": [
        {"id": "VSR-3.10-023", "domain": "security", "status": "risk", "next": "Confirm production KeyMint path."}
      ]
    }
  ],
  "timeline": [
    {"time": "2026-08-17", "title": "Security pass created", "status": "risk"}
  ],
  "relationship_graph": {
    "title": "Requirement Traceability",
    "status_order": ["fail", "needs_evidence", "risk", "covered_candidate", "unknown"],
    "nodes": [
      {
        "id": "vsr:GAS-VSR-3.2-001.006",
        "type": "vsr",
        "label": "AIDL for partner HALs",
        "status": "risk",
        "summary": "Partner-owned HAL implementations must use AIDL, not HIDL.",
        "details": {
          "rule": "MUST",
          "trigger": "A17+, api_level 202404+",
          "current_status": "Vendor manifests still expose HIDL audio/effect/VHAL.",
          "analysis_notes": "FCM 7 may still tolerate some HIDL rows, but VSR is stricter."
        }
      },
      {
        "id": "hal:android.hardware.audio@6.0",
        "type": "hal",
        "label": "audio@6.0 HIDL",
        "status": "risk"
      }
    ],
    "edges": [
      {
        "source": "vsr:GAS-VSR-3.2-001.006",
        "target": "hal:android.hardware.audio@6.0",
        "relation": "maps_to_hal"
      }
    ]
  },
  "artifacts": [
    {"title": "Product architecture", "path": "../analysis/product/architecture/PRODUCT_ARCHITECTURE.md", "kind": "markdown"}
  ],
  "toc_groups": [
    {
      "title": "Overview",
      "items": [
        {"label": "Top", "href": "#report-top"},
        {"label": "Metrics", "href": "#report-metrics"}
      ]
    },
    {
      "title": "Requirement Rows",
      "open": false,
      "items": [
        {"label": "Security VSR Rows", "href": "#report-table-2"}
      ]
    }
  ]
}
```

Supported widget status values are free-form strings, but the built-in visual
classes recognize common task states such as `covered`, `covered_candidate`,
`risk`, `needs_evidence`, `gap`, `not_applicable`,
`not_applicable_candidate`, `not_started`, `pass`, `fail`, and `blocked`.

Tables are filterable by default. Set `"filterable": false` on a table to omit
the search box. Table cell values may be strings or objects. Object cells can
use `text`, `status`, `href`, `diagram`, or `log` to combine badges, links,
and artifact previews.

`relationship_graph` renders an offline Cytoscape.js traceability browser. Each
node must have `id` and `label`; common optional fields are `type`, `status`,
`summary`, and a `details` object. Each edge must have `source` and `target`
pointing to existing node ids, plus an optional `relation`. The browser shows
the focused node, its parent chain up to the root, and the first visible child
frontier below the focus. Hidden intermediate layers are still traversed and
rendered as derived links where needed, but a visible child is not expanded
again on the same canvas page. This keeps each page an overview rather than a
flat slice of a large subtree. It supports zoom, pan, and node drag,
keeps back/forward navigation, groups the selector by node type, and renders a
detail panel with related entities grouped by relation. Node types are rendered
with different shapes so a VSR, CDD, HAL, CTS/VTS module, and evidence artifact
are visually distinct. This is intended for requirement graphs such as
`VSR -> CDD -> HAL -> CTS/VTS -> Evidence -> Gap`.

The graph toolbar keeps one control per concept:

- `Status` chips are the status filter itself: one global set shared by every
  projection level. The row renders only statuses present inside the current
  focus/projection scope before applying the status filter, so it acts as a
  local legend instead of a whole-graph inventory. Status is not a per-type
  subfilter, so changing the path projection can never desynchronise it. The
  leading `All` control is a tri-state checkbox: unchecking it hides every
  currently shown status so a single status can then be picked, checking it
  restores all shown statuses, and it renders indeterminate while only some are
  on.
- `relationship_graph.status_order` optionally defines report-specific status
  priority. The same order is used for the graph launcher's status preview
  chips, the graph toolbar status chips, and graph/plain-list node ordering.
  Status values missing from the priority list are appended alphabetically.
- `Auto` is the default projection mode. It chooses the visible entity types
  from the current focus: the parent chain, the focus node, and the nearest
  visible child frontier. Selecting a new focus node re-enters this mode, so
  the graph behaves like a visual browser instead of preserving a stale manual
  layer selection.
- Disabling `Auto` exposes one checkbox dropdown per type-rank level from the
  graph traversal metadata. Each dropdown is generic and offers `All` plus the
  entity types in that rank; selecting no type in a level means that level is
  skipped while traversal still passes through it. The selected values are
  compiled into the internal enabled-type set, so report-defined graph views
  and older filtering code still use one compact representation. This is a path
  projection control, not a Gen5-specific Product/Domain/Requirement/Test UI.
- `Find node` is a global object picker. It searches the candidate text shown
  in the result list and does not filter the drawn graph while the user is
  typing. Without `Regex`, matching is plain case-insensitive substring search
  over `type name summary` with separators treated as spaces, so queries can
  cross the boundary between the type chip and the node title, for example
  `CDD Andr`. With `Regex`, matching is
  case-insensitive regular-expression search over
  `status · type · name · summary`, so a report can be searched by status or
  type as well as by name. Results start with a status chip, are ranked by the
  match position in the candidate string, and render inline highlighting when
  the match is visible in the row text.
  Choosing a result clears the query and rebuilds the graph around that focus
  node.
- `Plain list` in the graph status controls renders the current filtered object
  set as a paginated list without relationship edges. Status preview chips open
  this mode by default, so status counts can be inspected without implying a
  dependency path. Clicking any graph object leaves plain-list mode and opens
  the regular neighborhood graph around that object.
- The focus node is pinned against every filter, projection, and status, so
  clearing all statuses leaves the same one-node view instead of an empty graph
  with no focus at all. A pinned focus does not pull its own status back into
  the filter, so a status-filtered view stays exact.
- The focus node itself is always drawn, even when its type is hidden by a
  custom projection. Manual projection narrows what hangs off the focus instead
  of moving the focus. For example, product plus CDD lists the first CDD
  frontier under the product through hidden domains.
- `Shortcuts` appears only when the current focus has shortcut links.
- `Fit`, back, forward, and paging live in one control bar above the canvas.

The table of contents is flat by default. Add `toc_groups` to render it as a
grouped tree. Each item `href` must point to a section id in the rendered page,
for example `#report-top`, `#report-metrics`, `#report-table-1`, or
`#report-artifacts`. Groups are open by default; set `"open": false` to start a
large group collapsed.

Inline comments are attached to new-file line numbers in the rendered diff.
Use `range` when the comment is about several rendered new-file lines instead
of one line. The range is inclusive, uses new-file line numbers, and can be
written either as `{"start": 42, "end": 45}` or `[42, 45]`. The `line` value
remains the anchor where the comment block is rendered and must be inside the
range.

The `target` object is generated by the tool in target-refresh mode. It records
the exact rendered diff line under the comment, so a later tool can re-anchor
the comment when only line numbers move.

## Reviewer Summary

Use top-level `summary` for a short plain-text reviewer summary. Use
`summary_blocks` when the summary should read like a proof narrative with
artifact previews between paragraphs. This is useful for review reports that
need to explain why the change works, not only what changed.

Supported summary block forms are:

- A plain string, rendered as a text paragraph.
- `{"type": "text", "body": "..."}` or `{"type": "paragraph", "body": "..."}`
  for an explicit text paragraph.
- `{"type": "diagram", "diagram": "diagram-id"}` to embed a diagram preview.
- `{"type": "log", "log": "log-id"}` to embed a log preview.

Summary diagram and log previews use the same modal viewers as comment
artifacts. `diagram_focus`, `diagram_notes`, and `log_focus` are scoped to that
specific preview, so the same reusable artifact can be opened with different
highlighting from the summary, file comments, inline comments, or story.

## Story

Use the top-level `story` array when the report should guide the reader through
the review in a deliberate order. The generated report shows a sticky story
panel with `Prev` and `Next` controls. Selecting a story step scrolls to the
targeted file, diff line, or review comment. Supporting diagrams and logs stay
attached to the comments that explain them, so the story panel remains a compact
navigation route instead of becoming a second artifact index.

Each story step requires `title` and one target. Use `body` for the narrative
sentence that explains why the reader is looking at this step. Supported
targets are:

- `{"file": "path/to/file.py"}` to scroll to a changed file.
- `{"file": "path/to/file.py", "line": 42}` to scroll to a rendered new-file
  diff line.
- `{"comment": {"file": "path/to/file.py", "line": 42}}` to scroll to an
  inline review comment.
When the reader opens a diagram or log from the selected comment, the modal can
show the active story step title and body above the artifact.

## Diagrams

Comments may reference SVG diagrams through a `diagram` id. Diagrams are
declared once in the top-level `diagrams` object and can use either `svg`, a
path to a local `.svg` file relative to the comments JSON, or `svg_inline`, an
inline SVG string. The generated HTML embeds the SVG content directly, shows a
preview in the comment, and opens a modal when the preview is clicked. The
modal supports zoom buttons, a live zoom percentage, `Ctrl` + mouse wheel zoom
over the diagram, drag-to-pan with the mouse, scrolling at larger scales,
local `Ctrl` + `F` search over visible SVG text, close by backdrop click, close
by the toolbar button, and close by `Esc`.

For generated review diagrams, prefer PlantUML sources rendered to SVG under
`report/puml/`. Use draw.io entries only when the user needs editable
diagrams.net artifacts and the report should expose the local Edit workflow.

Use `diagram_focus` on a specific file-level or inline comment link when the
same reusable diagram should open with context-specific SVG text highlighted.
The focus terms are matched against visible SVG text and are applied only when
the diagram is opened from that particular comment link.

Use `diagram_notes` on a specific file-level or inline comment link when the
opened diagram needs explanatory callouts inside the SVG. Each note uses
`target` to match visible SVG text, typically an arrow label, and `text` for
the callout body. The diagram shows a small note marker next to the matched
arrow, and hovering either the marker or the arrow/label opens the full
callout. Note callouts do not react to clicks, do not make text bold on hover,
and keep the original sequence arrow above the callout overlays. If a note
target is also included in `diagram_focus`, the tool highlights the target
label and sequence arrow without drawing a focus box around that arrow label.
Automatically placed callouts stay near their target arrow instead of drifting
across the whole diagram; set explicit `x` and `y` only when the automatic
placement is not good enough.

Use `code_links` on a diagram when an important SVG arrow should open the
corresponding rendered diff code. Each link uses `target` to match visible SVG
text, usually the arrow label, plus `file` and `line` to point at a rendered
new-file line in the diff. Use `line` for the exact call or assignment that
represents the diagram arrow, and use optional `range` for the surrounding
function or block context. In the opened diagram, the matched label and
nearby arrow connector become clickable. Clicking either one opens a
scrollable code popover over the diagram. The popover shows the available
rendered diff context for that file, lightly highlights the context range,
strongly highlights the exact target line, and
can be closed without leaving or shifting the diagram. The popover is modal
inside the diagram viewer: it appears centered over a translucent backdrop,
keeps the diagram at the same scroll position, closes when the backdrop is
clicked, and renders highlighted rows as continuous full-width code lines.
Clickable arrow connectors also get an invisible rectangular hit area around
the visible arrow connector and label. Hovering any part of a code link,
including the hit area, highlights the visible arrow connector and label in
blue so the reader can see what will open before clicking. If the same arrow
has a diagram note, that note also opens on hit-area hover. When the same
label text appears more than once in a
diagram, hover and active highlighting are scoped to the specific SVG
occurrence that the reader is pointing at.
When a code link is also part of the `diagram_focus` for the currently opened
comment, the focused-comment styling wins so all arrows relevant to that
comment read as one blue group.

## Logs

Comments may reference logs through a `log` id. Logs are declared once in the
top-level `logs` object and can use either `path`, a local text file path
relative to the comments JSON, or `text_inline`, an inline log string. The
generated HTML embeds the log text directly, shows a compact preview in the
comment, and opens the clicked log in a modal. The modal search field filters
within the opened log only; `Ctrl` + `F` focuses that local search field, and
`Enter` / `Shift` + `Enter` moves through matches.

Use `log_focus` on a specific file-level or inline comment link when the same
reusable log should open with context-specific lines highlighted. The focus
terms are matched against full log lines and are applied only when the log is
opened from that particular comment link.

## Future Ideas

A future report version could offer an optional local "Ask about this
selection" assistant bridge. Keep this out of generated reports until it is
intentionally implemented.

A reasonable design would let selection-aware report UI collect selected text
plus nearby file, line, comment, diagram, or log context. A task-local server
bound only to `127.0.0.1` could receive questions through `POST`, require a
random session token, and append the first implementation's requests to a
task-local JSONL queue. A later implementation could own a separate Codex or
model subprocess and stream replies back through SSE or WebSocket. Do not
embed API keys in self-contained HTML, and do not try to write into an existing
interactive terminal session from browser JavaScript.
