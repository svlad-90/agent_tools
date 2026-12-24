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

  let reviewRuntimeStarted = false;

  function supportsReviewFeedback(server) {
    return Boolean(
      server
      && server.data
      && Array.isArray(server.data.capabilities)
      && server.data.capabilities.includes("review_feedback")
    );
  }

  function startReviewRuntime() {
    if (reviewRuntimeStarted) {
      return;
    }
    reviewRuntimeStarted = true;

  const drafts = new Map();
  const codeSuggestionDrafts = new Set();
  const threads = new Map();
  const threadExpansion = new Map();
  const approvals = new Map();
  const agentProgress = new Map();
  const activeUserMessageByDestination = new Map();
  const threadReplyDrafts = new Map();
  const selectedBlocks = [];
  let pendingRangeStart = null;
  let dragRange = null;
  let suppressNextLineActionClick = false;
  let activeEditor = null;
  let submissionId = null;
  let submissionQueued = false;
  let statusTimer = null;
  let sendInFlight = false;
  let lineActions = null;
  let lineButtonsDisabled = false;
  let threadLoadInFlight = false;
  let threadMutationInFlight = false;
  let threadReloadRequested = false;
  let loadedServerPort = null;
  let threadsPayloadSignature = null;
  let reviewEventSource = null;
  let reviewEventSourcePort = null;
  let reportReloadPending = false;
  let reportContentSwapInFlight = false;
  let approvalLoadInFlight = false;
  let approvalReloadRequested = false;
  let approvalDecisionInFlight = false;
  let approvalDialog = null;
  let announcedApprovalTokens = new Set();
  const approvalAnnouncement = document.createElement("span");
  approvalAnnouncement.className = "approval-announcement";
  approvalAnnouncement.setAttribute("role", "status");
  approvalAnnouncement.setAttribute("aria-live", "assertive");
  document.body.append(approvalAnnouncement);

  function feedbackServer() {
    const server = window.agentWorkspaceDiffFeedbackServer;
    if (!server || !server.data || !Array.isArray(server.data.capabilities)) {
      return null;
    }
    return server.data.capabilities.includes("review_feedback") ? server : null;
  }

  function multiTargetFeedbackServer() {
    const server = feedbackServer();
    return server && server.data.capabilities.includes("review_feedback_multi_target")
      ? server
      : null;
  }

  function automaticFeedbackDelivery(server) {
    return Boolean(
      server && server.data.review_feedback && server.data.review_feedback.delivery === "agent"
    );
  }

  function unresolvedSubmissionPending() {
    return Boolean(submissionId && drafts.size);
  }

  function rowTarget(row, requestedSide) {
    const file = row.dataset.file;
    const side = requestedSide || reviewSide(row);
    const line = side ? lineNumber(row, side) : 0;
    if (!file || !line) {
      return null;
    }
    const target = {
      file,
      line,
      end_line: line,
      side,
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

  function lineNumber(row, side) {
    return Number(side === "new" ? row.dataset.newLine : row.dataset.oldLine) || 0;
  }

  function reviewSide(row) {
    if (lineNumber(row, "new")) {
      return "new";
    }
    return lineNumber(row, "old") ? "old" : null;
  }

  function gutterPoint(cell) {
    if (!cell || !cell.classList.contains("num")) {
      return null;
    }
    const row = cell.closest("tr[data-file]");
    if (!row) {
      return null;
    }
    return { row, file: row.dataset.file };
  }

  function targetRows(target) {
    const endLine = Number(target.end_line || target.line);
    return rowsForSide(target.file, target.side).filter(function (row) {
      const line = lineNumber(row, target.side);
      return line >= target.line && line <= endLine;
    });
  }

  function rangeContext(rows, startIndex, length, side, anchorFormat) {
    const before = [];
    let expectedLine = lineNumber(rows[startIndex], side) - 1;
    for (let index = startIndex - 1; index >= 0 && before.length < 3; index -= 1) {
      if (lineNumber(rows[index], side) !== expectedLine) {
        break;
      }
      before.unshift(rowCode(rows[index], anchorFormat));
      expectedLine -= 1;
    }
    const after = [];
    expectedLine = lineNumber(rows[startIndex + length - 1], side) + 1;
    for (let index = startIndex + length; index < rows.length && after.length < 3; index += 1) {
      if (lineNumber(rows[index], side) !== expectedLine) {
        break;
      }
      after.push(rowCode(rows[index], anchorFormat));
      expectedLine += 1;
    }
    return { before, after };
  }

  function rowsBetweenPoints(first, last) {
    if (!first || !last || first.file !== last.file) {
      return [];
    }
    const rows = Array.from(document.querySelectorAll(
      `tr[data-file="${cssEscape(first.file)}"]`
    )).filter(reviewSide);
    const firstIndex = rows.indexOf(first.row);
    const lastIndex = rows.indexOf(last.row);
    if (firstIndex < 0 || lastIndex < 0) {
      return [];
    }
    return rows.slice(Math.min(firstIndex, lastIndex), Math.max(firstIndex, lastIndex) + 1);
  }

  function targetFromRows(rows, side) {
    const startLine = lineNumber(rows[0], side);
    const endLine = lineNumber(rows[rows.length - 1], side);
    const allRows = rowsForSide(rows[0].dataset.file, side);
    const firstIndex = allRows.indexOf(rows[0]);
    const context = rangeContext(allRows, firstIndex, rows.length, side, "source-v1");
    return {
      file: rows[0].dataset.file,
      line: startLine,
      end_line: endLine,
      side,
      code: rows.map(function (row) { return rowCode(row, "source-v1"); }).join("\n"),
      anchor_format: "source-v1",
      context_before: context.before,
      context_after: context.after,
    };
  }

  function targetsFromPoints(first, last) {
    const rows = rowsBetweenPoints(first, last);
    const runs = [];
    for (const row of rows) {
      const side = reviewSide(row);
      const line = lineNumber(row, side);
      const previous = runs[runs.length - 1];
      if (previous && previous.side === side && line === previous.lastLine + 1) {
        previous.rows.push(row);
        previous.lastLine = line;
      } else {
        runs.push({side, lastLine: line, rows: [row]});
      }
    }
    return runs.map(function (run) { return targetFromRows(run.rows, run.side); });
  }

  function targetLabel(target) {
    const endLine = Number(target.end_line || target.line);
    const lines = `${target.line}${endLine === target.line ? "" : `-${endLine}`}`;
    return `${target.file}:${lines} (${target.side})`;
  }

  function selectionKey(target) {
    return JSON.stringify([target.file, target.side, target.line, target.end_line || target.line]);
  }

  function addSelectedBlocks(targets) {
    const additions = targets.filter(function (target) {
      return target && !selectedBlocks.some(function (item) {
        return selectionKey(item) === selectionKey(target);
      });
    });
    if (selectedBlocks.length + additions.length > 20) {
      setStatus("A comment can include at most 20 blocks.", true);
      return;
    }
    selectedBlocks.push(...additions);
    renderSelection();
  }

  function clearSelection() {
    selectedBlocks.length = 0;
    pendingRangeStart = null;
    setDragRange(null);
    renderSelection();
  }

  function clearDragPreview(range) {
    if (!range || range.previewStart === undefined) {
      return;
    }
    for (let index = range.previewStart; index <= range.previewEnd; index += 1) {
      for (const cell of range.rows[index].querySelectorAll(":scope > .num")) {
        cell.classList.remove("is-review-range-preview");
      }
    }
  }

  function setPreviewClass(rows, start, end, enabled) {
    if (start > end) {
      return;
    }
    for (let index = start; index <= end; index += 1) {
      for (const cell of rows[index].querySelectorAll(":scope > .num")) {
        cell.classList.toggle("is-review-range-preview", enabled);
      }
    }
  }

  function updateDragPreview(range) {
    if (!range.rows) {
      range.rows = Array.from(document.querySelectorAll(
        `tr[data-file="${cssEscape(range.start.file)}"]`
      )).filter(reviewSide);
      range.rowIndexes = new Map(range.rows.map(function (row, index) {
        return [row, index];
      }));
    }
    const firstIndex = range.rowIndexes.get(range.start.row);
    const lastIndex = range.rowIndexes.get(range.end.row);
    if (firstIndex === undefined || lastIndex === undefined) {
      clearDragPreview(range);
      range.previewStart = undefined;
      range.previewEnd = undefined;
      range.previewCount = 0;
      return;
    }
    const nextStart = Math.min(firstIndex, lastIndex);
    const nextEnd = Math.max(firstIndex, lastIndex);
    if (range.previewStart !== undefined) {
      setPreviewClass(
        range.rows,
        range.previewStart,
        Math.min(range.previewEnd, nextStart - 1),
        false
      );
      setPreviewClass(
        range.rows,
        Math.max(range.previewStart, nextEnd + 1),
        range.previewEnd,
        false
      );
      setPreviewClass(
        range.rows,
        nextStart,
        Math.min(nextEnd, range.previewStart - 1),
        true
      );
      setPreviewClass(
        range.rows,
        Math.max(nextStart, range.previewEnd + 1),
        nextEnd,
        true
      );
    } else {
      setPreviewClass(range.rows, nextStart, nextEnd, true);
    }
    range.previewStart = nextStart;
    range.previewEnd = nextEnd;
    range.previewCount = nextEnd - nextStart + 1;
  }

  function setDragRange(nextRange) {
    if (dragRange && dragRange !== nextRange) {
      clearDragPreview(dragRange);
    }
    dragRange = nextRange;
    document.documentElement.classList.toggle("review-range-dragging", Boolean(nextRange));
    document.documentElement.classList.toggle(
      "review-range-drag-moved", Boolean(nextRange && nextRange.moved)
    );
    if (nextRange) {
      updateDragPreview(nextRange);
    }
    renderSelectionTray();
  }

  function cancelDragRange() {
    const wasDragging = Boolean(dragRange);
    setDragRange(null);
    if (!wasDragging) {
      return;
    }
    maybeReloadUpdatedReport();
  }

  function renderSelection() {
    for (const cell of document.querySelectorAll(
      ".is-review-range, .is-review-range-start"
    )) {
      cell.classList.remove("is-review-range", "is-review-range-start");
    }
    for (const target of selectedBlocks) {
      for (const row of targetRows(target)) {
        for (const cell of row.querySelectorAll(":scope > .num")) {
          cell.classList.add("is-review-range");
        }
      }
    }
    if (pendingRangeStart) {
      for (const cell of pendingRangeStart.row.querySelectorAll(":scope > .num")) {
        cell.classList.add("is-review-range-start");
      }
    }
    renderSelectionTray();
  }

  function renderSelectionTray() {
    const picker = ensureSelectionTray();
    picker.hidden = selectedBlocks.length === 0 && !pendingRangeStart && !dragRange;
    const previewRows = dragRange ? dragRange.previewCount : 0;
    picker.querySelector(".review-selection-summary").textContent = dragRange
      ? `Selecting ${previewRows} ${previewRows === 1 ? "line" : "lines"}`
      : pendingRangeStart
        ? "Choose the second line for this block"
        : `${selectedBlocks.length} selected ${selectedBlocks.length === 1 ? "block" : "blocks"}`;
    const selectionDisabled = selectedBlocks.length === 0
      || !multiTargetFeedbackServer()
      || unresolvedSubmissionPending()
      || sendInFlight
      || reportContentSwapInFlight;
    picker.querySelector("[data-review-action='comment-selection']").disabled = selectionDisabled;
    picker.querySelector("[data-review-action='suggest-selection']").disabled = selectionDisabled;
  }

  function ensureSelectionTray() {
    let tray = document.querySelector(".review-selection-tray");
    if (tray) {
      return tray;
    }
    tray = document.createElement("aside");
    tray.className = "review-selection-tray";
    tray.hidden = true;
    const summary = document.createElement("strong");
    summary.className = "review-selection-summary";
    summary.setAttribute("role", "status");
    summary.setAttribute("aria-live", "polite");
    tray.append(
      summary,
      makeButton("+", "review-primary", "comment-selection"),
      makeButton("✎", "review-secondary", "suggest-selection"),
      makeButton("Clear", "review-secondary", "clear-selection")
    );
    tray.querySelector("[data-review-action='comment-selection']").title =
      "Comment on selected blocks";
    tray.querySelector("[data-review-action='comment-selection']").setAttribute(
      "aria-label", "Comment on selected blocks"
    );
    tray.querySelector("[data-review-action='suggest-selection']").title =
      "Suggest edits for selected blocks";
    tray.querySelector("[data-review-action='suggest-selection']").setAttribute(
      "aria-label", "Suggest edits for selected blocks"
    );
    document.body.append(tray);
    return tray;
  }

  function draftKey(targets) {
    return JSON.stringify(targets.map(selectionKey));
  }

  function makeButton(label, className, action) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = className;
    button.dataset.reviewAction = action;
    button.textContent = label;
    return button;
  }

  function setLineGuttersFocusable(container, available) {
    for (const cell of container.querySelectorAll(".num[data-review-gutter]")) {
      if (available) {
        cell.tabIndex = 0;
      } else {
        cell.removeAttribute("tabindex");
      }
    }
  }

  function showLineActions(row) {
    const numberCell = row && row.cells[0];
    if (!numberCell || !row.dataset.file || !reviewSide(row) || !feedbackServer()) {
      return null;
    }
    if (!lineActions) {
      const add = makeButton("+", "review-add-button", "open");
      add.title = "Add review comment";
      add.setAttribute("aria-label", "Add review comment on this line");
      add.setAttribute("aria-keyshortcuts", "Control+Space");
      const edit = makeButton("✎", "review-edit-button", "suggest");
      edit.title = "Suggest an edit";
      edit.setAttribute("aria-label", "Suggest an edit on this line");
      edit.setAttribute("aria-keyshortcuts", "Control+Space");
      lineActions = document.createElement("span");
      lineActions.className = "review-line-actions";
      lineActions.append(add, edit);
      for (const button of lineActions.children) {
        button.disabled = lineButtonsDisabled;
      }
    }
    if (lineActions.parentElement !== numberCell) {
      numberCell.prepend(lineActions);
    }
    return lineActions;
  }

  function activateLineActions(event) {
    const point = gutterPoint(event.target.closest(".num"));
    const gutterFocused = lineActions?.parentElement?.contains(document.activeElement);
    if (point && !dragRange && (event.type !== "pointerover" || !gutterFocused)) {
      showLineActions(point.row);
    }
  }

  function deactivateHoveredLineActions(event) {
    const cell = lineActions?.parentElement;
    if (!cell || event.pointerType !== "mouse" || dragRange || cell.contains(document.activeElement)) {
      return;
    }
    const last = gutterPoint(event.target.closest(".num"));
    const next = gutterPoint(event.relatedTarget?.closest?.(".num"));
    if (last?.row === cell.parentElement && next?.row !== last.row) {
      lineActions.remove();
    }
  }

  function deactivateFocusedLineActions(event) {
    const cell = lineActions?.parentElement;
    if (
      cell && !reportContentSwapInFlight && !dragRange
      && cell.contains(event.target) && !cell.contains(event.relatedTarget)
      && !cell.parentElement.querySelector(":scope > .num:hover")
    ) {
      lineActions.remove();
    }
  }

  function installRangeSelection() {
    document.addEventListener("keydown", function (event) {
      if (
        !(event.ctrlKey || event.metaKey)
        || event.key !== " "
        || !event.target.closest('.review-line-actions, .num[tabindex="0"]')
        || !multiTargetFeedbackServer()
        || unresolvedSubmissionPending()
        || reportContentSwapInFlight
      ) {
        return;
      }
      const point = gutterPoint(event.target.closest(".num"));
      if (!point) {
        return;
      }
      event.preventDefault();
      if (!pendingRangeStart || pendingRangeStart.file !== point.file) {
        pendingRangeStart = point;
        renderSelection();
        return;
      }
      addSelectedBlocks(targetsFromPoints(pendingRangeStart, point));
      pendingRangeStart = null;
      renderSelection();
    });
    document.addEventListener("mousedown", function (event) {
      if (
        !multiTargetFeedbackServer()
        || unresolvedSubmissionPending()
        || reportContentSwapInFlight
        || event.button !== 0
      ) {
        return;
      }
      const point = gutterPoint(event.target.closest(".num"));
      if (!point) {
        return;
      }
      event.preventDefault();
      const focusedAction = document.activeElement
        && document.activeElement.closest(".review-line-actions");
      if (focusedAction) {
        document.activeElement.blur();
      }
      setDragRange({
        start: point,
        end: point,
        moved: false,
        startedOnAction: Boolean(event.target.closest(".review-line-actions")),
      });
    });
    document.addEventListener("mouseover", function (event) {
      if (!dragRange || !(event.buttons & 1)) {
        return;
      }
      const point = gutterPoint(event.target.closest(".num"));
      if (!point || point.file !== dragRange.start.file) {
        return;
      }
      dragRange.end = point;
      dragRange.moved = dragRange.moved || point.row !== dragRange.start.row;
      setDragRange(dragRange);
    });
    document.addEventListener("mouseup", function (event) {
      if (!dragRange) {
        return;
      }
      const completed = dragRange;
      setDragRange(null);
      const releasePoint = gutterPoint(event.target.closest(".num"));
      if (
        releasePoint
        && releasePoint.file === completed.start.file
      ) {
        completed.end = releasePoint;
        completed.moved = completed.moved || releasePoint.row !== completed.start.row;
      }
      const actionCell = lineActions?.parentElement;
      if (
        actionCell && releasePoint?.row !== actionCell.parentElement
        && !actionCell.contains(document.activeElement)
      ) {
        lineActions.remove();
      }
      if (completed.moved) {
        event.preventDefault();
        if (completed.startedOnAction && lineActions?.isConnected) {
          suppressNextLineActionClick = true;
          window.setTimeout(function () { suppressNextLineActionClick = false; }, 0);
        }
        pendingRangeStart = null;
        addSelectedBlocks(targetsFromPoints(completed.start, completed.end));
        maybeReloadUpdatedReport();
        return;
      }
      if (completed.startedOnAction) {
        return;
      }
      if (!event.ctrlKey && !event.metaKey) {
        if (selectedBlocks.length || pendingRangeStart) {
          clearSelection();
        }
        maybeReloadUpdatedReport();
        return;
      }
      event.preventDefault();
      if (
        !pendingRangeStart
        || pendingRangeStart.file !== completed.start.file
      ) {
        pendingRangeStart = completed.start;
        renderSelection();
        return;
      }
      addSelectedBlocks(targetsFromPoints(pendingRangeStart, completed.start));
      pendingRangeStart = null;
      renderSelection();
      maybeReloadUpdatedReport();
    });
    window.addEventListener("blur", cancelDragRange);
    document.addEventListener("mouseleave", cancelDragRange);
  }

  function removeEditor() {
    if (activeEditor) {
      activeEditor.remove();
      activeEditor = null;
      renderEditorTargets();
    }
  }

  function renderEditorTargets(anchorRows) {
    for (const row of document.querySelectorAll("tr.is-review-editor-target")) {
      row.classList.remove("is-review-editor-target");
    }
    if (!activeEditor) {
      return;
    }
    const rows = anchorRows || activeEditor._reviewTargets.flatMap(targetRows);
    for (const row of rows) {
      row.classList.add("is-review-editor-target");
    }
  }

  function openEditor(row, requestedTargets, initialText, codeSuggestion) {
    const targets = requestedTargets || [rowTarget(row)];
    if (
      !targets.length
      || targets.some(function (target) { return !target; })
      || !feedbackServer()
      || unresolvedSubmissionPending()
      || reportContentSwapInFlight
    ) {
      return;
    }
    removeEditor();
    const key = draftKey(targets);
    const existing = drafts.get(key);
    const editorRow = document.createElement("tr");
    editorRow.className = "review-editor-row";
    const cell = document.createElement("td");
    cell.colSpan = 3;
    const editor = document.createElement("div");
    editor.className = "review-editor";
    editor.classList.toggle("is-code-suggestion", Boolean(codeSuggestion));
    const location = document.createElement("label");
    location.className = "review-editor-location";
    location.textContent = targets.map(targetLabel).join(" · ");
    const textarea = document.createElement("textarea");
    textarea.className = "review-editor-input";
    textarea.placeholder = "Leave feedback for the agent...";
    textarea.rows = 4;
    textarea.value = existing ? existing.text : initialText || "";
    textarea.id = `review-editor-${targets[0].side}-${targets[0].line}`;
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
    editorRow._reviewTargets = targets;
    row.after(editorRow);
    activeEditor = editorRow;
    renderEditorTargets(requestedTargets ? null : [row]);
    if (textarea.value) {
      resizeEditorInput(textarea);
    }
    textarea.focus();
  }

  function resizeEditorInput(textarea, minimumRows = 4, maximumRows = 10) {
    if (!textarea.getClientRects().length) return;
    const style = getComputedStyle(textarea);
    const lineHeight = Number.parseFloat(style.lineHeight) || 23;
    const verticalChrome = Number.parseFloat(style.paddingTop)
      + Number.parseFloat(style.paddingBottom)
      + Number.parseFloat(style.borderTopWidth)
      + Number.parseFloat(style.borderBottomWidth);
    const minimum = lineHeight * minimumRows + verticalChrome;
    const maximum = lineHeight * maximumRows + verticalChrome;
    const borders = Number.parseFloat(style.borderTopWidth) + Number.parseFloat(style.borderBottomWidth);
    const previousScroll = textarea.scrollTop;
    textarea.style.height = "auto";
    textarea.style.overflowY = "hidden";
    const required = textarea.scrollHeight + borders;
    textarea.style.height = `${Math.max(minimum, Math.min(required, maximum))}px`;
    textarea.style.overflowY = required > maximum ? "auto" : "hidden";
    if (required > maximum) {
      const caretAtEnd = textarea.selectionStart === textarea.value.length;
      textarea.scrollTop = caretAtEnd ? textarea.scrollHeight : previousScroll;
    }
  }

  function openSelectionEditor() {
    const targets = selectedBlocks.slice();
    const rows = targets.flatMap(targetRows);
    const anchor = rows[rows.length - 1];
    if (!anchor) {
      return;
    }
    clearSelection();
    openEditor(anchor, targets);
  }

  function suggestionText(targets) {
    return targets.map(function (target) { return target.code; }).join("\n...\n");
  }

  function openSuggestionEditor(row, requestedTargets) {
    const targets = requestedTargets || [rowTarget(row)];
    const rows = targets.flatMap(targetRows);
    const anchor = rows[rows.length - 1];
    if (!anchor) {
      return;
    }
    if (selectedBlocks.length) {
      clearSelection();
    }
    openEditor(anchor, targets, suggestionText(targets), true);
  }

  function saveEditor() {
    if (!activeEditor) {
      return;
    }
    const textarea = activeEditor.querySelector(".review-editor-input");
    const text = textarea.value;
    if (!text.trim()) {
      textarea.focus();
      return;
    }
    const targets = activeEditor._reviewTargets;
    const key = draftKey(targets);
    drafts.set(key, { ...targets[0], targets, text });
    if (activeEditor.querySelector(".review-editor").classList.contains(
      "is-code-suggestion"
    )) {
      codeSuggestionDrafts.add(key);
    } else {
      codeSuggestionDrafts.delete(key);
    }
    if (!submissionId) {
      submissionQueued = false;
    }
    clearStatus();
    removeEditor();
    renderDrafts();
    sendReview();
  }

  function removeDraft(key) {
    drafts.delete(key);
    codeSuggestionDrafts.delete(key);
    if (!drafts.size) {
      submissionId = null;
      submissionQueued = false;
    }
    clearStatus();
    renderDrafts();
    updateReviewControls();
    maybeReloadUpdatedReport();
  }

  function editDraft(key) {
    const draft = drafts.get(key);
    if (!draft) {
      return;
    }
    const target = draft.targets[0];
    const selector = target.side === "new"
      ? `tr[data-file="${cssEscape(target.file)}"][data-new-line="${target.line}"]`
      : `tr[data-file="${cssEscape(target.file)}"][data-old-line="${target.line}"]`;
    const row = document.querySelector(selector);
    if (row) {
      openEditor(row, draft.targets, undefined, codeSuggestionDrafts.has(key));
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
      const persisted = submissionId && Array.from(threads.values()).some(function (thread) {
        return thread.submission_id === submissionId
          && thread.delivery_status !== "queued"
          && draftKey(threadTargets(thread)) === draftKey(draft.targets);
      });
      if (persisted) {
        continue;
      }
      const sourceRows = draft.targets.flatMap(targetRows);
      const sourceRow = sourceRows[sourceRows.length - 1];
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
      location.textContent = `Pending · ${draft.targets.map(targetLabel).join(" · ")}`;
      const actions = document.createElement("span");
      const retry = makeButton("Retry", "review-link", "retry-draft");
      const edit = makeButton("Edit", "review-link", "edit");
      const remove = makeButton("Remove", "review-link review-link-danger", "remove");
      edit.dataset.reviewKey = key;
      remove.dataset.reviewKey = key;
      actions.append(retry, edit, remove);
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

  function threadTargets(thread) {
    return Array.isArray(thread.targets) && thread.targets.length ? thread.targets : [thread];
  }

  function candidateContext(rows, startIndex, length, side, anchorFormat) {
    return rangeContext(rows, startIndex, length, side, anchorFormat);
  }

  function locateTarget(target) {
    const lineAttribute = target.side === "new" ? "data-new-line" : "data-old-line";
    const exact = document.querySelector(
      `tr[data-file="${cssEscape(target.file)}"][${lineAttribute}="${target.line}"]`
    );
    const anchorFormat = target.anchor_format || "diff-v1";
    const codeFor = function (row) {
      return rowCode(row, anchorFormat);
    };
    const consecutive = function (candidateRows) {
      return candidateRows.every(function (row, offset) {
        return lineNumber(row, target.side) === lineNumber(candidateRows[0], target.side) + offset;
      });
    };
    const lineCount = String(target.code || "").split("\n").length;
    const rows = rowsForSide(target.file, target.side);
    const exactIndex = rows.indexOf(exact);
    const exactRows = exactIndex < 0 ? [] : rows.slice(exactIndex, exactIndex + lineCount);
    if (
      exactRows.length === lineCount
      && consecutive(exactRows)
      && exactRows.map(codeFor).join("\n") === target.code
    ) {
      return { rows: exactRows, state: "current" };
    }
    const candidates = [];
    for (let index = 0; index + lineCount <= rows.length; index += 1) {
      const candidateRows = rows.slice(index, index + lineCount);
      if (consecutive(candidateRows) && candidateRows.map(codeFor).join("\n") === target.code) {
        candidates.push({ rows: candidateRows, index });
      }
    }
    let best = null;
    let bestScore = 0;
    let tied = false;
    for (const candidate of candidates) {
      const context = candidateContext(
        rows, candidate.index, lineCount, target.side, anchorFormat
      );
      const score = contextScore(target.context_before || [], context.before, true)
        + contextScore(target.context_after || [], context.after, false);
      if (score > bestScore) {
        best = candidate;
        bestScore = score;
        tied = false;
      } else if (score === bestScore && score > 0) {
        tied = true;
      }
    }
    const expectedContext = (target.context_before || []).length
      + (target.context_after || []).length;
    const requiredScore = Math.min(2, expectedContext);
    return best && !tied && requiredScore > 0 && bestScore >= requiredScore
      ? { rows: best.rows, state: "relocated" }
      : { rows: [], state: "outdated" };
  }

  function locateThread(thread) {
    const positions = threadTargets(thread).map(locateTarget);
    const located = positions.filter(function (position) { return position.rows.length; });
    if (!located.length) {
      return { row: null, rows: [], state: "outdated" };
    }
    const rows = located.flatMap(function (position) { return position.rows; });
    rows.sort(function (left, right) {
      return left === right ? 0
        : left.compareDocumentPosition(right) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1;
    });
    const partial = located.length !== positions.length;
    const relocated = located.some(function (position) { return position.state === "relocated"; });
    return {
      row: rows[rows.length - 1],
      rows,
      state: partial ? "partial" : relocated ? "relocated" : "current",
    };
  }

  function threadPositionLabel(positionState) {
    return positionState === "outdated"
      ? "Outdated"
      : positionState === "partial" ? "Partially outdated"
        : positionState === "relocated" ? "Moved" : "Current";
  }

  function threadLocationLabel(thread) {
    return threadTargets(thread).map(targetLabel).join(" · ");
  }

  function processingThreadMessage(thread) {
    const messages = thread.messages || [];
    const latest = messages.length ? messages[messages.length - 1] : null;
    if ("processing_message_id" in thread) {
      return messages.find(message => message.id === thread.processing_message_id) || null;
    }
    return latest && latest.author === "user"
      && latest.delivery_status !== "queued" && thread.delivery_status !== "queued"
      ? latest : null;
  }

  function approvalMatchesProcessingThread(approval, thread) {
    if (!approval.thread_id || thread.status !== "open") {
      return false;
    }
    const message = processingThreadMessage(thread);
    if (!message) {
      return false;
    }
    const delivery = message.delivery_status ? message : thread;
    return delivery.delivery_status === "delivered"
      && delivery.destination === `codex:${approval.thread_id}`;
  }

  function reportShowsApproval(approval) {
    return Array.from(threads.values()).some(
      thread => approvalMatchesProcessingThread(approval, thread)
    );
  }

  function threadProgress(thread) {
    const messages = thread.messages || [];
    const latest = messages.length ? messages[messages.length - 1] : null;
    const processing = processingThreadMessage(thread);
    if (!processing && (thread.delivery_status === "queued" || messages.some(
      message => message.author === "user" && message.delivery_status === "queued"
    ))) {
      return {state: "queued", label: "Waiting for agent", busy: true};
    }
    if (processing) {
      const destination = processing.destination || thread.destination || "";
      if (Array.from(approvals.values()).some(approval => approvalMatchesProcessingThread(approval, thread))) {
        return {state: "queued", label: "Waiting for approval", busy: false};
      }
      const activeMessageId = activeUserMessageByDestination.get(destination);
      const live = destination && activeMessageId === processing.id
        ? agentProgress.get(destination)
        : null;
      if (live) {
        const tool = live.tool_name || "tool";
        if (live.status_event === "tool_started") {
          return {state: "processing", label: `Running ${tool}`, busy: true};
        }
        if (live.status_event === "tool_finished") {
          return {state: "processing", label: `Finished ${tool}`, busy: true};
        }
        if (live.status_event === "compact_checkpoint") {
          return {state: "processing", label: "Compacting context", busy: true};
        }
        if (live.status_event === "stop_blocked") {
          return {state: "processing", label: "Checking task state", busy: true};
        }
      }
      if ((processing.delivery_status || thread.delivery_status) === "unknown") {
        return {state: "queued", label: "Delivery unconfirmed", busy: false};
      }
      return {state: "processing", label: "Agent is processing", busy: true};
    }
    if (latest && latest.author === "assistant") {
      return {state: "answered", label: "Answered", busy: false};
    }
    const delivery = latest?.delivery_status || thread.delivery_status;
    if (delivery === "timed_out") {
      return {state: "open", label: "Agent response timed out", busy: false};
    }
    if (delivery === "cancelled") {
      return {state: "open", label: "Delivery cancelled", busy: false};
    }
    if (delivery === "interrupted") {
      return {state: "open", label: "Agent session ended", busy: false};
    }
    return {state: "open", label: "Open", busy: false};
  }

  function threadOverviewStatus(thread, positionState) {
    const progress = threadProgress(thread);
    const lifecycle = thread.status === "resolved" ? "Resolved" : "Open";
    return `${lifecycle} · ${progress.label} · ${threadPositionLabel(positionState)}`;
  }

  function populateThreadOverviewStatus(status, thread, positionState) {
    const progress = threadProgress(thread);
    const chips = [
      [thread.status === "resolved" ? "Resolved" : "Open", `is-${thread.status}`],
      [progress.label, `is-${progress.state}`],
      [threadPositionLabel(positionState), `is-${positionState}`],
    ];
    status.replaceChildren();
    status.setAttribute("aria-label", threadOverviewStatus(thread, positionState));
    for (const [label, className] of chips) {
      const chip = document.createElement("span");
      chip.className = `review-thread-overview-chip ${className}`;
      chip.textContent = label;
      status.append(chip);
    }
  }

  function populateThreadState(state, thread) {
    const progress = threadProgress(thread);
    state.classList.remove("is-queued", "is-processing", "is-answered", "is-open");
    state.classList.add(`is-${progress.state}`);
    state.replaceChildren();
    if (progress.busy) {
      const spinner = document.createElement("span");
      spinner.className = "review-thread-spinner";
      spinner.setAttribute("aria-hidden", "true");
      state.append(spinner);
    }
    const stateText = document.createElement("span");
    stateText.textContent = thread.status === "resolved"
      ? `Resolved · ${progress.label}`
      : progress.label;
    state.append(stateText);
  }

  function refreshThreadProgress(destination) {
    for (const thread of threads.values()) {
      const processing = processingThreadMessage(thread);
      const threadDestination = processing
        ? processing.destination || thread.destination || ""
        : "";
      if (threadDestination !== destination) {
        continue;
      }
      const card = document.querySelector(
        `.review-thread-card[data-review-thread-id="${cssEscape(thread.id)}"]`
      );
      const state = card && card.querySelector(".review-thread-state");
      if (state) {
        populateThreadState(state, thread);
      }
      const overview = document.querySelector(
        `.review-thread-overview-item[data-review-thread-id="${cssEscape(thread.id)}"]`
      );
      const overviewStatus = overview && overview.querySelector(
        ".review-thread-overview-status"
      );
      if (overviewStatus) {
        const position = locateThread(thread);
        populateThreadOverviewStatus(overviewStatus, thread, position.state);
      }
    }
  }

  function synchronizeActiveUserMessages(nextThreads) {
    const nextActive = new Map();
    for (const thread of nextThreads) {
      const processing = processingThreadMessage(thread);
      if (!processing) {
        continue;
      }
      const destination = processing.destination || thread.destination || "";
      if (!destination) {
        continue;
      }
      const previous = nextActive.get(destination);
      if (!previous || String(previous.created_at || "") <= String(processing.created_at || "")) {
        nextActive.set(destination, processing);
      }
    }
    for (const [destination, message] of nextActive) {
      const previousId = activeUserMessageByDestination.get(destination);
      if (previousId && previousId !== message.id) {
        agentProgress.delete(destination);
      }
      activeUserMessageByDestination.set(destination, message.id);
    }
    for (const destination of Array.from(activeUserMessageByDestination.keys())) {
      if (!nextActive.has(destination)) {
        activeUserMessageByDestination.delete(destination);
        agentProgress.delete(destination);
      }
    }
  }

  function compareThreadOverviewEntries(left, right) {
    const leftAnchored = Boolean(left.position.row);
    const rightAnchored = Boolean(right.position.row);
    if (leftAnchored !== rightAnchored) {
      return leftAnchored ? -1 : 1;
    }
    const leftRow = left.position.rows[0];
    const rightRow = right.position.rows[0];
    if (leftAnchored && rightAnchored && leftRow !== rightRow) {
      return leftRow.compareDocumentPosition(rightRow)
        & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1;
    }
    return threadLocationLabel(left.thread).localeCompare(
      threadLocationLabel(right.thread), undefined, {numeric: true}
    );
  }

  function threadCard(thread, positionState) {
    const card = document.createElement("div");
    card.className = `review-thread-card is-${thread.status} is-${positionState}`;
    card.dataset.reviewThreadId = thread.id;
    card.dataset.reviewFile = thread.file;
    card.id = `review-thread-${thread.id}`;
    card.tabIndex = -1;
    const head = document.createElement("button");
    head.type = "button";
    head.className = "review-thread-head";
    const location = document.createElement("strong");
    location.textContent = `${threadPositionLabel(positionState)} · ${threadLocationLabel(thread)}`;
    const state = document.createElement("span");
    state.className = "review-thread-state";
    state.setAttribute("role", "status");
    state.setAttribute("aria-live", "polite");
    populateThreadState(state, thread);
    head.append(location);
    const messages = document.createElement("div");
    messages.className = "review-thread-messages";
    messages.id = `${card.id}-messages`;
    head.setAttribute("aria-controls", messages.id);
    const savedExpansion = threadExpansion.get(thread.id);
    let expanded = savedExpansion?.status === thread.status
      ? savedExpansion.expanded
      : thread.status !== "resolved";
    function showMessages() {
      head.setAttribute("aria-expanded", String(expanded));
      card.classList.toggle("is-collapsed", !expanded);
      const replyInput = card.querySelector(".review-thread-reply-input");
      if (expanded && replyInput) resizeEditorInput(replyInput, 3);
    }
    head.addEventListener("click", function () {
      expanded = !expanded;
      threadExpansion.set(thread.id, {status: thread.status, expanded});
      showMessages();
    });
    showMessages();
    for (const message of thread.messages || []) {
      const item = document.createElement("div");
      item.className = `review-thread-message is-${message.author}`;
      const author = document.createElement("strong");
      const deliveryStatus = message.delivery_status || (
        message === thread.messages[0] && message.author === "user" ? thread.delivery_status : ""
      );
      const delivery = message.author === "user" ? ({
        queued: " · queued",
        timed_out: " · timed out",
        cancelled: " · cancelled",
        interrupted: " · interrupted",
        unknown: " · delivery unconfirmed",
      }[deliveryStatus] || "") : "";
      author.textContent = `${message.author === "assistant" ? "AI" : "You"}${delivery}`;
      const body = document.createElement("div");
      if (typeof message.body_html === "string") {
        body.className = "review-thread-markdown";
        body.innerHTML = message.body_html;
      } else {
        body.textContent = message.body;
      }
      item.append(author, body);
      item._reviewMessage = message;
      if (thread.status === "open" && message.author === "user"
          && (message.delivery_status === "queued"
            || ["timed_out", "cancelled", "interrupted"].includes(deliveryStatus))) {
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
    actions.append(state);
    if (thread.status !== "resolved") {
      actions.append(reply);
    }
    actions.append(stateButton, remove);
    card.append(head, messages, actions);
    if (thread.status !== "resolved" && threadReplyDrafts.has(thread.id)) {
      appendThreadReplyEditor(card, thread.id);
    }
    return card;
  }

  function renderThreadOverview(entries) {
    const host = document.querySelector("[data-review-thread-overview-host]");
    const panel = document.createElement("section");
    panel.className = "review-thread-overview";
    const head = document.createElement("div");
    head.className = "review-thread-overview-head";
    const heading = document.createElement("h2");
    heading.textContent = host ? "Threads" : "Review comments";
    const count = document.createElement("span");
    count.textContent = `${entries.length} ${entries.length === 1 ? "thread" : "threads"}`;
    head.append(heading, count);
    const list = document.createElement("div");
    list.className = "review-thread-overview-list";
    if (!entries.length) {
      const empty = document.createElement("p");
      empty.className = "review-thread-overview-empty";
      empty.textContent = "No review comments yet.";
      list.append(empty);
    }
    for (const entry of entries) {
      const button = makeButton("", "review-thread-overview-item", "jump-thread");
      button.dataset.reviewThreadId = entry.thread.id;
      button.classList.toggle("is-resolved", entry.thread.status === "resolved");
      const location = document.createElement("strong");
      location.textContent = threadLocationLabel(entry.thread);
      const status = document.createElement("span");
      status.className = "review-thread-overview-status";
      populateThreadOverviewStatus(status, entry.thread, entry.position.state);
      const messages = entry.thread.messages || [];
      const latest = document.createElement("span");
      latest.className = "review-thread-overview-preview";
      latest.textContent = messages.length ? messages[messages.length - 1].body : "No messages";
      button.append(location, status, latest);
      list.append(button);
    }
    panel.append(head, list);
    if (host) {
      host.replaceChildren(panel);
      return;
    }
    const summary = document.getElementById("summary-section");
    const firstFile = document.querySelector(".file");
    if (summary) {
      summary.after(panel);
    } else if (firstFile) {
      firstFile.before(panel);
    } else {
      const main = document.querySelector("main") || document.body;
      const outdated = main.querySelector(":scope > .review-outdated-panel");
      main.insertBefore(panel, outdated || null);
    }
  }

  function removeRenderedThreads() {
    for (const row of document.querySelectorAll(".review-thread-row")) {
      row.remove();
    }
    const outdated = document.querySelector(".review-outdated-panel");
    if (outdated) {
      outdated.remove();
    }
    const overview = document.querySelector(".review-thread-overview");
    if (overview) {
      overview.remove();
    }
    for (const cell of document.querySelectorAll(".has-review-thread-target")) {
      cell.classList.remove("has-review-thread-target");
    }
  }

  function renderThreads() {
    const focusedReply = document.activeElement
      && document.activeElement.classList.contains("review-thread-reply-input")
      ? document.activeElement.closest(".review-thread-card").dataset.reviewThreadId
      : null;
    removeRenderedThreads();
    const outdated = [];
    const overviewEntries = [];
    for (const thread of threads.values()) {
      const position = locateThread(thread);
      overviewEntries.push({ thread, position });
      if (!position.row) {
        outdated.push(thread);
        continue;
      }
      for (const targetRow of position.rows) {
        targetRow.querySelector(".code").classList.add("has-review-thread-target");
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
      (document.querySelector("main") || document.body).append(panel);
    }
    for (const input of document.querySelectorAll(".review-thread-reply-input")) {
      resizeEditorInput(input, 3);
    }
    overviewEntries.sort(compareThreadOverviewEntries);
    renderThreadOverview(overviewEntries);
    renderDrafts();
    if (approvals.size || approvalDialog) {
      renderApprovals(false);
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
        message_format: "html",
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
      synchronizeActiveUserMessages(result.threads || []);
      for (const thread of result.threads || []) {
        if (threadExpansion.get(thread.id)?.status !== thread.status) {
          threadExpansion.delete(thread.id);
        }
      }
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
      updateReviewControls();
      maybeReloadUpdatedReport();
    }
  }

  function approvalMethodLabel(method) {
    if (method === "item/commandExecution/requestApproval") {
      return "Command permission";
    }
    if (method === "item/fileChange/requestApproval") {
      return "File change permission";
    }
    if (method === "item/permissions/requestApproval") {
      return "Additional permissions";
    }
    return "Agent permission";
  }

  function approvalSummary(approval) {
    const params = approval && approval.params ? approval.params : {};
    if (approval.method === "item/commandExecution/requestApproval") {
      return String(params.command || "Command details unavailable");
    }
    if (approval.method === "item/fileChange/requestApproval") {
      return String(params.reason || params.grantRoot || "The agent wants to modify files.");
    }
    if (approval.method === "item/permissions/requestApproval") {
      return String(params.reason || "The agent requests broader runtime permissions.");
    }
    return "The agent is waiting for your decision.";
  }

  function approvalChoices(approval) {
    const params = approval && approval.params ? approval.params : {};
    if (approval.method === "item/commandExecution/requestApproval") {
      const advertised = Array.isArray(params.availableDecisions)
        ? params.availableDecisions.filter((choice) => typeof choice === "string")
        : ["accept", "acceptForSession", "decline", "cancel"];
      return advertised.filter((choice) => [
        "accept", "acceptForSession", "decline", "cancel"
      ].includes(choice));
    }
    if (approval.method === "item/fileChange/requestApproval") {
      const choices = ["accept"];
      if (params.grantRoot) {
        choices.push("acceptForSession");
      }
      choices.push("decline", "cancel");
      return choices;
    }
    if (approval.method === "item/permissions/requestApproval") {
      return ["accept", "acceptForSession", "decline"];
    }
    return [];
  }

  function approvalChoiceLabel(choice) {
    return ({
      accept: "Allow once",
      acceptForSession: "Allow for session",
      decline: "Deny",
      cancel: "Deny and stop turn",
    })[choice] || choice;
  }

  async function submitApprovalDecision(approval, action) {
    const server = feedbackServer();
    if (!server || approvalDecisionInFlight || !reportShowsApproval(approval)) {
      return;
    }
    approvalDecisionInFlight = true;
    renderApprovals();
    try {
      const response = await fetch(
        `http://127.0.0.1:${server.port}/api/v1/approval/decision`,
        {
          method: "POST",
          mode: "cors",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            report: window.location.href,
            report_token: tokenMeta.content,
            approval_token: approval.token,
            action,
          }),
        }
      );
      const result = await response.json();
      if (!response.ok) {
        throw new Error(result.error || `HTTP ${response.status}`);
      }
      approvals.delete(approval.token);
      closeApprovalDialog();
    } catch (error) {
      setStatus(`Could not send permission decision: ${error.message || error}`, true);
    } finally {
      approvalDecisionInFlight = false;
      renderApprovals();
    }
  }

  function approvalActions(approval) {
    const actions = document.createElement("div");
    actions.className = "approval-actions";
    for (const choice of approvalChoices(approval)) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = choice === "accept"
        ? "approval-action approval-action-primary"
        : "approval-action";
      button.textContent = approvalChoiceLabel(choice);
      button.disabled = approvalDecisionInFlight;
      button.addEventListener("click", function () {
        submitApprovalDecision(approval, choice);
      });
      actions.append(button);
    }
    return actions;
  }

  function approvalDetails(approval, compact) {
    const isCommand = approval.method === "item/commandExecution/requestApproval";
    const container = document.createElement("div");
    container.className = compact ? "approval-card" : "approval-dialog-content";
    const title = document.createElement(compact ? "strong" : "h2");
    title.textContent = approvalMethodLabel(approval.method);
    if (!compact) {
      title.id = "approval-dialog-title";
    }
    const body = document.createElement("div");
    body.className = "approval-body";
    const summary = document.createElement(isCommand ? "pre" : "p");
    summary.className = isCommand ? "approval-summary approval-code" : "approval-summary";
    summary.textContent = approvalSummary(approval);
    if (isCommand && !compact) {
      const label = document.createElement("div");
      label.className = "approval-field-label";
      label.textContent = "Command";
      body.append(label);
    }
    body.append(summary);
    if (!compact) {
      const params = approval.params || {};
      const context = document.createElement("dl");
      context.className = "approval-context";
      for (const [label, value, monospace] of [
        ["Reason", !isCommand && summary.textContent === params.reason ? null : params.reason, false],
        ["Working directory", params.cwd, true],
        ["Requested permissions", params.permissions, true],
        ["Additional permissions", params.additionalPermissions, true],
      ]) {
        if (value === undefined || value === null || value === "") {
          continue;
        }
        const field = document.createElement("div");
        const term = document.createElement("dt");
        term.className = "approval-field-label";
        term.textContent = label;
        const detail = document.createElement("dd");
        if (monospace) {
          detail.className = "approval-value-code";
        }
        detail.textContent = typeof value === "string"
          ? value
          : JSON.stringify(value, null, 2);
        field.append(term, detail);
        context.append(field);
      }
      if (context.childElementCount) {
        body.append(context);
      }
    }
    container.append(title, body, approvalActions(approval));
    return container;
  }

  function closeApprovalDialog() {
    if (!approvalDialog) {
      return;
    }
    approvalDialog.close();
    approvalDialog.remove();
    approvalDialog = null;
  }

  function showApprovalDialog(approval) {
    if (!reportShowsApproval(approval)) {
      return;
    }
    closeApprovalDialog();
    const dialog = document.createElement("dialog");
    dialog.className = "approval-dialog";
    dialog.setAttribute("aria-labelledby", "approval-dialog-title");
    dialog.dataset.approvalToken = approval.token;
    const close = document.createElement("button");
    close.type = "button";
    close.className = "approval-dialog-close";
    close.setAttribute("aria-label", "Close permission dialog");
    close.textContent = "×";
    close.addEventListener("click", closeApprovalDialog);
    dialog.append(close, approvalDetails(approval, false));
    dialog.addEventListener("cancel", function (event) {
      event.preventDefault();
      closeApprovalDialog();
    });
    document.body.append(dialog);
    approvalDialog = dialog;
    dialog.showModal();
  }

  function renderApprovals(refreshProgress = true) {
    document.querySelectorAll(".approval-request-panel").forEach((node) => node.remove());
    if (refreshProgress) {
      for (const destination of activeUserMessageByDestination.keys()) {
        refreshThreadProgress(destination);
      }
    }
    const visibleApprovals = Array.from(approvals.values()).filter(reportShowsApproval);
    if (visibleApprovals.some(approval => !announcedApprovalTokens.has(approval.token))) {
      approvalAnnouncement.textContent = "Permission request available.";
    } else if (!visibleApprovals.length) {
      approvalAnnouncement.textContent = "";
    }
    announcedApprovalTokens = new Set(visibleApprovals.map(approval => approval.token));
    if (approvalDialog && !visibleApprovals.some(approval => approval.token === approvalDialog.dataset.approvalToken)) {
      closeApprovalDialog();
    }
    if (!visibleApprovals.length) {
      return;
    }
    const panel = document.createElement("aside");
    panel.className = "approval-request-panel";
    for (const approval of visibleApprovals) {
      const card = approvalDetails(approval, true);
      const details = document.createElement("button");
      details.type = "button";
      details.className = "approval-details-button";
      details.textContent = "Review details";
      details.addEventListener("click", function () {
        showApprovalDialog(approval);
      });
      card.insertBefore(details, card.querySelector(".approval-actions"));
      panel.append(card);
    }
    document.body.append(panel);
  }

  async function loadApprovals() {
    const server = feedbackServer();
    if (!server || !server.data.capabilities.includes("approval_requests")) {
      return;
    }
    if (approvalLoadInFlight) {
      approvalReloadRequested = true;
      return;
    }
    approvalLoadInFlight = true;
    try {
      const query = new URLSearchParams({
        report: window.location.href,
        report_token: tokenMeta.content,
      });
      const response = await fetch(
        `http://127.0.0.1:${server.port}/api/v1/approvals?${query.toString()}`,
        { mode: "cors" }
      );
      const result = await response.json();
      if (!response.ok) {
        throw new Error(result.error || `HTTP ${response.status}`);
      }
      approvals.clear();
      for (const approval of result.approvals || []) {
        if (approval && approval.token) {
          approvals.set(approval.token, approval);
        }
      }
      renderApprovals();
    } catch (error) {
      setStatus(`Could not load permission requests: ${error.message || error}`, true);
    } finally {
      approvalLoadInFlight = false;
      if (approvalReloadRequested) {
        approvalReloadRequested = false;
        loadApprovals();
      }
    }
  }

  function disconnectThreadEvents() {
    if (reviewEventSource) {
      reviewEventSource.close();
    }
    reviewEventSource = null;
    reviewEventSourcePort = null;
    const destinations = Array.from(agentProgress.keys());
    agentProgress.clear();
    for (const destination of destinations) {
      refreshThreadProgress(destination);
    }
  }

  function connectThreadEvents() {
    if (document.hidden || reportReloadPending) {
      disconnectThreadEvents();
      return;
    }
    const server = feedbackServer();
    if (!server) {
      return;
    }
    if (
      !server.data.capabilities.includes("review_feedback_events")
      || typeof window.EventSource !== "function"
    ) {
      disconnectThreadEvents();
      return;
    }
    if (
      reviewEventSource
      && reviewEventSourcePort === server.port
      && reviewEventSource.readyState !== window.EventSource.CLOSED
    ) {
      return;
    }
    disconnectThreadEvents();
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
      loadApprovals();
    });
    reviewEventSource.addEventListener("review-threads", function () {
      loadThreads(true);
    });
    reviewEventSource.addEventListener("agent-progress", function (event) {
      let payload = null;
      try {
        payload = JSON.parse(event.data || "{}");
      } catch (_error) {
        return;
      }
      if (!payload || !payload.agent_type || !payload.session_id) {
        if (payload && payload.approval && payload.approval.token) {
          if (payload.status_event === "approval-requested") {
            approvals.set(payload.approval.token, payload.approval);
            renderApprovals();
          } else if (
            payload.status_event === "approval-resolved"
            || payload.status_event === "approval-unavailable"
          ) {
            approvals.delete(payload.approval.token);
            if (
              approvalDialog
              && approvalDialog.dataset.approvalToken === payload.approval.token
            ) {
              closeApprovalDialog();
            }
            renderApprovals();
          }
        }
        return;
      }
      const destination = `${payload.agent_type}:${payload.session_id}`;
      agentProgress.set(destination, payload);
      refreshThreadProgress(destination);
      if (payload.status_event === "tool_finished") {
        window.setTimeout(function () {
          if (agentProgress.get(destination) !== payload) {
            return;
          }
          agentProgress.delete(destination);
          refreshThreadProgress(destination);
        }, 4000);
      }
    });
    reviewEventSource.addEventListener("report-content", function () {
      disconnectThreadEvents();
      reloadUpdatedReport();
    });
  }

  function reportContentSwapServer() {
    const server = feedbackServer();
    return server && server.data.capabilities.includes("review_report_content")
      ? server
      : null;
  }

  function fullReloadUpdatedReport() {
    const reloadEvent = new CustomEvent("agent-workspace-report-reload", {
      cancelable: true,
    });
    if (document.dispatchEvent(reloadEvent)) {
      window.location.reload();
    }
  }

  function reviewNavNodeKey(node) {
    if (node.classList.contains("review-nav-file")) {
      const link = node.querySelector(':scope > .review-nav-row a[href^="#"]');
      return link ? `file:${link.getAttribute("href") || ""}` : "";
    }
    const labels = [];
    let current = node;
    while (current && current.classList.contains("review-nav-dir")) {
      const label = current.querySelector(":scope > .review-nav-row .review-nav-label");
      if (!label) {
        return "";
      }
      labels.unshift(label.textContent || "");
      current = current.parentElement
        ? current.parentElement.closest(".review-nav-dir")
        : null;
    }
    return `dir:${labels.join("/")}`;
  }

  function captureReportViewState() {
    const nav = document.getElementById("review-comments");
    const active = document.activeElement;
    let focus = null;
    if (nav && active && nav.contains(active)) {
      const link = active.closest("a[href]");
      focus = link
        ? {kind: "nav-link", href: link.getAttribute("href") || ""}
        : active.classList.contains("review-nav-resizer")
          ? {kind: "nav-resizer"}
          : null;
    } else if (active && typeof active.closest === "function") {
      const action = active.closest("[data-review-action]");
      const gutter = active.closest('.num[tabindex="0"]');
      const row = (action || gutter)?.closest("tr[data-file]");
      const target = row ? rowTarget(row) : null;
      if (target) {
        focus = {
          kind: "line-action",
          action: action?.dataset.reviewAction || "",
          file: target.file,
          line: target.line,
          side: target.side,
        };
      }
    }
    return {
      focus: focus,
      navOpenKeys: nav
        ? Array.from(nav.querySelectorAll(".review-nav-node.is-open"))
            .map(reviewNavNodeKey)
            .filter(Boolean)
        : [],
      navScrollTop: nav ? nav.scrollTop : 0,
    };
  }

  function restoreReportViewState(state, restoreFocus) {
    const nav = document.getElementById("review-comments");
    if (nav) {
      const openKeys = new Set(state.navOpenKeys);
      for (const node of nav.querySelectorAll(".review-nav-node")) {
        node.classList.toggle("is-open", openKeys.has(reviewNavNodeKey(node)));
      }
      nav.scrollTop = state.navScrollTop;
    }
    if (!restoreFocus || !state.focus) {
      return;
    }
    let control = null;
    if (state.focus.kind === "nav-link" && nav) {
      control = Array.from(nav.querySelectorAll("a[href]")).find(function (link) {
        return (link.getAttribute("href") || "") === state.focus.href;
      }) || null;
    } else if (state.focus.kind === "nav-resizer" && nav) {
      control = nav.querySelector(".review-nav-resizer");
    } else if (state.focus.kind === "line-action") {
      const selector = state.focus.side === "new"
        ? `[data-new-line="${state.focus.line}"]`
        : `[data-old-line="${state.focus.line}"]:not([data-new-line])`;
      const row = document.querySelector(`tr[data-file="${cssEscape(state.focus.file)}"]${selector}`);
      const actions = showLineActions(row);
      control = state.focus.action && actions
        ? actions.querySelector(`[data-review-action="${cssEscape(state.focus.action)}"]`)
        : row?.cells[0];
    }
    if (control) {
      control.focus({preventScroll: true});
    }
  }

  function replaceReportSections(nextDocument, currentFiles) {
    const selectors = ["header", ".note-section", "#diff-stats", "#summary-section", "#report-diagrams", "#report-logs"];
    const selector = selectors.map(value => `main > ${value}`).join(", ");
    const openInventory = new Set(Array.from(document.querySelectorAll("details.asset-inventory[open]"), node => node.id));
    const before = document.querySelector("main > .story-sentinel, main > #story, main > #review-comments") || currentFiles;
    for (const node of document.querySelectorAll(selector)) node.remove();
    for (const node of nextDocument.querySelectorAll(selector)) {
      const imported = document.importNode(node, true);
      if (imported.matches("details.asset-inventory")) imported.open = openInventory.has(imported.id);
      before.before(imported);
    }
    for (const id of ["story", "review-comments"]) {
      const current = document.getElementById(id);
      const next = nextDocument.getElementById(id);
      if (current && next) current.replaceWith(document.importNode(next, true));
      else if (current) current.remove();
      else if (next) {
        const anchor = id === "story" ? document.getElementById("review-comments") || currentFiles : currentFiles;
        anchor.before(document.importNode(next, true));
      }
    }
    document.title = nextDocument.title;
  }

  function assetEditorOpen() {
    return document.body.classList.contains("has-drawio-editor-open")
      || document.body.classList.contains("has-plantuml-editor-open");
  }

  async function swapUpdatedReportContent(server) {
    const initialFocus = captureReportViewState().focus;
    let userInteractedDuringFetch = false;
    let restoredViewState = null;
    const interactionController = new AbortController();
    const markInteraction = function () {
      userInteractedDuringFetch = true;
    };
    document.addEventListener("pointerdown", markInteraction, {
      capture: true,
      signal: interactionController.signal,
    });
    document.addEventListener("focusin", markInteraction, {
      capture: true,
      signal: interactionController.signal,
    });
    window.addEventListener("wheel", markInteraction, {
      passive: true,
      signal: interactionController.signal,
    });
    reportContentSwapInFlight = true;
    updateReviewControls();
    try {
      const query = new URLSearchParams({
        report: window.location.href,
        report_token: tokenMeta.content,
      });
      const response = await fetch(
        `http://127.0.0.1:${server.port}/api/v1/review-report-content?${query.toString()}`,
        {mode: "cors", cache: "no-store"}
      );
      if (!response.ok) {
        throw new Error(`HTTP ${response.status}`);
      }
      const nextDocument = new DOMParser().parseFromString(await response.text(), "text/html");
      const nextToken = nextDocument.querySelector(
        "meta[name='agent-workspace-review-feedback-token']"
      );
      const nextVersion = nextDocument.querySelector(
        "meta[name='agent-workspace-review-feedback-version']"
      );
      const currentFiles = document.querySelector(".diff-files");
      const nextFiles = nextDocument.querySelector(".diff-files");
      const currentStore = document.querySelector(".diagram-store");
      const nextStore = nextDocument.querySelector(".diagram-store");
      if (
        !nextToken
        || nextToken.content !== tokenMeta.content
        || !nextVersion
        || !currentFiles
        || !nextFiles
        || (nextFiles.querySelector("tr[data-file]")
          && !nextFiles.querySelector("tr[data-file] > .num[data-review-gutter]"))
        || Boolean(currentStore) !== Boolean(nextStore)
        || Boolean(document.getElementById("review-comments")) !== Boolean(nextDocument.getElementById("review-comments"))
      ) {
        throw new Error("updated report has an incompatible structure");
      }
      if (assetEditorOpen()) {
        reportReloadPending = true;
        return;
      }
      interactionController.abort();
      const viewState = captureReportViewState();
      if (!userInteractedDuringFetch && !viewState.focus) {
        viewState.focus = initialFocus;
      }
      replaceReportSections(nextDocument, currentFiles);
      if (currentStore && nextStore) {
        currentStore.replaceWith(document.importNode(nextStore, true));
      }
      const importedFiles = document.importNode(nextFiles, true);
      setLineGuttersFocusable(importedFiles, Boolean(feedbackServer()));
      currentFiles.replaceWith(importedFiles);
      if (versionMeta) {
        versionMeta.content = nextVersion.content;
      }
      lineActions?.remove();
      renderThreads();
      renderSelection();
      reportReloadPending = false;
      document.dispatchEvent(new CustomEvent("agent-workspace-report-content-replaced"));
      restoredViewState = viewState;
      connectThreadEvents();
    } catch (error) {
      setStatus(`Live report update failed: ${error.message || error}. Reloading...`, true);
      fullReloadUpdatedReport();
    } finally {
      interactionController.abort();
      reportContentSwapInFlight = false;
      updateReviewControls();
      if (restoredViewState) {
        restoreReportViewState(restoredViewState, true);
      }
      if (reportReloadPending) {
        maybeReloadUpdatedReport();
      }
    }
  }

  function reloadUpdatedReport() {
    if (
      drafts.size
      || activeEditor
      || selectedBlocks.length
      || pendingRangeStart
      || dragRange
      || threadReplyDrafts.size
      || sendInFlight
      || threadMutationInFlight
      || reportContentSwapInFlight
      || assetEditorOpen()
    ) {
      reportReloadPending = true;
      setStatus("Report updated. It will refresh after pending edits are finished.", false);
      return;
    }
    reportReloadPending = false;
    const server = reportContentSwapServer();
    if (server) {
      swapUpdatedReportContent(server);
    } else {
      fullReloadUpdatedReport();
    }
  }

  document.addEventListener("agent-workspace-report-editor-closed", () => maybeReloadUpdatedReport());

  function maybeReloadUpdatedReport() {
    if (reportReloadPending) {
      reloadUpdatedReport();
    }
  }

  async function updateThread(threadId, action, messageId) {
    const server = feedbackServer();
    if (!server || threadMutationInFlight || reportContentSwapInFlight) {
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
            message_id: messageId,
            report: window.location.href,
            report_token: tokenMeta.content,
          }),
        }
      );
      const result = await response.json();
      if (!response.ok) {
        throw new Error(result.error || `HTTP ${response.status}`);
      }
      if (action === "retry") {
        setStatus(result.queued ? "Review request queued" : "Review request is already being handled");
        threadReloadRequested = true;
      } else if (action === "delete") {
        threads.delete(threadId);
      } else {
        const thread = threads.get(threadId);
        if (thread) {
          thread.status = result.thread.status;
        }
      }
      if (action === "resolve" || action === "delete") {
        threadReplyDrafts.delete(threadId);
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
    resizeEditorInput(textarea, 3);
  }

  function openThreadReply(button) {
    const card = button.closest(".review-thread-card");
    if (!card) {
      return;
    }
    if (card.classList.contains("is-collapsed")) {
      card.querySelector(".review-thread-head").click();
    }
    const threadId = button.dataset.reviewThreadId;
    if (!threadReplyDrafts.has(threadId)) {
      threadReplyDrafts.set(threadId, {id: newSubmissionId(), body: ""});
    }
    if (!card.querySelector(".review-thread-reply")) {
      appendThreadReplyEditor(card, threadId);
    }
    card.querySelector(".review-thread-reply-input").focus();
  }

  async function sendThreadReply(threadId, messageId, body) {
    const server = feedbackServer();
    if (!server || threadMutationInFlight || reportContentSwapInFlight || !body.trim()) {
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
        {
          delivered: "Thread reply sent",
          queued: "Agent is not safely idle. Reply queued; use Retry later.",
          cancelled: "Reply delivery cancelled. Reopen the thread to retry.",
          timed_out: "Agent response timed out. Use Retry to send again.",
          interrupted: "Agent session ended. Use Retry to send again.",
          unknown: "Delivery unconfirmed. Waiting for the agent to respond.",
        }[result.status] || "Thread reply saved",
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
    const status = document.createElement("span");
    status.className = "review-submit-status";
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    tray.append(status);
    document.body.append(tray);
    return tray;
  }

  function updateTray() {
    const tray = ensureTray();
    const status = tray.querySelector(".review-submit-status");
    tray.hidden = !status.textContent;
  }

  function updateReviewControls() {
    const available = Boolean(feedbackServer());
    const unresolved = unresolvedSubmissionPending();
    const classes = document.documentElement.classList;
    if (classes.contains("review-feedback-available") !== available) {
      classes.toggle("review-feedback-available", available);
      setLineGuttersFocusable(document, available);
    }
    classes.toggle(
      "review-feedback-multi-target-available", Boolean(multiTargetFeedbackServer())
    );
    const disableLineButtons = !available || sendInFlight || unresolved || reportContentSwapInFlight;
    if (lineButtonsDisabled !== disableLineButtons) {
      lineButtonsDisabled = disableLineButtons;
      if (lineActions) {
        for (const button of lineActions.children) {
          button.disabled = disableLineButtons;
        }
      }
    }
    for (const control of document.querySelectorAll(
      ".review-editor [data-review-action], .review-editor-input, "
      + ".review-draft-row [data-review-action], .review-thread-card [data-review-action], "
      + ".review-thread-reply-input, .review-selection-tray [data-review-action]"
    )) {
      const threadControl = Boolean(control.closest(".review-thread-card"));
      const retryDraft = control.dataset.reviewAction === "retry-draft";
      const editDraft = control.dataset.reviewAction === "edit";
      control.disabled = reportContentSwapInFlight
        || sendInFlight
        || (retryDraft && !available)
        || (editDraft && unresolved)
        || (threadControl && threadMutationInFlight);
    }
    updateTray();
    renderSelection();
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
    if (!server || !drafts.size || reportContentSwapInFlight) {
      return;
    }
    const requiresMultiTarget = Array.from(drafts.values()).some(function (draft) {
      return draft.targets.length > 1 || draft.targets.some(function (target) {
        return Number(target.end_line || target.line) !== Number(target.line);
      });
    });
    if (requiresMultiTarget && !multiTargetFeedbackServer()) {
      setStatus(
        "The feedback server changed and no longer supports line ranges. Restart it and retry.",
        true
      );
      return;
    }
    const tray = ensureTray();
    const automaticDelivery = automaticFeedbackDelivery(server);
    sendInFlight = true;
    updateReviewControls();
    setStatus("Sending comment...", false);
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
      if (result.status === "delivered" || result.status === "unknown") {
        drafts.clear();
        codeSuggestionDrafts.clear();
        submissionId = null;
        submissionQueued = false;
        removeRenderedDrafts();
        renderThreads();
        setStatus(
          result.status === "delivered"
            ? "Comment sent to the agent"
            : "Delivery unconfirmed. Waiting for the agent to respond.",
          false
        );
      } else {
        if (automaticDelivery) {
          drafts.clear();
          codeSuggestionDrafts.clear();
          submissionId = null;
          submissionQueued = false;
          removeRenderedDrafts();
          setStatus("Comment queued for automatic delivery", false);
        } else {
          submissionQueued = true;
          setStatus("Agent is busy. Comment queued; Retry remains available.", false);
        }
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
    const classes = document.documentElement.classList;
    if (
      classes.contains("review-feedback-available") !== Boolean(feedbackServer())
      || classes.contains("review-feedback-multi-target-available") !== Boolean(multiTargetFeedbackServer())
    ) {
      updateReviewControls();
    }
    loadThreads(false);
    connectThreadEvents();
  });

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) {
      disconnectThreadEvents();
      return;
    }
    loadThreads(true);
    loadApprovals();
    connectThreadEvents();
  });

  function resizeOpenReplyInputs() {
    for (const input of document.querySelectorAll(".review-thread-reply-input")) {
      resizeEditorInput(input, 3);
    }
  }
  window.addEventListener("resize", resizeOpenReplyInputs);
  document.addEventListener("agent-workspace-report-text-scale", resizeOpenReplyInputs);

  document.addEventListener("input", function (event) {
    if (event.target.classList.contains("review-editor-input")) {
      resizeEditorInput(event.target);
      return;
    }
    if (!event.target.classList.contains("review-thread-reply-input")) {
      return;
    }
    resizeEditorInput(event.target, 3);
    const card = event.target.closest(".review-thread-card");
    const draft = card && threadReplyDrafts.get(card.dataset.reviewThreadId);
    if (draft) {
      draft.body = event.target.value;
    }
  });

  function insertTextareaLineBreak(textarea) {
    textarea.setRangeText(
      "\n",
      textarea.selectionStart,
      textarea.selectionEnd,
      "end"
    );
    textarea.dispatchEvent(new Event("input", {bubbles: true}));
  }

  document.addEventListener("keydown", function (event) {
    const textarea = event.target;
    if (!(textarea instanceof HTMLTextAreaElement)) {
      return;
    }
    const isEditor = textarea.classList.contains("review-editor-input");
    const isReply = textarea.classList.contains("review-thread-reply-input");
    if ((!isEditor && !isReply) || event.isComposing) {
      return;
    }
    const shiftEnter = event.key === "Enter" && event.shiftKey;
    const ctrlJ = event.ctrlKey
      && !event.shiftKey
      && !event.altKey
      && !event.metaKey
      && event.key.toLowerCase() === "j";
    if (shiftEnter || ctrlJ) {
      event.preventDefault();
      insertTextareaLineBreak(textarea);
      return;
    }
    if (event.key !== "Enter" || event.ctrlKey || event.altKey || event.metaKey) {
      return;
    }
    event.preventDefault();
    if (isEditor) {
      saveEditor();
      return;
    }
    const card = textarea.closest(".review-thread-card");
    const threadId = card && card.dataset.reviewThreadId;
    const draft = threadId && threadReplyDrafts.get(threadId);
    if (draft) {
      sendThreadReply(threadId, draft.id, textarea.value);
    }
  });

  document.addEventListener("click", function (event) {
    const button = event.target.closest("[data-review-action]");
    if (!button) {
      return;
    }
    if (suppressNextLineActionClick && button.closest(".review-line-actions")) {
      suppressNextLineActionClick = false;
      event.preventDefault();
      return;
    }
    if (sendInFlight || reportContentSwapInFlight) {
      return;
    }
    const action = button.dataset.reviewAction;
    if (action === "open") {
      if (selectedBlocks.length) {
        openSelectionEditor();
      } else {
        openEditor(button.closest("tr"));
      }
    } else if (action === "suggest") {
      openSuggestionEditor(
        button.closest("tr"),
        selectedBlocks.length ? selectedBlocks.slice() : undefined
      );
    } else if (action === "comment-selection") {
      openSelectionEditor();
    } else if (action === "suggest-selection") {
      openSuggestionEditor(null, selectedBlocks.slice());
    } else if (action === "clear-selection") {
      clearSelection();
      maybeReloadUpdatedReport();
    } else if (action === "save") {
      saveEditor();
    } else if (action === "cancel") {
      removeEditor();
      maybeReloadUpdatedReport();
    } else if (action === "edit") {
      editDraft(button.dataset.reviewKey);
    } else if (action === "remove") {
      removeDraft(button.dataset.reviewKey);
    } else if (action === "retry-draft") {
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
      if (message.delivery_status === "queued") {
        sendThreadReply(button.dataset.reviewThreadId, message.id, message.body);
      } else {
        updateThread(
          button.dataset.reviewThreadId, "retry", message.delivery_status ? message.id : undefined,
        );
      }
    } else if (action === "jump-thread") {
      const card = document.getElementById(`review-thread-${button.dataset.reviewThreadId}`);
      if (card) {
        card.scrollIntoView({block: "center"});
        card.focus({preventScroll: true});
      }
    }
  });

  loadThreads(false);
  document.addEventListener("pointerover", activateLineActions);
  document.addEventListener("pointerout", deactivateHoveredLineActions);
  document.addEventListener("pointerdown", activateLineActions);
  document.addEventListener("focusin", activateLineActions);
  document.addEventListener("focusout", deactivateFocusedLineActions);
  installRangeSelection();
  ensureSelectionTray();
  ensureTray();
  updateReviewControls();
  loadApprovals();
  connectThreadEvents();
  }

  function maybeStartReviewRuntime(event) {
    const server = event && event.detail
      ? event.detail
      : window.agentWorkspaceDiffFeedbackServer;
    if (supportsReviewFeedback(server)) {
      startReviewRuntime();
    }
  }

  document.addEventListener("agent-workspace-feedback-server", maybeStartReviewRuntime);
  maybeStartReviewRuntime(null);
})();
</script>
"""
