/* Verdict client: turns a published page into a review form.
 *
 * Page contract (what the agent writes):
 *   [data-item="id"]                   something to answer or annotate
 *   [data-choices="a|b|c"]             pick one; data-default picks the recommendation (else the first)
 *   [data-choices][data-multiple]      pick any; data-default="a|c" recommends several
 *   [data-input]                       free text answer
 * Everything else is annotatable in comment mode (tap any element).
 * Done sends only what the reviewer touched; the accept buttons are the way to
 * take a recommendation. A page with nothing to answer gets "Got it" instead.
 */
(() => {
  const id = location.pathname.split("/")[2];
  const api = `/api/reviews/${id}`;
  const feedFrame = window.frameElement?.classList.contains("vd-feed-frame") ? window.frameElement : null;
  if (feedFrame) document.body.classList.add("vd-feed-embedded");
  let state = null;
  let saveTimer = null;
  let commentMode = false;
  let finishing = false;
  let submitHeld = false;

  const el = (tag, attrs = {}, ...children) => {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") node.className = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v);
    }
    for (const c of children) node.append(c);
    return node;
  };

  const confirmDialog = (title, details, label, action, cancelLabel = "Cancel", shortcut = false) => {
    const dialogDocument = feedFrame ? window.parent.document : document;
    dialogDocument.querySelectorAll(".vd-confirm").forEach((dialog) => { dialog.close(); dialog.remove(); });
    const dialog = el("dialog", { class: "vd-sheet vd-confirm", "aria-labelledby": "vd-confirm-title" });
    const dismiss = () => { dialog.close(); dialog.remove(); };
    dialog.addEventListener("close", () => dialog.remove());
    dialog.append(
      el("div", { class: "vd-sheet-head", id: "vd-confirm-title" }, title),
      ...details,
      el("div", { class: "vd-row" },
        el("button", { type: "button", onclick: dismiss, autofocus: "" }, cancelLabel),
        el("button", { type: "button", class: `vd-primary${shortcut ? " vd-send-shortcut" : ""}`, ...(shortcut ? { "aria-keyshortcuts": "Enter Meta+Enter", "aria-label": label } : {}), onclick: () => { dismiss(); action(); } }, label))
    );
    if (shortcut) { dialog.dataset.reviewSend = id; dialog.addEventListener("keydown", reviewKey); }
    dialogDocument.body.append(dialog);
    dialog.showModal();
  };

  const bootIndex = () => {
    const index = document.querySelector(".vd-index");
    const list = document.querySelector("#vd-list"), feed = document.querySelector("#vd-feed");
    document.body.classList.add("vd-index-page");
    let feedReady = false, feedFocus = null, activePost = null;
    const clearFoldSpace = () => { feed.style.paddingBottom = ""; };
    // Keep the clicked header still only until the reader next navigates.
    addEventListener("wheel", clearFoldSpace, { passive: true });
    addEventListener("touchmove", clearFoldSpace, { passive: true });
    addEventListener("keydown", (event) => {
      if (["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "].includes(event.key)
          && !event.target.closest("textarea,input,select,[contenteditable]")) clearFoldSpace();
    });
    const bulk = el("div", { class: "vd-feed-actions", role: "group", "aria-label": "Fold feed reviews" },
      ...["Collapse", "Expand"].map((label) => el("button", {
        type: "button", "data-feed-fold": label.toLowerCase(), "aria-controls": "vd-feed",
        onclick: () => {
          const expanded = label === "Expand";
          feed.querySelectorAll(".vd-post-toggle").forEach((button) => {
            if ((button.getAttribute("aria-expanded") === "true") !== expanded) button.click();
          });
        }
      }, `${label} all`)));
    feed.prepend(bulk);
    const sidebar = el("aside", { class: "vd-feed-sidebar", "aria-label": "Current review", hidden: "" });
    const jump = el("select", { "aria-label": "Jump to review", class: "vd-feed-jump" });
    sidebar.append(jump); document.body.append(sidebar);
    const widthToggle = el("button", { type: "button", class: "vd-width-toggle", onclick: () => applyWidth(!index.classList.contains("vd-full-width")) });
    index.querySelector(".vd-view-switch").append(widthToggle);
    const applyWidth = (wide) => {
      index.classList.toggle("vd-full-width", wide);
      widthToggle.textContent = wide ? "Centered view" : "Full width";
      widthToggle.setAttribute("aria-label", wide ? "Use centered layout" : "Use full width layout");
      widthToggle.setAttribute("aria-pressed", String(wide));
      try { localStorage.setItem("verdict:full-width", String(wide)); } catch {}
      feed.querySelectorAll("iframe").forEach((f) => f.verdictSetWidth?.(wide));
    };
    let initialWide = true;
    try { initialWide = localStorage.getItem("verdict:full-width") !== "false"; } catch {}
    applyWidth(initialWide);
    const syncRail = () => {
      const collapsed = !!sidebar.querySelector(".vd-bar.vd-collapsed");
      sidebar.classList.toggle("vd-collapsed", collapsed);
      document.body.classList.toggle("vd-pane-collapsed", collapsed);
    };
    const activate = (post) => {
      const previous = activePost?.querySelector("iframe");
      if (previous && previous !== post?.querySelector("iframe") && previous.verdictControls) previous.contentDocument.body.append(previous.verdictControls);
      activePost = post;
      if (post && innerWidth < 1024) post.after(sidebar);
      else if (sidebar.parentNode !== document.body) document.body.append(sidebar);
      const frame = post?.querySelector("iframe"), controls = frame?.verdictControls;
      sidebar.querySelectorAll(".vd-bar").forEach((node) => { if (node !== controls) node.remove(); });
      if (controls && controls.parentNode !== sidebar) sidebar.append(controls);
      sidebar.hidden = !controls || feed.hidden;
      jump.value = post?.dataset.review || "";
      feed.querySelectorAll(".vd-feed-post").forEach((p) => p.classList.toggle("vd-active-post", p === post));
      syncRail();
    };
    const visiblePost = () => {
      if (feed.hidden || (sidebar.contains(document.activeElement) && document.activeElement.matches("textarea"))) return;
      const posts = [...feed.querySelectorAll(".vd-feed-post")].filter((p) => !p.querySelector("iframe").hidden);
      const line = Math.min(160, innerHeight / 3);
      activate(posts.find((p) => Math.max(p.getBoundingClientRect().bottom, p === activePost && innerWidth < 1024 ? sidebar.getBoundingClientRect().bottom : 0) > line) || posts.at(-1));
    };
    jump.addEventListener("change", () => {
      const post = [...feed.querySelectorAll(".vd-feed-post")].find((p) => p.dataset.review === jump.value);
      if (!post) return;
      post.querySelector("iframe").hidden = false;
      clearFoldSpace();
      post.querySelector(".vd-post-toggle").setAttribute("aria-expanded", "true");
      post.querySelector(".vd-post-toggle").textContent = "Collapse";
      post.querySelector(".vd-post-toggle").setAttribute("aria-label", `Collapse ${post.querySelector("h2 a").textContent}`);
      activate(post); post.scrollIntoView({ block: "start" });
    });
    addEventListener("scroll", visiblePost, { passive: true });
    addEventListener("resize", () => activate(activePost));
    sidebar.addEventListener("focusout", () => requestAnimationFrame(visiblePost));
    document.addEventListener("focusin", (event) => { if (sidebar.contains(event.target)) feedFocus = event.target; });
    document.addEventListener("keydown", (e) => {
      if (feed.hidden || document.querySelector(".vd-confirm[open]")) return;
      activePost?.querySelector("iframe").verdictKey?.(e);
    });
    document.addEventListener("keyup", (e) => {
      feed.querySelectorAll("iframe").forEach((frame) => frame.verdictKeyUp?.(e));
    });
    const emptyFeed = () => {
      const hasPosts = !!feed.querySelector(".vd-feed-post");
      feed.querySelector(".vd-feed-empty").hidden = hasPosts;
      bulk.querySelectorAll("button").forEach((button) => { button.disabled = !hasPosts; });
    };
    const mountPost = (row) => {
      if (feed.querySelector(`[data-review="${row.dataset.review}"]`)) return;
      const link = row.querySelector("a");
      const post = el("article", { class: "vd-feed-post", "data-review": row.dataset.review });
      const frame = el("iframe", { class: "vd-feed-frame", src: link.getAttribute("href"), title: link.textContent, hidden: "" });
      const title = el("a", { href: link.getAttribute("href"), target: "_blank", rel: "noopener" }, link.textContent);
      const fold = el("button", { type: "button", class: "vd-post-toggle", "aria-label": `Expand ${link.textContent}`, "aria-expanded": "false", "aria-controls": `vd-post-${row.dataset.review}`,
        onclick: () => {
          const scroll = scrollY;
          if (!frame.hidden) {
            feed.style.paddingBottom = `${parseFloat(feed.style.paddingBottom || 0) + frame.getBoundingClientRect().height}px`;
          }
          frame.hidden = !frame.hidden;
          const padding = parseFloat(feed.style.paddingBottom || 0);
          const naturalHeight = document.documentElement.scrollHeight - padding;
          feed.style.paddingBottom = `${Math.max(0, scroll + innerHeight - naturalHeight)}px`;
          // Hiding the frame can clamp scroll before the final padding is applied.
          if (scrollY !== scroll) scrollTo(0, scroll);
          fold.setAttribute("aria-expanded", String(!frame.hidden));
          fold.textContent = frame.hidden ? "Expand" : "Collapse";
          fold.setAttribute("aria-label", `${frame.hidden ? "Expand" : "Collapse"} ${link.textContent}`);
          if (!frame.hidden && !activePost) activate(post);
        }
      }, "Expand");
      frame.id = `vd-post-${row.dataset.review}`;
      post.append(el("h2", {}, title, fold), frame);
      frame.addEventListener("verdict:controls", () => {
        frame.verdictSetWidth?.(index.classList.contains("vd-full-width"));
        if (!frame.hidden && (!activePost || activePost === post)) activate(post);
      });
      frame.addEventListener("verdict:controls-change", syncRail);
      frame.addEventListener("verdict:width", (event) => applyWidth(event.detail.wide));
      frame.addEventListener("load", () => {
        const body = frame.contentDocument?.body;
        if (!body) return;
        frame.contentWindow.addEventListener("wheel", clearFoldSpace, { passive: true });
        frame.contentWindow.addEventListener("touchmove", clearFoldSpace, { passive: true });
        frame.contentDocument.addEventListener("focusin", (e) => { feedFocus = e.target; activate(post); });
        frame.contentDocument.addEventListener("pointerdown", () => activate(post));
        const resize = () => {
          const height = Math.ceil(body.getBoundingClientRect().height);
          // Hidden frames report zero; retain their reading height until shown again.
          if (height > 0) frame.style.height = `${height}px`;
        };
        const observer = new ResizeObserver(resize);
        observer.observe(body);
        frame.addEventListener("load", () => observer.disconnect(), { once: true });
        resize();
      });
      frame.addEventListener("verdict:completed", (event) => {
        const wasActive = post === activePost;
        if (wasActive) activate(null);
        post.remove();
        jump.querySelector(`option[value="${row.dataset.review}"]`)?.remove();
        visiblePost();
        row.dataset.status = event.detail.status;
        row.classList.add("vd-finished");
        row.querySelector("small").textContent = event.detail.status;
        const button = row.querySelector("button");
        button.dataset.action = event.detail.status === "closed" ? "reopen" : "close";
        button.textContent = event.detail.status === "closed" ? "Reopen" : "Close";
        button.setAttribute("aria-label", `${button.textContent} review`);
        emptyFeed();
        if (wasActive) (feed.querySelector(".vd-feed-post h2 a") || index.querySelector('[data-view="feed"]')).focus();
      });
      feed.append(post);
      jump.append(el("option", { value: row.dataset.review }, link.textContent));
    };
    let latestNumber = 0;
    for (const row of list.querySelectorAll("[data-number]")) {
      latestNumber = Math.max(latestNumber, Number(row.dataset.number));
    }
    let refreshTimer, refreshing = false;
    const refreshFeed = async () => {
      clearTimeout(refreshTimer);
      if (document.hidden || feed.hidden || refreshing) return;
      refreshing = true;
      try {
        const response = await fetch(`/api/reviews?after=${latestNumber}`);
        if (!response.ok || feed.hidden || document.hidden) return;
        const { reviews } = await response.json();
        if (feed.hidden || document.hidden || !reviews.length) return;
        for (const { id, title, status, created, number } of reviews.reverse()) {
          const action = status === "closed" ? "Reopen" : "Close";
          const row = el("li", {
            "data-review": id, "data-status": status, class: status === "open" ? "vd-open" : "vd-finished",
          }, el("a", { href: `/r/${id}/` }, `#${number} ${title}`),
          " ", el("small", {}, `${status} · ${created.slice(0, 10)}`), " ",
          el("button", {
            type: "button", "data-action": action.toLowerCase(), "aria-label": `${action} review #${number}`,
          }, action));
          list.querySelector("li:not([data-review])")?.remove();
          if (status === "open") {
            list.insertBefore(row, list.querySelector("li[data-status]:not([data-status=open])"));
            mountPost(row);
          } else {
            list.append(row);
          }
          latestNumber = Math.max(latestNumber, number);
        }
        emptyFeed();
      } catch {
        // Keep the current feed visible through a failed refresh and retry on the next check.
      } finally {
        refreshing = false;
        if (!document.hidden && !feed.hidden) refreshTimer = setTimeout(refreshFeed, 5000);
      }
    };
    document.addEventListener("visibilitychange", refreshFeed);
    const setView = (view) => {
      const showFeed = view === "feed";
      if (showFeed) {
        feedReady = true;
        list.querySelectorAll('[data-status="open"]').forEach(mountPost);
      }
      clearFoldSpace();
      list.hidden = showFeed; feed.hidden = !showFeed;
      index.classList.toggle("vd-feed-view", showFeed);
      document.body.classList.toggle("vd-feed-active", showFeed);
      sidebar.hidden = !showFeed || !activePost;
      if (showFeed && !activePost) visiblePost();
      index.querySelectorAll("[data-view]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.view === view)));
      emptyFeed();
      if (showFeed && feedFocus?.isConnected) feedFocus.focus();
      refreshFeed();
    };
    index.querySelectorAll("[data-view]").forEach((button) => button.addEventListener("click", () => {
      const view = button.dataset.view;
      if (location.pathname !== `/${view}`) history.pushState(null, "", `/${view}`);
      setView(view);
    }));
    const routeView = () => setView(location.pathname === "/list" ? "list" : "feed");
    addEventListener("popstate", routeView);
    routeView();
    list.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-action]");
      if (!button) return;
      const row = button.closest("[data-review]");
      const action = button.dataset.action;
      const verb = action === "close" ? "Close" : "Reopen";
      confirmDialog(`${verb} ${row.querySelector("a").textContent}?`,
        [el("div", {}, action === "close"
          ? "It stays in this list and can be reopened. Answers and notes are kept."
          : "The review becomes open again. Existing answers and notes are kept.")],
        `${verb} review`, async () => {
          button.disabled = true;
          row.querySelector(".vd-index-error")?.remove();
          try {
            const post = feed.querySelector(`[data-review="${row.dataset.review}"]`);
            const frame = post?.querySelector("iframe");
            if (frame && action === "close") await frame.verdictClose();
            else {
              const r = await fetch(`/api/reviews/${row.dataset.review}/${action}`, { method: "POST" });
              if (!r.ok) throw new Error(`request failed: ${r.status}`);
            }
            if (!feedReady) return location.reload();
            row.dataset.status = action === "close" ? "closed" : "open";
            row.classList.toggle("vd-finished", action === "close");
            row.querySelector("small").textContent = row.dataset.status;
            button.dataset.action = action === "close" ? "reopen" : "close";
            button.textContent = action === "close" ? "Reopen" : "Close";
            button.setAttribute("aria-label", `${button.textContent} review`);
            button.disabled = false;
            post?.remove(); emptyFeed();
          } catch {
            button.disabled = false;
            row.append(el("div", { class: "vd-index-error", role: "alert" }, `Could not ${action} this review. Try again.`));
          }
        });
    });
  };

  // Swap a container's children around `keep` without detaching it: re-rendering
  // after every autosave must not blur the text box the reviewer is typing in.
  const rebuild = (parent, keep, before, after) => {
    for (const c of [...parent.children]) if (c !== keep) c.remove();
    if (keep && keep.parentNode !== parent) parent.append(keep);
    if (keep) keep.before(...before);
    else parent.append(...before);
    parent.append(...after);
  };
  const typing = (box) => box === box.ownerDocument.activeElement;
  const submitKey = (e) => e.key === "Enter" && !e.ctrlKey && !e.altKey && !e.shiftKey && !e.isComposing;

  const items = () => [...document.querySelectorAll("[data-item]")];
  const answerable = () => items().filter((i) => i.dataset.choices || "input" in i.dataset);
  const requiredItems = () => answerable().filter((item) => !("optional" in item.dataset));
  const hasChoices = (scope) => !!scope.querySelector("[data-item][data-choices]");
  let loadedRevision = null;
  // `verdict update` replaced the page: show the new one (answers are kept server-side)
  const replaced = (s) => loadedRevision !== null && s.revision !== loadedRevision;
  const multiple = (item) => "multiple" in item.dataset;
  const defaultFor = (item) => {
    const choices = (item.dataset.choices || "").split("|").filter(Boolean);
    return item.dataset.default || choices[0] || null;
  };
  // Multi-select recommendations: data-default lists several with "|"; none named = none recommended.
  const defaultsFor = (item) => (item.dataset.default || "").split("|").filter(Boolean);
  const answer = (key) => state.answers[key] || {};

  const isAnswered = (item) => {
    const key = item.dataset.item;
    const current = answer(key);
    return !!(current.choice || current.choices?.length || current.text?.trim() ||
      state.comments.some((c) => c.item === key && c.text?.trim()));
  };

  // --- persistence -------------------------------------------------------

  const put = async (patch) => {
    const r = await fetch(`${api}/state`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    if (!r.ok) throw new Error(`save failed: ${r.status}`);
    const saved = await r.json();
    state = { ...saved, ...pending, answers: { ...saved.answers, ...pending.answers } };
    if (replaced(state)) return location.reload();
    render();
  };

  const setAnswer = (key, patch) => {
    state.answers[key] = { ...answer(key), ...patch, defaulted: false };
    queueSave({ answers: { [key]: state.answers[key] } });
  };

  const queueSave = (patch) => {
    pending = { ...pending, ...patch, answers: { ...(pending.answers || {}), ...(patch.answers || {}) } };
    status("saving…");
    clearTimeout(saveTimer);
    saveTimer = setTimeout(flush, 400);
  };
  let pending = {};
  let saving = null;
  const flush = async () => {
    clearTimeout(saveTimer);
    // Done must wait for the autosave already on the wire, including its failure.
    while (saving) if (!await saving) return false;
    const patch = pending;
    pending = {};
    if (!Object.keys(patch).length) return true;
    saving = (async () => {
      try {
        await put(patch);
        status("saved");
        return true;
      } catch (e) {
        pending = { ...patch, ...pending, answers: { ...patch.answers, ...pending.answers } };
        if (paneBody) collapsePane(false);
        status("not saved - retrying; answers have not been sent");
        saveTimer = setTimeout(flush, 2000);
        return false;
      } finally {
        saving = null;
      }
    })();
    if (!await saving) return false;
    return flush();
  };

  // --- item slots ----------------------------------------------------------

  const slotFor = (item) => {
    const key = item.dataset.item;
    let slot = item.nextElementSibling;
    if (!slot || !slot.classList.contains("vd-slot") || slot.dataset.for !== key) {
      slot = el("div", { class: "vd-slot", "data-for": key });
      item.after(slot);
    }
    const current = answer(key);
    const before = [];
    const choices = (item.dataset.choices || "").split("|").filter(Boolean);
    if (choices.length) {
      const multi = multiple(item);
      const defs = multi ? defaultsFor(item) : [defaultFor(item)];
      const group = el("div", multi ? { class: "vd-choices vd-multi", role: "group", "aria-label": "pick any" } : { class: "vd-choices" });
      if (multi) group.append(el("span", { class: "vd-hint" }, "pick any"));
      for (const choice of choices) {
        const picked = multi ? !!current.choices?.includes(choice) : current.choice === choice;
        const btn = el(
          "button",
          {
            type: "button",
            class: `vd-choice${picked ? " vd-picked" : ""}${defs.includes(choice) ? " vd-default" : ""}`,
            "aria-pressed": String(picked),
            onclick: () => {
              if (multi) {
                const now = answer(key).choices || [];
                const next = now.includes(choice) ? now.filter((c) => c !== choice) : choices.filter((c) => c === choice || now.includes(c));
                setAnswer(key, { choices: next });
                btn.classList.toggle("vd-picked", next.includes(choice));
                btn.setAttribute("aria-pressed", String(next.includes(choice)));
                slot.querySelector(".vd-tag")?.remove();
                return;
              }
              const nextChoice = answer(key).choice === choice ? null : choice;
              setAnswer(key, { choice: nextChoice });
              for (const button of group.children) {
                const selected = button.textContent === nextChoice;
                button.classList.toggle("vd-picked", selected);
                button.setAttribute("aria-pressed", String(selected));
              }
              slot.querySelector(".vd-tag")?.remove();
            },
          },
          choice
        );
        group.append(btn);
      }
      before.push(group);
    }
    let box = null;
    if ("input" in item.dataset) {
      box =
        slot.querySelector(":scope > textarea") ||
        el("textarea", {
          class: "vd-text",
          placeholder: item.dataset.input || "your answer",
          oninput: (e) => setAnswer(key, { text: e.target.value }),
        });
      if (!typing(box)) box.value = current.text || "";
    }
    const mine = state.comments.filter((c) => c.item === key);
    const noteBtn = el(
      "button",
      { type: "button", class: "vd-note", onclick: () => {
          // reopen the item's latest note instead of stacking a new one
          const last = state.comments.findLastIndex((c) => c.item === key);
          compose(item, key, last < 0 ? null : last);
        } },
      mine.length ? `notes (${mine.length})` : "note"
    );
    const after = [noteBtn];
    if (current.defaulted) after.push(el("span", { class: "vd-tag" }, "accepted recommendation"));
    rebuild(slot, box, before, after);
  };

  const acceptAll = (scope) => {
    const patch = {};
    for (const item of scope.querySelectorAll("[data-item][data-choices]")) {
      const key = item.dataset.item;
      if (multiple(item)) {
        if (answer(key).choices?.length || !defaultsFor(item).length) continue;
        state.answers[key] = { ...answer(key), choices: defaultsFor(item), defaulted: true };
        patch[key] = state.answers[key];
      } else if (!answer(key).choice) {
        state.answers[key] = { ...answer(key), choice: defaultFor(item), defaulted: true };
        patch[key] = state.answers[key];
      }
    }
    if (Object.keys(patch).length) queueSave({ answers: patch });
    render();
  };

  // --- comments ------------------------------------------------------------

  const cssPath = (node) => {
    const parts = [];
    while (node && node.nodeType === 1 && node !== document.body) {
      let part = node.tagName.toLowerCase();
      if (node.id) {
        parts.unshift(`#${node.id}`);
        break;
      }
      const siblings = [...node.parentNode.children].filter((n) => n.tagName === node.tagName);
      if (siblings.length > 1) part += `:nth-of-type(${siblings.indexOf(node) + 1})`;
      parts.unshift(part);
      node = node.parentNode;
    }
    return parts.join(" > ");
  };

  const compose = (target, itemKey = null, existingIndex = null) => {
    if (finishing) return;
    const sheetDocument = feedFrame ? window.parent.document : document;
    // one sheet at a time: re-clicking note must not stack sheets that each add a note
    sheetDocument.querySelectorAll(".vd-sheet").forEach((s) => s.remove());
    const existing = existingIndex === null ? null : state.comments[existingIndex];
    const snippet = (target.innerText || target.alt || target.tagName).trim().slice(0, 120);
    const sheet = el("div", { class: "vd-sheet" });
    const box = el("textarea", { class: "vd-text", placeholder: "what should change here?" });
    box.value = existing ? existing.text : "";
    const save = () => {
      const text = box.value.trim();
      const comment = {
        item: itemKey || (target.closest("[data-item]") || {}).dataset?.item || null,
        selector: cssPath(target),
        snippet,
        text,
        at: new Date().toISOString(),
      };
      const live = existing ? state.comments.indexOf(existing) : itemKey ? state.comments.findLastIndex((c) => c.item === itemKey) : -1;
      if (live >= 0) {
        existingIndex = live;
        if (text) state.comments[existingIndex] = { ...state.comments[existingIndex], text };
        else state.comments.splice(existingIndex, 1);
      } else if (text) state.comments.push(comment);
      queueSave({ comments: state.comments });
      sheet.remove();
      render();
    };
    box.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        box.value = "";
        save();
        return;
      }
      if (submitKey(e)) {
        e.preventDefault();
        if (e.repeat || submitHeld) return;
        submitHeld = true;
        save();
      }
    });
    box.addEventListener("keyup", releaseSubmitKey);
    sheet.append(
      el("div", { class: "vd-sheet-head" }, `Note on: ${snippet || target.tagName}`),
      box,
      el(
        "div",
        { class: "vd-row" },
        el("button", { type: "button", class: "vd-primary", onclick: save }, existing ? "Update" : "Add note"),
        el("button", { type: "button", onclick: () => sheet.remove() }, "Cancel"),
        existing ? el("button", { type: "button", class: "vd-danger", onclick: () => { box.value = ""; save(); } }, "Delete") : ""
      )
    );
    sheetDocument.body.append(sheet);
    box.focus();
  };

  const renderPins = () => {
    document.querySelectorAll(".vd-pin").forEach((p) => p.remove());
    document.querySelectorAll(".vd-annotated").forEach((target) => target.classList.remove("vd-annotated"));
    state.comments.forEach((c, i) => {
      let target = null;
      try { target = c.selector ? document.querySelector(c.selector) : null; } catch { target = null; }
      if (!target && c.item) target = document.querySelector(`[data-item="${CSS.escape(c.item)}"]`);
      if (!target) return;
      target.classList.add("vd-annotated");
      const pin = el("button", { type: "button", class: "vd-pin", title: c.text, onclick: (e) => { e.stopPropagation(); compose(target, c.item, i); } }, String(i + 1));
      target.append(pin);
    });
  };

  const onPageClick = (e) => {
    if (finishing || !commentMode) return;
    if (e.target.closest(".vd-bar, .vd-sheet, .vd-slot, .vd-pin")) return;
    e.preventDefault();
    e.stopPropagation();
    compose(e.target);
  };

  // --- toolbar -------------------------------------------------------------

  let bar, statusEl, general, paneBody, paneToggle, widthToggle;
  let fullWidth = true;
  try { fullWidth = localStorage.getItem("verdict:full-width") !== "false"; } catch {}
  const setWidth = (wide) => {
    fullWidth = wide;
    document.body.classList.toggle("vd-full-width", wide);
    if (widthToggle) {
      widthToggle.textContent = wide ? "Centered view" : "Full width";
      widthToggle.setAttribute("aria-label", wide ? "Use centered layout" : "Use full width layout");
      widthToggle.setAttribute("aria-pressed", String(wide));
    }
  };
  let paneCollapsed = false;
  const collapsePane = (collapsed) => {
    paneCollapsed = collapsed;
    general.hidden = collapsed;
    bar.classList.toggle("vd-collapsed", collapsed);
    document.body.classList.toggle("vd-pane-collapsed", collapsed);
    paneToggle.setAttribute("aria-expanded", String(!collapsed));
    paneToggle.setAttribute("aria-label", `${collapsed ? "Expand" : "Collapse"} review controls`);
    feedFrame?.dispatchEvent(new CustomEvent("verdict:controls-change"));
  };
  const status = (text) => { if (statusEl) statusEl.textContent = text; };
  // An agent waiting on this review heartbeats as a waiter (`verdict wait`).
  const listening = () => (state.waiters || []).some((w) => Date.now() - Date.parse(w.seen) < 120000);
  const confirmDone = () => {
    const left = requiredItems().filter((i) => !isAnswered(i)).length;
    const details = [];
    if (left) details.push(el("div", {}, `${left} left unanswered; the agent will ask about ${left === 1 ? "it" : "them"}.`));
    details.push(el("div", {}, listening()
      ? "The agent is listening and gets them right away."
      : "No agent is listening right now; it reads them the next time it checks."));
    confirmDialog("Send your answers to the agent?", details, "Send", finish, "Keep editing", true);
  };
  const finish = async () => {
    if (finishing) return;
    finishing = true;
    let sent = false;
    render();
    try {
      if (!await flush()) return;
      await put({ status: "done" });
      sent = state.status === "done";
    } catch {
      collapsePane(false);
      status("not sent - try Done again");
    } finally {
      const feedback = statusEl?.textContent;
      finishing = false;
      render();
      if (state.status === "open" && feedback) status(feedback);
    }
    if (sent) collapsePane(false);
    if (sent && feedFrame) feedFrame.dispatchEvent(new CustomEvent("verdict:completed", { detail: { status: state.status } }));
    // Only a locally acknowledged submission may close its own top-level tab.
    if (sent && window.top === window.self) {
      try { window.close(); } catch {}
    }
  };
  const toggleCommentMode = () => {
    if (finishing) return;
    commentMode = !commentMode;
    document.body.classList.toggle("vd-comment-mode", commentMode);
    renderBar();
  };

  const renderBar = () => {
    if (!bar) {
      bar = el("aside", { class: "vd-bar", "aria-label": "Review controls" });
      general = el("textarea", {
        class: "vd-text vd-general",
        placeholder: "general notes for the agent",
        "aria-label": "General notes for the agent",
        oninput: (e) => { state.general = e.target.value; queueSave({ general: state.general }); },
      });
      paneBody = el("div", { class: "vd-pane-body", id: "vd-pane-body" }, general);
      paneToggle = el("button", {
        type: "button", id: "vd-pane-toggle", "data-action": "toggle-review-controls", class: "vd-pane-toggle", "aria-expanded": "true", "aria-controls": "vd-pane-body",
        "aria-label": "Collapse review controls", onclick: () => collapsePane(!paneCollapsed),
      }, el("span", { class: "vd-pane-arrow", "aria-hidden": "true" }));
      statusEl = el("span", { class: "vd-status" });
      widthToggle = el("button", { type: "button", class: "vd-width-toggle", onclick: () => {
        if (feedFrame) feedFrame.dispatchEvent(new CustomEvent("verdict:width", { detail: { wide: !fullWidth } }));
        else { setWidth(!fullWidth); try { localStorage.setItem("verdict:full-width", String(fullWidth)); } catch {} }
      } });
      setWidth(fullWidth);
      bar.append(el("div", { class: "vd-pane-head" },
        el("div", { class: "vd-pane-heading" }, el("strong", { class: "vd-title" }, state.title), statusEl, widthToggle), paneToggle), paneBody);
      document.body.classList.add("vd-review");
      document.body.append(bar);
      if (feedFrame) {
        feedFrame.verdictControls = bar;
        feedFrame.verdictSetWidth = setWidth;
        feedFrame.dispatchEvent(new CustomEvent("verdict:controls"));
      }
    }
    const done = state.status === "done";
    const closed = state.status === "closed";
    if (!typing(general)) general.value = state.general || "";
    const questions = answerable();
    const required = requiredItems();
    const total = required.length;
    const answered = required.filter(isAnswered).length;
    const progress = total ? `${answered}/${total} answered` : questions.length ? "no required answers" : "nothing to answer";
    statusEl.textContent = closed ? "closed" : done ? "sent to the agent" : `${progress} · ${state.comments.length} notes`;
    rebuild(
      paneBody,
      general,
      [],
      [el("div", { class: "vd-row" },
        el("button", { type: "button", class: `vd-toggle${commentMode ? " vd-on" : ""}`, onclick: toggleCommentMode, "aria-label": "Comment mode", "aria-pressed": String(commentMode), title: "Comment mode (Ctrl+Option+C)" }, commentMode ? "tap anything to add a note…" : "comment mode"),
        hasChoices(document) ? el("button", { type: "button", class: "vd-accept-action", "aria-label": "Accept all recommendations", title: "Accept all recommendations", onclick: () => acceptAll(document) }, "accept all recommendations") : "",
        closed ? "" : done
          ? el("button", { type: "button", class: "vd-reopen-action", "aria-label": "Reopen", title: "Reopen review", onclick: () => put({ status: "open" }) }, "reopen")
          : questions.length
            ? el("button", { type: "button", class: "vd-primary vd-submit-action vd-send-shortcut", "aria-keyshortcuts": "Enter Meta+Enter", "aria-label": "Done", title: "Send answers", onclick: confirmDone }, "Done")
            : el("button", { type: "button", class: "vd-primary vd-submit-action vd-send-shortcut", "aria-keyshortcuts": "Enter Meta+Enter", "aria-label": "Got it", title: "Mark report read", onclick: finish }, "Got it"),
        done ? el("button", { type: "button", class: "vd-close-tab", "aria-label": "Close tab", title: "Close tab", onclick: () => window.close() }, "Close tab") : ""
      ), ...(done ? [el("div", { class: "vd-sent-help", role: "status" }, "Sent. You can close this tab if your browser keeps it open.")] : [])]
    );
  };

  const render = () => {
    items().forEach(slotFor);
    renderPins();
    renderBar();
    document.body.classList.toggle("vd-done", state.status !== "open");
    if (feedFrame && state.status !== "open" && !finishing && !saving && !Object.keys(pending).length) {
      feedFrame.dispatchEvent(new CustomEvent("verdict:completed", { detail: { status: state.status } }));
    }
    [...document.querySelectorAll(".vd-slot button, .vd-slot textarea, .vd-pin"), ...bar.querySelectorAll("button, textarea")].forEach((control) => { control.disabled = finishing; });
  };

  const releaseSubmitKey = (e) => { if (e.key === "Enter") submitHeld = false; };
  const reviewKey = (e) => {
    if (e.defaultPrevented || e.target.closest?.(".vd-sheet:not(.vd-confirm)")) return;
    if (submitKey(e) && state?.status === "open" && !finishing) {
      e.preventDefault();
      if (e.repeat || submitHeld) return;
      submitHeld = true;
      const host = feedFrame ? window.parent.document : document;
      const confirmation = host.querySelector(".vd-confirm[open]");
      if (confirmation) {
        if (confirmation.dataset.reviewSend === id) confirmation.querySelector(".vd-primary").click();
      } else if (!document.querySelector(".vd-sheet")) {
        if (e.metaKey) finish();
        else confirmDone();
      }
    }
    if (e.ctrlKey && e.altKey && !e.metaKey && e.code === "KeyC") {
      e.preventDefault();
      toggleCommentMode();
    }
  };

  const boot = async () => {
    const r = await fetch(api);
    if (!r.ok) {
      document.body.prepend(el("div", { class: "vd-bar" }, "This review no longer exists."));
      return;
    }
    state = await r.json();
    loadedRevision = state.revision;
    if (feedFrame) feedFrame.verdictClose = async () => {
      if (finishing) throw new Error("submission in progress");
      finishing = true; render();
      try {
        if (!await flush()) throw new Error("unsaved edits");
        const r = await fetch(`${api}/close`, { method: "POST" });
        if (!r.ok) throw new Error(`close failed: ${r.status}`);
        state = await r.json();
      } finally { finishing = false; render(); }
    };
    document.addEventListener("click", onPageClick, true);
    // Ctrl+Option+C toggles comment mode; e.code, since Option changes e.key
    document.addEventListener("keydown", reviewKey);
    document.addEventListener("keyup", releaseSubmitKey);
    render();
    if (feedFrame) {
      bar.addEventListener("keydown", reviewKey);
      feedFrame.verdictKey = reviewKey;
      feedFrame.verdictKeyUp = releaseSubmitKey;
    }
    // keep in sync when the agent closes it or another device edits. Only a
    // visible tab long-polls: browsers open six connections per host, so polls
    // parked in background tabs would stall every save and page load.
    let polling = null;
    const poll = async () => {
      if (document.hidden || polling) return;
      polling = new AbortController();
      try {
        const s = await (await fetch(`${api}?wait=${feedFrame ? 0 : 30}&version=${state.version}`, { signal: polling.signal })).json();
        if (replaced(s)) { await flush(); return location.reload(); }
        if (s.version !== state.version && !saving && !Object.keys(pending).length) { state = s; render(); }
      } catch {}
      polling = null;
      setTimeout(poll, feedFrame ? 5000 : 1000);
    };
    document.addEventListener("visibilitychange", () => (document.hidden ? polling?.abort() : poll()));
    poll();
  };

  const start = () => ["/", "/feed", "/list"].includes(location.pathname) ? bootIndex() : boot();
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
