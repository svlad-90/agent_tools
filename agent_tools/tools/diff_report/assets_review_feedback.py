from __future__ import annotations


def review_feedback_script() -> str:
    return r"""<script>
(function () {
  const tokenMeta = document.querySelector(
    "meta[name='agent-workspace-review-feedback-token']"
  );
  const versionMeta = document.querySelector(
    "meta[name='agent-workspace-review-feedback-version']"
  );
  if (!tokenMeta) {
    return;
  }

  const drafts = new Map();
  const threads = new Map();
  const threadReplyDrafts = new Map();
  let activeEditor = null;
  let submissionId = null;
  let statusTimer = null;
  let sendInFlight = false;
  let threadLoadInFlight = false;
  let threadMutationInFlight = false;
  let threadReloadRequested = false;
  let loadedServerPort = null;
  let threadsPayloadSignature = null;
  let reviewEventSource = null;
  let reviewEventSourcePort = null;
  let reportReloadPending = false;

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
    const target = {
      file,
      line: newLine || oldLine,
      side: newLine ? "new" : "old",
      code: rowCode(row, "source-v1"),
      anchor_format: "source-v1",
    };
    const context = rowContext(target, row, target.anchor_format);
    target.context_before = context.before;
    target.context_after = context.after;
    return target;
  }

  function rowsForSide(file, side) {
    const attribute = side === "new" ? "data-new-line" : "data-old-line";
    return Array.from(document.querySelectorAll(
      `tr[data-file="${cssEscape(file)}"][${attribute}]`
    ));
  }

  function rowCode(row, anchorFormat) {
    const rendered = (row.querySelector(".code") || {}).textContent || "";
    return anchorFormat === "source-v1" ? rendered.slice(1) : rendered;
  }

  function rowContext(target, row, anchorFormat) {
    const rows = rowsForSide(target.file, target.side);
    const index = rows.indexOf(row);
    if (index < 0) {
      return { before: [], after: [] };
    }
    const code = function (candidate) {
      return rowCode(candidate, anchorFormat);
    };
    return {
      before: rows.slice(Math.max(0, index - 3), index).map(code),
      after: rows.slice(index + 1, index + 4).map(code),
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
    maybeReloadUpdatedReport();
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

  function contextScore(expected, actual, fromEnd) {
    const limit = Math.min(expected.length, actual.length);
    let score = 0;
    for (let offset = 1; offset <= limit; offset += 1) {
      const expectedIndex = fromEnd ? expected.length - offset : offset - 1;
      const actualIndex = fromEnd ? actual.length - offset : offset - 1;
      if (expected[expectedIndex] !== actual[actualIndex]) {
        break;
      }
      score += 1;
    }
    return score;
  }

  function locateThread(thread) {
    const lineAttribute = thread.side === "new" ? "data-new-line" : "data-old-line";
    const exact = document.querySelector(
      `tr[data-file="${cssEscape(thread.file)}"][${lineAttribute}="${thread.line}"]`
    );
    const anchorFormat = thread.anchor_format || "diff-v1";
    const codeFor = function (row) {
      return rowCode(row, anchorFormat);
    };
    if (exact && codeFor(exact) === thread.code) {
      return { row: exact, state: "current" };
    }
    const candidates = rowsForSide(thread.file, thread.side).filter(function (row) {
      return codeFor(row) === thread.code;
    });
    let best = null;
    let bestScore = 0;
    let tied = false;
    for (const row of candidates) {
      const context = rowContext(thread, row, anchorFormat);
      const score = contextScore(thread.context_before || [], context.before, true)
        + contextScore(thread.context_after || [], context.after, false);
      if (score > bestScore) {
        best = row;
        bestScore = score;
        tied = false;
      } else if (score === bestScore && score > 0) {
        tied = true;
      }
    }
    const expectedContext = (thread.context_before || []).length
      + (thread.context_after || []).length;
    const requiredScore = Math.min(2, expectedContext);
    return best && !tied && requiredScore > 0 && bestScore >= requiredScore
      ? { row: best, state: "relocated" }
      : { row: null, state: "outdated" };
  }

  function threadCard(thread, positionState) {
    const card = document.createElement("div");
    card.className = `review-thread-card is-${thread.status} is-${positionState}`;
    card.dataset.reviewThreadId = thread.id;
    const head = document.createElement("div");
    head.className = "review-thread-head";
    const location = document.createElement("strong");
    const positionLabel = positionState === "outdated"
      ? "Outdated"
      : positionState === "relocated" ? "Moved" : "Review";
    location.textContent = `${positionLabel} · ${thread.file}:${thread.line}`;
    const state = document.createElement("span");
    state.className = "review-thread-state";
    const delivery = thread.delivery_status === "queued" ? " · queued" : "";
    state.textContent = `${thread.status}${delivery}`;
    head.append(location, state);
    const messages = document.createElement("div");
    messages.className = "review-thread-messages";
    for (const message of thread.messages || []) {
      const item = document.createElement("div");
      item.className = `review-thread-message is-${message.author}`;
      const author = document.createElement("strong");
      const delivery = message.author === "user" && message.delivery_status === "queued"
        ? " · queued"
        : "";
      author.textContent = `${message.author === "assistant" ? "AI" : "You"}${delivery}`;
      const body = document.createElement("div");
      body.textContent = message.body;
      item.append(author, body);
      item._reviewMessage = message;
      if (message.author === "user" && message.delivery_status === "queued") {
        const retry = makeButton("Retry", "review-link", "retry-thread-reply");
        retry.dataset.reviewThreadId = thread.id;
        item.append(retry);
      }
      messages.append(item);
    }
    const actions = document.createElement("div");
    actions.className = "review-thread-actions";
    const stateAction = thread.status === "resolved" ? "reopen-thread" : "resolve-thread";
    const stateButton = makeButton(
      thread.status === "resolved" ? "Reopen" : "Resolve",
      "review-link",
      stateAction
    );
    const remove = makeButton("Delete", "review-link review-link-danger", "delete-thread");
    const reply = makeButton("Reply", "review-link", "open-thread-reply");
    reply.dataset.reviewThreadId = thread.id;
    stateButton.dataset.reviewThreadId = thread.id;
    remove.dataset.reviewThreadId = thread.id;
    stateButton.setAttribute(
      "aria-label",
      `${thread.status === "resolved" ? "Reopen" : "Resolve"} review thread at ${thread.file}:${thread.line}`
    );
    remove.setAttribute(
      "aria-label",
      `Delete review thread at ${thread.file}:${thread.line}`
    );
    actions.append(reply, stateButton, remove);
    card.append(head, messages, actions);
    if (threadReplyDrafts.has(thread.id)) {
      appendThreadReplyEditor(card, thread.id);
    }
    return card;
  }

  function removeRenderedThreads() {
    for (const row of document.querySelectorAll(".review-thread-row")) {
      row.remove();
    }
    const outdated = document.querySelector(".review-outdated-panel");
    if (outdated) {
      outdated.remove();
    }
  }

  function renderThreads() {
    const focusedReply = document.activeElement
      && document.activeElement.classList.contains("review-thread-reply-input")
      ? document.activeElement.closest(".review-thread-card").dataset.reviewThreadId
      : null;
    removeRenderedThreads();
    const outdated = [];
    for (const thread of threads.values()) {
      if (submissionId && drafts.size && thread.submission_id === submissionId) {
        continue;
      }
      const position = locateThread(thread);
      if (!position.row) {
        outdated.push(thread);
        continue;
      }
      const row = document.createElement("tr");
      row.className = "review-thread-row";
      const cell = document.createElement("td");
      cell.colSpan = 3;
      cell.append(threadCard(thread, position.state));
      row.append(cell);
      position.row.after(row);
    }
    if (outdated.length) {
      const panel = document.createElement("section");
      panel.className = "review-outdated-panel";
      const heading = document.createElement("h2");
      heading.textContent = "Outdated review threads";
      const explanation = document.createElement("p");
      explanation.textContent = "These comments no longer match a unique line in this report revision.";
      panel.append(heading, explanation);
      for (const thread of outdated) {
        panel.append(threadCard(thread, "outdated"));
      }
      document.body.insertBefore(panel, ensureTray());
    }
    if (focusedReply) {
      const card = document.querySelector(
        `.review-thread-card[data-review-thread-id="${cssEscape(focusedReply)}"]`
      );
      const input = card && card.querySelector(".review-thread-reply-input");
      if (input) {
        input.focus();
        input.setSelectionRange(input.value.length, input.value.length);
      }
    }
  }

  async function loadThreads(force) {
    const server = feedbackServer();
    if (!server) {
      return;
    }
    if (threadLoadInFlight) {
      threadReloadRequested = threadReloadRequested || Boolean(force);
      return;
    }
    if (!force && loadedServerPort === server.port) {
      return;
    }
    threadLoadInFlight = true;
    try {
      const query = new URLSearchParams({
        report: window.location.href,
        report_token: tokenMeta.content,
      });
      const response = await fetch(
        `http://127.0.0.1:${server.port}/api/v1/review-threads?${query.toString()}`,
        { mode: "cors" }
      );
      const result = await response.json();
      if (!response.ok) {
        throw new Error(result.error || `HTTP ${response.status}`);
      }
      const nextSignature = JSON.stringify(result.threads || []);
      loadedServerPort = server.port;
      if (nextSignature === threadsPayloadSignature) {
        return;
      }
      threadsPayloadSignature = nextSignature;
      threads.clear();
      for (const thread of result.threads || []) {
        threads.set(thread.id, thread);
      }
      renderThreads();
    } catch (error) {
      setStatus(`Could not load review threads: ${error.message || error}`, true);
    } finally {
      threadLoadInFlight = false;
      if (threadReloadRequested) {
        threadReloadRequested = false;
        loadThreads(true);
      }
      maybeReloadUpdatedReport();
    }
  }

  function connectThreadEvents() {
    const server = feedbackServer();
    if (
      reportReloadPending
      || !server
      || !server.data.capabilities.includes("review_feedback_events")
      || typeof window.EventSource !== "function"
    ) {
      return;
    }
    if (
      reviewEventSource
      && reviewEventSourcePort === server.port
      && reviewEventSource.readyState !== window.EventSource.CLOSED
    ) {
      return;
    }
    if (reviewEventSource) {
      reviewEventSource.close();
    }
    const query = new URLSearchParams({
      report: window.location.href,
      report_token: tokenMeta.content,
      report_version: versionMeta ? versionMeta.content : "",
    });
    reviewEventSource = new window.EventSource(
      `http://127.0.0.1:${server.port}/api/v1/review-events?${query.toString()}`
    );
    reviewEventSourcePort = server.port;
    reviewEventSource.addEventListener("ready", function () {
      loadThreads(true);
    });
    reviewEventSource.addEventListener("review-threads", function () {
      loadThreads(true);
    });
    reviewEventSource.addEventListener("report-content", function () {
      reviewEventSource.close();
      reviewEventSource = null;
      reviewEventSourcePort = null;
      reloadUpdatedReport();
    });
  }

  function reloadUpdatedReport() {
    if (
      drafts.size
      || activeEditor
      || threadReplyDrafts.size
      || sendInFlight
      || threadMutationInFlight
    ) {
      reportReloadPending = true;
      setStatus("Report updated. It will reload after pending edits are finished.", false);
      return;
    }
    reportReloadPending = false;
    const reloadEvent = new CustomEvent("agent-workspace-report-reload", {
      cancelable: true,
    });
    if (document.dispatchEvent(reloadEvent)) {
      window.location.reload();
    }
  }

  function maybeReloadUpdatedReport() {
    if (reportReloadPending) {
      reloadUpdatedReport();
    }
  }

  async function updateThread(threadId, action) {
    const server = feedbackServer();
    if (!server || threadMutationInFlight) {
      return;
    }
    threadMutationInFlight = true;
    updateReviewControls();
    try {
      const response = await fetch(
        `http://127.0.0.1:${server.port}/api/v1/review-thread`,
        {
          method: "PATCH",
          mode: "cors",
          headers: { "Content-Type": "application/json; charset=utf-8" },
          body: JSON.stringify({
            id: threadId,
            action,
            report: window.location.href,
            report_token: tokenMeta.content,
          }),
        }
      );
      const result = await response.json();
      if (!response.ok) {
        throw new Error(result.error || `HTTP ${response.status}`);
      }
      if (action === "delete") {
        threads.delete(threadId);
      } else {
        const thread = threads.get(threadId);
        if (thread) {
          thread.status = result.thread.status;
        }
      }
      renderThreads();
    } catch (error) {
      setStatus(`Thread update failed: ${error.message || error}`, true);
    } finally {
      threadMutationInFlight = false;
      updateReviewControls();
      if (threadReloadRequested) {
        threadReloadRequested = false;
        loadThreads(true);
      }
      maybeReloadUpdatedReport();
    }
  }

  function appendThreadReplyEditor(card, threadId) {
    const draft = threadReplyDrafts.get(threadId);
    if (!draft || card.querySelector(".review-thread-reply")) {
      return;
    }
    const actions = card.querySelector(".review-thread-actions");
    const editor = document.createElement("div");
    editor.className = "review-thread-reply";
    const textarea = document.createElement("textarea");
    textarea.className = "review-thread-reply-input";
    textarea.placeholder = "Continue this thread...";
    textarea.rows = 3;
    textarea.value = draft.body;
    const editorActions = document.createElement("div");
    editorActions.className = "review-editor-actions";
    const send = makeButton("Send reply", "review-primary", "send-thread-reply");
    send.dataset.reviewThreadId = threadId;
    editorActions.append(
      send,
      makeButton("Cancel", "review-secondary", "cancel-thread-reply")
    );
    editor.append(textarea, editorActions);
    card.insertBefore(editor, actions);
  }

  function openThreadReply(button) {
    const card = button.closest(".review-thread-card");
    if (!card || card.querySelector(".review-thread-reply")) {
      return;
    }
    const threadId = button.dataset.reviewThreadId;
    if (!threadReplyDrafts.has(threadId)) {
      threadReplyDrafts.set(threadId, {id: newSubmissionId(), body: ""});
    }
    appendThreadReplyEditor(card, threadId);
    card.querySelector(".review-thread-reply-input").focus();
  }

  async function sendThreadReply(threadId, messageId, body) {
    const server = feedbackServer();
    if (!server || threadMutationInFlight || !body.trim()) {
      return;
    }
    threadMutationInFlight = true;
    updateReviewControls();
    try {
      const response = await fetch(
        `http://127.0.0.1:${server.port}/api/v1/review-thread/reply`,
        {
          method: "POST",
          mode: "cors",
          headers: { "Content-Type": "application/json; charset=utf-8" },
          body: JSON.stringify({
            id: messageId,
            thread_id: threadId,
            body: body.trim(),
            report: window.location.href,
            report_token: tokenMeta.content,
          }),
        }
      );
      const result = await response.json();
      if (!response.ok) {
        throw new Error(result.error || `HTTP ${response.status}`);
      }
      setStatus(
        result.status === "delivered"
          ? "Thread reply sent"
          : "Agent is not safely idle. Reply queued; use Retry later.",
        false
      );
      const activeDraft = threadReplyDrafts.get(threadId);
      if (activeDraft && activeDraft.id === messageId) {
        threadReplyDrafts.delete(threadId);
      }
      await loadThreads(true);
    } catch (error) {
      setStatus(`Thread reply failed: ${error.message || error}`, true);
    } finally {
      threadMutationInFlight = false;
      updateReviewControls();
      if (threadReloadRequested) {
        threadReloadRequested = false;
        loadThreads(true);
      }
      maybeReloadUpdatedReport();
    }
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
      + ".review-draft-row [data-review-action], .review-thread-card [data-review-action], "
      + ".review-thread-reply-input"
    )) {
      const threadControl = Boolean(control.closest(".review-thread-card"));
      control.disabled = sendInFlight || (threadControl && threadMutationInFlight);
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
    if (!drafts.size && !isError && !reportReloadPending) {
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
      await loadThreads(true);
    } catch (error) {
      setStatus(`Send failed: ${error.message || error}`, true);
    } finally {
      sendInFlight = false;
      updateReviewControls();
      maybeReloadUpdatedReport();
    }
  }

  document.addEventListener("agent-workspace-feedback-server", function () {
    updateReviewControls();
    loadThreads(false);
    connectThreadEvents();
  });

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") {
      loadThreads(true);
      connectThreadEvents();
    }
  });

  document.addEventListener("input", function (event) {
    if (!event.target.classList.contains("review-thread-reply-input")) {
      return;
    }
    const card = event.target.closest(".review-thread-card");
    const draft = card && threadReplyDrafts.get(card.dataset.reviewThreadId);
    if (draft) {
      draft.body = event.target.value;
    }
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
      maybeReloadUpdatedReport();
    } else if (action === "edit") {
      editDraft(button.dataset.reviewKey);
    } else if (action === "remove") {
      removeDraft(button.dataset.reviewKey);
    } else if (action === "send") {
      sendReview();
    } else if (action === "resolve-thread") {
      updateThread(button.dataset.reviewThreadId, "resolve");
    } else if (action === "reopen-thread") {
      updateThread(button.dataset.reviewThreadId, "reopen");
    } else if (action === "delete-thread") {
      updateThread(button.dataset.reviewThreadId, "delete");
    } else if (action === "open-thread-reply") {
      openThreadReply(button);
    } else if (action === "cancel-thread-reply") {
      const card = button.closest(".review-thread-card");
      threadReplyDrafts.delete(card.dataset.reviewThreadId);
      button.closest(".review-thread-reply").remove();
      maybeReloadUpdatedReport();
    } else if (action === "send-thread-reply") {
      const editor = button.closest(".review-thread-reply");
      const body = editor.querySelector(".review-thread-reply-input").value;
      const draft = threadReplyDrafts.get(button.dataset.reviewThreadId);
      sendThreadReply(button.dataset.reviewThreadId, draft.id, body);
    } else if (action === "retry-thread-reply") {
      const message = button.closest(".review-thread-message")._reviewMessage;
      sendThreadReply(button.dataset.reviewThreadId, message.id, message.body);
    }
  });

  installLineButtons();
  ensureTray();
  updateReviewControls();
  loadThreads(false);
  connectThreadEvents();
})();
</script>
"""
