from __future__ import annotations


def review_feedback_script() -> str:
    return r"""<script>
(function () {
  const tokenMeta = document.querySelector(
    "meta[name='agent-workspace-review-feedback-token']"
  );
  if (!tokenMeta) {
    return;
  }

  const drafts = new Map();
  let activeEditor = null;
  let submissionId = null;
  let statusTimer = null;
  let sendInFlight = false;

  function feedbackServer() {
    const server = window.agentWorkspaceDiffFeedbackServer;
    if (!server || !server.data || !Array.isArray(server.data.capabilities)) {
      return null;
    }
    return server.data.capabilities.includes("review_feedback") ? server : null;
  }

  function rowTarget(row) {
    const file = row.dataset.file;
    const newLine = Number(row.dataset.newLine || 0);
    const oldLine = Number(row.dataset.oldLine || 0);
    if (!file || (!newLine && !oldLine)) {
      return null;
    }
    return {
      file,
      line: newLine || oldLine,
      side: newLine ? "new" : "old",
      code: (row.querySelector(".code") || {}).textContent || "",
    };
  }

  function draftKey(target) {
    return JSON.stringify([target.file, target.side, target.line]);
  }

  function makeButton(label, className, action) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = className;
    button.dataset.reviewAction = action;
    button.textContent = label;
    return button;
  }

  function installLineButtons() {
    for (const row of document.querySelectorAll(
      "tr[data-file][data-new-line], tr[data-file][data-old-line]"
    )) {
      if (row.querySelector(".review-add-button") || !rowTarget(row)) {
        continue;
      }
      const numberCell = row.querySelector(".num");
      if (!numberCell) {
        continue;
      }
      const button = makeButton("+", "review-add-button", "open");
      button.title = "Add review comment";
      button.setAttribute("aria-label", "Add review comment on this line");
      button.disabled = !feedbackServer();
      numberCell.prepend(button);
    }
  }

  function removeEditor() {
    if (activeEditor) {
      activeEditor.remove();
      activeEditor = null;
    }
  }

  function openEditor(row) {
    const target = rowTarget(row);
    if (!target || !feedbackServer()) {
      return;
    }
    removeEditor();
    const key = draftKey(target);
    const existing = drafts.get(key);
    const editorRow = document.createElement("tr");
    editorRow.className = "review-editor-row";
    const cell = document.createElement("td");
    cell.colSpan = 3;
    const editor = document.createElement("div");
    editor.className = "review-editor";
    const location = document.createElement("label");
    location.className = "review-editor-location";
    location.textContent = `${target.file}:${target.line}`;
    const textarea = document.createElement("textarea");
    textarea.className = "review-editor-input";
    textarea.placeholder = "Leave feedback for the agent...";
    textarea.rows = 4;
    textarea.value = existing ? existing.text : "";
    textarea.id = `review-editor-${target.side}-${target.line}`;
    location.htmlFor = textarea.id;
    const actions = document.createElement("div");
    actions.className = "review-editor-actions";
    actions.append(
      makeButton(existing ? "Update comment" : "Add comment", "review-primary", "save"),
      makeButton("Cancel", "review-secondary", "cancel")
    );
    editor.append(location, textarea, actions);
    cell.append(editor);
    editorRow.append(cell);
    editorRow._reviewTarget = target;
    row.after(editorRow);
    activeEditor = editorRow;
    textarea.focus();
  }

  function saveEditor() {
    if (!activeEditor) {
      return;
    }
    const textarea = activeEditor.querySelector(".review-editor-input");
    const text = textarea.value.trim();
    if (!text) {
      textarea.focus();
      return;
    }
    const target = activeEditor._reviewTarget;
    drafts.set(draftKey(target), { ...target, text });
    submissionId = null;
    clearStatus();
    removeEditor();
    renderDrafts();
  }

  function removeDraft(key) {
    drafts.delete(key);
    submissionId = null;
    clearStatus();
    renderDrafts();
  }

  function editDraft(key) {
    const draft = drafts.get(key);
    if (!draft) {
      return;
    }
    const selector = draft.side === "new"
      ? `tr[data-file="${cssEscape(draft.file)}"][data-new-line="${draft.line}"]`
      : `tr[data-file="${cssEscape(draft.file)}"][data-old-line="${draft.line}"]`;
    const row = document.querySelector(selector);
    if (row) {
      openEditor(row);
    }
  }

  function cssEscape(value) {
    if (window.CSS && typeof window.CSS.escape === "function") {
      return window.CSS.escape(value);
    }
    return String(value).replace(/["\\]/g, "\\$&");
  }

  function removeRenderedDrafts() {
    for (const row of document.querySelectorAll(".review-draft-row")) {
      row.remove();
    }
  }

  function renderDrafts() {
    removeRenderedDrafts();
    for (const [key, draft] of drafts) {
      const selector = draft.side === "new"
        ? `tr[data-file="${cssEscape(draft.file)}"][data-new-line="${draft.line}"]`
        : `tr[data-file="${cssEscape(draft.file)}"][data-old-line="${draft.line}"]`;
      const sourceRow = document.querySelector(selector);
      if (!sourceRow) {
        continue;
      }
      const row = document.createElement("tr");
      row.className = "review-draft-row";
      const cell = document.createElement("td");
      cell.colSpan = 3;
      const card = document.createElement("div");
      card.className = "review-draft-card";
      const head = document.createElement("div");
      head.className = "review-draft-head";
      const location = document.createElement("strong");
      location.textContent = `Pending · ${draft.file}:${draft.line}`;
      const actions = document.createElement("span");
      const edit = makeButton("Edit", "review-link", "edit");
      const remove = makeButton("Remove", "review-link review-link-danger", "remove");
      edit.dataset.reviewKey = key;
      remove.dataset.reviewKey = key;
      actions.append(edit, remove);
      const body = document.createElement("div");
      body.className = "review-draft-text";
      body.textContent = draft.text;
      head.append(location, actions);
      card.append(head, body);
      cell.append(card);
      row.append(cell);
      sourceRow.after(row);
    }
    updateTray();
  }

  function ensureTray() {
    let tray = document.querySelector(".review-submit-tray");
    if (tray) {
      return tray;
    }
    tray = document.createElement("aside");
    tray.className = "review-submit-tray";
    tray.hidden = true;
    const summary = document.createElement("strong");
    summary.className = "review-submit-summary";
    const status = document.createElement("span");
    status.className = "review-submit-status";
    const send = makeButton("Send review", "review-primary", "send");
    tray.append(summary, status, send);
    document.body.append(tray);
    return tray;
  }

  function updateTray() {
    const tray = ensureTray();
    const count = drafts.size;
    const status = tray.querySelector(".review-submit-status");
    tray.hidden = count === 0 && !status.textContent;
    tray.querySelector(".review-submit-summary").textContent =
      `${count} pending ${count === 1 ? "comment" : "comments"}`;
    tray.querySelector("[data-review-action='send']").disabled =
      sendInFlight || !feedbackServer();
  }

  function updateReviewControls() {
    const available = Boolean(feedbackServer());
    document.documentElement.classList.toggle("review-feedback-available", available);
    for (const button of document.querySelectorAll(".review-add-button")) {
      button.disabled = !available || sendInFlight;
    }
    for (const control of document.querySelectorAll(
      ".review-editor [data-review-action], .review-editor-input, "
      + ".review-draft-row [data-review-action]"
    )) {
      control.disabled = sendInFlight;
    }
    updateTray();
  }

  function newSubmissionId() {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, function (character) {
      const random = Math.floor(Math.random() * 16);
      const value = character === "x" ? random : (random & 0x3) | 0x8;
      return value.toString(16);
    });
  }

  function setStatus(message, isError) {
    const tray = ensureTray();
    const status = tray.querySelector(".review-submit-status");
    status.textContent = message;
    status.classList.toggle("is-error", Boolean(isError));
    if (statusTimer) {
      window.clearTimeout(statusTimer);
    }
    if (!drafts.size && !isError) {
      tray.hidden = false;
      statusTimer = window.setTimeout(function () {
        tray.hidden = true;
        status.textContent = "";
      }, 5000);
    }
  }

  function clearStatus() {
    const status = ensureTray().querySelector(".review-submit-status");
    status.textContent = "";
    status.classList.remove("is-error");
    if (statusTimer) {
      window.clearTimeout(statusTimer);
      statusTimer = null;
    }
  }

  async function sendReview() {
    const server = feedbackServer();
    if (!server || !drafts.size) {
      return;
    }
    const tray = ensureTray();
    sendInFlight = true;
    updateReviewControls();
    setStatus("Sending...", false);
    submissionId = submissionId || newSubmissionId();
    try {
      const response = await fetch(
        `http://127.0.0.1:${server.port}/api/v1/review-feedback`,
        {
          method: "POST",
          mode: "cors",
          headers: { "Content-Type": "application/json; charset=utf-8" },
          body: JSON.stringify({
            id: submissionId,
            report: window.location.href,
            report_token: tokenMeta.content,
            items: Array.from(drafts.values()),
          }),
        }
      );
      const result = await response.json();
      if (!response.ok) {
        throw new Error(result.error || `HTTP ${response.status}`);
      }
      if (result.status === "delivered") {
        drafts.clear();
        submissionId = null;
        removeRenderedDrafts();
        const destination = result.destination ? ` to ${result.destination}` : "";
        setStatus(`Review sent${destination}`, false);
      } else {
        setStatus("Agent is not safely idle. Review queued; retry Send later.", false);
      }
    } catch (error) {
      setStatus(`Send failed: ${error.message || error}`, true);
    } finally {
      sendInFlight = false;
      updateReviewControls();
    }
  }

  document.addEventListener("agent-workspace-feedback-server", function () {
    updateReviewControls();
  });

  document.addEventListener("click", function (event) {
    const button = event.target.closest("[data-review-action]");
    if (!button) {
      return;
    }
    if (sendInFlight) {
      return;
    }
    const action = button.dataset.reviewAction;
    if (action === "open") {
      openEditor(button.closest("tr"));
    } else if (action === "save") {
      saveEditor();
    } else if (action === "cancel") {
      removeEditor();
    } else if (action === "edit") {
      editDraft(button.dataset.reviewKey);
    } else if (action === "remove") {
      removeDraft(button.dataset.reviewKey);
    } else if (action === "send") {
      sendReview();
    }
  });

  installLineButtons();
  ensureTray();
  updateReviewControls();
})();
</script>
"""
