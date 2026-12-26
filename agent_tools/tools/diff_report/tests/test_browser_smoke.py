from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from agent_tools.tools.diff_report.cli import main
from agent_tools.tools.diff_report.core import generate_report


def _browser() -> str | None:
    configured = os.environ.get("DIFF_REPORT_BROWSER")
    if configured:
        return configured
    for candidate in ("google-chrome", "chromium", "chromium-browser"):
        path = shutil.which(candidate)
        if path:
            return path
    return None


class BrowserHarnessTests(unittest.TestCase):
    def test_wait_for_debug_port_tolerates_an_initially_empty_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            profile_dir = Path(temp_dir)
            port_file = profile_dir / "DevToolsActivePort"
            port_file.touch()

            def publish_port(_delay: float) -> None:
                port_file.write_text("9222\n/devtools/browser/test\n", encoding="utf-8")

            with mock.patch.object(time, "sleep", side_effect=publish_port):
                port = _wait_for_debug_port(profile_dir)

        self.assertEqual(9222, port)


@unittest.skipUnless(_browser(), "Chrome-compatible browser is not available")
class BrowserSmokeTests(unittest.TestCase):
    def test_feedback_runtime_stays_dormant_until_backend_connects(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            output = root / "report.html"
            diff_path.write_text(
                "\n".join(
                    [
                        "diff --git a/app.py b/app.py",
                        "--- a/app.py",
                        "+++ b/app.py",
                        "@@ -1 +1,2 @@",
                        " keep()",
                        "+added()",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            generate_report(output_path=output, title="Lazy feedback runtime", diff_file=diff_path)
            marker = "<script>\n(function () {\n  const ports = [8765, 8766, 8767, 8768, 8769];"
            document = output.read_text(encoding="utf-8")
            self.assertIn(marker, document)
            output.write_text(
                document.replace(
                    marker,
                    '<script>window.fetch = async function () { throw new Error("offline"); };</script>\n'
                    + marker,
                    1,
                ),
                encoding="utf-8",
            )

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  await new Promise(resolve => setTimeout(resolve, 25));
                  const before = {
                    lineActions: document.querySelectorAll(".review-line-actions").length,
                    tabStops: document.querySelectorAll('.diff .num[tabindex="0"]').length,
                    tray: Boolean(document.querySelector(".review-submit-tray")),
                    diagramEditor: typeof window.codexOpenDiagramEditor,
                  };
                  const backend = {
                    port: 8765,
                    data: {capabilities: ["review_feedback", "drawio"]},
                  };
                  const threadRequests = [];
                  window.fetch = async function (url) {
                    if (!String(url).includes("/api/v1/review-threads?")) {
                      throw new Error("offline");
                    }
                    threadRequests.push(document.querySelectorAll(".review-line-actions").length);
                    return {ok: true, json: async () => ({threads: [{
                      id: "review", file: "app.py", line: 1, side: "new", status: "open",
                      messages: [{id: "comment", author: "user", body: "Review this"}],
                    }]})};
                  };
                  window.agentWorkspaceDiffFeedbackServer = backend;
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server", {
                    detail: backend,
                  }));
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const idleLineActions = document.querySelectorAll(".review-line-actions").length;
                  const gutters = [...document.querySelectorAll('.diff .num[tabindex="0"]')];
                  gutters[0].focus();
                  const firstActions = gutters[0].querySelector(".review-line-actions");
                  const keyboardFocusOpened = Boolean(firstActions);
                  firstActions.querySelector("button").focus();
                  gutters[1].dispatchEvent(new PointerEvent("pointerover", {bubbles: true}));
                  const hoverKeptFocusedActions = firstActions.parentElement === gutters[0];
                  gutters[1].focus();
                  const actionsReused = gutters[1].querySelector(".review-line-actions") === firstActions;
                  gutters[1].blur();
                  gutters[1].dispatchEvent(new PointerEvent("pointerout", {
                    bubbles: true, pointerType: "mouse", relatedTarget: document.body,
                  }));
                  const pointerExitHidActions = !document.querySelector(".review-line-actions");
                  gutters[1].dispatchEvent(new PointerEvent("pointerover", {bubbles: true}));
                  window.agentWorkspaceDiffFeedbackServer = null;
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server"));
                  const disconnectedTabStops = document.querySelectorAll('.diff .num[tabindex="0"]').length;
                  return {
                    before,
                    threadRequests,
                    idleLineActions,
                    keyboardFocusOpened,
                    hoverKeptFocusedActions,
                    actionsReused,
                    pointerExitHidActions,
                    disconnectedTabStops,
                    threadRendered: Boolean(document.querySelector(".review-thread-card")),
                    after: {
                      lineActions: document.querySelectorAll(".review-line-actions").length,
                      tray: Boolean(document.querySelector(".review-submit-tray")),
                      diagramEditor: typeof window.codexOpenDiagramEditor,
                    },
                  };
                })()""",
                await_promise=True,
                focus_emulation=True,
            )

        self.assertEqual(0, result["before"]["lineActions"], result)
        self.assertEqual(0, result["before"]["tabStops"], result)
        self.assertEqual(0, result["disconnectedTabStops"], result)
        self.assertTrue(result["pointerExitHidActions"], result)
        self.assertFalse(result["before"]["tray"], result)
        self.assertEqual("undefined", result["before"]["diagramEditor"], result)
        self.assertEqual([0], result["threadRequests"], result)
        self.assertTrue(result["threadRendered"], result)
        self.assertEqual(0, result["idleLineActions"], result)
        self.assertTrue(result["keyboardFocusOpened"], result)
        self.assertTrue(result["hoverKeptFocusedActions"], result)
        self.assertTrue(result["actionsReused"], result)
        self.assertEqual(1, result["after"]["lineActions"], result)
        self.assertTrue(result["after"]["tray"], result)
        self.assertEqual("function", result["after"]["diagramEditor"], result)

    def test_feedback_recovers_after_stall_and_reconnects_when_tab_returns(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "change.patch"
            output = root / "report.html"
            source.write_text(
                "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old()\n+new()\n",
                encoding="utf-8",
            )
            comments_path = root / "notes.json"
            comments_path.write_text(json.dumps({
                "files": {"app.py": "**File** note"},
                "inline": [{"file": "app.py", "line": 1, "body": "See `value` and **details**."}],
            }), encoding="utf-8")
            generate_report(output_path=output, title="Feedback reconnect", diff_file=source, comments_file=comments_path)
            marker = "<script>\n(function () {\n  const ports = [8765, 8766, 8767, 8768, 8769];"
            document = output.read_text(encoding="utf-8")
            self.assertIn(marker, document)
            setup = """<script>
