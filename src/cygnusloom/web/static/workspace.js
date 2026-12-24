(() => {
  // The turn stream can replace parts of the page when a reply finishes, then call
  // initWorkspace on the fresh region. Binding once per element keeps the original listeners
  // from stacking up and keeps the controls that survive a turn working.
  const bindings = new WeakMap();
  const boundTabLists = new WeakSet();
  const boundCompendiums = new WeakSet();
  const boundChronicles = new WeakSet();
  const dialogOpeners = new WeakMap();
  const on = (element, key, type, handler, options) => {
    if (!element) return;
    let keys = bindings.get(element);
    if (!keys) {
      keys = new Set();
      bindings.set(element, keys);
    }
    if (keys.has(key)) return;
    keys.add(key);
    element.addEventListener(type, handler, options);
  };

  // A sideways-scrolling bar hides its scrollbar, and a mouse has no way to drag it, so the
  // wheel scrolls the bar while some content is out of view. At the ends the page scrolls as
  // usual.
  const bindWheelScroll = (element) => {
    on(
      element,
      "wheel-scroll",
      "wheel",
      (event) => {
        if (event.ctrlKey || event.shiftKey || event.altKey || event.metaKey) return;
        if (element.scrollWidth <= element.clientWidth) return;
        const raw =
          Math.abs(event.deltaY) >= Math.abs(event.deltaX) ? event.deltaY : event.deltaX;
        if (!raw) return;
        const atStart = element.scrollLeft <= 0;
        const atEnd = element.scrollLeft + element.clientWidth >= element.scrollWidth - 1;
        if ((raw < 0 && atStart) || (raw > 0 && atEnd)) return;
        const scale =
          event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? element.clientWidth : 1;
        event.preventDefault();
        element.scrollLeft += raw * scale;
      },
      { passive: false },
    );
  };

  // On phones the details panel is a drawer opened from the bottom bar and from the composer.
  // The drawer is a place of its own, so opening it pushes a marker onto the history stack and
  // Browser Back just closes it instead of leaving the campaign.
  const shell = document.querySelector(".shell");
  const SIDE_HISTORY = "cygnusDetails";
  let sideHistory = false;
  let sideHistoryDrop = false;
  let sideOpener = null;
  const sideToggles = () => Array.from(document.querySelectorAll("[data-side-toggle]"));
  const pushSideHistory = () => {
    if (sideHistory) return;
    sideHistory = true;
    history.pushState({ ...history.state, [SIDE_HISTORY]: true }, "");
  };
  const dropSideHistory = () => {
    if (!sideHistory) return;
    sideHistory = false;
    sideHistoryDrop = true;
    history.back();
  };
  const setSide = (open, focus = true, fromHistory = false) => {
    // The side panel is replaced in place after a turn, so look it up instead of holding the
    // old element.
    const side = document.querySelector(".side");
    const toggles = sideToggles();
    if (!shell || !side || !toggles.length) return;
    const wasOpen = shell.classList.contains("show-side");
    shell.classList.toggle("show-side", open);
    for (const toggle of toggles) toggle.setAttribute("aria-pressed", String(open));
    if (open) setMenu(false, false);
    if (!fromHistory && open !== wasOpen) {
      if (open) pushSideHistory();
      else dropSideHistory();
    }
    if (!focus) return;
    if (open) side.querySelector('[role="tab"]')?.focus();
    else (sideOpener?.isConnected ? sideOpener : toggles[0]).focus();
  };
  if (shell) {
    for (const toggle of sideToggles()) {
      toggle.addEventListener("click", () => {
        const open = !shell.classList.contains("show-side");
        // The details drawer belongs to the Play view, so asking for it from another view
        // returns to Play first instead of toggling a drawer that cannot be seen.
        if (open && document.querySelector('[data-view="play"]')?.hidden) selectView("play");
        sideOpener = toggle;
        setSide(open);
      });
    }
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || document.querySelector("dialog[open]")) return;
      if (shell.classList.contains("show-side")) setSide(false);
    });
    window.addEventListener("popstate", () => {
      // Closing from the page consumed the marker itself; this is that pop, not a Back.
      if (sideHistoryDrop) {
        sideHistoryDrop = false;
        return;
      }
      if (!sideHistory) return;
      sideHistory = false;
      if (shell.classList.contains("show-side")) setSide(false, false, true);
    });
    if (history.state?.[SIDE_HISTORY]) {
      // A reload starts with the drawer closed, so leave no marker behind in the back stack.
      history.replaceState({ ...history.state, [SIDE_HISTORY]: false }, "");
    }
    const wide = window.matchMedia("(min-width: 901px)");
    wide.addEventListener("change", (event) => {
      if (event.matches) setSide(false, false);
    });
  }

  // The campaign workspace folds the site menu away; its first sidebar button expands it.
  const menuToggle = document.querySelector("[data-menu-toggle]");
  const setMenu = (open, focus = true) => {
    document.body.classList.toggle("menu-open", open);
    menuToggle?.setAttribute("aria-expanded", String(open));
    if (!focus) return;
    if (open) document.querySelector("#site-menu a, #site-menu button")?.focus();
    else menuToggle?.focus();
  };
  if (menuToggle) {
    menuToggle.addEventListener("click", () => {
      const open = !document.body.classList.contains("menu-open");
      // The details drawer sits above the page, so it would hide the menu; close it first.
      if (open) setSide(false, false);
      setMenu(open);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || document.querySelector("dialog[open]")) return;
      if (document.body.classList.contains("menu-open")) setMenu(false, false);
    });
  }

  // A turn stream can redraw the map panel while the GM works, so tab wiring lives in a function
  // the page calls again after a redraw, and the select helper is exposed for restoring the tab
  // the player was reading. Character and inventory sub-tabs are one shared choice: picking a
  // character in either list selects that character's sheet and pack.
  const characterTabLists = () => Array.from(document.querySelectorAll("[data-character-tabs]"));
  const selectTabPanel = (list, tab) => {
    for (const other of Array.from(list.querySelectorAll('[role="tab"]'))) {
      const selected = other === tab;
      other.setAttribute("aria-selected", String(selected));
      other.tabIndex = selected ? 0 : -1;
      const panel = document.getElementById(other.getAttribute("aria-controls"));
      if (panel) panel.hidden = !selected;
    }
  };
  const initTabs = (root = document) => {
    root.querySelectorAll('[role="tablist"]').forEach((list) => {
      if (boundTabLists.has(list)) return;
      boundTabLists.add(list);
      const tabs = Array.from(list.querySelectorAll('[role="tab"]'));
      const characterList = list.hasAttribute("data-character-tabs");
      const select = (tab, focus = true, chosen = false) => {
        selectTabPanel(list, tab);
        if (characterList) {
          const character = tab.dataset.character || "";
          for (const peer of characterTabLists()) {
            if (peer === list) continue;
            const match = Array.from(peer.querySelectorAll('[role="tab"]')).find(
              (candidate) => (candidate.dataset.character || "") === character,
            );
            if (match) selectTabPanel(peer, match);
          }
          // A character sub-tab the player picked by hand survives a live refresh. The server's
          // default (the character taking its turn) wins again when that default changes.
          if (chosen) {
            for (const peer of characterTabLists()) peer.dataset.chosenCharacter = character;
          }
        }
        if (focus) tab.focus();
        else tab.scrollIntoView({ block: "nearest", inline: "nearest" });
      };
      list.selectTab = select;

      tabs.forEach((tab, index) => {
        on(tab, "tab-click", "click", () => select(tab, true, true));
        on(tab, "tab-key", "keydown", (event) => {
          const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
          if (step === undefined) return;
          event.preventDefault();
          let next = (index + step + tabs.length) % tabs.length;
          // A compendium search hides tabs with no matches; skip them when arrowing.
          while (tabs[next].hidden && next !== index) {
            next = (next + step + tabs.length) % tabs.length;
          }
          select(tabs[next], true, true);
        });
      });

      bindWheelScroll(list);
    });
  };
  window.initWorkspaceTabs = initTabs;
  window.workspaceSelectTab = (id) => {
    const tab = document.getElementById(id);
    const list = tab && tab.closest('[role="tablist"]');
    if (tab && list && list.selectTab) list.selectTab(tab, false);
  };

  const closeOnBackdropClick = (dialog) => {
    dialog.addEventListener("click", (event) => {
      if (event.target !== dialog) return;
      const rect = dialog.getBoundingClientRect();
      const outside =
        event.clientX < rect.left || event.clientX > rect.right ||
        event.clientY < rect.top || event.clientY > rect.bottom;
      if (outside) dialog.close();
    });
  };

  // Compendium links throughout the play view open the entry in place. Most views already
  // carry the compendium, so this avoids leaving the sheet, inventory, or statblock to read
  // one item's rules.
  let compendiumDialog = null;
  const openCompendiumEntry = (entry, opener) => {
    if (!compendiumDialog) {
      compendiumDialog = document.createElement("dialog");
      compendiumDialog.className = "app-dialog compendium-dialog";
      compendiumDialog.innerHTML = `
        <div class="compendium-dialog-head">
          <h2></h2>
          <button type="button" class="dialog-close" data-compendium-close aria-label="Close">×</button>
        </div>
        <div class="compendium-dialog-body"></div>`;
      document.body.append(compendiumDialog);
      compendiumDialog
        .querySelector("[data-compendium-close]")
        .addEventListener("click", () => compendiumDialog.close());
      compendiumDialog.addEventListener("close", () =>
        dialogOpeners.get(compendiumDialog)?.focus(),
      );
      closeOnBackdropClick(compendiumDialog);
    }
    const body = compendiumDialog.querySelector(".compendium-dialog-body");
    const title = compendiumDialog.querySelector("h2");
    const heading = entry.querySelector("h5");
    title.textContent = heading?.textContent.trim() || "Compendium";
    const clone = entry.cloneNode(true);
    clone.removeAttribute("id");
    clone.querySelectorAll("[id]").forEach((element) => element.removeAttribute("id"));
    body.replaceChildren(clone);
    dialogOpeners.set(compendiumDialog, opener);
    compendiumDialog.showModal();
    title.tabIndex = -1;
    title.focus();
    compendiumDialog.scrollTop = 0;
  };

  // A dialog that fetches a fragment shows the same loading line while it waits, and reads the
  // fragment with the session cookie so the server can refuse a page the player cannot see.
  const loadFragment = async (url) => {
    try {
      const response = await fetch(url, {
        headers: { Accept: "text/html" },
        credentials: "same-origin",
      });
      if (response.ok && !response.redirected) return await response.text();
    } catch (error) {
      return null;
    }
    return null;
  };
  const loadingNote = () => {
    const note = document.createElement("p");
    note.className = "muted loading-note";
    const spinner = document.createElement("span");
    spinner.className = "spinner";
    spinner.setAttribute("aria-hidden", "true");
    const text = document.createElement("span");
    text.textContent = "Loading…";
    note.append(spinner, text);
    return note;
  };

  // A view too large to render on every page load (the compendium) carries the URL of its
  // fragment instead of its content, and is fetched the first time the player opens it.
  const loadLazyViews = async (root = document) => {
    for (const target of root.querySelectorAll("[data-lazy-url]:not([data-lazy-loaded])")) {
      if (target.dataset.lazyLoading) continue;
      target.dataset.lazyLoading = "1";
      const html = await loadFragment(target.dataset.lazyUrl);
      delete target.dataset.lazyLoading;
      if (html === null) continue;
      target.innerHTML = html;
      target.dataset.lazyLoaded = "1";
      window.initWorkspace?.(target);
      measureCompendiumToolbars(target);
    }
  };
  window.loadLazyViews = loadLazyViews;

  const showView = (name) => {
    for (const view of document.querySelectorAll("[data-view]")) {
      view.hidden = view.dataset.view !== name;
    }
    for (const button of document.querySelectorAll("[data-view-target]")) {
      button.setAttribute("aria-pressed", String(button.dataset.viewTarget === name));
    }
  };
  const selectView = (name) => {
    // Switching view leaves any open dialog behind, such as the campaign details dialog's links.
    document.querySelectorAll("dialog[open]").forEach((dialog) => dialog.close());
    showView(name);
    for (const view of document.querySelectorAll(`[data-view="${name}"]`)) {
      loadLazyViews(view);
    }
    // A sidebar view is a fresh place to start; a deep link into the view we left must not
    // reopen it on reload or Back.
    if (location.hash) history.replaceState(null, "", location.pathname + location.search);
  };
  document.querySelectorAll("[data-view-target]").forEach((button) => {
    button.addEventListener("click", () => {
      selectView(button.dataset.viewTarget);
      setSide(false, false);
    });
  });
  window.showWorkspaceView = showView;

  // A compendium entry lives inside a tab panel, so opening one also selects its tab.
  const revealCompendiumTarget = (target) => {
    const panel = target.closest("[data-compendium-panel]");
    if (!panel) return;
    const tab = document.querySelector(
      `[data-compendium-tab="${panel.dataset.compendiumPanel}"]`,
    );
    const list = tab && tab.closest('[role="tablist"]');
    if (tab && list && list.selectTab) list.selectTab(tab, false);
  };

  // The compendium toolbar sticks to the top of its view, so an entry scrolled to the top would
  // sit underneath it. The entries take the toolbar's measured height as their scroll margin;
  // remeasure when it wraps as the viewport or the tab list changes size.
  const measureCompendiumToolbars = (root = document) => {
    for (const compendium of root.querySelectorAll("[data-compendium]")) {
      const toolbar = compendium.querySelector(".compendium-toolbar");
      if (toolbar) {
        compendium.style.setProperty("--compendium-toolbar-height", `${toolbar.offsetHeight}px`);
      }
    }
  };
  window.addEventListener("load", () => measureCompendiumToolbars());
  window.addEventListener("resize", () => measureCompendiumToolbars());

  // A link can open a compendium entry directly, such as a bookmarked anchor. Show the view
  // that holds the target before scrolling to it, since a hidden view cannot scroll.
  const openHash = async () => {
    if (!location.hash) return;
    let anchored = document.querySelector(location.hash);
    if (!anchored) {
      // The anchor may live in a lazily loaded view (the compendium). Load it, then retry.
      await loadLazyViews(document.querySelector('[data-view="compendium"]') ?? document);
      anchored = document.querySelector(location.hash);
    }
    if (!anchored) return;
    const view = anchored.closest("[data-view]");
    if (view) showView(view.dataset.view);
    revealCompendiumTarget(anchored);
    measureCompendiumToolbars();
    anchored.scrollIntoView({ block: "start" });
  };
  // Some browsers restore the fragment after the first script pass, so retry once at load.

  // A link inside one view can point at an entry in another, such as an inventory item in the
  // compendium: switch views first, then scroll to the anchor the link names.
  const bindViewLinks = (root) => {
    root.querySelectorAll("[data-view-link]").forEach((link) => {
      on(link, "view-link", "click", async (event) => {
        event.preventDefault();
        if (link.dataset.viewLink === "compendium") {
          await loadLazyViews(document.querySelector('[data-view="compendium"]') ?? document);
        }
        const target = document.querySelector(link.getAttribute("href"));
        if (!target) return;
        const entry = target.closest("[data-compendium-entry]");
        if (link.dataset.viewLink === "compendium" && entry) {
          openCompendiumEntry(entry, link);
          return;
        }
        showView(link.dataset.viewLink);
        revealCompendiumTarget(target);
        measureCompendiumToolbars();
        target.scrollIntoView({ block: "start" });
        history.replaceState(null, "", link.getAttribute("href"));
      });
    });
  };

  // A search box narrows the cards in the region its data-filter names. A group left with no
  // matching card is hidden too, and the page says so when nothing matches at all.
  const bindFilters = (root) => {
    root.querySelectorAll("[data-filter]").forEach((input) => {
      const target = document.querySelector(input.dataset.filter);
      if (!target) return;
      const items = Array.from(target.querySelectorAll("[data-filter-item]"));
      const groups = Array.from(target.querySelectorAll("[data-filter-group]"));
      // The empty message sits beside the filtered region, so each search box reports its own
      // result instead of whichever message appears first on a page with two searches.
      const empty =
        target.parentElement?.querySelector("[data-filter-empty]") ??
        document.querySelector("[data-filter-empty]");
      const apply = () => {
        const query = input.value.trim().toLocaleLowerCase();
        let shown = 0;
        for (const item of items) {
          const text = (item.dataset.filterText ?? item.textContent ?? "").toLocaleLowerCase();
          const match = !query || text.includes(query);
          item.hidden = !match;
          if (match) shown += 1;
        }
        for (const group of groups) {
          group.hidden = !group.querySelector("[data-filter-item]:not([hidden])");
        }
        if (empty) empty.hidden = shown > 0;
      };
      on(input, "filter", "input", apply);
      apply();
    });
  };

  // The compendium search filters every entry, including entries in other tabs, and moves to the
  // first tab with a match when the current one has none.
  const bindCompendiumSearch = (root) => {
    root.querySelectorAll("[data-compendium]").forEach((compendium) => {
      if (boundCompendiums.has(compendium)) return;
      boundCompendiums.add(compendium);
      const input = compendium.querySelector("[data-compendium-search]");
      if (!input) return;
      const entries = [...compendium.querySelectorAll("[data-compendium-entry]")];
      const sections = [...compendium.querySelectorAll("[data-compendium-section]")];
      const panels = [...compendium.querySelectorAll("[data-compendium-panel]")];
      const tabs = [...compendium.querySelectorAll("[data-compendium-tab]")];
      const tabList = compendium.querySelector('.compendium-tab-list[role="tablist"]');
      const count = compendium.querySelector("[data-compendium-count]");
      const empty = compendium.querySelector("[data-compendium-empty]");
    const total = entries.length;
    const tabCounts = new Map(
      tabs.map((tab) => [tab, tab.querySelector(".compendium-count")?.textContent ?? ""]),
    );
    let previousTab = "";

    const selectTab = (panelId) => {
      const tab = tabs.find((candidate) => candidate.dataset.compendiumTab === panelId);
      if (tab && tabList && tabList.selectTab) tabList.selectTab(tab, false);
    };

    const apply = () => {
      const query = input.value.trim().toLocaleLowerCase();
      if (!query) {
        for (const entry of entries) entry.hidden = false;
        for (const section of sections) section.hidden = false;
        for (const tab of tabs) {
          tab.hidden = false;
          const badge = tab.querySelector(".compendium-count");
          if (badge) badge.textContent = tabCounts.get(tab) ?? "";
        }
        if (previousTab) {
          selectTab(previousTab);
          previousTab = "";
        }
        if (count) count.textContent = `${total} ${total === 1 ? "entry" : "entries"}`;
        if (empty) empty.hidden = true;
        return;
      }
      if (!previousTab) {
        const selected = tabs.find((tab) => tab.getAttribute("aria-selected") === "true");
        previousTab = selected?.dataset.compendiumTab ?? "";
      }
      const matching = new Set();
      for (const entry of entries) {
        const text = (entry.textContent ?? "").toLocaleLowerCase();
        const match = text.includes(query);
        entry.hidden = !match;
        if (match) matching.add(entry);
      }
      for (const section of sections) {
        section.hidden = !section.querySelector("[data-compendium-entry]:not([hidden])");
      }
      for (const panel of panels) {
        const matches = panel.querySelectorAll("[data-compendium-entry]:not([hidden])").length;
        const tab = tabs.find(
          (candidate) => candidate.dataset.compendiumTab === panel.dataset.compendiumPanel,
        );
        if (tab) {
          tab.hidden = matches === 0;
          const badge = tab.querySelector(".compendium-count");
          if (badge) badge.textContent = String(matches);
        }
      }
      const selected = tabs.find((tab) => tab.getAttribute("aria-selected") === "true");
      if (!selected || selected.hidden) {
        const first = panels.find((panel) =>
          panel.querySelector("[data-compendium-entry]:not([hidden])"),
        );
        if (first) selectTab(first.dataset.compendiumPanel);
      }
      if (count) count.textContent = `${matching.size} of ${total} entries`;
      if (empty) empty.hidden = matching.size > 0;
    };

      on(input, "compendium-search", "input", apply);
      apply();
    });
  };

  const bindDialogButtons = (root) => {
    root.querySelectorAll("[data-dialog-target]").forEach((button) => {
      const dialog = document.getElementById(button.dataset.dialogTarget);
      if (!dialog) return;
      on(button, "dialog-open", "click", () => {
        dialogOpeners.set(dialog, button);
        dialog.showModal();
        // The browser focuses the first control, which can be at the bottom of a long dialog.
        const title = dialog.querySelector("h2");
        if (title) {
          title.tabIndex = -1;
          title.focus();
        }
        dialog.scrollTop = 0;
      });
    });
  };

  // The newest GM reply carries an edit button. Its dialog sits outside the transcript, so a
  // live update cannot replace it while the player is rewriting the reply.
  const messageEditDialog = document.getElementById("dialog-message-edit");
  const bindMessageEditButtons = (root) => {
    if (!messageEditDialog) return;
    const text = messageEditDialog.querySelector("[data-message-edit-text]");
    const form = messageEditDialog.querySelector("form");
    root.querySelectorAll("[data-message-edit-url]").forEach((button) => {
      on(button, "message-edit", "click", () => {
        form.action = button.dataset.messageEditUrl;
        text.value = button.dataset.messageEditContent || "";
        dialogOpeners.set(messageEditDialog, button);
        messageEditDialog.showModal();
        text.focus();
        text.setSelectionRange(text.value.length, text.value.length);
      });
    });
  };
  // Dialogs sit outside the regions a turn replaces, so bind their close handlers only once.
  document.querySelectorAll("dialog").forEach((dialog) => {
    dialog.addEventListener("close", () => dialogOpeners.get(dialog)?.focus());
    closeOnBackdropClick(dialog);
  });
  document.querySelectorAll("dialog [data-dialog-close]").forEach((button) => {
    on(button, "dialog-close", "click", () => button.closest("dialog")?.close());
  });

  const turnDialog = document.getElementById("dialog-turn-context");
  let turnOpener = null;
  const bindTurnContextButtons = (root) => {
    if (!turnDialog) return;
    const bodies = {
      context: turnDialog.querySelector("[data-turn-context-body]"),
      transcript: turnDialog.querySelector("[data-turn-transcript-body]"),
    };
    const unavailable = "<p class=\"muted\">Could not load this reply's details.</p>";
    root.querySelectorAll("[data-turn-context-url]").forEach((button) => {
      on(button, "turn-context", "click", async () => {
        turnOpener = button;
        bodies.context.replaceChildren(loadingNote());
        bodies.transcript.replaceChildren(loadingNote());
        turnDialog.showModal();
        const [context, transcript] = await Promise.all([
          loadFragment(button.dataset.turnContextUrl),
          loadFragment(button.dataset.turnTranscriptUrl),
        ]);
        // Ignore replies for a gear that has since been replaced by another click.
        if (turnOpener !== button) return;
        bodies.context.innerHTML = context ?? unavailable;
        bodies.transcript.innerHTML = transcript ?? unavailable;
      });
    });
  };
  if (turnDialog) turnDialog.addEventListener("close", () => turnOpener?.focus());

  // A character's name opens their statblock in place. The dialog works for anyone, including
  // an NPC with no bestiary entry, and a character with an entry also links to it. The dialog
  // sits outside the regions a turn replaces, so it survives a reply.
  const statblockDialog = document.getElementById("dialog-statblock");
  let statblockOpener = null;
  const bindStatblockNames = (root) => {
    if (!statblockDialog) return;
    const body = statblockDialog.querySelector("[data-statblock-body]");
    const title = statblockDialog.querySelector("h2");
    const unavailable = "<p class=\"muted\">Could not load this statblock.</p>";
    root.querySelectorAll("[data-statblock-name]").forEach((link) => {
      // The link opens a dialog, not a page, so tell assistive technology what to expect.
      link.setAttribute("aria-haspopup", "dialog");
      on(link, "statblock", "click", async (event) => {
        event.preventDefault();
        statblockOpener = link;
        const name = link.dataset.statblockName || "";
        title.textContent = name || "Statblock";
        dialogOpeners.set(statblockDialog, link);
        body.replaceChildren(loadingNote());
        statblockDialog.showModal();
        const url = `${statblockDialog.dataset.statblockUrl}?name=${encodeURIComponent(name)}`;
        const html = await loadFragment(url);
        // Ignore a reply for a name the player has since replaced with another click.
        if (statblockOpener !== link) return;
        body.innerHTML = html ?? unavailable;
        window.initWorkspaceTabs?.(body);
        bindViewLinks(body);
        bindInventoryItems(body);
      });
    });
  };

  // The location chip opens the place's details and map roster in a dialog. Its body is fetched
  // fresh so a location that changed during play never shows stale names.
  const locationDialog = document.getElementById("dialog-location");
  const bindLocationButtons = (root) => {
    if (!locationDialog) return;
    const body = locationDialog.querySelector("[data-location-body]");
    const title = locationDialog.querySelector("h2");
    const unavailable = "<p class=\"muted\">Could not load this location.</p>";
    root.querySelectorAll("[data-location-url]").forEach((button) => {
      button.setAttribute("aria-haspopup", "dialog");
      on(button, "location-dialog", "click", async () => {
        const url = button.dataset.locationUrl;
        if (!url) return;
        if (title) title.textContent = button.dataset.locationName || "Location";
        dialogOpeners.set(locationDialog, button);
        body.replaceChildren(loadingNote());
        locationDialog.scrollTop = 0;
        locationDialog.showModal();
        const html = await loadFragment(url);
        // Ignore a reply for a location the player has since replaced with another click.
        if (dialogOpeners.get(locationDialog) !== button) return;
        body.innerHTML = html ?? unavailable;
        bindViewLinks(body);
        bindStatblockNames(body);
      });
    });
  };

  // An inventory card opens the item's description and stats in place. The dialog sits
  // outside the regions a turn replaces, so it survives a live update.
  const inventoryDialog = document.getElementById("dialog-inventory-item");
  let inventoryOpener = null;
  const bindInventoryItems = (root) => {
    if (!inventoryDialog) return;
    const body = inventoryDialog.querySelector("[data-inventory-item-body]");
    const title = inventoryDialog.querySelector("[data-inventory-item-title]");
    const kind = inventoryDialog.querySelector("[data-inventory-item-kind]");
    const unavailable = '<p class="muted">Could not load this item.</p>';
    root.querySelectorAll("[data-inventory-item]").forEach((card) => {
      card.setAttribute("aria-haspopup", "dialog");
      on(card, "inventory-item", "click", async () => {
        inventoryOpener = card;
        dialogOpeners.set(inventoryDialog, card);
        title.textContent = card.dataset.inventoryName || "Item";
        const owner = card.dataset.inventoryCharacter || "";
        kind.textContent = [card.dataset.inventoryKind, owner].filter(Boolean).join(" · ");
        body.replaceChildren(loadingNote());
        inventoryDialog.scrollTop = 0;
        inventoryDialog.showModal();
        const url = new URL(inventoryDialog.dataset.inventoryItemUrl, window.location.href);
        url.searchParams.set("character", owner);
        url.searchParams.set("item", card.dataset.inventoryKey || card.dataset.inventoryName || "");
        const html = await loadFragment(url.toString());
        // Ignore a reply for a card the player has since replaced with another click.
        if (inventoryOpener !== card) return;
        body.innerHTML = html ?? unavailable;
        bindViewLinks(body);
      });
    });
  };

  // The turn panel shows what is left this turn as an icon and its count, because the full
  // sentences take too much room on a phone. Tapping one explains the resource. The dialog
  // sits outside the region a turn replaces, so it survives a reply.
  const turnResourceDialog = document.getElementById("dialog-turn-resource");
  const bindTurnResourceButtons = (root) => {
    if (!turnResourceDialog) return;
    const title = turnResourceDialog.querySelector("h2");
    const text = turnResourceDialog.querySelector("[data-turn-resource-text]");
    root.querySelectorAll("[data-turn-resource]").forEach((button) => {
      button.setAttribute("aria-haspopup", "dialog");
      on(button, "turn-resource", "click", () => {
        title.textContent = button.dataset.turnResourceTitle || "Turn resource";
        text.textContent = button.dataset.turnResourceText || "";
        dialogOpeners.set(turnResourceDialog, button);
        turnResourceDialog.showModal();
      });
    });
  };

  // The action bar's Inventory button opens the acting character's pack in place, so a player
  // can check gear without leaving the message box. The pack is rendered with the action console
  // and cloned into the dialog when opened, keeping it current after a turn replaces the console.
  const actionInventoryDialog = document.getElementById("dialog-action-inventory");
  const bindActionInventoryPopup = (root) => {
    if (!actionInventoryDialog) return;
    const body = actionInventoryDialog.querySelector("[data-action-inventory-body]");
    const owner = actionInventoryDialog.querySelector("[data-action-inventory-name]");
    root.querySelectorAll("[data-action-inventory-toggle]").forEach((button) => {
      button.setAttribute("aria-haspopup", "dialog");
      on(button, "action-inventory", "click", () => {
        const template = button
          .closest("[data-action-console]")
          ?.querySelector("template[data-action-inventory-template]");
        if (!template || !body) return;
        body.replaceChildren(template.content.cloneNode(true));
        if (owner) owner.textContent = button.dataset.actionInventoryName || "Inventory";
        dialogOpeners.set(actionInventoryDialog, button);
        actionInventoryDialog.scrollTop = 0;
        actionInventoryDialog.showModal();
        bindInventoryItems(body);
        bindViewLinks(body);
      });
    });
  };

  // On phones the secondary resource pools fold behind a compact button. Its dialog shows the
  // counts and descriptions that no longer fit inline in the action bar.
  const moreResourcesDialog = document.getElementById("dialog-more-resources");
  const bindMoreResources = (root) => {
    if (!moreResourcesDialog) return;
    const body = moreResourcesDialog.querySelector("[data-more-resources-body]");
    const owner = moreResourcesDialog.querySelector("[data-more-resources-owner]");
    root.querySelectorAll("[data-more-resources-toggle]").forEach((button) => {
      button.setAttribute("aria-haspopup", "dialog");
      on(button, "more-resources", "click", () => {
        const template = button
          .closest(".resource-bar")
          ?.querySelector("template[data-more-resources-template]");
        if (!template || !body) return;
        body.replaceChildren(template.content.cloneNode(true));
        if (owner) owner.textContent = button.dataset.moreResourcesOwner || "";
        dialogOpeners.set(moreResourcesDialog, button);
        moreResourcesDialog.scrollTop = 0;
        moreResourcesDialog.showModal();
      });
    });
  };

  // A player can rewrite the details they own on a character they play. The sheet and the
  // Characters page both open the same dialog, which loads only the fields the server accepts:
  // a player character's flavor, or a hireling's mechanical fields.
  const characterEditDialog = document.getElementById("dialog-character-edit");
  let characterEditOpener = null;
  const bindCharacterEditLinks = (root) => {
    if (!characterEditDialog) return;
    const body = characterEditDialog.querySelector("[data-character-edit-body]");
    const title = characterEditDialog.querySelector("h2");
    const unavailable = "<p class=\"muted\">Could not load these details.</p>";
    root.querySelectorAll("[data-edit-character]").forEach((link) => {
      link.setAttribute("aria-haspopup", "dialog");
      on(link, "character-edit", "click", async (event) => {
        event.preventDefault();
        characterEditOpener = link;
        const name = link.dataset.editCharacter || "";
        title.textContent = `Edit ${name}`;
        dialogOpeners.set(characterEditDialog, link);
        body.replaceChildren(loadingNote());
        characterEditDialog.scrollTop = 0;
        characterEditDialog.showModal();
        const params = new URLSearchParams({
          character: name,
          from: link.dataset.editFrom || "play",
        });
        const html = await loadFragment(
          `${characterEditDialog.dataset.characterEditUrl}?${params.toString()}`,
        );
        // Ignore a reply for a character the player has since replaced with another click.
        if (characterEditOpener !== link) return;
        body.innerHTML = html ?? unavailable;
      });
    });
  };
  if (characterEditDialog) {
    characterEditDialog
      .querySelectorAll("[data-character-edit-close]")
      .forEach((button) =>
        on(button, "character-edit-close", "click", () => characterEditDialog.close()),
      );
  }

  // On phones the message box starts at one row and grows with what is typed, up to a point.
  // Desktop keeps its three-row box.
  const autosizeComposer = (input) => {
    if (!window.matchMedia("(max-width: 700px)").matches) {
      input.style.height = "";
      return;
    }
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight, 128)}px`;
  };
  const bindComposer = (root) => {
    root.querySelectorAll(".composer textarea").forEach((input) => {
      on(input, "composer-enter", "keydown", (event) => {
        if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
        event.preventDefault();
        input.form.requestSubmit();
      });
      on(input, "composer-autosize", "input", () => autosizeComposer(input));
      // The submit handler clears the box after this listener runs, so measure on the next frame.
      on(input.form, "composer-autosize-reset", "submit", () => {
        requestAnimationFrame(() => autosizeComposer(input));
      });
    });
  };

  // The action palette above the message box groups every action and searches them. Each row
  // has a pin toggle: pinned actions sit on the hotbar, where tapping the action inserts its
  // phrase and tapping its pin removes it. Inserting records the tap on the campaign, so every
  // device orders the palette by recent use.
  const insertQuickAction = (button) => {
    const textarea = document.querySelector("#composer textarea");
    if (!textarea || textarea.disabled) return false;
    const start = textarea.selectionStart ?? textarea.value.length;
    const end = textarea.selectionEnd ?? start;
    const text = button.dataset.quickText || "";
    textarea.setRangeText(text, start, end, "end");
    const caret = start + text.length + Number(button.dataset.quickCaret || 0);
    textarea.selectionStart = caret;
    textarea.selectionEnd = caret;
    textarea.focus();
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
    return true;
  };
  const quickActionToken = () =>
    document.querySelector('#composer input[name="csrf_token"]')?.value || "";
  const recordQuickAction = (consoleEl, id) => {
    const url = consoleEl.dataset.quickActionUrl;
    const token = quickActionToken();
    if (!url || !token) return;
    const form = new FormData();
    form.set("csrf_token", token);
    form.set("character", consoleEl.dataset.character || "");
    form.set("action", id);
    // A failed record only means the next full load uses the order the campaign last saved.
    fetch(url, {
      method: "POST",
      body: form,
      credentials: "same-origin",
      keepalive: true,
      headers: { Accept: "application/json" },
    }).catch(() => {});
  };
  const pinQuickAction = async (consoleEl, id, pinned) => {
    const url = consoleEl.dataset.quickActionUrl;
    const token = quickActionToken();
    if (!url || !token) return null;
    const form = new FormData();
    form.set("csrf_token", token);
    form.set("character", consoleEl.dataset.character || "");
    form.set("action", id);
    form.set("pinned", pinned ? "1" : "0");
    try {
      const response = await fetch(url, {
        method: "POST",
        body: form,
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      });
      if (!response.ok) return null;
      return await response.json();
    } catch {
      return null;
    }
  };
  const setPinButtonLabels = (button, label, pinned) => {
    button.classList.toggle("pinned", pinned);
    button.setAttribute("aria-pressed", String(pinned));
    button.setAttribute(
      "aria-label",
      `${pinned ? "Unpin" : "Pin"} ${label} ${pinned ? "from" : "to"} the action bar`,
    );
    button.title = `${pinned ? "Unpin" : "Pin"} ${label}`;
  };
  const applyPinState = (consoleEl, id, pinned) => {
    const hotbar = consoleEl.querySelector("[data-hotbar]");
    const empty = hotbar?.querySelector("[data-hotbar-empty]");
    if (hotbar) {
      const existing = Array.from(
        hotbar.querySelectorAll("[data-hotbar-action]"),
      ).find((entry) => entry.dataset.hotbarAction === id);
      if (pinned && !existing) {
        const template = Array.from(
          consoleEl.querySelectorAll("template[data-hotbar-template]"),
        ).find((entry) => entry.dataset.hotbarTemplate === id);
        if (template) {
          const fragment = template.content.cloneNode(true);
          if (empty) hotbar.insertBefore(fragment, empty);
          else hotbar.appendChild(fragment);
        }
      } else if (!pinned && existing) {
        existing.remove();
      }
      if (empty) {
        empty.hidden = hotbar.querySelectorAll("[data-hotbar-action]").length > 0;
      }
    }
    consoleEl.querySelectorAll("[data-pin-action]").forEach((button) => {
      if (button.dataset.actionId !== id || button.closest("[data-hotbar]")) return;
      const row = button.closest("[data-action-row]");
      const label = row?.querySelector(".palette-item")?.dataset.quickLabel || "";
      setPinButtonLabels(button, label, pinned);
    });
  };
  const togglePinnedAction = (consoleEl, button) => {
    const id = button.dataset.actionId || "";
    if (!id) return;
    const pinned = button.getAttribute("aria-pressed") !== "true";
    applyPinState(consoleEl, id, pinned);
    pinQuickAction(consoleEl, id, pinned).then((result) => {
      if (result === null) applyPinState(consoleEl, id, !pinned);
    });
  };
  const bindQuickActions = (root) => {
    // `/` opens the palette from anywhere outside a text field. The handler is bound once on
    // document and looks up the console currently in the page, since a live update replaces it.
    on(document, "action-palette-shortcut", "keydown", (event) => {
      if (event.key !== "/" || event.ctrlKey || event.metaKey || event.altKey) return;
      if (
        event.target instanceof Element &&
        event.target.closest("input, textarea, select, [contenteditable='true']")
      ) {
        return;
      }
      if (document.querySelector("dialog[open]")) return;
      const consoleEl = document.querySelector("[data-action-console]");
      const palette = consoleEl?.querySelector("[data-action-palette]");
      const toggle = consoleEl?.querySelector("[data-action-palette-toggle]");
      if (!consoleEl || !palette || !toggle || !palette.hidden) return;
      event.preventDefault();
      toggle.click();
    });
    root.querySelectorAll("[data-action-console]").forEach((consoleEl) => {
      const palette = consoleEl.querySelector("[data-action-palette]");
      const toggle = consoleEl.querySelector("[data-action-palette-toggle]");
      const search = consoleEl.querySelector("[data-action-search]");
      const list = consoleEl.querySelector("[data-action-list]");
      const empty = consoleEl.querySelector("[data-action-empty]");
      const hotbar = consoleEl.querySelector("[data-hotbar]");
      const filter = () => {
        const query = (search?.value || "").trim().toLocaleLowerCase();
        let any = false;
        let group = null;
        let groupHas = false;
        const showGroup = () => {
          if (group) group.hidden = !groupHas;
        };
        for (const child of Array.from(list?.children || [])) {
          if (child.matches("[data-action-group]")) {
            showGroup();
            group = child;
            groupHas = false;
          } else if (child.matches("[data-action-row]")) {
            const match = !query || (child.dataset.search || "").includes(query);
            child.hidden = !match;
            if (match) {
              any = true;
              groupHas = true;
            }
          }
        }
        showGroup();
        if (empty) empty.hidden = any;
      };
      const setPaletteOpen = (open) => {
        if (!palette || !toggle) return;
        palette.hidden = !open;
        toggle.setAttribute("aria-expanded", String(open));
        if (search) {
          search.value = "";
          filter();
          if (open) search.focus();
        }
      };
      if (toggle) {
        on(toggle, "action-palette-toggle", "click", () => {
          if (palette) setPaletteOpen(palette.hidden);
        });
      }
      if (search) {
        on(search, "action-search", "input", filter);
        on(search, "action-search-enter", "keydown", (event) => {
          if (event.key !== "Enter") return;
          const first = Array.from(
            list?.querySelectorAll("[data-action-row]:not([hidden]) .palette-item") || [],
          )[0];
          if (!first) return;
          event.preventDefault();
          first.click();
        });
      }
      if (palette) {
        on(palette, "action-palette-escape", "keydown", (event) => {
          if (event.key !== "Escape" || palette.hidden) return;
          event.preventDefault();
          setPaletteOpen(false);
          toggle?.focus();
        });
      }
      if (list) {
        on(list, "action-palette-click", "click", (event) => {
          const pin = event.target.closest("[data-pin-action]");
          if (pin) {
            event.preventDefault();
            togglePinnedAction(consoleEl, pin);
            return;
          }
          const item = event.target.closest(".palette-item[data-quick-id]");
          if (!item) return;
          if (!insertQuickAction(item)) return;
          recordQuickAction(consoleEl, item.dataset.quickId || "");
          setPaletteOpen(false);
          requestAnimationFrame(() => {
            const textarea = document.querySelector("#composer textarea");
            if (textarea && !textarea.disabled) textarea.focus();
          });
        });
      }
      if (hotbar) {
        on(hotbar, "quick-action-click", "click", (event) => {
          const pin = event.target.closest("[data-pin-action]");
          if (pin) {
            event.preventDefault();
            togglePinnedAction(consoleEl, pin);
            return;
          }
          const button = event.target.closest(".action-pill[data-quick-id]");
          if (!button) return;
          if (!insertQuickAction(button)) return;
          recordQuickAction(consoleEl, button.dataset.quickId || "");
        });
        bindWheelScroll(hotbar);
      }
    });
  };

  // One observer watches the toolbars that are in the live page. A live update replaces a
  // view's contents; a fresh observer for every update would keep the replaced toolbar (and
  // its subtree) alive forever, because an observation holds its target. Re-observing the
  // current toolbars after each init drops the old targets instead.
  const toolbarObserver =
    "ResizeObserver" in window ? new ResizeObserver(() => measureCompendiumToolbars()) : null;
  const observeCompendiumToolbars = () => {
    if (!toolbarObserver) return;
    toolbarObserver.disconnect();
    document
      .querySelectorAll("[data-compendium] .compendium-toolbar")
      .forEach((toolbar) => toolbarObserver.observe(toolbar));
  };
  // A campaign that follows its owner's level keeps the manual starting level in step: while
  // the box is checked the level comes from the character, so the select cannot be changed.
  const bindStartingLevel = (root) => {
    root.querySelectorAll("[data-follow-owner-level]").forEach((checkbox) => {
      const select = checkbox.closest("form")?.querySelector("[data-start-level]");
      if (!select) return;
      const sync = () => {
        select.disabled = checkbox.checked;
      };
      on(checkbox, "follow-owner-level", "change", sync);
      sync();
    });
  };

  // A party with several vehicles shows one at a time. The map panel and the Vehicles page each
  // keep their own switch, so opening one does not change what the other shows. A live refresh
  // replaces the markup, so the chosen vehicle is remembered per set key.
  const vehicleChoices = new Map();
  const bindVehicleViews = (root) => {
    root.querySelectorAll("[data-vehicle-set]").forEach((set) => {
      const cards = Array.from(set.querySelectorAll("[data-vehicle-view]"));
      const buttons = Array.from(set.querySelectorAll("[data-vehicle-show]"));
      const setKey = set.dataset.vehicleSet;
      const show = (ref) => {
        cards.forEach((card) => {
          card.hidden = card.dataset.vehicleView !== ref;
        });
        buttons.forEach((button) => {
          const chosen = button.dataset.vehicleShow === ref;
          button.setAttribute("aria-pressed", chosen ? "true" : "false");
          button.classList.toggle("chosen", chosen);
        });
        vehicleChoices.set(setKey, ref);
      };
      buttons.forEach((button) => {
        on(button, "vehicle-show", "click", () => show(button.dataset.vehicleShow));
      });
      if (cards.length) {
        const remembered = vehicleChoices.get(setKey);
        const chosen =
          buttons.find((button) => button.dataset.vehicleShow === remembered) ||
          buttons.find((button) => button.classList.contains("chosen"));
        show(chosen ? chosen.dataset.vehicleShow : cards[0].dataset.vehicleView);
      }
    });
  };

  // The Chronicle keeps one chosen filter (Everything, Journey, or Story) across a live refresh
  // that redraws the Journal view, just as the vehicle views remember their choice.
  let chronicleFilter = "all";
  const bindChronicle = (root) => {
    root.querySelectorAll("[data-chronicle]").forEach((chronicle) => {
      const buttons = Array.from(chronicle.querySelectorAll("[data-chronicle-filter]"));
      const items = Array.from(chronicle.querySelectorAll("[data-chronicle-item]"));
      const empties = Array.from(chronicle.querySelectorAll("[data-chronicle-empty]"));
      const count = chronicle.querySelector("[data-chronicle-count]");
      const apply = (filter) => {
        let visible = 0;
        for (const item of items) {
          const show =
            filter === "all"
              ? item.hasAttribute("data-chronicle-in-all")
              : item.dataset.chronicleKind === filter;
          item.hidden = !show;
          if (show) visible += 1;
        }
        for (const button of buttons) {
          const chosen = button.dataset.chronicleFilter === filter;
          button.classList.toggle("is-on", chosen);
          button.setAttribute("aria-pressed", String(chosen));
        }
        for (const empty of empties) {
          empty.hidden = empty.dataset.chronicleEmpty !== filter || visible > 0;
        }
        if (count) {
          const key = `count${filter[0].toUpperCase()}${filter.slice(1)}`;
          if (count.dataset[key]) count.textContent = count.dataset[key];
        }
      };
      if (!boundChronicles.has(chronicle)) {
        boundChronicles.add(chronicle);
        buttons.forEach((button) => {
          on(button, "chronicle-filter", "click", () => {
            chronicleFilter = button.dataset.chronicleFilter || "all";
            apply(chronicleFilter);
          });
        });
      }
      const available = buttons.some(
        (button) => button.dataset.chronicleFilter === chronicleFilter,
      );
      apply(available ? chronicleFilter : "all");
    });
  };

  // On phones the Places panel in the Map view is a bottom sheet opened from a floating button.
  // Desktop CSS shows the panel permanently; the state only controls the narrow layout and
  // survives a live turn refresh that rebuilds the view.
  let mapPlacesOpen = false;
  const bindMapPlaces = (root) => {
    root.querySelectorAll("[data-map-places]").forEach((workspace) => {
      const toggle = workspace.querySelector("[data-map-places-toggle]");
      const closes = Array.from(workspace.querySelectorAll("[data-map-places-close]"));
      const closeButton = workspace.querySelector(".map-places-close");
      const setOpen = (open, focus = false) => {
        mapPlacesOpen = open;
        workspace.classList.toggle("is-open", open);
        toggle?.setAttribute("aria-expanded", String(open));
        if (!focus) return;
        if (open) closeButton?.focus();
        else toggle?.focus();
      };
      on(toggle, "map-places-toggle", "click", () => setOpen(true, true));
      closes.forEach((button) =>
        on(button, "map-places-close", "click", () => setOpen(false, true)),
      );
      on(workspace, "map-places-key", "keydown", (event) => {
        if (event.key !== "Escape" || !mapPlacesOpen) return;
        setOpen(false, true);
      });
      setOpen(mapPlacesOpen);
    });
  };

  const initWorkspace = (root = document) => {
    initTabs(root);
    bindViewLinks(root);
    bindFilters(root);
    bindChronicle(root);
    bindMapPlaces(root);
    bindCompendiumSearch(root);
    bindDialogButtons(root);
    bindMessageEditButtons(root);
    bindTurnContextButtons(root);
    bindStatblockNames(root);
    bindLocationButtons(root);
    bindInventoryItems(root);
    bindActionInventoryPopup(root);
    bindMoreResources(root);
    bindTurnResourceButtons(root);
    bindVehicleViews(root);
    bindCharacterEditLinks(root);
    bindStartingLevel(root);
    bindComposer(root);
    bindQuickActions(root);
    measureCompendiumToolbars(root);
    observeCompendiumToolbars();
  };
  window.initWorkspace = initWorkspace;
  initWorkspace();
  openHash();
  window.addEventListener("hashchange", openHash);
  window.addEventListener("load", openHash);
})();
