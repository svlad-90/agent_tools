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

  function selectedRangeWithin(range, node) {
    if (!intersects(range, node)) {
      return null;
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
      return null;
    }
    return clipped;
  }

  function selectedTextWithin(range, node) {
    const clipped = selectedRangeWithin(range, node);
    return clipped ? selectionWrapper(clipped.cloneContents()).textContent.trim() : "";
  }

  function selectionWrapper(fragment) {
    const wrapper = document.createElement("div");
    wrapper.appendChild(fragment);
    for (const asset of wrapper.querySelectorAll(".diagram-preview-wrap, .log-preview, .vocabulary-popover")) {
      asset.remove();
    }
    return wrapper;
  }

  function fragmentMarkdown(node) {
    if (node.nodeType === Node.TEXT_NODE) return node.data;
    if (node.tagName === "BR") return "  \\n";
    if (node.tagName === "TR") {
      const cells = Array.from(node.cells, cell => fragmentMarkdown(cell).trim().replaceAll("|", "\\\\|"));
      if (cells.length === 1) return cells[0] + "\\n";
      const line = "|" + cells.join("|") + "|\\n";
      return node.querySelector("th") ? line + "|" + cells.map(() => "---").join("|") + "|\\n" : line;
    }
    const content = Array.from(node.childNodes, fragmentMarkdown).join("");
    if (!content.trim() && node.tagName !== "CODE" && node.tagName !== "PRE") return content;
    switch (node.tagName) {
      case "STRONG":
      case "EM":
      case "S": {
        const marker = {STRONG:"**", EM:"*", S:"~~"}[node.tagName];
        const start = content.length - content.trimStart().length;
        const end = content.trimEnd().length;
        return content.slice(0, start) + marker + content.trim() + marker + content.slice(end);
      }
      case "A": {
        const href = node.getAttribute("href");
        return href ? "[" + content + "](" + href + ")" : content;
      }
      case "PRE":
      case "CODE": {
        const value = node.textContent;
        const longest = (value.match(/`+/g) || []).reduce((max, run) => Math.max(max, run.length), 0);
        const block = node.tagName === "PRE";
        const fence = "`".repeat(Math.max(block ? 3 : 1, longest + 1));
        if (block) return fence + "\\n" + value.replace(/\\n$/, "") + "\\n" + fence + "\\n\\n";
        const pad = /^`|`$/.test(value) || (value.trim() && /^ .* $/.test(value)) ? " " : "";
        return fence + pad + value + pad + fence;
      }
      case "P": return content + "\\n\\n";
      case "BLOCKQUOTE": return quoteMarkdown(content.trim()) + "\\n\\n";
      case "LI": {
        if (node.childElementCount === 1 && node.firstElementChild.matches("ul, ol")
            && node.textContent === node.firstElementChild.textContent) return content;
        const list = node.parentElement;
        const marker = list.tagName === "OL" ? (list.start + Array.from(list.children).indexOf(node)) + ". " : "- ";
        return marker + content.trim().split("\\n").join("\\n" + " ".repeat(marker.length)) + "\\n";
      }
      case "UL":
      case "OL": return (node.parentElement.tagName === "LI" ? "\\n" : "") + content.trim() + "\\n\\n";
      case "TABLE": return content.trim() + "\\n\\n";
      default:
        if (/^H[1-6]$/.test(node.tagName)) return "#".repeat(Number(node.tagName[1])) + " " + content + "\\n\\n";
        return content;
    }
  }

  function selectedMarkdown(range, body, source) {
    const clipped = selectedRangeWithin(range, body);
    if (!clipped) return "";
    if (!body.classList.contains("review-thread-markdown")) return selectedTextWithin(clipped, body);
    // cloneContents omits the common ancestor, including inline formatting
    // when both ends of a selection fall inside the same text node.
    let fragment = clipped.cloneContents();
    for (let node = clipped.commonAncestorContainer; node !== body; node = node.parentNode) {
      if (node.nodeType !== Node.ELEMENT_NODE) continue;
      const parent = node.cloneNode(false);
      parent.appendChild(fragment);
      fragment = parent;
    }
    const wrapper = selectionWrapper(fragment);
    const selected = wrapper.textContent.trim();
    if (!selected && !wrapper.querySelector("code, pre")) return "";
    if (typeof source === "string" && selected === body.textContent.trim()) return source;
    // Only lists containing the start boundary can lose preceding items.
    const lists = [];
    for (let node = clipped.startContainer; node !== body; node = node.parentNode) {
      if (node.nodeName === "OL") lists.push(node);
    }
    let copy = wrapper;
    for (const list of lists.reverse()) {
      copy = copy.querySelector("ol");
      if (!copy) break;
      const first = Array.from(list.children).findIndex(item => intersects(clipped, item));
      if (first > 0) copy.start = list.start + first;
    }
    return fragmentMarkdown(wrapper).trim();
  }

  function commentText(comment, range) {
    const body = comment.classList.contains("file-comment") ? comment : comment.querySelector(".body");
    if (!body) return "";
    const markdown = body.querySelector(":scope > [data-markdown]");
    if (!markdown) return selectedTextWithin(range, body);
    const text = selectedMarkdown(range, markdown, markdown.dataset.markdown);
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
        const message = body && selectedMarkdown(range, body, row._reviewMessage?.body);
        if (!message) continue;
        if (includeFile) appendFile(parts, state, row.closest(".review-thread-card")?.dataset.reviewFile || rowFile(row));
        closeFence(parts, state);
        appendBlank(parts);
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
