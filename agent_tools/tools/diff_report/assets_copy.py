from __future__ import annotations

def copy_selection_script() -> str:
    return """<script>
(function () {
  const menu = document.querySelector("[data-copy-markdown-menu]");
  const plainAction = document.querySelector("[data-copy-plain-action]");
  const action = document.querySelector("[data-copy-markdown-action]");
  let activeMarkdown = null;

  function selectionRange() {
    const selection = window.getSelection ? window.getSelection() : null;
    if (!selection || selection.isCollapsed || selection.rangeCount === 0) {
      return null;
    }
    return selection.getRangeAt(0);
  }

  function intersects(range, node) {
    try {
      return range.intersectsNode(node);
    } catch (error) {
      return false;
    }
  }

  function rowFile(row) {
    const article = row.closest("article.file[data-file]");
    return article ? article.dataset.file || "" : "";
  }

  function selectedTextWithin(range, node) {
    if (!intersects(range, node)) {
      return "";
    }
    const nodeRange = document.createRange();
    nodeRange.selectNodeContents(node);
    const clipped = range.cloneRange();
    if (clipped.compareBoundaryPoints(Range.START_TO_START, nodeRange) < 0) {
      clipped.setStart(nodeRange.startContainer, nodeRange.startOffset);
    }
    if (clipped.compareBoundaryPoints(Range.END_TO_END, nodeRange) > 0) {
      clipped.setEnd(nodeRange.endContainer, nodeRange.endOffset);
    }
    if (clipped.collapsed) {
      return "";
    }
    const wrapper = document.createElement("div");
    wrapper.appendChild(clipped.cloneContents());
    for (const asset of wrapper.querySelectorAll(".diagram-preview-wrap, .log-preview, .vocabulary-popover")) {
      asset.remove();
    }
    return wrapper.textContent.trim();
  }

  function commentText(comment, range) {
    const body = comment.classList.contains("file-comment") ? comment : comment.querySelector(".body");
    if (!body) return "";
    const markdown = body.querySelector(":scope > [data-markdown]");
    if (!markdown) return selectedTextWithin(range, body);
    const whole = document.createRange();
    whole.selectNodeContents(markdown);
    const selected = selectedTextWithin(range, markdown);
    const text = selected && selected === selectedTextWithin(whole, markdown) ? markdown.dataset.markdown : selected;
    const label = comment.querySelector(":scope > strong");
    const prefix = label ? selectedTextWithin(range, label) : "";
    return [prefix, text].filter(Boolean).join("\\n\\n");
  }

  function quoteMarkdown(text) {
    if (!text) {
      return "";
    }
    return text.split(/\\r?\\n/).map(function (line) {
      return line ? "> " + line : ">";
    }).join("\\n");
  }

  function fileHeading(file) {
    return "### `" + String(file).replace(/`/g, "\\\\`") + "`";
  }

  function appendBlank(parts) {
    if (parts.length && parts[parts.length - 1] !== "") {
      parts.push("");
    }
  }

  function openFence(parts, state) {
    if (!state.inFence) {
      appendBlank(parts);
      parts.push("```diff");
      state.inFence = true;
    }
  }

  function closeFence(parts, state) {
    if (state.inFence) {
      parts.push("```");
      state.inFence = false;
    }
  }

  function appendFile(parts, state, file) {
    if (state.file === file) {
      return;
    }
    closeFence(parts, state);
    appendBlank(parts);
    parts.push(fileHeading(file || "diff"));
    state.file = file;
  }

  function buildMarkdown(range, quote) {
    const nodes = Array.from(document.querySelectorAll(
      "article.file .file-comment, article.file tr[data-diff-kind], article.file .review-comment, .review-thread-message"
    ));
    const selectedNodes = nodes.filter(function (node) {
      return intersects(range, node);
    });
    if (!selectedNodes.length) {
      return "";
    }

    const includeFile = quote || selectedNodes.some(node => node.dataset.diffKind);
    const parts = [];
    const state = { file: null, inFence: false };
    for (const row of selectedNodes) {
      if (row.classList.contains("review-thread-message")) {
        const body = row.querySelector(":scope > div");
        const selected = body && selectedTextWithin(range, body);
        if (!selected) continue;
        const source = row._reviewMessage?.body;
        const wholeMessage = selected === body.textContent.trim() && typeof source === "string";
        if (includeFile) appendFile(parts, state, row.closest(".review-thread-card")?.dataset.reviewFile || rowFile(row));
        closeFence(parts, state);
        appendBlank(parts);
        const message = wholeMessage ? source : selected;
        parts.push(quote ? quoteMarkdown(message) : message);
        continue;
      }
      const file = rowFile(row);
      if (includeFile) appendFile(parts, state, file);
      if (row.dataset.diffKind) {
        const code = row.querySelector(".code");
        if (code) {
          openFence(parts, state);
          parts.push(code.textContent);
        }
        continue;
      }

      const comment = row;
      const body = commentText(comment, range);
      closeFence(parts, state);
      const title = comment.classList.contains("file-comment") ? null : comment.querySelector(".title");
      appendBlank(parts);
      if (title && intersects(range, title) && title.textContent.trim()) {
        parts.push((quote ? "> " : "") + "**" + title.textContent.trim() + "**");
        if (body) parts.push(quote ? ">" : "");
      }
      if (body) {
        parts.push(quote ? quoteMarkdown(body) : body);
      }
    }
    closeFence(parts, state);
    return parts.join("\\n");
  }

  function hideMenu() {
    if (!menu) {
      return;
    }
    menu.hidden = true;
    activeMarkdown = null;
  }

  function fallbackCopy(text) {
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.left = "-9999px";
    document.body.appendChild(textarea);
    textarea.select();
    try {
      document.execCommand("copy");
    } finally {
      textarea.remove();
    }
  }

  function copyMarkdown(text) {
    if (!text) {
      return Promise.resolve(false);
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(function () {
        return true;
      }).catch(function () {
        fallbackCopy(text);
        return true;
      });
    }
    fallbackCopy(text);
    return Promise.resolve(true);
  }

  function copyPlainSelection() {
    if (menu) {
      menu.hidden = true;
    }
    document.execCommand("copy");
    activeMarkdown = null;
  }

  function showMenu(event, markdown) {
    if (!menu) {
      return;
    }
    activeMarkdown = markdown;
    menu.hidden = false;
    const width = menu.offsetWidth || 178;
    const height = menu.offsetHeight || 76;
    const left = Math.min(event.clientX, window.innerWidth - width - 8);
    const top = Math.min(event.clientY, window.innerHeight - height - 8);
    menu.style.left = Math.max(8, left) + "px";
    menu.style.top = Math.max(8, top) + "px";
  }

  document.addEventListener("contextmenu", function (event) {
    const range = selectionRange();
    const markdown = range ? buildMarkdown(range, false) : "";
    if (!markdown) {
      hideMenu();
      return;
    }
    event.preventDefault();
    showMenu(event, {text: markdown, quote: buildMarkdown(range, true)});
  });

  menu?.addEventListener("mousedown", function (event) {
    // Keep the source selection while the menu button receives the click.
    event.preventDefault();
  });

  document.addEventListener("selectionchange", function () {
    if (!selectionRange()) {
      hideMenu();
    }
  });
  document.addEventListener("click", function (event) {
    if (menu && menu.contains(event.target)) {
      return;
    }
    hideMenu();
  });
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") {
      hideMenu();
    }
  });
  window.addEventListener("scroll", hideMenu, { passive: true });
  window.addEventListener("resize", hideMenu);

  if (plainAction) {
    plainAction.addEventListener("click", function () {
      copyPlainSelection();
    });
  }
  function copyActiveMarkdown(key) {
    const markdown = activeMarkdown?.[key];
    hideMenu();
    if (markdown) copyMarkdown(markdown);
  }
  action?.addEventListener("click", () => copyActiveMarkdown("text"));
  document.querySelector("[data-copy-markdown-quote-action]")?.addEventListener(
    "click", () => copyActiveMarkdown("quote")
  );
}());
</script>
"""