window.__handshakeAttempts = 0;
window.__handshakeAborted = false;
window.__streams = [];
window.__tabHidden = false;
window.__reviewThreads = [{
  id: "review", file: "app.py", line: 1, side: "new", status: "open",
  delivery_status: "delivered", processing_message_id: "comment",
  destination: "codex:thread", messages: [{id: "comment", author: "user", body: "Review this"}],
}];
window.__approvalReads = 0;
Object.defineProperty(document, "hidden", {get: () => window.__tabHidden});
window.EventSource = class extends EventTarget {
  static CLOSED = 2;
  constructor() {
    super();
    this.readyState = 1;
    window.__streams.push(this);
  }
  close() { this.readyState = 2; }
};
window.fetch = async function (url, options) {
  const parsed = new URL(url);
  if (parsed.pathname === "/api/v1/review-threads") {
    return {ok: true, json: async () => ({threads: window.__reviewThreads})};
  }
  if (parsed.pathname === "/api/v1/approvals") {
    window.__approvalReads += 1;
    if (window.__approvalReads === 1) {
      await new Promise(resolve => { window.__finishApprovalRead = resolve; });
    }
    return {ok: true, json: async () => ({approvals: []})};
  }
  if (parsed.port !== "8765" || parsed.pathname !== "/api/v1/handshake") {
    throw new Error("offline");
  }
  window.__handshakeAttempts += 1;
  if (window.__handshakeAttempts === 1) {
    return {ok: true, json: () => new Promise((resolve, reject) => {
      options.signal?.addEventListener("abort", () => {
        window.__handshakeAborted = true;
        reject(options.signal.reason);
      }, {once: true});
    })};
  }
  return {ok: true, json: async () => ({
    ok: true, capabilities: ["review_feedback", "review_feedback_events", "approval_requests"],
  })};
};
</script>
"""
            output.write_text(document.replace(marker, setup + marker, 1), encoding="utf-8")

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  for (let attempt = 0; attempt < 80 && !window.agentWorkspaceDiffFeedbackServer; attempt += 1) {
                    await new Promise(resolve => setTimeout(resolve, 50));
                  }
                  const first = window.__streams[0];
                  first.dispatchEvent(new Event("ready"));
                  await new Promise(resolve => setTimeout(resolve, 0));
                  first.dispatchEvent(new MessageEvent("agent-progress", {data: JSON.stringify({
                    agent_type: "codex", session_id: "thread", status_event: "tool_started", tool_name: "test-tool",
                  })}));
                  const progress = () => document.querySelector(".review-thread-state")?.textContent || "";
                  const showedLiveProgress = progress().includes("Running test-tool");
                  const server = window.agentWorkspaceDiffFeedbackServer;
                  window.agentWorkspaceDiffFeedbackServer = null;
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server"));
                  const streamSurvivedProbeFailure = first.readyState !== EventSource.CLOSED;
                  window.agentWorkspaceDiffFeedbackServer = server;
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server"));
                  let lineControlScans = 0;
                  const queryAll = document.querySelectorAll;
                  document.querySelectorAll = function (selector) {
                    if (selector === ".review-add-button, .review-edit-button") {
                      lineControlScans += 1;
                    }
                    return queryAll.call(this, selector);
                  };
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server"));
                  document.querySelectorAll = queryAll;
                  window.__tabHidden = true;
                  document.dispatchEvent(new Event("visibilitychange"));
                  const closedWhenHidden = first?.readyState === EventSource.CLOSED;
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server", {
                    detail: window.agentWorkspaceDiffFeedbackServer,
                  }));
                  const stayedClosed = window.__streams.length === 1;
                  window.__tabHidden = false;
                  document.dispatchEvent(new Event("visibilitychange"));
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const clearedOldProgress = progress().includes("Agent is processing");
                  const priorApprovalReads = window.__approvalReads;
                  window.__finishApprovalRead();
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const approvalsRefreshed = window.__approvalReads > priorApprovalReads;
                  const reopenedWhenVisible = window.__streams.length === 2
                    && window.__streams[1].readyState !== EventSource.CLOSED;
                  window.__tabHidden = true;
                  document.dispatchEvent(new Event("visibilitychange"));
                  window.__reviewThreads = [{
                    id: "review", file: "app.py", line: 1, side: "new", status: "open",
                    code: "new()", anchor_format: "source-v1",
                    delivery_status: "answered", processing_message_id: null,
                    messages: [{
                      id: "answer", author: "assistant", body: "Finished while `hidden`.\n\n|Field|Mask|\n|---|---|\n|Guest ID|`0x0f`|\n\nNext paragraph.",
                      body_html: "<p>Finished while <code>hidden</code>.</p>"
                        + "<table><thead><tr><th>Field</th><th>Mask</th></tr></thead>"
                        + "<tbody><tr><td>Guest ID</td><td><code>0x0f</code></td></tr></tbody></table>"
                        + "<p>Next paragraph.</p>",
                    }],
                  }];
                  window.__tabHidden = false;
                  document.dispatchEvent(new Event("visibilitychange"));
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const markdown = document.querySelector(".review-thread-message.is-assistant .review-thread-markdown");
                  const table = markdown?.querySelector("table");
                  const header = table?.querySelector("th");
                  const cell = table?.querySelector("td");
                  const clipboardWrites = [];
                  Object.defineProperty(navigator, "clipboard", {value: {
                    writeText: async text => clipboardWrites.push(text),
                  }});
                  function copyRange(range, selector) {
                    const selection = window.getSelection();
                    selection.removeAllRanges();
                    selection.addRange(range);
                    const target = range.commonAncestorContainer;
                    target.dispatchEvent(new MouseEvent("contextmenu", {bubbles: true, cancelable: true}));
                    const buttons = document.querySelectorAll("[data-copy-markdown-menu]:not([hidden]) button");
                    const labels = Array.from(buttons, button => button.textContent);
                    if (labels.join("|") !== "Copy|Copy as Markdown|Copy as Markdown Quote") {
                      throw new Error("Unexpected copy menu: " + labels.join("|"));
                    }
                    const action = document.querySelector(selector);
                    if (!action.dispatchEvent(new MouseEvent("mousedown", {bubbles: true, cancelable: true}))) {
                      action.click();
                    }
                    selection.removeAllRanges();
                  }
                  const whole = document.createRange();
                  whole.selectNodeContents(markdown);
                  copyRange(whole, "[data-copy-markdown-quote-action]");
                  copyRange(whole, "[data-copy-markdown-action]");
                  const partial = document.createRange();
                  partial.selectNodeContents(cell);
                  copyRange(partial, "[data-copy-markdown-quote-action]");
                  copyRange(partial, "[data-copy-markdown-action]");
                  for (const selector of [".file-comment strong + div", ".review-comment .body > div", ".review-comment .body code"]) {
                    const note = document.createRange();
                    note.selectNodeContents(document.querySelector(selector));
                    copyRange(note, "[data-copy-markdown-action]");
                    copyRange(note, "[data-copy-markdown-quote-action]");
                  }
                  const fragment = document.createRange();
                  fragment.setStart(markdown.querySelector("p").firstChild, 9);
                  fragment.setEnd(markdown.querySelector("code").firstChild, 3);
                  copyRange(fragment, "[data-copy-markdown-action]");
                  copyRange(fragment, "[data-copy-markdown-quote-action]");
                  fragment.setStart(table.querySelector("th:last-child").firstChild, 1);
                  fragment.setEnd(cell.firstChild, 3);
                  copyRange(fragment, "[data-copy-markdown-action]");
                  copyRange(fragment, "[data-copy-markdown-quote-action]");
                  fragment.setStart(cell.firstChild, 0);
                  fragment.setEnd(markdown.querySelector("p:last-child").firstChild, 4);
                  copyRange(fragment, "[data-copy-markdown-action]");
                  markdown.insertAdjacentHTML("beforeend", "<ol><li>one</li><li><strong>two words here</strong></li></ol>");
                  const bold = markdown.querySelector("li strong").firstChild;
                  fragment.setStart(bold, 0);
                  fragment.setEnd(bold, 10);
                  copyRange(fragment, "[data-copy-markdown-action]");
                  copyRange(fragment, "[data-copy-markdown-quote-action]");
                  markdown.insertAdjacentHTML("beforeend", "<ul><li>parent<ul><li><code>x foo y</code></li></ul></li></ul>");
                  const nested = markdown.querySelector("ul li");
                  fragment.setStart(nested.firstChild, 0);
                  fragment.setEnd(nested.querySelector("code").firstChild, 6);
                  copyRange(fragment, "[data-copy-markdown-action]");
                  fragment.setStart(nested.querySelector("code").firstChild, 1);
                  copyRange(fragment, "[data-copy-markdown-action]");
                  markdown.insertAdjacentHTML("beforeend", "<p>a<code>   </code>b end</p>");
                  const spaced = markdown.lastElementChild;
                  fragment.setStart(spaced.firstChild, 0);
                  fragment.setEnd(spaced.lastChild, 1);
                  copyRange(fragment, "[data-copy-markdown-action]");
                  copyRange(fragment, "[data-copy-markdown-quote-action]");
                  const comment = document.createElement("div");
                  comment.className = "review-comment";
                  comment.innerHTML = '<div class="title">Note</div><div class="body">Details</div>';
                  document.querySelector("article.file").appendChild(comment);
                  const titleOnly = document.createRange();
                  titleOnly.selectNodeContents(comment.querySelector(".title"));
                  copyRange(titleOnly, "[data-copy-markdown-quote-action]");
                  copyRange(titleOnly, "[data-copy-markdown-action]");
                  return {
                    clipboardWrites,
                    aborted: window.__handshakeAborted,
                    port: window.agentWorkspaceDiffFeedbackServer?.port,
                    attempts: window.__handshakeAttempts,
                    closedWhenHidden,
                    stayedClosed,
                    showedLiveProgress,
                    streamSurvivedProbeFailure,
                    unchangedProbeSkippedLineControls: lineControlScans === 0,
                    clearedOldProgress,
                    reopenedWhenVisible,
                    caughtUp: document.querySelector(".review-thread-message.is-assistant")?.textContent
                      .includes("Finished while hidden."),
                    renderedMarkdown: document.querySelector(
                      ".review-thread-message.is-assistant .review-thread-markdown code"
                    )?.textContent === "hidden",
                    styledMarkdownTable: Boolean(cell && header && table.closest("table.diff")
                      && getComputedStyle(cell).paddingInlineStart === getComputedStyle(header).paddingInlineStart
                      && parseFloat(getComputedStyle(cell).paddingInlineStart) > 0
                      && getComputedStyle(cell).borderTopStyle === "solid"
                      && table.nextElementSibling.getBoundingClientRect().top > table.getBoundingClientRect().bottom),
                    approvalsRefreshed,
                  };
                })()""",
                await_promise=True,
            )

        self.assertEqual(
            [
                "### `app.py`\n\n> Finished while `hidden`.\n>\n> |Field|Mask|\n> |---|---|\n"
                "> |Guest ID|`0x0f`|\n>\n> Next paragraph.",
                "Finished while `hidden`.\n\n|Field|Mask|\n|---|---|\n"
                "|Guest ID|`0x0f`|\n\nNext paragraph.",
                "### `app.py`\n\n> Guest ID",
                "Guest ID",
                "**File** note",
                "### `app.py`\n\n> **File** note",
                "See `value` and **details**.",
                "### `app.py`\n\n> See `value` and **details**.",
                "`value`",
                "### `app.py`\n\n> `value`",
                "while `hid`",
                "### `app.py`\n\n> while `hid`",
                "ask\nGue",
                "### `app.py`\n\n> ask\n> Gue",
                "|Guest ID|`0x0f`|\n\nNext",
                "2. **two words**",
                "### `app.py`\n\n> 2. **two words**",
                "- parent\n  - `x foo `",
                "- `  foo  `",
                "a`   `b",
                "### `app.py`\n\n> a`   `b",
                "### `app.py`\n\n> **Note**",
                "**Note**",
            ],
            result["clipboardWrites"],
        )
        self.assertTrue(result["aborted"], result)
        self.assertEqual(8765, result["port"], result)
        self.assertGreaterEqual(result["attempts"], 2, result)
        for key in (
            "closedWhenHidden",
            "stayedClosed",
            "showedLiveProgress",
            "streamSurvivedProbeFailure",
            "unchangedProbeSkippedLineControls",
            "clearedOldProgress",
            "reopenedWhenVisible",
            "caughtUp",
            "renderedMarkdown",
            "styledMarkdownTable",
            "approvalsRefreshed",
        ):
            self.assertTrue(result[key], result)

    def test_report_renders_and_submits_scoped_codex_approval(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            output = root / "report.html"
            diff_path.write_text(
                "\n".join(
                    [
                        "diff --git a/app.py b/app.py",
                        "--- a/app.py",
                        "+++ b/app.py",
                        "@@ -1 +1,2 @@",
                        " keep()",
                        "+added()",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            generate_report(output_path=output, title="Approval report", diff_file=diff_path)
            marker = "<script>\n(function () {\n  const ports = [8765, 8766, 8767, 8768, 8769];"
            document = output.read_text(encoding="utf-8")
            cwd = "/workspace/" + "nested-task-" * 8
            command = f"git -C  {cwd} status --short"
            approval = {
                "token": "approval-token",
                "method": "item/commandExecution/requestApproval",
                "thread_id": "thread-1",
                "turn_id": "turn-1",
                "item_id": "item-1",
                "params": {
                    "command": command,
                    "cwd": cwd,
                    "reason": "Inspect the working tree",
                    "availableDecisions": ["accept", "decline", "cancel"],
                },
            }
            setup = f"""<script>
window.__approvalPosts = [];
window.__approval = {json.dumps(approval)};
window.__reviewThreads = [];
window.EventSource = class {{
  constructor() {{
    this.listeners = new Map();
    window.__reviewEvents = this;
  }}
  addEventListener(name, callback) {{ this.listeners.set(name, callback); }}
  close() {{}}
  emit(name, payload) {{ this.listeners.get(name)({{data: JSON.stringify(payload)}}); }}
}};
window.fetch = async function (url, options) {{
  const value = String(url);
  if (value.endsWith('/api/v1/handshake')) {{
    return {{ok: true, json: async () => ({{
      ok: true,
      capabilities: ['review_feedback', 'review_feedback_events', 'approval_requests'],
      review_feedback: {{delivery: 'agent'}}
    }})}};
  }}
  if (value.includes('/api/v1/review-threads?')) {{
    return {{ok: true, json: async () => ({{ok: true, threads: window.__reviewThreads}})}};
  }}
  if (value.includes('/api/v1/approvals?')) {{
    return {{ok: true, json: async () => ({{ok: true, approvals: [window.__approval]}})}};
  }}
  if (value.endsWith('/api/v1/approval/decision')) {{
    window.__approvalPosts.push(JSON.parse(options.body));
    return {{ok: true, json: async () => ({{ok: true}})}};
  }}
  throw new Error('unexpected fetch: ' + value);
}};
</script>
"""
            self.assertIn(marker, document)
            output.write_text(document.replace(marker, setup + marker, 1), encoding="utf-8")

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  await new Promise(resolve => setTimeout(resolve, 80));
                  const idlePanelHidden = !document.querySelector(".approval-request-panel");
                  const announcement = document.querySelector(".approval-announcement");
                  const idleAnnouncement = announcement?.textContent;
                  window.__reviewEvents.emit("agent-progress", {
                    status_event: "approval-requested",
                    approval: {...window.__approval, token: "idle-event-token", thread_id: "idle-thread"},
                  });
                  const idleEventHidden = !document.querySelector(".approval-request-panel, .approval-dialog");
                  const thread = {
                    id: "review", file: "app.py", line: 2, side: "new", status: "open",
                    delivery_status: "delivered", destination: "codex:other-thread",
                    processing_message_id: "comment",
                    messages: [{id: "comment", author: "user", body: "Review this"}],
                  };
                  async function showThread(next) {
                    window.__reviewThreads = [next];
                    window.__reviewEvents.emit("review-threads");
                    await new Promise(resolve => setTimeout(resolve, 0));
                  }
                  await showThread(thread);
                  const otherChatHidden = !document.querySelector(".approval-request-panel");
                  await showThread({...thread, destination: "codex:thread-1", delivery_status: "queued",
                    processing_message_id: null});
                  const queuedOnlyHidden = !document.querySelector(".approval-request-panel");
                  const active = {...thread, destination: "codex:thread-1"};
                  await showThread(active);
                  const snapshotUsesCardOnly = Boolean(document.querySelector(".approval-request-panel"))
                    && !document.querySelector(".approval-dialog[open]");
                  window.__reviewEvents.emit("agent-progress", {
                    status_event: "approval-resolved",
                    approval: window.__approval,
                  });
                  window.__reviewEvents.emit("agent-progress", {
                    status_event: "approval-requested",
                    approval: window.__approval,
                  });
                  const liveEventUsesCardOnly = Boolean(document.querySelector(".approval-request-panel"))
                    && !document.querySelector(".approval-dialog[open]");
                  const stableAnnouncement = !idleAnnouncement
                    && announcement === document.querySelector(".approval-announcement")
                    && announcement.textContent === "Permission request available.";
                  document.querySelector(".approval-details-button").click();
                  await showThread({...active, processing_message_id: null});
                  const finishedHidden = !document.querySelector(".approval-request-panel, .approval-dialog");
                  await showThread(active);
                  const card = document.querySelector(".approval-card");
                  const labels = Array.from(card.querySelectorAll(".approval-action"))
                    .map(node => node.textContent);
                  card.querySelector(".approval-details-button").click();
                  const dialog = document.querySelector(".approval-dialog[open]");
                  const title = document.getElementById(dialog.getAttribute("aria-labelledby"));
                  const summary = dialog.querySelector("pre.approval-summary");
                  const context = Array.from(dialog.querySelectorAll(".approval-context > div"))
                    .map(field => [field.querySelector("dt").textContent, field.querySelector("dd").textContent]);
                  const bounds = dialog.getBoundingClientRect();
                  const fitsViewport = bounds.left >= 0 && bounds.right <= innerWidth
                    && dialog.scrollWidth === dialog.clientWidth
                    && summary.scrollWidth === summary.clientWidth;
                  dialog.querySelector(".approval-action-primary").click();
                  await new Promise(resolve => setTimeout(resolve, 0));
                  return {
                    idlePanelHidden,
                    idleEventHidden,
                    otherChatHidden,
                    queuedOnlyHidden,
                    snapshotUsesCardOnly,
                    liveEventUsesCardOnly,
                    stableAnnouncement,
                    finishedHidden,
                    summary: summary.textContent,
                    title: title.textContent,
                    context,
                    labels,
                    fitsViewport,
                    posts: window.__approvalPosts,
                    dialogClosed: !document.querySelector(".approval-dialog[open]"),
                    panelRemoved: !document.querySelector(".approval-request-panel"),
                  };
                })()""",
                await_promise=True,
                viewport={"width": 360, "height": 640, "deviceScaleFactor": 1, "mobile": True},
            )

        self.assertEqual(command, result["summary"], result)
        for key in ("idlePanelHidden", "idleEventHidden", "otherChatHidden", "queuedOnlyHidden", "finishedHidden"):
            self.assertTrue(result[key], result)
        self.assertTrue(result["snapshotUsesCardOnly"], result)
        self.assertTrue(result["liveEventUsesCardOnly"], result)
        self.assertTrue(result["stableAnnouncement"], result)
        self.assertEqual("Command permission", result["title"], result)
        self.assertEqual(
            [["Reason", "Inspect the working tree"], ["Working directory", cwd]],
            result["context"],
        )
        self.assertEqual(["Allow once", "Deny", "Deny and stop turn"], result["labels"], result)
        self.assertTrue(result["fitsViewport"], result)
        self.assertTrue(result["dialogClosed"], result)
        self.assertTrue(result["panelRemoved"], result)
        self.assertEqual("approval-token", result["posts"][0]["approval_token"], result)
        self.assertEqual("accept", result["posts"][0]["action"], result)

    def test_generic_report_activates_diagram_runtime_from_general_backend(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report_json = root / "report.json"
            output = root / "report.html"
            report_json.write_text(json.dumps(_generic_report_payload()), encoding="utf-8")
            self.assertEqual(0, main(["--report-json", str(report_json), "--output", str(output)]))
            marker = "<script>\n(function () {\n  const ports = [8765, 8766, 8767, 8768, 8769];"
            bootstrap = """<script>
window.fetch = async function (url) {
  if (!String(url).endsWith("/api/v1/handshake")) {
    throw new Error("unexpected fetch: " + url);
  }
  return {
    ok: true,
    json: async function () {
      return {ok: true, workspace: "/unmatched", capabilities: ["drawio"]};
    },
  };
};
</script>
"""
            document = output.read_text(encoding="utf-8")
            self.assertIn(marker, document)
            output.write_text(document.replace(marker, bootstrap + marker, 1), encoding="utf-8")

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  for (let attempt = 0; attempt < 20; attempt += 1) {
                    if (typeof window.codexOpenDiagramEditor === "function") {
                      return {pass: true};
                    }
                    await new Promise(resolve => setTimeout(resolve, 10));
                  }
                  return {pass: false, editor: typeof window.codexOpenDiagramEditor};
                })()""",
                await_promise=True,
            )

        self.assertTrue(result.get("pass"), result)

    def test_diff_review_comment_is_composed_and_sent_from_line_gutter(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            comments_path = root / "comments.json"
            output = root / "tasks" / "sample" / "report" / "diff" / "report.html"
            diff_path.write_text(
                "\n".join(
                    [
                        "diff --git a/src/demo.py b/src/demo.py",
                        "--- a/src/demo.py",
                        "+++ b/src/demo.py",
                        "@@ -1,7 +1,7 @@",
                        " context_a",
                        "-old_value = 1",
                        "+new_value = 2",
                        " moved_target()",
                        " context_b",
                        " duplicate()",
                        " context_b",
                        " duplicate()",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            comments_path.write_text(
                json.dumps({"summary": "Review the requested behavior."}),
                encoding="utf-8",
            )
            generate_report(
                output_path=output,
                title="Review feedback browser smoke",
                diff_file=diff_path,
                comments_file=comments_path,
            )

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  await new Promise(resolve => setTimeout(resolve, 1800));
                  const workspacePath = decodeURIComponent(window.location.pathname).split("/tasks/")[0];
                  const nativeServer = {
                    port: 8765,
                    data: {
                      ok: true,
                      workspace: workspacePath,
                      capabilities: ["review_feedback", "review_feedback_events"],
                      review_feedback: {delivery: "agent"},
                    },
                  };
                  window.agentWorkspaceDiffFeedbackServer = {
                    port: 8765,
                    data: {
                      capabilities: ["review_feedback", "review_feedback_events"],
                      review_feedback: {delivery: "agent"},
                    },
                  };
                  const submissions = [];
                  const mutations = [];
                  const threadReplies = [];
                  let resolveSubmit = null;
                  let resolveThreadReply = null;
                  let resolveFirstThreadLoad = null;
                  let threadLoads = 0;
                  let queuedDeliveryCompleted = false;
                  let assistantReplyAvailable = false;
                  const eventSources = [];
                  class FakeEventSource {
                    static CLOSED = 2;
                    constructor(url) {
                      this.url = String(url);
                      this.readyState = 1;
                      this.listeners = new Map();
                      eventSources.push(this);
                    }
                    addEventListener(name, callback) {
                      this.listeners.set(name, callback);
                    }
                    close() {
                      this.readyState = FakeEventSource.CLOSED;
                    }
                    emit(name, data) {
                      const callback = this.listeners.get(name);
                      if (callback) callback({type: name, data: data || ""});
                    }
                  }
                  window.EventSource = FakeEventSource;
                  const backendIndicator = document.querySelector(
                    "[data-feedback-connection-state]"
                  );
                  let backendIndicatorMutations = 0;
                  const backendIndicatorObserver = new MutationObserver(function (records) {
                    backendIndicatorMutations += records.length;
                  });
                  backendIndicatorObserver.observe(backendIndicator, {
                    attributes: true,
                    characterData: true,
                    childList: true,
                    subtree: true,
                  });
                  window.fetch = async function (url, options) {
                    if (String(url).endsWith("/api/v1/handshake")) {
                      return {
                        ok: true,
                        status: 200,
                        json: async function () { return nativeServer.data; },
                      };
                    }
                    if (String(url).includes("/api/v1/review-threads?")) {
                      threadLoads += 1;
                      if (threadLoads === 1) {
                        return new Promise(function (resolve) {
                          resolveFirstThreadLoad = function () {
                            resolve({
                              ok: true,
                              status: 200,
                              json: async function () { return {threads: []}; },
                            });
                          };
                        });
                      }
                      const first = submissions[0];
                      const item = first && first.items[0];
                      const messages = item ? [{
                        id: "20000000-0000-4000-8000-000000000001",
                        author: "user",
                        body: item.text,
                        created_at: "2026-11-30T10:00:00+00:00",
                        destination: queuedDeliveryCompleted ? "codex:session-1" : null,
                      }, ...(assistantReplyAvailable ? [{
                        id: "20000000-0000-4000-8000-000000000002",
                        author: "assistant",
                        body: "Implemented the requested guard.",
                        created_at: "2026-11-30T10:01:00+00:00",
                      }] : []), ...threadReplies.map(function (reply, index) {
                        return {
                          id: reply.id,
                          author: "user",
                          body: reply.body,
                          created_at: `2026-11-30T10:02:0${index}+00:00`,
                          delivery_status: "delivered",
                        };
                      })] : [];
                      return {
                        ok: true,
                        status: 200,
                        json: async function () {
                          return {threads: item ? [{
                            id: "10000000-0000-4000-8000-000000000001",
                            submission_id: first.id,
                            file: item.file,
                            line: item.line,
                            side: item.side,
                            code: item.code,
                            anchor_format: item.anchor_format,
                            context_before: item.context_before,
                            context_after: item.context_after,
                            status: "open",
                            delivery_status: queuedDeliveryCompleted ? "delivered" : "queued",
                            messages,
                          }, {
                            id: "10000000-0000-4000-8000-000000000002",
                            submission_id: "30000000-0000-4000-8000-000000000001",
                            file: item.file,
                            line: 999,
                            side: item.side,
                            code: "line removed from this report",
                            anchor_format: "source-v1",
                            context_before: [],
                            context_after: [],
                            status: "open",
                            delivery_status: "delivered",
                            messages: [{...messages[0], body: "Obsolete comment"}],
                          }, {
                            id: "10000000-0000-4000-8000-000000000003",
                            submission_id: "30000000-0000-4000-8000-000000000002",
                            file: item.file,
                            line: 99,
                            side: item.side,
                            code: "moved_target()",
                            anchor_format: "source-v1",
                            context_before: ["new_value = 2"],
                            context_after: ["context_b"],
                            status: "open",
                            delivery_status: "delivered",
                            messages: [{...messages[0], body: "Moved comment"}],
                          }, {
                            id: "10000000-0000-4000-8000-000000000004",
                            submission_id: "30000000-0000-4000-8000-000000000003",
                            file: item.file,
                            line: 98,
                            side: item.side,
                            code: "moved_target()",
                            anchor_format: "source-v1",
                            context_before: [],
                            context_after: [],
                            status: "open",
                            delivery_status: "delivered",
                            messages: [{...messages[0], body: "No context comment"}],
                          }, {
                            id: "10000000-0000-4000-8000-000000000005",
                            submission_id: "30000000-0000-4000-8000-000000000004",
                            file: item.file,
                            line: 97,
                            side: item.side,
                            code: "duplicate()",
                            anchor_format: "source-v1",
                            context_before: ["context_b"],
                            context_after: [],
                            status: "open",
                            delivery_status: "delivered",
                            messages: [{...messages[0], body: "Ambiguous comment"}],
                          }] : []};
                        },
                      };
                    }
                    if (String(url).endsWith("/api/v1/review-thread")) {
                      const mutation = JSON.parse(options.body);
                      mutations.push(mutation);
                      return {
                        ok: true,
                        status: 200,
                        json: async function () {
                          return {thread: {
                            id: mutation.id,
                            status: mutation.action === "resolve" ? "resolved" : mutation.action,
                          }};
                        },
                      };
                    }
                    if (String(url).endsWith("/api/v1/review-thread/reply")) {
                      const reply = JSON.parse(options.body);
                      threadReplies.push(reply);
                      return new Promise(function (resolve) {
                        resolveThreadReply = function () {
                          resolve({
                            ok: true,
                            status: 200,
                            json: async function () {
                              return {status: "delivered", destination: "codex:session-1"};
                            },
                          });
                        };
                      });
                    }
                    if (!String(url).endsWith("/api/v1/review-feedback")) {
                      throw new Error("unexpected fetch: " + url);
                    }
                    submissions.push(JSON.parse(options.body));
                    return new Promise(function (resolve) {
                      resolveSubmit = function () {
                        resolve({
                          ok: true,
                          status: 202,
                          json: async function () {
                            return {status: "queued"};
                          },
                        });
                      };
                    });
                  };
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server", {
                    detail: window.agentWorkspaceDiffFeedbackServer,
                  }));
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const backendIndicatorMutationsAfterConnect = backendIndicatorMutations;
                  const backendIndicatorConnected = document.querySelector(
                    "[data-feedback-connection-state]"
                  ).dataset.feedbackConnectionState === "connected";
                  const fileHeaderWithoutStorySticky = getComputedStyle(
                    document.querySelector(".file-header")
                  ).position === "sticky";
                  const row = document.querySelector("tr[data-file='src/demo.py'][data-new-line='1']");
                  row?.querySelector(".num")?.focus({preventScroll: true});
                  const add = row && row.querySelector(".review-add-button");
                  const clickAdd = () => {
                    row.querySelector(".num").dispatchEvent(new PointerEvent("pointerdown", {bubbles: true}));
                    row.querySelector(".review-add-button").click();
                  };
                  if (!add) {
                    return {pass: false, reason: "line review button missing"};
                  }
                  clickAdd();
                  const input = document.querySelector(".review-editor-input");
                  const focusedBeforeServerRefresh = document.activeElement === input;
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server", {
                    detail: window.agentWorkspaceDiffFeedbackServer,
                  }));
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const backendIndicatorUpdateIsIdempotent = backendIndicatorMutations
                    === backendIndicatorMutationsAfterConnect;
                  const focusedAfterServerRefresh = document.activeElement === input;
                  const enabledAfterServerRefresh = !input.disabled;
                  const editor = input.closest(".review-editor");
                  const editorUsesAvailableWidth = editor.parentElement.clientWidth
                    - editor.getBoundingClientRect().width <= 26;
                  const minimumEditorHeight = input.getBoundingClientRect().height;
                  input.value = Array.from({length: 20}, function (_item, index) {
                    return `line ${index}`;
                  }).join("\n");
                  input.dispatchEvent(new Event("input", {bubbles: true}));
                  const maximumEditorHeight = input.getBoundingClientRect().height;
                  const editorScrollsAfterTenLines = getComputedStyle(input).overflowY === "auto";
                  input.value = "First line";
                  input.setSelectionRange(input.value.length, input.value.length);
                  const ctrlJPrevented = !input.dispatchEvent(new KeyboardEvent("keydown", {
                    key: "j", ctrlKey: true, bubbles: true, cancelable: true,
                  }));
                  const ctrlJInsertedLineBreak = input.value === "First line\n";
                  const shiftEnterPrevented = !input.dispatchEvent(new KeyboardEvent("keydown", {
                    key: "Enter", shiftKey: true, bubbles: true, cancelable: true,
                  }));
                  const shiftEnterInsertedLineBreak = input.value === "First line\n\n";
                  const ctrlEnterAllowed = input.dispatchEvent(new KeyboardEvent("keydown", {
                    key: "Enter", ctrlKey: true, bubbles: true, cancelable: true,
                  }));
                  input.value = "Please keep the old behavior.";
                  const enterSubmitted = !input.dispatchEvent(new KeyboardEvent("keydown", {
                    key: "Enter", bubbles: true, cancelable: true,
                  }));
                  const pending = document.querySelector(".review-draft-card");
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const lockedDuringSend = add.disabled
                    && document.querySelector("[data-review-action='retry-draft']").disabled;
                  clickAdd();
                  const editorOpenedDuringSend = Boolean(document.querySelector(".review-editor-row"));
                  resolveSubmit();
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const queuedLockedBeforeThreadLoad = add.disabled;
                  resolveFirstThreadLoad();
                  await new Promise(resolve => setTimeout(resolve, 50));
                  const queuedDraftHidden = !document.querySelector(".review-draft-card");
                  const queuedThreadVisible = Boolean(document.querySelector(
                    ".review-thread-card.is-current"
                  ));
                  const queuedOverviewVisible = Array.from(document.querySelectorAll(
                    ".review-thread-overview-item"
                  )).some(function (item) {
                    return item.textContent.includes("Waiting for agent");
                  });
                  const overviewInReviewNav = Boolean(document.querySelector(
                    "#review-comments [data-review-thread-overview-host] > .review-thread-overview"
                  ));
                  const queuedCreationLocked = add.disabled;
                  const queuedStatus = document.querySelector(".review-submit-status").textContent;
                  clickAdd();
                  const queuedEditorBlocked = !document.querySelector(".review-editor-row");
                  document.querySelector("[data-review-action='cancel']").click();
                  const submitted = submissions[0];
                  const currentThreadNode = document.querySelector(
                    ".review-thread-card.is-current"
                  );
                  const renderedThread = Boolean(currentThreadNode);
                  const threadHeader = currentThreadNode.querySelector(".review-thread-head");
                  const activeThreadStartsExpanded = threadHeader.getAttribute("aria-expanded") === "true";
                  threadHeader.click();
                  const activeThreadCanCollapse = getComputedStyle(
                    currentThreadNode.querySelector(".review-thread-messages")
                  ).display === "none";
                  threadHeader.click();
                  const waitingStatus = document.querySelector(
                    ".review-thread-card.is-current .review-thread-state"
                  ).textContent;
                  function stateSharesActionRow(card) {
                    const state = card.querySelector(".review-thread-actions > .review-thread-state");
                    const button = card.querySelector(".review-thread-actions > button");
                    if (!state || !button) {
                      return false;
                    }
                    const label = state.getBoundingClientRect();
                    const action = button.getBoundingClientRect();
                    return label.width > 0 && label.right < action.left
                      && label.top < action.bottom && action.top < label.bottom;
                  }
                  const waitingStateSharesActionRow = stateSharesActionRow(
                    document.querySelector(".review-thread-card.is-current")
                  );
                  const waitingStateOutsideHeader = !document.querySelector(
                    ".review-thread-card.is-current .review-thread-head .review-thread-state"
                  );
                  const waitingSpinner = Boolean(document.querySelector(
                    ".review-thread-card.is-current .review-thread-spinner"
                  ));
                  const loadsBeforeEvent = threadLoads;
                  queuedDeliveryCompleted = true;
                  eventSources[0].emit("review-threads");
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const eventTriggeredLoad = threadLoads > loadsBeforeEvent;
                  const processingStatus = document.querySelector(
                    ".review-thread-card.is-current .review-thread-state"
                  ).textContent;
                  const processingStateSharesActionRow = stateSharesActionRow(
                    document.querySelector(".review-thread-card.is-current")
                  );
                  const processingSpinner = Boolean(document.querySelector(
                    ".review-thread-card.is-current .review-thread-spinner"
                  ));
                  const processingThreadNode = document.querySelector(
                    ".review-thread-card.is-current"
                  );
                  eventSources[0].emit("agent-progress", JSON.stringify({
                    agent_type: "codex",
                    session_id: "session-1",
                    status_event: "tool_started",
                    tool_name: "Bash",
                  }));
                  const liveToolStatus = document.querySelector(
                    ".review-thread-card.is-current .review-thread-state"
                  ).textContent;
                  const liveProgressKeptThreadNode = processingThreadNode === document.querySelector(
                    ".review-thread-card.is-current"
                  );
                  assistantReplyAvailable = true;
                  eventSources[0].emit("review-threads");
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const answeredStatus = document.querySelector(
                    ".review-thread-card.is-current .review-thread-state"
                  ).textContent;
                  const answeredCard = document.querySelector(".review-thread-card.is-current");
                  const answeredStateSharesActionRow = stateSharesActionRow(answeredCard);
                  const answeredHeader = answeredCard.querySelector(".review-thread-head");
                  answeredHeader.click();
                  const collapsedAnsweredStateHidden = getComputedStyle(
                    answeredCard.querySelector(".review-thread-state")
                  ).display === "none";
                  const collapsedHeaderBounds = answeredHeader.getBoundingClientRect();
                  const collapsedActionsBounds = answeredCard.querySelector(
                    ".review-thread-actions"
                  ).getBoundingClientRect();
                  const collapsedHeaderSharesActionRow =
                    collapsedHeaderBounds.right < collapsedActionsBounds.left
                    && Math.abs(
                      collapsedHeaderBounds.top + collapsedHeaderBounds.bottom
                      - collapsedActionsBounds.top - collapsedActionsBounds.bottom
                    ) < 2;
                  answeredHeader.click();
                  const answeredSpinner = Boolean(document.querySelector(
                    ".review-thread-card.is-current .review-thread-spinner"
                  ));
                  const assistantReply = document.querySelector(
                    ".review-thread-card.is-current .review-thread-message.is-assistant"
                  ).textContent;
                  const reportContentListenerInstalled = eventSources[0].listeners.has(
                    "report-content"
                  );
                  const loadsBeforeReady = threadLoads;
                  eventSources[0].emit("ready");
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const readyTriggeredLoad = threadLoads > loadsBeforeReady;
                  document.dispatchEvent(new Event("visibilitychange"));
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const stableThreadNode = currentThreadNode === document.querySelector(
                    ".review-thread-card.is-current"
                  );
                  let reportReloads = 0;
                  document.addEventListener("agent-workspace-report-reload", function (event) {
                    reportReloads += 1;
                    event.preventDefault();
                  });
                  document.querySelector(
                    ".review-thread-card.is-current [data-review-action='open-thread-reply']"
                  ).click();
                  const threadFontSizes = () => [
                    ".review-thread-card.is-current .review-thread-head",
                    ".review-thread-card.is-current .review-thread-message.is-assistant",
                    ".review-thread-card.is-current .review-thread-state",
                    ".review-thread-card.is-current .review-thread-reply-input",
                    ".review-thread-card.is-current [data-review-action='open-thread-reply']",
                    ".review-thread-overview-preview",
                  ].map(selector => parseFloat(getComputedStyle(document.querySelector(selector)).fontSize));
                  document.querySelector("[data-text-scale-reset]").click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const defaultThreadSizes = threadFontSizes();
                  document.querySelector('[data-text-scale-step="0.1"]').click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const scaledThreadSizes = threadFontSizes();
                  document.querySelector("[data-text-scale-reset]").click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const resetThreadSizes = threadFontSizes();
                  document.querySelector(".review-thread-reply-input").value = "Unsaved reply";
                  eventSources[0].emit("report-content");
                  const reloadDeferredForDraft = reportReloads === 0
                    && document.querySelector(".review-submit-status").textContent.includes(
                      "refresh after pending edits"
                    );
                  const reportStreamClosed = eventSources[0].readyState === FakeEventSource.CLOSED;
                  document.dispatchEvent(new Event("visibilitychange"));
                  const noReconnectWhileReloadPending = eventSources.length === 1;
                  document.querySelector(
                    ".review-thread-card.is-current [data-review-action='cancel-thread-reply']"
                  ).click();
                  const reloadReleasedAfterCancel = reportReloads === 1;
                  document.querySelector(
                    ".review-thread-card.is-current [data-review-action='open-thread-reply']"
                  ).click();
                  const threadReplyInput = document.querySelector(".review-thread-reply-input");
                  const initialReplyHeight = threadReplyInput.getBoundingClientRect().height;
                  threadReplyInput.value = Array.from({length: 8}, (_, index) => `Line ${index}`).join("\n");
                  threadReplyInput.dispatchEvent(new Event("input", {bubbles: true}));
                  const grownReplyHeight = threadReplyInput.getBoundingClientRect().height;
                  const replyStyle = getComputedStyle(threadReplyInput);
                  const replyLineHeight = parseFloat(replyStyle.lineHeight);
                  const replyPadding = parseFloat(replyStyle.paddingTop) + parseFloat(replyStyle.paddingBottom);
                  let replyCaretVisible = true;
                  for (let line = 9; line <= 24; line++) {
                    threadReplyInput.dispatchEvent(new KeyboardEvent("keydown", {
                      key: "Enter", shiftKey: true, bubbles: true, cancelable: true,
                    }));
                    replyCaretVisible &&= threadReplyInput.selectionStart === threadReplyInput.value.length
                      && threadReplyInput.scrollHeight - threadReplyInput.scrollTop <= threadReplyInput.clientHeight + 1;
                  }
                  const replyScrolledAtCap = replyStyle.overflowY === "auto"
                    && threadReplyInput.scrollHeight > threadReplyInput.clientHeight
                    && Math.abs(threadReplyInput.clientHeight - replyPadding - 10 * replyLineHeight) <= 1;
                  const replyAutoGrew = grownReplyHeight > initialReplyHeight + 4 * replyLineHeight;
                  threadReplyInput.value = "";
                  threadReplyInput.dispatchEvent(new Event("input", {bubbles: true}));
                  const replyShrank = threadReplyInput.getBoundingClientRect().height < grownReplyHeight;

                  threadReplyInput.value = "Reply line";
                  threadReplyInput.setSelectionRange(
                    threadReplyInput.value.length, threadReplyInput.value.length
                  );
                  const replyCtrlJPrevented = !threadReplyInput.dispatchEvent(new KeyboardEvent(
                    "keydown",
                    {key: "j", ctrlKey: true, bubbles: true, cancelable: true}
                  ));
                  const replyCtrlJInsertedLineBreak = threadReplyInput.value === "Reply line\n";
                  const replyShiftEnterPrevented = !threadReplyInput.dispatchEvent(
                    new KeyboardEvent("keydown", {
                      key: "Enter", shiftKey: true, bubbles: true, cancelable: true,
                    })
                  );
                  const replyShiftEnterInsertedLineBreak = threadReplyInput.value
                    === "Reply line\n\n";
                  threadReplyInput.value = "Please add a regression test too.";
                  const replyEnterSubmitted = !threadReplyInput.dispatchEvent(new KeyboardEvent(
                    "keydown", {key: "Enter", bubbles: true, cancelable: true}
                  ));
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const threadReplyLockedDuringSend = threadReplyInput.disabled;
                  resolveThreadReply();
                  await new Promise(resolve => setTimeout(resolve, 50));
                  const renderedUserReply = Array.from(document.querySelectorAll(
                    ".review-thread-card.is-current .review-thread-message.is-user"
                  )).some(node => node.textContent.includes("Please add a regression test too."));
                  document.querySelector(
                    ".review-thread-card.is-current [data-review-action='resolve-thread']"
                  ).click();
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const resolvedThread = Boolean(
                    document.querySelector(".review-thread-card.is-current.is-resolved")
                  );
                  const resolvedCard = document.querySelector(
                    ".review-thread-card.is-current.is-resolved"
                  );
                  const resolvedHeader = resolvedCard.querySelector(".review-thread-head");
                  const resolvedMessages = resolvedCard.querySelector(".review-thread-messages");
                  const resolvedMessagesHidden = getComputedStyle(resolvedMessages).display === "none";
                  resolvedHeader.click();
                  const resolvedMessagesCanExpand = resolvedHeader.getAttribute("aria-expanded") === "true"
                    && getComputedStyle(resolvedMessages).display !== "none"
                    && resolvedMessages.textContent.includes("Please add a regression test too.");
                  resolvedHeader.click();
                  const resolvedStateSharesActionRow = stateSharesActionRow(resolvedCard);
                  const resolvedActions = Array.from(resolvedCard.querySelectorAll(
                    "[data-review-action]"
                  )).map(function (item) { return item.textContent; });
                  const resolvedOverviewMuted = document.querySelector(
                    ".review-thread-overview-item.is-resolved"
                  ) !== null;
                  document.querySelector(
                    ".review-thread-card.is-current [data-review-action='delete-thread']"
                  ).click();
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const deletedThread = !document.querySelector(".review-thread-card.is-current");
                  const threadReplyStatus = document.querySelector(
                    ".review-submit-status"
                  ).textContent;
                  const outdatedThread = Boolean(document.querySelector(".review-outdated-panel"));
                  const relocatedThread = Boolean(
                    document.querySelector(".review-thread-card.is-relocated")
                  );
                  const outdatedCount = document.querySelectorAll(
                    ".review-outdated-panel .review-thread-card"
                  ).length;

                  delete window.agentWorkspaceDiffFeedbackServer.data.review_feedback;
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server", {
                    detail: window.agentWorkspaceDiffFeedbackServer,
                  }));
                  clickAdd();
                  const legacyInput = document.querySelector(".review-editor-input");
                  if (!legacyInput) return {pass: false, reason: "legacy editor did not open"};
                  legacyInput.value = "Legacy backend comment";
                  document.querySelector("[data-review-action='save']").click();
                  await new Promise(resolve => setTimeout(resolve, 0));
                  resolveSubmit();
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const missingMetadataKeepsDraft = Boolean(
                    document.querySelector(".review-draft-card [data-review-action='retry-draft']")
                  );
                  const legacyRemove = document.querySelector(
                    ".review-draft-card [data-review-action='remove']"
                  );
                  if (!legacyRemove) return {pass: false, reason: "legacy draft missing"};
                  legacyRemove.click();

                  window.agentWorkspaceDiffFeedbackServer.data.review_feedback = {delivery: "queue"};
                  clickAdd();
                  const queueInput = document.querySelector(".review-editor-input");
                  if (!queueInput) return {pass: false, reason: "queue editor did not open"};
                  queueInput.value = "Queue-only comment";
                  document.querySelector("[data-review-action='save']").click();
                  await new Promise(resolve => setTimeout(resolve, 0));
                  resolveSubmit();
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const queueOnlyKeepsDraft = Boolean(
                    document.querySelector(".review-draft-card [data-review-action='retry-draft']")
                  );
                  return {
                    pass: submissions.length === 3,
                    pendingText: pending && pending.textContent,
                    file: submitted && submitted.items[0].file,
                    line: submitted && submitted.items[0].line,
                    side: submitted && submitted.items[0].side,
                    text: submitted && submitted.items[0].text,
                    hasReportToken: Boolean(submitted && submitted.report_token),
                    focusedBeforeServerRefresh,
                    focusedAfterServerRefresh,
                    enabledAfterServerRefresh,
                    backendIndicatorConnected,
                    backendIndicatorUpdateIsIdempotent,
                    fileHeaderWithoutStorySticky,
                    editorUsesAvailableWidth,
                    minimumEditorHeight,
                    maximumEditorHeight,
                    editorScrollsAfterTenLines,
                    ctrlJPrevented,
                    ctrlJInsertedLineBreak,
                    shiftEnterPrevented,
                    shiftEnterInsertedLineBreak,
                    ctrlEnterAllowed,
                    enterSubmitted,
                    lockedDuringSend,
                    editorOpenedDuringSend,
                    queuedLockedBeforeThreadLoad,
                    queuedDraftHidden,
                    queuedThreadVisible,
                    queuedOverviewVisible,
                    overviewInReviewNav,
                    queuedCreationLocked,
                    queuedEditorBlocked,
                    queuedStatus,
                    waitingStatus,
                    waitingStateSharesActionRow,
                    waitingStateOutsideHeader,
                    waitingSpinner,
                    processingStatus,
                    processingStateSharesActionRow,
                    processingSpinner,
                    liveToolStatus,
                    liveProgressKeptThreadNode,
                    answeredStatus,
                    answeredStateSharesActionRow,
                    collapsedAnsweredStateHidden,
                    collapsedHeaderSharesActionRow,
                    answeredSpinner,
                    renderedThread,
                    stableThreadNode,
                    renderedUserReply,
                    activeThreadStartsExpanded,
                    activeThreadCanCollapse,
                    replyCtrlJPrevented,
                    replyAutoGrew, replyScrolledAtCap, replyCaretVisible, replyShrank,
                    replyCtrlJInsertedLineBreak,
                    replyShiftEnterPrevented,
                    replyShiftEnterInsertedLineBreak,
                    replyEnterSubmitted,
                    threadReplyLockedDuringSend,
                    reloadDeferredForDraft,
                    reloadReleasedAfterCancel,
                    reportStreamClosed,
                    noReconnectWhileReloadPending,
                    threadReply: threadReplies[0],
                    eventTriggeredLoad,
                    reportContentListenerInstalled,
                    readyTriggeredLoad,
                    eventSourceUrl: eventSources[0] && eventSources[0].url,
                    assistantReply,
                    defaultThreadSizes,
                    scaledThreadSizes,
                    resetThreadSizes,
                    resolvedThread,
                    resolvedMessagesHidden,
                    resolvedMessagesCanExpand,
                    resolvedStateSharesActionRow,
                    resolvedActions,
                    resolvedOverviewMuted,
                    missingMetadataKeepsDraft,
                    queueOnlyKeepsDraft,
                    deletedThread,
                    mutationActions: mutations.map(item => item.action),
                    threadLoads,
                    outdatedThread,
                    relocatedThread,
                    outdatedCount,
                    status: threadReplyStatus,
                  };
                })()""",
                await_promise=True,
                focus_emulation=True,
            )

        self.assertTrue(result.get("pass"), result)
        self.assertIn("Please keep the old behavior.", result.get("pendingText", ""))
        self.assertEqual("src/demo.py", result.get("file"))
        self.assertEqual(1, result.get("line"))
        self.assertEqual("new", result.get("side"))
        self.assertEqual("Please keep the old behavior.", result.get("text"))
        self.assertTrue(result.get("hasReportToken"), result)
        self.assertTrue(result.get("focusedBeforeServerRefresh"), result)
        self.assertTrue(result.get("focusedAfterServerRefresh"), result)
        self.assertTrue(result.get("enabledAfterServerRefresh"), result)
        self.assertTrue(result.get("backendIndicatorConnected"), result)
        self.assertTrue(result.get("backendIndicatorUpdateIsIdempotent"), result)
        self.assertTrue(result.get("fileHeaderWithoutStorySticky"), result)
        self.assertTrue(result.get("editorUsesAvailableWidth"), result)
        self.assertGreaterEqual(result.get("minimumEditorHeight", 0), 100)
        self.assertLessEqual(result.get("maximumEditorHeight", 999), 260)
        self.assertTrue(result.get("editorScrollsAfterTenLines"), result)
        self.assertTrue(result.get("ctrlJPrevented"), result)
        self.assertTrue(result.get("ctrlJInsertedLineBreak"), result)
        self.assertTrue(result.get("shiftEnterPrevented"), result)
        self.assertTrue(result.get("shiftEnterInsertedLineBreak"), result)
        self.assertTrue(result.get("ctrlEnterAllowed"), result)
        self.assertTrue(result.get("enterSubmitted"), result)
        self.assertTrue(result.get("lockedDuringSend"), result)
        self.assertFalse(result.get("editorOpenedDuringSend"), result)
        self.assertFalse(result.get("queuedLockedBeforeThreadLoad"), result)
        self.assertTrue(result.get("queuedDraftHidden"), result)
        self.assertTrue(result.get("queuedThreadVisible"), result)
        self.assertTrue(result.get("queuedOverviewVisible"), result)
        self.assertTrue(result.get("overviewInReviewNav"), result)
        self.assertFalse(result.get("queuedCreationLocked"), result)
        self.assertFalse(result.get("queuedEditorBlocked"), result)
        self.assertIn("automatic delivery", result.get("queuedStatus", ""))
        self.assertEqual("Waiting for agent", result.get("waitingStatus"))
        self.assertTrue(result.get("waitingStateSharesActionRow"), result)
        self.assertTrue(result.get("waitingStateOutsideHeader"), result)
        self.assertTrue(result.get("waitingSpinner"), result)
        self.assertEqual("Agent is processing", result.get("processingStatus"))
        self.assertTrue(result.get("processingStateSharesActionRow"), result)
        self.assertTrue(result.get("processingSpinner"), result)
        self.assertEqual("Running Bash", result.get("liveToolStatus"), result)
        self.assertTrue(result.get("liveProgressKeptThreadNode"), result)
        self.assertEqual("Answered", result.get("answeredStatus"))
        self.assertTrue(result.get("answeredStateSharesActionRow"), result)
        self.assertTrue(result.get("collapsedAnsweredStateHidden"), result)
        self.assertTrue(result.get("collapsedHeaderSharesActionRow"), result)
        self.assertFalse(result.get("answeredSpinner"), result)
        self.assertEqual(result["defaultThreadSizes"], result["resetThreadSizes"])
        for default_size, scaled_size in zip(result["defaultThreadSizes"], result["scaledThreadSizes"]):
            self.assertAlmostEqual(default_size * 1.1, scaled_size, places=2)
        self.assertTrue(result.get("renderedThread"), result)
        self.assertFalse(result.get("stableThreadNode"), result)
        self.assertTrue(result.get("renderedUserReply"), result)
        self.assertTrue(result.get("activeThreadStartsExpanded"), result)
        self.assertTrue(result.get("activeThreadCanCollapse"), result)
        self.assertTrue(result.get("replyCtrlJPrevented"), result)
        self.assertTrue(result.get("replyAutoGrew"), result)
        self.assertTrue(result.get("replyScrolledAtCap"), result)
        self.assertTrue(result.get("replyCaretVisible"), result)
        self.assertTrue(result.get("replyShrank"), result)
        self.assertTrue(result.get("replyCtrlJInsertedLineBreak"), result)
        self.assertTrue(result.get("replyShiftEnterPrevented"), result)
        self.assertTrue(result.get("replyShiftEnterInsertedLineBreak"), result)
        self.assertTrue(result.get("replyEnterSubmitted"), result)
        self.assertTrue(result.get("threadReplyLockedDuringSend"), result)
        self.assertTrue(result.get("reloadDeferredForDraft"), result)
        self.assertTrue(result.get("reloadReleasedAfterCancel"), result)
        self.assertTrue(result.get("reportStreamClosed"), result)
        self.assertTrue(result.get("noReconnectWhileReloadPending"), result)
        self.assertEqual(
            "Please add a regression test too.",
            result.get("threadReply", {}).get("body"),
        )
        self.assertTrue(result.get("eventTriggeredLoad"), result)
        self.assertTrue(result.get("reportContentListenerInstalled"), result)
        self.assertTrue(result.get("readyTriggeredLoad"), result)
        self.assertIn("/api/v1/review-events?", result.get("eventSourceUrl", ""))
        self.assertIn("Implemented the requested guard.", result.get("assistantReply", ""))
        self.assertTrue(result.get("resolvedThread"), result)
        self.assertTrue(result.get("resolvedMessagesHidden"), result)
        self.assertTrue(result.get("resolvedMessagesCanExpand"), result)
        self.assertTrue(result.get("resolvedStateSharesActionRow"), result)
        self.assertEqual(["Reopen", "Delete"], result.get("resolvedActions"), result)
        self.assertTrue(result.get("resolvedOverviewMuted"), result)
        self.assertTrue(result.get("deletedThread"), result)
        self.assertTrue(result.get("missingMetadataKeepsDraft"), result)
        self.assertTrue(result.get("queueOnlyKeepsDraft"), result)
        self.assertEqual(["resolve", "delete"], result.get("mutationActions"))
        self.assertGreaterEqual(result.get("threadLoads", 0), 4)
        self.assertTrue(result.get("outdatedThread"), result)
        self.assertTrue(result.get("relocatedThread"), result)
        self.assertEqual(3, result.get("outdatedCount"), result)
        self.assertEqual("Thread reply sent", result.get("status"))

    def test_diff_review_comment_can_target_multiple_line_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            output = root / "tasks" / "sample" / "report" / "diff" / "report.html"
            diff_path.write_text(
                "\n".join(
                    [
                        "diff --git a/src/demo.py b/src/demo.py",
                        "--- a/src/demo.py",
                        "+++ b/src/demo.py",
                        "@@ -1,5 +1,5 @@",
                        " one()",
                        " two()",
                        "     three()",
                        " four()",
                        " five()",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            generate_report(
                output_path=output,
                title="Multi-block review browser smoke",
                diff_file=diff_path,
            )

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  await new Promise(resolve => setTimeout(resolve, 1800));
                  window.agentWorkspaceDiffFeedbackServer = {
                    port: 8765,
                    data: {capabilities: ["review_feedback"]},
                  };
                  let submission = null;
                  let threadLoads = 0;
                  window.fetch = async function (url, options) {
                    if (String(url).endsWith("/api/v1/review-feedback")) {
                      submission = JSON.parse(options.body);
                      return {
                        ok: true,
                        status: 200,
                        json: async function () { return {status: "delivered"}; },
                      };
                    }
                    if (String(url).includes("/api/v1/review-threads?")) {
                      threadLoads += 1;
                      return {
                        ok: true,
                        status: 200,
                        json: async function () { return {threads: submission ? [{
                          id: "10000000-0000-4000-8000-000000000010",
                          submission_id: submission.id,
                          file: submission.items[0].file,
                          line: submission.items[0].line,
                          side: submission.items[0].side,
                          code: submission.items[0].code,
                          anchor_format: submission.items[0].anchor_format,
                          context_before: submission.items[0].context_before,
                          context_after: submission.items[0].context_after,
                          targets: submission.items[0].targets,
                          status: "open",
                          delivery_status: "delivered",
                          messages: [{
                            id: "20000000-0000-4000-8000-000000000010",
                            author: "user",
                            body: submission.items[0].text,
                            created_at: "2026-12-01T10:00:00+00:00",
                          }],
                        }] : []}; },
                      };
                    }
                    throw new Error(`unexpected fetch: ${url}`);
                  };
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server"));
                  const newNumber = function (line) {
                    return document.querySelector(
                      `tr[data-new-line='${line}'] > .num:nth-child(2)`
                    );
                  };
                  const oldNumber = function (line) {
                    return document.querySelector(
                      `tr[data-old-line='${line}'] > .num:nth-child(1)`
                    );
                  };
                  const mouse = function (node, type, init) {
                    return node.dispatchEvent(new MouseEvent(type, {
                      bubbles: true,
                      cancelable: true,
                      button: 0,
                      ...init,
                    }));
                  };
                  const key = function (node, value, init) {
                    return node.dispatchEvent(new KeyboardEvent("keydown", {
                      bubbles: true,
                      cancelable: true,
                      key: value,
                      ...init,
                    }));
                  };
                  const genericDownAccepted = mouse(
                    newNumber(1), "mousedown", {ctrlKey: true, buttons: 1}
                  );
                  mouse(newNumber(1), "mouseup", {ctrlKey: true, buttons: 0});
                  const genericTrayHidden = document.querySelector(
                    ".review-selection-tray"
                  ).hidden;
                  window.agentWorkspaceDiffFeedbackServer.data.capabilities.push(
                    "review_feedback_multi_target"
                  );
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server"));
                  mouse(newNumber(1), "mousedown", {ctrlKey: true, buttons: 1});
                  mouse(newNumber(1), "mouseup", {ctrlKey: true, buttons: 0});
                  mouse(newNumber(2), "mousedown", {buttons: 1});
                  mouse(newNumber(2), "mouseup", {buttons: 0});
                  const plainClickCleared = document.querySelector(
                    ".review-selection-tray"
                  ).hidden;
                  const lineControl = function (line, selector = ".review-add-button") {
                    const number = oldNumber(line);
                    number.dispatchEvent(new PointerEvent("pointerdown", {bubbles: true}));
                    return number.querySelector(selector);
                  };
                  const plainAction = lineControl(3);
                  mouse(plainAction, "mousedown", {buttons: 1});
                  mouse(plainAction, "mouseup", {buttons: 0});
                  mouse(plainAction, "click", {buttons: 0});
                  const plainActionClickWorks = Boolean(document.querySelector(
                    ".review-editor"
                  ));
                  document.querySelector("[data-review-action='cancel']").click();
                  key(
                    oldNumber(1),
                    " ",
                    {ctrlKey: true}
                  );
                  key(
                    oldNumber(2),
                    " ",
                    {ctrlKey: true}
                  );
                  const keyboardSelectionSummary = document.querySelector(
                    ".review-selection-summary"
                  ).textContent;
                  document.querySelector("[data-review-action='clear-selection']").click();
                  mouse(newNumber(2), "mousedown", {buttons: 1});
                  window.dispatchEvent(new Event("blur"));
                  const blurClearedDrag = !document.documentElement.classList.contains(
                    "review-range-dragging"
                  );
                  const blurClearedPreview = !document.querySelector(
                    ".is-review-range-preview"
                  );
                  mouse(newNumber(2), "mousedown", {buttons: 1});
                  document.dispatchEvent(new MouseEvent("mouseleave"));
                  const mouseleaveClearedDrag = !document.documentElement.classList.contains(
                    "review-range-dragging"
                  );
                  const mouseleaveClearedPreview = !document.querySelector(
                    ".is-review-range-preview"
                  );
                  lineControl(3, ".review-edit-button").click();
                  const singleLineSuggestion = document.querySelector(
                    ".review-editor-input"
                  ).value;
                  document.querySelector("[data-review-action='cancel']").click();
                  mouse(oldNumber(1), "mousedown", {ctrlKey: true, buttons: 1});
                  mouse(oldNumber(1), "mouseup", {ctrlKey: true, buttons: 0});
                  mouse(newNumber(2), "mousedown", {ctrlKey: true, buttons: 1});
                  mouse(newNumber(2), "mouseup", {ctrlKey: true, buttons: 0});
                  const draggedAction = lineControl(4);
                  draggedAction.focus();
                  mouse(draggedAction, "mousedown", {buttons: 1});
                  mouse(newNumber(5), "mouseover", {buttons: 1});
                  const dragClassSet = document.documentElement.classList.contains(
                    "review-range-dragging"
                  );
                  const visibleActionsDuringDrag = Array.from(document.querySelectorAll(
                    ".review-line-actions"
                  )).filter(function (actions) {
                    return getComputedStyle(actions).opacity !== "0";
                  }).length;
                  const previewCellsDuringDrag = document.querySelectorAll(
                    ".num.is-review-range-preview"
                  ).length;
                  const previewCellBoxShadow = getComputedStyle(
                    document.querySelector(".num.is-review-range-preview")
                  ).boxShadow;
                  const actionsInLeftGutter = draggedAction.closest(".num")
                    === oldNumber(4);
                  mouse(newNumber(5), "mouseup", {buttons: 0});
                  mouse(draggedAction, "click", {buttons: 0});
                  const draggedActionClickSuppressed = !document.querySelector(
                    ".review-editor"
                  );
                  const dragClassCleared = !document.documentElement.classList.contains(
                    "review-range-dragging"
                  );
                  const actionFocusCleared = !document.activeElement.closest(
                    ".review-line-actions"
                  );
                  const selectedSummary = document.querySelector(
                    ".review-selection-summary"
                  ).textContent;
                  const selectedCells = document.querySelectorAll(
                    ".num.is-review-range"
                  ).length;
                  document.querySelector("[data-review-action='suggest-selection']").click();
                  const suggestionInput = document.querySelector(".review-editor-input");
                  const multiBlockSuggestion = suggestionInput.value;
                  const suggestionFontSize = getComputedStyle(suggestionInput).fontSize;
                  const suggestionFontFamily = getComputedStyle(suggestionInput).fontFamily;
                  const suggestionUsesCodeFont = suggestionInput.closest(
                    ".review-editor"
                  ).classList.contains("is-code-suggestion");
                  document.querySelector("[data-review-action='cancel']").click();
                  mouse(newNumber(1), "mousedown", {ctrlKey: true, buttons: 1});
                  mouse(newNumber(1), "mouseup", {ctrlKey: true, buttons: 0});
                  mouse(newNumber(2), "mousedown", {ctrlKey: true, buttons: 1});
                  mouse(newNumber(2), "mouseup", {ctrlKey: true, buttons: 0});
                  mouse(newNumber(4), "mousedown", {buttons: 1});
                  mouse(newNumber(5), "mouseover", {buttons: 1});
                  mouse(newNumber(5), "mouseup", {buttons: 0});
                  lineControl(5).click();
                  const editorLocation = document.querySelector(
                    ".review-editor-location"
                  ).textContent;
                  const editorTargetRows = document.querySelectorAll(
                    "tr.is-review-editor-target"
                  ).length;
                  const input = document.querySelector(".review-editor-input");
                  input.value = "Review both blocks together.";
                  window.agentWorkspaceDiffFeedbackServer.data.capabilities = ["review_feedback"];
                  document.querySelector("[data-review-action='save']").click();
                  const pendingLocation = document.querySelector(
                    ".review-draft-head strong"
                  ).textContent;
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const downgradeBlocked = !submission && document.querySelector(
                    ".review-submit-status"
                  ).textContent.includes("no longer supports line ranges");
                  window.agentWorkspaceDiffFeedbackServer.data.capabilities.push(
                    "review_feedback_multi_target"
                  );
                  document.querySelector("[data-review-action='retry-draft']").click();
                  for (let attempt = 0; attempt < 50 && !submission; attempt += 1) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  for (
                    let attempt = 0;
                    attempt < 50 && !document.querySelector(".review-thread-card.is-current");
                    attempt += 1
                  ) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  return {
                    selectedSummary,
                    dragClassSet,
                    dragClassCleared,
                    actionFocusCleared,
                    visibleActionsDuringDrag,
                    previewCellsDuringDrag,
                    previewCellBoxShadow,
                    actionsInLeftGutter,
                    draggedActionClickSuppressed,
                    selectedCells,
                    genericDownAccepted,
                    genericTrayHidden,
                    plainClickCleared,
                    plainActionClickWorks,
                    keyboardSelectionSummary,
                    blurClearedDrag,
                    blurClearedPreview,
                    mouseleaveClearedDrag,
                    mouseleaveClearedPreview,
                    singleLineSuggestion,
                    multiBlockSuggestion,
                    suggestionFontSize,
                    suggestionFontFamily,
                    suggestionUsesCodeFont,
                    downgradeBlocked,
                    editorLocation,
                    editorTargetRows,
                    pendingLocation,
                    highlighted: document.querySelectorAll(".num.is-review-range").length,
                    anchoredRows: document.querySelectorAll(
                      ".code.has-review-thread-target"
                    ).length,
                    threadLocation: (
                      document.querySelector(".review-thread-card.is-current strong") || {}
                    ).textContent || "",
                    status: document.querySelector(".review-submit-status").textContent,
                    threadLoads,
                    item: submission && submission.items[0],
                  };
                })()""",
                await_promise=True,
            )

        self.assertEqual("2 selected blocks", result.get("selectedSummary"), result)
        self.assertTrue(result.get("dragClassSet"), result)
        self.assertTrue(result.get("dragClassCleared"), result)
        self.assertTrue(result.get("actionFocusCleared"), result)
        self.assertEqual(0, result.get("visibleActionsDuringDrag"), result)
        self.assertEqual(4, result.get("previewCellsDuringDrag"), result)
        self.assertEqual("none", result.get("previewCellBoxShadow"), result)
        self.assertTrue(result.get("actionsInLeftGutter"), result)
        self.assertTrue(result.get("draggedActionClickSuppressed"), result)
        self.assertEqual(8, result.get("selectedCells"), result)
        self.assertTrue(result.get("genericDownAccepted"), result)
        self.assertTrue(result.get("genericTrayHidden"), result)
        self.assertTrue(result.get("plainClickCleared"), result)
        self.assertTrue(result.get("plainActionClickWorks"), result)
        self.assertEqual("1 selected block", result.get("keyboardSelectionSummary"), result)
        self.assertTrue(result.get("blurClearedDrag"), result)
        self.assertTrue(result.get("blurClearedPreview"), result)
        self.assertTrue(result.get("mouseleaveClearedDrag"), result)
        self.assertTrue(result.get("mouseleaveClearedPreview"), result)
        self.assertEqual("    three()", result.get("singleLineSuggestion"), result)
        self.assertEqual(
            "one()\ntwo()\n...\nfour()\nfive()",
            result.get("multiBlockSuggestion"),
            result,
        )
        self.assertEqual("16px", result.get("suggestionFontSize"), result)
        self.assertIn("Cascadia Mono", result.get("suggestionFontFamily", ""), result)
        self.assertTrue(result.get("suggestionUsesCodeFont"), result)
        self.assertTrue(result.get("downgradeBlocked"), result)
        self.assertIn("src/demo.py:1-2", result.get("editorLocation", ""))
        self.assertIn("src/demo.py:4-5", result.get("editorLocation", ""))
        self.assertEqual(4, result.get("editorTargetRows"), result)
        self.assertIn("src/demo.py:1-2", result.get("pendingLocation", ""))
        self.assertEqual(0, result.get("highlighted"), result)
        self.assertEqual(4, result.get("anchoredRows"), result)
        self.assertIn("src/demo.py:1-2", result.get("threadLocation", ""))
        self.assertIn("src/demo.py:4-5", result.get("threadLocation", ""))
        item = result.get("item") or {}
        self.assertEqual("Review both blocks together.", item.get("text"))
        self.assertEqual(
            [(1, 2, "one()\ntwo()"), (4, 5, "four()\nfive()")],
            [
                (target.get("line"), target.get("end_line"), target.get("code"))
                for target in item.get("targets", [])
            ],
        )

    def test_diff_review_drag_treats_old_and_new_gutters_as_visual_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            output = root / "tasks" / "sample" / "report" / "diff" / "report.html"
            diff_path.write_text(
                "\n".join(
                    [
                        "diff --git a/src/demo.py b/src/demo.py",
                        "--- a/src/demo.py",
                        "+++ b/src/demo.py",
                        "@@ -1,4 +1,5 @@",
                        " context_before()",
                        "-old_one()",
                        "-old_two()",
                        "+new_one()",
                        "+new_two()",
                        "+new_three()",
                        " context_after()",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            generate_report(
                output_path=output,
                title="Mixed gutter review browser smoke",
                diff_file=diff_path,
            )

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  await new Promise(resolve => setTimeout(resolve, 1800));
                  window.agentWorkspaceDiffFeedbackServer = {
                    port: 8765,
                    data: {
                      capabilities: ["review_feedback", "review_feedback_multi_target"],
                    },
                  };
                  window.fetch = async function (url) {
                    if (String(url).includes("/api/v1/review-threads?")) {
                      return {
                        ok: true,
                        status: 200,
                        json: async function () { return {threads: []}; },
                      };
                    }
                    throw new Error(`unexpected fetch: ${url}`);
                  };
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server"));
                  const oldStart = document.querySelector(
                    "tr[data-old-line='2'] > .num:nth-child(1)"
                  );
                  const firstAddition = document.querySelector(
                    "tr.add[data-new-line='2']"
                  );
                  const newEnd = document.querySelector(
                    "tr[data-new-line='4'] > .num:nth-child(2)"
                  );
                  const additionGutter = firstAddition.querySelector(":scope > .num");
                  additionGutter.focus({preventScroll: true});
                  const additionButton = firstAddition.querySelector(".review-add-button");
                  const mouse = function (node, type, init) {
                    node.dispatchEvent(new MouseEvent(type, {
                      bubbles: true,
                      cancelable: true,
                      button: 0,
                      ...init,
                    }));
                  };
                  const additionActionsInLeftGutter = additionButton.closest(".num")
                    === firstAddition.querySelector(":scope > .num");
                  additionButton.dispatchEvent(new KeyboardEvent("keydown", {
                    bubbles: true,
                    cancelable: true,
                    key: " ",
                    ctrlKey: true,
                  }));
                  const additionKeyboardSelectionWorks = document.querySelector(
                    ".review-selection-summary"
                  ).textContent.includes("Choose the second line");
                  document.querySelector("[data-review-action='clear-selection']").click();
                  const nativeDocumentQuerySelectorAll = document.querySelectorAll.bind(
                    document
                  );
                  let visualRowDiscoveryQueries = 0;
                  let previewContextQueries = 0;
                  document.querySelectorAll = function (selector) {
                    if (/\[data-(new|old)-line\]$/.test(String(selector))) {
                      previewContextQueries += 1;
                    }
                    if (/^tr\[data-file="[^"]+"\]$/.test(String(selector))) {
                      visualRowDiscoveryQueries += 1;
                    }
                    return nativeDocumentQuerySelectorAll(selector);
                  };
                  oldStart.dispatchEvent(new PointerEvent("pointerdown", {bubbles: true}));
                  const startButton = oldStart.querySelector(".review-add-button");
                  mouse(startButton, "mousedown", {buttons: 1});
                  mouse(firstAddition.querySelector(":scope > .num:nth-child(2)"), "mouseover", {
                    buttons: 1,
                  });
                  mouse(newEnd, "mouseover", {buttons: 1});
                  mouse(firstAddition.nextElementSibling.querySelector(
                    ":scope > .num:nth-child(2)"
                  ), "mouseover", {buttons: 1});
                  mouse(newEnd, "mouseover", {buttons: 1});
                  const previewCells = document.querySelectorAll(
                    ".num.is-review-range-preview"
                  ).length;
                  document.querySelectorAll = nativeDocumentQuerySelectorAll;
                  mouse(newEnd, "mouseup", {buttons: 0});
                  mouse(startButton, "click", {buttons: 0});
                  const selectedCells = document.querySelectorAll(
                    ".num.is-review-range"
                  ).length;
                  const summary = document.querySelector(
                    ".review-selection-summary"
                  ).textContent;
                  document.querySelector(
                    "[data-review-action='comment-selection']"
                  ).click();
                  const editorRow = document.querySelector(".review-editor-row");
                  return {
                    previewCells,
                    visualRowDiscoveryQueries,
                    previewContextQueries,
                    additionActionsInLeftGutter,
                    additionKeyboardSelectionWorks,
                    selectedCells,
                    summary,
                    editorTargetRows: document.querySelectorAll(
                      "tr.is-review-editor-target"
                    ).length,
                    targets: editorRow._reviewTargets.map(function (target) {
                      return {
                        side: target.side,
                        line: target.line,
                        endLine: target.end_line,
                        code: target.code,
                      };
                    }),
                  };
                })()""",
                await_promise=True,
                focus_emulation=True,
            )

        self.assertEqual(10, result.get("previewCells"), result)
        self.assertEqual(1, result.get("visualRowDiscoveryQueries"), result)
        self.assertEqual(0, result.get("previewContextQueries"), result)
        self.assertTrue(result.get("additionActionsInLeftGutter"), result)
        self.assertTrue(result.get("additionKeyboardSelectionWorks"), result)
        self.assertEqual(10, result.get("selectedCells"), result)
        self.assertEqual("2 selected blocks", result.get("summary"), result)
        self.assertEqual(5, result.get("editorTargetRows"), result)
        self.assertEqual(
            [
                {
                    "side": "old",
                    "line": 2,
                    "endLine": 3,
                    "code": "old_one()\nold_two()",
                },
                {
                    "side": "new",
                    "line": 2,
                    "endLine": 4,
                    "code": "new_one()\nnew_two()\nnew_three()",
                },
            ],
            result.get("targets"),
        )

    def test_diff_review_ranges_respect_hunks_and_classify_stale_anchors(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            output = root / "tasks" / "sample" / "report" / "diff" / "report.html"
            diff_path.write_text(
                "\n".join(
                    [
                        "diff --git a/src/demo.py b/src/demo.py",
                        "--- a/src/demo.py",
                        "+++ b/src/demo.py",
                        "@@ -1,2 +1,2 @@",
                        " duplicate()",
                        " anchor()",
                        "@@ -10,2 +10,2 @@",
                        " foreign_context()",
                        " duplicate()",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            generate_report(
                output_path=output,
                title="Review anchor lifecycle browser smoke",
                diff_file=diff_path,
            )

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  await new Promise(resolve => setTimeout(resolve, 1800));
                  window.agentWorkspaceDiffFeedbackServer = {
                    port: 8765,
                    data: {
                      capabilities: ["review_feedback", "review_feedback_multi_target"],
                    },
                  };
                  let submission = null;
                  const target = function (line, code, before, endLine) {
                    return {
                      file: "src/demo.py",
                      line,
                      end_line: endLine || line,
                      side: "new",
                      code,
                      anchor_format: "source-v1",
                      context_before: before || [],
                      context_after: [],
                    };
                  };
                  const thread = function (id, targets, body) {
                    return {
                      id,
                      submission_id: `submission-${id}`,
                      ...targets[0],
                      targets,
                      status: "open",
                      delivery_status: "delivered",
                      messages: [{
                        id: `message-${id}`,
                        author: "user",
                        body,
                        created_at: "2026-12-01T10:00:00+00:00",
                      }],
                    };
                  };
                  const fixtures = [
                    thread("relocated", [
                      target(99, "duplicate()", ["foreign_context()"]),
                    ], "Relocated duplicate"),
                    thread("partial", [
                      target(2, "anchor()"),
                      target(50, "removed_block()"),
                    ], "Partially stale targets"),
                    thread("outdated", [
                      target(60, "gone_one()"),
                      target(70, "gone_two()"),
                    ], "Fully stale targets"),
                  ];
                  fixtures[1].status = "resolved";
                  window.fetch = async function (url, options) {
                    if (String(url).includes("/api/v1/review-threads?")) {
                      return {
                        ok: true,
                        status: 200,
                        json: async function () { return {threads: fixtures}; },
                      };
                    }
                    if (String(url).endsWith("/api/v1/review-feedback")) {
                      submission = JSON.parse(options.body);
                      return {
                        ok: true,
                        status: 200,
                        json: async function () { return {status: "delivered"}; },
                      };
                    }
                    throw new Error(`unexpected fetch: ${url}`);
                  };
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server"));
                  for (
                    let attempt = 0;
                    attempt < 50 && !document.querySelector(".review-thread-card.is-partial");
                    attempt += 1
                  ) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  const newNumber = function (line) {
                    return document.querySelector(
                      `tr[data-new-line='${line}'] > .num:nth-child(2)`
                    );
                  };
                  const mouse = function (node, type, init) {
                    node.dispatchEvent(new MouseEvent(type, {
                      bubbles: true,
                      cancelable: true,
                      button: 0,
                      ...init,
                    }));
                  };
                  mouse(newNumber(1), "mousedown", {buttons: 1});
                  mouse(newNumber(2), "mouseover", {buttons: 1});
                  mouse(newNumber(2), "mouseup", {buttons: 0});
                  document.querySelector("[data-review-action='comment-selection']").click();
                  document.querySelector(".review-editor-input").value = "Check hunk context.";
                  window.agentWorkspaceDiffFeedbackServer.data.capabilities = ["review_feedback"];
                  document.querySelector("[data-review-action='save']").click();
                  await new Promise(resolve => setTimeout(resolve, 0));
                  const rangeDowngradeBlocked = !submission && document.querySelector(
                    ".review-submit-status"
                  ).textContent.includes("no longer supports line ranges");
                  window.agentWorkspaceDiffFeedbackServer.data.capabilities.push(
                    "review_feedback_multi_target"
                  );
                  document.querySelector("[data-review-action='retry-draft']").click();
                  for (let attempt = 0; attempt < 50 && !submission; attempt += 1) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  for (
                    let attempt = 0;
                    attempt < 50 && document.querySelector("[data-review-action='retry-draft']");
                    attempt += 1
                  ) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  const overviewItems = Array.from(document.querySelectorAll(
                    ".review-thread-overview-item"
                  ));
                  const partialOverview = overviewItems.find(function (item) {
                    return item.querySelector(".review-thread-overview-status")
                      .textContent.includes("Partially outdated");
                  });
                  partialOverview.click();
                  return {
                    relocated: Boolean(document.querySelector(".review-thread-card.is-relocated")),
                    partial: Boolean(document.querySelector(".review-thread-card.is-partial")),
                    outdated: document.querySelectorAll(
                      ".review-outdated-panel .review-thread-card.is-outdated"
                    ).length,
                    partialLabel: (
                      document.querySelector(".review-thread-card.is-partial strong") || {}
                    ).textContent || "",
                    rangeDowngradeBlocked,
                    contextAfter: submission.items[0].targets[0].context_after,
                    overviewCount: overviewItems.length,
                    overviewText: overviewItems.map(function (item) {
                      return item.textContent;
                    }).join("\n"),
                    overviewChips: overviewItems.map(function (item) {
                      return Array.from(item.querySelectorAll(
                        ".review-thread-overview-chip"
                      )).map(function (chip) { return chip.textContent; });
                    }),
                    overviewOrder: overviewItems.map(function (item) {
                      return item.dataset.reviewThreadId;
                    }),
                    resolvedOverviewGrey: partialOverview.classList.contains("is-resolved"),
                    focusedPartial: document.activeElement.classList.contains("is-partial"),
                  };
                })()""",
                await_promise=True,
            )

        self.assertTrue(result.get("relocated"), result)
        self.assertTrue(result.get("partial"), result)
        self.assertEqual(1, result.get("outdated"), result)
        self.assertIn("Partially outdated", result.get("partialLabel", ""))
        self.assertTrue(result.get("rangeDowngradeBlocked"), result)
        self.assertEqual([], result.get("contextAfter"), result)
        self.assertEqual(3, result.get("overviewCount"), result)
        self.assertEqual(
            ["partial", "relocated", "outdated"],
            result.get("overviewOrder"),
            result,
        )
        self.assertEqual(
            [
                ["Resolved", "Agent is processing", "Partially outdated"],
                ["Open", "Agent is processing", "Moved"],
                ["Open", "Agent is processing", "Outdated"],
            ],
            result.get("overviewChips"),
            result,
        )
        self.assertIn("Relocated duplicate", result.get("overviewText", ""))
        self.assertIn("Partially stale targets", result.get("overviewText", ""))
        self.assertIn("Fully stale targets", result.get("overviewText", ""))
        self.assertTrue(result.get("resolvedOverviewGrey"), result)
        self.assertTrue(result.get("focusedPartial"), result)

    def test_clearing_range_selection_releases_deferred_report_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            output = root / "tasks" / "sample" / "report" / "diff" / "report.html"
            diff_path.write_text(
                "\n".join(
                    [
                        "diff --git a/src/demo.py b/src/demo.py",
                        "--- a/src/demo.py",
                        "+++ b/src/demo.py",
                        "@@ -1 +1 @@",
                        " value()",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            generate_report(
                output_path=output,
                title="Deferred selection reload browser smoke",
                diff_file=diff_path,
            )

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  await new Promise(resolve => setTimeout(resolve, 1800));
                  const sources = [];
                  class FakeEventSource {
                    static CLOSED = 2;
                    constructor() {
                      this.readyState = 1;
                      this.listeners = new Map();
                      sources.push(this);
                    }
                    addEventListener(name, callback) {
                      this.listeners.set(name, callback);
                    }
                    close() {
                      this.readyState = FakeEventSource.CLOSED;
                    }
                    emit(name) {
                      this.listeners.get(name)(new Event(name));
                    }
                  }
                  window.EventSource = FakeEventSource;
                  window.agentWorkspaceDiffFeedbackServer = {
                    port: 8765,
                    data: {
                      capabilities: [
                        "review_feedback",
                        "review_feedback_multi_target",
                        "review_feedback_events",
                      ],
                    },
                  };
                  window.fetch = async function (url) {
                    if (String(url).includes("/api/v1/review-threads?")) {
                      return {
                        ok: true,
                        status: 200,
                        json: async function () { return {threads: []}; },
                      };
                    }
                    throw new Error(`unexpected fetch: ${url}`);
                  };
                  let reloads = 0;
                  document.addEventListener("agent-workspace-report-reload", function (event) {
                    reloads += 1;
                    event.preventDefault();
                  });
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server"));
                  const number = document.querySelector(
                    "tr[data-new-line='1'] > .num:nth-child(2)"
                  );
                  number.dispatchEvent(new MouseEvent("mousedown", {
                    bubbles: true, cancelable: true, button: 0, buttons: 1,
                  }));
                  sources[0].emit("report-content");
                  const dragReloadDeferred = reloads === 0;
                  window.dispatchEvent(new Event("blur"));
                  const dragReloadReleased = reloads === 1;
                  document.dispatchEvent(new Event("visibilitychange"));
                  number.dispatchEvent(new MouseEvent("mousedown", {
                    bubbles: true, cancelable: true, button: 0, buttons: 1, ctrlKey: true,
                  }));
                  number.dispatchEvent(new MouseEvent("mouseup", {
                    bubbles: true, cancelable: true, button: 0, buttons: 0, ctrlKey: true,
                  }));
                  sources[1].emit("report-content");
                  const deferred = reloads === 1 && sources[1].readyState === FakeEventSource.CLOSED;
                  document.querySelector("[data-review-action='clear-selection']").click();
                  return {deferred, dragReloadDeferred, dragReloadReleased, reloads};
                })()""",
                await_promise=True,
            )

        self.assertTrue(result.get("deferred"), result)
        self.assertTrue(result.get("dragReloadDeferred"), result)
        self.assertTrue(result.get("dragReloadReleased"), result)
        self.assertEqual(2, result.get("reloads"), result)

    def test_review_overview_without_diff_files_stays_inside_main_layout(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "empty.patch"
            output = root / "tasks" / "sample" / "report" / "diff" / "report.html"
            diff_path.write_text("", encoding="utf-8")
            generate_report(
                output_path=output,
                title="Outdated-only review browser smoke",
                diff_file=diff_path,
            )

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  await new Promise(resolve => setTimeout(resolve, 1800));
                  window.agentWorkspaceDiffFeedbackServer = {
                    port: 8765,
                    data: {capabilities: ["review_feedback"]},
                  };
                  window.fetch = async function (url) {
                    if (String(url).includes("/api/v1/review-threads?")) {
                      return {
                        ok: true,
                        status: 200,
                        json: async function () { return {threads: [{
                          id: "10000000-0000-4000-8000-000000000099",
                          submission_id: "30000000-0000-4000-8000-000000000099",
                          file: "removed.py",
                          line: 9,
                          side: "new",
                          code: "removed()",
                          anchor_format: "source-v1",
                          context_before: [],
                          context_after: [],
                          status: "open",
                          delivery_status: "delivered",
                          messages: [{
                            id: "20000000-0000-4000-8000-000000000099",
                            author: "user",
                            body: "Still keep this discussion visible.",
                          }],
                        }]}; },
                      };
                    }
                    throw new Error(`unexpected fetch: ${url}`);
                  };
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server"));
                  for (
                    let attempt = 0;
                    attempt < 50 && !document.querySelector(".review-thread-overview");
                    attempt += 1
                  ) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  const overview = document.querySelector(".review-thread-overview");
                  const outdated = document.querySelector(".review-outdated-panel");
                  return {
                    hasFile: Boolean(document.querySelector(".file")),
                    overviewParent: overview && overview.parentElement.tagName,
                    outdatedParent: outdated && outdated.parentElement.tagName,
                    overviewText: overview && overview.textContent,
                  };
                })()""",
                await_promise=True,
            )

        self.assertFalse(result.get("hasFile"), result)
        self.assertEqual("MAIN", result.get("overviewParent"), result)
        self.assertEqual("MAIN", result.get("outdatedParent"), result)
        self.assertIn("Still keep this discussion visible.", result.get("overviewText", ""))

    def test_report_content_event_swaps_diff_fragments_without_page_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            output = root / "tasks" / "sample" / "report" / "diff" / "report.html"
            diff_path.write_text(
                "\n".join(
                    [
                        "diff --git a/src/demo.py b/src/demo.py",
                        "--- a/src/demo.py",
                        "+++ b/src/demo.py",
                        "@@ -1 +1 @@",
                        "-old_value()",
                        "+current_value()",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            generate_report(
                output_path=output,
                title="AJAX report refresh browser smoke",
                diff_file=diff_path,
            )

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  await new Promise(resolve => setTimeout(resolve, 1800));
                  const sources = [];
                  class FakeEventSource {
                    static CLOSED = 2;
                    constructor(url) {
                      this.url = String(url);
                      this.readyState = 1;
                      this.listeners = new Map();
                      sources.push(this);
                    }
                    addEventListener(name, callback) {
                      this.listeners.set(name, callback);
                    }
                    close() {
                      this.readyState = FakeEventSource.CLOSED;
                    }
                    emit(name) {
                      this.listeners.get(name)(new Event(name));
                    }
                  }
                  window.EventSource = FakeEventSource;
                  const versionMeta = document.querySelector(
                    "meta[name='agent-workspace-review-feedback-version']"
                  );
                  const freshVersion = "ajax-version-2";
                  let freshHtml = document.documentElement.outerHTML
                    .replace(versionMeta.content, freshVersion)
                    .replace("current_value()", "fresh_value()");
                  const freshDocument = new DOMParser().parseFromString(freshHtml, "text/html");
                  const freshNav = freshDocument.querySelector("#review-comments");
                  freshNav.style.height = "32px";
                  freshNav.style.overflow = "auto";
                  freshNav.querySelector(".review-nav-file").classList.remove("is-open");
                  for (const actions of freshDocument.querySelectorAll(".review-line-actions")) {
                    actions.remove();
                  }
                  freshHtml = freshDocument.documentElement.outerHTML;
                  let resolveReportContent = null;
                  const liveThread = {
                    id: "10000000-0000-4000-8000-000000000099",
                    submission_id: "30000000-0000-4000-8000-000000000099",
                    file: "src/demo.py",
                    line: 1,
                    side: "new",
                    code: "current_value()",
                    anchor_format: "source-v1",
                    context_before: [],
                    context_after: [],
                    status: "open",
                    delivery_status: "delivered",
                    messages: [{
                      id: "20000000-0000-4000-8000-000000000099",
                      author: "user",
                      body: "Keep this thread in the replaced navigation.",
                      created_at: "2026-12-05T08:00:00+00:00",
                    }],
                  };
                  const server = {
                    port: 8765,
                    data: {
                      ok: true,
                      capabilities: [
                        "review_feedback",
                        "review_feedback_events",
                        "review_report_content",
                      ],
                    },
                  };
                  // An earlier native probe may finish during this mocked swap.
                  Object.defineProperty(window, "agentWorkspaceDiffFeedbackServer", {
                    get: () => server,
                    set: () => {},
                  });
                  window.fetch = async function (url) {
                    if (String(url).endsWith("/api/v1/handshake")) {
                      return {ok: true, json: async () => server.data};
                    }
                    if (String(url).includes("/api/v1/review-threads?")) {
                      return {
                        ok: true,
                        status: 200,
                        json: async function () { return {threads: [liveThread]}; },
                      };
                    }
                    if (String(url).includes("/api/v1/review-report-content?")) {
                      return new Promise(function (resolve) {
                        resolveReportContent = function () {
                          resolve({
                            ok: true,
                            status: 200,
                            text: async function () { return freshHtml; },
                          });
                        };
                      });
                    }
                    throw new Error(`unexpected fetch: ${url}`);
                  };
                  let reloadEvents = 0;
                  let replacementEvents = 0;
                  document.addEventListener("agent-workspace-report-reload", function (event) {
                    reloadEvents += 1;
                    event.preventDefault();
                  });
                  document.addEventListener("agent-workspace-report-content-replaced", function () {
                    replacementEvents += 1;
                  });
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server"));
                  for (let attempt = 0; attempt < 50 && !sources.length; attempt += 1) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  const currentNav = document.querySelector("#review-comments");
                  for (
                    let attempt = 0;
                    attempt < 50 && !currentNav.querySelector(".review-thread-overview-item");
                    attempt += 1
                  ) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  const originalOverviewHost = currentNav.querySelector(
                    "[data-review-thread-overview-host]"
                  );
                  currentNav.style.height = "32px";
                  currentNav.style.overflow = "auto";
                  currentNav.querySelector(".review-nav-file").classList.add("is-open");
                  currentNav.scrollTop = 12;
                  let expectedNavScrollTop = currentNav.scrollTop;
                  document.querySelector('.diff .num[tabindex="0"]').focus({preventScroll: true});
                  const focusedButton = document.querySelector(".review-add-button");
                  focusedButton.focus();
                  const focusEstablished = document.activeElement === focusedButton;
                  sources[0].emit("report-content");
                  for (let attempt = 0; attempt < 50 && !resolveReportContent; attempt += 1) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  const addButton = document.querySelector(".review-add-button");
                  const controlsLockedDuringSwap = addButton.disabled;
                  addButton.click();
                  const editorBlockedDuringSwap = !document.querySelector(".review-editor-row");
                  currentNav.querySelector(".review-nav-file").classList.remove("is-open");
                  currentNav.scrollTop = 6;
                  expectedNavScrollTop = currentNav.scrollTop;
                  resolveReportContent();
                  for (let attempt = 0; attempt < 50 && !replacementEvents; attempt += 1) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  await new Promise(resolve => requestAnimationFrame(function () {
                    requestAnimationFrame(resolve);
                  }));
                  const controlsUnlockedAfterSwap = !document.querySelector(
                    ".review-add-button"
                  ).disabled;
                  const focusPreserved = document.activeElement.classList.contains(
                    "review-add-button"
                  );
                  const navFile = document.querySelector("#review-comments .review-nav-file");
                  const navStatePreserved = !navFile.classList.contains("is-open");
                  const navScrollPreserved = document.querySelector("#review-comments").scrollTop
                    === expectedNavScrollTop;
                  const replacedOverviewHost = document.querySelector(
                    "#review-comments [data-review-thread-overview-host]"
                  );
                  const overviewRestoredInReplacedNav = replacedOverviewHost
                    !== originalOverviewHost
                    && replacedOverviewHost.querySelector(".review-thread-overview-item")
                      .textContent.includes("Keep this thread in the replaced navigation.");
                  navFile.classList.remove("is-open");
                  navFile.querySelector(":scope > .review-nav-row").dispatchEvent(
                    new MouseEvent("click", {bubbles: true, cancelable: true})
                  );
                  return {
                    reloadEvents,
                    replacementEvents,
                    freshCode: document.querySelector(".diff-files").textContent.includes(
                      "fresh_value()"
                    ),
                    currentCodeGone: !document.querySelector(".diff-files").textContent.includes(
                      "current_value()"
                    ),
                    version: versionMeta.content,
                    lineControlRestored: Boolean(document.querySelector(".review-add-button")),
                    controlsUnlockedAfterSwap,
                    controlsLockedDuringSwap,
                    editorBlockedDuringSwap,
                    focusEstablished,
                    focusPreserved,
                    navScrollPreserved,
                    navStatePreserved,
                    overviewRestoredInReplacedNav,
                    navLifecycleRebound: navFile.classList.contains("is-open"),
                    firstStreamClosed: sources[0].readyState === FakeEventSource.CLOSED,
                    reconnected: sources.length === 2
                      && sources[1].url.includes(`report_version=${freshVersion}`),
                  };
                })()""",
                await_promise=True,
                focus_emulation=True,
            )

        self.assertEqual(0, result.get("reloadEvents"), result)
        self.assertEqual(1, result.get("replacementEvents"), result)
        self.assertTrue(result.get("freshCode"), result)
        self.assertTrue(result.get("currentCodeGone"), result)
        self.assertEqual("ajax-version-2", result.get("version"), result)
        self.assertTrue(result.get("lineControlRestored"), result)
        self.assertTrue(result.get("controlsUnlockedAfterSwap"), result)
        self.assertTrue(result.get("controlsLockedDuringSwap"), result)
        self.assertTrue(result.get("editorBlockedDuringSwap"), result)
        self.assertTrue(result.get("focusEstablished"), result)
        self.assertTrue(result.get("focusPreserved"), result)
        self.assertTrue(result.get("navScrollPreserved"), result)
        self.assertTrue(result.get("navStatePreserved"), result)
        self.assertTrue(result.get("overviewRestoredInReplacedNav"), result)
        self.assertTrue(result.get("navLifecycleRebound"), result)
        self.assertTrue(result.get("firstStreamClosed"), result)
        self.assertTrue(result.get("reconnected"), result)

    def test_report_content_event_refreshes_artifacts_and_story_without_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            output = root / "tasks" / "sample" / "report" / "diff" / "report.html"
            diff_path.write_text(
                "\n".join(
                    [
                        "diff --git a/src/demo.py b/src/demo.py",
                        "--- a/src/demo.py",
                        "+++ b/src/demo.py",
                        "@@ -1 +1 @@",
                        '-call_service(alpha, "old", shared_parameter);',
                        '+call_service(alpha, "new", shared_parameter);',
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            comments_path = root / "comments.json"
            log_path = root / "runtime.log"
            log_path.write_text("old log line\n", encoding="utf-8")
            comments = _plantuml_export_payload()
            comments["summary_blocks"].insert(0, {"type": "text", "body": "old summary line"})
            comments["logs"] = {"runtime": {"title": "Runtime log", "path": str(log_path)}}
            comments["story"] = [{"title": "Old story step", "body": "Old story details", "diagram": "flow"}]
            comments["commit"] = {"message": "Old subject\n\nOld commit body"}
            comments["inline"] = [{"file": "src/demo.py", "line": 1, "title": "Old AI note", "body": "**Old AI body**"}]
            comments_path.write_text(json.dumps(comments), encoding="utf-8")
            generate_report(
                output_path=output,
                title="AJAX report refresh browser smoke",
                diff_file=diff_path,
                comments_file=comments_path,
            )

            original_html = output.read_text(encoding="utf-8")
            comments_path.write_text(
                comments_path.read_text(encoding="utf-8")
                .replace("old summary line", "new summary line")
                .replace("Old subject", "New subject")
                .replace("Old commit body", "New commit body")
                .replace("Old AI note", "New AI note")
                .replace("Old AI body", "New AI body")
                .replace("Synthetic PlantUML flow", "Updated PlantUML flow")
                .replace("PlantUML note", "Updated diagram note")
                .replace("Old story step", "New story step")
                .replace("Old story details", "New story details"),
                encoding="utf-8",
            )
            log_path.write_text("new log line\n", encoding="utf-8")
            generate_report(
                output_path=output,
                title="Updated report heading",
                diff_file=diff_path,
                comments_file=comments_path,
            )
            fresh_html = output.read_text(encoding="utf-8")
            output.write_text(original_html, encoding="utf-8")

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  await new Promise(resolve => setTimeout(resolve, 1800));
                  const sources = [];
                  class FakeEventSource {
                    static CLOSED = 2;
                    constructor(url) {
                      this.url = String(url);
                      this.readyState = 1;
                      this.listeners = new Map();
                      sources.push(this);
                    }
                    addEventListener(name, callback) {
                      this.listeners.set(name, callback);
                    }
                    close() {
                      this.readyState = FakeEventSource.CLOSED;
                    }
                    emit(name) {
                      this.listeners.get(name)(new Event(name));
                    }
                  }
                  window.EventSource = FakeEventSource;
                  const freshHtml = __FRESH_HTML__;
                  let resolveReportContent = null;
                  const server = {
                    port: 8765,
                    data: {
                      ok: true,
                      capabilities: [
                        "review_feedback",
                        "review_feedback_events",
                        "review_report_content",
                      ],
                    },
                  };
                  // An earlier native probe may finish during this mocked swap.
                  Object.defineProperty(window, "agentWorkspaceDiffFeedbackServer", {
                    get: () => server,
                    set: () => {},
                  });
                  window.fetch = async function (url) {
                    if (String(url).endsWith("/api/v1/handshake")) {
                      return {ok: true, json: async () => server.data};
                    }
                    if (String(url).includes("/api/v1/review-threads?")) {
                      return {
                        ok: true,
                        status: 200,
                        json: async function () { return {threads: []}; },
                      };
                    }
                    if (String(url).includes("/api/v1/review-report-content?")) {
                      return new Promise(function (resolve) {
                        resolveReportContent = function () {
                          resolve({
                            ok: true,
                            status: 200,
                            text: async function () { return freshHtml; },
                          });
                        };
                      });
                    }
                    throw new Error(`unexpected fetch: ${url}`);
                  };
                  let reloadEvents = 0;
                  let replacementEvents = 0;
                  document.addEventListener("agent-workspace-report-reload", function (event) {
                    reloadEvents += 1;
                    event.preventDefault();
                  });
                  document.addEventListener("agent-workspace-report-content-replaced", function () {
                    replacementEvents += 1;
                  });
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server"));
                  for (let attempt = 0; attempt < 50 && !sources.length; attempt += 1) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  await new Promise(resolve => setTimeout(resolve, 100));
                  document.querySelector("#story [data-story-index]").click();
                  const initialStoryNote = document.querySelector(".asset-story-comment-body").textContent;
                  sources[0].emit("report-content");
                  for (let attempt = 0; attempt < 50 && !resolveReportContent; attempt += 1) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  resolveReportContent();
                  for (let attempt = 0; attempt < 100 && !replacementEvents; attempt += 1) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                  const headingUpdated = document.querySelector("main > header h1").textContent === "Updated report heading";
                  const commitUpdated = Array.from(document.querySelectorAll(".report-note")).some(node => node.textContent.includes("New commit body"));
                  const subjectUpdated = Array.from(document.querySelectorAll(".report-note")).some(node => node.textContent.includes("New subject"));
                  const aiCommentUpdated = document.querySelector(".comment-row").textContent.includes("New AI note")
                    && document.querySelector(".review-comment .body strong")?.textContent === "New AI body";
                  const wordHighlight = document.querySelector("tr.add .diff-word-change").textContent === "new"
                    && document.querySelector("tr.del .diff-word-change").textContent === "old"
                    && document.querySelector("tr.add .code").textContent === '+call_service(alpha, "new", shared_parameter);';
                  const summaryUpdated = document.querySelector("#summary-section").textContent.includes("new summary line");
                  const storyUpdated = document.querySelector("#story-details-body").textContent.includes("New story details");
                  const openStoryUpdated = initialStoryNote === "Old story details"
                    && document.querySelector(".asset-story-comment-body").textContent === "New story details"
                    && document.querySelector("#diagram-modal-title").textContent === "Updated PlantUML flow";
                  document.querySelector("#diagram-modal [data-diagram-close]").click();
                  document.querySelector("#report-diagrams").open = true;
                  document.querySelector("#report-diagrams [data-diagram-id]").click();
                  const diagramUpdated = document.querySelector("#diagram-modal-title").textContent === "Updated PlantUML flow"
                    && document.querySelector("#diagram-modal-content").textContent.includes("Updated diagram note");
                  document.querySelector("#diagram-modal [data-diagram-close]").click();
                  document.querySelector("#report-logs").open = true;
                  document.querySelector("#report-logs [data-log-id]").click();
                  const logUpdated = document.querySelector("#diagram-modal-content").textContent.includes("new log line");
                  document.querySelector("#diagram-modal [data-diagram-close]").click();
                  return {
                    summaryUpdated, storyUpdated, openStoryUpdated, diagramUpdated, logUpdated,
                    headingUpdated, commitUpdated, subjectUpdated, aiCommentUpdated, wordHighlight,
                    reloadEvents, replacementEvents,
                  };
                })()""".replace("__FRESH_HTML__", json.dumps(fresh_html)),
                await_promise=True,
                focus_emulation=True,
            )

        for key in ("summaryUpdated", "storyUpdated", "openStoryUpdated", "diagramUpdated", "logUpdated",
                    "headingUpdated", "commitUpdated", "subjectUpdated", "aiCommentUpdated", "wordHighlight"):
            self.assertTrue(result.get(key), result)
        self.assertEqual(0, result.get("reloadEvents"), result)
        self.assertEqual(1, result.get("replacementEvents"), result)

    def test_incompatible_report_content_falls_back_without_partial_swap(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            output = root / "tasks" / "sample" / "report" / "diff" / "report.html"
            diff_path.write_text(
                "\n".join(
                    [
                        "diff --git a/src/demo.py b/src/demo.py",
                        "--- a/src/demo.py",
                        "+++ b/src/demo.py",
                        "@@ -1 +1 @@",
                        "-old_value()",
                        "+current_value()",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            generate_report(
                output_path=output,
                title="AJAX incompatible refresh browser smoke",
                diff_file=diff_path,
            )

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  await new Promise(resolve => setTimeout(resolve, 1800));
                  const sources = [];
                  class FakeEventSource {
                    static CLOSED = 2;
                    constructor() {
                      this.readyState = 1;
                      this.listeners = new Map();
                      sources.push(this);
                    }
                    addEventListener(name, callback) {
                      this.listeners.set(name, callback);
                    }
                    close() {
                      this.readyState = FakeEventSource.CLOSED;
                    }
                    emit(name) {
                      this.listeners.get(name)(new Event(name));
                    }
                  }
                  window.EventSource = FakeEventSource;
                  const malformed = new DOMParser().parseFromString(
                    document.documentElement.outerHTML,
                    "text/html"
                  );
                  malformed.querySelector("#review-comments").remove();
                  malformed.querySelector("#diff-stats").textContent = "MUTATED STATS";
                  malformed.querySelector(".diff-files").textContent = "MUTATED CODE";
                  window.agentWorkspaceDiffFeedbackServer = {
                    port: 8765,
                    data: {
                      capabilities: [
                        "review_feedback",
                        "review_feedback_events",
                        "review_report_content",
                      ],
                    },
                  };
                  window.fetch = async function (url) {
                    if (String(url).includes("/api/v1/review-threads?")) {
                      return {
                        ok: true,
                        status: 200,
                        json: async function () { return {threads: []}; },
                      };
                    }
                    if (String(url).includes("/api/v1/review-report-content?")) {
                      return {
                        ok: true,
                        status: 200,
                        text: async function () { return malformed.documentElement.outerHTML; },
                      };
                    }
                    throw new Error(`unexpected fetch: ${url}`);
                  };
                  let reloadEvents = 0;
                  document.addEventListener("agent-workspace-report-reload", function (event) {
                    reloadEvents += 1;
                    event.preventDefault();
                  });
                  document.dispatchEvent(new CustomEvent("agent-workspace-feedback-server"));
                  for (let attempt = 0; attempt < 50 && !sources.length; attempt += 1) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  sources[0].emit("report-content");
                  for (let attempt = 0; attempt < 50 && !reloadEvents; attempt += 1) {
                    await new Promise(resolve => setTimeout(resolve, 20));
                  }
                  return {
                    reloadEvents,
                    statsUnchanged: !document.querySelector("#diff-stats").textContent.includes(
                      "MUTATED STATS"
                    ),
                    codeUnchanged: document.querySelector(".diff-files").textContent.includes(
                      "current_value()"
                    ),
                    reviewNavPreserved: Boolean(document.querySelector("#review-comments")),
                  };
                })()""",
                await_promise=True,
            )

        self.assertEqual(1, result.get("reloadEvents"), result)
        self.assertTrue(result.get("statsUnchanged"), result)
        self.assertTrue(result.get("codeUnchanged"), result)
        self.assertTrue(result.get("reviewNavPreserved"), result)

    def test_report_json_self_test_runs_in_browser(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report_json = root / "report.json"
            output = root / "report.html"
            report_json.write_text(json.dumps(_generic_report_payload()), encoding="utf-8")

            status = main(
                [
                    "--report-json",
                    str(report_json),
                    "--output",
                    str(output),
                    "--report-test-mode",
                ]
            )

            self.assertEqual(0, status)
            result = _evaluate_in_browser(
                output,
                "window.__reportSelfTest.runAll()",
                await_promise=True,
                cdp_timeout=15,
            )

        self.assertIsInstance(result, dict)
        self.assertTrue(result.get("pass"), result)
        self.assertGreaterEqual(int(result.get("total", 0)), 1)

    def test_dark_diagram_export_inlines_standalone_svg_paint(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report_json = root / "report.json"
            output = root / "report.html"
            report_json.write_text(json.dumps(_plantuml_export_payload()), encoding="utf-8")

            status = main(["--report-json", str(report_json), "--output", str(output)])

            self.assertEqual(0, status)
            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  document.documentElement.dataset.theme = "dark";
                  let exported = "";
                  const originalCreateObjectUrl = URL.createObjectURL;
                  URL.createObjectURL = function (blob) {
                    window.__exportedSvgPromise = blob.text().then(function (text) {
                      exported = text;
                      return text;
                    });
                    return "blob:diff-report-test";
                  };
                  try {
                    const preview = document.querySelector("[data-diagram-id='flow']");
                    if (!preview) {
                      return {pass: false, reason: "diagram preview missing"};
                    }
                    preview.click();
                    await new Promise(resolve => requestAnimationFrame(resolve));
                    const scroll = document.querySelector(".diagram-scroll");
                    if (scroll) {
                      scroll.style.backgroundColor = "#ffffff";
                    }
                    const exportButton = document.querySelector("[data-asset-export]");
                    if (!exportButton || exportButton.hidden) {
                      return {pass: false, reason: "export button missing"};
                    }
                    exportButton.click();
                    if (window.__exportedSvgPromise) {
                      exported = await window.__exportedSvgPromise;
                    }
                  } finally {
                    URL.createObjectURL = originalCreateObjectUrl;
                  }
                  const parser = new DOMParser();
                  const doc = parser.parseFromString(exported, "image/svg+xml");
                  const svg = doc.documentElement;
                  const focusedNotes = Array.from(svg.querySelectorAll(
                    'path.asset-focus-object:not(.asset-focus-connector), polygon.asset-focus-object:not(.asset-focus-connector), rect.asset-focus-object:not(.asset-focus-connector)'
                  ));
                  const note = focusedNotes[0]
                    || svg.querySelector("path.asset-focus-object, polygon.asset-focus-object, rect.asset-focus-object")
                    || svg.querySelector("path, polygon, rect");
                  const line = svg.querySelector("line:not(.asset-focus-connector)") || svg.querySelector("line");
                  const arrow = Array.from(svg.querySelectorAll("polygon")).find(function (node) {
                    return (node.getAttribute("points") || "").split(/[ ,]+/).length >= 6;
                  });
                  const lineStyle = line ? line.getAttribute("style") || "" : "";
                  const arrowStyle = arrow ? arrow.getAttribute("style") || "" : "";
                  const noteStyle = note ? note.getAttribute("style") || "" : "";
                  const background = svg.querySelector(".diagram-export-background");
                  const backgroundStyle = background ? background.getAttribute("style") || "" : "";
                  const exportedStyleText = Array.from(svg.querySelectorAll("style")).map(function (node) {
                    return node.textContent || "";
                  }).join("\\n");
                  const textStyle = (svg.querySelector("text") || {}).getAttribute
                    ? svg.querySelector("text").getAttribute("style") || ""
                    : "";
                  return {
                    pass: true,
                    preserveAspectRatio: svg.getAttribute("preserveAspectRatio"),
                    hasViewBox: svg.hasAttribute("viewBox"),
                    backgroundFill: background ? background.getAttribute("fill") : "",
                    backgroundStyle,
                    lineStroke: line ? line.getAttribute("stroke") : "",
                    lineStrokeWidth: line ? line.getAttribute("stroke-width") : "",
                    lineVectorEffect: line ? line.getAttribute("vector-effect") : "",
                    lineStyle,
                    noteFill: note ? note.getAttribute("fill") : "",
                    noteStroke: note ? note.getAttribute("stroke") : "",
                    noteStyle,
                    focusedNoteCount: focusedNotes.length,
                    focusedNoteStrokes: focusedNotes.map(function (node) {
                      return [node.getAttribute("stroke") || "", node.getAttribute("style") || ""].join(" ");
                    }),
                    exportedStyleText,
                    textStyle,
                    arrowFill: arrow ? arrow.getAttribute("fill") : "",
                    arrowStroke: arrow ? arrow.getAttribute("stroke") : "",
                    arrowStyle,
                  };
                })()""",
                await_promise=True,
            )

        self.assertTrue(result.get("pass"), result)
        self.assertEqual("xMidYMid meet", result.get("preserveAspectRatio"), result)
        self.assertTrue(result.get("hasViewBox"), result)
        self.assertEqual("rgb(255, 255, 255)", result.get("backgroundFill"), result)
        self.assertIn("fill:", result.get("backgroundStyle", ""), result)
        self.assertIn("stroke: none", result.get("backgroundStyle", ""), result)
        self.assertTrue(result.get("lineStroke"), result)
        self.assertEqual("1.4px", result.get("lineStrokeWidth"), result)
        self.assertEqual("non-scaling-stroke", result.get("lineVectorEffect"), result)
        self.assertIn("stroke-width: 1.4px", result.get("lineStyle", ""), result)
        self.assertIn("vector-effect: non-scaling-stroke", result.get("lineStyle", ""), result)
        self.assertIn("fill:", result.get("noteStyle", ""), result)
        self.assertTrue(result.get("noteStroke"), result)
        self.assertNotIn("202, 80, 16", result.get("noteStroke", ""), result)
        self.assertGreaterEqual(result.get("focusedNoteCount", 0), 1, result)
        for stroke in result.get("focusedNoteStrokes", []):
            self.assertNotIn("202, 80, 16", stroke, result)
        self.assertIn("fill:", result.get("textStyle", ""), result)
        self.assertNotIn("svg text:not", result.get("exportedStyleText", ""), result)
        self.assertNotIn("svg rect:not", result.get("exportedStyleText", ""), result)
        self.assertNotIn("var(--diagram-svg", result.get("exportedStyleText", ""), result)
        self.assertTrue(result.get("arrowStroke"), result)
        self.assertIn("fill:", result.get("arrowStyle", ""), result)

    def test_story_bar_pinning_does_not_jump_during_manual_scroll(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            comments_path = root / "comments.json"
            output = root / "report.html"
            diff_path.write_text(_long_diff(), encoding="utf-8")
            comments_path.write_text(json.dumps(_story_comments()), encoding="utf-8")
            generate_report(
                output_path=output,
                title="Synthetic scroll report",
                diff_file=diff_path,
                comments_file=comments_path,
            )

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  const fileHeader = document.querySelector(".file-header");
                  const initialFileHeaderPosition = getComputedStyle(fileHeader).position;
                  window.scrollTo(0, 1400);
                  window.dispatchEvent(new WheelEvent("wheel", {deltaY: 1400, bubbles: true}));
                  await new Promise(resolve => setTimeout(resolve, 180));
                  const afterWait = window.scrollY;
                  const sentinel = document.querySelector(".story-sentinel");
                  const sentinelHeight = sentinel ? sentinel.getBoundingClientRect().height : 0;
                  const pinned = document.body.classList.contains("has-pinned-story");
                  const pinnedFileHeaderPosition = getComputedStyle(fileHeader).position;
                  window.scrollTo(0, 900);
                  await new Promise(resolve => setTimeout(resolve, 80));
                  return {
                    afterWait,
                    afterManual: window.scrollY,
                    pinned,
                    initialFileHeaderPosition,
                    pinnedFileHeaderPosition,
                    sentinelHeight
                  };
                })()""",
                await_promise=True,
            )

        self.assertIsInstance(result, dict)
        self.assertGreaterEqual(result.get("afterWait", 0), 1000, result)
        self.assertGreaterEqual(result.get("afterManual", 0), 850, result)
        self.assertTrue(result.get("pinned"), result)
        self.assertEqual("static", result.get("initialFileHeaderPosition"), result)
        self.assertEqual("sticky", result.get("pinnedFileHeaderPosition"), result)
        self.assertGreater(result.get("sentinelHeight", 0), 0, result)

    def test_story_navigation_can_be_hidden_and_restored(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            diff_path = root / "change.patch"
            comments_path = root / "comments.json"
            output = root / "report.html"
            diff_path.write_text(_long_diff(), encoding="utf-8")
            comments_path.write_text(json.dumps(_story_comments()), encoding="utf-8")
            generate_report(
                output_path=output,
                title="Synthetic story controls report",
                diff_file=diff_path,
                comments_file=comments_path,
            )

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  const nav = document.querySelector(".diagram-story-nav");
                  const hide = document.querySelector("[data-story-nav-hide]");
                  const show = document.querySelector("[data-story-nav-show]");
                  if (!nav || !hide || !show) {
                    return {pass: false, reason: "controls missing"};
                  }
                  const visibleBottom = getComputedStyle(document.body).paddingBottom;
                  hide.click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const hiddenStyle = getComputedStyle(nav);
                  const hidden = {
                    bodyClass: document.body.classList.contains("story-nav-hidden"),
                    ariaHidden: nav.getAttribute("aria-hidden"),
                    visible: hiddenStyle.visibility,
                    pointerEvents: hiddenStyle.pointerEvents,
                    showHiddenAttr: show.hidden,
                    bottomPadding: getComputedStyle(document.body).paddingBottom,
                  };
                  show.click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const restoredStyle = getComputedStyle(nav);
                  return {
                    pass: true,
                    visibleBottom,
                    hidden,
                    restored: {
                      bodyClass: document.body.classList.contains("story-nav-hidden"),
                      ariaHidden: nav.getAttribute("aria-hidden"),
                      visible: restoredStyle.visibility,
                      pointerEvents: restoredStyle.pointerEvents,
                      showHiddenAttr: show.hidden,
                      bottomPadding: getComputedStyle(document.body).paddingBottom,
                    },
                  };
                })()""",
                await_promise=True,
            )

        self.assertIsInstance(result, dict)
        self.assertTrue(result.get("pass"), result)
        self.assertEqual("true", result["hidden"]["ariaHidden"], result)
        self.assertEqual("hidden", result["hidden"]["visible"], result)
        self.assertEqual("none", result["hidden"]["pointerEvents"], result)
        self.assertTrue(result["hidden"]["bodyClass"], result)
        self.assertFalse(result["hidden"]["showHiddenAttr"], result)
        self.assertEqual("0px", result["hidden"]["bottomPadding"], result)
        self.assertEqual("false", result["restored"]["ariaHidden"], result)
        self.assertEqual("visible", result["restored"]["visible"], result)
        self.assertNotEqual("none", result["restored"]["pointerEvents"], result)
        self.assertFalse(result["restored"]["bodyClass"], result)
        self.assertTrue(result["restored"]["showHiddenAttr"], result)
        self.assertEqual(result["visibleBottom"], result["restored"]["bottomPadding"], result)

    def test_mobile_page_scrolls_over_relationship_graph_and_selection_table(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report_json = root / "report.json"
            output = root / "report.html"
            report_json.write_text(json.dumps(_generic_report_payload()), encoding="utf-8")

            status = main(["--report-json", str(report_json), "--output", str(output)])
            self.assertEqual(0, status)

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  const scrollOver = async (selector) => {
                    const element = document.querySelector(selector);
                    if (!element) {
                      return {selector, found: false};
                    }
                    element.scrollIntoView({block: "center", inline: "nearest"});
                    await new Promise(resolve => requestAnimationFrame(resolve));
                    const before = window.scrollY;
                    const event = new WheelEvent("wheel", {deltaY: 360, bubbles: true, cancelable: true});
                    element.dispatchEvent(event);
                    if (!event.defaultPrevented) {
                      window.scrollBy(0, 360);
                    }
                    await new Promise(resolve => requestAnimationFrame(resolve));
                    return {
                      selector,
                      found: true,
                      before,
                      after: window.scrollY,
                      prevented: event.defaultPrevented,
                    };
                  };
                  const canvas = await scrollOver(".relationship-canvas");
                  const table = await scrollOver(".relationship-selection-table");
                  return {canvas, table};
                })()""",
                await_promise=True,
                viewport={"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True},
            )

        self.assertIsInstance(result, dict)
        for key in ("canvas", "table"):
            with self.subTest(key=key):
                item = result[key]
                self.assertTrue(item.get("found"), result)
                self.assertFalse(item.get("prevented"), result)
                self.assertGreater(item.get("after", 0), item.get("before", 0), result)

    def test_mobile_contents_nav_does_not_capture_page_scroll(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report_json = root / "report.json"
            output = root / "report.html"
            report_json.write_text(json.dumps(_generic_report_payload()), encoding="utf-8")

            status = main(["--report-json", str(report_json), "--output", str(output)])
            self.assertEqual(0, status)

            result = _evaluate_in_browser(
                output,
                r"""(() => {
                  const toc = document.querySelector(".report-toc");
                  if (!toc) {
                    return {pass: false, reason: "toc missing"};
                  }
                  const style = getComputedStyle(toc);
                  return {
                    pass: style.position === "static" &&
                      style.overflowY === "visible" &&
                      style.maxHeight === "none" &&
                      style.touchAction === "pan-y",
                    position: style.position,
                    overflowY: style.overflowY,
                    maxHeight: style.maxHeight,
                    touchAction: style.touchAction,
                  };
                })()""",
                viewport={"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True},
            )

        self.assertIsInstance(result, dict)
        self.assertTrue(result.get("pass"), result)

    def test_relationship_preview_chips_open_matching_graph_views(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report_json = root / "report.json"
            output = root / "report.html"
            report_json.write_text(json.dumps(_generic_report_payload()), encoding="utf-8")

            status = main(["--report-json", str(report_json), "--output", str(output)])
            self.assertEqual(0, status)

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  const previewButtons = Array.from(document.querySelectorAll(".relationship-preview-row button"));
                  const typeButton = previewButtons.find((button) => /component\s+60/.test(button.textContent || ""));
                  const statusButton = previewButtons.find((button) => /not_failed\s+60/.test(button.textContent || ""));
                  if (!typeButton || !statusButton) {
                    return {pass: false, reason: "preview buttons missing", labels: previewButtons.map((button) => button.textContent)};
                  }
                  typeButton.click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const browser = document.querySelector("[data-relationship-browser]");
                  const typeState = browser && browser.__relationshipState;
                  const typeResult = typeState ? {
                    modalOpen: !document.querySelector("[data-relationship-modal]").hidden,
                    selectedId: typeState.selectedId,
                    enabledTypes: Array.from(typeState.enabledTypes).sort(),
                    targetType: typeState.typeSearchType,
                    rendered: typeState.visibleGraph ? typeState.visibleGraph.nodes.length : 0,
                  } : null;
                  statusButton.click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const statusState = browser && browser.__relationshipState;
                  const statusResult = statusState ? {
                    enabledStatuses: Array.from(statusState.statusFilter.enabled).sort(),
                    rendered: statusState.visibleGraph ? statusState.visibleGraph.nodes.length : 0,
                    edges: statusState.visibleGraph ? statusState.visibleGraph.edges.length : 0,
                    plainListMode: Boolean(statusState.plainListMode),
                  } : null;
                  return {typeResult, statusResult};
                })()""",
                await_promise=True,
            )

        self.assertIsInstance(result, dict)
        self.assertIn("typeResult", result)
        self.assertEqual("product:test", result["typeResult"]["selectedId"], result)
        self.assertEqual(["component", "product"], result["typeResult"]["enabledTypes"], result)
        self.assertEqual("component", result["typeResult"]["targetType"], result)
        self.assertGreater(result["typeResult"]["rendered"], 1, result)
        self.assertEqual(["not_failed"], result["statusResult"]["enabledStatuses"], result)
        self.assertTrue(result["statusResult"]["plainListMode"], result)
        self.assertEqual(0, result["statusResult"]["edges"], result)
        self.assertGreater(result["statusResult"]["rendered"], 1, result)

    def test_relationship_search_is_global_ranked_and_highlighted(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report_json = root / "report.json"
            output = root / "report.html"
            report_json.write_text(json.dumps(_generic_report_payload()), encoding="utf-8")

            status = main(["--report-json", str(report_json), "--output", str(output)])
            self.assertEqual(0, status)

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  document.querySelector("[data-relationship-open]").click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const browser = document.querySelector("[data-relationship-browser]");
                  const state = browser && browser.__relationshipState;
                  const search = document.querySelector("[data-relationship-search]");
                  const regex = document.querySelector("[data-relationship-search-regex]");
                  const focusSelect = document.querySelector("[data-relationship-node-select]");
                  const focusType = document.querySelector("[data-relationship-focus-type]");
                  const focusScope = document.querySelector("[data-relationship-focus-scope]");
                  const renderedBefore = state.visibleGraph.nodes.length;
                  const regexDefault = regex.checked;
                  regex.checked = false;
                  regex.dispatchEvent(new Event("change", {bubbles: true}));
                  search.value = "component";
                  search.dispatchEvent(new Event("input", {bubbles: true}));
                  await new Promise(resolve => setTimeout(resolve, 140));
                  const results = Array.from(document.querySelectorAll("[data-relationship-search-result]"));
                  const labels = results.slice(0, 3).map((button) => button.textContent || "");
                  const firstStatusChip = results[0] && results[0].querySelector(".relationship-search-status");
                  const firstStatusText = firstStatusChip ? firstStatusChip.textContent || "" : "";
                  const marked = document.querySelectorAll(".relationship-search-result mark").length;
                  const renderedAfterTextSearch = state.visibleGraph.nodes.length;
                  search.value = "not_failed";
                  search.dispatchEvent(new Event("input", {bubbles: true}));
                  await new Promise(resolve => setTimeout(resolve, 140));
                  const plainStatusResults = Array.from(document.querySelectorAll("[data-relationship-search-result]"));
                  regex.checked = true;
                  regex.dispatchEvent(new Event("change", {bubbles: true}));
                  search.value = "^not_failed.*Component 5";
                  search.dispatchEvent(new Event("input", {bubbles: true}));
                  await new Promise(resolve => setTimeout(resolve, 140));
                  const regexResults = Array.from(document.querySelectorAll("[data-relationship-search-result]"));
                  const firstRegex = regexResults[0] ? regexResults[0].textContent || "" : "";
                  const queryBeforeSelection = search.value;
                  const selectedResultId = regexResults[0] ? regexResults[0].getAttribute("data-relationship-search-result") : "";
                  if (regexResults[0]) regexResults[0].click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const selectionClosedSearch = search.value === queryBeforeSelection && document.querySelector("[data-relationship-search-results]").hidden;
                  search.focus();
                  search.click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const selectedSearchRow = selectedResultId
                    ? document.querySelector(`[data-relationship-search-result="${CSS.escape(selectedResultId)}"]`)
                    : null;
                  const selectionReopenedAtSelected = Boolean(
                    selectedSearchRow &&
                    selectedSearchRow.classList.contains("is-selected") &&
                    !document.querySelector("[data-relationship-search-results]").hidden
                  );
                  search.focus();
                  search.value = "component";
                  search.dispatchEvent(new Event("input", {bubbles: true}));
                  await new Promise(resolve => setTimeout(resolve, 140));
                  const changedTextKeptVisibleAnchor = state.searchAnchorResultId === selectedResultId && Boolean(
                    document.querySelector(`[data-relationship-search-result="${CSS.escape(selectedResultId)}"].is-selected`)
                  );
                  document.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true}));
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const clearedByEscape = search.value === "" && !document.querySelector("[data-relationship-modal]").hidden;
                  document.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true}));
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  return {
                    noLegacyControls: !focusSelect && !focusType && !focusScope,
                    regexDefault,
                    labels,
                    firstStatusText,
                    marked,
                    renderedBefore,
                    renderedAfterTextSearch,
                    plainStatusResultCount: plainStatusResults.length,
                    firstRegex,
                    selectedId: state.selectedId,
                    selectionClosedSearch,
                    selectionReopenedAtSelected,
                    changedTextKeptVisibleAnchor,
                    clearedByEscape,
                    closedBySecondEscape: document.querySelector("[data-relationship-modal]").hidden,
                  };
                })()""",
                await_promise=True,
            )

        self.assertIsInstance(result, dict)
        self.assertTrue(result["noLegacyControls"], result)
        self.assertTrue(result["regexDefault"], result)
        self.assertTrue(result["labels"], result)
        self.assertTrue(result["labels"][0].startswith("not_failed"), result)
        self.assertEqual("not_failed", result["firstStatusText"], result)
        self.assertGreater(result["marked"], 0, result)
        self.assertEqual(result["renderedBefore"], result["renderedAfterTextSearch"], result)
        self.assertEqual(0, result["plainStatusResultCount"], result)
        self.assertIn("Component 5", result["firstRegex"], result)
        self.assertEqual("component:5", result["selectedId"], result)
        self.assertTrue(result["selectionClosedSearch"], result)
        self.assertTrue(result["selectionReopenedAtSelected"], result)
        self.assertTrue(result["changedTextKeptVisibleAnchor"], result)
        self.assertTrue(result["clearedByEscape"], result)
        self.assertTrue(result["closedBySecondEscape"], result)

    def test_relationship_plain_search_matches_type_name_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report_json = root / "report.json"
            output = root / "report.html"
            report_json.write_text(json.dumps(_plain_search_payload()), encoding="utf-8")

            status = main(["--report-json", str(report_json), "--output", str(output)])
            self.assertEqual(0, status)

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  document.querySelector("[data-relationship-open]").click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const search = document.querySelector("[data-relationship-search]");
                  const regex = document.querySelector("[data-relationship-search-regex]");
                  const results = document.querySelector("[data-relationship-search-results]");
                  regex.checked = false;
                  regex.dispatchEvent(new Event("change", {bubbles: true}));
                  search.value = "CDD Andr";
                  search.dispatchEvent(new Event("input", {bubbles: true}));
                  await new Promise(resolve => setTimeout(resolve, 140));
                  const plainRows = Array.from(results.querySelectorAll("[data-relationship-search-result]"));
                  const firstPlain = plainRows[0];
                  search.value = "fail";
                  search.dispatchEvent(new Event("input", {bubbles: true}));
                  await new Promise(resolve => setTimeout(resolve, 140));
                  const plainStatusCount = results.querySelectorAll("[data-relationship-search-result]").length;
                  regex.checked = true;
                  regex.dispatchEvent(new Event("change", {bubbles: true}));
                  search.value = "^fail.*CDD.*Android";
                  search.dispatchEvent(new Event("input", {bubbles: true}));
                  await new Promise(resolve => setTimeout(resolve, 140));
                  const regexRows = Array.from(results.querySelectorAll("[data-relationship-search-result]"));
                  return {
                    plainCount: plainRows.length,
                    plainStatus: firstPlain && firstPlain.querySelector(".relationship-search-status").textContent,
                    plainText: firstPlain && firstPlain.querySelector(".relationship-search-result-text").textContent,
                    plainTitle: firstPlain && firstPlain.title,
                    plainStatusCount,
                    regexCount: regexRows.length,
                  };
                })()""",
                await_promise=True,
            )

        self.assertIsInstance(result, dict)
        self.assertEqual(1, result["plainCount"], result)
        self.assertEqual("fail", result["plainStatus"], result)
        self.assertIn("CDD", result["plainText"], result)
        self.assertIn("Android audio routing", result["plainText"], result)
        self.assertNotIn("fail", result["plainTitle"], result)
        self.assertEqual(0, result["plainStatusCount"], result)
        self.assertEqual(1, result["regexCount"], result)

    def test_relationship_plain_list_keeps_status_and_level_order(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report_json = root / "report.json"
            output = root / "report.html"
            report_json.write_text(json.dumps(_plain_list_order_payload()), encoding="utf-8")

            status = main(["--report-json", str(report_json), "--output", str(output)])
            self.assertEqual(0, status)

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  document.querySelector("[data-relationship-open]").click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const browser = document.querySelector("[data-relationship-browser]");
                  const plain = document.querySelector("[data-relationship-plain-list]");
                  if (!browser || !plain) {
                    return {pass: false, reason: "relationship browser or plain list checkbox missing"};
                  }
                  const normalState = browser.__relationshipState;
                  const normalGraph = normalState && normalState.visibleGraph;
                  const normalStatusValues = normalState.statusFilter.values.filter((value) => normalState.statusFilter.enabled.has(value));
                  const normalRankMap = normalState.traversal.typeRanks;
                  const normalNodes = normalGraph.nodes.map((node) => ({
                    id: node.id,
                    type: node.type,
                    status: node.status,
                    label: node.label,
                    statusRank: normalStatusValues.indexOf(node.status),
                    typeRank: normalRankMap[node.type] ?? 99,
                    position: normalGraph.hierarchyLayout.positions.get(node.id),
                  }));
                  const normalContext = normalNodes.filter((node) => node.id === normalState.selectedId);
                  const normalExpected = normalContext.concat(
                    normalNodes.filter((node) => node.id !== normalState.selectedId).sort((left, right) =>
                      left.statusRank - right.statusRank ||
                      left.typeRank - right.typeRank ||
                      String(left.type).localeCompare(String(right.type)) ||
                      String(left.label).localeCompare(String(right.label))
                    )
                  );
                  const normalVisualGroups = new Map();
                  for (const node of normalNodes.filter((node) => node.id !== normalState.selectedId)) {
                    const key = `${node.statusRank}:${node.typeRank}`;
                    if (!normalVisualGroups.has(key)) normalVisualGroups.set(key, []);
                    normalVisualGroups.get(key).push(node);
                  }
                  const normalVisualPass = Array.from(normalVisualGroups.values()).every((group) => {
                    const expectedGroup = group.slice().sort((left, right) =>
                      String(left.type).localeCompare(String(right.type)) ||
                      String(left.label).localeCompare(String(right.label))
                    );
                    const visualGroup = group.slice().sort((left, right) =>
                      Math.round(left.position.y) - Math.round(right.position.y) ||
                      Math.round(left.position.x) - Math.round(right.position.x)
                    );
                    return JSON.stringify(visualGroup.map((node) => node.id)) === JSON.stringify(expectedGroup.map((node) => node.id));
                  });
                  plain.click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const state = browser.__relationshipState;
                  const graph = state && state.visibleGraph;
                  const statusValues = state.statusFilter.values.filter((value) => state.statusFilter.enabled.has(value));
                  const rankMap = state.traversal.typeRanks;
                  const nodes = graph.nodes.map((node) => ({
                    id: node.id,
                    type: node.type,
                    status: node.status,
                    label: node.label,
                    statusRank: statusValues.indexOf(node.status),
                    typeRank: rankMap[node.type] ?? 99,
                  }));
                  const expected = nodes.slice().sort((left, right) =>
                    left.statusRank - right.statusRank ||
                    left.typeRank - right.typeRank ||
                    String(left.type).localeCompare(String(right.type)) ||
                    String(left.label).localeCompare(String(right.label))
                  );
                  const startLevel = document.querySelector('[data-relationship-projection-level="0"]');
                  const startAll = startLevel && startLevel.querySelector("[data-relationship-projection-all]");
                  const startAllDisabledInPlainList = Boolean(startAll && startAll.disabled);
                  const failChipBeforeAllNone = browser.querySelector('[data-relationship-status-value="fail"]');
                  if (failChipBeforeAllNone) failChipBeforeAllNone.click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  if (startAll && startAll.checked) startAll.click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  for (const level of Array.from(document.querySelectorAll("[data-relationship-projection-level]"))) {
                    const checkbox = level.querySelector("[data-relationship-projection-all]");
                    if (checkbox && checkbox.checked) {
                      checkbox.click();
                      await new Promise(resolve => requestAnimationFrame(resolve));
                    }
                  }
                  const plainListVisibleAtAllNone = Boolean(browser.querySelector("[data-relationship-plain-list]"));
                  const statusChipCountAtAllNone = browser.querySelectorAll("[data-relationship-status-value]").length;
                  const domainCheckbox = document.querySelector('[data-relationship-projection-type="domain"]');
                  if (domainCheckbox && !domainCheckbox.checked) domainCheckbox.click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const afterStartNoneState = browser.__relationshipState;
                  const afterStartNoneGraph = afterStartNoneState.visibleGraph;
                  const afterStartNoneTypes = afterStartNoneGraph.nodes.map((node) => node.type);
                  const failChipAfterAllNone = browser.querySelector('[data-relationship-status-value="fail"]');
                  return {
                    pass: JSON.stringify(nodes.map((node) => node.id)) === JSON.stringify(expected.map((node) => node.id)),
                    normalPass: JSON.stringify(normalNodes.map((node) => node.id)) === JSON.stringify(normalExpected.map((node) => node.id)),
                    normalVisualPass,
                    plainListMode: Boolean(state.plainListMode),
                    edges: graph.edges.length,
                    statusValues,
                    startAllDisabledInPlainList,
                    afterStartNonePlainListMode: Boolean(afterStartNoneState.plainListMode),
                    afterStartNoneTypes,
                    plainListVisibleAtAllNone,
                    statusChipCountAtAllNone,
                    failChipEnabledAfterAllNone: Boolean(failChipAfterAllNone && failChipAfterAllNone.getAttribute("aria-pressed") === "true"),
                    normalNodes,
                    normalExpected,
                    nodes,
                    expected,
                  };
                })()""",
                await_promise=True,
            )

        self.assertIsInstance(result, dict)
        self.assertTrue(result.get("plainListMode"), result)
        self.assertEqual(0, result.get("edges"), result)
        self.assertEqual(["not_failed", "fail"], result.get("statusValues"), result)
        self.assertTrue(result.get("normalPass"), result)
        self.assertTrue(result.get("normalVisualPass"), result)
        self.assertTrue(result.get("pass"), result)
        self.assertFalse(result.get("startAllDisabledInPlainList"), result)
        self.assertTrue(result.get("afterStartNonePlainListMode"), result)
        self.assertNotIn("product", result.get("afterStartNoneTypes"), result)
        self.assertIn("domain", result.get("afterStartNoneTypes"), result)
        self.assertTrue(result.get("plainListVisibleAtAllNone"), result)
        self.assertEqual(0, result.get("statusChipCountAtAllNone"), result)
        self.assertTrue(result.get("failChipEnabledAfterAllNone"), result)

    def test_relationship_pagination_keeps_status_groups_contiguous(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report_json = root / "report.json"
            output = root / "report.html"
            report_json.write_text(json.dumps(_paginated_status_order_payload()), encoding="utf-8")

            status = main(["--report-json", str(report_json), "--output", str(output)])
            self.assertEqual(0, status)

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  document.querySelector("[data-relationship-open]").click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const browser = document.querySelector("[data-relationship-browser]");
                  const state = browser.__relationshipState;
                  const initialPageCount = state.visibleGraph.pagination.pageCount;
                  const firstPage = state.visibleGraph.nodes.filter((node) => node.id !== state.selectedId).map((node) => node.status);
                  browser.querySelector("[data-relationship-page-next]").click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const secondPage = state.visibleGraph.nodes.filter((node) => node.id !== state.selectedId).map((node) => node.status);
                  const firstUnknown = firstPage.indexOf("unknown");
                  const lastNotFailed = firstPage.lastIndexOf("not_failed");
                  browser.querySelector('[data-relationship-status-value="unknown"]').click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const unknownChip = browser.querySelector('[data-relationship-status-value="unknown"]');
                  const filteredStatuses = state.visibleGraph.nodes.filter((node) => node.id !== state.selectedId).map((node) => node.status);
                  return {
                    pageCount: initialPageCount,
                    firstPage,
                    secondPage,
                    statusGroupsAreContiguous: lastNotFailed === -1 || firstUnknown === -1 || lastNotFailed < firstUnknown,
                    noNotFailedOnSecondPage: !secondPage.includes("not_failed"),
                    unknownChipVisibleAfterDisable: Boolean(unknownChip),
                    unknownChipOffAfterDisable: Boolean(unknownChip && unknownChip.classList.contains("is-off")),
                    noUnknownAfterDisable: !filteredStatuses.includes("unknown"),
                  };
                })()""",
                await_promise=True,
            )

        self.assertEqual(3, result.get("pageCount"), result)
        self.assertTrue(result.get("statusGroupsAreContiguous"), result)
        self.assertTrue(result.get("noNotFailedOnSecondPage"), result)
        self.assertTrue(result.get("unknownChipVisibleAfterDisable"), result)
        self.assertTrue(result.get("unknownChipOffAfterDisable"), result)
        self.assertTrue(result.get("noUnknownAfterDisable"), result)

    def test_relationship_selection_table_header_does_not_overlap_rows(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            report_json = root / "report.json"
            output = root / "report.html"
            report_json.write_text(json.dumps(_generic_report_payload()), encoding="utf-8")

            status = main(["--report-json", str(report_json), "--output", str(output)])
            self.assertEqual(0, status)

            result = _evaluate_in_browser(
                output,
                r"""(async () => {
                  document.querySelector("[data-relationship-open]").click();
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const main = document.querySelector(".relationship-explorer-main");
                  const control = document.querySelector(".relationship-control-bar");
                  const panel = document.querySelector(".relationship-selection-panel");
                  const tableBox = document.querySelector(".relationship-selection-table");
                  const heading = document.querySelector(".relationship-selection-table-head");
                  const header = document.querySelector(".relationship-selection-table thead");
                  const firstRow = document.querySelector(".relationship-selection-table tbody tr");
                  if (!main || !control || !panel || !tableBox || !heading || !header || !firstRow) {
                    return {pass: false, reason: "selection table parts missing"};
                  }
                  panel.scrollIntoView({block: "start"});
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  main.scrollTop += 42;
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  await new Promise(resolve => requestAnimationFrame(resolve));
                  const mainRect = main.getBoundingClientRect();
                  const controlRect = control.getBoundingClientRect();
                  const headingRect = heading.getBoundingClientRect();
                  const headerRect = header.getBoundingClientRect();
                  const tableBoxRect = tableBox.getBoundingClientRect();
                  const firstRowRect = firstRow.getBoundingClientRect();
                  const firstCellStyle = getComputedStyle(firstRow.cells[0]);
                  const visibleTableRows = [...document.querySelectorAll(".relationship-selection-table tr")]
                    .map(row => row.getBoundingClientRect())
                    .filter(rect => rect.bottom > mainRect.top && rect.top < mainRect.bottom);
                  const controlOverlapsRows = visibleTableRows.some(rect =>
                    rect.bottom > controlRect.top + 1 && rect.top < controlRect.bottom - 1
                  );
                  const tableBorderCrossesVisibleRows = visibleTableRows.some(rect =>
                    tableBoxRect.bottom > rect.top + 1 && tableBoxRect.bottom < rect.bottom - 1
                  );
                  return {
                    pass: firstRowRect.top >= headerRect.bottom - 1 && !controlOverlapsRows && !tableBorderCrossesVisibleRows,
                    controlPosition: getComputedStyle(control).position,
                    panelAlignContent: getComputedStyle(panel).alignContent,
                    tableAlignSelf: getComputedStyle(tableBox).alignSelf,
                    headingPosition: getComputedStyle(heading).position,
                    headerPosition: getComputedStyle(header).position,
                    mainTop: Math.round(mainRect.top),
                    controlTop: Math.round(controlRect.top),
                    controlBottom: Math.round(controlRect.bottom),
                    tableBottom: Math.round(tableBoxRect.bottom),
                    headingBottom: Math.round(headingRect.bottom),
                    headerBottom: Math.round(headerRect.bottom),
                    firstRowTop: Math.round(firstRowRect.top),
                    firstCellBorderBottom: firstCellStyle.borderBottomWidth,
                    firstCellLineHeight: firstCellStyle.lineHeight,
                    controlOverlapsRows,
                    tableBorderCrossesVisibleRows,
                  };
                })()""",
                await_promise=True,
                viewport={"width": 1440, "height": 720, "deviceScaleFactor": 1, "mobile": False},
            )

        self.assertTrue(result.get("pass"), result)
        self.assertEqual("static", result.get("controlPosition"), result)
        self.assertEqual("start", result.get("panelAlignContent"), result)
        self.assertEqual("start", result.get("tableAlignSelf"), result)
        self.assertEqual("static", result.get("headingPosition"), result)
        self.assertEqual("static", result.get("headerPosition"), result)
        self.assertEqual("0px", result.get("firstCellBorderBottom"), result)


def _generic_report_payload() -> dict[str, object]:
    rows = [{"id": f"row-{index:03d}", "status": "not_failed"} for index in range(1, 80)]
    component_nodes = [
        {
            "id": f"component:{index}",
            "type": "component",
            "label": f"Component {index}",
            "status": "not_failed",
        }
        for index in range(1, 61)
    ]
    component_edges = [
        {"source": "product:test", "target": f"component:{index}", "relation": "contains"}
        for index in range(1, 61)
    ]
    return {
        "title": "Synthetic dashboard",
        "summary_blocks": [{"type": "text", "body": "Synthetic browser smoke report."}],
        "metric_tables": [
            {
                "title": "Metrics",
                "columns": [
                    {"key": "name", "label": "Name"},
                    {"key": "passed", "label": "Passed"},
                ],
                "rows": [
                    {
                        "cells": {
                            "name": {
                                "text": "Components",
                                "graph_view": {
                                    "focus": "product:test",
                                    "types": ["product", "component"],
                                    "target_type": "component",
                                },
                            },
                            "passed": {
                                "text": "60",
                                "status": "not_failed",
                                "graph_view": {
                                    "focus": "product:test",
                                    "types": ["product", "component"],
                                    "target_type": "component",
                                    "filters": {"component": {"status": ["not_failed"]}},
                                },
                            },
                        }
                    }
                ],
            }
        ],
        "tables": [{"title": "Synthetic rows", "columns": ["id", "status"], "rows": rows}],
        "relationship_graph": {
            "title": "Synthetic graph",
            "nodes": [
                {"id": "product:test", "type": "product", "label": "Test product", "status": "not_failed"},
                *component_nodes,
            ],
            "edges": component_edges,
        },
    }


def _plantuml_export_payload() -> dict[str, object]:
    return {
        "title": "Synthetic PlantUML export report",
        "summary_blocks": [{"type": "diagram", "diagram": "flow", "diagram_focus": ["PlantUML note"]}],
        "diagrams": {
            "flow": {
                "title": "Synthetic PlantUML flow",
                "svg_inline": (
                    '<svg xmlns="http://www.w3.org/2000/svg" width="240px" height="140px" '
                    'viewBox="0 0 240 140" preserveAspectRatio="none">'
                    '<rect x="8" y="8" width="72" height="32" fill="#F8F8F8" '
                    'style="stroke: #383838; stroke-width: 1.5;"/>'
                    '<text x="18" y="29" fill="#000000" font-family="sans-serif" '
                    'font-size="14">Source</text>'
                    '<rect x="160" y="8" width="72" height="32" fill="#F8F8F8" '
                    'style="stroke: #383838; stroke-width: 1.5;"/>'
                    '<text x="174" y="29" fill="#000000" font-family="sans-serif" '
                    'font-size="14">Target</text>'
                    '<line x1="80" y1="24" x2="158" y2="24" '
                    'style="stroke: #383838; stroke-width: 1.0;"/>'
                    '<polygon fill="#383838" points="150,20 160,24 150,28 154,24" '
                    'style="stroke: #383838; stroke-width: 1.0;"/>'
                    '<polygon points="48,72 48,122 190,122 190,82 180,72" '
                    'fill="#ECECEC" style="stroke: #383838; stroke-width: 1.0;"/>'
                    '<polygon points="180,72 180,82 190,82" '
                    'fill="#ECECEC" style="stroke: #383838; stroke-width: 1.0;"/>'
                    '<text x="56" y="96" fill="#000000" font-family="sans-serif" '
                    'font-size="13">PlantUML note</text>'
                    '<line x1="20" y1="132" x2="220" y2="132" '
                    'style="stroke: #383838; stroke-width: 1.0;"/>'
                    "</svg>"
                ),
            }
        },
    }


def _plain_search_payload() -> dict[str, object]:
    return {
        "title": "Synthetic search report",
        "summary_blocks": [{"type": "text", "body": "Synthetic relationship search report."}],
        "metric_tables": [
            {
                "title": "Metrics",
                "columns": [{"key": "name", "label": "Name"}],
                "rows": [{"cells": {"name": {"text": "Open graph", "graph_view": {"focus": "product:test"}}}}],
            }
        ],
        "relationship_graph": {
            "title": "Synthetic graph",
            "nodes": [
                {"id": "product:test", "type": "product", "label": "Test product", "status": "not_failed"},
                {
                    "id": "cdd:audio",
                    "type": "cdd",
                    "label": "CDD · Android audio routing",
                    "status": "fail",
                    "summary": "Synthetic audio behavior requirement.",
                },
            ],
            "edges": [{"source": "product:test", "target": "cdd:audio", "relation": "contains"}],
        },
    }


def _plain_list_order_payload() -> dict[str, object]:
    nodes = [
        {"id": "vsr:gamma", "type": "vsr", "label": "Gamma VSR", "status": "fail"},
        {"id": "domain:beta", "type": "domain", "label": "Beta domain", "status": "not_failed"},
        {"id": "cdd:alpha", "type": "cdd", "label": "Alpha CDD", "status": "fail"},
        {"id": "domain:alpha", "type": "domain", "label": "Alpha domain", "status": "fail"},
        {"id": "vsr:alpha", "type": "vsr", "label": "Alpha VSR", "status": "not_failed"},
        {"id": "product:test", "type": "product", "label": "Test product", "status": "not_failed"},
        {"id": "cdd:beta", "type": "cdd", "label": "Beta CDD", "status": "not_failed"},
        {"id": "domain:gamma", "type": "domain", "label": "Gamma domain", "status": "fail"},
    ]
    return {
        "title": "Synthetic plain list report",
        "summary_blocks": [{"type": "text", "body": "Synthetic plain list sorting report."}],
        "metric_tables": [
            {
                "title": "Metrics",
                "columns": [{"key": "name", "label": "Name"}],
                "rows": [{"cells": {"name": {"text": "Open graph", "graph_view": {"focus": "product:test"}}}}],
            }
        ],
        "relationship_graph": {
            "title": "Synthetic graph",
            "traversal": {"type_ranks": {"product": 0, "domain": 1, "cdd": 2, "vsr": 3}},
            "status_order": ["not_failed", "fail"],
            "nodes": nodes,
            "edges": [
                {"source": "product:test", "target": node["id"], "relation": "contains"}
                for node in nodes
                if node["id"] != "product:test"
            ],
        },
    }


def _paginated_status_order_payload() -> dict[str, object]:
    unknown_nodes = [
        {"id": f"cdd:{index:03d}", "type": "cdd", "label": f"CDD {index:03d}", "status": "unknown"}
        for index in range(1, 56)
    ]
    not_failed_nodes = [
        {"id": f"cts:{index:03d}", "type": "cts_module", "label": f"CTS {index:03d}", "status": "not_failed"}
        for index in range(1, 21)
    ]
    nodes = [
        {"id": "product:test", "type": "product", "label": "Test product", "status": "not_failed"},
        *unknown_nodes,
        *not_failed_nodes,
    ]
    return {
        "title": "Synthetic paginated status report",
        "summary_blocks": [{"type": "text", "body": "Synthetic pagination status sorting report."}],
        "metric_tables": [
            {
                "title": "Metrics",
                "columns": [{"key": "name", "label": "Name"}],
                "rows": [{"cells": {"name": {"text": "Open graph", "graph_view": {"focus": "product:test"}}}}],
            }
        ],
        "relationship_graph": {
            "title": "Synthetic graph",
            "traversal": {"type_ranks": {"product": 0, "cdd": 1, "cts_module": 2}},
            "status_order": ["not_failed", "unknown"],
            "nodes": nodes,
            "edges": [
                {"source": "product:test", "target": node["id"], "relation": "contains"}
                for node in nodes
                if node["id"] != "product:test"
            ],
        },
    }


def _story_comments() -> dict[str, object]:
    return {
        "summary": "Synthetic story scroll report.",
        "diagrams": {
            "flow": {
                "title": "Synthetic flow",
                "svg_inline": (
                    '<svg xmlns="http://www.w3.org/2000/svg" width="240" height="120" '
                    'viewBox="0 0 240 120"><rect x="24" y="24" width="192" height="72" '
                    'rx="8" fill="#eef6ff" stroke="#0969da"/><text x="120" y="68" '
                    'font-size="18" text-anchor="middle">Synthetic flow</text></svg>'
                ),
            }
        },
        "inline": [
            {
                "file": "src/demo.c",
                "line": 120,
                "title": "Late line",
                "body": "This comment forces a long page.",
            }
        ],
        "story": [
            {"title": "Top", "body": "Start at the file.", "file": "src/demo.c"},
            {
                "title": "Late comment",
                "body": "Jump near the end.",
                "comment": {"file": "src/demo.c", "line": 120},
                "diagram": "flow",
            },
        ],
    }


def _long_diff() -> str:
    added_lines = "\n".join(f"+int demo_{index:03d}(void) {{ return {index}; }}" for index in range(1, 181))
    return (
        "diff --git a/src/demo.c b/src/demo.c\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        "+++ b/src/demo.c\n"
        "@@ -0,0 +1,180 @@\n"
        f"{added_lines}\n"
    )


def _evaluate_in_browser(
    html: Path,
    expression: str,
    *,
    await_promise: bool = False,
    viewport: dict[str, object] | None = None,
    cdp_timeout: float = 5,
    focus_emulation: bool = False,
) -> object:
    browser = _browser()
    if not browser:
        raise unittest.SkipTest("Chrome-compatible browser is not available")
    launch_failure: RuntimeError | None = None
    for attempt in range(2):
        profile_dir = Path(tempfile.mkdtemp(prefix="diff-report-browser-test-"))
        process = subprocess.Popen(
            [
                browser,
                "--headless",
                "--disable-gpu",
                "--no-sandbox",
                "--disable-crash-reporter",
                "--disable-crashpad",
                f"--user-data-dir={profile_dir}",
                "--remote-debugging-port=0",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            port = _wait_for_debug_port(profile_dir)
            targets = _browser_json(port, "/json/list")
            target = next(item for item in targets if isinstance(item, dict) and item.get("type") == "page")
            with _CdpConnection(target["webSocketDebuggerUrl"]) as cdp:
                cdp.set_timeout(cdp_timeout)
                cdp.call("Page.enable")
                cdp.call("Runtime.enable")
                cdp.call(
                    "Emulation.setDeviceMetricsOverride",
                    viewport or {"width": 1440, "height": 1000, "deviceScaleFactor": 1, "mobile": False},
                )
                if focus_emulation:
                    cdp.call("Emulation.setFocusEmulationEnabled", {"enabled": True})
                cdp.call("Page.navigate", {"url": html.resolve().as_uri()})
                _wait_for_page_ready(cdp)
                result = cdp.call(
                    "Runtime.evaluate",
                    {"expression": expression, "awaitPromise": await_promise, "returnByValue": True},
                )
                value = result.get("result", {}).get("result", {})
                if value.get("subtype") == "error":
                    raise AssertionError(value.get("description") or value)
                return value.get("value")
        except RuntimeError as error:
            if "DevTools port file" not in str(error):
                raise
            launch_failure = error
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            stderr = process.stderr.read().strip() if process.stderr else ""
            if process.stderr:
                process.stderr.close()
            shutil.rmtree(profile_dir, ignore_errors=True)
        if launch_failure and attempt == 1:
            detail = f"; Chrome stderr: {stderr}" if stderr else ""
            raise RuntimeError(f"{launch_failure}{detail}") from launch_failure

    raise AssertionError("browser launch retry loop exited unexpectedly")


def _wait_for_page_ready(cdp: "_CdpConnection") -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        response = cdp.call("Runtime.evaluate", {"expression": "document.readyState", "returnByValue": True})
        if response.get("result", {}).get("result", {}).get("value") == "complete":
            return
        time.sleep(0.05)
    raise RuntimeError("page did not finish loading")


def _wait_for_debug_port(profile_dir: Path) -> int:
    port_file = profile_dir / "DevToolsActivePort"
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if port_file.is_file():
            try:
                lines = port_file.read_text(encoding="utf-8").splitlines()
                if lines and lines[0].strip():
                    return int(lines[0])
            except (OSError, ValueError):
                pass
        time.sleep(0.05)
    raise RuntimeError("Chrome DevTools port file was not ready")


def _browser_json(port: int, path: str) -> object:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


class _CdpConnection:
    def __init__(self, websocket_url: str) -> None:
        prefix = "ws://"
        if not websocket_url.startswith(prefix):
            raise ValueError(f"unsupported DevTools websocket URL: {websocket_url}")
        host_port, self.path = websocket_url[len(prefix) :].split("/", 1)
        self.path = "/" + self.path
        self.host, port = host_port.split(":", 1)
        self.port = int(port)
        self.sock: socket.socket | None = None
        self.next_id = 1

    def __enter__(self) -> "_CdpConnection":
        raw = socket.create_connection((self.host, self.port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        raw.sendall(request.encode("ascii"))
        response = raw.recv(4096)
        if b" 101 " not in response.split(b"\r\n", 1)[0]:
            raw.close()
            raise RuntimeError("DevTools websocket handshake failed")
        self.sock = raw
        return self

    def __exit__(self, _exc_type: object, _exc: object, _traceback: object) -> None:
        if self.sock:
            self.sock.close()
            self.sock = None

    def set_timeout(self, timeout: float) -> None:
        if self.sock is None:
            raise RuntimeError("websocket is not connected")
        self.sock.settimeout(timeout)

    def call(self, method: str, params: dict[str, object] | None = None) -> dict[str, object]:
        message_id = self.next_id
        self.next_id += 1
        self._send_json({"id": message_id, "method": method, "params": params or {}})
        while True:
            message = self._recv_json()
            if message.get("id") == message_id:
                if "error" in message:
                    raise RuntimeError(f"CDP {method} failed: {message['error']}")
                return message

    def _send_json(self, payload: dict[str, object]) -> None:
        self._send_frame(json.dumps(payload, separators=(",", ":")).encode("utf-8"))

    def _recv_json(self) -> dict[str, object]:
        while True:
            opcode, payload = self._recv_frame()
            if opcode == 1:
                return json.loads(payload.decode("utf-8"))
            if opcode == 9:
                self._send_frame(payload, opcode=10)

    def _send_frame(self, payload: bytes, opcode: int = 1) -> None:
        if self.sock is None:
            raise RuntimeError("websocket is not connected")
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.extend([0x80 | 126])
            header.extend(struct.pack("!H", length))
        else:
            header.extend([0x80 | 127])
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.sock.sendall(bytes(header) + mask + masked)

    def _recv_frame(self) -> tuple[int, bytes]:
        if self.sock is None:
            raise RuntimeError("websocket is not connected")
        first, second = self._read_exact(2)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._read_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._read_exact(8))[0]
        mask = self._read_exact(4) if masked else b""
        payload = self._read_exact(length)
        if masked:
            payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        return opcode, payload

    def _read_exact(self, size: int) -> bytes:
        if self.sock is None:
            raise RuntimeError("websocket is not connected")
        chunks = bytearray()
        while len(chunks) < size:
            chunk = self.sock.recv(size - len(chunks))
            if not chunk:
                raise RuntimeError("websocket closed")
            chunks.extend(chunk)
        return bytes(chunks)
